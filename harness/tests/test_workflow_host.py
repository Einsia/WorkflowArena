import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
from workflow_host import resolve_invocation, registered_workflows, concurrency_limit, prepare_worktree, finish_worktree

class HostTests(unittest.TestCase):
    def test_background_worker_failure_reaches_public_status_with_real_js_runtime(self):
        import shutil
        from types import SimpleNamespace
        import workflow_host as host
        from workflow_tasks import RunControl, TokenLedger
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);repo=root/'repo';repo.mkdir()
            for args in [('init',),('config','user.name','Test'),('config','user.email','test@example.invalid'),
                         ('commit','--allow-empty','-m','initial')]:
                subprocess.run(['git',*args],cwd=repo,check=True,capture_output=True)
            actual_popen=subprocess.Popen;actual_run=subprocess.run
            def launch(command,**kwargs):
                if command[0]==host.DOCKER:
                    command=[shutil.which('node'),str(host.ROOT/'tools/workflow-runtime/runtime.mjs')]
                return actual_popen(command,**kwargs)
            def command_run(command,**kwargs):
                if command[0]==host.DOCKER:return SimpleNamespace(returncode=0,stderr=b'')
                return actual_run(command,**kwargs)
            broker=SimpleNamespace(model='worker',models=['worker'],worker_url='http://test',worker_network='test')
            invocation={'script':'export const meta={name:"failure",description:"failure"}; return await agent("fix");'}
            for kind in ('terminal','schema','timeout'):
                with self.subTest(kind=kind):
                    control=RunControl('wf_test123',TokenLedger())
                    report={'accepted':False,'result':None,'failure_kind':'schema' if kind=='schema' else 'terminal',
                            'timed_out':kind=='timeout','error':'fixture failure','attempts':[],
                            'audit':{'usage':{'output_tokens':1},'errors':[],'turn_completed':False}}
                    with patch.object(host.subprocess,'Popen',side_effect=launch),\
                         patch.object(host.subprocess,'run',side_effect=command_run),\
                         patch.object(host,'run_worker',return_value=report):
                        state=host.run_workflow(invocation,repo,'image',root/kind,broker,control=control,timeout=5)
                    self.assertEqual(state['workers'][0]['report']['accepted'],False)
                    self.assertEqual(control.public_agents()[0]['status'],'failed')
                    self.assertEqual(control.public_agents()[0]['failure'],kind)
                    if kind=='schema':self.assertFalse(state['completed'])
                    else:
                        self.assertTrue(state['completed'],state['error'])
                        self.assertIsNone(state['result'])

    def test_invocation_precedence_and_arbitrary_args(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);(root/'w.js').write_text('file wins')
            self.assertEqual(resolve_invocation({'scriptPath':'w.js','script':'inline','name':'x'},root,{'x':'named'}),'file wins')
            self.assertEqual(resolve_invocation({'script':'inline','name':'x','args':[1]},root,{'x':'named'}),'inline')
            self.assertEqual(resolve_invocation({'name':'x'},root,{'x':'named'}),'named')
            with self.assertRaises(ValueError):resolve_invocation({'scriptPath':'../outside.js'},root)
            with self.assertRaises(ValueError):resolve_invocation({'name':'unknown'},root)

    def test_native_inline_script_length_and_field_types(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)
            with self.assertRaisesRegex(ValueError,'524288'):
                resolve_invocation({'script':'x'*524289},root)
            with self.assertRaisesRegex(ValueError,'524288'):
                resolve_invocation({'script':'😀'*262145},root)
            self.assertEqual(len(resolve_invocation({'script':'x'*524288},root)),524288)
            for key in ['script','scriptPath','name','title','description','resumeFromRunId']:
                with self.subTest(key=key),self.assertRaises(ValueError):
                    resolve_invocation({'script':'ok',key:1},root)

    def test_concurrency_matches_documented_range_without_four_agent_cap(self):
        self.assertEqual(concurrency_limit(256),256)
        for value in [0,257,True,'1.5']:
            with self.assertRaises(ValueError):concurrency_limit(value)

    def test_parallel_worktrees_preserve_edits_and_remove_unchanged_worktree(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);repo=root/'repo';repo.mkdir();worktrees=root/'session/worktrees';worktrees.mkdir(parents=True)
            def git(*args,cwd=repo):
                return subprocess.check_output(['git',*args],cwd=cwd,stderr=subprocess.DEVNULL,text=True).strip()
            git('init');git('config','user.name','Test');git('config','user.email','test@example.invalid')
            (repo/'code.txt').write_text('initial');git('add','.');git('commit','-m','initial')
            head=git('rev-parse','HEAD');(repo/'instruction.md').write_text('public task')
            a,branch_a=prepare_worktree(repo,worktrees,'a')
            b,branch_b=prepare_worktree(repo,worktrees,'b')
            (a/'code.txt').write_text('worker a');(b/'code.txt').write_text('worker b')
            self.assertEqual((repo/'code.txt').read_text(),'initial')
            self.assertTrue(finish_worktree(repo,a,branch_a,head)['changed'])
            self.assertTrue(finish_worktree(repo,b,branch_b,head)['changed'])
            c,branch_c=prepare_worktree(repo,worktrees,'c')
            self.assertFalse(finish_worktree(repo,c,branch_c,head)['changed']);self.assertFalse(c.exists())

    def test_host_real_jsonl_runtime_shared_writes_and_same_session_resume(self):
        import shutil
        import threading
        import time
        from types import SimpleNamespace
        import workflow_host as host
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);repo=root/'repo';repo.mkdir()
            for args in [('init',),('config','user.name','Test'),('config','user.email','test@example.invalid')]:
                subprocess.run(['git',*args],cwd=repo,check=True,capture_output=True)
            (repo/'initial').write_text('initial')
            subprocess.run(['git','add','.'],cwd=repo,check=True)
            subprocess.run(['git','commit','-m','initial'],cwd=repo,check=True,capture_output=True)
            actual_popen=subprocess.Popen;actual_run=subprocess.run
            def launch(command,**kwargs):
                if command[0]==host.DOCKER:
                    command=[shutil.which('node'),str(host.ROOT/'tools/workflow-runtime/runtime.mjs')]
                return actual_popen(command,**kwargs)
            def command_run(command,**kwargs):
                if command[0]==host.DOCKER:return SimpleNamespace(returncode=0,stderr=b'')
                return actual_run(command,**kwargs)
            guard=threading.Lock();live=peak=calls=0
            def worker(**kwargs):
                nonlocal live,peak,calls
                self.assertFalse(kwargs['read_only'])
                self.assertEqual(kwargs['public_worktrees'], (root/'session/worktrees').resolve())
                self.assertEqual(kwargs['git_mounts'], ((repo/'.git').resolve(),))
                with guard:live+=1;calls+=1;peak=max(peak,live)
                time.sleep(.02)
                (kwargs['workspace']/kwargs['prompt']).write_text('written concurrently')
                with guard:live-=1
                return {'accepted':True,'result':'ok','audit':{'usage':{'output_tokens':1},'errors':[],'turn_completed':True}}
            broker=SimpleNamespace(model='deepseek',models=['deepseek'],worker_url='http://test',worker_network='test')
            invocation={'script':"export const meta={name:'writers',description:'writers'}; return await pipeline(Array.from({length:8},(_,i)=>i), i=>agent('file-'+i));"}
            with patch.object(host.subprocess,'Popen',side_effect=launch),patch.object(host.subprocess,'run',side_effect=command_run),patch.object(host,'run_worker',side_effect=worker):
                first=host.run_workflow(invocation,repo,'image',root/'one',broker,max_concurrency=8,session_root=root/'session')
                self.assertTrue(first['completed'],first['error']);self.assertEqual(peak,8);self.assertEqual(calls,8)
                self.assertRegex(first['run_id'],r'^wf_[a-z0-9-]{6,}$')
                self.assertEqual(first['result'],['ok']*8)
                second=host.run_workflow({**invocation,'resumeFromRunId':first['run_id']},repo,'image',root/'two',broker,max_concurrency=8,session_root=root/'session')
                self.assertTrue(second['completed']);self.assertEqual(calls,8)
                self.assertEqual(second['workers'],[])
                with self.assertRaisesRegex(ValueError,'Nothing to resume'):
                    host.run_workflow({**invocation,'resumeFromRunId':first['run_id']},repo,'image',root/'three',broker,session_root=root/'other-session')
