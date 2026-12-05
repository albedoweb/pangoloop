"""The places that decide "live, finished or dead" from the engine's lock and the run's files, in the order that has no window: the engine
is asked first (a process that is gone has written all it will write), and what is read after is final. tests/test_run_state_race.py is
the one for `status.run_state`; these are the others: `resume`, `stop`, `cleanup`, the slots' parked list, the queue's resume of a run and
the merge's wait for a run another call started. Each test makes the engine end exactly between the two looks."""
import json
import os
import types
import unittest
from unittest import mock

import support
from pangoloop import children, lifecycle, queue, resume, slots, status, taskmerge


def run_folder(test, **state):
    folder = os.path.join(support.temp_dir(test), 'r1')
    os.makedirs(os.path.join(folder, 'workers'))
    with open(os.path.join(folder, 'plan.md'), 'w') as handle:
        handle.write('# Plan\n')
    resume.write_state(folder, dict({'version': resume.STATE_VERSION, 'segments': [], 'nodes': {}}, **state))
    return folder


def write_result(folder, verdict='verified'):
    with open(os.path.join(folder, 'result.json'), 'w') as handle:
        json.dump({'verdict': verdict}, handle)


class Resume(unittest.TestCase):
    def test_a_run_that_ends_while_resume_takes_the_lock_is_not_resumed(self):
        folder = run_folder(self)
        run = types.SimpleNamespace(out=folder, name='r1')

        def acquire(path):   # the engine that held the lock ends just now: its result is written, its lock is let go
            write_result(path)
            return None
        with mock.patch.object(resume, 'acquire_lock', acquire), mock.patch.object(resume, 'release_lock') as released:
            with self.assertRaises(SystemExit) as caught:
                resume.begin(run, {})
        self.assertIn('is verified; there is nothing to resume', str(caught.exception))
        released.assert_called_once()
        self.assertTrue(os.path.exists(os.path.join(folder, 'result.json')), 'the result was not set aside')


class Stop(unittest.TestCase):
    def test_the_process_that_is_signalled_is_the_one_that_was_proven_alive(self):
        folder = run_folder(self)
        with open(os.path.join(folder, resume.LOCK_FILE), 'w') as handle:
            json.dump({'pid': 111, 'process_started': 'earlier'}, handle)   # the lock the first look would have found
        proven = {'pid': 4242, 'process_started': 'later'}   # the lock the look that proved it alive found
        signalled = []
        with mock.patch.object(lifecycle, '_live_engine', return_value=proven), mock.patch.object(lifecycle.os, 'kill', lambda pid, sig: signalled.append(pid)), \
                mock.patch.object(lifecycle, '_wait_gone', return_value=True), mock.patch.object(resume, 'process_alive', return_value=False), \
                mock.patch.object(lifecycle, 'cleanup', return_value=(0, [], [])):
            lifecycle.stop(folder, 1)
        self.assertEqual(signalled, [4242])


class Cleanup(unittest.TestCase):
    def test_the_state_is_read_after_the_engine_is_known_to_be_gone(self):
        folder = run_folder(self, children={'1': {'pid': 1}}, repo='/nowhere')
        seen = []

        def live(path):   # the engine ends just now: its end clears the record of its children
            resume.write_state(path, dict(resume.read_state(path), children={}))
            return None
        with mock.patch.object(lifecycle, '_live_engine', live), mock.patch.object(children, 'stop_recorded', lambda recorded: seen.append(recorded) or []), \
                mock.patch.object(resume, 'remove_own_locks', return_value=[]):
            code, _, _ = lifecycle.cleanup(folder)
        self.assertEqual(code, 0)
        self.assertEqual(seen, [{}], 'the children of the engine that ended are not stopped again from an older record')


class Slots(unittest.TestCase):
    def test_a_run_that_ends_while_the_slots_are_listed_is_not_listed_as_parked(self):
        runs = support.temp_dir(self)
        os.makedirs(slots.folder_of(runs))
        engine = slots.try_lock(os.path.join(slots.folder_of(runs), 'slot-0'))   # a live run holds its slot
        slots.write_claim(runs, 0, 'r1')
        real = slots.read_claim
        ended = []

        def read_claim(path, number):   # the run ends just after this look: it drops its claim, then lets go of the lock
            found = real(path, number)
            if not ended:
                ended.append(True)
                slots.drop_claim(path, number)
                engine.close()
            return found
        with mock.patch.object(slots, 'read_claim', read_claim):
            listed = slots.parked_slots(runs)
        self.assertEqual([item for item in listed if not item['held']], [], str(listed))


class QueueResume(unittest.TestCase):
    def queue_in(self, folder):
        found = queue.Queue.__new__(queue.Queue)
        found.root, found.runs = os.path.dirname(folder), os.path.dirname(folder)
        found.settings = {'ask_wait_hours': 1}
        return found

    def fake_popen(self, folder, writes):
        class Process:
            def __init__(self, *args, **kwargs):
                if writes:
                    write_result(folder, 'not_verified')   # the engine took the run, did all there was, and ended
                self.returncode = 1

            def poll(self):
                return self.returncode
        return Process

    def test_a_resumed_run_that_ended_before_the_dispatcher_looked_has_been_taken(self):
        folder = run_folder(self)
        with open(os.path.join(folder, 'engine.log'), 'w') as handle:
            handle.write('the engine ran\n')
        with mock.patch.object(queue.subprocess, 'Popen', self.fake_popen(folder, True)):
            taken, text = self.queue_in(folder).resume_detached('r1')
        self.assertEqual((taken, text), (True, ''))

    def test_a_resume_that_was_refused_leaves_the_old_result_and_is_not_taken(self):
        folder = run_folder(self)
        write_result(folder, 'not_verified')
        os.utime(os.path.join(folder, 'result.json'), (1, 1))   # the old result: a refused resume does not touch it
        with open(os.path.join(folder, 'engine.log'), 'w') as handle:
            handle.write('pangoloop: cannot resume: something\n')
        with mock.patch.object(queue.subprocess, 'Popen', self.fake_popen(folder, False)):
            taken, text = self.queue_in(folder).resume_detached('r1')
        self.assertFalse(taken)
        self.assertIn('cannot resume', text)


class MergeWaitsForARun(unittest.TestCase):
    def test_a_folder_the_engine_has_just_made_with_no_lock_yet_is_a_run_that_is_starting(self):
        folder = run_folder(self)
        runs, name = os.path.split(folder)
        job = types.SimpleNamespace(ctx=types.SimpleNamespace(runs=runs))
        slept = []

        def sleep(seconds):   # a moment passes: the folder is old, and has no lock and no result
            slept.append(seconds)
            os.utime(folder, (1, 1))
        with mock.patch.object(taskmerge.time, 'sleep', sleep):
            code = taskmerge.adopt_run(job, name)
        self.assertEqual(code, 0)
        self.assertTrue(slept, 'it waited while the folder was young: an engine without a lock yet is not an engine that is gone')


if __name__ == '__main__':
    unittest.main()
