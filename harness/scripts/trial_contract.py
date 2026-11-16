"""Trusted host checks for frozen, public-input benchmark trials."""
import hashlib
import fnmatch
from pathlib import Path
import re
import subprocess

def test_fingerprint(path):
    if path.is_symlink():
        # Preserve original fixture links, including dangling links. Never follow
        # a replacement link outside the source tree to read host files.
        return ('symlink', str(path.readlink()))
    if path.is_file():
        return ('file', hashlib.sha256(path.read_bytes()).hexdigest(), path.stat().st_mode & 0o777)
    return None

def existing_tests(workspace, extra_patterns=()):
    """Snapshot tracked original tests using a declared, shared path policy.

    This is a mutation gate, never the hidden-test oracle. Dataset adapters can
    supply additional paths; grading still restores the dataset's trusted tests.
    """
    workspace = Path(workspace)
    paths = subprocess.check_output(['git','ls-files','-z'], cwd=workspace).decode().split('\0')
    matcher = re.compile(r'(^|/)(tests?|unittests|test cases)(/|$)|(^|/)(test_[^/]*|[^/]*_test)\.[^/]+$', re.I)
    snapshot = {}
    for name in paths:
        path = workspace/name
        extra = any(fnmatch.fnmatchcase(name, pattern) or
                    (pattern.startswith('**/') and fnmatch.fnmatchcase(name, pattern[3:]))
                    for pattern in extra_patterns)
        if name and (matcher.search(name) or extra) and (path.is_file() or path.is_symlink()):
            snapshot[name] = test_fingerprint(path)
    return snapshot

def changed_tests(workspace, snapshot):
    workspace = Path(workspace)
    return [name for name, expected in snapshot.items()
            if test_fingerprint(workspace/name) != expected]
