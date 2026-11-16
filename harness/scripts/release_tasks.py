"""Materialize hash-verified public task packages for the runtime."""
import hashlib
import importlib.util
import json
import os
import shutil
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CACHE = Path(os.environ.get('WORKFLOWARENA_TASK_CACHE', ROOT / 'harness/.vendor/tasks')).resolve()


def snapshot(task_id, version=None):
    rows = [json.loads(line) for line in (ROOT / 'benchmark/manifest.jsonl').read_text().splitlines()]
    row = next((r for r in rows if r['task_id'] == task_id), None)
    if row is None:
        raise ValueError('Unknown canonical task ID: ' + task_id)
    records = [json.loads(line) for line in (ROOT / 'benchmark/provenance/files.jsonl').read_text().splitlines()]
    files = {}
    for r in records:
        for prefix, dest in [(row['path'] + '/', ''), (row['evaluation_path'] + '/', 'tests/')]:
            if r['path'].startswith(prefix):
                files[dest + r['path'][len(prefix):]] = r['sha256']
    meta = {'task_id': task_id, 'files': files, 'reward': {'kind': 'continuous'}}
    data = (json.dumps(meta, sort_keys=True, indent=2) + '\n').encode()
    digest = hashlib.sha256(data).hexdigest()
    if version is not None and version != digest:
        raise ValueError('Requested task version differs from the current release')
    target = CACHE / task_id / digest[:16]
    if not target.exists():
        staging = CACHE / ('.staging-' + uuid.uuid4().hex)
        spec = importlib.util.spec_from_file_location('materialize_tasks', ROOT / 'scripts/materialize_tasks.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        # The public materializer requires output outside the release checkout.
        # Runtime cache is private and ignored; use an external temporary directory.
        import tempfile
        with tempfile.TemporaryDirectory(prefix='workflowarena-') as temporary:
            module.materialize(ROOT, Path(temporary) / 'tasks', [task_id])
            staging.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(Path(temporary) / 'tasks' / task_id), staging)
        (staging / 'workflowarena.json').write_bytes(data)
        (staging / 'snapshot.json').write_text(json.dumps({'task_id': task_id, 'sha256': digest}) + '\n')
        target.parent.mkdir(parents=True, exist_ok=True)
        staging.rename(target)
    if (target / 'workflowarena.json').read_bytes() != data:
        raise ValueError('Task snapshot metadata changed')
    actual = {str(p.relative_to(target)) for p in target.rglob('*') if p.is_file()} - {'workflowarena.json', 'snapshot.json'}
    if actual != set(files):
        raise ValueError('Task snapshot file set changed')
    for name, expected in files.items():
        p = target / name
        if p.is_symlink() or not p.resolve().is_relative_to(target.resolve()):
            raise ValueError('Unsafe snapshot path')
        h = hashlib.sha256()
        with p.open('rb') as stream:
            for block in iter(lambda: stream.read(4 * 1024 * 1024), b''):
                h.update(block)
        if h.hexdigest() != expected:
            raise ValueError('Task snapshot content changed: ' + name)
    return target
