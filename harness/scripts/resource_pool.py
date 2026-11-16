"""Cross-process admission for this host's benchmark containers (never model calls).

The lock lives outside task source. Leases hold CPU/memory reservations until
container cleanup. A grader leases the task's declared resources like any other
container, so a finished trial is graded without waiting for the rest of the host.
External, unmanaged host workloads are not controlled.
"""
from contextlib import contextmanager
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
import time
import uuid

POLICY = 'docker-host-capacity-v2'


def memory_bytes(value):
    match = re.fullmatch(r'(\d+(?:\.\d+)?)([bkmgt]?)', str(value).lower())
    if not match: raise ValueError('Unsupported Docker memory size: '+str(value))
    amount = int(float(match[1]) * 1024**'bkmgt'.index(match[2] or 'b'))
    if amount <= 0: raise ValueError('Memory allocation must be positive')
    return amount


class ResourcePool:
    def __init__(self, path, cpus, memory, docker=None):
        self.path = Path(path).resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.docker = docker
        self.capacity = {'cpus':float(cpus),'memory_bytes':int(memory)}
        if cpus <= 0 or memory <= 0: raise ValueError('Resource pool capacity must be positive')

    @classmethod
    def from_docker(cls, docker):
        info = json.loads(subprocess.check_output([docker,'info','--format','{{json .}}'],text=True,timeout=15))
        identity = hashlib.sha256(str(info['ID']).encode()).hexdigest()[:20]
        root = Path(os.environ.get('WORKFLOWARENA_RESOURCE_POOL_DIR',
                                   str(Path.home()/'.cache/workflowarena/resource-pools')))
        # Reserve host/control-plane headroom, in addition to per-container cgroups.
        cpus, memory = max(1,math.floor(info['NCPU']*.9)), int(info['MemTotal']*.85)
        # Shared hosts may cap one user below the hardware through explicit CPU and memory caps; never exceed the host.
        if os.environ.get('WFA_POOL_CPUS'): cpus = min(cpus, float(os.environ['WFA_POOL_CPUS']))
        if os.environ.get('WFA_POOL_MEMORY'): memory = min(memory, memory_bytes(os.environ['WFA_POOL_MEMORY']))
        return cls(root/(identity+'.json'), cpus, memory, docker)

    def record(self):
        return {'policy':POLICY,'path':str(self.path),'capacity':self.capacity,
                'grader':'task-declared-resources','wait_counts_against_worker_budget':True}

    def validate_request(self, cpus, memory):
        request = {'cpus':float(cpus),'memory_bytes':int(memory)}
        if any(request[k] > self.capacity[k] or request[k] < 0 for k in request):
            raise ValueError('Container request exceeds host resource capacity')
        return request

    @contextmanager
    def lease(self, cpus=0, memory=0, *, deadline=None, cancelled=None, exclusive=False, container_name=None, execution=False):
        request = dict(self.capacity) if exclusive else self.validate_request(cpus,memory)
        token = uuid.uuid4().hex
        # Hold an advisory lease lock separately from the pool transaction lock.
        # Kernel releases it after a crash; no PID reuse or stale timeout guesses.
        lease_path = self.path.with_name(token+'.lease')
        handle = lease_path.open('w')
        fcntl.flock(handle,fcntl.LOCK_EX)
        started = time.monotonic()
        acquired = False
        evidence = {'release_safe':container_name is None}
        try:
            while not acquired:
                if cancelled is not None and cancelled.is_set(): raise InterruptedError('Resource admission cancelled')
                if deadline is not None and time.monotonic() >= deadline: raise TimeoutError('Resource admission deadline exceeded')
                with self.path.with_suffix('.lock').open('a+') as lock:
                    fcntl.flock(lock,fcntl.LOCK_EX)
                    state = json.loads(self.path.read_text()) if self.path.exists() else {'capacity':self.capacity,'leases':{}}
                    live = {}
                    for key, value in state['leases'].items():
                        path = self.path.with_name(key+'.lease')
                        # The owner deletes its file on release without the pool lock.
                        try: other = path.open('r')
                        except FileNotFoundError: continue
                        with other:
                            try: fcntl.flock(other,fcntl.LOCK_EX|fcntl.LOCK_NB)
                            except BlockingIOError: live[key] = value
                            else:
                                # A killed runner may leave its container alive. Never reclaim
                                # that reservation until the daemon proves it is no longer running.
                                name = value.get('container_name')
                                if name and self.docker:
                                    probe = subprocess.run([self.docker,'inspect','--format','{{.State.Running}}',name],
                                        capture_output=True,text=True,timeout=10)
                                    if probe.returncode == 0 and probe.stdout.strip() == 'true':
                                        live[key] = value
                                        continue
                                    if probe.returncode and 'No such' not in probe.stderr:
                                        raise RuntimeError('Cannot establish orphan container state')
                                if value.get('exclusive') and os.environ.get('WFA_RECLAIM_INTERRUPTED_EXCLUSIVE') != '1':
                                    raise RuntimeError('Interrupted grader reservation requires operator cleanup: '+key)
                                # The advisory flock is free and any recorded container is stopped,
                                # so this reservation belongs to a dead runner.
                                path.unlink(missing_ok=True)
                    if state['capacity'] != self.capacity and live:
                        raise ValueError('Host resource capacity changed during active trials')
                    acquired = (not any(v.get('exclusive') for v in live.values())
                        and (not exclusive or not live) and all(sum(v[k] for v in live.values())+request[k] <= self.capacity[k] for k in request))
                    if acquired: live[token] = {**request,'container_name':container_name,'exclusive':exclusive,'execution':execution}
                    temporary = self.path.with_suffix('.tmp')
                    temporary.write_text(json.dumps({'capacity':self.capacity,'leases':live}))
                    temporary.replace(self.path)
                if not acquired:
                    if cancelled is not None: cancelled.wait(.1)
                    else: time.sleep(.1)
            evidence.update(wait_seconds=time.monotonic()-started,reservation=request,**self.record())
            yield evidence
        finally:
            # Stale JSON entry is pruned by the next acquirer, with this lock gone.
            if not acquired or evidence['release_safe']:
                lease_path.unlink(missing_ok=True)
            handle.close()
