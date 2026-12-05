"""Runs that work at once in one repository (December 4, 2026). Git names a worktree entry after the last part of the path (`b`, `b1`,
...) and has no lock for entries: a command that lists the worktrees (`worktree add` and `remove`, `branch`) can meet an entry
that another process is making or removing at that moment and fails with `failed to read .git/worktrees/b/commondir`. The engine
holds one cross-process lock (`resume.entry_lock`, a flock in the repository's common git folder) for each such command and tries
again at the half-made entry.

The stress test starts several processes that add and remove worktrees named alike, through the engine's own functions, in one
repository. With the lock and the tries switched off (the test-only switches) it must fail, or it proves nothing; with them on it
must show no error and leave no entry."""
import collections
import json
import os
import subprocess
import sys
import threading
import time
import unittest

import helpers
import support
from pangoloop import resume

DRIVER = os.path.join(support.ROOT, 'tests', 'entry_stress_driver.py')
PROCESSES = 10
ROUNDS = 40


def batch(repo, locked, tag, processes=PROCESSES, rounds=ROUNDS):
    """Starts the processes together; returns the sum of their error counts."""
    started = [subprocess.Popen([sys.executable, DRIVER, repo, f'{tag}{index}', str(rounds), '1' if locked else '0'],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for index in range(processes)]
    total = collections.Counter()
    for process in started:
        out, err = process.communicate(timeout=600)
        assert process.returncode == 0, err
        total.update(json.loads(out.strip().splitlines()[-1]))
    return total


def registered(repo):
    return [line[len('worktree '):] for line in helpers.vcs(repo, 'worktree', 'list', '--porcelain').splitlines()
            if line.startswith('worktree ')]


class Stress(unittest.TestCase):
    def setUp(self):
        self.home = support.temp_dir(self)
        self.repo = helpers.make_repo(self.home)

    def test_with_the_lock_many_processes_add_and_remove_worktrees_named_alike_without_one_error(self):
        total = batch(self.repo, True, 'on')
        self.assertEqual(dict(total), {})
        self.assertEqual(registered(self.repo), [os.path.realpath(self.repo)], 'an entry was left')
        self.assertEqual(os.listdir(os.path.join(self.repo, '.git', 'worktrees')) if os.path.isdir(
            os.path.join(self.repo, '.git', 'worktrees')) else [], [])

    def test_without_the_lock_and_the_tries_the_same_processes_meet_a_half_made_entry(self):
        """The test that shows the stress test sharp: switched off, it fails within a few batches (the count is printed)."""
        seen = collections.Counter()
        for number in range(1, 9):
            seen.update(batch(self.repo, False, f'off{number}-'))
            if any('commondir' in text or 'gitdir' in text or 'Invalid path' in text or 'not a working tree' in text for text in seen):
                break
        print(f'\nwithout the lock: {sum(seen.values())} errors in {number} batch(es) of {PROCESSES} processes x {ROUNDS} rounds: '
              + '; '.join(f'{count} x {text}' for text, count in seen.most_common(3)), file=sys.stderr)
        self.assertTrue(seen, f'no error in {number} batches: the stress test would prove nothing')

    def test_the_names_that_git_gives_to_a_half_made_entry_are_tried_again_not_failed(self):
        for message in ("fatal: failed to read /r/.git/worktrees/b3/commondir: Undefined error: 0",
                        "fatal: failed to read .git/worktrees/b/gitdir: No such file or directory",
                        "fatal: Invalid path '/r/.git/worktrees/b2': No such file or directory"):
            self.assertTrue(resume.lock_contention(message), message)
        self.assertFalse(resume.lock_contention("fatal: failed to read /r/.git/config: nope"))

    def test_the_lock_is_a_file_in_the_common_folder_and_a_wait_that_ends_names_it(self):
        worktree = os.path.join(self.home, 'other')
        helpers.vcs(self.repo, 'worktree', 'add', '-q', '-b', 'other', worktree, 'HEAD')
        held = threading.Event()
        release = threading.Event()

        def hold():
            with resume.entry_lock(self.repo):
                held.set()
                release.wait(30)

        thread = threading.Thread(target=hold)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(release.set)
        self.assertTrue(held.wait(10))
        # the same file is met from the linked worktree: runs with other folders share the lock
        with self.assertRaises(resume.EntryLockTimeout) as caught:
            with resume.entry_lock(worktree, seconds=0.3):
                pass
        self.assertIn(os.path.join(os.path.realpath(self.repo), '.git', resume.ENTRY_LOCK_FILE), str(caught.exception))
        # git through the engine's helper reports it as a failed command, not an exception
        saved = resume.ENTRY_LOCK_SECONDS
        resume.ENTRY_LOCK_SECONDS = 0.3
        self.addCleanup(setattr, resume, 'ENTRY_LOCK_SECONDS', saved)
        done = resume.git(self.repo, 'worktree', 'prune')
        self.assertNotEqual(done.returncode, 0)
        self.assertIn(resume.ENTRY_LOCK_FILE, done.stderr)
        # a command that does not touch the entries is not held up
        self.assertEqual(resume.git(self.repo, 'rev-parse', 'HEAD').returncode, 0)

    def test_only_commands_that_touch_the_entries_take_the_lock(self):
        access = resume.entry_access
        self.assertEqual(access(['git', '-c', 'a=b', 'worktree', 'add', '-q', 'x']), 'exclusive')
        self.assertEqual(access(['git', 'worktree', 'remove', '--force', 'x']), 'exclusive')
        self.assertEqual(access(['git', 'branch', '-D', 'x']), 'exclusive')
        self.assertEqual(access(['git', 'branch', '-m', 'a', 'b']), 'exclusive')
        self.assertEqual(access(['git', 'branch', '--list', 'x']), 'shared')
        self.assertEqual(access(['git', 'worktree', 'list']), 'shared')
        for quiet in (['git', 'rev-parse', 'HEAD'], ['git', 'add', '-A'], ['git', 'commit', '-m', 'x'], ['git', 'merge', 'x']):
            self.assertIsNone(access(quiet), quiet)

    def test_a_removal_that_git_refuses_is_returned_with_its_reason_not_ignored(self):
        path = os.path.join(self.home, 'copy')
        helpers.vcs(self.repo, 'worktree', 'add', '-q', '-b', 'node', path, 'HEAD')
        helpers.vcs(self.repo, 'worktree', 'lock', path)   # git refuses to remove a locked worktree, whatever the force
        error = resume.remove_worktree(self.repo, path, tries=2)
        self.assertIn('locked', error)
        self.assertIn(os.path.realpath(path), registered(self.repo))
        helpers.vcs(self.repo, 'worktree', 'unlock', path)
        self.assertIsNone(resume.remove_worktree(self.repo, path))
        self.assertNotIn(os.path.realpath(path), registered(self.repo))
        self.assertIsNone(resume.remove_worktree(self.repo, path), 'a worktree that is gone is gone')


if __name__ == '__main__':
    unittest.main()
