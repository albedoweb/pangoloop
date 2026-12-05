"""Limits of a run and of a node, and what runs of one project share (December 3, 2026): the time limit, the flags
`--max-cost-usd` and `--run-seconds`, a node's `fix_rounds`; the slot of a run, the project-wide limit of model sessions
(`limits.max_workers_project`) and `exclusive:` locks. The engine runs in processes of its own, with the model replaced by
a stub; tests of things that must not overlap compare the start and end times the stubs recorded, never sleep and hope."""
import json
import os
import signal
import subprocess
import sys
import threading
import time
import unittest

import helpers
import support
from pangoloop import preflight, slots
from pangoloop.plan import parse_nodes
from test_resume import Scene

DRIVER_SPAWN = os.path.join(support.ROOT, 'tests', 'driver_spawn.py')
CLAUDE_STUB = os.path.join(support.ROOT, 'tests', 'claude_stub.py')


def setUpModule():
    support.quiet_resource_warnings()


def chain(*more):
    return (helpers.node_text('a'), helpers.node_text('b', deps='a'), helpers.node_text('c', deps='b'), *more)


def second_project(scene, name: str, *nodes, plan_name: str = 'plan2.md'):
    """Another repository and plan in the scene's folder, for a second run in the same runs folder."""
    return helpers.write_plan(scene.home, *nodes, name=plan_name), helpers.make_repo(scene.home, name)


