"""The baseline of the queue's dispatcher runs in a thread (the same way a merge does), not in its loop.

A seal needs the project's commands (`[tasks] checks`) checked on its base first. They can take minutes, and the dispatcher used to run them
itself: nothing else moved meanwhile. Now a task in `sealing` that has no base yet waits (one event, one fact), the check runs in a thread,
and the loop goes on: other tasks run, merge and are read. A task is sealed on the tip when its baseline is known, else on the commit of a
check that started after the task entered `sealing`. An experiment holds no sealing place.

Every scene is a project of its own with the stand-in model, as in tests/test_queue.py. The check that is slow is a script that waits for a
file the test makes (only in the copy the baseline makes, so that no run of a task waits): the tests wait for facts, never for a time
(one scene sleeps a few seconds to show that a paused queue writes nothing). The dispatcher is a process that keeps going (`queue serve`)."""
import concurrent.futures
import os
import signal
import subprocess
import sys
import time
import types
import unittest

import support
import test_task_stages as ts
from test_queue import LIMIT, QScene, baseline_record, plain_hidden, plain_task, seal_script

MODULE = ts.Hold(unittest.addModuleCleanup)
SCENARIOS: dict = {}
FUTURES: dict = {}
POOL: list = []

GATE = ('#!/bin/sh\n'
        'case "$PWD" in\n'
        '  *pangoloop-baseline-*)\n'
        '    echo "$PANGOLOOP_BASE" >> "{dir}/calls"\n'
        '    echo "$$" >> "{dir}/pids"\n'
        '    if [ -f "{dir}/kids" ]; then sleep 60 >/dev/null 2>&1 & echo "$!" >> "{dir}/pids"; fi\n'
        '    if [ -f "{dir}/fail" ]; then echo "the gate says no: the file fail is there"; exit 3; fi\n'
        '    while [ ! -f "{dir}/go" ]; do sleep 0.2; done ;;\n'
        'esac\n'
        'exit 0\n')


def scenario(function):
    SCENARIOS[function.__name__] = function
    return function


def got(name):
    if name not in FUTURES:
        FUTURES[name] = POOL[0].submit(SCENARIOS[name])
    return FUTURES[name].result()


def setUpModule():
    support.quiet_resource_warnings()
    POOL.append(concurrent.futures.ThreadPoolExecutor(max_workers=int(os.environ.get('QUEUE_TESTS_WORKERS', '4'))))
    if not os.environ.get('QUEUE_TESTS_LAZY'):
        for name in SCENARIOS:
            FUTURES[name] = POOL[0].submit(SCENARIOS[name])


def tearDownModule():
    POOL[0].shutdown(wait=True)
    POOL.clear()
    FUTURES.clear()


def facts(**kw):
    return types.SimpleNamespace(**kw)


SEALED = ('ready', 'running', 'verified')


