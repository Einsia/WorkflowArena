"""Offline benchmark metrics. Agent reports are never verification evidence."""
import math

# Continuous-reward tasks have no pass threshold; resolve is only defined for these kinds.
BINARY_REWARD_KINDS = (None, 'binary')


def is_binary(record):
    return (record or {}).get('reward_kind') in BINARY_REWARD_KINDS


def finite(value, name, *, positive=False):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f'{name} must be finite numeric data')
    if value < 0 or (positive and value == 0):
        raise ValueError(f'{name} must be {"positive" if positive else "nonnegative"}')
    return float(value)


def progress_auc(observation, budget_seconds):
    """Integrate independently verified first-hit progress on a fixed time grid."""
    if observation is None:
        return {'value': None, 'reason': 'missing_independent_milestone_observations'}
    if not isinstance(observation,dict):
        raise ValueError('Milestone observations must be an object')
    budget=finite(budget_seconds, 'budget_seconds', positive=True)
    if observation.get('source')!='independent_evaluator':
        raise ValueError('Milestones require independent evaluator evidence, not agent/self-test reports')
    if observation.get('budget_seconds')!=budget:
        raise ValueError('Milestone and trial budgets differ')
    for field in ['spec_id','sampling_policy_id']:
        if not isinstance(observation.get(field),str) or not observation[field].strip():
            raise ValueError(f'Missing milestone {field}')
    digest=observation.get('spec_sha256','')
    if not isinstance(digest,str) or len(digest)!=64 or any(c not in '0123456789abcdef' for c in digest):
        raise ValueError('Milestone spec_sha256 must pin the preregistered specification')
    ids=observation.get('milestone_ids',[])
    if not isinstance(ids,list) or not ids or any(not isinstance(i,str) or not i for i in ids) or len(set(ids))!=len(ids):
        raise ValueError('Milestone IDs must be a nonempty unique string list')
    events=observation.get('events',[])
    if not isinstance(events,list):
        raise ValueError('Milestone events must be a list')
    if observation.get('complete') is not True or not events:
        return {'value':None,'reason':'incomplete_milestone_observations'}
    if any(not isinstance(event,dict) for event in events):
        raise ValueError('Milestone events must be objects')
    if events[0].get('elapsed_seconds')!=0:
        raise ValueError('Milestone trace requires an initial snapshot at t=0')
    first={}
    previous=set(); names=set(); last_time=0.0; live_area=0.0; regressions=0
    for event in events:
        t=finite(event.get('elapsed_seconds'),'elapsed_seconds')
        if t<last_time or t>budget:
            raise ValueError('Milestone events must be ordered within the trial budget')
        snapshot=event.get('snapshot_id')
        digest=event.get('snapshot_sha256','')
        if not isinstance(snapshot,str) or not snapshot or snapshot in names:
            raise ValueError('Snapshot IDs must be nonempty and unique')
        if not isinstance(digest,str) or len(digest)!=64 or any(c not in '0123456789abcdef' for c in digest):
            raise ValueError('Each snapshot needs a SHA256')
        names.add(snapshot)
        passed=event.get('passed')
        if not isinstance(passed,list) or any(not isinstance(i,str) or i not in ids for i in passed) or len(set(passed))!=len(passed):
            raise ValueError('Snapshot passed IDs must be a unique subset of frozen milestones')
        current=set(passed)
        live_area+=(t-last_time)*len(previous)
        regressions+=len(previous-current)
        for milestone in passed:
            first.setdefault(milestone,t)
        previous=current;last_time=t
    live_area+=(budget-last_time)*len(previous)
    return {'value':sum(budget-t for t in first.values())/(len(ids)*budget),
            'reason':None,'milestone_count':len(ids),'first_pass_seconds':first,
            'current_progress_auc':live_area/(len(ids)*budget),
            'final_verified_fraction':len(previous)/len(ids),'regression_events':regressions,
            'spec_sha256':observation['spec_sha256'],'sampling_policy_id':observation['sampling_policy_id']}


