"""Freeze a stopped trial before grading; restore candidates only into fresh directories."""
import hashlib
import json
from pathlib import Path, PurePosixPath
import shutil
import tarfile
import time
import uuid

ROOT = Path(__file__).resolve().parents[1]


def digest(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1 << 20), b''):
            h.update(block)
    return h.hexdigest()


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def write_json(path, value):
    Path(path).write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n')


def pack(source, target, exclude=()):
    """Do not follow candidate symlinks or use hardlinks to mutable execution files."""
    source = Path(source)
    skipped = []
    with tarfile.open(target, 'w', dereference=False) as archive:
        def visit(path, name):
            if any(name == p or name.startswith(p + '/') for p in exclude):
                return
            archive.inodes.clear()  # Store bytes for each regular file, never archive hardlinks.
            info = archive.gettarinfo(str(path), name)
            if not (info.isfile() or info.isdir() or info.issym()):
                skipped.append(name)
                return
            info.uid = info.gid = 0
            info.uname = info.gname = ''
            if info.isfile():
                try:
                    stream = path.open('rb')
                except PermissionError:
                    skipped.append(name)
                    return
                with stream:
                    archive.addfile(info, stream)
            else:
                archive.addfile(info)
            if info.isdir():
                # Candidate tests can leave directories their owner cannot list (tokio: mode 0244).
                # Keep the directory entry, record it, and never let it abort grading.
                try:
                    children = sorted(path.iterdir())
                except PermissionError:
                    skipped.append(name + '/')
                    return
                for child in children:
                    visit(child, name + '/' + child.name if name else child.name)
        for child in sorted(source.iterdir()):
            visit(child, child.name)
    return skipped


def unpack(source, target):
    """Allow image-path symlinks, but never write through an archive symlink or outside target."""
    target = Path(target)
    target.mkdir(parents=True, exist_ok=False)
    with tarfile.open(source) as archive:
        members = archive.getmembers()
        names = set()
        links = set()
        for member in members:
            path = PurePosixPath(member.name)
            if path.is_absolute() or '..' in path.parts or not path.parts or member.name in names:
                raise ValueError('Unsafe or duplicate archive path: ' + member.name)
            if not (member.isfile() or member.isdir() or member.issym()):
                raise ValueError('Unsupported archive member: ' + member.name)
            names.add(member.name)
            if member.issym():
                links.add(path)
        for member in members:
            path = PurePosixPath(member.name)
            if any(parent in links for parent in path.parents):
                raise ValueError('Archive member traverses a symlink: ' + member.name)
        for member in members:
            path = target / member.name
            path.parent.mkdir(parents=True, exist_ok=True)
            if member.isdir():
                path.mkdir(exist_ok=True)
            elif member.issym():
                path.symlink_to(member.linkname)
            else:
                with archive.extractfile(member) as src, path.open('xb') as dst:
                    shutil.copyfileobj(src, dst)
                path.chmod(member.mode & 0o777)
        # Keep directories writable for verifier preparation; preserve executable file bits above.


def implementation_record():
    files = sorted({*ROOT.glob('scripts/*.py'), *ROOT.glob('prompts/**/*.md'),
                    *ROOT.glob('tools/workflow-runtime/*.mjs'), *ROOT.glob('tools/workflow-runtime/*.json'),
                    *ROOT.glob('tools/workflow-generator/*.mjs'), *ROOT.glob('tools/workflow-generator/*.json')})
    return {str(path.relative_to(ROOT)): digest(path) for path in files}


def save_implementation(target):
    files = implementation_record()
    with tarfile.open(target, 'w') as archive:
        for name in files:
            archive.add(ROOT / name, arcname=name, recursive=False)
    return fingerprint(files)