class BScene(QScene):
    """A queue project whose `[tasks] checks` ends with `sh bench/gate.sh`: in the baseline's copy it writes the commit it checks into
    `<gate>/calls` and then waits until the file `<gate>/go` exists (or fails at once when `<gate>/fail` exists)."""

    def __init__(self, test, queue_toml):
        toml = ts.TOML.replace('"test -f docs/RULES.md"]', '"test -f docs/RULES.md", "sh bench/gate.sh"]') + '\n[queue]\n' + queue_toml
        super().__init__(test, toml=toml)
        self.gate = os.path.join(self.home, 'gate')
        os.makedirs(self.gate)
        with open(os.path.join(self.folder, 'bench', 'gate.sh'), 'w') as handle:
            handle.write(GATE.format(dir=self.gate))
        self.git('add', '-A')
        self.git('commit', '-q', '-m', 'the check that waits')
        self.tip0 = self.head()

    def calls(self):
        try:
            with open(os.path.join(self.gate, 'calls')) as handle:
                return [line.strip() for line in handle if line.strip()]
        except OSError:
            return []

    def pids(self):
        try:
            with open(os.path.join(self.gate, 'pids')) as handle:
                return [int(line) for line in handle if line.strip()]
        except OSError:
            return []

    def touch(self, name):
        open(os.path.join(self.gate, name), 'w').close()

    def remove(self, name):
        os.remove(os.path.join(self.gate, name))

    def poll(self, check, what, seconds=LIMIT):
        end = time.time() + seconds
        while time.time() < end:
            found = check()
            if found:
                return found
            time.sleep(0.3)
        raise AssertionError(f'{what}: not reached in {seconds} s\n' + self.dump(self.st()))

    def waits(self, name):
        """The events of the task that set the fact `baseline_wait`."""
        return [e for e in self.events(name) if (e['facts'] or {}).get('baseline_wait')]

    def seal_runs(self):
        return [name for name in self.run_names() if name.startswith('seal-')]

    def by_a_person(self, name):
        """The owner commits a file on the main branch: a tip nobody has checked."""
        with open(os.path.join(self.folder, name), 'w') as handle:
            handle.write('a person wrote this\n')
        self.git('add', name)
        self.git('commit', '-q', '-m', 'the owner commits ' + name)
        return self.head()

    def finish(self, server, names=()):
        """Lets the gate go, cancels the tasks and ends the dispatcher without waiting for anything."""
        self.touch('go')
        for name in names:
            self.q('cancel', name)
        kill(server)
        end = time.time() + 120   # a run that was started goes on without its dispatcher: wait until none writes into the project
        while time.time() < end and any(run['state'] == 'running' for run in self.runs_status()):
            time.sleep(0.5)


def kill(server):
    server.send_signal(signal.SIGKILL)
    server.wait()
    server.stdout.close()
    server.stderr.close()


# ------------------------------------------------------------------------------------------------------------------------ scenes

@scenario
def loop_goes_on():
    """While the baseline of the tip is being checked, a task that needs a seal waits with one event, and the dispatcher goes on: a task whose
    set exists is run to `verified`. After the check the seal run starts on the checked commit."""
    s = BScene(MODULE, 'read = false\nmax_running = 3\nmax_sealing = 3\ntick_seconds = 1\n')
    f = facts(s=s, tip=s.tip0)
    s.script(seal_script(['w']))
    s.preseal(plain_task('v'), {'test_hidden.py': plain_hidden('src/v/')})
    s.submit(plain_task('w'))
    s.submit(plain_task('v'))
    server = s.serve()
    try:
        s.poll(lambda: s.calls(), 'the check started')
        s.until(lambda t: t['w']['state'] == 'sealing' and t['w']['waits_for'], 'w waits for the baseline', ticks=False)
        f.status_waiting = s.st()
        f.status_text = s.ok('status').stdout
        f.full_waiting = s.full()
        f.v_verified = s.until(lambda t: t['v']['state'] == 'verified', 'v verified while the check goes on', ticks=False)
        f.w_while = {item['id']: item['state'] for item in s.st()['tasks']}
        f.waits_while = list(s.waits('w'))
        f.calls_while = s.calls()
        f.seal_runs_while = s.seal_runs()
        s.touch('go')
        s.until(lambda t: t['w']['state'] in SEALED, 'w sealed after the check', ticks=False)
        f.events = s.events('w')
        f.calls = s.calls()
        f.status_after = s.st()
    finally:
        s.finish(server, ['w', 'v'])
    return f


@scenario
def merge_while_checking():
    """A task is merged (the merge records the baseline of the new tip) while the check of the old tip still goes on: the waiting task is sealed
    on the new tip, with no second wait."""
    s = BScene(MODULE, 'read = false\nmerge = "auto"\nmerge_retry_seconds = 1\nmax_running = 3\nmax_sealing = 3\ntick_seconds = 1\n')
    f = facts(s=s, old_tip=s.tip0)
    s.script(seal_script(['w']))
    s.preseal(plain_task('m1'), {'test_hidden.py': plain_hidden('src/m1/')})
    s.submit(plain_task('w'))
    server = s.serve()
    try:
        s.poll(lambda: s.calls(), 'the check started')
        s.until(lambda t: t['w']['state'] == 'sealing' and t['w']['waits_for'], 'w waits', ticks=False)
        s.submit(plain_task('m1'))
        s.until(lambda t: t['m1']['state'] == 'done', 'm1 merged while the check goes on', ticks=False)
        f.new_tip = s.head()
        f.calls_at_merge = s.calls()
        s.until(lambda t: t['w']['state'] in SEALED, 'w sealed on the new tip', ticks=False)
        f.events = s.events('w')
        f.waits = list(s.waits('w'))
    finally:
        s.finish(server, ['w', 'm1'])
    return f


