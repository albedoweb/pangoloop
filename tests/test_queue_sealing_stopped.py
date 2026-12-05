"""A task whose seal run ended without sealing while the queue was paused or draining (December 5, 2026). The state arises: the run's end is taken in
(the folder is removed, `seal_failures` counted) even under a pause, and the task stays `sealing` with no run, because nothing new starts until the
pause ends. The other tasks are told the truth already (`the queue is paused`: the pause is looked at before the places); the line of the sealing task
itself was empty, and now says that its seal run is not going, why, and that it starts again. At the next pass after `unpause` the seal run starts again
without a person."""
import os
import unittest

import support
import test_task_stages as ts
from test_queue import QScene, plain_hidden, plain_task


class Stopped(unittest.TestCase):
    def scene(self):
        support.quiet_resource_warnings()
        s = QScene(ts.Hold(self.addCleanup), 'read = false\nmax_sealing = 1\ntick_seconds = 1\n')
        # the seal worker writes no test file: the run ends not verified, nothing is sealed
        s.script({'seal-s1-r1:hidden-tests': [{'sleep': 2, 'say': 'nothing to seal'}], 'seal-s2-r1:hidden-tests': [{'sleep': 100}]})
        s.submit(plain_task('s1'))
        s.submit(plain_task('s2'))
        s.until(lambda t: t['s1']['state'] == 'sealing' and os.path.isdir(os.path.join(s.runs, 'seal-s1-r1')), 'the seal run of s1 started')
        return s

    def ended_under(self, s, command):
        s.ok(command)
        s.until(lambda t: any('the seal run ended without sealing' in str(e['why']) for e in s.events('s1')), 'the end of the seal run taken in', seconds=240)
        return s.tasks()

    def test_a_pause_leaves_the_task_sealing_without_a_run_and_every_line_says_why_and_the_seal_starts_again_at_the_next_pass(self):
        s = self.scene()
        found = self.ended_under(s, 'pause')
        print('\nS1:', found['s1']['state'], found['s1']['waits_for'])
        print('S2:', found['s2']['state'], found['s2']['waits_for'])
        self.assertEqual(found['s1']['state'], 'sealing')
        self.assertFalse(os.path.isdir(os.path.join(s.runs, 'seal-s1-r1')), 'the ended run is gone: no seal is going')
        self.assertEqual(found['s1']['waits_for'], ['its seal run ended without sealing and is not going: the queue is paused; it starts again when that is over'])
        self.assertEqual(found['s2']['waits_for'], ['the queue is paused'], 'the others are not told that places are taken')
        self.assertEqual(s.st()['sealing'], 1, 'the place of s1 is still its own')
        s.ok('unpause')
        s.until(lambda t: os.path.isdir(os.path.join(s.runs, 'seal-s1-r1')) or t['s1']['state'] != 'sealing', 'the seal run started again')
        self.assertTrue(os.path.isdir(os.path.join(s.runs, 'seal-s1-r1')), 'a new seal run of s1 was made by the dispatcher, nobody asked for it')
        text = ' | '.join(str(e['why']) for e in s.events('s1'))
        print('EVENTS:', text[-420:])
        self.assertIn('the seal run ended without sealing', text)
        self.assertIn('; once more', text)
        self.assertIn('sealing: the run seal-s1-r1 started', text)
        s.ok('cancel', 's1')   # its run is stopped, so that the folder can go
        s.ok('cancel', 's2')

    def test_a_drain_says_it_is_draining(self):
        s = self.scene()
        found = self.ended_under(s, 'drain')
        print('\nS1 (drain):', found['s1']['waits_for'])
        self.assertEqual(found['s1']['waits_for'], ['its seal run ended without sealing and is not going: the queue is draining; it starts again when that is over'])
        self.assertEqual(found['s2']['waits_for'], ['the queue is paused'], 'a drain is a pause: the one sentence stays')


if __name__ == '__main__':
    unittest.main()
