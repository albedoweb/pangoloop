"""The environment of the project's own commands (pangoloop/projectenv.py): the commands the engine runs outside a run (the
baseline, the on-base check of `task seal`, `sealed run` by hand) get what a run's commands get: `[env]` with its places,
PANGOLOOP_BASE, PANGOLOOP_SLOT, PANGOLOOP_REPO, never PANGOLOOP_WORKER; the commands of a task's runs also have the four task
variables, the baseline has none. The commands here print their own environment into a log file."""
import json
import os
import unittest

import support
from pangoloop import projectenv, tasks
from test_task_stages import HIDDEN_TESTS, Scene

DUMP = '''import json, os
keep = ('PANGOLOOP_', 'BUILD')
data = {k: v for k, v in os.environ.items() if k.startswith(keep)}
data['cwd'] = os.path.realpath(os.getcwd())
with open(os.environ['ENVLOG'], 'a') as handle:
    handle.write(json.dumps(data) + '\\n')
'''

HIDDEN = DUMP + '''import subprocess, sys
sys.exit(subprocess.call([sys.executable, '-m', 'unittest', 'discover', '-s', 'tests/hidden']))
'''

TOML = '''
[env]
BUILD = "build-{slot}-{run}"
WHERE = "{workspace}"

[tasks]
checks = ["python3 \\"$DUMP_PY\\"", "test -f docs/RULES.md"]
tests_compile = "python3 \\"$DUMP_PY\\""
hidden_tests = "tests/hidden"
hidden_command = "python3 \\"$HIDDEN_PY\\""
'''


def setUpModule():
    support.quiet_resource_warnings()


class Scene2(Scene):
    def __init__(self, test):
        super().__init__(test, toml=TOML)
        self.log = os.path.join(self.home, 'env.log')
        dump = os.path.join(self.home, 'dump.py')
        with open(dump, 'w') as handle:
            handle.write(DUMP)
        hidden = os.path.join(self.home, 'hidden.py')
        with open(hidden, 'w') as handle:
            handle.write(HIDDEN)
        self.env = dict(self.env, ENVLOG=self.log, DUMP_PY=dump, HIDDEN_PY=hidden)
        self.material = os.path.join(self.home, 'material')
        os.makedirs(self.material)
        with open(os.path.join(self.material, 'test_hidden.py'), 'w') as handle:
            handle.write(HIDDEN_TESTS)

    def entries(self):
        if not os.path.exists(self.log):
            return []
        with open(self.log) as handle:
            return [json.loads(line) for line in handle]


