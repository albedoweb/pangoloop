"""Tests of the run report (December 3, 2026): `pangoloop report <run> [--json]`, one documented form of what a run did and cost
(pangoloop/report.py; the form is in docs/SETUP.md). The engine runs in a process of its own with the model replaced by a stub
(tests/report_driver.py: real start times and durations, tokens, turns, a model per node, a price table)."""
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import time
import unittest
from contextlib import redirect_stdout

import helpers
import support
from pangoloop import report
from pangoloop import requests as rq

DRIVER = os.path.join(support.ROOT, 'tests', 'report_driver.py')
PRICES = {'coder-model': {'input': 10, 'output': 20, 'cache_read': 1, 'cache_write': 2}}
WORKER_COST = (100 * 10 + 50 * 20 + 10 * 1 + 5 * 2) / 1_000_000   # what one stub worker costs at PRICES

NUM = (int, float)
COST = {'usd': NUM, 'partial': bool, 'unpriced_models': list, 'reported_usd': (NUM, type(None)), 'why_unknown': (str, type(None))}
TOKENS = {kind: (int, type(None)) for kind in ('input', 'output', 'cache_read', 'cache_write')}
TOP = {'report_version': int, 'run': str, 'state': str, 'verdict': (str, type(None)), 'stop_reason': (str, type(None)),
       'started': (str, type(None)), 'ended': (str, type(None)), 'wall_seconds': (NUM, type(None)), 'isolated': bool,
       'base': (str, type(None)), 'result_branch': (str, type(None)), 'result_commit': (str, type(None)), 'landed': bool,
       'runner': (str, type(None)), 'cost': dict, 'tokens': dict, 'sessions': int, 'model_calls': (int, type(None)),
       'nodes': list, 'requests': list, 'rulings': int, 'missing': list, 'frozen': dict,
       'waited_seconds': (NUM, type(None)), 'working_seconds': (NUM, type(None)), 'unattributed_usd': (NUM, type(None)), 'labels': dict, 'landed_at': (str, type(None)), 'landed_on': (str, type(None)),
       'slot': (int, type(None)), 'limits': (dict, type(None)), 'project_wait_seconds': (NUM, type(None)),
       'verified_by': (str, type(None)), 'timing': dict}
NODE = {'id': str, 'kind': (str, type(None)), 'role': (str, type(None)), 'state': str, 'reason': (str, type(None)),
        'seconds': (NUM, type(None)), 'repair_rounds': int, 'review_verdicts': list, 'acceptance_rounds': list,
        'integration': (dict, type(None)), 'scope_checks': list, 'sessions': int, 'cost': dict, 'tokens': dict, 'workers': list, 'commands': (list, str), 'exclusive': list, 'fix_rounds_limit': (int, type(None)),
        'reviews': (list, str), 'exclusive_wait_seconds': (NUM, type(None)), 'skipped': (str, type(None)),
        'place_wait_seconds': (NUM, type(None)), 'waited_seconds': (NUM, type(None))}
WORKER = {'worker': str, 'kind': str, 'model': (str, type(None)), 'provider': (str, type(None)), 'seconds': (NUM, type(None)),
          'exit': (int, type(None)), 'ok': bool, 'limit_waits': (int, type(None)), 'project_wait_seconds': (NUM, type(None)), 'tokens': dict,
          'cost_usd': (NUM, type(None)), 'cost_source': (str, type(None)), 'model_calls': (int, type(None))}
REQUEST = {'id': str, 'node': str, 'worker': (str, type(None)), 'for': str, 'state': str, 'asked_at': (str, type(None)),
           'answered_at': (str, type(None)), 'answered_by': (str, type(None)), 'waited_seconds': (NUM, type(None)),
           'escalated': bool, 'no_answer_at': (str, type(None))}


def setUpModule():
    support.quiet_resource_warnings()


