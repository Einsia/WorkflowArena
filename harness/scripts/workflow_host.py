"""Workflow invocation/session host; model and benchmark policy stay outside JS semantics."""
import hashlib
import json
import os
from pathlib import Path
import queue
import re
import shutil
import subprocess
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, Executor, Future

from agent_worker import run_worker, trial_build_cache
from agent_profile import AgentProfile

ROOT = Path(__file__).resolve().parents[1]
DOCKER = os.environ.get('DOCKER') or shutil.which('docker') or str(Path.home()/'.docker/bin/docker')


def save(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + '.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n')
    temporary.replace(path)


def read_script(path, root):
    root = Path(root).resolve()
    path = (root / path).resolve()
    if not path.is_relative_to(root):
        raise ValueError('Workflow script is outside the allowed script root')
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        parts = path.relative_to(root).parts
        for part in parts[:-1]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        source_fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        with os.fdopen(source_fd, 'r') as stream:
            import stat
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError('Workflow script must be a regular file')
            return stream.read()
    except (OSError, IndexError) as error:
        raise ValueError('Workflow script is missing or has an unsafe path') from error
    finally: os.close(fd)


def resolve_invocation(invocation, script_root, registry=None):
    """scriptPath wins over inline script and name, as in WorkflowInput."""
    registry = registry or {}
    for key in ('script', 'scriptPath', 'name', 'title', 'description', 'resumeFromRunId'):
        if key in invocation and not isinstance(invocation[key], str):
            raise ValueError(key+' must be a string')
    if 'script' in invocation and len(invocation['script'].encode('utf-16-le'))//2 > 524288:
        raise ValueError('Inline workflow script exceeds the official 524288 character limit')
    if invocation.get('scriptPath'):
        return read_script(invocation['scriptPath'], script_root)
    if 'script' in invocation:
        if not isinstance(invocation['script'], str):
            raise ValueError('script must be a string')
        return invocation['script']
    name = invocation.get('name')
    if name in registry:
        return registry[name]
    raise ValueError('Expected scriptPath, script, or a registered workflow name')


def registered_workflows(script_root):
    registry = {}
    for path in sorted((Path(script_root)/'.claude/workflows').glob('*.js')):
        content = read_script(str(path.resolve()), script_root)
        parsed = subprocess.run([shutil.which('node') or 'node',
            str(ROOT/'tools/workflow-generator/validate.mjs'), str(path.resolve())],
            capture_output=True, text=True, timeout=10)
        if parsed.returncode: continue
        metadata = json.loads(parsed.stdout)['meta']
        registry[metadata['name']] = content
    return registry


def available_cpus(cgroup_root=Path('/sys/fs/cgroup')):
    """Respect affinity and Linux CPU quota, including visible parent cgroups."""
    import math
    count = len(os.sched_getaffinity(0)) if hasattr(os, 'sched_getaffinity') else (os.cpu_count() or 1)
    root = Path(cgroup_root)
    directories = [root, root/'cpu']
    try:
        for line in Path('/proc/self/cgroup').read_text().splitlines():
            _, controllers, relative = line.split(':',2)
            if not controllers or 'cpu' in controllers.split(','):
                base = root if not controllers else root/'cpu'
                leaf = (base/relative.lstrip('/')).resolve()
                if leaf.is_relative_to(base.resolve()):
                    directories += [leaf, *[x for x in leaf.parents if x.is_relative_to(base.resolve())]]
    except (OSError,ValueError): pass
    for directory in directories:
        try:
            maximum = directory/'cpu.max'
            if maximum.exists(): quota, period = maximum.read_text().split()
            else:
                quota = (directory/'cpu.cfs_quota_us').read_text().strip()
                period = (directory/'cpu.cfs_period_us').read_text().strip()
            if quota != 'max' and float(quota)>0 and float(period)>0:
                count = min(count, max(1, math.ceil(float(quota)/float(period))))
        except (OSError, ValueError): pass
    return count


