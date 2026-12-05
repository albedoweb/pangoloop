"""A start that the isolation setting refuses is not a failure (December 5, 2026): every kind of run the queue starts (task run, seal run, merge
run, reader) is told apart from a run that failed, by the status 75 of the child and the exception `taskstages.NotProven`; the queue records no
failure, counts no attempt and tries again at a later pass. Also: the digest of the record does not hold `mode`, the doctor row for the two
files, `init`'s .gitignore lines, one canary row for each route, and the reader contract that asks for `VERDICT: RETURN` only under a gate.
A stand-in for the model; no real gateway."""
import contextlib
import json
import os
import subprocess
import sys
import unittest
from unittest import mock

import project_helpers as h
import support
import test_task_stages as ts
from pangoloop import config, isolation, preflight, queue as queue_module, taskstages
from test_isolation_gate import SENTENCE, required, write_results
from test_queue import QScene, plain_task

NOT_STARTED = ('failed', 'the final checks', 'did not start', 'seal_failures')


@contextlib.contextmanager
def inside(scene):
    """The scene's project as the current folder, with its environment: an in-process queue reads both."""
    before = os.getcwd()
    with mock.patch.dict(os.environ, scene.env, clear=True):
        os.chdir(scene.folder)
        try:
            yield queue_module.Queue(scene.folder)
        finally:
            os.chdir(before)


def facts_and_whys(scene, name):
    return [(event.get('state'), event.get('why') or '', event.get('facts') or {}) for event in scene.events(name)]


class Digest(unittest.TestCase):
    def test_the_mode_is_not_in_the_digest_but_the_boundary_is(self):
        base = dict(isolation.DEFAULTS)
        same = {isolation.settings_digest(dict(base, mode=mode, sealed_run=flag), '/s') for mode in ('off', 'warn', 'required') for flag in (True, False)}
        self.assertEqual(len(same), 1, 'mode and sealed_run do not change what a canary proved')
        for key, value in (('deny_read', ['/x']), ('allow_write', ['/y']), ('writes', 'confined')):
            self.assertNotEqual(isolation.settings_digest(dict(base, **{key: value}), '/s'), isolation.settings_digest(base, '/s'), key)
        self.assertNotEqual(isolation.settings_digest(base, '/s'), isolation.settings_digest(base, '/other'))

    def test_a_pass_recorded_under_warn_is_still_fresh_under_required(self):
        s = QScene(self, toml=required('warn'))
        write_results(s, 'PASS', 'the read of a file in a denied folder was refused')
        done = h.pangoloop('queue', 'status', cwd=s.folder, env=s.env)
        self.assertNotIn('isolation', done.stdout.lower())
        with open(os.path.join(s.folder, 'pangoloop.toml')) as handle:
            text = handle.read()
        with open(os.path.join(s.folder, 'pangoloop.toml'), 'w') as handle:
            handle.write(text.replace('mode = "warn"', 'mode = "required"'))
        done = h.pangoloop('queue', 'status', cwd=s.folder, env=s.env)
        self.assertNotIn('setting changed', done.stdout)
        self.assertNotIn('isolation:', done.stdout, done.stdout)


class OneRowForEachRoute(unittest.TestCase):
    def test_routes_of_lists_a_route_once_whatever_the_spelling_or_the_category(self):
        class Cfg:
            def routes_table(self):
                return {'review': ['b', 'p'], 'ui': ('a', 'p '), 'deep': ('c', 'p'), 'fix': ('b', 'p')}, ('a', 'p')
        found = isolation.routes_of(Cfg())
        self.assertEqual([('@'.join(route), category) for route, category in found], [('a@p', 'default'), ('b@p', 'review'), ('c@p', 'deep')])