class Scene:
    """A repository, a plan, a runs folder; engines and commands to start."""

    def __init__(self, test, *nodes, isolated=False, prices=PRICES, models=None, behavior=None):
        self.test = test
        self.home = support.temp_dir(test)
        self.repo = helpers.make_repo(self.home)
        self.runs = os.path.join(self.home, 'runs')
        self.stub = os.path.join(self.home, 'stub')
        os.makedirs(self.stub)
        self.plan = helpers.write_plan(self.home, *nodes)
        self.env = {'PANGOLOOP_RUNS': self.runs, 'STUB_DIR': self.stub, 'SG_HUMAN': '1', 'STUB_PRICES': json.dumps(prices),
                    'STUB_MODELS': json.dumps(models or {})}
        if isolated:
            self.env.update(PANGOLOOP_ISOLATED='1', SG_NODE_WORKTREES='1')
        if behavior:
            path = os.path.join(self.home, 'behavior.json')
            with open(path, 'w') as handle:
                json.dump(behavior, handle)
            self.env['STUB_BEHAVIOR'] = path
        self.processes: list = []
        test.addCleanup(self.cleanup)

    def cleanup(self):
        for process in self.processes:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            process.wait()

    def start(self, name):
        process = subprocess.Popen([sys.executable, DRIVER, self.plan, self.repo, name], stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, text=True, env=support.clean_environment(**self.env), cwd=support.ROOT,
                                   start_new_session=True)
        self.processes.append(process)
        return process

    def finish(self, process):
        out, err = process.communicate(timeout=120)
        return process.returncode, out + err

    def folder(self, name):
        return os.path.join(self.runs, name)

    def wait_for(self, path, seconds=40):
        end = time.time() + seconds
        while not os.path.exists(path):
            if time.time() > end:
                raise AssertionError(f'{path} did not appear')
            time.sleep(0.05)

    def command(self, *args):
        done = subprocess.run([sys.executable, '-m', 'pangoloop', *args], capture_output=True, text=True,
                              env=support.clean_environment(**self.env), cwd=self.home, timeout=120)
        return done.returncode, done.stdout, done.stderr

    def report(self, name):
        code, out, err = self.command('report', name, '--json')
        self.test.assertEqual(code, 0, out + err)
        return json.loads(out)


def full_plan():
    return (helpers.node_text('a'), helpers.node_text('b'),
            helpers.node_text('acc', role='acceptance', deps='a, b', VERIFY='`test -f acc-fix1.txt`'),
            helpers.node_text('rev', role='review', category='review', deps='acc'))


def check_form(test, data, form):
    test.assertEqual(set(data), set(form), 'the fields of the form, no more and no fewer')
    for key, kind in form.items():
        test.assertIsInstance(data[key], kind, f'{key} = {data[key]!r}')
        if kind is int or (isinstance(kind, tuple) and bool not in kind and int in kind):
            test.assertNotIsInstance(data[key], bool, key)


def node_of(data, node_id):
    return next(node for node in data['nodes'] if node['id'] == node_id)


