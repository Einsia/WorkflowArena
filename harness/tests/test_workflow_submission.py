import json
from pathlib import Path
import tempfile
import time
import unittest
import urllib.request
from types import SimpleNamespace
from unittest.mock import patch

from workflow_submission import WorkflowSubmission
from generate_workflows import generate, tree_digest

SCRIPT = 'export const meta={name:"test",description:"test"}; return args;'


def rpc(url, method, params=None):
    request={'jsonrpc':'2.0','id':1,'method':method, 'params':params or {}}
    with urllib.request.urlopen(urllib.request.Request(url,data=json.dumps(request).encode(),
            headers={'Content-Type':'application/json'}),timeout=5) as response:
        return json.load(response)['result']


class SubmissionTests(unittest.TestCase):
    def test_real_http_submission_freezes_script_and_args_without_execution(self):
        observed=[]
        for dynamic in (False,True):
            with self.subTest(dynamic=dynamic),tempfile.TemporaryDirectory() as d:
                bridge=WorkflowSubmission(d,time.monotonic()+10,3,dynamic=dynamic)
                with bridge.expose() as url,patch('workflow_tasks.run_workflow') as execute:
                    tools=rpc(url,'tools/list')['tools']
                    self.assertEqual([t['name'] for t in tools],['Workflow'])
                    for args in (None,):
                        result=rpc(url,'tools/call',{'name':'Workflow','arguments':{'script':SCRIPT,'args':args}})
                        self.assertNotIn('isError',result)
                        content=json.loads(result['content'][0]['text'])
                        self.assertEqual(content['status'],'accepted_for_execution')
                        self.assertFalse(content['execution_started'])
                        self.assertEqual(bridge.accepted,{'script':SCRIPT,'args':None})
                    replaced=rpc(url,'tools/call',{'name':'Workflow','arguments':{'script':SCRIPT+'\n//different'}})
                    self.assertTrue(replaced['isError'])
                    self.assertEqual(bridge.accepted['script'],SCRIPT)
                    execute.assert_not_called()
                    observed.append((tools,content,replaced))
        self.assertEqual(observed[0],observed[1])

    def test_missing_and_invalid_submissions_share_three_attempts(self):
        with tempfile.TemporaryDirectory() as d:
            bridge=WorkflowSubmission(d,time.monotonic()+10,3)
            bridge.finish_turn(0)
            self.assertEqual(bridge.failure_kind,'workflow_not_submitted')
            with self.assertRaises(ValueError):bridge.call('Workflow',{'script':'not javascript !'})
            bridge.finish_turn(1)  # Invalid tool call is not charged twice.
            self.assertEqual(len(bridge.attempts),2)
            self.assertEqual(bridge.failure_kind,'invalid_workflow')
            bridge.call('Workflow',{'script':SCRIPT})
            self.assertEqual(len(bridge.attempts),3)
            self.assertTrue(bridge.attempts[-1]['accepted'])
        with tempfile.TemporaryDirectory() as d:
            bridge=WorkflowSubmission(d,time.monotonic()+10,3)
            for attempt in range(3):bridge.finish_turn(attempt)
            with self.assertRaisesRegex(ValueError,'budget exhausted'):bridge.call('Workflow',{'script':SCRIPT})
            self.assertIsNone(bridge.accepted)

    def test_expired_deadline_cannot_accept_valid_script(self):
        with tempfile.TemporaryDirectory() as d:
            bridge=WorkflowSubmission(d,time.monotonic()-1,3)
            with self.assertRaises(TimeoutError):bridge.call('Workflow',{'script':SCRIPT})
            self.assertIsNone(bridge.accepted)

    def test_unavailable_initial_sources_and_unknown_options_rejected(self):
        for arguments in ({'scriptPath':'/etc/passwd'}, {'script':SCRIPT,'resumeFromRunId':'wf_foreign'},
                          {'name':'host-workflow'},{'script':SCRIPT,'extra':True}):
            with self.subTest(arguments=arguments),tempfile.TemporaryDirectory() as d:
                bridge=WorkflowSubmission(d,time.monotonic()+10,3)
                result=bridge.dispatch({'jsonrpc':'2.0','id':1,'method':'tools/call',
                    'params':{'name':'Workflow','arguments':arguments}})
                self.assertTrue(result['result']['isError'])
                self.assertIsNone(bridge.accepted)

    def test_shared_broker_routes_are_independent_and_removed_on_exit(self):
        with tempfile.TemporaryDirectory() as d:
            broker=SimpleNamespace(worker_url='http://relay/v1')
            a=WorkflowSubmission(Path(d)/'a',time.monotonic()+10,3)
            b=WorkflowSubmission(Path(d)/'b',time.monotonic()+10,3)
            with a.expose(broker) as first,b.expose(broker) as second:
                self.assertNotEqual(first,second)
                broker.workflow_bridges[first.rsplit('/',1)[1]].call('Workflow',{'script':SCRIPT,'args':['A']})
                broker.workflow_bridges[second.rsplit('/',1)[1]].call('Workflow',{'script':SCRIPT,'args':['B']})
                self.assertEqual(a.accepted['args'],['A']);self.assertEqual(b.accepted['args'],['B'])
            self.assertEqual(broker.workflow_bridges,{})


