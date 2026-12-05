"""The pause between two session starts of one engine process (`start_gap_seconds`): a lone start waits nothing, starts asked
at once are the gap apart, the limit is read like the others. The clock and the sleep are replaced: nothing here waits."""
import threading
import unittest
from unittest import mock

import support
from pangoloop import config, graph


class Gap(unittest.TestCase):
    def setUp(self):
        self.now = [100.0]
        self.slept = []
        def sleep(seconds):
            self.slept.append(seconds)
            self.now[0] += seconds
        for name, value in (('CLOCK', lambda: self.now[0]), ('SLEEP', sleep), ('START_GAP_SECONDS', 4.0)):
            patch = mock.patch.object(graph, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        patch = mock.patch.object(graph, 'LAST_START', [None])
        patch.start()
        self.addCleanup(patch.stop)

    def start(self, starts):
        """What `Run.launch` does around a start: under the lock, wait for the gap, start, note the time."""
        with graph.START_LOCK:
            waited = graph.wait_for_start_gap()
            starts.append(graph.CLOCK())
            graph.LAST_START[0] = graph.CLOCK()
        return waited

    def test_a_lone_start_does_not_wait(self):
        starts = []
        self.assertEqual(self.start(starts), 0.0)
        self.now[0] += 60   # a long time later
        self.assertEqual(self.start(starts), 0.0)
        self.assertEqual(self.slept, [])

    def test_a_start_waits_only_for_what_is_left_of_the_gap(self):
        starts = []
        self.start(starts)
        self.now[0] += 1.5
        self.assertEqual(self.start(starts), 2.5)
        self.assertEqual(starts, [100.0, 104.0])

    def test_three_starts_asked_at_once_are_the_gap_apart(self):
        starts = []
        threads = [threading.Thread(target=self.start, args=(starts,)) for _ in range(3)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
        self.assertEqual(sorted(starts), [100.0, 104.0, 108.0])
        self.assertEqual(self.slept, [4.0, 4.0])

    def test_a_gap_of_zero_never_sleeps(self):
        with mock.patch.object(graph, 'START_GAP_SECONDS', 0):
            starts = []
            for _ in range(3):
                self.start(starts)
        self.assertEqual(self.slept, [])


class Limit(unittest.TestCase):
    def test_default_environment_and_refusals(self):
        self.assertEqual(config.load({}, support.temp_dir(self)).limits['start_gap_seconds'], 4.0)
        self.assertEqual(config.load({'PANGOLOOP_START_GAP_SECONDS': '0'}, support.temp_dir(self)).limits['start_gap_seconds'], 0.0)
        self.assertEqual(config.load({'PANGOLOOP_START_GAP_SECONDS': '0.5'}, support.temp_dir(self)).limits['start_gap_seconds'], 0.5)
        for bad in ('-1', 'soon'):
            with self.assertRaises(SystemExit):
                config.load({'PANGOLOOP_START_GAP_SECONDS': bad}, support.temp_dir(self))


if __name__ == '__main__':
    unittest.main()