class OutsideARun(unittest.TestCase):
    def setUp(self):
        self.s = Scene2(self)

    def test_the_baseline_gets_env_base_slot_and_repo_and_no_task_and_no_worker(self):
        s = self.s
        done = s.pangoloop('task', 'baseline', env=dict(s.env, PANGOLOOP_TASK='leak', PANGOLOOP_WORKER='leak', PANGOLOOP_TASK_FILE='x'))
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        found = s.entries()
        self.assertEqual(len(found), 2, 'tests_compile and the first check, each once')
        for entry in found:
            self.assertEqual(entry['PANGOLOOP_BASE'], s.base)
            self.assertEqual(entry['PANGOLOOP_RUN'], f'baseline-{s.base[:10]}')
            self.assertEqual(entry['PANGOLOOP_SLOT'], '0')
            self.assertEqual(entry['PANGOLOOP_REPO'], os.path.realpath(s.folder))
            self.assertEqual(entry['BUILD'], f'build-0-baseline-{s.base[:10]}', '[env] with {slot} and {run}')
            self.assertEqual(os.path.realpath(entry['PANGOLOOP_WORKSPACE']), entry['cwd'], '{workspace} is the copy the command runs in')
            for name in ('PANGOLOOP_WORKER', 'PANGOLOOP_TASK', 'PANGOLOOP_TASK_REVISION', 'PANGOLOOP_TASK_TYPE', 'PANGOLOOP_TASK_FILE',
                         'PANGOLOOP_SEALED'):
                self.assertNotIn(name, entry)

    def test_the_slot_is_taken_for_the_duration_and_given_back(self):
        s = self.s
        slots_folder = os.path.join(s.runs, '.slots')
        self.assertEqual(s.pangoloop('task', 'baseline').returncode, 0)
        self.assertEqual(s.pangoloop('task', 'baseline', '--force').returncode, 0)
        self.assertEqual({entry['PANGOLOOP_SLOT'] for entry in s.entries()}, {'0'}, 'the second call finds slot 0 free again')
        from pangoloop import slots
        held = [slots.try_lock(os.path.join(slots_folder, 'slot-0'))]
        self.assertIsNotNone(held[0], 'nothing holds the slot after the command')
        held[0].close()

    def test_a_held_slot_moves_the_baseline_to_the_next_one(self):
        s = self.s
        from pangoloop import slots
        os.makedirs(os.path.join(s.runs, '.slots'), exist_ok=True)
        handle = slots.try_lock(os.path.join(s.runs, '.slots', 'slot-0'))
        try:
            self.assertEqual(s.pangoloop('task', 'baseline').returncode, 0)
        finally:
            handle.close()
        self.assertEqual({entry['PANGOLOOP_SLOT'] for entry in s.entries()}, {'1'})
        self.assertTrue(all(entry['BUILD'].startswith('build-1-') for entry in s.entries()))

    def test_the_on_base_check_of_seal_has_the_same_variables_and_the_task_ones(self):
        s = self.s
        done = s.task('seal', s.task_file, '--from', s.material, '--no-baseline')
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        found = s.entries()
        self.assertEqual(len(found), 2, 'tests_compile and the hidden command')
        for entry in found:
            self.assertEqual(entry['PANGOLOOP_BASE'], s.base)
            self.assertEqual(entry['PANGOLOOP_RUN'], 'seal-check-tokenizer-fix-r1')
            self.assertEqual(entry['BUILD'], 'build-0-seal-check-tokenizer-fix-r1')
            self.assertEqual(entry['PANGOLOOP_TASK'], 'tokenizer-fix')
            self.assertEqual(entry['PANGOLOOP_TASK_REVISION'], '1')
            self.assertEqual(entry['PANGOLOOP_TASK_TYPE'], 'code')
            self.assertEqual(entry['PANGOLOOP_TASK_FILE'], os.path.realpath(s.task_file))
            self.assertNotIn('PANGOLOOP_WORKER', entry)
            self.assertNotIn('PANGOLOOP_SEALED', entry)

    def test_sealed_run_by_hand_gets_the_environment_of_a_run(self):
        s = self.s
        self.assertEqual(s.task('seal', s.task_file, '--from', s.material, '--no-baseline').returncode, 0)
        os.remove(s.log)
        done = s.pangoloop('sealed', 'run', 'tokenizer-fix-r1', '--', 'python3 "$DUMP_PY"')
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        (entry,) = s.entries()
        self.assertEqual(entry['PANGOLOOP_BASE'], s.base, 'HEAD: the commit the work stands on')
        self.assertEqual(entry['PANGOLOOP_RUN'], 'sealed-tokenizer-fix-r1')
        self.assertEqual(entry['PANGOLOOP_SLOT'], '0')
        self.assertEqual(entry['BUILD'], 'build-0-sealed-tokenizer-fix-r1')
        self.assertEqual(entry['PANGOLOOP_REPO'], os.path.realpath(s.folder))
        self.assertEqual(entry['PANGOLOOP_SEALED_KEY'], 'tokenizer-fix-r1')
        self.assertNotIn('PANGOLOOP_WORKER', entry)

    def test_an_env_table_with_an_unknown_place_stops_the_baseline_before_a_command_runs(self):
        s = self.s
        path = os.path.join(s.folder, 'pangoloop.toml')
        with open(path) as handle:
            text = handle.read()
        with open(path, 'w') as handle:
            handle.write(text.replace('WHERE = "{workspace}"', 'WHERE = "{nope}"'))
        done = s.pangoloop('task', 'baseline')
        self.assertNotEqual(done.returncode, 0)
        self.assertIn('{nope}', done.stdout + done.stderr)
        self.assertEqual(s.entries(), [])