def concurrency_limit(value=None):
    value = value if value is not None else os.environ.get('CLAUDE_CODE_WORKFLOW_MAX_CONCURRENT_AGENTS')
    if value == 'unlimited':
        return 'unlimited'
    if value is None:
        cpus = available_cpus()
        return max(1, min(16, cpus - 2))
    if isinstance(value, bool) or not str(value).isdigit() or not 1 <= int(value) <= 256:
        raise ValueError('Concurrency must be an integer from 1 to 256')
    return int(value)


class UnboundedThreadExecutor(Executor):
    """Dispatch each ready worker without an artificial thread-pool queue."""
    def __init__(self):
        self.threads = []
        self.lock = threading.Lock()
        self.closed = False

    def submit(self, fn, /, *args, **kwargs):
        future = Future()
        def invoke():
            if not future.set_running_or_notify_cancel():
                return
            try:
                result = fn(*args, **kwargs)
            except BaseException as error:
                future.set_exception(error)
            else:
                future.set_result(result)
        with self.lock:
            if self.closed:
                raise RuntimeError('Executor is shut down')
            thread = threading.Thread(target=invoke)
            self.threads.append((thread, future))
            thread.start()
        return future

    def shutdown(self, wait=True, *, cancel_futures=False):
        with self.lock:
            self.closed = True
            threads = list(self.threads)
        for thread, future in threads:
            if cancel_futures:
                future.cancel()
            if wait:
                thread.join()


def consume_runtime_events(events, pool, worker, trace, state, cancelled, deadline, checkpoint=None, source_request=None, control=None):
    try:
        while True:
            remaining = deadline-time.monotonic()
            if control and control.cancelled.is_set():
                state['error'] = 'Workflow stopped'
                break
            if remaining <= 0:
                state['error'] = 'Trial deadline exceeded'
                break
            try:
                event = events.get(timeout=min(remaining, .2 if control else 10))
            except queue.Empty:
                continue
            trace(event)
            if event['type'] == 'agent':
                if not re.fullmatch(r'agent-[0-9]{4}', str(event.get('id', ''))) or not isinstance(event.get('prompt'), str) or not isinstance(event.get('options'), dict):
                    raise ValueError('Malformed agent request')
                if control: control.register(event['id'])
                pool.submit(worker, event)
            elif event['type'] == 'workflow_source':
                if not source_request:
                    raise ValueError('Workflow source resolver is unavailable')
                source_request(event)
            elif event['type'] == 'policy_violation':
                state.setdefault('policy_violations', []).append(event.get('error'))
            elif event['type'] == 'checkpoint':
                if checkpoint:
                    checkpoint(event)
            elif event['type'] == 'result':
                state.update(result=event.get('result'), completed=True, stats=event.get('stats'))
                break
            elif event['type'] in {'error', 'eof'}:
                state['error'] = event.get('error') or 'Runtime exited before final result'
                break
    finally:
        cancelled.set()
        if control:
            with control.condition:
                control.shutdown.set()
                control.condition.notify_all()


def apply_checkpoint(state, event):
    if 'calls' in event:  # Read historical snapshots without rewriting them.
        state['calls'] = event['calls']
    else:
        index = event['index']
        if type(index) is not int or not 0 <= index < 1000:
            raise ValueError('Invalid checkpoint index')
        while len(state['calls']) <= index: state['calls'].append(None)
        state['calls'][index] = event['call']
    state['spent'] = event['spent']


def load_checkpoint(path):
    state = json.loads(Path(path).read_text())
    journal = Path(path).with_name('journal.jsonl')
    if journal.exists():
        with journal.open() as source:
            for line in source:
                if not line.endswith('\n'): break  # Interrupted final append is not committed.
                apply_checkpoint(state,json.loads(line))
    return state


def other_worktrees(root, own):
    # Mention retained public worktrees only when some exist besides the worker's own.
    return [g.parent for pattern in ('*/.git', '*/*/.git') for g in Path(root).glob(pattern)
            if g.parent.resolve() != Path(own).resolve()]


