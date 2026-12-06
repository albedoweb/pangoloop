"""What a worker left running in a run's trees (December 5, 2026; pangoloop/leftovers.py). Real small processes, no model: a `sleep` started with
its current directory in a scratch tree, in a session of its own, is found; one outside is not; the engine's recorded child, a process with a
terminal and a folder that does not exist are not; a listing that fails says so and is never read as none. `cleanup --leftovers` ends the found
one, only when it is provably the same. The three modes of `[limits] leftovers` at the end of a run, at the hand-out of a slot's tree and in the
queue."""
import json
import os
import pty
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

import helpers
import support
import test_isolated_runs as iso
import test_task_stages as ts
from pangoloop import children, config, leftovers, lifecycle, slots, slottrees
from test_queue import QScene, plain_hidden, plain_task

LEAVE = ('import subprocess\nsubprocess.Popen(["sleep", "120"], start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, '
         'stderr=subprocess.DEVNULL)\n')


def setUpModule():
    support.quiet_resource_warnings()


def alive(pid):
    out = subprocess.run(['ps', '-o', 'stat=', '-p', str(pid)], capture_output=True, text=True).stdout.strip()
    return bool(out) and not out.startswith('Z')


def wait_gone(pid, seconds=10):
    end = time.time() + seconds
    while time.time() < end:
        if not alive(pid):
            return True
        time.sleep(0.05)
    return not alive(pid)


