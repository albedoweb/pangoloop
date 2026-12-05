"""An experiment whose verified run was held back for hidden_seen=yes says its outcome first (December 5, 2026): the ask, the answer of
`queue rule --accept`, the event, and the second ask `<task>:missed` that follows. A code task is unchanged. The states a dispatcher leaves are
written into the events files by hand (the sentence of the failed event is the one `taskstages.hidden_seen_sentence` makes; the dispatcher's call
of it at the end of a run is not run here)."""
import json
import os
import unittest

import support
import test_task_stages as ts
from pangoloop import taskstages
from test_queue import QScene, plain_task

KINDS = '02-work: "sealed list" (act)'


class ExperimentSeen(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        support.quiet_resource_warnings()
        cls.s = QScene(ts.Hold(cls.addClassCleanup), 'read = false\ntick_seconds = 1\n')
        for name, kind, outcome in (('exm', 'experiment', 'missed'), ('exh', 'experiment', 'met'), ('cod', 'code', None)):
            cls.put(name, kind, outcome)

    @classmethod
    def put(cls, name, kind, outcome):
        s = cls.s
        folder = os.path.join(s.queue_dir, 'tasks', name)
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, 'r1.md'), 'w') as handle:
            handle.write(plain_task(name))
        base = {'attempt': 1, 'run': f'task-{name}-r1', 'type': kind}
        sentence = taskstages.hidden_seen_sentence(f'task-{name}-r1', KINDS, outcome if kind == 'experiment' else None)
        failed = dict(base, result_commit='c0ffee' * 6 + '0000', result_branch=f'task/{name}-r1', outcome=outcome, hidden_seen='yes',
                      reason_kind='hidden_seen', hidden_seen_text=KINDS, failed_run=f'task-{name}-r1')
        with open(os.path.join(folder, 'events.jsonl'), 'a') as handle:
            for number, (state, why, facts) in enumerate((('running', 'x', base), ('failed', sentence, failed)), 1):
                handle.write(json.dumps({'seq': number, 'at': '2026-12-03T00:00:00Z', 't': 1.0 + number, 'id': name, 'revision': 1, 'state': state,
                                         'who': 'dispatcher', 'why': why, 'facts': facts}) + '\n')

    def ask_of(self, name):
        return next(a for a in self.s.asks() if a['id'] == f'{name}:failed')['question']

    def test_the_ask_of_a_missed_experiment_says_the_outcome_first_and_what_accept_covers(self):
        text = self.ask_of('exm')
        print('\nMISSED ASK:', text)
        self.assertTrue(text.startswith('the run task-exm-r1 ended verified; outcome: missed (the measurement did not reach what the card asks); hidden_seen=yes ('), text)
        self.assertIn('a worker used the hidden tests', text)
        self.assertIn('`--accept` accepts the finding about the hidden tests only'.replace('`--accept`', '`queue rule exm --accept --reason ...`'), text)
        self.assertIn('the outcome is missed, and the ask `exm:missed` follows for the decision about the result', text)
        self.assertNotIn('lets it merge', text)

    def test_the_ask_of_a_met_experiment_says_met_and_has_no_missed_sentence(self):
        text = self.ask_of('exh')
        print('MET ASK:', text)
        self.assertIn('ended verified; outcome: met (the measurement reached what the card asks); hidden_seen=yes', text)
        self.assertNotIn('missed', text)
        self.assertIn('records that you accept the result and lets it merge', text)

    def test_the_ask_of_a_code_task_is_unchanged(self):
        text = self.ask_of('cod')
        print('CODE ASK:', text)
        self.assertIn('ended verified, but hidden_seen=yes (', text)
        self.assertNotIn('outcome', text)
        self.assertIn('records that you accept the result and lets it merge', text)

    def test_zz_accepting_the_missed_experiment_says_the_outcome_in_the_answer_and_the_event_and_opens_the_missed_ask(self):
        s = self.s
        done = s.q('rule', 'exm', '--accept', '--reason', 'I read the log; only a listing')
        print('ACCEPT ANSWER:', done.stdout.strip())
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertTrue(done.stdout.strip().endswith('the outcome of this experiment is missed: see the ask `exm:missed`'), done.stdout)
        event = [e for e in s.events('exm') if e['state'] == 'verified'][-1]
        print('EVENT:', event['why'])
        self.assertEqual(event['why'], 'accepted by ' + event['who'] + ' although hidden_seen=yes: I read the log; only a listing; outcome: missed')
        self.assertIn('exm:missed', [a['id'] for a in s.asks()])
        self.assertNotIn('exm:failed', [a['id'] for a in s.asks()])
        line = next(line for line in s.ok('status').stdout.splitlines() if line.strip().startswith('exm r1'))
        print('STATUS LINE:', line.strip())
        self.assertIn('verified (missed)', line)

    def test_zz_accepting_a_met_experiment_and_a_code_task_say_nothing_about_missed(self):
        s = self.s
        for name in ('exh', 'cod'):
            done = s.q('rule', name, '--accept', '--reason', 'fine')
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
            self.assertIn('it merges as any verified task', done.stdout)
            self.assertNotIn('missed', done.stdout)
            self.assertNotIn(f'{name}:missed', [a['id'] for a in s.asks()])
        event = [e for e in s.events('exh') if e['state'] == 'verified'][-1]
        self.assertTrue(event['why'].endswith('fine; outcome: met'), event['why'])
        self.assertEqual([e for e in s.events('cod') if e['state'] == 'verified'][-1]['why'].split('although')[-1], ' hidden_seen=yes: fine')
        line = next(line for line in s.ok('status').stdout.splitlines() if line.strip().startswith('exh r1'))
        self.assertNotIn('(missed)', line)


if __name__ == '__main__':
    unittest.main()
