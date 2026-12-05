"""A hold on a task type (December 5, 2026): `queue hold --type experiment --reason ...` and `queue release --type experiment`. While it stands no task of
the type is started (no read, no seal, no work run); a merge of a verified one goes on, a run that goes is not touched, the tasks of other types are
not touched, a task of the type submitted later is covered too, and no task's own state changes. It is a fact of the queue (`holds.json` beside
`pause.json`), shown in `queue status` and its `--json` (`held_types`); a task's `waits_for` says who held the type and why. A drain with a held
type can finish."""
import json
import os
import subprocess
import sys
import time
import unittest

import support
import test_task_stages as ts
from test_queue import STANDIN, QScene, plain_hidden, plain_task

REASON = 'the machine is needed for something else'
SENTENCE = f'the type code is held by main-agent: {REASON}'


def put(s, name, state, kind='code', card=None, facts=None):
    """A task of a given state, written into the events files by hand (the way tests/test_queue_missing_run.py does it)."""
    folder = os.path.join(s.queue_dir, 'tasks', name)
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, 'r1.md'), 'w') as handle:
        handle.write(card or plain_task(name))
    lines = []
    for number, (what, extra) in enumerate((('submitted', {}), (state, dict(facts or {}))), 1):
        lines.append(json.dumps({'seq': number, 'at': '2026-12-05T00:00:00Z', 't': 1.0 + number, 'id': name, 'revision': 1, 'state': what, 'who': 'test',
                                 'why': 'test', 'facts': dict({'type': kind, 'title': name}, **extra)}))
    with open(os.path.join(folder, 'events.jsonl'), 'a') as handle:
        handle.write('\n'.join(lines) + '\n')


def verified(s, name):
    put(s, name, 'verified', facts={'attempt': 1, 'run': f'task-{name}-r1', 'result_commit': 'c0ffee' * 6 + '0000', 'result_branch': f'task/{name}-r1'})


