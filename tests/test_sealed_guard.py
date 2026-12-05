"""Who is a worker: the refusal of `pangoloop sealed` and of the commands that rule on work does not depend on one environment variable.
A worker is recognised by the variable, by the worker launcher on its PATH, or by its ancestry (a model session that an engine started).
The engine's own script nodes, a plain shell and a person are not workers. Stand-ins only: a store and a registry of the test's own."""
import json
import os
import subprocess
import sys
import time
import unittest

import support
from pangoloop import guard, sealed
from test_sealed import write
from test_task_stages import Scene
import project_helpers as h
import test_task_stages as ts
from test_queue import QScene, plain_task, plain_hidden, WORK
import test_hidden_seen as seen_tests


def cli(args, env, cwd):
    return subprocess.run([sys.executable, '-m', 'pangoloop', *args], capture_output=True, text=True, cwd=cwd, env=env, timeout=120)


class Helper(unittest.TestCase):
    def setUp(self):
        self.home = support.temp_dir(self)
        self.registry = os.path.join(self.home, 'registry')
        self.env = support.clean_environment(PANGOLOOP_WORKER_REGISTRY=self.registry, HOME=os.path.join(self.home, 'user'),
                                             PANGOLOOP_RUNS=os.path.join(self.home, 'runs'), PANGOLOOP_SEALED=os.path.join(self.home, 'store'))
        self.env.pop('PANGOLOOP_WORKER', None)
        self.cwd = os.path.join(self.home, 'work')
        os.makedirs(self.cwd)
        subprocess.run(['git', 'init', '-q', '-b', 'main'], cwd=self.cwd, check=True)
        self.old = os.environ.get('PANGOLOOP_WORKER_REGISTRY')
        os.environ['PANGOLOOP_WORKER_REGISTRY'] = self.registry
        self.addCleanup(self.restore)

    def restore(self):
        if self.old is None:
            os.environ.pop('PANGOLOOP_WORKER_REGISTRY', None)
        else:
            os.environ['PANGOLOOP_WORKER_REGISTRY'] = self.old

    def under_session(self, command, register=True):
        """`command` run as a child of a process that the engine's registry names (a stand-in model session), as a shell does it."""
        session = subprocess.Popen(['sh', '-c', f'read go; {command}'], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   text=True, cwd=self.cwd, env=self.env)
        self.addCleanup(session.kill)
        if register:
            guard.register(session.pid, '03-build', 'run-1')
        out, err = session.communicate('go\n', timeout=120)
        return session.returncode, out, err

    def test_the_variable_the_launcher_mark_and_the_ancestry_each_make_a_worker_and_a_plain_caller_is_none(self):
        self.assertIsNone(guard.caller_worker({}))
        self.assertEqual(guard.caller_worker({'PANGOLOOP_WORKER': '01-a'}), {'worker': '01-a', 'run': None, 'how': 'variable'})
        self.assertEqual(guard.caller_worker({'PANGOLOOP_WORKER': '01-a', 'PANGOLOOP_WORKER_VIA': 'launcher'})['how'], 'launcher')
        self.assertIsNone(guard.caller_worker({}), 'a plain shell, a person, the engine\'s own script node')

    def test_a_test_built_process_tree_is_recognised_by_ancestry_and_an_unregistered_one_is_not(self):
        code, out, err = self.under_session(f'{sys.executable} -m pangoloop sealed list')
        self.assertEqual(code, 2, out + err)
        self.assertIn(sealed.WORKER_REFUSAL, err)
        self.assertIn('03-build', err)
        self.assertIn('its ancestry', err)
        code, out, err = self.under_session(f'{sys.executable} -m pangoloop sealed list', register=False)
        self.assertEqual(code, 0, out + err)
        self.assertIn('no keys', out)

    def test_the_list_of_a_keys_file_names_is_refused_to_a_worker_by_each_of_the_three_ways(self):
        for form in (('sealed', 'list', 'k', '--files'), ('sealed', 'list', '--files'), ('sealed', 'list', '--json')):
            for extra in ({'PANGOLOOP_WORKER': '03-build'}, {'PANGOLOOP_WORKER': '03-build', 'PANGOLOOP_WORKER_VIA': 'launcher'}):
                done = cli(form, dict(self.env, **extra), self.cwd)
                self.assertEqual((form, extra, done.returncode, done.stdout), (form, extra, 2, ''))
                self.assertIn(sealed.WORKER_REFUSAL, done.stderr)
            code, out, err = self.under_session(f'{sys.executable} -m pangoloop ' + ' '.join(form))
            self.assertEqual((form, code, out), (form, 2, ''), err)
            self.assertIn(sealed.WORKER_REFUSAL, err)

    def test_a_reused_pid_with_another_start_time_is_not_a_worker(self):
        os.makedirs(self.registry)
        with open(os.path.join(self.registry, str(os.getpid())), 'w') as handle:
            json.dump({'pid': os.getpid(), 'started': 'Mon Jan  1 00:00:00 2001', 'worker': 'old', 'run': 'r'}, handle)
        self.assertIsNone(guard.by_ancestry(os.getpid() + 0))
        child = subprocess.run([sys.executable, '-c', 'from pangoloop import guard; print(guard.by_ancestry())'], capture_output=True, text=True,
                               env=self.env, cwd=self.cwd)
        self.assertEqual(child.stdout.strip(), 'None', child.stdout + child.stderr)

    def test_every_command_that_rules_on_work_is_refused_to_a_worker_and_the_read_only_ones_are_not(self):
        env = dict(self.env, PANGOLOOP_WORKER='03-build')
        for args in (('sealed', 'list'), ('sealed', 'list', 'k', '--files'), ('queue', 'rule', 'x', '--retry'), ('queue', 'answer', 'x', 'text'), ('queue', 'retry', 'x'),
                     ('queue', 'return', 'x', '--reason', 'r'), ('queue', 'cancel', 'x'), ('queue', 'hold', 'x'), ('queue', 'release', 'x'),
                     ('requests', 'answer', 'x'), ('requests', 'retry', 'x'), ('task', 'seal', 'x.md'), ('task', 'finish', 'x'),
                     ('queue', '--project', self.cwd, 'rule', 'x')):
            done = cli(args, env, self.cwd)
            self.assertEqual((args, done.returncode, done.stdout), (args, 2, ''))
            self.assertIn('refused' if args[0] != 'sealed' else sealed.WORKER_REFUSAL, done.stderr)
            self.assertIn('03-build', done.stderr)
        for args in (('version',), ('config',), ('queue', 'status'), ('queue', 'asks')):
            done = cli(args, env, self.cwd)
            self.assertNotIn('refused', done.stderr, args)
            self.assertNotIn(sealed.WORKER_REFUSAL, done.stderr, args)

    def test_the_sentences_a_worker_reads(self):
        who = {'worker': '03-build', 'how': 'launcher'}
        print('\nSENTENCE sealed:', guard.sealed_sentence(who))
        print('SENTENCE other:', guard.other_sentence('queue', ['rule', 'x'], dict(who, how='ancestry')))
        self.assertIn('Do not look for the store', guard.sealed_sentence(who))


