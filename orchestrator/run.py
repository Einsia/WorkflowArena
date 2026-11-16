#!/usr/bin/env python3
"""Run a released task with the shared Workflow interface and native evaluator."""
import argparse
import json
import math
import os
import sys
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'harness/scripts'))
from agent_profile import AgentProfile
from agent_broker import AgentBroker, DockerRelay, RetryBudget
from resource_pool import ResourcePool
from execute_workflows import execute
import harbor_benchmark as harbor


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--task', required=True)
    p.add_argument('--output', type=Path, required=True)
    p.add_argument('--model', required=True)
    p.add_argument('--harness', choices=['codex', 'claude-code'], required=True)
    p.add_argument('--effort', choices=['low', 'medium', 'high', 'xhigh', 'max'], required=True)
    p.add_argument('--provider-config', type=Path, required=True)
    p.add_argument('--mode', choices=['main', 'single', 'static', 'dynamic'], default='main')
    p.add_argument('--workflow-artifact', type=Path)
    p.add_argument('--source-provider-config', type=Path)
    p.add_argument('--prepare-only', action='store_true')
    p.add_argument('--skip-evaluation', action='store_true')
    a = p.parse_args()
    if a.mode in ('static', 'dynamic') and not a.workflow_artifact:
        p.error('Transfer modes require --workflow-artifact from generate_workflows.py')
    if a.mode == 'dynamic' and not a.source_provider_config:
        p.error('Dynamic transfer requires --source-provider-config')
    if a.mode in ('main', 'single') and (a.workflow_artifact or a.source_provider_config):
        p.error('Main/single use the same model identity and a fresh workspace')
    os.environ['WORKFLOWARENA_WORKER_SESSIONS'] = 'off'
    out = a.output.resolve()
    if out.is_relative_to(ROOT):
        p.error('Write run outputs outside the dataset checkout')
    out.mkdir(parents=True, exist_ok=False)
    profile = AgentProfile(model=a.model, harness=a.harness, effort=a.effort)
    env = harbor.prepare(a.task, out / 'prepared', defer_judge=True)
    folder, cfg, _ = harbor.load(a.task, env['package_workflowarena_sha256'])
    budget = cfg['agent']['timeout_sec']
    if budget != 14400:
        raise ValueError('Release task must have the paper 14400-second budget')
    instruction = harbor.instruction(a.task, env, budget, out / 'instruction.md')
    registration = {'task_id': a.task, 'mode': a.mode, 'profile': profile.record(), 'budget_seconds': budget,
                    'max_concurrency': 16, 'package_sha256': env['package_workflowarena_sha256']}
    (out / 'registration.json').write_text(json.dumps(registration, indent=2) + '\n')
    if a.prepare_only:
        print(json.dumps({'prepared': str(out), 'model_calls': 0}));return
    from agent_worker import validate_runtime
    validate_runtime(env['worker_image_id'], a.harness)
    pool = ResourcePool.from_docker(harbor.DOCKER)
    with pool.lease(execution=True):
        with AgentBroker(out / 'broker.jsonl', provider_config=a.provider_config,
                         model=a.model, wire_api=profile.wire_api, fixed_effort=a.effort,
                         max_requests=16, retry_overload=True, request_timeout=budget,
                         max_provider_attempts=profile.provider_retries+1, retry_budget=RetryBudget()) as broker, DockerRelay(broker) as relay:
            broker.worker_url, broker.worker_network = relay.url, relay.network
            broker.resource_pool = pool
            result = execute(a.task, out / 'prepared/environment.json', out / 'execution', broker,
                             timeout=budget, worker_profile=profile, max_concurrency=16,
                             tool_instruction=instruction if a.mode == 'main' else None,
                             single_instruction=instruction if a.mode == 'single' else None,
                             artifact_path=a.workflow_artifact,
                             dynamic_workflow=a.mode == 'dynamic',
                             planner_provider_config=a.provider_config if a.mode == 'main' else a.source_provider_config)
    if not result.get('container_cleanup_verified'):
        raise RuntimeError('Unverified container cleanup; grading withheld')
    if a.skip_evaluation:
        print(json.dumps({'execution': str(out / 'execution'), 'graded': False}));return
    evaluation = out / 'evaluation';evaluation.mkdir()
    with pool.lease(exclusive=True):
        if cfg['verifier']['environment_mode'] == 'shared':
            grade = harbor.verify_shared(env, Path(env['workspace']), folder / 'tests', evaluation)
        else:
            grade = harbor.verify(a.task, out / 'execution/candidate-artifacts.tar', evaluation,
                                  version=env['package_workflowarena_sha256'])
    reward = evaluation / 'verifier/reward.txt'
    if grade.get('test_rc') != 0 or not reward.is_file():
        raise RuntimeError('Evaluator failed; no task score is reported')
    value = float(reward.read_text())
    if not math.isfinite(value) or not 0 <= value <= 1:
        raise ValueError('Invalid native reward')
    grade.update(reward=value, score=100*value)
    native = evaluation / 'verifier/reward.json'
    if native.is_file():grade['native_details'] = json.loads(native.read_text())
    (evaluation / 'result.json').write_text(json.dumps(grade, indent=2) + '\n')
    print(json.dumps({'output': str(out), 'score': grade['score']}))

if __name__ == '__main__':main()
