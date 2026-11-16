import concurrent.futures
from pathlib import Path
import queue
import sys
import threading
import time
import unittest
import hashlib
import tempfile
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from execute_workflows import consume_runtime_events, validate_initial_workspace


class ExecutionCancellationTests(unittest.TestCase):
    def test_workspace_rejects_uncommitted_candidate_at_same_head(self):
        with patch('execute_workflows.subprocess.check_output', side_effect=['initial\n',' M changed.py\n']):
            with self.assertRaisesRegex(ValueError,'dirty'):
                validate_initial_workspace('/unused','initial')
        with patch('execute_workflows.subprocess.check_output', side_effect=['initial\n','']):
            self.assertEqual(validate_initial_workspace('/unused','initial'),'initial')

    def test_runtime_result_cancels_worker_before_pool_wait(self):
        events = queue.Queue()
        events.put({'type':'agent','id':'agent-0001','prompt':'test','options':{}})
        events.put({'type':'result','result':{'status':'completed'}})
        cancelled, exited = threading.Event(), threading.Event()
        def worker(event):
            if cancelled.wait(1):
                exited.set()
        state = {}
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            consume_runtime_events(events,pool,worker,lambda _:None,state,cancelled,time.monotonic()+2)
        self.assertTrue(exited.is_set())
        self.assertEqual(state['result'], {'status':'completed'})

    def test_exception_still_cancels_before_pool_wait(self):
        events = queue.Queue()
        events.put({'type':'agent','id':'agent-0001','prompt':'test','options':{}})
        events.put({'malformed':'event'})
        cancelled, exited = threading.Event(), threading.Event()
        def worker(event):
            if cancelled.wait(1):
                exited.set()
        with self.assertRaises(KeyError):
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                consume_runtime_events(events,pool,worker,lambda _:None,{},cancelled,time.monotonic()+2)
        self.assertTrue(exited.is_set())

    def test_deadline_cancels(self):
        cancelled, state = threading.Event(), {}
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            consume_runtime_events(queue.Queue(),pool,lambda _:None,lambda _:None,state,cancelled,time.monotonic()-1)
        self.assertTrue(cancelled.is_set())
        self.assertEqual(state['error'], 'Trial deadline exceeded')
