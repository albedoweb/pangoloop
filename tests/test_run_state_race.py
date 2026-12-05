"""`status.run_state` when the engine writes its result and ends between the look at result.json and the look at the engine: the
run is verified, not "stopped without a result" (the queue's dispatcher resumed such a finished run)."""
import json
import os
import unittest
from unittest import mock

import support
from pangoloop import status


class Race(unittest.TestCase):
    def test_a_result_written_between_the_two_looks_is_seen(self):
        folder = support.temp_dir(self)
        def engine_alive(path):
            with open(os.path.join(path, 'result.json'), 'w') as handle:   # the engine finishes just now
                json.dump({'verdict': 'verified'}, handle)
            return False
        with mock.patch.object(status, 'engine_alive', engine_alive):
            facts = status.run_state(folder)
        self.assertEqual((facts['state'], facts['verdict']), ('verified', 'verified'))

    def test_no_result_and_no_engine_is_still_a_run_without_a_result(self):
        folder = support.temp_dir(self)
        os.utime(folder, (1, 1))
        with mock.patch.object(status, 'engine_alive', lambda path: False):
            facts = status.run_state(folder)
        self.assertIsNone(facts['result'])
        self.assertEqual(facts['state'], 'stopped')


if __name__ == '__main__':
    unittest.main()
