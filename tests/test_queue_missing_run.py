"""A task that is `running` or `waiting` and names a run whose folder is not on disk (a start that has not made it yet, or a folder removed by hand)
used to break `queue status`, `status --json` and the page's data with FileNotFoundError (December 5, 2026). `status.run_state` now answers for a
missing folder (`stopped`, no verdict, nothing saved, no open requests, `missing: True`), and the task's line says the run's folder is not found."""
import json
import os
import unittest

import support
import test_task_stages as ts
from pangoloop import status
from test_queue import QScene, plain_task


class MissingFolder(unittest.TestCase):
    def test_run_state_of_a_folder_that_is_not_there_does_not_raise(self):
        folder = os.path.join(support.temp_dir(self), 'no-such-run')
        facts = status.run_state(folder)
        print('\nRUN_STATE:', facts)
        self.assertEqual((facts['state'], facts['verdict'], facts['saved'], facts['open'], facts['result'], facts['waiting_for']),
                         ('stopped', None, None, [], None, None))
        self.assertTrue(facts['missing'])
        here = status.run_state(support.temp_dir(self))
        self.assertNotIn('missing', here, 'an existing folder does not carry the key')


class QueueWithAMissingRun(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        support.quiet_resource_warnings()
        cls.s = QScene(ts.Hold(cls.addClassCleanup), 'read = false\ntick_seconds = 1\n')
        for name, state in (('gone-run', 'running'), ('gone-wait', 'waiting')):
            folder = os.path.join(cls.s.queue_dir, 'tasks', name)
            os.makedirs(folder, exist_ok=True)
            with open(os.path.join(folder, 'r1.md'), 'w') as handle:
                handle.write(plain_task(name))
            with open(os.path.join(folder, 'events.jsonl'), 'a') as handle:
                handle.write(json.dumps({'seq': 1, 'at': '2026-12-01T00:00:00Z', 't': 1.0, 'id': name, 'revision': 1, 'state': state,
                                         'who': 'test', 'why': 'test', 'facts': {'run': f'task-{name}-r1'}}) + '\n')

    def test_status_text_status_json_and_the_pages_data_answer_and_say_the_folder_is_not_found(self):
        s = self.s
        line = next(line for line in s.ok('status').stdout.splitlines() if 'gone-run' in line)
        print('\nSTATUS LINE:', line.strip())
        self.assertIn("the run's folder is not found: task-gone-run-r1", s.ok('status').stdout)
        tasks = s.tasks()
        for name in ('gone-run', 'gone-wait'):
            self.assertEqual(tasks[name]['waits_for'], [f"the run's folder is not found: task-{name}-r1"])
            self.assertIsNone(tasks[name]['slot'])
        full = s.full()
        found = {item['id']: item for item in full['tasks']}
        self.assertEqual(found['gone-run']['waits_for'], [f"the run's folder is not found: task-gone-run-r1"])
        code, body = s.api_queue()
        self.assertEqual(code, 200)
        self.assertIn('gone-wait', [item['id'] for item in body['tasks']])
        print('PAGE DATA waits_for:', {item['id']: item['waits_for'] for item in body['tasks']})

    def test_zz_a_dispatcher_tick_does_not_break_on_it_and_a_running_task_goes_back_to_ready_as_before(self):
        """(Named to run after the status test: the tick moves the task on.)"""
        done = self.s.q('serve', '--once')
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(self.s.tasks()['gone-run']['state'], 'ready')


if __name__ == '__main__':
    unittest.main()
