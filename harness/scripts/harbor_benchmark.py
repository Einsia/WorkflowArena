"""Task image preparation, workspace isolation and native verifier execution."""
import argparse
import hashlib
import io
import json
import math
import os
from pathlib import Path, PurePosixPath
import shlex
import shutil
import subprocess
import tarfile
import time
import tomllib
import uuid

ROOT = Path(__file__).resolve().parents[1]
COLLECTION = ROOT.parent
from release_tasks import CACHE as SNAPSHOTS
ADAPTER = 'workflowarena-harbor-v1'
DOCKER = os.environ.get('DOCKER') or shutil.which('docker') or str(Path.home()/'.docker/bin/docker')
# Non-hidden top-level inputs above this size stay in the image (read-only), linked from the workspace.
READ_ONLY_BYTES = int(os.environ.get('WFA_HARBOR_READ_ONLY_BYTES', 256 * 1024**2))
# Every deterministic verifier here finishes in minutes (longest observed: 655 s for a Lean rebuild), so the
# packaged `[verifier].timeout_sec` (up to 4 h) is an author-side ceiling, not a measurement. A single uniform
# cap bounds how long one stuck verifier can hold a batch; exceeding it is an infrastructure error, never a score.
VERIFIER_TIMEOUT_SECONDS = 3600
DEFAULT_TMP = '4g'
RO_ROOT = '/opt/workflowarena-ro'
# Build caches that must stay writable but never enter Git, patches or worker worktree snapshots.
GIT_EXCLUDES = ['.lake/', '__pycache__/']
GIT_CEILING = '/testbed'


def run(argv, *, input=None, timeout=3600, check=True, cwd=None):
    p = subprocess.run(argv, input=input, capture_output=True, timeout=timeout, cwd=cwd)
    if check and p.returncode:
        raise RuntimeError(f'{argv[:4]} failed ({p.returncode}): {p.stderr[-3000:].decode(errors="replace")}')
    return p


def save(path, data):
    text = json.dumps(data, indent=2, ensure_ascii=False) + '\n'

    def write():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        if path.read_text() != text:
            raise OSError('Short write: ' + str(path))
    retry(write)


def retry(function, attempts=8, errors=(OSError,)):
    # The shared collection filesystem intermittently fails reads with EIO/ECOMM (or returns truncated data,
    # which callers that parse inside `function` see as ValueError).
    for attempt in range(attempts):
        try:
            return function()
        except FileNotFoundError:
            raise
        except errors:
            if attempt == attempts - 1:
                raise
            time.sleep(2 * (attempt + 1))


def read_json(path):
    return retry(lambda: json.loads(Path(path).read_text()), errors=(OSError, ValueError))


def sha256_file(path):
    def digest_once():
        digest = hashlib.sha256()
        with open(path, 'rb') as handle:
            for block in iter(lambda: handle.read(1 << 20), b''):
                digest.update(block)
        return digest.hexdigest()
    return retry(digest_once)


# Transient failures of the shared (BeeGFS) filesystem; a calibration step that hit one is redone.
TRANSIENT_ERRORS = ('[Errno 70]', '[Errno 5]', 'Communication error on send', 'Short write',
                    'Expecting value: line 1 column 1 (char 0)')  # an empty (truncated) read


def transient(message):
    return bool(message) and any(marker in str(message) for marker in TRANSIENT_ERRORS)


def load(task, version=None):
    folder = package(task, version)
    cfg = retry(lambda: tomllib.loads((folder / 'task.toml').read_text()), errors=(OSError, ValueError))
    meta = read_json(folder / 'workflowarena.json')
    return folder, cfg, meta


def proxy_args():
    proxy = os.environ.get('WFS_BUILD_PROXY')
    if proxy is None:
        p = run([DOCKER, 'info', '-f', '{{.HTTPSProxy}}'], check=False, timeout=30)
        proxy = p.stdout.decode().strip() if p.returncode == 0 else ''
    args = []
    if proxy:
        for key in ('http_proxy', 'https_proxy', 'HTTP_PROXY', 'HTTPS_PROXY'):
            args += ['--build-arg', f'{key}={proxy}']
        args += ['--build-arg', 'no_proxy=localhost,127.0.0.1']
    for kv in filter(None, os.environ.get('WFS_EXTRA_BUILD_ARGS', '').split(',')):
        args += ['--build-arg', kv.strip()]
    return args


