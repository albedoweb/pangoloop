"""The baseline check of `pangoloop task baseline` and of `task seal`: the commands of `[tasks]` run on a clean copy of the base must
exit 0 and leave the copy clean (no tracked file changed, no file git does not ignore). The project is the toy one of
tests/test_task_stages.py; every file the tests make is in a temporary folder."""
import json
import os
import unittest

import project_helpers as h
import support
from test_task_stages import HIDDEN_TESTS, Scene


def setUpModule():
    support.quiet_resource_warnings()


def tasks_toml(*checks, compile_command=None):
    text = '\n[tasks]\nchecks = ' + json.dumps(list(checks)) + '\n'
    if compile_command:
        text += f'tests_compile = {json.dumps(compile_command)}\n'
    return text + 'hidden_tests = "tests/hidden"\nhidden_command = "python3 -m unittest discover -s tests/hidden"\n'


class Baseline(unittest.TestCase):
    def setUp(self):
        self.s = Scene(self)

    def baseline(self, *args):
        return self.s.task('baseline', *args)

    def cache_files(self):
        folder = os.path.join(self.s.runs, '.task-baseline')
        return sorted(os.listdir(folder)) if os.path.isdir(folder) else []

    def test_a_good_base_passes_prints_the_seconds_and_keeps_the_result(self):
        done = self.baseline()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn(f'baseline on {self.s.base[:10]}: every command passed and the copy of the base is clean afterwards', done.stdout)
        for command in ('python3 -m compileall -q tests', 'python3 -m unittest discover -s tests/index', 'test -f docs/RULES.md'):
            self.assertIn(command, done.stdout)
        self.assertRegex(done.stdout, r'\d+\.\ds  in all')
        self.assertEqual(len(self.cache_files()), 1)
        self.assertEqual(self.s.git('status', '--porcelain', '--untracked-files=all'), '', 'the project folder is untouched')

    def test_a_second_run_on_the_same_base_and_commands_is_not_run_again_unless_forced(self):
        self.assertEqual(self.baseline().returncode, 0)
        again = self.baseline()
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        self.assertIn('passed earlier', again.stdout)
        self.assertRegex(again.stdout, r'passed earlier \(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ\)', 'the time is UTC with a Z')
        self.assertIn('--force', again.stdout)
        self.assertRegex(again.stdout, r'\d+\.\ds  in all', 'the kept seconds are printed again')
        forced = self.baseline('--force')
        self.assertIn('every command passed', forced.stdout)
        self.assertEqual(len(self.cache_files()), 1)
        with self.s.with_tasks(tasks_toml('test -f docs/RULES.md')):
            other = self.baseline()
            self.assertIn('every command passed', other.stdout, 'other commands: not the kept result')
        self.assertEqual(len(self.cache_files()), 2)

    def test_the_edges_of_each_commands_output_are_printed_also_when_it_passes_and_again_from_the_cache(self):
        script = "for i in 1 2 3 4 5 6 7 8 9; do echo line$i; done; yes x | head -300 | tr -d '\\n'; echo"
        with self.s.with_tasks(tasks_toml(script, 'true', 'echo only; echo two')):
            done = self.baseline()
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
            out = done.stdout
            for shown in ('line1', 'line2', 'line3', 'line8', 'line9'):
                self.assertRegex(out, rf'(?m)^ +\| {shown}$')
            self.assertNotRegex(out, r'(?m)\| line4$')
            self.assertNotRegex(out, r'(?m)\| line7$')
            self.assertIn('| ' + 'x' * 197 + '...', out, 'a line is cut at 200 characters')
            self.assertNotIn('x' * 201, out)
            self.assertRegex(out, r'(?m)^ +\| only$')
            self.assertRegex(out, r'(?m)^ +\| two$', 'a short output is shown whole')
            lines = out.splitlines()
            index = next(i for i, line in enumerate(lines) if ': true' in line)
            self.assertNotIn('|', lines[index + 1], 'a command that printed nothing has no output lines under it')
            again = self.baseline()
            self.assertIn('passed earlier', again.stdout)
            self.assertIn('output (from the earlier pass):', again.stdout)
            self.assertRegex(again.stdout, r'(?m)^ +\| line1$')
            kept = [json.load(open(os.path.join(self.s.runs, '.task-baseline', name))) for name in self.cache_files()]
            self.assertEqual(kept[0]['seconds'][1]['output'], [])

    def test_a_command_that_fails_on_the_base_is_named_with_the_end_of_its_output(self):
        with self.s.with_tasks(tasks_toml('echo the reason why; exit 3')):
            done = self.baseline()
        self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
        self.assertIn('baseline fault: `echo the reason why; exit 3`', done.stderr)
        self.assertIn('exited 3', done.stderr)
        self.assertIn('the reason why', done.stderr)
        self.assertEqual(self.cache_files(), [], 'a failure is not kept')

    def test_a_command_that_changes_a_tracked_file_is_a_fault_naming_the_file_and_the_cure(self):
        with self.s.with_tasks(tasks_toml('echo more >> docs/RULES.md')):
            done = self.baseline()
        self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
        self.assertIn('is not clean', done.stderr)
        self.assertIn('docs/RULES.md', done.stderr)
        self.assertIn('.gitignore', done.stderr)
        self.assertIn('git rm -r --cached', done.stderr)

    def test_a_command_that_leaves_an_untracked_file_is_a_fault(self):
        with self.s.with_tasks(tasks_toml('touch stray.txt')):
            done = self.baseline()
        self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
        self.assertIn('stray.txt', done.stderr)

    def test_a_file_that_git_ignores_is_fine(self):
        with self.s.with_tasks(tasks_toml('mkdir -p tests/__pycache__ && touch tests/__pycache__/x.pyc')):
            done = self.baseline()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    def test_a_tracked_build_file_that_a_check_rewrites_is_found_although_it_is_ignored(self):
        folder = os.path.join(self.s.folder, 'tests', '__pycache__')
        os.makedirs(folder)
        with open(os.path.join(folder, 'a.pyc'), 'w') as handle:
            handle.write('one\n')
        h.git(self.s.folder, 'add', '-f', 'tests/__pycache__/a.pyc')
        h.git(self.s.folder, 'commit', '-q', '-m', 'bytecode in git, as some projects have it')
        with self.s.with_tasks(tasks_toml('echo two >> tests/__pycache__/a.pyc')):
            done = self.baseline()
        self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
        self.assertIn('tests/__pycache__/a.pyc', done.stderr)

    def test_a_base_other_than_head_and_an_unknown_one(self):
        first = self.s.base
        with open(os.path.join(self.s.folder, 'docs', 'RULES.md'), 'a') as handle:
            handle.write('A second rule.\n')
        h.git(self.s.folder, 'commit', '-q', '-am', 'a rule')
        done = self.baseline('--base', first)
        self.assertIn(f'baseline on {first[:10]}', done.stdout)
        bad = self.baseline('--base', 'no-such-commit')
        self.assertEqual(bad.returncode, 2)

    def test_no_commands_means_nothing_to_run(self):
        with self.s.with_tasks('\n[tasks]\nhidden_tests = "tests/hidden"\nhidden_command = "true"\n'):
            done = self.baseline()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn('nothing to run', done.stdout)


