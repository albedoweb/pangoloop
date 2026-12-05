"""Isolated runs (December 3, 2026). A run works in a git worktree of its own (`<run>/root`), made
from a base commit; its node branches are `pangoloop/<run>/n/<node>`; its result is one commit on a result branch; the project
folder is never written to; `pangoloop land` puts the result into the project folder, `pangoloop stop` ends a live run.

The acceptance test of the step is `test_four_runs_of_one_plan_at_once` (the acceptance test of isolated runs): N runs of one plan,
with the same node ids, started together against one project folder, all end verified, each result equal to the run alone, the
project folder untouched down to `git status` and the bytes of its index.

The engine runs in processes of its own (tests/resume_driver.py: the model replaced by a stub that writes <node>.txt)."""
import json
import os
import re
import signal
import subprocess
import sys
import time
import unittest
from unittest import mock

import helpers
import support
import pangoloop
from pangoloop import resume

DRIVER = os.path.join(support.ROOT, 'tests', 'resume_driver.py')


def setUpModule():
    support.quiet_resource_warnings()


def plan_nodes():
    """Two build nodes, an acceptance node and a review node."""
    return (helpers.node_text('a', write_scope='a.txt'), helpers.node_text('b', write_scope='b.txt'),
            helpers.node_text('acc', role='acceptance', deps='a, b', write_scope='nothing', VERIFY='`test -f a.txt && test -f b.txt`'),
            helpers.node_text('rev', role='review', category='review', deps='acc', write_scope='nothing'))


def alive(pid: int) -> bool:
    out = subprocess.run(['ps', '-o', 'stat=', '-p', str(pid)], capture_output=True, text=True).stdout.strip()
    return bool(out) and not out.startswith('Z')


class Scene:
    """A project folder (a repository with one commit), a runs folder outside it, a plan; engines and commands to start."""

    def __init__(self, test, *nodes, files=None):
        self.test = test
        self.home = support.temp_dir(test)
        self.repo = helpers.make_repo(self.home, files=files)
        self.runs = os.path.join(self.home, 'runs')
        self.plan = helpers.write_plan(self.home, *(nodes or plan_nodes()))
        self.processes: list = []
        test.addCleanup(self.cleanup)

    def cleanup(self):
        for process in self.processes:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            process.wait()

    def environment(self, name, **extra):
        stub = os.path.join(self.home, f'stub-{name}')
        os.makedirs(stub, exist_ok=True)
        return support.clean_environment(**{'PANGOLOOP_RUNS': self.runs, 'PANGOLOOP_ISOLATED': '1', 'SG_NODE_WORKTREES': '1',
                                            'STUB_DIR': stub, **extra})

    def stub(self, name):
        return os.path.join(self.home, f'stub-{name}')

    def behave(self, name, **behavior):
        path = os.path.join(self.home, f'behavior-{name}.json')
        with open(path, 'w') as handle:
            json.dump(behavior, handle)
        return {'STUB_BEHAVIOR': path}

    def start(self, name, *flags, plan=None, env=None):
        process = subprocess.Popen([sys.executable, DRIVER, plan or self.plan, self.repo, name, *flags], stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, text=True, env=self.environment(name, **(env or {})),
                                   cwd=support.ROOT, start_new_session=True)
        self.processes.append(process)
        return process

    def finish(self, process):
        out, err = process.communicate(timeout=120)
        return process.returncode, out + err

    def run(self, name, *flags, **kw):
        return self.finish(self.start(name, *flags, **kw))

    def command(self, *args, name='x', env=None):
        done = subprocess.run([sys.executable, '-m', 'pangoloop', *args], capture_output=True, text=True,
                              env=self.environment(name, **(env or {})), cwd=self.home, timeout=120)
        return done.returncode, done.stdout + done.stderr

    def folder(self, name):
        return os.path.join(self.runs, name)

    def state(self, name):
        return helpers.read_json(os.path.join(self.folder(name), 'state.json'))

    def result(self, name):
        return helpers.read_json(os.path.join(self.folder(name), 'result.json'))

    def wait_for(self, path, seconds=40):
        end = time.time() + seconds
        while not os.path.exists(path):
            if time.time() > end:
                raise AssertionError(f'{path} did not appear')
            time.sleep(0.05)

    def wait_accepted(self, name, node, seconds=40):
        """Until the node is accepted: a kill must not hit the middle of its integration (a git command killed there can leave a lock)."""
        end = time.time() + seconds
        while time.time() < end:
            state = resume.read_state(self.folder(name))
            if state and state['nodes'].get(node, {}).get('status') == 'accepted':
                return
            time.sleep(0.05)
        raise AssertionError(f'{node} was not accepted')

    def git(self, *args):
        return helpers.vcs(self.repo, *args).strip()

    def project_facts(self):
        """What the project folder looks like: HEAD, branch, the status, the bytes of the index. (`status` first: it may
        refresh the index once; the bytes are read after it.)"""
        status = self.git('status', '--porcelain', '--untracked-files=all')
        with open(os.path.join(self.repo, '.git', 'index'), 'rb') as handle:
            index = handle.read()
        return {'head': self.git('rev-parse', 'HEAD'), 'branch': self.git('rev-parse', '--abbrev-ref', 'HEAD'),
                'status': status, 'index': index}

    def result_commit(self, name):
        return self.result(name)['result_commit']

    def result_tree(self, name):
        return self.git('rev-parse', f'{self.result_commit(name)}^{{tree}}')

    def assert_no_broken_worktree(self):
        listing = self.git('worktree', 'list', '--porcelain')
        self.test.assertNotIn('prunable', listing)
        for line in listing.splitlines():
            if line.startswith('worktree '):
                self.test.assertTrue(os.path.isdir(line[len('worktree '):]), f'a worktree entry without a folder: {line}')


