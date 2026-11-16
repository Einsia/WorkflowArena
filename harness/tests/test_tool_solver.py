import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from contextlib import nullcontext
import subprocess
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import dynamic_workflow as dynamic
import agent_worker as worker
import workflow_tasks
from agent_profile import AgentProfile


def report():
    return {'accepted': True, 'result': 'done', 'error': None,
            'worker_mode': 'solver', 'read_only': False,
            'audit': {'usage': {'output_tokens': 7}}, 'attempts': []}


class ToolSolverTests(unittest.TestCase):
    def test_writable_main_is_explicit_and_other_mounts_stay_private(self):
        args = (Path('/task'), 'image', Path('/out'), Path('/runtime'), 'http://broker/v1', False, 'test')
        options = dict(planner_control=Path('/control'), planner_feedback=Path('/feedback'),
                       workflow_mcp_url='http://broker/mcp')
        with self.assertRaises(ValueError): worker.build_command(*args, **options, model='test-model')
        command = worker.build_command(*args, **options, writable_main=True, model='test-model')
        self.assertIn('type=bind,src=/task,dst=/testbed', command)
        self.assertIn('type=bind,src=/feedback,dst=/feedback,readonly', command)
        self.assertIn('type=bind,src=/runtime,dst=/opt/workflowarena-codex,readonly', command)
        with self.assertRaisesRegex(ValueError, 'read-only'):
            worker._run_worker('/task', 'image', 'task', None, '/out', False,
                               'http://broker/v1', worker_mode='planner')
        with self.assertRaises(ValueError):
            worker.build_command(*args, writable_main=True, model='test-model')

    def test_claude_code_can_be_the_writable_main_without_native_subagents(self):
        args = (Path('/task'), 'image', Path('/out'), Path('/runtime'), 'http://broker/v1', False, 'test')
        command = worker.build_command(*args, planner_control=Path('/control'), planner_feedback=Path('/feedback'),
                                       workflow_mcp_url='http://broker/mcp', writable_main=True,
                                       harness='claude-code', model='opus')
        tools = command[command.index('--tools')+1].split(',')
        self.assertIn('type=bind,src=/task,dst=/testbed', command)
        self.assertTrue({'Edit', 'Write', 'mcp__workflowarena__Workflow'} <= set(tools))
        self.assertFalse({'Agent', 'Task'} & set(tools))
        self.assertIn('CLAUDE_AGENT_SDK_DISABLE_BUILTIN_AGENTS=1', command)
        codex = worker.build_command(*args, planner_control=Path('/control'), planner_feedback=Path('/feedback'),
                                     workflow_mcp_url='http://broker/mcp', writable_main=True, model='test-model')
        self.assertEqual(codex[codex.index('multi_agent')-1], '--disable')

    def test_registration_puts_tool_solver_in_the_main_table_without_generation(self):
        from evaluation_registry import register, METHODS
        data = register(['t'], [], [AgentProfile('astra')], methods=['tool_solver', 'single'])
        self.assertEqual({t['method'] for t in data['trials']}, {'tool_solver', 'single'})
        self.assertTrue(all(t['generation_path'] is None for t in data['trials']))
        self.assertIn('-tool_solver-tool_solver-0-t', data['trials'][0]['trial_id'])
        with self.assertRaisesRegex(ValueError, 'Generation batches'):
            register(['t'], [], [AgentProfile('astra')], methods=['tool_solver', 'workflow'])
        with self.assertRaisesRegex(ValueError, 'Generation batches'):
            register(['t'], ['g'], [AgentProfile('astra')], methods=['tool_solver'])
        self.assertEqual(METHODS[0], 'tool_solver')

    def test_workers_hear_about_public_worktrees_only_when_others_exist(self):
        from workflow_host import other_worktrees
        with tempfile.TemporaryDirectory() as d:
            root = Path(d); own = root/'session'/'agent-1'
            self.assertEqual(other_worktrees(root, own), [])
            own.mkdir(parents=True); (own/'.git').write_text('gitdir: x')
            self.assertEqual(other_worktrees(root, own), [])
            other = root/'session'/'agent-2'; other.mkdir(); (other/'.git').write_text('gitdir: x')
            self.assertEqual(other_worktrees(root, own), [other])

    def run_case(self, delegate):
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, {'WORKFLOWARENA_WORKER_SESSIONS': 'off'}):
            root = Path(d); repo = root / 'repo'; repo.mkdir()
            output = root / 'out'; output.mkdir()
            broker = SimpleNamespace(model='astra', worker_url='http://worker/v1', worker_network='workers')
            main = SimpleNamespace(model='astra', worker_url='http://main/v1', worker_network='main')
            prompts = []
            def solve(workspace, image, prompt, schema, turn, readonly, url, **kw):
                prompts.append(prompt)
                self.assertFalse(readonly)
                self.assertEqual(kw['worker_mode'], 'solver')
                (workspace / 'source.py').write_text('main changed source')
                if delegate and len(prompts) == 1:
                    main.workflow_bridge.call('Workflow', {'script':
                        'export const meta={name:"check",description:"check"}; return "ok";'})
                return report()
            def workflow(*args, **kwargs):
                self.assertEqual((repo / 'source.py').read_text(), 'main changed source')
                (repo / 'worker.txt').write_text('worker result')
                return dict(workers=[], completed=True, result='verified', error=None,
                            run_id='ignored', seconds=.01)
            with patch.object(dynamic, 'planner_identity', side_effect=AssertionError('Must not load old planner')), \
                 patch.object(dynamic, 'run_worker', side_effect=solve), \
                 patch.object(workflow_tasks, 'run_workflow', side_effect=workflow):
                state = dynamic.run_dynamic(None, repo, 'image', output, broker,
                    generation={}, generation_dir=None, planner_broker=main, timeout=10,
                    total_seconds=3600, tool_solver_profile=AgentProfile('astra'), max_concurrency='unlimited')
            self.assertTrue(state['completed'], state['error'])
            self.assertIn('reasoning effort are fixed', prompts[0])
            from benchmark_objective import SOLVER_PRIORITY
            self.assertIn(SOLVER_PRIORITY, prompts[0])
            for residue in ('experiment', 'bashCommandClamp', 'concurrent-worker cap'):
                self.assertNotIn(residue, prompts[0])
            self.assertIn('Total task time budget: 3600 seconds', prompts[0])
            self.assertNotIn('{{', prompts[0])
            self.assertIsNone(state['main_source_unchanged'])
            self.assertEqual(len(state['rounds']), int(delegate))
            self.assertEqual(state['main_source_protection'], 'writable-main-task-mount')
            if delegate:
                self.assertEqual(len(prompts), 2)
                self.assertIn('verified', prompts[1])
                self.assertEqual((repo / 'worker.txt').read_text(), 'worker result')
            else:
                self.assertEqual(len(prompts), 1)

    def test_main_can_finish_without_any_workflow(self): self.run_case(False)
    def test_main_edits_then_delegates_and_resumes_on_completion(self): self.run_case(True)

    def test_execution_entry_exports_direct_edits_without_generated_artifact(self):
        import execute_workflows as executor
        from benchmark_env import init_git
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {'WORKFLOWARENA_WORKER_SESSIONS': 'off'}):
            root=Path(directory);repo=root/'repo';repo.mkdir()
            (repo/'source.py').write_text('initial')
            (repo/'instruction.md').write_text('Fix source.py')
            init_git(repo)
            head=subprocess.check_output(['git','rev-parse','HEAD'],cwd=repo,text=True).strip()
            env=root/'env.json';env.write_text(json.dumps(dict(workspace=str(repo),worker_image='image',initial_head=head, artifacts=[{'path': '/workspace/source.py', 'workspace_path': 'source.py'}])))
            broker=SimpleNamespace(model='astra',worker_url='http://worker/v1',worker_network='workers',max_requests='unlimited',
                                   fixed_effort='high')
            main=SimpleNamespace(model='astra')
            def solve(workspace,*args,**kwargs):
                (workspace/'source.py').write_text('fixed')
                subprocess.run(['git','add','source.py'],cwd=workspace,check=True,capture_output=True)
                subprocess.run(['git','commit','-m','Implement task'],cwd=workspace,check=True,capture_output=True)
                return report()
            with patch.object(executor,'AgentBroker',return_value=nullcontext(main)), \
                 patch.object(executor,'DockerRelay',return_value=nullcontext(SimpleNamespace(url='http://main/v1',network='main'))), \
                 patch.object(dynamic,'run_worker',side_effect=solve):
                result=executor.execute('task',env,root/'out',broker,7200,
                    tool_instruction=repo/'instruction.md',planner_provider_config='host-only',
                    worker_profile=AgentProfile('astra'),max_concurrency='unlimited')
            self.assertTrue(result['runtime_completed'],result['runtime_error'])
            self.assertEqual(result['workflow_mode'],'tool_solver')
            self.assertEqual(broker.fixed_effort,'high')
            policy=json.loads((root/'out/execution-profile.json').read_text())
            self.assertEqual((policy['worker_identity'],policy['worker_effort_policy'],policy['native_subagents']),
                             ('self','fixed','disabled'))
            self.assertEqual(result['planning_seconds'],0)
            self.assertEqual(result['worker_calls'],0)
            self.assertEqual(result['main_agent_usage']['output_tokens'],7)
            self.assertIn('+fixed',(root/'out/candidate.patch').read_text())
            self.assertFalse(result['initial_history_unchanged'])
            self.assertTrue(result['initial_history_preserved'])
            from evaluation_metrics import trial_metrics
            config=json.loads((root/'out/execution-config.json').read_text())
            evidence=dict(calibration_valid=True,evaluation_present=True,observed_native_resolved=True)
            self.assertEqual(trial_metrics(evidence,result,config)['resolve']['value'],1)
            result['main_permissions_valid']=False
            self.assertEqual(trial_metrics(evidence,result,config)['resolve']['value'],0)


if __name__ == '__main__': unittest.main()
