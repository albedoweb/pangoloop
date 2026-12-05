"""A dispatcher that dies between starting a process and writing down that it runs (`pangoloop queue serve`).

What the dispatcher is about to start (a task's run, a seal run, a reading) is written down BEFORE it starts, under the name it will have; a
dispatcher that finds such a record without the record of the start looks for the thing (its folder, its early log, its process, its answer)
and takes it up; only with no trace of it does it start it. A run is never started twice and none is lost, wherever the kill falls.

The kills fall at exact moments: `PANGOLOOP_KILL_AT=<point>` ends the process that reaches the point (pangoloop/killpoint.py), and
`PANGOLOOP_HOLD_AT` with `PANGOLOOP_HOLD_FILE` holds it there until the test makes the file. Nothing here relies on the clock. The merge's
moments are in tests/test_task_merge.py (`KilledMerges`). Every scenario is a project of its own with the stand-in model; they start
together in setUpModule, and each test reads the facts of its scenario."""
import concurrent.futures
import os
import signal
import time
import types
import unittest

import support
import test_queue as tq
from test_queue import LIMIT, QScene, WORK, plain_hidden, plain_task

MODULE = tq.MODULE
SCENARIOS: dict = {}
FUTURES: dict = {}
POOL: list = []


def scenario(function):
    SCENARIOS[function.__name__] = function
    return function


def got(name):
    if name not in FUTURES:
        FUTURES[name] = POOL[0].submit(SCENARIOS[name])
    return FUTURES[name].result()


def setUpModule():
    support.quiet_resource_warnings()
    POOL.append(concurrent.futures.ThreadPoolExecutor(max_workers=int(os.environ.get('QUEUE_TESTS_WORKERS', '7'))))
    if not os.environ.get('QUEUE_TESTS_LAZY'):
        for name in SCENARIOS:
            FUTURES[name] = POOL[0].submit(SCENARIOS[name])


def tearDownModule():
    POOL[0].shutdown(wait=True)
    POOL.clear()
    FUTURES.clear()


def facts(**kw):
    return types.SimpleNamespace(**kw)


def kill_tick(s, point):
    """Ticks (`serve --once`, a dispatcher of its own each time) with the kill at `point` until one ends there (status 137)."""
    s.env['PANGOLOOP_KILL_AT'] = point
    try:
        end = time.time() + LIMIT
        while time.time() < end:
            done = s.q('serve', '--once')
            if done.returncode == 137:
                return done
            assert done.returncode == 0, f'serve --once: exit {done.returncode}\n{done.stdout}\n{done.stderr}'
            time.sleep(0.4)
    finally:
        del s.env['PANGOLOOP_KILL_AT']
    raise AssertionError(f'no dispatcher reached {point} in {LIMIT} s\n' + s.dump(s.st()))


def early_logs(s):
    return sorted(name for name in os.listdir(s.runs) if name.startswith('.') and name.endswith('.log'))


def snapshot(s, name):
    """What there is for the task: its events, the run folders, the early logs of engines that are starting."""
    return facts(events=s.events(name), folders=s.run_names(), logs=early_logs(s), state=s.tasks()[name]['state'])


def events_with(items, key):
    return [e for e in items if e['facts'].get(key)]


def stub_calls(s, run, node):
    path = s.env['STUB_LOG']
    return [c for c in (s.calls() if os.path.exists(path) else []) if c['run'] == run and c['node'] == node]


# ------------------------------------------------------------------------------------------------------------------------ scenarios

RUN_POINTS = [('before_record', 'run:before-record'), ('after_record', 'run:after-record'), ('after_start', 'run:after-start'),
              ('after_running', 'run:after-running')]


@scenario
def run_kills():
    """Four tasks, each with its dispatcher killed at one of the four moments of starting the run: before the record, between the record and
    the start, between the start and the record of it, after it. The next dispatcher takes each task on."""
    s = QScene(MODULE, 'read = false\nmax_running = 6\ntick_seconds = 1\n')
    f = facts(s=s, cases={})
    for index, (label, point) in enumerate(RUN_POINTS):
        name = f'ks{index}'
        s.preseal(plain_task(name), {'test_hidden.py': plain_hidden(f'src/{name}/')})
        s.submit(plain_task(name))
        done = kill_tick(s, point)
        case = facts(name=name, point=point, killed=done.returncode, at_kill=snapshot(s, name), tip_at_kill=s.git('rev-parse', 'HEAD'))
        s.git('commit', '--allow-empty', '-m', f'the branch moves on after {label}')   # so that a base taken again would differ from a recorded one
        case.tip_after = s.git('rev-parse', 'HEAD')
        s.tick()   # the next dispatcher
        case.after = snapshot(s, name)
        f.cases[label] = case
    f.end = s.until(lambda t: all(t[f'ks{i}']['state'] == 'verified' for i in range(4)), 'four verified')
    f.events = {f'ks{i}': s.events(f'ks{i}') for i in range(4)}
    f.runs = s.run_names()
    f.calls = {f'ks{i}': len(stub_calls(s, f'task-ks{i}-r1', 'work')) for i in range(4)}
    return f


