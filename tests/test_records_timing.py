"""Time, tokens and waiting in the records (December 6, 2026): the per-stage comparison of `queue status --json --full`, the `time:` line
of the text status and of `pangoloop report`, who was wrong in a failure, the judged items and the check retries in the status, and the
waits that `[limits] run_seconds` leaves out (a lock of another run, a place under `max_parallel`, `Run.add_waited`). The runs are stand-ins
(the stub model of the other test files); the cases of the status use invented report documents."""
import io
import json
import os
import time
import unittest
from unittest import mock

import helpers
import support
from pangoloop import queue as qmod
from pangoloop import queuedata, timing
import test_limits_and_resources as limits
from test_report import Scene as ReportScene, full_plan
from test_resume import Scene


def setUpModule():
    support.quiet_resource_warnings()


def tokens(inp=None, out=None, cached=None, written=None):
    return {'input': inp, 'output': out, 'cache_read': cached, 'cache_write': written}


def node(node_id, kind, seconds, workers=(), **more):
    found = {'id': node_id, 'kind': kind, 'role': None, 'state': 'accepted', 'seconds': seconds, 'repair_rounds': 0, 'reviews': [],
             'acceptance_rounds': [], 'tokens': tokens(), 'cost': {'usd': None}, 'workers': [{'seconds': item} for item in workers]}
    found.update(more)
    return found


def report_of(nodes, working=100.0, **more):
    cost = {'usd': 0.5, 'partial': False, 'unpriced_models': [], 'reported_usd': None, 'why_unknown': None}
    data = {'nodes': nodes, 'tokens': tokens(1000, 40, 900, 100), 'cost': cost, 'sessions': 3, 'working_seconds': working,
            'wall_seconds': working, 'waited_seconds': 0.0, 'started': None, 'ended': None, 'slot': 1, 'requests': []}
    data.update(more)
    return data


class StageTimes(unittest.TestCase):
    def test_a_runs_stages_group_into_work_checks_and_review_with_worker_seconds(self):
        nodes = [node('a', 'build', 600.0, [300, 200], tokens=tokens(500, 20, 400, 0), cost={'usd': 0.2}),
                 node('b', 'build', 480.0, [400]), node('acc', 'acceptance', 360.0, [30]), node('chk', 'script', 0.0),
                 node('rev', 'review', 180.0, [120, 40])]
        block = timing.of_run(report_of(nodes, 1860.0))
        self.assertEqual([item['id'] for item in block['stages']], ['a', 'b', 'acc', 'chk', 'rev'])
        self.assertEqual(block['groups'], {'work': 1080.0, 'checks': 360.0, 'review': 180.0})
        first = block['stages'][0]
        self.assertEqual((first['seconds'], first['worker_seconds'], first['workers'], first['kind'], first['group']), (600.0, 500.0, 2, 'build', 'work'))
        self.assertEqual(first['tokens'], tokens(500, 20, 400, 0))
        self.assertEqual(first['cost_usd'], 0.2)
        self.assertEqual(block['stages'][3]['worker_seconds'], 0.0, 'a script node has no worker: 0 seconds of workers, not unknown')
        self.assertEqual(block['worker_seconds'], 1090.0)
        self.assertEqual(block['workers'], 6)
        self.assertEqual(timing.run_line(report_of(nodes, 1860.0), block),
                         'time: run 31m (work 18m, checks 6m, review 3m); tokens 2k in (900 cached), 40 out')

    def test_the_text_line_of_a_task_reads_like_the_example(self):
        read = timing.stage_entry('reading', 240.0, 200.0, tokens(), None, 2)
        work = timing.stage_entry('run', 1860.0, 1500.0, tokens(300000, 30000, 900000, 0), 1.0, 5, groups={'work': 1080.0, 'checks': 360.0, 'review': 180.0})
        merge = timing.stage_entry('merge', 120.0, None, tokens(), None, 0)
        found = timing.for_revision(1, read, None, work, merge)
        self.assertEqual(found['line'], 'time: read 4m, run 31m (work 18m, checks 6m, review 3m), merge 2m; tokens 1.2M in (900k cached), 30k out')
        self.assertEqual(found['tokens']['cache_read'], 900000)
        only = timing.for_revision(2, None, None, None, None)
        self.assertIsNone(only['line'], 'no stage, no line')

    def test_unknown_numbers_stay_unknown(self):
        block = timing.of_run(report_of([node('a', 'build', None, [])], 10.0, tokens=tokens()))
        self.assertIsNone(block['stages'][0]['seconds'])
        self.assertEqual(block['groups']['work'], None)
        self.assertEqual(timing.tokens_text(tokens()), None)
        self.assertEqual(timing.minutes(None), '?')
        self.assertEqual((timing.minutes(5), timing.minutes(59.7), timing.minutes(60), timing.minutes(3900)), ('5s', '60s', '1m', '1h05m'))

    def test_the_readers_seconds_and_tokens_come_from_their_folders(self):
        runs = support.temp_dir(self)
        folder = os.path.join(runs, '.task-reads', 'abc-1')
        os.makedirs(os.path.join(folder, 'quick'))
        with open(os.path.join(folder, 'summary.md'), 'w') as handle:
            handle.write('# Preflight: x\n\n- quick: model m1 (p), 12 s, 3 findings\n- careful: model m2 (p), 30 s, 1 finding\n\n## quick\n\nokay\n')
        with open(os.path.join(folder, 'quick', 'events.jsonl'), 'w') as handle:
            handle.write(json.dumps({'type': 'result', 'usage': {'input_tokens': 7, 'output_tokens': 3, 'cache_read_input_tokens': 20}}) + '\n')
        found = timing.reader_facts(runs, 'abc-1')
        self.assertEqual((found['workers'], found['worker_seconds']), (2, 42.0))
        self.assertEqual(found['tokens'], tokens(7, 3, 20, None))
        self.assertIsNone(timing.reader_facts(runs, 'other'))
        self.assertIsNone(timing.reader_facts(os.path.join(runs, 'nowhere'), 'abc-1'))


