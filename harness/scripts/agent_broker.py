"""Loopback HTTP broker: keep the configured provider credential outside workers.

Only the configured executor's Responses requests are forwarded. This is credential isolation, not a
general network firewall. Never writes request bodies or authorization headers.
"""
import json
import hashlib
import os
import random
import queue
import re
import shutil
import threading
import subprocess
import time
import tomllib
import uuid
import tempfile
import sys
from socketserver import ThreadingUnixStreamServer
from urllib.parse import urlsplit
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import requests
from email.utils import parsedate_to_datetime
from datetime import datetime, timezone


def overload_error(body):
    """Only explicit terminal API errors can make a 200 response retryable."""
    events = []
    for frame in body.decode('utf-8', errors='replace').replace('\r\n', '\n').split('\n\n'):
        data = '\n'.join(line[5:].lstrip() for line in frame.splitlines() if line.startswith('data:'))
        if data:
            try: events.append(json.loads(data))
            except ValueError: pass
    if not events:
        try: events = [json.loads(body)]
        except ValueError: return None
    for event in events:
        if not isinstance(event, dict):
            continue
        if event.get('type') not in ('error', 'response.failed') and not event.get('error'):
            continue
        error = event.get('error') or event.get('response', {}).get('error') or event
        if not isinstance(error, dict):
            continue
        text = ' '.join(str(error.get(k, '')) for k in ('code', 'type', 'message')).lower()
        if re.search(r'overload|rate[_ -]?limit', text):
            return 'rate_limit' if re.search(r'rate[_ -]?limit', text) else 'server_overloaded'
    return None


def response_chunks(response):
    raw = getattr(response, 'raw', None)
    if raw is not None and callable(getattr(raw, 'read1', None)):
        while True:
            chunk = raw.read1(65536, decode_content=True)
            if not chunk: return
            yield chunk
    else:
        yield from response.iter_content(chunk_size=1024)


class AtomicResponse:
    """Hold native SSE bytes until a complete, model-matched response is available."""
    def __init__(self, model, wire_api='responses'):
        self.model = model
        self.wire_api = wire_api
        self.body = bytearray()
        self.completed = False
        self.terminal_details = None
        self.message_started = False
        self.message_stop_reason = None
        self.message_blocks = set()
        self.message_seen_blocks = set()

    def append(self, frame):
        self.body.extend(frame)
        if len(self.body) > 64 * 1024 * 1024:
            return 'response_buffer_limit'
        try:
            data = '\n'.join(line[5:].lstrip() for line in frame.decode('utf-8').splitlines()
                             if line.startswith('data:'))
        except UnicodeDecodeError:
            return 'invalid_sse_json'
        if not data or data == '[DONE]':
            return None
        try:
            event = json.loads(data)
        except ValueError:
            return 'invalid_sse_json'
        if not isinstance(event, dict):
            return 'invalid_sse_json'
        response = event.get('response') or {}
        if not isinstance(response, dict):
            return 'invalid_sse_json'
        if response.get('model') and response['model'] != self.model:
            return 'model_mismatch'
        if self.completed:
            return 'data_after_completion'
        kind = event.get('type')
        if kind in ('error', 'response.failed', 'response.incomplete'):
            error = event.get('error') or response.get('error') or {}
            incomplete = response.get('incomplete_details') or {}
            # Record only machine-readable classifications, never response text,
            # prompts, credentials, or free-form provider error messages.
            def classification(value):
                return value if isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9_.:-]{1,100}', value) else None
            self.terminal_details = {
                'event_type': kind, 'status': classification(response.get('status')),
                'error_code': classification(error.get('code')) if isinstance(error, dict) else None,
                'error_type': classification(error.get('type')) if isinstance(error, dict) else None,
                'incomplete_reason': classification(incomplete.get('reason')) if isinstance(incomplete, dict) else None}
            if kind != 'response.incomplete' and isinstance(error, dict) and any(
                    error.get(k) in ('server_error', 'internal_error', 'internal_server_error', 'api_error')
                    for k in ('type', 'code')):
                return 'server_error'
            return overload_error(frame) or 'terminal_response_error'
        if self.wire_api == 'messages':
            if kind == 'ping':
                return None
            if kind == 'message_start':
                message = event.get('message')
                if self.message_started or not isinstance(message, dict):
                    return 'invalid_message_start'
                if message.get('model') != self.model:
                    return 'model_mismatch'
                self.message_started = True
                return None
            if not self.message_started:
                return 'message_event_before_start'
            if kind == 'content_block_start':
                index = event.get('index')
                if type(index) is not int or index < 0 or index in self.message_seen_blocks:
                    return 'invalid_content_block'
                if not isinstance(event.get('content_block'), dict):
                    return 'invalid_content_block'
                self.message_seen_blocks.add(index)
                self.message_blocks.add(index)
                return None
            if kind in ('content_block_delta', 'content_block_stop'):
                index = event.get('index')
                if type(index) is not int or index not in self.message_blocks:
                    return 'invalid_content_block'
                if kind == 'content_block_stop':
                    self.message_blocks.remove(index)
                return None
            if kind == 'message_delta':
                delta = event.get('delta')
                if not isinstance(delta, dict):
                    return 'invalid_message_delta'
                reason = delta.get('stop_reason')
                if reason is not None:
                    if reason not in ('end_turn', 'tool_use', 'max_tokens', 'stop_sequence', 'pause_turn', 'refusal'):
                        return 'invalid_stop_reason'
                    self.message_stop_reason = reason
                return None
            if kind == 'message_stop':
                if self.message_blocks or self.message_stop_reason is None:
                    return 'incomplete_message'
                self.completed = True
                return None
            return 'invalid_message_event'
        if kind == 'response.completed':
            if response.get('status') != 'completed' or response.get('model') != self.model:
                return 'invalid_completion'
            self.completed = True
        return None


