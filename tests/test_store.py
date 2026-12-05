"""The record of runs (December 3, 2026): pangoloop/store.py writes every run's telemetry to one SQLite file, at the end of a
run and by `pangoloop db sync`; `db path|sync|query|schema`; run labels. The engine is the suite's stub (tests/report_driver.py);
every file the tests make is in a temporary folder."""
import hashlib
import io
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

import helpers
import support
import test_report as tr
from pangoloop import cli, report, store
from pangoloop import requests as rq

MARKER = 'SECRET-MARKER-7f3a91'
PRICES = tr.PRICES
TABLES = ('meta', 'runs', 'run_labels', 'nodes', 'workers', 'commands', 'reviews', 'requests', 'worker_events', 'missing',
          'scope_checks', 'frozen_files', 'prices')
VIEWS = ('v_runs', 'v_model_usage', 'v_node_kinds', 'v_tools')


def setUpModule():
    support.quiet_resource_warnings()


class Shim(unittest.TestCase):
    """What Scene and known_scene need of a test, for a class: assertions, and cleanups that run when the class ends."""

    def __init__(self, add):
        super().__init__('runTest')
        self.addCleanup = add

    def runTest(self):
        pass


def rows(path, sql, *args):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(row) for row in conn.execute(sql, args)]
    finally:
        conn.close()


def one(path, sql, *args):
    found = rows(path, sql, *args)
    assert len(found) == 1, found
    return found[0]


def known_scene(test, name='k1', models=None, labels=(), extra_env=None):
    """The run of tests/test_report.py's KnownRun (two builds, an acceptance with a failed round, a review with CHANGES REQUESTED
    then PASS, a request answered by the coordinator), finished; its Scene."""
    s = tr.Scene(test, *tr.full_plan(), behavior={'a': ['ask-coordinator', 'ok'], 'rev': ['changes', 'pass']}, models=models)
    s.env.update(extra_env or {})
    args = [sys.executable, tr.DRIVER, s.plan, s.repo, name]
    for item in labels:
        args += ['--label', item]
    process = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                               env=support.clean_environment(**s.env), cwd=support.ROOT, start_new_session=True)
    s.processes.append(process)
    s.wait_for(os.path.join(s.folder(name), 'human', 'a-1.json'))
    for _ in range(100):
        if rq.open_requests(s.folder(name)):
            break
        time.sleep(0.05)
    test.assertEqual(rq.cmd_answer(s.folder(name), 'a-1', 'use the blue one', by='coordinator', err=io.StringIO()), 0)
    code, output = s.finish(process)
    test.assertEqual(code, 0, output)
    return s


