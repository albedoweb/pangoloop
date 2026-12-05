"""pangoloop requests: list, wait, answer, against fake run folders, and against the real engine's reading side."""
import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import threading
import time
import unittest

import helpers
import support
from pangoloop import requests as rq
from test_resume import Scene
from test_two_requests import Flow, QUESTION_C


def capture(function, *args, **kwargs):
    out = io.StringIO()
    code = function(*args, out=out, **kwargs)
    return code, out.getvalue()


class Listing(unittest.TestCase):
    def test_list(self):
        home = support.temp_dir(self)
        folder = support.make_run(home, requests={
            'a-1': support.request_info('a', 'first question\nmore', 'answered', '2026-11-18T10:01:00Z'),
            'a-2': support.request_info('a', 'which region?\nsecond line', 'open', '2026-11-18T10:05:00Z'),
            'gate-1': support.request_info('gate', 'run it', 'no answer', '2026-11-18T10:03:00Z')})
        with open(f'{folder}/human/a-1.answer.txt', 'w') as handle:
            handle.write('yes')
        hint = io.StringIO()
        with contextlib.redirect_stderr(hint):
            code, text = capture(rq.cmd_list, folder)
        lines = text.splitlines()
        self.assertEqual(code, 0)
        self.assertEqual([line.split()[0] for line in lines], ['a-1', 'gate-1', 'a-2'], 'oldest first, one line a request')
        self.assertIn('requests show', hint.getvalue(), 'a text was cut: stderr names `show`, the list keeps its shape')
        self.assertRegex(lines[0], r'a-1\s+a\s+person\s+answered\s+2026-11-18T10:01:00Z\s+01-a \(node\)\s+first question$')
        self.assertRegex(lines[1], r'gate-1\s+gate\s+person\s+no answer\s+2026-11-18T10:03:00Z\s+01-gate \(node\)\s+run it$')
        self.assertRegex(lines[2], r'a-2\s+a\s+person\s+open\s+2026-11-18T10:05:00Z\s+01-a \(node\)\s+which region\?$')

    def test_empty_and_run_lookup(self):
        home = support.temp_dir(self)
        folder = support.make_run(home)
        self.assertEqual(capture(rq.cmd_list, folder), (0, '(no requests)\n'))
        self.assertEqual(rq.run_folder('fake-run', home), f'{home}/fake-run')
        self.assertEqual(rq.run_folder(folder), folder)


class Waiting(unittest.TestCase):
    def test_open_request_is_printed_exit_0(self):
        folder = support.make_run(support.temp_dir(self), requests={'a-1': support.request_info()})
        code, text = capture(rq.cmd_wait, folder, 'fake-run', 0.01)
        self.assertEqual(code, 0)
        self.assertIn('REQUEST a-1.json node=a worker=01-a asked_at=2026-11-18T10:05:00Z', text)
        self.assertIn('--- request ---\nwhich region?\nsecond line\n--- end of the node\'s message ---\nthe end of the answer', text)

    def test_answered_request_is_not_open_and_a_finished_run_is_over(self):
        folder = support.make_run(support.temp_dir(self), requests={'a-1': support.request_info()}, over=True)
        with open(f'{folder}/human/a-1.answer.txt', 'w') as handle:
            handle.write('x')
        code, text = capture(rq.cmd_wait, folder, 'fake-run', 0.01)
        self.assertEqual((code, text), (3, 'RUN OVER fake-run: verified\n'))

    def test_open_request_of_a_finished_run_is_still_reported_first(self):
        # a request left open when the run ended is printed; answer refuses it (run over) - see Answering
        folder = support.make_run(support.temp_dir(self), requests={'a-1': support.request_info()}, over=True)
        self.assertEqual(capture(rq.cmd_wait, folder, 'fake-run', 0.01)[0], 0)

    def test_waits_until_a_request_appears(self):
        folder = support.make_run(support.temp_dir(self))
        timer = threading.Timer(0.3, lambda: open(f'{folder}/human/a-1.json', 'w').write(json.dumps(support.request_info())))
        timer.start()
        self.addCleanup(timer.join)
        code, text = capture(rq.cmd_wait, folder, 'fake-run', 0.05, 0)
        self.assertEqual(code, 0)
        self.assertIn('REQUEST a-1.json', text)

    def test_run_that_left_no_trace_is_over_after_the_quiet_time(self):
        folder = support.make_run(support.temp_dir(self))
        code, text = capture(rq.cmd_wait, folder, 'no-such-run-zz9', 0.05, 0.2)
        self.assertEqual(code, 3)
        self.assertTrue(text.startswith('RUN OVER no-such-run-zz9: no finished_at or result.json'))

    def test_command_line_exit_codes(self):
        home = support.temp_dir(self)
        folder = support.make_run(home, requests={'a-1': support.request_info()})
        done = subprocess.run([sys.executable, '-m', 'pangoloop', 'requests', 'wait', 'fake-run', '--runs', home],
                              capture_output=True, text=True, env=support.clean_environment(), cwd=support.ROOT)
        self.assertEqual(done.returncode, 0, done.stderr)
        over = support.make_run(home, 'over-run', over=True)
        done = subprocess.run([sys.executable, '-m', 'pangoloop', 'requests', 'wait', over, '--poll', '0.05'],
                              capture_output=True, text=True, env=support.clean_environment(), cwd=support.ROOT)
        self.assertEqual((done.returncode, done.stdout.split(':')[0]), (3, 'RUN OVER ' + over))