class OneRun(unittest.TestCase):
    def test_one_isolated_run_leaves_one_commit_and_the_project_untouched(self):
        s = Scene(self)
        before = s.project_facts()
        code, output = s.run('r1')
        self.assertEqual(code, 0, output)
        self.assertEqual(s.project_facts(), before, 'the project folder is untouched')
        result = s.result('r1')
        self.assertEqual(result['verdict'], 'verified')
        self.assertTrue(result['isolated'])
        self.assertEqual(result['base'], before['head'])
        self.assertEqual(result['result_branch'], 'pangoloop/r1/result')
        self.assertEqual(result['project'], os.path.realpath(s.repo))
        self.assertEqual(result['workspace'], os.path.join(os.path.realpath(s.runs), 'r1', 'root'))
        commit = result['result_commit']
        self.assertEqual(s.git('rev-parse', 'pangoloop/r1/result'), commit)
        self.assertEqual(s.git('rev-list', '--count', f"{result['base']}..{commit}"), '1', 'exactly one commit over the base')
        self.assertEqual(s.git('rev-parse', f'{commit}^'), result['base'])
        self.assertEqual(s.git('log', '-1', '--format=%s', commit), 'r1: result')
        self.assertEqual(sorted(s.git('ls-tree', '-r', '--name-only', commit).split()), ['a.txt', 'b.txt', 'base.txt'])
        state = s.state('r1')
        for key in ('isolated', 'project', 'workspace', 'base', 'result_branch', 'result_commit'):
            self.assertEqual(state[key], result[key], key)
        self.assertEqual(s.git('branch', '--list', 'pangoloop/r1/n/*').replace('*', '').split(),
                         ['pangoloop/r1/n/a', 'pangoloop/r1/n/b'], 'node branches carry the run and stay')
        self.assertTrue(os.path.isdir(result['workspace']), 'the workspace stays until land or cleanup removes it')
        s.assert_no_broken_worktree()