class Hold(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        support.quiet_resource_warnings()
        s = cls.s = QScene(ts.Hold(cls.addClassCleanup), 'read = false\nmerge = "auto"\nmerge_retry_seconds = 1\ntick_seconds = 1\n')
        log = os.path.join(s.home, 'merge.log')
        script = os.path.join(s.home, 'merge.json')
        with open(script, 'w') as handle:
            json.dump({}, handle)
        s.env = dict(s.env, STANDIN_LOG=log, STANDIN_MERGE=script)
        s.preseal(plain_task('c-run'), {'test_hidden.py': plain_hidden('src/c-run/')})
        s.script({'task-c-run-r1:work': [{'sleep': 900}]})
        s.submit(plain_task('c-run'))
        cls.log = []   # the lines the dispatcher said in its passes
        cls.addClassCleanup(lambda: [s.q('cancel', name) for name in ('c-run', 'c-later')])   # its run is stopped, so that the folder can go
        cls.tick_until(lambda t: t['c-run']['state'] == 'running', 'c-run running')

    @classmethod
    def standin(cls, *args):
        return subprocess.run([sys.executable, STANDIN, 'queue', *args], cwd=cls.s.folder, env=cls.s.env, capture_output=True, text=True, timeout=600)

    @classmethod
    def tick_until(cls, check, what, seconds=240):
        import time
        end = time.time() + seconds
        while time.time() < end:
            done = cls.standin('serve', '--once')
            assert done.returncode == 0, done.stdout + done.stderr
            cls.log += done.stdout.splitlines()
            found = cls.s.tasks()
            if check(found):
                return found
            time.sleep(0.4)
        raise AssertionError(f'{what}: ' + str({k: v['state'] for k, v in cls.s.tasks().items()}))

    def test_1_the_usage_and_the_answers_of_the_commands(self):
        s = self.s
        none = s.q('hold')
        print('\nNO ARGUMENT:', none.stderr.strip().splitlines()[0], '| exit', none.returncode)
        self.assertEqual(none.returncode, 2)
        both = s.q('hold', 'c-run', '--type', 'code')
        print('BOTH:', both.stderr.strip().splitlines()[0], '| exit', both.returncode)
        self.assertEqual(both.returncode, 2)
        self.assertIn('an id and --type together are refused', both.stderr)
        unknown = s.q('hold', '--type', 'experimen')
        print('UNKNOWN:', unknown.stderr.strip(), '| exit', unknown.returncode)
        self.assertEqual(unknown.returncode, 2)
        self.assertIn('is not a task type; the known types are code, experiment', unknown.stderr)
        nothing = s.q('release', '--type', 'code')
        print('RELEASE OF A TYPE THAT IS NOT HELD:', nothing.stdout.strip(), '| exit', nothing.returncode)
        self.assertEqual(nothing.returncode, 0)
        self.assertIn('the type code is not held; nothing to release', nothing.stdout)
        self.assertEqual(s.st()['held_types'], [])

    def test_2_a_held_type_starts_nothing_and_a_merge_a_running_task_and_another_type_are_left_alone(self):
        s = self.s
        verified(s, 'c-merge')
        put(s, 'c-ready', 'ready')
        put(s, 'e-ready', 'ready', kind='experiment', card=ts.EXPERIMENT.replace('id: search-speed', 'id: e-ready'))
        s.preseal(plain_task('c-later'), {'test_hidden.py': plain_hidden('src/c-later/')})
        done = s.ok('hold', '--type', 'code', '--reason', REASON)
        print('HOLD:', done.stdout.strip())
        self.assertIn(f'the type code is held: {REASON}', done.stdout)
        again = s.ok('hold', '--type', 'code')
        self.assertIn('the type code is held already, by main-agent', again.stdout)
        late = s.submit(plain_task('c-later'))   # submitted after the hold: covered too
        self.assertEqual(late.returncode, 0, late.stdout + late.stderr)
        found = self.tick_until(lambda t: t['c-merge']['state'] == 'done' and any(line.startswith('e-ready:') for line in self.log), 'the merge is done and the other type was tried')
        for _ in range(3):
            self.log += self.standin('serve', '--once').stdout.splitlines()
        found = s.tasks()
        events = {name: s.events(name) for name in ('c-run', 'c-ready', 'c-later', 'e-ready', 'c-merge')}
        print('STATES:', {name: found[name]['state'] for name in events})
        self.assertEqual(found['c-run']['state'], 'running', 'a run that goes is not touched')
        self.assertEqual(found['c-merge']['state'], 'done', 'the merge of a verified task goes on')
        self.assertEqual(found['c-ready']['state'], 'ready', 'the state of a held task does not change')
        self.assertEqual(found['c-later']['state'], 'submitted', 'a task submitted later is not read or sealed')
        said = [line for line in self.log if line.startswith(('e-ready:', 'c-ready:', 'c-later:'))]
        print('SAID BY THE DISPATCHER:', [line[:110] for line in said][:2], f'({len(said)} lines)')
        self.assertTrue(any(line.startswith('e-ready:') for line in said), 'a task of another type is tried (nothing is sealed for it here, so the start is refused and said)')
        self.assertFalse(any(line.startswith(('c-ready:', 'c-later:')) for line in said), 'no start was tried for a task of the held type')
        self.assertEqual(found['c-run']['state'], 'running')
        self.assertEqual(len(events['c-ready']), 2, 'no event was written for the held task')
        self.assertEqual([e['state'] for e in events['c-later'] if e['state']], ['submitted'], 'the later task is not read, sealed or run')
        print('WAITS c-ready:', found['c-ready']['waits_for'])
        print('WAITS c-later:', found['c-later']['waits_for'])
        self.assertEqual(found['c-ready']['waits_for'], [SENTENCE])
        self.assertEqual(found['c-later']['waits_for'], [SENTENCE])   # still submitted, and the line says why
        self.assertNotIn(SENTENCE, found['e-ready']['waits_for'])

    def test_3_status_text_json_and_the_page_data_show_the_hold(self):
        s = self.s
        data = s.st()
        print('HELD_TYPES:', data['held_types'])
        self.assertEqual([(h['type'], h['by'], h['reason']) for h in data['held_types']], [('code', 'main-agent', REASON)])
        self.assertTrue(data['held_types'][0]['since'])
        line = next(line for line in s.ok('status').stdout.splitlines() if line.startswith('held type'))
        print('STATUS LINE:', line)
        self.assertIn(f'held type: code, by main-agent since', line)
        self.assertIn(REASON, line)
        self.assertEqual(s.full()['held_types'], data['held_types'])

    def test_4_release_lets_the_tasks_of_the_type_start_again(self):
        s = self.s
        done = s.ok('release', '--type', 'code')
        print('RELEASE:', done.stdout.strip())
        self.assertIn('the type code is released', done.stdout)
        self.assertEqual(s.st()['held_types'], [])
        self.assertFalse(os.path.exists(os.path.join(s.queue_dir, 'holds.json')))
        found = self.tick_until(lambda t: any(line.startswith('c-ready:') for line in self.log) and t['c-later']['state'] != 'submitted', 'both start now')
        print('AFTER RELEASE:', {name: found[name]['state'] for name in ('c-ready', 'c-later')}, [line[:100] for line in self.log if line.startswith('c-ready:')][:1])
        self.assertNotEqual(found['c-later']['state'], 'submitted', 'the task submitted during the hold goes on')


class Drain(unittest.TestCase):
    def test_a_drain_waits_for_a_run_of_a_held_type_and_a_ready_task_of_it_does_not_keep_it_waiting(self):
        """The hold adds nothing to what a drain waits for: every run that goes counts, of a held type too; a ready task beside it never did."""
        support.quiet_resource_warnings()
        s = QScene(ts.Hold(self.addCleanup), 'read = false\ntick_seconds = 1\n')
        s.preseal(plain_task('d-run'), {'test_hidden.py': plain_hidden('src/d-run/')})
        s.script({'task-d-run-r1:work': [{'sleep': 25}]})
        s.submit(plain_task('d-run'))
        s.until(lambda t: t['d-run']['state'] == 'running', 'd-run running')
        s.ok('hold', '--type', 'code', '--reason', 'drain test')
        put(s, 'd-ready', 'ready')   # a ready task of the held type beside the run
        s.ok('drain')
        out = os.path.join(s.home, 'serve.out')
        with open(out, 'w') as handle:
            serve = subprocess.Popen([sys.executable, '-m', 'pangoloop', 'queue', 'serve'], cwd=s.folder, env=s.env, stdout=handle, stderr=subprocess.STDOUT)
        self.addCleanup(lambda: serve.poll() is None and serve.kill())
        self.addCleanup(lambda: s.q('cancel', 'd-run'))
        time.sleep(8)
        with open(out) as handle:
            early = handle.read()
        print('\nWHILE THE RUN GOES: exit', serve.poll(), '| output has "drained":', 'drained' in early)
        self.assertIsNone(serve.poll(), 'serve under a drain does not exit while a run of the held type goes')
        self.assertNotIn('drained: nothing runs', early)
        self.assertEqual(s.tasks()['d-run']['state'], 'running')
        code = serve.wait(timeout=240)
        with open(out) as handle:
            late = handle.read()
        print('WHEN IT HAS ENDED: exit', code, '|', late.strip().splitlines()[-1])
        self.assertEqual(code, 0)
        self.assertIn('drained: nothing runs', late)
        self.assertEqual(s.tasks()['d-ready']['state'], 'ready', 'the ready task of the held type never kept the drain waiting, and was not started')


if __name__ == '__main__':
    unittest.main()