class Culprits(unittest.TestCase):
    def test_a_judge_ruling_decides_and_nothing_else_does(self):
        acceptance = {'items': [{'item': 1, 'kind': 'interface', 'verdict': 'met'},
                                {'item': 2, 'kind': 'interface', 'verdict': 'not met', 'ruling': 'code'},
                                {'item': 3, 'kind': 'interface', 'verdict': 'not met', 'ruling': {'ruling': 'check', 'reason': 'x'}},
                                {'item': 4, 'kind': 'interface', 'verdict': 'not met'}]}
        found = timing.of_run(report_of([]), None, acceptance)['who_was_wrong']
        self.assertEqual(found, [{'source': 'acceptance', 'item': 2, 'who': 'code'}, {'source': 'acceptance', 'item': 3, 'who': 'check'}])

    def test_a_review_that_asked_for_changes_and_then_passed_after_a_repair_is_a_code_failure(self):
        rounds = [{'verdict': 'CHANGES REQUESTED'}, {'verdict': 'PASS'}]
        wrong = timing.who_was_wrong([node('rev', 'review', 1.0, reviews=rounds, repair_rounds=1)], None)
        self.assertEqual(wrong, [{'source': 'review', 'node': 'rev', 'who': 'code'}])
        for nodes in ([node('rev', 'review', 1.0, reviews=rounds, repair_rounds=0)],   # no repair
                      [node('rev', 'review', 1.0, reviews=[{'verdict': 'CHANGES REQUESTED'}], repair_rounds=1)],   # never passed
                      [node('rev', 'review', 1.0, reviews='missing', repair_rounds=1)],   # the engine did not record it
                      [node('rev', 'review', 1.0, reviews=[{'verdict': 'PASS'}], repair_rounds=0)]):
            self.assertEqual(timing.who_was_wrong(nodes, None), [], 'no record, no guess')

    def test_an_acceptance_field_without_item_verdicts_gives_nothing(self):
        rounds = [{'node': 'acc', 'round': 0, 'commands': [{'command': 'make', 'exit': 1}]}]   # the rounds of an acceptance node
        block = timing.of_run(report_of([]), None, rounds)
        self.assertEqual((block['who_was_wrong'], block['judged']), ([], []))
        block = timing.of_run(report_of([]), None, None)
        self.assertEqual((block['who_was_wrong'], block['judged']), ([], []))

    def test_the_retries_of_the_acceptance_rounds_are_counted(self):
        rounds = [{'round': 0, 'retries': 1, 'passed_on_retry': ['cargo test']}, {'round': 1, 'retries': 1, 'passed_on_retry': ['cargo test', 'make']}]
        found = timing.retries_of([node('acc', 'acceptance', 1.0, acceptance_rounds=rounds), node('a', 'build', 1.0)])
        self.assertEqual(found, {'count': 2, 'passed_on_retry': ['cargo test', 'make']})