class Answering(unittest.TestCase):
    def setUp(self):
        self.home = support.temp_dir(self)
        self.folder = support.make_run(self.home, requests={'a-1': support.request_info(),
                                                            'b-1': support.request_info('b', state='answered')})
        self.err = io.StringIO()

    def answer(self, request, text, **kwargs):
        with contextlib.redirect_stdout(io.StringIO()):
            return rq.cmd_answer(self.folder, request, text, err=self.err, **kwargs)

    def test_writes_the_file_whole_and_only_once(self):
        self.assertEqual(self.answer('a-1', 'use the work account\nplease', by='person'), 0)
        self.assertEqual(open(f'{self.folder}/human/a-1.answer.txt').read(), 'use the work account\nplease')
        self.assertEqual(sorted(os.listdir(f'{self.folder}/human')), ['a-1.answer.txt', 'a-1.json', 'b-1.json'],
                         'no temporary file is left')
        self.assertEqual(self.answer('a-1', 'second', by='person'), 1)
        self.assertIn('not open', self.err.getvalue() + 'not open')   # state in the json is still 'open'
        self.assertEqual(open(f'{self.folder}/human/a-1.answer.txt').read(), 'use the work account\nplease')

    def test_refusals(self):
        self.assertEqual(self.answer('b-1', 'x'), 1)            # recorded as answered
        self.assertEqual(self.answer('zz-9', 'x'), 2)           # no such request
        self.assertEqual(self.answer('../x-1', 'x'), 2)
        self.assertEqual(self.answer('a-1', '   \n'), 1)        # empty
        self.assertEqual(self.answer('a-1', 'x' * (rq.ANSWER_LIMIT + 1)), 1)
        self.assertFalse(os.path.exists(f'{self.folder}/human/a-1.answer.txt'))
        with open(f'{self.folder}/finished_at', 'w') as handle:
            handle.write('2026-11-18T11:00:00Z\n')
        self.assertEqual(self.answer('a-1', 'late'), 1)         # the run is over
        self.assertIn('the run is over', self.err.getvalue())

    def test_a_request_for_the_person_is_refused_from_the_command_line_unless_by_person(self):
        """The default author of a command-line answer is the coordinator, and a request for the person (the one
        written without `for` reads as the person's too) is refused to it, with the reason; --by person is explicit.
        A convention against mistakes, not access control."""
        env = support.clean_environment()
        base = [sys.executable, '-m', 'pangoloop', 'requests', 'answer', 'fake-run', 'a-1', '--runs', self.home]
        done = subprocess.run(base + ['--text', 'go'], capture_output=True, text=True, env=env, cwd=support.ROOT)
        self.assertEqual(done.returncode, 1)
        self.assertIn('this request is for the person: a coordinator escalates or leaves it', done.stderr)
        self.assertFalse(os.path.exists(f'{self.folder}/human/a-1.answer.txt'))
        self.assertNotIn('answered_by', json.load(open(f'{self.folder}/human/a-1.json')))
        done = subprocess.run(base + ['--text', 'go', '--by', 'coordinator'], capture_output=True, text=True, env=env,
                              cwd=support.ROOT)
        self.assertEqual(done.returncode, 1, 'an explicit --by coordinator is refused too')
        done = subprocess.run(base + ['--text', 'go', '--by', 'person'], capture_output=True, text=True, env=env,
                              cwd=support.ROOT)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.load(open(f'{self.folder}/human/a-1.json'))['answered_by'], 'person')

    def test_a_request_for_the_coordinator_is_still_answered_by_default(self):
        info = dict(support.request_info('c'), **{'for': 'coordinator'})
        with open(f'{self.folder}/human/c-1.json', 'w') as handle:
            json.dump(info, handle)
        done = subprocess.run([sys.executable, '-m', 'pangoloop', 'requests', 'answer', 'fake-run', 'c-1', '--runs',
                               self.home, '--text', 'the config is /etc/app.conf'], capture_output=True, text=True,
                              env=support.clean_environment(), cwd=support.ROOT)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.load(open(f'{self.folder}/human/c-1.json'))['answered_by'], 'coordinator')

    def test_existing_answer_file_is_never_overwritten(self):
        with open(f'{self.folder}/human/a-1.answer.txt', 'w') as handle:
            handle.write('')
        self.assertEqual(self.answer('a-1', 'x', by='person'), 1)
        self.assertEqual(open(f'{self.folder}/human/a-1.answer.txt').read(), '')

    def test_abort_writes_the_line_the_engine_reads(self):
        self.assertEqual(self.answer('a-1', 'ABORT\nnot today', abort=True, by='person'), 0)
        self.assertEqual(open(f'{self.folder}/human/a-1.answer.txt').read().split('\n', 1)[0], 'ABORT')

    def test_command_line(self):
        env = support.clean_environment()
        base = [sys.executable, '-m', 'pangoloop', 'requests', 'answer', 'fake-run', 'a-1', '--runs', self.home]
        done = subprocess.run(base + ['--abort', '--reason', 'wrong plan', '--by', 'person'], capture_output=True, text=True, env=env, cwd=support.ROOT)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(open(f'{self.folder}/human/a-1.answer.txt').read(), 'ABORT\nwrong plan\n')
        done = subprocess.run(base + ['--text', 'again'], capture_output=True, text=True, env=env, cwd=support.ROOT)
        self.assertEqual(done.returncode, 1)
        done = subprocess.run(base[:-2] + ['--runs', self.home], capture_output=True, text=True, env=env, cwd=support.ROOT)
        self.assertEqual(done.returncode, 2, 'one of --text, --file, --abort is required')


