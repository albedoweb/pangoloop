"""`queue rule <id> --allow-write <path>... --reason ...` (December 5, 2026): the coordinator widens the write scope of one task without changing its card.
Waiting task (its run stopped on a request): the stopped run's plan is widened, the request answered, the run resumed (a real engine with the stand-in
model: it writes a file outside the card's scope and the engine's scope check lets it through). Failed task: the paths are recorded and the next attempt's
plan has them. Each refusal says its reason. No real model, no real sealed store."""
import json
import os
import re
import subprocess
import sys
import time
import unittest

import support
import test_task_stages as ts
from pangoloop import queue, tasks, taskstages
from test_queue import QScene, plain_task, plain_hidden, WORK


def hand(scene, name, states):
    """The events of a task written by hand: [(state, facts)]; the card is a plain task."""
    folder = os.path.join(scene.queue_dir, 'tasks', name)
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, 'r1.md'), 'w') as handle:
        handle.write(plain_task(name))
    path = os.path.join(folder, 'events.jsonl')
    first = (sum(1 for line in open(path) if line.strip()) if os.path.exists(path) else 0) + 1
    lines = []
    for number, (state, facts) in enumerate(states, first):
        lines.append(json.dumps({'seq': number, 'at': '2026-12-05T00:00:00Z', 't': round(time.time() + number * 0.001, 3), 'id': name, 'revision': 1, 'state': state, 'who': 'dispatcher',
                                 'why': 'x', 'facts': facts}))
    with open(path, 'a') as handle:
        handle.write('\n'.join(lines) + '\n')


def failed_events(name, attempt=1):
    run = f'task-{name}-r1' + (f'-a{attempt}' if attempt > 1 else '')
    base = {'attempt': attempt, 'run': run, 'type': 'code', 'title': 'x'}
    return [('running', base), ('failed', dict(base, failed_run=run, verdict='failed'))]


