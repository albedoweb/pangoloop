"""The identity of a Hermes gateway (pangoloop/runners/hermes.py): read from the gateway's pid file, with `hermes gateway status` and `ps` as
the fallback, and kept for a short time inside one process. A scratch HERMES_HOME and a fake `hermes` script that logs every call; no real
gateway is asked."""
import json
import os
import subprocess
import sys
import time
import unittest
from unittest import mock

import support
from pangoloop.runners import hermes
from pangoloop.runners.hermes import HermesRunner

FAKE = '''#!{python}
import os, sys, time
with open(os.environ['FAKE_LOG'], 'a') as handle:
    handle.write(' '.join(sys.argv[1:]) + '\\n')
time.sleep(float(os.environ.get('FAKE_SLEEP', '0')))
if sys.argv[1:3] == ['gateway', 'status']:
    print('Gateway is running (PID: ' + os.environ.get('FAKE_GATEWAY_PID', '4242') + ')')
'''


class Identity(unittest.TestCase):
    def setUp(self):
        self.home = support.temp_dir(self)
        self.hermes_home = os.path.join(self.home, 'hermes-home')
        os.makedirs(self.hermes_home)
        self.bin = os.path.join(self.home, 'bin')
        os.makedirs(self.bin)
        self.log = os.path.join(self.home, 'calls.log')
        script = os.path.join(self.bin, 'hermes')
        with open(script, 'w') as handle:
            handle.write(FAKE.format(python=sys.executable))
        os.chmod(script, 0o755)
        patch = mock.patch.dict(os.environ, {'HERMES_HOME': self.hermes_home, 'PATH': self.bin + os.pathsep + os.environ['PATH'],
                                             'FAKE_LOG': self.log, 'FAKE_GATEWAY_PID': str(os.getpid())})
        patch.start()
        self.addCleanup(patch.stop)
        hermes.IDENTITY_CACHE.clear()
        self.addCleanup(hermes.IDENTITY_CACHE.clear)
        self.runner = HermesRunner.__new__(HermesRunner)

    def pid_file(self, text):
        with open(os.path.join(self.hermes_home, 'gateway.pid'), 'w') as handle:
            handle.write(text if isinstance(text, str) else json.dumps(text))

    def calls(self):
        try:
            with open(self.log) as handle:
                return handle.read().splitlines()
        except OSError:
            return []

    def test_a_pid_file_with_a_live_process_is_the_identity_and_hermes_is_not_called(self):
        self.pid_file({'pid': os.getpid(), 'kind': 'hermes-gateway', 'start_time': 1234567, 'argv': ['x'], 'hermes_home': 'y'})
        self.assertEqual(self.runner.identity(), {'gateway_pid': os.getpid(), 'gateway_started': '1234567'})
        self.assertEqual(self.calls(), [])

    def test_a_gone_process_a_wrong_kind_garbage_and_a_missing_file_fall_back_to_the_command(self):
        gone = subprocess.Popen([sys.executable, '-c', 'pass'])
        gone.wait()
        cases = [{'pid': gone.pid, 'kind': 'hermes-gateway', 'start_time': 1}, {'pid': os.getpid(), 'kind': 'something-else', 'start_time': 1},
                 'not json at all', '[1, 2]', {'pid': 'seven', 'kind': 'hermes-gateway', 'start_time': 1}, {'pid': True, 'kind': 'hermes-gateway', 'start_time': 1},
                 {'kind': 'hermes-gateway'}, None]
        for case in cases:
            hermes.IDENTITY_CACHE.clear()
            if case is None:
                os.remove(os.path.join(self.hermes_home, 'gateway.pid'))
            else:
                self.pid_file(case)
            before = len(self.calls())
            found = self.runner.identity()
            self.assertEqual(len(self.calls()), before + 1, ('the command was asked', case))
            self.assertEqual(found['gateway_pid'], os.getpid(), case)

    def test_the_answer_is_kept_for_thirty_seconds_and_fresh_asks_again(self):
        self.assertIsNotNone(self.runner.identity())
        self.assertEqual(len(self.calls()), 1)
        self.runner.identity()
        self.assertEqual(len(self.calls()), 1, 'kept inside this process')
        self.runner.identity(fresh=True)
        self.assertEqual(len(self.calls()), 2)
        stamp, value = hermes.IDENTITY_CACHE[self.hermes_home]
        hermes.IDENTITY_CACHE[self.hermes_home] = (stamp - 31, value)
        self.runner.identity()
        self.assertEqual(len(self.calls()), 3, 'asked again after the time')

    def test_no_pid_file_and_no_hermes_command_is_none(self):
        with mock.patch.dict(os.environ, {'PATH': '/usr/bin:/bin'}):
            self.assertIsNone(self.runner.identity())


if __name__ == '__main__':
    unittest.main()