def freeze(trial):
    trial = Path(trial).resolve()
    archive = trial / 'archive'
    if archive.exists():
        raise FileExistsError('Trial archive already exists; never replace a frozen candidate')
    if (trial / 'evaluation').exists() or (trial / 'evaluations').exists():
        raise ValueError('Cannot claim a pre-grading archive after grading has started')
    records = {}
    for name in ('prepared/environment.json', 'execution/execution.json', 'execution/execution-config.json',
                 'execution/execution-profile.json', 'registration.json',
                 'calibration-policy.json', 'generation.json'):
        path = trial / name
        if path.exists():
            records[name] = json.loads(path.read_text())
    execution = records['execution/execution.json']
    if execution.get('container_cleanup_verified') is not True:
        raise ValueError('Cannot freeze a candidate until container cleanup is verified')
    env = records['prepared/environment.json']
    artifact_only = False
    import harbor_benchmark as harbor
    if env.get('adapter') == harbor.ADAPTER and env.get('verifier_mode') == 'separate':
        _, cfg, _ = harbor.load(env['task_id'], env['package_workflowarena_sha256'])
        artifact_only = cfg.get('verifier', {}).get('environment_mode') == 'separate'
    if artifact_only:
        candidate = trial / 'execution/candidate-artifacts.tar'
        candidate_manifest = json.loads((trial / 'execution/candidate-artifacts.json').read_text())
        if digest(candidate) != candidate_manifest['sha256']:
            raise ValueError('Candidate artifact archive changed before freeze')
    from workflow_archive import build_index
    build_index(trial / 'execution')
    staging = trial / ('.archive-' + uuid.uuid4().hex)
    staging.mkdir()
    try:
        skipped = {'workspace': [] if artifact_only else pack(env['workspace'], staging / 'workspace.tar')}
        mounts = []
        for i, (src, dst, readonly) in enumerate([] if artifact_only else env.get('container_policy', {}).get('mounts', [])):
            name = f'mount-{i:03d}.tar'
            if not Path(src).is_dir():
                raise ValueError('Archive currently requires directory mounts: ' + str(src))
            skipped[name] = pack(src, staging / name)
            mounts.append({'archive': name, 'destination': dst, 'readonly': readonly})
        # The generic Go action cache is disposable; declared task mounts above are preserved in full.
        skipped['evidence'] = pack(trial / 'execution', staging / 'evidence.tar',
                                   exclude=('build-cache', 'candidate-artifacts.tar'))
        for name in ('candidate.patch', 'candidate-artifacts.tar', 'candidate-artifacts.json', 'workflow-analysis.json'):
            path = trial / 'execution' / name
            if path.exists():
                shutil.copyfile(path, staging / name)
        for name in ('execution-broker.jsonl', 'resource-pool.json', 'execution-start.json'):
            if (trial / name).is_file():
                shutil.copyfile(trial / name, staging / name)
        package_version = env.get('package_workflowarena_sha256')
        if package_version:
            import harbor_benchmark as harbor
            pack(harbor.package(env['task_id'], package_version), staging / 'task-package.tar')
        write_json(staging / 'records.json', records)
        if (trial / 'execution-implementation.tar').exists():
            shutil.copyfile(trial / 'execution-implementation.tar', staging / 'implementation.tar')
            implementation = json.loads((trial / 'execution-start.json').read_text())['implementation_sha256']
        else:
            implementation = save_implementation(staging / 'implementation.tar')
        manifest = {'version': 2 if artifact_only else 1,
                    'candidate_storage': 'declared_artifacts' if artifact_only else 'full_workspace', 'task_id': env.get('task_id', execution['task_id']),
                    'created_at_unix': time.time(), 'candidate_complete': not bool(skipped['workspace']) and
                    not any(skipped[m['archive']] for m in mounts),
                    'cleanup_verified': True, 'execution_completed': execution.get('runtime_completed'),
                    'package_version': package_version, 'mounts': mounts,
                    'execution_implementation_sha256': implementation,
                    'implementation_capture': 'before_execution' if (trial / 'execution-start.json').exists() else 'at_freeze',
                    'implementation_unchanged': implementation == fingerprint(implementation_record()),
                    'image_ids': {k: env.get(k) for k in ('environment_image_id', 'worker_image_id')},
                    'excluded': ['execution/build-cache (disposable action cache)'] + (['workspace and task mounts (separate verifier reads declared artifacts only)'] if artifact_only else []), 'special_files_skipped': skipped,
                    'files': {p.name: {'sha256': digest(p), 'bytes': p.stat().st_size} for p in sorted(staging.iterdir())}}
        manifest['archive_sha256'] = fingerprint(manifest)
        write_json(staging / 'manifest.json', manifest)
        for path in staging.iterdir():
            path.chmod(0o444)
        staging.rename(archive)
        return manifest
    except BaseException:
        shutil.rmtree(staging)
        raise


