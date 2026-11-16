#!/usr/bin/env python3
"""Docker-isolated worker, fresh by default, with host-owned event auditing.

No provider credentials are mounted. A trusted host broker must supply the
Responses API at broker_url. Docker is the isolation boundary, not Codex's
internal sandbox. Network policy is chosen by the caller and recorded.
"""
import argparse
import os
from contextlib import nullcontext
import hashlib
import json
import os
import re
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
import threading
import time
import uuid
from harness_adapters import (CLAUDE_VERSION, CODEX_VERSION, OPENCODE_VERSION, claude_command, audit_claude_events,
                              opencode_command, opencode_config, audit_opencode_events, OPENCODE_ENV,
                              codex_feature_options, iter_event_records)

ROOT = Path(__file__).resolve().parents[1]
_RUNTIME_LOCK = threading.Lock()
# Per-trial container boundary set by the trusted task adapter (one trial per process): /tmp size,
# pids limit and extra host bind mounts [src, dst, readonly]. Defaults keep the pilot boundary.
DEFAULT_CONTAINER_POLICY = {'tmp_size': '512m', 'pids_limit': 512, 'mounts': ()}
CONTAINER_POLICY = dict(DEFAULT_CONTAINER_POLICY)


def prepare_workspace_mountpoints(workspace, relative_paths):
    """Recreate empty cache mountpoints omitted by Git in isolated worktrees.

    Docker cannot create a nested mountpoint after mounting its parent read-only.
    Only host-declared workspace-relative directories are created; never follow a
    source-tree symlink outside the workspace.
    """
    workspace = Path(workspace).resolve()
    for value in relative_paths:
        if not isinstance(value, str) or not value:
            raise ValueError('Workspace mountpoint must be a nonempty relative path')
        relative = Path(value)
        if relative.is_absolute() or not relative.parts or '..' in relative.parts:
            raise ValueError('Workspace mountpoint must stay inside the workspace: ' + value)
        target = workspace / relative
        if not target.resolve().is_relative_to(workspace):
            raise ValueError('Workspace mountpoint traverses an external symlink: ' + value)
        target.mkdir(parents=True, exist_ok=True)
        if not target.resolve().is_relative_to(workspace):
            raise ValueError('Workspace mountpoint escaped the workspace: ' + value)


