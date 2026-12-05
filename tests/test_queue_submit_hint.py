"""`queue submit` of a card whose id the queue holds (December 5, 2026): the refusal says the queue's revision and state, the card's
revision and the way on (`queue return` or `queue cancel` first), and never asks for a revision one too high. A task that ended
(returned, failed, cancelled) is followed by a higher revision without a word, as before. One project, a task id for each case; the states
a dispatcher leaves are written into the events file by hand, `submitted` and `returned` come from the real commands."""
import json
import os
import unittest

import support
import test_task_stages as ts
from test_queue import QScene, plain_task


class SubmitHint(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        support.quiet_resource_warnings()
        cls.s = QScene(ts.Hold(cls.addClassCleanup), 'read = false\ntick_seconds = 1\n')

    def hold_in_queue(self, id, revision, state):
        folder = os.path.join(self.s.queue_dir, 'tasks', id)
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, 'events.jsonl'), 'a') as handle:
            handle.write(json.dumps({'seq': 1, 'at': '2026-12-01T00:00:00Z', 't': 1.0, 'id': id, 'revision': revision, 'state': state,
                                     'who': 'test', 'why': 'test', 'facts': {}}) + '\n')

    def test_a_higher_card_over_a_task_that_has_not_ended_is_told_to_return_it_first_and_is_not_asked_for_revision_plus_one(self):
        s = self.s
        for state in ('submitted', 'blocked', 'ready', 'running', 'verified'):
            id = f'hint-{state}'
            self.hold_in_queue(id, 3, state)
            done = s.submit(plain_task(id, 4))
            self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
            if state == 'blocked':
                print('\nSUBMIT higher over blocked:', done.stderr.strip())
            self.assertIn('already used', done.stderr)
            self.assertIn(f'holds revision 3 in the state {state}', done.stderr)
            self.assertIn('the card is revision 4', done.stderr)
            self.assertIn(f'`pangoloop queue return {id} --reason <why>`', done.stderr)
            self.assertIn(f'`pangoloop queue cancel {id}`', done.stderr)
            self.assertNotIn('revision: 5', done.stderr, 'no revision one too high')
            self.assertNotIn('revision: 4', done.stderr, 'the card is high enough already')
            self.assertIn('revision 4 is high enough', done.stderr)

    def test_an_equal_or_lower_card_is_told_what_revision_to_write_after_the_return(self):
        s = self.s
        for revision in (3, 2):
            id = f'hint-low-{revision}'
            self.hold_in_queue(id, 3, 'ready')
            done = s.submit(plain_task(id, revision))
            self.assertEqual(done.returncode, 2)
            if revision == 3:
                print('\nSUBMIT equal over ready:', done.stderr.strip())
            self.assertIn('holds revision 3 in the state ready', done.stderr)
            self.assertIn(f'the card is revision {revision}', done.stderr)
            self.assertIn(f'`pangoloop queue return {id}', done.stderr)
            self.assertIn('then write `revision: 4` (or more)', done.stderr)

    def test_a_task_that_is_done_is_not_started_again_under_its_id(self):
        self.hold_in_queue('hint-done', 3, 'done')
        done = self.s.submit(plain_task('hint-done', 4))
        self.assertEqual(done.returncode, 2)
        print('\nSUBMIT over done:', done.stderr.strip())
        self.assertIn('holds revision 3 in the state done', done.stderr)
        self.assertIn('choose another id', done.stderr)
        self.assertNotIn('queue return', done.stderr)

    def test_the_way_the_refusal_names_works_and_a_task_that_ended_takes_the_higher_revision_as_before(self):
        s = self.s
        self.assertEqual(s.submit(plain_task('hint-real', 3)).returncode, 0)
        refused = s.submit(plain_task('hint-real', 4), 'hint-real-4.md')
        self.assertEqual(refused.returncode, 2)
        self.assertIn('holds revision 3 in the state submitted', refused.stderr)
        self.assertEqual(s.q('return', 'hint-real', '--reason', 'the card changed').returncode, 0)
        again = s.submit(plain_task('hint-real', 4), 'hint-real-4.md')
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        for state in ('failed', 'cancelled'):
            id = f'hint-{state}'
            self.hold_in_queue(id, 3, state)
            self.assertEqual(s.submit(plain_task(id, 4)).returncode, 0, state)
        low = s.submit(plain_task('hint-real', 4), 'hint-real-4b.md')   # revision 4 is now in the queue, submitted
        self.assertEqual(low.returncode, 2)
        self.assertIn('holds revision 4 in the state submitted', low.stderr)

    def test_an_ended_task_with_a_card_that_is_not_higher_keeps_its_sentence_and_gains_the_facts(self):
        self.hold_in_queue('hint-ret', 3, 'returned')
        done = self.s.submit(plain_task('hint-ret', 3))
        self.assertEqual(done.returncode, 2)
        print('\nSUBMIT equal over returned:', done.stderr.strip())
        self.assertIn('is returned at revision 3 and the card is revision 3', done.stderr)
        self.assertIn('`revision: 4` (or more)', done.stderr)


if __name__ == '__main__':
    unittest.main()
