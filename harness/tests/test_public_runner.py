"""Release entry-point boundaries; no Docker daemon or provider required."""
from contextlib import ExitStack, nullcontext
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'harness/scripts'))
import agent_worker
spec = importlib.util.spec_from_file_location('public_runner', ROOT / 'orchestrator/run.py')
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)


class PublicRunnerTests(unittest.TestCase):
    def run_case(self, mode='main', cleanup=True, reward='0.5', rc=0):
        with tempfile.TemporaryDirectory() as temp, ExitStack() as stack:
            out = Path(temp) / 'run'
            args = ['run.py', '--task', 'WFA-OPS-001', '--output', str(out),
                    '--model', 'test-model', '--harness', 'codex', '--effort', 'high',
                    '--provider-config', 'executor.json', '--mode', mode]
            if mode in ('static', 'dynamic'):args += ['--workflow-artifact', 'artifact']
            if mode == 'dynamic':args += ['--source-provider-config', 'source.json']
            env = dict(package_workflowarena_sha256='frozen', worker_image_id='image', workspace=temp)
            cfg = {'agent': {'timeout_sec': 14400}, 'verifier': {'environment_mode': 'separate'}}
            def grade(*args, **kwargs):
                logs = out / 'evaluation/verifier';logs.mkdir()
                (logs / 'reward.txt').write_text(reward)
                return {'test_rc': rc}
            stack.enter_context(patch.object(sys, 'argv', args))
            stack.enter_context(patch.object(runner.harbor, 'prepare', return_value=env))
            stack.enter_context(patch.object(runner.harbor, 'load', return_value=(Path(temp), cfg, {})))
            stack.enter_context(patch.object(runner.harbor, 'instruction', return_value=out / 'instruction.md'))
            stack.enter_context(patch.object(agent_worker, 'validate_runtime', return_value='codex 0.164.0'))
            stack.enter_context(patch.object(runner.ResourcePool, 'from_docker', return_value=SimpleNamespace(lease=lambda **kw: nullcontext())))
            stack.enter_context(patch.object(runner, 'AgentBroker', return_value=nullcontext(SimpleNamespace())))
            stack.enter_context(patch.object(runner, 'DockerRelay', return_value=nullcontext(SimpleNamespace(url='relay', network='internal'))))
            execute = stack.enter_context(patch.object(runner, 'execute', return_value={'container_cleanup_verified': cleanup}))
            verify = stack.enter_context(patch.object(runner.harbor, 'verify', side_effect=grade))
            if not cleanup:
                with self.assertRaisesRegex(RuntimeError, 'cleanup'):runner.main()
                verify.assert_not_called();return
            if rc:
                with self.assertRaisesRegex(RuntimeError, 'Evaluator failed'):runner.main()
                self.assertFalse((out / 'evaluation/result.json').exists());return
            if reward == 'nan':
                with self.assertRaisesRegex(ValueError, 'Invalid native reward'):runner.main()
                return
            runner.main()
            kwargs = execute.call_args.kwargs
            self.assertEqual(kwargs['max_concurrency'], 16)
            self.assertEqual(kwargs['timeout'], 14400)
            self.assertEqual(kwargs['tool_instruction'] is not None, mode == 'main')
            self.assertEqual(kwargs['single_instruction'] is not None, mode == 'single')
            self.assertEqual(kwargs['dynamic_workflow'], mode == 'dynamic')
            self.assertEqual(kwargs['planner_provider_config'], Path('executor.json') if mode == 'main' else Path('source.json') if mode == 'dynamic' else None)
            result = json.loads((out / 'evaluation/result.json').read_text())
            self.assertEqual(result['score'], 50)
            self.assertNotIn('resolved', result)

    def test_main(self):self.run_case()
    def test_single(self):self.run_case('single')
    def test_static(self):self.run_case('static')
    def test_dynamic(self):self.run_case('dynamic')
    def test_cleanup_required_before_grading(self):self.run_case(cleanup=False)
    def test_evaluator_failure_is_not_a_score(self):self.run_case(rc=1)
    def test_nonfinite_reward_rejected(self):self.run_case(reward='nan')

    def test_runtime_version_rejects_wrong_binary(self):
        with tempfile.TemporaryDirectory() as temp:
            runtime = Path(temp);(runtime / 'bin').mkdir();(runtime / 'bin/codex').touch()
            with patch.object(agent_worker, 'prepare_runtime', return_value=runtime), patch.object(agent_worker.subprocess, 'run') as run:
                run.return_value = SimpleNamespace(returncode=0, stdout='codex-cli 0.163.0')
                with self.assertRaisesRegex(ValueError, '0.164.0'):agent_worker.validate_runtime('image', 'codex')
                run.return_value.stdout = 'codex-cli 0.164.0'
                self.assertEqual(agent_worker.validate_runtime('image', 'codex'), 'codex-cli 0.164.0')
                command = run.call_args.args[0]
                self.assertIn('--read-only', command)
                self.assertEqual(command[command.index('--network')+1], 'none')

if __name__ == '__main__':unittest.main()
