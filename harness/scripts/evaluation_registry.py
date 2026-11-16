"""Pre-register task x generation x worker x execution repeats; never call a model."""
import argparse
import hashlib
import json
from pathlib import Path
import re
from agent_profile import AgentProfile, INFORMATION_POLICY, TEST_POLICY
from resource_pool import POLICY as RESOURCE_POLICY
from benchmark_objective import DEFAULT_TRIAL_SECONDS, OBJECTIVE_ID, positive_seconds

ROOT=Path(__file__).resolve().parents[1]
# tool_solver: main table, the agent edits code itself and may orchestrate itself via Workflow.
# single: the same agent without Workflow tools. workflow: planner-only ablation (frozen/dynamic).
METHODS=('tool_solver','single','workflow')
GENERATED_METHODS=('workflow',)

def fingerprint(data):
    return hashlib.sha256(json.dumps(data,sort_keys=True,separators=(',',':')).encode()).hexdigest()

def register(task_ids, batches, profiles, execution_repeats=1, methods=('workflow','single'),
             timeout=DEFAULT_TRIAL_SECONDS, max_concurrency=16, cohort='development', dynamic_workflow=True):
    if type(dynamic_workflow) is not bool:
        raise ValueError('dynamic_workflow must be boolean')
    positive_seconds(timeout, 'Trial budget')
    if not methods or len(set(methods))!=len(methods) or set(methods)-set(METHODS):
        raise ValueError('Invalid methods')
    batches=list(batches or [])
    generated=bool(set(methods or ())&set(GENERATED_METHODS))
    if not task_ids or len(set(task_ids))!=len(task_ids) or len(set(batches))!=len(batches):
        raise ValueError('Tasks and generation batches must be nonempty and unique')
    if generated!=bool(batches):
        raise ValueError('Generation batches are required exactly when the workflow ablation is registered')
    if any(not re.fullmatch(r'[A-Za-z0-9_-]+',value) for value in [*task_ids,*batches]):
        raise ValueError('Unsafe task or batch ID')
    if type(execution_repeats) is not int or execution_repeats<1 or timeout<=0:
        raise ValueError('Invalid repeats/budget')
    if type(max_concurrency) is not int or not 1<=max_concurrency<=256:
        raise ValueError('Concurrency must be 1..256')
    if cohort not in ('development','held-out'):
        raise ValueError('Invalid cohort')
    workers={p.record()['profile_sha256']:p.record() for p in profiles}
    if not workers or len(workers)!=len(profiles):
        raise ValueError('Worker profiles must be nonempty and unique')
    trials=[]
    for wid in workers:
        for method in methods:
            for batch in (batches if method in GENERATED_METHODS else [None]):
                for repeat in range(execution_repeats):
                    for task in task_ids:
                        sample=batch or method
                        ident=f'{wid[:12]}-{method}-{sample}-{repeat}-{task}'
                        trials.append({'trial_id':ident,'task_id':task,'worker_profile_id':wid,'method':method,
                            'workflow_sample_id':batch,'execution_repeat_id':repeat,
                            'folder':'trials/'+ident,'generation_path':str(ROOT/'runs/workflow-generation'/batch/task/'generation.json') if batch else None,
                            'artifact_path':str(ROOT/'workflows/generated'/task/batch) if batch else None})
    data={'version':2,'cohort':cohort,'task_ids':task_ids,'generation_batches':batches,
          'workers':workers,'execution_repeats':execution_repeats,'methods':list(methods),
          'total_budget_seconds':timeout,'max_concurrency':max_concurrency,
          'benchmark_objective_id':OBJECTIVE_ID, 'resource_admission':RESOURCE_POLICY,
          'information_policy_id':INFORMATION_POLICY,'test_policy_id':TEST_POLICY,
          'trial_mode':'dynamic' if dynamic_workflow else 'frozen',
          'seed_semantics':'independent-repeat-id-not-provider-seed','trials':trials}
    data['protocol_environment'] = protocol_environment()
    return {**data,'registration_sha256':fingerprint(data)}

PROTOCOL_ENV = ('WORKFLOWARENA_ATOMIC_RESPONSES', 'WFA_CODEX_MODEL_CATALOG',
                 'WFA_CODEX_STREAM_IDLE_TIMEOUT_MS', 'WORKFLOWARENA_WORKER_SESSIONS')

def protocol_environment():
    """Environment switches that change protocol behavior; registered once and rechecked at every trial start."""
    import hashlib, os
    out = {k: os.environ.get(k) for k in PROTOCOL_ENV}
    if out['WFA_CODEX_MODEL_CATALOG']:
        out['WFA_CODEX_MODEL_CATALOG_sha256'] = hashlib.sha256(Path(out['WFA_CODEX_MODEL_CATALOG']).read_bytes()).hexdigest()
    return out

def load(path):
    data=json.loads(Path(path).read_text())
    if data.get('version')!=2 or data.get('registration_sha256')!=fingerprint({k:v for k,v in data.items() if k!='registration_sha256'}):
        raise ValueError('Registration version/hash mismatch')
    if len({t['trial_id'] for t in data['trials']})!=len(data['trials']):
        raise ValueError('Duplicate trial IDs')
    if data.get('trial_mode') not in ('frozen', 'dynamic'):
        raise ValueError('Unknown workflow mode')
    for trial in data['trials']:
        target=(Path(path).parent/trial['folder']).resolve()
        if not target.is_relative_to(Path(path).parent.resolve()):
            raise ValueError('Trial folder escapes registration root')
    return data

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--tasks',nargs='+',required=True)
    parser.add_argument('--generation-batch',action='append',help='Required for the workflow ablation only')
    parser.add_argument('--worker-profile',type=Path,action='append',required=True)
    parser.add_argument('--execution-repeats',type=int,default=1)
    parser.add_argument('--methods',nargs='+',choices=METHODS,default=['tool_solver'],
                        help='tool_solver is the main table; single and workflow are optional controls/ablations')
    parser.add_argument('--timeout',type=float,default=DEFAULT_TRIAL_SECONDS)
    parser.add_argument('--max-concurrency',type=int,default=16)
    parser.add_argument('--cohort',choices=['development','held-out'],default='development')
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--dynamic-workflow',action=argparse.BooleanOptionalAction,default=True,
                        help='Allow read-only main-agent feedback/relaunch (default); --no-dynamic-workflow freezes the workflow')
    args=parser.parse_args()
    data=register(args.tasks,args.generation_batch,[AgentProfile.load(p) for p in args.worker_profile],
                  args.execution_repeats,args.methods,args.timeout,args.max_concurrency,args.cohort,args.dynamic_workflow)
    args.output.parent.mkdir(parents=True,exist_ok=True)
    with args.output.open('x') as stream:
        json.dump(data,stream,indent=2,ensure_ascii=False)
    print(json.dumps({'registered_trials':len(data['trials']),'launched':0,'path':str(args.output)}))

if __name__=='__main__':main()
