"""Public benchmark objective and wall-clock budgets, without worker identity."""
import hashlib
import json
import math
import os

# The public runner enforces the paper's shared 14,400-second budget.
# Lower-level utilities accept explicit budgets for protocol tests and diagnostics.
FALLBACK_TRIAL_SECONDS = 14400
TRIAL_SECONDS_ENV = 'WFA_TRIAL_SECONDS'
OBJECTIVE_ID = 'quality-first-public-wall-clock-v1'
WORKFLOW_OBJECTIVE = (
    'Design and execute workflows that complete all task requirements '
    'correctly and completely within the available budget. Prioritize '
    'correctness and completeness, then reduce elapsed time and total '
    'token consumption.\n\n'
    'Optimize the workflow topology through effective task decomposition, '
    'dependencies, and execution order. Increase concurrency where work '
    'can proceed independently, shorten the critical path, and avoid '
    'redundant steps, reviews, and coordination while preserving correctness '
    'and necessary verification.\n\n'
    'Use worker feedback and execution results to adapt the workflow, '
    'adding implementation, repair, or verification steps as needed.')


# Shared with the tool-solver main prompt so Single and the main table state the same objective.
SOLVER_PRIORITY = ('Prioritize correctness and completeness, then reduce elapsed time '
                   'and total token consumption.')


def positive_seconds(value, name):
    if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
        raise ValueError(f'{name} must be a finite positive number of seconds')
    return value


def trial_seconds_from_env(environ=None):
    """Default per-trial wall-clock budget: $WFA_TRIAL_SECONDS when set, else 14400."""
    raw = (os.environ if environ is None else environ).get(TRIAL_SECONDS_ENV)
    if raw is None:
        return FALLBACK_TRIAL_SECONDS
    try:
        value = int(raw)
    except ValueError:
        try:
            value = float(raw)
        except ValueError:
            raise ValueError(f'{TRIAL_SECONDS_ENV} must be a finite positive number of seconds, got {raw!r}') from None
    return positive_seconds(value, TRIAL_SECONDS_ENV)


DEFAULT_TRIAL_SECONDS = trial_seconds_from_env()


def public_budget(total, generation, max_attempts):
    positive_seconds(total, 'Trial budget')
    positive_seconds(generation, 'Generation budget')
    if generation >= total:
        raise ValueError('Generation budget must be less than the total trial budget')
    if type(max_attempts) is not int or max_attempts < 1:
        raise ValueError('Generation attempts must be a positive integer')
    return {'total_budget_seconds': total, 'generation_budget_seconds': generation,
            'max_generation_attempts': max_attempts, 'generation_counts_toward_total': True}


def budget_digest(budget):
    return hashlib.sha256(json.dumps(budget, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def planner_objective(budget):
    return ('# Workflow objective and time budget\n'
        + WORKFLOW_OBJECTIVE + '\n\n'
        + f'Total time available for the task: {budget["total_budget_seconds"]:g} seconds.\n'
        + f'Submit the initial workflow within {budget["generation_budget_seconds"]:g} seconds, '
        + f'with at most {budget["max_generation_attempts"]} attempts.\n\n'
        + 'Initial planning, subsequent main-agent turns, worker execution, '
        'and verification all share the total task time limit.\n'
        'Retries do not reset these limits.\n')


def single_objective(total, remaining):
    positive_seconds(total, 'Trial budget')
    positive_seconds(remaining, 'Remaining execution budget')
    return (SOLVER_PRIORITY + '\n\n'
            f'Time available to complete the task: {remaining:.3f} seconds.\n')


def validate_generation_budget(generation, total, *, expected_objective=None, freeze=None):
    """Reject a different advertised budget before a candidate or worker is started."""
    positive_seconds(total, 'Trial budget')
    objective = generation.get('benchmark_objective_id')
    if expected_objective is not None and objective != expected_objective:
        raise ValueError('Generation benchmark objective differs from registration')
    if objective is None:
        if freeze and ('public_budget_sha256' in freeze or 'benchmark_objective_id' in freeze):
            raise ValueError('Frozen benchmark objective missing from generation audit')
        return  # Historical, explicitly unversioned artifacts keep their original contract.
    if objective != OBJECTIVE_ID:
        raise ValueError('Unsupported generation benchmark objective')
    budget = generation.get('public_budget')
    if not isinstance(budget, dict):
        raise ValueError('Generation public budget is missing')
    canonical = public_budget(budget.get('total_budget_seconds'), budget.get('generation_budget_seconds'),
                              budget.get('max_generation_attempts'))
    if budget != canonical or generation.get('generation_budget_seconds') != budget['generation_budget_seconds']:
        raise ValueError('Generation public budget audit is inconsistent')
    if budget['total_budget_seconds'] != total:
        raise ValueError('Execution trial budget differs from the budget disclosed to the generator')
    if freeze is not None and (freeze.get('benchmark_objective_id') != objective
                              or freeze.get('public_budget_sha256') != budget_digest(budget)):
        raise ValueError('Frozen public budget hash or objective changed')
