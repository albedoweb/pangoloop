"""`[queue] overlap = "merge"` (December 5, 2026): tasks whose write scopes meet seal and run side by side and the merge stage is the gate; a task
whose merge did not pass is run again from the new tip by the dispatcher (or sealed again, or failed with a sentence); a failed merge does not
hold the merge lane; and no knot of waiting is silent in either mode.

Scenes are projects of their own with the stand-in model (tests/task_stub.py), started together in setUpModule as in tests/test_queue.py; each
test reads the facts of its scene. The scenes that need no run (the knot, the lane with the stand-in merge, the setting) are quick."""
import concurrent.futures
import json
import os
import subprocess
import sys
import time
import types
import unittest

import project_helpers as h
import support
import test_task_stages as ts
from test_queue import LIMIT, QScene, STANDIN, plain_hidden, plain_task

MODULE = ts.Hold(unittest.addModuleCleanup)
SCENARIOS: dict = {}
FUTURES: dict = {}
POOL: list = []
QUEUE = 'read = false\nmerge = "auto"\noverlap = "merge"\nmerge_retry_seconds = 1\nmax_running = 3\nmax_sealing = 3\ntick_seconds = 1\n'


def scenario(function):
    SCENARIOS[function.__name__] = function
    return function


def got(name):
    if name not in FUTURES:
        FUTURES[name] = POOL[0].submit(SCENARIOS[name])
    return FUTURES[name].result()


def setUpModule():
    support.quiet_resource_warnings()
    POOL.append(concurrent.futures.ThreadPoolExecutor(max_workers=int(os.environ.get('QUEUE_TESTS_WORKERS', '5'))))
    if not os.environ.get('QUEUE_TESTS_LAZY'):
        for name in SCENARIOS:
            FUTURES[name] = POOL[0].submit(SCENARIOS[name])


def tearDownModule():
    POOL[0].shutdown(wait=True)
    POOL.clear()
    FUTURES.clear()


def facts(**kw):
    return types.SimpleNamespace(**kw)


def shared_task(name, depends='[]'):
    """A task whose scope is its own folder and the folder every task shares: two such tasks meet."""
    return plain_task(name, depends=depends, scope=[f'src/{name}/', 'src/shared/'])


def compatible_hidden(folder):
    """Passes on the base with the work, and, once `src/shared/x.txt` exists, only when the work says `compatible`: the work of a task that
    did not know about x does not fit the tip."""
    return ("import os\nimport unittest\n\nROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '..')\n\n\n"
            "class Hidden(unittest.TestCase):\n    def test_criterion_1_work_exists(self):\n"
            f"        work = os.path.join(ROOT, '{folder}work.txt')\n        self.assertTrue(os.path.exists(work))\n"
            "        if os.path.exists(os.path.join(ROOT, 'src', 'shared', 'x.txt')):\n"
            "            with open(work) as handle:\n                self.assertIn('compatible', handle.read())\n")


def xor_hidden(folder):
    """True when exactly one of `src/shared/x.txt` and the work exists: it fails on the base, passes with the work alone, passes on a tip that
    has x (so it no longer proves anything there), and fails on x and the work together."""
    return ("import os\nimport unittest\n\nROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '..')\n\n\n"
            "class Hidden(unittest.TestCase):\n    def test_criterion_1_exactly_one(self):\n"
            f"        work = os.path.exists(os.path.join(ROOT, '{folder}work.txt'))\n"
            "        shared = os.path.exists(os.path.join(ROOT, 'src', 'shared', 'x.txt'))\n        self.assertNotEqual(work, shared)\n")


def seal_of(name, body):
    return {f'seal-{name}-r1:hidden-tests': [{'write': {'tests/hidden/test_hidden.py': body}}]}


def work_of(name, sleep=0, extra=None, text='made by the stand-in\n', attempt=''):
    files = {f'src/{name}/work.txt': text}
    files.update(extra or {})
    return {f'task-{name}-r1{attempt}:work': [{'sleep': sleep, 'write': files}]}


def beside_watch(f, tasks_):
    """Keeps the status of the moment two tasks work side by side."""
    if f.beside is None and any(item['works_beside'] for item in tasks_.values()):
        f.beside = {name: item['works_beside'] for name, item in tasks_.items() if item['works_beside']}
    return f.beside is not None


