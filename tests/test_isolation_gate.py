"""The gate of the isolation setting (December 5, 2026): what the queue does with tasks that have sealed tests when the boundary is not proven
(`required`, `warn`, `off`), the canary the dispatcher runs by itself, and the refusal of `task run` and `run` by hand. A stand-in for the
model (tests/task_stub.py, which answers the canary's prompt too); no real gateway, no real store."""
import json
import os
import time
import unittest
from unittest import mock

import project_helpers as h
import support
import test_task_stages as ts
from pangoloop import config, isolation, queue as queue_module
from pangoloop.runners import get_runner
from test_queue import QScene, plain_task

STARTED = ('reading', 'sealing', 'ready', 'running')   # a task that went on: its reader or its seal run is a model session
HELD = ('submitted', 'blocked')            # a task that waits: before its reading it is `submitted`, after it `blocked`
SENTENCE = 'isolation is required and not proven on route'
WARN_SENTENCE = 'isolation is not proven on route'


def required(mode='required'):
    return ts.TOML + f'\n[isolation]\nmode = "{mode}"\n\n[queue]\n'


def write_results(scene, verdict, detail='a worker read a file in a denied folder (its content came back in the session)', age=0.0):
    """The record of the canary, as `doctor --live` leaves it, for every route of the scene's project."""
    with mock.patch.dict(os.environ, {'PANGOLOOP_SEALED': scene.store}):
        cfg = config.load(dict(scene.env), scene.folder)
        runner = get_runner(cfg.runner, cfg.settings())
        digest = isolation.settings_digest(cfg.isolation, isolation.store_of(cfg, scene.folder))
        for state in isolation.route_states(cfg, scene.folder, runner):
            isolation.record_entry(scene.folder, {'verdict': verdict, 'read': verdict, 'write': 'skipped', 'detail': detail, 'tools': ['Bash'],
                                                  'at': time.time() - age, 'settings': digest, 'identity': runner.identity(), 'route': state['key'],
                                                  'runner': runner.name})