def tree_digest(folder):
    digest = hashlib.sha256()
    for p in sorted(folder.rglob('*')):
        if p.is_file():
            digest.update(str(p.relative_to(folder)).encode() + b'\0' + sha256_file(p).encode() + b'\0')
    return digest.hexdigest()


def https_apt_dockerfile(context):
    """Temporary Dockerfile that switches apt sources to https after each FROM (hosts whose proxy blocks http apt)."""
    dockerfile = context / 'Dockerfile'
    if not dockerfile.exists() or 'apt-get update' not in dockerfile.read_text():
        return None
    lines = []
    for line in dockerfile.read_text().splitlines():
        lines.append(line)
        if line.strip().upper().startswith('FROM '):
            lines.append("RUN find /etc/apt -type f \\( -name '*.list' -o -name '*.sources' \\) "
                         "-exec sed -i 's#http://#https://#g' {} + || true")
    build_file = context / 'Dockerfile.wfa-https-apt'
    build_file.write_text('\n'.join(lines) + '\n')
    return build_file


def image(context, tag, timeout, log):
    """Build (or reuse) an image whose tag carries the content digest of its context."""
    tag = f'{tag}-{tree_digest(context)[:16]}'
    if run([DOCKER, 'image', 'inspect', tag], check=False, timeout=60).returncode:
        log.parent.mkdir(parents=True, exist_ok=True)
        build_file = https_apt_dockerfile(context) if os.environ.get('WFA_HTTPS_APT') else None
        # The legacy builder (Docker without buildx, older Docker hosts) rejects --progress.
        build_cmd = [DOCKER, 'build', '--network', 'host',
                     *([] if os.environ.get('WFA_DOCKER_LEGACY_BUILDER') else ['--progress=plain'])]
        if build_file is not None:
            build_cmd += ['-f', str(build_file)]
        build_cmd += [*proxy_args(), '-t', tag, str(context)]
        try:
            with open(log, 'wb') as out:
                p = subprocess.run(build_cmd, stdout=out, stderr=subprocess.STDOUT, timeout=timeout)
        finally:
            if build_file is not None:
                build_file.unlink(missing_ok=True)
        if p.returncode:
            raise RuntimeError(f'Image build failed: {tag}; see {log}')
    return tag, json.loads(run([DOCKER, 'image', 'inspect', tag]).stdout)[0]['Id']


def under(path, root):
    return PurePosixPath(path) == PurePosixPath(root) or PurePosixPath(root) in PurePosixPath(path).parents


def layout(cfg):
    """Map container roots to workspace subpaths: workdir -> '.', artifact roots outside it -> a top-level name."""
    workdir = cfg.get('environment', {}).get('workdir') or '/workspace'
    roots = {workdir: ''}
    for artifact in cfg.get('artifacts', []):
        if not any(under(artifact, r) for r in roots):
            if under(workdir, artifact):
                raise ValueError(f'Artifact {artifact} contains the workdir {workdir}; unsupported layout')
            name = artifact.strip('/').replace('/', '-')
            if name in roots.values():
                raise ValueError(f'Artifact roots collide in the workspace as {name!r}: {artifact}')
            roots[artifact] = name
    artifacts = []
    for artifact in cfg.get('artifacts', []):
        root = max((r for r in roots if under(artifact, r)), key=len)
        rel = PurePosixPath(roots[root]) / PurePosixPath(artifact).relative_to(root)
        artifacts.append({'path': artifact, 'workspace_path': str(rel)})
    return workdir, roots, artifacts


def sizes(image_id, root):
    script = f'cd {shlex.quote(root)} 2>/dev/null || exit 0; for e in * .[!.]* ..?*; do [ -e "$e" ] || [ -L "$e" ] || continue; printf "%s\\0" "$(du -sb -- "$e" | cut -f1)" "$e"; done'
    out = run([DOCKER, 'run', '--rm', '--network', 'none', '--entrypoint', 'sh', image_id, '-c', script], timeout=1800).stdout
    parts = out.split(b'\0')[:-1]
    return {parts[i + 1].decode(): int(parts[i]) for i in range(0, len(parts), 2)}