class InTheRunsOfATask(unittest.TestCase):
    def test_every_command_and_worker_of_the_seal_and_the_task_run_has_the_four_task_variables(self):
        s = Scene2(self)
        done = s.seal()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        s.script(s.work_script())
        done = s.task('run', s.task_file)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        want = {'PANGOLOOP_TASK': 'tokenizer-fix', 'PANGOLOOP_TASK_REVISION': '1', 'PANGOLOOP_TASK_TYPE': 'code',
                'PANGOLOOP_TASK_FILE': os.path.realpath(s.task_file)}
        in_runs = [entry for entry in s.entries() if not entry['PANGOLOOP_RUN'].startswith(('baseline-', 'seal-check-'))]
        self.assertTrue(in_runs, 'commands of the runs printed their environment')
        for entry in in_runs:
            self.assertEqual({name: entry.get(name) for name in want}, want, entry['PANGOLOOP_RUN'])
            self.assertNotIn('PANGOLOOP_WORKER', entry)
        baseline = [entry for entry in s.entries() if entry['PANGOLOOP_RUN'].startswith('baseline-')]
        self.assertTrue(baseline)
        self.assertTrue(all(name not in entry for entry in baseline for name in want), 'the baseline has no task')
        calls = s.calls()
        self.assertTrue(calls)
        for call in calls:
            self.assertEqual(call['task'], want, call['node'])
        runs = {entry['PANGOLOOP_RUN'] for entry in in_runs}
        self.assertTrue({'seal-tokenizer-fix-r1', 'task-tokenizer-fix-r1'} <= runs, runs)


class TheFunction(unittest.TestCase):
    def test_worker_is_dropped_task_follows_the_task_and_the_parent_is_not_changed(self):
        parent = {'PANGOLOOP_WORKER': 'w', 'PANGOLOOP_TASK': 'old', 'PATH': '/bin'}
        task = tasks.Task(id='abc', type='code', title='t', write_scope=[], revision=3, path='/tmp/x/abc.md')
        mine = dict(run='r', run_dir='/rd', base='b' * 40, project='/p', slot=2, workspace='/w')
        plain = projectenv.environment(parent, {'A': '1'}, **mine)
        self.assertEqual((plain['A'], plain['PANGOLOOP_SLOT'], plain['PANGOLOOP_WORKSPACE'], 'PANGOLOOP_WORKER' in plain,
                          'PANGOLOOP_TASK' in plain), ('1', '2', '/w', False, False))
        kept = projectenv.environment(parent, {}, keep_task=True, **mine)
        self.assertEqual(kept['PANGOLOOP_TASK'], 'old')
        with_task = projectenv.environment(parent, {}, task=task, **mine)
        self.assertEqual((with_task['PANGOLOOP_TASK'], with_task['PANGOLOOP_TASK_REVISION'], with_task['PANGOLOOP_TASK_TYPE']),
                         ('abc', '3', 'code'))
        self.assertEqual(parent['PANGOLOOP_WORKER'], 'w')
        no_workspace = projectenv.environment({'PANGOLOOP_WORKSPACE': 'x'}, {}, **{**mine, 'workspace': None})
        self.assertNotIn('PANGOLOOP_WORKSPACE', no_workspace)


class CwdAndTree(unittest.TestCase):
    def test_a_command_outside_a_run_sees_its_folder_and_the_name_check(self):
        import types
        from unittest import mock
        import helpers
        home = support.temp_dir(self)
        repo = helpers.make_repo(home)
        base = helpers.vcs(repo, 'rev-parse', 'HEAD').strip()
        cfg = types.SimpleNamespace(env={'HERE': '{cwd}', 'NAME': '{tree}', 'SAME': 'x-{slot}'})
        with mock.patch.dict(os.environ, {'PANGOLOOP_TREES': 'run'}):
            with projectenv.outside(repo, cfg, 'baseline-x', base, os.path.join(home, 'runs')) as outside:
                self.assertEqual(outside.env['HERE'], outside.copy)
                self.assertEqual(outside.env['NAME'], 'check')
                self.assertEqual(outside.env['SAME'], 'x-0')


if __name__ == '__main__':
    unittest.main()
