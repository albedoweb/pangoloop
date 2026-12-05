"""`pangoloop queue asks --wait [--timeout N] [--poll S]`: blocks until some ask is open anywhere in the queue (a request of a task's run, or an
ask of the dispatcher itself), prints what `queue asks` prints and exits 0; with `--timeout` it ends with exit 3 and one line. It only reads.

No dispatcher runs and no model: a task is submitted (state submitted), a run folder that carries its label and one open request stands
where a run would have made it, and the dispatcher's own ask is the one a paused queue holds (`pause.json`)."""
import json
import os
import re
import subprocess
import sys
import time
import unittest

import project_helpers as h
import support
import test_queue as tq
from pangoloop import resume


def setUpModule():
    support.quiet_resource_warnings()


class Wait(unittest.TestCase):
    def scene(self):
        s = tq.QScene(self)
        self.assertEqual(s.submit(tq.plain_task('wt')).returncode, 0)
        return s

    def make_request(self, s, name='task-wt-r1-run1'):
        """A run of the task `wt` that has one open request for the coordinator."""
        folder = support.make_run(s.runs, name, requests={'a-1': dict(support.request_info('a', 'which spelling?\nand why'), **{'for': 'coordinator'})})
        with open(os.path.join(folder, 'state.json'), 'w') as handle:
            json.dump({'version': resume.STATE_VERSION, 'labels': {'task': 'wt', 'stage': 'run'}}, handle)
        return folder

    def tree(self, s):
        found = {}
        for base, _, names in os.walk(s.queue_dir):
            for name in names:
                path = os.path.join(base, name)
                found[path] = (os.path.getsize(path), os.path.getmtime(path))
        return found

    def test_asks_that_are_already_open_return_at_once_and_nothing_is_written(self):
        s = self.scene()
        self.make_request(s)
        before = self.tree(s)
        began = time.time()
        done = s.q('asks', '--wait', '--timeout', '60')
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertLess(time.time() - began, 30)
        self.assertIn('task-wt-r1-run1:a-1', done.stdout)
        self.assertIn('which spelling?', done.stdout)
        self.assertEqual(self.tree(s), before, 'the queue is read and not written')
        same = s.q('asks')
        # each command prints "waited N s", counted from the ask's time up to the moment it ran: the two moments differ, so the number
        # is compared as a number of seconds that is not negative, and everything else must be equal
        waited = re.compile(r'waited (\S+)s')
        for text in (done.stdout, same.stdout):
            self.assertIsNotNone(waited.search(text), text)
            self.assertGreaterEqual(float(waited.search(text).group(1)), 0)
        self.assertEqual(waited.sub('waited <N>s', done.stdout), waited.sub('waited <N>s', same.stdout), 'it prints what `queue asks` prints')

    def test_an_ask_that_appears_after_the_command_started_ends_the_wait(self):
        s = self.scene()
        process = subprocess.Popen([sys.executable, '-m', 'pangoloop', 'queue', 'asks', '--wait', '--poll', '0.3', '--json'],
                                   cwd=s.folder, env=s.env,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            time.sleep(3.0)
            self.assertIsNone(process.poll(), 'no ask yet: still waiting')
            self.make_request(s)
            out, err = process.communicate(timeout=90)
        finally:
            if process.poll() is None:
                process.kill()
        self.assertEqual(process.returncode, 0, err)
        asks = json.loads(out)['asks']
        self.assertEqual([(a['id'], a['kind'], a['for'], a['task']) for a in asks], [('task-wt-r1-run1:a-1', 'request', 'coordinator', 'wt')])

    def test_the_timeout_ends_the_wait_with_exit_3_and_one_line(self):
        s = self.scene()
        began = time.time()
        done = s.q('asks', '--wait', '--timeout', '1.5', '--poll', '0.3')
        self.assertEqual(done.returncode, 3, done.stderr)
        self.assertLess(time.time() - began, 60)
        self.assertEqual(done.stdout.strip(), 'no ask appeared in 1.5 seconds')
        done = s.q('asks', '--wait', '--timeout', '1', '--poll', '0.3', '--json')
        self.assertEqual(done.returncode, 3)
        data = json.loads(done.stdout)
        self.assertEqual((data['asks'], data['timeout']), ([], True))

    def test_an_ask_of_the_dispatcher_itself_ends_the_wait(self):
        s = self.scene()
        os.makedirs(s.queue_dir, exist_ok=True)
        with open(os.path.join(s.queue_dir, 'pause.json'), 'w') as handle:
            json.dump({'at': '2026-12-04T10:00:00Z', 'kind': 'templates', 'ask': 'the project templates differ from the shipped ones'}, handle)
        done = s.q('asks', '--wait', '--timeout', '30', '--json')
        self.assertEqual(done.returncode, 0, done.stderr)
        asks = json.loads(done.stdout)['asks']
        self.assertEqual([(a['id'], a['kind'], a['for']) for a in asks], [('queue:templates', 'templates', 'main-agent')])

    def test_the_help_names_the_wait(self):
        done = h.pangoloop('queue', '--help', cwd=support.ROOT, env=h.environment())
        self.assertIn('asks --wait [--timeout N] [--poll S]', done.stdout)

    def test_the_loop_is_the_one_requests_wait_uses(self):
        from pangoloop import requests
        calls = []
        self.assertEqual(requests.poll_until(lambda: calls.append(1) or (7 if len(calls) == 3 else None), 0.01), 7)
        self.assertIsNone(requests.poll_until(lambda: None, 0.01, 0.1))


if __name__ == '__main__':
    unittest.main()