def extract(container, root, destination, skip):
    """Stream `docker cp container:root -` into destination, skipping relocated top-level entries."""
    destination.mkdir(parents=True, exist_ok=True)
    proc = subprocess.Popen([DOCKER, 'cp', f'{container}:{root}/.', '-'], stdout=subprocess.PIPE)
    try:
        with tarfile.open(fileobj=proc.stdout, mode='r|') as tf:
            for member in tf:
                parts = PurePosixPath(member.name).parts
                parts = parts[1:] if parts and parts[0] == '.' else parts
                if not parts:
                    continue
                if any(under(str(PurePosixPath(*parts)), excluded) for excluded in skip):
                    continue
                if member.isdev():
                    continue
                member.name = str(PurePosixPath(*parts))
                tf.extract(member, destination, filter='tar')
    finally:
        if proc.wait():
            raise RuntimeError(f'docker cp {root} failed')


def init_git(workspace, excludes=()):
    run(['git', 'init', '-q'], cwd=workspace)
    (workspace / '.git/info').mkdir(parents=True, exist_ok=True)
    (workspace / '.git/info/exclude').write_text(''.join(p + '\n' for p in [*GIT_EXCLUDES, *excludes]))
    # Nested repositories inside ignored build trees (e.g. CMake-fetched deps) never enter Git; others would
    # become gitlinks whose content is missing from patches and worktrees.
    nested = [p for p in workspace.rglob('.git') if p.parent != workspace]
    for path in nested:
        if run(['git', 'check-ignore', '-q', str(path.relative_to(workspace))], cwd=workspace, check=False).returncode:
            raise ValueError('Workspace contains nested Git metadata: ' + str(path.relative_to(workspace)))
    for args in [['config', 'user.email', 'runtime@workflowarena.local'], ['config', 'user.name', 'WorkflowArena'],
                 ['add', '-A', '.'], ['commit', '-q', '--allow-empty', '-m', 'Isolated benchmark initial state']]:
        run(['git', *args], cwd=workspace)
    return run(['git', 'rev-parse', 'HEAD'], cwd=workspace).stdout.decode().strip()


def memory_mb(value, default):
    return f'{int(value or default)}m'


def verifier_resources(cfg):
    resources = cfg.get('verifier', {}).get('environment', {})
    return {'cpus': resources.get('cpus', 2), 'memory': memory_mb(resources.get('memory_mb'), 4096)}


def resource_requests(env):
    """Container requests (cpus, Docker memory string) a trial of this task makes; checked against host capacity."""
    return [env['task_resources'], env.get('verifier_resources') or env['task_resources']]