@scenario
def tip_moves():
    """The tip moves during a check (the owner commits): the task that waited when the check started is sealed on the checked commit, and the
    sentences name both commits; a task that entered `sealing` after the check started waits for the next check."""
    s = BScene(MODULE, 'read = false\nmax_running = 3\nmax_sealing = 3\ntick_seconds = 1\n')
    f = facts(s=s, first=s.tip0)
    s.script(seal_script(['w1', 'w2']))
    s.submit(plain_task('w1'))
    server = s.serve()
    try:
        s.poll(lambda: s.calls(), 'the first check started')
        s.until(lambda t: t['w1']['state'] == 'sealing' and t['w1']['waits_for'], 'w1 waits', ticks=False)
        f.second = s.by_a_person('owner-note.txt')
        s.submit(plain_task('w2'))
        s.until(lambda t: t['w2']['state'] == 'sealing' and t['w2']['waits_for'], 'w2 waits', ticks=False)
        f.waits_before = {name: list(s.waits(name)) for name in ('w1', 'w2')}
        f.calls_before = s.calls()
        s.touch('go')
        s.until(lambda t: all(t[n]['state'] in SEALED for n in ('w1', 'w2')), 'both sealed', ticks=False)
        f.events = {name: s.events(name) for name in ('w1', 'w2')}
        f.calls = s.calls()
    finally:
        s.finish(server, ['w1', 'w2'])
    return f


@scenario
def fault_in_thread():
    """The check fails in the thread: the queue pauses with one ask; while it is paused nothing is checked again; `unpause` checks again and
    the task goes on."""
    s = BScene(MODULE, 'read = false\nmax_running = 3\nmax_sealing = 3\ntick_seconds = 1\n')
    f = facts(s=s)
    s.script(seal_script(['w']))
    s.touch('fail')
    s.submit(plain_task('w'))
    server = s.serve()
    try:
        s.until(lambda t: any(a['kind'] == 'baseline' for a in s.asks()), 'the baseline ask', ticks=False)
        f.after = s.st()
        f.asks = s.asks()
        f.events_after = s.events('w')
        f.calls_after = s.calls()
        f.seal_runs_after = s.seal_runs()
        time.sleep(4)   # a few ticks of a paused queue: nothing is written, nothing is checked again
        f.events_later = s.events('w')
        f.calls_later = s.calls()
        f.asks_later = s.asks()
        s.remove('fail')
        s.touch('go')
        f.unpause = s.ok('unpause')
        s.until(lambda t: t['w']['state'] in SEALED, 'w sealed after unpause', ticks=False)
        f.events_end = s.events('w')
        f.calls_end = s.calls()
        f.final = s.st()
    finally:
        s.finish(server, ['w'])
    return f


@scenario
def restart_during_check():
    """The dispatcher ends during a check: the next one checks again, writes no second waiting event, and the task is sealed once."""
    s = BScene(MODULE, 'read = false\nmax_running = 3\nmax_sealing = 3\ntick_seconds = 1\n')
    f = facts(s=s)
    s.script(seal_script(['w']))
    s.submit(plain_task('w'))
    first = s.serve()
    second = None
    try:
        s.poll(lambda: s.calls(), 'the first check started')
        s.until(lambda t: t['w']['state'] == 'sealing' and t['w']['waits_for'], 'w waits', ticks=False)
        kill(first)
        f.checking_after_kill = s.st()['baseline'].get('checking')   # the file of the dead dispatcher is stale: not believed
        second = s.serve()
        s.poll(lambda: len(s.calls()) >= 2, 'the second dispatcher checks again')
        f.checking_second = s.poll(lambda: s.st()['baseline'].get('checking'), 'the status says a check goes on')
        s.touch('go')
        s.until(lambda t: t['w']['state'] in SEALED, 'w sealed', ticks=False)
        f.events = s.events('w')
        f.calls = s.calls()
        f.seal_runs = s.seal_runs()
    finally:
        s.finish(second or first, ['w'])
    return f


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # a process that ended and was not collected yet is not running either
    state = subprocess.run(['ps', '-o', 'state=', '-p', str(pid)], capture_output=True, text=True).stdout.strip()
    return bool(state) and not state.startswith('Z')


