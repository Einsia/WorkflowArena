#!/usr/bin/env python3
"""Public instruction + clean initial repository -> configured agent -> frozen JS.

Python >=3.11, Codex CLI, Node, and tools/workflow-generator npm dependencies.
No generated JavaScript is executed by this command.
"""
import argparse
import concurrent.futures
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import time
import tomllib
from datetime import datetime, timezone
from contextlib import ExitStack
from agent_profile import AgentProfile, INFORMATION_POLICY, PUBLIC_RULES
from harness_adapters import CLAUDE_VERSION, CODEX_VERSION, codex_feature_options
from benchmark_objective import DEFAULT_TRIAL_SECONDS, OBJECTIVE_ID, public_budget, budget_digest, planner_objective

ROOT = Path(__file__).resolve().parents[1]
PROMPTS = ROOT / 'prompts'


def digest(data):
    return hashlib.sha256(data if isinstance(data, bytes) else data.encode()).hexdigest()


def save(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + '\n')


def sanitize(text):
    # Keep requirements; remove direct future-history/solution pointers, not whole lines.
    text, urls = re.subn(r'''https?://github\.com/[^\s/]+/[^\s/]+/(?:pull|issues|compare|commit|releases)/[^\s<>\])"'\\]+''',
                        '[upstream history reference removed]', text)
    text, refs = re.subn(r'\(:pr:`\d+`\)|\(#\d+\)', '[upstream reference removed]', text)
    return text, {'removed_history_urls': urls, 'removed_pr_markers': refs}


def tree_digest(root):
    """Hash the exact public planner workspace, excluding VCS metadata."""
    h = hashlib.sha256()
    for path in sorted(root.rglob('*')):
        if path.is_symlink():
            from harbor_benchmark import RO_ROOT
            target = os.readlink(path)
            # Large Harbor inputs live in the image under RO_ROOT; the workspace keeps a link to them.
            if not target.startswith(RO_ROOT + '/') and not path.resolve().is_relative_to(root.resolve()):
                raise ValueError(f'Planner repository contains an external symlink: {path.relative_to(root)}')
            rel = path.relative_to(root).as_posix().encode()
            target = target.encode()
            h.update(b'L')
            h.update(len(rel).to_bytes(8, 'big'))
            h.update(rel)
            h.update(len(target).to_bytes(8, 'big'))
            h.update(target)
            continue
        if '.git' in path.parts or not path.is_file():
            continue
        rel = path.relative_to(root).as_posix().encode()
        h.update(len(rel).to_bytes(8, 'big'))
        h.update(rel)
        data = path.read_bytes()
        h.update(len(data).to_bytes(8, 'big'))
        h.update(data)
    return h.hexdigest()


def provider_overrides():
    """Reuse only connection settings, never load project/plugin/MCP configuration.

    Credentials remain in Codex's existing auth store, not in prompts or exports.
    """
    config = Path(os.environ.get('CODEX_HOME', str(Path.home() / '.codex'))) / 'config.toml'
    if not config.exists():
        return []
    cfg = tomllib.loads(config.read_text())
    name = cfg.get('model_provider')
    if not name or name not in cfg.get('model_providers', {}):
        return []
    flags = ['-c', 'model_provider=' + json.dumps(name)]
    for key in ['name', 'base_url', 'wire_api', 'supports_websockets', 'requires_openai_auth', 'env_key']:
        if key in cfg['model_providers'][name]:
            value = cfg['model_providers'][name][key]
            if key == 'supports_websockets':
                value = False
            flags += ['-c', f'model_providers.{name}.{key}=' + json.dumps(value)]
    return flags


def audit_events(path):
    usage, tools, diagnostics, malformed, completed = {}, [], [], 0, False
    thread_id = None
    for line in path.read_text().splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            malformed += 1
            continue
        if event.get('type') == 'turn.completed':
            completed = True
            for key, value in event.get('usage', {}).items():
                if isinstance(value, (int, float)):
                    usage[key] = usage.get(key, 0) + value
        if event.get('type') == 'thread.started': thread_id = event.get('thread_id')
        item = event.get('item', {})
        if item.get('type') == 'error' or event.get('type') in ['error', 'turn.failed']:
            diagnostics.append(event)
        if item and item.get('type') not in ['agent_message', 'reasoning', 'error']:
            tools.append({'event': event.get('type'), 'item_type': item.get('type'), 'id': item.get('id')})
    return {'usage': usage, 'tool_events': tools, 'diagnostics': diagnostics, 'malformed_jsonl_lines': malformed,
            'turn_completed': completed, 'thread_id':thread_id}


