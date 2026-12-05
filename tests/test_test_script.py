"""`scripts/test.py`, the runner of the suite: it works on a small tree of its own (a copy of the script beside two tiny test files), so
that it never runs this suite inside itself."""
import os
import shutil
import subprocess
import sys
import unittest

import support

SCRIPT = os.path.join(support.ROOT, 'scripts', 'test.py')
PASSING = 'import unittest\n\nclass A(unittest.TestCase):\n    def test_one(self):\n        import time\n        time.sleep(0.05)\n    def test_two(self):\n        import time\n        time.sleep(0.05)\n'
FAILING = ('import os\nimport unittest\n\nclass B(unittest.TestCase):\n    def test_fine(self):\n        pass\n'
           '    def test_breaks(self):\n        self.assertEqual(1, 2)\n    def test_own_variables_are_gone(self):\n'
           '        self.assertEqual([k for k in os.environ if k.startswith(("PANGOLOOP_", "SG_", "RUN_VIEW_"))], [])\n')
BROKEN = 'import not_a_module_at_all\n'


class Runner(unittest.TestCase):
    def setUp(self):
        self.home = support.temp_dir(self)
        os.makedirs(os.path.join(self.home, 'scripts'))
        os.makedirs(os.path.join(self.home, 'tests'))
        shutil.copy(SCRIPT, os.path.join(self.home, 'scripts', 'test.py'))

    def add(self, name: str, text: str) -> None:
        with open(os.path.join(self.home, 'tests', name), 'w') as handle:
            handle.write(text)

    def run_script(self, *args: str) -> subprocess.CompletedProcess:
        env = dict(os.environ, PANGOLOOP_RUNS='/nonexistent', SG_MAX_PARALLEL='9', RUN_VIEW_RUNS='/nonexistent')
        return subprocess.run([sys.executable, os.path.join(self.home, 'scripts', 'test.py'), *args], capture_output=True, text=True,
                              env=env, cwd=self.home, timeout=120)

    def test_all_passing_counts_the_tests_and_exits_0(self):
        self.add('test_a.py', PASSING)
        done = self.run_script('--jobs', '2')
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertRegex(done.stdout.strip().splitlines()[-1], r'^2 tests in 1 files, \d+ s with 2 at a time: OK$')

    def test_a_failing_file_is_one_line_with_the_names_and_its_output_is_kept(self):
        self.add('test_a.py', PASSING)
        self.add('test_b.py', FAILING)
        done = self.run_script('--serial')
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        lines = done.stdout.splitlines()
        failing = [line for line in lines if line.startswith('FAILED ')]
        self.assertEqual(len(failing), 1, done.stdout)
        self.assertIn('test_b.py', failing[0])
        self.assertIn('test_breaks', failing[0])
        self.assertNotIn('test_own_variables_are_gone', done.stdout, 'the engine\'s variables are removed from what the tests inherit')
        self.assertRegex(lines[-1], r'^5 tests in 2 files, \d+ s with 1 at a time: FAILED \(1 files\)$')
        kept = next(line.split(' is in ')[1] for line in lines if ' is in ' in line)
        self.addCleanup(shutil.rmtree, kept, True)
        with open(os.path.join(kept, 'test_b.py.txt')) as handle:
            self.assertIn('AssertionError: 1 != 2', handle.read())

    def test_a_file_that_cannot_be_loaded_fails_the_run(self):
        self.add('test_c.py', BROKEN)
        done = self.run_script()
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn('FAILED test_c.py', done.stdout)

    def test_a_pattern_picks_files_by_a_part_of_the_name_or_a_glob_and_none_is_an_error(self):
        self.add('test_alpha.py', PASSING)
        self.add('test_beta.py', FAILING)
        self.assertEqual(self.run_script('alpha').returncode, 0)
        self.assertEqual(self.run_script('test_al*.py').returncode, 0)
        self.assertEqual(self.run_script('gamma').returncode, 1)

    def test_durations_lists_the_slowest_tests_where_python_has_them(self):
        self.add('test_a.py', PASSING)
        done = self.run_script('--durations', '2')
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        if sys.version_info >= (3, 12):
            self.assertIn('the 2 slowest tests:', done.stdout)
        else:
            self.assertIn('needs Python 3.12 or newer', done.stdout)


if __name__ == '__main__':
    unittest.main()