@scenario
def held_launcher():
    """The dispatcher is killed while the process that starts the engine is still working (it is held after it started the engine, before
    it saw the engine's folder). The next dispatcher sees the claim of the start, starts nothing, and takes the run up when it exists."""
    s = QScene(MODULE, 'read = false\nmax_running = 6\ntick_seconds = 1\n')
    f = facts(s=s)
    s.preseal(plain_task('hl'), {'test_hidden.py': plain_hidden('src/hl/')})
    release = os.path.join(s.home, 'release-launcher')
    s.env.update(PANGOLOOP_HOLD_AT='detach:after-popen', PANGOLOOP_HOLD_FILE=release)
    s.submit(plain_task('hl'))
    server = s.serve()
    for key in ('PANGOLOOP_HOLD_AT', 'PANGOLOOP_HOLD_FILE'):
        del s.env[key]
    end = time.time() + LIMIT
    while not os.path.exists(os.path.join(s.runs, '.task-hl-r1.log')) and time.time() < end:
        time.sleep(0.05)
    f.log_there = os.path.exists(os.path.join(s.runs, '.task-hl-r1.log'))
    server.send_signal(signal.SIGKILL)
    server.wait()
    f.at_kill = snapshot(s, 'hl')
    f.second = s.q('serve', '--once')   # returns at once: it starts nothing
    f.after_second = snapshot(s, 'hl')
    f.second_said = f.second.stdout
    with open(release, 'w'):
        pass
    end = time.time() + LIMIT
    while not os.path.isdir(os.path.join(s.runs, 'task-hl-r1')) and time.time() < end:
        time.sleep(0.2)
    f.end = s.until(lambda t: t['hl']['state'] == 'verified', 'hl verified')
    f.events = s.events('hl')
    f.runs = s.run_names()
    f.calls = len(stub_calls(s, 'task-hl-r1', 'work'))
    return f


@scenario
def lost_start():
    """A log of an engine that was started, with no folder: young, the task waits; old, the engine is lost and the task fails with the log's end."""
    s = QScene(MODULE, 'read = false\nmax_running = 6\ntick_seconds = 1\n')
    f = facts(s=s)
    s.preseal(plain_task('ls'), {'test_hidden.py': plain_hidden('src/ls/')})
    s.submit(plain_task('ls'))
    log = os.path.join(s.runs, '.task-ls-r1.log')
    os.makedirs(s.runs, exist_ok=True)
    with open(log, 'w') as handle:
        handle.write('pangoloop: the plan was refused: something\n')
    f.young = s.q('serve', '--once')
    f.young_state = snapshot(s, 'ls')
    old = time.time() - 3600
    os.utime(log, (old, old))
    f.old = s.q('serve', '--once')
    f.old_state = snapshot(s, 'ls')
    f.log_after = os.path.exists(log)
    f.events = s.events('ls')
    return f


@scenario
def seal_kills():
    """Two tasks that are really sealed: the dispatcher is killed after the seal run is written down and before it starts, and (the second
    task) after it started and before that was written down."""
    s = QScene(MODULE, 'read = false\nmax_running = 6\nmax_sealing = 3\ntick_seconds = 1\n')
    f = facts(s=s, cases={})
    names = ['sk0', 'sk1']
    script = {}
    for name in names:
        script[f'seal-{name}-r1:hidden-tests'] = [{'write': {'tests/hidden/test_hidden.py': plain_hidden(f'src/{name}/')}}]
        script[f'task-{name}-r1:work'] = [WORK(f'src/{name}/')]
    s.script(script)
    for name, point in zip(names, ['seal:after-record', 'seal:after-start']):
        s.submit(plain_task(name))
        done = kill_tick(s, point)
        case = facts(name=name, point=point, killed=done.returncode, at_kill=snapshot(s, name))
        s.git('commit', '--allow-empty', '-m', f'the branch moves on after {point}')
        s.tick()
        case.after = snapshot(s, name)
        f.cases[name] = case
    f.end = s.until(lambda t: all(t[name]['state'] == 'verified' for name in names), 'both verified')
    f.events = {name: s.events(name) for name in names}
    f.runs = s.run_names()
    f.calls = {name: len(stub_calls(s, f'seal-{name}-r1', 'hidden-tests')) for name in names}
    return f


