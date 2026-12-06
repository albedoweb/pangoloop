"""`queue rule <id> --amend-test --reason ...` and the drop of the last sealed test (December 6, 2026), with the stand-in model and a store of the test's own.

A hidden test that contradicts the card cannot be settled inside a run: the coder and the manager may not read it. The ruling says what the test must do
instead; the engine runs a re-seal run (a writer of the hidden-test role, then a reader), and on PASS replaces the sealed set and the hidden node runs again.
  af  a failed task: the amendment passes, the same run goes on, the review runs, the task is verified
  aw  a task that waits on a request of its run: the request is answered by the ruling, the run goes on
  ar  the reader says FAIL: the set stays, the ask stays open; a second ruling passes
  dl  the only sealed test is dropped: `unsealed by ruling`, the review runs, the run is verified
  do  one of two tests is dropped: unchanged (a final run, no `unsealed`)
The coder's, the repair worker's and the request's prompts never hold the text of a sealed test."""
import concurrent.futures
import json
import os
import unittest

import support
import test_task_stages as ts
from test_queue import QScene, plain_task, plain_hidden, WORK, WRONG_HIDDEN

MARK = 'test_criterion_9_amended_marker'
FIXED_HIDDEN = f"import unittest\n\n\nclass Fixed(unittest.TestCase):\n    def {MARK}(self):\n        self.assertEqual(1, 1)\n"
REASON = 'test_criterion_9 asserts that 1 equals 2; it must hold when 1 equals 1'


def stub_calls(s):
    path = os.path.join(s.home, 'task-stub.log')
    with open(path) as handle:
        return [json.loads(line) for line in handle if line.strip()]


def calls_of(s, run_prefix):
    return [call for call in stub_calls(s) if str(call.get('run') or '').startswith(run_prefix)]


def failed_scene(name, tests, script, queue_toml='read = false\nmax_running = 2\n'):
    s = QScene(ts.Hold(unittest.addModuleCleanup), queue_toml)
    s.preseal(plain_task(name), tests)
    s.script(script)
    s.submit(plain_task(name))
    return s


def scenario_failed():
    """af: a failed task, the amendment passes."""
    name = 'af'
    tests = {'test_hidden.py': plain_hidden('src/af/'), 'test_wrong.py': WRONG_HIDDEN}
    s = failed_scene(name, tests, {'task-af-r1:work': [WORK('src/af/')], 'task-af-r1:hidden-fix1': ['nothing'],
                                   'reseal-af-r1-1:amend-tests': [{'write': {'tests/hidden/test_wrong.py': FIXED_HIDDEN}}]})
    out = {'s': s}
    s.until(lambda t: t[name]['state'] == 'failed', 'af failed')
    out['ask_before'] = [item['question'] for item in s.asks() if item['kind'] == 'failed']
    out['no_reason'] = s.q('rule', name, '--amend-test')
    out['rule'] = s.q('rule', name, '--amend-test', '--reason', REASON)
    out['tasks'] = s.until(lambda t: t[name]['state'] in ('verified', 'done'), 'af verified')
    out['events'] = s.events(name)
    out['manifest'] = s.manifest('af-r1')
    out['status'] = s.ok('status').stdout
    out['status_json'] = [item for item in s.st()['tasks'] if item['id'] == name][0]
    out['runs'] = s.run_names()
    out['calls'] = stub_calls(s)
    out['ledger'] = s.ok('ledger').stdout
    return out


def scenario_waiting():
    """aw: the repair worker asks the coordinator; the ruling answers it."""
    name = 'aw'
    tests = {'test_hidden.py': plain_hidden('src/aw/'), 'test_wrong.py': WRONG_HIDDEN}
    s = failed_scene(name, tests, {'task-aw-r1:work': [WORK('src/aw/')],
                                   'task-aw-r1:hidden-fix1': [{'say': 'NEEDS COORDINATOR: test_criterion_9 in the output contradicts criterion 1; what must it check?'}, 'nothing'],
                                   'reseal-aw-r1-1:amend-tests': [{'write': {'tests/hidden/test_wrong.py': FIXED_HIDDEN}}]},
                     'read = false\nmax_running = 2\nask_wait_hours = 0.0006\n')
    out = {'s': s}
    s.until(lambda t: t[name]['state'] == 'waiting', 'aw waiting')
    out['asks'] = [item for item in s.asks() if item['kind'] == 'request']
    out['rule'] = s.q('rule', name, '--amend-test', '--reason', REASON)
    out['tasks'] = s.until(lambda t: t[name]['state'] in ('verified', 'done'), 'aw verified')
    out['events'] = s.events(name)
    out['manifest'] = s.manifest('aw-r1')
    out['calls'] = stub_calls(s)
    return out