def trial_metrics(record, execution, config, milestones=None):
    """A valid failure is zero; absent/invalid evidence is null with a reason."""
    budget=(execution or {}).get('total_budget_seconds',config.get('total_budget_seconds'))
    elapsed=None
    if execution and isinstance(execution.get('planning_seconds'),(int,float)) and isinstance(execution.get('seconds'),(int,float)):
        elapsed=finite(execution['planning_seconds'],'planning_seconds')+finite(execution['seconds'],'execution_seconds')
    within_time=None if budget is None or elapsed is None else elapsed<=finite(budget,'budget_seconds',positive=True)
    invariants=['policy_hash_unchanged' if (execution or {}).get('method') in ('single','tool_solver') else 'workflow_hash_unchanged',
                'instruction_unchanged',
                'initial_history_preserved' if 'initial_history_preserved' in (execution or {}) else 'initial_history_unchanged']
    if config.get('contract_version') == 2 or (execution or {}).get('contract_version') == 2:
        invariants += ['original_tests_unchanged', 'worker_policy_unchanged', 'main_score_eligible']
    if (execution or {}).get('workflow_mode') == 'dynamic':
        invariants += ['workflow_versions_unchanged', 'main_source_unchanged', 'policy_hash_unchanged']
    if (execution or {}).get('method') == 'tool_solver':
        invariants += ['workflow_versions_unchanged', 'main_permissions_valid']
    final_gate=None if not execution or any(k not in execution for k in invariants) else all(execution[k] is True for k in invariants) and not record.get('execution_failure_category')
    resource_policy=bool(config.get('image') and config.get('execution_profile') is not None and
                         config.get('worker_cpu_options') and config.get('max_concurrency') and config.get('max_calls'))
    reason=None
    if (execution or {}).get('contract_version')==2 and (execution or {}).get('main_score_eligible') is not True:
        reason='diagnostic_execution_not_main_score'
    if record.get('development_disclosure',{}):
        if record['development_disclosure'].get('evaluation_feedback_used'):
            reason='hidden_evaluation_feedback_used'
    if reason is None and record.get('candidate_continuation'):
        reason='prior_candidate_continuation'
    if reason is None and (not record.get('calibration_valid') or record.get('invalid_run_reason')):
        reason='invalid_or_missing_calibration'
    if reason is None and (record.get('infrastructure_error') or record.get('execution_failure_category') in ['provider_error','invalid_environment']):
        reason='infrastructure_or_provider_failure'
    scored_failure = (record.get('execution_failure_category') in
                      ['execution_timeout','workflow_or_worker_error','worker_protocol_error','worker_error',
                       'agent_resource_exhausted','unknown_execution_failure']
                      and execution is not None and final_gate is not None and resource_policy and within_time is not None)
    if reason is None and not scored_failure and (not record.get('evaluation_present') or type(record.get('observed_native_resolved')) is not bool):
        reason='native_evaluation_missing'
    if reason is None and (within_time is None or final_gate is None or not resource_policy):
        reason='missing_budget_gate_or_resource_evidence'
    # Binary tasks resolve at reward == 1. Continuous tasks have no resolution
    # threshold: their score is the reward itself, so they report mean_reward and
    # are excluded from every resolve statistic instead of defaulting to 0.
    binary=is_binary(record)
    if not binary:
        score=None
        resolve_reason=reason or 'continuous_reward_task'
    else:
        score=None if reason else int(record.get('observed_native_resolved') is True and within_time and final_gate)
        resolve_reason=reason
    if not binary:
        completion={'seconds':elapsed,'event_observed':True,'censoring':None,
                    'reason':reason,'time_basis':'terminal_candidate_snapshot; no_resolution_threshold'}
    elif score is None:
        completion={'seconds':None,'event_observed':None,'censoring':None,'reason':reason}
    elif score:
        completion={'seconds':elapsed,'event_observed':True,'censoring':None,
                    'reason':None,'time_basis':'terminal_candidate_snapshot; includes_planning'}
    else:
        completion={'seconds':float(budget),'event_observed':False,'censoring':'right_at_budget',
                    'reason':'not_resolved_within_budget_and_gates'}
    if milestones is None or reason is not None:
        auc={'value':None,'reason':reason or 'missing_independent_milestone_observations'}
    else:
        try: auc=progress_auc(milestones,budget)
        except (ValueError,TypeError,KeyError) as err:
            auc={'value':None,'reason':'invalid_milestone_observations','detail':str(err)}
    # Continuous Harbor reward in [0, 1]; same validity rules and gates as resolve.
    # Harbor trials always report reward (summarize sets reward_kind from the prepared environment even without a
    # grade), so a scored failure is 0, never dropped; only non-Harbor tasks are 'reward_not_reported'.
    # For continuous tasks this is the primary score, so a missing reward is never a valid observation.
    if 'observed_reward' not in record and not record.get('reward_kind'):
        reward={'value':None,'reason':'reward_not_reported'}
    elif reason:
        reward={'value':None,'reason':reason}
    elif type(record.get('observed_reward')) not in (int,float):
        # Deterministic execution failures stay in both binary and continuous
        # denominators even when no final grade was produced.
        reward={'value':0.0,'reason':None} if scored_failure or score==0 else {'value':None,'reason':'native_evaluation_missing'}
    else:
        reward={'value':float(record['observed_reward']) if within_time and final_gate else 0.0,'reason':None}
    return {'reward':reward,'resolve':{'value':score,'reason':resolve_reason,'time_budget_satisfied':within_time,
                       'final_gate_satisfied':final_gate,'resource_policy_recorded':resource_policy},
            'verified_progress_auc':auc,'completion':completion,
            'budget_seconds':budget,'elapsed_seconds':elapsed}