def prepare(task, output, version=None, *, defer_judge=False):
    output = Path(output)
    output.mkdir(parents=True, exist_ok=False)
    folder, cfg, meta = load(task, version)
    problems = eligibility(cfg, meta, defer_judge=defer_judge)
    if problems:
        raise ValueError(f'{task} is not scoreable: ' + '; '.join(problems))
    env_cfg = cfg.get('environment', {})
    build_timeout = env_cfg.get('build_timeout_sec', 3600)
    env_tag, env_id = image(folder / 'environment', 'workflowarena-env:' + task, build_timeout, SNAPSHOTS / 'logs' / (task + '-env.log'))
    workdir, roots, artifacts = layout(cfg)
    writable_paths = overrides(task).get('writable_paths', [])
    workspace_caches = [str(PurePosixPath(sub) / PurePosixPath(path).relative_to(root))
                        for root, sub in roots.items() for path in writable_paths if under(path, root)]
    if '.' in workspace_caches:
        raise ValueError('A writable cache cannot replace the entire workspace root')
    workspace = output / 'workspace'
    relocated = []
    container = 'wfa-extract-' + uuid.uuid4().hex[:12]
    run([DOCKER, 'create', '--name', container, env_id, 'true'], timeout=120)
    try:
        for root, sub in roots.items():
            skip = {str(PurePosixPath(path).relative_to(root)) for path in writable_paths if under(path, root)}
            entries = sizes(env_id, root)
            if not sub:
                clashes = sorted(set(entries) & set(roots.values()))
                if clashes:
                    raise ValueError(f'Artifact root workspace names clash with workdir entries: {clashes}')
            for entry, size in entries.items():
                path = str(PurePosixPath(root) / entry)
                # Writable caches are extracted separately; neither they nor their parents can
                # become read-only links. This also handles caches nested below a top-level entry.
                if any(under(path, cache) or under(cache, path) for cache in writable_paths):
                    continue
                if (size >= READ_ONLY_BYTES and not entry.startswith('.')
                        and not any(under(a['path'], path) or under(path, a['path']) for a in artifacts)):
                    skip.add(entry)
                    relocated.append({'path': path, 'image_path': f'{RO_ROOT}/{sub or "root"}/{entry}', 'bytes': size,
                                      'workspace_path': str(PurePosixPath(sub) / entry) if sub else entry})
            extract(container, root, workspace / sub if sub else workspace, skip)
        writable = []
        for index_, path in enumerate(writable_paths):
            host = output / 'writable' / str(index_)
            extract(container, path, host, set())
            writable.append({'path': path, 'host': str(host.resolve())})
    finally:
        run([DOCKER, 'rm', '-f', container], check=False, timeout=120)
    if relocated and any(under(RO_ROOT, w['path']) for w in writable):
        raise ValueError('A writable path would hide the read-only inputs under ' + RO_ROOT)
    for item in relocated:
        link = workspace / item['workspace_path']
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(item['image_path'])
    for path in workspace_caches:
        (workspace / path).mkdir(parents=True, exist_ok=True)
    if (workspace / 'instruction.md').exists():
        raise ValueError('Task workspace already contains instruction.md, which the runtime owns')
    commands = ['set -e', f'mkdir -p {RO_ROOT}']
    for item in relocated:
        commands.append(f'mkdir -p {shlex.quote(str(PurePosixPath(item["image_path"]).parent))}')
        commands.append(f'mv {shlex.quote(item["path"])} {shlex.quote(item["image_path"])}')
    commands.append(f'chmod -R a+rX {RO_ROOT}')
    # Some images link /testbed to the workdir; /testbed must be a plain mount point.
    commands.append('if [ -L /testbed ]; then rm /testbed; fi && mkdir -p /testbed')
    for root, sub in sorted(roots.items(), key=lambda kv: -len(kv[0])):
        target = '/testbed' + ('/' + sub if sub else '')
        commands.append(f'rm -rf {shlex.quote(root)} && mkdir -p {shlex.quote(str(PurePosixPath(root).parent))} '
                        f'&& ln -s {shlex.quote(target)} {shlex.quote(root)}')
    context = output / 'worker-image'
    context.mkdir()
    # /testbed is the runtime's Git repository, but the task directories it now holds were not inside one in
    # the task image: stop Git discovery at /testbed so e.g. `cd /work && git apply` keeps patching /work instead
    # of resolving paths against /testbed and silently skipping them.
    (context / 'Dockerfile').write_text(f'FROM {env_tag}\nUSER root\nRUN {" && ".join(commands[1:]) if len(commands) > 1 else "true"}\n'
                                        f'ENV GIT_CEILING_DIRECTORIES={GIT_CEILING}\n'
                                        'WORKDIR /testbed\nENTRYPOINT []\nCMD ["bash"]\n')
    worker_tag = f'workflowarena-worker:{task}-{hashlib.sha256((context / "Dockerfile").read_bytes()).hexdigest()[:16]}'
    if run([DOCKER, 'image', 'inspect', worker_tag], check=False, timeout=60).returncode:
        p = run([DOCKER, 'build', '--network', 'none', '-t', worker_tag, str(context)], check=False, timeout=build_timeout)
        (context / 'build.log').write_bytes(p.stdout + p.stderr)
        if p.returncode:
            raise RuntimeError('Worker image build failed; inspect ' + str(context / 'build.log'))
    worker_id = json.loads(run([DOCKER, 'image', 'inspect', worker_tag]).stdout)[0]['Id']
    head = init_git(workspace, ['/' + path + '/' for path in workspace_caches])
    metadata = {
        'task_id': task, 'adapter': ADAPTER, 'harbor_task': cfg['task']['name'], 'workspace': str(workspace.resolve()),
        'initial_head': head, 'worker_image': worker_tag, 'worker_image_id': worker_id,
        'environment_image': env_tag, 'environment_image_id': env_id, 'platform': 'linux/amd64',
        'package_workflowarena_sha256': sha256_file(folder / 'workflowarena.json'),
        'package_snapshot': str(folder), 'workdir': workdir, 'roots': [{'path': r, 'workspace_path': s or '.'} for r, s in roots.items()],
        'artifacts': artifacts, 'read_only_inputs': relocated, 'writable_paths': writable,
        'workspace_cache_paths': workspace_caches,
        'reward_kind': meta['reward']['kind'], 'eligibility_problems': problems,
        'judge_preflight_deferred': bool(defer_judge and judged(cfg, meta)),
        'task_resources': {'cpus': env_cfg.get('cpus', 2), 'memory': memory_mb(env_cfg.get('memory_mb'), 4096)},
        'verifier_resources': verifier_resources(cfg),
        'container_policy': {'tmp_size': overrides(task).get('tmp_size', DEFAULT_TMP),
                             'workspace_mountpoints': workspace_caches,
                             'mounts': [[w['host'], w['path'], False] for w in writable]},
        'declared_agent_timeout_sec': cfg.get('agent', {}).get('timeout_sec'),
        'verifier_mode': cfg.get('verifier', {}).get('environment_mode', 'separate'),
        'hidden_test_policy': 'tests/ and solution/ exist only in the host snapshot and the separate verifier image (shared mode: the host snapshot only, mounted read-only at grading time)',
        'git_history': 'only fresh isolated initial commit; build caches excluded: ' + ', '.join([*GIT_EXCLUDES, *workspace_caches]),
        'git_ceiling_directories': GIT_CEILING}
    save(output / 'environment.json', metadata)
    return metadata