def prepare_worktree(workspace, root, ident):
    path = root / ident
    branch = 'workflow/' + root.parent.name + '/' + ident
    subprocess.run(['git', 'worktree', 'add', '-b', branch, str(path), 'HEAD'],
                   cwd=workspace, check=True, capture_output=True)
    # Snapshot current public source, including uncommitted foundation work.
    # No main-tree commit/index mutation; active shared writers must still be
    # coordinated by workflow dependencies, not a hidden global write lock.
    try:
        patch = subprocess.check_output(['git','diff','HEAD','--binary'],cwd=workspace)
        if patch:
            subprocess.run(['git','apply','--binary','--whitespace=nowarn','-'],
                           input=patch,cwd=path,check=True,capture_output=True)
        names = subprocess.check_output(['git','ls-files','--others','--exclude-standard','-z'],cwd=workspace)
        for name in names.decode().split('\0'):
            if not name: continue
            source, destination = workspace/name, path/name
            destination.parent.mkdir(parents=True,exist_ok=True)
            if not destination.parent.resolve().is_relative_to(path.resolve()):
                raise ValueError('Untracked source path traverses an external symlink')
            if source.is_symlink(): destination.symlink_to(os.readlink(source))
            elif source.is_file(): shutil.copy2(source,destination)
        instruction = workspace/'instruction.md'
        if instruction.is_file() and not instruction.is_symlink():
            (path/'instruction.md').unlink(missing_ok=True)
            shutil.copyfile(instruction,path/'instruction.md')
    except BaseException:
        # Setup has not dispatched a worker; this tree has no worker progress.
        discard_worktree(workspace,path,branch)
        raise
    return path, branch


def finish_worktree(workspace, path, branch, original_head):
    changed = subprocess.check_output(['git','status','--porcelain','--untracked-files=all',
                                      '--','.',':(exclude)instruction.md'], cwd=path, text=True).strip()
    head = subprocess.check_output(['git','rev-parse','HEAD'], cwd=path, text=True).strip()
    if not changed and head == original_head:
        (path/'instruction.md').unlink(missing_ok=True)
        subprocess.run(['git','worktree','remove',str(path)], cwd=workspace, check=True, capture_output=True)
        subprocess.run(['git','branch','-d',branch], cwd=workspace, check=True, capture_output=True)
        return {'path':None,'branch':None,'changed':False}
    return {'path':str(path),'branch':branch,'changed':True,'head':head,
            'note':'Retained for explicit integration; never auto-merged.'}


def discard_worktree(workspace, path, branch):
    """Remove an incomplete setup only; never discard dispatched worker progress."""
    errors = []
    try:
        subprocess.run(['git', 'worktree', 'remove', '--force', str(path)],
                       cwd=workspace, check=True, capture_output=True)
    except (subprocess.CalledProcessError, OSError) as error:
        errors.append(str(error))
    try:
        subprocess.run(['git', 'branch', '-D', branch],
                       cwd=workspace, check=True, capture_output=True)
    except (subprocess.CalledProcessError, OSError) as error:
        errors.append(str(error))
    return errors