def verify(archive):
    archive = Path(archive)
    manifest = json.loads((archive / 'manifest.json').read_text())
    if manifest.get('version') not in (1, 2) or manifest.get('archive_sha256') != fingerprint(
            {k: v for k, v in manifest.items() if k != 'archive_sha256'}):
        raise ValueError('Archive manifest hash/version mismatch')
    if manifest.get('version') == 2:
        if manifest.get('candidate_storage') != 'declared_artifacts' or manifest.get('mounts'):
            raise ValueError('Unsupported artifact-only archive layout')
        if not {'candidate-artifacts.tar', 'candidate-artifacts.json', 'records.json', 'task-package.tar'} <= manifest['files'].keys():
            raise ValueError('Incomplete artifact-only archive')
    for name, record in manifest['files'].items():
        if PurePosixPath(name).name != name or (archive / name).is_symlink():
            raise ValueError('Invalid archive file name')
        if digest(archive / name) != record['sha256']:
            raise ValueError('Frozen archive changed: ' + name)
    if not manifest['candidate_complete']:
        raise ValueError('Candidate has unsupported special files; archive is diagnostic only')
    return manifest


def records(archive):
    """Verify small frozen records for summary regeneration without reading multi-GB candidate archives."""
    archive = Path(archive)
    manifest = json.loads((archive / 'manifest.json').read_text())
    if manifest.get('archive_sha256') != fingerprint({k: v for k, v in manifest.items() if k != 'archive_sha256'}):
        raise ValueError('Archive manifest hash mismatch')
    if digest(archive / 'records.json') != manifest['files']['records.json']['sha256']:
        raise ValueError('Frozen execution records changed')
    return manifest, json.loads((archive / 'records.json').read_text())


def restore(archive, target, manifest):
    archive, target = Path(archive), Path(target)
    target.mkdir(parents=True, exist_ok=False)
    records = json.loads((archive / 'records.json').read_text())
    env = records['prepared/environment.json']
    if manifest.get('candidate_storage') == 'declared_artifacts':
        import harbor_benchmark as harbor
        if env.get('adapter') != harbor.ADAPTER or env.get('verifier_mode') != 'separate':
            raise ValueError('Artifact-only archive requires a separate Harbor verifier')
        (target / 'workspace').mkdir()
    else:
        unpack(archive / 'workspace.tar', target / 'workspace')
    env['workspace'] = str((target / 'workspace').resolve())
    mounts = []
    for i, item in enumerate(manifest['mounts']):
        folder = target / 'mounts' / str(i)
        unpack(archive / item['archive'], folder)
        mounts.append([str(folder.resolve()), item['destination'], item['readonly']])
    env.setdefault('container_policy', {})['mounts'] = mounts
    for name, record in records.items():
        path = target / name
        path.parent.mkdir(parents=True, exist_ok=True)
        write_json(path, record)
    (target / 'execution').mkdir(exist_ok=True)
    for name in ('candidate.patch', 'candidate-artifacts.tar', 'candidate-artifacts.json'):
        if (archive / name).exists():
            shutil.copyfile(archive / name, target / 'execution' / name)
    return env