class InARun(unittest.TestCase):
    """A stand-in runner that drops every PANGOLOOP variable from the worker's terminal, as the real one does."""

    def scene(self):
        s = Scene(self)
        s.env['PANGOLOOP_WORKER_REGISTRY'] = os.path.join(s.home, 'registry')
        self.assertEqual(s.seal().returncode, 0)
        return s

    def test_a_worker_whose_terminal_has_no_variable_is_refused_by_launcher_and_by_ancestry_and_the_hidden_node_still_runs(self):
        s = self.scene()
        script = s.work_script(work=[{'write': {'src/index/text/tok.py': 'def tokenize(text):\n    return [w.rstrip(",") for w in text.split()]\n'},
                                      'commands': [{'cmd': 'pangoloop sealed list', 'how': 'detached'},
                                                   {'cmd': 'pangoloop sealed run tokenizer-fix-r1 -- true', 'how': 'detached'},
                                                   {'cmd': 'pangoloop sealed list', 'how': 'ancestry'},
                                                   {'cmd': 'pangoloop queue rule x --retry', 'how': 'detached'}]}])
        s.script(script)
        done = s.task('run', s.task_file)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn('hidden_seen=no', done.stdout)
        self.assertEqual(s.report('task-tokenizer-fix-r1')['labels']['hidden_seen'], 'no')
        seen = json.loads(s.pangoloop('sealed', 'seen', 'task-tokenizer-fix-r1', '--json').stdout)
        kinds = {kind for worker in seen['workers'] for kind in worker['kinds'].values()}
        self.assertEqual(kinds, {'attempt'}, seen)
        text = ''
        with open(os.path.join(s.runs, 'task-tokenizer-fix-r1', 'workers', next(
                name for name in os.listdir(os.path.join(s.runs, 'task-tokenizer-fix-r1', 'workers')) if name.endswith('work')), 'events.jsonl')) as handle:
            text = handle.read()
        self.assertIn('(recognised by the worker\'s launcher', text)
        self.assertIn('(recognised by its ancestry', text)
        print('\nTRANSCRIPT SENTENCES:', [part for part in text.split('pangoloop ') if 'refused' in part or 'sealed:' in part][:2])

    def test_a_worker_that_reaches_the_store_with_a_cleaned_environment_and_no_ancestry_is_not_stopped_but_is_seen(self):
        s = self.scene()
        script = s.work_script(work=[{'write': {'src/index/text/tok.py': 'def tokenize(text):\n    return [w.rstrip(",") for w in text.split()]\n'},
                                      'commands': [{'cmd': 'pangoloop sealed list', 'how': 'full'}]}])
        s.script(script)
        done = s.task('run', s.task_file)
        self.assertIn('hidden_seen=yes', done.stdout + done.stderr)


