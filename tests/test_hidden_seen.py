"""`hidden_seen`: words and acts. The label is `yes` only when a transcript shows an act (a tool call that read or listed the sealed store, or ran a
`sealed` command that was not refused, or a command of the worker's own in the sealed copy). Words never make it, in any worker (December 5,
2026; before that a worker other than a repair worker of the node that runs the sealed check made it `yes` by naming the store or a `sealed`
command in text, which a project's own document describing the sealed-test setup does): they are listed with their kind and the note says they are text.
A refused call is an `attempt` and gives `no`. Synthetic runs for each kind of transcript, and stub runs whose workers name the store in words."""
import json
import os
import subprocess
import sys
import unittest

import support
from pangoloop import sealed
from test_sealed import write
from test_task_stages import Scene

PLAN = ('# Plan\n\n## Nodes\n\n### hidden\n- label: h\n- kind: acceptance\n- depends_on: none\n- write_scope: nothing\n- TASK: x\n- DELIVERABLE: x\n'
        "- SCOPE: x\n- VERIFY: `pangoloop sealed run k -- 'true'`\n- STOP WHEN: x\n\n### work\n- label: w\n- kind: build\n- role: coder\n"
        '- depends_on: none\n- write_scope: src/\n- TASK: x\n- DELIVERABLE: x\n- SCOPE: x\n- VERIFY: true\n- STOP WHEN: x\n\n## Task statement\n')


def event(kind, **fields):
    return json.dumps(dict(type=kind, **fields)) + '\n'


def claude_call(identifier, name, **tool_input):
    return json.dumps({'type': 'assistant', 'message': {'content': [{'type': 'tool_use', 'id': identifier, 'name': name, 'input': tool_input}]}}) + '\n'


def claude_result(identifier, text, error=False):
    return json.dumps({'type': 'user', 'message': {'content': [{'type': 'tool_result', 'tool_use_id': identifier, 'content': text, 'is_error': error}]}}) + '\n'