@scenario
def held_seal_launcher():
    """The seal's engine start is held after the engine was started; the dispatcher is killed; the next one starts no second seal run."""
    s = QScene(MODULE, 'read = false\nmax_running = 6\ntick_seconds = 1\n')
    f = facts(s=s)
    s.script({'seal-hs-r1:hidden-tests': [{'write': {'tests/hidden/test_hidden.py': plain_hidden('src/hs/')}}],
              'task-hs-r1:work': [WORK('src/hs/')]})
    release = os.path.join(s.home, 'release-seal-launcher')
    s.env.update(PANGOLOOP_HOLD_AT='detach:after-popen', PANGOLOOP_HOLD_FILE=release)
    s.submit(plain_task('hs'))
    server = s.serve()
    for key in ('PANGOLOOP_HOLD_AT', 'PANGOLOOP_HOLD_FILE'):
        del s.env[key]
    end = time.time() + LIMIT
    while not os.path.exists(os.path.join(s.runs, '.seal-hs-r1.log')) and time.time() < end:
        time.sleep(0.05)
    f.log_there = os.path.exists(os.path.join(s.runs, '.seal-hs-r1.log'))
    server.send_signal(signal.SIGKILL)
    server.wait()
    f.at_kill = snapshot(s, 'hs')
    f.second = s.q('serve', '--once')
    f.after_second = snapshot(s, 'hs')
    with open(release, 'w'):
        pass
    f.end = s.until(lambda t: t['hs']['state'] == 'verified', 'hs verified')
    f.events = s.events('hs')
    f.calls = len(stub_calls(s, 'seal-hs-r1', 'hidden-tests'))
    return f


@scenario
def read_kills():
    """Readers that really run, a dispatcher killed after the reading is written down and before the reader starts, and one killed after the
    reader started and before its process id was written down; and a task that is read with no kill, for the number of calls to compare."""
    s = QScene(MODULE, 'read = true\nmax_running = 6\nmax_sealing = 3\ntick_seconds = 1\n')
    f = facts(s=s, cases={})
    names = ['rc', 'rk0', 'rk1']
    script = {}
    for name in names:
        script[f'seal-{name}-r1:hidden-tests'] = [{'write': {'tests/hidden/test_hidden.py': plain_hidden(f'src/{name}/')}}]
        script[f'task-{name}-r1:work'] = [WORK(f'src/{name}/')]
        script[f'contains:/tasks/{name}/r1.md'] = [{'sleep': 3}]
    s.script(script)
    s.submit(plain_task('rc'))
    s.until(lambda t: t['rc']['state'] not in ('submitted', 'reading'), 'rc read')
    for name, point in (('rk0', 'read:after-record'), ('rk1', 'read:after-start')):
        s.submit(plain_task(name))
        done = kill_tick(s, point)
        case = facts(name=name, point=point, killed=done.returncode, at_kill=snapshot(s, name))
        s.tick()   # the next dispatcher
        case.after = snapshot(s, name)
        f.cases[name] = case
    f.end = s.until(lambda t: all(t[name]['state'] == 'verified' for name in names), 'all verified')
    f.events = {name: s.events(name) for name in names}
    calls = s.calls()
    f.reads = {name: len([c for c in calls if not c['node'] and f'/tasks/{name}/r1.md' in c['prompt']]) for name in names}
    return f


# ------------------------------------------------------------------------------------------------------------------------ tests