def instruction(task, env, budget_seconds, destination):
    """Public statement: a runtime note that supersedes packaged budgets, then the original instruction."""
    folder, cfg, meta = load(task, env['package_workflowarena_sha256'])
    links = [f'`{r["path"]}` is `/testbed`' + ('' if r['workspace_path'] == '.' else f'/{r["workspace_path"]}')
             for r in env['roots']]
    resources = env['task_resources']
    note = [
        '> **Runtime note (WorkflowArena).** This note supersedes any time, CPU, memory or tool-availability statement below.',
        f'> - Your working directory `/testbed` is the task directory: {"; ".join(links)} (links), so every path in the task text works unchanged.',
        f'> - Wall-clock budget for the whole trial: {budget_seconds / 3600:g} hours, shared by you and any workers you start.',
        f'> - Each container has {resources["cpus"]} CPUs and {resources["memory"][:-1]} MB of memory. There is no network access.',
        ('> - The final contents of your working tree are graded in place, as they are when the trial ends.'
         if env.get('verifier_mode') == 'shared' else
         '> - Only these paths are graded, as they are when the trial ends: ' + ', '.join(f'`{a["path"]}`' for a in env['artifacts']) + '.')]
    if env['read_only_inputs']:
        note.append('> - These large inputs are read-only: ' + ', '.join(f'`{r["path"]}`' for r in env['read_only_inputs']) + '.')
    destination = Path(destination)
    destination.write_text('\n'.join(note) + '\n\n' + (folder / 'instruction.md').read_text())
    return destination


def safe_member(member, artifact):
    """Reject links that would let the verifier read outside the submitted artifact (e.g. hidden gold)."""
    if member.islnk():
        return under('/' + member.linkname, artifact)
    if not member.issym():
        return member.isfile() or member.isdir()
    target = PurePosixPath(member.linkname)
    if target.is_absolute():
        return False
    resolved = PurePosixPath('/') / member.name
    parts = []
    for part in (resolved.parent / target).parts[1:]:
        if part == '..':
            if not parts:
                return False
            parts.pop()
        elif part != '.':
            parts.append(part)
    return under('/' + '/'.join(parts), artifact)


def inside(path, root):
    """Whether host path `path`, with every symlink resolved, stays within host directory `root`."""
    real, base = os.path.realpath(path), os.path.realpath(root)
    return real == base or real.startswith(base.rstrip('/') + '/')


def linked_component(workspace, host):
    """The first symlinked path component from the workspace root down to `host` (inclusive), if any."""
    current = Path(workspace)
    for part in Path(host).relative_to(workspace).parts:
        current = current / part
        if current.is_symlink():
            return current
    return None


