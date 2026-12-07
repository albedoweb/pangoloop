"""The run's time limit counts working time: the seconds in which every unfinished node waits for the answer to a request are
not counted (and are reported as `waited_seconds`); a second at which any node works is counted whatever the others do.

The stub runner only. The waits are real seconds (a request is answered N seconds after it was made), and every assertion is
made on the times the engine recorded, never on what the test slept."""
import io
import json
import os
import sqlite3
import subprocess
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import helpers  # noqa: E402
import support  # noqa: E402
import test_report as tr  # noqa: E402
from pangoloop import report, taskstages  # noqa: E402
from pangoloop import requests as rq  # noqa: E402

WAIT = 3.0       # seconds between a request and its answer
LIMIT = '2'      # larger than the work alone, smaller than the work plus the wait


def setUpModule():
    support.quiet_resource_warnings()


def answered_run(test, name, nodes, behavior, limit=LIMIT, wait=WAIT, extra_env=None):
    """Starts the run, answers its first request `wait` seconds after it was made, and waits for the end."""
    s = tr.Scene(test, *nodes, behavior=behavior)
    s.env['PANGOLOOP_RUN_SECONDS'] = limit
    s.env.update(extra_env or {})
    process = s.start(name)
    s.wait_for(os.path.join(s.folder(name), 'human', 'a-1.json'))
    time.sleep(wait)
    for _ in range(100):
        if rq.open_requests(s.folder(name)):
            break
        time.sleep(0.05)
    test.assertEqual(rq.cmd_answer(s.folder(name), 'a-1', 'the blue one', by='coordinator', err=io.StringIO()), 0)
    code, output = s.finish(process)
    return s, code, output


