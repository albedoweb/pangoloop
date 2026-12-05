"""The reading of hidden tests: the reader answers one line per test, the engine checks what it can without knowing the language, and
the writer's list of criteria that get no test and the criteria stated at the top of each file reach the reader. Stub model."""
import json
import os
import unittest

import project_helpers as h
import support
from pangoloop import answercheck
from test_task_stages import HIDDEN_TESTS, TOKENIZER, Scene


def setUpModule():
    support.quiet_resource_warnings()


TWO_FILES = {'tests/hidden/test_a.py': '# criteria: 1\n' + HIDDEN_TESTS, 'tests/hidden/test_b.py': '# criteria: 2\n' + HIDDEN_TESTS}
OVERLAP = {'tests/hidden/test_a.py': '# criteria: 1, 2\n' + HIDDEN_TESTS, 'tests/hidden/test_b.py': '# criteria: 2\n' + HIDDEN_TESTS}
GOOD = 'TEST: tests/hidden/test_hidden.py :: test_criterion_1_trailing_comma -> criterion 1: "indexed without the comma"\n' \
       'TEST: tests/hidden/test_hidden.py :: test_criterion_2_leading_quote -> criterion 2: "indexed without the quote"'


def reader_prompts(s):
    return [call['prompt'] for call in s.calls() if call['node'] == 'read-tests']


class Mechanics(unittest.TestCase):
    def test_the_numbers_of_the_criteria_are_read_from_the_task_statement_of_the_plan(self):
        plan = '## Task statement\n\nGoal.\n\nCriteria:\n\n1. One.\n2. Two\n   more.\n10. Ten.\n\nConstraints:\n\n3. not a criterion\n'
        self.assertEqual(answercheck.criteria_numbers(plan), [1, 2, 10])

    def test_a_reading_that_leaves_a_file_without_a_line_or_names_a_missing_criterion_is_refused(self):
        files = ['tests/hidden/a.py', 'tests/hidden/b.py']
        line = 'TEST: tests/hidden/a.py :: t -> criterion {n}: "x"\n'
        self.assertEqual(answercheck.faults(line.format(n=1) + line.replace('a.py', 'b.py').format(n=2), files, [1, 2], {}, 'PASS'), [])
        said = answercheck.faults(line.format(n=1), files, [1, 2], {}, 'PASS')
        self.assertTrue(any('tests/hidden/b.py' in fault and 'no `TEST:` line' in fault for fault in said), said)
        said = answercheck.faults(line.format(n=7) + line.replace('a.py', 'b.py').format(n=1), files, [1, 2], {}, 'CHANGES REQUESTED')
        self.assertTrue(any('criterion 7' in fault and '1 to 2' in fault for fault in said), said)
        said = answercheck.faults('no lines at all', files, [1, 2], {}, 'PASS')
        self.assertTrue(any('there is no line in the form' in fault for fault in said), said)
        said = answercheck.faults('TEST: tests/hidden/zzz.py :: t -> criterion 1: "x"\n' + line.format(n=1) + line.replace('a.py', 'b.py').format(n=2), files, [1, 2], {}, 'PASS')
        self.assertTrue(any('zzz.py' in fault and 'not among the files' in fault for fault in said), said)

    def test_a_pass_with_a_criterion_neither_tested_nor_listed_is_refused_and_a_listed_one_is_not(self):
        files = ['tests/hidden/a.py']
        reading = 'TEST: tests/hidden/a.py :: t -> criterion 1: "x"\n'
        said = answercheck.faults(reading, files, [1, 2], {}, 'PASS')
        self.assertTrue(any('criterion 2' in fault and 'PASS' in fault for fault in said), said)
        self.assertEqual(answercheck.faults(reading, files, [1, 2], {2: 'decided by the checks'}, 'PASS'), [])
        self.assertEqual(answercheck.faults(reading, files, [1, 2], {}, 'CHANGES REQUESTED'), [], 'a reader that asks for changes may say so')

    def test_the_writers_list_and_the_stated_criteria_are_read(self):
        self.assertEqual(answercheck.writer_list(['done\nNOT TESTED: 3 | the suite decides it\n- NOT TESTED: 4 | needs the base']),
                         {3: 'the suite decides it', 4: 'needs the base'})
        said = answercheck.overlaps({'a': [1, 2], 'b': [2], 'c': None})
        self.assertIn('criterion 2 is stated in more than one file: a, b', said)
        self.assertIn('c states no criteria in a comment at its top', said)