def generation_failure_metrics(generation, *, calibration_valid, invalid_run_reason=None):
    """A registered model failure is zero even though no executor was launched.

    Missing audit, local diagnostic runs and infrastructure errors remain null.
    Successful generations must be scored from execution, never here.
    """
    eligible_failures = {'workflow_not_submitted','invalid_workflow', 'generation_timeout', 'planner_write_violation'}
    reason = None
    if invalid_run_reason or not calibration_valid:
        reason = 'invalid_or_missing_calibration'
    elif not generation:
        reason = 'generation_evidence_missing'
    elif generation.get('main_score_eligible') is not True:
        reason = 'diagnostic_generation_not_main_score'
    elif generation.get('status') != 'generation_failed':
        reason = 'execution_evidence_required'
    elif generation.get('failure_kind') not in eligible_failures:
        reason = 'infrastructure_or_provider_failure'
    elif not generation.get('attempts') or not generation.get('generation_budget_seconds'):
        reason = 'generation_evidence_missing'
    value = None if reason else 0
    return {'resolve':{'value':value, 'reason':reason, 'failure_stage':'generation'},
            'completion':{'seconds':None, 'event_observed':False if value == 0 else None,
                          'reason':'generation_failed' if value == 0 else reason},
            'verified_progress_auc':{'value':None,'reason':'not_enabled'},
            'generation_seconds':generation.get('duration_seconds') if generation else None}


def aggregate(records):
    """Macro-average tasks after per-task replicate means; always expose coverage.

    Continuous-reward tasks have no resolution threshold, so they are outside the
    resolve population by design rather than missing; coverage is reported against
    the applicable population so that exclusion never looks like lost data.
    """
    def applies(row, path):
        return path != 'resolve' or is_binary(row)
    outputs={}
    for name,path in [('resolve_rate','resolve'),('verified_progress_auc','verified_progress_auc'),('mean_reward','reward')]:
        groups={};usable=0;population=0
        for row in records:
            if not applies(row,path):
                continue
            population+=1
            value=row.get('metrics',{}).get(path,{}).get('value')
            if value is not None:
                groups.setdefault(row['task_id'],[]).append(value);usable+=1
        means={task:sum(values)/len(values) for task,values in groups.items()}
        ranges={task:{'min':min(values),'max':max(values),'n':len(values)} for task,values in groups.items()}
        outputs[name]={'value':sum(means.values())/len(means) if means else None,
                      'task_means':means,'task_ranges':ranges,'eligible_trials':usable,'scheduled_trials':len(records),
                      'applicable_trials':population,
                      'coverage':usable/population if population else None,
                      'complete':usable==population and bool(population)}
    # Availability-inclusive resolved fraction: not a model-only ability score.
    resolve_population=[r for r in records if is_binary(r)]
    outputs['end_to_end_resolve_rate']={'value':(sum(r.get('metrics',{}).get('resolve',{}).get('value')==1
                                                       for r in resolve_population)/len(resolve_population)
                                                if resolve_population else None),
                                      'denominator':len(resolve_population),
                                      'note':'binary-reward trials only; continuous tasks report mean_reward'}
    return outputs


PAIR_FIELDS=['task_id','repeat_id','executor_model','initial_state_id','environment_id',
             'resource_policy_id','budget_seconds','information_policy_id','timing_policy_id']


def paired_speedup(single, workflow):
    """No finite point estimate for censored or unmatched pairs."""
    for field in PAIR_FIELDS:
        if single.get(field) is None or workflow.get(field) is None or single[field]!=workflow[field]:
            return {'value':None,'reason':f'unmatched:{field}'}
    for field in ('worker_profile_id','executor_harness'):
        if (field in single or field in workflow) and (single.get(field) is None or single.get(field)!=workflow.get(field)):
            return {'value':None,'reason':f'unmatched:{field}'}
    if single.get('method')!='single' or workflow.get('method')!='workflow':
        return {'value':None,'reason':'requires_single_and_workflow_methods'}
    a=single.get('completion',{});b=workflow.get('completion',{})
    if type(a.get('event_observed')) is not bool or type(b.get('event_observed')) is not bool:
        return {'value':None,'reason':'completion_evidence_missing'}
    ta=finite(a.get('seconds'),'single completion/censoring time',positive=True)
    tb=finite(b.get('seconds'),'workflow completion/censoring time',positive=True)
    limit=finite(single['budget_seconds'],'pair budget',positive=True)
    if ta>limit or tb>limit:
        raise ValueError('Paired times exceed matched budget')
    for result,t in [(a,ta),(b,tb)]:
        if result['event_observed'] is False and (result.get('censoring')!='right_at_budget' or t!=limit):
            return {'value':None,'reason':'unsupported_or_informative_censoring'}
    if a['event_observed'] and b['event_observed']:
        return {'value':ta/tb,'reason':None,'pair_status':'both_resolved'}
    if not a['event_observed'] and b['event_observed']:
        return {'value':None,'reason':'single_censored','lower_bound_exclusive':ta/tb,'pair_status':'workflow_only_resolved'}
    if a['event_observed'] and not b['event_observed']:
        return {'value':None,'reason':'workflow_censored','upper_bound_exclusive':ta/tb,'pair_status':'single_only_resolved'}
    return {'value':None,'reason':'both_censored','pair_status':'neither_resolved'}
