"""`tests_compile` in a compiled language: tests written before the work name interfaces that do not exist yet, so the compile command
cannot pass on the base. The task's header field `tests_compile:` (a command, or `none`) replaces the project's for one task; and
`[tasks] tests_compile_on_base = "may-fail"` lets the command run on the base with the tests in place without stopping the stage: its
exit code and last 40 lines are recorded (label `tests_compile_base`) and given to the node that reviews the tests. The compile
command of these tests passes on a clean base and, once a new test file is in place, prints 50 numbered lines and exits 1, as the compiler of a project would on the tests of a new interface."""
import os
import unittest

import support
from test_task_stages import HIDDEN_TESTS, TOML, Hold, Scene, code_task


def setUpModule():
    support.quiet_resource_warnings()


COMPILE = 'import os, sys\nif not (os.path.exists("tests/hidden/test_hidden.py") or os.path.exists("tests/index/test_visible.py")):\n    sys.exit(0)\nfor number in range(1, 51):\n    print(f"error line {number}: cannot find new_api")\nsys.exit(1)\n'
GOOD = 'print("compiled")\n'
FAILING = TOML.replace('tests_compile = "python3 -m compileall -q tests"', 'tests_compile = "python3 \\"$COMPILE_PY\\""')
MAY_FAIL = FAILING.replace('hidden_tests = ', 'tests_compile_on_base = "may-fail"\nhidden_tests = ')
INSTRUCTION = 'On the base these tests do not compile, which is expected when they name what the task adds; pass them only if every error is about something the task statement says will be added, and name any error that is not.'


class Scene3(Scene):
    def __init__(self, test, toml):
        super().__init__(test, toml=toml)
        self.compile_py = os.path.join(self.home, 'compile.py')
        with open(self.compile_py, 'w') as handle:
            handle.write(COMPILE)
        self.good_py = os.path.join(self.home, 'good.py')
        with open(self.good_py, 'w') as handle:
            handle.write(GOOD)
        self.env = dict(self.env, COMPILE_PY=self.compile_py, GOOD_PY=self.good_py)
        self.material = os.path.join(self.home, 'material')
        os.makedirs(self.material)
        with open(os.path.join(self.material, 'test_hidden.py'), 'w') as handle:
            handle.write(HIDDEN_TESTS)

    def prompt_of(self, node):
        return next(call['prompt'] for call in self.calls() if call['node'] == node)

    def labels_of(self, name):
        return self.record(name) or {}


class MayFail(unittest.TestCase):
    """The first two tests read one scene: sealed once, then run once (nothing a test does changes what the other reads)."""

    @classmethod
    def setUpClass(cls):
        try:
            cls.scene = Scene3(Hold(cls.addClassCleanup), MAY_FAIL)
            cls.sealed = cls.scene.seal()
            cls.ran = None
            if cls.sealed.returncode == 0:
                cls.scene.script(cls.scene.work_script())
                cls.ran = cls.scene.task('run', cls.scene.task_file)
            cls.fault = None
        except BaseException as error:   # every test then fails with this, not with an attribute error
            cls.fault = f'{type(error).__name__}: {error}'

    def shared(self):
        if self.fault:
            self.fail(f'the shared seal and run failed: {self.fault}')
        return self.scene

    def test_a_seal_run_goes_on_records_the_result_and_the_reviewer_of_the_tests_gets_the_last_forty_lines(self):
        s, done = self.shared(), self.sealed
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn('tests_compile_base=fail', done.stdout)
        self.assertEqual(s.labels_of('seal-tokenizer-fix-r1').get('tests_compile_base'), 'fail')
        self.assertEqual(s.manifest('tokenizer-fix-r1')['notes']['tests_compile_base'], 'fail')
        prompt = s.prompt_of('read-tests')
        self.assertIn('From the engine, not from the plan:', prompt)
        self.assertIn('it exited 1. The last 40 lines of its output:', prompt)
        self.assertIn('error line 50: cannot find new_api', prompt)
        self.assertIn('error line 11: cannot find new_api', prompt)
        self.assertNotIn('error line 10: cannot find new_api', prompt, 'only the last 40 lines')
        self.assertIn(INSTRUCTION, prompt)
        self.assertNotIn('From the engine', s.prompt_of('hidden-tests'), 'the writer of the tests is told nothing of it')

    def test_a_task_run_keeps_the_compile_result_and_the_review_gets_it(self):
        s, done = self.shared(), self.ran
        self.assertEqual(self.sealed.returncode, 0)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn('tests_compile_base=fail', done.stdout)
        self.assertEqual(s.labels_of('task-tokenizer-fix-r1').get('tests_compile_base'), 'fail')
        prompt = s.prompt_of('review')
        self.assertIn('it exited 1. The last 40 lines of its output:', prompt)
        self.assertIn(INSTRUCTION, prompt)
        self.assertIn('tests-on-base', prompt)
        visible = s.prompt_of('visible-tests')
        self.assertNotIn('From the engine', visible)
        self.assertIn('may fail', visible, 'the writer is told the compile command may fail on the base, only for what the task adds')

    def test_seal_from_files_records_it_in_the_notes_and_says_so(self):
        s = Scene3(self, MAY_FAIL)
        done = s.task('seal', s.task_file, '--from', s.material, '--no-baseline')
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn('the compile command exited 1 there', done.stdout)
        self.assertIn('error line 50', done.stdout)
        self.assertNotIn('error line 10:', done.stdout)
        self.assertEqual(s.manifest('tokenizer-fix-r1')['notes']['tests_compile_base'], 'fail')
        self.assertEqual(s.manifest('tokenizer-fix-r1')['notes']['tests_compile_exit'], 1)

    def test_a_passing_compile_command_is_recorded_as_pass_and_the_reviewer_hears_it_exited_0(self):
        good = MAY_FAIL.replace('python3 \\"$COMPILE_PY\\"', 'python3 \\"$GOOD_PY\\"')
        s = Scene3(self, good)
        done = s.seal()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(s.labels_of('seal-tokenizer-fix-r1').get('tests_compile_base'), 'pass')
        prompt = s.prompt_of('read-tests')
        self.assertIn('on the base with these tests in place; it exited 0.', prompt)
        self.assertNotIn(INSTRUCTION, prompt)