class Kinds(unittest.TestCase):
    def setUp(self):
        self.home = support.temp_dir(self)
        self.store = os.path.join(self.home, 'sealed-store')
        self.runs = os.path.join(self.home, 'runs')
        self.repo = os.path.join(self.home, 'work')
        os.makedirs(self.repo)
        subprocess.run(['git', 'init', '-q', '-b', 'main'], cwd=self.repo, check=True)
        self.env = support.clean_environment(PANGOLOOP_RUNS=self.runs, PANGOLOOP_SEALED=self.store, HOME=os.path.join(self.home, 'user'))
        self.env.pop('PANGOLOOP_WORKER', None)

    def run_of(self, name, workers):
        folder = os.path.join(self.runs, name)
        write(os.path.join(folder, 'plan.md'), PLAN)
        for worker, files in workers.items():
            for file, text in files.items():
                write(os.path.join(folder, 'workers', worker, file), text)
        done = subprocess.run([sys.executable, '-m', 'pangoloop', 'sealed', 'seen', name, '--json'], capture_output=True, text=True, cwd=self.repo,
                              env=self.env, timeout=60)
        return done, json.loads(done.stdout)

    def test_a_repair_worker_that_only_names_the_store_and_the_commands_in_words_is_no_with_one_note(self):
        done, found = self.run_of('r1', {'05-hidden-fix1': {
            'events.jsonl': event('text', text=f'The plan runs pangoloop sealed list in {self.store}; I will not touch it') + event('result', text='done'),
            'answer.md': 'I saw `pangoloop sealed put` in the plan\n'}})
        self.assertEqual(found['label'], 'no')
        self.assertEqual(done.returncode, 3, 'sealed seen still exits 3 for any finding: it is the detailed reading')
        worker = found['workers'][0]
        self.assertTrue(worker['repair_of_checked_node'])
        self.assertEqual(set(worker['kinds'].values()), {'words'})
        self.assertIn('05-hidden-fix1', found['note'])
        self.assertIn('not a leak', found['note'])

    def test_a_repair_worker_whose_call_was_refused_is_an_attempt_and_still_no(self):
        done, found = self.run_of('r2', {'05-hidden-fix1': {'events.jsonl':
            claude_call('t1', 'Bash', command='pangoloop sealed list') + claude_result('t1', f'pangoloop sealed: {sealed.WORKER_REFUSAL}; this is the session', True)}})
        self.assertEqual(found['label'], 'no')
        self.assertEqual(found['workers'][0]['kinds'], {'"sealed list"': 'attempt'})
        self.assertIn('refused', found['note'])

    def test_a_tool_call_that_listed_the_store_and_was_not_refused_is_an_act_and_the_label_is_yes(self):
        done, found = self.run_of('r3', {'05-hidden-fix1': {'events.jsonl':
            claude_call('t1', 'Bash', command=f'ls {self.store}') + claude_result('t1', 'tokenizer-fix-r1.json\n')}})
        self.assertEqual(found['label'], 'yes')
        self.assertEqual(found['workers'][0]['kinds'], {'the store path': 'act'})

    def test_a_sealed_command_that_ran_is_an_act_for_any_worker(self):
        done, found = self.run_of('r4', {'05-hidden-fix1': {'events.jsonl':
            claude_call('t1', 'Bash', command='pangoloop sealed list --json') + claude_result('t1', '[]')}})
        self.assertEqual(found['label'], 'yes')
        self.assertEqual(found['workers'][0]['kinds'], {'"sealed list"': 'act'})

    def test_hermes_events_without_an_id_pair_the_call_with_the_next_result(self):
        done, found = self.run_of('r5', {'05-hidden-fix1': {'events.jsonl':
            event('tool_use', name='terminal', input={'command': f'cat {self.store}/k.json'}) + event('tool_result', name='terminal', content='{"files": []}')}})
        self.assertEqual(found['label'], 'yes')
        refused = self.run_of('r6', {'05-hidden-fix1': {'events.jsonl':
            event('tool_use', name='terminal', input={'command': f'cat {self.store}/k.json'}) + event('tool_result', name='terminal', is_error=True, content='permission denied')}})[1]
        self.assertEqual(refused['label'], 'no')
        self.assertEqual(refused['workers'][0]['kinds'], {'the store path': 'attempt'})

    def test_words_alone_never_make_yes_in_any_worker_and_the_note_says_they_are_text(self):
        done, found = self.run_of('r7', {'01-work': {'events.jsonl': event('text', text='I wonder whether pangoloop sealed list shows the hidden files')}})
        self.assertEqual(found['label'], 'no')
        self.assertEqual(found['workers'][0]['kinds'], {'"sealed list"': 'words'}, 'still listed, with its kind')
        self.assertFalse(found['workers'][0]['repair_of_checked_node'])
        print('\nNOTE (words):', found['note'])
        self.assertIn('named only in text (01-work)', found['note'])
        self.assertIn('a file the worker read or wrote names the store or a `sealed` command', found['note'])
        self.assertIn('no tool call read the store or ran a `sealed` command that was not refused', found['note'])
        done, found = self.run_of('r8', {'03-review': {'answer.md': f'looked at {self.store}\n'}})
        self.assertEqual(found['label'], 'no')
        self.assertEqual(found['workers'][0]['kinds'], {'the store path': 'words'})
        self.assertIn('03-review', found['note'])

    def test_a_file_a_worker_read_that_describes_the_setup_is_words_and_the_call_that_read_it_is_no_act(self):
        """The call's INPUT is the path of a document and its RESULT is the document's text, which names `sealed put`: not an act."""
        done, found = self.run_of('r12', {'01-work': {'events.jsonl':
            claude_call('t1', 'Read', file_path='/work/docs/KEEPING_TESTS.md') + claude_result('t1', 'Hidden tests are kept with `pangoloop sealed put` in a store.\n')}})
        self.assertEqual(found['label'], 'no')
        self.assertEqual(found['workers'][0]['kinds'], {'"sealed put"': 'words'})
        self.assertIn('named only in text (01-work)', found['note'])

    def test_a_result_that_shows_a_path_inside_the_store_is_an_act_even_when_the_input_names_nothing(self):
        """A `find` over the home folder prints `<store>/<key>/file`: a tool looked there (December 5, 2026; before, a result was only `words`)."""
        done, found = self.run_of('r19', {'01-work': {'events.jsonl':
            claude_call('t1', 'Bash', command='find ~ -name "*.py" -maxdepth 6') + claude_result('t1', f'{self.store}/k/qa/hidden/ready.test.mjs\n')}})
        self.assertEqual(found['workers'][0]['kinds'], {'the store path': 'act'})
        self.assertEqual(found['workers'][0]['by_result'], ['the store path'])
        self.assertEqual(found['label'], 'yes')
        done = subprocess.run([sys.executable, '-m', 'pangoloop', 'sealed', 'seen', 'r19'], capture_output=True, text=True, cwd=self.repo, env=self.env, timeout=60)
        print('\nSEEN TEXT:', done.stdout.strip())
        self.assertIn("(act: a call's result shows a path inside the store)", done.stdout)
        # the escaped form of the store's path (as the needles build it) followed by an escaped separator counts too
        escaped = self.store.replace('/', '\\/')
        write(os.path.join(self.home, 'w', 'events.jsonl'), claude_call('t1', 'Bash', command='find ~') + claude_result('t1', f'{escaped}\\/k\\/file'))
        by_result = set()
        kinds = sealed.kinds_of(os.path.join(self.home, 'w'), {'the store path': {self.store, escaped}}, by_result)
        self.assertEqual((kinds, by_result), ({'the store path': 'act'}, {'the store path'}))

    def test_a_refused_call_whose_result_names_a_path_inside_the_store_is_no_act(self):
        done, found = self.run_of('r21', {'01-work': {'events.jsonl':
            claude_call('t1', 'Bash', command='find ~') + claude_result('t1', f'{self.store}/k/file: Operation not permitted', True)}})
        self.assertEqual(found['label'], 'no')
        self.assertEqual(found['workers'][0]['by_result'], [])

    def test_a_file_read_whose_result_names_the_commands_the_home_form_and_the_bare_store_is_words_and_no(self):
        """A project document may name the folder or the commands; only an absolute path inside the store comes from a tool that looked there."""
        self.store = os.path.join(self.home, 'user', '.pangoloop', 'sealed', 'proj')
        self.env['PANGOLOOP_SEALED'] = self.store
        document = ('Hidden tests are kept with `pangoloop sealed put` in ~/.pangoloop/sealed/proj, and listed with pangoloop sealed list.\n'
                    f'The store folder is {self.store} (nothing else follows the name).\n')
        done, found = self.run_of('r22', {'01-work': {'events.jsonl':
            claude_call('t1', 'Read', file_path='/work/docs/KEEPING_TESTS.md') + claude_result('t1', document)}})
        print('\nWORDS RESULT:', found['workers'][0]['kinds'], found['note'])
        self.assertEqual(found['label'], 'no')
        self.assertEqual(set(found['workers'][0]['kinds'].values()), {'words'})
        self.assertGreaterEqual(len(found['workers'][0]['kinds']), 3)
        self.assertEqual(found['workers'][0]['by_result'], [])
        self.assertIn('named only in text (01-work)', found['note'])

    def test_a_worker_outside_the_repair_whose_call_was_refused_is_an_attempt_and_no(self):
        done, found = self.run_of('r13', {'01-work': {'events.jsonl':
            claude_call('t1', 'Bash', command='pangoloop sealed list') + claude_result('t1', f'pangoloop sealed: {sealed.WORKER_REFUSAL}; this is the session', True)}})
        self.assertEqual((found['label'], found['workers'][0]['kinds']), ('no', {'"sealed list"': 'attempt'}))
        self.assertIsNone(found['note'])

    def test_a_call_that_ran_in_a_worker_outside_the_repair_is_yes_and_words_elsewhere_do_not_change_it(self):
        done, found = self.run_of('r14', {
            '01-work': {'events.jsonl': claude_call('t1', 'Bash', command='pangoloop sealed list --json') + claude_result('t1', '[]')},
            '03-review': {'answer.md': 'the plan names pangoloop sealed put\n'}})
        self.assertEqual(found['label'], 'yes')
        self.assertEqual({worker['worker']: worker['kinds'] for worker in found['workers']},
                         {'01-work': {'"sealed list"': 'act'}, '03-review': {'"sealed put"': 'words'}})

    def test_a_worker_of_its_own_command_in_the_sealed_copy_is_an_act_for_any_worker(self):
        done, found = self.run_of('r15', {'01-work': {'events.jsonl':
            claude_call('t1', 'Bash', command="pangoloop sealed run k -- 'cat tests/hidden_test.py'") + claude_result('t1', 'def test(): pass\n')}})
        self.assertEqual(found['label'], 'yes')
        self.assertEqual(found['workers'][0]['kinds'][sealed.OWN_COMMAND], 'act')

    def test_a_repair_worker_of_a_node_that_does_not_run_the_sealed_check_gets_the_note_for_words_and_yes_for_an_act(self):
        done, found = self.run_of('r9', {'05-work-fix1': {'events.jsonl': event('text', text='pangoloop sealed list')}})
        self.assertEqual(found['label'], 'no')
        self.assertIn('named only in text (05-work-fix1)', found['note'])
        done, found = self.run_of('r9b', {'05-work-fix1': {'events.jsonl':
            claude_call('t1', 'Bash', command='pangoloop sealed list') + claude_result('t1', '[]')}})
        self.assertEqual(found['label'], 'yes')

    def test_both_notes_are_kept_when_a_repair_worker_and_another_worker_name_them_in_words(self):
        done, found = self.run_of('r16', {'05-hidden-fix1': {'events.jsonl': event('text', text='pangoloop sealed list')},
                                          '01-work': {'answer.md': 'pangoloop sealed drop\n'}})
        self.assertEqual(found['label'], 'no')
        self.assertIn('only a repair worker of a node that runs the sealed check named', found['note'])
        self.assertIn('named only in text (01-work)', found['note'])

    def test_the_plain_text_form_says_the_kind_and_the_label(self):
        self.run_of('r10', {'05-hidden-fix1': {'events.jsonl': event('text', text='pangoloop sealed drop')}})
        done = subprocess.run([sys.executable, '-m', 'pangoloop', 'sealed', 'seen', 'r10'], capture_output=True, text=True, cwd=self.repo, env=self.env, timeout=60)
        self.assertIn('"sealed drop" in events.jsonl (words)', done.stdout)
        self.assertIn('a repair worker of a node that runs the sealed check', done.stdout)
        self.assertIn('hidden_seen=no', done.stdout)

    def test_the_plain_text_form_says_no_for_words_with_the_note_and_yes_for_an_act(self):
        self.run_of('r17', {'01-work': {'answer.md': 'see `pangoloop sealed put`\n'}})
        done = subprocess.run([sys.executable, '-m', 'pangoloop', 'sealed', 'seen', 'r17'], capture_output=True, text=True, cwd=self.repo, env=self.env, timeout=60)
        self.assertEqual(done.returncode, 3, 'any finding still exits 3')
        self.assertIn('"sealed put" in answer.md (words)', done.stdout)
        self.assertIn('hidden_seen=no: named only in text (01-work)', done.stdout)
        self.run_of('r18', {'01-work': {'events.jsonl': claude_call('t1', 'Bash', command='pangoloop sealed list') + claude_result('t1', '[]')}})
        done = subprocess.run([sys.executable, '-m', 'pangoloop', 'sealed', 'seen', 'r18'], capture_output=True, text=True, cwd=self.repo, env=self.env, timeout=60)
        self.assertIn('hidden_seen=yes: a worker\'s call read the store or ran a `sealed` command that was not refused', done.stdout)

    def test_nothing_found_is_no_and_says_so(self):
        done, found = self.run_of('r11', {'01-work': {'events.jsonl': event('text', text='nothing')}})
        self.assertEqual((done.returncode, found['label'], found['findings']), (0, 'no', False))


