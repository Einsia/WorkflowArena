"""Opt-in, trial-local worker continuity; independent of the Claude reference."""
from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import re

VERSION = 'worker-sessions-v1'
CAPABILITY = '''
WorkflowArena experimental extension: persistent worker sessions.
Use agent(prompt, {sessionKey: "solver-a", ...options}) to create a named worker
conversation on its first call and resume that exact conversation on later calls.
Keys are 1-64 ASCII letters/digits/_/-, starting with a letter or digit, and are
scoped to this trial, including subsequent Workflow launches. Without sessionKey,
agent() still starts a fresh context. Await each turn before reusing its key;
different keys and fresh agents may run in parallel. Keep the role/tool policy
unchanged. Each turn returns its usual text or schema result and consumes budget.
This prototype supports the shared task workspace with Codex workers; sessionKey
cannot be combined with isolation. Ordinary fresh agents still support worktrees.
After a failed/interrupted session turn, use a new key and inspect current files.
Workflow checkpoint resumeFromRunId is unavailable in this experimental profile;
launch a new workflow and reuse the sessionKey for successful worker continuations.
Session reuse does not roll back files; other workers may have changed them.
'''
PREFERENCE = '''
When organizing follow-up work, consider reusing a worker that already understands
the relevant code, data and experiments. For clarification, fixes, incremental
implementation and continued optimization of the same subtask, prefer continuing
that worker when useful, to avoid rebuilding context. Start a fresh worker for
independent review, a different hypothesis or task, or when the previous worker
is stuck. Choose from task dependencies; no fixed roles, stages or reuse counts
are required. Reuse can coexist with independent parallel workers.
'''

def configuration():
    mode = os.environ.get('WORKFLOWARENA_WORKER_SESSIONS', 'off')
    if mode not in ('off', 'available', 'prefer'):
        raise ValueError('WORKFLOWARENA_WORKER_SESSIONS must be off, available or prefer')
    return {'version':VERSION, 'mode':mode}

def enabled():
    return configuration()['mode'] != 'off'

def guidance():
    mode = configuration()['mode']
    return '' if mode == 'off' else CAPABILITY + (PREFERENCE if mode == 'prefer' else '')

def checked_key(key):
    if not isinstance(key, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,63}', key):
        raise ValueError('Invalid sessionKey: expected 1-64 ASCII letters/digits/_/-')
    return key

def usage_delta(current, previous):
    """Pinned Codex emits cumulative session counters on turn.completed."""
    result = {}
    for key, value in current.items():
        if type(value) not in (int, float):
            continue
        delta = value - previous.get(key, 0)
        if delta < 0:
            raise ValueError('Native session usage counter regressed: '+key)
        result[key] = delta
    return result

@contextmanager
def lease(path):
    """Reject overlapping turns across workflows/processes; never expose registry to workers."""
    path = Path(path)
    path.mkdir(parents=True, exist_ok=True)
    with (path/'turn.lock').open('a') as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ValueError('Worker session is busy; await its previous turn') from error
        try:
            yield path
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)
