"""An unknown cost is never shown as a number: `not known`, or `at least $X` when part of it is known; in JSON it is null with the
reason in `why_unknown`. Every place that prints or stores a cost of a run is searched for a zero shown as known: the status and the
report (text and JSON), the summary of a task stage, the record of runs (`v_runs`), and the queue's cost words."""
import json
import os
import re
import sqlite3
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import helpers  # noqa: E402
import support  # noqa: E402
import test_report as tr  # noqa: E402
from pangoloop import costs, queue, taskstages  # noqa: E402

ZERO_AS_KNOWN = re.compile(r'\$0\.0+(?![0-9])(?! \(no model session ran\))')
PRICE = {'coder-model': {'input': 10, 'output': 20, 'cache_read': 1, 'cache_write': 2}}


def setUpModule():
    support.quiet_resource_warnings()


class Outputs(unittest.TestCase):
    def finished(self, prices, models=None, nodes=None):
        s = tr.Scene(self, *(nodes or (helpers.node_text('a'), helpers.node_text('b', deps='a'))), prices=prices, models=models)
        code, output = s.finish(s.start('c1'))
        self.assertEqual(code, 0, output)
        return s

    def every_output(self, s):
        """Each place a run's cost is printed or stored, as (name, text or object)."""
        found = {}
        for args in (('status', 'c1'), ('status', 'c1', '--json'), ('report', 'c1'), ('report', 'c1', '--json')):
            code, out, err = s.command(*args)
            self.assertEqual(code, 0, err)
            found[' '.join(args)] = out
        folder = s.folder('c1')
        lines = taskstages.time_and_cost_lines(folder, {})
        found['task summary'] = '\n'.join(lines)
        code, out, err = s.command('db', 'sync', '--all')
        self.assertEqual(code, 0, err)
        conn = sqlite3.connect(os.path.join(s.runs, 'pangoloop.db'))
        conn.row_factory = sqlite3.Row
        row = dict(conn.execute('SELECT * FROM v_runs').fetchone())
        found['db v_runs'] = row
        found['db nodes'] = [dict(item) for item in conn.execute('SELECT node, cost_usd, cost_partial FROM nodes')]
        conn.close()
        return found

    def no_zero_as_known(self, found):
        for name, value in found.items():
            if isinstance(value, str):
                self.assertIsNone(ZERO_AS_KNOWN.search(value), f'{name}: a zero cost shown as known:\n{value}')
        data = json.loads(found['report c1 --json'])
        for block in [data['cost']] + [node['cost'] for node in data['nodes']]:
            if block['partial'] or block['usd'] is None:
                self.assertNotEqual(block['usd'], 0, f'a partial or unknown cost must not be 0: {block}')
        status = json.loads(found['status c1 --json'])
        if status['cost']['partial']:
            self.assertNotEqual(status['cost']['usd'], 0)

    def test_no_prices_at_all(self):
        s = self.finished({})
        found = self.every_output(s)
        self.no_zero_as_known(found)
        report = json.loads(found['report c1 --json'])
        self.assertIsNone(report['cost']['usd'])
        self.assertEqual(report['cost']['why_unknown'], 'no price for coder-model')
        self.assertEqual([node['cost']['usd'] for node in report['nodes']], [None, None])
        status = json.loads(found['status c1 --json'])
        self.assertEqual((status['cost']['usd'], status['cost']['why_unknown']), (None, 'no price for coder-model'))
        self.assertIn('cost so far: not known (no price for coder-model)', found['status c1'])
        self.assertIn('cost not known (no price for coder-model)', found['report c1'])
        self.assertIn('cost not known (no price for coder-model)', found['task summary'])
        row = found['db v_runs']
        self.assertEqual((row['cost_usd'], row['cost_partial'], row['cost_unknown_reason']), (None, 1, 'no price for coder-model'))
        self.assertTrue(all(item['cost_usd'] is None for item in found['db nodes']))

    def test_a_price_for_one_of_two_routes_is_a_lower_bound_and_says_so(self):
        s = self.finished(PRICE, models={'b': 'free-model'})
        found = self.every_output(s)
        self.no_zero_as_known(found)
        report = json.loads(found['report c1 --json'])
        self.assertGreater(report['cost']['usd'], 0)
        self.assertTrue(report['cost']['partial'])
        self.assertEqual(report['cost']['why_unknown'], 'no price for free-model')
        for name in ('status c1', 'report c1', 'task summary'):
            self.assertRegex(found[name], r'at least \$0\.00\d+ \(partial: no price for free-model\)', name)
        self.assertRegex(found['report c1'], r'a\s+accepted\s+\S+\s+\$0\.00\d+')
        self.assertRegex(found['report c1'], r'b\s+accepted\s+\S+\s+\?')
        self.assertEqual(found['db v_runs']['cost_unknown_reason'], 'no price for free-model')

    def test_commands_that_report_nothing_do_not_make_an_unpriced_run_free(self):
        nodes = (helpers.node_text('a'), helpers.script_node('sc', 'run `echo PANGOLOOP-SPEND: 0`', deps='a'))
        s = self.finished({}, nodes=nodes)
        found = self.every_output(s)
        self.no_zero_as_known(found)
        report = json.loads(found['report c1 --json'])
        self.assertIsNone(report['cost']['usd'], 'the commands reported 0; the model session has no known cost: nothing is known')
        self.assertEqual(report['cost']['reported_usd'], 0.0)
        self.assertIn('not known', found['status c1'])

    def test_a_command_that_reports_money_makes_a_lower_bound(self):
        nodes = (helpers.node_text('a'), helpers.script_node('sc', 'run `echo PANGOLOOP-SPEND: 0.35 check`', deps='a'))
        s = self.finished({}, nodes=nodes)
        found = self.every_output(s)
        self.no_zero_as_known(found)
        report = json.loads(found['report c1 --json'])
        self.assertEqual((report['cost']['usd'], report['cost']['partial']), (0.35, True))
        self.assertIn('at least $0.3500 (partial: no price for coder-model)', found['status c1'])

    def test_a_zero_is_shown_only_for_a_run_where_no_model_session_ran(self):
        nothing = {'usd': 0.0, 'partial': False, 'workers': 0}
        self.assertEqual(costs.cost_text(nothing, 0), '$0.0000 (no model session ran)')
        self.assertEqual(costs.cost_text({'usd': None, 'partial': True, 'models_without_price': ['m']}, 2), 'not known (no price for m)')
        self.assertEqual(costs.cost_text({'usd': 0.5, 'partial': True, 'unpriced_models': ['m', 'n']}, 3),
                         'at least $0.5000 (partial: no price for m, n)')
        self.assertEqual(costs.cost_text({'usd': 0.5, 'partial': False}, 3), '$0.5000')
        self.assertEqual(costs.cost_text({'usd': 0.0, 'partial': False}, 3), '$0.0000', 'a model priced at zero is free, and known')
        self.assertEqual(costs.why_unknown([], 2), 'the runner stated no tokens for 2 sessions')
        self.assertIsNone(costs.why_unknown([]))

    def test_the_engines_cost_object_has_no_zero_for_unpriced_sessions(self):
        record = {'worker': '01-a', 'node': 'a', 'model': 'm', 'usage': {'input': 5}}
        cost = costs.run_cost([record], {})
        self.assertEqual((cost['usd'], cost['partial'], cost['why_unknown']), (None, True, 'no price for m'))
        script = {'worker': 's', 'node': 'sc', 'model': 'script', 'cost_usd': 0.0, 'cost_source': 'reported'}
        cost = costs.run_cost([record, script], {})
        self.assertIsNone(cost['usd'])
        self.assertEqual(cost['reported_usd'], 0.0)
        self.assertEqual(costs.run_cost([], {})['usd'], 0.0, 'no worker has run: nothing was spent')

    def test_the_queue_does_not_call_a_known_part_of_zero_a_lower_bound(self):
        item = {'cost_usd': None, 'cost_partial': 1, 'cost_known_usd': 0, 'sessions_without_cost': 2, 'model_sessions': 3}
        text = queue.cost_text(item)
        self.assertTrue(text.startswith('not known'), text)
        self.assertIsNone(ZERO_AS_KNOWN.search(text))
        item['cost_known_usd'] = 0.25
        self.assertTrue(queue.cost_text(item).startswith('at least $0.2500'))
        self.assertTrue(queue.cost_text(dict(item, cost_usd=None, cost_partial=0, model_sessions=2)).startswith('not known'))


if __name__ == '__main__':
    unittest.main()