@scenario
def side_by_side():
    """x and y meet in `src/shared/` and both write `src/shared/f.txt`: they seal and run at once, both merge, and the second merge is a
    conflict that the conflict template resolves."""
    s = QScene(MODULE, QUEUE)
    f = facts(s=s, beside=None)
    script = {}
    for name in ('x', 'y'):
        script.update(seal_of(name, plain_hidden(f'src/{name}/')))
    script.update(work_of('x', extra={'src/shared/f.txt': 'A\n'}))
    script.update(work_of('y', sleep=14, extra={'src/shared/f.txt': 'B\n'}))
    script['merge-y-r1:replay-rebase1'] = [{'write': {'src/shared/f.txt': 'A\nB\n'}}]
    s.script(script)
    s.submit(shared_task('x'))
    s.submit(shared_task('y'))
    f.together = s.until(lambda t: beside_watch(f, t) and t['x']['state'] == 'running' and t['y']['state'] == 'running', 'x and y running at once',
                         seconds=LIMIT)
    f.status_text = s.ok('status').stdout
    f.status_json = s.st()
    f.end = s.until(lambda t: all(t[name]['state'] == 'done' for name in ('x', 'y')), 'both merged', seconds=LIMIT + 120)
    f.events = {name: s.events(name) for name in ('x', 'y')}
    f.file = s.git('show', 'main:src/shared/f.txt')
    f.merge_json = h.read_json(os.path.join(s.run_folder('merge-y-r1'), 'merge.json'))
    f.asks = s.asks()
    return f


def stale_scene(queue_toml, hidden, work_text, seal_second=None, second_work_text='compatible\n'):
    s = QScene(MODULE, queue_toml)
    f = facts(s=s)
    script = {}
    script.update(seal_of('x', plain_hidden('src/x/')))
    script.update(seal_of('y', hidden('src/y/')))
    script.update(work_of('x', extra={'src/shared/x.txt': 'x\n'}))
    script.update(work_of('y', sleep=14, text=work_text))
    script.update(work_of('y', text=second_work_text, attempt='-a2'))
    if seal_second:
        script['seal-y-r1-a2:hidden-tests'] = [{'write': {'tests/hidden/test_hidden.py': seal_second}}]
    s.script(script)
    s.submit(shared_task('x'))
    s.submit(shared_task('y'))
    return s, f


@scenario
def stale_new_attempt():
    """y's result does not fit the tip x made (its sealed tests fail on the replayed result); the dispatcher sees the sealed set still holds on the
    tip and runs y again from it (attempt 2) with the same set; then it merges. Nobody is called."""
    s, f = stale_scene(QUEUE, compatible_hidden, 'plain\n')
    f.asked = []

    def watch(t):
        f.asked += [a['id'] for a in s.asks() if a['task'] == 'y']
        return t['y']['state'] == 'done'
    f.end = s.until(watch, 'y merged after a new attempt', seconds=LIMIT + 240)
    f.events = s.events('y')
    f.attempts = [e['facts'].get('attempt') for e in f.events if e['state'] == 'running']
    f.ledger = json.loads(s.ok('ledger', '--json').stdout)
    f.full = s.full()
    f.status = s.st()
    f.v_task_runs = s.query("SELECT stage, run, verdict, wall_seconds FROM v_task_runs WHERE id = 'y' ORDER BY run")
    f.v_tasks = s.query("SELECT id, attempts, runs, seconds_seal, seconds_run, seconds_merge FROM v_tasks ORDER BY id")
    f.file_x = s.git('show', 'main:src/shared/x.txt')
    f.file_y = s.git('show', 'main:src/y/work.txt')
    return f


@scenario
def stale_no_retry():
    """The same, with `stale_retries = 0`: y is `failed` at once, with the sentence that says it is stale and the commands, and an open ask."""
    s, f = stale_scene(QUEUE + 'stale_retries = 0\n', compatible_hidden, 'plain\n')
    f.end = s.until(lambda t: t['y']['state'] == 'failed' and t['x']['state'] == 'done', 'y failed as stale', seconds=LIMIT + 180)
    f.events = s.events('y')
    f.asks = s.asks()
    f.status = s.st()
    f.merged_text = s.git('log', '--format=%s%n%b', 'main')
    return f