class WithTheEngine(unittest.TestCase):
    """The engine's own reading side: it waits for the answer file that `requests answer` writes, continues the node,
    and ends the run on an ABORT written by `--abort`."""

    def engine(self, home, **env):
        for key in [k for k in os.environ if k.startswith('SG_')]:
            os.environ.pop(key, None)
        os.environ.update(SG_HUMAN='1', **env)
        spec = importlib.util.spec_from_file_location('graph_req', os.path.join(support.ROOT, 'pangoloop', 'graph.py'))
        sg = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(sg)
        self.addCleanup(lambda: [os.environ.pop(k, None) for k in [k for k in os.environ if k.startswith('SG_')]])
        sg.PILOT = f'{home}/pilot'
        sg.RUNS = f'{sg.PILOT}/runs'
        sg.START_GAP_SECONDS = 0
        sg.HUMAN_POLL_SECONDS = 0.05
        os.makedirs(f'{sg.PILOT}/runs')
        repo = f'{home}/repo'
        os.makedirs(repo)
        subprocess.run(['git', 'init', '-q', '-b', 'work'], cwd=repo, check=True)
        subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-q', '--allow-empty', '-m', 'b'],
                       cwd=repo, check=True)
        with open(f'{home}/plan.md', 'w') as handle:
            handle.write('# Plan\n\nAll nodes work in the same folder.\n\n## Nodes\n\n### a\n- label: A\n- category: deep\n'
                         '- role: build\n- depends_on: none\n- write_scope: x\n- TASK: t\n- DELIVERABLE: d\n- SCOPE: s\n'
                         '- VERIFY: v\n- STOP WHEN: w\n\n## Task statement\n\nnothing\n')
        calls = []

        class StubRun(sg.Run):
            def worker(self, node_id, category, prompt, cwd=None):
                calls.append(prompt)
                answer = 'done' if 'HUMAN>>>' in prompt else 'NEEDS HUMAN: which region?'
                return {'worker': f'{len(calls):02d}-{node_id}', 'node': node_id, 'category': category, 'model': 'stub',
                        'reported_model': None, 'started': 0, 'seconds': 0, 'exit': 0, 'limit_waits': 0, 'ok': True,
                        'answer': answer}

        run = StubRun(f'{home}/plan.md', repo, 'eng')
        sg.CURRENT = run
        return sg, run, calls

    def drive(self, run, **answer_args):
        def human():
            for _ in range(400):
                code, _text = capture(rq.cmd_wait, run.out, 'eng', 0.02, 0)
                if code == 0:
                    with contextlib.redirect_stdout(io.StringIO()):
                        self.assertEqual(rq.cmd_answer(run.out, 'a-1', **answer_args), 0)
                    return
        thread = threading.Thread(target=human, daemon=True)
        thread.start()
        return thread

    def test_answer_continues_the_node(self):
        home = support.temp_dir(self)
        sg, run, calls = self.engine(home)
        thread = self.drive(run, text='eu-north-1', by='person')
        self.assertEqual(run.execute(), 'verified')
        thread.join(5)
        self.assertIn('<<<HUMAN\neu-north-1\nHUMAN>>>', calls[1])
        self.assertEqual(rq.load_requests(run.out)[0]['state'], 'answered')

    def test_abort_stops_the_run(self):
        home = support.temp_dir(self)
        sg, run, calls = self.engine(home)
        thread = self.drive(run, text='ABORT\nnot today', abort=True, by='person')
        self.assertEqual(run.execute(), 'stopped_by_human')
        thread.join(5)
        self.assertEqual(len(calls), 1)


