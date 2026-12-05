"""The reason a hidden test fails on the base (December 5, 2026). A hidden test that fails on the base because it cannot read its own input fails
on the right answer too and tells nothing apart; the writer states, in BASE-FAILURES.md beside the tests, a text the failure output must hold, and
the seal's proof (`check_on_base` for a seal from a folder, the acceptance command `pangoloop task base-reason` of the seal template for a seal
run) refuses a failure that does not hold it. It cannot show that a test passes on a right answer."""
import os
import subprocess
import sys
import unittest

import support
import test_task_stages as ts
from pangoloop import doctor, taskstages

STATED = "criterion 1: Lists differ: ['a,', 'b'] != ['a', 'b']\ncriterion 2: Lists differ: ['\"a', 'b'] != ['a', 'b']\n"
PARSING = ("import json\nimport unittest\n\n\nclass Hidden(unittest.TestCase):\n    def test_criterion_1(self):\n"
           "        self.assertEqual(json.loads('{\"value\": '), 1)\n")
REQUIRED_TOML = ts.TOML + 'base_failure_reason = "required"\n'


class Units(unittest.TestCase):
    def test_the_lines_of_the_file_and_the_refusals(self):
        pairs, faults = taskstages.stated_reasons("# a note\n\n- criterion 1: Lists differ: ['a,'] != ['a']\nfile.py :: test_x: expected value 4\n")
        self.assertEqual(faults, [])
        self.assertEqual([name for name, _ in pairs], ['criterion 1', 'file.py :: test_x'])
        for text, word in (('criterion 1:\n', 'is empty'), ('criterion 1: short\n', 'shorter than 8'), ('criterion 1: tests/a.py:12\n', 'only a path or a line number'),
                           ('criterion 1: a.rs:12:3\n', 'only a path or a line number'), ('\n# nothing\n', 'holds no line')):
            found = taskstages.stated_reasons(text)[1]
            print('REFUSED:', found[0])
            self.assertEqual(len(found), 1, text)
            self.assertIn(word, found[0])

    def test_the_text_is_looked_for_with_the_case_kept_and_white_space_made_single(self):
        self.assertEqual(taskstages.reason_faults('1: expected  value 4', 'AssertionError: expected value 4 got 3', 'ask'), (True, []))
        checked, faults = taskstages.reason_faults('1: Expected value 4', 'AssertionError: expected value 4', 'ask')
        self.assertFalse(checked)
        self.assertIn('`Expected value 4` (1) is not in the failure output', faults[0])

    def test_no_file_is_not_checked_under_ask_and_a_fault_under_required(self):
        self.assertEqual(taskstages.reason_faults(None, 'x', 'ask'), (False, []))
        checked, faults = taskstages.reason_faults(None, 'x', 'required')
        print('REQUIRED:', faults[0])
        self.assertFalse(checked)
        self.assertIn('BASE-FAILURES.md', faults[0])
        self.assertIn('code-seal.md', faults[0])
        self.assertEqual(taskstages.NOT_CHECKED, "the hidden tests' failure on the base was not checked for its reason (no BASE-FAILURES.md file)")


