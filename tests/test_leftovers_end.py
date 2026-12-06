"""Leftovers that are ended by default (pangoloop/leftovers.py, lifecycle.py, queue.py): the default mode is "end"; a process is found by its command
line as well as by its current directory; `stop` ends what a run left and says what is still alive; a run's normal end ends it; the dispatcher's
sweep ends the leftovers of an ended run and records `alive`, which `queue status --json` shows; "report" only reports. Real short-lived `sleep`
processes, always ended in the cleanup."""
import contextlib
import json
import os
import subprocess
import time
import unittest
from unittest import mock

import support
import test_leftovers as tl
from pangoloop import children, config, leftovers, lifecycle, resume
from pangoloop import queue as q
from test_queue import QScene, plain_task


def setUpModule():
    support.quiet_resource_warnings()


class Sleepers(tl.Sleepers):
    def named(self, path, seconds='300', cwd=None):
        """A `sleep` whose command line names `path` (an extra argument) and whose current directory is elsewhere."""
        process = subprocess.Popen(['python3', '-c', f'import time; time.sleep({seconds})', path], cwd=cwd or self.home, start_new_session=True,
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.started.append(process.pid)
        self.processes.append(process)
        time.sleep(0.3)
        return process.pid


class Finding(Sleepers):
    def test_the_default_is_end(self):
        self.assertEqual(leftovers.DEFAULT_MODE, 'end')

    def test_a_command_line_that_names_a_path_in_the_tree_is_found_whatever_its_directory(self):
        tree = self.tree('tree')
        other = self.tree('tree2')
        inside = self.named(os.path.join(tree, 'out', 'run.log'))
        beside = self.named(os.path.join(other, 'x'))   # `tree2` is not inside `tree`
        found = leftovers.in_trees([tree])
        self.assertEqual([item['pid'] for item in found], [inside])
        self.assertNotIn(beside, [item['pid'] for item in found])
        self.assertEqual(os.path.realpath(found[0]['cwd']), self.home)

    def test_the_run_folder_in_a_command_line_is_found_through_also(self):
        tree, folder = self.tree('tree'), self.tree('runs-r1')
        pid = self.named(os.path.join(folder, 'out.log'))
        self.assertEqual(list(leftovers.in_trees([tree])), [])
        self.assertEqual([item['pid'] for item in leftovers.in_trees([tree], also=[folder])], [pid])

    def test_the_directory_of_a_shell_that_changed_into_the_tree_is_found(self):
        tree = self.tree()
        process = subprocess.Popen(['sh', '-c', f'cd {tree}; sleep 300; true'], start_new_session=True, stdin=subprocess.DEVNULL,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.started.append(process.pid)
        self.processes.append(process)
        time.sleep(0.4)
        self.assertIn(process.pid, [item['pid'] for item in leftovers.in_trees([tree])])

    def test_a_helper_named_by_command_line_is_listed_apart_and_never_ended(self):
        tree = self.tree()
        pid = self.named(os.path.join(tree, 'lsp'))
        found = leftovers.in_trees([tree], helpers=[r'time\.sleep\(300\)'])
        self.assertEqual((list(found), [item['pid'] for item in found.helpers]), ([], [pid]))
        self.assertEqual(leftovers.end(list(found)), ([], []))
        self.assertTrue(tl.alive(pid))

    def test_a_process_with_a_terminal_is_left_alone_when_found_by_command_line(self):
        import pty
        tree = self.tree()
        child, master = pty.fork()
        if child == 0:
            os.execvp('python3', ['python3', '-c', 'import time; time.sleep(303)', os.path.join(tree, 'x')])
        self.started.append(child)
        self.addCleanup(os.close, master)
        time.sleep(0.5)
        found = leftovers.in_trees([tree])
        self.assertEqual(list(found), [])
        self.assertIn(child, [item['pid'] for item in found.terminal])
        self.assertEqual(leftovers.end(list(found)), ([], []))
        self.assertTrue(tl.alive(child))


class OfARun(Sleepers):
    """A stand-in run (tests/test_leftovers.py) whose script node leaves a `sleep 120` in its tree."""

    scene = tl.Run.scene
    kill_in = tl.Run.kill_in

    def test_the_default_ends_them_at_the_normal_end_of_a_run_and_the_result_keeps_what_was_ended(self):
        s = self.scene(trees='slot')
        code, output = s.run('r1', env=self.env)   # no PANGOLOOP_LEFTOVERS: the default
        self.assertEqual(code, 0, output)
        said = [line for line in output.splitlines() if line.startswith('leftovers:')]
        self.assertEqual(len(said), 1, said)
        self.assertRegex(said[0], r'^leftovers: ended \d+ sleep 120$')
        result = s.result('r1')
        self.assertEqual(result['leftovers'], [])
        self.assertEqual(len(result['leftovers_ended']), 1)
        self.assertTrue(tl.wait_gone(int(said[0].split()[2])))

    def test_report_only_reports(self):
        s = self.scene(trees='slot')
        code, output = s.run('r1', env=dict(self.env, PANGOLOOP_LEFTOVERS='report'))
        self.assertEqual(code, 0, output)
        result = s.result('r1')
        self.assertEqual(len(result['leftovers']), 1)
        self.assertNotIn('leftovers_ended', result)
        self.assertTrue(tl.alive(result['leftovers'][0]['pid']))

    def stopped_run(self):
        """A finished run that still has its sleeper, and a second sleeper standing in for the live engine."""
        s = self.scene(trees='slot')
        code, output = s.run('r1', env=dict(self.env, PANGOLOOP_LEFTOVERS='report'))
        self.assertEqual(code, 0, output)
        pid = s.result('r1')['leftovers'][0]['pid']
        engine = self.sleeper(self.home, '299')
        return s, pid, engine

    def test_stop_ends_the_leftovers_and_says_what_is_still_alive(self):
        s, pid, engine = self.stopped_run()
        folder = self.run_folder(s, 'r1')
        held = {'pid': engine, 'process_started': children.start_time(engine)}
        with mock.patch.object(lifecycle, '_live_engine', side_effect=[held, None]), \
                mock.patch.dict(os.environ, {'PANGOLOOP_LEFTOVERS': 'end'}):
            code, lines, errors = lifecycle.stop(folder, 5)
        print('\nSTOP SAID:', lines)
        self.assertEqual((code, errors), (0, []))
        self.assertTrue(any(line == f'ended {pid} sleep 120' for line in lines), lines)
        self.assertFalse(any(line.startswith('still alive') for line in lines), lines)
        self.assertTrue(tl.wait_gone(pid))

    def test_stop_says_what_it_could_not_end(self):
        s, pid, engine = self.stopped_run()
        folder = self.run_folder(s, 'r1')
        held = {'pid': engine, 'process_started': children.start_time(engine)}
        with mock.patch.object(lifecycle, '_live_engine', side_effect=[held, None]), \
                mock.patch.dict(os.environ, {'PANGOLOOP_LEFTOVERS': 'end'}), \
                mock.patch.object(leftovers, 'end', return_value=([], [f'{pid} sleep 120: could not be ended'])):
            code, lines, errors = lifecycle.stop(folder, 5)
        print('\nSTOP SAID:', lines)
        self.assertTrue(any(line.startswith('still alive: 1 process still works') and f'{pid} sleep 120' in line for line in lines), lines)
        self.assertTrue(tl.alive(pid))

    def test_stop_with_report_only_reports(self):
        s, pid, engine = self.stopped_run()
        folder = self.run_folder(s, 'r1')
        held = {'pid': engine, 'process_started': children.start_time(engine)}
        with mock.patch.object(lifecycle, '_live_engine', side_effect=[held, None]), \
                mock.patch.dict(os.environ, {'PANGOLOOP_LEFTOVERS': 'report'}):
            code, lines, errors = lifecycle.stop(folder, 5)
        self.assertTrue(any('still works' in line and f'{pid} sleep 120' in line for line in lines), lines)
        self.assertTrue(tl.alive(pid))

    @staticmethod
    def run_folder(s, name):
        found = []
        for root, dirs, files in os.walk(s.home):
            if os.path.basename(root) == name and 'state.json' in files:
                found.append(root)
        assert found, 'no run folder'
        return found[0]


class Sweep(Sleepers):
    def scene(self, mode):
        s = QScene(self, 'read = false\n')
        self.s = s
        s.env = dict(s.env, PANGOLOOP_LEFTOVERS=mode)
        self.runs = os.path.join(s.folder, '.pangoloop', 'runs')
        self.addCleanup(self.engines_ended, s)
        return s

    engines_ended = tl.InTheQueue.engines_ended

    def ended_run(self, name, age=0):
        folder = os.path.join(self.runs, name)
        os.makedirs(os.path.join(folder, 'wt', 'n'))
        with open(os.path.join(folder, 'state.json'), 'w') as handle:
            json.dump({'version': resume.STATE_VERSION, 'children': {}}, handle)
        with open(os.path.join(folder, 'result.json'), 'w') as handle:
            json.dump({'run': name, 'verdict': 'failed'}, handle)
        if age:
            os.utime(os.path.join(folder, 'result.json'), (time.time() - age, time.time() - age))
        return folder

    @contextlib.contextmanager
    def inside(self, s):
        with mock.patch.dict(os.environ, s.env):
            before = os.getcwd()
            os.chdir(s.folder)
            try:
                yield
            finally:
                os.chdir(before)

    def sweep(self, s):
        with self.inside(s):
            q.Queue(s.folder).sweep_leftovers(force=True)

    def test_the_sweep_ends_the_leftovers_of_an_ended_run_and_status_shows_alive_zero(self):
        s = self.scene('end')
        folder = self.ended_run('rX')
        pid = self.sleeper(os.path.join(folder, 'wt', 'n'))
        named = self.named(os.path.join(folder, 'out.log'))
        s.submit(plain_task('lft'))
        with self.inside(s):
            q.append_event('lft', 1, 'failed', 'test', 'the run ended', {'run': 'rX'})
        self.sweep(s)
        self.assertTrue(tl.wait_gone(pid))
        self.assertTrue(tl.wait_gone(named))
        with open(os.path.join(s.queue_dir, 'leftover-sweep.json')) as handle:
            saved = json.load(handle)
        print('\nSWEEP FILE:', saved)
        self.assertEqual(saved['runs']['rX'], {'alive': 0, 'ended': 2})
        item = s.tasks()['lft']
        self.assertEqual(item['alive'], 0)
        self.assertEqual(item['alive_at'], saved['at'])
        self.assertIn('alive: 0', '\n'.join(q.show_status(s.st())))

    def test_report_mode_counts_and_ends_nothing(self):
        s = self.scene('report')
        folder = self.ended_run('rX')
        pid = self.sleeper(os.path.join(folder, 'wt', 'n'))
        s.submit(plain_task('lft'))
        with self.inside(s):
            q.append_event('lft', 1, 'failed', 'test', 'the run ended', {'run': 'rX'})
        self.sweep(s)
        self.assertTrue(tl.alive(pid))
        self.assertEqual(s.tasks()['lft']['alive'], 1)

    def test_an_old_run_is_not_swept_and_a_task_without_a_sweep_has_no_alive(self):
        s = self.scene('end')
        folder = self.ended_run('rOld', age=25 * 3600)
        pid = self.sleeper(os.path.join(folder, 'wt', 'n'))
        s.submit(plain_task('lft'))
        with self.inside(s):
            q.append_event('lft', 1, 'failed', 'test', 'the run ended', {'run': 'rOld'})
        self.assertIsNone(s.tasks()['lft']['alive'])
        self.sweep(s)
        self.assertTrue(tl.alive(pid))
        self.assertIsNone(s.tasks()['lft']['alive'])

    def test_a_fault_of_the_sweep_is_a_line_and_the_pass_goes_on(self):
        s = self.scene('end')
        with self.inside(s):
            queue = q.Queue(s.folder)
            with mock.patch.object(leftovers, 'snapshot', side_effect=RuntimeError('boom')), mock.patch.object(q.status, 'engine_alive', return_value=False):
                self.ended_run('rX')
                queue.sweep_leftovers(force=True)
            self.assertTrue(any('leftover sweep: RuntimeError: boom' in line for line in queue.log), queue.log)

    def test_the_sweep_looks_at_most_once_a_minute(self):
        s = self.scene('end')
        self.ended_run('rX')
        with self.inside(s):
            queue = q.Queue(s.folder)
            queue.sweep_leftovers(force=True)
            with mock.patch.object(leftovers, 'snapshot', side_effect=AssertionError('listed again')):
                queue.sweep_leftovers()


if __name__ == '__main__':
    unittest.main()