class FourRuns(unittest.TestCase):
    def check_four(self, s, single_tree):
        names = ['p1', 'p2', 'p3', 'p4']
        processes = [s.start(name) for name in names]
        for name, process in zip(names, processes):
            code, output = s.finish(process)
            self.assertEqual(code, 0, f'{name}: {output}')
        for name in names:
            self.assertEqual(s.result(name)['verdict'], 'verified', name)
            self.assertEqual(s.result_tree(name), single_tree, f'{name}: its result equals the run alone')
            self.assertEqual(s.git('rev-list', '--count', f"{s.result(name)['base']}..{s.result_commit(name)}"), '1')
            state = s.state(name)
            for node in ('a', 'b'):
                entry = state['nodes'][node]
                self.assertEqual([item['branch'] for item in entry['worktrees']], [f'pangoloop/{name}/n/{node}'])
                self.assertEqual(s.git('rev-parse', f'pangoloop/{name}/n/{node}'), entry['branch_commit'],
                                 'no branch of this run was renamed or moved by another run')
        # `+` before a branch means it is still checked out in a linked worktree: what that means is asserted on its own, below
        branches = [line.strip().lstrip('*+ ') for line in s.git('branch', '--list', 'pangoloop/*/n/*').splitlines()]
        self.assertEqual(sorted(branches), sorted(f'pangoloop/{name}/n/{node}' for name in ['alone'] + names for node in ('a', 'b')))
        registered = [line[len('worktree '):] for line in s.git('worktree', 'list', '--porcelain').splitlines()
                      if line.startswith('worktree ')]
        self.assertEqual([path for path in registered if os.sep + 'wt' + os.sep in path], [],
                         'a node worktree of a finished run is still registered (its removal failed and was ignored)')
        self.assertEqual(sorted(os.path.basename(path) for path in registered if path != os.path.realpath(s.repo)),
                         ['root'] * 5, 'only the workspaces of the five runs are registered')
        self.assertEqual([line for line in s.git('branch', '--list', 'pangoloop/*/n/*').splitlines() if line.lstrip().startswith('+')],
                         [], 'a node branch is still checked out in a worktree')
        for name in ['alone'] + names:
            self.assertEqual(s.state(name).get('leftover_worktrees', []), [], name)
        s.assert_no_broken_worktree()

    def alone(self):
        s = Scene(self)
        code, output = s.run('alone')
        self.assertEqual(code, 0, output)
        return s, s.result_tree('alone')

    def test_four_runs_of_one_plan_at_once(self):
        s, single = self.alone()
        before = s.project_facts()
        self.check_four(s, single)
        self.assertEqual(s.project_facts(), before, 'the project folder is untouched')

    def test_four_runs_at_once_leave_a_changed_and_an_untracked_file_as_they_were(self):
        s, single = self.alone()
        with open(os.path.join(s.repo, 'base.txt'), 'w') as handle:
            handle.write('changed by the person\n')
        with open(os.path.join(s.repo, 'mine.txt'), 'wb') as handle:
            handle.write(b'untracked \x00 bytes\n')
        before = s.project_facts()
        self.assertIn('M base.txt', before['status'])
        self.assertIn('?? mine.txt', before['status'])
        self.check_four(s, single)
        self.assertEqual(s.project_facts(), before)
        with open(os.path.join(s.repo, 'base.txt')) as handle:
            self.assertEqual(handle.read(), 'changed by the person\n')
        with open(os.path.join(s.repo, 'mine.txt'), 'rb') as handle:
            self.assertEqual(handle.read(), b'untracked \x00 bytes\n')


class Stop(unittest.TestCase):
    def test_stop_ends_one_of_three_live_runs_and_the_others_end_verified(self):
        s = Scene(self)
        hang = helpers.write_plan(s.home, helpers.script_node('hang', 'run `echo $$ > "$STUB_DIR/hang.pid"; sleep 300`'),
                                  name='hang.md')
        slow = s.behave('slow', a=['delay:6'], b=['delay:6'])
        stopped = s.start('s1', plan=hang)
        others = [s.start('s2', env=slow), s.start('s3', env=slow)]
        s.wait_for(os.path.join(s.stub('s1'), 'hang.pid'))
        shell = int(open(os.path.join(s.stub('s1'), 'hang.pid')).read())
        code, output = s.command('stop', 's1')
        self.assertEqual(code, 0, output)
        self.assertNotEqual(stopped.wait(timeout=30), None)
        self.assertFalse(alive(stopped.pid), 'the engine is gone')
        deadline = time.time() + 10
        while alive(shell) and time.time() < deadline:
            time.sleep(0.1)
        self.assertFalse(alive(shell), 'the command the engine started is gone')
        self.assertEqual(s.result('s1')['verdict'], 'stopped')
        for name, process in (('s2', others[0]), ('s3', others[1])):
            code, output = s.finish(process)
            self.assertEqual(code, 0, output)
            self.assertEqual(s.result(name)['verdict'], 'verified')
        code, output = s.command('stop', 's1')
        self.assertEqual(code, 0)
        self.assertIn('not running', output, 'a run that is not live is a line, not an error')
        s.assert_no_broken_worktree()

    def test_stop_never_signals_a_process_with_another_start_time(self):
        s = Scene(self)
        helpers.write_plan(s.home, helpers.node_text('a', write_scope='a.txt'), name='plan2.md')
        folder = s.folder('ghost')
        os.makedirs(os.path.join(folder, 'workers'))
        sleeper = subprocess.Popen(['sleep', '60'])
        self.addCleanup(sleeper.kill)
        resume.write_state(folder, {'version': 1, 'run': 'ghost', 'children': {}})
        with open(os.path.join(folder, 'lock.json'), 'w') as handle:
            json.dump({'pid': sleeper.pid, 'started_at': 'x', 'process_started': 'Mon Jan  1 00:00:00 2001'}, handle)
        code, output = s.command('stop', 'ghost', '--wait', '1')
        self.assertEqual(code, 0, output)
        self.assertIsNone(sleeper.poll(), 'the process of that id was not the run: it was left alone')