def run_workflow(invocation, workspace, image, output, broker, *, timeout=2400,
                 worker_timeout=None, script_root=ROOT, session_root=None, max_concurrency=None,
                 provider_retries=None, agent_types=None, token_budget=None, cpuset_cpus=None,
                 worker_profile=None, frozen=False, initial_output_tokens=0, build_cache=None,
                 script_root_alias=None, control=None, public_worktrees_root=None, shared_git_lock=None,
                 worker_sessions_root=None):
    from worker_sessions import enabled as sessions_enabled, checked_key, configuration
    session_extension = sessions_enabled()
    if session_extension and invocation.get('resumeFromRunId'):
        raise ValueError('Worker sessions profile cannot replay workflow checkpoints; launch a new workflow')
    worker_timeout = timeout if worker_timeout is None else worker_timeout
    if worker_profile is not None:
        if worker_profile.model != broker.model:
            raise ValueError('Worker profile and provider model mismatch')
        for definition in (agent_types or {}).values():
            if set(definition) - {'prompt', 'readOnly'}:
                raise ValueError('Fixed-worker agent types can only define prompt/readOnly')
    for definition in (agent_types or {}).values():
        if 'disallowedTools' in definition:
            raise ValueError('Agent types cannot define disallowedTools')
    if frozen and invocation.get('resumeFromRunId'):
        raise ValueError('Frozen main-score trials must start a fresh session')
    workspace, output = Path(workspace).resolve(), Path(output).resolve()
    output.mkdir(parents=True, exist_ok=True)
    session = Path(session_root or output/'session').resolve()
    session.mkdir(parents=True, exist_ok=True)
    build_cache = build_cache or trial_build_cache(session/'build-cache', image)
    identity = {'workspace':str(workspace),'image':image,'model':broker.model}
    if worker_profile is not None:
        identity['worker_profile'] = worker_profile.record()
    identity_path = session/'identity.json'
    if identity_path.exists() and json.loads(identity_path.read_text()) != identity:
        raise ValueError('Resume requires the same session workspace, image and model')
    save(identity_path, identity)
    lock_path = session/'active.lock'
    # A live/stale session lock is never silently stolen; operator can inspect failed cleanup.
    lock = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.write(lock, str(os.getpid()).encode()); os.close(lock)
    from workflow_tasks import TokenLedger
    ledger = control.ledger if control else TokenLedger(token_budget, initial_output_tokens)
    prior_observer = getattr(broker, 'output_token_observer', None)
    live_usage = hasattr(broker, 'output_token_observer')
    if live_usage and not control: broker.output_token_observer = ledger.add
    proc = None
    cancelled = threading.Event()
    try:
        run_id = control.run_id if control else 'wf_' + uuid.uuid4().hex
        registry = {} if frozen else registered_workflows(script_root)
        script = resolve_invocation(invocation, script_root, registry)
        resume = None
        old_id = invocation.get('resumeFromRunId')
        if old_id:
            # Read historical local checkpoints too; new IDs use native WorkflowInput syntax.
            if not isinstance(old_id, str) or not re.fullmatch(r'(?:wf_[a-z0-9-]{6,}|[a-f0-9]{32})', old_id):
                raise ValueError('Invalid resumeFromRunId')
            old_path = session/'runs'/old_id/'state.json'
            if not old_path.exists():
                raise ValueError('Nothing to resume in this session')
            resume = load_checkpoint(old_path)
        run_dir = session/'runs'/run_id
        run_dir.mkdir(parents=True)
        (run_dir/'workflow.js').write_text(script)
        (output/'workflow.js').write_text(script)
        save(output/'invocation.json', invocation)
        save(output/'run.json', {'runId':run_id,'scriptPath':str(run_dir/'workflow.js'),
             'session':str(session),'resumeFromRunId':old_id,'worker_sessions':configuration()})
        concurrency = concurrency_limit(max_concurrency)
        begin = time.monotonic()
        state = {'result':None,'error':None,'completed':False}
        workers, events = [], queue.Queue(maxsize=64)
        write_lock, trace_lock, worker_lock, git_lock = (threading.Lock() for _ in range(4))
        if shared_git_lock is not None: git_lock = shared_git_lock
        worktree_root = Path(public_worktrees_root)/session.name if public_worktrees_root else session/'worktrees'
        worktree_root.mkdir(parents=True, exist_ok=True)
        visible_worktrees = Path(public_worktrees_root) if public_worktrees_root else worktree_root
        common_git = Path(subprocess.check_output(['git','rev-parse','--git-common-dir'],cwd=workspace,text=True).strip())
        common_git = (workspace/common_git).resolve()
        initial_head = subprocess.check_output(['git','rev-parse','HEAD'],cwd=workspace,text=True).strip()
        name = 'wfa-control-' + run_id[:12]
        command = [DOCKER,'run','-i','--name',name,'--network','none','--read-only',
            '--cap-drop','ALL','--security-opt','no-new-privileges','--pids-limit','64',
            '--memory','256m','--cpus','1','--user','65534:65534',
            '--mount',f'type=bind,src={ROOT / "tools"},dst=/app/tools,readonly',
            os.environ.get('WORKFLOWARENA_NODE_IMAGE','node:22-bookworm-slim'),'node','/app/tools/workflow-runtime/runtime.mjs']
        stderr = (output/'runtime.stderr.log').open('w')
        proc = subprocess.Popen(command,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=stderr,text=True,bufsize=1)
        def trace(event):
            with trace_lock, (output/'trace.jsonl').open('a') as stream:
                stream.write(json.dumps({'elapsed':round(time.monotonic()-begin,3),**event},ensure_ascii=False)+'\n')
            if control: control.emit(event)
        def send(event):
            with write_lock:
                if not cancelled.is_set() and proc.poll() is None:
                    try:
                        proc.stdin.write(json.dumps(event,ensure_ascii=False)+'\n'); proc.stdin.flush()
                    except (BrokenPipeError,OSError):
                        cancelled.set()
        def enqueue(event):
            while not cancelled.is_set():
                try:
                    events.put(event, timeout=.1)
                    return
                except queue.Full: pass
        def reader():
            try:
                for line in proc.stdout:
                    enqueue(json.loads(line))
            except Exception as error:
                enqueue({'type':'error','error':str(error)})
            finally:
                enqueue({'type':'eof'})
        def worker_attempt(event, attempt=1, agent_cancel=None):
            ident, options = event['id'], event['options']
            path, branch, isolation = workspace, None, None
            report, dispatched = None, False
            try:
                persistent = None
                if 'sessionKey' in options:
                    if not session_extension:
                        raise ValueError('Worker sessions extension is not enabled')
                    key = checked_key(options['sessionKey'])
                    if options.get('isolation') is not None:
                        raise ValueError('sessionKey currently requires the shared workspace')
                    persistent = Path(worker_sessions_root or session/'worker-sessions')/key
                if worker_profile is not None:
                    worker_profile.check_options(options)
                model = worker_profile.model if worker_profile else (os.environ.get('CLAUDE_CODE_SUBAGENT_MODEL') or options.get('model') or broker.model)
                if model not in broker.models:
                    raise ValueError(f'Model is unavailable from the configured provider: {model}')
                kind = options.get('agentType')
                definition = (agent_types or {}).get(kind, {}) if kind else {}
                if kind and kind != 'general-purpose' and kind not in (agent_types or {}):
                    raise ValueError(f'Unknown configured agent type: {kind}')
                if options.get('isolation') == 'remote':
                    raise ValueError('Remote Claude-managed isolation is unavailable to the Codex adapter')
                if options.get('isolation') == 'worktree':
                    with git_lock:
                        path, branch = prepare_worktree(workspace,worktree_root,run_id[:8]+'-'+ident+('-'+str(attempt) if control else ''))
                remaining = timeout-(time.monotonic()-begin)
                if remaining <= 0:
                    raise TimeoutError('Trial deadline exceeded')
                budget_note = (f'Remaining task time at dispatch: {remaining:.3f} seconds.\n'
                               f'This worker call has at most {min(worker_timeout,remaining):.3f} seconds.\n\n')
                dispatched = True
                trace({'type':'worker_dispatched', 'id':ident, 'attempt':attempt,
                       'prompt':event['prompt'], 'options':options})
                report = run_worker(workspace=path,image=image,prompt=budget_note+event['prompt'],schema=options.get('schema'),
                    out_dir=output/'workers'/ident/(f'restart-{attempt:03d}') if control else output/'workers'/ident,read_only=definition.get('readOnly',False),
                    broker_url=broker.worker_url,network=broker.worker_network,
                    timeout=min(worker_timeout,remaining),memory=worker_profile.memory if worker_profile else '4g',
                    cpus=worker_profile.cpus if worker_profile else 2,cpuset_cpus=cpuset_cpus,
                    cancel_event=agent_cancel or cancelled,build_cache=build_cache,resource_pool=getattr(broker,'resource_pool',None),
                    provider_retries=0 if getattr(broker,'retry_overload',False) else (worker_profile.provider_retries if worker_profile else provider_retries),model=model,
                    harness=worker_profile.harness if worker_profile else 'codex',
                    wire_api=worker_profile.wire_api if worker_profile else 'responses',
                    protocol_adapter=worker_profile.protocol_adapter if worker_profile else None,
                    structured_output_attempts=worker_profile.structured_output_attempts if worker_profile else None,
                    effort=worker_profile.effort if worker_profile else (options.get('effort',definition.get('effort','high'))),
                    system_prompt=definition.get('prompt',''),
                    progress=lambda e: trace({'type':'worker_progress','id':ident,'attempt':attempt,**e}),
                    # Source locations are task data, not role instructions.
                    public_context=
                        (f'Public worktrees for this trial can be inspected read-only at {visible_worktrees}. '
                         'They contain source changes, not agent conversations. Integrate required changes explicitly. '
                         if other_worktrees(visible_worktrees, path) else '') +
                        (f'Your /testbed is an isolated worktree on branch {branch}, initialized from current public source at dispatch; edits do not change the main repository. '
                         'Return enough detail for a later agent to locate and integrate your changes. ' if branch else ''),
                    # Mount only public source trees, never the surrounding
                    # session (which contains prompts and worker transcripts).
                    # Absolute Git admin paths are needed when inspecting them.
                    git_mounts=(common_git,), public_worktrees=visible_worktrees,
                    **({'worker_session':persistent} if persistent is not None else {}))
                if branch:
                    with git_lock:
                        isolation = finish_worktree(workspace,path,branch,initial_head)
                        isolation['accepted'] = bool(report.get('accepted'))
                        isolation['initial_state'] = 'public-source-at-dispatch'
                        save(worktree_root/(path.name+'.json'),isolation)
                record = {'id':ident,'label':options.get('label'),'phase':options.get('phase'),
                          'report':report,'isolation':isolation, 'attempt':attempt}
                if persistent is not None:
                    record['sessionKey'] = options['sessionKey']
                with worker_lock:
                    workers.append(record)
                trace({'type':'worker_finished',**record})
                return report
            except Exception as error:
                cleanup_errors = ['Worker cleanup unverified after host exception'] if dispatched and report is None else []
                previous_report = report or {}
                if branch:
                    with git_lock:
                        # Preserve even on host/transport exceptions; inspect failures must not delete evidence.
                        isolation = {'path':str(path),'branch':branch,'accepted':False,
                                     'note':'Worker failed; partial source retained for explicit recovery.'}
                        save(worktree_root/(path.name+'.json'),isolation)
                report = {'accepted':False,'result':None,'error':str(error),'failure_kind':'terminal',
                          'audit':{**previous_report.get('audit',{}),'usage':previous_report.get('audit',{}).get('usage',{}),
                                   'errors':[str(error)],'turn_completed':False},
                          'attempts':previous_report.get('attempts',[]),
                          'cleanup_errors':[*previous_report.get('cleanup_errors',[]),*cleanup_errors]}
                with worker_lock:
                    workers.append({'id':ident,'phase':options.get('phase'),'report':report,'isolation':isolation, 'attempt':attempt})
                trace({'type':'worker_error','id':ident,'attempt':attempt,'error':str(error)})
                return report
        def worker(event):
            from workflow_tasks import CombinedCancel
            ident, attempt = event['id'], 0
            while True:
                attempt += 1
                if control:
                    try:
                        control.gate(begin+timeout, ident)
                    except (InterruptedError, TimeoutError, RuntimeError) as error:
                        control.finish(ident, True, accepted=False,
                            failure_kind='timeout' if isinstance(error, TimeoutError) else 'budget')
                        send({'id':ident, 'result':None})
                        return
                    agent_cancel = CombinedCancel(cancelled, control.begin(ident))
                else:
                    if ledger.exhausted():
                        send({'id':ident,'error':'Trial token budget exceeded'})
                        return
                    agent_cancel = cancelled
                report = worker_attempt(event, attempt, agent_cancel)
                tokens = report.get('audit',{}).get('usage',{}).get('output_tokens',0)
                spent = ledger.spent if live_usage else ledger.add(tokens)
                send({'type':'budget_update','spent':spent})
                if control:
                    safe = not report.get('cleanup_errors') and all(
                        a.get('container',{}).get('reservation_release_safe') is not False
                        for a in report.get('attempts',[]) if a.get('container') is not None)
                    if not safe: control.stop()
                    if control.finish(ident, safe, accepted=report['accepted'],
                        failure_kind='timeout' if report.get('timed_out') else report.get('failure_kind'),
                        cancelled=report.get('cancelled_after_workflow_end', False)): continue
                if report.get('failure_kind') == 'schema':
                    send({'id':ident,'error':report['error']})
                else:
                    send({'id':ident,'result':report['result'] if report['accepted'] else None,
                          'outputTokens':tokens, 'totalSpent':ledger.spent})
                break
        def source_request(event):
            try:
                ref = event['ref']
                if script_root_alias and isinstance(ref, dict) and isinstance(ref.get('scriptPath'), str):
                    path = Path(ref['scriptPath'])
                    if path.is_absolute() and path.is_relative_to(script_root_alias):
                        ref = {**ref, 'scriptPath':str(path.relative_to(script_root_alias))}
                child = resolve_invocation({'name':ref} if isinstance(ref,str) else ref, script_root, registry)
                send({'id':event['id'],'result':child})
            except Exception as error:
                send({'id':event['id'],'error':str(error)})
        # The dynamic main loop may have spent more tokens after this checkpoint.
        starting_tokens = max(resume.get('spent', 0) if resume else 0, initial_output_tokens)
        ledger.add(max(0, starting_tokens-ledger.spent))
        journal = {'calls':[], 'spent':starting_tokens}
        save(run_dir/'state.json', journal)
        def checkpoint(event):
            apply_checkpoint(journal,event)
            with (run_dir/'journal.jsonl').open('a') as stream:
                stream.write(json.dumps(event,ensure_ascii=False)+'\n')
        reader_thread = threading.Thread(target=reader,daemon=True)
        reader_thread.start()
        send({'type':'start','script':script,**({'args':invocation['args']} if 'args' in invocation else {}),
              'maxConcurrency':concurrency,'resume':resume,'workflows':registry,
              'agentPolicy':{'fixedWorker':worker_profile is not None, 'frozen':frozen,
                  'workerSessions':session_extension,
                  'agentTypes':['general-purpose', *(agent_types or {}).keys()]},
              'budget':{'total':token_budget,'spent':starting_tokens}})
        budget_listener = lambda spent: send({'type':'budget_update','spent':spent})
        ledger.subscribe(budget_listener)
        budget_listener(ledger.spent)
        try:
            with (UnboundedThreadExecutor() if concurrency == 'unlimited'
                  else ThreadPoolExecutor(max_workers=concurrency)) as pool:
                consume_runtime_events(events,pool,worker,trace,state,cancelled,begin+timeout,checkpoint,source_request,control)
        finally:
            ledger.unsubscribe(budget_listener)
            cancelled.set()
            save(run_dir/'state.json', journal)
            try:
                cleanup = subprocess.run([DOCKER,'rm','-f',name],capture_output=True,timeout=20)
                state['control_cleanup'] = {'exit_code':cleanup.returncode,'stderr':cleanup.stderr.decode(errors='replace')}
                state['control_cleanup_verified'] = cleanup.returncode == 0 or b'No such container' in cleanup.stderr
            except (OSError, subprocess.TimeoutExpired) as error:
                state['control_cleanup'] = {'error':str(error)}
                state['control_cleanup_verified'] = False
            if not state['control_cleanup_verified']:
                state.update(completed=False,error='Runtime container cleanup could not be verified')
            try: proc.wait(timeout=10)
            except subprocess.TimeoutExpired: proc.kill(); proc.wait()
            reader_thread.join(timeout=2)
            proc.stdin.close()
            proc.stdout.close()
            stderr.close()
        state.update(workers=workers,run_id=run_id,seconds=round(time.monotonic()-begin,3),
                     max_concurrency=concurrency,resumed_from=old_id, observed_output_tokens=ledger.spent,
                     budget_policy='observed-output-stop-new-dispatch-v2',
                     token_overshoot=max(0,ledger.spent-token_budget) if token_budget is not None else 0)
        save(run_dir/'result.json',state)
        return state
    finally:
        cancelled.set()
        lock_path.unlink(missing_ok=True)
        if live_usage and not control: broker.output_token_observer = prior_observer
