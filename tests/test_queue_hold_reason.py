"""`queue hold <id> --reason "..."` (December 5, 2026): the reason goes into the event's facts (`reason`, and `hold_reason`, which `release` takes back), into the
event's sentence, into the command's answer and into `queue status` (the line, and `held_reason` of the task in the data of the page). Both forms: a
task held now, and a running one marked to be held when its run ends. A hold by hand never sets `reason_kind`. Without a reason nothing changes.
The states a dispatcher leaves are written into the events file by hand."""
import json
import os
import unittest

import support
import test_task_stages as ts
from pangoloop import queue
from test_queue import QScene, plain_task


class HoldReason(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        support.quiet_resource_warnings()
        cls.s = QScene(ts.Hold(cls.addClassCleanup), 'read = false\ntick_seconds = 1\n')

    def put(self, id, state, revision=1):
        folder = os.path.join(self.s.queue_dir, 'tasks', id)
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, f'r{revision}.md'), 'w') as handle:   # `queue status` reads the card of each task
            handle.write(plain_task(id, revision))
        with open(os.path.join(folder, 'events.jsonl'), 'a') as handle:
            handle.write(json.dumps({'seq': 1, 'at': '2026-12-01T00:00:00Z', 't': 1.0, 'id': id, 'revision': revision, 'state': state,
                                     'who': 'test', 'why': 'test', 'facts': {}}) + '\n')

    def item(self, id):
        return next(item for item in self.s.st()['tasks'] if item['id'] == id)

    def test_a_reason_on_a_ready_task_is_in_the_event_the_answer_and_the_status(self):
        s = self.s
        self.put('h-ready', 'ready')
        done = s.q('hold', 'h-ready', '--reason', 'the card names the wrong folder')
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        print('\nHOLD ANSWER:', done.stdout.strip())
        self.assertIn('h-ready: held (it was ready): the card names the wrong folder', done.stdout)
        event = s.events('h-ready')[-1]
        self.assertEqual((event['state'], event['facts']['was'], event['facts']['reason']), ('held', 'ready', 'the card names the wrong folder'))
        self.assertNotIn('reason_kind', event['facts'], 'a hold by hand is not the reading gate')
        self.assertEqual(self.item('h-ready')['held_reason'], 'the card names the wrong folder')
        text = s.ok('status').stdout
        line = next(line for line in text.splitlines() if 'h-ready' in line)
        print('STATUS LINE:', line.strip())
        self.assertIn('held', line)
        self.assertIn('held: the card names the wrong folder', line)
        released = s.q('release', 'h-ready')
        self.assertEqual(released.returncode, 0, released.stdout + released.stderr)
        self.assertIsNone(self.item('h-ready')['held_reason'], 'released: no reason is shown')

    def test_a_reason_on_a_running_task_is_kept_until_its_run_ends_held_and_release_takes_it_back(self):
        s = self.s
        self.put('h-run', 'running')
        done = s.q('hold', 'h-run', '--reason', 'wait for the other card')
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        print('HOLD RUNNING ANSWER:', done.stdout.strip())
        self.assertIn('it will be held when its run ends', done.stdout)
        self.assertIn('wait for the other card', done.stdout)
        event = s.events('h-run')[-1]
        self.assertEqual((event['state'], event['facts']['hold_at_end'], event['facts']['reason']), (None, True, 'wait for the other card'))
        self.assertEqual(self.item('h-run')['held_reason'], 'wait for the other card')
        self.assertIn('hold when the run ends: wait for the other card', s.ok('status').stdout)
        self.assertEqual(s.q('release', 'h-run').returncode, 0)
        self.assertIsNone(self.item('h-run')['held_reason'])
        # the run ends verified while the mark stands: the held event carries the reason
        self.put('h-end', 'running')
        s.ok('hold', 'h-end', '--reason', 'look at it first')
        view = queue.fold(queue.read_events.__globals__['parse_events'](open(os.path.join(s.queue_dir, 'tasks', 'h-end', 'events.jsonl')).read()))
        state, why, facts = queue.Queue.verified_or_held(None, view, 'verified', {})
        self.assertEqual((state, facts['reason'], facts['was']), ('held', 'look at it first', 'verified'))
        self.assertIn('held as asked while it ran: look at it first', why)
        self.assertNotIn('reason_kind', facts)

    def test_a_hold_without_a_reason_is_unchanged(self):
        s = self.s
        self.put('h-plain', 'ready')
        done = s.q('hold', 'h-plain')
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(done.stdout.strip().splitlines()[0], 'h-plain: held (it was ready)')
        event = s.events('h-plain')[-1]
        self.assertEqual((event['why'], event['facts']), ('held', {'was': 'ready'}))
        self.assertIsNone(self.item('h-plain')['held_reason'])
        self.put('h-plain-run', 'running')
        done = s.q('hold', 'h-plain-run')
        self.assertIn('it will be held when its run ends (`release h-plain-run` takes the mark back)', done.stdout)
        self.assertEqual(s.events('h-plain-run')[-1]['facts'], {'hold_at_end': True})

    def test_a_blank_reason_is_no_reason_and_a_task_that_cannot_be_held_is_refused_as_before(self):
        s = self.s
        self.put('h-blank', 'ready')
        self.assertEqual(s.q('hold', 'h-blank', '--reason', '   ').returncode, 0)
        self.assertEqual(s.events('h-blank')[-1]['facts'], {'was': 'ready'})
        self.put('h-done', 'done')
        refused = s.q('hold', 'h-done', '--reason', 'x')
        self.assertEqual(refused.returncode, 1)
        self.assertIn('a task can be held while it is', refused.stderr)


if __name__ == '__main__':
    unittest.main()
