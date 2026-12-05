"""`pangoloop requests retry` and `pangoloop queue retry`: the coordinator makes a node try again with a fresh worker instead of answering
its request. Nothing is answered, no ruling is made, the request and its text go into no prompt, and a node may be retried twice in a run.

Stand-in workers only. The runs are real engine processes (tests/report_driver.py), so that the command finds a live engine; the refusals
are tested on run folders made by hand."""
import io
import json
import os
import time
import unittest

import helpers
import support
import test_queue as tq
import test_report as tr
from pangoloop import requests as rq
from pangoloop import resume, view


def setUpModule():
    support.quiet_resource_warnings()


def scene(test, behavior, **env):
    s = tr.Scene(test, helpers.node_text('a'), behavior={'a': behavior})
    s.env.update(env)
    return s


def human(s, stem, name='r1'):
    return os.path.join(s.folder(name), 'human', stem)


def prompts(s):
    with open(os.path.join(s.stub, 'calls.jsonl')) as handle:
        return [json.loads(line)['prompt'] for line in handle if line.strip()]


def retry(s, stem, *extra, name='r1'):
    return s.command('requests', 'retry', name, stem, *extra)


class Retrying(unittest.TestCase):
    def one_retry(self, behavior, note=None):
        s = scene(self, behavior)
        process = s.start('r1')
        s.wait_for(human(s, 'a-1.json'))
        code, out, err = retry(s, 'a-1', *(['--note', note] if note else []))
        self.assertEqual(code, 0, out + err)
        self.assertIn('marked a-1 for a retry', out)
        done, output = s.finish(process)
        self.assertEqual(done, 0, output)
        return s

    def check_retried(self, s, asked_for, note):
        info = helpers.read_json(human(s, 'a-1.json'))
        self.assertEqual((info['state'], info['for'], info['retry_by']), ('retried', asked_for, 'coordinator'))
        self.assertTrue(info['retry_asked_at'] and info['retried_at'])
        self.assertEqual(info.get('retry_note'), note)
        self.assertNotIn('answered_at', info)
        self.assertFalse(os.path.exists(human(s, 'a-1.answer.txt')), 'nothing was answered')
        self.assertFalse(os.path.exists(os.path.join(s.folder('r1'), 'rulings.md')), 'no ruling was recorded')
        self.assertEqual(s.command('requests', 'rulings', 'r1')[1].strip(), '(no rulings)')
        result = helpers.read_json(os.path.join(s.folder('r1'), 'result.json'))
        self.assertEqual(result['verdict'], 'verified')
        self.assertEqual([(entry['k'], entry['state']) for entry in result['human']], [(1, 'retried')])
        first, second = prompts(s)
        self.assertNotIn('which one?', second, 'the retried request and its text are in no prompt')
        self.assertNotIn('Earlier in this node you asked', second)
        self.assertNotIn('Rulings made during this run', second)
        self.assertEqual(second, first, 'the fresh worker gets the usual prompt, nothing added')
        self.assertIn('Your folder of work is ', first, 'the prompt names the folder the node works in')
        # the readers
        code, out, err = s.command('requests', 'list', 'r1')
        self.assertEqual(code, 0, err)
        row = next(line for line in out.splitlines() if line.startswith('a-1'))
        self.assertIn('retried', row)
        self.assertEqual(rq.open_requests(s.folder('r1')), [])
        code, out, err = s.command('requests', 'list', '--all', '--runs', s.runs)
        self.assertEqual(out.strip(), '(no open requests)', 'a retried request is not an open one')
        code, out, err = s.command('requests', 'show', 'r1', 'a-1', '--json')
        shown = json.loads(out)
        self.assertEqual((shown['state'], shown['retry_by'], shown['retry_note']), ('retried', 'coordinator', note))
        self.assertTrue(shown['retry_asked_at'] and shown['retried_at'])
        code, out, err = s.command('requests', 'show', 'r1', 'a-1')
        self.assertIn('state retried', out)
        self.assertIn('nothing was answered', out)
        code, out, err = s.command('requests', 'wait', 'r1', '--quiet-seconds', '0')
        self.assertEqual(code, 3, 'the run is over and no request is open: ' + out)
        code, out, err = s.command('status', 'r1', '--json')
        self.assertEqual(json.loads(out)['requests'], [])

    def test_a_request_for_the_person_is_retried_and_the_second_worker_does_the_work(self):
        s = self.one_retry(['ask', 'ok'], note='the worker refused to work')
        self.check_retried(s, 'person', 'the worker refused to work')
        self.assertEqual(helpers.read_json(os.path.join(s.folder('r1'), 'result.json'))['nodes']['a'], 'accepted')

    def test_a_request_for_the_coordinator_is_retried_the_same_way(self):
        s = self.one_retry(['ask-coordinator', 'ok'])
        self.check_retried(s, 'coordinator', None)

    def test_a_retry_does_not_call_the_person_again_and_a_new_ask_is_a_new_request(self):
        s = scene(self, ['ask', 'ask', 'ok'])
        process = s.start('r1')
        s.wait_for(human(s, 'a-1.json'))
        self.assertEqual(retry(s, 'a-1')[0], 0)
        s.wait_for(human(s, 'a-2.json'))
        second = helpers.read_json(human(s, 'a-2.json'))
        self.assertEqual((second['state'], second['for'], 'retry_asked_at' in second), ('open', 'person', False))
        self.assertEqual(s.command('requests', 'answer', 'r1', 'a-2', '--by', 'person', '--text', 'the first one')[0], 0)
        self.assertEqual(s.finish(process)[0], 0)
        self.assertEqual([item['state'] for item in rq.load_requests(s.folder('r1'))], ['retried', 'answered'])

    def test_an_earlier_answered_request_is_still_in_the_prompt_after_a_later_retry(self):
        s = scene(self, ['ask-coordinator', 'ask', 'ok'])
        process = s.start('r1')
        s.wait_for(human(s, 'a-1.json'))
        self.assertEqual(s.command('requests', 'answer', 'r1', 'a-1', '--text', 'use the blue one')[0], 0)
        s.wait_for(human(s, 'a-2.json'))
        self.assertEqual(retry(s, 'a-2')[0], 0)
        self.assertEqual(s.finish(process)[0], 0)
        third = prompts(s)[2]
        self.assertIn('Earlier in this node you asked the coordinator', third)
        self.assertIn('<<<COORDINATOR\nuse the blue one\nCOORDINATOR>>>', third)
        self.assertNotIn('you asked a human', third, 'the retried request is not there')
        self.assertEqual(third.count('Earlier in this node you asked'), 1)
        self.assertEqual([item['state'] for item in rq.load_requests(s.folder('r1'))], ['answered', 'retried'])
        rulings = s.command('requests', 'rulings', 'r1')[1]
        self.assertIn('a-1', rulings)
        self.assertNotIn('a-2', rulings)

    def test_the_third_retry_of_a_node_is_refused_and_the_request_stays_open_for_the_person(self):
        s = scene(self, ['ask', 'ask', 'ask', 'ok'])
        process = s.start('r1')
        for number in (1, 2):
            s.wait_for(human(s, f'a-{number}.json'))
            self.assertEqual(retry(s, f'a-{number}')[0], 0)
        s.wait_for(human(s, 'a-3.json'))
        code, out, err = retry(s, 'a-3')
        self.assertEqual(code, 1, out + err)
        self.assertEqual(err.strip(), 'refused: node a was retried 2 times in this run (the limit is 2); the request stays open for the person')
        info = helpers.read_json(human(s, 'a-3.json'))
        self.assertEqual((info['state'], 'retry_asked_at' in info), ('open', False))
        self.assertEqual([item['id'] for item in rq.open_requests(s.folder('r1'))], ['a-3'])
        self.assertEqual(s.command('requests', 'answer', 'r1', 'a-3', '--by', 'person', '--text', 'go on')[0], 0)
        done, output = s.finish(process)
        self.assertEqual(done, 0, output)
        self.assertEqual([item['state'] for item in rq.load_requests(s.folder('r1'))], ['retried', 'retried', 'answered'])

    def test_the_limit_is_one_number_with_an_environment_override(self):
        s = scene(self, ['ask-coordinator', 'ask-coordinator', 'ok'], PANGOLOOP_REQUEST_RETRIES='1')
        process = s.start('r1')
        s.wait_for(human(s, 'a-1.json'))
        self.assertEqual(retry(s, 'a-1')[0], 0)
        s.wait_for(human(s, 'a-2.json'))
        code, out, err = retry(s, 'a-2')
        self.assertEqual(code, 1)
        self.assertIn('retried 1 time in this run (the limit is 1); the request stays open for the coordinator', err)
        self.assertEqual(s.command('requests', 'answer', 'r1', 'a-2', '--text', 'ok then')[0], 0)
        self.assertEqual(s.finish(process)[0], 0)

    def test_the_wait_before_a_retry_is_waited_time_not_working_time(self):
        s = scene(self, ['ask', 'ok'], PANGOLOOP_RUN_SECONDS='2')
        process = s.start('r1')
        s.wait_for(human(s, 'a-1.json'))
        time.sleep(3.0)
        self.assertEqual(retry(s, 'a-1')[0], 0)
        done, output = s.finish(process)
        self.assertEqual(done, 0, output)
        data = s.report('r1')
        self.assertEqual(data['verdict'], 'verified', 'the wait did not count against the run time limit')
        self.assertGreaterEqual(data['waited_seconds'], 2.0)
        self.assertLess(data['working_seconds'], 2.0)
        self.assertEqual([(ask['state'], ask['answered_at']) for ask in data['requests']], [('retried', None)])
        self.assertGreaterEqual(data['requests'][0]['waited_seconds'], 2.0, 'it waited until the retry')