def save(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n')


def prepare_runtime():
    runtime = Path(os.environ.get('WORKFLOWARENA_CODEX_RUNTIME', ROOT / '.vendor/codex/runtime')).resolve()
    if not (runtime / 'bin/codex').is_file():
        raise ValueError('Set WORKFLOWARENA_CODEX_RUNTIME to the Linux runtime directory containing bin/codex')
    return runtime


def validate_runtime(image, harness):
    """Check the pinned Linux CLI inside the task image before any model request."""
    if harness == 'codex':
        runtime, binary, expected = prepare_runtime(), 'bin/codex', CODEX_VERSION
    elif harness == 'claude-code':
        runtime = Path(os.environ.get('WORKFLOWARENA_CLAUDE_RUNTIME', ROOT / '.vendor/claude/package')).resolve()
        binary, expected = 'claude', CLAUDE_VERSION
    else:
        raise ValueError('Public runner supports codex and claude-code')
    if not (runtime / binary).is_file() or ',' in str(runtime):
        raise ValueError('Missing or invalid Linux CLI runtime directory')
    docker = os.environ.get('DOCKER') or shutil.which('docker') or 'docker'
    result = subprocess.run([docker, 'run', '--rm', '--network', 'none', '--read-only',
        '--tmpfs', '/tmp:rw,nosuid,size=128m', '--env', 'HOME=/tmp',
        '--mount', f'type=bind,src={runtime},dst=/opt/cli,readonly',
        '--entrypoint', '/opt/cli/' + binary, image, '--version'],
        capture_output=True, text=True, timeout=60)
    version = result.stdout.strip()
    if result.returncode or not re.search(r'(?<![0-9.])' + re.escape(expected) + r'(?![0-9.])', version):
        raise ValueError(f'{harness} runtime must report version {expected}; got {version!r}')
    return version


def native_schema_compatible(schema):
    """Use strict API output only when it preserves the workflow object schema.

    Otherwise the original schema remains in the prompt and is checked by Ajv,
    with corrections in the same worker conversation.
    """
    if not isinstance(schema, dict) or schema.get('type') != 'object':
        return False
    def compatible(value):
        if isinstance(value, list):
            return all(compatible(x) for x in value)
        if not isinstance(value, dict):
            return True
        if '$ref' in value or '$dynamicRef' in value:
            return False
        if value.get('type') == 'object' or 'properties' in value:
            props = value.get('properties', {})
            if value.get('additionalProperties') is not False or set(value.get('required', [])) != set(props):
                return False
        return all(compatible(v) for v in value.values())
    return compatible(schema)


def validate_result(value, schema):
    """Use the same installed Ajv package as the trusted workflow validator."""
    check = r"""
import {compileSchema} from './tools/workflow-runtime/schema.mjs';
let text=''; process.stdin.on('data',d=>text+=d);
process.stdin.on('end',()=>{
  try {
    const {value,schema}=JSON.parse(text);
    const error=compileSchema(schema)(value);
    process.stdout.write(JSON.stringify({valid:!error,errors:error?[{message:error}]:[]}));
  } catch(e) {process.stdout.write(JSON.stringify({valid:false,errors:[{message:String(e)}]}));}
});
"""
    process = subprocess.run(
        [shutil.which('node') or 'node', '--input-type=module', '-e', check], cwd=ROOT,
        input=json.dumps({'value': value, 'schema': schema}), capture_output=True,
        text=True, timeout=30)
    if process.returncode:
        return {'valid': False, 'errors': [{'message': 'Ajv process failed', 'detail': process.stderr[:2000]}]}
    return json.loads(process.stdout)


def audit_events(path):
    result = {'turn_completed': False, 'usage': {}, 'errors': [],
              'tool_events': [], 'malformed_jsonl_lines': 0, 'thread_id': None}
    for event in iter_event_records(path):
        if event is None:
            result['malformed_jsonl_lines'] += 1
            continue
        if event.get('type') == 'thread.started':
            result['thread_id'] = event.get('thread_id')
        if event.get('type') == 'turn.completed':
            result['turn_completed'] = True
            for key, value in event.get('usage', {}).items():
                if isinstance(value, (float, int)) and not isinstance(value, bool):
                    result['usage'][key] = result['usage'].get(key, 0) + value
        item = event.get('item') if isinstance(event.get('item'), dict) else {}
        if event.get('type') in ('error', 'turn.failed') or item.get('type') == 'error':
            result['errors'].append(event)
        if item.get('type') not in (None, 'agent_message', 'reasoning', 'error'):
            result['tool_events'].append({'event': event.get('type'),
                                         'type': item.get('type'), 'id': item.get('id')})
    return result


def build_command(workspace, image, output, runtime, broker_url, read_only,
                  container_name, memory='4g', cpus=2, network=None, platform='linux/amd64',
                  cpuset_cpus=None, provider_retries=None, model=None, output_schema=None,
                  session_dir=None, resume_id=None, effort='high', git_mounts=(), public_worktrees=None,
                  harness='codex', schema=None, structured_output_attempts=5, build_cache=None,
                  planner_control=None, planner_feedback=None, workflow_mcp_url=None,
                  system_prompt="", writable_main=False, wire_api=None, protocol_adapter=None):
    if writable_main and (read_only or not workflow_mcp_url or planner_control is None):
        raise ValueError('Writable main requires workflow tools and a control directory')
    if workflow_mcp_url and ((not read_only and not writable_main) or planner_control is None):
        raise ValueError('Workflow tools are restricted to the read-only main planner')
    if harness not in ('codex', 'claude-code', 'opencode'):
        raise ValueError('Unsupported harness')
    if not isinstance(model, str) or not model.strip():
        raise ValueError('Executor model must be a nonempty string; no default model is configured')
    for path in (workspace, output, runtime, output_schema, session_dir, public_worktrees, build_cache,
                 planner_control, planner_feedback, *git_mounts):
        if ',' in str(path):
            raise ValueError('Docker bind mount paths cannot contain commas')
    if not broker_url.startswith(('http://', 'https://')):
        raise ValueError('broker_url must be an HTTP(S) endpoint')
    command = [os.environ.get('DOCKER') or shutil.which('docker') or str(Path.home() / '.docker/bin/docker'),
               'run', '-i', '--name', container_name,
               '--platform', platform, '--user', f'{os.getuid()}:{os.getgid()}',
               '--read-only', '--cap-drop', 'ALL',
               '--security-opt', 'no-new-privileges', '--pids-limit', str(CONTAINER_POLICY['pids_limit']),
               *(['--cpuset-cpus', cpuset_cpus] if cpuset_cpus else ['--cpus', str(cpus)]), '--memory', memory,
               '--tmpfs', f'/tmp:rw,nosuid,size={CONTAINER_POLICY["tmp_size"]}',
               '--tmpfs', f'/root:rw,nosuid,size=256m,uid={os.getuid()},gid={os.getgid()},mode=0700',
               '--mount', f'type=bind,src={workspace},dst=/testbed' + (',readonly' if read_only else ''),
               '--mount', f'type=bind,src={runtime},dst=/opt/workflowarena-codex,readonly',
               '--mount', f'type=bind,src={output},dst=/worker-output',
               '--env', 'CODEX_HOME=/worker-state/.codex', '--env', 'HOME=/root',
               '--env', 'PYTHONDONTWRITEBYTECODE=1', '--env', 'GIT_CONFIG_NOSYSTEM=1',
               '--workdir', '/testbed', '--entrypoint', '/bin/sh']
    # Calibrated cpuset overrides quota; derive tool threads from that actual policy.
    threads = cpus
    if cpuset_cpus:
        cores = set()
        for part in cpuset_cpus.split(','):
            bounds = [int(v) for v in part.split('-')]
            cores.update(range(bounds[0], bounds[-1]+1))
        threads = len(cores)
    if threads < 1: raise ValueError('Worker needs a positive CPU allocation')
    for key in ('GOMAXPROCS', 'OMP_NUM_THREADS', 'OPENBLAS_NUM_THREADS'):
        command += ['--env', f'{key}={threads}']
    command += ['--env', f'WFA_BUILD_THREADS={threads}']
    if build_cache is not None:
        command += ['--mount', f'type=bind,src={build_cache},dst=/build-cache']
        # Harbor can supply a per-trial copy of the image's warmed Go cache. Do not
        # override that with the generic empty cache or grading and workers diverge.
        if read_only or not any(dst == '/root/.cache/go-build' and not readonly
                                for _, dst, readonly in CONTAINER_POLICY['mounts']):
            command += ['--env', 'GOCACHE=/build-cache/go-build']
    if output_schema is not None:
        command += ['--mount', f'type=bind,src={output_schema},dst=/worker-schema.json,readonly']
    if session_dir is not None:
        command += ['--mount', f'type=bind,src={session_dir},dst=/worker-state']
    else:
        command += ['--tmpfs', f'/worker-state:rw,nosuid,size=256m,uid={os.getuid()},gid={os.getgid()},mode=0700']
    # Optional, host-owned public model catalog for newly registered model names.
    # No effect on existing trials unless explicitly configured by their runner.
    catalog = os.environ.get('WFA_CODEX_MODEL_CATALOG') if harness == 'codex' else None
    if catalog:
        catalog = Path(catalog).resolve(strict=True)
        if ',' in str(catalog) or model not in {m.get('slug') for m in json.loads(catalog.read_text())['models']}:
            raise ValueError('Invalid model catalog or missing requested model')
        command += ['--mount', f'type=bind,src={catalog},dst=/worker-model-catalog.json,readonly']
    for path in git_mounts:
        command += ['--mount', f'type=bind,src={path},dst={path}' + (',readonly' if read_only else '')]
    for src, dst, readonly in CONTAINER_POLICY['mounts']:
        if ',' in str(src) or ',' in str(dst):
            raise ValueError('Docker bind mount paths cannot contain commas')
        command += ['--mount', f'type=bind,src={src},dst={dst}' + (',readonly' if readonly or read_only else '')]
    if public_worktrees is not None:
        command += ['--mount', f'type=bind,src={public_worktrees},dst={public_worktrees},readonly']
    for directory, readonly in ((planner_control, False), (planner_feedback, True)):
        if directory is not None:
            directory = Path(directory).resolve()
            source = Path(workspace).resolve()
            if directory.is_relative_to(source) or source.is_relative_to(directory):
                raise ValueError('Planner control/feedback must be separate from business source')
            command += ['--mount', f'type=bind,src={directory},dst={directory}' + (',readonly' if readonly else '')]
    if network:
        command += ['--network', network]
        # Host resolv.conf has search *.cluster.local + ndots:5. On the --internal relay network the real codex
        # binary stalls ~5s on the search-domain candidates and never tries the bare relay name. An empty
        # search list makes the bare name the only candidate.
        command += ['--dns-search', '.']
        # Docker injects the client's proxies.default into every container, overriding the
        # host environment. On the internal relay network those proxies are unreachable, so
        # the harness fails with ENETUNREACH before the broker ever sees a request.
        command += ['--env', 'http_proxy=', '--env', 'https_proxy=', '--env', 'all_proxy=',
                    '--env', 'HTTP_PROXY=', '--env', 'HTTPS_PROXY=', '--env', 'ALL_PROXY=',
                    '--env', 'no_proxy=', '--env', 'NO_PROXY=']
    # Preserve image-defined dependency locations and activate benchmark testbed.
    bootstrap = '''
set -e
if [ ! -d /testbed ] || [ ! -f /testbed/instruction.md ]; then
  echo 'WORKFLOWARENA_INFRA_ERROR: worker workspace /testbed or instruction.md is missing' >&2
  exit 97
fi
mkdir -p "$CODEX_HOME" "${TMPDIR:-/tmp}"
# Preserve all image flags; the last -p controls compilation concurrency.
export GOFLAGS="${GOFLAGS:-} -p=$WFA_BUILD_THREADS"
for root in /opt/miniconda3 /opt/conda /root/miniconda3 /root/anaconda3; do
  if [ -f "$root/etc/profile.d/conda.sh" ]; then
    . "$root/etc/profile.d/conda.sh"
    conda activate testbed >/dev/null 2>&1 || true
    break
  fi
done
export PATH="/opt/workflowarena-codex/bin:/opt/workflowarena-codex/codex-path:$PATH"
if command -v git >/dev/null 2>&1; then git config --global --add safe.directory /testbed; fi
exec "$@"
'''
    command += [image, '-c', bootstrap, 'workflowarena-worker',
                '/opt/workflowarena-codex/bin/codex', '-a', 'never', 'exec',
                *(['resume'] if resume_id else []),
                '--ignore-user-config', '--skip-git-repo-check',
                '--json', '--dangerously-bypass-approvals-and-sandbox',
                *([] if resume_id else ['--color', 'never', '-C', '/testbed']), '-m', model,
                '-c', 'model_reasoning_effort=' + json.dumps(effort),
                '-c', 'model_provider="workflowarena_broker"',
                '-c', 'model_providers.workflowarena_broker.name="WorkflowArena broker"',
                '-c', 'model_providers.workflowarena_broker.base_url=' + json.dumps(broker_url),
                '-c', 'model_providers.workflowarena_broker.wire_api="responses"',
                '-c', 'model_providers.workflowarena_broker.requires_openai_auth=false',
                '-c', 'model_providers.workflowarena_broker.supports_websockets=false',
                '-c', 'web_search="disabled"', '-c', 'project_doc_max_bytes=0',
                '-c', 'features.skip_host_skill_discovery=true',
                '-c', 'suppress_unstable_features_warning=true',
                '-c', 'features.enable_request_compression=false']
    if catalog:
        command += ['-c', 'model_catalog_json="/worker-model-catalog.json"']
    stream_idle_ms = os.environ.get('WFA_CODEX_STREAM_IDLE_TIMEOUT_MS') if harness == 'codex' else None
    if stream_idle_ms is not None:
        if not stream_idle_ms.isdecimal() or int(stream_idle_ms) <= 0:
            raise ValueError('WFA_CODEX_STREAM_IDLE_TIMEOUT_MS must be a positive integer')
        # Atomic brokers buffer real SSE events; comment heartbeats do not reset
        # Codex's parsed-event idle timer. The host still enforces the trial deadline.
        command += ['-c', 'model_providers.workflowarena_broker.stream_idle_timeout_ms=' + str(int(stream_idle_ms))]
    if system_prompt:
        command += ['-c', 'developer_instructions=' + json.dumps(system_prompt)]
    if provider_retries is not None:
        if isinstance(provider_retries, bool) or not isinstance(provider_retries, int) or provider_retries < 0:
            raise ValueError('provider_retries must be a non-negative integer or None')
        command += ['-c', f'model_providers.workflowarena_broker.request_max_retries={provider_retries}',
                    '-c', f'model_providers.workflowarena_broker.stream_max_retries={provider_retries}']
    command += codex_feature_options()
    if workflow_mcp_url:
        command += ['-c', 'mcp_servers.workflowarena.url='+json.dumps(workflow_mcp_url),
                    '-c', 'mcp_servers.workflowarena.required=true',
                    '-c', 'mcp_servers.workflowarena.tool_timeout_sec=60']
    if output_schema is not None:
        command += ['--output-schema', '/worker-schema.json']
    command += ['-o', '/worker-output/final.txt', *([resume_id] if resume_id else []), '-']
    if harness == 'claude-code':
        # Keep the same mounts/network/resource boundary; replace only the CLI.
        cli_start = command.index('/opt/workflowarena-codex/bin/codex')
        command = command[:cli_start] + claude_command(
            '/opt/workflowarena-codex/claude', model, effort,
            resume_id=resume_id, schema=schema, read_only=read_only and planner_control is None, workflow_mcp_url=workflow_mcp_url,
            system_prompt=system_prompt)
        image_index = command.index(image)
        base_url = broker_url.rstrip('/')
        if base_url.endswith('/v1'):
            base_url = base_url[:-3]
        command[image_index:image_index] = [
            '--env', 'CLAUDE_CONFIG_DIR=/worker-state/.claude',
            '--env', 'CLAUDE_CODE_MAX_OUTPUT_TOKENS=64000',
            '--env', 'ANTHROPIC_API_KEY=workflowarena-broker-placeholder',
            '--env', 'ANTHROPIC_BASE_URL=' + base_url,
            '--env', 'CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1',
            '--env', 'CLAUDE_AGENT_SDK_DISABLE_BUILTIN_AGENTS=1',
            '--env', 'CLAUDE_CODE_ENABLE_SANDBOX=0',
            '--env', 'MAX_STRUCTURED_OUTPUT_RETRIES=' + str(structured_output_attempts),
            '--env', 'MAX_RETRIES=' + str(provider_retries if provider_retries is not None else 2)]
        if protocol_adapter:
            command[image_index:image_index] = ['--env', 'TMPDIR=/tmp', '--env', 'TMP=/tmp', '--env', 'TEMP=/tmp']
    elif harness == 'opencode':
        if system_prompt:
            raise ValueError('opencode adapter has no role-instruction channel')
        cli_start = command.index('/opt/workflowarena-codex/bin/codex')
        base_url = broker_url.rstrip('/')
        config = opencode_config(base_url, model, wire_api=wire_api or 'messages', effort=effort, read_only=read_only and planner_control is None,
                                 workflow_mcp_url=workflow_mcp_url)
        cli = opencode_command('/opt/workflowarena-codex/bin/opencode', model, resume_id=resume_id, wire_api=wire_api or 'messages', effort=effort)
        # The prompt arrives on stdin; opencode needs it as an argument and a closed stdin (it hangs otherwise).
        command = command[:cli_start] + ['sh', '-c', 'exec "$0" "$@" "$(cat)" </dev/null', *cli]
        image_index = command.index(image)
        extra = ['--env', 'XDG_CONFIG_HOME=/worker-state/.config', '--env', 'XDG_DATA_HOME=/worker-state/.local/share',
                 '--env', 'XDG_CACHE_HOME=/worker-state/.cache', '--env', 'OPENCODE_CONFIG_CONTENT=' + json.dumps(config)]
        if wire_api == 'responses':
            # Some benchmark images inherit a TMPDIR on the read-only root.
            extra += ['--env', 'TMPDIR=/tmp', '--env', 'TMP=/tmp', '--env', 'TEMP=/tmp']
        for key, value in OPENCODE_ENV.items():
            extra += ['--env', f'{key}={value}']
        command[image_index:image_index] = extra
    return command


def communicate_until_done(proc, text, timeout, cancel_event=None, poll_interval=0.5):
    """Write stdin once, while polling completion/cancellation independently.

    Repeated communicate(None) can strand a partially written large input on
    Python 3.13 when stdout/stderr are files. A dedicated writer avoids that path.
    stdout/stderr must be files or DEVNULL, never undrained PIPEs.
    """
    if cancel_event is not None and cancel_event.is_set():
        return {'timed_out': False, 'cancelled': True}
    def write_input():
        try:
            proc.stdin.write(text)
            proc.stdin.flush()
        except (BrokenPipeError, OSError, ValueError):
            pass
        finally:
            try:
                proc.stdin.close()
            except (BrokenPipeError, OSError, ValueError):
                pass
    writer = threading.Thread(target=write_input, name='worker-stdin', daemon=True)
    writer.start()
    deadline = time.monotonic() + timeout
    while True:
        if cancel_event is not None and cancel_event.is_set():
            return {'timed_out': False, 'cancelled': True}
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return {'timed_out': True, 'cancelled': False}
        try:
            proc.wait(timeout=min(poll_interval, remaining))
            writer.join(timeout=1)
            return {'timed_out': False, 'cancelled': False}
        except subprocess.TimeoutExpired:
            continue


def trial_build_cache(root, image):
    """Empty per trial, shared only by workers of the same image/toolchain.

    Go validates entries by its content/action keys and supports concurrent builds.
    No CLI home, transcripts, module downloads or cross-trial cache is mounted.
    """
    path = Path(root).resolve() / hashlib.sha256(image.encode()).hexdigest()[:20]
    (path/'go-build').mkdir(parents=True, exist_ok=True)
    return path


class ResourceSampler:
    """Sample Docker working-set usage. This is a lower bound, not cgroup peak."""
    def __init__(self, docker, name):
        self.docker, self.name = docker, name
        self.stop = threading.Event()
        self.result = {'sample_count':0,'memory_observed_max_bytes':None,'memory_peak_bytes':None,
                       'memory_peak_status':'not_observed','sampling_interval_seconds':5}
        self.thread = threading.Thread(target=self.sample,daemon=True)

    def start(self): self.thread.start()

    def sample(self):
        while not self.stop.is_set():
            try:
                row = subprocess.run([self.docker,'stats','--no-stream','--format','{{json .}}',self.name],
                                     capture_output=True,text=True,timeout=4)
                if row.returncode == 0:
                    data = json.loads(row.stdout)
                    usage = data.get('MemUsage','').split('/')[0].strip()
                    match = re.fullmatch(r'([\d.]+)\s*([KMGT]?)(?:i?B)',usage,re.I)
                    if match:
                        value = int(float(match[1])*1024**(' KMGT'.index(match[2].upper()) if match[2] else 0))
                        self.result['memory_observed_max_bytes'] = max(value,self.result['memory_observed_max_bytes'] or 0)
                        self.result['sample_count'] += 1
            except (OSError,ValueError,subprocess.TimeoutExpired): pass
            self.stop.wait(5)

    def finish(self):
        self.stop.set()
        self.thread.join(timeout=.01)
        return dict(self.result)


def finalize_container(proc, docker, name, *, terminate=False):
    """Inspect before removing; 137 alone is never proof of OOM."""
    started = time.monotonic()
    evidence = {'state':None, 'termination_reason':None, 'cleanup_errors':[],
                'memory_peak_bytes':None, 'memory_peak_status':'not_observed'}
    def run(*args):
        try:
            result = subprocess.run([docker,*args], capture_output=True, text=True, timeout=10)
            if result.returncode: evidence['cleanup_errors'].append(result.stderr[:2000])
            return result
        except (OSError, subprocess.TimeoutExpired) as error:
            evidence['cleanup_errors'].append(str(error))
    if terminate: run('kill', name)
    inspected = run('inspect', '--format', '{{json .State}}', name)
    if inspected is not None and inspected.returncode == 0:
        try: evidence['state'] = json.loads(inspected.stdout)
        except (ValueError, TypeError): evidence['cleanup_errors'].append('Invalid Docker inspect state')
    state = evidence['state'] or {}
    code = state.get('ExitCode', proc.returncode)
    evidence['host_termination_requested'] = terminate
    evidence['termination_reason'] = ('oom_killed' if state.get('OOMKilled') is True else 'host_terminated' if terminate
        else 'signal_137_unknown' if code == 137 else 'completed' if code == 0 else 'process_error')
    removed = run('rm', '-f', name)
    evidence['container_removed'] = bool(removed is not None and removed.returncode == 0)
    evidence['reservation_release_safe'] = evidence['container_removed'] or state.get('Running') is False
    try: proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill(); proc.wait(timeout=5)
    evidence['cleanup_seconds'] = time.monotonic()-started
    return evidence


def run_worker(*args, worker_session=None, **kwargs):
    if worker_session is None:
        return _run_worker(*args, **kwargs)
    from worker_sessions import lease
    with lease(worker_session) as path:
        return _run_worker(*args, persistent_session=path, **kwargs)


def _run_worker(workspace, image, prompt, schema, out_dir, read_only, broker_url,
               timeout=1800, memory='4g', cpus=2, network=None, platform='linux/amd64',
               cancel_event=None, cpuset_cpus=None, provider_retries=None, model=None,
               worker_mode='workflow', effort='high', system_prompt='', git_mounts=(), public_worktrees=None,
               structured_output_attempts=None, harness='codex', build_cache=None, resource_pool=None,
               planner_session=None, planner_control=None, planner_feedback=None, workflow_mcp_url=None,
               progress=None, public_context='', persistent_session=None, wire_api=None, protocol_adapter=None):
    """Optional named continuity; schema corrections stay within the current context."""
    if worker_mode not in ('workflow', 'single', 'planner', 'solver'):
        raise ValueError('worker_mode must be workflow, single, planner or solver')
    if worker_mode == 'planner' and not read_only:
        raise ValueError('Planner repository must be read-only')
    if worker_mode == 'solver' and (read_only or not workflow_mcp_url or planner_control is None):
        raise ValueError('Solver requires a writable workspace and workflow tools')
    main_mode = worker_mode in ('planner', 'solver')
    if workflow_mcp_url and (not main_mode or planner_control is None):
        raise ValueError('Workflow tools are restricted to the read-only main planner')
    if planner_session is not None and not main_mode:
        raise ValueError('Persistent sessions are restricted to the read-only main planner')
    if persistent_session is not None and (worker_mode != 'workflow' or harness != 'codex' or planner_session is not None):
        raise ValueError('Worker sessions require a workflow Codex worker')
    if (planner_control is not None or planner_feedback is not None) and not main_mode:
        raise ValueError('Workflow control mounts are restricted to the read-only main planner')
    attempts = structured_output_attempts if structured_output_attempts is not None else int(
        os.environ.get('MAX_STRUCTURED_OUTPUT_RETRIES', '5'))
    if isinstance(attempts, bool) or not isinstance(attempts, int) or attempts < 1:
        raise ValueError('Structured output attempt count must be positive')
    workspace, out_dir = Path(workspace).resolve(), Path(out_dir).resolve()
    if not workspace.is_dir():
        raise ValueError('Prepared task workspace does not exist')
    prepare_workspace_mountpoints(workspace, CONTAINER_POLICY.get('workspace_mountpoints', ()))
    out_dir.mkdir(parents=True, exist_ok=False)
    if harness == 'codex':
        runtime = prepare_runtime()
    elif harness == 'claude-code':
        runtime = Path(os.environ.get('WORKFLOWARENA_CLAUDE_RUNTIME', ROOT / '.vendor/claude/package')).resolve()
        if not (runtime/'claude').is_file():
            raise ValueError('Set WORKFLOWARENA_CLAUDE_RUNTIME to the pinned Linux directory containing claude')
    elif harness == 'opencode':
        runtime = ROOT / '.vendor/opencode' / OPENCODE_VERSION / 'package'
        if not (runtime/'bin/opencode').is_file():
            raise ValueError('Pinned Linux opencode runtime missing: extract opencode-linux-x64-' + OPENCODE_VERSION + '.tgz under .vendor/opencode/' + OPENCODE_VERSION)
    else:
        raise ValueError('Unsupported harness')
    contract = (
        ('Complete the task described in instruction.md in this conversation. '
         'Choose your own approach using the available environment. '
         'Do not delegate to other agents or call additional model APIs.\n\n'
         'Working directory: /testbed.\n'
         if worker_mode == 'single' else
         'You are a worker in a workflow. Complete the assigned task below. '
         'The overall task is described in instruction.md, if present.\n\n'
         'Your final response becomes the return value of this agent call. '
         'Return the requested result directly, including relevant findings, '
         'verification evidence, and unresolved issues.\n\n'
         'Working directory: /testbed.\n')
        + ('The workspace is read-only. Use /tmp for temporary files.\n' if read_only else '')
        + ('Return a JSON object matching this schema:\n' + json.dumps(schema, ensure_ascii=False)
           if schema is not None else '')
        + '\n\n' + public_context + '\n\n' + prompt)
    if main_mode:
        contract = prompt
    (out_dir / 'prompt.txt').write_text(contract)
    if system_prompt: (out_dir/'role-instructions.txt').write_text(system_prompt)
    if schema is not None:
        save(out_dir / 'schema.json', schema)
    begin = time.monotonic()
    records, audit = [], {'turn_completed': False, 'usage': {}, 'errors': [],
                         'tool_events': [], 'malformed_jsonl_lines': 0, 'resolved_models': []}
    result, error, accepted = None, None, False
    timed_out = cancelled = False
    session_id = None
    admission = None
    resumed_from = None
    cumulative_usage = {}
    from worker_sessions import enabled as sessions_enabled, usage_delta
    track_cumulative = harness == 'codex' and (persistent_session is not None or
                                              (planner_session is not None and (worker_mode == 'solver' or sessions_enabled())))
    if persistent_session is not None:
        persistent_session = Path(persistent_session).resolve()
        if persistent_session.is_relative_to(workspace) or workspace.is_relative_to(persistent_session):
            raise ValueError('Worker session must be outside the public repository')
        identity = {'model':model, 'harness':harness, 'effort':effort, 'image':image,
                    'workspace':str(workspace), 'read_only':read_only,
                    'system_prompt':system_prompt}
        saved = persistent_session/'session.json'
        if saved.exists():
            prior = json.loads(saved.read_text())
            if prior.get('identity') != identity:
                raise ValueError('Worker session identity or tool policy changed')
            if prior.get('status') != 'ready' or not prior.get('session_id'):
                raise ValueError('Worker session did not finish safely; use a new sessionKey')
            session_id = resumed_from = prior['session_id']
            cumulative_usage = prior.get('last_usage', {})
        save(saved, {'identity':identity, 'session_id':session_id, 'status':'running'})
        (persistent_session/'runtime').mkdir(exist_ok=True)
        if resumed_from:
            contract = ('Continue this worker conversation. Check current workspace files before relying '
                        'on earlier observations; other workers may have changed them.\n\n' + contract)
            (out_dir/'prompt.txt').write_text(contract)
    if planner_session is not None:
        planner_session = Path(planner_session).resolve()
        if planner_session.is_relative_to(workspace) or workspace.is_relative_to(planner_session):
            raise ValueError('Planner session must be outside the public repository')
        planner_session.mkdir(parents=True, exist_ok=True)
        identity = {'model':model, 'harness':harness, 'effort':effort, 'image':image}
        if harness == 'opencode' and wire_api == 'responses':
            identity['wire_api'] = wire_api
        if protocol_adapter:
            identity['protocol_adapter'] = protocol_adapter
        if worker_mode == 'solver': identity['main_mode'] = 'writable-workflow-tool-v1'
        saved = planner_session/'session.json'
        if saved.exists():
            prior = json.loads(saved.read_text())
            if prior['identity'] != identity or not prior.get('session_id'):
                raise ValueError('Planner session identity mismatch or missing continuation ID')
            session_id = prior['session_id']
            if track_cumulative:
                cumulative_usage = prior.get('last_usage', {})
        (planner_session/'runtime').mkdir(exist_ok=True)
    persistent_root = planner_session if planner_session is not None else persistent_session
    session_context = (nullcontext(str(persistent_root/'runtime')) if persistent_root is not None
                       else tempfile.TemporaryDirectory(prefix='worker-state-', dir=out_dir))
    with session_context as session_dir:
        # Claude performs its schema corrections natively within one session.
        # Do not multiply native attempts by another adapter retry loop.
        for attempt in range(1, (attempts if schema is not None and harness in ('codex', 'opencode') else 1) + 1):
            attempt_begin = time.monotonic()
            folder = out_dir / f'attempt-{attempt:03d}'
            folder.mkdir()
            name = 'workflowarena-worker-' + uuid.uuid4().hex[:16]
            proc = None
            cleanup_errors = []
            termination = None
            model_end = None
            with tempfile.TemporaryDirectory(prefix='worker-output-', dir=folder) as temporary:
                command = build_command(workspace, image, Path(temporary), runtime, broker_url,
                    read_only, name, memory, cpus, network, platform, cpuset_cpus,
                    provider_retries, model, out_dir / 'schema.json' if native_schema_compatible(schema) else None,
                    Path(session_dir), session_id, effort, git_mounts, public_worktrees, harness, schema, attempts, build_cache,
                    planner_control, planner_feedback, workflow_mcp_url, system_prompt,
                    writable_main=worker_mode == 'solver', wire_api=wire_api, protocol_adapter=protocol_adapter)
                save(folder / 'command.json', command)
                environment = os.environ.copy()
                environment['PATH'] = '/Applications/Docker.app/Contents/Resources/bin:' + environment.get('PATH', '')
                with (folder / 'events.jsonl').open('w') as stdout, (folder / 'stderr.log').open('w') as stderr:
                    if cancel_event is not None and cancel_event.is_set():
                        cancelled = True
                    elif time.monotonic() - begin >= timeout:
                        timed_out = True
                    else:
                        from resource_pool import memory_bytes
                        allocated_cpus = cpus
                        if cpuset_cpus:
                            cores = set()
                            for part in cpuset_cpus.split(','):
                                bounds = [int(v) for v in part.split('-')]
                                cores.update(range(bounds[0],bounds[-1]+1))
                            allocated_cpus = len(cores)
                        lease = (resource_pool.lease(allocated_cpus,memory_bytes(memory),
                            deadline=begin+timeout,cancelled=cancel_event,container_name=name) if resource_pool else nullcontext(None))
                        try:
                            with lease as admission:
                                sampler = None
                                monitor = None
                                try:
                                    proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=stdout,
                                                            stderr=stderr, text=True, env=environment)
                                    sampler = ResourceSampler(command[0], name)
                                    sampler.start()
                                    if progress:
                                        from workflow_observation import PublicProgress
                                        monitor = PublicProgress(folder/"events.jsonl", progress, (model, broker_url),
                                                                 transcript=worker_mode == 'workflow')
                                        monitor.start()
                                    outcome = communicate_until_done(proc, contract, max(0,timeout-(time.monotonic()-begin)), cancel_event)
                                    timed_out, cancelled = outcome['timed_out'], outcome['cancelled']
                                    model_end = time.monotonic()-begin
                                finally:
                                    if proc is not None:
                                        termination = finalize_container(proc, command[0], name,
                                            terminate=timed_out or cancelled or proc.poll() is None)
                                        if admission is not None:
                                            admission['release_safe'] = termination.get('reservation_release_safe',False)
                                        if sampler: termination.update(sampler.finish())
                                        if monitor: monitor.finish()
                                        save(folder/'container.json', termination)
                                        cleanup_errors = termination['cleanup_errors']
                        except TimeoutError:
                            timed_out = True
                        except InterruptedError:
                            cancelled = True
                raw = Path(temporary) / 'final.txt'
                if raw.is_file() and not raw.is_symlink():
                    shutil.copyfile(raw, folder / 'final.txt')
            current = {'claude-code': audit_claude_events, 'opencode': audit_opencode_events}.get(harness, audit_events)(folder / 'events.jsonl')
            if harness in ('claude-code', 'opencode') and current.get('final_text') is not None:
                (folder/'final.txt').write_text(current['final_text'])
            session_id = current.get('thread_id') or session_id
            if track_cumulative and current.get('turn_completed'):
                native_usage = current['usage']
                current['usage'] = usage_delta(native_usage, cumulative_usage)
                cumulative_usage = native_usage
            for key, value in current['usage'].items():
                if type(value) in (int, float):
                    audit['usage'][key] = audit['usage'].get(key, 0) + value
            audit['errors'].extend(current['errors'])
            audit['tool_events'].extend(current['tool_events'])
            audit['malformed_jsonl_lines'] += current['malformed_jsonl_lines']
            audit['turn_completed'] = current['turn_completed']
            audit['resolved_models'] = sorted(set(audit['resolved_models']) | set(current.get('resolved_models') or []))
            validation = {'valid': False, 'errors': [{'message': 'Missing final output'}]}
            if (folder / 'final.txt').exists():
                raw_text = (folder / 'final.txt').read_text()
                try:
                    result = json.loads(raw_text) if schema is not None else raw_text
                    validation = validate_result(result, schema) if schema is not None else {'valid': True, 'errors': []}
                except (ValueError, UnicodeError) as exc:
                    validation = {'valid': False, 'errors': [{'message': str(exc)}]}
            transport_ok = bool(proc is not None and proc.returncode == 0 and not timed_out and not cancelled
                                and current['turn_completed'] and current['malformed_jsonl_lines'] == 0)
            accepted = transport_ok and validation['valid']
            records.append({'attempt': attempt, 'seconds':time.monotonic()-attempt_begin,
                            'usage':current['usage'], 'exit_code': proc.returncode if proc else None,
                            'container_name': name, 'cleanup_errors': cleanup_errors, 'validation': validation,
                            'container':termination,'process_end_seconds':model_end,'resource_admission':admission,
                            'usage_complete':bool(current['turn_completed'] and current['usage'])})
            if accepted or not transport_ok:
                break
            error = 'Structured output validation failed: ' + json.dumps(validation['errors'])
            if schema is None or not session_id:
                break
            # Correct the report in the SAME conversation; do not rerun task side effects.
            contract = ('Your response did not match the requested output schema. '
                        'Return a corrected response using the work and evidence already '
                        'available in this conversation. This retry is for the response '
                        'format; completed task work does not need to be repeated.\n\n'
                        'Validation error:\n' + error + '\n\nRequired schema:\n' + json.dumps(schema))
    schema_failure = bool(not accepted and not timed_out and not cancelled and
                          ((transport_ok and not validation['valid']) or current.get('schema_error')))
    workspace_error = any(r.get('exit_code') == 97 for r in records)
    record = {'requested_model': model,
              'resolved_model': (audit['resolved_models'][0] if len(audit['resolved_models']) == 1
                                 else None), 'resolved_models': audit['resolved_models'],
              'worker_mode': worker_mode,
              'harness': harness, 'harness_version': {'codex': CODEX_VERSION, 'claude-code': CLAUDE_VERSION, 'opencode': OPENCODE_VERSION}[harness],
              'reasoning_effort': effort,
              'protocol_adapter': protocol_adapter,
              'wire_api': wire_api or ('responses' if harness == 'codex' else 'messages'),
              'role_prompt_sha256':hashlib.sha256(system_prompt.encode()).hexdigest(),
              'usage_convention': 'responses-input-includes-cache' if harness == 'codex' else 'messages-input-excludes-cache',
              'image': image, 'platform': platform, 'read_only': read_only,
              'provider_retries': provider_retries, 'structured_output_attempts':attempts,
              'adapter_schema_retries':max(0,len(records)-1),
              'adapter_schema_retry_seconds':sum(r['seconds'] for r in records[1:]),
              'native_schema_retry_accounting':'included-in-native-usage-and-wall-time' if harness=='claude-code' else None,
              'output_protocol': 'native-schema' if schema is not None and (harness=='claude-code' or (harness=='codex' and native_schema_compatible(schema))) else 'local-schema' if schema is not None else 'text',
              'build_cache':str(build_cache) if build_cache else None,
              'resource_policy':{'cpus':cpus,'cpuset_cpus':cpuset_cpus,'memory':memory},
              'usage_complete':all(r.get('usage_complete', False) for r in records),
              'network': network, 'seconds': round(time.monotonic()-begin, 3), 'attempts': records,
              'container_started': any(r['exit_code'] is not None for r in records),
              'timed_out': timed_out, 'cancelled_after_workflow_end': cancelled,
              'audit': audit, 'validation': validation, 'monetary_cost': None,
              'accepted': accepted, 'result': result if accepted else None,
              'failure_kind': (None if accepted else 'infrastructure' if workspace_error
                               else 'schema' if schema_failure else 'terminal'),
              'error': None if accepted else error or ('Worker workspace preflight failed' if workspace_error
                                  else 'Worker timed out' if timed_out else 'Worker stopped or failed'),
              'prompt_sha256': hashlib.sha256((out_dir / 'prompt.txt').read_bytes()).hexdigest()}
    if planner_session is not None:
        if accepted and not session_id:
            record.update(accepted=False, result=None, failure_kind='terminal',
                          error='Planner harness did not return a continuation session ID')
        save(planner_session/'session.json', {'identity':identity, 'session_id':session_id,
                                             **({'last_usage':cumulative_usage} if track_cumulative else {})})
        record['session_id'] = session_id
    if persistent_session is not None:
        if accepted and (not session_id or (resumed_from and session_id != resumed_from)):
            record.update(accepted=False, result=None, failure_kind='terminal',
                          error='Worker harness did not preserve the continuation session ID')
        safe = record['accepted'] and all(not r.get('cleanup_errors') and
            (r.get('container') or {}).get('reservation_release_safe') is not False for r in records)
        save(persistent_session/'session.json', {'identity':identity, 'session_id':session_id,
                                               'last_usage':cumulative_usage,
                                               'status':'ready' if safe else 'failed'})
        record.update(session_id=session_id, resumed_from_session_id=resumed_from,
                      worker_session_reused=resumed_from is not None)
    if track_cumulative:
        record['native_cumulative_usage'] = cumulative_usage
        record['usage_accounting'] = 'native-session-cumulative-delta-v1'
    save(out_dir / 'worker.json', record)
    return record


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--request', type=Path, help='Trusted host JSON request; otherwise stdin')
    args = parser.parse_args()
    request = json.loads(args.request.read_text() if args.request else __import__('sys').stdin.read())
    print(json.dumps(run_worker(**request), ensure_ascii=False))


if __name__ == '__main__':
    main()
