"""Native agent policy tests: real HTTP ingress, no upstream/model calls."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
import urllib.request
import urllib.error
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import agent_broker as module

class NativeAgentPolicyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.provider = Path(self.temp.name) / 'provider.json'
        self.provider.write_text(json.dumps({'models': ['fixture-model'], 'key': 'fixture-key',
            'base_url': 'https://provider.invalid/v1', 'wire_api': 'responses'}))

    def test_native_prohibition_cannot_be_disabled(self):
        for value in (False, None, 0, 'false'):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, 'cannot be disabled'):
                module.AgentBroker(Path(self.temp.name)/'invalid.jsonl', model='fixture-model',
                    provider_config=self.provider, deny_native_agents=value)

    def test_all_harnesses_exclude_native_agents_in_fresh_and_resumed_modes(self):
        import tomllib
        from harness_adapters import codex_options, claude_command, opencode_config
        options = codex_options()
        table = next(v for v in options if v.startswith('features.multi_agent_v2='))
        self.assertTrue(tomllib.loads(table)['features']['multi_agent_v2']['disable_native_tools'])
        for readonly in (False, True):
            for workflow in (None, 'http://broker/mcp'):
                for resume in (None, 'existing-session'):
                    command = claude_command('/claude', 'fixture-model', 'high',
                        read_only=readonly, workflow_mcp_url=workflow, resume_id=resume)
                    names = command[command.index('--tools') + 1].split(',')
                    self.assertFalse(module.native_agent_declarations({'tools': [{'name': n} for n in names]}))
                    self.assertEqual('mcp__workflowarena__Workflow' in names, bool(workflow))
                config = opencode_config('http://broker/v1', 'fixture-model',
                    read_only=readonly, workflow_mcp_url=workflow)
                permissions = config['permission']
                self.assertEqual(permissions['*'], 'deny')
                for native in ('task', 'agent'):
                    self.assertNotEqual(permissions.get(native), 'allow')
                if workflow:
                    self.assertEqual(permissions['workflowarena_*'], 'allow')

    def test_all_supported_declaration_shapes(self):
        cases = [
            {'tools': [{'type': 'function', 'name': 'spawn_agent'}]},
            {'tools': [{'type': 'function', 'function': {'name': 'Task'}}]},
            {'input': [{'type': 'additional_tools', 'tools': [
                {'type': 'namespace', 'name': 'collaboration', 'tools': [
                    {'type': 'function', 'name': 'followup_task'}]}]}]},
        ]
        cases += [{'tools': [{'name': name}]} for name in
                  ('Agent', 'TaskOutput', 'TaskStop', 'SendMessage', 'TeamCreate', 'TeamDelete', 'send_input')]
        for payload in cases:
            with self.subTest(payload=payload):
                self.assertTrue(module.native_agent_declarations(payload))

    def test_prose_history_and_workflow_are_allowed(self):
        payload = {'tools': [{'type': 'function', 'name': 'mcp__workflowarena__Workflow',
                             'description': 'Do not use spawn_agent'}],
                   'input': [{'type': 'message', 'content': 'spawn_agent'},
                             {'type': 'function_call', 'name': 'spawn_agent'}]}
        self.assertEqual(module.native_agent_declarations(payload), [])

    def test_http_rejects_native_tools_before_upstream(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(module.requests, 'post') as upstream:
            log = Path(tmp) / 'broker.jsonl'
            with module.AgentBroker(log, model='fixture-model', provider_config=self.provider) as broker:
                payload = {'model': 'fixture-model', 'input': [{'type': 'additional_tools',
                    'tools': [{'type': 'namespace', 'name': 'collaboration', 'tools': [
                        {'type': 'function', 'name': 'spawn_agent'}]}]}]}
                request = urllib.request.Request(f'http://127.0.0.1:{broker.port}/v1/responses',
                    json.dumps(payload).encode(), headers={'Content-Type': 'application/json'})
                with self.assertRaises(urllib.error.HTTPError) as error:
                    urllib.request.urlopen(request, timeout=3)
                self.assertEqual(error.exception.code, 403)
                self.assertEqual(broker.policy_violations, 1)
                upstream.assert_not_called()
            audit = [json.loads(s) for s in log.read_text().splitlines()]
            policy = [row for row in audit if row.get('event') == 'native_agent_tool_policy']
            self.assertEqual(len(policy), 1)
            self.assertFalse(policy[0]['passed'])
            self.assertIn('spawn_agent', policy[0]['forbidden_tools'])

    def test_http_allows_workflow_tools(self):
        class Response:
            status_code = 200
            headers = {'Content-Type': 'application/json'}
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def iter_content(self, chunk_size): yield b'{}'
        with patch.object(module.requests, 'post', return_value=Response()) as upstream:
            with module.AgentBroker(Path(self.temp.name)/'allowed.jsonl', model='fixture-model',
                    provider_config=self.provider) as broker:
                payload = {'model': 'fixture-model', 'tools': [
                    {'type': 'function', 'name': 'mcp__workflowarena__Workflow'}]}
                request = urllib.request.Request(f'http://127.0.0.1:{broker.port}/v1/responses',
                    json.dumps(payload).encode(), headers={'Content-Type': 'application/json'})
                with urllib.request.urlopen(request, timeout=3) as response:
                    self.assertEqual(response.status, 200)
                self.assertEqual(broker.policy_violations, 0)
                upstream.assert_called_once()

    def test_guard_inspects_transformed_payload(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(module.requests, 'post') as upstream:
            with module.AgentBroker(Path(tmp)/'broker.jsonl', model='fixture-model', provider_config=self.provider) as broker:
                broker.request_transform = lambda payload, wire: dict(payload, tools=[{'name': 'spawn_agent'}])
                request = urllib.request.Request(f'http://127.0.0.1:{broker.port}/v1/responses',
                    json.dumps({'model': 'fixture-model'}).encode(), headers={'Content-Type': 'application/json'})
                with self.assertRaises(urllib.error.HTTPError) as error:
                    urllib.request.urlopen(request, timeout=3)
                self.assertEqual(error.exception.code, 403)
                upstream.assert_not_called()

if __name__ == '__main__':
    unittest.main()