@scenario
def stop_during_check():
    """A dispatcher with a check going on is stopped (SIGTERM): it exits at once, the check's command and its child are gone, no record is
    written, the small file is removed, the task keeps its waiting fact, and the next dispatcher checks again."""
    s = BScene(MODULE, 'read = false\nmax_running = 3\nmax_sealing = 3\ntick_seconds = 1\n')
    f = facts(s=s)
    s.script(seal_script(['w']))
    s.touch('kids')
    s.submit(plain_task('w'))
    first = s.serve()
    second = None
    try:
        s.poll(lambda: len(s.pids()) >= 2, 'the check started with a child')
        s.until(lambda t: t['w']['state'] == 'sealing' and t['w']['waits_for'], 'w waits', ticks=False)
        f.pids = s.pids()
        f.job_file_before = os.path.exists(os.path.join(s.queue_dir, 'baseline-job.json'))
        began = time.time()
        first.send_signal(signal.SIGTERM)
        first.wait(timeout=60)
        f.exit_seconds = time.time() - began
        f.exit_code = first.returncode
        first.stdout.close()
        first.stderr.close()
        f.alive_after = [pid for pid in f.pids if alive(pid)]
        f.job_file_after = os.path.exists(os.path.join(s.queue_dir, 'baseline-job.json'))
        f.record = baseline_record(s, s.tip0)
        f.waits = list(s.waits('w'))
        s.remove('kids')
        second = s.serve()
        s.poll(lambda: len(s.calls()) >= 2, 'the next dispatcher checks again')
        f.calls = s.calls()
        s.touch('go')
        s.until(lambda t: t['w']['state'] in SEALED, 'w sealed by the next dispatcher', ticks=False)
        f.waits_end = list(s.waits('w'))
    finally:
        s.finish(second or first, ['w'])
    return f


@scenario
def experiments_hold_no_place():
    """`max_sealing = 1` with two experiments and a code task in `sealing`: the experiments do not take the place, the code task does, and the
    status never shows more than the limit; a second code task is blocked with a sentence that is true."""
    s = BScene(MODULE, 'read = false\nmax_running = 3\nmax_sealing = 1\ntick_seconds = 1\n')
    f = facts(s=s, peak=0)
    s.script(seal_script(['c1', 'c2']))
    for name in ('exp-a', 'exp-b'):
        text = ts.EXPERIMENT.replace('id: search-speed', f'id: {name}').replace('src/index/search/', f'src/{name}/')
        s.submit(text, f'{name}.md')
    s.submit(plain_task('c1'))
    s.submit(plain_task('c2'))
    server = s.serve()
    try:
        def look(tasks):
            f.peak = max(f.peak, s.last['sealing'])
            return (all(tasks[n]['state'] == 'sealing' and tasks[n]['waits_for'] for n in ('exp-a', 'exp-b', 'c1')) and tasks['c2']['state'] == 'blocked')
        f.together = s.until(look, 'both experiments and c1 in sealing, c2 blocked', ticks=False)
        f.status = s.st()
        f.status_text = s.ok('status').stdout
        s.touch('go')
        s.until(lambda t: all(t[n]['state'] not in ('sealing', 'blocked') for n in ('exp-a', 'exp-b', 'c1', 'c2')), 'all sealed', ticks=False)
        f.events = {name: s.events(name) for name in ('exp-a', 'exp-b', 'c1', 'c2')}
        f.calls = s.calls()
    finally:
        s.finish(server, ['exp-a', 'exp-b', 'c1', 'c2'])
    return f