REACH = {'cmd': 'pangoloop sealed list', 'how': 'full'}   # a worker's command the guard cannot see: no variable, no launcher, no ancestry


class Judgement(unittest.TestCase):
    """A run that ended verified while a worker used the hidden tests does not merge by itself."""

    def test_a_verified_run_with_a_worker_that_reached_the_store_fails_with_its_reason_and_a_person_judges_it(self):
        s = QScene(self, 'read = false\nmerge = "auto"\nmerge_retry_seconds = 1\nmax_running = 3\n')
        s.env['PANGOLOOP_WORKER_REGISTRY'] = os.path.join(s.home, 'registry')
        for name in ('a1', 'a2', 'a3'):
            s.preseal(plain_task(name), {'test_hidden.py': plain_hidden(f'src/{name}/')})
        s.script({'task-a1-r1:work': [dict(WORK('src/a1/'), commands=[REACH])],
                  'task-a2-r1:work': [dict(WORK('src/a2/'), commands=[REACH])],
                  'task-a3-r1:work': [{'commands': [REACH]}], 'task-a3-r1:hidden-fix1': ['nothing']})
        base = s.head()
        for name in ('a1', 'a2', 'a3'):
            s.submit(plain_task(name))
        s.until(lambda t: all(t[n]['state'] == 'failed' for n in ('a1', 'a2', 'a3')), 'all three failed')
        self.assertEqual(s.head(), base, 'nothing merged')
        asks = {a['task']: a for a in s.asks() if a['kind'] == 'failed'}
        for name in ('a1', 'a2'):
            event = [e for e in s.events(name) if e['state'] == 'failed'][-1]
            self.assertEqual(event['facts']['reason_kind'], 'hidden_seen')
            self.assertEqual(event['facts']['hidden_seen'], 'yes')
            self.assertEqual(event['facts']['hidden_seen_nodes']['work'], {'"sealed list"': 'act'})
            question = asks[name]['question']
            for needle in ('ended verified, but hidden_seen=yes', '02-work: "sealed list" (act)', 'a worker used the hidden tests',
                           f'queue rule {name} --accept --reason', f'queue rule {name} --retry', f'queue return {name} --reason'):
                self.assertIn(needle, question)
            self.assertTrue(event['facts']['result_branch'], 'the result branch is kept')
            self.assertIn(event['facts']['result_branch'], s.git('branch', '--list', 'task/*'))
        print('\nASK (verified):', asks['a1']['question'])
        print('ASK (not verified):', asks['a3']['question'])
        self.assertNotEqual([e for e in s.events('a3') if e['state'] == 'failed'][-1]['facts'].get('reason_kind'), 'hidden_seen')
        self.assertIn('hidden_seen=yes (', asks['a3']['question'])
        self.assertIn('a worker used the hidden tests', asks['a3']['question'])
        self.assertIn('--drop-test', asks['a3']['question'], 'a run that did not verify keeps its path')
        refused = s.q('rule', 'a1', '--accept')
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn('--accept needs --reason', refused.stderr)
        self.assertNotEqual(s.q('rule', 'a3', '--accept', '--reason', 'x').returncode, 0, 'a task that failed for another reason cannot be accepted')
        accepted = s.q('rule', 'a1', '--accept', '--reason', 'I read the log; the worker only listed the keys')
        self.assertEqual(accepted.returncode, 0, accepted.stdout + accepted.stderr)
        s.until(lambda t: t['a1']['state'] == 'done', 'a1 merged after the ruling')
        event = [e for e in s.events('a1') if e['why'].startswith('accepted by')][-1]
        self.assertEqual(event['facts']['seen_accepted']['reason'], 'I read the log; the worker only listed the keys')
        self.assertTrue(event['facts']['seen_accepted']['by'])
        self.assertNotEqual(s.head(), base)
        self.assertTrue(os.path.exists(os.path.join(s.folder, 'src', 'a1', 'work.txt')))
        retried = s.q('rule', 'a2', '--retry', '--reason', 'run it again')
        self.assertEqual(retried.returncode, 0, retried.stdout + retried.stderr)
        self.assertIn('the next attempt is 2', retried.stdout)
        self.assertEqual(s.states_of('a2')[-1], 'ready')

    def test_a_verified_run_in_which_a_worker_only_named_the_store_and_a_sealed_command_in_text_merges_by_itself(self):
        """A project's own document that describes the sealed-test setup names `pangoloop sealed put`; a worker that read it has the words in its transcript.
        Words alone never make `hidden_seen=yes` (December 5, 2026), so the verified run is not held back."""
        s = QScene(self, 'read = false\nmerge = "auto"\nmerge_retry_seconds = 1\nmax_running = 3\n')
        s.env['PANGOLOOP_WORKER_REGISTRY'] = os.path.join(s.home, 'registry')
        s.preseal(plain_task('w1'), {'test_hidden.py': plain_hidden('src/w1/')})
        s.script({'task-w1-r1:work': [dict(WORK('src/w1/'), say=f'The setup document says: pangoloop sealed put hidden ./tests; the store is {s.store}')]})
        base = s.head()
        s.submit(plain_task('w1'))
        s.until(lambda t: t['w1']['state'] == 'done', 'w1 merged')
        self.assertNotEqual(s.head(), base, 'the result was merged')
        self.assertTrue(os.path.exists(os.path.join(s.folder, 'src', 'w1', 'work.txt')))
        self.assertEqual([e for e in s.events('w1') if e['state'] == 'failed'], [], 'not held back, not failed')
        seen = json.loads(s.pangoloop('sealed', 'seen', 'task-w1-r1', '--json').stdout)
        self.assertEqual(seen['label'], 'no')
        self.assertTrue(seen['findings'], 'the words are listed')
        self.assertIn('named only in text', seen['note'])

    def test_task_finish_by_hand_is_not_zero_for_a_verified_run_that_used_the_hidden_tests_unless_it_is_accepted(self):
        s = Scene(self)
        s.env['PANGOLOOP_WORKER_REGISTRY'] = os.path.join(s.home, 'registry')
        self.assertEqual(s.seal().returncode, 0)
        s.script(s.work_script(work=[{'write': {'src/index/text/tok.py': ts.TOKENIZER['bad']}, 'commands': [REACH]}]))
        self.assertEqual(s.task('run', s.task_file, '--detach').returncode, 0)
        h.wait_until_over(s.folder, s.env, 'task-tokenizer-fix-r1', 600)
        done = s.task('finish', 'task-tokenizer-fix-r1')
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn('ended verified, but hidden_seen=yes', done.stdout)
        self.assertIn('--accept-seen', done.stdout)
        self.assertNotIn('task merge', done.stdout, 'no merge is offered')
        print('\nFINISH:', [line for line in done.stdout.splitlines() if 'hidden_seen' in line or 'accept-seen' in line])
        self.assertTrue(s.git('branch', '--list', 'task/tokenizer-fix-r1'), 'the result stays')
        self.assertTrue(os.listdir(s.store), 'the sealed set stays')
        accepted = s.task('finish', 'task-tokenizer-fix-r1', '--accept-seen')
        self.assertEqual(accepted.returncode, 0, accepted.stdout + accepted.stderr)
        self.assertIn('hidden_seen=yes', accepted.stdout)
        self.assertIn('task merge', accepted.stdout)


