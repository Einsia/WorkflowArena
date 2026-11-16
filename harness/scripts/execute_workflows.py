#!/usr/bin/env python3
"""Execute a frozen trial or a WorkflowInput with the configured model adapter; the model must be given explicitly."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess
import time
from contextlib import ExitStack

from agent_broker import AgentBroker, DockerRelay
from workflow_host import run_workflow, save, consume_runtime_events, concurrency_limit
from agent_profile import AgentProfile, INFORMATION_POLICY, TEST_POLICY
from trial_contract import existing_tests, changed_tests
from generate_workflows import tree_digest, sanitize
from benchmark_objective import DEFAULT_TRIAL_SECONDS, OBJECTIVE_ID, positive_seconds, single_objective, validate_generation_budget

ROOT = Path(__file__).resolve().parents[1]


def validate_initial_workspace(workspace, expected_head):
    head = subprocess.check_output(['git','rev-parse','HEAD'],cwd=workspace,text=True).strip()
    if head != expected_head:
        raise ValueError('Prepared initial Git snapshot changed')
    if subprocess.check_output(['git','status','--porcelain','--untracked-files=all'],cwd=workspace,text=True):
        raise ValueError('Prepared task workspace is dirty; use a fresh prepared workspace')
    return head


def initial_history_preserved(workspace, initial_head, final_head):
    """Allow descendant commits, but reject rewritten/replaced baseline history."""
    def git(*args):
        return subprocess.run(['git', '--no-replace-objects', *args], cwd=workspace,
                              capture_output=True, text=True)
    replacements = git('for-each-ref', '--format=%(refname)', 'refs/replace/')
    graft_path = git('rev-parse', '--git-path', 'info/grafts')
    if replacements.returncode or replacements.stdout.strip() or graft_path.returncode:
        return False
    grafts = Path(graft_path.stdout.strip())
    if not grafts.is_absolute(): grafts = Path(workspace)/grafts
    if grafts.exists() and grafts.read_text().strip():
        return False
    return git('merge-base', '--is-ancestor', initial_head, final_head).returncode == 0


def execute(task_id, env_path, output, broker, timeout=DEFAULT_TRIAL_SECONDS, worker_timeout=None,
            workflow_batch=None, invocation_path=None, session_root=None, max_concurrency=None,
            agent_types=None, token_budget=None, worker_profile=None, artifact_path=None,
            single_instruction=None, dynamic_workflow=None, planner_provider_config=None,
            tool_instruction=None, main_public_services=()):
    tool_solver = tool_instruction is not None
    if tool_solver and (single_instruction is not None or workflow_batch or artifact_path or invocation_path or session_root or dynamic_workflow):
        raise ValueError('Tool solver requires fresh instruction input, without generation or resume')
    if tool_solver and not planner_provider_config:
        raise ValueError('Tool solver requires a main provider configuration')
    if dynamic_workflow is None:
        dynamic_workflow = single_instruction is None and bool(workflow_batch or artifact_path)
    if dynamic_workflow and (single_instruction is not None or not (workflow_batch or artifact_path)):
        raise ValueError('Dynamic mode requires an isolated generated workflow artifact, not Single/diagnostic input')
    if dynamic_workflow and not planner_provider_config:
        raise ValueError('Dynamic mode requires --planner-provider-config for the upstream agent')
    if dynamic_workflow and session_root is not None:
        raise ValueError('Dynamic trials own their isolated session; --session-root is diagnostic-only')
    worker_profile = worker_profile or AgentProfile(model=broker.model)
    registered_profile = worker_profile.record()
    env_preview = json.loads(Path(env_path).read_text())
    if env_preview.get('task_resources'):
        # Harbor packages declare per-container CPU/memory; every agent container gets them.
        from dataclasses import replace
        worker_profile = replace(worker_profile, cpus=env_preview['task_resources']['cpus'],
                                 memory=env_preview['task_resources']['memory'])
    import agent_worker
    agent_worker.CONTAINER_POLICY = {**agent_worker.DEFAULT_CONTAINER_POLICY,
                                    **{k: (tuple(map(tuple, v)) if k == 'mounts' else v)
                                       for k, v in env_preview.get('container_policy', {}).items()}}
    positive_seconds(timeout, 'Trial budget')
    worker_timeout = timeout if worker_timeout is None else worker_timeout
    if timeout <= 0 or worker_timeout <= 0:
        raise ValueError('Trial/worker time budgets must be positive')
    output = Path(output).resolve()
    output.mkdir(parents=True,exist_ok=False)
    env = json.loads(Path(env_path).read_text())
    workspace = Path(env['workspace']).resolve()
    invocation = json.loads(Path(invocation_path).read_text()) if invocation_path else None
    resume = bool(invocation and invocation.get('resumeFromRunId'))
    initial_head = env['initial_head']
    test_snapshot = existing_tests(workspace, env.get('test_patterns', ()))
    generation = {}
    method = 'tool_solver' if tool_solver else 'single' if single_instruction is not None else 'workflow'
    if not resume:
        validate_initial_workspace(workspace,initial_head)
    if single_instruction is not None or tool_solver:
        instruction = sanitize(Path(tool_instruction if tool_solver else single_instruction).read_text())[0].encode()
        planning_seconds, script_hash = 0, None
        save(output/'public-input-audit.json', {'mode':'public_inputs_only', 'candidate_seed_used':False,
             'sha256':{'public_instruction_sha256':hashlib.sha256(instruction).hexdigest(),
                       'planner_repository_sha256':tree_digest(workspace)}})
    elif workflow_batch or artifact_path:
        if workflow_batch and not re.fullmatch(r'[A-Za-z0-9_-]+', str(workflow_batch)):
            raise ValueError('Unsafe workflow batch name')
        artifact = Path(artifact_path).resolve() if artifact_path else ROOT/'workflows/generated'/task_id/workflow_batch
        freeze = json.loads((artifact/'freeze.json').read_text())
        invocation = json.loads((artifact/'invocation.json').read_text())
        generation_dir = ROOT/freeze['generation_run']
        instruction = (generation_dir/'instruction.md').read_bytes()
        script = (artifact/'workflow.js').read_bytes()
        script_hash = hashlib.sha256(script).hexdigest()
        if script_hash != freeze['workflow_sha256']:
            raise ValueError('Frozen script hash changed')
        if hashlib.sha256(json.dumps(invocation.get('args'),sort_keys=True,separators=(',',':')).encode()).hexdigest() != freeze['args_sha256']:
            raise ValueError('Frozen args hash changed')
        if 'args_present' in freeze and freeze['args_present'] != ('args' in invocation):
            raise ValueError('Frozen args presence changed')
        if hashlib.sha256(instruction).hexdigest() != freeze['input_instruction_sha256']:
            raise ValueError('Frozen instruction hash changed')
        # Execute exactly the verified bytes, never a mutable scriptPath from the invocation file.
        invocation = {'script':script.decode(), **({'args':invocation['args']} if 'args' in invocation else {})}
        planning_seconds = json.loads((generation_dir/'generation.json').read_text())['duration_seconds']
        public_hashes = {'public_instruction_sha256':hashlib.sha256(instruction).hexdigest()}
        for field,filename in [('planner_policy_sha256','planner-policy.md')]:
            p=generation_dir/filename
            if p.exists():public_hashes[field]=hashlib.sha256(p.read_bytes()).hexdigest()
        generation = json.loads((generation_dir/'generation.json').read_text())
        if generation.get('submission_protocol') or freeze.get('submission_protocol'):
            from workflow_submission import PROTOCOL
            if (generation.get('submission_protocol') != PROTOCOL or freeze.get('submission_protocol') != PROTOCOL
                    or generation.get('workflow_submitted') is not True or type(freeze.get('args_present')) is not bool):
                raise ValueError('Frozen Workflow submission protocol differs from generation audit')
        from dynamic_workflow import check_mode, planner_identity
        check_mode(generation, freeze, dynamic_workflow)
        from worker_sessions import configuration as session_configuration
        extension = session_configuration()
        for audit_record in (generation, freeze):
            recorded = audit_record.get('worker_sessions', {'version':extension['version'], 'mode':'off'})
            if recorded != extension:
                raise ValueError('Worker session profile differs from generation; generate a new sample')
        if dynamic_workflow:
            planner_identity(generation, generation_dir)
        validate_generation_budget(generation, timeout, freeze=freeze)
        workflow_batch = generation['run_id']
        if generation.get('status') != 'generated_validated':
            raise ValueError('Frozen artifact requires a successful generation record')
        if generation.get('workflow_sha256') != script_hash:
            raise ValueError('Frozen script differs from generation audit')
        if generation.get('task_id') != task_id:
            raise ValueError('Frozen artifact belongs to a different task')
        if generation.get('main_score_eligible') is not True:
            raise ValueError('Main-score execution requires isolated planner generation')
        if generation.get('information_policy_id') != INFORMATION_POLICY:
            raise ValueError('Frozen artifact has a different information policy')
        if generation.get('input_mode') != 'full_initial_repository_read_only':
            raise ValueError('Workflow batch was not generated with a full initial repository')
        if freeze.get('input_repository_sha256') != generation.get('planner_repository_sha256'):
            raise ValueError('Frozen planner repository digest does not match generation audit')
        public_hashes['planner_repository_sha256'] = generation['planner_repository_sha256']
        if tree_digest(workspace) != generation['planner_repository_sha256']:
            raise ValueError('Execution source differs from the source seen by the generator')
        save(output/'public-input-audit.json',{'mode':'public_inputs_only','candidate_seed_used':False,
             'reviewed_input_hashes_match':True,'sha256':public_hashes})
    else:
        if invocation is None:
            raise ValueError('Supply workflow_batch or invocation_path')
        instruction = (ROOT.parent/'benchmark/tasks'/task_id/'instruction.md').read_bytes()
        script_hash = None
        planning_seconds = 0
    if not resume:
        (workspace/'instruction.md').write_bytes(instruction)
    remaining = max(0,timeout-planning_seconds)
    policy = {'information_policy':{'mode':'public_inputs_only'},'runtime_contract':{'codex':'codex-0.164.0-adapter','claude-code':'claude-code-2.1.280-adapter','opencode':'opencode-1.19.4-adapter'}[worker_profile.harness],
              'information_policy_id':INFORMATION_POLICY, 'test_policy_id':TEST_POLICY,
              'method':method,'mode':'tool_solver' if tool_solver else 'single' if single_instruction is not None else 'dynamic' if dynamic_workflow else 'frozen' if generation else 'diagnostic', 'worker_profile':registered_profile,
              'provider_retries':worker_profile.provider_retries,'retry_overload':getattr(broker,'retry_overload',False),
              'resource_admission':broker.resource_pool.record() if getattr(broker,'resource_pool',None) else None,
              'retry_owner':'broker' if getattr(broker,'retry_overload',False) else 'harness',
              'build_cache_policy':'trial-image-scoped-go-action-cache-v1',
              'execution_implementation':'streaming-resource-audit-v3',
              'scheduling':'single' if single_instruction is not None else 'parallel'}
    if tool_solver:
        policy['main_tool_policy'] = 'repository-read-write-shell-workflow-tools-v1'
        policy['initial_generation_required'] = False
        # Workers are the main agent itself: same model, harness and effort.
        policy['worker_identity'] = 'self'
    policy['worker_effort_policy'] = 'fixed' if worker_profile.effort_check else 'not-applicable'
    policy['native_subagents'] = 'disabled'
    from worker_sessions import configuration as session_configuration
    policy['worker_sessions'] = session_configuration()
    if single_instruction is None and policy['worker_sessions']['mode'] != 'off':
        policy['runtime_contract'] += '+worker-sessions-v1'
        policy['effective_worker_memory_policy'] = 'optional-named-session-empty-per-trial'
    save(output/'execution-profile.json',policy)
    policy_hash=hashlib.sha256((output/'execution-profile.json').read_bytes()).hexdigest()
    concurrency=1 if single_instruction is not None else concurrency_limit(max_concurrency)
    # Preserve the calibrated cgroup environment for CPU-sensitive tasks.
    calibrated_cpu_options = env.get('docker_cpu_options', [])
    cpuset = (calibrated_cpu_options[calibrated_cpu_options.index('--cpuset-cpus')+1]
              if '--cpuset-cpus' in calibrated_cpu_options else None)
    if getattr(broker,'resource_pool',None):
        from resource_pool import memory_bytes
        cores = set()
        for part in (cpuset or '').split(','):
            if part:
                bounds = [int(v) for v in part.split('-')]
                cores.update(range(bounds[0],bounds[-1]+1))
        broker.resource_pool.validate_request(len(cores) if cpuset else worker_profile.cpus,
                                              memory_bytes(worker_profile.memory))
    save(output/'execution-config.json',{'task_id':task_id,'image':env['worker_image'],'workspace':str(workspace),
         'benchmark_objective_id':OBJECTIVE_ID if method in ('single','tool_solver') else generation.get('benchmark_objective_id'),
         'generation_public_budget':generation.get('public_budget'),
         'model':broker.model,'reasoning_effort':worker_profile.effort,'total_budget_seconds':timeout,
         'worker_profile':registered_profile, 'contract_version':2,
         'planning_seconds':planning_seconds,'timeout_seconds':remaining,'workflow_generation_batch':workflow_batch,
         'worker_timeout_seconds':worker_timeout,
         'execution_profile':policy,'max_concurrency':concurrency,'max_calls':1 if method=='single' else 1000,
         'max_provider_requests':broker.max_requests,
         'worker_cpu_options':['--cpuset-cpus',cpuset] if cpuset else ['--cpus',str(worker_profile.cpus)],
         'worker_memory':worker_profile.memory,
         'container_policy':{k:list(v) if k=='mounts' else v for k,v in agent_worker.CONTAINER_POLICY.items()},
         'effective_container_resources':{'cpus':worker_profile.cpus,'memory':worker_profile.memory},
         'workflow_sha256':script_hash})
    from agent_worker import trial_build_cache
    build_cache = trial_build_cache(output/'build-cache', env['worker_image'])
    harness_retries = 0 if getattr(broker,'retry_overload',False) else worker_profile.provider_retries
    execution_begin=time.monotonic()
    if remaining <= 0:
        state={'seconds':0,'result':None,'error':'Trial deadline exhausted by generation',
               'completed':False,'run_id':None,'resumed_from':None,'workers':[]}
    elif single_instruction is not None:
        from agent_worker import run_worker
        prompt = single_objective(timeout, remaining)
        (output/'single-prompt.txt').write_text(prompt)
        report=run_worker(workspace,env['worker_image'],prompt, None,
            output/'workers/single-001',False,broker.worker_url,timeout=remaining,
            cancel_event=broker.retry_budget.exhausted if getattr(broker,'retry_budget',None) is not None else None,
            network=broker.worker_network,model=worker_profile.model,harness=worker_profile.harness,wire_api=worker_profile.wire_api,protocol_adapter=worker_profile.protocol_adapter,
            effort=worker_profile.effort,cpus=worker_profile.cpus,memory=worker_profile.memory,
            cpuset_cpus=cpuset,provider_retries=harness_retries,worker_mode='single',build_cache=build_cache,resource_pool=getattr(broker,'resource_pool',None))
        state={'seconds':time.monotonic()-execution_begin,'result':report['result'],
               'error':None if report['accepted'] else report['error'], 'completed':report['accepted'],
               'run_id':None,'resumed_from':None,'workers':[{'id':'single-001','report':report}]}
    elif dynamic_workflow or tool_solver:
        from dynamic_workflow import run_dynamic, planner_identity
        if tool_solver:
            planner_profile = worker_profile
            generation_dir = None
        else:
            planner_profile, _, _ = planner_identity(generation, generation_dir)
        with ExitStack() as stack:
            main_broker = stack.enter_context(AgentBroker(output/'main-broker.jsonl',
                provider_config=planner_provider_config, model=planner_profile.model,
                wire_api=planner_profile.wire_api, fixed_effort=planner_profile.effort, effort_check=planner_profile.effort_check,protocol_adapter=planner_profile.protocol_adapter,
                max_requests='unlimited' if concurrency == 'unlimited' else 1, retry_overload=True,
                max_provider_attempts=planner_profile.provider_retries+1, request_timeout=remaining,
                retry_budget=getattr(broker,'retry_budget',None)))
            main_broker.workflow_bridge_enabled = True
            main_relay = stack.enter_context(DockerRelay(main_broker))
            main_broker.worker_url, main_broker.worker_network = main_relay.url, main_relay.network
            main_broker.resource_pool = getattr(broker, 'resource_pool', None)
            for service in main_public_services:
                subprocess.run(['docker','network','connect','--alias',service['alias'],
                                main_relay.network,service['container']],check=True,capture_output=True)
                stack.callback(subprocess.run,['docker','network','disconnect',
                               main_relay.network,service['container']],capture_output=True,timeout=30)
            state = run_dynamic(invocation, workspace, env['worker_image'], output, broker,
                generation=generation, generation_dir=generation_dir, planner_broker=main_broker,
                tool_solver_profile=worker_profile if tool_solver else None, total_seconds=timeout,
                timeout=max(0, remaining-(time.monotonic()-execution_begin)), worker_timeout=worker_timeout,
                max_concurrency=concurrency, agent_types=agent_types, token_budget=token_budget,
                cpuset_cpus=cpuset, worker_profile=worker_profile,
                initial_output_tokens=generation.get('usage',{}).get('output_tokens',0), build_cache=build_cache)
    else:
        state = run_workflow(invocation,workspace,env['worker_image'],output,broker,timeout=remaining,
                         worker_timeout=worker_timeout,session_root=session_root,
                         max_concurrency=concurrency,provider_retries=2,agent_types=agent_types,token_budget=token_budget,
                         cpuset_cpus=cpuset, worker_profile=worker_profile, frozen=bool(generation),
                         initial_output_tokens=generation.get('usage',{}).get('output_tokens',0),build_cache=build_cache)
    runtime_end = time.monotonic()
    if getattr(broker,'retry_budget',None) is not None:
        state['api_retry_budget'] = broker.retry_budget.record()
        if broker.retry_budget.exhausted.is_set():
            state.update(completed=False, error='trial_api_retry_budget_exhausted')
    from candidate_export import save_execution_checkpoint, export_patch
    save_execution_checkpoint(output, state, {'task_id':task_id, 'model':broker.model})
    final_head = subprocess.check_output(['git','rev-parse','HEAD'],cwd=workspace,text=True).strip()
    instruction_ok = (workspace/'instruction.md').is_file() and (workspace/'instruction.md').read_bytes() == instruction
    patch_record = export_patch(env, workspace, output)
    from benchmark_env import export_candidate
    candidate_artifacts = export_candidate(env, workspace, output)
    summary = {'task_id':task_id,'model':broker.model,'seconds':state['seconds'],'runtime_result':state['result'],
        'benchmark_objective_id':OBJECTIVE_ID if method in ('single','tool_solver') else generation.get('benchmark_objective_id'),
        'method':method, 'contract_version':2, 'workflow_mode':policy['mode'],
        'worker_profile':registered_profile, 'generation_run':generation.get('run_id'),
        'planner_usage':dict(generation.get('usage',{})),
        'original_tests_unchanged':not changed_tests(workspace,test_snapshot),
        'changed_original_tests':changed_tests(workspace,test_snapshot),
        'worker_policy_unchanged':not state.get('policy_violations') and not getattr(broker,'policy_violations',0),
        'main_score_eligible':bool(generation) or method in ('single','tool_solver'),
        'policy_hash_unchanged':hashlib.sha256((output/'execution-profile.json').read_bytes()).hexdigest()==policy_hash,
        'runtime_error':state['error'],'runtime_completed':state['completed'],'run_id':state['run_id'],
        'worker_calls':len(state['workers']),'workers':state['workers'],'planning_seconds':planning_seconds,
        'total_budget_seconds':timeout,'candidate_continuation':state['resumed_from'],
        'workflow_hash_unchanged':script_hash is not None and hashlib.sha256((artifact/'workflow.js').read_bytes()).hexdigest()==script_hash,
        'initial_history_unchanged':initial_head==final_head,
        'initial_history_preserved':initial_history_preserved(workspace,initial_head,final_head),
        'history_validation_policy':'git-ancestor-no-replacements-v1',
        'initial_head':initial_head,'final_head':final_head,'instruction_unchanged':instruction_ok,
        'patch_sha256':patch_record['patch_sha256'],'patch_bytes':patch_record['patch_bytes'],
        'patch_role':patch_record['patch_role'],'export_status':'completed',
        'candidate_artifacts':candidate_artifacts,
        'benchmark_success':None,'benchmark_note':'Only an independent evaluator establishes task success.'}
    summary['runtime_protocol'] = 'writable-workflow-tool-v1' if tool_solver else 'workflow-execution-v3' if single_instruction is None else 'single-v1'
    for field in ('observed_output_tokens','budget_policy','token_overshoot','notification_deliveries'):
        if field in state: summary[field] = state[field]
    summary['container_cleanup_verified'] = state.get('control_cleanup_verified',True) and all(
        attempt.get('container',{}).get('reservation_release_safe') is not False
        for w in state['workers'] for attempt in w.get('report',{}).get('attempts',[])
        if attempt.get('container') is not None)
    if dynamic_workflow or tool_solver:
        from dynamic_workflow import cleanup_verified
        summary.update(workflow_rounds=state.get('rounds', []),
                       main_turns=state.get('main_turns', []),
                       main_agent_usage=state.get('planner_usage', {}),
                       workflow_versions_unchanged=state.get('workflow_versions_unchanged', True),
                       main_source_unchanged=state.get('main_source_unchanged', True),
                       main_source_protection=state.get('main_source_protection'),
                       dynamic_protocol=state.get('dynamic_protocol'))
        for key, value in state.get('planner_usage', {}).items():
            summary['planner_usage'][key] = summary['planner_usage'].get(key, 0)+value
        summary['container_cleanup_verified'] &= (cleanup_verified(t['report'] for t in state.get('main_turns', []))
            and all(r.get('cleanup_safe',False) for r in state.get('rounds',[])))
    if tool_solver:
        summary['main_permissions_valid'] = (
            state.get('main_source_protection') == 'writable-main-task-mount'
            and state.get('dynamic_protocol') == 'writable-workflow-tool-v1'
            and all(t['report'].get('worker_mode') == 'solver' and t['report'].get('read_only') is False
                    for t in state.get('main_turns', []))
            and bool(state.get('main_turns')))
    summary['timing']={'runtime_and_cleanup_seconds':runtime_end-execution_begin,
                       'candidate_export_audit_seconds':time.monotonic()-runtime_end}
    summary['seconds']=round(time.monotonic()-execution_begin,3)
    save(output/'execution.json',summary)
    from workflow_archive import build_index
    build_index(output)
    return summary


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--task',required=True)
    parser.add_argument('--environment',type=Path,required=True)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--timeout',type=int,default=DEFAULT_TRIAL_SECONDS)
    parser.add_argument('--max-provider-requests',type=int,default=16)
    parser.add_argument('--max-concurrency',type=concurrency_limit)
    source=parser.add_mutually_exclusive_group(required=True)
    source.add_argument('--workflow-batch')
    source.add_argument('--invocation',type=Path)
    source.add_argument('--artifact',type=Path,help='Frozen artifact directory; reused unchanged across execution repeats/workers')
    source.add_argument('--single-instruction',type=Path,help='Run one agent without a workflow or planner guidance')
    source.add_argument('--tool-instruction',type=Path,help='Writable main solver with optional Workflow tools; no generation stage')
    parser.add_argument('--worker-profile',type=Path)
    parser.add_argument('--session-root',type=Path)
    parser.add_argument('--provider-config',type=Path)
    parser.add_argument('--dynamic-workflow',action=argparse.BooleanOptionalAction,default=None,
                        help='Dynamic by default for generated workflows; Single and raw invocation diagnostics remain unchanged')
    parser.add_argument('--planner-provider-config',type=Path,help='Host-only upstream credentials for dynamic mode')
    parser.add_argument('--agent-types',type=Path,help='Explicit custom agent definitions JSON')
    parser.add_argument('--token-budget',type=int)
    args=parser.parse_args()
    profile = AgentProfile.load(args.worker_profile) if args.worker_profile else None
    with AgentBroker(args.output.parent/(args.output.name+'-broker.jsonl'),max_requests=args.max_provider_requests,
                    retry_overload=True,provider_config=args.provider_config,request_timeout=args.timeout,
                    max_provider_attempts=profile.provider_retries+1 if profile else 3,
                    model=profile.model if profile else None, wire_api=profile.wire_api if profile else 'responses',
                    fixed_effort=profile.effort if profile else 'high',
                    effort_check=profile.effort_check if profile else True,
                    protocol_adapter=profile.protocol_adapter if profile else None) as broker, DockerRelay(broker) as relay:
        profile = profile or AgentProfile(model=broker.model)
        broker.models = [profile.model]
        broker.worker_url,broker.worker_network=relay.url,relay.network
        result=execute(args.task,args.environment,args.output,broker,args.timeout,
            workflow_batch=args.workflow_batch,invocation_path=args.invocation,
            session_root=args.session_root,max_concurrency=args.max_concurrency,
            agent_types=json.loads(args.agent_types.read_text()) if args.agent_types else None,token_budget=args.token_budget,
            worker_profile=profile, artifact_path=args.artifact, single_instruction=args.single_instruction,
            dynamic_workflow=args.dynamic_workflow, planner_provider_config=args.planner_provider_config,
            tool_instruction=args.tool_instruction)
    print(json.dumps({k:result[k] for k in ['task_id','run_id','worker_calls','runtime_error','patch_bytes']}))
    raise SystemExit(1 if result['runtime_error'] else 0)


if __name__=='__main__':main()