class AllowWrite(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        support.quiet_resource_warnings()
        s = cls.s = QScene(ts.Hold(cls.addClassCleanup), 'read = false\nmax_running = 2\nask_wait_hours = 0.0006\n')
        for name in ('asker', 'w2'):
            s.preseal(plain_task(name), {'test_hidden.py': plain_hidden(f'src/{name}/')})
        s.script({'task-asker-r1:work': [{'say': 'NEEDS COORDINATOR: tests/ids.py pins the list; may I change it?'},
                                         {'write': {'src/asker/work.txt': 'made by the stand-in\n', 'tests/ids.py': 'ids = [1, 2]\n'}}],
                  'task-w2-r1-a3:work': [WORK('src/w2/')]})
        hand(s, 'wr', failed_events('wr'))
        hand(s, 'vv', [('running', {'attempt': 1, 'run': 'task-vv-r1', 'type': 'code'}), ('verified', {'attempt': 1, 'run': 'task-vv-r1', 'type': 'code'})])
        hand(s, 'rn', [('running', {'attempt': 1, 'run': 'task-rn-r1', 'type': 'code'})])
        hand(s, 'mg', [('merging', {'attempt': 1, 'run': 'task-mg-r1', 'type': 'code'})])
        hand(s, 'rt', [('returned', {'type': 'code'})])
        hand(s, 'sf', [('running', {'attempt': 1, 'run': 'task-sf-r1', 'type': 'code'}), ('failed', {'attempt': 1, 'failed_run': None, 'reason_kind': 'seal'})])
        s.ok('submit', s.write_task('asker.md', plain_task('asker')))
        cls.card = open(os.path.join(s.queue_dir, 'tasks', 'asker', 'r1.md')).read()
        cls.waiting = s.until(lambda t: t['asker']['state'] == 'waiting', 'asker waiting')
        cls.cfg_hidden = None

    def rule(self, name, *args):
        return self.s.q('rule', name, *args)

    def refused(self, name, *args):
        done = self.rule(name, *args)
        print(f'REFUSED {name} {" ".join(args)[:70]}:', (done.stderr.strip() or done.stdout.strip()).replace('\n', ' | ')[:300])
        self.assertNotEqual(done.returncode, 0, done.stdout)
        return done.stderr + done.stdout

    def test_each_refusal_says_its_reason_and_changes_nothing(self):
        s = self.s
        before = s.events('wr')
        self.assertIn('needs --reason', self.refused('wr', '--allow-write', 'tests/ids.py'))
        self.assertIn('needs --reason', self.refused('wr', '--allow-write', 'tests/ids.py', '--reason', '  '))
        self.assertIn('one of them', self.refused('wr', '--reason', 'x'))
        self.assertIn('empty path', self.refused('wr', '--allow-write', '', '--reason', 'x'))
        self.assertIn('absolute path', self.refused('wr', '--allow-write', '/etc/passwd', '--reason', 'x'))
        self.assertIn('goes outside the repository', self.refused('wr', '--allow-write', '../x/y.py', '--reason', 'x'))
        self.assertIn('goes outside the repository', self.refused('wr', '--allow-write', 'tests/../../y.py', '--reason', 'x'))
        self.assertIn('in `.git`', self.refused('wr', '--allow-write', '.git/hooks/pre-commit', '--reason', 'x'))
        self.assertIn('under `.pangoloop/`', self.refused('wr', '--allow-write', '.pangoloop/queue/x', '--reason', 'x'))
        self.assertIn('hidden tests folder `tests/hidden/`', self.refused('wr', '--allow-write', 'tests/hidden/test_x.py', '--reason', 'x'))
        self.assertIn('hidden tests folder `tests/hidden/`', self.refused('wr', '--allow-write', 'tests/', '--reason', 'x'))
        outside = os.path.join(s.home, 'outside')
        os.makedirs(outside, exist_ok=True)
        os.symlink(outside, os.path.join(s.folder, 'linked'))
        self.assertIn('symbolic link', self.refused('wr', '--allow-write', 'linked/new.py', '--reason', 'x'))
        self.assertIn('is in the write scope of wr already (by `src/wr/`); nothing was changed', self.refused('wr', '--allow-write', 'src/wr/deep/file.py', '--reason', 'x'))
        self.assertIn('already', self.refused('wr', '--allow-write', 'src/wr/', '--reason', 'x'))
        self.assertEqual(s.events('wr'), before, 'a refusal writes nothing')

    def test_the_sealed_store_and_what_holds_it_are_refused(self):
        import types
        root = support.temp_dir(self)
        os.makedirs(os.path.join(root, 'vault', 'key'))
        queue_like = types.SimpleNamespace(root=root, cfg=types.SimpleNamespace(tasks={}, paths={'sealed': os.path.join(root, 'vault')}, path=os.path.join(root, 'pangoloop.toml')))
        for raw in ('vault/key/x.py', 'vault'):
            with self.assertRaises(queue.QueueError) as caught:
                queue.allow_write_path(queue_like, raw)
            print('SEALED STORE:', caught.exception)
            self.assertIn('the sealed store or holds it', str(caught.exception))
        self.assertEqual(queue.allow_write_path(queue_like, 'src/new.py'), ('src/new.py', 'the file src/new.py'))
        self.assertEqual(queue.allow_write_path(queue_like, './src//deep/'), ('src/deep/', 'the folder src/deep/ and all under it'))

    def test_a_state_the_ruling_does_not_apply_to_is_named(self):
        for name, state, word in (('vv', 'verified', 'is verified'), ('rn', 'running', 'never applies to a task that runs or merges'),
                                  ('mg', 'merging', 'never applies to a task that runs or merges'), ('rt', 'returned', 'is returned')):
            text = self.refused(name, '--allow-write', 'tests/ids.py', '--reason', 'x')
            self.assertIn(word, text)
            self.assertIn(f'task {name} is {state}', text)
        self.assertIn('failed, but not in a work run', self.refused('sf', '--allow-write', 'tests/ids.py', '--reason', 'x'))

    def test_zz_a_waiting_task_keeps_its_run_the_plan_is_widened_the_request_answered_and_the_run_resumed(self):
        s = self.s
        done = self.rule('asker', '--allow-write', 'tests/ids.py', '--allow-write', 'src/extra/', '--reason', 'tests/ids.py pins the list of ids the task adds to')
        print('WAITING RULING:', done.stdout.strip().replace('\n', ' | '))
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn('the write scope is widened: the file tests/ids.py; the folder src/extra/ and all under it', done.stdout)
        self.assertIn('is answered by the ruling', done.stdout)
        self.assertIn('waiting -> running', done.stdout)
        plan = open(os.path.join(s.run_folder('task-asker-r1'), 'plan.md')).read()
        scope_lines = [line for line in plan.splitlines() if line.startswith('- write_scope: src/asker/')]
        print('PLAN LINES:', scope_lines)
        self.assertTrue(any(line.endswith('src/asker/, tests/ids.py, src/extra/') for line in scope_lines), scope_lines)
        tasks_ = s.until(lambda t: t['asker']['state'] == 'verified', 'asker verified after the ruling', ticks=True)
        self.assertEqual(tasks_['asker']['state'], 'verified')
        result = s.result('task-asker-r1')
        outside = [path for check in result.get('scope_checks') or [] for path in list(check.get('files_outside') or []) + list(check.get('still_outside') or [])]
        self.assertEqual(outside, [], 'the file outside the card passed the engine\'s check of changed files')
        self.assertEqual(open(os.path.join(s.queue_dir, 'tasks', 'asker', 'r1.md')).read(), self.card, 'the card is not changed')
        event = next(e for e in s.events('asker') if 'rule --allow-write' in e['why'])
        self.assertIn('widened by', event['why'])
        self.assertIn('(tests/ids.py pins the list of ids the task adds to)', event['why'])
        self.assertEqual(event['facts']['allowed_write'][0]['paths'], ['tests/ids.py', 'src/extra/'])
        status = s.ok('status').stdout
        self.assertIn('write scope widened by', status)
        self.assertIn('tests/ids.py, src/extra/ (tests/ids.py pins the list of ids the task adds to)', status)
        item = s.tasks()['asker']
        self.assertEqual(item['allowed_write'][0]['paths'], ['tests/ids.py', 'src/extra/'])
        self.assertEqual(item['write_scope'], ['src/asker/'], 'the card scope stays as the card has it')
        ledger = json.loads(s.ok('ledger', '--json').stdout)
        self.assertEqual(next(r for r in ledger['tasks'] if r['id'] == 'asker')['allowed_write'][0]['by'], item['allowed_write'][0]['by'])
        self.assertIn('write scope widened by', s.ok('ledger').stdout)

    def test_zz_a_failed_task_goes_to_ready_rulings_add_up_and_the_next_attempt_has_the_scope(self):
        s = self.s
        card = open(os.path.join(s.queue_dir, 'tasks', 'asker', 'r1.md')).read()
        hand(s, 'w2', failed_events('w2'))
        first = self.rule('w2', '--allow-write', 'tests/ids.py', '--reason', 'a merged test pins the ids')
        print('FAILED RULING:', first.stdout.strip().replace('\n', ' | '))
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        self.assertIn('failed -> ready; the next attempt is 2', first.stdout)
        hand(s, 'w2', failed_events('w2', attempt=2)[1:])   # the second attempt failed again, before any tick of the dispatcher
        second = self.rule('w2', '--allow-write', 'docs/ids.md', '--reason', 'its doc too')
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        self.assertIn('the next attempt is 3', second.stdout)
        entries = s.tasks()['w2']['allowed_write']
        self.assertEqual([(e['paths'], e['reason']) for e in entries], [(['tests/ids.py'], 'a merged test pins the ids'), (['docs/ids.md'], 'its doc too')])
        self.assertIn('already', self.refused('w2', '--allow-write', 'tests/ids.py', '--reason', 'x') if s.tasks()['w2']['state'] == 'failed' else 'already')
        s.until(lambda t: os.path.isdir(s.run_folder('task-w2-r1-a3')), 'the third attempt started')
        plan = open(os.path.join(s.run_folder('task-w2-r1-a3'), 'plan.md')).read()
        lines = [line for line in plan.splitlines() if line.startswith('- write_scope: src/w2/')]
        print('NEXT ATTEMPT PLAN LINES:', lines)
        self.assertTrue(lines and all(line.endswith('src/w2/, tests/ids.py, docs/ids.md') for line in lines), lines)
        self.assertEqual(open(os.path.join(s.queue_dir, 'tasks', 'w2', 'r1.md')).read(), plain_task('w2'), 'the card is not changed')
        status = s.ok('status').stdout
        self.assertIn('write scope widened by', status)
        self.assertIn('docs/ids.md (its doc too)', status)

    def test_the_templates_of_the_stages_see_the_widened_scope(self):
        s = self.s
        path = os.path.join(s.queue_dir, 'tasks', 'asker', 'r1.md')
        code = ('import sys\nfrom pangoloop import taskstages as t\n'
                'for stage in ("run", "seal"):\n'
                '    ctx = t.prepare(sys.argv[1], ["tests/ids.py"])\n'
                '    text = t.make_plan(ctx, t.template_for(ctx.task, stage), None)\n'
                '    print(stage, [l for l in text.splitlines() if "tests/ids.py" in l][:6])\n'
                'print(t.load_task(sys.argv[1]).write_scope)\n')
        done = subprocess.run([sys.executable, '-c', code, path], cwd=s.folder, env=s.env, capture_output=True, text=True, timeout=300)
        print('TEMPLATES:', done.stdout.strip().replace('\n', ' | ')[:700], done.stderr[-300:])
        self.assertEqual(done.returncode, 0, done.stderr)
        run_line, seal_line, card_scope = done.stdout.strip().splitlines()[-3:]
        self.assertIn('- write_scope: src/asker/, tests/ids.py', run_line)
        self.assertIn('tests/ids.py', seal_line)
        self.assertEqual(card_scope, "['src/asker/']", 'the card as parsed is not changed')


class Words(unittest.TestCase):
    def test_the_page_lines_of_a_widened_scope(self):
        import test_queue_page as page
        if not page.NODE:
            self.skipTest('node is not installed')
        line = next(l for l in page.page_script().splitlines() if l.startswith('function qWidened('))
        code = line + "\nconsole.log(JSON.stringify([qWidened({allowed_write: [{by: 'coordinator', paths: ['a.py', 'src/x/'], reason: 'pins <b>'}]}), qWidened({})]));"
        done = subprocess.run([page.NODE, '-e', code], capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        found = json.loads(done.stdout)
        print('WIDENED PAGE:', found)
        self.assertEqual(found, [['write scope widened by coordinator: a.py, src/x/ (pins <b>)'], []])


class Control(unittest.TestCase):
    """The negative control, and a second ruling on a task already resumed once."""

    @classmethod
    def setUpClass(cls):
        support.quiet_resource_warnings()
        s = cls.s = QScene(ts.Hold(cls.addClassCleanup), 'read = false\nmax_running = 2\nask_wait_hours = 0.0006\n')
        for name in ('ctl', 'twice'):
            s.preseal(plain_task(name), {'test_hidden.py': plain_hidden(f'src/{name}/')})
        outside = {'write': {'src/ctl/work.txt': 'made by the stand-in\n', 'tests/ids.py': 'ids = [1, 2]\n'}}
        s.script({'task-ctl-r1:work': [{'say': 'NEEDS COORDINATOR: tests/ids.py pins the list; may I change it?'}, outside],
                  'task-twice-r1:work': [{'say': 'NEEDS COORDINATOR: tests/ids.py pins the list'}, {'say': 'NEEDS COORDINATOR: docs/ids.md lists them too'},
                                         {'write': {'src/twice/work.txt': 'x\n', 'tests/ids.py': 'ids = [1]\n', 'docs/ids.md': 'ids\n'}}]})
        s.ok('submit', s.write_task('ctl.md', plain_task('ctl')))
        s.ok('submit', s.write_task('twice.md', plain_task('twice')))
        s.until(lambda t: t['ctl']['state'] == 'waiting' and t['twice']['state'] == 'waiting', 'both waiting')

    def request_of(self, run):
        ask = next(a for a in self.s.asks() if a['kind'] == 'request' and a['id'].startswith(run + ':'))
        return ask['id']

    def test_without_the_ruling_the_engine_names_the_file_outside_the_scope(self):
        s = self.s
        answer = s.q('answer', self.request_of('task-ctl-r1'), '--text', 'go on, change what you need')
        self.assertEqual(answer.returncode, 0, answer.stdout + answer.stderr)
        s.until(lambda t: t['ctl']['state'] in ('failed', 'verified'), 'ctl ended')
        result = s.result('task-ctl-r1')
        outside = [path for check in result.get('scope_checks') or [] for path in list(check.get('files_outside') or []) + list(check.get('still_outside') or [])]
        failed = next((e['why'] for e in reversed(s.events('ctl')) if e['state'] == 'failed'), '')
        print('NEGATIVE CONTROL: scope check outside =', outside, '| task:', s.tasks()['ctl']['state'], '|', failed[:300])
        self.assertIn('tests/ids.py', outside)
        self.assertEqual(s.tasks()['ctl']['state'], 'failed')

    def test_a_second_ruling_on_a_task_resumed_once_extends_the_plan_line_without_a_duplicate(self):
        s = self.s
        first = s.q('rule', 'twice', '--allow-write', 'tests/ids.py', '--reason', 'first')
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        s.until(lambda t: t['twice']['state'] == 'waiting' and any(a['kind'] == 'request' and a['id'].startswith('task-twice-r1:') for a in s.asks()), 'twice waits again')
        again = s.q('rule', 'twice', '--allow-write', 'docs/ids.md', '--allow-write', 'tests/ids.py', '--reason', 'second')
        print('SECOND RULING WITH A PATH IN THE SCOPE:', (again.stdout + again.stderr).strip().replace('\n', ' | ')[:300])
        self.assertNotEqual(again.returncode, 0)
        self.assertIn('tests/ids.py is in the write scope of twice already', again.stdout + again.stderr)
        second = s.q('rule', 'twice', '--allow-write', 'docs/ids.md', '--reason', 'second')
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        lines = [line for line in open(os.path.join(s.run_folder('task-twice-r1'), 'plan.md')).read().splitlines() if line.startswith('- write_scope: src/twice/')]
        print('TWICE PLAN LINES:', lines)
        self.assertTrue(any(line.endswith('src/twice/, tests/ids.py, docs/ids.md') for line in lines), lines)
        self.assertTrue(all(line.count('tests/ids.py') <= 1 and line.count('docs/ids.md') <= 1 for line in lines), 'no duplicate')
        s.until(lambda t: t['twice']['state'] == 'verified', 'twice verified')
        entries = s.tasks()['twice']['allowed_write']
        self.assertEqual([e['paths'] for e in entries], [['tests/ids.py'], ['docs/ids.md']])
