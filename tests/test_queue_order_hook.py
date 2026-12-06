"""The dispatcher of the queue, in one process with no model: the order of a dependant, the check of a sealed set on a tip that is not its seal
base, `queue cancel` of a returned card, reasons that hold no output, and the hook on queue events (`[hooks] on_event`).

The project is a folder with a `pangoloop.toml` and cards written by the test; events are appended by `append_event`; the check of a set is
replaced by a function of the test (the real one runs the project's commands on a copy of a commit)."""
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from pangoloop import config, queue as q, taskstages  # noqa: E402
from test_queue import plain_task  # noqa: E402

BASE, TIP, TIP2 = 'a' * 40, 'b' * 40, 'c' * 40


class Project(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.mkdtemp(prefix='pangoloop-order-')
        self.addCleanup(shutil.rmtree, self.folder, True)
        self.addCleanup(setattr, q, 'EVENT_SINK', None)
        with open(os.path.join(self.folder, 'pangoloop.toml'), 'w') as handle:
            handle.write('[queue]\nread = false\nmerge = "off"\n')
        patch = mock.patch.dict(os.environ, {'PANGOLOOP_PROJECT': self.folder, 'PANGOLOOP_CONFIG': ''})
        patch.start()
        self.addCleanup(patch.stop)
        os.environ.pop('PANGOLOOP_CONFIG', None)
        self.tip = TIP

    def card(self, name, state, depends='[]', scope=None, facts=None):
        time.sleep(0.01)   # the order of tasks is the time of their first event
        os.makedirs(q.task_folder(name), exist_ok=True)
        with open(q.task_file(name, 1), 'w') as handle:
            handle.write(plain_task(name, depends=depends, scope=scope))
        q.append_event(name, 1, state, 'test', f'made {state}', dict({'type': 'code', 'title': name, 'depends_on': [], 'write_scope': scope or [f'src/{name}/']}, **(facts or {})))

    def move(self, name, state, facts=None):
        q.append_event(name, 1, state, 'test', f'now {state}', facts)

    def queue(self):
        queue = q.Queue(self.folder)
        queue.tip = lambda: self.tip
        return queue


class Dependant(Project):
    def test_a_dependant_waits_for_a_predecessor_that_ended_without_a_result(self):
        self.card('first', 'returned')
        self.card('second', 'blocked', depends='[first]')
        for state in ('returned', 'failed', 'cancelled', 'running', 'sealing', 'ready'):
            self.move('first', state)
            queue = self.queue()
            reasons = queue.gate_reasons(queue.views['second'])
            self.assertEqual(len(reasons), 1, state)
            self.assertIn('first', reasons[0])
            self.assertIn(f'which is {state}', reasons[0])
            self.assertIn('new revision', reasons[0])
            queue.work_gate()
            self.assertEqual(queue.views['second'].state, 'blocked', state)

    def test_it_goes_on_when_the_predecessor_is_done(self):
        self.card('first', 'returned')
        self.card('second', 'blocked', depends='[first]')
        self.move('first', 'done')
        queue = self.queue()
        self.assertEqual(queue.seal_edges(queue.views['second']), [])
        queue.work_gate()
        self.assertEqual(queue.views['second'].state, 'sealing')

    def test_a_ready_dependant_does_not_start_while_the_predecessor_is_returned(self):
        self.card('first', 'returned')
        self.card('second', 'ready', depends='[first]')
        queue = self.queue()
        edges = queue.ready_edges(queue.views['second'])
        self.assertEqual([name for name, _ in edges], ['first'])
        self.assertIn('the wait ends when first is', edges[0][1])

    def test_the_overlap_order_is_unchanged(self):
        self.card('older', 'returned', scope=['src/shared/'])
        self.card('newer', 'blocked', scope=['src/shared/'])
        queue = self.queue()
        self.assertEqual(queue.seal_edges(queue.views['newer']), [])   # an earlier task that ended without a result no longer orders it
        self.move('older', 'running')
        queue = self.queue()
        self.assertEqual([name for name, _ in queue.seal_edges(queue.views['newer'])], ['older'])


class SealBase(Project):
    def test_other_classes_of_failure(self):
        self.assertEqual(q.set_failure_class(['the hidden tests pass on the base: `x` exited 0 on a copy']), 'the hidden command passes')
        self.assertEqual(q.set_failure_class(['the sealed set k does not exist']), 'other')

    def test_status_shows_the_seal_base(self):
        self.card('sealed', 'ready', facts={'seal_base': BASE})
        queue = self.queue()
        data = q.status_data(queue)
        self.assertEqual(data['tasks'][0]['seal_base'], BASE)
        self.assertIn(f'sealed on {BASE[:10]}', '\n'.join(q.show_status(data)))


class Cancel(Project):
    def test_a_returned_card_can_be_cancelled(self):
        self.card('card', 'returned')
        queue = self.queue()
        lines = q.end_task(queue, 'card', 'cancelled', 'cancelled', 'person')
        self.assertIn('returned -> cancelled', lines[0])
        self.assertEqual(q.load_view('card').state, 'cancelled')
        with self.assertRaises(q.QueueError):
            q.end_task(self.queue(), 'card', 'cancelled', 'cancelled', 'person')   # a cancelled one is over

    def test_a_failed_card_can_be_cancelled_and_a_returned_one_is_not_returned_twice(self):
        self.card('one', 'failed')
        q.end_task(self.queue(), 'one', 'cancelled', 'cancelled', 'person')
        self.assertEqual(q.load_view('one').state, 'cancelled')
        self.card('two', 'returned')
        with self.assertRaises(q.QueueError):
            q.end_task(self.queue(), 'two', 'returned', 'returned: again', 'person')


PLAN = '''# Plan

## Nodes

### write-tests
- label: Write
- kind: build
- role: coder

### read-tests
- label: Review
- kind: review
- role: reviewer

## Task statement
x
'''


class Reasons(unittest.TestCase):
    def folder(self, result):
        folder = tempfile.mkdtemp(prefix='pangoloop-reasons-')
        self.addCleanup(shutil.rmtree, folder, True)
        with open(os.path.join(folder, 'result.json'), 'w') as handle:
            json.dump(result, handle)
        with open(os.path.join(folder, 'plan.md'), 'w') as handle:
            handle.write(PLAN)
        return folder

    def test_a_reviewer_node_after_a_tolerated_compile_failure_names_the_node_and_no_output(self):
        folder = self.folder({'verdict': 'not_verified', 'nodes': {'write-tests': 'accepted', 'read-tests': 'failed'},
                              'acceptance': [{'node': 'write-tests', 'commands': [
                                  {'command': 'python3 -m compileall tests', 'exit': 1, 'tolerated': True, 'tail': 'SECRET compiler text', 'last_lines': ['SECRET']}]}]})
        lines = taskstages.quiet_reasons(folder)
        text = '\n'.join(lines)
        self.assertIn('node read-tests: failed (review verdict)', text)
        self.assertNotIn('write-tests', text)
        self.assertNotIn('compileall', text)
        self.assertNotIn('SECRET', text)
        said = ' | '.join(q.reason_lines(['nothing was sealed:'] + ['  ' + line for line in lines] + ['the run folder x was deleted'], 'seal-x'))
        self.assertIn('read-tests', said)
        self.assertNotIn('compile', said)
        self.assertIn('run folder seal-x', said)
        sentence, facts = q.failure_facts(folder)
        self.assertIn('read-tests', sentence)
        self.assertNotIn('compileall', sentence)
        self.assertNotIn('SECRET', json.dumps(facts))
        self.assertEqual(facts['failing_commands'], [])

    def test_a_failing_acceptance_command_gives_a_class_word_only(self):
        folder = self.folder({'verdict': 'not_verified', 'nodes': {'write-tests': 'failed', 'read-tests': 'waiting'},
                              'acceptance': [{'node': 'write-tests', 'commands': [{'command': 'python3 -m unittest', 'exit': 1, 'tail': 'FAIL: test_x'}]}]})
        text = '\n'.join(taskstages.quiet_reasons(folder))
        self.assertIn('node write-tests: failed (tests failed)', text)
        self.assertNotIn('FAIL', text)
        self.assertNotIn('unittest', text)
        self.assertNotIn('read-tests', text)

    def test_classes_for_a_timeout_and_a_stopped_run(self):
        timed = self.folder({'verdict': 'not_verified', 'nodes': {'write-tests': 'failed'}, 'node_reasons': {'write-tests': 'node time limit: ran 5 s'}})
        self.assertIn('(timeout)', '\n'.join(taskstages.quiet_reasons(timed)))
        stopped = self.folder({'verdict': 'stopped', 'nodes': {'write-tests': 'failed'}})
        self.assertIn('(stopped)', '\n'.join(taskstages.quiet_reasons(stopped)))
        worker = self.folder({'verdict': 'not_verified', 'nodes': {'write-tests': 'failed'}})
        self.assertIn('(worker error)', '\n'.join(taskstages.quiet_reasons(worker)))


TOML_SEAL = """[queue]
read = false
merge = "off"

[tasks]
checks = ["true"]
hidden_tests = "tests/hidden"
hidden_command = "true"
{extra}
"""


class SealOff(Project):
    def project(self, default=None):
        extra = f'seal = "{default}"' if default else ''
        with open(os.path.join(self.folder, 'pangoloop.toml'), 'w') as handle:
            handle.write(TOML_SEAL.format(extra=extra))

    def header_card(self, name, seal=None):
        text = plain_task(name, header=f'seal: {seal}\n' if seal else '')
        os.makedirs(q.task_folder(name), exist_ok=True)
        with open(q.task_file(name, 1), 'w') as handle:
            handle.write(text)
        return q.task_file(name, 1)

    def read_card(self, name, seal=None):
        self.header_card(name, seal)
        time.sleep(0.01)
        q.append_event(name, 1, 'reading', 'test', 'read', {'type': 'code', 'title': name, 'depends_on': [], 'write_scope': [f'src/{name}/'],
                                                            'read_done': True})

    def test_the_card_field_is_validated(self):
        self.project()
        self.assertEqual(taskstages.load_task(self.header_card('a', 'off')).seal, 'off')
        self.assertEqual(taskstages.load_task(self.header_card('b', 'full')).seal, 'full')
        self.assertIsNone(taskstages.load_task(self.header_card('c')).seal)
        with self.assertRaises(q.tasks.TaskError) as caught:
            taskstages.load_task(self.header_card('d', 'maybe'))
        self.assertIn('seal', str(caught.exception.faults))

    def test_the_project_default_is_validated_and_the_card_wins(self):
        with self.assertRaises(SystemExit):
            config.parse_tasks({'seal': 'half'}, 'pangoloop.toml')
        self.project('off')
        for name, seal, wanted in (('x', None, 'off'), ('y', 'full', 'full'), ('z', 'off', 'off')):
            self.read_card(name, seal)
            self.assertEqual(self.queue().seal_of(q.load_view(name)), wanted, name)
        self.project()
        self.assertEqual(self.queue().seal_of(q.load_view('x')), 'full')
        self.assertEqual(self.queue().seal_of(q.load_view('z')), 'off')

    def test_an_off_card_goes_from_reading_to_ready_with_no_sealing(self):
        self.project()
        self.read_card('off1', 'off')
        self.read_card('full1')
        queue = self.queue()
        self.assertFalse(queue.has_sealed_tests(queue.views['off1']))
        queue.work_gate()
        self.assertEqual(queue.views['off1'].state, 'ready')
        self.assertNotIn('sealing', [e['state'] for e in q.read_events('off1')])
        self.assertEqual(queue.views['full1'].state, 'sealing')   # a card with no `seal:` in a project with the default still seals
        data = q.status_data(queue)
        self.assertEqual({item['id']: item['seal'] for item in data['tasks']}, {'off1': 'off', 'full1': 'full'})

    def test_the_project_default_off_with_a_full_card_still_seals(self):
        self.project('off')
        self.read_card('keep', 'full')
        queue = self.queue()
        queue.work_gate()
        self.assertEqual(queue.views['keep'].state, 'sealing')

    def make_ctx(self, seal):
        self.project()
        path = self.header_card('t', seal)
        from pangoloop import example_templates, project
        folder = project.folder(self.folder, 'templates')
        os.makedirs(folder, exist_ok=True)
        for name, text in example_templates.TEMPLATES.items():
            with open(os.path.join(folder, name), 'w') as handle:
                handle.write(text)
        from pangoloop import example_roles
        roles = project.folder(self.folder, 'roles')
        os.makedirs(roles, exist_ok=True)
        for name, text in example_roles.ROLES.items():
            with open(os.path.join(roles, name if name.endswith('.md') else name + '.md'), 'w') as handle:
                handle.write(text)
        os.environ['PANGOLOOP_ROLES'] = roles
        self.addCleanup(os.environ.pop, 'PANGOLOOP_ROLES', None)
        task = taskstages.load_task(path)
        return taskstages.Context(self.folder, task, config.load(), 't-r1'), path

    def test_the_plan_of_an_off_task_has_no_hidden_node(self):
        from pangoloop import plan
        ctx, _ = self.make_ctx('off')
        text = taskstages.make_plan(ctx, 'code.md')
        nodes = {node['id']: node for node in plan.parse_nodes(text)}
        self.assertNotIn('hidden', nodes)
        self.assertNotIn('sealed run', text)
        self.assertEqual(nodes['review']['deps'], ['checks'])
        ctx, _ = self.make_ctx('full')
        nodes = {node['id']: node for node in plan.parse_nodes(taskstages.make_plan(ctx, 'code.md'))}
        self.assertEqual(nodes['review']['deps'], ['hidden'])

    def test_the_plan_of_an_off_task_needs_no_hidden_settings(self):
        ctx, _ = self.make_ctx('off')
        with open(os.path.join(self.folder, 'pangoloop.toml'), 'w') as handle:
            handle.write('[tasks]\nchecks = ["true"]\n')
        ctx.cfg = config.load()
        self.assertNotIn('### hidden\n', taskstages.make_plan(ctx, 'code.md'))
        ctx.task.seal = 'full'
        with self.assertRaises(q.tasks.TaskError):
            taskstages.make_plan(ctx, 'code.md')

    def test_the_merge_checks_of_an_off_task_have_no_hidden_command(self):
        from pangoloop import taskmerge
        for seal, expect in (('off', False), ('full', True)):
            ctx, path = self.make_ctx(seal)
            job = taskmerge.Job(ctx, path, 1, 'main', False, lambda line: None, {})
            text = taskmerge.merge_plan(job, 'merge-clean.md', 'f' * 40)
            self.assertEqual('sealed run' in text, expect, seal)
            self.assertIn('`true`', text)

    def test_a_dependant_is_not_read_before_its_predecessor_is_done(self):
        self.project()
        self.card('first', 'running')
        self.card('second', 'submitted', depends='[first]')
        started = []
        queue = self.queue()
        queue.reading_on = lambda: True
        queue.start_read = lambda view, first=False: started.append(view.id)
        queue.work_submitted()
        self.assertEqual(started, [])
        self.assertIn('is running', ' '.join(q.waits_for(queue, queue.views['second'])))
        self.move('first', 'done')
        queue = self.queue()
        queue.reading_on = lambda: True
        queue.start_read = lambda view, first=False: started.append(view.id)
        queue.work_submitted()
        self.assertEqual(started, ['second'])


class Hooks(Project):
    def start(self, command, timeout=10):
        cfg = config.load()
        cfg.hooks = {'on_event': command, 'timeout_seconds': timeout}
        return q.start_hook(self.folder, cfg)

    def script(self, body):
        path = os.path.join(self.folder, 'hook.sh')
        with open(path, 'w') as handle:
            handle.write(body)
        return f'sh {path}'

    def test_the_hook_gets_each_event_in_order_on_stdin(self):
        out = os.path.join(self.folder, 'got.jsonl')
        hook = self.start(self.script(f'cat >> {out}; echo >> {out}\n'))
        self.card('t1', 'submitted')
        q.append_event('t1', 1, 'failed', 'dispatcher', 'it failed')
        q.append_event('t1', 1, None, 'dispatcher', 'a note')
        q.stop_hook(hook)
        got = [json.loads(line) for line in open(out).read().splitlines() if line.strip()]
        self.assertEqual([item['why'] for item in got], ['made submitted', 'it failed', 'a note'])
        self.assertEqual([item['state'] for item in got], ['submitted', 'failed', None])
        self.assertEqual([item['previous'] for item in got], [None, 'submitted', 'failed'])
        self.assertEqual(got[1]['task'], 't1')
        self.assertEqual(got[1]['revision'], 1)
        self.assertEqual(got[1]['who'], 'dispatcher')
        self.assertEqual(got[1]['asks'], ['t1:failed'])
        self.assertEqual(got[0]['asks'], [])
        self.assertTrue(got[0]['at'])

    def test_the_hook_runs_in_the_project_root(self):
        out = os.path.join(self.folder, 'cwd.txt')
        hook = self.start(self.script(f'pwd > {out}; cat > /dev/null\n'))
        self.card('t1', 'submitted')
        q.stop_hook(hook)
        self.assertEqual(os.path.realpath(open(out).read().strip()), os.path.realpath(self.folder))

    def test_a_failing_hook_is_logged_and_the_queue_goes_on(self):
        hook = self.start(self.script('cat > /dev/null; exit 3\n'))
        self.card('t1', 'submitted')
        self.assertEqual(q.append_event('t1', 1, 'ready', 'x', 'next')['state'], 'ready')
        q.stop_hook(hook)
        log = open(os.path.join(q.queue_folder(), 'hooks.log')).read()
        self.assertEqual(log.count('exited 3'), 2)

    def test_a_hanging_hook_is_ended_logged_and_the_next_event_is_given(self):
        marker = os.path.join(self.folder, 'second')
        hook = self.start(self.script(f'cat > /dev/null\nif [ -f {marker} ]; then exit 0; fi\ntouch {marker}\nsleep 30\n'), timeout=1)
        self.card('t1', 'submitted')
        began = time.time()
        q.append_event('t1', 1, 'ready', 'x', 'next')   # the dispatcher is not delayed by the hook
        self.assertLess(time.time() - began, 1.0)
        q.stop_hook(hook)
        log = open(os.path.join(q.queue_folder(), 'hooks.log')).read()
        self.assertIn('did not end in 1 seconds', log)
        self.assertEqual(log.count('did not end'), 1)   # the second event was given to a hook that ended at once
        self.assertTrue(os.path.exists(marker))

    def test_no_table_no_calls(self):
        self.assertIsNone(q.start_hook(self.folder, config.load()))
        self.assertIsNone(q.EVENT_SINK)
        self.card('t1', 'submitted')
        self.assertFalse(os.path.exists(os.path.join(q.queue_folder(), 'hooks.log')))

    def test_the_table_is_validated(self):
        for table, word in (('on_event = 3', 'on_event'), ('on_event = ""', 'on_event'), ('timeout_seconds = 0', 'timeout_seconds'),
                            ('timeout_seconds = 601', 'timeout_seconds'), ('timeout_seconds = 1.5', 'timeout_seconds'), ('other = 1', 'hooks')):
            with self.assertRaises(SystemExit) as caught:
                config.parse_hooks(__import__('tomllib').loads('[hooks]\n' + table)['hooks'], 'pangoloop.toml')
            self.assertIn(word, str(caught.exception))
        self.assertEqual(config.parse_hooks(None, None), {'on_event': None, 'timeout_seconds': 60})
        self.assertEqual(config.parse_hooks({'on_event': 'true', 'timeout_seconds': 600}, None), {'on_event': 'true', 'timeout_seconds': 600})
        with open(os.path.join(self.folder, 'pangoloop.toml'), 'a') as handle:
            handle.write('[hooks]\non_event = "true"\n')
        self.assertEqual(config.load().hooks['on_event'], 'true')


if __name__ == '__main__':
    unittest.main()