class Known(unittest.TestCase):
    """One finished run, made once for the tests that only read the record."""

    @classmethod
    def setUpClass(cls):
        cls.s = known_scene(Shim(cls.addClassCleanup), models={'b': 'free-model'})
        cls.db = os.path.join(cls.s.runs, 'pangoloop.db')
        cls.data = cls.s.report('k1')
        cls.key = one(cls.db, "SELECT run_key FROM runs WHERE run = 'k1'")['run_key']

    def test_the_engine_wrote_the_run_at_its_end_without_a_command(self):
        self.assertTrue(os.path.isfile(self.db))
        row = one(self.db, 'SELECT * FROM runs')
        self.assertEqual((row['run'], row['state'], row['verdict']), ('k1', 'verified', 'verified'))
        self.assertEqual(row['folder'], self.s.folder('k1'))
        self.assertEqual(row['project'], os.path.realpath(self.s.repo))
        self.assertEqual(row['engine_version'], store.pangoloop.__version__)
        self.assertEqual(one(self.db, "SELECT value FROM meta WHERE key = 'schema_version'")['value'], str(store.LATEST))

    def test_the_run_row_agrees_with_the_report(self):
        data, row = self.data, one(self.db, 'SELECT * FROM runs')
        for column in ('state', 'verdict', 'stop_reason', 'started', 'ended', 'wall_seconds', 'base', 'result_branch', 'result_commit',
                       'runner', 'sessions', 'model_calls', 'rulings', 'report_version', 'unattributed_usd'):
            self.assertEqual(row[column], data[column], column)
        for kind in report.TOKEN_KINDS:
            self.assertEqual(row[f'tokens_{kind}'], data['tokens'][kind], kind)
        self.assertEqual((row['isolated'], row['landed'], row['cost_partial']), (0, 0, 1), 'the model without a price makes it partial')
        self.assertAlmostEqual(row['cost_usd'], data['cost']['usd'], places=6)
        self.assertIsNone(row['reported_usd'])
        self.assertEqual(row['started_epoch'], report.parse_time(data['started']))
        self.assertEqual(row['ended_epoch'], report.parse_time(data['ended']))
        self.assertEqual((row['slot'], data['slot']), ('0', 0))
        self.assertEqual(json.loads(row['report_json']), data, 'nothing is lost when the tables lag behind the report')

    def test_nodes_and_workers_agree_with_the_report(self):
        nodes = rows(self.db, 'SELECT * FROM nodes ORDER BY position')
        self.assertEqual([n['node'] for n in nodes], [n['id'] for n in self.data['nodes']])
        for row, node in zip(nodes, self.data['nodes']):
            self.assertEqual((row['kind'], row['role'], row['state'], row['reason'], row['repair_rounds'], row['sessions']),
                             (node['kind'], node['role'], node['state'], node['reason'], node['repair_rounds'], node['sessions']))
            self.assertEqual(row['seconds'], node['seconds'])
            self.assertEqual(row['cost_usd'], node['cost']['usd'])
            self.assertEqual(row['cost_partial'], int(node['cost']['partial']))
            for kind in report.TOKEN_KINDS:
                self.assertEqual(row[f'tokens_{kind}'], node['tokens'][kind])
        self.assertEqual([json.loads(n['depends_on']) for n in nodes], [[], [], ['a', 'b'], ['acc']])
        workers = rows(self.db, 'SELECT * FROM workers ORDER BY worker')
        expected = [w for node in self.data['nodes'] for w in node['workers']]
        self.assertEqual(len(workers), len(expected))
        self.assertEqual(len(workers), 7)
        by_tag = {w['worker']: w for w in workers}
        for worker in expected:
            row = by_tag[worker['worker']]
            self.assertEqual((row['kind'], row['model'], row['provider'], row['seconds'], row['exit'], row['ok'], row['limit_waits'],
                              row['cost_usd'], row['cost_source'], row['model_calls']),
                             (worker['kind'], worker['model'], worker['provider'], worker['seconds'], worker['exit'],
                              int(worker['ok']), worker['limit_waits'], worker['cost_usd'], worker['cost_source'],
                              worker['model_calls']))
            for kind in report.TOKEN_KINDS:
                self.assertEqual(row[f'tokens_{kind}'], worker['tokens'][kind])
            self.assertEqual(row['runner'], self.data['runner'])
            self.assertTrue(os.path.isfile(os.path.join(row['folder'], 'prompt.txt')), 'the folder holds the transcript')
            self.assertGreater(row['started_epoch'], 1.7e9)
            self.assertRegex(row['started'], r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$')
        free = [w for w in workers if w['model'] == 'free-model']
        self.assertEqual(len(free), 1)
        self.assertIsNone(free[0]['cost_usd'], 'no price: NULL, never 0')
        self.assertEqual(free[0]['tokens_input'], 100, 'the tokens are known')

    def test_commands_reviews_requests_and_missing(self):
        commands = rows(self.db, "SELECT * FROM commands WHERE node = 'acc' ORDER BY position")
        self.assertEqual([(c['round'], c['position'], c['kind'], c['exit']) for c in commands],
                         [(0, 0, 'acceptance', 1), (1, 1, 'acceptance', 0)])
        self.assertEqual(commands[0]['what'], 'test -f acc-fix1.txt')
        self.assertTrue(all(c['seconds'] is not None for c in commands))
        self.assertTrue(all(c['started'] and c['started_epoch'] > 1e9 for c in commands), 'the engine records the start of a command')
        reviews = rows(self.db, 'SELECT * FROM reviews ORDER BY round')
        self.assertEqual([(r['node'], r['round'], r['verdict']) for r in reviews], [('rev', 0, 'CHANGES REQUESTED'), ('rev', 1, 'PASS')])
        review_workers = [w['worker'] for w in self.data['nodes'][3]['workers'] if w['kind'] == 'review']
        self.assertEqual([r['worker'] for r in reviews], review_workers)
        asks = rows(self.db, 'SELECT * FROM requests')
        self.assertEqual(len(asks), 1)
        ask = asks[0]
        self.assertEqual((ask['id'], ask['node'], ask['for_whom'], ask['state'], ask['answered_by'], ask['escalated'], ask['question'],
                          ask['answer'].strip()), ('a-1', 'a', 'coordinator', 'answered', 'coordinator', 0, 'which one?', 'use the blue one'))
        self.assertEqual(ask['waited_seconds'], self.data['requests'][0]['waited_seconds'])
        missing = rows(self.db, 'SELECT field, reason FROM missing')
        self.assertEqual(len(missing), len(self.data['missing']))
        self.assertTrue(self.data['missing'])
        for line in self.data['missing']:
            field, reason = line.split(': ', 1)
            self.assertIn({'field': field, 'reason': reason}, missing)
        self.assertEqual(rows(self.db, 'SELECT * FROM run_labels'), [])

    def test_every_view_returns_the_expected_numbers(self):
        run = one(self.db, 'SELECT * FROM v_runs')
        self.assertEqual((run['run'], run['state'], run['labels']), ('k1', 'verified', '{}'))
        self.assertNotIn('report_json', run)
        usage = {(r['model'], r['provider']): r for r in rows(self.db, 'SELECT * FROM v_model_usage')}
        self.assertEqual(set(usage), {('coder-model', 'stub-provider'), ('free-model', 'stub-provider')})
        priced, free = usage[('coder-model', 'stub-provider')], usage[('free-model', 'stub-provider')]
        self.assertEqual((priced['sessions'], priced['sessions_without_cost'], priced['tokens_input'], priced['tokens_output']),
                         (6, 0, 600, 300))
        self.assertAlmostEqual(priced['cost_usd'], 6 * tr.WORKER_COST, places=6)
        self.assertEqual((free['sessions'], free['sessions_without_cost'], free['tokens_input']), (1, 1, 100))
        self.assertIsNone(free['cost_usd'], 'a model without a price adds nothing and is not 0')
        kinds = {(r['kind'], r['role']): r for r in rows(self.db, 'SELECT * FROM v_node_kinds')}
        self.assertEqual(set(kinds), {('build', 'build'), ('acceptance', 'acceptance'), ('review', 'review')})
        self.assertEqual((kinds[('build', 'build')]['nodes'], kinds[('build', 'build')]['nodes_repaired']), (2, 0))
        self.assertEqual((kinds[('acceptance', 'acceptance')]['nodes'], kinds[('acceptance', 'acceptance')]['share_repaired']), (1, 1.0))
        self.assertEqual(kinds[('review', 'review')]['nodes_repaired'], 1)
        build = [n for n in self.data['nodes'] if n['kind'] == 'build']
        self.assertAlmostEqual(kinds[('build', 'build')]['seconds_sum'], sum(n['seconds'] for n in build))
        self.assertAlmostEqual(kinds[('build', 'build')]['seconds_avg'], sum(n['seconds'] for n in build) / 2)
        self.assertAlmostEqual(kinds[('review', 'review')]['cost_sum'], self.data['nodes'][3]['cost']['usd'], places=6)
        self.assertEqual(rows(self.db, 'SELECT * FROM v_tools'), [], 'the stub leaves no stream, so no events')

    def test_sync_twice_gives_the_same_rows(self):
        copy = os.path.join(support.temp_dir(self), 'copy.db')
        shutil.copy(self.db, copy)
        before = {t: rows(copy, f'SELECT COUNT(*) AS n FROM {t}')[0]['n'] for t in TABLES}
        for _ in range(2):
            store.sync_run(self.s.folder('k1'), db=copy)
        after = {t: rows(copy, f'SELECT COUNT(*) AS n FROM {t}')[0]['n'] for t in TABLES}
        self.assertEqual(before, after)
        self.assertEqual(after['runs'], 1)
        self.assertEqual(rows(copy, 'SELECT run_key FROM runs')[0]['run_key'], self.key, 'the run keeps its key')

    def test_the_database_file_does_not_confuse_status_or_the_page(self):
        self.assertTrue(os.path.isfile(self.db))
        code, out, err = self.s.command('status', '--json')
        self.assertEqual(code, 0, err)
        self.assertEqual([r['name'] for r in json.loads(out)['runs']], ['k1'])
        code, out, err = self.s.command('status')
        self.assertEqual(code, 0, err)
        self.assertNotIn('pangoloop.db', out)
        from pangoloop import view
        saved = view.RUNS
        view.RUNS = self.s.runs
        try:
            names = [r['name'] for r in view.list_runs()]
        finally:
            view.RUNS = saved
        self.assertEqual(names, ['k1'])

    def test_db_schema_and_path(self):
        env = dict(self.s.env)
        code, out, err = self.s.command('db', 'schema')
        self.assertEqual(code, 0, err)
        for name, line in store.DESCRIPTIONS.items():
            self.assertIn(f'  {name}: {line}', out)
        for table in TABLES + VIEWS:
            self.assertIn(table, out)
        self.assertIn('run_key, project, run, folder', out)
        code, out, err = self.s.command('db', 'path')
        self.assertEqual(code, 0, err)
        self.assertEqual(out.strip(), f'{self.db} (exists)')
        self.assertEqual(env, self.s.env)


class Reading(unittest.TestCase):
    """`db query`: one SELECT, read-only."""

    @classmethod
    def setUpClass(cls):
        cls.s = known_scene(Shim(cls.addClassCleanup))
        cls.db = os.path.join(cls.s.runs, 'pangoloop.db')

    def fingerprint(self):
        conn = sqlite3.connect(self.db)
        try:
            return hashlib.sha256('\n'.join(conn.iterdump()).encode()).hexdigest()
        finally:
            conn.close()

    def test_a_select_works_as_a_table_and_as_json(self):
        code, out, err = self.s.command('db', 'query', 'SELECT run, state, sessions FROM runs')
        self.assertEqual(code, 0, err)
        self.assertRegex(out.splitlines()[0], r'^run\s+state\s+sessions$')
        self.assertRegex(out, r'(?m)^k1\s+verified\s+7$')
        code, out, err = self.s.command('db', 'query', 'WITH x AS (SELECT node FROM nodes) SELECT COUNT(*) AS n FROM x;', '--json')
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out), [{'n': 4}])
        code, out, err = self.s.command('db', 'query', "SELECT 'a''b;c' AS s", '--json')
        self.assertEqual(json.loads(out), [{'s': "a'b;c"}], 'a semicolon inside a string is no second statement')

    def test_the_limit(self):
        code, out, err = self.s.command('db', 'query', 'SELECT worker FROM workers', '--limit', '3')
        self.assertEqual(code, 0, err)
        self.assertEqual(len([l for l in out.splitlines() if l.strip() and not l.startswith(('-', 'worker', '('))]), 3)
        self.assertIn('more not shown', out)
        code, out, err = self.s.command('db', 'query', "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 500) "
                                        "SELECT i FROM n", '--json')
        self.assertEqual(len(json.loads(out)), 200, 'at most 200 rows by default')

    def test_what_is_not_one_select_is_refused_and_the_file_is_unchanged(self):
        before = self.fingerprint()
        bad = ['DELETE FROM runs', 'PRAGMA user_version = 5', "ATTACH DATABASE '/tmp/x.db' AS y", 'SELECT 1; SELECT 2',
               'SELECT 1; DELETE FROM runs', 'SELECT 1 -- DELETE FROM runs', '/* x */ SELECT 1', 'SELECT /* x */ 1', 'DROP TABLE runs',
               'INSERT INTO meta VALUES (1, 2)', 'WITH x AS (SELECT 1) DELETE FROM runs', 'UPDATE runs SET state = 1', '',
               'SELECT * FROM runs WHERE run = "k1; DELETE FROM runs']
        for text in bad:
            code, out, err = self.s.command('db', 'query', text)
            self.assertEqual(code, 2, (text, out, err))
            self.assertEqual(out, '', text)
            self.assertTrue(err.strip(), text)
            with self.assertRaises(store.StoreError, msg=text):
                store.query(self.db, text)
        self.assertEqual(self.fingerprint(), before)
        self.assertEqual(one(self.db, 'SELECT COUNT(*) AS n FROM runs')['n'], 1)
        self.assertFalse(os.path.exists(os.path.join('/tmp', 'x.db')))

    def test_the_example_queries_of_the_setup_guide_run(self):
        import re
        text = support.public_document('docs', 'SETUP.md')
        queries = re.findall(r'(?m)^pangoloop db query "(.*)"$', text)
        self.assertEqual(len(queries), 4)
        for query in queries:
            columns, found, more = store.query(self.db, query)
            self.assertTrue(columns, query)

    def test_a_missing_file_is_said(self):
        code, out, err = self.s.command('db', 'path')
        self.assertEqual(code, 0)
        with self.assertRaises(store.StoreError):
            store.query(os.path.join(support.temp_dir(self), 'no.db'), 'SELECT 1')