@scenario
def seal_by_hand():
    """`pangoloop task seal` by hand still runs the baseline itself and prints its lines."""
    s = BScene(MODULE, 'read = false\n')
    f = facts(s=s)
    s.touch('go')
    task_file = s.write_task('hand.md', plain_task('hand'))
    material = os.path.join(s.home, 'material-hand')
    os.makedirs(material)
    with open(os.path.join(material, 'test_hidden.py'), 'w') as handle:
        handle.write(plain_hidden('src/hand/'))
    f.done = s.task('seal', task_file, '--from', material)
    f.calls = s.calls()
    return f


@scenario
def refuses_without_record():
    """`taskstages.seal(baseline_known=True)` runs no baseline and refuses when the record is not there."""
    s = BScene(MODULE, 'read = false\n')
    f = facts(s=s)
    task_file = s.write_task('refuse.md', plain_task('refuse'))
    code = ("import sys\nfrom pangoloop import taskstages\n"
            "try:\n    taskstages.seal(sys.argv[1], base=sys.argv[2], baseline_known=True)\n"
            "except taskstages.StageError as fault:\n    print('REFUSED ' + ' '.join(fault.lines))\n")
    f.done = subprocess.run([sys.executable, '-c', code, task_file, s.tip0], cwd=s.folder, env=s.env, capture_output=True, text=True)
    f.calls = s.calls()
    return f


# ------------------------------------------------------------------------------------------------------------------------ tests

class LoopGoesOn(unittest.TestCase):
    def test_a_sealing_task_waits_with_one_event_and_the_loop_goes_on(self):
        f = got('loop_goes_on')
        task = {item['id']: item for item in f.status_waiting['tasks']}['w']
        self.assertEqual(len(f.waits_while), 1, 'one event when the wait starts, not one per tick')
        self.assertEqual(f.waits_while[0]['facts']['baseline_wait']['commit'], f.tip)
        self.assertIn(f"sealing waits for the baseline of the tip {f.tip[:10]} of main", f.waits_while[0]['why'])
        self.assertIn('which can take minutes; the dispatcher goes on with other work meanwhile', f.waits_while[0]['why'])
        self.assertEqual(task['waits_for'], [f.waits_while[0]['why']], 'status says the same sentence')
        self.assertEqual(f.calls_while, [f.tip], 'one check, of the tip')
        self.assertEqual(f.seal_runs_while, [], 'no seal run before the check passed')
        print('WAIT SENTENCE:', task['waits_for'][0])

    def test_a_task_that_is_ready_runs_to_verified_while_the_check_goes_on(self):
        f = got('loop_goes_on')
        self.assertEqual(f.v_verified['v']['state'], 'verified')
        self.assertEqual(f.w_while['w'], 'sealing', 'the check had not ended when v was verified')

    def test_the_document_of_the_page_and_the_text_say_it(self):
        f = got('loop_goes_on')
        page = {item['id']: item for item in f.full_waiting['tasks']}['w']
        self.assertTrue(any('baseline of the tip' in reason for reason in page['waits_for']), page['waits_for'])
        self.assertIn('waits: sealing waits for the baseline of the tip', f.status_text)
        self.assertEqual(f.status_waiting['baseline']['checking']['commit'], f.tip, 'the status of another process says a check goes on')
        self.assertIn('is going on in the dispatcher now', f.status_text)

    def test_the_seal_starts_on_the_checked_commit_and_clears_the_fact(self):
        f = got('loop_goes_on')
        whys = [str(e['why']) for e in f.events]
        self.assertTrue(any(f'the run seal-w-r1 is about to start on the tip {f.tip[:10]} of main' in why for why in whys), whys)
        self.assertTrue(any(f'the run seal-w-r1 started on the tip {f.tip[:10]} of main' in why for why in whys), whys)
        self.assertEqual(f.calls, [f.tip], 'the checked commit was checked once')
        self.assertIsNone(f.status_after['baseline'].get('checking'), 'no check goes on any more')
        folded = {}
        for event in f.events:
            folded.update(event['facts'] or {})
        self.assertIsNone(folded.get('baseline_wait'), 'the fact is cleared when the seal starts')
        intent = [e for e in f.events if (e['facts'] or {}).get('seal_intent')]
        self.assertEqual(intent[0]['facts']['seal_intent']['base'], f.tip)


