import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'scripts'))
import agent_worker as worker
from worker_sessions import lease, checked_key, guidance, usage_delta


class WorkerSessionsTests(unittest.TestCase):
    def test_same_native_thread_and_state_mount_but_separate_turn_usage(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d); repo=root/'repo';repo.mkdir(); commands=[]
            def start(command, **kw):
                commands.append(command)
                mount=next(x for x in command if x.endswith('dst=/worker-output'))
                out=Path(mount.split('src=',1)[1].split(',dst=',1)[0])
                (out/'final.txt').write_text('done')
                kw['stdout'].write('{"type":"thread.started","thread_id":"same-native-thread"}\n'+
                    json.dumps({'type':'turn.completed','usage':{'input_tokens':20*len(commands),
                                                               'output_tokens':7*len(commands)}})+'\n')
                return Mock(returncode=0)
            with patch.object(worker,'prepare_runtime',return_value=root), \
                 patch.object(worker.subprocess,'Popen',side_effect=start), \
                 patch.object(worker,'ResourceSampler',return_value=Mock(finish=Mock(return_value={}))), \
                 patch.object(worker,'communicate_until_done',return_value={'timed_out':False,'cancelled':False}), \
                 patch.object(worker,'finalize_container',return_value={'cleanup_errors':[], 'reservation_release_safe':True}):
                reports=[worker.run_worker(repo,'image',prompt,None,root/f'turn-{i}',False,'http://broker',
                                          worker_session=root/'private-session', model='test-model')
                         for i,prompt in enumerate(['Implement A','Refine A'])]
                before=len(commands)
                with self.assertRaisesRegex(ValueError,'identity'):
                    worker.run_worker(repo,'image','change role',None,root/'bad',False,'http://broker',
                                      worker_session=root/'private-session',system_prompt='different', model='test-model')
                self.assertEqual(len(commands),before)
            self.assertNotIn('resume',commands[0]);self.assertIn('resume',commands[1])
            self.assertIn('same-native-thread',commands[1])
            self.assertEqual([r['worker_session_reused'] for r in reports],[False,True])
            self.assertEqual([r['audit']['usage']['output_tokens'] for r in reports],[7,7])
            mounts=[next(x for x in c if x.endswith('dst=/worker-state')) for c in commands]
            self.assertEqual(mounts[0],mounts[1])
            self.assertIn('Check current workspace', (root/'turn-1/prompt.txt').read_text())

    def test_overlap_rejected_other_sessions_independent_and_lock_released(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)
            with lease(root/'a'):
                with self.assertRaisesRegex(ValueError,'busy'):
                    with lease(root/'a'):pass
                with lease(root/'b'):pass
            with lease(root/'a'):pass

    def test_failed_session_cannot_silently_restart_fresh(self):
        import threading
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);repo=root/'repo';repo.mkdir();cancel=threading.Event();cancel.set()
            with patch.object(worker,'prepare_runtime',return_value=root):
                r=worker.run_worker(repo,'image','work',None,root/'turn-1',False,'http://broker',
                                    cancel_event=cancel,worker_session=root/'private', model='test-model')
                self.assertFalse(r['accepted'])
                with self.assertRaisesRegex(ValueError,'finish safely'):
                    worker.run_worker(repo,'image','continue',None,root/'turn-2',False,'http://broker',
                                      worker_session=root/'private', model='test-model')

    def test_profile_and_key_validation(self):
        self.assertEqual(usage_delta({'input_tokens':18973,'output_tokens':60},
                                    {'input_tokens':9371,'output_tokens':23}),
                         {'input_tokens':9602,'output_tokens':37})
        with self.assertRaisesRegex(ValueError,'regressed'):
            usage_delta({'output_tokens':3},{'output_tokens':7})
        for key in ('../escape','/tmp/x','',None,'a'*65):
            with self.assertRaises(ValueError):checked_key(key)
        with patch.dict('os.environ',{'WORKFLOWARENA_WORKER_SESSIONS':'off'}):
            self.assertEqual(guidance(),'')
        with patch.dict('os.environ',{'WORKFLOWARENA_WORKER_SESSIONS':'available'}):
            self.assertIn('sessionKey',guidance());self.assertNotIn('prefer continuing',guidance())
        with patch.dict('os.environ',{'WORKFLOWARENA_WORKER_SESSIONS':'prefer'}):
            self.assertIn('prefer continuing',guidance())


if __name__=='__main__':unittest.main()