class TimeLimit(unittest.TestCase):
    def test_the_time_limit_ends_the_run_not_verified_and_a_running_worker_finishes(self):
        s = Scene(self, *chain())
        s.behave(a=['delay:4.5'])
        done = s.run('r1', '--run-seconds', '3')
        self.assertEqual(done.code, 1, done.out + done.err)
        result = s.result('r1')
        self.assertEqual((result['verdict'], result['reason']), ('not_verified', 'time limit'))
        self.assertEqual(result['nodes'], {'a': 'accepted', 'b': 'failed', 'c': 'waiting'})
        self.assertEqual(result['node_reasons'], {'b': 'time limit'})
        self.assertEqual((len(s.calls('a')), len(s.calls('b'))), (1, 0), 'the worker that was running was not stopped; none started after it')
        self.assertEqual(s.state('r1')['stop_reason'], 'time limit')
        self.assertEqual(result['limits']['run_seconds'], 3.0)
        self.assertGreaterEqual(result['limits']['run_seconds_used'], 4.5)

    def test_a_command_of_a_script_node_does_not_start_over_the_limit(self):
        s = Scene(self, helpers.script_node('s', "run `sleep 3` ; run `touch second.txt`"))
        done = s.run('r1', '--run-seconds', '2')
        self.assertEqual(done.code, 1, done.out + done.err)
        result = s.result('r1')
        self.assertEqual((result['reason'], result['nodes']), ('time limit', {'s': 'failed'}))
        self.assertEqual(result['node_reasons'], {'s': 'time limit'})
        self.assertFalse(os.path.exists(os.path.join(s.repo, 'second.txt')), 'the second command did not start')

    def test_the_seconds_of_every_segment_count_and_a_flag_replaces_the_kept_limit(self):
        s = Scene(self, *chain(), env={'PANGOLOOP_RUN_SECONDS': '1000'})
        s.behave(a=['delay:4.5'])
        self.assertEqual(s.run('r1', '--run-seconds', '3').code, 1)
        state = s.state('r1')
        self.assertEqual((state['limit_flags'], state['limits']['run_seconds']), ({'run_seconds': 3.0}, 3.0),
                         'the flag wins over the configuration (here the environment says 1000)')
        first = state['segments'][0]['seconds']
        self.assertGreaterEqual(first, 4.5)
        # a resume with no flag keeps the limit, and the first segment's seconds are already spent
        again = s.run('r1', '--resume')
        self.assertEqual(again.code, 1, again.out + again.err)
        self.assertEqual(s.result('r1')['reason'], 'time limit')
        self.assertEqual(len(s.calls('b')), 0)
        state = s.state('r1')
        self.assertEqual((len(state['segments']), state['limit_flags']), (2, {'run_seconds': 3.0}))
        self.assertGreaterEqual(s.result('r1')['limits']['run_seconds_used'], first)
        # a resume with the flag replaces it
        last = s.run('r1', '--resume', '--run-seconds=1000')
        s.assert_resumed_ok('r1', last, {'a': 1})
        self.assertEqual((s.state('r1')['limit_flags'], len(s.calls('b'))), ({'run_seconds': 1000.0}, 1))

    def test_the_cost_flag_wins_over_the_configuration_and_survives_a_resume(self):
        s = Scene(self, *chain(), env={'PANGOLOOP_MAX_COST_USD': '1000'})   # every stub worker reports $0.01
        self.assertEqual(s.run('r1', '--max-cost-usd', '0.005').code, 1)
        result = s.result('r1')
        self.assertEqual((result['reason'], result['nodes']['a'], result['nodes']['b']), ('cost limit', 'accepted', 'failed'))
        self.assertEqual(result['cost']['limit_usd'], 0.005)
        self.assertEqual(s.state('r1')['limit_flags'], {'max_cost_usd': 0.005})
        self.assertEqual(s.run('r1', '--resume').code, 1, 'the kept limit still holds')
        self.assertEqual(len(s.calls('b')), 0)
        self.assertEqual(s.state('r1')['limits']['max_cost_usd'], 0.005)
        last = s.run('r1', '--resume', '--max-cost-usd', '5')
        s.assert_resumed_ok('r1', last, {'a': 1})
        self.assertEqual(s.state('r1')['limit_flags'], {'max_cost_usd': 5.0})

    def test_a_bad_value_of_a_flag_is_refused_before_anything_runs(self):
        s = Scene(self, helpers.node_text('a'))
        for flag, value in (('--run-seconds', 'soon'), ('--max-cost-usd', '-1')):
            done = s.run('r1', flag, value)
            self.assertEqual(done.code, 2, done.out + done.err)
            self.assertIn(flag, done.err)
        self.assertFalse(os.path.exists(s.folder('r1')))

    def test_the_command_line_takes_the_flags_for_run_and_resume(self):
        s = Scene(self, helpers.node_text('a'))
        for command, flag in (('run', '--run-seconds'), ('run', '--max-cost-usd'), ('resume', '--run-seconds'), ('resume', '--max-cost-usd')):
            done = subprocess.run([sys.executable, '-m', 'pangoloop', command, '--help'], capture_output=True, text=True,
                                  cwd=support.ROOT, env=support.clean_environment(), timeout=60)
            self.assertIn(flag, done.stdout, (command, flag))

    def test_config_shows_the_new_limits_and_where_they_came_from(self):
        done = subprocess.run([sys.executable, '-m', 'pangoloop', 'config'], capture_output=True, text=True, cwd=support.ROOT,
                              env=support.clean_environment(PANGOLOOP_RUN_SECONDS='90', PANGOLOOP_MAX_WORKERS_PROJECT='2'), timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertRegex(done.stdout, r"limits\.run_seconds = 90\.0\s+\[env PANGOLOOP_RUN_SECONDS\]")
        self.assertRegex(done.stdout, r"limits\.max_workers_project = 2\s+\[env PANGOLOOP_MAX_WORKERS_PROJECT\]")
        bad = subprocess.run([sys.executable, '-m', 'pangoloop', 'config'], capture_output=True, text=True, cwd=support.ROOT,
                             env=support.clean_environment(PANGOLOOP_MAX_WORKERS_PROJECT='0'), timeout=60)
        self.assertEqual(bad.returncode, 2)


class FixRounds(unittest.TestCase):
    """`fix_rounds: n` on a review or an acceptance node: the repair rounds of that node, in place of max_fix_rounds (2)."""

    def review_rounds(self, **fields):
        s = Scene(self, helpers.node_text('a'), helpers.node_text('rev', role='review', category='review', deps='a', **fields))
        s.behave(rev=['changes'])
        done = s.run('r1')
        self.assertEqual(done.code, 1, done.out + done.err)
        result = s.result('r1')
        self.assertEqual(result['nodes']['rev'], 'failed')
        return len(result['review_verdicts']), len([c for c in s.calls() if c['node'].startswith('rev-fix')])

    def acceptance_rounds(self, **fields):
        s = Scene(self, helpers.node_text('a'), helpers.node_text('acc', role='acceptance', deps='a', VERIFY='`false`', **fields))
        done = s.run('r1')
        self.assertEqual(done.code, 1, done.out + done.err)
        result = s.result('r1')
        self.assertEqual(result['nodes']['acc'], 'failed')
        return len(result['acceptance']), len([c for c in s.calls() if c['node'].startswith('acc-fix')])

    def test_a_review_node(self):
        self.assertEqual(self.review_rounds(), (3, 2), 'without the field: max_fix_rounds, 2')
        self.assertEqual(self.review_rounds(fix_rounds='0'), (1, 0), '0: the node fails at its first failure, with no repair worker')
        self.assertEqual(self.review_rounds(fix_rounds='3'), (4, 3))

    def test_an_acceptance_node(self):
        self.assertEqual(self.acceptance_rounds(), (3, 2))
        self.assertEqual(self.acceptance_rounds(fix_rounds='0'), (1, 0))
        self.assertEqual(self.acceptance_rounds(fix_rounds='3'), (4, 3))

    def test_another_kind_of_node_refuses_it_and_so_does_a_bad_value(self):
        s = Scene(self, helpers.node_text('a', fix_rounds='1'))
        done = s.run('r1')
        self.assertEqual(done.code, 2, done.out + done.err)
        self.assertIn('fix_rounds belongs to a review or an acceptance node', done.err)
        self.assertFalse(os.path.exists(s.folder('r1')), 'nothing was started')
        plan = os.path.join(s.home, 'plan.md')
        self.assertTrue(any('fix_rounds' in line for line in preflight.check_file(plan)), 'the static check says so too')

        def parsed(value):
            path = helpers.write_plan(s.home, helpers.node_text('rev', role='review', category='review', fix_rounds=value),
                                      name='value.md')
            with open(path) as handle:
                return parse_nodes(handle.read())
        for bad in ('21', '-1', 'two', ''):
            with self.assertRaises(SystemExit) as stop:
                parsed(bad)
            self.assertIn('fix_rounds', str(stop.exception.code), bad)
        for good in ('0', '20'):
            self.assertEqual(parsed(good)[0]['fix_rounds'], good)


class FixCategory(unittest.TestCase):
    """`fix_category: <category>` on a review or an acceptance node: the category its repair worker is called with (default `deep`,
    which takes the default route); `review` gives the repair the review route."""

    def repair_categories(self, node):
        s = Scene(self, helpers.node_text('a'), node)
        s.behave(rev=['changes'])
        done = s.run('r1')
        self.assertEqual(done.code, 1, done.out + done.err)
        return sorted({w['category'] for w in s.result('r1')['workers'] if w['node'].startswith(('rev-fix', 'acc-fix'))})

    def test_a_review_node_repairs_with_the_category_it_names_and_deep_without_one(self):
        make = lambda **f: helpers.node_text('rev', role='review', category='review', deps='a', **f)   # noqa: E731
        self.assertEqual(self.repair_categories(make()), ['deep'])
        self.assertEqual(self.repair_categories(make(fix_category='review')), ['review'])

    def test_an_acceptance_node_too(self):
        make = lambda **f: helpers.node_text('acc', role='acceptance', deps='a', VERIFY='`false`', **f)   # noqa: E731
        self.assertEqual(self.repair_categories(make(fix_category='review')), ['review'])

    def test_another_kind_and_an_unknown_category_are_refused(self):
        s = Scene(self, helpers.node_text('a', fix_category='review'))
        done = s.run('r1')
        self.assertEqual(done.code, 2, done.out + done.err)
        self.assertIn('fix_category belongs to a review or an acceptance node', done.err)
        self.assertFalse(os.path.exists(s.folder('r1')), 'nothing was started')
        plan = os.path.join(s.home, 'plan.md')
        self.assertTrue(any('fix_category' in line for line in preflight.check_file(plan)), 'the static check says so too')
        path = helpers.write_plan(s.home, helpers.node_text('rev', role='review', category='review', fix_category='nonsense'), name='v.md')
        with open(path) as handle:
            with self.assertRaises(SystemExit) as stop:
                parse_nodes(handle.read())
        self.assertIn('fix_category is', str(stop.exception.code))


class Slots(unittest.TestCase):
    def slot_of(self, s, name):
        return s.state(name)['slot']

    def test_the_module_gives_the_lowest_free_number_and_frees_it_with_the_lock(self):
        home = support.temp_dir(self)
        first, hold_first = slots.take_slot(home)
        second, hold_second = slots.take_slot(home)
        self.assertEqual((first, second), (0, 1))
        hold_first.close()
        third, hold_third = slots.take_slot(home)
        self.assertEqual(third, 0)
        self.assertTrue(os.path.isdir(os.path.join(home, '.slots')))
        for handle in (hold_second, hold_third):
            handle.close()

    def test_an_acquire_waits_for_the_holder_and_the_stop_callback_ends_the_wait(self):
        home = support.temp_dir(self)
        held, waited, name = slots.acquire(home, ['worker-0'])
        self.assertEqual((name, waited < 1), ('worker-0', True))
        got = []
        thread = threading.Thread(target=lambda: got.append(slots.acquire(home, ['worker-0'])), daemon=True)
        thread.start()
        time.sleep(0.3)
        self.assertEqual(got, [], 'the lock is held')
        slots.release([held])
        thread.join(10)
        self.assertEqual(got[0][2], 'worker-0')
        self.assertGreater(got[0][1], 0.2)
        slots.release([got[0][0]])
        held, _, _ = slots.acquire(home, ['worker-0'])

        def stop():
            raise RuntimeError('stop')
        with self.assertRaises(RuntimeError):
            slots.acquire(home, ['worker-0'], stop)
        slots.release([held])

    def test_two_engines_get_slots_0_and_1_and_a_third_gets_0_when_the_first_has_ended(self):
        s = Scene(self, helpers.node_text('a'))
        plan2, repo2 = second_project(s, 'repo2', helpers.node_text('b'))
        s.behave(b=['sleep'])
        hold = s.start('hold', plan=plan2, repo=repo2)
        s.wait_for(s.marker('b.started'))
        self.assertEqual(self.slot_of(s, 'hold'), 0)
        self.assertEqual(s.run('quick1').code, 0)
        self.assertEqual(self.slot_of(s, 'quick1'), 1, 'the first run is alive and holds 0')
        s.kill9(hold)
        self.assertEqual(s.run('quick2').code, 0)
        self.assertEqual(self.slot_of(s, 'quick2'), 0, 'the first run has ended, so its number is free again')
        self.assertEqual(s.result('quick2')['slot'], 0)
        done = subprocess.run([sys.executable, '-m', 'pangoloop', 'status', 'quick1', '--json'], capture_output=True, text=True,
                              env=support.clean_environment(**s.env), cwd=s.home, timeout=60)
        self.assertEqual(json.loads(done.stdout)['slot'], 1)

    def test_slot_in_env_reaches_a_script_step_and_every_command_has_the_variable(self):
        s = Scene(self, helpers.script_node('s', 'run `echo $CACHE $PANGOLOOP_SLOT > slot.out`'))
        routes = open(os.path.join(support.ROOT, 'tests', 'fixtures', 'routes-hermes.toml')).read()
        config = os.path.join(s.home, 'pangoloop.toml')
        with open(config, 'w') as handle:
            handle.write(routes + '\n[env]\nCACHE = "cache-{slot}"\n')
        s.env['PANGOLOOP_CONFIG'] = config
        self.assertEqual(s.run('alone').code, 0)
        with open(os.path.join(s.repo, 'slot.out')) as handle:
            self.assertEqual(handle.read(), 'cache-0 0\n')
        plan2, repo2 = second_project(s, 'repo2', helpers.node_text('b'))
        s.behave(b=['sleep'])
        hold = s.start('hold', plan=plan2, repo=repo2)
        s.wait_for(s.marker('b.started'))
        self.assertEqual(s.run('second').code, 0)
        with open(os.path.join(s.repo, 'slot.out')) as handle:
            self.assertEqual(handle.read(), 'cache-1 1\n', 'the first run holds slot 0, so this one has slot 1')
        s.kill9(hold)

    def test_a_slot_in_an_env_value_is_a_name_the_table_may_use(self):
        from pangoloop import config
        found = config.expand_env({'X': 'a-{slot}-{run}'}, '/p', 'r', '/p/runs/r', '/p', 3)
        self.assertEqual(found, {'X': 'a-3-r'})
        with self.assertRaises(SystemExit) as stop:
            config.expand_env({'X': '{lot}'}, '/p', 'r', '/p/runs/r', '/p', 3)
        self.assertIn('{slot}', str(stop.exception.code))


class Sessions(unittest.TestCase):
    """limits.max_workers_project: real sessions (the Claude Code runner's command replaced by tests/claude_stub.py)."""

    def setUp(self):
        self.home = support.temp_dir(self)
        self.runs = os.path.join(self.home, 'runs')
        self.times = os.path.join(self.home, 'times.jsonl')
        self.wrapper = os.path.join(self.home, 'claude')
        with open(self.wrapper, 'w') as handle:
            handle.write(f'#!/bin/sh\nexec {sys.executable} {CLAUDE_STUB} "$@"\n')
        os.chmod(self.wrapper, 0o755)
        self.processes: list = []
        self.addCleanup(self.cleanup)

    def cleanup(self):
        for process in self.processes:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            process.wait()

    def start(self, name, *nodes, limit=1, delay='0.6', log=None):
        repo = helpers.make_repo(self.home, f'repo-{name}')
        plan = helpers.write_plan(self.home, *nodes, name=f'plan-{name}.md')
        env = support.clean_environment(
            PANGOLOOP_RUNNER='claude-code', PANGOLOOP_CLAUDE_COMMAND=self.wrapper, PANGOLOOP_RUNS=self.runs,
            STUB_LOG=log or os.path.join(self.home, f'{name}.log'), STUB_TIMES=self.times, STUB_DELAY=delay,
            PANGOLOOP_MAX_WORKERS_PROJECT=str(limit))
        process = subprocess.Popen([sys.executable, DRIVER_SPAWN, plan, repo, name], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   text=True, env=env, cwd=self.home, start_new_session=True)
        self.processes.append(process)
        return process

    def sessions(self):
        with open(self.times) as handle:
            return sorted((json.loads(line) for line in handle), key=lambda item: item['start'])

    def result(self, name):
        return helpers.read_json(os.path.join(self.runs, name, 'result.json'))

    def test_sessions_of_two_runs_never_overlap_and_the_waits_are_recorded(self):
        first = self.start('r1', helpers.node_text('p1'), helpers.node_text('p2'))
        second = self.start('r2', helpers.node_text('q1'), helpers.node_text('q2'))
        for process in (first, second):
            out, err = process.communicate(timeout=120)
            self.assertEqual(process.returncode, 0, out + err)
        sessions = self.sessions()
        self.assertEqual(len(sessions), 4)
        for earlier, later in zip(sessions, sessions[1:]):
            self.assertLessEqual(earlier['end'], later['start'], f'{earlier} and {later} overlap')
        workers = [w for name in ('r1', 'r2') for w in self.result(name)['workers']]
        self.assertEqual(len(workers), 4)
        for worker in workers:
            self.assertIn('project_wait_seconds', worker)
            self.assertIsInstance(worker['seconds'], int)
        waits = sorted(w['project_wait_seconds'] for w in workers)
        self.assertGreater(waits[-1], 0.4, 'the last of four sessions that must queue waited for the others')
        self.assertEqual(self.result('r1')['limits']['max_workers_project'], 1)
        report = subprocess.run([sys.executable, '-m', 'pangoloop', 'report', 'r1', '--json'], capture_output=True, text=True,
                                env=support.clean_environment(PANGOLOOP_RUNS=self.runs), cwd=self.home, timeout=60)
        data = json.loads(report.stdout)
        shown = [w['project_wait_seconds'] for node in data['nodes'] for w in node['workers']]
        self.assertTrue(all(isinstance(item, (int, float)) for item in shown), shown)
        self.assertEqual(data['limits']['max_workers_project'], 1)
        self.assertIsNotNone(data['project_wait_seconds'])

    def test_a_limit_of_two_lets_two_sessions_overlap_and_never_three(self):
        first = self.start('r1', helpers.node_text('p1'), helpers.node_text('p2'), limit=2, delay='0.5')
        second = self.start('r2', helpers.node_text('q1'), helpers.node_text('q2'), limit=2, delay='0.5')
        for process in (first, second):
            out, err = process.communicate(timeout=120)
            self.assertEqual(process.returncode, 0, out + err)
        sessions = self.sessions()
        for item in sessions:   # at the start of each session, how many of the others are running
            running = [other for other in sessions if other is not item and other['start'] <= item['start'] < other['end']]
            self.assertLessEqual(len(running), 1, 'a third session started while two ran')

    def test_a_run_that_is_stopped_frees_its_place(self):
        holder = self.start('hold', helpers.node_text('a'), delay='30')   # its one session sleeps 45 seconds
        deadline = time.time() + 60
        while not os.path.exists(os.path.join(self.home, 'hold.log')):
            self.assertLess(time.time(), deadline, 'the first session did not start')
            time.sleep(0.05)
        waiter = self.start('wait', helpers.node_text('b'), delay='0')
        time.sleep(1.5)
        self.assertIsNone(waiter.poll(), 'the second run waits for the place')
        began = time.time()
        os.kill(holder.pid, signal.SIGTERM)   # what `pangoloop stop` does: the engine stops its worker and exits
        out, err = waiter.communicate(timeout=120)
        self.assertEqual(waiter.returncode, 0, out + err)
        self.assertLess(time.time() - began, 40, 'it did not wait for the 45 seconds of the first session')
        holder.communicate(timeout=60)
        self.assertEqual(holder.returncode, 124)
        record = self.result('wait')['workers'][0]
        self.assertGreater(record['project_wait_seconds'], 0.2)


class Exclusive(unittest.TestCase):
    """`exclusive: <name>` on an acceptance node: the commands of two runs that share a name never overlap. The command is
    tests/... written below; it records its start and end in a log, and waits for what the test needs (never a fixed sleep
    where a handshake will do)."""

    BENCH = '''import json, os, sys, time
log, mode, arg = sys.argv[1], sys.argv[2], sys.argv[3]
me = os.environ['PANGOLOOP_RUN']
def note(**fields):
    with open(log, 'a') as handle:
        handle.write(json.dumps(dict(run=me, at=time.time(), **fields)) + '\\n')
note(event='start')
met = None
if mode == 'until-peer-waits':        # arg: the peer's state.json; leave 0.5 s after the peer's acceptance node began to wait
    end = time.time() + 60
    while time.time() < end:
        try:
            if json.load(open(arg))['nodes']['acc']['status'] == 'running':
                break
        except (OSError, ValueError, KeyError):
            pass
        time.sleep(0.05)
    time.sleep(0.5)
elif mode == 'meet':                  # arg: a folder; both runs must be in it at the same time
    os.makedirs(arg, exist_ok=True)
    open(os.path.join(arg, me), 'w').close()
    end = time.time() + 30
    while time.time() < end and len(os.listdir(arg)) < 2:
        time.sleep(0.05)
    met = len(os.listdir(arg)) >= 2
elif mode == 'until-file':            # arg: a file; stay until it exists
    end = time.time() + 120
    while time.time() < end and not os.path.exists(arg):
        time.sleep(0.05)
note(event='end', met=met)
'''

    def setUp(self):
        self.s = Scene(self, helpers.node_text('a'))
        self.bench = os.path.join(self.s.home, 'bench.py')
        with open(self.bench, 'w') as handle:
            handle.write(self.BENCH)
        self.log = os.path.join(self.s.home, 'bench.jsonl')
        self.plans = {}

    def plan(self, name, mode, arg='-', exclusive='bench'):
        nodes = (helpers.node_text('a'),
                 helpers.node_text('acc', role='acceptance', deps='a', exclusive=exclusive,
                                   VERIFY=f'`python3 {self.bench} {self.log} {mode} {arg}`'))
        repo = helpers.make_repo(self.s.home, f'repo-{name}')
        return helpers.write_plan(self.s.home, *nodes, name=f'plan-{name}.md'), repo

    def entries(self):
        if not os.path.exists(self.log):
            return []
        with open(self.log) as handle:
            return [json.loads(line) for line in handle]

    def wait_for_entry(self, run, event, seconds=60):
        end = time.time() + seconds
        while time.time() < end:
            if any(item['run'] == run and item['event'] == event for item in self.entries()):
                return
            time.sleep(0.05)
        raise AssertionError(f'{run} never logged {event}')

    def at(self, run, event):
        return next(item['at'] for item in self.entries() if item['run'] == run and item['event'] == event)

    def test_commands_that_share_a_name_never_overlap_and_the_wait_is_recorded(self):
        s = self.s
        plan1, repo1 = self.plan('r1', 'until-peer-waits', os.path.join(s.runs, 'r2', 'state.json'))
        plan2, repo2 = self.plan('r2', 'quick')
        first = s.start('r1', plan=plan1, repo=repo1)
        self.wait_for_entry('r1', 'start')   # r1 holds the lock now
        second = s.start('r2', plan=plan2, repo=repo2)
        for process in (first, second):
            done = s.finish(process)
            self.assertEqual(done.code, 0, done.out + done.err)
        self.assertLessEqual(self.at('r1', 'end'), self.at('r2', 'start'), 'the second command started after the first one ended')
        waited = s.state('r2')['nodes']['acc']['exclusive_wait_seconds']
        self.assertGreater(waited, 0.2, 'the second run waited, and says so on its node')
        self.assertNotIn('exclusive_wait_seconds', s.state('r2')['nodes']['a'])
        self.assertTrue(os.path.exists(os.path.join(s.runs, '.slots', 'x-bench')))
        self.assertEqual(s.result('r1')['verdict'], 'verified')

    def test_commands_with_different_names_do_overlap(self):
        s = self.s
        meeting = os.path.join(s.home, 'meeting')
        plan1, repo1 = self.plan('r1', 'meet', meeting, exclusive='bench-a')
        plan2, repo2 = self.plan('r2', 'meet', meeting, exclusive='bench-b')
        processes = [s.start('r1', plan=plan1, repo=repo1), s.start('r2', plan=plan2, repo=repo2)]
        for process in processes:
            done = s.finish(process)
            self.assertEqual(done.code, 0, done.out + done.err)
        ends = [item for item in self.entries() if item['event'] == 'end']
        self.assertEqual([item['met'] for item in ends], [True, True], 'each command saw the other one running at the same time')

    def test_a_run_killed_while_it_holds_the_lock_frees_it(self):
        s = self.s
        release = os.path.join(s.home, 'release')
        self.addCleanup(lambda: open(release, 'w').close())   # the command the killed engine left behind ends too
        plan1, repo1 = self.plan('r1', 'until-file', release)
        plan2, repo2 = self.plan('r2', 'quick')
        first = s.start('r1', plan=plan1, repo=repo1)
        self.wait_for_entry('r1', 'start')
        s.kill9(first)
        second = s.start('r2', plan=plan2, repo=repo2)
        done = s.finish(second)
        self.assertEqual(done.code, 0, done.out + done.err)
        self.assertTrue(any(item['run'] == 'r2' and item['event'] == 'end' for item in self.entries()))
        self.assertFalse(any(item['run'] == 'r1' and item['event'] == 'end' for item in self.entries()),
                         'the first command was still running when the second run had finished: its lock was the engine\'s')

    def test_a_script_node_takes_the_lock_too_and_several_names_are_taken_in_sorted_order(self):
        s = self.s
        home = support.temp_dir(self)
        held, waited = slots.acquire_all(home, ['x-b', 'x-a'])
        self.assertEqual(len(held), 2)
        blocked = []
        thread = threading.Thread(target=lambda: blocked.append(slots.acquire_all(home, ['x-a', 'x-c'])), daemon=True)
        thread.start()
        time.sleep(0.3)
        self.assertEqual(blocked, [], 'x-a is held')
        self.assertTrue(slots.try_lock(os.path.join(home, '.slots', 'x-c')) is not None, 'x-c is free: x-a is taken first, in sorted order')
        slots.release(held)
        thread.join(10)
        self.assertEqual(len(blocked[0][0]), 2)
        slots.release(blocked[0][0])
        plan = helpers.write_plan(s.home, helpers.script_node('s', 'run `true`', exclusive='bench, other-one'), name='script.md')
        done = s.run('script', plan=plan)
        self.assertEqual(done.code, 0, done.out + done.err)
        self.assertEqual(s.state('script')['nodes']['s']['exclusive_wait_seconds'] >= 0, True)
        for name in ('x-bench', 'x-other-one'):
            self.assertTrue(os.path.exists(os.path.join(s.runs, '.slots', name)), name)

    def test_the_field_is_refused_on_other_kinds_and_with_bad_names(self):
        s = self.s
        for node, word in ((helpers.node_text('a', exclusive='bench'), 'exclusive belongs to a script or an acceptance node'),
                           (helpers.node_text('rev', role='review', category='review', exclusive='bench'),
                            'exclusive belongs to a script or an acceptance node'),
                           (helpers.node_text('acc', role='acceptance', VERIFY='`true`', exclusive='bad name!'), 'exclusive is')):
            plan = helpers.write_plan(s.home, node, name='bad.md')
            done = s.run('refused', plan=plan)
            self.assertEqual(done.code, 2, done.out + done.err)
            self.assertIn(word, done.err)
            self.assertFalse(os.path.exists(s.folder('refused')))
            self.assertTrue(any('exclusive' in line for line in preflight.check_file(plan)), 'the static check warns too')


class Dots(unittest.TestCase):
    def test_a_folder_that_starts_with_a_dot_is_no_run_for_status_the_page_and_the_name_rules(self):
        home = support.temp_dir(self)
        project = helpers.make_repo(home, 'proj', {'pangoloop.toml': open(os.path.join(support.ROOT, 'tests', 'fixtures',
                                                                                         'routes-hermes.toml')).read()})
        runs = os.path.join(project, '.pangoloop', 'runs')
        os.makedirs(os.path.join(runs, '.slots'))
        support.make_run(runs, 'real')
        env = support.clean_environment()
        env.pop('PANGOLOOP_CONFIG', None)
        done = subprocess.run([sys.executable, '-m', 'pangoloop', 'status', '--json', '--project', project], capture_output=True,
                              text=True, env=env, cwd=home, timeout=60)
        self.assertEqual([row['name'] for row in json.loads(done.stdout)['runs']], ['real'], done.stderr)
        from pangoloop import view
        saved = view.RUNS
        view.RUNS = runs
        self.addCleanup(setattr, view, 'RUNS', saved)
        self.assertEqual([row['name'] for row in view.list_runs()], ['real'])
        plan = helpers.write_plan(project, helpers.node_text('a'), name='p.md')
        refused = subprocess.run([sys.executable, '-m', 'pangoloop', 'run', plan, '--name', '.slots', '--project', project],
                                 capture_output=True, text=True, env=env, cwd=home, timeout=60)
        self.assertEqual(refused.returncode, 2, refused.stdout + refused.stderr)
        self.assertIn('a run name is one word', refused.stderr)


if __name__ == '__main__':
    unittest.main()