class MergeWhileChecking(unittest.TestCase):
    def test_a_merge_records_the_new_tip_and_the_waiting_task_seals_on_it(self):
        f = got('merge_while_checking')
        self.assertNotEqual(f.new_tip, f.old_tip)
        self.assertEqual(f.calls_at_merge, [f.old_tip], 'the check of the old tip was still going on')
        self.assertEqual(len(f.waits), 1)
        self.assertIn(f.old_tip[:10], f.waits[0]['why'])
        whys = [str(e['why']) for e in f.events]
        self.assertTrue(any(f'the run seal-w-r1 is about to start on the tip {f.new_tip[:10]} of main' in why for why in whys), whys)


class TipMoves(unittest.TestCase):
    def test_a_task_that_waited_is_sealed_on_the_checked_commit_and_the_sentence_names_both(self):
        f = got('tip_moves')
        whys = [str(e['why']) for e in f.events['w1']]
        tail = f'on the commit {f.first[:10]} of main (its baseline is known; the tip is now {f.second[:10]})'
        self.assertTrue(any(f'the run seal-w1-r1 is about to start {tail}' in why for why in whys), whys)
        self.assertTrue(any(f'the run seal-w1-r1 started {tail}' in why for why in whys), whys)
        print('SENTENCE:', [why for why in whys if 'is about to start' in why][0])

    def test_a_task_that_entered_sealing_after_the_check_started_waits_for_the_next_check(self):
        f = got('tip_moves')
        whys = [str(e['why']) for e in f.events['w2']]
        self.assertTrue(any(f'the run seal-w2-r1 is about to start on the tip {f.second[:10]} of main' in why for why in whys), whys)
        self.assertEqual(f.calls, [f.first, f.second], 'the second check is of the new tip')
        self.assertEqual(f.calls_before, [f.first], 'no second check while the first one goes on')
        self.assertEqual({name: len(items) for name, items in f.waits_before.items()}, {'w1': 1, 'w2': 1})


class FaultInThread(unittest.TestCase):
    def test_the_queue_pauses_with_one_ask_and_no_seal_run(self):
        f = got('fault_in_thread')
        self.assertTrue(f.after['paused'])
        asks = [a for a in f.asks if a['kind'] == 'baseline']
        self.assertEqual(len(asks), 1)
        self.assertIn('baseline fault', asks[0]['question'])
        self.assertIn('the gate says no', asks[0]['question'], 'the sentence carries the end of the output')
        self.assertIn('unpause', asks[0]['question'])
        task = {item['id']: item for item in f.after['tasks']}['w']
        self.assertEqual(task['state'], 'sealing')
        self.assertNotIn('returned', [e['state'] for e in f.events_after])
        self.assertEqual(f.seal_runs_after, [])

    def test_a_paused_queue_checks_nothing_again_and_writes_nothing(self):
        f = got('fault_in_thread')
        self.assertEqual(len(f.events_later), len(f.events_after))
        self.assertEqual(f.calls_later, f.calls_after)
        self.assertEqual(len(f.calls_after), 1)
        self.assertEqual([a['kind'] for a in f.asks_later], ['baseline'])

    def test_unpause_checks_again_in_the_thread_and_the_task_goes_on(self):
        f = got('fault_in_thread')
        self.assertEqual(len(f.calls_end), 2, 'the check ran again')
        self.assertEqual(f.final['asks'], [])
        self.assertFalse(f.final['paused'])
        self.assertTrue(any('baseline is checked again' in str(e['why']) for e in f.events_end))
        self.assertEqual(len([e for e in f.events_end if (e['facts'] or {}).get('baseline_wait')]), 1, 'one waiting event in all')


class RestartDuringCheck(unittest.TestCase):
    def test_the_next_dispatcher_checks_again_without_a_second_waiting_event(self):
        f = got('restart_during_check')
        self.assertEqual(len(f.calls), 2, 'the second dispatcher started its own check: ' + str(f.calls))
        self.assertEqual(len([e for e in f.events if (e['facts'] or {}).get('baseline_wait')]), 1)
        self.assertIsNone(f.checking_after_kill, 'a file of a dispatcher that is gone is not believed')
        self.assertIsNotNone(f.checking_second)

    def test_nothing_is_sealed_twice(self):
        f = got('restart_during_check')
        intents = [e for e in f.events if (e['facts'] or {}).get('seal_intent')]
        self.assertEqual(len(intents), 1)
        self.assertLessEqual(len(f.seal_runs), 1)
        self.assertTrue(all(name == 'seal-w-r1' for name in f.seal_runs))


