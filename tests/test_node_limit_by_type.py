"""A node time limit for each task type (December 5, 2026): `[limits.by_type]` in pangoloop.toml, task type = whole seconds. A task of the type gets that
limit for every run made for it (read excepted: a reader's session has no node limit), a type without a key keeps `[limits] node_limit_seconds`.
The stop sentence and the result's reason name where the number came from; `pangoloop config` lists the table; `queue status --json` gives each task
its limit. A run started by `pangoloop run` on a plain plan is unchanged."""
import json
import os
import subprocess
import sys
import unittest

import support
import test_task_stages as ts
from pangoloop import config
from test_queue import QScene, plain_hidden, plain_task

LAUNCH = r'''
import json, subprocess, sys
from pangoloop import config, taskstages
seen = []
class Popen:
    def __init__(self, command, cwd=None, env=None, **kw): seen.append(env); self.returncode = 0
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def wait(self, *a, **k): return 0
    def kill(self): pass
def run(command, cwd=None, env=None, **kw):
    seen.append(env)
    return subprocess.CompletedProcess(command, 0, '', '')
subprocess.Popen, subprocess.run = Popen, run
taskstages.stage_gate = lambda *a, **k: None
out = {}
for path in sys.argv[1:]:
    ctx = taskstages.prepare(path)
    taskstages.launch(ctx, 'plan', 'n-' + ctx.task.type, 'b', 'abc', {}, [], True, {'SG_HUMAN_WAIT_SECONDS': '5'}, [])
    out[ctx.task.type] = {k: v for k, v in seen[-1].items() if k in ('SG_NODE_LIMIT_SECONDS', 'PANGOLOOP_NODE_LIMIT_SOURCE', 'SG_HUMAN_WAIT_SECONDS')}
print(json.dumps(out))
'''


class Table(unittest.TestCase):
    def setUp(self):
        self.home = support.temp_dir(self)

    def load(self, text, environ=None):
        with open(os.path.join(self.home, 'pangoloop.toml'), 'w') as handle:
            handle.write(text)
        return config.load(dict(environ or {}), self.home)

    def refused(self, text):
        with self.assertRaises(SystemExit) as caught:
            self.load(text)
        print('REFUSED:', caught.exception)
        return str(caught.exception)

    def test_the_table_is_read_with_its_source_and_listed_by_config(self):
        cfg = self.load('[limits]\nnode_limit_seconds = 900\n[limits.by_type]\nexperiment = 10800\ncode = 3600\n')
        self.assertEqual(cfg.limits_by_type, {'experiment': 10800, 'code': 3600})
        self.assertEqual(cfg.limits['node_limit_seconds'], 900, 'the table is not a key of [limits]')
        self.assertEqual(cfg.sources['limits.by_type.experiment'], f'file {cfg.path}')
        text = cfg.describe()
        print('CONFIG:', [line for line in text.splitlines() if 'by_type' in line])
        self.assertIn(f'limits.by_type.experiment = 10800', text)
        self.assertIn(f'[file {cfg.path}]', [line for line in text.splitlines() if 'by_type.code' in line][0])

    def test_no_table_means_no_rows_and_the_old_behaviour(self):
        cfg = self.load('[limits]\nmax_turns = 50\n')
        self.assertEqual(cfg.limits_by_type, {})
        self.assertNotIn('by_type', cfg.describe())

    def test_a_key_that_is_not_a_task_type_names_the_known_types(self):
        text = self.refused('[limits.by_type]\nexperimen = 100\n')
        self.assertIn("[limits.by_type] 'experimen' is not a task type; the known types are code, experiment", text)

    def test_a_value_that_is_not_a_positive_whole_number_is_refused(self):
        for value in ('0', '-5', '"3600"', '3600.5', 'true'):
            text = self.refused(f'[limits.by_type]\ncode = {value}\n')
            self.assertIn('is not a positive whole number of seconds', text, value)

    def test_the_environment_variable_for_the_whole_run_is_still_read_for_the_fallback(self):
        cfg = self.load('[limits.by_type]\ncode = 100\n', {'SG_NODE_LIMIT_SECONDS': '42'})
        self.assertEqual((cfg.limits['node_limit_seconds'], cfg.limits_by_type), (42, {'code': 100}))
        self.assertEqual(config.node_limit_env({'code': 100}, 'experiment'), {})
        self.assertEqual(config.node_limit_env({'code': 100}, 'code'),
                         {'SG_NODE_LIMIT_SECONDS': '100', 'PANGOLOOP_NODE_LIMIT_SOURCE': '[limits.by_type] code'})