class Engine(unittest.TestCase):
    def test_a_run_ends_verified_when_the_record_cannot_be_written(self):
        home = support.temp_dir(self)
        broken = os.path.join(home, 'a-folder-not-a-file')
        os.makedirs(broken)
        s = tr.Scene(self, helpers.node_text('a'))
        s.env['PANGOLOOP_DB'] = broken
        code, output = s.finish(s.start('r1'))
        self.assertEqual(code, 0, output)
        self.assertIn('telemetry: not written:', output)
        self.assertIn('run pangoloop db sync later', output)
        self.assertEqual(s.report('r1')['verdict'], 'verified')
        self.assertEqual(json.load(open(os.path.join(s.folder('r1'), 'result.json')))['verdict'], 'verified')
        self.assertEqual(os.listdir(broken), [])

    def test_turned_off_nothing_is_made(self):
        s = tr.Scene(self, helpers.node_text('a'))
        s.env['PANGOLOOP_DB'] = 'none'
        code, output = s.finish(s.start('n1'))
        self.assertEqual(code, 0, output)
        self.assertNotIn('telemetry', output)
        self.assertEqual(sorted(set(os.listdir(s.runs)) - {'.slots'}), ['n1'])   # `.slots` holds the run's lock, no record
        code, out, err = s.command('db', 'path')
        self.assertEqual(code, 0, err)
        self.assertIn('turned off', out)
        code, out, err = s.command('db', 'sync')
        self.assertEqual(code, 2)
        self.assertEqual(sorted(set(os.listdir(s.runs)) - {'.slots'}), ['n1'])

    def test_the_file_can_be_named_by_the_variable(self):
        home = support.temp_dir(self)
        db = os.path.join(home, 'deep', 'folder', 'mine.db')
        s = tr.Scene(self, helpers.node_text('a'))
        s.env['PANGOLOOP_DB'] = db
        code, output = s.finish(s.start('v1'))
        self.assertEqual(code, 0, output)
        self.assertEqual(one(db, 'SELECT state FROM runs')['state'], 'verified')
        self.assertEqual(sorted(set(os.listdir(s.runs)) - {'.slots'}), ['v1'])

    def test_four_runs_ending_at_the_same_time_all_get_in(self):
        home = support.temp_dir(self)
        db = os.path.join(home, 'shared.db')
        scenes = []
        for number in range(4):
            s = tr.Scene(self, helpers.node_text('a'), helpers.node_text('b', deps='a'))
            s.env['PANGOLOOP_DB'] = db
            scenes.append(s)
        processes = [s.start(f'p{number}') for number, s in enumerate(scenes)]
        for s, process in zip(scenes, processes):
            code, output = s.finish(process)
            self.assertEqual(code, 0, output)
            self.assertNotIn('telemetry', output)
            self.assertNotIn('locked', output)
        self.assertEqual(sorted(r['run'] for r in rows(db, 'SELECT run FROM runs')), ['p0', 'p1', 'p2', 'p3'])
        self.assertEqual(rows(db, 'SELECT COUNT(*) AS n FROM workers')[0]['n'], 8)
        self.assertEqual(rows(db, "SELECT COUNT(*) AS n FROM runs WHERE state = 'verified'")[0]['n'], 4)

    def test_a_live_run_is_written_and_replaced_at_its_end(self):
        s = tr.Scene(self, helpers.node_text('a'), helpers.node_text('b', deps='a'), behavior={'b': ['delay:3']})
        db = os.path.join(support.temp_dir(self), 'live.db')
        s.env['PANGOLOOP_DB'] = db
        process = s.start('live')
        s.wait_for(os.path.join(s.stub, 'calls.jsonl'))
        for _ in range(200):
            if len(open(os.path.join(s.stub, 'calls.jsonl')).readlines()) >= 2:
                break
            time.sleep(0.05)
        store.sync_run(s.folder('live'), db=db)
        row = one(db, 'SELECT * FROM runs')
        self.assertEqual(row['state'], 'running')
        self.assertIsNone(row['verdict'])
        self.assertIsNone(row['ended'])
        self.assertLess(rows(db, 'SELECT COUNT(*) AS n FROM workers')[0]['n'], 2 + 1)
        code, output = s.finish(process)
        self.assertEqual(code, 0, output)
        row = one(db, 'SELECT * FROM runs')
        self.assertEqual((row['state'], row['verdict']), ('verified', 'verified'))
        self.assertEqual(rows(db, 'SELECT COUNT(*) AS n FROM runs')[0]['n'], 1)
        self.assertEqual(sorted(w['node'] for w in rows(db, 'SELECT node FROM workers')), ['a', 'b'])
        self.assertEqual(rows(db, "SELECT COUNT(*) AS n FROM nodes WHERE state = 'accepted'")[0]['n'], 2)


class Sync(unittest.TestCase):
    def test_db_sync_picks_up_skips_and_forces(self):
        s = tr.Scene(self, helpers.node_text('a'))
        s.env['PANGOLOOP_DB'] = 'none'
        code, output = s.finish(s.start('s1'))
        self.assertEqual(code, 0, output)
        db = os.path.join(support.temp_dir(self), 'sync.db')
        s.env['PANGOLOOP_DB'] = db
        code, out, err = s.command('db', 'sync')
        self.assertEqual(code, 0, err)
        self.assertIn('synced: s1', out)
        self.assertIn('db sync: 1 synced, 0 up to date, 0 failed', out)
        self.assertEqual(one(db, 'SELECT state FROM runs')['state'], 'verified')
        code, out, err = s.command('db', 'sync')
        self.assertEqual(code, 0, err)
        self.assertIn('up to date: s1', out)
        self.assertIn('0 synced, 1 up to date', out)
        code, out, err = s.command('db', 'sync', '--force')
        self.assertIn('synced: s1', out)
        code, out, err = s.command('db', 'sync')
        self.assertIn('up to date: s1', out)
        time.sleep(0.05)
        with open(os.path.join(s.folder('s1'), 'note.txt'), 'w') as handle:   # a file of the run changes
            handle.write('x')
        future = time.time() + 5
        os.utime(os.path.join(s.folder('s1'), 'result.json'), (future, future))
        code, out, err = s.command('db', 'sync')
        self.assertIn('synced: s1', out, 'a changed file makes it stale')
        code, out, err = s.command('db', 'sync', '--run', 's1')
        self.assertIn('synced: s1', out)
        code, out, err = s.command('db', 'sync', '--run', 'nope')
        self.assertEqual(code, 2)
        self.assertEqual(rows(db, 'SELECT COUNT(*) AS n FROM runs')[0]['n'], 1)

    def test_add_labels_writes_both_files_by_rename_merges_and_syncs_the_record(self):
        s = tr.Scene(self, helpers.node_text('a'))
        s.env['PANGOLOOP_DB'] = 'none'
        code, output = s.finish(s.start('l1'))
        self.assertEqual(code, 0, output)
        folder = s.folder('l1')
        db = os.path.join(support.temp_dir(self), 'labels.db')
        with mock.patch.dict(os.environ, {'PANGOLOOP_DB': db}):
            self.assertIsNone(store.add_labels(folder, {'first': '1'}))
            self.assertIsNone(store.add_labels(folder, {'second': 'two', 'n': 3}))
            self.assertIsNone(store.add_labels(folder, {'second': 'changed'}))
        for file in ('state.json', 'result.json'):
            with open(os.path.join(folder, file)) as handle:
                self.assertEqual(json.load(handle)['labels'], {'first': '1', 'second': 'changed', 'n': '3'}, file)
            self.assertFalse(os.path.exists(os.path.join(folder, file + '.tmp')))
        self.assertEqual(json.loads(one(db, "SELECT labels FROM v_runs WHERE run = 'l1'")['labels']),
                         {'first': '1', 'second': 'changed', 'n': '3'})
        with mock.patch.dict(os.environ, {'PANGOLOOP_DB': 'none'}):   # the record turned off: the files are still written
            self.assertIsNone(store.add_labels(folder, {'third': 'x'}))
        with open(os.path.join(folder, 'state.json')) as handle:
            self.assertEqual(json.load(handle)['labels']['third'], 'x')
        with mock.patch.dict(os.environ, {'PANGOLOOP_DB': os.path.join(db, 'inside-a-file')}):   # the record cannot be written
            said = store.add_labels(folder, {'fourth': 'y'})
        self.assertIn('the record of runs was not written', said)
        with open(os.path.join(folder, 'result.json')) as handle:
            self.assertEqual(json.load(handle)['labels']['fourth'], 'y')

    def test_a_run_with_no_streams_note_and_no_events_flag(self):
        s = tr.Scene(self, helpers.node_text('a'))
        s.env['PANGOLOOP_DB'] = 'none'
        s.finish(s.start('e1'))
        db = os.path.join(support.temp_dir(self), 'ev.db')
        s.env['PANGOLOOP_DB'] = db
        code, out, err = s.command('db', 'sync', '--no-events')
        self.assertEqual(code, 0, err)
        self.assertEqual(one(db, 'SELECT events_synced FROM runs')['events_synced'], 0)
        code, out, err = s.command('db', 'sync', '--no-events')
        self.assertIn('up to date', out)
        code, out, err = s.command('db', 'sync')
        self.assertIn('synced: e1', out, 'a run synced without events is not up to date for a sync with them')
        self.assertEqual(one(db, 'SELECT events_synced FROM runs')['events_synced'], 1)

    def test_a_run_folder_that_cannot_be_read_does_not_stop_the_others(self):
        s = tr.Scene(self, helpers.node_text('a'))
        s.env['PANGOLOOP_DB'] = 'none'
        s.finish(s.start('g1'))
        os.makedirs(os.path.join(s.runs, 'half-made'))
        with open(os.path.join(s.runs, 'half-made', 'state.json'), 'w') as handle:
            handle.write('{not json')
        db = os.path.join(support.temp_dir(self), 'x.db')
        s.env['PANGOLOOP_DB'] = db
        code, out, err = s.command('db', 'sync')
        self.assertIn('synced: g1', out)
        self.assertIn('half-made', out + err)
        self.assertEqual(code, 0, 'a folder the report can read (with gaps) is written, the gaps being in `missing`')
        gaps = rows(db, "SELECT m.field FROM missing m JOIN runs r USING(run_key) WHERE r.run = 'half-made'")
        self.assertTrue(gaps)


def claude_line(**event) -> str:
    return json.dumps(event)