class Refusals(unittest.TestCase):
    def fake(self, over=False, **extra):
        home = support.temp_dir(self)
        return support.make_run(home, 'fake', requests={'a-1': dict(support.request_info('a', 'which one?'), **extra)}, over=over)

    def retry(self, folder, stem='a-1'):
        err = io.StringIO()
        code = rq.cmd_retry(folder, stem, 'why', err=err, out=io.StringIO())
        return code, err.getvalue().strip()

    def alive(self, folder):
        with open(os.path.join(folder, resume.LOCK_FILE), 'w') as handle:
            json.dump({'pid': os.getpid()}, handle)

    def test_an_unknown_request_is_status_2(self):
        folder = self.fake()
        self.alive(folder)
        code, text = self.retry(folder, 'a-9')
        self.assertEqual(code, 2)
        self.assertIn('no such request: a-9', text)
        self.assertIn('requests: a-1', text)
        self.assertEqual(self.retry(folder, '../x')[0], 2)

    def test_an_answered_or_retried_request_is_not_open(self):
        folder = self.fake()
        self.alive(folder)
        with open(os.path.join(folder, 'human', 'a-1.answer.txt'), 'w') as handle:
            handle.write('blue')
        code, text = self.retry(folder)
        self.assertEqual(code, 1)
        self.assertIn('the request is not open', text)
        folder = self.fake(state='retried')
        self.alive(folder)
        code, text = self.retry(folder)
        self.assertEqual((code, 'state: retried' in text), (1, True))

    def test_a_run_that_is_over_is_refused(self):
        folder = self.fake(over=True)
        code, text = self.retry(folder)
        self.assertEqual(code, 1)
        self.assertIn('the run is over', text)

    def test_a_run_that_is_not_live_is_told_what_resume_does(self):
        folder = self.fake()
        code, text = self.retry(folder)
        self.assertEqual(code, 1)
        self.assertIn('the run is not live', text)
        self.assertIn('`pangoloop resume fake` closes the open request as superseded and gives the node a fresh worker', text)
        self.assertNotIn('retry_asked_at', helpers.read_json(os.path.join(folder, 'human', 'a-1.json')))

    def test_a_request_with_no_worker_and_a_double_mark_are_refused(self):
        folder = self.fake(worker=None)
        self.alive(folder)
        self.assertEqual(self.retry(folder)[0], 1)
        folder = self.fake(retry_asked_at='2026-12-05T10:00:00Z', retry_by='coordinator')
        self.alive(folder)
        code, text = self.retry(folder)
        self.assertEqual((code, 'already marked' in text), (1, True))

    def test_a_live_run_is_marked_and_nothing_else_changes(self):
        folder = self.fake()
        self.alive(folder)
        code, text = self.retry(folder)
        self.assertEqual((code, text), (0, ''))
        info = helpers.read_json(os.path.join(folder, 'human', 'a-1.json'))
        self.assertEqual((info['state'], info['retry_by'], info['retry_note']), ('open', 'coordinator', 'why'))
        self.assertTrue(info['retry_asked_at'])
        self.assertEqual(rq.retries_of(folder, 'a'), 1, 'a mark the engine has not closed yet counts')