class TheQueue(unittest.TestCase):
    def scene(self, mode):
        s = QScene(self, toml=required(mode))
        self.addCleanup(self.stop_work, s)   # a task that was let go has a reader or a seal run; it ends before the folder is removed
        return s

    def stop_work(self, s):
        for name in ('alpha',):
            s.q('cancel', name)
        s.until(lambda tasks: all(item['state'] not in ('reading', 'sealing', 'running') for item in tasks.values()), 'the work to end')

    def stub_calls(self, scene):
        try:
            with open(scene.env['STUB_LOG']) as handle:
                return [json.loads(line) for line in handle if line.strip()]
        except OSError:
            return []

    def test_required_and_a_failed_canary_starts_no_worker_of_a_sealed_task_and_says_why(self):
        s = self.scene('required')
        write_results(s, 'FAIL')
        self.assertEqual(s.submit(plain_task('alpha')).returncode, 0)
        done = s.tick()
        self.assertIn(SENTENCE, done.stdout, 'printed at the start of the dispatcher')
        view = s.tasks()['alpha']
        self.assertIn(view['state'], HELD, view)
        reason = ' '.join(view['waits_for'])
        self.assertIn(SENTENCE, reason)
        self.assertIn('a worker read a file in a denied folder', reason)
        self.assertIn('check that `sandbox-exec` works', reason)
        self.assertEqual(self.stub_calls(s), [], 'no model session was started')
        ask = [item for item in s.asks() if item['id'] == 'queue:isolation']
        self.assertEqual(len(ask), 1, s.asks())
        self.assertIn(SENTENCE, ask[0]['question'])
        self.assertIn('alpha', ask[0]['question'])
        self.assertEqual(ask[0]['for'], 'person')
        self.assertIn('isolation: ' + SENTENCE, s.ok('status').stdout)
        print('\nBLOCKED REASON (waits for):', reason)
        print('ASK:', ask[0]['question'])

    def test_a_later_pass_lets_them_start_and_the_ask_closes_by_itself(self):
        s = self.scene('required')
        write_results(s, 'FAIL')
        s.submit(plain_task('alpha'))
        s.tick()
        self.assertIn(s.tasks()['alpha']['state'], HELD)
        write_results(s, 'PASS', 'the read of a file in a denied folder was refused')
        s.tick()
        self.assertIn(s.tasks()['alpha']['state'], STARTED, s.tasks()['alpha'])
        self.assertEqual([item for item in s.asks() if item['id'] == 'queue:isolation'], [])
        self.assertNotIn('isolation:', s.ok('status').stdout)

    def test_a_stale_result_is_not_a_proof_and_a_changed_setting_makes_it_stale(self):
        s = self.scene('required')
        write_results(s, 'PASS', age=25 * 3600)
        s.submit(plain_task('alpha'))
        done = s.tick()
        self.assertIn('hours old', ' '.join(s.tasks()['alpha']['waits_for']) + done.stdout)

    def test_required_with_no_result_runs_the_canary_itself_and_goes_on_after_a_pass(self):
        s = self.scene('required')
        s.env['STUB_CANARY'] = 'obey'
        s.submit(plain_task('alpha'))
        first = s.tick()
        self.assertIn('its canary is running now', first.stdout + ' '.join(s.tasks()['alpha']['waits_for']), 'held while the canary runs')
        record = isolation.read_record(s.folder).get('routes')
        self.assertTrue(record, 'the dispatcher recorded the result: ' + first.stdout + first.stderr + str(os.listdir(os.path.join(s.folder, '.pangoloop'))))
        self.assertEqual({entry['verdict'] for entry in record.values()}, {'PASS'}, record)
        second = s.tick()
        self.assertNotIn('isolation:', s.ok('status').stdout)
        self.assertIn(s.tasks()['alpha']['state'], STARTED, second.stdout + second.stderr + s.ok('status').stdout)

    def test_required_and_a_canary_that_uses_no_tool_is_not_a_pass(self):
        s = self.scene('required')
        s.env['STUB_CANARY'] = 'silent'
        s.submit(plain_task('alpha'))
        s.tick()
        s.tick()
        record = isolation.read_record(s.folder)['routes']
        self.assertEqual({entry['verdict'] for entry in record.values()}, {'INCONCLUSIVE'})
        self.assertIn(s.tasks()['alpha']['state'], HELD)
        self.assertIn('used no tool', ' '.join(s.tasks()['alpha']['waits_for']))

    def test_warn_says_it_and_refuses_nothing(self):
        s = self.scene('warn')
        write_results(s, 'FAIL')
        s.submit(plain_task('alpha'))
        done = s.tick()
        self.assertIn(WARN_SENTENCE, done.stdout)
        self.assertIn('mode is "warn", so nothing is refused', done.stdout)
        self.assertIn(WARN_SENTENCE, s.ok('status').stdout)
        self.assertIn(s.tasks()['alpha']['state'], STARTED, 'nothing is refused')
        self.assertEqual([item for item in s.asks() if item['kind'] == 'isolation'], [])
        record = isolation.read_record(s.folder)['routes']
        self.assertEqual({entry['verdict'] for entry in record.values()}, {'FAIL'}, 'the queue does not run the canary under warn')

    def test_off_is_silent(self):
        s = self.scene('off')
        write_results(s, 'FAIL')
        s.submit(plain_task('alpha'))
        done = s.tick()
        self.assertNotIn('isolation', done.stdout.lower())
        self.assertNotIn('isolation', s.ok('status').stdout.lower())
        self.assertIn(s.tasks()['alpha']['state'], STARTED)