def claude_stream() -> list[str]:
    ts = '2026-12-01T10:00:0%dZ'
    usage = lambda i, o: {'input_tokens': i, 'output_tokens': o, 'cache_read_input_tokens': 1}
    return [
        claude_line(type='system', subtype='init', model='claude-x', timestamp=ts % 0),
        claude_line(type='assistant', timestamp=ts % 1, message={'id': 'm1', 'model': 'claude-x', 'usage': usage(11, 7), 'content': [
            {'type': 'text', 'text': f'thinking {MARKER}'},
            {'type': 'tool_use', 'id': 't1', 'name': 'Bash', 'input': {'command': f'echo {MARKER}'}}]}),
        claude_line(type='user', timestamp=ts % 2, message={'content': [
            {'type': 'tool_result', 'tool_use_id': 't1', 'content': f'{MARKER} output'}]}),
        claude_line(type='assistant', timestamp=ts % 3, message={'id': 'm2', 'model': 'claude-x', 'usage': usage(20, 3), 'content': [
            {'type': 'tool_use', 'id': 't2', 'name': 'Read', 'input': {'file_path': '/x'}}]}),
        claude_line(type='user', timestamp=ts % 4, message={'content': [
            {'type': 'tool_result', 'tool_use_id': 't2', 'is_error': True, 'content': [{'type': 'text', 'text': f'{MARKER} fail'}]}]}),
        f'{{broken line {MARKER}',
        claude_line(type='mystery', x=1),
        claude_line(type='assistant', timestamp=ts % 5, message={'id': 'm3', 'model': 'claude-x', 'usage': usage(5, 2), 'content': [
            {'type': 'text', 'text': 'abc'}]}),
        claude_line(type='assistant', timestamp=ts % 5, message={'id': 'm3', 'model': 'claude-x', 'usage': usage(5, 2), 'content': [
            {'type': 'tool_use', 'id': 't3', 'name': 'Edit', 'input': {}}]}),
        claude_line(type='system', subtype='permission_denied', tool_name='Write', message=MARKER, timestamp=ts % 6),
        claude_line(type='result', subtype='success', is_error=False, result=f'done {MARKER}', timestamp=ts % 7,
                    usage={'input_tokens': 36, 'output_tokens': 12}, num_turns=3),
    ]


def hermes_stream() -> list[str]:
    return [
        claude_line(type='system', subtype='init', model='m', timestamp=1790000000.5),
        claude_line(type='text', text=f'hello {MARKER}', timestamp=1790000001.5),
        claude_line(type='tool_use', name='terminal', input={'command': f'ls {MARKER}'}, timestamp=1790000002.5),
        claude_line(type='tool_result', name='terminal', output=f'{MARKER} out', is_error=False, duration_ms=5, timestamp=1790000003.5),
        claude_line(type='tool_use', name='read_file', input={'path': 'x'}, timestamp=1790000004.5),
        claude_line(type='tool_result', name='read_file', output=f'err {MARKER}', is_error=True, timestamp=1790000005.5),
        f'not json at all {MARKER}',
        claude_line(type='result', text='done', exit_code=0, tokens={'input': 9, 'output': 4}, timestamp=1790000006.5),
    ]