class Land(unittest.TestCase):
    def verified_run(self, s, name='l1', *flags):
        code, output = s.run(name, *flags)
        self.assertEqual(code, 0, output)

    def test_land_puts_the_result_into_the_project_and_a_second_land_is_refused(self):
        s = Scene(self)
        self.verified_run(s)
        workspace = s.result('l1')['workspace']
        code, output = s.command('land', 'l1')
        self.assertEqual(code, 0, output)
        self.assertRegex(output, r'landed: 2 files of l1 .* are now an uncommitted change')
        self.assertEqual(s.git('status', '--porcelain', '--untracked-files=all').splitlines(), ['?? a.txt', '?? b.txt'])
        self.assertEqual(s.git('diff', '--cached', '--name-only'), '', 'the index is untouched')
        self.assertEqual(open(os.path.join(s.repo, 'a.txt')).read(), 'a')
        self.assertFalse(os.path.exists(workspace), 'the workspace is removed after the land')
        s.assert_no_broken_worktree()
        self.assertTrue(s.state('l1')['landed'])
        code, output = s.command('land', 'l1')
        self.assertEqual(code, 2)
        self.assertIn('already', output)

    def test_land_is_refused_when_the_project_moved_on(self):
        s = Scene(self)
        self.verified_run(s)
        with open(os.path.join(s.repo, 'other.txt'), 'w') as handle:
            handle.write('x')
        s.git('add', '-A')
        s.git('commit', '-q', '-m', 'moved')
        code, output = s.command('land', 'l1')
        self.assertEqual(code, 2, output)
        self.assertIn('base', output)
        self.assertFalse(os.path.exists(os.path.join(s.repo, 'a.txt')), 'nothing was applied')
        self.assertTrue(os.path.isdir(s.result('l1')['workspace']), 'a refusal removes nothing')

    def test_land_is_refused_when_a_touched_file_is_changed_or_untracked_there(self):
        s = Scene(self)
        self.verified_run(s)
        with open(os.path.join(s.repo, 'b.txt'), 'w') as handle:
            handle.write('mine')
        code, output = s.command('land', 'l1')
        self.assertEqual(code, 2, output)
        self.assertIn('b.txt', output)
        self.assertFalse(os.path.exists(os.path.join(s.repo, 'a.txt')), 'nothing is applied partly')
        os.remove(os.path.join(s.repo, 'b.txt'))
        with open(os.path.join(s.repo, 'base.txt'), 'w') as handle:   # a changed file the result does not touch is no obstacle
            handle.write('changed\n')
        code, output = s.command('land', 'l1')
        self.assertEqual(code, 0, output)
        self.assertEqual(open(os.path.join(s.repo, 'base.txt')).read(), 'changed\n')

    def test_land_is_refused_for_a_run_that_is_not_verified(self):
        s = Scene(self)
        code, output = s.run('bad', env=s.behave('bad', a=['fail']))
        self.assertEqual(code, 1, output)
        self.assertIsNone(s.result('bad')['result_commit'])
        code, output = s.command('land', 'bad')
        self.assertEqual(code, 2)
        self.assertIn('not verified', output)

    def test_the_end_of_a_run_that_is_not_verified_leaves_the_work_uncommitted_in_the_workspace(self):
        s = Scene(self)
        code, output = s.run('bad', env=s.behave('bad', rev=['changes']))
        self.assertEqual(code, 1, output)
        result = s.result('bad')
        self.assertIsNone(result['result_commit'])
        status = helpers.vcs(result['workspace'], 'status', '--porcelain')
        self.assertIn('a.txt', status)
        self.assertEqual(helpers.vcs(result['workspace'], 'rev-parse', 'HEAD').strip(), result['base'])

    def test_the_short_form_lands_by_itself_and_no_land_leaves_the_branch(self):
        from project_helpers import make_project, pangoloop, write_plan, SCRIPT_PLAN
        folder, env = make_project(self)
        write_plan(folder, 'checks.md', SCRIPT_PLAN.replace('run `true`', 'run `echo hi > made.txt`')
                   .replace('write_scope: nothing\n- STEPS', 'write_scope: made.txt\n- STEPS'))
        done = pangoloop('run', 'checks', '--name', 'auto', cwd=folder, env=env)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertRegex(done.stdout, r'(?m)^landed: 1 file of auto .* is now an uncommitted change')
        self.assertEqual(open(os.path.join(folder, 'made.txt')).read(), 'hi\n')
        done = pangoloop('run', 'checks', '--name', 'kept', '--no-land', cwd=folder, env=env)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn('pangoloop land kept', done.stdout)
        self.assertNotRegex(done.stdout.split('run: kept', 1)[1], r'(?m)^landed: ')
        state = json.load(open(os.path.join(folder, '.pangoloop', 'runs', 'kept', 'state.json')))
        self.assertFalse(state.get('landed'))
        self.assertEqual(state['result_branch'], 'pangoloop/kept/result')