@scenario
def stale_reseal():
    """y's sealed tests no longer fail on the tip x made, so the set cannot be kept: the dispatcher seals it again on the tip (a new seal run
    replaces the set), runs y again, and it merges. `ledger` and `status --json --full` count both seal runs."""
    s, f = stale_scene(QUEUE, xor_hidden, 'plain\n', seal_second=plain_hidden('src/y/'), second_work_text='made by the stand-in\n')
    f.end = s.until(lambda t: t['y']['state'] == 'done', 'y merged after a new seal', seconds=LIMIT + 300)
    f.events = s.events('y')
    f.manifest = s.manifest('y-r1')
    f.ledger = json.loads(s.ok('ledger', '--json').stdout)
    f.full = s.full()
    f.v_task_runs = s.query("SELECT stage, run, verdict, wall_seconds FROM v_task_runs WHERE id = 'y' ORDER BY run")
    f.v_tasks = s.query("SELECT id, attempts, runs, seconds_seal, seconds_run, seconds_merge FROM v_tasks ORDER BY id")
    return f


@scenario
def knots():
    """No silent knot. b is resubmitted as revision 2 while e (which depends on b) overlaps it: with `order` b is not held by e (5a). Then b
    is made to depend on e, which depends on b: a cycle that is one ask, `asks --wait` returns, and it closes when b is cancelled."""
    s = QScene(MODULE, 'read = false\n')
    f = facts(s=s)
    s.submit(plain_task('b', scope=['src/shared/', 'src/b/']))
    s.submit(plain_task('e', depends='[b]', scope=['src/shared/', 'src/e/']))
    s.ok('return', 'b', '--reason', 'a new revision is wanted')
    s.submit(plain_task('b', revision=2, scope=['src/shared/', 'src/b/']))
    s.tick()
    f.after_resubmit = s.tasks()
    f.asks_resubmit = s.asks()
    s.ok('cancel', 'b')
    s.ok('return', 'e', '--reason', 'start over')
    s.submit(plain_task('e', revision=2, depends='[b]', scope=['src/e2/']))
    s.submit(plain_task('b', revision=3, depends='[e]', scope=['src/b3/']))
    s.tick()
    f.cycle_tasks = s.tasks()
    f.cycle_asks = s.asks()
    f.wait = s.q('asks', '--wait', '--timeout', '30', '--json')
    f.status_text = s.ok('status').stdout
    f.full = s.full()
    f.answer = s.q('answer', 'b:knot', '--text', 'x')
    f.retry = s.q('retry', 'b:knot')
    s.ok('cancel', 'b')
    s.tick()
    f.after_cancel = s.asks()
    return f


@scenario
def lane():
    """With the stand-in merge stage and `overlap = "merge"`: a task whose merge failed (m1) and one that waits for the owner's checkout (m2)
    step aside, and the next verified task (m3) merges; one merge at a time. The same with `order` leaves the lane held by m1."""
    out = facts()
    for mode in ('merge', 'order'):
        s = QScene(MODULE, f'read = false\nmerge = "auto"\noverlap = "{mode}"\nmerge_retry_seconds = 1\n')
        log = os.path.join(s.home, 'merge.log')
        script = os.path.join(s.home, 'merge.json')
        with open(script, 'w') as handle:
            json.dump({'m1': [1], 'm2': [3, 3, 3], 'm3': [0]}, handle)
        s.env = dict(s.env, STANDIN_LOG=log, STANDIN_MERGE=script)
        for name in ('m1', 'm2', 'm3'):
            s.ok('submit', s.write_task(f'{name}.md', plain_task(name)))
        for number, name in enumerate(('m1', 'm2', 'm3')):
            events = s.events(name)
            base = events[-1]['t'] - 30 + number * 5
            lines = []
            for step, state in enumerate(('sealing', 'ready', 'running', 'verified'), 1):
                more = {'attempt': 1, 'run': f'task-{name}-r1', 'result_commit': 'c0ffee' * 6 + '0000', 'result_branch': f'task/{name}-r1'} \
                    if state in ('running', 'verified') else {}
                lines.append(json.dumps({'seq': len(events) + step, 'at': '2026-12-05T00:00:00Z', 't': round(base + step * 0.01, 3), 'id': name,
                                         'revision': 1, 'state': state, 'who': 'dispatcher', 'why': 'x', 'facts': more}))
            with open(os.path.join(s.queue_dir, 'tasks', name, 'events.jsonl'), 'a') as handle:
                handle.write('\n'.join(lines) + '\n')
        # Wait for the events the checks need, with a limit that a loaded machine does not reach; a time is not what is waited for.
        # `merge`: m3 merged, m1's failure and m2's waiting are asks. `order`: the lane was tried once (m1's merge failed) and then
        # held for a few more passes, which is what the test shows is not changed.
        def reached():
            if mode == 'merge':
                ids = [ask['id'] for ask in s.asks()]
                return s.tasks()['m3']['state'] == 'done' and 'm1:merge-failed' in ids and 'm2:merge-waiting' in ids
            return os.path.exists(log) and any(json.loads(line)['task'] == 'm1' for line in open(log).read().splitlines())
        end = time.time() + 600
        extra = 0
        while time.time() < end:
            done = subprocess.run([sys.executable, STANDIN, 'queue', 'serve', '--once'], cwd=s.folder, env=s.env, capture_output=True, text=True,
                                  timeout=600)
            assert done.returncode == 0, done.stdout + done.stderr
            if reached():
                extra += 1
                if mode == 'merge' or extra > 5:
                    break
            time.sleep(0.5)
        else:
            raise AssertionError(f'the lane scene ({mode}) did not reach its facts in 600 s: {s.tasks()}')
        setattr(out, mode, facts(tasks=s.tasks(), asks=s.asks(), log=[json.loads(line) for line in open(log).read().splitlines()]))
    return out