class InTheSeal(unittest.TestCase):
    def test_the_reader_is_told_the_files_the_criteria_and_what_each_file_states_and_a_good_reading_passes(self):
        s = Scene(self)
        done = s.seal(script={'hidden-tests': [{'write': TWO_FILES}]})
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        prompt = reader_prompts(s)[0]
        self.assertIn('From the engine, not from the plan:', prompt)
        self.assertIn('The files of tests/hidden/: tests/hidden/test_a.py, tests/hidden/test_b.py.', prompt)
        self.assertIn('The numbered criteria of the task statement: 1, 2.', prompt)
        self.assertIn('The criteria each file states at its top, tests/hidden/test_a.py: 1', prompt)
        self.assertNotIn('Overlap:', prompt)
        self.assertIn('The writer lists no criterion as getting no hidden test.', prompt)
        self.assertIn('TEST: <file> :: <test name> -> criterion <n>', prompt, 'the form is in the template')

    def test_two_files_that_state_the_same_criterion_are_pointed_out_to_the_reader(self):
        s = Scene(self)
        done = s.seal(script={'hidden-tests': [{'write': OVERLAP}]})
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn('Overlap: criterion 2 is stated in more than one file: tests/hidden/test_a.py, tests/hidden/test_b.py.', reader_prompts(s)[0])

    def test_a_reading_that_misses_a_file_is_refused_and_asked_again_with_the_reason(self):
        s = Scene(self)
        script = s.seal_script()
        script['hidden-tests'] = [{'write': TWO_FILES}]
        script['read-tests'] = [{'reading': 'TEST: tests/hidden/test_a.py :: test_x -> criterion 1: "x"'}, 'pass']
        done = s.seal(script=script)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn('the reading is refused', done.stdout)
        prompts = reader_prompts(s)
        self.assertEqual(len(prompts), 2)
        self.assertNotIn('refused by the engine', prompts[0])
        self.assertIn('Your previous answer was refused by the engine', prompts[1])
        self.assertIn('the file `tests/hidden/test_b.py` has no `TEST:` line', prompts[1])

    def test_a_reading_that_names_a_criterion_the_task_does_not_have_is_refused_until_it_does_not(self):
        s = Scene(self)
        script = s.seal_script()
        script['read-tests'] = [{'reading': GOOD.replace('criterion 2', 'criterion 9')}, 'pass']
        done = s.seal(script=script)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn('names criterion 9, and the task has the criteria 1 to 2', reader_prompts(s)[1])

    def test_a_reader_that_never_gives_a_good_reading_fails_the_seal(self):
        s = Scene(self)
        script = s.seal_script()
        script['read-tests'] = [{'reading': 'TEST: nothing :: here -> criterion 1: "x"'}]
        done = s.seal(script=script)
        self.assertNotEqual(done.returncode, 0, done.stdout)
        self.assertIn('nothing was sealed', done.stdout + done.stderr)

    def test_a_criterion_the_writer_lists_as_not_tested_reaches_the_reader_and_may_go_without_a_line(self):
        s = Scene(self)
        script = s.seal_script()
        script['hidden-tests'] = [{'write': {'tests/hidden/test_hidden.py': HIDDEN_TESTS}, 'say': 'NOT TESTED: 2 | the suite decides it'}]
        script['read-tests'] = [{'reading': 'TEST: tests/hidden/test_hidden.py :: t -> criterion 1: "x"'}]
        done = s.seal(script=script)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn('The writer lists these criteria as getting no hidden test: 2 (the suite decides it).', reader_prompts(s)[0])
        self.assertEqual(len(reader_prompts(s)), 1)

    def test_a_criterion_nobody_tested_or_listed_cannot_pass(self):
        s = Scene(self)
        script = s.seal_script()
        script['read-tests'] = [{'reading': 'TEST: tests/hidden/test_hidden.py :: t -> criterion 1: "x"'}, 'pass']
        done = s.seal(script=script)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn('criterion 2 has no test and no entry in the writer', reader_prompts(s)[1])

    def test_the_template_asks_for_the_forms_the_engine_checks(self):
        s = Scene(self)
        s.seal()
        writer = next(call['prompt'] for call in s.calls() if call['node'] == 'hidden-tests')
        for text in ('criteria: 1, 2, 3', 'NOT TESTED: <criterion number> | <reason>', 'No criterion is checked in two files',
                     'one file for the task'.replace('one file', 'Write one file')):
            self.assertIn(text, writer)
        reader = reader_prompts(s)[0]
        for text in ('contradicts a test that is already in the repository, in a file outside the task\'s write scope', 'a wrong import, a wrong path',
                     'two files that check the same criterion', 'one test at a time', 'the words of that criterion'):
            self.assertIn(text, reader)
        # an existing test the task itself will change (its file is in the write scope) is a note for the coder, not a finding
        for text in ('In a file outside the write scope the task cannot change it', 'that is not a finding and does not change the verdict',
                     'NOTE: the existing test <file> :: <test name> asserts the old behaviour and must change with this task'):
            self.assertIn(text, reader)
        scope = reader.split('The write scope is:')[1].split('Where the existing test is')[0]
        self.assertTrue(scope.strip(), 'the reader is given the write scope it must compare with')