class Resume(unittest.TestCase):
    def test_a_resume_of_an_interrupted_isolated_run_equals_the_uninterrupted_one(self):
        s = Scene(self)
        code, output = s.run('whole')
        self.assertEqual(code, 0, output)
        slow = s.behave('cut', b=['sleep', 'ok'])
        process = s.start('cut', env=slow)
        s.wait_for(os.path.join(s.stub('cut'), 'b.started'))
        s.wait_accepted('cut', 'a')
        before = s.project_facts()
        os.killpg(process.pid, signal.SIGKILL)
        process.communicate(timeout=30)
        self.assertFalse(os.path.exists(os.path.join(s.folder('cut'), 'result.json')))
        code, output = s.run('cut', '--resume', env=slow)
        self.assertEqual(code, 0, output)
        self.assertEqual(s.result('cut')['verdict'], 'verified')
        self.assertEqual(s.result_tree('cut'), s.result_tree('whole'))
        self.assertEqual(s.git('rev-list', '--count', f"{s.result('cut')['base']}..{s.result_commit('cut')}"), '1')
        self.assertEqual(s.project_facts(), before)
        self.assertIn('pangoloop/cut/n/b-interrupted-1', s.git('branch', '--list', 'pangoloop/cut/n/b*'),
                      'the set-aside branch stays inside the run\'s names')
        s.assert_no_broken_worktree()

    def test_a_resume_does_not_prune_the_entries_of_another_run(self):
        s = Scene(self)
        other = os.path.join(s.home, 'foreign-checkout')
        s.git('worktree', 'add', '-q', '-b', 'foreign', other, 'HEAD')
        os.rename(other, other + '-moved')   # another live run's entry whose folder is away for a moment
        slow = s.behave('cut', b=['sleep', 'ok'])
        process = s.start('cut', env=slow)
        s.wait_for(os.path.join(s.stub('cut'), 'b.started'))
        s.wait_accepted('cut', 'a')
        os.killpg(process.pid, signal.SIGKILL)
        process.communicate(timeout=30)
        code, output = s.run('cut', '--resume', env=slow)
        self.assertEqual(code, 0, output)
        self.assertIn(other, s.git('worktree', 'list', '--porcelain'), 'the entry of the other checkout was not pruned')