@scenario
def setting():
    """The setting is refused without the merge stage, shown by `queue status`, `config` and `doctor`; a wrong value is refused."""
    out = facts()
    s = QScene(MODULE, 'overlap = "merge"\n')
    out.refused = {'status': s.q('status'), 'config': s.pangoloop('config'), 'doctor': s.pangoloop('doctor')}
    for value in ('stale_retries = -1', 'stale_retries = "x"', 'stale_retries = 1.5', 'overlap = "never"'):
        out.refused[value] = QScene(MODULE, 'merge = "auto"\n' + value + '\n').q('status')
    ok = QScene(MODULE, 'merge = "auto"\noverlap = "merge"\nstale_retries = 0\n')
    out.status_plain = ok.ok('status').stdout
    out.status_json = ok.st()
    out.config = ok.pangoloop('config').stdout
    out.doctor = ok.pangoloop('doctor', '--json').stdout
    plain = QScene(MODULE, '')
    out.default_json = plain.st()
    out.default_plain = plain.ok('status').stdout
    out.default_config = plain.pangoloop('config').stdout
    return out


class OverlapMerge(unittest.TestCase):
    def test_tasks_with_meeting_scopes_run_side_by_side_and_status_says_so(self):
        f = got('side_by_side')
        self.assertIn('overlap merge', f.status_text)
        self.assertEqual(f.status_json['overlap'], 'merge')
        self.assertEqual(f.beside['x'][0]['task'], 'y')
        self.assertEqual(f.beside['y'][0]['task'], 'x')
        self.assertEqual((f.beside['x'][0]['mine'], f.beside['x'][0]['theirs']), ('src/shared/', 'src/shared/'))
        self.assertIn('beside: works beside', f.status_text)
        self.assertIn('may touch the same files', f.status_text)
        for name in ('x', 'y'):
            self.assertFalse(any('overlap' in reason for reason in f.together[name]['waits_for']), f.together[name])

    def test_both_merge_and_the_second_merge_is_a_conflict_the_template_resolves(self):
        f = got('side_by_side')
        self.assertEqual(f.file, 'A\nB')
        self.assertEqual(f.merge_json['conflict'], True)
        self.assertEqual(f.merge_json['conflict_files'], ['src/shared/f.txt'])
        self.assertEqual(f.asks, [])
        self.assertEqual([e['state'] for e in f.events['y'] if e['state']][-3:], ['verified', 'merging', 'done'])