class Runs(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        support.quiet_resource_warnings()
        toml = ts.TOML + '\n[limits.by_type]\nexperiment = 10800\n[queue]\nread = false\ntick_seconds = 1\n'
        cls.s = QScene(ts.Hold(cls.addClassCleanup), toml=toml)

    def test_the_run_of_a_task_is_started_with_the_limit_of_its_type_and_a_type_without_a_key_keeps_the_general_limit(self):
        s = self.s
        code_card = s.write_task('code.md', plain_task('lim-code'))
        experiment_card = s.write_task('exp.md', ts.EXPERIMENT)
        done = subprocess.run([sys.executable, '-c', LAUNCH, code_card, experiment_card], cwd=s.folder, env=s.env, capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        found = json.loads(done.stdout.strip().splitlines()[-1])
        print('\nSTARTED WITH:', found)
        self.assertEqual(found['experiment'], {'SG_NODE_LIMIT_SECONDS': '10800', 'PANGOLOOP_NODE_LIMIT_SOURCE': '[limits.by_type] experiment',
                                               'SG_HUMAN_WAIT_SECONDS': '5'})
        self.assertEqual(found['code'], {'SG_HUMAN_WAIT_SECONDS': '5'}, 'no key: nothing is set, the run reads [limits] node_limit_seconds itself')

    def test_the_status_gives_each_task_its_limit_and_where_it_comes_from(self):
        s = self.s
        for name, kind in (('st-code', 'code'), ('st-exp', 'experiment')):
            folder = os.path.join(s.queue_dir, 'tasks', name)
            os.makedirs(folder, exist_ok=True)
            with open(os.path.join(folder, 'r1.md'), 'w') as handle:
                handle.write(plain_task(name))
            with open(os.path.join(folder, 'events.jsonl'), 'a') as handle:
                handle.write(json.dumps({'seq': 1, 'at': '2026-12-01T00:00:00Z', 't': 1.0, 'id': name, 'revision': 1, 'state': 'held', 'who': 'test',
                                         'why': 'test', 'facts': {'type': kind, 'was': 'ready'}}) + '\n')
        tasks = s.tasks()
        print('STATUS:', {name: (tasks[name]['node_limit_seconds'], tasks[name]['node_limit_from']) for name in ('st-code', 'st-exp')})
        self.assertEqual((tasks['st-exp']['node_limit_seconds'], tasks['st-exp']['node_limit_from']), (10800, '[limits.by_type] experiment'))
        self.assertEqual(tasks['st-code']['node_limit_seconds'], 3600, 'the project file `pangoloop init` made says 3600')
        self.assertTrue(tasks['st-code']['node_limit_from'].startswith('file '), tasks['st-code']['node_limit_from'])
        shown = subprocess.run([sys.executable, '-m', 'pangoloop', 'config'], cwd=s.folder, env=s.env, capture_output=True, text=True).stdout
        self.assertIn('limits.by_type.experiment = 10800', shown)

    def test_a_resumed_run_keeps_the_limit_of_its_type(self):
        code = ('import json, subprocess, sys\nfrom pangoloop import queue as q\nseen = []\n'
                'class P:\n    def __init__(self, c, **k): seen.append(k["env"])\n    def poll(self): return 0\n'
                'subprocess.Popen = P\nq.status.engine_alive = lambda folder: True\n'
                'import os\nqueue = q.Queue(sys.argv[1])\nos.makedirs(os.path.join(queue.runs, "r1"), exist_ok=True)\n'
                'out = {}\nfor kind in ("experiment", "code", None):\n    queue.resume_detached("r1", task_type=kind)\n'
                '    out[str(kind)] = {k: v for k, v in seen[-1].items() if k in ("SG_NODE_LIMIT_SECONDS", "PANGOLOOP_NODE_LIMIT_SOURCE")}\n'
                'print(json.dumps(out))\n')
        done = subprocess.run([sys.executable, '-c', code, self.s.folder], cwd=self.s.folder, env=dict(self.s.env, PANGOLOOP_PROJECT=self.s.folder),
                              capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        found = json.loads(done.stdout.strip().splitlines()[-1])
        print('RESUMED WITH:', found)
        self.assertEqual(found['experiment'], {'SG_NODE_LIMIT_SECONDS': '10800', 'PANGOLOOP_NODE_LIMIT_SOURCE': '[limits.by_type] experiment'})
        self.assertEqual((found['code'], found['None']), ({}, {}))

    def test_the_stop_sentence_of_the_engine_names_the_source_it_was_given(self):
        for source, said in (('[limits.by_type] experiment', 'the session was stopped at the node time limit of 5 s ([limits.by_type] experiment)'),
                             (None, 'the session was stopped at the node time limit of 5 s ([limits] node_limit_seconds)')):
            env = dict(self.s.env, SG_NODE_LIMIT_SECONDS='5', PANGOLOOP_RUNS=os.path.join(self.s.home, 'runs'))
            env.pop('PANGOLOOP_NODE_LIMIT_SOURCE', None)
            if source:
                env['PANGOLOOP_NODE_LIMIT_SOURCE'] = source
            done = subprocess.run([sys.executable, '-c', 'from pangoloop import graph; print(graph.node_limit_sentence("n"))'], cwd=self.s.folder, env=env,
                                  capture_output=True, text=True)
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
            print('SENTENCE:', done.stdout.strip())
            self.assertEqual(done.stdout.strip(), said)


class RealRun(unittest.TestCase):
    def test_a_task_cut_at_its_types_limit_says_so_in_the_result_the_event_and_the_ask(self):
        support.quiet_resource_warnings()
        toml = ts.TOML + '\n[limits.by_type]\ncode = 1\n[queue]\nread = false\ntick_seconds = 1\n'
        s = QScene(self, toml=toml)
        s.preseal(plain_task('slow'), {'test_hidden.py': plain_hidden('src/slow/')})
        s.script({'task-slow-r1:work': [{'sleep': 60}]})
        s.submit(plain_task('slow'))
        s.until(lambda t: t['slow']['state'] == 'failed', 'slow failed')
        event = [e for e in s.events('slow') if e['state'] == 'failed'][-1]
        reason = "node time limit: work ran 1 s ([limits.by_type] code); raise the limit or split the node's work"
        print('\nFAILED EVENT:', event['why'])
        self.assertEqual(event['facts']['reason'], reason)
        with open(os.path.join(s.runs, 'task-slow-r1', 'result.json')) as handle:
            result = json.load(handle)
        self.assertEqual(result['node_limit_seconds'], 1)
        self.assertEqual(s.tasks()['slow']['node_limit_seconds'], 1)
        self.assertEqual(s.tasks()['slow']['node_limit_from'], '[limits.by_type] code')
        ask = next(a for a in s.asks() if a['task'] == 'slow' and a['kind'] == 'failed')
        self.assertIn(reason, ask['question'])


if __name__ == '__main__':
    unittest.main()