def load_planner_policy(args):
    """Load the shared runtime-specific definition; preserve source hashes for audit."""
    custom = getattr(args, 'planner_policy', None)
    if custom:
        return Path(custom).read_text(), {'kind': 'custom', 'path': str(custom)}
    path = PROMPTS / 'workflow-definition.md'
    if not path.exists():
        raise ValueError('Workflow definition missing')
    definition = path.read_text()
    size = getattr(args, 'workflow_size', 'unrestricted')
    sizes = {'small': 5, 'medium': 10, 'large': 50}
    if size == 'unrestricted':
        guideline = 'Workflow size is unrestricted; no size guideline applies.'
    elif size in sizes:
        guideline = (f'Workflow size guideline: {size}; aim for fewer than {sizes[size]} agents. '
                     'This is a guideline, not a hard limit; follow it unless the user requests a different scale.')
    else:
        raise ValueError('Invalid workflow size guideline')
    contract = (PROMPTS / 'workflow-contract.md').read_text()
    return definition + '\n\n' + guideline + '\n\n' + contract, {
        'kind': 'workflowarena_definition', 'version': 'workflow-definition-v1',
        'definition_sha256': digest(definition), 'path': str(path), 'workflow_size': size,
        'runtime_contract_sha256': digest(contract), 'native_main_loop': False}


def resolve_public_budget(args, task_ids):
    total = getattr(args, 'trial_timeout', None)
    registration = getattr(args, 'registration', None)
    dynamic = getattr(args, 'dynamic_workflow', None)
    if registration:
        from evaluation_registry import load
        config = load(registration)
        if config.get('benchmark_objective_id') != OBJECTIVE_ID:
            raise ValueError('Registration does not use the current public objective/budget protocol')
        for tid in task_ids:
            if not any(t['method'] == 'workflow' and t['task_id'] == tid
                       and t['workflow_sample_id'] == args.run_id for t in config['trials']):
                raise ValueError(f'Generation task/sample is not registered: {tid}/{args.run_id}')
        if total is not None and total != config['total_budget_seconds']:
            raise ValueError('--trial-timeout differs from registration')
        total = config['total_budget_seconds']
        registered_dynamic = config.get('trial_mode') == 'dynamic'
        if dynamic is not None and dynamic != registered_dynamic:
            raise ValueError('--dynamic-workflow differs from registration')
        dynamic = registered_dynamic
    args.dynamic_workflow = True if dynamic is None else dynamic
    return public_budget(DEFAULT_TRIAL_SECONDS if total is None else total, args.timeout, args.max_attempts)