def export_candidate(env, workspace, output):
    """Archive the declared artifacts from the final workspace with their container paths."""
    workspace, output = Path(workspace), Path(output)
    manifest = {'adapter': ADAPTER, 'artifacts': [], 'rejected_links': []}
    archive = output / 'candidate-artifacts.tar'
    with tarfile.open(archive, 'w') as tf:
        for item in env['artifacts']:
            host = workspace / item['workspace_path']
            present = host.exists() or host.is_symlink()
            manifest['artifacts'].append({'path': item['path'], 'present': present})
            if not present:
                continue
            # A link anywhere on the way to the artifact (or the artifact itself) would make this trusted
            # exporter read whatever it points to.
            if linked_component(workspace, host) or not inside(host, workspace):
                manifest['rejected_links'].append(item['path'])
                continue
            paths = [host] + (sorted(host.rglob('*')) if host.is_dir() else [])
            for p in paths:
                if any(under(str(p.relative_to(workspace)), cache)
                       for cache in env.get('workspace_cache_paths', [])):
                    continue
                arcname = item['path'].lstrip('/') + ('' if p == host else '/' + str(p.relative_to(host)))
                member = tf.gettarinfo(str(p), arcname)
                # Lexical checks miss chains through earlier links (b -> ., p -> b/.., ...); the host layout mirrors
                # the container's, so resolving the link on the host decides where the verifier would land.
                if (member is None or not safe_member(member, item['path'])
                        or (member.issym() and not inside(p, host))):
                    manifest['rejected_links'].append('/' + arcname)
                    continue
                member.uid = member.gid = 0
                member.uname = member.gname = 'root'
                if member.isfile():
                    with open(p, 'rb') as handle:
                        tf.addfile(member, handle)
                else:
                    tf.addfile(member)
    manifest['sha256'] = sha256_file(archive)
    save(output / 'candidate-artifacts.json', manifest)
    return manifest