class RunStart(unittest.TestCase):
    """A task's run, killed at each of the four moments of its start."""

    def case(self, label):
        return got('run_kills').cases[label]

    def one_run(self, case, f):
        name = case.name
        runs = [r for r in f.runs if r == f'task-{name}-r1' or r.startswith(f'task-{name}-r1-')]
        self.assertEqual(runs, [f'task-{name}-r1'], 'one run, started once: ' + str(f.runs))
        running = [e for e in f.events[name] if e['state'] == 'running']
        self.assertEqual(len(running), 1, tq.story(f.events, name))
        self.assertNotIn('failed', [e['state'] for e in f.events[name]], tq.story(f.events, name))
        self.assertEqual(f.calls[name], 1, 'the work was asked once')
        return running[0]

    def test_killed_before_the_record_nothing_exists_and_the_next_dispatcher_starts_the_run(self):
        f, case = got('run_kills'), self.case('before_record')
        self.assertEqual(case.killed, 137)
        self.assertEqual(case.at_kill.state, 'ready')
        self.assertEqual(events_with(case.at_kill.events, 'run_intent'), [])
        self.assertNotIn('task-ks0-r1', case.at_kill.folders)
        self.assertIn('task-ks0-r1', case.after.folders)
        self.one_run(case, f)

    def test_killed_between_the_record_and_the_start_the_record_is_there_and_the_next_dispatcher_starts_it_with_the_recorded_base(self):
        f, case = got('run_kills'), self.case('after_record')
        self.assertEqual(case.killed, 137)
        intent = events_with(case.at_kill.events, 'run_intent')[-1]['facts']['run_intent']
        self.assertEqual(intent['run'], 'task-ks1-r1')
        self.assertEqual(intent['base'], case.tip_at_kill)
        self.assertNotIn('task-ks1-r1', case.at_kill.folders)
        self.assertEqual(case.at_kill.logs, [])
        self.assertEqual(case.at_kill.state, 'ready')
        running = self.one_run(case, f)
        self.assertEqual(running['facts']['base'], case.tip_at_kill, 'the base that was decided, not the tip of the branch that moved')
        self.assertNotEqual(case.tip_at_kill, case.tip_after)

    def test_killed_between_the_start_and_its_record_the_run_is_there_and_the_next_dispatcher_takes_it_up_without_starting_it(self):
        f, case = got('run_kills'), self.case('after_start')
        self.assertEqual(case.killed, 137)
        self.assertIn('task-ks2-r1', case.at_kill.folders)
        self.assertEqual(case.at_kill.state, 'ready', 'the start was not written down')
        self.assertEqual([e for e in case.at_kill.events if e['state'] == 'running'], [])
        running = self.one_run(case, f)
        self.assertIn('was started before', running['why'])
        self.assertEqual(running['facts']['base'], case.tip_at_kill, 'the facts of the run are those of the record')
        self.assertEqual(running['facts']['max_cost_usd'], events_with(case.at_kill.events, 'run_intent')[-1]['facts']['run_intent']['max_cost_usd'])

    def test_killed_after_the_record_of_the_start_the_next_dispatcher_only_watches(self):
        f, case = got('run_kills'), self.case('after_running')
        self.assertEqual(case.killed, 137)
        self.assertEqual(len([e for e in case.at_kill.events if e['state'] == 'running']), 1)
        self.one_run(case, f)
        self.assertEqual(len([e for e in case.after.events if e['state'] == 'running']), 1, 'no second record of a start')

    def test_every_task_ends_verified(self):
        f = got('run_kills')
        for i in range(4):
            self.assertEqual(f.end[f'ks{i}']['state'], 'verified')


class HeldLauncher(unittest.TestCase):
    def test_the_next_dispatcher_sees_the_claim_of_the_start_and_starts_no_second_engine(self):
        f = got('held_launcher')
        self.assertTrue(f.log_there, 'the early log, the claim of the start, was made before the engine started')
        self.assertEqual(f.at_kill.state, 'ready')
        self.assertEqual(f.second.returncode, 0, f.second.stdout + f.second.stderr)
        # the engine was started before the hold, so under load its folder may exist already: then the dispatcher took the run up, else it waited
        self.assertIn(f.after_second.state, ('ready', 'running'))
        self.assertEqual([e for e in f.after_second.events if e['state'] == 'failed'], [], str(f.after_second.events[-3:]))
        if f.after_second.state == 'ready':
            self.assertEqual([e for e in f.after_second.events if e['state'] == 'running'], [])
        self.assertEqual(f.runs, ['task-hl-r1'])
        self.assertEqual(len([e for e in f.events if e['state'] == 'running']), 1)
        self.assertNotIn('failed', [e['state'] for e in f.events])
        self.assertEqual(f.calls, 1)


class LostStart(unittest.TestCase):
    def test_a_young_early_log_without_a_folder_is_an_engine_that_is_starting_and_the_task_waits(self):
        f = got('lost_start')
        self.assertEqual(f.young.returncode, 0, f.young.stdout + f.young.stderr)
        self.assertEqual(f.young_state.state, 'ready')
        self.assertEqual(f.young_state.folders, [])
        self.assertEqual([e for e in f.young_state.events if e['state'] in ('running', 'failed')], [])

    def test_an_old_one_is_a_lost_engine_the_task_fails_with_the_end_of_the_log_and_the_log_is_removed(self):
        f = got('lost_start')
        self.assertEqual(f.old.returncode, 0, f.old.stdout + f.old.stderr)
        self.assertEqual(f.old_state.state, 'failed')
        failed = [e for e in f.events if e['state'] == 'failed'][-1]
        self.assertIn('did not make its folder', failed['why'])
        self.assertIn('the plan was refused', failed['why'])
        self.assertFalse(f.log_after)