def retry_delay(attempt, retry_after=None):
    delay = min(30, 2 ** min(attempt, 5))
    if retry_after:
        try:
            requested = float(retry_after)
        except (ValueError, TypeError):
            try:
                requested = (parsedate_to_datetime(retry_after)-datetime.now(timezone.utc)).total_seconds()
            except (ValueError, TypeError, OverflowError):
                requested = 0
        if 0 < requested <= 120:
            delay = max(delay, requested)
    return delay + random.uniform(0, 0.3)


def load_provider_config(path):
    """Read host-only credentials; callers must never serialize the returned dict."""
    config = json.loads(Path(path).read_text())
    models = config.get('models')
    if not isinstance(models, list) or not models or any(not isinstance(m, str) or not m.strip() for m in models):
        raise ValueError('Executor provider needs a nonempty model allowlist')
    if not isinstance(config.get('key'), str) or not config['key'].strip():
        raise ValueError('Executor provider key is empty')
    url = urlsplit(config.get('base_url', ''))
    if url.scheme != 'https' or not url.hostname or url.username or url.password or url.query or url.fragment:
        raise ValueError('Executor provider requires an HTTPS base_url without credentials, query, or fragment')
    return config


NATIVE_AGENT_TOOL_NAMES = frozenset({
    'spawn_agent', 'followup_task', 'send_message', 'wait_agent', 'list_agents',
    'interrupt_agent', 'resume_agent', 'close_agent', 'send_input', 'collaboration',
    'c2a_collaboration', 'agent', 'task', 'taskoutput', 'taskstop',
    'sendmessage', 'teamcreate', 'teamdelete'})


def native_agent_declarations(payload):
    """Inspect real tool manifests, including Codex input.additional_tools.

    Do not scan prose or historical tool outputs: mentioning a native tool is
    not the same as advertising a callable capability.
    """
    found = set()
    def tools(value):
        if not isinstance(value, list):
            return
        for item in value:
            if not isinstance(item, dict):
                continue
            name = item.get('name') or item.get('function', {}).get('name', '')
            if isinstance(name, str) and name.rsplit('.', 1)[-1].lower() in NATIVE_AGENT_TOOL_NAMES:
                found.add(name)
            tools(item.get('tools'))
    tools(payload.get('tools'))
    for item in payload.get('input', []) if isinstance(payload.get('input'), list) else []:
        if isinstance(item, dict) and item.get('type') == 'additional_tools':
            tools(item.get('tools'))
    return sorted(found)


class RetryBudget:
    """Shared trial circuit; a fresh HTTP request cannot reset failed API work."""
    def __init__(self, max_seconds=1800, max_failures=60):
        if max_seconds <= 0 or max_failures < 1:
            raise ValueError('Retry budget limits must be positive')
        self.max_seconds, self.max_failures = max_seconds, max_failures
        self.seconds, self.failures = 0.0, 0
        self.lock = threading.Lock()
        self.exhausted = threading.Event()

    def charge(self, seconds, failure=False):
        with self.lock:
            self.seconds += max(0, seconds)
            self.failures += int(failure)
            if self.seconds >= self.max_seconds or self.failures >= self.max_failures:
                self.exhausted.set()

    def record(self):
        with self.lock:
            return {'failed_seconds':self.seconds, 'failed_attempts':self.failures,
                    'max_failed_seconds':self.max_seconds, 'max_failed_attempts':self.max_failures,
                    'exhausted':self.exhausted.is_set()}