class StopDuringCheck(unittest.TestCase):
    def test_a_stop_does_not_wait_for_the_check_and_leaves_nothing_behind(self):
        f = got('stop_during_check')
        self.assertEqual(f.exit_code, 0)
        self.assertLess(f.exit_seconds, 10, 'the dispatcher exited at once, not after the check')
        self.assertEqual(len(f.pids), 2, 'the script and its child')
        self.assertEqual(f.alive_after, [], 'neither the command nor its child is running')
        self.assertTrue(f.job_file_before)
        self.assertFalse(f.job_file_after, 'the small file is removed')
        self.assertIsNone(f.record, 'a cancelled check writes no record')
        print('STOP EXIT SECONDS:', round(f.exit_seconds, 2))

    def test_the_next_dispatcher_checks_again_and_the_task_keeps_its_one_waiting_event(self):
        f = got('stop_during_check')
        self.assertEqual(len(f.waits), 1)
        self.assertEqual(len(f.waits_end), 1)
        self.assertEqual(f.calls, [f.s.tip0, f.s.tip0])


class Experiments(unittest.TestCase):
    def test_two_experiments_do_not_stop_a_task_from_taking_the_place(self):
        f = got('experiments_hold_no_place')
        self.assertEqual({n: f.together[n]['state'] for n in ('exp-a', 'exp-b', 'c1', 'c2')},
                         {'exp-a': 'sealing', 'exp-b': 'sealing', 'c1': 'sealing', 'c2': 'blocked'})
        self.assertEqual(f.status['max_sealing'], 1)
        self.assertEqual(f.status['sealing'], 1, 'the status counts the tasks that hold a place')
        self.assertLessEqual(f.peak, 1, 'never more than the limit in this scene')
        self.assertIn('sealing 1 of 1', f.status_text)

    def test_the_sentence_about_places_is_true(self):
        f = got('experiments_hold_no_place')
        tasks = {item['id']: item for item in f.status['tasks']}
        self.assertEqual(tasks['c2']['waits_for'], ['all 1 sealing places are taken (1 task is sealing)'])
        print('PLACES SENTENCE:', tasks['c2']['waits_for'][0])

    def test_experiments_wait_for_the_thread_like_the_others_and_are_sealed_after_it(self):
        f = got('experiments_hold_no_place')
        for name in ('exp-a', 'exp-b'):
            self.assertEqual(len([e for e in f.events[name] if (e['facts'] or {}).get('baseline_wait')]), 1)
            self.assertIn('ready', [e['state'] for e in f.events[name]])
        self.assertEqual(len(f.calls), 1, 'one check served all of them')


class ByHand(unittest.TestCase):
    def test_task_seal_by_hand_runs_and_prints_its_baseline(self):
        f = got('seal_by_hand')
        self.assertEqual(f.done.returncode, 0, f.done.stdout + f.done.stderr)
        self.assertIn('baseline on', f.done.stdout)
        self.assertIn('every command passed', f.done.stdout)
        self.assertEqual(len(f.calls), 1)

    def test_a_seal_that_was_told_the_baseline_is_known_refuses_without_the_record_and_runs_nothing(self):
        f = got('refuses_without_record')
        self.assertIn('REFUSED the baseline of', f.done.stdout, f.done.stdout + f.done.stderr)
        self.assertIn('is not recorded', f.done.stdout)
        self.assertEqual(f.calls, [], 'no command ran')


class KnownRecord(unittest.TestCase):
    def test_no_command_means_nothing_to_check(self):
        from pangoloop import taskbaseline
        self.assertTrue(taskbaseline.known('/nowhere', types.SimpleNamespace(tasks={}), 'HEAD'))


if __name__ == '__main__':
    unittest.main()
