import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from docker_start_retry import start_relay

CMD = ['docker', 'run', '--name', 'wfa-relay-test', 'node']


class StartRetryTests(unittest.TestCase):
    def test_verified_never_started_failure_is_retried(self):
        failed = subprocess.CompletedProcess(CMD, 125, b'', b'cgroup: Timeout waiting for systemd')
        absent = subprocess.CompletedProcess([], 1, '', 'No such object')
        ok = subprocess.CompletedProcess(CMD, 0, b'id', b'')
        with patch('docker_start_retry.subprocess.run', side_effect=[failed, absent, absent, ok]) as run, patch('docker_start_retry.time.sleep'):
            self.assertEqual(start_relay(CMD, timeout=180, attempts=3), ok)
            self.assertEqual(run.call_count, 4)

    def test_previously_started_container_is_not_replayed(self):
        failed = subprocess.CompletedProcess(CMD, 125, b'', b'cgroup: Timeout waiting for systemd')
        state = subprocess.CompletedProcess([], 0, json.dumps({'Status':'exited', 'Running':False, 'StartedAt':'2026-10-18T00:00:00Z'}), '')
        with patch('docker_start_retry.subprocess.run', side_effect=[failed, state]) as run:
            with self.assertRaises(subprocess.CalledProcessError):
                start_relay(CMD, timeout=180, attempts=3)
            self.assertEqual(run.call_count, 2)

    def test_other_errors_and_ambiguous_timeout_are_not_retried(self):
        for value in [subprocess.CompletedProcess(CMD, 125, b'', b'invalid mount'), subprocess.TimeoutExpired(CMD, 180)]:
            with patch('docker_start_retry.subprocess.run', side_effect=value if isinstance(value, Exception) else None, return_value=value) as run:
                with self.assertRaises((subprocess.CalledProcessError, subprocess.TimeoutExpired)):
                    start_relay(CMD, timeout=180, attempts=3)
                self.assertEqual(run.call_count, 1)


if __name__ == '__main__':
    unittest.main()