def generate(task, args, overrides, version):
    tid = task['task_id']
    if not re.fullmatch(r'[A-Za-z0-9_-]+', tid):
        raise ValueError('Unsafe task ID')
    disclosed_budget = resolve_public_budget(args, [tid])
    if args.dynamic_workflow and not getattr(args, 'planner_image', None):
        raise ValueError('Dynamic workflows require an isolated planner image and persistent main session')
    out = ROOT / 'runs/workflow-generation' / args.run_id / tid
    out.mkdir(parents=True, exist_ok=False)
    original = Path(task['instruction']).read_text()
    instruction, redactions = sanitize(original)
    (out / 'instruction.original.md').write_text(original)
    (out / 'instruction.md').write_text(instruction)
    repo = Path(task['repo']).resolve()
    if not repo.is_dir():
        raise ValueError(f'Planner repository does not exist: {repo}')
    if (repo / '.git').exists():
        raise ValueError('Planner repository must be an archive-style public snapshot without .git history')
    repo_sha256 = tree_digest(repo)
    policy, policy_source = load_planner_policy(args)
    from worker_sessions import guidance as session_guidance, configuration as session_configuration
    policy += session_guidance()
    policy_source['worker_sessions'] = session_configuration()
    (out/'planner-policy.md').write_text(policy)
    header = (
        'Use the workflowarena Workflow tool to submit the first workflow '
        'as an inline JavaScript script, with optional JSON args.\n\n'
        'You may inspect the initial repository using read-only tools. '
        'In this stage, Workflow validates and saves your submission. '
        'After acceptance, end this turn. The environment will start execution.\n'
        + PUBLIC_RULES + '\n\n'
    )
    prompt = header + policy + '\n\n' + planner_objective(disclosed_budget) + '\n' + json.dumps({
        'task_id': tid, 'public_instruction': instruction,
        'planner_repository': '.', 'planner_repository_sha256': repo_sha256}, ensure_ascii=False)
    (out / 'prompt.txt').write_text(prompt)
    started = time.monotonic()
    deadline = started + args.timeout
    model = getattr(args, 'model', None)
    if not isinstance(model, str) or not model.strip():
        raise ValueError('A planner model is required (--model); there is no default model')
    harness = getattr(args, 'harness', 'codex')
    image = getattr(args, 'planner_image', None)
    profile = AgentProfile(model=model, harness=harness, effort=args.reasoning_effort, protocol_adapter=getattr(args, "protocol_adapter", None))
    attempts, feedback = [], ''
    from workflow_submission import WorkflowSubmission, PROTOCOL
    submission = WorkflowSubmission(out/'submission', deadline, args.max_attempts,
                                    node=args.node, dynamic=args.dynamic_workflow)
    control = out/'workflow-control'
    control.mkdir()
    local_session = None
    success = False
    failure_kind = 'invalid_workflow'
    print(f'{tid}: starting {model} via {harness} (clean repository read-only)', flush=True)
    with submission.expose(args.broker if image else None) as mcp_url:
        for attempt in range(1, args.max_attempts + 1):
            remaining = deadline-time.monotonic()
            if remaining <= 0:
                failure_kind = 'generation_timeout'
                break
            if len(submission.attempts) >= args.max_attempts: break
            folder = out / f'attempt-{attempt:03d}'
            folder.mkdir()
            attempts_before = len(submission.attempts)
            current_prompt = ((prompt if attempt==1 else feedback) + '\n\nInitial workflow submission: '
                + f'attempt {attempts_before+1}/{args.max_attempts}.\n'
                + f'Time remaining for initial submission: {remaining:.3f} seconds.\n')
            (folder / 'prompt.txt').write_text(current_prompt)
            raw = folder / 'submitted-workflow.js'
            events = folder / 'events.jsonl'
            stderr = folder / 'stderr.log'
            begin = time.monotonic()
            command = [args.codex, '-a', 'never', '--sandbox', 'read-only', 'exec',
                       *(['resume'] if local_session else []), '--ignore-user-config',
                       '--skip-git-repo-check', '--json',
                       *([] if local_session else ['--color', 'never', '-C', str(repo)]), '-m', model,
                       '-c', 'model_reasoning_effort=' + json.dumps(args.reasoning_effort),
                       '--enable', 'code_mode_host', '-c', 'web_search="disabled"',
                       '-c', 'project_doc_max_bytes=0', '-c', 'features.skip_host_skill_discovery=true',
                       '-c', 'suppress_unstable_features_warning=true']
            # Shell is enabled so Astra can inspect the repository. The read-only
            # sandbox is the enforcement boundary; prompts alone are not a boundary.
            command += codex_feature_options()
            command += overrides
            command += ['-c', 'mcp_servers.workflowarena.url='+json.dumps(mcp_url),
                        '-c', 'mcp_servers.workflowarena.required=true',
                        '-c', 'mcp_servers.workflowarena.tool_timeout_sec=60',
                        '-o', str(folder/'final.txt'), *([local_session] if local_session else []), '-']
            timed_out = False
            cleanup_safe = True
            if image:
                from agent_worker import run_worker
                report = run_worker(repo, image, current_prompt, None, folder/'agent', True,
                    args.broker.worker_url, timeout=remaining, network=args.broker.worker_network,
                    model=model, effort=args.reasoning_effort, harness=harness, wire_api=profile.wire_api, protocol_adapter=profile.protocol_adapter,
                    worker_mode='planner', provider_retries=profile.provider_retries,
                    planner_session=out/'main-session', planner_control=control, workflow_mcp_url=mcp_url,
                    resource_pool=getattr(args.broker,'resource_pool',None))
                proc = argparse.Namespace(returncode=0 if report['accepted'] else 1)
                timed_out = report['timed_out']
                audit = {**report['audit'], 'diagnostics':report['audit'].get('errors', [])}
                from dynamic_workflow import cleanup_verified
                cleanup_safe = cleanup_verified([report])
            else:
                if harness != 'codex':
                    raise ValueError('Local diagnostic mode supports only Codex; use an isolated planner image')
                with events.open('w') as stdout, stderr.open('w') as err:
                    proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=stdout, stderr=err,
                                            text=True, start_new_session=True)
                    try:
                        proc.communicate(current_prompt, timeout=remaining)
                    except subprocess.TimeoutExpired:
                        timed_out = True
                        os.killpg(proc.pid, signal.SIGTERM)
                        try: proc.wait(timeout=10)
                        except subprocess.TimeoutExpired:
                            os.killpg(proc.pid, signal.SIGKILL)
                            proc.wait()
                audit = audit_events(events)
                local_session = audit.get('thread_id') or local_session
            if audit['turn_completed'] and proc.returncode==0 and not timed_out:
                submission.finish_turn(attempts_before)
            validation = getattr(submission, 'validation', {'valid':False,
                'errors':[{'message':submission.last_error or 'No workflow submitted through the Workflow tool'}]})
            if submission.accepted is not None: raw.write_text(submission.accepted['script'])
            unchanged = tree_digest(repo) == repo_sha256
            success = (proc.returncode == 0 and not timed_out and time.monotonic() <= deadline and unchanged and cleanup_safe
                   and audit['turn_completed'] and audit['malformed_jsonl_lines'] == 0
                   and submission.accepted is not None and validation['valid'] and not submission.infrastructure_error)
            save(folder / 'validation.json', validation)
            if not unchanged:
                failure_kind = 'planner_write_violation'
            elif timed_out or time.monotonic() > deadline:
                failure_kind = 'generation_timeout'
            elif submission.infrastructure_error or not cleanup_safe:
                failure_kind = 'framework_error'
            elif proc.returncode != 0 or not audit['turn_completed'] or audit['malformed_jsonl_lines']:
                failure_kind = 'provider_or_harness_error'
            else:
                failure_kind = submission.failure_kind
            record = {'attempt': attempt, 'exit_code': proc.returncode, 'timed_out': timed_out,
                      'seconds': round(time.monotonic()-begin, 3), 'prompt_sha256': digest(current_prompt),
                      'audit': audit, 'repository_unchanged':unchanged,
                      'failure_kind':None if success else failure_kind,
                      'validation_valid': validation['valid'], 'accepted': success}
            record['submission_attempts'] = len(submission.attempts)-attempts_before
            save(folder / 'attempt.json', record)
            attempts.append(record)
            print(f'{tid}: attempt {attempt} {"accepted" if success else "failed"} ({record["seconds"]}s)', flush=True)
            if success or failure_kind not in ('invalid_workflow','workflow_not_submitted'):
                break
            # No local code patching. Ask the same requested model to correct its output.
            feedback = ('No accepted workflow submission exists. Call the Workflow tool with a complete inline script. '
                        'A final text answer is not a submission. Continue using the source observations in this conversation.\n'
                        +json.dumps({'submission_error':submission.last_error},ensure_ascii=False))
    usage = {}
    for item in attempts:
        for key, value in item['audit'].get('usage', {}).items():
            if type(value) in (int, float):
                usage[key] = usage.get(key, 0) + value
    metadata = {'protocol_adapter': profile.protocol_adapter, 'task_id': tid, 'run_id': args.run_id, 'requested_model': model, 'harness_name':harness,
                'reasoning_effort': args.reasoning_effort, 'resolved_model': None, 'harness': version,
                'status': 'generated_validated' if success else 'generation_failed',
                'failure_kind':None if success else failure_kind, 'usage':usage,
                'generation_budget_seconds':args.timeout, 'first_attempt_valid':bool(success and
                    submission.attempts and submission.attempts[0]['accepted']),
                'submission_protocol':PROTOCOL, 'workflow_submitted':submission.accepted is not None,
                'submission_attempts':submission.attempts,
                'workflow_mode':'dynamic' if args.dynamic_workflow else 'frozen',
                'worker_sessions':session_configuration(),
                'benchmark_objective_id':OBJECTIVE_ID, 'public_budget':disclosed_budget,
                'prompt_sha256':digest(prompt),
                'information_policy_id':INFORMATION_POLICY, 'test_policy_id':profile.record()['test_policy'],
                'planner_isolation':'container-readonly-public-source' if image else 'local-diagnostic-only',
                'main_score_eligible':bool(image), 'planner_image':image,
                'harness_version':(CLAUDE_VERSION if harness=='claude-code' else CODEX_VERSION) if image else version,
                'created_at_utc': datetime.now(timezone.utc).isoformat(),
                'input_mode': 'full_initial_repository_read_only',
                'original_instruction_sha256': digest(original), 'instruction_sha256': digest(instruction),
                'planner_repository_sha256': repo_sha256,
                'planner_policy_sha256': digest(policy), 'planner_policy_source': policy_source, 'redactions': redactions,
                'attempts': attempts, 'duration_seconds': round(time.monotonic()-started, 3),
                'monetary_cost': None, 'execution_performed': False, 'native_claude_conformance_tested': False}
    if success:
        if args.dynamic_workflow:
            metadata['main_session_sha256'] = tree_digest(out/'main-session')
        artifact = ROOT / 'workflows/generated' / tid / args.run_id
        artifact.mkdir(parents=True, exist_ok=False)
        shutil.copyfile(raw, artifact / 'workflow.js')
        invocation = {'scriptPath': str((artifact / 'workflow.js').relative_to(ROOT)),
                      **({'args':submission.accepted['args']} if 'args' in submission.accepted else {})}
        save(artifact / 'invocation.json', invocation)
        canonical = json.dumps(invocation.get('args'), sort_keys=True, separators=(',', ':'))
        freeze = {'workflow_sha256': digest(raw.read_bytes()), 'args_sha256': digest(canonical),
                  'args_present':'args' in invocation,
                  'workflow_mode':metadata['workflow_mode'],
                  'worker_sessions':metadata['worker_sessions'],
                  'submission_protocol':PROTOCOL,
                  'input_instruction_sha256': digest(instruction), 'input_repository_sha256': repo_sha256,
                  'generation_run': str(out.relative_to(ROOT)), 'producer': f'{model} via {harness}',
                  'benchmark_objective_id':OBJECTIVE_ID, 'public_budget_sha256':budget_digest(disclosed_budget),
                  'post_generation_manual_edits': False, 'validation': validation}
        save(artifact / 'freeze.json', freeze)
        if args.dynamic_workflow:
            freeze['main_session_sha256'] = metadata['main_session_sha256']
            save(artifact / 'freeze.json', freeze)
        metadata['artifact'] = str(artifact.relative_to(ROOT))
        metadata['workflow_sha256'] = freeze['workflow_sha256']
        metadata['phases'] = validation['meta'].get('phases', [])
    save(out / 'generation.json', metadata)
    return metadata


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument('--instruction', type=Path)
    source.add_argument('--manifest', type=Path)
    parser.add_argument('--task-id')
    parser.add_argument('--repo-root', type=Path,
                        help='Directory containing clean public initial workspaces named <task_id>')
    parser.add_argument('--repo', type=Path,
                        help='Clean public initial workspace for --instruction')
    parser.add_argument('--planner-policy',type=Path,help='Explicit custom policy override; recorded as non-official')
    parser.add_argument('--workflow-size', choices=['unrestricted', 'small', 'medium', 'large'], default='unrestricted')
    parser.add_argument('--run-id', default=datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ'))
    parser.add_argument('--jobs', type=int, default=1)
    parser.add_argument('--reasoning-effort', choices=['low', 'medium', 'high', 'xhigh', 'max'], default='high')
    parser.add_argument('--model', required=True, help='Planner model; there is no default')
    parser.add_argument('--protocol-adapter', choices=['messages-to-responses-v1'])
    parser.add_argument('--harness', choices=['codex', 'claude-code'], default='codex')
    isolation = parser.add_mutually_exclusive_group(required=True)
    isolation.add_argument('--planner-image', help='Pinned Docker image for isolated public-source generation')
    isolation.add_argument('--local-planner', action='store_true', help='Diagnostic only; ineligible for the main score')
    parser.add_argument('--provider-config', type=Path, help='Host-only endpoint credentials for isolated generation')
    parser.add_argument('--provider-ca-bundle', type=Path,
                        help='CA certificate bundle for HTTPS provider endpoints, including private relays')
    parser.add_argument('--unlimited-provider-concurrency', action='store_true',
                        help='Do not impose a provider-request concurrency semaphore')
    parser.add_argument('--max-attempts', type=int, default=3)
    parser.add_argument('--timeout', type=int, default=600)
    parser.add_argument('--registration', type=Path, help='Read public trial budget from a pre-registered experiment; never disclose worker profiles')
    parser.add_argument('--dynamic-workflow', action=argparse.BooleanOptionalAction, default=None,
                        help='Enable main-agent feedback/relaunch; inherit registration, otherwise enabled (use --no-dynamic-workflow to freeze)')
    parser.add_argument('--trial-timeout', type=float, help=f'Total generation + execution seconds; defaults to registration or {DEFAULT_TRIAL_SECONDS}; must match execution')
    parser.add_argument('--codex', default=shutil.which('codex') or 'codex')
    parser.add_argument('--node', default=shutil.which('node') or 'node')
    args = parser.parse_args()
    if args.provider_ca_bundle:
        if not args.provider_ca_bundle.is_file():
            parser.error('--provider-ca-bundle must point to a readable certificate bundle')
        os.environ['REQUESTS_CA_BUNDLE'] = str(args.provider_ca_bundle.resolve())
    if not re.fullmatch(r'[A-Za-z0-9_-]+', args.run_id): parser.error('run-id must contain only letters, digits, _ or -')
    if args.jobs < 1 or args.max_attempts < 1 or args.timeout <= 0: parser.error('Jobs, attempts and timeout must be positive')
    if args.instruction:
        if not args.task_id: parser.error('--task-id is required for a single instruction')
        if not args.repo: parser.error('--repo is required for --instruction')
        tasks = [{'task_id': args.task_id, 'instruction': str(args.instruction.resolve()),
                  'repo': str(args.repo.resolve())}]
    else:
        if not args.repo_root: parser.error('--repo-root is required for --manifest')
        tasks = json.loads(args.manifest.read_text())['tasks']
        for t in tasks:
            t['instruction'] = str((ROOT / t['instruction']).resolve())
            t['repo'] = str((args.repo_root / t['task_id']).resolve())
    if len({t['task_id'] for t in tasks}) != len(tasks): parser.error('Duplicate task IDs')
    try:
        resolve_public_budget(args, [t['task_id'] for t in tasks])
    except ValueError as error:
        parser.error(str(error))
    if args.local_planner and args.harness != 'codex':
        parser.error('Use --planner-image for Claude Code')
    if args.planner_image and not args.provider_config:
        parser.error('--planner-image requires --provider-config')
    if args.planner_image:
        docker=os.environ.get('DOCKER') or shutil.which('docker') or 'docker'
        args.planner_image=json.loads(subprocess.check_output([docker,'image','inspect',args.planner_image],text=True))[0]['Id']
        from agent_worker import validate_runtime
        validate_runtime(args.planner_image, args.harness)
    version = subprocess.check_output([args.codex, '--version'], text=True).strip() if args.local_planner else args.harness+' (pinned container adapter)'
    overrides = provider_overrides() if args.local_planner else []
    results = []
    with ExitStack() as stack:
        if args.planner_image:
            from agent_broker import AgentBroker, DockerRelay
            from resource_pool import ResourcePool
            resource_pool = ResourcePool.from_docker(docker)
            stack.enter_context(resource_pool.lease(execution=True))
            profile = AgentProfile(model=args.model, harness=args.harness, effort=args.reasoning_effort, protocol_adapter=args.protocol_adapter)
            args.broker = stack.enter_context(AgentBroker(ROOT/'runs/workflow-generation'/args.run_id/'provider.jsonl',
                provider_config=args.provider_config, model=args.model, wire_api=profile.wire_api, protocol_adapter=profile.protocol_adapter,
                fixed_effort=args.reasoning_effort, max_requests='unlimited' if args.unlimited_provider_concurrency else args.jobs,request_timeout=args.timeout))
            args.broker.resource_pool = resource_pool
            args.broker.workflow_bridge_enabled = True
            relay = stack.enter_context(DockerRelay(args.broker))
            args.broker.worker_url, args.broker.worker_network = relay.url, relay.network
        pool = stack.enter_context(concurrent.futures.ThreadPoolExecutor(max_workers=args.jobs))
        futures = {pool.submit(generate, task, args, overrides, version): task for task in tasks}
        for future in concurrent.futures.as_completed(futures):
            try: results.append(future.result())
            except Exception as error:
                results.append({'task_id': futures[future]['task_id'], 'status': 'framework_error', 'error': str(error)})
                print(f"{futures[future]['task_id']}: framework error: {error}", flush=True)
    summary = {'run_id': args.run_id, 'requested_model':args.model, 'harness':args.harness,
               'tasks': sorted(results, key=lambda r:r['task_id']),
               'accepted': sum(r['status']=='generated_validated' for r in results), 'total': len(tasks)}
    save(ROOT / 'runs/workflow-generation' / args.run_id / 'summary.json', summary)
    print(json.dumps({'accepted': summary['accepted'], 'total': summary['total'], 'run_id': args.run_id}), flush=True)
    raise SystemExit(0 if summary['accepted'] == len(tasks) else 1)


if __name__ == '__main__':
    main()