class AgentBroker:
    def __init__(self, log_path, port=0, max_requests=4, queue_timeout=240, retry_overload=False,
                 provider_config=None, model=None, wire_api='responses', fixed_effort=None, effort_check=True,
                 max_provider_attempts=3, request_timeout=600, atomic_responses=None, protocol_adapter=None,
                 deny_native_agents=True, retry_budget=None, retry_window=300, upstream_idle_timeout=600):
        if wire_api not in ('responses', 'messages'):
            raise ValueError('Unsupported wire API')
        if type(max_provider_attempts) is not int or max_provider_attempts < 1:
            raise ValueError('max_provider_attempts must be positive')
        if queue_timeout <= 0 or request_timeout <= 0:
            raise ValueError("Broker deadlines must be positive")
        if protocol_adapter not in (None, 'messages-to-responses-v1') or (protocol_adapter and wire_api != 'messages'):
            raise ValueError('Unsupported explicit protocol adapter')
        # Evaluation invariant, including new callsites that omit the argument.
        # Keep True accepted for existing launchers; there is no opt-out mode.
        if deny_native_agents is not True:
            raise ValueError('Native agent prohibition cannot be disabled in evaluation')
        self.deny_native_agents = True
        self.protocol_adapter = protocol_adapter
        self.request_timeout = request_timeout
        self.wire_api = wire_api
        self.fixed_effort = fixed_effort
        # opencode sends no checkable effort (profile effort_policy=not-applicable); the check is skipped for it only.
        self.effort_check = effort_check
        self.atomic_responses = (os.environ.get('WORKFLOWARENA_ATOMIC_RESPONSES') == '1'
                                 if atomic_responses is None else atomic_responses)
        if type(self.atomic_responses) is not bool:
            raise ValueError('atomic_responses must be boolean')
        if self.atomic_responses and (wire_api not in ('responses', 'messages') or protocol_adapter):
            raise ValueError('Atomic responses require a native Responses or Messages API')
        self.retry_budget = retry_budget
        if retry_window <= 0 or upstream_idle_timeout <= 0:
            raise ValueError('Retry deadlines must be positive')
        self.retry_window = retry_window
        self.upstream_idle_timeout = upstream_idle_timeout
        self.max_provider_attempts = (min(max_provider_attempts, 3)
                                     if retry_budget is not None else
                                     max(max_provider_attempts, 12) if self.atomic_responses and wire_api == 'responses' else max_provider_attempts)
        self.policy_violations = 0
        if max_requests != 'unlimited' and (isinstance(max_requests, bool) or not isinstance(max_requests, int) or max_requests < 1):
            raise ValueError('max_requests must be positive')
        self.max_requests = max_requests
        self.slots = None if max_requests == 'unlimited' else threading.BoundedSemaphore(max_requests)
        self.stopping = threading.Event()
        self.queue_timeout = queue_timeout
        self.retry_overload = retry_overload
        self.model = None
        if provider_config:
            provider = load_provider_config(provider_config)
            self.model = provider['models'][0]
            self.base_url = provider['base_url'].rstrip('/')
            self.key = provider['key'].strip()
        else:
            if not isinstance(model, str) or not model.strip():
                raise ValueError('A model is required when no provider_config is given; there is no default model')
            self.model = model
            home = Path(os.environ.get('CODEX_HOME', str(Path.home()/'.codex')))
            cfg = tomllib.loads((home/'config.toml').read_text())
            provider = cfg['model_providers'][cfg['model_provider']]
            self.base_url = provider['base_url'].rstrip('/')
            env_key = provider.get('env_key')
            self.key = os.environ.get(env_key) if env_key else None
            if not self.key:
                auth = json.loads((home/'auth.json').read_text())
                self.key = auth.get('OPENAI_API_KEY')
        self.models = list(provider['models']) if provider_config else [self.model]
        if provider_config and provider.get('wire_api', 'responses') != wire_api:
            raise ValueError('Provider wire_api does not match harness; no implicit conversion')
        if protocol_adapter and not provider_config:
            raise ValueError('Protocol adapter requires an explicit provider')
        if provider_config and provider.get('protocol_adapter') != protocol_adapter:
            raise ValueError('Provider/profile protocol adapter mismatch')
        if protocol_adapter and provider.get('upstream_wire_api') != 'responses':
            raise ValueError('Messages adapter requires explicit Responses upstream')
        if wire_api == 'messages' and not provider_config:
            raise ValueError('Claude Code needs an explicit Messages provider configuration')
        if model is not None:
            if model not in self.models:
                raise ValueError('Profile model is not in the provider allowlist')
            self.model = model
            self.models = [model]
        if not self.key:
            raise RuntimeError('Configured provider has no reusable API key')
        self.log_path = Path(log_path)
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.Lock()
        self.responses = set()
        self.output_token_observer = None
        self.request_transform = None
        broker = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                self.send_error(405)

            def retry_response(self, payload, headers, endpoint):
                """Retry only BEFORE delivering any data event; optionally buffer entire responses.

                A bounded transport queue lets deadline/cancellation handling proceed
                even while requests is blocked in a connect/read. Provider slots stay
                held until that transport actually exits (never oversubscribe on timeout).
                """
                from workflow_observation import ResponseUsage
                usage = ResponseUsage(broker.output_token_observer)
                request_id = uuid.uuid4().hex
                digest = hashlib.sha256(json.dumps(payload, sort_keys=True,
                    separators=(',', ':')).encode()).hexdigest()
                stream = payload.get('stream') is True
                atomic = stream and broker.atomic_responses
                started_request = time.monotonic()
                deadline = started_request + broker.request_timeout
                retry_deadline = None
                delivered = False
                headers_sent = False
                max_attempts = broker.max_provider_attempts if broker.retry_overload else 1
                last_heartbeat = started_request
                status = 502

                def write(data):
                    # A slow/disconnected reader must not defeat the logical deadline.
                    self.connection.settimeout(max(.01,min(10,deadline-time.monotonic())))
                    self.wfile.write(data)
                    self.wfile.flush()

                def fail(code, message):
                    with broker.lock, broker.log_path.open('a') as log:
                        log.write(json.dumps({'event':'request_terminal','request_id':request_id,
                            'error_type':code, 'retry_budget':broker.retry_budget.record()
                            if broker.retry_budget is not None else None})+'\n')
                    if stream and headers_sent:
                        write(('event: error\ndata: ' + json.dumps({'type':'error',
                            'error':{'type':'broker_error', 'code':code, 'message':message}})
                            + '\n\n').encode())
                    else:
                        self.send_error(503, message)
                    return 503

                if stream and broker.retry_overload:
                    headers_sent = True
                    self.send_response(200)
                    self.send_header('Content-Type', 'text/event-stream')
                    self.send_header('Connection', 'close')
                    self.send_header('Cache-Control', 'no-cache')
                    self.end_headers()
                    write(b': workflowarena request accepted\n\n')
                for attempt in range(1, max_attempts + 1):
                    if broker.retry_budget is not None and broker.retry_budget.exhausted.is_set():
                        return fail('trial_api_retry_budget_exhausted', 'Trial API retry budget exhausted')
                    if time.monotonic() >= deadline:
                        return fail('request_retry_window_exhausted' if retry_deadline else 'request_deadline',
                                    'Provider request time budget exhausted')
                    queued = time.monotonic()
                    queue_deadline = min(deadline, queued + broker.queue_timeout)
                    acquired = False
                    while not broker.stopping.is_set() and time.monotonic() < queue_deadline:
                        if broker.retry_budget is not None and broker.retry_budget.exhausted.is_set(): break
                        acquired = (True if broker.slots is None else
                                    broker.slots.acquire(timeout=min(.1, max(0, queue_deadline-time.monotonic()))))
                        if acquired: break
                    if broker.retry_budget is not None and broker.retry_budget.exhausted.is_set():
                        if acquired and broker.slots is not None: broker.slots.release()
                        return fail('trial_api_retry_budget_exhausted','Trial API retry budget exhausted')
                    if not acquired:
                        reason = 'broker_cancelled' if broker.stopping.is_set() else 'queue_timeout'
                        with broker.lock, broker.log_path.open('a') as log:
                            log.write(json.dumps({'event':'request_aborted','request_id':request_id,
                                'error_type':reason,'queue_seconds':time.monotonic()-queued})+'\n')
                        return fail(reason, 'Provider queue stopped or deadline exceeded')
                    started = time.monotonic()
                    last_upstream = started
                    chunks = queue.Queue(maxsize=16)
                    abandoned = threading.Event()
                    active = []
                    def put(item, chunks=chunks, abandoned=abandoned):
                        while not abandoned.is_set():
                            try:
                                chunks.put(item, timeout=.1)
                                return
                            except queue.Full: pass
                    # Bind per-attempt state: an abandoned reader may still be unwinding.
                    def transport(chunks=chunks, abandoned=abandoned, active=active, put=put):
                        response = None
                        try:
                            with requests.post(broker.base_url+endpoint, json=payload, headers=headers,
                                    stream=True, timeout=(min(30, max(.01, deadline-time.monotonic())),
                                                          max(.01, min(deadline-time.monotonic(), broker.upstream_idle_timeout)
                                                              if broker.retry_budget is not None else deadline-time.monotonic()))) as response:
                                if abandoned.is_set() or broker.stopping.is_set(): return
                                active.append(response)
                                with broker.lock: broker.responses.add(response)
                                put(('headers', (response.status_code, response.headers)))
                                source = response_chunks(response)
                                if broker.protocol_adapter and response.status_code == 200:
                                    from messages_responses_adapter import translated_chunks
                                    source = translated_chunks(source, broker.model, stream=stream)
                                for chunk in source:
                                    if abandoned.is_set() or broker.stopping.is_set(): break
                                    if chunk: put(('chunk', chunk))
                                put(('eof', None))
                        except Exception as error:
                            put(('error', type(error).__name__))
                        finally:
                            with broker.lock: broker.responses.discard(response)
                            if broker.slots is not None:
                                broker.slots.release()
                    threading.Thread(target=transport, daemon=True).start()
                    status = 502
                    retryable, error_type, retry_after = False, None, None
                    body, pending = bytearray(), bytearray()
                    buffered = AtomicResponse(broker.model, broker.wire_api) if atomic else None
                    content_type = 'application/json'
                    first_event = None
                    terminal_error = None
                    delay = 0
                    try:
                        while True:
                            now = time.monotonic()
                            if broker.stopping.is_set() or now >= deadline:
                                error_type = ('broker_cancelled' if broker.stopping.is_set() else
                                              'request_retry_window_exhausted' if retry_deadline else 'request_deadline')
                                break
                            if broker.retry_budget is not None and broker.retry_budget.exhausted.is_set():
                                error_type = 'trial_api_retry_budget_exhausted'
                                break
                            if broker.retry_budget is not None and now-last_upstream >= broker.upstream_idle_timeout:
                                retryable, error_type = True, 'upstream_idle_timeout'
                                break
                            if stream and headers_sent and now-last_heartbeat >= 10:
                                write(b': workflowarena waiting for provider\n\n')
                                last_heartbeat = now
                            try: kind, value = chunks.get(timeout=min(.1, deadline-now))
                            except queue.Empty: continue
                            last_upstream = time.monotonic()
                            if broker.stopping.is_set() or time.monotonic() >= deadline:
                                error_type = 'broker_cancelled' if broker.stopping.is_set() else 'request_deadline'
                                break
                            if kind == 'headers':
                                status, response_headers = value
                                content_type = response_headers.get('Content-Type', 'application/json')
                                retry_after = response_headers.get('Retry-After')
                                if stream and not headers_sent:
                                    self.send_response(status)
                                    self.send_header('Content-Type',content_type)
                                    self.send_header('Connection','close'); self.end_headers()
                                    headers_sent = True
                                if broker.retry_overload and status in (429,500,502,503,504,520,522,524):
                                    retryable, error_type = True, 'http_'+str(status)
                                    break
                            elif kind == 'error':
                                error_type = value
                                retryable = value in ('Timeout','ReadTimeout','ConnectTimeout','ConnectionError','ChunkedEncodingError','ProtocolError','ReadTimeoutError','ConnectTimeoutError')
                                break
                            elif kind == 'chunk':
                                if stream and status == 200 and 'text/event-stream' in content_type:
                                    pending.extend(value)
                                    # Normalize only complete frame boundaries, including CRLF split across chunks.
                                    while True:
                                        match = re.search(br'\r?\n\r?\n', pending)
                                        if not match: break
                                        frame = bytes(pending[:match.end()]); del pending[:match.end()]
                                        overload = overload_error(frame)
                                        if overload: terminal_error = overload
                                        if broker.retry_overload and overload and not delivered:
                                            retryable, error_type = True, overload
                                            break
                                        if atomic:
                                            error_type = buffered.append(frame)
                                            if error_type:
                                                retryable = error_type in ('invalid_sse_json', 'server_error')
                                                break
                                            continue
                                        if any(line.startswith(b'data:') for line in frame.splitlines()):
                                            delivered = True
                                            if first_event is None: first_event = time.monotonic()-started
                                        usage.observe(frame)
                                        write(frame)
                                    if retryable or (atomic and error_type): break
                                    if len(pending) > 64*1024*1024:
                                        error_type = 'sse_frame_limit'; break
                                else:
                                    body.extend(value)
                                    if len(body) > 64*1024*1024:
                                        error_type = 'response_buffer_limit'; break
                            elif kind == 'eof':
                                if pending:
                                    error_type = 'truncated_sse_frame'
                                    retryable = atomic
                                elif atomic:
                                    if not buffered.completed:
                                        error_type = 'missing_response_completed'
                                        retryable = status == 200
                                    else:
                                        # Set before writing: a downstream disconnect must never replay tools.
                                        delivered = True
                                        first_event = time.monotonic()-started
                                        usage.observe(bytes(buffered.body))
                                        write(bytes(buffered.body))
                                elif body:
                                    error_type = overload_error(bytes(body)) if broker.retry_overload and status == 200 else None
                                    retryable = bool(error_type)
                                break
                    except OSError:
                        error_type = 'client_disconnected'
                    finally:
                        abandoned.set()
                        for response in active:
                            close = getattr(response, 'close', None)
                            if close: threading.Thread(target=close, daemon=True).start()
                        # Never replay delivered model/tool events, even on an overload or dropped stream.
                        infrastructure_failure = bool(retryable or error_type in (
                            'request_deadline', 'request_retry_window_exhausted'))
                        if infrastructure_failure and broker.retry_budget is not None:
                            broker.retry_budget.charge(time.monotonic()-started, failure=True)
                        if retryable and retry_deadline is None and broker.retry_budget is not None:
                            retry_deadline = time.monotonic()+broker.retry_window
                            deadline = min(deadline, retry_deadline)
                        retryable = bool(retryable and not delivered and attempt < max_attempts
                                         and time.monotonic() < deadline and not broker.stopping.is_set()
                                         and not (broker.retry_budget is not None and broker.retry_budget.exhausted.is_set()))
                        if retryable:
                            delay = min(retry_delay(attempt,retry_after),max(0,deadline-time.monotonic()))
                        with broker.lock, broker.log_path.open('a') as log:
                            log.write(json.dumps({'event':'provider_attempt','request_id':request_id,
                                'payload_sha256':digest,'attempt':attempt,'status':status,
                                'error_type':error_type,'retryable':retryable,'events_delivered':delivered,
                                'first_event_seconds':first_event,'queue_seconds':started-queued,
                                'upstream_terminal_error':terminal_error,'wait_seconds':delay,
                                'max_provider_attempts':max_attempts,
                                'protocol_adapter':broker.protocol_adapter,
                                'atomic_responses':atomic,
                                'response_completed':buffered.completed if atomic else None,
                                'terminal_details':buffered.terminal_details if atomic else None,
                                'discarded_response_bytes':len(buffered.body) if atomic and not delivered else 0,
                                'logical_deadline_seconds':broker.request_timeout,
                                'retry_window_seconds':broker.retry_window if broker.retry_budget is not None else None,
                                'retry_budget':broker.retry_budget.record() if broker.retry_budget is not None else None,
                                'observed_request_output_tokens':usage.observed, 'output_usage_observed':usage.has_usage,
                                'seconds':time.monotonic()-started,'max_requests':broker.max_requests})+'\n')
                    if error_type == 'client_disconnected': return status
                    if broker.retry_budget is not None and broker.retry_budget.exhausted.is_set():
                        return fail('trial_api_retry_budget_exhausted','Trial API retry budget exhausted')
                    if retryable:
                        wake = time.monotonic()+delay
                        while time.monotonic() < wake and not broker.stopping.is_set():
                            if broker.retry_budget is not None and broker.retry_budget.exhausted.is_set(): break
                            wait_started = time.monotonic()
                            broker.stopping.wait(min(.1,max(0,wake-time.monotonic())))
                            if broker.retry_budget is not None:
                                broker.retry_budget.charge(time.monotonic()-wait_started)
                            if stream and time.monotonic()-last_heartbeat >= 10:
                                write(b': workflowarena waiting for provider\n\n')
                                last_heartbeat = time.monotonic()
                        continue
                    if error_type:
                        return fail(('request_attempt_limit' if infrastructure_failure and attempt >= max_attempts
                                     else error_type) if broker.retry_budget is not None else
                                    ('upstream_'+str(status) if status != 200 else error_type),
                                    'Provider request ended: '+error_type)
                    if status == 200 and body: usage.observe(bytes(body))
                    if stream:
                        if broker.retry_overload and status != 200: return fail('upstream_'+str(status), 'Provider request failed')
                        if body: write(bytes(body))
                    else:
                        self.send_response(status)
                        self.send_header('Content-Type', content_type)
                        self.send_header('Connection','close'); self.end_headers()
                        write(bytes(body))
                    return status
                return fail('retry_budget_exhausted','Provider retry budget exhausted')

            def do_POST(self):
                if self.path == '/mcp' and getattr(broker, 'workflow_bridge', None):
                    return broker.workflow_bridge.handle_http(self)
                if self.path.startswith('/mcp/'):
                    bridge = getattr(broker, 'workflow_bridges', {}).get(self.path.removeprefix('/mcp/'))
                    if bridge: return bridge.handle_http(self)
                    self.send_error(404)
                    return
                started = time.monotonic()
                status = 502
                response_started = False
                failure = None
                adapter_error = None
                try:
                    requested_path = urlsplit(self.path).path
                    paths = ['/v1/responses'] if broker.wire_api == 'responses' else ['/v1/messages', '/v1/messages/count_tokens']
                    if requested_path not in paths:
                        status = 404
                        self.send_error(404)
                        return
                    size = int(self.headers.get('Content-Length', 0))
                    if size <= 0 or size > 32*1024*1024 or self.headers.get('Content-Encoding'):
                        status = 400
                        self.send_error(400, 'Expected uncompressed bounded JSON')
                        return
                    payload = json.loads(self.rfile.read(size))
                    if payload.get('model') not in broker.models:
                        with broker.lock:
                            broker.policy_violations += 1
                        status = 403
                        self.send_error(403, 'Configured executor model required')
                        return
                    if broker.fixed_effort is not None and broker.effort_check and not requested_path.endswith('/count_tokens'):
                        effort = (payload.get('reasoning', {}) if broker.wire_api == 'responses' else
                                  payload.get('output_config', {})).get('effort')
                        if effort != broker.fixed_effort:
                            with broker.lock:
                                broker.policy_violations += 1
                            status = 403
                            self.send_error(403, 'Configured reasoning effort required')
                            return
                    if broker.request_transform and not requested_path.endswith('/count_tokens'):
                        payload = broker.request_transform(payload, broker.wire_api)
                    if not requested_path.endswith('/count_tokens'):
                        forbidden = native_agent_declarations(payload)
                        with broker.lock, broker.log_path.open('a') as audit:
                            audit.write(json.dumps({'event': 'native_agent_tool_policy',
                                'passed': not forbidden, 'forbidden_tools': forbidden}) + '\n')
                        if forbidden:
                            with broker.lock:
                                broker.policy_violations += 1
                            status = 403
                            self.send_error(status, 'Native agent tools are forbidden by evaluation policy')
                            return
                    endpoint = requested_path[len('/v1'):]
                    if broker.protocol_adapter:
                        if endpoint == '/messages/count_tokens':
                            # No local tokenizer can claim an exact Qwen token count.
                            status = 501
                            self.send_error(status, 'Token counting unavailable for Messages-to-Responses adapter')
                            return
                        from messages_responses_adapter import messages_to_responses
                        payload = messages_to_responses(payload)
                        endpoint = '/responses'
                    # Preserve actual official Codex client identity/protocol headers;
                    # replacing them with python-requests defaults breaks this provider.
                    excluded = {'host','authorization','x-api-key','content-length','connection',
                                'transfer-encoding','accept-encoding'}
                    headers = {k:v for k,v in self.headers.items() if k.lower() not in excluded}
                    headers.update({'Authorization': 'Bearer '+broker.key,
                                    'Content-Type': 'application/json'})
                    if broker.protocol_adapter:
                        headers = {k:v for k,v in headers.items() if not k.lower().startswith(('anthropic-', 'x-stainless-'))}
                    if broker.wire_api == 'messages' and not broker.protocol_adapter:
                        headers['x-api-key'] = broker.key
                        headers.setdefault('anthropic-version', '2023-06-01')
                    response_started = True
                    status = self.retry_response(payload, headers, endpoint)
                except (BrokenPipeError, ConnectionResetError) as error:
                    failure = type(error).__name__
                except Exception as error:
                    failure = type(error).__name__
                    if broker.protocol_adapter and isinstance(error, ValueError):
                        adapter_error = str(error)[:240]
                    if not response_started:
                        status = 400 if isinstance(error, (ValueError, TypeError, AttributeError)) else 502
                        try:
                            self.send_error(status, failure)
                        except OSError:
                            pass
                finally:
                    with broker.lock, broker.log_path.open('a') as stream:
                        stream.write(json.dumps({'status': status, 'seconds': round(time.monotonic()-started, 3),
                                                 'max_requests':broker.max_requests,
                                                 'stream_error':failure, 'adapter_error':adapter_error})+'\n')

        self.handler_class = Handler
        self.server = ThreadingHTTPServer(('127.0.0.1', port), Handler)
        # A stalled upstream handshake must not consume the trial shutdown budget.
        self.server.daemon_threads = True
        self.server.block_on_close = False
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=lambda:self.server.serve_forever(poll_interval=0.1), daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *args):
        self.stopping.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=1)
        with self.lock:
            responses = tuple(self.responses)
        # Closing a streaming response can itself block on urllib3's reader lock.
        # Bound context exit; existing pre-header HTTP calls retain their timeout.
        for response in responses:
            close = getattr(response, 'close', None)
            if close:
                threading.Thread(target=close, daemon=True).start()