class FromAFolder(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        support.quiet_resource_warnings()
        cls.s = ts.Scene(ts.Hold(cls.addClassCleanup))
        cls.n = 0

    def seal(self, files, replace=False, scene=None):
        s = scene or self.s
        FromAFolder.n += 1
        folder = os.path.join(s.home, f'material-{FromAFolder.n}')
        os.makedirs(folder)
        for name, text in files.items():
            with open(os.path.join(folder, name), 'w') as handle:
                handle.write(text)
        file = s.write_task(f'card-{FromAFolder.n}.md', ts.code_task(id=f'reason-{FromAFolder.n}'))
        return s.task('seal', file, '--from', folder), f'reason-{FromAFolder.n}-r1'

    def test_a_right_reason_seals_and_says_so_and_the_file_is_sealed_with_the_tests(self):
        done, key = self.seal({'test_hidden.py': ts.HIDDEN_TESTS, 'BASE-FAILURES.md': STATED})
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn('the hidden command fails on the base for the reasons stated in BASE-FAILURES.md', done.stdout)
        self.assertTrue(self.s.manifest(key)['notes']['base_reason_checked'])
        self.assertEqual(sorted(self.s.open_key(key)), ['tests/hidden/BASE-FAILURES.md', 'tests/hidden/test_hidden.py'])

    def test_a_failure_for_another_reason_is_refused_and_nothing_is_sealed(self):
        done, key = self.seal({'test_hidden.py': PARSING, 'BASE-FAILURES.md': STATED})
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        line = [item for item in done.stdout.splitlines() if 'not for the reason its writer stated' in item][0]
        print('WRONG REASON:', line[:330])
        self.assertIn("the hidden test fails on the base, but not for the reason its writer stated: `Lists differ: ['a,', 'b'] != ['a', 'b']` "
                      '(criterion 1) is not in the failure output; a test that fails in its own setup or parsing proves nothing. The first lines '
                      'of the output: ', line)
        self.assertLessEqual(len(line.split('The first lines of the output: ')[1]), 200)
        self.assertNotIn('=====', line, 'a line of separators is not a first line')
        self.assertIn('nothing was sealed', done.stdout)
        self.assertEqual(self.s.key_state(key), 'gone')

    def test_refused_texts_are_refused_with_their_own_sentence(self):
        for text, word in (('criterion 1: tests/hidden/test_hidden.py:12\n', 'only a path or a line number'), ('criterion 1: wrong\n', 'shorter than 8'),
                           ('criterion 1:\n', 'is empty')):
            done, key = self.seal({'test_hidden.py': ts.HIDDEN_TESTS, 'BASE-FAILURES.md': text})
            self.assertEqual(done.returncode, 1, done.stdout)
            self.assertIn(word, done.stdout)
            self.assertEqual(self.s.key_state(key), 'gone')

    def test_no_file_goes_on_as_before_with_one_line_and_the_fact(self):
        done, key = self.seal({'test_hidden.py': ts.HIDDEN_TESTS})
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        print('NOT CHECKED:', [item for item in done.stdout.splitlines() if 'not checked' in item])
        self.assertIn("the hidden tests' failure on the base was not checked for its reason (no BASE-FAILURES.md file)", done.stdout)
        self.assertFalse(self.s.manifest(key)['notes']['base_reason_checked'])

    def test_required_refuses_an_absent_file_and_the_sentence_names_the_template_place(self):
        s = ts.Scene(ts.Hold(self.addCleanup), toml=REQUIRED_TOML)
        done, key = self.seal({'test_hidden.py': ts.HIDDEN_TESTS}, scene=s)
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn('`[tasks] base_failure_reason = "required"` asks for one', done.stdout)
        self.assertIn('code-seal.md', done.stdout)
        self.assertEqual(s.key_state(key), 'gone')
        again, key = self.seal({'test_hidden.py': ts.HIDDEN_TESTS, 'BASE-FAILURES.md': STATED}, scene=s)
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)

    def test_a_bad_setting_is_a_configuration_error(self):
        s = ts.Scene(ts.Hold(self.addCleanup), toml=ts.TOML + 'base_failure_reason = "sometimes"\n')
        done = s.task('check', s.task_file)
        self.assertEqual(done.returncode, 2, done.stdout)
        self.assertIn('tasks.base_failure_reason must be "ask"', done.stdout + done.stderr)

    def test_the_proof_command_by_hand(self):
        folder = os.path.join(self.s.home, 'by-hand')
        os.makedirs(os.path.join(folder, 'hid'))
        with open(os.path.join(folder, 'hid', 'BASE-FAILURES.md'), 'w') as handle:
            handle.write('1: expected value 4\n')
        def run(*command):
            return subprocess.run([sys.executable, '-m', 'pangoloop', 'task', 'base-reason', 'hid', *command], cwd=folder, capture_output=True,
                                  text=True, env=self.s.env)
        self.assertEqual(run('--', 'echo "expected  value 4"; exit 1').returncode, 0)
        wrong = run('--', 'echo boom; exit 1')
        self.assertEqual(wrong.returncode, 1)
        self.assertIn('not for the reason its writer stated', wrong.stdout)
        passing = run('--', 'true')
        self.assertEqual(passing.returncode, 1)
        self.assertIn('the hidden tests pass on the base', passing.stdout)