class LeftoverLocks(unittest.TestCase):
    """A git killed with SIGKILL leaves its `.lock` file, and every later git command on that file fails for good."""

    def entry_of(self, s, folder):
        """The folder of the repository's worktree entry whose worktree lies under `folder`."""
        entries = os.path.join(s.repo, '.git', 'worktrees')
        for name in sorted(os.listdir(entries)):
            with open(os.path.join(entries, name, 'gitdir')) as handle:
                pointer = handle.read().strip()
            if os.path.realpath(pointer).startswith(os.path.realpath(folder) + os.sep):
                return os.path.join(entries, name)
        raise AssertionError('no entry under ' + folder)

    def interrupted(self, s, name, slow):
        process = s.start(name, env=slow)
        s.wait_for(os.path.join(s.stub(name), 'b.started'))
        s.wait_accepted(name, 'a')
        os.killpg(process.pid, signal.SIGKILL)
        process.communicate(timeout=30)

    def test_resume_removes_the_lock_a_killed_git_left_in_its_own_workspace_entry_and_the_run_ends_verified(self):
        s = Scene(self)
        slow = s.behave('cut', b=['sleep', 'ok'])
        self.interrupted(s, 'cut', slow)
        entry = os.path.join(self.entry_of(s, s.folder('cut') + os.sep + 'root'))
        planted = [os.path.join(entry, 'index.lock'), os.path.join(entry, 'HEAD.lock')]
        for path in planted:
            open(path, 'w').close()
        code, output = s.run('cut', '--resume', env=slow)
        self.assertEqual(code, 0, output)
        self.assertEqual(s.result('cut')['verdict'], 'verified')
        for path in planted:
            self.assertFalse(os.path.exists(path), path)
            self.assertEqual(sum(1 for line in output.splitlines() if line.startswith('resume: removed ') and path in line), 1, output)

    def test_resume_leaves_the_lock_in_the_entry_of_another_run_alone(self):
        s = Scene(self)
        other = os.path.join(s.home, 'foreign-checkout')
        s.git('worktree', 'add', '-q', '-b', 'foreign', other, 'HEAD')
        foreign = self.entry_of(s, other)
        slow = s.behave('cut', b=['sleep', 'ok'])
        self.interrupted(s, 'cut', slow)
        lock = os.path.join(foreign, 'index.lock')
        open(lock, 'w').close()
        code, output = s.run('cut', '--resume', env=slow)
        self.assertEqual(code, 0, output)
        self.assertTrue(os.path.exists(lock), 'the lock of another run\'s entry was removed')
        self.assertNotIn(lock, output)

    def test_cleanup_removes_the_lock_a_killed_git_left_in_the_runs_entry(self):
        s = Scene(self)
        slow = s.behave('cut', b=['sleep', 'ok'])
        self.interrupted(s, 'cut', slow)
        lock = os.path.join(self.entry_of(s, s.folder('cut') + os.sep + 'root'), 'index.lock')
        open(lock, 'w').close()
        code, output = s.command('cleanup', s.folder('cut'))
        self.assertEqual(code, 0, output)
        self.assertFalse(os.path.exists(lock))
        self.assertIn(f'removed {lock}', output)
        self.assertEqual(output.strip().splitlines()[-1], 'no children recorded', 'said last, after what was done')

    def test_resume_removes_a_ref_lock_of_the_runs_own_branches_and_leaves_other_ref_locks(self):
        """The original failure of the resume test (1 in about 50 tries): a git killed in the middle of an integration left
        `refs/heads/pangoloop/<run>/n/<node>.lock`, and the next resume could not set the old branch aside."""
        s = Scene(self)
        slow = s.behave('cut', b=['sleep', 'ok'])
        self.interrupted(s, 'cut', slow)
        heads = os.path.join(s.repo, '.git', 'refs', 'heads', 'pangoloop')
        own = os.path.join(heads, 'cut', 'n', 'b.lock')
        foreign = os.path.join(heads, 'another-run', 'n', 'b.lock')
        os.makedirs(os.path.dirname(foreign))
        for path in (own, foreign):
            open(path, 'w').close()
        code, output = s.run('cut', '--resume', env=slow)
        self.assertEqual(code, 0, output)
        self.assertEqual(s.result('cut')['verdict'], 'verified')
        self.assertFalse(os.path.exists(own))
        self.assertIn(f'resume: removed {own}', output)
        self.assertTrue(os.path.exists(foreign), 'the lock of another run\'s branch was removed')

    def test_a_lock_in_the_common_folder_is_named_with_its_age_and_is_not_deleted(self):
        s = Scene(self)
        lock = os.path.join(s.repo, '.git', 'packed-refs.lock')
        open(lock, 'w').close()
        os.utime(lock, (time.time() - 600, time.time() - 600))
        with mock.patch.object(resume, 'GIT_TRIES', 2):   # one retry shows the lock is held; five make the test wait seconds for the same words
            done = resume.run_git(['git', 'pack-refs', '--all'], cwd=s.repo, capture_output=True, text=True)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn(os.path.realpath(lock), os.path.realpath(done.stderr.split("Unable to create '", 1)[1].split("'")[0]))
        self.assertRegex(done.stderr, r'packed-refs\.lock is 1\d minutes old')
        self.assertIn('may be deleted by hand', done.stderr)
        self.assertIn('does not delete it', done.stderr)
        self.assertTrue(os.path.exists(lock))