class Events(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.s = known_scene(Shim(cls.addClassCleanup))

    def synced(self, runner, lines):
        """A copy of the finished run whose first worker has a stream in the given runner's format; returns (db, key, tag)."""
        home = support.temp_dir(self)
        folder = os.path.join(home, 'k1')
        shutil.copytree(self.s.folder('k1'), folder)
        with open(os.path.join(folder, 'runner'), 'w') as handle:
            handle.write(runner + '\n')
        tag = self.s.report('k1')['nodes'][0]['workers'][0]['worker']
        with open(os.path.join(folder, 'workers', tag, 'events.jsonl'), 'w') as handle:
            handle.write('\n'.join(lines) + '\n')
        with open(os.path.join(folder, 'workers', tag, 'prompt.txt'), 'a') as handle:
            handle.write(f'\n{MARKER}\n')
        db = os.path.join(home, 'events.db')
        summary = store.sync_run(folder, db=db)
        return db, summary['run_key'], tag

    def nothing_holds_the_marker(self, db):
        conn = sqlite3.connect(db)
        try:
            tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
            for table in tables:
                for record in conn.execute(f'SELECT * FROM {table}'):
                    for value in record:
                        self.assertNotIn(MARKER, str(value), table)
        finally:
            conn.close()
        with open(db, 'rb') as handle:
            self.assertNotIn(MARKER.encode(), handle.read(), 'not even in the raw file')

    def test_claude_code_stream(self):
        db, key, tag = self.synced('claude-code', claude_stream())
        events = rows(db, 'SELECT * FROM worker_events WHERE worker = ? ORDER BY seq', tag)
        got = [(e['kind'], e['name'], e['ok']) for e in events]
        self.assertEqual(got, [
            ('other', 'system/init', None), ('model', 'claude-x', None), ('tool_call', 'Bash', None), ('tool_result', 'Bash', 1),
            ('model', 'claude-x', None), ('tool_call', 'Read', None), ('tool_result', 'Read', 0), ('other', 'unparsed', None),
            ('other', 'mystery', None), ('model', 'claude-x', None), ('tool_call', 'Edit', None), ('error', 'Write', 0),
            ('other', 'result', None)])
        self.assertEqual([e['seq'] for e in events], list(range(13)))
        model1, bash, result1, _, read, result2 = events[1:7]
        self.assertEqual((model1['tokens_input'], model1['tokens_output'], model1['output_chars']), (11, 7, len(f'thinking {MARKER}')))
        self.assertEqual(bash['input_chars'], len(json.dumps({'command': f'echo {MARKER}'})))
        self.assertEqual(result1['output_chars'], len(f'{MARKER} output'))
        self.assertEqual(result2['output_chars'], len(f'{MARKER} fail'))
        self.assertEqual(events[9]['tokens_input'], 5, 'a message in two events is one model call')
        self.assertIsNone(events[10]['tokens_input'])
        self.assertGreater(events[1]['at'], 1.7e9)
        self.assertEqual(events[1]['at'] - events[0]['at'], 1.0)
        self.assertIsNone(events[7]['at'], 'a broken line has no time')
        self.assertIsNone(events[8]['output_chars'])
        self.assertEqual((events[12]['tokens_input'], events[12]['tokens_output']), (36, 12), 'the result row has the totals')
        self.assertEqual(one(db, 'SELECT events_synced FROM runs')['events_synced'], 1)
        self.nothing_holds_the_marker(db)
        tools = {r['tool']: r for r in rows(db, 'SELECT * FROM v_tools')}
        self.assertEqual({t: (r['calls'], r['failed_calls']) for t, r in tools.items()}, {'Bash': (1, 0), 'Read': (1, 1), 'Edit': (1, 0)})
        self.assertEqual(tools['Bash']['avg_output_chars'], len(f'{MARKER} output'))
        self.assertEqual(tools['Read']['model'], 'coder-model')
        self.assertIsNone(tools['Edit']['avg_output_chars'], 'a call with no result has no size')

    def test_hermes_stream(self):
        db, key, tag = self.synced('hermes', hermes_stream())
        events = rows(db, 'SELECT * FROM worker_events WHERE worker = ? ORDER BY seq', tag)
        self.assertEqual([(e['kind'], e['name'], e['ok']) for e in events], [
            ('other', 'system/init', None), ('model', None, None), ('tool_call', 'terminal', None), ('tool_result', 'terminal', 1),
            ('tool_call', 'read_file', None), ('tool_result', 'read_file', 0), ('other', 'unparsed', None), ('other', 'result', None)])
        self.assertEqual(events[1]['output_chars'], len(f'hello {MARKER}'))
        self.assertIsNone(events[1]['tokens_input'], 'the stream states no tokens of a message')
        self.assertEqual(events[3]['output_chars'], len(f'{MARKER} out'))
        self.assertEqual(events[2]['input_chars'], len(json.dumps({'command': f'ls {MARKER}'})))
        self.assertEqual(events[1]['at'], 1790000001.5)
        self.assertEqual((events[7]['tokens_input'], events[7]['tokens_output']), (9, 4))
        self.nothing_holds_the_marker(db)

    def test_an_unknown_runner_and_odd_shapes_never_raise(self):
        lines = ['{"type": "x"}', '[1, 2]', 'null', '"text"', '{"type": 5}', '{"type": "assistant", "message": 3}',
                 '{"type": "user", "message": {"content": "plain"}}', '{"type": "assistant", "message": {"content": [1, "a", null]}}', '']
        for runner in ('something-else', 'claude-code', 'hermes'):
            db, key, tag = self.synced(runner, lines)
            events = rows(db, 'SELECT kind FROM worker_events WHERE worker = ?', tag)
            self.assertEqual(len(events), 8, runner)   # one row per line that is not empty, whatever its shape
            self.assertTrue(all(e['kind'] in ('model', 'tool_call', 'tool_result', 'error', 'other') for e in events))

    def test_resync_replaces_the_events_of_a_worker(self):
        db, key, tag = self.synced('claude-code', claude_stream())
        first = rows(db, 'SELECT COUNT(*) AS n FROM worker_events')[0]['n']
        folder = one(db, 'SELECT folder FROM runs')['folder']
        with open(os.path.join(folder, 'workers', tag, 'events.jsonl'), 'w') as handle:
            handle.write(claude_line(type='result', is_error=True, result='x') + '\n')
        store.sync_run(folder, db=db)
        self.assertEqual(rows(db, 'SELECT kind, name FROM worker_events'), [{'kind': 'error', 'name': 'result'}])
        self.assertGreater(first, 1)
        store.sync_run(folder, events=False, db=db)
        self.assertEqual(rows(db, 'SELECT COUNT(*) AS n FROM worker_events')[0]['n'], 1, 'a sync without events leaves them')
        self.assertEqual(one(db, 'SELECT events_synced FROM runs')['events_synced'], 1)

    def test_a_big_stream_is_written_in_seconds(self):
        home = support.temp_dir(self)
        folder = os.path.join(home, 'k1')
        shutil.copytree(self.s.folder('k1'), folder)
        with open(os.path.join(folder, 'runner'), 'w') as handle:
            handle.write('claude-code\n')
        tag = self.s.report('k1')['nodes'][0]['workers'][0]['worker']
        line = claude_line(type='assistant', timestamp='2026-12-01T10:00:01Z', message={'id': 'm', 'usage': {'input_tokens': 1}, 'content': [
            {'type': 'tool_use', 'id': 't', 'name': 'Bash', 'input': {'command': 'ls'}}]})
        with open(os.path.join(folder, 'workers', tag, 'events.jsonl'), 'w') as handle:
            for number in range(100_000):
                handle.write(line.replace('"m"', f'"m{number}"') + '\n')
                handle.write(claude_line(type='user', message={'content': [{'type': 'tool_result', 'tool_use_id': 't', 'content': 'ok'}]}) + '\n')
        began = time.time()
        summary = store.sync_run(folder, db=os.path.join(home, 'big.db'))
        took = time.time() - began
        self.assertEqual(summary['events'], 300_000, 'a model row, a call and a result per pair')
        self.assertLess(took, 60, f'{took:.1f}s')
        print(f'  [200,000 lines synced in {took:.1f}s]', file=sys.stderr)


def edit_json(path, change):
    with open(path) as handle:
        data = json.load(handle)
    change(data)
    with open(path, 'w') as handle:
        json.dump(data, handle)


def copy_with_stream(test, scene, lines, runner=None, strip_usage=False, project=None, home=None):
    """A copy of the finished run `k1` with a stream in its first worker's folder. `runner` None removes the runner from the files
    (an older engine); `strip_usage` removes the first worker's usage from its record; `project` changes the run's project."""
    home = home or support.temp_dir(test)
    folder = os.path.join(home, 'k1')
    shutil.copytree(scene.folder('k1'), folder)
    tag = scene.report('k1')['nodes'][0]['workers'][0]['worker']
    if os.path.exists(os.path.join(folder, 'runner')):
        os.remove(os.path.join(folder, 'runner'))
    if runner:
        with open(os.path.join(folder, 'runner'), 'w') as handle:
            handle.write(runner + '\n')

    def state(data):
        data.pop('runner', None)
        if project:
            data['project'] = project
            data['repo'] = project
        for record in (data.get('records') or data.get('workers') or []):
            if strip_usage and record.get('worker') == tag:
                record.pop('usage', None)
    for name in ('state.json', 'result.json'):
        edit_json(os.path.join(folder, name), state)
    if lines is not None:
        with open(os.path.join(folder, 'workers', tag, 'events.jsonl'), 'w') as handle:
            handle.write('\n'.join(lines) + '\n')
    return folder, tag


def subprocess_run(scene, env, *args):
    done = subprocess.run([sys.executable, '-m', 'pangoloop', *args], capture_output=True, text=True,
                          env=support.clean_environment(**env), cwd=scene.home, timeout=120)
    return done.returncode, done.stdout, done.stderr


class StreamFacts(unittest.TestCase):
    """Old run folders: no runner recorded, streamed text fragments, tokens only in the stream, no price recorded."""

    @classmethod
    def setUpClass(cls):
        cls.s = known_scene(Shim(cls.addClassCleanup), models={'b': 'free-model'})

    def sync(self, lines, **options):
        home = support.temp_dir(self)
        folder, tag = copy_with_stream(self, self.s, lines, home=home, **options)
        db = os.path.join(home, 'x.db')
        store.sync_run(folder, db=db)
        return db, tag, folder

    def test_a_run_with_no_runner_gets_the_reader_of_the_streams_shape(self):
        for lines, label in ((hermes_stream(), 'hermes (by shape)'), (claude_stream(), 'claude-code (by shape)'),
                             (['{"type": "x"}', 'broken'], 'plain')):
            db, tag, _ = self.sync(lines)
            self.assertIsNone(one(db, 'SELECT runner FROM runs')['runner'])
            self.assertEqual(one(db, 'SELECT events_reader FROM workers WHERE worker = ?', tag)['events_reader'], label)
        db, tag, _ = self.sync(claude_stream(), runner='claude-code')
        self.assertEqual(one(db, 'SELECT events_reader FROM workers WHERE worker = ?', tag)['events_reader'], 'claude-code (runner)')
        db, tag, _ = self.sync(hermes_stream(), runner='some-new-runner')
        self.assertEqual(one(db, 'SELECT events_reader FROM workers WHERE worker = ?', tag)['events_reader'], 'hermes (by shape)')
        kinds = {r['kind'] for r in rows(db, 'SELECT kind FROM worker_events')}
        self.assertIn('tool_call', kinds)
        db, tag, _ = self.sync(None)
        self.assertIsNone(one(db, 'SELECT events_reader FROM workers WHERE worker = ?', tag)['events_reader'])

    def test_consecutive_text_fragments_are_one_model_row(self):
        text = lambda t: claude_line(type='text', text=t, timestamp=1790000000.0)
        lines = [text('ab'), text('cde'), text('f'), claude_line(type='tool_use', name='terminal', input={}),
                 claude_line(type='tool_result', name='terminal', output='x'), text('gh'), text('ij'),
                 'broken', text('k')]
        db, tag, _ = self.sync(lines, runner='hermes')
        events = rows(db, 'SELECT * FROM worker_events WHERE worker = ? ORDER BY seq', tag)
        self.assertEqual([(e['kind'], e['output_chars'], e['chunks']) for e in events],
                         [('model', 6, 3), ('tool_call', None, None), ('tool_result', 1, None), ('model', 4, 2), ('other', None, None),
                          ('model', 1, 1)])
        self.assertEqual([e['seq'] for e in events], list(range(6)))
        self.assertEqual(events[0]['at'], 1790000000.0)
        db, tag, _ = self.sync(claude_stream(), runner='claude-code')
        self.assertEqual({e['chunks'] for e in rows(db, "SELECT chunks FROM worker_events WHERE kind = 'model'")}, {1})

    def test_tokens_come_from_the_stream_only_when_the_record_has_none(self):
        db, tag, folder = self.sync(claude_stream(), runner='claude-code', strip_usage=True)
        worker = one(db, 'SELECT * FROM workers WHERE worker = ?', tag)
        self.assertEqual((worker['tokens_input'], worker['tokens_output'], worker['tokens_source']), (36, 12, 'stream'))
        self.assertIsNone(worker['tokens_cache_read'], 'a kind the event does not state stays NULL')
        report_json = json.loads(one(db, 'SELECT report_json FROM runs')['report_json'])
        self.assertEqual(report_json['tokens']['input'], 600, 'the report is as the report gave it')
        run = one(db, 'SELECT * FROM runs')
        self.assertEqual((run['tokens_input'], run['tokens_output'], run['tokens_cache_read']), (636, 300 + 12, 60))
        first = report_json['nodes'][0]
        node = one(db, 'SELECT * FROM nodes WHERE node = ?', first['id'])
        self.assertEqual(node['tokens_input'], first['tokens']['input'] + 36)
        self.assertEqual(rows(db, 'SELECT DISTINCT tokens_source AS s FROM workers WHERE worker != ?', tag), [{'s': 'record'}])
        self.assertEqual(worker['model_calls_stream'], 3)
        self.assertEqual(worker['model_calls'], first['workers'][0]['model_calls'], "the runner's own number stays")
        db, tag, _ = self.sync(claude_stream(), runner='claude-code')   # a record with usage keeps its numbers
        worker = one(db, 'SELECT * FROM workers WHERE worker = ?', tag)
        self.assertEqual((worker['tokens_input'], worker['tokens_source']), (100, 'record'))
        db, tag, _ = self.sync(claude_stream()[:-1], runner='claude-code', strip_usage=True)   # no result event: nothing to take
        worker = one(db, 'SELECT * FROM workers WHERE worker = ?', tag)
        self.assertEqual((worker['tokens_input'], worker['tokens_source']), (None, None))

    def test_turns_of_the_stream(self):
        lines = [claude_line(type='text', text='a'), claude_line(type='tool_use', name='t', input={}),
                 claude_line(type='tool_use', name='t', input={}), claude_line(type='tool_result', name='t', output='1'),
                 claude_line(type='tool_result', name='t', output='2'), claude_line(type='text', text='b')]
        db, tag, _ = self.sync(lines, runner='hermes')
        self.assertEqual(one(db, 'SELECT model_calls_stream AS n FROM workers WHERE worker = ?', tag)['n'], 2)

    def test_prices_are_copied_and_estimate_a_cost_without_overwriting(self):
        home = support.temp_dir(self)
        db = os.path.join(home, 'priced.db')
        shutil.copy(os.path.join(self.s.runs, 'pangoloop.db'), db)
        config = os.path.join(home, 'pangoloop.toml')
        with open(config, 'w') as handle:
            handle.write('[prices]\n"free" = { input = 1, output = 2, cache_read = 0, cache_write = 0 }\n'
                         '"free-model" = { input = 10, output = 20, cache_read = 0, cache_write = 0 }\n')
        env = dict(self.s.env, PANGOLOOP_DB=db, PANGOLOOP_CONFIG=config)
        code, out, err = subprocess_run(self.s, env, 'db', 'sync')
        self.assertEqual(code, 0, err)
        self.assertIn('2 prices', out)
        self.assertEqual({r['model'] for r in rows(db, 'SELECT model FROM prices')}, {'free', 'free-model'})
        self.assertTrue(all(r['source'] for r in rows(db, 'SELECT source FROM prices')))
        priced = rows(db, 'SELECT * FROM v_workers_priced')
        free = [r for r in priced if r['model'] == 'free-model']
        self.assertEqual(len(free), 1)
        self.assertEqual((free[0]['cost_basis'], free[0]['price_model']), ('estimated', 'free-model'), 'the longest prefix wins')
        self.assertAlmostEqual(free[0]['cost_estimated_usd'], (100 * 10 + 50 * 20) / 1e6)
        self.assertIsNone(free[0]['cost_usd'], 'the table column is never overwritten with an estimate')
        self.assertIsNone(one(db, "SELECT cost_usd FROM workers WHERE model = 'free-model'")['cost_usd'])
        others = [r for r in priced if r['model'] == 'coder-model']
        self.assertTrue(others and all(r['cost_basis'] == 'recorded' and r['cost_estimated_usd'] is None for r in others))
        usage = {r['model']: r for r in rows(db, 'SELECT * FROM v_model_usage')}
        self.assertAlmostEqual(usage['free-model']['cost_estimated_usd'], (100 * 10 + 50 * 20) / 1e6)
        self.assertIsNone(usage['free-model']['cost_usd'])
        self.assertIsNone(usage['coder-model']['cost_estimated_usd'])
        with open(config, 'w') as handle:   # a configuration without prices empties the table
            handle.write('[limits]\nmax_parallel = 2\n')
        subprocess_run(self.s, env, 'db', 'sync')
        self.assertEqual(rows(db, 'SELECT * FROM prices'), [])
        free = [r for r in rows(db, 'SELECT * FROM v_workers_priced') if r['model'] == 'free-model']
        self.assertIsNone(free[0]['cost_basis'])
        self.assertIsNone(free[0]['cost_estimated_usd'])

    def test_the_all_projects_view_has_a_model_once(self):
        home = support.temp_dir(self)
        db = os.path.join(home, 'two.db')
        for number, project in enumerate(('/projects/one', '/projects/two')):
            folder, _ = copy_with_stream(self, self.s, None, project=project, home=os.path.join(home, f'p{number}'))
            store.sync_run(folder, db=db)
        per_project = rows(db, "SELECT project, sessions FROM v_model_usage WHERE model = 'coder-model'")
        self.assertEqual(sorted((r['project'], r['sessions']) for r in per_project), [('/projects/one', 6), ('/projects/two', 6)])
        self.assertEqual(rows(db, "SELECT sessions FROM v_model_usage_all WHERE model = 'coder-model'"), [{'sessions': 12}])


class Scope(unittest.TestCase):
    def test_scope_checks_and_frozen_files_are_in_the_record(self):
        s = tr.Scene(self, helpers.node_text('f', freeze='yes'), helpers.node_text('a', deps='f', write_scope='zzz.txt'), isolated=True)
        db = os.path.join(support.temp_dir(self), 'scope.db')
        s.env['PANGOLOOP_DB'] = db
        code, output = s.finish(s.start('sc'))
        data = s.report('sc')
        self.assertEqual(data['frozen'], {'f.txt': 'f'}, output)
        checks = [(node['id'], check) for node in data['nodes'] for check in node['scope_checks']]
        checks.sort(key=lambda item: item[0])
        self.assertTrue([c for n, c in checks if n == 'a' and c['files_outside']], 'the stub writes a.txt outside zzz.txt')
        got = rows(db, 'SELECT * FROM scope_checks ORDER BY node, position')
        self.assertEqual(len(got), len(checks))
        for row, (node, check) in zip(got, checks):
            self.assertEqual((row['node'], row['worker'], row['who'], row['scope']), (node, check['worker'], check['who'], check['scope']))
            self.assertEqual(json.loads(row['files_outside']), check['files_outside'])
            self.assertEqual((row['enforced'], row['second_call'], row['fixed']),
                             tuple(None if check.get(k) is None else int(check[k]) for k in ('enforced', 'second_call', 'fixed')))
            for key in ('still_outside', 'restored'):
                self.assertEqual(json.loads(row[key]) if row[key] else None, check.get(key))
            self.assertEqual(row['second_worker'], check.get('second_worker'))
        self.assertEqual(rows(db, 'SELECT path, node FROM frozen_files'), [{'path': 'f.txt', 'node': 'f'}])
        self.assertEqual(sorted(r['position'] for r in got if r['node'] == 'a'), list(range(len([1 for n, _ in checks if n == 'a']))))


class Labels(unittest.TestCase):
    def test_labels_are_on_the_run_in_the_report_and_the_table(self):
        s = known_scene(self, labels=('task=T-17', 'purpose=trial run with spaces'))
        want = {'task': 'T-17', 'purpose': 'trial run with spaces'}
        self.assertEqual(json.load(open(os.path.join(s.folder('k1'), 'state.json')))['labels'], want)
        self.assertEqual(json.load(open(os.path.join(s.folder('k1'), 'result.json')))['labels'], want)
        data = s.report('k1')
        self.assertEqual(data['labels'], want)
        db = os.path.join(s.runs, 'pangoloop.db')
        self.assertEqual({r['name']: r['value'] for r in rows(db, 'SELECT * FROM run_labels')}, want)
        self.assertEqual(json.loads(one(db, 'SELECT labels FROM v_runs')['labels']), want)
        found = rows(db, "SELECT run FROM runs JOIN run_labels USING (run_key) WHERE name = 'task' AND value = 'T-17'")
        self.assertEqual(found, [{'run': 'k1'}])

    def test_a_run_without_labels_has_an_empty_object(self):
        s = tr.Scene(self, helpers.node_text('a'))
        s.finish(s.start('nl'))
        self.assertEqual(s.report('nl')['labels'], {})
        self.assertEqual(json.load(open(os.path.join(s.folder('nl'), 'state.json')))['labels'], {})

    def test_a_resume_keeps_the_labels(self):
        s = tr.Scene(self, helpers.node_text('a'), helpers.node_text('b', deps='a'), behavior={'b': ['sleep', 'ok']})
        process = subprocess.Popen([sys.executable, tr.DRIVER, s.plan, s.repo, 'rs', '--label', 'task=T-9'], stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, text=True, env=support.clean_environment(**s.env), cwd=support.ROOT,
                                   start_new_session=True)
        s.processes.append(process)
        s.wait_for(os.path.join(s.stub, 'b.started'))
        os.killpg(process.pid, signal.SIGKILL)
        process.communicate(timeout=30)
        self.assertEqual(s.report('rs')['labels'], {'task': 'T-9'})
        done = subprocess.run([sys.executable, tr.DRIVER, s.plan, s.repo, 'rs', '--resume', '--label', 'extra=yes'], capture_output=True,
                              text=True, env=support.clean_environment(**s.env), cwd=support.ROOT, timeout=120)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(s.report('rs')['labels'], {'task': 'T-9', 'extra': 'yes'})
        db = os.path.join(s.runs, 'pangoloop.db')
        self.assertEqual({r['name']: r['value'] for r in rows(db, 'SELECT * FROM run_labels')}, {'task': 'T-9', 'extra': 'yes'})
        done = subprocess.run([sys.executable, '-m', 'pangoloop', 'resume', 'rs'], capture_output=True, text=True,
                              env=support.clean_environment(**s.env), cwd=s.home, timeout=120)
        self.assertEqual(s.report('rs')['labels'], {'task': 'T-9', 'extra': 'yes'}, 'a later resume keeps them too')

    def test_a_bad_label_stops_the_run_before_anything_is_made(self):
        for bad in ('no-equals', 'bad name=x', '=x', 'a=', 'a=line\nbreak', 'a=' + 'x' * 201, 'dup=1'):
            s = tr.Scene(self, helpers.node_text('a'))
            args = [sys.executable, tr.DRIVER, s.plan, s.repo, 'bad', '--label', bad]
            if bad == 'dup=1':
                args += ['--label', 'dup=2']
            done = subprocess.run(args, capture_output=True, text=True, env=support.clean_environment(**s.env), cwd=support.ROOT,
                                  timeout=120)
            self.assertEqual(done.returncode, 2, (bad, done.stdout, done.stderr))
            self.assertIn('label', done.stderr)
            self.assertFalse(os.path.exists(s.folder('bad')), bad)
        s = tr.Scene(self, helpers.node_text('a'))
        done = subprocess.run([sys.executable, '-m', 'pangoloop', 'run', s.plan, s.repo, 'bad2', '--label', 'x y=1'], capture_output=True,
                              text=True, env=support.clean_environment(**s.env), cwd=s.home, timeout=120)
        self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
        self.assertFalse(os.path.exists(s.folder('bad2')))

    def test_parsing(self):
        self.assertEqual(store.parse_labels(['a=1', 'b-c_d=x=y']), {'a': '1', 'b-c_d': 'x=y'})
        self.assertEqual(store.parse_labels(['k=' + 'x' * 200]), {'k': 'x' * 200})
        self.assertEqual(cli.take_labels(['p', '--label', 'a=1', '--detach', '--label=b=2']), (['p', '--detach'], ['a=1', 'b=2']))
        with self.assertRaises(SystemExit):
            cli.take_labels(['--label'])


class Facts(unittest.TestCase):
    """December 3, 2026: the record carries what the engine now states (limits, slot, landed, the waits, every command with its
    start, the verdicts with their workers, a request nobody answered), and a run that ends by a limit, an unanswered request or
    a stop still reaches the record."""

    def plan(self):
        return (helpers.node_text('a'), helpers.node_text('b'),
                helpers.script_node('sc', 'run `true` ; run `echo hi`', deps='a, b'),
                helpers.node_text('acc', role='acceptance', deps='sc', VERIFY='`true`', exclusive='bench', fix_rounds='1'),
                helpers.node_text('rev', role='review', category='review', deps='acc'))

    def test_the_columns_agree_with_the_report(self):
        s = tr.Scene(self, *self.plan(), isolated=True, behavior={'rev': ['changes', 'pass']})
        s.env.update(SG_INTEGRATION_CHECK='true', PANGOLOOP_RUN_SECONDS='5000', PANGOLOOP_MAX_COST_USD='9.5',
                     PANGOLOOP_MAX_WORKERS_PROJECT='2')
        code, output = s.finish(s.start('f1'))
        self.assertEqual(code, 0, output)
        self.assertEqual(s.command('land', 'f1')[0], 0)
        self.assertEqual(s.command('db', 'sync', '--run', 'f1')[0], 0)
        data = s.report('f1')
        db = os.path.join(s.runs, 'pangoloop.db')
        run = one(db, 'SELECT * FROM runs')
        self.assertEqual((run['slot'], run['run_seconds_limit'], run['max_cost_usd_limit']), ('0', 5000.0, 9.5))
        self.assertTrue(data['landed_at'] and data['landed_on'])
        self.assertEqual((run['landed'], run['landed_at'], run['landed_on']), (1, data['landed_at'], data['landed_on']))
        view = one(db, 'SELECT slot, landed_on, run_seconds_limit FROM v_runs')
        self.assertEqual((view['slot'], view['landed_on'], view['run_seconds_limit']), ('0', data['landed_on'], 5000.0))
        acc = one(db, "SELECT * FROM nodes WHERE node = 'acc'")
        self.assertEqual((json.loads(acc['exclusive']), acc['fix_rounds_limit']), (['bench'], 1))
        self.assertIsInstance(acc['exclusive_wait_seconds'], float)
        plain = one(db, "SELECT * FROM nodes WHERE node = 'a'")
        self.assertEqual((plain['exclusive'], plain['exclusive_wait_seconds'], plain['fix_rounds_limit']), (None, None, None))
        # the stand-in worker states no wait (it takes no place); a worker that waited is written as the report says it
        self.assertTrue(all(w['project_wait_seconds'] is None for w in rows(db, 'SELECT * FROM workers')))
        waited = json.loads(json.dumps(data))
        waited['nodes'][0]['workers'][0]['project_wait_seconds'] = 1.5
        found = store.rows_of_run(s.folder('f1'), waited)
        self.assertEqual(found['workers'][0][-1], 1.5)
        # every command of every kind, each with its start
        commands = rows(db, 'SELECT * FROM commands ORDER BY node, position')
        kinds = {(c['node'], c['kind']) for c in commands}
        self.assertLessEqual({('sc', 'script'), ('acc', 'acceptance')}, kinds)
        self.assertTrue([c for c in commands if c['kind'] == 'integration' and c['what'] == 'true'], 'the integration check, as a command')
        self.assertEqual([c['what'] for c in commands if c['node'] == 'sc'], ['true', 'echo hi'])
        for command in commands:
            self.assertGreater(command['started_epoch'], 1e9, command)
            self.assertEqual(command['started'], store.epoch_text(command['started_epoch'])[0])
        reported = [c for node in data['nodes'] for c in (node['commands'] if isinstance(node['commands'], list) else [])]
        self.assertEqual(len(commands), len(reported), 'one row for each command of the report, no stand-in')
        # the reviews, straight from the report
        reviews = rows(db, 'SELECT * FROM reviews ORDER BY round')
        node = next(n for n in data['nodes'] if n['id'] == 'rev')
        self.assertEqual([(r['node'], r['worker'], r['verdict'], r['findings']) for r in reviews],
                         [('rev', x['worker'], x['verdict'], x['findings']) for x in node['reviews']])

    def run_ending(self, test_env, name, behavior=None, plan=None):
        s = tr.Scene(self, *(plan or (helpers.node_text('a'), helpers.node_text('b', deps='a'))), behavior=behavior)
        s.env.update(test_env)
        return s, s.finish(s.start(name))

    def test_a_run_that_ends_by_the_time_limit_is_recorded(self):
        s, (code, output) = self.run_ending({'PANGOLOOP_RUN_SECONDS': '0.001'}, 't1')
        self.assertEqual(code, 1, output)
        run = one(os.path.join(s.runs, 'pangoloop.db'), 'SELECT * FROM runs')
        self.assertEqual((run['run'], run['verdict'], run['stop_reason'], run['run_seconds_limit']), ('t1', 'not_verified', 'time limit', 0.001))

    def test_a_run_that_ends_for_want_of_an_answer_is_recorded_with_its_open_request(self):
        s, (code, output) = self.run_ending({'SG_HUMAN_WAIT_SECONDS': '1', 'PANGOLOOP_COORDINATOR_WAIT_SECONDS': '0'}, 'n1',
                                            behavior={'a': ['ask-coordinator', 'ok']})
        self.assertEqual(code, 1, output)
        db = os.path.join(s.runs, 'pangoloop.db')
        run = one(db, 'SELECT * FROM runs')
        self.assertEqual((run['verdict'], run['stop_reason']), ('no_answer_from_human', 'no_answer_from_human'))
        ask = one(db, 'SELECT * FROM requests')
        self.assertEqual((ask['id'], ask['for_whom'], ask['state']), ('a-1', 'coordinator', 'open'))
        self.assertRegex(ask['no_answer_at'], r'^\d{4}-\d\d-\d\dT')

    def test_a_run_that_is_stopped_is_recorded(self):
        s = tr.Scene(self, helpers.node_text('a'), helpers.node_text('b', deps='a'), behavior={'b': ['sleep']})
        process = s.start('s1')
        s.wait_for(os.path.join(s.stub, 'b.started'))
        os.kill(process.pid, signal.SIGTERM)
        process.communicate(timeout=60)
        run = one(os.path.join(s.runs, 'pangoloop.db'), 'SELECT * FROM runs')
        self.assertEqual((run['run'], run['verdict'], run['stop_reason']), ('s1', 'stopped', 'stopped'))


class Schema(unittest.TestCase):
    def test_migration_5_adds_the_columns_to_a_file_of_version_4(self):
        conn = sqlite3.connect(':memory:', isolation_level=None)
        store.migrate(conn, 4)
        self.assertEqual(store.schema_version(conn), 4)
        conn.execute("INSERT INTO runs(project, run, slot) VALUES ('p', 'r', 'x')")
        store.migrate(conn)
        self.assertEqual(store.schema_version(conn), store.LATEST)
        self.assertGreaterEqual(store.LATEST, 5)
        have = lambda table: {row[1] for row in conn.execute(f'PRAGMA table_info({table})')}
        self.assertLessEqual({'landed_at', 'landed_on', 'run_seconds_limit', 'max_cost_usd_limit'}, have('runs'))
        self.assertLessEqual({'exclusive', 'exclusive_wait_seconds', 'fix_rounds_limit'}, have('nodes'))
        self.assertIn('project_wait_seconds', have('workers'))
        self.assertIn('started_epoch', have('commands'))
        self.assertLessEqual({'findings'}, have('reviews'))
        self.assertIn('no_answer_at', have('requests'))
        self.assertEqual(conn.execute("SELECT run, slot, landed_at FROM v_runs").fetchall(), [('r', 'x', None)], 'the old row stays')

    def test_migration_8_adds_the_waited_seconds_and_the_reason_a_cost_is_unknown(self):
        conn = sqlite3.connect(':memory:', isolation_level=None)
        store.migrate(conn, 7)
        conn.execute("INSERT INTO runs(project, run, slot) VALUES ('p', 'r', 'x')")
        store.migrate(conn)
        self.assertGreaterEqual(store.LATEST, 8)
        have = {row[1] for row in conn.execute('PRAGMA table_info(runs)')}
        self.assertLessEqual({'waited_seconds', 'working_seconds', 'cost_unknown_reason'}, have)
        self.assertEqual(conn.execute('SELECT run, waited_seconds, working_seconds, cost_unknown_reason FROM v_runs').fetchall(),
                         [('r', None, None, None)], 'the old row stays, and says nothing was measured')

    def test_an_older_file_is_brought_up_to_date(self):
        path = os.path.join(support.temp_dir(self), 'old.db')
        conn = store.connect(path, upto=1)
        self.assertEqual(store.schema_version(conn), 1)
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}
        self.assertIn('runs', names)
        self.assertNotIn('v_runs', names)
        conn.execute("INSERT INTO runs(project, run) VALUES ('p', 'old-run')")
        conn.close()
        conn = store.connect(path)
        self.assertEqual(store.schema_version(conn), store.LATEST)
        self.assertGreaterEqual(store.LATEST, 2)
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}
        self.assertTrue(set(VIEWS) <= names)
        self.assertEqual(conn.execute('SELECT run FROM v_runs').fetchall(), [('old-run',)], 'the rows stay')
        self.assertEqual(conn.execute('PRAGMA journal_mode').fetchone()[0], 'wal')
        self.assertEqual(conn.execute('PRAGMA foreign_keys').fetchone()[0], 1)
        self.assertEqual(conn.execute('PRAGMA busy_timeout').fetchone()[0], 30000)
        conn.close()

    def test_a_newer_file_is_refused_with_a_sentence(self):
        path = os.path.join(support.temp_dir(self), 'new.db')
        store.connect(path).close()
        conn = sqlite3.connect(path)
        conn.execute("UPDATE meta SET value = '99' WHERE key = 'schema_version'")
        conn.commit()
        conn.close()
        with self.assertRaises(store.StoreError) as caught:
            store.connect(path)
        self.assertIn('newer pangoloop', str(caught.exception))
        env = support.clean_environment(PANGOLOOP_DB=path, PANGOLOOP_RUNS=support.temp_dir(self))
        done = subprocess.run([sys.executable, '-m', 'pangoloop', 'db', 'sync'], capture_output=True, text=True, env=env,
                              cwd=support.temp_dir(self), timeout=60)
        self.assertEqual(done.returncode, 2)
        self.assertIn('newer pangoloop', done.stderr)
        self.assertNotIn('Traceback', done.stderr)
        self.assertEqual(one(path, "SELECT value FROM meta WHERE key = 'schema_version'")['value'], '99')

    def test_the_foreign_keys_remove_a_runs_rows_with_it(self):
        path = os.path.join(support.temp_dir(self), 'fk.db')
        conn = store.connect(path)
        conn.execute("INSERT INTO runs(project, run) VALUES ('p', 'r')")
        key = conn.execute('SELECT run_key FROM runs').fetchone()[0]
        conn.execute("INSERT INTO run_labels VALUES (?, 'a', 'b')", (key,))
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO run_labels VALUES (999, 'a', 'b')")
        conn.execute('DELETE FROM runs')
        self.assertEqual(conn.execute('SELECT COUNT(*) FROM run_labels').fetchone()[0], 0)
        conn.close()