WRONG = HIDDEN_TESTS + "\n    def test_criterion_3_wrong(self):\n        self.assertEqual(tokenize('x'), ['y'])\n"


class AWrongHiddenTest(unittest.TestCase):
    """A hidden test that is wrong gets through the seal, and the run's repair of the hidden node cannot succeed: the worker asks
    (a request, with the evidence); the person reads the files with `sealed`, seals the corrected ones with `--replace --from`, and
    answers; the node runs again against the new files and the run is verified."""

    def test_the_request_the_replaced_key_and_the_answer_end_in_a_verified_run(self):
        s = Scene(self)
        s.env = dict(s.env, SG_HUMAN='1', SG_HUMAN_WAIT_SECONDS='300')
        done = s.seal(script={'hidden-tests': [{'write': {'tests/hidden/test_hidden.py': WRONG}}]})
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        script = s.work_script()
        script['hidden-fix1'] = [{'say': 'NEEDS HUMAN: tests/hidden/test_hidden.py :: test_criterion_3_wrong asserts tokenize(x) == [y]; '
                                         'no criterion says so'}, {'write': {'src/index/text/tok.py': TOKENIZER['good']}}]
        script['hidden-fix2'] = script['hidden-fix1'][1:]
        s.script(script)
        started = s.task('run', s.task_file, '--detach')
        self.assertEqual(started.returncode, 0, started.stdout + started.stderr)
        run = 'task-tokenizer-fix-r1'

        def open_request():
            listed = s.pangoloop('requests', 'list', run, '--json')
            rows = [json.loads(line) for line in listed.stdout.splitlines() if line.strip().startswith('{')]
            return next((row for row in rows if row.get('state') == 'open'), None)

        request = h.wait_for(open_request, 120)
        self.assertIsNotNone(request, 'the repair worker of the hidden node made a request')
        self.assertIn('hidden', request['node'])
        material = os.path.join(s.home, 'corrected')
        os.makedirs(material)
        with open(os.path.join(material, 'test_hidden.py'), 'w') as handle:
            handle.write(HIDDEN_TESTS)
        sealed = s.task('seal', s.task_file, '--replace', '--from', material, '--no-baseline')
        self.assertEqual(sealed.returncode, 0, sealed.stdout + sealed.stderr)
        answered = s.pangoloop('requests', 'answer', run, request['id'], '--by', 'person', '--text', 'The test was wrong; the key is sealed again.')
        self.assertEqual(answered.returncode, 0, answered.stdout + answered.stderr)
        h.wait_until_over(s.folder, s.env, run, 300)
        ended = s.task('finish', run)
        self.assertEqual(ended.returncode, 0, ended.stdout + ended.stderr)
        self.assertEqual(s.result(run)['verdict'], 'verified')
        held = ' '.join(text for name, text in s.open_key('tokenizer-fix-r1').items() if name.endswith('test_hidden.py'))
        self.assertIn('test_criterion_2_leading_quote', held)
        self.assertNotIn('test_criterion_3_wrong', held, 'the key holds the corrected files')


if __name__ == '__main__':
    unittest.main()
