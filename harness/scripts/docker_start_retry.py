"""Retry only verified pre-start cgroup failures of named relay containers."""
import json
import os
import subprocess
import time


def start_relay(command, *, timeout, attempts=1):
    docker = command[0]
    name = command[command.index('--name') + 1]
    if not name.startswith('wfa-relay-') or not 1 <= attempts <= 3:
        raise ValueError('Retry is restricted to owned relays and at most three attempts')
    for attempt in range(1, attempts + 1):
        result = subprocess.run(command, capture_output=True, timeout=timeout)
        if result.returncode == 0:
            return result
        error = result.stderr.decode(errors='replace')
        retry = False
        if result.returncode == 125 and 'cgroup' in error.lower() and any(
            marker in error for marker in ('Timeout waiting for systemd',
                                          'Message recipient disconnected')):
            inspected = subprocess.run([docker, 'inspect', '--format', '{{json .State}}', name],
                                       capture_output=True, text=True, timeout=30)
            if inspected.returncode == 0:
                state = json.loads(inspected.stdout)
                retry = (state.get('Status') == 'created' and not state.get('Running')
                         and state.get('StartedAt', '').startswith('0001-01-01'))
            else:
                retry = 'No such object' in inspected.stderr or 'No such container' in inspected.stderr
        record = dict(container=name, attempt=attempt, returncode=result.returncode,
                      stderr=error, verified_before_start=retry, retry=retry and attempt < attempts,
                      timestamp=time.time())
        if path := os.environ.get('WFA_DOCKER_START_LOG'):
            fd = os.open(path, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
            try:
                os.write(fd, (json.dumps(record) + '\n').encode())
            finally:
                os.close(fd)
        if not retry or attempt == attempts:
            raise subprocess.CalledProcessError(result.returncode, command, result.stdout, result.stderr)
        removed = subprocess.run([docker, 'rm', '-f', name], capture_output=True, text=True, timeout=30)
        if removed.returncode and not any(s in removed.stderr for s in ('No such container', 'No such object')):
            raise RuntimeError('Cannot verify relay cleanup: ' + removed.stderr)
        time.sleep(5 * attempt)
