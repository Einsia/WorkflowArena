"""Generation-only Workflow MCP endpoint: validate and freeze, never execute.

Each planner has its own capability URL. Text answers cannot become submissions.
Invalid tool calls and completed turns without a call share one attempt budget.
"""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import subprocess
import threading
import time
import uuid

from workflow_tasks import WorkflowBridge, tool_definitions

ROOT = Path(__file__).resolve().parents[1]
PROTOCOL = 'workflow-tool-submission-v1'


class WorkflowSubmission(WorkflowBridge):
    def __init__(self, output, deadline, max_attempts, *, node='node', dynamic=False):
        self.output = Path(output)
        self.output.mkdir(parents=True, exist_ok=True)
        self.deadline, self.max_attempts, self.node, self.dynamic = deadline, max_attempts, node, dynamic
        self.lock = threading.RLock()
        self.attempts, self.accepted, self.last_error = [], None, None
        self.infrastructure_error = None
        self.calls = 0

    def definitions(self):
        definition = tool_definitions()[0]
        definition['description'] = (
            'Submit the initial workflow as an inline JavaScript script using '
            'script, with optional JSON args. This stage validates and saves '
            'the submission without running workers. Final text is not a submission. '
            'Saved workflow names, scriptPath, and resumeFromRunId are unavailable '
            'at this stage.\n\n'
            'Invalid submissions and completed turns without a submission consume '
            'the initial submission attempt budget. All attempts share its time limit.\n\n'
            'After acceptance, end this turn. The environment will start execution.')
        return [definition]

    def _record(self, kind, **details):
        item = {'attempt':len(self.attempts)+1, 'kind':kind, **details}
        self.attempts.append(item)
        (self.output/'submission-attempts.json').write_text(json.dumps(self.attempts, indent=2)+'\n')
        return item

    def call(self, name, arguments):
        import jsonschema
        with self.lock:
            self.calls += 1
            if self.accepted is not None:
                raise ValueError(
                    'The initial workflow has already been accepted. End this turn; '
                    'this submission stage is complete.')
            if time.monotonic() >= self.deadline:
                raise TimeoutError('Shared generation deadline exceeded')
            if len(self.attempts) >= self.max_attempts:
                raise ValueError('Generation attempt budget exhausted; no more submissions are accepted')
            item = self._record('tool_submission', tool=name, arguments=arguments, accepted=False)
            try:
                if name != 'Workflow': raise ValueError('Call Workflow to submit the initial script')
                schema = self.definitions()[0]['inputSchema']
                jsonschema.validate(arguments, schema)
                if any(k in arguments for k in ('scriptPath','name','resumeFromRunId')):
                    raise ValueError('Initial submission requires inline script; no saved path, name, or checkpoint is available')
                if not isinstance(arguments.get('script'),str): raise ValueError('Workflow requires an inline script')
                candidate = self.output/f'candidate-{item["attempt"]:03d}.js'
                candidate.write_text(arguments['script'])
                remaining = self.deadline-time.monotonic()
                if remaining <= 0: raise TimeoutError('Shared generation deadline exceeded')
                check = subprocess.run([self.node,str(ROOT/'tools/workflow-generator/validate.mjs'),str(candidate)],
                    capture_output=True,text=True,timeout=min(30,remaining))
                try:
                    validation = json.loads(check.stdout)
                except ValueError as error:
                    raise RuntimeError('Workflow validator did not return JSON') from error
                if check.returncode not in (0,1) or not isinstance(validation,dict) or 'valid' not in validation:
                    raise RuntimeError('Workflow validator failed')
                item['validation'] = validation
                if check.returncode or not validation['valid']:
                    raise ValueError('Invalid workflow: '+json.dumps(validation['errors']))
                if time.monotonic() >= self.deadline: raise TimeoutError('Shared generation deadline exceeded')
                # Detach values from caller-owned objects. Accepted bytes never come
                # from a planner-writable file or its final message.
                self.accepted = json.loads(json.dumps(arguments))
                self.validation = validation
                item['accepted'] = True
                (self.output/'accepted-invocation.json').write_text(json.dumps(self.accepted,indent=2)+'\n')
                return {'accepted':True, 'status':'accepted_for_execution',
                        'submission_id':'submission-'+str(item['attempt']), 'execution_started':False,
                        'message':'Initial workflow accepted. End this turn; the environment will start execution.'}
            except Exception as error:
                self.last_error = str(error)
                if isinstance(error,(RuntimeError,OSError,subprocess.TimeoutExpired)):
                    self.infrastructure_error = self.last_error
                item['error'] = self.last_error
                raise
            finally:
                (self.output/'submission-attempts.json').write_text(json.dumps(self.attempts,indent=2)+'\n')

    def finish_turn(self, attempts_before):
        """A non-submitting completed turn uses an attempt, not an unlimited retry."""
        with self.lock:
            if self.accepted is None and len(self.attempts)==attempts_before and len(self.attempts)<self.max_attempts:
                self.last_error = 'No workflow submitted. Call the Workflow tool; final text is not a submission.'
                self._record('workflow_not_submitted', accepted=False, error=self.last_error)

    @property
    def failure_kind(self):
        return 'invalid_workflow' if any(a['kind']=='tool_submission' for a in self.attempts) else 'workflow_not_submitted'

    @contextmanager
    def expose(self, broker=None):
        """Route shared-provider jobs independently; remove the endpoint on exit."""
        if broker is not None:
            token = uuid.uuid4().hex
            # Native dict operations are atomic; setdefault also supports fixture brokers.
            bridges = broker.__dict__.setdefault('workflow_bridges', {})
            bridges[token] = self
            try:
                yield broker.worker_url.rstrip('/').removesuffix('/v1')+'/mcp/'+token
            finally:
                bridges.pop(token, None)
            return
        bridge = self
        class Handler(BaseHTTPRequestHandler):
            def log_message(self,*args): pass
            def do_GET(self): self.send_error(405)
            def do_POST(self):
                if self.path != '/mcp': self.send_error(404); return
                bridge.handle_http(self)
        server = ThreadingHTTPServer(('127.0.0.1',0),Handler)
        thread = threading.Thread(target=server.serve_forever,daemon=True)
        thread.start()
        try:
            yield f'http://127.0.0.1:{server.server_port}/mcp'
        finally:
            server.shutdown(); server.server_close(); thread.join(timeout=1)