def container_run(env, workspace, argv, timeout, mounts=()):
    """Run a command under the worker container boundary (non-root, read-only image, no network)."""
    policy = env['container_policy']
    name = 'wfa-task-' + uuid.uuid4().hex[:12]
    command = [DOCKER, 'run', '--rm', '--name', name, '--network', 'none', '--read-only', '--cap-drop', 'ALL',
               '--security-opt', 'no-new-privileges', '--user', f'{os.getuid()}:{os.getgid()}',
               '--cpus', str(env['task_resources']['cpus']), '--memory', env['task_resources']['memory'],
               '--tmpfs', f'/tmp:rw,nosuid,size={policy["tmp_size"]}',
               '--tmpfs', f'/root:rw,nosuid,size=1g,uid={os.getuid()},gid={os.getgid()},mode=0700',
               '--env', 'HOME=/root', '--workdir', '/testbed', '--entrypoint', argv[0]]
    for src, dst, readonly in [(Path(workspace).resolve(), '/testbed', False), *policy['mounts'], *mounts]:
        if ',' in str(src) or ',' in str(dst):
            raise ValueError(f'Mount paths must not contain commas: {src} -> {dst}')
        command += ['--mount', f'type=bind,src={src},dst={dst}' + (',readonly' if readonly else '')]
    command += [env['worker_image_id'], *argv[1:]]
    try:
        return subprocess.run(command, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        run([DOCKER, 'rm', '-f', name], check=False, timeout=120)
        raise


def verify(task, archive, output, timeout=None, version=None, expected_image_id=None):
    folder, cfg, meta = load(task, version)
    resources = verifier_resources(cfg)
    ver_tag, ver_id = image(folder / 'tests', 'workflowarena-verifier:' + task, cfg.get('environment', {}).get('build_timeout_sec', 3600),
                            SNAPSHOTS / 'logs' / (task + '-verifier.log'))
    if expected_image_id and ver_id != expected_image_id:
        raise RuntimeError(f'Verifier image {ver_id} differs from the calibrated {expected_image_id}; recalibrate')
    name = 'wfa-verifier-' + uuid.uuid4().hex[:12]
    result = {'verifier_image_id': ver_id}
    # Only judged packages receive verifier credentials and outbound network access.
    import contextlib
    stack, network = contextlib.ExitStack(), ['--network', 'none']
    try:
        if judged(cfg, meta):
            config = Path(os.environ['WORKFLOWARENA_JUDGE_CONFIG']).resolve()
            if not config.is_file():
                raise ValueError('Missing verifier-only judge configuration')
            network = ['--network', 'bridge', '--mount', f'type=bind,src={config},dst=/run/judge.json,readonly',
                       '--env', 'WORKFLOWARENA_JUDGE_CONFIG=/run/judge.json']
            result['network_policy'] = 'verifier-only-public-network'
        proxy_env = sum((['--env', f'{key}='] for key in
                         ('http_proxy','https_proxy','all_proxy','HTTP_PROXY','HTTPS_PROXY','ALL_PROXY',
                          'no_proxy','NO_PROXY')), [])
        run([DOCKER, 'run', '-d', '--name', name, *network, *proxy_env,
             '--cpus', str(resources['cpus']), '--memory', resources['memory'],
             '--entrypoint', 'sleep', ver_id, 'infinity'], timeout=300)
    except BaseException:
        stack.close()
        raise
    try:
        for artifact in cfg.get('artifacts', []):
            run([DOCKER, 'exec', name, 'rm', '-rf', artifact], timeout=600)
            run([DOCKER, 'exec', name, 'mkdir', '-p', str(PurePosixPath(artifact).parent)], timeout=120)
        with open(archive, 'rb') as handle:
            p = subprocess.run([DOCKER, 'cp', '-', f'{name}:/'], stdin=handle, capture_output=True, timeout=3600)
        if p.returncode:
            raise RuntimeError('Artifact copy into verifier failed: ' + p.stderr.decode(errors='replace')[-2000:])
        run([DOCKER, 'exec', name, 'mkdir', '-p', '/logs/verifier'], timeout=120)
        try:
            # The uniform cap wins over the packaged ceiling; a caller may only lower it.
            ceiling = min(timeout or VERIFIER_TIMEOUT_SECONDS, VERIFIER_TIMEOUT_SECONDS)
            p = subprocess.run([DOCKER, 'exec', name, 'bash', '/tests/test.sh'], capture_output=True,
                               timeout=ceiling)
            result['test_rc'] = p.returncode
            result['verifier_timeout_seconds'] = ceiling
            (output / 'test.log').write_bytes(p.stdout + p.stderr)
        except subprocess.TimeoutExpired:
            result['test_rc'] = None
            result['verifier_timeout'] = True
        run([DOCKER, 'cp', f'{name}:/logs/verifier', str(output / 'verifier')], check=False, timeout=600)
    finally:
        run([DOCKER, 'rm', '-f', name], check=False, timeout=300)
        stack.close()
    return result


def verify_shared(env, workspace, tests, output, timeout=None):
    """Grade a `shared` package (SWE-REIMPL): run tests/test.sh on the final workspace under the worker boundary.

    The tree the agent compiled is mounted at /testbed (/app links to it), the package's tests/ read-only at
    /tests, and a host directory at /logs/verifier collects the reward. No network. The package itself restores
    the sources that were never the agent's to change before it grades.
    """
    output = Path(output)
    logs = output / 'verifier'
    logs.mkdir(parents=True, exist_ok=True)
    ceiling = min(timeout or VERIFIER_TIMEOUT_SECONDS, VERIFIER_TIMEOUT_SECONDS)
    result = {'verifier_image_id': env['worker_image_id'], 'verifier_mode': 'shared',
              'verifier_timeout_seconds': ceiling}
    try:
        p = container_run(env, workspace, ['bash', '/tests/test.sh'], ceiling,
                          mounts=[(str(Path(tests).resolve()), '/tests', True), (str(logs.resolve()), '/logs/verifier', False)])
        result['test_rc'] = p.returncode
        (output / 'test.log').write_bytes(p.stdout + p.stderr)
    except subprocess.TimeoutExpired:
        result['test_rc'] = None
        result['verifier_timeout'] = True
    return result


IMAGE_KINDS = ('environment', 'worker', 'verifier')


def package(task, version=None):
    from release_tasks import snapshot
    return snapshot(task, version)


def overrides(task):
    # These tasks rebuild installed libraries or reuse image-warmed compiler caches.
    # Extract fresh writable copies per trial; keep the remaining image read-only.
    writable = {
        'WFA-SWE-007': ['/usr/local/lib/python3.11/site-packages'],
        'WFA-SWE-008': ['/usr/local/lib/python3.12/site-packages'],
        'WFA-SWE-012': ['/app/target'],
        'WFA-SWE-013': ['/root/.cache/go-build'],
        'WFA-SWE-017': ['/root/.cache/go-build'],
    }
    return {'writable_paths': writable[task]} if task in writable else {}


def eligibility(cfg, meta, *, defer_judge=False):
    return [] if cfg.get('verifier', {}).get('environment_mode') in ('shared', 'separate') else ['Unsupported verifier mode']


def judged(cfg, meta):
    return cfg.get('verifier', {}).get('network_mode') == 'public'