class SealStart(unittest.TestCase):
    def test_killed_between_the_record_and_the_start_the_next_dispatcher_starts_the_seal_run_on_the_recorded_base(self):
        f = got('seal_kills')
        case = f.cases['sk0']
        self.assertEqual(case.killed, 137)
        intent = events_with(case.at_kill.events, 'seal_intent')[-1]['facts']['seal_intent']
        self.assertEqual(intent['run'], 'seal-sk0-r1')
        self.assertNotIn('seal-sk0-r1', case.at_kill.folders)
        started = [e for e in f.events['sk0'] if e['facts'].get('seal_base')]
        self.assertEqual(len(started), 1, tq.story(f.events, 'sk0'))
        self.assertEqual(started[0]['facts']['seal_base'], intent['base'])
        self.assertEqual(f.calls['sk0'], 1)

    def test_killed_between_the_start_and_its_record_the_seal_run_is_there_and_is_not_started_again(self):
        f = got('seal_kills')
        case = f.cases['sk1']
        self.assertEqual(case.killed, 137)
        self.assertEqual(case.at_kill.state, 'sealing')
        self.assertEqual([e for e in case.at_kill.events if e['facts'].get('seal_run')], [], 'the start was not written down')
        self.assertEqual(f.calls['sk1'], 1, 'one seal run, one call of the writer of the hidden tests')
        self.assertNotIn('returned', [e['state'] for e in f.events['sk1']], tq.story(f.events, 'sk1'))
        self.assertFalse([e for e in f.events['sk1'] if e['facts'].get('seal_failures')], tq.story(f.events, 'sk1'))

    def test_both_end_verified_with_no_failed_seal(self):
        f = got('seal_kills')
        for name in ('sk0', 'sk1'):
            self.assertEqual(f.end[name]['state'], 'verified')
            self.assertNotIn('failed', [e['state'] for e in f.events[name]])

    def test_a_held_start_of_the_seal_engine_is_not_started_again_by_the_next_dispatcher(self):
        f = got('held_seal_launcher')
        self.assertTrue(f.log_there)
        self.assertEqual(f.second.returncode, 0, f.second.stdout + f.second.stderr)
        self.assertEqual(f.after_second.state, 'sealing')
        self.assertEqual([e for e in f.after_second.events if e['facts'].get('seal_failures')], [], str(f.after_second.events[-3:]))
        self.assertEqual(f.end['hs']['state'], 'verified')
        self.assertEqual(f.calls, 1)
        self.assertNotIn('returned', [e['state'] for e in f.events])


class ReadStart(unittest.TestCase):
    def test_killed_between_the_record_and_the_start_the_next_dispatcher_starts_the_reader_once(self):
        f = got('read_kills')
        case = f.cases['rk0']
        self.assertEqual(case.killed, 137)
        self.assertEqual(case.at_kill.state, 'reading')
        recorded = [e for e in case.at_kill.events if e['facts'].get('read_result')]
        self.assertEqual(len(recorded), 1)
        self.assertIsNone(recorded[0]['facts']['read_pid'], 'the process did not exist yet')
        self.assertEqual(f.reads['rk0'], f.reads['rc'], 'the readers were asked as often as for the task that was not killed')
        self.assertEqual([e['state'] for e in f.events['rk0']].count('reading'), 1)

    def test_killed_between_the_start_and_the_record_of_its_process_the_reader_is_found_and_not_started_again(self):
        f = got('read_kills')
        case = f.cases['rk1']
        self.assertEqual(case.killed, 137)
        self.assertEqual(case.at_kill.state, 'reading')
        self.assertEqual(f.reads['rk1'], f.reads['rc'], 'the readers were asked as often as for the task that was not killed')
        self.assertEqual(len([e for e in f.events['rk1'] if e['facts'].get('read_rounds')]), 1, tq.story(f.events, 'rk1'))

    def test_all_three_are_read_once_and_end_verified(self):
        f = got('read_kills')
        for name in ('rc', 'rk0', 'rk1'):
            self.assertEqual(f.end[name]['state'], 'verified')
            self.assertEqual(f.reads[name], f.reads['rc'])


if __name__ == '__main__':
    unittest.main()
