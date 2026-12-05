"""A worker session that the engine ended at `[limits] node_limit_seconds` says so in the queue (December 5, 2026): the result's `reason` is
`node time limit: <node> ran <N> s ([limits] node_limit_seconds); raise the limit or split the node's work`, the queue's `failed` event
sentence carries it in brackets after `the run ended not_verified`, and so does the ask. No resume is offered for it."""
import unittest

import support
import test_task_stages as ts
from test_queue import QScene, plain_hidden, plain_task


class NodeLimit(unittest.TestCase):
    def test_the_failed_event_and_the_ask_of_a_task_whose_session_was_cut_carry_the_node_time_limit(self):
        support.quiet_resource_warnings()
        s = QScene(self, 'read = false\ntick_seconds = 1\n')
        s.env['SG_NODE_LIMIT_SECONDS'] = '1'
        s.preseal(plain_task('slow'), {'test_hidden.py': plain_hidden('src/slow/')})
        s.script({'task-slow-r1:work': [{'sleep': 60}]})
        s.submit(plain_task('slow'))
        s.until(lambda t: t['slow']['state'] == 'failed', 'slow failed')
        event = [e for e in s.events('slow') if e['state'] == 'failed'][-1]
        reason = "node time limit: work ran 1 s ([limits] node_limit_seconds); raise the limit or split the node's work"
        print('\nFAILED EVENT:', event['why'])
        self.assertIn(f'the run ended not_verified ({reason})', event['why'])
        self.assertEqual(event['facts']['reason'], reason)
        ask = next(a for a in s.asks() if a['task'] == 'slow' and a['kind'] == 'failed')
        print('ASK:', ask['question'])
        self.assertIn(reason, ask['question'])
        self.assertNotIn('--resume', ask['question'], 'no resume is offered for a node limit')
        self.assertIn(reason, s.ok('status').stdout)


if __name__ == '__main__':
    unittest.main()