class ForADispatcher(unittest.TestCase):
    """December 3, 2026: a coordinator wait of 0 never passes a request on by time; a request nobody answered within
    human_wait_seconds stays open, takes an answer after the run stopped, and a resume carries the answer into the node."""

    def test_a_coordinator_wait_of_0_never_passes_the_request_to_the_person(self):
        flow = Flow(self, SG_HUMAN_OPEN='1')
        flow.sg.COORDINATOR_WAIT_SECONDS = 0   # the old reading of 0 was "pass it on at once"
        seen = {}

        def helper(run):
            path = Flow.wait_for_file(run)
            time.sleep(1.2)   # many times what the escalation test above waits (0.4 s) before it happens
            seen['later'] = helpers.read_json(path)
            self.assertEqual(rq.cmd_answer(run.out, 'a-1', 'use the blue one', err=io.StringIO()), 0)

        run, verdict = flow.play(QUESTION_C, helper)
        self.assertEqual(verdict, 'verified')
        self.assertEqual((seen['later']['for'], 'escalated_at' in seen['later']), ('coordinator', False))
        self.assertEqual(flow.opened, [], 'the person was never called')
        self.assertEqual(helpers.read_json(f'{run.out}/human/a-1.json')['answered_by'], 'coordinator')

    def scene(self, behavior, wait='1', env=None):
        s = Scene(self, helpers.node_text('a'), helpers.node_text('b', deps='a'),
                  env={'SG_HUMAN': '1', 'SG_HUMAN_WAIT_SECONDS': wait, 'PANGOLOOP_COORDINATOR_WAIT_SECONDS': '0', **(env or {})})
        s.behave(a=behavior)
        return s

    def test_the_wait_for_any_request_ends_the_run_but_leaves_it_open_and_it_can_be_answered_and_resumed(self):
        s = self.scene(['ask-coordinator', 'ok'])
        done = s.run('r1')
        self.assertEqual(done.code, 1, done.out + done.err)
        self.assertEqual(s.result('r1')['verdict'], 'no_answer_from_human')
        self.assertEqual(s.state('r1')['stop_reason'], 'no_answer_from_human')
        item = rq.load_requests(s.folder('r1'))[0]
        self.assertEqual((item['id'], item['for'], item['state']), ('a-1', 'coordinator', 'open'),
                         'the request stays open, and it was never passed on to the person')
        self.assertTrue(helpers.read_json(f"{s.folder('r1')}/human/a-1.json")['no_answer_at'])
        listed = rq.all_open_requests(s.runs)
        self.assertEqual([(row['run'], row['id'], row['run_live']) for row in listed], [('r1', 'a-1', False)])
        # answered while the run is not live
        err = io.StringIO()
        self.assertEqual(rq.cmd_answer(s.folder('r1'), 'a-1', 'use the blue one', err=err), 0, err.getvalue())
        self.assertEqual(open(f"{s.folder('r1')}/human/a-1.answer.txt").read(), 'use the blue one')
        # a second answer is still refused, and so is an answer to a verified run
        self.assertEqual(rq.cmd_answer(s.folder('r1'), 'a-1', 'again', err=io.StringIO()), 1)
        again = s.run('r1', '--resume', env={'SG_HUMAN_WAIT_SECONDS': '60'})
        s.assert_resumed_ok('r1', again, {})
        second = s.calls('a')[1]['prompt']
        self.assertIn('use the blue one', second, 'the node that asked continues with the answer')
        self.assertIn('Rulings made during this run', second)
        self.assertEqual([r['state'] for r in rq.load_requests(s.folder('r1'))], ['answered'])
        self.assertEqual(rq.open_requests(s.folder('r1')), [])
        self.assertEqual(rq.cmd_answer(s.folder('r1'), 'a-1', 'late', err=io.StringIO()), 1, 'the run is verified now')

    def test_the_wait_counts_for_a_request_to_the_person_too(self):
        s = self.scene(['ask', 'ok'])
        done = s.run('r1')
        self.assertEqual(done.code, 1, done.out + done.err)
        item = rq.load_requests(s.folder('r1'))[0]
        self.assertEqual((item['for'], item['state']), ('person', 'open'))
        self.assertEqual(rq.cmd_answer(s.folder('r1'), 'a-1', 'the second one', by='person', err=io.StringIO()), 0)
        s.assert_resumed_ok('r1', s.run('r1', '--resume', env={'SG_HUMAN_WAIT_SECONDS': '60'}), {})
        self.assertIn('the second one', s.calls('a')[1]['prompt'])

    def test_a_resume_while_it_is_unanswered_waits_again_with_the_timers_from_the_resume(self):
        s = self.scene(['ask-coordinator', 'ask-coordinator', 'ok'])
        self.assertEqual(s.run('r1').code, 1)
        began = time.time()
        second = s.run('r1', '--resume')
        self.assertEqual(second.code, 1, second.out + second.err)
        self.assertGreaterEqual(time.time() - began, 1.0, 'it waited human_wait_seconds again from the resume')
        states = {item['id']: item['state'] for item in rq.load_requests(s.folder('r1'))}
        self.assertEqual(states, {'a-1': 'superseded', 'a-2': 'open'}, 'the old request is closed, the node asked again')
        info = helpers.read_json(f"{s.folder('r1')}/human/a-2.json")
        self.assertEqual(info['for'], 'coordinator')
        waited = rq.seconds_since(info['asked_at'])
        self.assertIsNotNone(waited)
        self.assertEqual(s.result('r1')['verdict'], 'no_answer_from_human')
        self.assertEqual(len(s.state('r1')['segments']), 2)
        # answer the new one: the third resume goes on
        self.assertEqual(rq.cmd_answer(s.folder('r1'), 'a-2', 'the red one', err=io.StringIO()), 0)
        last = s.run('r1', '--resume', env={'SG_HUMAN_WAIT_SECONDS': '60'})
        s.assert_resumed_ok('r1', last, {})
        self.assertIn('the red one', s.calls('a')[2]['prompt'])