class DockerRelay:
    """Linux uses a host Unix socket; Docker Desktop uses its host gateway."""
    def __init__(self, broker):
        self.broker = broker
        self.docker = os.environ.get('DOCKER') or shutil.which('docker') or str(Path.home()/'.docker/bin/docker')
        ident = uuid.uuid4().hex[:12]
        self.network = 'wfa-internal-' + ident
        self.name = 'wfa-relay-' + ident
        self.url = f'http://{self.name}:8080/v1'
        self.socket_dir = None
        self.server = None

    def __enter__(self):
        try:
            transport = ['--env', f'WFA_BROKER_URL=http://host.docker.internal:{self.broker.port}']
            if sys.platform != 'darwin':
                self.socket_dir = tempfile.TemporaryDirectory(prefix='wfa-relay-')
                # The relay runs as uid 65534. Docker bind-mounts the socket itself,
                # but the process still needs to traverse the temporary directory.
                # tempfile creates it as 0700, which makes MCP fail only after the
                # first request with a misleading closed HTTP transport.
                Path(self.socket_dir.name).chmod(0o755)
                socket_path = Path(self.socket_dir.name)/'broker.sock'
                self.server = ThreadingUnixStreamServer(str(socket_path), self.broker.handler_class)
                self.server.daemon_threads = True
                self.server.block_on_close = False
                socket_path.chmod(0o666)
                self.thread = threading.Thread(target=lambda:self.server.serve_forever(poll_interval=.1),daemon=True)
                self.thread.start()
                transport = ['--env','WFA_BROKER_SOCKET=/broker.sock',
                             '--mount',f'type=bind,src={socket_path},dst=/broker.sock']
            # Dynamic main and worker relays coexist and must not request the same subnet.
            subnet = os.environ.get('WFA_MAIN_DOCKER_SUBNET' if
                getattr(self.broker, 'workflow_bridge_enabled', False) else 'WFA_DOCKER_SUBNET')
            subprocess.run([self.docker,'network','create','--internal',
                            *(['--subnet',subnet] if subnet else []),self.network],check=True,capture_output=True)
            script = Path(__file__).resolve().parents[1]/'tools/workflow-runtime/relay.mjs'
            command = [self.docker,'run','-d','--rm','--name',self.name,
                       *(['--network',self.network] if sys.platform != 'darwin' else []),
                       '--read-only','--cap-drop','ALL','--security-opt','no-new-privileges',
                       '--pids-limit','32','--memory','128m','--cpus','0.5','--user','65534:65534',
                       *transport,
                       '--env', 'WFA_BROKER_WIRE_API='+self.broker.wire_api,
                       *(['--env','WFA_WORKFLOW_BRIDGE=1'] if getattr(self.broker,'workflow_bridge_enabled',False) else []),
                       '--mount',f'type=bind,src={script},dst=/relay.mjs,readonly',
                       os.environ.get('WORKFLOWARENA_NODE_IMAGE','node:22-bookworm-slim'),'node','/relay.mjs']
            startup_timeout = float(os.environ.get('WORKFLOWARENA_RELAY_START_TIMEOUT', '30'))
            from docker_start_retry import start_relay
            start_relay(command, timeout=startup_timeout,
                        attempts=int(os.environ.get('WORKFLOWARENA_RELAY_START_ATTEMPTS', '1')))
            if sys.platform == 'darwin':
                subprocess.run([self.docker,'network','connect',self.network,self.name],check=True,capture_output=True,timeout=30)
            # Wait for the server to bind before the first worker starts.
            for _ in range(30):
                probe = subprocess.run([self.docker,'exec',self.name,'node','-e',
                    "require('http').get('http://127.0.0.1:8080/',r=>process.exit(r.statusCode===405?0:1)).on('error',()=>process.exit(1))"],
                    capture_output=True,timeout=5)
                if probe.returncode == 0:
                    return self
                time.sleep(.1)
            raise RuntimeError('Relay did not become ready')
        except BaseException:
            self.__exit__()
            raise

    def __exit__(self,*args):
        subprocess.run([self.docker,'rm','-f',self.name],capture_output=True,timeout=30)
        subprocess.run([self.docker,'network','rm',self.network],capture_output=True,timeout=30)
        if self.server:
            self.server.shutdown(); self.server.server_close(); self.thread.join(timeout=1)
        if self.socket_dir:
            self.socket_dir.cleanup()