class Waiting(unittest.TestCase):
    def test_a_run_that_waits_alone_is_not_stopped_and_reports_the_wait(self):
        s, code, output = answered_run(self, 'w1', (helpers.node_text('a'),), {'a': ['ask-coordinator', 'ok']})
        self.assertEqual(code, 0, output)
        data = s.report('w1')
        self.assertEqual(data['verdict'], 'verified')
        ask = data['requests'][0]
        self.assertGreaterEqual(ask['waited_seconds'], WAIT - 0.5, 'the request waited for its answer')
        self.assertGreaterEqual(data['wall_seconds'], ask['waited_seconds'])
        self.assertGreaterEqual(data['waited_seconds'], ask['waited_seconds'] - 1.0)
        # the wall time is read from whole-second stamps, the waited time from the engine's clock: they agree to a second
        self.assertLessEqual(data['waited_seconds'], data['wall_seconds'] + 1.0)
        self.assertEqual(data['working_seconds'], round(max(0.0, data['wall_seconds'] - data['waited_seconds']), 1))
        self.assertLess(data['working_seconds'], float(LIMIT), 'the work alone is under the limit, the wall time is not')
        self.assertGreater(data['wall_seconds'], float(LIMIT))
        state = json.load(open(os.path.join(s.folder('w1'), 'state.json')))
        self.assertEqual(state['limits']['run_seconds'], float(LIMIT))
        self.assertLess(state['limits']['run_seconds_used'], float(LIMIT))
        self.assertEqual(report.waited_seconds(state['segments'], 1.0, report.Gaps()), data['waited_seconds'])
        code, out, err = s.command('report', 'w1')
        self.assertIn('waiting for answers', out)
        code, out, err = s.command('status', 'w1', '--json')
        self.assertEqual(code, 0, err)
        self.assertAlmostEqual(json.loads(out)['waited_seconds'], data['waited_seconds'], delta=1.0)
        code, out, err = s.command('status', 'w1')
        self.assertIn("waiting for answers:", out)
        facts = {}
        lines = taskstages.time_and_cost_lines(s.folder('w1'), facts)
        self.assertRegex(lines[0], r'^time [\d.]+ s, of which [\d.]+ s waiting for answers \(the time limit does not count it\); limit 2 s')
        self.assertEqual((facts['waited_seconds'], facts['wall_seconds']), (data['waited_seconds'], data['wall_seconds']))
        code, out, err = s.command('db', 'sync', '--all')
        self.assertEqual(code, 0, err)
        conn = sqlite3.connect(os.path.join(s.runs, 'pangoloop.db'))
        row = conn.execute('SELECT wall_seconds, waited_seconds, working_seconds FROM v_runs').fetchone()
        conn.close()
        self.assertAlmostEqual(row[1], data['waited_seconds'], delta=0.2)
        self.assertAlmostEqual(row[0] - row[1], row[2], delta=1.0)

    def test_a_node_that_works_during_the_wait_makes_the_time_count(self):
        plan = (helpers.node_text('a'), helpers.node_text('b'))
        s, code, output = answered_run(self, 'w2', plan, {'a': ['ask-coordinator', 'ok'], 'b': ['delay:4.5']})
        self.assertEqual(code, 1, output)
        data = s.report('w2')
        self.assertEqual((data['verdict'], data['stop_reason']), ('not_verified', 'time limit'))
        self.assertLess(data['waited_seconds'], 1.0, 'a node worked during the whole wait: none of it is waited time')
        self.assertGreaterEqual(data['requests'][0]['waited_seconds'], WAIT - 0.5)
        states = {node['id']: node['state'] for node in data['nodes']}
        self.assertEqual(states['b'], 'accepted')
        self.assertNotEqual(states['a'], 'accepted')

    def test_a_resume_keeps_the_waited_seconds_of_its_earlier_segments(self):
        plan = (helpers.node_text('a'), helpers.node_text('c', deps='a'))
        # a wait twice the usual one: the check below keeps half of it as room for a loaded machine and still tells a counted wait
        s, code, output = answered_run(self, 'w3', plan, {'a': ['ask-coordinator', 'delay:3']}, wait=2 * WAIT)
        self.assertEqual(code, 1, output)   # a worked 3 s after the wait: the limit stops c, which has not started
        first = s.report('w3')
        self.assertEqual(first['stop_reason'], 'time limit')
        self.assertGreaterEqual(first['waited_seconds'], 2 * WAIT - 1.0)
        segments = json.load(open(os.path.join(s.folder('w3'), 'state.json')))['segments']
        self.assertEqual(len(segments), 1)
        waited_before = segments[0]['waited_seconds']
        s.env['PANGOLOOP_RUN_SECONDS'] = '100'
        process = subprocess.Popen([sys.executable, tr.DRIVER, s.plan, s.repo, 'w3', '--resume'],
                                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                                 env=support.clean_environment(**s.env), cwd=support.ROOT, start_new_session=True)
        s.processes.append(process)
        code, output = s.finish(process)
        self.assertEqual(code, 0, output)
        data = s.report('w3')
        segments = json.load(open(os.path.join(s.folder('w3'), 'state.json')))['segments']
        self.assertEqual(len(segments), 2)
        self.assertEqual(segments[0]['waited_seconds'], waited_before)
        self.assertEqual(data['waited_seconds'], round(sum(item['waited_seconds'] for item in segments), 1))
        self.assertGreaterEqual(data['waited_seconds'], waited_before)
        state = json.load(open(os.path.join(s.folder('w3'), 'state.json')))
        # the working seconds the resume counts against its limit leave the earlier segment's wait out
        self.assertLess(state['limits']['run_seconds_used'], data['wall_seconds'] - waited_before / 2)
        self.assertLess(state['limits']['run_seconds_used'], data['wall_seconds'], 'not the wall time, which holds the wait')

    def test_an_engine_that_did_not_measure_it_leaves_the_field_null_and_named(self):
        s, code, output = answered_run(self, 'w4', (helpers.node_text('a'),), {'a': ['ask-coordinator', 'ok']}, limit='100', wait=0.2)
        self.assertEqual(code, 0, output)
        path = os.path.join(s.folder('w4'), 'state.json')
        state = json.load(open(path))
        for segment in state['segments']:
            segment.pop('waited_seconds', None)
        json.dump(state, open(path, 'w'))
        data = s.report('w4')
        self.assertIsNone(data['waited_seconds'])
        self.assertIsNone(data['working_seconds'])
        self.assertTrue([line for line in data['missing'] if line.startswith('waited_seconds')])

    def test_the_limit_on_waiting_itself_is_the_other_setting_and_still_works(self):
        # SG_HUMAN_WAIT_SECONDS bounds one request's wait, whatever run_seconds says
        s = tr.Scene(self, helpers.node_text('a'), behavior={'a': ['ask-coordinator', 'ok']})
        s.env.update(PANGOLOOP_RUN_SECONDS='1000', SG_HUMAN_WAIT_SECONDS='1', PANGOLOOP_COORDINATOR_WAIT_SECONDS='0')
        code, output = s.finish(s.start('w5'))
        self.assertEqual(code, 1, output)
        self.assertEqual(s.report('w5')['verdict'], 'no_answer_from_human')


if __name__ == '__main__':
    unittest.main()