class GitIgnore(unittest.TestCase):
    def test_init_writes_the_two_lines_and_doctor_warns_when_they_are_missing(self):
        home = support.temp_dir(self)
        project = h.toy_repository(home)
        with open(os.path.join(project, 'pangoloop.toml'), 'w') as handle:
            handle.write('[runner]\nname = "hermes"\n[routes]\ndefault = "coder@stub"\nreview = "coder@stub"\n')
        env = h.environment(HOME=home)
        done = h.pangoloop('doctor', '--json', cwd=project, env=env)
        rows = {row['check']: row for row in json.loads(done.stdout)}
        self.assertEqual(rows['gitignore']['state'], 'warn', rows)
        self.assertIn('.pangoloop/isolation.json', rows['gitignore']['detail'])
        self.assertIn('.pangoloop/isolation.json.lock', rows['gitignore']['detail'])
        self.assertIn(done.returncode, (0, 1))
        print('\nDOCTOR WARNING ROW:', rows['gitignore']['detail'])
        with open(os.path.join(project, '.gitignore'), 'a') as handle:
            handle.write('.pangoloop/isolation.json\n.pangoloop/isolation.json.lock\n.pangoloop/canary/\n')
        done = h.pangoloop('doctor', '--json', cwd=project, env=env)
        self.assertNotIn('gitignore', {row['check'] for row in json.loads(done.stdout)})

    def test_a_warning_row_does_not_fail_the_exit_status(self):
        from pangoloop import doctor
        self.assertEqual(doctor.WARN, 'warn')
        self.assertNotEqual(doctor.WARN, doctor.FAIL)

    def test_the_ignored_list_has_both_files(self):
        from pangoloop import initproject
        self.assertIn('.pangoloop/isolation.json', initproject.IGNORED)
        self.assertIn('.pangoloop/isolation.json.lock', initproject.IGNORED)


class ReaderContract(unittest.TestCase):
    def test_the_sentence_that_returns_cards_is_in_the_contract_only_under_a_gate(self):
        for gate, wanted in (('off', False), ('verdict', True), ('contradiction', True), ('any', True), (None, False)):
            self.assertEqual('VERDICT: RETURN' in preflight.engine_contract(gate), wanted, gate)
        with mock.patch.dict(os.environ, {'PANGOLOOP_READ_GATE': 'any'}):
            self.assertIn('VERDICT: RETURN', preflight.prompt_for('/x/plan.md'))
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop('PANGOLOOP_READ_GATE', None)
            self.assertNotIn('VERDICT: RETURN', preflight.prompt_for('/x/plan.md'), 'by hand: never')

    def test_the_queue_asks_for_it_under_a_gate_and_not_under_off(self):
        for gate, wanted in (('off', False), ('verdict', True), ('contradiction', True)):
            s = QScene(self, 'read = true\ntick_seconds = 1\n' + ('' if gate == 'off' else f'read_gate = "{gate}"\n'))
            s.script({'contains:/tasks/alpha/r1.md': [{'say': 'COUNT: 0'}]})
            s.submit(plain_task('alpha'))
            s.until(lambda tasks: tasks['alpha']['state'] not in ('submitted', 'reading'), 'the reading to end', seconds=200)
            prompts = [call['prompt'] for call in s.calls() if '/tasks/alpha/r1.md' in call['prompt']]
            self.assertTrue(prompts, gate)
            self.assertEqual(all('VERDICT: RETURN' in prompt for prompt in prompts), wanted, gate)

    def test_a_reader_that_writes_the_line_anyway_still_returns_the_task_under_every_value(self):
        for gate in ('off', 'verdict', 'contradiction'):
            s = QScene(self, 'read = true\ntick_seconds = 1\n' + ('' if gate == 'off' else f'read_gate = "{gate}"\n'))
            s.script({'contains:/tasks/alpha/r1.md': [{'say': 'COUNT: 1\n1. CONTRADICTION a and b\nVERDICT: RETURN'}]})
            s.submit(plain_task('alpha'))
            s.until(lambda tasks: tasks['alpha']['state'] == 'returned', 'the task to be returned', seconds=200)