class TheQueue(unittest.TestCase):
    def setUp(self):
        self.s = tq.QScene(self)
        self.assertEqual(self.s.submit(tq.plain_task('wt')).returncode, 0)
        folder = support.make_run(self.s.runs, 'task-wt-r1-run1',
                                  requests={'a-1': dict(support.request_info('a', 'which spelling?'), **{'for': 'coordinator'})})
        with open(os.path.join(folder, 'state.json'), 'w') as handle:
            json.dump({'version': resume.STATE_VERSION, 'labels': {'task': 'wt', 'stage': 'run'}}, handle)
        self.folder = folder

    def test_queue_retry_marks_the_request_of_a_tasks_live_run(self):
        with open(os.path.join(self.folder, resume.LOCK_FILE), 'w') as handle:
            json.dump({'pid': os.getpid()}, handle)
        done = self.s.q('retry', 'task-wt-r1-run1:a-1', '--note', 'the worker lost its way')
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn('marked a-1 for a retry', done.stdout)
        info = helpers.read_json(os.path.join(self.folder, 'human', 'a-1.json'))
        self.assertEqual((info['retry_by'], info['retry_note']), ('coordinator', 'the worker lost its way'))
        events = self.s.events('wt')
        self.assertIn('retried the request a-1 of task-wt-r1-run1: the worker lost its way', [event['why'] for event in events])
        self.assertEqual(self.s.q('retry', 'task-wt-r1-run1:a-1').returncode, 1, 'a second mark is refused')

    def test_queue_retry_of_a_run_that_is_not_live_says_what_resume_does(self):
        done = self.s.q('retry', 'task-wt-r1-run1:a-1')
        self.assertEqual(done.returncode, 1)
        self.assertIn('the run is not live', done.stderr)
        self.assertIn('pangoloop resume task-wt-r1-run1', done.stderr)

    def test_the_dispatchers_own_asks_and_bad_ids_are_refused_with_a_sentence(self):
        done = self.s.q('retry', 'wt:failed')
        self.assertEqual(done.returncode, 1)
        self.assertIn("the dispatcher's own ask", done.stderr)
        self.assertEqual(self.s.q('retry', 'queue:templates').returncode, 1)
        self.assertEqual(self.s.q('retry', 'nocolon').returncode, 2)
        done = self.s.q('retry', 'task-none-r1-run1:a-1')
        self.assertEqual(done.returncode, 1)
        self.assertIn('no run task-none-r1-run1', done.stderr)
        self.assertIn('retry <ask>', self.s.pangoloop('queue', '--help').stdout)

    def test_a_retried_request_is_no_longer_an_open_ask(self):
        info = helpers.read_json(os.path.join(self.folder, 'human', 'a-1.json'))
        self.assertEqual([ask['id'] for ask in self.s.asks()], ['task-wt-r1-run1:a-1'])
        info.update(state='retried', retry_asked_at='2026-12-05T10:00:00Z', retried_at='2026-12-05T10:00:02Z', retry_by='coordinator')
        with open(os.path.join(self.folder, 'human', 'a-1.json'), 'w') as handle:
            json.dump(info, handle)
        self.assertEqual(self.s.asks(), [])
        self.assertIn('(no open asks)', self.s.ok('asks').stdout)


class ThePage(unittest.TestCase):
    def test_the_page_data_and_text_know_a_retried_request(self):
        home = support.temp_dir(self)
        folder = support.make_run(home, 'fake', requests={'a-1': dict(
            support.request_info('a', 'which one?'), state='retried', retry_by='coordinator', retry_note='it refused to work',
            retry_asked_at='2026-12-05T10:00:00Z', retried_at='2026-12-05T10:00:02Z')})
        item = view.human_requests(folder)[0]
        self.assertEqual((item['state'], item['retry_by'], item['retry_note']), ('retried', 'coordinator', 'it refused to work'))
        self.assertGreater(item['retried_at'], 0)
        self.assertEqual(view.run_waits_for(folder), None, 'a retried request waits for nobody')
        self.assertIn("r.state === 'retried'", view.PAGE)
        self.assertIn('nothing was answered, and the node got a fresh worker', view.PAGE)


if __name__ == '__main__':
    unittest.main()