class GenerationSubmissionTests(unittest.TestCase):
    def fixture(self, root, dynamic=False):
        repo=root/'repo';repo.mkdir();(repo/'source.py').write_text('pass\n')
        instruction=root/'task.md';instruction.write_text('Fix this task.')
        policy=root/'policy.md';policy.write_text('Use Workflow.')
        args=SimpleNamespace(run_id='test',planner_policy=policy,max_attempts=3,node='node',codex='codex',
            model='planner',harness='codex',reasoning_effort='high',timeout=10,trial_timeout=60,
            dynamic_workflow=dynamic,planner_image='image',
            broker=SimpleNamespace(worker_url='http://relay/v1',worker_network='test'))
        return {'task_id':'test','instruction':str(instruction),'repo':str(repo)},args

    def planner_report(self, accepted=True):
        return {'accepted':accepted,'timed_out':False,'result':SCRIPT,'audit':{
            'turn_completed':accepted,'malformed_jsonl_lines':0,'usage':{'output_tokens':5},'tool_events':[],'errors':[]}}

    def test_frozen_and_dynamic_use_tool_bytes_preserve_args_and_resume_same_session(self):
        initial_prompts=[]
        for dynamic in (False,True):
            with self.subTest(dynamic=dynamic),tempfile.TemporaryDirectory() as d:
                root=Path(d);task,args=self.fixture(root,dynamic);sessions=[];prompts=[]
                def planner(*pos,**kw):
                    sessions.append(kw['planner_session']);prompts.append(pos[2])
                    session=kw['planner_session'];(session/'runtime').mkdir(parents=True,exist_ok=True)
                    (session/'session.json').write_text('{}')
                    if len(sessions)==2:
                        token=kw['workflow_mcp_url'].rsplit('/',1)[1]
                        args.broker.workflow_bridges[token].call('Workflow',{'script':SCRIPT,'args':[2,3]})
                    # Returning JS in turn 1 is deliberately NOT a submission.
                    return self.planner_report()
                with patch('generate_workflows.ROOT',root),patch('agent_worker.run_worker',side_effect=planner):
                    result=generate(task,args,[],'fixture')
                self.assertEqual(result['status'],'generated_validated')
                self.assertFalse(result['first_attempt_valid'])
                self.assertEqual(result['attempts'][0]['failure_kind'],'workflow_not_submitted')
                self.assertEqual(len(sessions),2);self.assertEqual(sessions[0],sessions[1])
                self.assertIn('Call the Workflow tool',prompts[1])
                artifact=root/result['artifact']
                self.assertEqual((artifact/'workflow.js').read_text(),SCRIPT)
                self.assertEqual(json.loads((artifact/'invocation.json').read_text())['args'],[2,3])
                self.assertEqual(args.broker.workflow_bridges,{})
                if dynamic:self.assertEqual(result['main_session_sha256'],tree_digest(sessions[0]))
                initial_prompts.append((root/'runs/workflow-generation/test/test/prompt.txt').read_text())
        self.assertEqual(initial_prompts[0],initial_prompts[1])

    def test_three_text_answers_fail_without_artifact_and_score_zero(self):
        from evaluation_metrics import generation_failure_metrics
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);task,args=self.fixture(root)
            with patch('generate_workflows.ROOT',root),patch('agent_worker.run_worker',return_value=self.planner_report()) as planner:
                result=generate(task,args,[],'fixture')
            self.assertEqual(planner.call_count,3)
            self.assertEqual(result['failure_kind'],'workflow_not_submitted')
            self.assertEqual(result['status'],'generation_failed')
            self.assertNotIn('artifact',result)
            self.assertFalse((root/'workflows/generated').exists())
            metric=generation_failure_metrics(result,calibration_valid=True)
            self.assertEqual(metric['resolve']['value'],0)
            self.assertIsNone(metric['completion']['seconds'])

    def test_invalid_calls_in_one_turn_cannot_bypass_attempt_budget(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);task,args=self.fixture(root)
            def planner(*pos,**kw):
                bridge=args.broker.workflow_bridges[kw['workflow_mcp_url'].rsplit('/',1)[1]]
                for _ in range(3):
                    with self.assertRaises(ValueError):bridge.call('Workflow',{'script':'invalid !'})
                with self.assertRaisesRegex(ValueError,'budget exhausted'):bridge.call('Workflow',{'script':SCRIPT})
                return self.planner_report()
            with patch('generate_workflows.ROOT',root),patch('agent_worker.run_worker',side_effect=planner) as call:
                result=generate(task,args,[],'fixture')
            self.assertEqual(call.call_count,1)
            self.assertEqual(result['failure_kind'],'invalid_workflow')
            self.assertEqual(len(result['submission_attempts']),3)

    def test_provider_failure_is_not_counted_as_model_non_submission(self):
        from evaluation_metrics import generation_failure_metrics
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);task,args=self.fixture(root)
            with patch('generate_workflows.ROOT',root),patch('agent_worker.run_worker',return_value=self.planner_report(False)) as planner:
                result=generate(task,args,[],'fixture')
            self.assertEqual(planner.call_count,1)
            self.assertEqual(result['failure_kind'],'provider_or_harness_error')
            self.assertIsNone(generation_failure_metrics(result,calibration_valid=True)['resolve']['value'])

    def test_valid_submission_after_deadline_is_rejected_and_cannot_create_artifact(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);task,args=self.fixture(root);clock=[100.0]
            def planner(*pos,**kw):
                clock[0]+=11
                bridge=args.broker.workflow_bridges[kw['workflow_mcp_url'].rsplit('/',1)[1]]
                with self.assertRaises(TimeoutError):bridge.call('Workflow',{'script':SCRIPT})
                return self.planner_report()
            with patch('generate_workflows.ROOT',root),patch('generate_workflows.time.monotonic',side_effect=lambda:clock[0]),\
                 patch('agent_worker.run_worker',side_effect=planner):
                result=generate(task,args,[],'fixture')
            self.assertEqual(result['failure_kind'],'generation_timeout')
            self.assertNotIn('artifact',result)

    def test_validator_crash_is_infrastructure_failure(self):
        from evaluation_metrics import generation_failure_metrics
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);task,args=self.fixture(root)
            def planner(*pos,**kw):
                bridge=args.broker.workflow_bridges[kw['workflow_mcp_url'].rsplit('/',1)[1]]
                with patch('workflow_submission.subprocess.run',side_effect=OSError('validator unavailable')):
                    with self.assertRaises(OSError):bridge.call('Workflow',{'script':SCRIPT})
                return self.planner_report()
            with patch('generate_workflows.ROOT',root),patch('agent_worker.run_worker',side_effect=planner) as call:
                result=generate(task,args,[],'fixture')
            self.assertEqual(call.call_count,1)
            self.assertEqual(result['failure_kind'],'framework_error')
            self.assertIsNone(generation_failure_metrics(result,calibration_valid=True)['resolve']['value'])


if __name__=='__main__': unittest.main()