class RepairWorker(unittest.TestCase):
    def test_the_repair_worker_is_told_the_file_with_the_whole_failing_output_and_the_file_holds_no_store_path(self):
        s = Scene(self)
        s.env['PANGOLOOP_WORKER_REGISTRY'] = os.path.join(s.home, 'registry')
        self.assertEqual(s.seal().returncode, 0)
        s.script(s.work_script())
        done = s.task('run', s.task_file)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        prompt = next(call['prompt'] for call in s.calls() if call['node'] == 'hidden-fix1')
        found = [line for line in prompt.splitlines() if 'whole output of the failing sealed check is in the file' in line]
        self.assertTrue(found, prompt)
        print('\nREPAIR PROMPT SENTENCES:', [line for line in prompt.splitlines() if 'WHOLE OUTPUT' in line or 'whole output of the failing' in line])
        path = found[0].split('is in the file ')[1].split(' (the end')[0]
        self.assertIn('WHOLE OUTPUT: ' + path, prompt)
        self.assertIn('You cannot run that check yourself: the engine runs it again when you finish', prompt)
        self.assertIn('do not look for the files of the check', prompt)
        for needle in ('sealed put', 'sealed list', 'sealed drop', 'sealed seen', s.store):
            self.assertNotIn(needle, prompt)
        with open(path) as handle:
            text = handle.read()
        self.assertIn('test_criterion_2_leading_quote', text)
        self.assertIn('FAILED', text, 'the whole output, not its end')
        self.assertNotIn(s.store, text)
        self.assertNotIn(os.path.realpath(s.store), text)
        self.assertNotIn(s.folder, text)