class KnownRun(unittest.TestCase):
    """Two build nodes, an acceptance with one failed round then a pass, a review with CHANGES REQUESTED then PASS, one
    request answered by the coordinator."""

    def run_it(self):
        s = Scene(self, *full_plan(), behavior={'a': ['ask-coordinator', 'ok'], 'rev': ['changes', 'pass']})
        process = s.start('k1')
        s.wait_for(os.path.join(s.folder('k1'), 'human', 'a-1.json'))
        for _ in range(100):   # the file is written whole, but the state may lag a moment
            if rq.open_requests(s.folder('k1')):
                break
            time.sleep(0.05)
        self.assertEqual(rq.cmd_answer(s.folder('k1'), 'a-1', 'use the blue one', by='coordinator', err=io.StringIO()), 0)
        code, output = s.finish(process)
        self.assertEqual(code, 0, output)
        return s, s.report('k1')

    def test_the_report_has_the_documented_form(self):
        s, data = self.run_it()
        check_form(self, data, TOP)
        self.assertEqual((data['report_version'], data['run'], data['state'], data['verdict']), (1, 'k1', 'verified', 'verified'))
        self.assertIsNone(data['stop_reason'])
        self.assertRegex(data['started'], r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$')
        self.assertRegex(data['ended'], r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$')
        self.assertGreaterEqual(data['wall_seconds'], 0)
        self.assertEqual((data['isolated'], data['landed']), (False, False))
        self.assertIsNone(data['result_commit'])
        self.assertTrue(data['runner'])
        self.assertEqual([node['id'] for node in data['nodes']], ['a', 'b', 'acc', 'rev'])
        for node in data['nodes']:
            check_form(self, node, NODE)
            check_form(self, node['cost'], COST)
            check_form(self, node['tokens'], TOKENS)
            for worker in node['workers']:
                check_form(self, worker, WORKER)
                check_form(self, worker['tokens'], TOKENS)
        check_form(self, data['cost'], COST)
        check_form(self, data['tokens'], TOKENS)
        self.assertEqual({node['id']: node['state'] for node in data['nodes']},
                         {'a': 'accepted', 'b': 'accepted', 'acc': 'accepted', 'rev': 'accepted'})
        self.assertEqual({node['id']: node['kind'] for node in data['nodes']},
                         {'a': 'build', 'b': 'build', 'acc': 'acceptance', 'rev': 'review'})
        # workers: a had two sessions (it asked, then went on), the acceptance one repair, the review a review and a fix and a review
        a = node_of(data, 'a')
        self.assertEqual([w['kind'] for w in a['workers']], ['first', 'again'])
        self.assertEqual([w['kind'] for w in node_of(data, 'b')['workers']], ['first'])
        acc = node_of(data, 'acc')
        self.assertEqual([w['kind'] for w in acc['workers']], ['repair'])
        self.assertEqual(acc['repair_rounds'], 1)
        self.assertEqual([r['passed'] for r in acc['acceptance_rounds']], [False, True])
        self.assertEqual([r['round'] for r in acc['acceptance_rounds']], [0, 1])
        self.assertEqual(acc['acceptance_rounds'][0]['failed_commands'], ['test -f acc-fix1.txt'])
        self.assertEqual(acc['acceptance_rounds'][1]['failed_commands'], [])
        self.assertEqual([c['exit'] for c in acc['commands']], [1, 0])
        self.assertEqual(acc['commands'][0]['what'], 'test -f acc-fix1.txt')
        rev = node_of(data, 'rev')
        self.assertEqual(rev['review_verdicts'], ['CHANGES REQUESTED', 'PASS'])
        self.assertEqual([w['kind'] for w in rev['workers']], ['review', 'repair', 'review'])
        self.assertEqual(rev['repair_rounds'], 1)
        self.assertEqual(rev['commands'], [], 'a review node runs no commands: a list, as for every other node')
        self.assertFalse([line for line in data['missing'] if line.startswith('nodes[rev].commands')])
        self.assertEqual(a['review_verdicts'], [])
        self.assertEqual(a['acceptance_rounds'], [])
        self.assertEqual(a['commands'], [], 'a build node of a run with no integration check ran no command')
        self.assertTrue(all(isinstance(w['seconds'], int) for node in data['nodes'] for w in node['workers']))
        for node in data['nodes']:
            self.assertGreaterEqual(node['seconds'], 0)
        self.assertEqual(a['workers'][0]['model'], 'coder-model')
        self.assertEqual(a['workers'][0]['provider'], 'stub-provider')
        self.assertEqual(a['workers'][0]['cost_source'], 'price table')
        self.assertEqual(a['workers'][0]['model_calls'], 3)
        # the request, answered by the coordinator
        self.assertEqual(len(data['requests']), 1)
        ask = data['requests'][0]
        check_form(self, ask, REQUEST)
        self.assertEqual((ask['id'], ask['node'], ask['for'], ask['state'], ask['answered_by'], ask['escalated']),
                         ('a-1', 'a', 'coordinator', 'answered', 'coordinator', False))
        self.assertTrue(ask['worker'].endswith('-a'))
        self.assertGreaterEqual(ask['waited_seconds'], 0)
        self.assertRegex(ask['answered_at'], r'^\d{4}-')
        self.assertEqual(data['rulings'], 1)
        # a fully priced run states what it should and misses little: no field is missing that the engine records
        for line in data['missing']:
            self.assertRegex(line, r'^[\w\[\].\-]+: ')
            self.assertNotIn('cost', line.split(':')[0], 'a priced run has every cost')
        self.assertFalse([line for line in data['missing'] if '.commands' in line or '.reviews' in line],
                         'the commands and the verdicts of this engine are recorded')

    def test_sums_run_over_nodes_and_nodes_over_workers(self):
        s, data = self.run_it()
        workers = [w for node in data['nodes'] for w in node['workers']]
        self.assertEqual(len(workers), 7)
        self.assertEqual(data['sessions'], 7)
        self.assertEqual(data['model_calls'], 21)
        self.assertEqual(data['tokens'], {'input': 700, 'output': 350, 'cache_read': 70, 'cache_write': 35})
        for kind in report.TOKEN_KINDS:
            self.assertEqual(data['tokens'][kind], sum(node['tokens'][kind] for node in data['nodes']), kind)
            for node in data['nodes']:
                self.assertEqual(node['tokens'][kind], sum(w['tokens'][kind] for w in node['workers']), (node['id'], kind))
        self.assertAlmostEqual(data['cost']['usd'], 7 * WORKER_COST, places=6)
        self.assertAlmostEqual(data['cost']['usd'], sum(node['cost']['usd'] for node in data['nodes']), places=6)
        for node in data['nodes']:
            self.assertAlmostEqual(node['cost']['usd'], sum(w['cost_usd'] for w in node['workers']), places=6)
            self.assertEqual(node['cost']['usd'] is not None, True)
        self.assertEqual((data['cost']['partial'], data['cost']['unpriced_models']), (False, []))
        self.assertIsNone(data['cost']['reported_usd'], 'no command reported money')
        self.assertIsNone(data['unattributed_usd'])
        # the readable form says the verdict, the cost and every node with its state
        code, out, err = s.command('report', 'k1')
        self.assertEqual(code, 0, err)
        self.assertIn('verified', out.splitlines()[0])
        self.assertIn(f"${data['cost']['usd']:.4f}", out)
        self.assertNotIn('partial', out)
        for node_id in ('a', 'b', 'acc', 'rev'):
            self.assertRegex(out, rf'(?m)^\s+{node_id}\s+accepted')
        self.assertIn('reviews CHANGES REQUESTED, PASS', out)
        self.assertLessEqual(len(out.splitlines()), 14)

    def test_a_run_folder_of_an_old_engine_still_reports(self):
        s, _ = self.run_it()
        folder = s.folder('k1')
        os.remove(os.path.join(folder, 'result.json'))
        data = s.report('k1')
        check_form(self, data, TOP)
        self.assertEqual(data['state'], 'not verified', 'finished_at is there, result.json is not')
        self.assertIsNone(data['verdict'])
        self.assertTrue(any(line.startswith('stop_reason:') for line in data['missing']))
        self.assertAlmostEqual(data['cost']['usd'], 7 * WORKER_COST, places=6, msg='state.json still has the records')
        # only state.json
        only = os.path.join(s.home, 'runs', 'only-state')
        os.makedirs(only)
        shutil.copy(os.path.join(folder, 'state.json'), only)
        data = s.report('only-state')
        check_form(self, data, TOP)
        self.assertTrue(any(line.startswith('nodes:') for line in data['missing']), 'no plan.md')
        self.assertTrue(any(line.startswith('runner:') or line.startswith('started') for line in data['missing']) or data['runner'])
        self.assertEqual(data['sessions'], 7)
        # state.json gone as well: only the result of the engine
        shutil.copy(os.path.join(folder, 'plan.md'), only)
        os.remove(os.path.join(only, 'state.json'))
        data = s.report('only-state')
        check_form(self, data, TOP)
        self.assertEqual(data['sessions'], 0)
        self.assertIsNone(data['model_calls'], 'unknown is not 0')
        self.assertIsNone(data['tokens']['input'])
        self.assertTrue(any(line.startswith('state:') for line in data['missing']))
        self.assertEqual({node['state'] for node in data['nodes']}, {'waiting'})


class WhatTheEngineRecords(unittest.TestCase):
    """December 3, 2026: the facts the report used to name as missing (a verdict with its node and worker, the commands of script
    steps and of the integration check, a start time on acceptance commands, stop_reason as soon as it is known, landed_at and the
    commit it landed on), and the slot and the waits for shared resources."""

    def plan(self):
        return (helpers.node_text('a'), helpers.node_text('b'),
                helpers.script_node('sc', 'run `true` ; run `echo hi`', deps='a, b'),
                helpers.node_text('acc', role='acceptance', deps='sc', VERIFY='`true`', exclusive='bench'),
                helpers.node_text('rev', role='review', category='review', deps='acc'))

    def test_a_known_run_shows_them(self):
        s = Scene(self, *self.plan(), isolated=True, behavior={'rev': ['changes', 'pass']})
        s.env['SG_INTEGRATION_CHECK'] = 'true'
        project_head = helpers.vcs(s.repo, 'rev-parse', 'HEAD').strip()
        code, output = s.finish(s.start('n1'))
        self.assertEqual(code, 0, output)
        data = s.report('n1')
        check_form(self, data, TOP)
        self.assertEqual((data['slot'], data['project_wait_seconds']), (0, None))
        self.assertEqual(data['limits'], {'max_cost_usd': None, 'run_seconds': None, 'max_workers_project': None})
        for node in data['nodes']:
            check_form(self, node, NODE)
            for worker in node['workers']:
                check_form(self, worker, WORKER)
                self.assertIsNone(worker['project_wait_seconds'], 'no session limit was set')
        # the commands of a script node, one entry each
        sc = node_of(data, 'sc')
        self.assertEqual([c['what'] for c in sc['commands']], ['true', 'echo hi'])
        for command in sc['commands']:
            self.assertEqual(sorted(command), ['exit', 'kind', 'round', 'seconds', 'started', 'what'])
            self.assertEqual(command['exit'], 0)
            self.assertIsInstance(command['started'], int)
            self.assertGreaterEqual(command['seconds'], 0)
        # the integration check of the build nodes whose work was rebased onto work accepted meanwhile
        checks = [c for node_id in ('a', 'b') for c in node_of(data, node_id)['commands']]
        self.assertTrue(checks and all(c['what'] == 'true' and c['exit'] == 0 and isinstance(c['started'], int) for c in checks), checks)
        # an acceptance command has a start time now, and the node says how long it waited for its `exclusive` name
        acc = node_of(data, 'acc')
        self.assertEqual([c['what'] for c in acc['commands']], ['true'])
        self.assertIsInstance(acc['commands'][0]['started'], int)
        self.assertIsInstance(acc['exclusive_wait_seconds'], (int, float))
        self.assertIsNone(node_of(data, 'a')['exclusive_wait_seconds'], 'a node with no `exclusive` has no wait to report')
        self.assertEqual((acc['exclusive'], node_of(data, 'a')['exclusive'], acc['fix_rounds_limit']), (['bench'], [], None))
        self.assertEqual((acc['commands'][0]['kind'], acc['commands'][0]['round']), ('acceptance', 0))
        self.assertEqual({c['kind'] for c in sc['commands']}, {'script step'})
        # each verdict with its node and worker
        rev = node_of(data, 'rev')
        reviewers = [w['worker'] for w in rev['workers'] if w['kind'] == 'review']
        self.assertEqual([(r['worker'], r['verdict'], r['findings']) for r in rev['reviews']],
                         [(reviewers[0], 'CHANGES REQUESTED', 1), (reviewers[1], 'PASS', 0)])
        self.assertEqual(rev['review_verdicts'], ['CHANGES REQUESTED', 'PASS'])
        self.assertEqual(node_of(data, 'a')['reviews'], [])
        self.assertFalse([line for line in data['missing'] if '.commands' in line or '.reviews' in line], data['missing'])
        # landed_at and the commit of the project folder it landed on
        self.assertEqual((data['landed'], data['landed_at'], data['landed_on']), (False, None, None))
        code, out, err = s.command('land', 'n1')
        self.assertEqual(code, 0, out + err)
        data = s.report('n1')
        self.assertEqual(data['landed_on'], project_head)
        self.assertRegex(data['landed_at'], r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$')
        # the slot, in status
        code, out, err = s.command('status', 'n1', '--json')
        self.assertEqual(json.loads(out)['slot'], 0)

    def test_stop_reason_is_in_state_json_as_soon_as_it_is_known(self):
        s = Scene(self, helpers.node_text('a'), helpers.node_text('b', deps='a'))
        s.env['PANGOLOOP_RUN_SECONDS'] = '0.001'
        code, output = s.finish(s.start('t1'))
        self.assertEqual(code, 1, output)
        self.assertEqual(helpers.read_json(os.path.join(s.folder('t1'), 'state.json'))['stop_reason'], 'time limit')
        self.assertEqual(s.report('t1')['stop_reason'], 'time limit')
        os.remove(os.path.join(s.folder('t1'), 'result.json'))   # a run killed after it knew, before it wrote its result
        data = s.report('t1')
        self.assertEqual(data['stop_reason'], 'time limit')
        self.assertFalse(any(line.startswith('stop_reason:') for line in data['missing']))
        self.assertEqual(data['limits']['run_seconds'], 0.001)


class Variants(unittest.TestCase):
    def test_a_model_with_no_price_is_null_and_partial_and_named(self):
        s = Scene(self, helpers.node_text('a'), helpers.node_text('b', deps='a'), models={'b': 'unpriced-model'})
        code, output = s.finish(s.start('p1'))
        self.assertEqual(code, 0, output)
        data = s.report('p1')
        a, b = node_of(data, 'a'), node_of(data, 'b')
        self.assertEqual((b['workers'][0]['cost_usd'], b['workers'][0]['model']), (None, 'unpriced-model'))
        self.assertIsNone(b['workers'][0]['cost_source'])
        self.assertIsNone(b['cost']['usd'], 'nothing known is null, not 0')
        self.assertEqual((b['cost']['partial'], b['cost']['unpriced_models']), (True, ['unpriced-model']))
        self.assertEqual((a['cost']['partial'], a['cost']['usd']), (False, WORKER_COST))
        self.assertEqual((data['cost']['partial'], data['cost']['unpriced_models']), (True, ['unpriced-model']))
        self.assertAlmostEqual(data['cost']['usd'], WORKER_COST, places=6, msg='the sum of what is known, the other not counted as 0')
        self.assertIn('nodes[b].workers[02-b].cost_usd: no price for the model', data['missing'])
        self.assertEqual(data['tokens']['input'], 200, 'tokens are known whatever the price')
        code, out, err = s.command('report', 'p1')
        self.assertIn('partial', out)
        self.assertIn('unpriced-model', out)
        self.assertIn('`"unpriced-model" = { input = <usd>, output = <usd>, cache_read = <usd>, cache_write = <usd> }`', out, 'the exact key to add')
        self.assertIn('without `@provider`', out)
        self.assertRegex(out, r'(?m)^\s+b\s+accepted\s+\S+\s+\?')

    def test_a_live_run(self):
        s = Scene(self, helpers.node_text('a'), helpers.node_text('b', deps='a'), behavior={'b': ['sleep']})
        process = s.start('live')
        s.wait_for(os.path.join(s.stub, 'b.started'))
        data = s.report('live')
        check_form(self, data, TOP)
        self.assertEqual(data['state'], 'running')
        self.assertIsNone(data['verdict'])
        self.assertIsNone(data['ended'])
        self.assertIsNone(data['stop_reason'])
        self.assertGreaterEqual(data['wall_seconds'], 0)
        self.assertEqual({node['id']: node['state'] for node in data['nodes']}, {'a': 'accepted', 'b': 'running'})
        self.assertEqual(data['sessions'], 1, 'what is known so far: the finished worker of a')
        self.assertAlmostEqual(data['cost']['usd'], WORKER_COST, places=6)
        self.assertFalse(any(line.startswith(('stop_reason', 'ended')) for line in data['missing']))
        code, out, err = s.command('report', 'live')
        self.assertEqual(code, 0, err)
        self.assertIn('running', out.splitlines()[0])
        os.killpg(process.pid, signal.SIGKILL)
        process.communicate(timeout=30)
        data = s.report('live')
        self.assertEqual(data['state'], 'stopped')
        self.assertTrue(any(line.startswith('ended:') for line in data['missing']) or data['ended'])

    def test_an_isolated_run_names_its_commit_and_after_land_it_is_landed(self):
        s = Scene(self, helpers.node_text('a'), helpers.node_text('b'), isolated=True)
        code, output = s.finish(s.start('i1'))
        self.assertEqual(code, 0, output)
        data = s.report('i1')
        self.assertTrue(data['isolated'])
        self.assertEqual(data['result_branch'], 'pangoloop/i1/result')
        self.assertEqual(data['result_commit'], helpers.vcs(s.repo, 'rev-parse', 'pangoloop/i1/result').strip())
        self.assertEqual(data['base'], helpers.vcs(s.repo, 'rev-parse', 'work').strip())
        self.assertFalse(data['landed'])
        self.assertIn('not landed', s.command('report', 'i1')[1])
        code, out, err = s.command('land', 'i1')
        self.assertEqual(code, 0, out + err)
        data = s.report('i1')
        self.assertTrue(data['landed'])
        self.assertIn('landed', s.command('report', 'i1')[1])
        a = node_of(data, 'a')
        self.assertIsInstance(a['integration'], dict, 'the engine\'s facts of a node that worked in its own copy')
        self.assertTrue(a['integration']['integrated'])
        self.assertNotIn('node', a['integration'])

    def test_the_write_scope_checks_and_the_frozen_files_are_in_the_report(self):
        s = Scene(self, helpers.node_text('a', write_scope='a.txt', freeze='yes'), helpers.node_text('b', deps='a', write_scope='b.txt'),
                  isolated=True)
        code, output = s.finish(s.start('f1'))
        self.assertEqual(code, 0, output)
        data = s.report('f1')
        self.assertEqual(data['frozen'], {'a.txt': 'a'})
        a, b = node_of(data, 'a'), node_of(data, 'b')
        self.assertEqual([(c['worker'].endswith('-a'), c['files_outside']) for c in a['scope_checks']], [(True, [])])
        self.assertEqual([c['files_outside'] for c in b['scope_checks']], [[]])

    def test_a_run_without_scope_facts_reports_empty_lists_not_missing(self):
        s = Scene(self, helpers.node_text('a'))   # no node worktrees: nothing is checked, nothing frozen
        code, output = s.finish(s.start('n1'))
        self.assertEqual(code, 0, output)
        data = s.report('n1')
        self.assertEqual((data['frozen'], node_of(data, 'a')['scope_checks']), ({}, []))
        self.assertFalse([line for line in data['missing'] if 'frozen' in line or 'scope' in line])

    def test_a_path_to_a_run_folder_works_and_a_folder_that_is_no_run_is_refused(self):
        s = Scene(self, helpers.node_text('a'))
        code, output = s.finish(s.start('p2'))
        self.assertEqual(code, 0, output)
        code, out, err = s.command('report', s.folder('p2'), '--json')
        self.assertEqual((code, json.loads(out)['run']), (0, 'p2'))
        for target in ('nonesuch', os.path.join(s.home, 'repo')):
            code, out, err = s.command('report', target)
            self.assertEqual(code, 2, target)
            self.assertEqual(out, '')
            self.assertRegex(err, r'^pangoloop: no run \w+ in .+')
        empty = os.path.join(s.runs, 'empty')
        os.makedirs(empty)
        code, out, err = s.command('report', 'empty', '--json')
        self.assertEqual(code, 2, 'an empty folder is no run')

    def test_the_report_does_not_import_the_engine(self):
        code = 'import sys; from pangoloop import report; sys.exit(1 if "pangoloop.graph" in sys.modules else 0)'
        done = subprocess.run([sys.executable, '-c', code], cwd=support.ROOT, env=support.clean_environment(), timeout=60)
        self.assertEqual(done.returncode, 0)

    def test_the_form_is_listed_by_the_help_and_the_reference(self):
        done = subprocess.run([sys.executable, '-m', 'pangoloop', 'report', '--help'], capture_output=True, text=True,
                              cwd=support.ROOT, env=support.clean_environment(), timeout=60)
        self.assertEqual(done.returncode, 0)
        self.assertIn('--json', done.stdout)
        self.assertIn('docs/SETUP.md', done.stdout)
        text = support.public_document('docs', 'SETUP.md')
        self.assertIn('`report_version`', text)
        for field in ('wall_seconds', 'result_commit', 'landed_on', 'unattributed_usd', 'missing', 'labels'):
            self.assertIn(f'`{field}`', text)
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            from pangoloop import cli
            cli.dispatch([])
        self.assertIn('report', buffer.getvalue())


if __name__ == '__main__':
    unittest.main()