class Sleepers(unittest.TestCase):
    """Starts `sleep` processes and ends every one of them at the end of the test."""

    def setUp(self):
        self.started = []
        self.home = os.path.realpath(support.temp_dir(self))
        self.addCleanup(self.reap)

    def reap(self):
        for pid in self.started:
            try:
                os.kill(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        for process in getattr(self, 'processes', []):
            try:
                process.wait(timeout=5)
            except (subprocess.TimeoutExpired, ChildProcessError):
                pass

    processes: list = []

    def sleeper(self, cwd, seconds='60'):
        self.processes = getattr(self, 'processes', [])
        process = subprocess.Popen(['sleep', seconds], cwd=cwd, start_new_session=True, stdin=subprocess.DEVNULL,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.started.append(process.pid)
        self.processes.append(process)
        time.sleep(0.2)
        return process.pid

    def tree(self, name='tree'):
        path = os.path.join(self.home, name)
        os.makedirs(path)
        return path


class Finding(Sleepers):
    def test_a_process_in_the_tree_is_found_with_its_start_time_and_command_and_one_outside_is_not(self):
        inside, outside = self.tree('inside'), self.tree('outside')
        pid = self.sleeper(inside)
        other = self.sleeper(outside, '61')
        began = time.perf_counter()
        found = leftovers.in_trees([inside])
        took = time.perf_counter() - began
        print(f'\nONE LISTING: {took:.2f} s; found {[(item["pid"], item["command"]) for item in found]}')
        self.assertIsNone(found.error)
        self.assertEqual([item['pid'] for item in found], [pid])
        self.assertEqual(found[0]['command'], 'sleep 60')
        self.assertEqual(found[0]['started'], children.start_time(pid))
        self.assertEqual(os.path.realpath(found[0]['cwd']), inside)
        self.assertNotIn(other, [item['pid'] for item in found])
        self.assertEqual(leftovers.in_trees([inside, outside]).__len__(), 2, 'a folder inside the list is covered, two folders find both')
        print('SENTENCE:', leftovers.sentence(found))
        self.assertEqual(leftovers.sentence(found), f'1 process still works in this run\'s trees: {pid} sleep 60')

    def test_a_subfolder_counts_and_a_folder_that_does_not_exist_gives_nothing(self):
        tree = self.tree()
        deep = os.path.join(tree, 'a', 'b')
        os.makedirs(deep)
        pid = self.sleeper(deep)
        self.assertEqual([item['pid'] for item in leftovers.in_trees([tree])], [pid])
        missing = leftovers.in_trees([os.path.join(self.home, 'no-such-folder')])
        self.assertEqual((list(missing), missing.error, missing.terminal), ([], None, []))

    def test_the_engines_recorded_child_is_not_a_leftover(self):
        tree = self.tree()
        pid = self.sleeper(tree)
        runs = os.path.join(self.home, 'runs')
        folder = os.path.join(runs, 'r1')
        os.makedirs(folder)
        with open(os.path.join(folder, 'state.json'), 'w') as handle:
            json.dump({'version': leftovers_state_version(), 'children': {str(pid): children.entry(pid, 'worker', 'sleep')}}, handle)
        self.assertEqual(leftovers.recorded_pids(runs), {pid})
        found = leftovers.in_trees([tree], exclude=leftovers.recorded_pids(runs))
        self.assertEqual(list(found), [], 'it is children.py\'s business')

    def test_a_process_with_a_terminal_is_listed_apart_and_is_never_ended(self):
        tree = self.tree()
        child, master = pty.fork()
        if child == 0:
            os.chdir(tree)
            os.execvp('sleep', ['sleep', '62'])
        self.started.append(child)
        self.addCleanup(os.close, master)
        time.sleep(0.4)
        found = leftovers.in_trees([tree])
        print('\nWITH A TERMINAL:', list(found), found.terminal and found.terminal[0]['command'])
        self.assertEqual(list(found), [])
        self.assertEqual([item['pid'] for item in found.terminal], [child])
        text = leftovers.sentence(found)
        print('SENTENCE:', text)
        self.assertEqual(text, f'left alone: has a terminal: {child} sleep 62')
        ended, alone = leftovers.end(list(found))
        self.assertEqual((ended, alone), ([], []))
        self.assertTrue(alive(child))

    def test_a_listing_that_fails_says_so_and_is_never_none(self):
        tree = self.tree()
        self.sleeper(tree)
        fake = os.path.join(self.home, 'bin')
        os.makedirs(fake)
        with open(os.path.join(fake, 'lsof'), 'w') as handle:
            handle.write('#!/bin/sh\necho "lsof: WARNING: something is wrong" >&2\nexit 5\n')
        os.chmod(os.path.join(fake, 'lsof'), 0o755)
        with mock.patch.object(leftovers.sys, 'platform', 'darwin'), mock.patch.dict(os.environ, {'PATH': fake + os.pathsep + os.environ['PATH']}):
            failed = leftovers.in_trees([tree])
            print('\nFAILING TOOL:', failed.error)
            self.assertEqual(list(failed), [])
            self.assertTrue(failed.error.startswith('could not be listed: lsof exited 5: lsof: WARNING'), failed.error)
            said = leftovers.sentence(failed)
            self.assertEqual(said, f"the processes in this run's trees {failed.error}")
        with mock.patch.object(leftovers.sys, 'platform', 'darwin'), mock.patch.dict(os.environ, {'PATH': fake.replace('bin', 'nothing')}):
            missing = leftovers.in_trees([tree])
            print('MISSING TOOL:', missing.error)
            self.assertEqual(missing.error, 'could not be listed: the listing tool (lsof) is missing')

    def test_the_engines_own_process_and_its_ancestors_are_left_out(self):
        tree = self.tree()
        mine = subprocess.Popen([sys.executable, '-c', 'import os,time\nos.chdir(%r)\ntime.sleep(60)' % tree])
        self.started.append(mine.pid)
        time.sleep(0.5)
        self.assertEqual([item['pid'] for item in leftovers.in_trees([tree])], [mine.pid])
        self.assertEqual([item['pid'] for item in leftovers.in_trees([tree], exclude={mine.pid})], [])


def leftovers_state_version():
    from pangoloop import resume
    return resume.STATE_VERSION


class Ending(Sleepers):
    def test_end_ends_the_listed_process_and_proves_it_gone(self):
        tree = self.tree()
        pid = self.sleeper(tree)
        found = leftovers.in_trees([tree])
        ended, alone = leftovers.end(list(found))
        print('\nENDED:', ended, 'LEFT ALONE:', alone)
        self.assertEqual((ended, alone), ([f'{pid} sleep 60'], []))
        self.assertTrue(wait_gone(pid))
        self.assertEqual(leftovers.end(list(found)), ([], []), 'a process that is gone is not an error')

    def test_a_process_whose_start_time_does_not_match_is_left_alone(self):
        tree = self.tree()
        pid = self.sleeper(tree)
        item = dict(leftovers.in_trees([tree])[0], started='Mon Jan  1 00:00:00 1990')
        ended, alone = leftovers.end([item])
        print('\nLEFT ALONE:', alone)
        self.assertEqual(ended, [])
        self.assertEqual(len(alone), 1)
        self.assertIn('a process with this pid runs now, but it did not start at the listed time, so it is not the one listed', alone[0])
        self.assertTrue(alive(pid))

    def test_a_process_that_ignores_sigterm_is_killed_after_the_wait(self):
        tree = self.tree()
        process = subprocess.Popen(['sh', '-c', 'trap "" TERM; while true; do sleep 1; done'], cwd=tree, start_new_session=True)
        self.started.append(process.pid)
        time.sleep(0.5)
        found = leftovers.in_trees([tree])
        pids = [item['pid'] for item in found]
        self.assertIn(process.pid, pids)
        ended, alone = leftovers.end([item for item in found if item['pid'] == process.pid], wait=0.5)
        self.assertEqual(len(ended), 1, (ended, alone))
        self.assertTrue(wait_gone(process.pid))
        process.wait(timeout=5)


def leaving_nodes():
    return (helpers.script_node('leave', 'run `python3 leave.py`'), helpers.node_text('a', deps='leave', write_scope='a.txt'))


class Run(Sleepers):
    """A stand-in run whose script node starts a `sleep` in its own session in the node's tree and leaves."""

    def scene(self, trees=None):
        s = iso.Scene(self, *leaving_nodes(), files={'leave.py': LEAVE, 'base.txt': 'base\n'})
        self.s = s
        env = {'PANGOLOOP_TREES': trees} if trees else {}
        self.env = env
        self.addCleanup(self.kill_in, s.home)
        return s

    def kill_in(self, home):
        for item in leftovers.in_trees([home]):
            try:
                os.kill(item['pid'], signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass

    def test_report_says_it_in_the_result_and_the_output_and_cleanup_names_the_command(self):
        s = self.scene(trees='slot')
        self.env = dict(self.env, PANGOLOOP_LEFTOVERS='report')   # the default is "end" (tests/test_leftovers_end.py)
        code, output = s.run('r1', env=self.env)
        self.assertEqual(code, 0, output)
        said = [line for line in output.splitlines() if line.startswith('leftovers:')]
        print('\nRUN SAID:', said)
        result = s.result('r1')
        self.assertEqual([item['command'] for item in result['leftovers']], ['sleep 120'])
        pid = result['leftovers'][0]['pid']
        self.assertTrue(alive(pid), 'report only says it')
        self.assertEqual(said, [f"leftovers: 1 process still works in this run's trees: {pid} sleep 120; end them with `pangoloop cleanup r1 --leftovers`"])
        code, output = s.command('cleanup', 'r1', env=self.env)
        print('CLEANUP SAID:', output.strip())
        self.assertEqual(code, 0, output)
        self.assertIn(f"1 process still works in this run's trees: {pid} sleep 120; end them with `pangoloop cleanup r1 --leftovers`", output)
        self.assertNotIn('no children recorded', output)
        self.assertTrue(alive(pid))
        code, output = s.command('cleanup', 'r1', '--leftovers', env=self.env)
        print('CLEANUP --leftovers SAID:', output.strip())
        self.assertEqual(code, 0, output)
        self.assertIn(f'ended {pid} sleep 120', output)
        self.assertTrue(wait_gone(pid))
        code, output = s.command('cleanup', 'r1', env=self.env)
        self.assertIn('no children recorded', output, 'nothing works there any more')

    def test_end_ends_the_provably_same_process_at_the_end_of_the_run(self):
        s = self.scene(trees='slot')
        code, output = s.run('r1', env=dict(self.env, PANGOLOOP_LEFTOVERS='end'))
        self.assertEqual(code, 0, output)
        said = [line for line in output.splitlines() if line.startswith('leftovers:')]
        print('\nRUN SAID:', said)
        self.assertEqual(len(said), 1)
        self.assertRegex(said[0], r'^leftovers: ended \d+ sleep 120$')
        self.assertEqual(s.result('r1')['leftovers'], [])
        pid = int(said[0].split()[2])
        self.assertTrue(wait_gone(pid))

    def test_the_run_that_takes_the_slot_next_says_what_an_earlier_one_left_in_its_tree_and_end_ends_it(self):
        s = self.scene(trees='slot')
        self.env = dict(self.env, PANGOLOOP_LEFTOVERS='report')
        code, output = s.run('r1', env=self.env)
        self.assertEqual(code, 0, output)
        first = s.result('r1')['leftovers']
        self.assertEqual(len(first), 1, first)
        pid = first[0]['pid']
        code, output = s.run('r2', env=self.env)
        self.assertEqual(code, 0, output)
        said = [line for line in output.splitlines() if 'of an earlier run still work' in line]
        print('\nHAND-OUT SAID:', said)
        self.assertEqual(len(said), 1)
        self.assertIn(f'1 process of an earlier run still works in the tree of slot 0: {pid} sleep 120', said[0])
        self.assertTrue(alive(pid), 'report starts the run anyway')
        self.assertEqual(s.result('r2')['verdict'], 'verified')
        code, output = s.run('r3', env=dict(self.env, PANGOLOOP_LEFTOVERS='end'))
        self.assertEqual(code, 0, output)
        ended = [line for line in output.splitlines() if line.startswith('leftovers: ended')]
        print('HAND-OUT END SAID:', ended)
        self.assertTrue(any(f'ended {pid} sleep 120 (an earlier run' in line for line in ended), ended)
        self.assertTrue(wait_gone(pid))

    def test_an_unknown_mode_is_a_configuration_error(self):
        s = self.scene()
        code, output = s.command('config', env={'PANGOLOOP_LEFTOVERS': 'kill'})
        print('\nCONFIG:', output.strip().splitlines()[-1])
        self.assertNotEqual(code, 0)
        self.assertIn("[limits] leftovers = 'kill' (from env PANGOLOOP_LEFTOVERS) is not a mode; the known modes are report, end, wait", output)
        code, output = s.command('config', env={'PANGOLOOP_LEFTOVERS': 'wait'})
        self.assertIn('limits.leftovers = \'wait\'', output)


class InTheQueue(Sleepers):
    def engines_ended(self, s):
        """A cancelled task's run stops its engine after the command returns; the engine still writes in the run's folder until it is gone, so the
        scratch tree is removed only when no run's engine is alive (the teardown failure "Directory not empty" of December 5, 2026)."""
        runs = os.path.join(s.folder, '.pangoloop', 'runs')
        deadline = time.time() + 60
        while time.time() < deadline:
            names = [name for name in os.listdir(runs)] if os.path.isdir(runs) else []
            if not any(lifecycle._live_engine(os.path.join(runs, name)) for name in names if not name.startswith('.')):
                return
            time.sleep(0.2)
        self.fail('a run of the scene still had a live engine 60 seconds after the test')

    def scene(self, mode):
        s = QScene(ts.Hold(self.addCleanup), 'read = false\ntick_seconds = 1\n')
        self.addCleanup(self.engines_ended, s)   # runs before the scratch tree is removed (cleanups run last-in first)
        s.env = dict(s.env, PANGOLOOP_TREES='slot', PANGOLOOP_LEFTOVERS=mode)
        root = os.path.join(s.folder, '.pangoloop', 'runs', '.slots', '0', 'trees', 'root')
        os.makedirs(root)
        pid = self.sleeper(root, '61')
        s.preseal(plain_task('lft'), {'test_hidden.py': plain_hidden('src/lft/')})
        return s, pid

    def test_wait_keeps_the_task_from_starting_says_why_and_asks_and_the_task_goes_when_the_process_has_ended(self):
        s, pid = self.scene('wait')
        s.script({'task-lft-r1:work': [{'sleep': 30}]})
        s.submit(plain_task('lft'))
        for _ in range(4):
            s.tick()
        found = s.tasks()['lft']
        print('\nWAITS FOR:', found['waits_for'])
        self.assertEqual(found['state'], 'ready')
        self.assertEqual(len(found['waits_for']), 1)
        self.assertIn(f'the tree of slot 0 is not given out: 1 process still works in the tree of slot 0: {pid} sleep 61; end them (`pangoloop cleanup <run> --leftovers`) or wait for them to end',
                      found['waits_for'][0])
        ask = next(a for a in s.asks() if a['id'] == 'slot-0:leftovers')
        print('ASK:', ask['question'])
        self.assertEqual((ask['kind'], ask['for']), ('leftovers', 'main-agent'))
        os.kill(pid, signal.SIGKILL)
        self.assertTrue(wait_gone(pid))
        time.sleep(5.5)   # the dispatcher keeps one listing for five seconds
        s.until(lambda t: t['lft']['state'] == 'running', 'the task goes when nothing works in the tree', seconds=120)
        self.assertNotIn('slot-0:leftovers', [a['id'] for a in s.asks()])
        s.ok('cancel', 'lft')

    def test_report_starts_the_task_anyway_and_its_start_event_says_so(self):
        s, pid = self.scene('report')
        s.script({'task-lft-r1:work': [{'sleep': 30}]})
        s.submit(plain_task('lft'))
        s.until(lambda t: t['lft']['state'] == 'running', 'the task started', seconds=120)
        event = [e for e in s.events('lft') if e['state'] == 'running'][-1]
        print('\nSTART EVENT:', event['why'])
        self.assertIn(f'1 process of an earlier run still work in this tree: {pid} sleep 61', event['why'])
        self.assertTrue(alive(pid))
        s.ok('cancel', 'lft')   # its run's engine is waited for in the cleanup (engines_ended), not by a fixed sleep

    def test_the_end_of_a_run_with_leftovers_is_an_event_of_the_task_with_the_fact(self):
        from pangoloop import queue as q
        s = QScene(self, 'read = false\n')
        queue = q.Queue(s.folder)
        seen = []
        queue.event = lambda view, state, why, facts=None, **kw: seen.append((state, why, facts))
        view = mock.Mock(facts={})
        item = {'pid': 4242, 'started': 'x', 'command': 'sleep 120', 'cwd': '/t'}
        queue.say_leftovers(view, 'task-t-r1', {'leftovers': [item]})
        queue.say_leftovers(view, 'task-t-r1', {'leftovers': []})
        print('\nEVENT:', seen)
        self.assertEqual(seen, [(None, "1 process still works in this run's trees: 4242 sleep 120; end them with `pangoloop cleanup task-t-r1 --leftovers`",
                                 {'leftovers': [item], 'leftovers_run': 'task-t-r1'})])
        view.facts = {'leftovers_run': 'task-t-r1'}
        queue.say_leftovers(view, 'task-t-r1', {'leftovers': [item]})
        self.assertEqual(len(seen), 1, 'once for each run')


if __name__ == '__main__':
    unittest.main()