class MustPass(unittest.TestCase):
    def test_the_default_stops_the_seal_and_gives_the_reviewer_nothing(self):
        s = Scene3(self, FAILING)
        done = s.seal()
        self.assertNotEqual(done.returncode, 0, done.stdout)
        self.assertIn('nothing was sealed', done.stdout + done.stderr)
        calls = s.calls() if os.path.exists(s.env['STUB_LOG']) else []
        self.assertFalse(any(call['node'] == 'read-tests' for call in calls), 'the review was never reached')

    def test_seal_from_files_refuses_as_it_always_did(self):
        s = Scene3(self, FAILING)
        done = s.task('seal', s.task_file, '--from', s.material, '--no-baseline')
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn('the hidden tests do not compile', done.stdout + done.stderr)

    def test_a_wrong_value_is_refused_naming_the_two_words(self):
        s = Scene3(self, FAILING.replace('hidden_tests = ', 'tests_compile_on_base = "sometimes"\nhidden_tests = '))
        done = s.task('check', s.task_file)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn('"must-pass"', done.stdout + done.stderr)
        self.assertIn('"may-fail"', done.stdout + done.stderr)


class HeaderOverride(unittest.TestCase):
    def task_with(self, s, line):
        return s.write_task('over.md', code_task().replace('exclusive: []\n', f'exclusive: []\n{line}\n'))

    def test_the_header_command_replaces_the_projects_for_that_task(self):
        s = Scene3(self, FAILING)
        path = self.task_with(s, 'tests_compile: "python3 \\"$GOOD_PY\\""')
        done = s.task('plan', path, '--stage', 'seal')
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn('python3 "$GOOD_PY"', done.stdout)
        self.assertNotIn('$COMPILE_PY', done.stdout)
        sealed = s.task('seal', path, '--from', s.material, '--no-baseline')
        self.assertEqual(sealed.returncode, 0, 'the task command passes on the base, so must-pass is met: ' + sealed.stdout + sealed.stderr)

    def test_none_means_no_compile_command_for_that_task(self):
        s = Scene3(self, FAILING)
        path = self.task_with(s, 'tests_compile: none')
        done = s.task('plan', path)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertNotIn('$COMPILE_PY', done.stdout)
        self.assertIn('tests_compile is not set', done.stdout)
        sealed = s.task('seal', path, '--from', s.material, '--no-baseline')
        self.assertEqual(sealed.returncode, 0, sealed.stdout + sealed.stderr)

    def test_the_header_override_works_with_may_fail_too(self):
        s = Scene3(self, MAY_FAIL)
        path = self.task_with(s, 'tests_compile: "python3 \\"$COMPILE_PY\\""')
        sealed = s.task('seal', path, '--from', s.material, '--no-baseline')
        self.assertEqual(sealed.returncode, 0, sealed.stdout + sealed.stderr)
        self.assertEqual(s.manifest('tokenizer-fix-r1')['notes']['tests_compile_base'], 'fail')

    def test_a_header_command_with_a_backtick_is_refused_with_the_line(self):
        s = Scene3(self, FAILING)
        path = self.task_with(s, 'tests_compile: "echo `x`"')
        done = s.task('check', path)
        self.assertEqual(done.returncode, 2)
        self.assertIn('`tests_compile`', done.stdout + done.stderr)
        self.assertIn('line ', done.stdout + done.stderr)


if __name__ == '__main__':
    unittest.main()