class BaseAndBranch(unittest.TestCase):
    def test_base_and_branch_name_the_result(self):
        s = Scene(self)
        first = s.git('rev-parse', 'HEAD')
        with open(os.path.join(s.repo, 'later.txt'), 'w') as handle:
            handle.write('later')
        s.git('add', '-A')
        s.git('commit', '-q', '-m', 'later')
        before = s.project_facts()
        self.assertNotEqual(before['head'], first)
        code, output = s.run('bb', f'--base={first}', '--branch=feature/mine')
        self.assertEqual(code, 0, output)
        self.assertEqual(s.git('rev-parse', 'feature/mine^'), first)
        self.assertEqual(s.git('rev-parse', 'feature/mine'), s.result_commit('bb'))
        self.assertEqual(s.result('bb')['base'], first)
        self.assertEqual(s.result('bb')['result_branch'], 'feature/mine')
        files = s.git('ls-tree', '-r', '--name-only', 'feature/mine').split()
        self.assertNotIn('later.txt', files, 'the workspace was made from the base, not from HEAD')
        self.assertIn('a.txt', files)
        self.assertEqual(s.project_facts(), before)

    def test_a_base_that_is_no_commit_stops_the_run_before_anything_is_made(self):
        s = Scene(self)
        code, output = s.run('nb', '--base=nonesuch')
        self.assertEqual(code, 2, output)
        self.assertIn('nonesuch', output)
        self.assertFalse(os.path.exists(s.folder('nb')))
        self.assertEqual(s.git('branch', '--list', 'pangoloop/*'), '')

    def test_a_result_branch_that_exists_stops_the_run(self):
        s = Scene(self)
        s.git('branch', 'taken')
        code, output = s.run('tk', '--branch=taken')
        self.assertEqual(code, 2, output)
        self.assertIn('taken', output)
        self.assertFalse(os.path.exists(s.folder('tk')))

    def test_a_node_branch_that_exists_is_not_renamed_or_deleted(self):
        s = Scene(self)
        s.git('branch', 'pangoloop/nb/n/a')
        tip = s.git('rev-parse', 'pangoloop/nb/n/a')
        code, output = s.run('nb')
        self.assertEqual(code, 1, output)
        self.assertIn('pangoloop/nb/n/a', output)
        self.assertEqual(s.git('rev-parse', 'pangoloop/nb/n/a'), tip)
        self.assertEqual(s.git('branch', '--list', 'pangoloop/nb/n/a*').replace('*', '').split(), ['pangoloop/nb/n/a'])


class Variables(unittest.TestCase):
    def config(self, s, text):
        path = os.path.join(s.home, 'with-env.toml')
        with open(os.path.join(support.ROOT, 'tests', 'fixtures', 'routes-hermes.toml')) as routes, open(path, 'w') as handle:
            handle.write(routes.read() + '\n' + text)
        return {'PANGOLOOP_CONFIG': path}

    def test_the_variables_and_the_env_table_reach_a_script_step(self):
        s = Scene(self, helpers.script_node('show', 'run `env > "$SHOW_OUT"`'))
        env = self.config(s, '[env]\nSHOW_OUT = "{run_dir}/env.out"\nTHE_RUN = "{run}"\nTHE_WS = "{workspace}"\n'
                             'THE_PROJECT = "{project}"\nPLAIN = "x"\n')
        code, output = s.run('v1', env=env)
        self.assertEqual(code, 0, output)
        seen = dict(line.split('=', 1) for line in open(os.path.join(s.folder('v1'), 'env.out')).read().splitlines() if '=' in line)
        base = s.result('v1')['base']
        self.assertEqual(seen['PANGOLOOP_RUN'], 'v1')
        self.assertEqual(seen['PANGOLOOP_RUN_DIR'], os.path.join(os.path.realpath(s.runs), 'v1'))
        self.assertEqual(seen['PANGOLOOP_BASE'], base)
        self.assertEqual(seen['PANGOLOOP_WORKSPACE'], os.path.join(os.path.realpath(s.runs), 'v1', 'root'))
        self.assertEqual(seen['THE_RUN'], 'v1')
        self.assertEqual(seen['THE_WS'], seen['PANGOLOOP_WORKSPACE'])
        self.assertEqual(seen['THE_PROJECT'], os.path.realpath(s.repo))
        self.assertEqual(seen['PLAIN'], 'x')

    def test_pangoloop_is_a_command_in_a_node_even_where_no_executable_is_installed(self):
        s = Scene(self, helpers.script_node('ver', 'run `command -v pangoloop > "$PANGOLOOP_RUN_DIR/where.out"; '
                                                   'pangoloop version > "$PANGOLOOP_RUN_DIR/ver.out"`'))
        code, output = s.run('p1', env={'PATH': '/usr/bin:/bin', 'PYTHONPATH': ''})
        self.assertEqual(code, 0, output)
        folder = os.path.join(os.path.realpath(s.runs), 'p1')
        with open(os.path.join(folder, 'ver.out')) as handle:
            self.assertEqual(handle.read().strip(), f'pangoloop {pangoloop.__version__}')
        with open(os.path.join(folder, 'where.out')) as handle:
            self.assertEqual(handle.read().strip(), os.path.join(folder, 'bin', 'pangoloop'))

    def test_without_isolation_the_workspace_variable_is_absent_and_the_placeholder_is_the_project(self):
        s = Scene(self, helpers.script_node('show', 'run `env > "$SHOW_OUT"`'))
        env = self.config(s, '[env]\nSHOW_OUT = "{run_dir}/env.out"\nTHE_WS = "{workspace}"\n')
        env['PANGOLOOP_ISOLATED'] = '0'
        code, output = s.run('v2', env=env)
        self.assertEqual(code, 0, output)
        text = open(os.path.join(s.folder('v2'), 'env.out')).read()
        self.assertNotIn('PANGOLOOP_WORKSPACE=', text)
        self.assertIn(f'THE_WS={os.path.realpath(s.repo)}', text)
        self.assertIn('PANGOLOOP_RUN=v2', text)

    def test_a_bad_env_table_stops_the_run_with_a_sentence(self):
        s = Scene(self)
        for text, needle in (('[env]\nX = "{nonesuch}"\n', 'nonesuch'), ('[env]\nPANGOLOOP_X = "1"\n', 'PANGOLOOP_X'),
                             ('[env]\nSG_X = "1"\n', 'SG_X')):
            code, output = s.run('bad', env=self.config(s, text))
            self.assertEqual(code, 2, output)
            self.assertIn(needle, output)
            self.assertFalse(os.path.exists(s.folder('bad')))

    def test_pangoloop_config_shows_the_env_table(self):
        s = Scene(self)
        code, output = s.command('config', env=self.config(s, '[env]\nTHE_RUN = "{run}"\n'))
        self.assertEqual(code, 0, output)
        self.assertIn("env.THE_RUN = '{run}'", output)