class TheTemplateAndTheDoctor(unittest.TestCase):
    def test_a_seal_template_that_does_not_mention_the_file_is_marked_and_the_doctor_warns(self):
        s = ts.Scene(ts.Hold(self.addCleanup))
        shipped = s.task('templates')
        self.assertNotIn('does not ask for BASE-FAILURES.md', shipped.stdout)
        self.assertEqual([row for row in doctor.template_check(s.folder) if 'BASE-FAILURES' in row['detail']], [])
        path = os.path.join(s.folder, '.pangoloop', 'templates', 'code-seal.md')
        with open(path) as handle:
            text = handle.read()
        with open(path, 'w') as handle:
            handle.write(text.replace('base-reason', 'nothing').replace('BASE-FAILURES.md', 'NOTES.md'))
        marked = s.task('templates')
        print('MARK:', [line for line in marked.stdout.splitlines() if 'code-seal.md' in line][:1])
        self.assertIn('differs  (does not ask for BASE-FAILURES.md: the proof on the base cannot check its reason)', marked.stdout)
        rows = [row for row in doctor.template_check(s.folder) if 'BASE-FAILURES' in row['detail']]
        self.assertEqual([row['state'] for row in rows], [doctor.WARN])
        self.assertIn('code-seal.md', rows[0]['detail'])


class TheSealRun(unittest.TestCase):
    """The seal run with the stand-in model: the acceptance command of the template runs, the fact and the line follow it."""

    def scene(self, hidden_files):
        s = ts.Scene(ts.Hold(self.addCleanup))
        s.script({'hidden-tests': [{'write': hidden_files}]})
        return s

    def test_a_file_that_holds_the_reason_makes_the_run_path_checked(self):
        s = self.scene({'tests/hidden/test_hidden.py': ts.HIDDEN_TESTS, 'tests/hidden/BASE-FAILURES.md': STATED})
        done = s.task('seal', s.task_file)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn('the hidden command fails on the base for the reasons stated in BASE-FAILURES.md', done.stdout)
        notes = s.manifest('tokenizer-fix-r1')['notes']
        self.assertTrue(notes['base_reason_checked'])

    def test_no_file_says_it_was_not_checked_and_the_fact_is_false(self):
        s = self.scene({'tests/hidden/test_hidden.py': ts.HIDDEN_TESTS})
        done = s.task('seal', s.task_file)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("(no BASE-FAILURES.md file)", done.stdout)
        self.assertFalse(s.manifest('tokenizer-fix-r1')['notes']['base_reason_checked'])

    def test_a_wrong_reason_fails_the_node_and_nothing_is_sealed(self):
        s = self.scene({'tests/hidden/test_hidden.py': PARSING, 'tests/hidden/BASE-FAILURES.md': STATED})
        s.env['SG_MAX_FIX_ROUNDS'] = '0'
        done = s.task('seal', s.task_file)
        self.assertNotEqual(done.returncode, 0, done.stdout)
        self.assertEqual(s.key_state('tokenizer-fix-r1'), 'gone')
        self.assertIn('sealed=discarded', done.stdout)


