"""Durable Workflow observations and an offline analysis index (no model calls)."""
import hashlib
import json
from pathlib import Path
import time


def save(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n')
    temporary.replace(path)


def read(path, default=None):
    path = Path(path)
    return json.loads(path.read_text()) if path.exists() else default


def event(manager, kind, **values):
    # All callers serialize through the manager's reentrant condition lock.
    with manager.condition:
        row = {'event': kind, 'elapsed_seconds': time.monotonic() - manager.begin,
               'timestamp_unix': time.time(), 'main_turn': getattr(manager, 'main_turn', None), **values}
        with (manager.output / 'workflow-events.jsonl').open('a') as stream:
            stream.write(json.dumps(row, ensure_ascii=False) + '\n')
        return row


def snapshot_drafts(manager, turn):
    """Capture even unsubmitted drafts at native main-turn boundaries, without changing execution."""
    from dynamic_workflow import snapshot_scripts
    destination = manager.output / 'workflow-drafts' / f'{turn:03d}'
    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        hashes = snapshot_scripts(manager.control, destination)
        event(manager, 'draft_snapshot', path=str(destination.relative_to(manager.output)), files=hashes)
    except (OSError, ValueError) as exc:
        event(manager, 'draft_snapshot_failed', error=str(exc))


def run_record(manager, task):
    state = task.get('state') or {}
    row = {'run_id': task['id'], 'round': task['number'], 'main_turn': task.get('main_turn'),
           'status': task['status'], 'cleanup_verified': task['cleanup_safe'],
           'started_seconds': task['started'] - manager.begin,
           'finished_seconds': task.get('finished_seconds'),
           'script': str(task['version'].relative_to(manager.output)), 'script_sha256': task['digest'],
           'source_root': str(task['sources'].relative_to(manager.output)), 'source_hashes': task['hashes'],
           'invocation': task['invocation'], 'resume_from_run_id': task['invocation'].get('resumeFromRunId'),
           'worker_calls': len(state.get('workers', [])), 'error': state.get('error'),
           'result': state.get('result')}
    save(task['folder'] / 'workflow-record.json', row)
    return row


def build_index(execution):
    execution = Path(execution)
    summary = read(execution / 'execution.json', {})
    runs = []
    for folder in sorted((execution / 'rounds').glob('*')):
        row = read(folder / 'workflow-record.json')
        if row is None:
            proposed = folder / 'proposed-workflow.js'
            row = {'round': int(folder.name), 'status': 'not_launched', 'run_id': None,
                   'script': str(proposed.relative_to(execution)) if proposed.exists() else None,
                   'script_sha256': hashlib.sha256(proposed.read_bytes()).hexdigest() if proposed.exists() else None,
                   'invocation': read(folder / 'submitted-invocation.json'),
                   'validation': read(folder / 'validation.json')}
        row['workers'] = [w for w in summary.get('workers', []) if w.get('workflow_round') == row['round']]
        runs.append(row)
    # Frozen workflow ablations have no BackgroundTasks manager.
    if not runs and (execution / 'workflow.js').exists():
        script = execution / 'workflow.js'
        runs.append({'run_id': summary.get('run_id'), 'round': 1, 'status': 'completed' if
                     summary.get('runtime_completed') else 'failed', 'script': 'workflow.js',
                     'script_sha256': hashlib.sha256(script.read_bytes()).hexdigest(),
                     'invocation': read(execution / 'invocation.json'), 'workers': summary.get('workers', [])})
    events, errors = [], []
    path = execution / 'workflow-events.jsonl'
    if path.exists():
        for number, line in enumerate(path.read_text().splitlines(), 1):
            try:
                events.append(json.loads(line))
            except ValueError:
                errors.append({'file': path.name, 'line': number, 'error': 'invalid_json'})
    result = {'version': 1, 'task_id': summary.get('task_id'), 'method': summary.get('method'),
              'worker_profile': summary.get('worker_profile'), 'runs': runs,
              'launched_runs': sum(r.get('run_id') is not None for r in runs),
              'workflow_tool_attempts': sum(e['event'] == 'tool_started' and e.get('tool') == 'Workflow' for e in events),
              'events': events, 'index_errors': errors,
              'capture_policy': 'all tool attempts; immutable launched sources; main-turn draft snapshots; raw execution logs',
              'topology_policy': 'source and observed traces retained; no inferred dependency graph'}
    save(execution / 'workflow-analysis.json', result)
    return result


def export_experiment(registration, output):
    """JSONL tables with stable join keys and exact submitted source, including unused Workflow trials."""
    import tarfile
    from contextlib import ExitStack
    from evaluation_registry import load
    import trial_archive
    registration, output = Path(registration), Path(output)
    config = load(registration)
    output.mkdir(parents=True, exist_ok=False)
    counts = {name: 0 for name in ('trials', 'workflows', 'sources', 'workers', 'tool-events')}
    with ExitStack() as stack:
        streams = {name: stack.enter_context((output / (name + '.jsonl')).open('w')) for name in counts}
        def emit(name, row):
            streams[name].write(json.dumps(row, ensure_ascii=False) + '\n')
            counts[name] += 1
        for trial in config['trials']:
            frozen = registration.parent / trial['folder'] / 'archive'
            profile = config['workers'][trial['worker_profile_id']]
            identity = {k: trial[k] for k in ('trial_id', 'task_id', 'method', 'worker_profile_id', 'execution_repeat_id')}
            identity.update(model=profile['model'], harness=profile['harness'], effort=profile['effort'])
            if not (frozen / 'manifest.json').exists():
                emit('trials', {**identity, 'archive_present': False, 'workflow_used': None})
                continue
            manifest, records = trial_archive.records(frozen)
            for name in ('workflow-analysis.json', 'evidence.tar'):
                if trial_archive.digest(frozen / name) != manifest['files'][name]['sha256']:
                    raise ValueError('Workflow evidence changed: ' + str(frozen / name))
            index = read(frozen / 'workflow-analysis.json')
            identity['archive_sha256'] = manifest['archive_sha256']
            emit('trials', {**identity, 'archive_present': True, 'workflow_used': index['launched_runs'] > 0,
                           'workflow_runs': index['launched_runs'], 'workflow_tool_attempts': index['workflow_tool_attempts'],
                           'execution_completed': manifest['execution_completed'],
                           'main_agent_usage': records['execution/execution.json'].get('main_agent_usage', {})})
            with tarfile.open(frozen / 'evidence.tar') as evidence:
                for row in index['runs']:
                    row = dict(row)
                    workers = row.pop('workers', [])
                    script = row.get('script')
                    if script:
                        member = evidence.getmember(script)
                        if not member.isfile():
                            raise ValueError('Workflow script must be an archived regular file')
                        content = evidence.extractfile(member).read()
                        if hashlib.sha256(content).hexdigest() != row['script_sha256']:
                            raise ValueError('Workflow source hash mismatch: ' + script)
                        row['source_code'] = content.decode('utf8')
                    emit('workflows', {**identity, **row})
                    for worker in workers:
                        emit('workers', {**identity, 'run_id': row['run_id'], **worker})
                    for path, expected in row.get('source_hashes', {}).items():
                        member = evidence.getmember(row['source_root'] + '/' + path)
                        if not member.isfile():
                            raise ValueError('Workflow dependency is not a regular file')
                        content = evidence.extractfile(member).read()
                        if hashlib.sha256(content).hexdigest() != expected:
                            raise ValueError('Workflow dependency hash mismatch')
                        emit('sources', {**identity, 'run_id': row['run_id'], 'path': path, 'sha256': expected,
                                         'content': content.decode('utf8', errors='replace')})
            for row in index['events']:
                emit('tool-events', {**identity, **row})
    save(output / 'manifest.json', {'version': 1, 'registration_sha256': config['registration_sha256'],
                                    'rows': counts, 'complete': True})
    return counts


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser(description='Export frozen Workflow source and behavior tables for analysis')
    parser.add_argument('--registration', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True, help='New output directory; never overwritten')
    args = parser.parse_args()
    print(json.dumps(export_experiment(args.registration, args.output)))
