"""A session that runs over its time limit is ended without an error (December 5, 2026).

On macOS `os.killpg` on a group whose only member has exited and is not collected yet (a zombie) raises `PermissionError`
(EPERM), not `ProcessLookupError`. A session that exits at once on SIGTERM is such a zombie when the second signal comes, so the
SIGKILL raised, the exception left the node's worker, and the node was `failed` with an error instead of a worker with exit 124. The
end of a session is `runners.end_session` now (used by `Runner.run` and by the engine's own `launch`): both errors mean "gone", the
leader is collected with a bounded wait, and nothing sleeps when the process is already gone. Stand-ins only; the same tests pass on
Linux, where the zombie case gives no error."""
import json
import os
import signal
import subprocess
import sys
import time
import unittest

import helpers
import support
from pangoloop import lifecycle
from pangoloop.runners import Runner, RunResult, end_session

EXITS_ON_TERM = "import os, signal, time\nsignal.signal(signal.SIGTERM, lambda *a: os._exit(143))\ntime.sleep(600)\n"
IGNORES_TERM = "import signal, time\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\nprint('ready', flush=True)\ntime.sleep(600)\n"
STUB = os.path.join(support.ROOT, 'tests', 'claude_stub.py')
DRIVER = os.path.join(support.ROOT, 'tests', 'driver_spawn.py')


class Stand(Runner):
    """A runner whose session is a python program of the test."""
    name = 'stand'

    def __init__(self, program):
        self.program = program

    def command(self, session, model, provider, prompt_file, toolsets, max_turns, extra_dirs=(), resume=False):
        return [sys.executable, '-c', self.program]

    def read_events(self, events_path, exit_code):
        return RunResult(exit_code, '')


class RunnerRun(unittest.TestCase):
    def run_stand(self, program, timeout):
        folder = os.path.join(support.temp_dir(self), 'session')
        began = time.time()
        result = Stand(program).run('s', 'm', 'p', 'prompt', os.getcwd(), '', 5, folder, timeout=timeout)
        return result, time.time() - began

    def test_a_session_that_exits_at_once_on_sigterm_ends_with_code_124_and_no_exception_and_no_wait_for_the_grace(self):
        result, seconds = self.run_stand(EXITS_ON_TERM, timeout=1)
        self.assertEqual(result.exit_code, 124)
        self.assertLess(seconds, 4.5, f'the session was gone after the first signal; nothing sleeps the whole 5 seconds (took {seconds:.1f})')

    def test_a_session_that_ignores_sigterm_is_killed_and_collected(self):
        process = subprocess.Popen([sys.executable, '-c', IGNORES_TERM], start_new_session=True, stdout=subprocess.PIPE, text=True)
        self.addCleanup(process.kill)
        self.addCleanup(process.stdout.close)
        self.assertEqual(process.stdout.readline().strip(), 'ready')
        began = time.time()
        end_session(process, grace=0.5)
        self.assertEqual(process.returncode, -signal.SIGKILL, 'collected: the return code is known, no zombie is left')
        self.assertLess(time.time() - began, 4)

    def test_a_process_that_is_gone_already_is_not_an_error(self):
        process = subprocess.Popen([sys.executable, '-c', 'pass'], start_new_session=True)
        process.wait()
        end_session(process, grace=0.5)   # the group is gone: ProcessLookupError, tolerated
        zombie = subprocess.Popen([sys.executable, '-c', 'pass'], start_new_session=True)
        time.sleep(0.5)   # exited, not collected: a zombie, whose group is EPERM on macOS
        end_session(zombie, grace=0.5)
        self.assertEqual(zombie.returncode, 0)

    def test_a_member_of_the_group_that_the_leader_left_behind_is_killed(self):
        program = ("import os, signal, subprocess, sys, time\nchild = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(600)'])\n"
                   "print(child.pid, flush=True)\nsignal.signal(signal.SIGTERM, lambda *a: os._exit(143))\ntime.sleep(600)\n")
        process = subprocess.Popen([sys.executable, '-c', program], start_new_session=True, stdout=subprocess.PIPE, text=True)
        self.addCleanup(process.kill)
        self.addCleanup(process.stdout.close)
        child = int(process.stdout.readline())
        end_session(process, grace=0.5)
        deadline = time.time() + 5
        while time.time() < deadline:
            state = subprocess.run(['ps', '-o', 'stat=', '-p', str(child)], capture_output=True, text=True).stdout.strip()
            if not state or state.startswith('Z'):
                break
            time.sleep(0.1)
        self.assertTrue(not state or state.startswith('Z'), f'the member of the group was still alive: {state!r}')