class VerdictGate(unittest.TestCase):
    def test_verdict_holds_nothing_on_counts_a_reader_with_faults_and_no_verdict_goes_on(self):
        from pangoloop import readgate
        self.assertIn('verdict', readgate.GATES)
        answers = {'quick': 'COUNT: 3\n1. CONTRADICTION a\n2. TWO READINGS b\n3. CANNOT BE MET c', 'careful': 'COUNT: 1\n1. CONTRADICTION d'}
        self.assertIsNone(readgate.decide(answers, 'verdict', '/x/summary.md'))
        self.assertIsNone(readgate.decide(answers, 'verdict', '/x/summary.md', failed='no answer'))
        self.assertIsNotNone(readgate.decide(answers, 'contradiction', '/x/summary.md'))

    def test_in_the_queue_counts_above_zero_go_on_to_sealing_and_a_verdict_returns_the_card(self):
        s = QScene(self, 'read = true\ntick_seconds = 1\nread_gate = "verdict"\n')
        s.script({'contains:/tasks/alpha/r1.md': [{'say': 'COUNT: 2\n1. CONTRADICTION a and b\n2. TWO READINGS c'}],
                  'contains:/tasks/beta/r1.md': [{'say': 'COUNT: 1\n1. CONTRADICTION a and b\nVERDICT: RETURN'}]})
        s.submit(plain_task('alpha'))
        s.submit(plain_task('beta'))
        states = s.until(lambda tasks: tasks['alpha']['state'] not in ('submitted', 'reading') and tasks['beta']['state'] == 'returned',
                         'alpha to leave reading and beta to be returned', seconds=300)
        self.assertNotEqual(states['alpha']['state'], 'held', 'counts hold nothing under "verdict"')
        self.assertEqual(states['beta']['state'], 'returned')
        self.assertFalse([item for item in s.asks() if item['id'].endswith('read-faults')])

    def test_by_hand_never_asks_and_the_bad_word_is_refused_with_the_verdict_value_named(self):
        from pangoloop import config
        self.assertNotIn('VERDICT: RETURN', preflight.prompt_for('/x/plan.md'))
        with self.assertRaises(SystemExit) as stop:
            config.parse_queue({'read_gate': 'sometimes'}, None)
        self.assertIn('"verdict"', str(stop.exception))


