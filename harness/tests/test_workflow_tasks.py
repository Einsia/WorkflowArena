import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from workflow_tasks import BackgroundTasks, WorkflowBridge, RunControl, TokenLedger
from agent_worker import build_command, run_worker

SCRIPT = 'export const meta={name:"test",description:"test"}; return await agent("fix");'


class BackgroundTests(unittest.TestCase):
    def fixture(self, root, **opts):
        return BackgroundTasks(root/'repo', 'image', root/'out', SimpleNamespace(), time.monotonic()+30, **opts)

    def fake_run(self, invocation, workspace, image, output, broker, **opts):
        control = opts['control']
        control.register('agent-0001')
        control.begin('agent-0001')
        self.started.set()
        while not control.cancelled.wait(.01) and not self.release.is_set(): pass
        control.finish('agent-0001',True,accepted=True)
        return {'run_id':control.run_id,'result':'done','completed':True,'error':None,'seconds':.01,'workers':[]}

    def setUp(self):
        self.release = threading.Event()
        self.started = threading.Event()

    def test_background_launch_stop_cleanup_resume_and_cross_trial_rejection(self):
        with tempfile.TemporaryDirectory() as d, patch('workflow_tasks.run_workflow',side_effect=self.fake_run):
            manager=self.fixture(Path(d))
            try:
                first=manager.launch({'script':SCRIPT})
                second=manager.launch({'script':SCRIPT})
                self.assertTrue(manager.active());self.assertEqual(len(manager.list()),2)
                self.assertEqual(manager.output_for(first['task_id'])['status'],'running')
                with self.assertRaisesRegex(ValueError,'cleanup'):
                    manager.launch({'script':SCRIPT,'resumeFromRunId':first['task_id']})
                manager.stop(first['task_id'])
                self.assertEqual(manager.output_for(first['task_id'],True,2)['status'],'stopped')
                follow=manager.launch({'script':SCRIPT,'resumeFromRunId':first['task_id']})
                self.assertEqual(manager.tasks[follow['task_id']]['session'],manager.tasks[first['task_id']]['session'])
                self.assertNotEqual(manager.tasks[second['task_id']]['session'],manager.tasks[first['task_id']]['session'])
                with self.assertRaises(ValueError):manager.output_for('wf_foreign')
                with self.assertRaises(ValueError):manager.launch({'script':SCRIPT,'resumeFromRunId':'wf_foreign'})
            finally: manager.close()
            self.assertFalse(manager.active())
            self.assertEqual(len(manager.drain_notifications()),3)
            self.assertEqual(manager.drain_notifications(),[])

    def test_pause_and_active_agent_restart_do_not_overlap(self):
        control=RunControl('wf_test123',TokenLedger(20,3))
        control.register('agent-0001')
        control.change('pause')
        reached=threading.Event()
        def gated():control.gate(time.monotonic()+3);reached.set()
        thread=threading.Thread(target=gated);thread.start()
        self.assertFalse(reached.wait(.05))
        control.change('resume');self.assertTrue(reached.wait(1));thread.join()
        old=control.begin('agent-0001')
        control.change('restart_agent','agent-0001')
        self.assertTrue(old.is_set())
        self.assertTrue(control.finish('agent-0001',True,accepted=True))
        fresh=control.begin('agent-0001');self.assertFalse(fresh.is_set())
        self.assertFalse(control.finish('agent-0001',True,accepted=True))
        with self.assertRaises(ValueError):control.change('restart_agent','agent-0001')
        control.register('agent-0002');control.begin('agent-0002')
        control.change('restart_agent','agent-0002')
        self.assertFalse(control.finish('agent-0002',False,accepted=False))

    def test_shared_budget_and_failed_cleanup_prevent_further_launches(self):
        def run(*args,**kwargs):
            control=kwargs['control'];control.ledger.add(8)
            return {'completed':True,'error':None,'result':'done','workers':[], 'seconds':0}
        with tempfile.TemporaryDirectory() as d, patch('workflow_tasks.run_workflow',side_effect=run):
            manager=self.fixture(Path(d),token_budget=10,initial_output_tokens=3)
            try:
                first=manager.launch({'script':SCRIPT});manager.output_for(first['task_id'],True,2)
                self.assertEqual(manager.ledger.spent,11)
                with self.assertRaisesRegex(ValueError,'budget'):manager.launch({'script':SCRIPT})
            finally:manager.close()

        with tempfile.TemporaryDirectory() as d, patch('workflow_tasks.run_workflow',side_effect=RuntimeError('host failed')):
            manager=self.fixture(Path(d))
            try:
                first=manager.launch({'script':SCRIPT});manager.output_for(first['task_id'],True,2)
                self.assertIn('unverified',manager.fatal_error)
                with self.assertRaises(ValueError):manager.launch({'script':SCRIPT,'resumeFromRunId':first['task_id']})
            finally:manager.close()

    def test_worker_outcomes_are_distinct_from_cleanup_success(self):
        cases = [
            (True, None, True, None, 'completed', None),
            (False, 'terminal', True, None, 'failed', 'terminal'),
            (False, 'schema', True, None, 'failed', 'schema'),
            (False, 'timeout', True, None, 'failed', 'timeout'),
            (False, 'budget', True, None, 'failed', 'budget'),
            (True, None, False, None, 'failed', 'cleanup_unverified'),
            (False, None, True, 'agent', 'stopped', 'agent_stopped'),
            (False, None, True, 'run', 'stopped', 'workflow_stopped'),
            (False, None, True, 'shutdown', 'stopped', 'workflow_ended'),
        ]
        for accepted, kind, safe, cancellation, status, reason in cases:
            with self.subTest(kind=kind, cancellation=cancellation, safe=safe):
                control=RunControl('wf_test123',TokenLedger())
                control.register('agent-0001');control.begin('agent-0001')
                if cancellation=='agent':control.change('stop_agent','agent-0001')
                elif cancellation=='run':control.stop()
                elif cancellation=='shutdown':control.shutdown.set()
                self.assertFalse(control.finish('agent-0001',safe,accepted=accepted,failure_kind=kind))
                agent=control.public_agents()[0]
                self.assertEqual((agent['status'],agent['failure']),(status,reason))

    def test_completed_and_failed_runs_reuse_checkpoint_lineage(self):
        for completed in (True,False):
            with self.subTest(completed=completed),tempfile.TemporaryDirectory() as d:
                state={'completed':completed,'error':None if completed else 'script failed',
                       'result':'done' if completed else None,'workers':[],'seconds':0}
                with patch('workflow_tasks.run_workflow',return_value=state):
                    manager=self.fixture(Path(d))
                    try:
                        first=manager.launch({'script':SCRIPT})
                        ended=manager.output_for(first['task_id'],True,2)
                        self.assertEqual(ended['status'],'completed' if completed else 'failed')
                        second=manager.launch({'script':SCRIPT,'resumeFromRunId':first['task_id']})
                        self.assertEqual(manager.tasks[first['task_id']]['session'],manager.tasks[second['task_id']]['session'])
                    finally:manager.close()

    def test_pause_attention_is_once_per_pause_and_cleared_by_resume(self):
        with tempfile.TemporaryDirectory() as d,patch('workflow_tasks.run_workflow',side_effect=self.fake_run):
            manager=self.fixture(Path(d))
            try:
                task=manager.launch({'script':SCRIPT});ident=task['task_id']
                control=manager.tasks[ident]['control']
                # fake_run has an active worker; pausing must not interrupt it.
                self.assertTrue(self.started.wait(2))
                manager.change(ident,'pause')
                self.assertEqual(manager.drain_notifications(),[])
                control.finish('agent-0001',True,accepted=True)
                notice=manager.drain_notifications(wait=True)
                self.assertEqual([n['event'] for n in notice],['control_required'])
                manager.change(ident,'pause')  # Repeating pause is not progress.
                with self.assertRaisesRegex(RuntimeError,'require resume or stop'):
                    manager.drain_notifications(wait=True)
                manager.change(ident,'resume')
                self.assertEqual(manager.drain_notifications(),[])
                manager.change(ident,'pause')
                self.assertEqual(manager.drain_notifications()[0]['event'],'control_required')
                manager.change(ident,'resume')
                self.assertEqual(manager.drain_notifications(),[])
            finally:manager.close()

    def test_mcp_dispatch_schema_and_no_final_json_adapter(self):
        with tempfile.TemporaryDirectory() as d, patch('workflow_tasks.run_workflow',side_effect=self.fake_run):
            manager=self.fixture(Path(d));bridge=WorkflowBridge(manager)
            def rpc(method,params={}):return bridge.dispatch({'jsonrpc':'2.0','id':1,'method':method,'params':params})
            try:
                self.assertIn('tools',rpc('initialize')['result']['capabilities'])
                self.assertEqual(len(rpc('tools/list')['result']['tools']),5)
                bad=rpc('tools/call',{'name':'Workflow','arguments':{'script':SCRIPT,'action':'finish'}})
                self.assertTrue(bad['result']['isError'])
                value=rpc('tools/call',{'name':'Workflow','arguments':{'script':SCRIPT,'args':None}})
                ident=json.loads(value['result']['content'][0]['text'])['task_id']
                self.assertIn(ident,manager.tasks)
                self.assertIsNone(bridge.dispatch({'jsonrpc':'2.0','method':'notifications/initialized'}))
                self.assertTrue(rpc('tools/call',{'name':'WorkflowOutput','arguments':{'task_id':ident,'timeout':31}})['result']['isError'])
            finally:manager.close()

    def test_planner_only_native_mcp_configuration(self):
        for harness in ('codex','claude-code'):
            command=build_command(Path('/repo'),'image',Path('/out'),Path('/rt'),'http://main/v1',True,'main',
                harness=harness,planner_control=Path('/control'),workflow_mcp_url='http://main/mcp', model='test-model')
            self.assertIn('type=bind,src=/repo,dst=/testbed,readonly',command)
            if harness=='codex':self.assertIn('mcp_servers.workflowarena.url="http://main/mcp"',command)
            else:
                config=json.loads(command[command.index('--mcp-config')+1])
                self.assertEqual(config['mcpServers']['workflowarena']['url'],'http://main/mcp')
            with self.assertRaises(ValueError):
                build_command(Path('/repo'),'image',Path('/out'),Path('/rt'),'http://main/v1',False,'worker',
                    workflow_mcp_url='http://main/mcp', model='test-model')
        with self.assertRaisesRegex(ValueError,'restricted'):
            run_worker('/repo','image','x',None,'/out',True,'http://main/v1',workflow_mcp_url='http://main/mcp', model='test-model')