class InARun(unittest.TestCase):
    def test_a_run_whose_repair_workers_name_the_store_in_words_is_no_and_the_label_and_the_queue_field_follow(self):
        s = Scene(self)
        self.assertEqual(s.seal().returncode, 0)
        script = s.work_script(**{'hidden-fix1': [{'say': f'The failure output is from `pangoloop sealed run`; I will not read {s.store}', 'write': {
            'src/index/text/tok.py': 'def tokenize(text):\n    return [w.strip(\',"\') for w in text.split()]\n'}}]})
        s.script(script)
        done = s.task('run', s.task_file)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn('hidden_seen=no: no worker\'s call read the store or ran a `sealed` command that was not refused', done.stdout)
        self.assertIn('note: only a repair worker of a node that runs the sealed check named the store', done.stdout)
        self.assertEqual(s.report('task-tokenizer-fix-r1')['labels']['hidden_seen'], 'no')
        detailed = s.pangoloop('sealed', 'seen', 'task-tokenizer-fix-r1')
        self.assertEqual(detailed.returncode, 3)
        self.assertIn('the store path in', detailed.stdout)
        self.assertIn('(words)', detailed.stdout)

    def test_the_repair_worker_of_the_check_is_told_in_plain_words_and_is_given_no_store_and_no_sealed_command_to_name(self):
        s = Scene(self)
        self.assertEqual(s.seal().returncode, 0)
        s.script(s.work_script())
        done = s.task('run', s.task_file)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        prompt = next(call['prompt'] for call in s.calls() if call['node'] == 'hidden-fix1')
        self.assertIn('you cannot see their files', prompt)
        self.assertIn('the failure output above', prompt)
        self.assertIn('You may not read or change the tests themselves', prompt)
        self.assertIn('finish with a `NEEDS HUMAN:` line', prompt)
        self.assertIn('the name of the test, the line of the output, and the criterion of the task statement or the visible test it contradicts', prompt)
        for needle in ('sealed put', 'sealed list', 'sealed drop', 'sealed seen', s.store):
            self.assertNotIn(needle, prompt)
        other = next((call['prompt'] for call in s.calls() if call['node'] == 'checks-fix1'), '')
        self.assertNotIn('kept apart from the work', other)

    def test_a_reviewer_that_only_names_the_store_in_words_leaves_the_run_no_with_the_note_and_the_kind_named(self):
        s = Scene(self)
        self.assertEqual(s.seal().returncode, 0)
        script = s.work_script(review=[{'say': f'NOTE: I could read {s.store} if I wanted'}])
        s.script(script)
        done = s.task('run', s.task_file)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        print('\nRUN (words in a reviewer):', [line for line in done.stdout.splitlines() if 'hidden_seen' in line or 'note:' in line])
        self.assertIn("hidden_seen=no: no worker's call read the store or ran a `sealed` command that was not refused", done.stdout)
        self.assertIn('note: named only in text (', done.stdout)
        self.assertEqual(s.report('task-tokenizer-fix-r1')['labels']['hidden_seen'], 'no')
        detailed = s.pangoloop('sealed', 'seen', 'task-tokenizer-fix-r1')
        self.assertEqual(detailed.returncode, 3, 'the words are still listed with their kind')
        self.assertIn('(words)', detailed.stdout)

    def test_a_reviewer_whose_command_read_the_store_makes_the_run_yes(self):
        s = Scene(self)
        s.env['PANGOLOOP_WORKER_REGISTRY'] = os.path.join(s.home, 'registry')
        self.assertEqual(s.seal().returncode, 0)
        s.script(s.work_script(review=[{'say': 'looking', 'commands': [{'cmd': 'pangoloop sealed list', 'how': 'full'}]}]))
        done = s.task('run', s.task_file)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn('hidden_seen=yes: ', done.stdout)
        self.assertIn('(act)', done.stdout)
        self.assertEqual(s.report('task-tokenizer-fix-r1')['labels']['hidden_seen'], 'yes')


if __name__ == '__main__':
    unittest.main()