class TheLeaks(unittest.TestCase):
    def test_the_reason_file_is_among_the_files_the_output_scrub_covers_and_never_among_those_a_work_run_keeps(self):
        s = ts.Scene(ts.Hold(self.addCleanup))
        file = s.write_task('card.md', ts.code_task(id='leak'))
        folder = os.path.join(s.home, 'material-leak')
        os.makedirs(folder)
        reason = "criterion 1: Lists differ: ['a,', 'b'] != ['a', 'b']\n"
        for name, text in {'test_hidden.py': ts.HIDDEN_TESTS, 'BASE-FAILURES.md': reason}.items():
            with open(os.path.join(folder, name), 'w') as handle:
                handle.write(text)
        self.assertEqual(s.task('seal', file, '--from', folder).returncode, 0)
        shown = s.pangoloop('sealed', 'run', 'leak-r1', '--', 'cat tests/hidden/BASE-FAILURES.md; git status --short')
        print('SCRUBBED:', shown.stdout.strip()[:120])
        self.assertNotIn('Lists differ', shown.stdout)
        self.assertIn('[a line of the sealed files was removed]', shown.stdout)
        status = s.git('status', '--porcelain', '--untracked-files=all')
        self.assertEqual(status, '')


W1 = "  Before writing, read one existing test of the same area of the project and write the hidden test in the same way: the same test runner, helpers, fixtures and stand-ins (a project often tests against a small stand-in of its environment that has only some of the real one's functions); use nothing the existing tests do not use.\n"
W2 = '  A name that the task is to add (a function, an export, a file, a command) does not exist on the base. Reach it in a way that lets the test FAIL AT AN ASSERTION there, not stop when the file loads: import or look it up inside the test, or assert first that it exists. A file that cannot load on the base proves nothing and the proof will refuse it.\n'


class TheReviewOfTheTests(unittest.TestCase):
    """The reviewer of the hidden tests is asked for two more checks (advice in the prompt, not a mechanism): `task templates` and `doctor` do not
    mark a project template that lacks the lines."""

    def test_the_shipped_template_asks_for_both_checks_and_a_template_without_them_is_not_marked(self):
        from pangoloop import example_templates
        shipped = example_templates.TEMPLATES['code-seal.md']
        for words in ('the data the test builds satisfies every condition the criterion names', '"no", "only", "last", "of N"',
                      'a hand-made split of structured output, an assumed order of keys, an assumed whitespace',
                      "read structured output with the language's parser, never by cutting strings",
                      'read one existing test of the same area of the project and write the hidden test in the same way',
                      'use nothing the existing tests do not use', 'FAIL AT AN ASSERTION there, not stop when the file loads',
                      'A file that cannot load on the base proves nothing and the proof will refuse it',
                      'uses something of the environment that no existing test of the project uses'):
            self.assertIn(words, shipped)
        s = ts.Scene(ts.Hold(self.addCleanup))
        path = os.path.join(s.folder, '.pangoloop', 'templates', 'code-seal.md')
        with open(path) as handle:
            text = handle.read()
        cut = text.replace(text[text.index('  Check two more things for each test'):text.index('  To find a contradiction')], '')
        cut = cut.replace("  Build each test's data from the words of its criterion, and read structured output with the language's parser, never by cutting strings.\n", '')
        cut = cut.replace(W1, '').replace(W2, '')
        cut = cut.replace('  One finding more, written as FAIL with the line: a test that uses something of the environment that no existing test of the project uses, or that reaches a name the task adds in a way that stops the file on the base.\n', '')
        self.assertNotIn('Before writing, read one existing test', cut)
        self.assertNotEqual(cut, text)
        with open(path, 'w') as handle:
            handle.write(cut)
        listed = s.task('templates').stdout
        line = [item for item in listed.splitlines() if 'code-seal.md' in item][0]
        print('LINE:', line)
        self.assertNotIn('does not ask for', line)
        self.assertNotIn('carries only', line)
        self.assertEqual([row for row in doctor.template_check(s.folder)], [])


if __name__ == '__main__':
    unittest.main()