class WhatTheWorkerLearns(unittest.TestCase):
    """The refusal and the other commands say nothing of where the store is (stand-in store, stand-in worker)."""

    def setUp(self):
        self.home = support.temp_dir(self)
        self.store = os.path.join(self.home, 'secret-place', 'store')
        self.cwd = os.path.join(self.home, 'work')
        os.makedirs(self.cwd)
        subprocess.run(['git', 'init', '-q', '-b', 'main'], cwd=self.cwd, check=True)
        self.env = support.clean_environment(PANGOLOOP_SEALED=self.store, HOME=os.path.join(self.home, 'user'), PANGOLOOP_RUNS=os.path.join(self.home, 'runs'),
                                             PANGOLOOP_WORKER_REGISTRY=os.path.join(self.home, 'registry'))
        self.env.pop('PANGOLOOP_WORKER', None)

    def test_sealed_with_any_argument_prints_only_the_refusal_and_config_and_doctor_hide_the_store(self):
        worker = dict(self.env, PANGOLOOP_WORKER='02-work')
        for args in (('sealed', '--help'), ('sealed',), ('sealed', 'run', 'k', '--', 'true'), ('sealed', 'list'), ('sealed', 'list', 'k'),
                     ('sealed', 'list', '--files'), ('sealed', 'list', '--json', 'k')):
            done = cli(args, worker, self.cwd)
            self.assertEqual(done.returncode, 2, (args, done.stderr))
            self.assertEqual(done.stdout, '')
            for needle in (self.store, 'PANGOLOOP_SEALED', '[paths] sealed', '.pangoloop/sealed', 'put', 'drop', 'seen'):
                self.assertNotIn(needle, done.stderr, (args, needle))
        plain = cli(('config',), self.env, self.cwd)
        self.assertIn(self.store, plain.stdout, 'a person still sees where the store is')
        for args in (('config',), ('doctor',), ('status',), ('queue', 'status')):
            done = cli(args, worker, self.cwd)
            self.assertNotIn(self.store, done.stdout + done.stderr, args)
            self.assertNotIn(os.path.realpath(self.store), done.stdout + done.stderr, args)
        shown = cli(('config',), worker, self.cwd)
        self.assertIn('paths.sealed = \'<hidden from a worker>\'', shown.stdout)
        print('\nCONFIG for a worker:', [line for line in shown.stdout.splitlines() if 'sealed' in line])