class SignalSites(unittest.TestCase):
    def test_the_stop_of_an_engine_tolerates_a_pid_that_is_gone_or_a_zombie(self):
        process = subprocess.Popen([sys.executable, '-c', 'pass'])
        process.wait()
        lifecycle._signal(process.pid, signal.SIGTERM)   # collected and gone: no exception whatever the system answers
        zombie = subprocess.Popen([sys.executable, '-c', 'pass'])
        time.sleep(0.5)
        lifecycle._signal(zombie.pid, signal.SIGKILL)
        zombie.wait()


class Engine(unittest.TestCase):
    """The engine's own session launch (`graph.launch`) with a short node limit and a session that exits on SIGTERM at once."""

    def test_a_node_over_its_limit_ends_with_exit_124_in_the_worker_record_and_the_run_is_not_verified_without_an_error(self):
        home = support.temp_dir(self)
        repo = helpers.make_repo(home)
        wrapper = os.path.join(home, 'claude')
        with open(wrapper, 'w') as handle:
            handle.write(f'#!/bin/sh\nexec {sys.executable} {STUB} "$@"\n')
        os.chmod(wrapper, 0o755)
        plan = helpers.write_plan(home, helpers.node_text('make', role='build'))
        env = support.clean_environment(PANGOLOOP_RUNNER='claude-code', PANGOLOOP_CLAUDE_COMMAND=wrapper, STUB_LOG=os.path.join(home, 'stub.log'),
                                        PANGOLOOP_RUNS=f'{home}/runs', STUB_CLAUDE='hang-exits-on-term', SG_NODE_LIMIT_SECONDS='1',
                                        SG_MAX_FIX_ROUNDS='0')
        began = time.time()
        done = subprocess.run([sys.executable, DRIVER, plan, repo, 'r1'], capture_output=True, text=True, env=env, cwd=home, timeout=120)
        print('\nENGINE:', done.stdout.strip().splitlines()[-2:], 'in', round(time.time() - began, 1), 's')
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        for text in (done.stdout, done.stderr):
            self.assertNotIn('PermissionError', text)
            self.assertNotIn('Traceback', text)
        self.assertIn('exit=124', done.stdout)
        result = helpers.read_json(f'{home}/runs/r1/result.json')
        self.assertEqual(result['verdict'], 'not_verified')
        self.assertEqual({worker['exit'] for worker in result['workers']}, {124})
        self.assertEqual(result['nodes'], {'make': 'failed'})
        self.assertNotIn('PermissionError', json.dumps(result))
        said = 'the session was stopped at the node time limit of 1 s ([limits] node_limit_seconds)'
        self.assertIn(f'make: {said}', done.stdout)
        self.assertEqual({worker['stopped_by'] for worker in result['workers']}, {'node_limit'})
        self.assertEqual(result['node_reasons'], {'make': said})
        self.assertEqual(result['reason'], "node time limit: make ran 1 s ([limits] node_limit_seconds); raise the limit or split the node's work")
        print('RESULT REASON:', result['reason'])

    def test_a_check_command_that_exits_124_is_not_the_node_limit(self):
        home = support.temp_dir(self)
        repo = helpers.make_repo(home)
        wrapper = os.path.join(home, 'claude')
        with open(wrapper, 'w') as handle:
            handle.write(f'#!/bin/sh\nexec {sys.executable} {STUB} "$@"\n')
        os.chmod(wrapper, 0o755)
        plan = helpers.write_plan(home, helpers.script_node('check', 'run `sh -c "exit 124"`'))
        env = support.clean_environment(PANGOLOOP_RUNNER='claude-code', PANGOLOOP_CLAUDE_COMMAND=wrapper, STUB_LOG=os.path.join(home, 'stub.log'),
                                        PANGOLOOP_RUNS=f'{home}/runs', SG_NODE_LIMIT_SECONDS='1')
        done = subprocess.run([sys.executable, DRIVER, plan, repo, 'r1'], capture_output=True, text=True, env=env, cwd=home, timeout=120)
        result = helpers.read_json(f'{home}/runs/r1/result.json')
        self.assertNotIn('node time limit', done.stdout)
        self.assertNotIn('node time limit', result.get('reason') or '')
        self.assertTrue(all('stopped_by' not in worker for worker in result['workers']))


if __name__ == '__main__':
    unittest.main()