class GitUnderContention(unittest.TestCase):
    LOCKED = "fatal: Unable to create '/r/.git/index.lock': File exists."

    def fake(self, outcomes):
        calls = []

        def run(command, **kwargs):
            calls.append(command)
            code, err = outcomes[min(len(calls), len(outcomes)) - 1]
            return subprocess.CompletedProcess(command, code, stdout='', stderr=err)
        return run, calls

    def test_a_lock_held_by_another_git_is_retried_up_to_five_times(self):
        for text in (self.LOCKED, "error: cannot lock ref 'refs/heads/x': is at abc", 'error: could not lock config file /r/.git/config: File exists'):
            run, calls = self.fake([(128, text), (128, text), (0, '')])
            with mock.patch.object(resume.subprocess, 'run', run), mock.patch.object(resume.time, 'sleep') as sleep:
                done = resume.git('/r', 'status')
            self.assertEqual((done.returncode, len(calls)), (0, 3), text)
            self.assertEqual(sleep.call_count, 2)
            self.assertGreater(sleep.call_args_list[1][0][0], sleep.call_args_list[0][0][0], 'the wait grows')
        run, calls = self.fake([(128, self.LOCKED)])
        with mock.patch.object(resume.subprocess, 'run', run), mock.patch.object(resume.time, 'sleep'):
            done = resume.git('/r', 'status')
        self.assertEqual((done.returncode, len(calls)), (128, 5), 'five tries, then the failure is returned')

    def test_any_other_failure_is_returned_at_once(self):
        run, calls = self.fake([(128, 'fatal: not a git repository'), (0, '')])
        with mock.patch.object(resume.subprocess, 'run', run), mock.patch.object(resume.time, 'sleep') as sleep:
            done = resume.git('/r', 'status')
        self.assertEqual((done.returncode, len(calls), sleep.call_count), (128, 1, 0))
        run, calls = self.fake([(1, 'Unable to create a thing, no lock file here'), (0, '')])
        with mock.patch.object(resume.subprocess, 'run', run), mock.patch.object(resume.time, 'sleep'):
            self.assertEqual(resume.git('/r', 'status').returncode, 1)
        self.assertEqual(len(calls), 1)


class Cleanup(unittest.TestCase):
    def test_cleanup_workspace_removes_the_workspace_the_node_folders_and_the_node_branches_and_leaves_the_result_branch(self):
        s = Scene(self)
        code, output = s.run('c1')
        self.assertEqual(code, 0, output)
        workspace = s.result('c1')['workspace']
        code, output = s.command('cleanup', 'c1', '--workspace')
        self.assertEqual(code, 0, output)
        self.assertFalse(os.path.exists(workspace))
        s.assert_no_broken_worktree()
        self.assertEqual(s.git('branch', '--list', 'pangoloop/c1/*').replace('*', '').split(), ['pangoloop/c1/result'])
        for branch in ('pangoloop/c1/n/a', 'pangoloop/c1/n/b'):
            self.assertIn(f'removed the branch {branch}', output)
        self.assertIn('left the result branch pangoloop/c1/result', output)
        self.assertIn('git branch -D pangoloop/c1/result', output)
        self.assertNotIn('no children recorded', output, 'with --workspace the sentence is left out')
        again = s.command('cleanup', 'c1', '--workspace')
        self.assertEqual(again[0], 0, again[1])
        self.assertNotIn('removed the branch', again[1], 'nothing is removed twice')


if __name__ == '__main__':
    unittest.main()
