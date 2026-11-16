import json
from pathlib import Path
import subprocess
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from workflow_feedback import completion_notice, public_value
from workflow_observation import PublicProgress
from workflow_tasks import BackgroundTasks

ROOT = Path(__file__).resolve().parents[1]
META = 'export const meta={name:"feedback",description:"feedback test"};\n'


class FeedbackTests(unittest.TestCase):
    def manager(self, root):
        return BackgroundTasks(root/'repo', 'image', root/'out',
                               SimpleNamespace(key='secret-provider-key',base_url='https://private.invalid'),
                               time.monotonic()+20)

    def runtime(self, invocation, workspace, image, output, broker, **opts):
        # Real JS runtime, deterministic worker, no Docker or provider. Same
        # empty-result/failed-parallel fixture used against the pinned native CLI.
        program = '''import fs from 'node:fs';
import {executeWorkflow} from './tools/workflow-runtime/runtime.mjs';
const events=[];
const value=await executeWorkflow(JSON.parse(fs.readFileSync(0,'utf8')),
  async()=> 'ISSUE: implement missing bounds check', e=>events.push(e));
console.log(JSON.stringify({events,value}));'''
        result = json.loads(subprocess.check_output(['node','--input-type=module','-e',program],
                            input=json.dumps(invocation),text=True,cwd=ROOT))
        control = opts['control']
        for event in result['events']:
            control.emit(event)
        # Intermediate result stays in files: it does not enqueue a main notice.
        self.assertEqual(self.active_manager.notifications, [])
        return {'completed':True,'error':None,'result':result['value']['result'],
                'seconds':.01,'run_id':control.run_id,'workers':[]}

    def test_empty_final_result_preserves_review_and_parallel_failure_diagnostics(self):
        with tempfile.TemporaryDirectory() as d, patch('workflow_tasks.run_workflow',side_effect=self.runtime):
            manager=self.manager(Path(d));self.active_manager=manager
            try:
                started=manager.launch({'script':META+'''await parallel([
                    ()=>agent('review'),()=>{throw Error('review stage failed')}]);return [];'''})
                result=manager.output_for(started['task_id'],True,5)
                self.assertEqual(result['status'],'completed')
                notice=manager.drain_notifications()[0]
                self.assertEqual(notice['result'],[])
                self.assertEqual(notice['failures'],['parallel[1] failed: review stage failed'])
                self.assertEqual(notice['usage']['agents_done'],1)
                self.assertEqual(notice['usage']['agent_count'],1)
                self.assertEqual(notice['recovery']['resumeFromRunId'],started['runId'])
                rows=[json.loads(x) for x in Path(notice['diagnostics']['journal']).read_text().splitlines()]
                review=next(x for x in rows if x['type']=='result')
                self.assertEqual(review['result'],'ISSUE: implement missing bounds check')
                self.assertEqual(review['input']['prompt'],'review')
                self.assertEqual(json.loads(Path(notice['output_file']).read_text())['result'],[])
            finally:manager.close()

    def test_large_result_and_many_notifications_remain_parseable_and_recoverable(self):
        value={'review':'x'*40000, 'unresolved':['TAIL_FINDING']}
        def run(*args,**opts):
            return {'completed':True,'error':None,'result':value,'seconds':0,'workers':[]}
        with tempfile.TemporaryDirectory() as d, patch('workflow_tasks.run_workflow',side_effect=run):
            manager=self.manager(Path(d))
            try:
                for _ in range(34):
                    task=manager.launch({'script':META+'return [];'} )
                    manager.output_for(task['task_id'],True,2)
                payload=manager.inject_notifications({'input':'task'},'responses')
                text=payload['input'][-1]['content']
                envelope=json.loads(text.split('\n',1)[1])
                self.assertEqual(envelope['omitted_count'],2)
                self.assertEqual(len(envelope['notifications']),32)
                for notice in envelope['notifications']:
                    self.assertTrue(notice['result_truncated'])
                    self.assertLessEqual(len(notice['result_preview']),8000)
                    full=json.loads(Path(notice['output_file']).read_text())
                    self.assertEqual(full['result'],value)
                self.assertEqual(len(Path(envelope['notification_archive']).read_text().splitlines()),34)
            finally:manager.close()

    def test_visible_transcripts_preserve_tools_and_long_outputs_without_reasoning_or_secrets(self):
        with tempfile.TemporaryDirectory() as d:
            manager=self.manager(Path(d))
            ident='wf_fixture';folder=manager.feedback/ident;folder.mkdir()
            manager.tasks[ident]={'id':ident}
            def emit(e):manager.observe(ident,{'type':'worker_progress','id':'agent-0001','attempt':2,**e})
            monitor=PublicProgress('/unused',emit,transcript=True)
            try:
                manager.observe(ident,{'type':'worker_dispatched','id':'agent-0001',
                    'attempt':2,'prompt':'fix bounds','options':{'label':'repair'}})
                monitor.event({'type':'assistant','message':{'model':'PRIVATE_MODEL','content':[
                    {'type':'thinking','thinking':'PRIVATE_REASONING'},
                    {'type':'text','text':'Checking the failing case'},
                    {'type':'tool_use','id':'read1','name':'Read','input':{'file_path':'src/x.py'}},
                    {'type':'tool_use','id':'edit1','name':'Edit','input':{'new_string':'fixed'}}]}})
                monitor.event({'type':'user','message':{'content':[
                    {'type':'tool_result','tool_use_id':'read1','content':'x'*5000+'TAIL_OUTPUT'}]}})
                monitor.event({'type':'item.completed','item':{'id':'m1','type':'mcp_tool_call',
                    'tool':'inspect','arguments':{'api_key':'private-key'},
                    'result':'secret-provider-key https://private.invalid sk-secretvalue'}})
                monitor.event({'type':'item.completed','item':{'type':'reasoning','text':'PRIVATE_REASONING'}})
                text=(folder/'agent-0001.jsonl').read_text()
                for secret in ('PRIVATE_REASONING','PRIVATE_MODEL','private-key','secret-provider-key',
                               'https://private.invalid','sk-secretvalue'):
                    self.assertNotIn(secret,text)
                self.assertIn('TAIL_OUTPUT',text)
                rows=[json.loads(x) for x in text.splitlines()]
                self.assertEqual(rows[0]['prompt'],'fix bounds')
                self.assertTrue(all(x['attempt']==2 for x in rows))
                self.assertEqual([x['name'] for x in rows if x['type']=='tool_use'],['Read','Edit'])
                manager.observe(ident,{'type':'worker_finished','id':'agent-0001','attempt':2,
                    'report':{'accepted':True,'result':'fixed','attempts':[]}})
                self.assertEqual(json.loads((folder/'agent-0001.json').read_text())['result'],'fixed')
                self.assertEqual(manager.notifications,[])
            finally:
                manager.tasks.clear();manager.close()

    def test_notification_does_not_invent_usage_or_treat_review_failure_as_runtime_failure(self):
        value={'result':{'passed':False,'issues':['wrong output']}, 'failures':[], 'usage':{'tool_uses':None}}
        self.assertEqual(completion_notice(value),value)
        self.assertEqual(public_value({'authorization':'Bearer private'}),{'authorization':'[redacted]'})

    def test_null_worker_result_is_reported_even_when_script_handles_it(self):
        def run(*args,**opts):
            opts['control'].emit({'type':'checkpoint','index':0,
                'call':{'input':{'prompt':'review','options':{}},'status':'failed','result':None}})
            return {'completed':True,'error':None,'result':'continued','seconds':0,'workers':[]}
        with tempfile.TemporaryDirectory() as d, patch('workflow_tasks.run_workflow',side_effect=run):
            manager=self.manager(Path(d))
            try:
                task=manager.launch({'script':META+'return null;'})
                manager.output_for(task['task_id'],True,2)
                notice=manager.drain_notifications()[0]
                self.assertEqual(notice['status'],'completed')
                self.assertEqual(notice['usage']['agents_error'],1)
                self.assertIn('agent-0001',notice['failures'][0])
                self.assertEqual(notice['result'],'continued')
            finally:manager.close()


if __name__=='__main__':unittest.main()