def scenario_reader_fails():
    """ar: the reader says FAIL for the first ruling, PASS for the second."""
    name = 'ar'
    tests = {'test_hidden.py': plain_hidden('src/ar/'), 'test_wrong.py': WRONG_HIDDEN}
    fix = {'write': {'tests/hidden/test_wrong.py': FIXED_HIDDEN}}
    s = failed_scene(name, tests, {'task-ar-r1:work': [WORK('src/ar/')], 'task-ar-r1:hidden-fix1': ['nothing'],
                                   'reseal-ar-r1-1:amend-tests': [fix], 'reseal-ar-r1-1:read-amended': ['changes'],
                                   'reseal-ar-r1-2:amend-tests': [fix], 'reseal-ar-r1-2:read-amended': ['pass']})
    out = {'s': s}
    s.until(lambda t: t[name]['state'] == 'failed', 'ar failed')
    out['first'] = s.q('rule', name, '--amend-test', '--reason', REASON)
    out['after_first'] = s.st()['tasks']
    out['after_first'] = [item for item in out['after_first'] if item['id'] == name][0]
    out['manifest_first'] = s.manifest('ar-r1')
    out['asks_after_first'] = [item['id'] for item in s.asks()]
    out['events_first'] = s.events(name)
    out['second'] = s.q('rule', name, '--amend-test', '--reason', REASON + ', say it again')
    out['tasks'] = s.until(lambda t: t[name]['state'] in ('verified', 'done'), 'ar verified')
    out['manifest'] = s.manifest('ar-r1')
    out['events'] = s.events(name)
    return out


def scenario_drop_last():
    """dl: the only sealed test is dropped."""
    name = 'dl'
    s = failed_scene(name, {'test_wrong.py': WRONG_HIDDEN}, {'task-dl-r1:work': [WORK('src/dl/')], 'task-dl-r1:hidden-fix1': ['nothing']})
    out = {'s': s}
    s.until(lambda t: t[name]['state'] == 'failed', 'dl failed')
    out['reviews_before'] = len([call for call in calls_of(s, 'task-dl-r1') if call.get('node') == 'review'])
    out['rule'] = s.q('rule', name, '--drop-test', 'tests/hidden/test_wrong.py', '--reason', 'it asserts that 1 equals 2, and no other test is left')
    out['tasks'] = s.until(lambda t: t[name]['state'] in ('verified', 'done'), 'dl verified')
    out['events'] = s.events(name)
    out['manifest'] = s.manifest('dl-r1')
    out['status'] = s.ok('status').stdout
    out['status_json'] = [item for item in s.st()['tasks'] if item['id'] == name][0]
    out['runs'] = s.run_names()
    out['reviews_after'] = len([call for call in calls_of(s, 'task-dl-r1') if call.get('node') == 'review'])
    out['report'] = s.pangoloop('report', 'task-dl-r1').stdout
    out['report_json'] = json.loads(s.pangoloop('report', 'task-dl-r1', '--json').stdout)
    out['ledger'] = s.ok('ledger').stdout
    return out


def scenario_drop_one():
    """do: one of two tests is dropped; the final checks run again on the same result, as they always did."""
    name = 'do'
    tests = {'test_hidden.py': plain_hidden('src/do/'), 'test_wrong.py': WRONG_HIDDEN}
    s = failed_scene(name, tests, {'task-do-r1:work': [WORK('src/do/')], 'task-do-r1:hidden-fix1': ['nothing']})
    out = {'s': s}
    s.until(lambda t: t[name]['state'] == 'failed', 'do failed')
    out['rule'] = s.q('rule', name, '--drop-test', 'tests/hidden/test_wrong.py', '--reason', 'it asserts that 1 equals 2')
    out['tasks'] = s.until(lambda t: t[name]['state'] in ('verified', 'done'), 'do verified')
    out['events'] = s.events(name)
    out['manifest'] = s.manifest('do-r1')
    out['status_json'] = [item for item in s.st()['tasks'] if item['id'] == name][0]
    out['runs'] = s.run_names()
    return out


class AmendTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        support.quiet_resource_warnings()
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            jobs = {name: pool.submit(function) for name, function in (('af', scenario_failed), ('aw', scenario_waiting), ('ar', scenario_reader_fails),
                                                                       ('dl', scenario_drop_last), ('do', scenario_drop_one))}
            cls.out = {name: job.result() for name, job in jobs.items()}

    # ---- --amend-test on a failed task
    def test_the_ask_offers_the_ruling(self):
        self.assertIn('queue rule af --amend-test --reason', self.out['af']['ask_before'][0])

    def test_the_ruling_needs_a_reason(self):
        done = self.out['af']['no_reason']
        self.assertEqual(done.returncode, 1)
        self.assertIn('--amend-test needs --reason', done.stderr)

    def test_a_failed_task_goes_on_in_the_same_run_with_the_amended_set_and_is_verified(self):
        out = self.out['af']
        print('AMEND:', out['rule'].stdout.strip().replace('\n', ' | '))
        self.assertEqual(out['rule'].returncode, 0, out['rule'].stdout + out['rule'].stderr)
        self.assertIn('the reader said PASS', out['rule'].stdout)
        self.assertIn('failed -> running', out['rule'].stdout)
        self.assertIn('hidden node runs again', out['rule'].stdout)
        self.assertEqual(out['tasks']['af']['state'] in ('verified', 'done'), True)
        run_events = [event for event in out['events'] if event['state'] == 'running']
        self.assertEqual(run_events[-1]['facts']['run'], 'task-af-r1', 'the same run goes on; no final run was made')
        self.assertFalse([name for name in out['runs'] if name.startswith('final-')], out['runs'])
        self.assertTrue(any(call.get('node') == 'review' for call in calls_of_list(out['calls'], 'task-af-r1')), 'the review ran')

    def test_the_ruling_the_verdict_and_the_replacement_are_recorded(self):
        out = self.out['af']
        entry = [event for event in out['events'] if (event['facts'] or {}).get('amended_tests')][-1]['facts']['amended_tests'][-1]
        self.assertEqual((entry['by'], entry['verdict'], entry['reason'], entry['run']), (entry['by'], 'PASS', REASON, 'reseal-af-r1-1'))
        self.assertEqual(entry['files'], ['tests/hidden/test_wrong.py'])
        manifest = out['manifest']
        self.assertEqual(manifest['amended'][0]['reason'], REASON)
        self.assertEqual(manifest['amended'][0]['verdict'], 'PASS')
        self.assertEqual(manifest['replaced'][0]['files'], 2, 'the replace kept the two old files in the key')
        self.assertIn('hidden tests: amended by ruling', out['status'])
        self.assertEqual(out['status_json']['amended_tests'][0]['run'], 'reseal-af-r1-1')
        self.assertIn('amended by ruling', out['ledger'])

    def test_the_hidden_text_reaches_neither_the_coder_nor_the_repair_worker_nor_the_ruling(self):
        out = self.out['af']
        for call in out['calls']:
            run = str(call.get('run') or '')
            if run.startswith('reseal-'):
                continue
            prompt = call.get('prompt') or ''
            for word in ('class Wrong', 'class Fixed', MARK, 'assertEqual(1, 1)'):   # a failure's output may name a test, never hold its source
                self.assertNotIn(word, prompt, f'{run}:{call.get("node")} was given the text of a sealed test')
        writer = [call for call in out['calls'] if call.get('run') == 'reseal-af-r1-1' and call.get('node') == 'amend-tests'][0]
        self.assertIn(REASON, writer['prompt'], 'the writer is given the ruling')
        reader = [call for call in out['calls'] if call.get('run') == 'reseal-af-r1-1' and call.get('node') == 'read-amended'][0]
        self.assertIn(REASON, reader['prompt'], 'the reader is given the ruling')
        for text in (out['rule'].stdout, out['rule'].stderr, json.dumps(out['events']), out['status']):
            for word in ('class Wrong', 'class Fixed', MARK):
                self.assertNotIn(word, text)

    # ---- --amend-test on a waiting task
    def test_a_waiting_task_has_its_request_answered_by_the_ruling_and_the_run_goes_on(self):
        out = self.out['aw']
        print('AMEND WAITING:', out['rule'].stdout.strip().replace('\n', ' | '))
        self.assertEqual(len(out['asks']), 1)
        self.assertEqual(out['rule'].returncode, 0, out['rule'].stdout + out['rule'].stderr)
        self.assertIn('is answered by the ruling', out['rule'].stdout)
        self.assertIn('waiting -> running', out['rule'].stdout)
        self.assertEqual(out['manifest']['amended'][0]['verdict'], 'PASS')
        answered = [call for call in out['calls'] if call.get('run') == 'task-aw-r1' and 'ruled that a hidden test was wrong' in (call.get('prompt') or '')]
        self.assertTrue(answered, 'the node that asked was given the ruling')
        for call in out['calls']:
            if not str(call.get('run') or '').startswith('reseal-'):
                self.assertNotIn(MARK, call.get('prompt') or '')

    # ---- the reader says FAIL
    def test_a_reader_that_says_fail_keeps_the_set_and_the_ask_and_a_second_ruling_can_pass(self):
        out = self.out['ar']
        print('AMEND FAIL:', out['first'].stderr.strip().replace('\n', ' | ')[:400])
        self.assertEqual(out['first'].returncode, 1)
        self.assertIn('did not pass its reader', out['first'].stderr)
        self.assertEqual(out['after_first']['state'], 'failed')
        self.assertNotIn('amended', out['manifest_first'])
        self.assertNotIn('replaced', out['manifest_first'], 'the set was not replaced')
        self.assertIn('ar:failed', out['asks_after_first'])
        self.assertTrue([event for event in out['events_first'] if 'the reader said FAIL' in str(event['why'])])
        self.assertEqual(out['second'].returncode, 0, out['second'].stdout + out['second'].stderr)
        self.assertEqual(out['manifest']['amended'][0]['run'], 'reseal-ar-r1-2')
        self.assertIn(out['tasks']['ar']['state'], ('verified', 'done'))

    # ---- the last test dropped
    def test_dropping_the_only_sealed_test_unseals_the_hidden_node_and_the_review_runs(self):
        out = self.out['dl']
        print('DROP LAST:', out['rule'].stdout.strip().replace('\n', ' | '))
        self.assertEqual(out['rule'].returncode, 0, out['rule'].stdout + out['rule'].stderr)
        self.assertIn('unsealed by ruling', out['rule'].stdout)
        self.assertEqual(out['reviews_before'], 0, 'the run failed before its review')
        self.assertGreaterEqual(out['reviews_after'], 1, 'the review ran in the same run')
        self.assertFalse([name for name in out['runs'] if name.startswith('final-')], out['runs'])
        self.assertEqual([event for event in out['events'] if event['state'] == 'running'][-1]['facts']['run'], 'task-dl-r1')
        self.assertEqual(out['manifest']['unsealed']['file'], 'tests/hidden/test_wrong.py')
        self.assertEqual(out['manifest']['dropped'][0]['path'], 'tests/hidden/test_wrong.py')
        self.assertEqual(out['status_json']['unsealed_by_ruling']['file'], 'tests/hidden/test_wrong.py')
        self.assertIn('hidden tests: unsealed by ruling', out['status'])
        self.assertIn('unsealed by ruling', out['ledger'])

    def test_the_report_names_the_outcome_of_the_hidden_node(self):
        out = self.out['dl']
        nodes = {node['id']: node for node in out['report_json']['nodes']}
        self.assertEqual(nodes['hidden'].get('outcome'), 'unsealed by ruling')
        self.assertEqual(nodes['hidden']['state'], 'accepted')
        self.assertIn('outcome: unsealed by ruling', out['report'])
        self.assertNotIn('outcome', nodes['checks'])

    def test_dropping_one_of_two_tests_is_as_it_was(self):
        out = self.out['do']
        self.assertEqual(out['rule'].returncode, 0, out['rule'].stdout + out['rule'].stderr)
        self.assertNotIn('unsealed', out['rule'].stdout)
        self.assertIn('final-do-r1-1', out['runs'])
        self.assertNotIn('unsealed', out['manifest'])
        self.assertIsNone(out['status_json']['unsealed_by_ruling'])
        self.assertEqual(out['manifest']['dropped'][0]['path'], 'tests/hidden/test_wrong.py')


def calls_of_list(calls, run_prefix):
    return [call for call in calls if str(call.get('run') or '').startswith(run_prefix)]


if __name__ == '__main__':
    unittest.main()