class Waits(unittest.TestCase):
    def test_the_segments_say_how_long_nodes_waited(self):
        segments = [{'lock_wait_seconds': 180.0, 'place_wait_seconds': 30.0, 'added_wait_seconds': 0.0, 'blocked_seconds': 180.0},
                    {'lock_wait_seconds': 0.0, 'place_wait_seconds': 30.0, 'added_wait_seconds': 0.0, 'blocked_seconds': 0.0}]
        waits = timing.waits_of(segments)
        self.assertEqual(waits, {'locks': 180.0, 'places': 60.0, 'added': 0.0, 'total': 240.0})
        self.assertEqual(timing.waited_line(waits), 'waited 4m (locks 3m, places 1m)')
        self.assertEqual(timing.excluded_waits(segments), 180.0, 'only the part in which nothing worked is left out of run_seconds')
        self.assertIsNone(timing.waits_of([{'seconds': 4}]), 'a run of an older engine does not say')
        self.assertIsNone(timing.waited_line({'locks': 0, 'places': 0, 'added': 0, 'total': 0}))
        self.assertEqual(timing.waited_line(timing.waits_of([{'added_wait_seconds': 90}])), 'waited 2m (slots 2m)')


def fake_queue(runs_dir, view):
    class Q:
        runs = runs_dir

        def ordered(self):
            return [view]
    return Q()


class View:
    def __init__(self, task, revision, state, events):
        self.id, self.revision, self.state, self.key = task, revision, state, f'{task}-key'
        self.events = events


def event(state, t):
    return {'state': state, 't': t, 'at': 'x', 'who': 'w', 'why': 'y'}


def entry(task, revision, stage, data, attempt=1):
    return {'labels': {'task': task, 'revision': str(revision), 'stage': stage, 'attempt': str(attempt)}, 'word': 'verified',
            'verdict': 'verified', 'live': False, 'data': data, 'hidden': [], 'started': None, 'ended': None, 'limits': {}}


class TheStatus(unittest.TestCase):
    """`add_owner_facts` and the text lines, on a fake queue with one task and invented run reports."""

    def facts(self, entries, view, nothing_recorded=True):
        runs = support.temp_dir(self)
        data = {'tasks': [{'id': view.id}]}
        with mock.patch.object(queuedata, 'all_runs', return_value=entries), mock.patch.object(queuedata, 'recorded_runs', return_value={}):
            return queuedata.add_owner_facts(fake_queue(runs, view), data, now=1000.0)['tasks'][0]

    def scene(self):
        review = node('rev', 'review', 180.0, [100], reviews=[{'verdict': 'CHANGES REQUESTED'}, {'verdict': 'PASS'}], repair_rounds=1)
        acc = node('acc', 'acceptance', 360.0, [], acceptance_rounds=[{'round': 0, 'retries': 2, 'passed_on_retry': ['cargo test']}])
        work = report_of([node('a', 'build', 1000.0, [900]), acc, review], 1860.0)
        work['acceptance'] = {'items': [{'item': '[judged] the menu feels light', 'kind': 'judged', 'verdict': 'seen', 'observations': ['o1', 'o2'],
                                        'saw': 'the menu opens in one step'},
                                       {'item': 'the door opens', 'kind': 'interface', 'verdict': 'not met', 'ruling': 'code'}]}
        seal = report_of([], 90.0, tokens=tokens(10, 5, 0, 0))
        merge = report_of([], 120.0, tokens=tokens(1, 1, 0, 0))
        view = View('t1', 1, 'done', [event('reading', 0.0), event('sealing', 240.0), event('ready', 330.0), event('running', 340.0),
                                       event('verified', 2200.0), event('merging', 2210.0), event('done', 2330.0)])
        return view, {'seal-t1': entry('t1', 1, 'seal', seal), 'task-t1': entry('t1', 1, 'run', work),
                      'merge-t1': entry('t1', 1, 'merge', merge)}

    def test_each_task_gets_its_stages_judged_items_and_retries(self):
        view, entries = self.scene()
        item = self.facts(entries, view)
        self.assertEqual([found['revision'] for found in item['timing']], [1])
        stages = {found['stage']: found for found in item['timing'][0]['stages']}
        self.assertEqual(list(stages), ['reading', 'sealing', 'run', 'merge'])
        self.assertEqual((stages['reading']['seconds'], stages['sealing']['seconds'], stages['merge']['seconds']), (240.0, 90.0, 120.0))
        self.assertEqual(stages['run']['seconds'], 1860.0)
        self.assertEqual([found['id'] for found in stages['run']['nodes']], ['a', 'acc', 'rev'])
        self.assertEqual({found['run'] for found in stages['run']['nodes']}, {'task-t1'})
        self.assertEqual(stages['run']['groups'], {'work': 1000.0, 'checks': 360.0, 'review': 180.0})
        self.assertEqual(stages['merge']['tokens']['input'], 1)
        self.assertEqual(item['timing'][0]['line'], 'time: read 4m, seal 2m, run 31m (work 17m, checks 6m, review 3m), merge 2m; '
                                                    'tokens 2k in (900 cached), 46 out')
        self.assertEqual(item['judged'], [{'item': '[judged] the menu feels light', 'saw': 'the menu opens in one step', 'observations': ['o1', 'o2']}])
        self.assertEqual(item['retries'], {'count': 2, 'passed_on_retry': ['cargo test']})
        self.assertEqual(item['timing'][0]['who_was_wrong'], [{'source': 'acceptance', 'item': 'the door opens', 'who': 'code'},
                                                             {'source': 'review', 'node': 'rev', 'who': 'code'}])

    def test_the_text_status_shows_the_line_the_judged_items_the_retries_and_who_was_wrong(self):
        view, entries = self.scene()
        lines = qmod.owner_lines(self.facts(entries, view))
        self.assertEqual(lines[0], 'time: read 4m, seal 2m, run 31m (work 17m, checks 6m, review 3m), merge 2m; tokens 2k in (900 cached), 46 out')
        self.assertIn('for the owner (judged, seen by the acceptor):', lines)
        self.assertIn('  [judged] the menu feels light: the menu opens in one step (observation o1, o2)', lines)
        self.assertIn('retries: 2 (passed on retry: cargo test)', lines)
        self.assertIn('wrong: requirement the door opens: code', lines)
        self.assertIn('wrong: review of rev: code', lines)

    def test_a_task_with_no_run_has_no_line_and_no_judged_items(self):
        view = View('t2', 1, 'ready', [event('ready', 0.0)])
        item = self.facts({}, view)
        self.assertEqual((item['judged'], item['retries'], item['timing'][0]['line']), ([], None, None))
        self.assertEqual(qmod.owner_lines(item), [])

    def test_a_report_without_a_timing_block_is_read_as_a_report_of_an_older_engine(self):
        view, entries = self.scene()
        entries['task-t1']['data'].pop('timing', None)
        self.assertIsNone(queuedata.run_block(entry('t1', 1, 'run', None)))
        self.assertEqual(queuedata.run_block(entries['task-t1'])['groups']['review'], 180.0)

    def test_revisions_each_have_their_own_comparison(self):
        view, entries = self.scene()
        old = entry('t1', 1, 'run', report_of([node('a', 'build', 50.0, [40])], 50.0))
        entries = {'task-t1-r1': old, 'task-t1-r2': dict(entries['task-t1'], labels={**entries['task-t1']['labels'], 'revision': '2'})}
        view.revision = 2
        item = self.facts(entries, view)
        self.assertEqual([found['revision'] for found in item['timing']], [1, 2])
        self.assertEqual(item['timing'][0]['stages'][0]['seconds'], 50.0)
        self.assertEqual(item['timing'][0]['stages'][0]['stage'], 'run', 'reading is known for the latest revision only')


