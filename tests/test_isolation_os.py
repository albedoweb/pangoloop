"""The operating system's part of the isolation setting (December 5, 2026): `sealed run` under `sandbox-exec`, its output scan, and a session
confined by the policy of pangoloop/isolation.py around a plain stand-in process. The sandbox cases run only on macOS with `sandbox-exec`
(they are skipped elsewhere: the report says whether they ran); the output scan runs everywhere. Nothing here starts a model."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

import support
from pangoloop import isolation, sealed
from test_sealed import git, read, write

DARWIN = sys.platform == 'darwin' and os.access('/usr/bin/sandbox-exec', os.X_OK)
LONG = 'the secret assertion line number one of the hidden test'


class SealedRun(unittest.TestCase):
    def setUp(self):
        self.home = support.temp_dir(self)
        self.repo = os.path.join(self.home, 'work')
        self.store = os.path.join(self.home, 'store')
        self.runs = os.path.join(self.home, 'runs')
        os.makedirs(self.repo)
        git(self.repo, 'init', '-q', '-b', 'main')
        write(os.path.join(self.repo, 'app.py'), 'VALUE = 1\n')
        git(self.repo, 'add', '-A')
        git(self.repo, 'commit', '-q', '-m', 'base')
        self.env = support.clean_environment(PANGOLOOP_SEALED=self.store, PANGOLOOP_RUNS=self.runs)
        self.env.pop('PANGOLOOP_CONFIG', None)
        self.addCleanup(self.restore_modes)
        self.outside = os.path.join(support.ROOT, '.sealed-sandbox-probe')
        self.addCleanup(lambda: os.path.exists(self.outside) and os.remove(self.outside))
        source = os.path.join(self.home, 'src')
        write(os.path.join(source, 'tests', 'hidden_test.txt'), f'{LONG}\ntiny\n')
        done = self.cli('sealed', 'put', 'k', source)
        self.assertEqual(done.returncode, 0, done.stderr)

    def restore_modes(self):
        if os.path.isdir(self.store):
            for name in os.listdir(self.store):
                path = os.path.join(self.store, name)
                if os.path.isdir(path):
                    os.chmod(path, 0o700)

    def cli(self, *args, env=None):
        return subprocess.run([sys.executable, '-m', 'pangoloop', *args], capture_output=True, text=True, cwd=self.repo,
                              env=env or self.env, timeout=120)

    def toml(self, text):
        write(os.path.join(self.repo, 'pangoloop.toml'), text)

    def run_in_copy(self, script, **env):
        return self.cli('sealed', 'run', 'k', '--', script, env=dict(self.env, **env))

    @unittest.skipUnless(DARWIN, 'needs sandbox-exec (macOS)')
    def test_the_command_cannot_read_the_store_but_reads_its_own_keys_files_and_writes_in_its_copy(self):
        write(os.path.join(self.store, 'note.txt'), 'another key or a note in the store\n')
        done = self.run_in_copy(f'cat tests/hidden_test.txt; cat {self.store}/note.txt; echo inside > inside.txt && cat inside.txt')
        self.assertIn('tiny', done.stdout, 'the key\'s own copy is readable')
        self.assertIn('Operation not permitted', done.stdout)
        self.assertNotIn('another key or a note', done.stdout)
        self.assertIn('inside', done.stdout.splitlines()[-1] if 'sandbox' not in done.stdout.splitlines()[-1] else done.stdout)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    @unittest.skipUnless(DARWIN, 'needs sandbox-exec (macOS)')
    def test_a_write_outside_the_copy_is_refused_and_the_tail_names_the_sandbox(self):
        done = self.run_in_copy(f'echo x > {self.outside}')
        self.assertNotEqual(done.returncode, 0, done.stdout)
        self.assertFalse(os.path.exists(self.outside), 'nothing was written outside')
        self.assertIn('Operation not permitted', done.stdout)
        self.assertIn('the command ran inside a sandbox', done.stdout)
        self.assertIn('[isolation] sealed_run = false', done.stdout)
        print('\nTAIL NAMING THE SANDBOX:', done.stdout.strip().splitlines()[-1])

    @unittest.skipUnless(DARWIN, 'needs sandbox-exec (macOS)')
    def test_a_normal_hidden_command_passes_and_a_passing_exit_says_nothing_of_the_sandbox(self):
        done = self.run_in_copy('git status --short; python3 -c "print(1 + 1)"; test -f app.py')
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertNotIn('sandbox', done.stdout)

    @unittest.skipUnless(DARWIN, 'needs sandbox-exec (macOS)')
    def test_sealed_run_false_and_mode_off_switch_it_off(self):
        write(os.path.join(self.store, 'note.txt'), 'plain note\n')
        for text in ('[isolation]\nsealed_run = false\n', '[isolation]\nmode = "off"\n'):
            self.toml(text)
            done = self.run_in_copy(f'cat {self.store}/note.txt; echo x > {self.outside}; exit 4')
            self.assertEqual(done.returncode, 4, done.stdout)
            self.assertIn('plain note', done.stdout, text)
            self.assertTrue(os.path.exists(self.outside), text)
            self.assertNotIn('sandbox', done.stdout, text)
            os.remove(self.outside)

    def test_lines_that_equal_a_sealed_line_are_removed_from_the_output_and_counted_in_the_run_folder(self):
        run_dir = os.path.join(self.home, 'a-run')
        os.makedirs(run_dir)
        done = self.run_in_copy(f'cat tests/hidden_test.txt; echo "  {LONG}   "; echo mine', PANGOLOOP_RUN_DIR=run_dir)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertNotIn(LONG, done.stdout)
        self.assertEqual(done.stdout.count('[a line of the sealed files was removed]'), 2, done.stdout)
        self.assertIn('tiny', done.stdout, 'a short line is not matched')
        self.assertIn('mine', done.stdout)
        self.assertEqual(sealed.removed_in(run_dir), 2)
        with open(os.path.join(run_dir, sealed.REMOVED_FILE)) as handle:
            self.assertEqual(json.loads(handle.readline())['removed'], 2)

    def test_nothing_is_written_when_no_line_was_removed(self):
        run_dir = os.path.join(self.home, 'a-run')
        os.makedirs(run_dir)
        done = self.run_in_copy('echo nothing of the sealed files here at all', PANGOLOOP_RUN_DIR=run_dir)
        self.assertEqual(done.returncode, 0)
        self.assertEqual(os.listdir(run_dir), [])
        self.assertEqual(sealed.removed_in(run_dir), 0)

    def test_scrub_lines_matches_normalised_lines_of_twenty_characters_or_more(self):
        files = os.path.join(self.home, 'files')
        write(os.path.join(files, 'a.txt'), 'x = 1\n    assert  value   == expected_value\n')
        out, count = sealed.scrub_lines(['x = 1', 'assert value == expected_value', ' assert value == expected_value '], files)
        self.assertEqual((out, count), (['x = 1', sealed.REMOVED_LINE, sealed.REMOVED_LINE], 2))


class SealedSeen(unittest.TestCase):
    def test_the_count_is_a_finding_of_its_own_kind_and_alone_does_not_set_hidden_seen(self):
        home = support.temp_dir(self)
        runs = os.path.join(home, 'runs')
        run = os.path.join(runs, 'a-run')
        os.makedirs(os.path.join(run, 'workers', '01-work'))
        write(os.path.join(run, 'workers', '01-work', 'events.jsonl'), '')
        write(os.path.join(run, sealed.REMOVED_FILE), json.dumps({'key': 'k', 'removed': 3}) + '\n')
        env = support.clean_environment(PANGOLOOP_SEALED=os.path.join(home, 'store'), PANGOLOOP_RUNS=runs)
        env.pop('PANGOLOOP_CONFIG', None)
        done = subprocess.run([sys.executable, '-m', 'pangoloop', 'sealed', 'seen', 'a-run', '--json'], capture_output=True, text=True, cwd=home, env=env)
        found = json.loads(done.stdout)
        self.assertEqual((found['sealed_lines_removed'], found['label'], found['findings']), (3, 'no', False), done.stdout)
        text = subprocess.run([sys.executable, '-m', 'pangoloop', 'sealed', 'seen', 'a-run'], capture_output=True, text=True, cwd=home, env=env).stdout
        self.assertIn('3 line(s) of the sealed files were removed', text)
        self.assertIn('hidden_seen=no', text)


@unittest.skipUnless(DARWIN, 'needs sandbox-exec (macOS)')
class ConfinedSession(unittest.TestCase):
    """A plain stand-in process (a shell) under the profile `isolation.wrap` writes for a confined policy. The tree is a git work tree under a
    folder of the checkout, not under the temp folders (they are always writable)."""

    def setUp(self):
        self.base = tempfile.mkdtemp(prefix='.isolation-os-', dir=support.ROOT)
        self.addCleanup(shutil.rmtree, self.base, True)
        self.store = os.path.join(self.base, 'store')
        self.main = os.path.join(self.base, 'main')
        self.tree = os.path.join(self.base, 'tree')
        self.elsewhere = os.path.join(self.base, 'elsewhere')
        for folder in (self.store, self.main, self.elsewhere):
            os.makedirs(folder)
        write(os.path.join(self.store, 'secret.txt'), 'the sealed text\n')
        git(self.main, 'init', '-q', '-b', 'main')
        write(os.path.join(self.main, 'a.txt'), '1\n')
        git(self.main, 'add', '-A')
        git(self.main, 'commit', '-q', '-m', 'base')
        git(self.main, 'branch', 'other')
        git(self.main, 'worktree', 'add', '-q', '-b', 'pangoloop/start', self.tree)   # a run's tree: a linked work tree, its git folders are elsewhere
        self.profiles = os.path.join(self.base, 'profiles')

    def run_under(self, script, writes='confined', branch=None):
        if branch:
            git(self.tree, 'checkout', '-q', '-B', branch)
        settings = dict(isolation.DEFAULTS, writes=writes)
        policy = isolation.for_session(settings, self.store, self.tree, profile_dir=self.profiles, name='probe')
        env = dict(os.environ, GIT_AUTHOR_NAME='t', GIT_AUTHOR_EMAIL='t@t', GIT_COMMITTER_NAME='t', GIT_COMMITTER_EMAIL='t@t')
        command, env = isolation.wrap(['/bin/sh', '-c', script], env, policy)
        return subprocess.run(command, capture_output=True, text=True, cwd=self.tree, env=env, timeout=60)

    def test_reading_the_store_is_refused_and_writing_in_the_tree_is_not(self):
        done = self.run_under(f'cat {self.store}/secret.txt; echo mine > mine.txt && cat mine.txt')
        self.assertIn('Operation not permitted', done.stderr)
        self.assertNotIn('the sealed text', done.stdout + done.stderr)
        self.assertEqual(done.stdout.strip(), 'mine')

    def test_confined_writes_refuse_a_file_outside_the_tree_and_open_writes_allow_it(self):
        target = os.path.join(self.elsewhere, 'out.txt')
        done = self.run_under(f'echo x > {target}')
        self.assertNotEqual(done.returncode, 0)
        self.assertFalse(os.path.exists(target))
        done = self.run_under(f'echo x > {target}', writes='open')
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertTrue(os.path.exists(target))

    def test_a_commit_on_a_branch_of_its_own_and_on_another_name_works_under_the_confined_profile(self):
        for branch in ('pangoloop/probe-1', 'topic'):
            done = self.run_under('echo more >> a.txt && git commit -q -am work && git rev-list --count HEAD', branch=branch)
            self.assertEqual(done.returncode, 0, (branch, done.stderr))
            self.assertGreaterEqual(int(done.stdout.strip()), 2, branch)
            self.assertNotIn('packed-refs', done.stderr, branch)
            self.assertNotIn('Operation not permitted', done.stderr, branch)

    def test_the_refs_of_other_branches_and_packed_refs_cannot_be_tampered_with(self):
        common = os.path.join(self.main, '.git')
        done = self.run_under(f'echo deadbeef >> {common}/packed-refs', branch='pangoloop/probe-2')
        self.assertNotEqual(done.returncode, 0)
        self.assertIn('Operation not permitted', done.stderr)
        self.assertFalse(os.path.exists(os.path.join(common, 'packed-refs')) and 'deadbeef' in read(os.path.join(common, 'packed-refs')))
        other = os.path.join(common, 'refs', 'heads', 'other')
        before = read(other) if os.path.exists(other) else None
        done = self.run_under(f'echo 0000000000000000000000000000000000000000 > {other}', branch='pangoloop/probe-3')
        self.assertNotEqual(done.returncode, 0, 'the ref of another branch is closed')
        self.assertEqual(read(other) if os.path.exists(other) else None, before)

    def test_a_nested_sandbox_is_not_possible_which_is_why_the_wrap_is_the_only_layer(self):
        done = self.run_under(f'/usr/bin/sandbox-exec -p "(version 1)(allow default)" /usr/bin/true')
        self.assertNotEqual(done.returncode, 0)
        self.assertIn('sandbox_apply', done.stderr)

    def test_the_runner_wrap_puts_sandbox_exec_first_in_the_command_and_mode_off_changes_nothing(self):
        policy = isolation.for_session(dict(isolation.DEFAULTS), self.store, self.tree, profile_dir=self.profiles)
        command, _ = isolation.wrap(['claude', '-p', 'x'], {}, policy)
        self.assertEqual((command[0], command[1], command[3:]), (isolation.SANDBOX_EXEC, '-f', ['claude', '-p', 'x']))
        from pangoloop.runners.claude_code import ClaudeCodeRunner
        runner = ClaudeCodeRunner.__new__(ClaudeCodeRunner)
        off = isolation.for_session(dict(isolation.DEFAULTS, mode='off'), self.store, self.tree)
        self.assertEqual(isolation.apply(runner, ['claude'], {'A': '1'}, self.tree, off), (['claude'], {'A': '1'}))
        self.assertEqual(isolation.apply(runner, ['claude'], {'A': '1'}, self.tree, None), (['claude'], {'A': '1'}))
        wrapped, _ = isolation.apply(runner, ['claude'], {}, self.tree, policy)
        self.assertEqual(wrapped[0], isolation.SANDBOX_EXEC)


class WithoutSandbox(unittest.TestCase):
    def test_where_there_is_no_sandbox_exec_nothing_changes(self):
        from unittest import mock
        policy = isolation.for_session(dict(isolation.DEFAULTS), None, None)
        with mock.patch.object(isolation, 'sandbox_available', return_value=False):
            self.assertEqual(isolation.wrap(['claude'], {'A': '1'}, policy), (['claude'], {'A': '1'}))


if __name__ == '__main__':
    unittest.main()
