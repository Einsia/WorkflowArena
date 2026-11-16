"""Export patches without embedding Harbor's large generated datasets in Git deltas."""
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess

DIAGNOSTIC_FILE_LIMIT = 8 * 1024 * 1024


def atomic_json(path, value):
    path = Path(path)
    temporary = path.with_name(path.name + '.tmp')
    temporary.write_text(json.dumps(value, sort_keys=True, indent=2) + '\n')
    temporary.replace(path)


def save_execution_checkpoint(output, state, config):
    """Persist the model outcome before any fallible artifact/export operation."""
    record = {
        'task_id': config['task_id'], 'model': config['model'],
        'runtime_completed': state['completed'], 'runtime_error': state.get('error'),
        'seconds': state.get('seconds'), 'main_turns': state.get('main_turns', []),
        'workers': state.get('workers', []), 'main_agent_usage': state.get('planner_usage', {}),
        'workflow_rounds': state.get('rounds', []), 'export_status': 'pending',
        'execution_record_stage': 'model_finished_before_export',
    }
    atomic_json(Path(output) / 'execution.json', record)
    return record


def export_patch(env, workspace, output):
    workspace, output = Path(workspace), Path(output)
    initial = env['initial_head']
    # Artifact-based adapters grade their independent archive, not candidate.patch.
    import harbor_benchmark as harbor
    artifact_based = env.get('adapter') == harbor.ADAPTER
    subprocess.run(['git', 'add', '-N', '.'], cwd=workspace, check=True, capture_output=True)
    omitted = []
    paths = None
    if artifact_based:
        names = subprocess.check_output(
            ['git', 'diff', '--no-renames', '--name-only', '-z', initial, '--', '.', ':(exclude)instruction.md'],
            cwd=workspace).split(b'\0')
        names = [os.fsdecode(name) for name in names if name]
        baseline = {}
        raw = subprocess.check_output(['git', 'ls-tree', '-r', '-l', '-z', initial], cwd=workspace)
        for entry in raw.split(b'\0'):
            if not entry:
                continue
            metadata, name = entry.split(b'\t', 1)
            size = metadata.split()[-1]
            baseline[os.fsdecode(name)] = int(size) if size != b'-' else 0
        paths = []
        for name in names:
            file = workspace / name
            size = 0
            try:
                info = file.lstat()
                size = info.st_size if stat.S_ISREG(info.st_mode) else 0
            except FileNotFoundError:
                pass
            if max(size, baseline.get(name, 0)) > DIAGNOSTIC_FILE_LIMIT:
                omitted.append({'path': name, 'bytes': size, 'baseline_bytes': baseline.get(name, 0)})
            else:
                paths.append(name)
    temporary = output / 'candidate.patch.tmp'
    with temporary.open('wb') as stream:
        if paths is None:
            subprocess.run(['git', 'diff', '--binary', initial, '--', '.', ':(exclude)instruction.md'],
                           cwd=workspace, stdout=stream, check=True)
        else:
            # Bound both argv size and individual diff input size. No binary delta compression.
            for start in range(0, len(paths), 64):
                subprocess.run(['git', '--literal-pathspecs', 'diff', '--no-ext-diff', '--no-textconv',
                                '--no-renames', initial, '--', *paths[start:start + 64]],
                               cwd=workspace, stdout=stream, check=True)
    patch = output / 'candidate.patch'
    temporary.replace(patch)
    digest = hashlib.sha256()
    with patch.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
    record = {'version': 1, 'patch_role': 'diagnostic_only' if artifact_based else 'replay',
              'authoritative_candidate': 'candidate-artifacts.tar' if artifact_based else 'candidate.patch',
              'omitted_large_files': omitted, 'patch_sha256': digest.hexdigest(), 'patch_bytes': patch.stat().st_size}
    atomic_json(output / 'candidate-patch.json', record)
    return record
