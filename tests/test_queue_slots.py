"""The queue with `[paths] trees = "slot"` (December 4, 2026). A run that fails keeps its slot (it is PARKED) while its task waits for a
judgement; the judgement that makes the trees useless (a new attempt, `cancel`, `return`, a higher revision) frees the slot and the task's
events say so; parked slots never take the place of a new run's slot number.

The scenarios use the projects and the stand-in model of tests/test_queue.py (a plain task takes about 20 s). Two scenarios, started
together in setUpModule."""
import concurrent.futures
import json
import os
import time
import types
import unittest

import support
import test_queue as tq
from pangoloop import resume, slots

POOL: list = []
FUTURES: dict = {}
NOTHING = ['nothing']


def setUpModule():
    support.quiet_resource_warnings()
    POOL.append(concurrent.futures.ThreadPoolExecutor(max_workers=2))
    for function in (sequence, judging):
        FUTURES[function.__name__] = POOL[0].submit(function)


def tearDownModule():
    POOL[0].shutdown(wait=True)
    POOL.clear()
    FUTURES.clear()


def got(name):
    return FUTURES[name].result()


def slot_scene(queue_toml):
    s = tq.QScene(tq.MODULE, queue_toml)
    s.env['PANGOLOOP_TREES'] = 'slot'
    return s


def state_of(s, name):
    return resume.read_state(s.run_folder(name))


def parked(s):
    return sorted((item['slot'], item['run']) for item in s.st().get('parked_slots', []))


def sequence():
    """Two tasks one after the other through `queue serve` with max_running = 1; then a task that fails, is parked, and is cancelled."""
    s = slot_scene('read = false\nmax_running = 1\ntick_seconds = 1\n')
    f = types.SimpleNamespace(s=s)
    for name in ('sa', 'sb', 'sf'):
        s.preseal(tq.plain_task(name), {'test_hidden.py': tq.plain_hidden(f'src/{name}/')})
    s.script({'task-sf-r1:work': NOTHING, 'task-sf-r1:hidden-fix1': NOTHING})
    s.submit(tq.plain_task('sa'))
    s.submit(tq.plain_task('sb'))
    f.stamp = {}

    def watch(tasks):
        if tasks['sa']['state'] == 'verified' and 'sa' not in f.stamp:
            root = state_of(s, 'task-sa-r1')['workspace']
            f.stamp['sa'] = (root, os.stat(os.path.join(root, 'docs', 'RULES.md')).st_mtime_ns)
        return all(tasks[name]['state'] == 'verified' for name in ('sa', 'sb'))
    server = s.serve()
    try:
        f.end = s.until(watch, 'both verified', ticks=False)
    finally:
        server.terminate()
        server.wait(timeout=240)   # generous: a loaded machine ends a drained dispatcher slowly
    f.states = {name: state_of(s, f'task-{name}-r1') for name in ('sa', 'sb')}
    f.root_after = os.path.join(f.states['sb']['workspace'], 'docs', 'RULES.md')
    f.stamp_after = os.stat(f.root_after).st_mtime_ns
    f.claims = parked(s)
    f.runs_dir = os.path.realpath(s.runs)
    f.claim_files = [os.path.join(dp, n) for dp, _, names in os.walk(os.path.join(f.runs_dir, '.slots')) for n in names if n == 'claim.json']
    # a task that fails is parked, shown by `queue status`, and its cancellation frees the slot
    s.submit(tq.plain_task('sf'))
    f.failed = s.until(lambda t: t['sf']['state'] == 'failed', 'sf failed')
    f.parked = parked(s)
    f.status_text = s.ok('status').stdout
    f.cancel = s.ok('cancel', 'sf').stdout
    f.after_cancel = parked(s)
    f.events = s.events('sf')
    f.claim_after = slots.read_claim(f.runs_dir, 0)
    number, handle = slots.take_slot(f.runs_dir, avoid_claimed=True, run='someone')
    f.free_slot = number
    handle.close()
    return f