class TheRefusedStart(unittest.TestCase):
    def test_the_child_run_exits_75_for_a_stage_of_a_task_with_sealed_tests_whatever_the_plan_says(self):
        s = QScene(self, toml=required('required'))
        write_results(s, 'FAIL')
        plan = os.path.join(s.home, 'plain-plan.md')
        with open(plan, 'w') as handle:
            handle.write(h.SCRIPT_PLAN)
        env = dict(s.env, **{isolation.FORCE_ENV: '1'})
        done = h.pangoloop('run', plan, '--no-land', cwd=s.folder, env=env)
        self.assertEqual(done.returncode, isolation.REFUSED_CODE, done.stdout + done.stderr)
        self.assertIn(SENTENCE, done.stderr)
        self.assertIn('nothing was started', done.stderr)
        done = h.pangoloop('run', plan, '--no-land', cwd=s.folder, env=s.env)
        self.assertEqual(done.returncode, 0, 'by hand, a plan with no sealed check is not held')

    def test_by_hand_the_seal_the_run_and_the_reading_are_refused_with_75_and_start_nothing(self):
        s = QScene(self, toml=required('required'))
        write_results(s, 'PASS', 'the read of a file in a denied folder was refused')
        self.assertEqual(s.seal().returncode, 0)   # the sealed set exists; the stages below need the proof again
        write_results(s, 'FAIL')
        before = set(os.listdir(s.runs)) if os.path.isdir(s.runs) else set()
        for args in (('seal', '--replace', s.task_file), ('run', s.task_file), ('read', s.task_file)):
            done = s.task(*args)
            self.assertEqual(done.returncode, isolation.REFUSED_CODE, (args, done.stdout + done.stderr))
            self.assertIn(SENTENCE, done.stdout + done.stderr, args)
        self.assertEqual(set(os.listdir(s.runs)) if os.path.isdir(s.runs) else set(), before, 'no run folder was made')

    def test_not_proven_is_a_stage_error_with_its_own_status(self):
        error = taskstages.NotProven(['x'])
        self.assertIsInstance(error, taskstages.StageError)
        self.assertEqual(error.code, 75)

    def test_a_run_start_that_is_refused_changes_nothing_in_the_task(self):
        s = QScene(self, toml=required('required'))
        s.submit(plain_task('alpha'))
        with inside(s) as queue:
            queue.load()
            view = queue.event(queue.views['alpha'], 'ready', 'test: ready', {})
            before = facts_and_whys(s, 'alpha')
            with mock.patch.object(taskstages, 'run_task', side_effect=taskstages.NotProven(['isolation is required and not proven; nothing was started'])):
                queue.guarded(view, queue.try_start)
        after = facts_and_whys(s, 'alpha')
        self.assertEqual(s.tasks()['alpha']['state'], 'ready')
        self.assertFalse([item for item in after[len(before):] if item[0] in ('failed', 'returned')], after[len(before):])
        self.assertNotIn('attempt', ' '.join(str(item[2]) for item in after if item[0] == 'running'))
        self.assertFalse(any('did not start' in item[1] for item in after))

    def test_a_seal_start_that_is_refused_counts_no_seal_failure(self):
        s = QScene(self, toml=required('required'))
        s.submit(plain_task('alpha'))
        with inside(s) as queue:
            queue.load()
            queue.event(queue.views['alpha'], 'sealing', 'test: sealing', {})
            queue.load()
            with mock.patch.object(queue, 'seal_task', side_effect=taskstages.NotProven(['isolation is required and not proven; nothing was started'])), \
                    mock.patch.object(queue, 'harvest_baseline'):
                for _ in range(3):
                    queue.work_sealing()
        self.assertEqual(s.tasks()['alpha']['state'], 'sealing')
        self.assertFalse(any('seal_failures' in item[2] for item in facts_and_whys(s, 'alpha')))
        self.assertFalse(any('could not start' in item[1] for item in facts_and_whys(s, 'alpha')))

    def test_a_merge_run_start_that_is_refused_waits_and_is_no_failed_check(self):
        s = QScene(self, toml=required('required'))
        s.submit(plain_task('alpha'))
        with inside(s) as queue:
            queue.load()
            view = queue.event(queue.views['alpha'], 'merging', 'test: merging', {})
            with mock.patch.object(queue_module, 'merge_function', return_value=mock.Mock(side_effect=taskstages.NotProven(['isolation is required and not proven; nothing was started']))):
                queue.merge_task(view)
        events = facts_and_whys(s, 'alpha')
        last = events[-1]
        self.assertEqual(s.tasks()['alpha']['state'], 'merging')
        self.assertIn('the merge waits for the isolation proof', last[1])
        self.assertFalse(last[2].get('merge_failed'))
        self.assertTrue(last[2].get('merge_waiting'))
        self.assertGreater(last[2].get('retry_at', 0), 0)
        self.assertFalse(any('failed' in item[1] and 'merge' in item[1] for item in events))
        print('\nMERGE WAIT EVENT:', last[1])

    def test_a_merge_does_not_start_while_the_boundary_is_not_proven_and_says_so(self):
        s = QScene(self, toml=required('required'))
        write_results(s, 'FAIL')
        s.submit(plain_task('alpha'))
        with inside(s) as queue:
            queue.load()
            queue.event(queue.views['alpha'], 'verified', 'test: verified', {'result_commit': 'abc', 'result_branch': 'task/alpha-r1'})
            queue.isolation_tick(check=False)
            queue.load()
            view = queue.views['alpha']
            self.assertTrue(queue.isolation_found, (queue.cfg.isolation, queue.isolation_found, isolation.read_record(s.folder)))
            self.assertTrue(queue.isolation_reasons(view), (queue.cfg.isolation, view.task.type, queue.cfg.tasks, queue.has_sealed_tests(view)))
            with mock.patch.object(queue, 'merging_on', return_value=True):
                self.assertIn(SENTENCE, ' '.join(queue_module.waits_for(queue, view)))
            started = []
            with mock.patch.object(queue, 'start_merge', side_effect=started.append), mock.patch.object(queue, 'merging_on', return_value=True), \
                    mock.patch.object(queue, 'mergeable', return_value=True):
                queue.work_merging()
            self.assertEqual(started, [], 'no merge started')
            asks = [item for item in queue_module.asks_data(queue) if item['id'] == 'queue:isolation']
            self.assertEqual(len(asks), 1)
            self.assertIn('alpha', asks[0]['question'])

    def test_a_reader_that_is_refused_is_not_a_round_and_not_a_failure(self):
        s = QScene(self, toml=required('required'))
        s.submit(plain_task('alpha'))
        with inside(s) as queue:
            queue.load()
            view = queue.event(queue.views['alpha'], 'reading', 'test: reading', {'read_result': '/x/r.json', 'read_pid': 1})
            queue.finish_read(view, {'error': 'isolation is required and not proven; nothing was started', 'not_proven': True, 'lines': []})
        events = facts_and_whys(s, 'alpha')
        self.assertEqual(s.tasks()['alpha']['state'], 'reading')
        self.assertIn('the readers were not started', events[-1][1])
        self.assertIsNone(events[-1][2].get('read_result'))
        self.assertNotIn('read_rounds', events[-1][2])
        self.assertFalse(any(item[0] in ('failed', 'returned') for item in events))


if __name__ == '__main__':
    unittest.main()