class Reports(unittest.TestCase):
    def test_a_real_report_has_the_timing_block_the_node_waits_and_the_lines(self):
        s = ReportScene(self, *full_plan(), behavior={'rev': ['changes', 'pass']})
        code, output = s.finish(s.start('t1'))
        self.assertEqual(code, 0, output)
        data = s.report('t1')
        block = data['timing']
        self.assertEqual([item['id'] for item in block['stages']], ['a', 'b', 'acc', 'rev'])
        self.assertEqual(block['groups']['review'], next(item['seconds'] for item in block['stages'] if item['id'] == 'rev'))
        self.assertIsNotNone(block['worker_seconds'])
        self.assertEqual(block['tokens'], data['tokens'])
        self.assertEqual(block['workers'], sum(len(found['workers']) for found in data['nodes']))
        self.assertEqual(block['who_was_wrong'], [{'source': 'review', 'node': 'rev', 'who': 'code'}], 'a review failed and the repair passed it')
        self.assertEqual(block['retries'], {'count': 0, 'passed_on_retry': []})
        self.assertEqual(block['waited'], {'locks': 0.0, 'places': 0.0, 'added': 0.0, 'total': 0.0})
        for found in data['nodes']:
            self.assertIn('waited_seconds', found)
            self.assertIn('place_wait_seconds', found)
        code, out, err = s.command('report', 't1')
        self.assertEqual(code, 0, out + err)
        self.assertRegex(out, r'(?m)^time: run \d+[sm]')
        self.assertIn('wrong: review of rev: code', out)
        self.assertNotIn('waited ', out.split('time:')[1].splitlines()[0], 'nothing waited, nothing said')