class StaleTries(unittest.TestCase):
    def test_a_merge_that_did_not_pass_runs_again_from_the_tip_with_the_same_set_and_nobody_is_asked(self):
        f = got('stale_new_attempt')
        states = [e['state'] for e in f.events if e['state']]
        self.assertEqual(states[states.index('verified'):], ['verified', 'merging', 'ready', 'running', 'verified', 'merging', 'done'])
        self.assertEqual(f.asked, [], 'no ask in between')
        self.assertEqual(f.attempts, [1, 2])
        move = next(e for e in f.events if e['state'] == 'ready' and e['who'] == 'dispatcher' and 'tip' in e['why'])
        for part in ('the sealed tests failed', 'x r1 was merged', 'still compile and still fail on the tip', 'attempt 2', 'same sealed set', 'try 1 of 1'):
            self.assertIn(part, move['why'])
        self.assertEqual(f.file_x, 'x')
        self.assertEqual(f.file_y, 'compatible')

    def test_a_stale_check_is_a_fact_of_the_task_while_it_goes_on(self):
        f = got('stale_new_attempt')
        noted = [e for e in f.events if e['facts'].get('stale_check')]
        self.assertTrue(noted, 'the check was written down before it started')
        self.assertEqual(set(noted[0]['facts']['stale_check']), {'tip', 'since'})

    def test_the_ledger_and_the_page_document_count_a_task_that_went_back_to_ready_once(self):
        f = got('stale_new_attempt')
        row = next(item for item in f.ledger['tasks'] if item['id'] == 'y')
        self.assertEqual(row['attempts'], 2)
        self.assertEqual(row['state'], 'done')
        runs = sorted((item['stage'], item['run']) for item in f.v_task_runs)
        self.assertEqual(runs, sorted([('seal', 'seal-y-r1'), ('run', 'task-y-r1'), ('run', 'task-y-r1-a2'), ('merge', 'merge-y-r1')]),
                         'each run once: nothing counted twice, nothing lost')
        self.assertEqual(next(item for item in f.v_tasks if item['id'] == 'y')['runs'], 4)
        page = next(item for item in f.full['tasks'] if item['id'] == 'y')
        self.assertEqual(page['state'], 'done')
        self.assertEqual([page['stages'][name]['state'] for name in ('seal', 'run', 'merge')], ['done', 'done', 'done'])
        self.assertEqual(page['stages']['run']['attempts'], 2)
        self.assertEqual(len([run for run in page['runs'] if run['stage'] == 'run']), 2)
        self.assertEqual(len([run for run in page['runs'] if run['stage'] == 'merge']), 1)
        self.assertIsNotNone(page['stages']['merge']['seconds'])
        self.assertEqual(next(item for item in f.status['tasks'] if item['id'] == 'y')['attempt'], 2)

    def test_with_no_retries_the_task_is_failed_at_once_with_the_stale_sentence(self):
        f = got('stale_no_retry')
        states = [e['state'] for e in f.events if e['state']]
        self.assertEqual(states[-3:], ['verified', 'merging', 'failed'])
        why = f.events[-1]['why']
        for part in ('the sealed tests failed', 'x r1', 'The task is stale against the tip', '0 of 0', 'queue rule y --retry', 'queue return y --reason'):
            self.assertIn(part, why)
        self.assertEqual([a['id'] for a in f.asks if a['task'] == 'y'], ['y:failed'])
        self.assertIn('stale', next(a for a in f.asks if a['id'] == 'y:failed')['question'])
        self.assertNotIn('Make the work of y', f.merged_text)

    def test_a_set_that_does_not_hold_on_the_tip_is_sealed_again_and_the_task_runs_again(self):
        f = got('stale_reseal')
        states = [e['state'] for e in f.events if e['state']]
        self.assertEqual(states[states.index('verified'):], ['verified', 'merging', 'sealing', 'ready', 'running', 'verified', 'merging', 'done'])
        move = next(e for e in f.events if e['state'] == 'sealing' and e['who'] == 'dispatcher' and e['facts'].get('reseal'))
        for part in ('the sealed tests failed', 'x r1 was merged', 'do not hold on the tip', 'seals them again on the tip', 'try 1 of 1'):
            self.assertIn(part, move['why'])
        self.assertEqual(len(f.manifest.get('replaced') or []), 1, 'the set was replaced once')

    def test_both_seal_runs_are_counted_by_the_ledger_and_the_page(self):
        f = got('stale_reseal')
        runs = sorted((item['stage'], item['run']) for item in f.v_task_runs)
        self.assertEqual(runs, sorted([('seal', 'seal-y-r1'), ('seal', 'seal-y-r1-a2'), ('run', 'task-y-r1'), ('run', 'task-y-r1-a2'),
                                       ('merge', 'merge-y-r1')]))
        page = next(item for item in f.full['tasks'] if item['id'] == 'y')
        self.assertEqual(page['stages']['seal']['attempts'], 2)
        self.assertEqual(len([run for run in page['runs'] if run['stage'] == 'seal']), 2)
        self.assertEqual([page['stages'][name]['state'] for name in ('seal', 'run', 'merge')], ['done', 'done', 'done'])
        row = next(item for item in f.ledger['tasks'] if item['id'] == 'y')
        self.assertEqual((row['attempts'], row['runs']), (2, 5))
        self.assertIsNotNone(row['seconds_seal'])
        self.assertEqual(next(item for item in f.v_tasks if item['id'] == 'y')['runs'], 5)