class Where(unittest.TestCase):
    def test_the_file_is_the_variable_then_the_project_then_the_runs_folder(self):
        home = support.temp_dir(self)
        project = os.path.join(home, 'proj')
        os.makedirs(project)
        runs = os.path.join(home, 'elsewhere', 'runs')
        env = {'PANGOLOOP_PROJECT': project}
        with mock.patch.dict(os.environ, env, clear=False):
            os.environ.pop('PANGOLOOP_DB', None)
            self.assertEqual(store.db_path(runs), os.path.join(runs, 'pangoloop.db'))
            with open(os.path.join(project, 'pangoloop.toml'), 'w') as handle:
                handle.write('[paths]\ndb = "data/runs.db"\n')
            self.assertEqual(store.db_path(runs), os.path.join(project, 'data', 'runs.db'))
            with open(os.path.join(project, 'pangoloop.toml'), 'w') as handle:
                handle.write('[paths]\ndb = "none"\n')
            self.assertIsNone(store.db_path(runs))
            with open(os.path.join(project, 'pangoloop.toml'), 'w') as handle:
                handle.write(f'[paths]\ndb = "{home}/abs.db"\n')
            self.assertEqual(store.db_path(runs), f'{home}/abs.db')
            os.environ['PANGOLOOP_DB'] = os.path.join(home, 'var.db')
            self.assertEqual(store.db_path(runs), os.path.join(home, 'var.db'))
            os.environ['PANGOLOOP_DB'] = 'none'
            self.assertIsNone(store.db_path(runs))
            os.environ['PANGOLOOP_DB'] = '~/x.db'
            self.assertEqual(store.db_path(runs), os.path.expanduser('~/x.db'))

    def test_the_configuration_file_accepts_the_key(self):
        home = support.temp_dir(self)
        path = os.path.join(home, 'pangoloop.toml')
        with open(path, 'w') as handle:
            handle.write('[paths]\ndb = "x.db"\n')
        done = subprocess.run([sys.executable, '-m', 'pangoloop', 'config', '--config', path], capture_output=True, text=True,
                              env=support.clean_environment(), cwd=home, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn('paths.db', done.stdout)


class TaskCostRule(unittest.TestCase):
    """The cost of a task or of one of its stages is known only when every model session of the set has a cost; a run with no model session
    adds nothing and proves nothing; a sum with a session without a cost is partial (and says how many), never a plain total."""

    def tasks(self, runs):
        """`runs`: {run name: (stage, run cost, [(worker kind, worker cost)])}, all of the task `t` revision 1; the rows of `v_tasks`."""
        conn = sqlite3.connect(':memory:', isolation_level=None)
        conn.row_factory = sqlite3.Row
        store.migrate(conn)
        conn.execute("INSERT INTO tasks(project, id, revision, state) VALUES ('p', 't', 1, 'verified')")
        for key, (name, (stage, cost, workers)) in enumerate(runs.items(), 1):
            conn.execute("INSERT INTO runs(run_key, project, run, state, cost_usd, wall_seconds) VALUES (?, 'p', ?, 'verified', ?, 5)", (key, name, cost))
            for label, value in (('task', 't'), ('revision', '1'), ('stage', stage)):
                conn.execute('INSERT INTO run_labels(run_key, name, value) VALUES (?, ?, ?)', (key, label, value))
            for number, (kind, worker_cost) in enumerate(workers):
                conn.execute('INSERT INTO workers(run_key, worker, node, kind, model, cost_usd) VALUES (?, ?, ?, ?, ?, ?)',
                             (key, f'w{number}', 'n', kind, 'm' if kind != 'script' else None, worker_cost))
        return dict(conn.execute('SELECT * FROM v_tasks').fetchone())

    def test_no_prices_at_all_is_not_known_whatever_a_run_without_sessions_recorded(self):
        row = self.tasks({'seal': ('seal', None, [('first', None), ('review', None)]), 'run': ('run', None, [('first', None), ('script', None)]),
                          'merge': ('merge', 0.0, [('script', None)])})
        self.assertIsNone(row['cost_usd'], 'the 0.0 of a merge run with no model session proves nothing')
        self.assertEqual((row['cost_partial'], row['sessions_without_cost'], row['model_sessions']), (0, 3, 3))
        self.assertIsNone(row['cost_known_usd'])
        for stage in ('seal', 'run', 'merge'):
            self.assertIsNone(row[f'cost_{stage}_usd'], stage)

    def test_prices_for_one_of_two_models_make_the_cost_partial(self):
        row = self.tasks({'run': ('run', 0.5, [('first', 0.5), ('review', None)])})
        self.assertIsNone(row['cost_usd'], 'never a plain total')
        self.assertEqual((row['cost_partial'], row['sessions_without_cost'], row['model_sessions']), (1, 1, 2))
        self.assertAlmostEqual(row['cost_known_usd'], 0.5)
        self.assertIsNone(row['cost_run_usd'])

    def test_the_only_priced_run_having_no_session_proves_nothing(self):
        row = self.tasks({'merge': ('merge', 0.0, [])})
        self.assertIsNone(row['cost_usd'])
        self.assertEqual((row['cost_partial'], row['sessions_without_cost'] or 0), (0, 0))
        self.assertIsNone(row['cost_merge_usd'])

    def test_every_session_priced_gives_a_total_and_a_run_without_sessions_adds_nothing(self):
        row = self.tasks({'seal': ('seal', 0.25, [('first', 0.25)]), 'run': ('run', 0.5, [('first', 0.4), ('review', 0.1)]),
                          'merge': ('merge', 0.0, [('script', None)])})
        self.assertAlmostEqual(row['cost_usd'], 0.75)
        self.assertEqual((row['cost_partial'], row['sessions_without_cost']), (0, 0))
        self.assertAlmostEqual(row['cost_seal_usd'], 0.25)
        self.assertAlmostEqual(row['cost_run_usd'], 0.5)
        self.assertIsNone(row['cost_merge_usd'], 'a stage with no model session is not known, not zero')

    def test_a_stage_is_known_by_its_own_sessions(self):
        row = self.tasks({'seal': ('seal', 0.25, [('first', 0.25)]), 'run': ('run', 0.5, [('first', 0.5), ('review', None)])})
        self.assertAlmostEqual(row['cost_seal_usd'], 0.25)
        self.assertIsNone(row['cost_run_usd'])
        self.assertIsNone(row['cost_usd'])
        self.assertEqual(row['cost_partial'], 1)


class Documents(unittest.TestCase):
    def test_the_reference_says_what_the_schema_says(self):
        # the development tree's reference of the record of runs (not exported: the test skips in the public tree)
        reference = support.private_document('docs', 'REFERENCE.md')
        for line in store.schema_lines():
            if line.startswith('  ') and not line.startswith('    '):
                self.assertIn(line.strip(), reference, line)
        for name in TABLES + VIEWS:
            self.assertIn(name, reference)

    def test_the_public_documents_name_the_commands_and_every_view_of_the_schema(self):
        commands = open(os.path.join(support.ROOT, 'skills', 'pangoloop', 'references', 'commands.md')).read()
        readme = support.public_document('README.md')
        setup = support.public_document('docs', 'SETUP.md')
        for text in (commands, readme):
            for word in ('db sync', 'db query', '--label'):
                self.assertIn(word, text)
        self.assertIn('The record of runs', setup)
        self.assertGreaterEqual(setup.count('pangoloop db query'), 3)
        views = [line.strip().split(':')[0] for line in store.schema_lines() if line.startswith('  v_') and not line.startswith('    ')]
        self.assertGreaterEqual(len(views), 8)
        for view in views:
            self.assertIn(f'`{view}`', setup, view)
            self.assertIn(f'`{view}`', commands, view)

    def test_the_help_lists_the_command(self):
        done = subprocess.run([sys.executable, '-m', 'pangoloop', '--help'], capture_output=True, text=True,
                              env=support.clean_environment(), timeout=60)
        self.assertIn('db ', done.stdout)
        done = subprocess.run([sys.executable, '-m', 'pangoloop', 'db', '--help'], capture_output=True, text=True,
                              env=support.clean_environment(), timeout=60)
        self.assertEqual(done.returncode, 0)
        self.assertIn('db query', done.stdout)


if __name__ == '__main__':
    unittest.main()