class OwnTime(unittest.TestCase):
    """A node's own time: what it waits for does not count toward `run_seconds`."""

    def test_waiting_for_the_lock_of_another_run_does_not_use_the_time_limit(self):
        waiter = limits.Exclusive.__new__(limits.Exclusive)   # its helpers (the bench command, the log), without its test
        waiter.s = Scene(self, helpers.node_text('a'))
        waiter.bench = os.path.join(waiter.s.home, 'bench.py')
        with open(waiter.bench, 'w') as handle:
            handle.write(limits.Exclusive.BENCH)
        waiter.log = os.path.join(waiter.s.home, 'bench.jsonl')
        s = waiter.s
        release = os.path.join(s.home, 'release')
        plan1, repo1 = waiter.plan('r1', 'until-file', release)
        plan2, repo2 = waiter.plan('r2', 'quick')
        first = s.start('r1', plan=plan1, repo=repo1)
        waiter.wait_for_entry('r1', 'start')
        second = s.start('r2', '--run-seconds', '4', plan=plan2, repo=repo2)
        end = time.time() + 60
        while time.time() < end:
            try:
                if (s.state('r2')['nodes'].get('acc') or {}).get('status') == 'running':
                    break
            except (OSError, ValueError, KeyError):
                pass
            time.sleep(0.05)
        time.sleep(5.5)   # longer than the limit of the second run
        open(release, 'w').close()
        for process in (first, second):
            done = s.finish(process)
            self.assertEqual(done.code, 0, done.out + done.err)
        result, state = s.result('r2'), s.state('r2')
        self.assertEqual(result['verdict'], 'verified', 'the wait did not count: the run stayed under its limit')
        self.assertLess(result['limits']['run_seconds_used'], 4.0)
        segment = state['segments'][-1]
        self.assertGreater(segment['lock_wait_seconds'], 5.0)
        self.assertGreater(segment['blocked_seconds'], 5.0, 'no node worked while the lock was waited for')
        self.assertGreater(state['nodes']['acc']['exclusive_wait_seconds'], 5.0)
        self.assertNotIn('place_wait_seconds', state['nodes']['acc'])

    def test_a_node_waiting_for_a_place_while_another_works_is_not_double_discounted(self):
        s = Scene(self, helpers.node_text('a'), helpers.node_text('b'))
        s.behave(a=['delay:2'], b=['delay:2'])
        done = s.run('r1', env={'SG_MAX_PARALLEL': '1'})
        self.assertEqual(done.code, 0, done.out + done.err)
        state = s.state('r1')
        late = max((state['nodes'][name].get('place_wait_seconds') or 0.0) for name in ('a', 'b'))
        self.assertGreater(late, 1.0, 'the node that found no place says how long it waited')
        segment = state['segments'][-1]
        self.assertGreater(segment['place_wait_seconds'], 1.0)
        self.assertEqual(segment['blocked_seconds'], 0.0, 'the other node worked meanwhile: the wait is the run\'s time')
        self.assertGreater(s.result('r1')['limits']['run_seconds_used'], 3.0)

    def test_add_waited_is_left_out_of_the_time_and_shown_in_the_segment(self):
        from pangoloop import graph
        run = graph.Run.__new__(graph.Run)
        run.idle_lock = __import__('threading').Lock()
        run.added_waited = 0.0
        run.add_waited(0)
        run.add_waited(-3)
        self.assertEqual(run.added_waited, 0.0)
        threads = [__import__('threading').Thread(target=run.add_waited, args=(0.5,)) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(run.added_waited, 4.0, 'thread-safe')
        self.assertEqual(timing.segment_waits(0, 0, run.added_waited, 0)['added_wait_seconds'], 4.0)
        self.assertEqual(timing.excluded_waits([{'added_wait_seconds': 4.0, 'blocked_seconds': 1.0}]), 5.0)

    def test_run_elapsed_subtracts_blocked_and_added_seconds(self):
        from pangoloop import graph
        run = graph.Run.__new__(graph.Run)
        run.idle_lock = __import__('threading').Lock()
        run.prior_seconds, run.segment_began = 10.0, time.monotonic() - 20.0
        run.idle_since, run.waited_total, run.measured_total = None, 0.0, 0.0
        run.blocked_since, run.blocked_total, run.added_waited = None, 5.0, 3.0
        self.assertAlmostEqual(run.run_elapsed(), 10.0 + 20.0 - 5.0 - 3.0, delta=0.2)
        run.blocked_since = time.monotonic() - 4.0   # a wait that is still going on is left out already
        self.assertAlmostEqual(run.run_elapsed(), 10.0 + 20.0 - 9.0 - 3.0, delta=0.2)


if __name__ == '__main__':
    unittest.main()