def judging():
    """Four failed tasks park four slots; a new task gets the next number; a retry, a cancellation, a return and a higher revision
    each free the slot of the run they make useless, and the events say so."""
    s = slot_scene('read = false\nmax_running = 4\ntick_seconds = 1\n')
    f = types.SimpleNamespace(s=s)
    names = ('j1', 'j2', 'j3', 'j4')
    for name in names + ('jn',):
        s.preseal(tq.plain_task(name), {'test_hidden.py': tq.plain_hidden(f'src/{name}/')})
    s.preseal(tq.plain_task('j4', 2), {'test_hidden.py': tq.plain_hidden('src/j4/')})
    script = {f'task-{name}-r1:hidden-fix1': NOTHING for name in names}
    script.update({f'task-{name}-r1:work': NOTHING for name in ('j2', 'j3', 'j4')})
    script['task-j1-r1:work'] = ['nothing', tq.WORK('src/j1/')]   # the second attempt works
    s.script(script)
    for name in names:
        s.submit(tq.plain_task(name))
    f.failed = s.until(lambda t: all(t[name]['state'] == 'failed' for name in names), 'four failed')
    f.parked = parked(s)
    f.status_text = s.ok('status').stdout
    f.runs_parked = {name: state_of(s, f'task-{name}-r1')['slot'] for name in names}
    # (b) a new run still gets a slot: the numbers above the parked ones
    s.submit(tq.plain_task('jn'))
    f.new = s.until(lambda t: t['jn']['state'] == 'verified', 'jn verified')
    f.new_slot = state_of(s, 'task-jn-r1')['slot']
    # (a) the judgements
    f.retry = s.ok('rule', 'j1', '--retry', '--reason', 'again').stdout
    f.after_retry = parked(s)
    f.cancel = s.ok('cancel', 'j2').stdout
    f.after_cancel = parked(s)
    f.back = s.ok('return', 'j3', '--reason', 'rewrite it').stdout
    f.after_return = parked(s)
    s.submit(tq.plain_task('j4', 2))
    s.tick()
    f.after_revision = parked(s)
    f.j1 = s.until(lambda t: t['j1']['state'] == 'verified', 'j1 verified on the second attempt')
    f.events = {name: s.events(name) for name in names}
    f.final = parked(s)
    return f


class Sequence(unittest.TestCase):
    def test_two_tasks_one_after_the_other_work_at_the_same_paths_and_keep_unchanged_files(self):
        f = got('sequence')
        a, b = f.states['sa'], f.states['sb']
        self.assertEqual(a['workspace'], b['workspace'], 'the same place for the workspace')
        self.assertEqual(a['workspace'], f.stamp['sa'][0])
        paths = lambda state: {item['path'] for entry in state['nodes'].values() for item in entry.get('worktrees', [])}   # noqa: E731
        self.assertTrue(paths(a) and paths(a) & paths(b), 'node trees at paths of the first task')
        self.assertEqual(paths(a), paths(b))
        self.assertEqual(f.stamp['sa'][1], f.stamp_after, 'a file the second task did not change kept its modification time')
        self.assertEqual((a['trees'], b['trees']), ('slot', 'slot'))
        self.assertTrue(a['trees_released'] and b['trees_released'])
        self.assertEqual(f.claims, [])
        self.assertEqual(f.claim_files, [], 'no claim is left at the end')

    def test_a_failed_task_is_parked_in_status_and_its_cancellation_frees_the_slot(self):
        f = got('sequence')
        self.assertEqual([slot for slot, _ in f.parked], [0])
        self.assertIn('parked slots', f.status_text)
        self.assertIn('run task-sf-r1', f.status_text)
        self.assertEqual(f.after_cancel, [])
        self.assertIsNone(f.claim_after)
        self.assertEqual(f.free_slot, 0)
        self.assertTrue(any('parked slot 0 of the run task-sf-r1 is freed' in str(event['why']) for event in f.events), 'the event says so')


class Judging(unittest.TestCase):
    def test_failed_tasks_waiting_for_a_judgement_keep_their_slots_and_a_new_run_gets_a_higher_number(self):
        f = got('judging')
        self.assertEqual(sorted(slot for slot, _ in f.parked), [0, 1, 2, 3])
        self.assertEqual(sorted(f.runs_parked.values()), [0, 1, 2, 3])
        self.assertIn('parked slots', f.status_text)
        self.assertEqual(f.new_slot, 4, 'numbers above the parked ones')

    def test_a_retry_a_cancellation_a_return_and_a_higher_revision_each_free_their_slot_and_say_so(self):
        f = got('judging')
        by_run = lambda parked_list: {run for _, run in parked_list}   # noqa: E731
        self.assertNotIn('task-j1-r1', by_run(f.after_retry))
        self.assertEqual(len(f.after_retry), 3)
        self.assertNotIn('task-j2-r1', by_run(f.after_cancel))
        self.assertNotIn('task-j3-r1', by_run(f.after_return))
        self.assertEqual(by_run(f.after_revision), set(), 'no parked slot is left once all four are judged')
        for name, word in (('j1', 'ready again'), ('j2', 'cancelled'), ('j3', 'returned'), ('j4', 'higher revision')):
            freed = [event for event in f.events[name] if 'is freed' in str(event['why'])]
            self.assertEqual(len(freed), 1, (name, [e['why'] for e in f.events[name]]))
            self.assertIn(word if name != 'j1' else 'new attempt', str(freed[0]['why']))
        self.assertEqual(f.j1['j1']['state'], 'verified')
        self.assertEqual(f.final, [])


if __name__ == '__main__':
    unittest.main()
