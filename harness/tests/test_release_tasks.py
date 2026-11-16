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