class SealRunsIt(unittest.TestCase):
    def setUp(self):
        self.s = Scene(self)
        self.material = os.path.join(self.s.home, 'material')
        os.makedirs(self.material)
        with open(os.path.join(self.material, 'test_hidden.py'), 'w') as handle:
            handle.write(HIDDEN_TESTS)

    def test_seal_runs_the_baseline_first_and_two_tasks_on_one_base_run_it_once(self):
        first = self.s.task('seal', self.s.task_file, '--from', self.material)
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        self.assertIn('every command passed', first.stdout)
        second_task = self.s.write_task('second.md', self.s.task_file and open(self.s.task_file).read().replace('tokenizer-fix', 'second-task'))
        second = self.s.task('seal', second_task, '--from', self.material)
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        self.assertIn('passed earlier', second.stdout)
        self.assertNotIn('every command passed', second.stdout)

    def test_a_bad_baseline_stops_the_seal_and_names_the_way_round(self):
        with self.s.with_tasks(tasks_toml('touch stray.txt')):
            done = self.s.task('seal', self.s.task_file, '--from', self.material)
            self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
            self.assertIn('stray.txt', done.stderr)
            self.assertIn('--no-baseline', done.stderr)
            self.assertIn('nothing was sealed', done.stderr)
            self.assertEqual(self.s.key_state('tokenizer-fix-r1'), 'gone')
            skipped = self.s.task('seal', self.s.task_file, '--from', self.material, '--no-baseline')
            self.assertEqual(skipped.returncode, 0, skipped.stdout + skipped.stderr)
            self.assertNotIn('baseline', skipped.stdout)
        self.assertEqual(self.s.key_state('tokenizer-fix-r1'), 'closed')


if __name__ == '__main__':
    unittest.main()