class ListAll(unittest.TestCase):
    def runs(self):
        home = support.temp_dir(self)
        runs = os.path.join(home, 'runs')
        os.makedirs(os.path.join(runs, '.slots'))
        support.make_run(runs, 'old', requests={
            'a-1': dict(support.request_info('a', 'which region?\nsecond line', 'open', '2026-11-18T10:05:00Z'), **{'for': 'coordinator'}),
            'a-2': support.request_info('a', 'answered one', 'answered', '2026-11-18T10:01:00Z')})
        with open(os.path.join(runs, 'old', 'human', 'a-2.answer.txt'), 'w') as handle:
            handle.write('yes')
        support.make_run(runs, 'mid', requests={'gate-1': support.request_info('gate', 'run it', 'open', '2026-11-18T09:00:00Z')})
        support.make_run(runs, 'new', requests={'b-1': dict(support.request_info('b', 'deploy?', 'open', '2026-11-19T08:00:00Z'),
                                                            **{'for': 'person'})}, over=True)
        support.make_run(runs, 'quiet')
        return runs

    def test_the_open_requests_of_every_run_oldest_first(self):
        runs = self.runs()
        items = rq.all_open_requests(runs)
        self.assertEqual([(i['run'], i['id']) for i in items], [('mid', 'gate-1'), ('old', 'a-1'), ('new', 'b-1')])
        first = items[1]
        self.assertEqual((first['node'], first['worker'], first['for'], first['question'], first['asked_at']),
                         ('a', '01-a', 'coordinator', 'which region?\nsecond line', '2026-11-18T10:05:00Z'))
        self.assertGreater(first['waited_seconds'], 86400, 'seconds since it was asked')
        self.assertEqual(items[0]['for'], 'person', 'a request written without `for` is the person\'s')
        self.assertFalse(any(i['run'] == '.slots' for i in items))

    def test_the_command_line_text_and_json(self):
        runs = self.runs()
        env = support.clean_environment(PANGOLOOP_RUNS=runs)
        done = subprocess.run([sys.executable, '-m', 'pangoloop', 'requests', 'list', '--all', '--json'], capture_output=True, text=True,
                              env=env, cwd=support.ROOT, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        rows = [json.loads(line) for line in done.stdout.splitlines()]
        self.assertEqual([(r['run'], r['id']) for r in rows], [('mid', 'gate-1'), ('old', 'a-1'), ('new', 'b-1')])
        self.assertEqual(sorted(rows[0]), ['asked_at', 'for', 'id', 'node', 'question', 'run', 'run_live', 'waited_seconds', 'worker'])
        text = subprocess.run([sys.executable, '-m', 'pangoloop', 'requests', 'list', '--all'], capture_output=True, text=True, env=env,
                              cwd=support.ROOT, timeout=60)
        self.assertEqual(text.returncode, 0)
        self.assertEqual(len(text.stdout.splitlines()), 3)
        self.assertRegex(text.stdout.splitlines()[0], r'^mid\s+gate-1\s+gate\s+person\s+2026-11-18T09:00:00Z\s+waited \d+')
        empty = os.path.join(support.temp_dir(self), 'none')
        done = subprocess.run([sys.executable, '-m', 'pangoloop', 'requests', 'list', '--all', '--json'], capture_output=True, text=True,
                              env=support.clean_environment(PANGOLOOP_RUNS=empty), cwd=support.ROOT, timeout=60)
        self.assertEqual((done.returncode, done.stdout), (0, ''))
        for args in (['list', 'old', '--all'], ['list'], ['wait']):
            bad = subprocess.run([sys.executable, '-m', 'pangoloop', 'requests', *args], capture_output=True, text=True, env=env,
                                 cwd=support.ROOT, timeout=60)
            self.assertEqual(bad.returncode, 2, args)


class Showing(unittest.TestCase):
    """`requests show <run> <id>`: one request in full, as text and as JSON; `list` says that it cut a text."""

    LONG = 'which region?\nsecond line of the question\nthird line with details'

    def folder(self):
        runs = os.path.join(support.temp_dir(self), 'runs')
        os.makedirs(runs)
        info = support.request_info('a', self.LONG, 'open', '2026-11-18T10:05:00Z')
        info.update({'for': 'coordinator', 'escalated_at': '2026-11-18T10:20:00Z', 'escalation_note': 'no coordinator answered in 15 minutes'})
        answered = support.request_info('a', 'one line only', 'answered', '2026-11-18T10:30:00Z')
        answered.update({'for': 'person', 'answered_at': '2026-11-18T10:31:00Z', 'answered_by': 'person'})
        folder = support.make_run(runs, 'r1', requests={'a-1': info, 'a-2': answered})
        with open(os.path.join(folder, 'human', 'a-2.answer.txt'), 'w') as handle:
            handle.write('the second one\nand why\n')
        return runs, folder

    def test_the_whole_request_with_its_state_and_no_answer(self):
        runs, folder = self.folder()
        out, err = io.StringIO(), io.StringIO()
        self.assertEqual(rq.cmd_show(folder, 'a-1', out=out, err=err), 0, err.getvalue())
        text = out.getvalue()
        self.assertIn('request a-1: node a', text)
        self.assertIn('asked 2026-11-18T10:05:00Z', text)
        self.assertIn('state open', text)
        self.assertIn(self.LONG, text, 'the whole text, every line')
        self.assertIn('no answer yet', text)
        self.assertIn('passed to the person at 2026-11-18T10:20:00Z: no coordinator answered in 15 minutes', text)

    def test_the_answer_with_its_time(self):
        runs, folder = self.folder()
        out = io.StringIO()
        self.assertEqual(rq.cmd_show(folder, 'a-2', out=out), 0)
        text = out.getvalue()
        self.assertIn('state answered', text)
        self.assertIn('--- answer by the person, 2026-11-18T10:31:00Z ---\nthe second one\nand why', text)
        self.assertNotIn('no answer yet', text)

    def test_json_is_the_list_object_and_the_rest(self):
        runs, folder = self.folder()
        out = io.StringIO()
        self.assertEqual(rq.cmd_show(folder, 'a-1', out=out, as_json=True), 0)
        data = json.loads(out.getvalue())
        listed = json.loads(next(line for line in self.listing(folder, True)[0].splitlines() if '"a-1"' in line))
        self.assertEqual({key: data[key] for key in listed}, listed, 'every field of `list --json`, the same')
        self.assertEqual((data['question'], data['answer'], data['for'], data['no_answer_at']), (self.LONG, None, 'coordinator', None))
        self.assertEqual(data['escalation_note'], 'no coordinator answered in 15 minutes')
        out = io.StringIO()
        self.assertEqual(rq.cmd_show(folder, 'a-2', out=out, as_json=True), 0)
        data = json.loads(out.getvalue())
        self.assertEqual((data['answer'].strip(), data['answered_at'], data['answered_by']),
                         ('the second one\nand why', '2026-11-18T10:31:00Z', 'person'))

    def listing(self, folder, as_json=False):
        """What the list prints, and what it says on stderr."""
        out, hint = io.StringIO(), io.StringIO()
        with contextlib.redirect_stderr(hint):
            self.assertEqual(rq.cmd_list(folder, out=out, as_json=as_json), 0)
        return out.getvalue(), hint.getvalue()

    def test_list_keeps_its_shape_and_names_show_when_a_text_was_cut(self):
        runs, folder = self.folder()
        text, hint = self.listing(folder)
        lines = text.splitlines()
        self.assertTrue(lines[0].startswith('a-1'), lines)
        self.assertTrue(lines[0].endswith('which region?'), 'the first line of the text, as before')
        self.assertEqual(lines[1].split()[0], 'a-2')
        self.assertEqual(len(lines), 2, 'one line for a request and nothing else on stdout')
        self.assertIn('pangoloop requests show r1 <id>', hint, 'the hint is on stderr')
        short = self.listing(support.make_run(runs, 'r2', requests={'a-1': support.request_info('a', 'short')}))
        self.assertNotIn('requests show', short[0] + short[1], 'no text was cut: no hint')
        as_json = self.listing(folder, True)
        self.assertNotIn('requests show', as_json[0] + as_json[1], 'the JSON form has no such line')

    def test_the_command_line_and_its_refusals(self):
        runs, folder = self.folder()
        env = support.clean_environment(PANGOLOOP_RUNS=runs)

        def command(*args):
            done = subprocess.run([sys.executable, '-m', 'pangoloop', 'requests', *args], capture_output=True, text=True, env=env,
                                  cwd=support.ROOT, timeout=60)
            return done.returncode, done.stdout, done.stderr

        code, out, err = command('show', 'r1', 'a-1')
        self.assertEqual(code, 0, err)
        self.assertIn(self.LONG, out)
        code, out, err = command('show', 'r1', 'a-2', '--json')
        self.assertEqual((code, json.loads(out)['id']), (0, 'a-2'))
        code, out, err = command('show', 'r1', 'a-9')
        self.assertEqual(code, 2)
        self.assertIn('no request a-9 in this run (requests: a-1, a-2)', err)
        self.assertEqual(command('show', 'r1')[0], 2, 'the id is required')
        self.assertEqual(command('show', 'nonesuch', 'a-1')[0], 2)
        code, out, err = command('--help')
        self.assertIn('show', out)
        self.assertIn('requests show', out + err + command('show', '--help')[1])


def setUpModule():
    support.quiet_resource_warnings()


if __name__ == '__main__':
    unittest.main()
