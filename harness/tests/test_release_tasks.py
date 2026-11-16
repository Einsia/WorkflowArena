import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import release_tasks
import harbor_benchmark

class ReleaseTaskTests(unittest.TestCase):
    def test_real_package_snapshot_rejects_tampering_and_wrong_version(self):
        with tempfile.TemporaryDirectory() as temp:
            with patch.object(release_tasks, 'CACHE', Path(temp)):
                folder = release_tasks.snapshot('WFA-OPS-001')
                self.assertTrue((folder / 'environment/Dockerfile').is_file())
                self.assertTrue((folder / 'tests/test.sh').is_file())
                self.assertFalse((folder / 'environment/tests').exists())
                with self.assertRaises(ValueError):release_tasks.snapshot('WFA-OPS-001', '0'*64)
                (folder / 'instruction.md').write_text('changed')
                with self.assertRaisesRegex(ValueError, 'changed'):release_tasks.snapshot('WFA-OPS-001')

    def test_prepare_preserves_rebuild_directories_and_isolates_compiler_cache(self):
        from contextlib import ExitStack
        from types import SimpleNamespace
        import tomllib
        for task, mounted in [('WFA-SWE-007', '/usr/local/lib/python3.11/site-packages'),
                              ('WFA-SWE-012', '/app/target'),
                              ('WFA-SWE-013', '/root/.cache/go-build')]:
            with self.subTest(task=task), tempfile.TemporaryDirectory() as temp, ExitStack() as stack:
                root = Path(temp).resolve();folder = root / 'package';folder.mkdir()
                (folder / 'workflowarena.json').write_text('{}')
                cfg = tomllib.loads((release_tasks.ROOT / 'benchmark/tasks' / task / 'task.toml').read_text())
                extracted = []
                def extract(container, source, destination, skip):
                    destination.mkdir(parents=True, exist_ok=True)
                    extracted.append((source, destination, skip))
                stack.enter_context(patch.object(harbor_benchmark, 'load', return_value=(folder, cfg, {'reward': {'kind': 'continuous'}})))
                stack.enter_context(patch.object(harbor_benchmark, 'image', return_value=('env', 'env-id')))
                stack.enter_context(patch.object(harbor_benchmark, 'run', return_value=SimpleNamespace(returncode=0, stdout=b'[{"Id":"worker-id"}]')))
                stack.enter_context(patch.object(harbor_benchmark, 'sizes', return_value={'target': 1024**3} if task == 'WFA-SWE-012' else {}))
                stack.enter_context(patch.object(harbor_benchmark, 'extract', side_effect=extract))
                stack.enter_context(patch.object(harbor_benchmark, 'init_git', return_value='initial-head'))
                env = harbor_benchmark.prepare(task, root / 'prepared')
                sources = [source for source, _, _ in extracted]
                self.assertIn(mounted, sources)
                mounts = env['container_policy']['mounts']
                mount = next(m for m in mounts if m[1] == mounted)
                self.assertFalse(mount[2])
                self.assertTrue(Path(mount[0]).is_relative_to(root / 'prepared/writable'))
                self.assertNotIn(mounted, [p['path'] for p in env['read_only_inputs']])
                if task == 'WFA-SWE-012':
                    self.assertIn('target', env['workspace_cache_paths'])
                    cache = Path(env['workspace']) / 'target';self.assertTrue(cache.is_dir())

    def test_all_task_layouts_have_valid_artifact_mapping(self):
        import tomllib
        root = Path(__file__).resolve().parents[2]
        rows = [json.loads(s) for s in (root / 'benchmark/manifest.jsonl').read_text().splitlines()]
        self.assertEqual(len(rows), 145)
        for row in rows:
            cfg = tomllib.loads((root / row['path'] / 'task.toml').read_text())
            workdir, roots, artifacts = harbor_benchmark.layout(cfg)
            self.assertTrue(workdir.startswith('/'))
            self.assertEqual(len(artifacts), len(cfg['artifacts']))

if __name__ == '__main__':unittest.main()