class Lane(unittest.TestCase):
    def test_a_failed_merge_and_a_waiting_one_step_aside_and_the_next_task_merges(self):
        f = got('lane').merge
        self.assertEqual(f.tasks['m3']['state'], 'done')
        self.assertEqual(f.tasks['m1']['state'], 'merging')
        self.assertEqual(f.tasks['m2']['state'], 'merging')
        self.assertIn('m1:merge-failed', [a['id'] for a in f.asks])
        self.assertIn('m2:merge-waiting', [a['id'] for a in f.asks])
        self.assertTrue(any(item['task'] == 'm3' and item['code'] == 0 for item in f.log))

    def test_with_order_the_lane_is_held_as_before(self):
        f = got('lane').order
        self.assertNotEqual(f.tasks['m3']['state'], 'done')
        self.assertEqual([item['task'] for item in f.log if item['code'] == 0], [])


class Setting(unittest.TestCase):
    def test_merge_without_the_merge_stage_is_refused_with_the_reason(self):
        f = got('setting').refused
        for name in ('status', 'config', 'doctor'):
            self.assertNotEqual(f[name].returncode, 0, name)
            text = f[name].stderr + f[name].stdout
            self.assertIn('queue.overlap = "merge" needs queue.merge = "auto"', text)
            self.assertIn('nothing checks the work of two tasks together', text)

    def test_wrong_values_are_refused(self):
        f = got('setting').refused
        for value in ('stale_retries = -1', 'stale_retries = "x"', 'stale_retries = 1.5', 'overlap = "never"'):
            self.assertEqual(f[value].returncode, 2, value)
            self.assertIn(value.split(' ')[0], f[value].stderr)

    def test_the_value_is_shown_by_status_config_and_doctor(self):
        f = got('setting')
        self.assertIn('overlap merge', f.status_plain)
        self.assertEqual((f.status_json['overlap'], f.status_json['stale_retries']), ('merge', 0))
        self.assertIn("queue.overlap = 'merge'", f.config)
        self.assertIn('queue.stale_retries = 0', f.config)
        row = next(item for item in json.loads(f.doctor) if item['check'] == 'queue overlap')
        self.assertEqual(row['state'], 'ok')
        self.assertIn('merge', row['detail'])

    def test_the_default_is_order_and_keeps_every_present_key(self):
        f = got('setting')
        self.assertEqual((f.default_json['overlap'], f.default_json['stale_retries']), ('order', 1))
        self.assertIn('overlap order', f.default_plain)
        self.assertIn("queue.overlap = 'order'", f.default_config)


class Knots(unittest.TestCase):
    def test_a_task_does_not_wait_by_overlap_for_one_that_depends_on_it(self):
        f = got('knots')
        b = f.after_resubmit['b']
        self.assertEqual(b['revision'], 2)
        self.assertNotEqual(b['state'], 'blocked', b)
        self.assertFalse(any('overlaps' in reason or 'earlier task e' in reason for reason in b['waits_for']), b)
        self.assertEqual([a for a in f.asks_resubmit if a['kind'] == 'knot'], [])

    def test_a_made_cycle_is_one_ask_that_asks_wait_returns_for_and_closes_when_it_is_untied(self):
        f = got('knots')
        knots = [a for a in f.cycle_asks if a['kind'] == 'knot']
        self.assertEqual(len(knots), 1, f.cycle_asks)
        ask = knots[0]
        self.assertEqual(ask['id'], 'b:knot')
        self.assertEqual(ask['for'], 'main-agent')
        for part in ('b, e', 'b waits:', 'e waits:', 'queue return b', 'queue cancel b'):
            self.assertIn(part, ask['question'])
        self.assertEqual(f.wait.returncode, 0)
        self.assertIn('b:knot', [a['id'] for a in json.loads(f.wait.stdout)['asks']])
        self.assertIn('b:knot', f.status_text)
        page = next(item for item in f.full['tasks'] if item['id'] == 'b')
        self.assertIn('b:knot', page['ask_ids'])
        self.assertEqual([a for a in f.after_cancel if a['kind'] == 'knot'], [])

    def test_the_knot_ask_cannot_be_answered_or_retried(self):
        f = got('knots')
        for done in (f.answer, f.retry):
            self.assertEqual(done.returncode, 1)
            self.assertIn('knot', done.stderr)


if __name__ == '__main__':
    unittest.main()