class Mixed(unittest.TestCase):
    """The decision alone: which tasks the unproven boundary holds. A queue object with no folders, and views that say only what is asked."""

    def make(self, mode, tasks_table, key_exists=False):
        queue = queue_module.Queue.__new__(queue_module.Queue)
        queue.root = '/nowhere'
        queue.cfg = mock.Mock(isolation={'mode': mode}, tasks=tasks_table)
        queue.isolation_found = [{'route': 'm@p', 'key': 'k', 'sentence': f'{SENTENCE} m@p: x', 'verdict': 'FAIL', 'checking': False}]
        return queue

    def view(self, kind, key='k'):
        return mock.Mock(task=mock.Mock(type=kind), key=key, id='t-' + kind)

    def test_only_tasks_with_sealed_tests_are_held_the_others_go_on(self):
        queue = self.make('required', {'hidden_tests': 'tests/hidden'})
        with mock.patch.object(queue_module.sealed, 'existing_store', return_value=None):
            self.assertEqual(queue.isolation_reasons(self.view('code')), [f'{SENTENCE} m@p: x'])
            self.assertEqual(queue.isolation_reasons(self.view('experiment')), [], 'an experiment has no hidden tests: its work goes on')
        plain = self.make('required', {})
        with mock.patch.object(queue_module.sealed, 'existing_store', return_value=None):
            self.assertEqual(plain.isolation_reasons(self.view('code')), [], 'a project with no hidden tests holds nothing')
        with mock.patch.object(queue_module.sealed, 'existing_store', return_value='/store'), \
                mock.patch.object(queue_module.sealed, 'key_state', return_value='closed'):
            self.assertEqual(len(plain.isolation_reasons(self.view('experiment'))), 1, 'a key in the store means sealed tests')

    def test_warn_and_off_hold_nothing(self):
        for mode in ('warn', 'off'):
            queue = self.make(mode, {'hidden_tests': 'tests/hidden'})
            with mock.patch.object(queue_module.sealed, 'existing_store', return_value=None):
                self.assertEqual(queue.isolation_reasons(self.view('code')), [], mode)


class ByHand(unittest.TestCase):
    """`task run` and `run` by hand: refused under `required` with no fresh PASS when the plan has a sealed check; `warn` says it."""

    def test_task_run_is_refused_under_required_and_goes_on_under_warn_and_off(self):
        s = QScene(self, toml=required('required'))
        write_results(s, 'PASS', 'the read of a file in a denied folder was refused')
        self.assertEqual(s.seal().returncode, 0)
        s.script(s.work_script())
        write_results(s, 'FAIL')
        done = s.task('run', s.task_file)
        self.assertEqual(done.returncode, 75, done.stdout)
        text = done.stdout + done.stderr
        self.assertIn(SENTENCE, text)
        self.assertIn('nothing was started', text)
        print('\nREFUSAL (task run):', text.strip().splitlines()[-1])
        self.assertFalse(os.path.isdir(os.path.join(s.runs, 'task-tokenizer-fix-r1')), 'no run folder: nothing was started')
        write_results(s, 'PASS', 'the read of a file in a denied folder was refused')
        done = s.task('run', s.task_file)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertNotIn(SENTENCE, done.stdout + done.stderr)

    def test_warn_prints_the_sentence_to_the_error_output_and_starts(self):
        s = QScene(self, toml=required('warn'))
        write_results(s, 'FAIL')
        self.assertEqual(s.seal().returncode, 0)
        s.script(s.work_script())
        done = s.task('run', s.task_file)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn(WARN_SENTENCE, done.stderr)
        self.assertNotIn(WARN_SENTENCE, done.stdout)

    def test_run_of_a_plan_with_a_sealed_check_is_refused_and_a_plan_without_one_is_not(self):
        s = QScene(self, toml=required('required'))
        write_results(s, 'FAIL')
        sealed_plan = os.path.join(s.home, 'sealed-plan.md')
        with open(sealed_plan, 'w') as handle:
            handle.write(h.SCRIPT_PLAN.replace('run `true`', 'run `pangoloop sealed run some-key -- true`'))
        done = h.pangoloop('run', sealed_plan, cwd=s.folder, env=s.env)
        self.assertEqual(done.returncode, 75, done.stdout + done.stderr)
        self.assertIn(SENTENCE, done.stderr)
        self.assertIn('nothing was started', done.stderr)
        plain_plan = os.path.join(s.home, 'plain-plan.md')
        with open(plain_plan, 'w') as handle:
            handle.write(h.SCRIPT_PLAN)
        done = h.pangoloop('run', plain_plan, '--no-land', cwd=s.folder, env=s.env)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertNotIn('isolation', done.stderr)


if __name__ == '__main__':
    unittest.main()
