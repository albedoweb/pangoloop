"""`queue rule <id> --accept-missed --reason ...` (December 5, 2026): the owner accepts the whole result of an experiment whose outcome is missed.
The merge is then the ordinary one (not report-only), the outcome stays missed everywhere, and the refusals say what the task is. The merge
stage is a stand-in that logs its calls; the verified states are written into the events files by hand (no run is made)."""
import json
import os
import subprocess
import sys
import time
import unittest

import support
import test_task_stages as ts
from pangoloop import queue
from test_queue import QScene, plain_task, STANDIN

REASON = 'the change speeds up\n  search although the target was missed'
TIDY = 'the change speeds up search although the target was missed'


class AcceptMissed(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        support.quiet_resource_warnings()
        s = cls.s = QScene(ts.Hold(cls.addClassCleanup), 'read = false\nmerge = "auto"\nmerge_retry_seconds = 1\ntick_seconds = 1\n')
        cls.log = os.path.join(s.home, 'merge.log')
        script = os.path.join(s.home, 'merge.json')
        with open(script, 'w') as handle:
            json.dump({}, handle)
        s.env = dict(s.env, STANDIN_LOG=cls.log, STANDIN_MERGE=script)
        for name, kind, outcome in (('am1', 'experiment', 'missed'), ('am2', 'experiment', 'missed'), ('am3', 'experiment', 'met'),
                                    ('am4', 'code', None), ('am5', 'experiment', None)):
            s.ok('submit', s.write_task(f'{name}.md', plain_task(name)))
            cls.verify(name, kind, outcome)

    @classmethod
    def verify(cls, name, kind, outcome):
        events = cls.s.events(name)
        base = events[-1]['t']
        facts = {'attempt': 1, 'run': f'task-{name}-r1', 'result_commit': 'c0ffee' * 6 + '0000', 'result_branch': f'task/{name}-r1', 'type': kind,
                 'outcome': outcome}
        lines = []
        for number, state in enumerate(('sealing', 'ready', 'running', 'verified'), 1):
            lines.append(json.dumps({'seq': len(events) + number, 'at': '2026-12-05T00:00:00Z', 't': round(base + number * 0.01, 3), 'id': name, 'revision': 1,
                                     'state': state, 'who': 'dispatcher', 'why': 'x', 'facts': facts if state in ('running', 'verified') else {}}))
        with open(os.path.join(cls.s.queue_dir, 'tasks', name, 'events.jsonl'), 'a') as handle:
            handle.write('\n'.join(lines) + '\n')

    def until_done(self, name):
        """Ticks through the stand-in of the merge stage (the queue's real one would look for a run that was never made)."""
        end = time.time() + 300
        while time.time() < end:
            done = subprocess.run([sys.executable, STANDIN, 'queue', 'serve', '--once'], cwd=self.s.folder, env=self.s.env, capture_output=True, text=True, timeout=600)
            assert done.returncode == 0, done.stdout + done.stderr
            tasks = self.s.tasks()
            if tasks[name]['state'] == 'done':
                return tasks
            time.sleep(0.4)
        raise AssertionError(f'{name} not done: ' + self.s.dump(self.s.st()))

    def rule(self, name, *args):
        return self.s.q('rule', name, '--accept-missed', *args)

    def calls(self, name):
        if not os.path.exists(self.log):
            return []
        return [item for item in (json.loads(line) for line in open(self.log).read().splitlines()) if item['task'] == name]

    def refusal(self, name, *args):
        done = self.rule(name, *args)
        print(f'REFUSED {name}:', (done.stderr.strip() or done.stdout.strip()))
        self.assertNotEqual(done.returncode, 0, done.stdout + done.stderr)
        return done.stderr + done.stdout

    def test_the_ask_names_the_four_ways(self):
        ask = next(a for a in self.s.asks() if a['id'] == 'am1:missed')['question']
        print('ASK:', ask)
        self.assertIn('merge the report only (`queue answer am1:missed --text ...`)', ask)
        self.assertIn('accept the whole result (`queue rule am1 --accept-missed --reason ...`)', ask)
        self.assertIn('`queue return am1', ask)
        self.assertIn('`queue cancel am1', ask)

    def test_zz_the_whole_path_from_the_ruling_to_done(self):
        s = self.s
        self.assertIn('needs --reason', self.refusal('am1'))
        done = self.rule('am1', '--reason', REASON)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        print('RULED:', done.stdout.strip())
        self.assertIn('the outcome is missed; the whole result is accepted by', done.stdout)
        self.assertIn(TIDY, done.stdout)
        item = s.tasks()['am1']
        self.assertEqual((item['state'], item['outcome']), ('verified', 'missed'))
        self.assertEqual(item['accepted_missed']['reason'], TIDY)
        status = s.ok('status').stdout
        line = next(row for row in status.splitlines() if row.strip().startswith('am1 '))
        print('STATUS:', line)
        self.assertIn('verified (missed, accepted)', line)
        self.assertIn('outcome missed; the whole result accepted by', status)
        self.assertNotIn('am1:missed', [a['id'] for a in s.asks()])
        tasks = self.until_done('am1')
        self.assertEqual(tasks['am1']['outcome'], 'missed')
        self.assertEqual([(c['code'], c['report_only'], c.get('accept_missed')) for c in self.calls('am1')], [(0, False, TIDY)])
        ledger = json.loads(s.ok('ledger', '--json').stdout)
        row = next(item for item in ledger['tasks'] if item['id'] == 'am1')
        self.assertEqual((row['outcome'], row['experiment_outcome']), ('done', 'missed'))
        self.assertEqual(row['accepted_missed']['reason'], TIDY)
        self.assertIn('was accepted already', self.refusal('am1', '--reason', 'once more'))

    def test_zz_a_report_only_judgement_cannot_be_turned_into_an_acceptance(self):
        s = self.s
        s.ok('answer', 'am2:missed', '--text', 'keep the report')
        text = self.refusal('am2', '--reason', 'changed my mind')
        self.assertIn('the report of am2 was already merged by the answer of', text)
        self.assertIn('its change is on the branch task/am2-r1: submit it as a task of its own', text)
        self.until_done('am2')
        self.assertEqual([(c['report_only'], 'accept_missed' in c) for c in self.calls('am2')], [(True, False)])
        self.assertIn('the report of am2 was already merged', self.refusal('am2', '--reason', 'and now'))

    def test_a_met_experiment_a_code_task_and_one_without_an_outcome_are_refused_each_in_its_own_words(self):
        met = self.refusal('am3', '--reason', 'x')
        code = self.refusal('am4', '--reason', 'x')
        none = self.refusal('am5', '--reason', 'x')
        self.assertIn('has the outcome met: it needs no acceptance', met)
        self.assertIn('is a code task', code)
        self.assertIn('has no outcome', none)
        self.assertEqual(len({met, code, none}), 3)

    def test_the_acceptance_is_dropped_with_the_result_at_a_new_attempt(self):
        self.assertIn('accepted_missed', queue.RESET_RESULT)
        self.assertIsNone(queue.RESET_RESULT['accepted_missed'])