class DynamicBridgeTests(unittest.TestCase):
    def test_paused_main_turn_is_woken_to_resume_stop_or_fail_without_deadline_wait(self):
        import dynamic_workflow as dynamic
        from generate_workflows import tree_digest
        from workflow_host import save
        for action in ('resume','stop','ignore'):
            with self.subTest(action=action),tempfile.TemporaryDirectory() as d:
                root=Path(d).resolve();repo=root/'repo';repo.mkdir()
                gen=root/'generation';(gen/'main-session/runtime').mkdir(parents=True)
                save(gen/'main-session/session.json',{'identity':{'model':'planner','harness':'codex',
                    'effort':'high','image':'image'},'session_id':'original'})
                meta={'requested_model':'planner','harness_name':'codex','reasoning_effort':'high',
                      'planner_image':'image','main_session_sha256':tree_digest(gen/'main-session')}
                main=SimpleNamespace(model='planner',worker_url='http://main/v1',worker_network='main')
                output=root/'out';output.mkdir();ready=threading.Event();paused=threading.Event();turns=[]
                def runtime(invocation,*args,**opts):
                    control=opts['control'];control.register('agent-0001');ready.set()
                    self.assertTrue(paused.wait(2))
                    try:
                        control.gate(time.monotonic()+3,'agent-0001')
                    except InterruptedError:
                        control.finish('agent-0001',True,accepted=False)
                        return {'completed':False,'error':'stopped','result':None,'workers':[],'seconds':0}
                    control.begin('agent-0001')
                    (repo/'candidate').write_text('worker completed')
                    control.finish('agent-0001',True,accepted=True)
                    return {'completed':True,'error':None,'result':'done','workers':[],'seconds':0}
                def planner(*args,**opts):
                    turns.append(args[2]);bridge=main.workflow_bridge
                    self.assertTrue(ready.wait(2))
                    task=bridge.call('WorkflowList',{})[0]
                    if len(turns)==1:
                        bridge.call('WorkflowControl',{'task_id':task['task_id'],'action':'pause'})
                        paused.set()
                    elif len(turns)==2:
                        self.assertIn('"event": "control_required"',args[2])
                        self.assertIn('Paused workflow has no running agents. Resume or stop it before ending this turn.',args[2])
                        if action=='resume':bridge.call('WorkflowControl',{'task_id':task['task_id'],'action':'resume'})
                        elif action=='stop':bridge.call('WorkflowStop',{'task_id':task['task_id']})
                    return {'accepted':True,'result':'done','audit':{'usage':{}},'attempts':[]}
                with patch('workflow_tasks.run_workflow',side_effect=runtime),patch.object(dynamic,'run_worker',side_effect=planner):
                    start=time.monotonic()
                    state=dynamic.run_dynamic({'script':SCRIPT},repo,'image',output,SimpleNamespace(),
                        generation=meta,generation_dir=gen,planner_broker=main,timeout=5)
                self.assertLess(time.monotonic()-start,3)
                self.assertEqual(state['completed'],action!='ignore',state['error'])
                self.assertEqual(len(turns),2 if action=='ignore' else 3)
                self.assertEqual((repo/'candidate').exists(),action=='resume')
                if action=='ignore':self.assertIn('require resume or stop',state['error'])
                self.assertIsNone(main.workflow_bridge)

    def test_same_main_session_controls_live_workers_and_receives_notifications(self):
        import dynamic_workflow as dynamic
        from generate_workflows import tree_digest
        from workflow_host import save
        with tempfile.TemporaryDirectory() as d:
            root=Path(d).resolve();repo=root/'repo';repo.mkdir()
            gen=root/'generation';(gen/'main-session/runtime').mkdir(parents=True)
            save(gen/'main-session/session.json',{'identity':{'model':'planner','harness':'codex',
                 'effort':'high','image':'image'},'session_id':'original'})
            meta={'requested_model':'planner','harness_name':'codex','reasoning_effort':'high',
                  'planner_image':'image','main_session_sha256':tree_digest(gen/'main-session')}
            main=SimpleNamespace(model='planner',worker_url='http://main/v1',worker_network='main')
            output=root/'out';output.mkdir();calls=[];started=threading.Event();turns=[]
            def runtime(invocation,*args,**opts):
                control=opts['control'];calls.append((invocation,opts))
                started.set()
                if len(calls)==1: self.assertTrue(control.cancelled.wait(3))
                control.ledger.add(4)
                (repo/'source').write_text('worker change')
                return {'completed':True,'error':None,'result':'public result','seconds':.01,
                        'run_id':control.run_id,'workers':[{'id':'agent-0001','report':{
                            'accepted':True,'result':'worker done','audit':{'usage':{'output_tokens':4}},'attempts':[]}}]}
            def planner(*args,**opts):
                turns.append(opts)
                self.assertTrue(started.wait(2))
                self.assertEqual(opts['workflow_mcp_url'],'http://main/mcp')
                self.assertEqual(opts['planner_session'],output/'main-session')
                if len(turns)==1:
                    bridge=main.workflow_bridge
                    first=bridge.call('WorkflowList',{})[0]
                    self.assertEqual(first['status'],'running')
                    bridge.call('WorkflowStop',{'task_id':first['task_id']})
                    bridge.call('WorkflowOutput',{'task_id':first['task_id'],'block':True,'timeout':2})
                    follow=bridge.call('Workflow',{'script':SCRIPT,'resumeFromRunId':first['task_id']})
                    bridge.call('WorkflowOutput',{'task_id':follow['task_id'],'block':True,'timeout':2})
                return {'accepted':True,'result':'done','audit':{'usage':{'output_tokens':2}},'attempts':[]}
            with patch('workflow_tasks.run_workflow',side_effect=runtime),patch.object(dynamic,'run_worker',side_effect=planner):
                state=dynamic.run_dynamic({'script':SCRIPT},repo,'image',output,SimpleNamespace(),
                    generation=meta,generation_dir=gen,planner_broker=main,timeout=10,initial_output_tokens=3)
            self.assertTrue(state['completed'],state['error']);self.assertEqual(len(calls),2)
            self.assertEqual(len(turns),2);self.assertEqual(state['observed_output_tokens'],15)
            self.assertTrue(state['workflow_versions_unchanged']);self.assertTrue(state['main_source_unchanged'])
            self.assertEqual(tree_digest(gen/'main-session'),meta['main_session_sha256'])
            self.assertIsNone(main.workflow_bridge)


if __name__=='__main__':unittest.main()