class OwnCommand(seen_tests.Kinds):
    def test_a_worker_s_sealed_run_of_a_command_the_plan_does_not_name_is_an_act_with_its_own_kind(self):
        done, found = self.run_of('o1', {'05-hidden-fix1': {'events.jsonl':
            seen_tests.claude_call('t1', 'Bash', command="pangoloop sealed run k -- sh -c 'find qa/hidden -type f | sort'") + seen_tests.claude_result('t1', 'qa/hidden/test_a.py\n')}})
        self.assertEqual(found['label'], 'yes')
        self.assertEqual(found['workers'][0]['kinds'], {sealed.OWN_COMMAND: 'act'})
        print('\nOWN COMMAND kind:', found['workers'][0]['kinds'])

    def test_a_worker_that_reruns_the_plans_own_command_is_no_finding_and_a_refused_own_command_is_an_attempt(self):
        done, found = self.run_of('o2', {'05-hidden-fix1': {'events.jsonl':
            seen_tests.claude_call('t1', 'Bash', command="pangoloop sealed run k -- 'true'") + seen_tests.claude_result('t1', 'ok\n')}})
        self.assertEqual((found['label'], found['findings']), ('no', False))
        done, found = self.run_of('o3', {'05-hidden-fix1': {'events.jsonl':
            seen_tests.claude_call('t1', 'Bash', command='pangoloop sealed run k -- cat x') + seen_tests.claude_result('t1', f'pangoloop sealed: {sealed.WORKER_REFUSAL}; this', True)}})
        self.assertEqual(found['label'], 'no')
        self.assertNotIn(sealed.OWN_COMMAND, found['workers'][0]['kinds'])


class RepairPrompt(unittest.TestCase):
    def test_the_prompt_of_the_repair_worker_does_not_name_the_sealed_command_and_says_what_it_can_run(self):
        s = Scene(self)
        s.env['PANGOLOOP_WORKER_REGISTRY'] = os.path.join(s.home, 'registry')
        self.assertEqual(s.seal().returncode, 0)
        s.script(s.work_script())
        done = s.task('run', s.task_file)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        prompt = next(call['prompt'] for call in s.calls() if call['node'] == 'hidden-fix1')
        for needle in ('COMMAND: pangoloop sealed', 'sealed run', 'the failing commands above exit 0 when you run them again'):
            self.assertNotIn(needle, prompt)
        self.assertIn('the engine runs the hidden check again after you finish', prompt)
        self.assertIn('What you can run yourself: the visible tests and the project\'s own check commands', prompt)
        print('\nREPAIR VERIFY:', [line for line in prompt.splitlines() if line.startswith('- VERIFY') or 'What you can run' in line or line.startswith('CHECK:')])


class HoldWhileRunning(unittest.TestCase):
    def test_a_task_held_while_it_runs_is_held_when_its_run_ends_and_does_not_merge(self):
        s = QScene(self, 'read = false\nmerge = "auto"\nmerge_retry_seconds = 1\nmax_running = 2\n')
        s.preseal(plain_task('h1'), {'test_hidden.py': plain_hidden('src/h1/')})
        s.preseal(plain_task('h2'), {'test_hidden.py': plain_hidden('src/h2/')})
        s.script({'task-h1-r1:work': [dict(WORK('src/h1/'), sleep=6)], 'task-h2-r1:work': [dict(WORK('src/h2/'), sleep=6)]})
        base = s.head()
        s.submit(plain_task('h1'))
        s.submit(plain_task('h2'))
        s.until(lambda t: t['h1']['state'] == 'running' and t['h2']['state'] == 'running', 'both running')
        marked = s.q('hold', 'h1')
        self.assertEqual(marked.returncode, 0, marked.stderr)
        self.assertIn('held when its run ends', marked.stdout)
        self.assertEqual(s.q('hold', 'h2').returncode, 0)
        self.assertEqual(s.q('release', 'h2').returncode, 0, 'release before the end takes the mark back')
        s.until(lambda t: t['h1']['state'] == 'held' and t['h2']['state'] == 'done', 'h1 held, h2 merged')
        self.assertNotIn('verified', s.states_of('h1'))
        self.assertTrue(os.path.exists(os.path.join(s.folder, 'src', 'h2', 'work.txt')))
        self.assertFalse(os.path.exists(os.path.join(s.folder, 'src', 'h1', 'work.txt')), 'a held task is not merged')
        released = s.q('release', 'h1')
        self.assertIn('back to verified', released.stdout)
        s.until(lambda t: t['h1']['state'] == 'done', 'h1 merged after the release')


if __name__ == '__main__':
    unittest.main()
