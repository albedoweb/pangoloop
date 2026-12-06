"""The queue of tasks (`pangoloop queue ...`): tasks kept in event files, the dispatcher that moves them through reading, sealing, running
and merging with up to N isolated runs side by side, the commands of the main agent, and the two tables in the record of runs.

Every scenario is a project of its own with the stand-in model (tests/task_stub.py; a run takes about 20 s). The dispatcher is driven tick
by tick (`queue serve --once`) and the tests wait for facts, never for a time; the scenarios that need a dispatcher that keeps going or is
killed start `queue serve` as a process. All scenarios start together in setUpModule, and each test reads the facts of its scenario.

A task of the toy repository is "plain" here: its work is a file `<folder>/work.txt` that the stand-in writes into the first folder of the
write scope, and its hidden test asks for that file, so that plain tasks with different scopes never touch one another's files and can
run side by side. The tokenizer task of tests/test_task_stages.py is the one with real hidden tests and a repair round."""
import concurrent.futures
import json
import os
import signal
import sqlite3
import shutil
import subprocess
import sys
import tempfile
import time
import types
import unittest

import project_helpers as h
import support
import test_task_stages as ts

STANDIN = os.path.join(support.ROOT, 'tests', 'queue_standin.py')
LIMIT = 300   # seconds a scenario may wait for one fact (a whole-suite run is loaded; a long limit costs nothing when all goes well); when it gives up it prints the events of the tasks that did not get there


def plain_task(name, revision=1, folder=None, depends='[]', header='', scope=None):
    folder = folder or f'src/{name}/'
    return (f'---\nid: {name}\nrevision: {revision}\ntype: code\ntitle: Make the work of {name} exist\n'
            f'write_scope: [{", ".join(scope or [folder])}]\ndepends_on: {depends}\n{header}---\n\n'
            f'## Goal\nThe work of {name} exists.\n\n## Acceptance criteria\n1. The file {folder}work.txt exists.\n\n'
            '## Constraints\nChange only the write scope.\n')


def plain_hidden(folder):
    return ("import os\nimport unittest\n\nROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '..')\n\n\n"
            "class Hidden(unittest.TestCase):\n    def test_criterion_1_work_exists(self):\n"
            f"        self.assertTrue(os.path.exists(os.path.join(ROOT, '{folder}work.txt')))\n")


WRONG_HIDDEN = ("import unittest\n\n\nclass Wrong(unittest.TestCase):\n    def test_criterion_9_impossible(self):\n"
                "        self.assertEqual(1, 2)\n")
WORK = lambda folder: {'write': {f'{folder}work.txt': 'made by the stand-in\n'}}   # noqa: E731
SAY_RETURN = {'say': 'VERDICT: RETURN'}


class QScene(ts.Scene):
    """A project with a `[queue]` table, and the commands of the queue as a person's tool would call them."""

    def __init__(self, test, queue_toml='', toml=None, identity=True):
        super().__init__(test, toml=toml or ts.TOML + '\n[queue]\n' + queue_toml)
        self.env['SG_MAX_FIX_ROUNDS'] = '1'
        if identity:
            self.git('config', 'user.name', 'Owner One')
            self.git('config', 'user.email', 'owner@example.test')
        self.queue_dir = os.path.join(self.folder, '.pangoloop', 'queue')
        self.polls = 0
        self.last = None

    def q(self, *args, timeout=900):
        return h.pangoloop('queue', *args, cwd=self.folder, env=self.env, timeout=timeout)

    def ok(self, *args):
        done = self.q(*args)
        assert done.returncode == 0, f'queue {" ".join(args)}: exit {done.returncode}\n{done.stdout}\n{done.stderr}'
        return done

    def tick(self):
        return self.ok('serve', '--once')

    def st(self):
        return json.loads(self.ok('status', '--json').stdout)

    def full(self):
        """`queue status --json --full`: the document of the page."""
        return json.loads(self.ok('status', '--json', '--full').stdout)

    def api_queue(self, path='/api/queue'):
        """The answer of the page server to a GET (the server is started on a port the system chooses and ended again)."""
        view = subprocess.Popen([sys.executable, '-m', 'pangoloop', 'view', '--port', '0'], cwd=self.folder, env=self.env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            address = view.stdout.readline().strip()
            assert address.startswith('http://127.0.0.1:'), address
            code, body = h.fetch(address.rstrip('/') + path)
            return code, json.loads(body)
        finally:
            view.terminate()
            view.communicate(timeout=60)

    def tasks(self):
        return {item['id']: item for item in self.st()['tasks']}

    def asks(self):
        return json.loads(self.ok('asks', '--json').stdout)['asks']

    def events(self, name):
        with open(os.path.join(self.queue_dir, 'tasks', name, 'events.jsonl')) as handle:
            return [json.loads(line) for line in handle if line.strip()]

    def states_of(self, name, revision=None):
        return [e['state'] for e in self.events(name) if e['state'] and (revision is None or e['revision'] == revision)]

    def submit(self, text, name=None):
        found = [line for line in text.splitlines() if line.startswith(('id: ', 'revision: '))]
        path = self.write_task(name or '-'.join(line.split(': ')[1] for line in found) + '.md', text)
        return self.q('submit', path)

    def preseal(self, text, files):
        """The sealed set of a task, made without a run (`task seal --from`): `files` is {name: text} under the hidden folder."""
        task_file = self.write_task('preseal-' + str(abs(hash(text))) + '.md', text)
        material = os.path.join(self.home, 'material-' + str(abs(hash(text))))
        os.makedirs(material)
        for name, body in files.items():
            with open(os.path.join(material, name), 'w') as handle:
                handle.write(body)
        done = self.task('seal', task_file, '--from', material, '--no-baseline')
        assert done.returncode == 0, done.stdout + done.stderr

    def until(self, check, what, seconds=LIMIT, ticks=True):
        """Ticks and looks at the status until `check(tasks)` gives a true value; that value."""
        end = time.time() + seconds
        last = None
        while time.time() < end:
            if ticks:
                self.tick()
            last = self.st()
            self.polls += 1
            self.last = last
            tasks = {item['id']: item for item in last['tasks']}
            if check(tasks):
                return tasks
            time.sleep(0.4)
        raise AssertionError(f'{what}: not reached in {seconds} s\n' + self.dump(last))

    def dump(self, last):
        """The state of every task and the events of those that are not over, for a message that says why a wait gave up."""
        out = []
        for item in (last or {}).get('tasks', []):
            out.append(f'{item["id"]} r{item["revision"]}: {item["state"]}; waits for {item["waits_for"]}')
            if item['state'] not in ('verified', 'done'):
                for event in self.events(item['id'])[-12:]:
                    out.append(f'    {event["state"] or "-":<9} {event["who"]:<11} {str(event["why"])[:300]}')
        return '\n'.join(out)

    def serve(self, *args, tick='1'):
        return subprocess.Popen([sys.executable, '-m', 'pangoloop', 'queue', 'serve', '--tick', tick, *args], cwd=self.folder, env=self.env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def run_names(self):
        return sorted(name for name in os.listdir(self.runs) if not name.startswith('.') and os.path.isdir(os.path.join(self.runs, name)))

    def runs_status(self):
        done = self.pangoloop('status', '--json')
        assert done.returncode == 0, done.stderr
        return json.loads(done.stdout)['runs']

    def query(self, sql):
        done = self.pangoloop('db', 'query', sql, '--json')
        assert done.returncode == 0, done.stdout + done.stderr
        return json.loads(done.stdout)

    def tokenizer_task(self, revision=1):
        return ts.code_task(revision=revision)


MODULE = ts.Hold(unittest.addModuleCleanup)
SCENARIOS: dict = {}
FUTURES: dict = {}
POOL: list = []


def scenario(function):
    SCENARIOS[function.__name__] = function
    return function


def got(name):
    if name not in FUTURES:
        FUTURES[name] = POOL[0].submit(SCENARIOS[name])
    return FUTURES[name].result()


def setUpModule():
    support.quiet_resource_warnings()
    POOL.append(concurrent.futures.ThreadPoolExecutor(max_workers=int(os.environ.get('QUEUE_TESTS_WORKERS', '7'))))
    if not os.environ.get('QUEUE_TESTS_LAZY'):
        for name in SCENARIOS:
            FUTURES[name] = POOL[0].submit(SCENARIOS[name])


def tearDownModule():
    POOL[0].shutdown(wait=True)
    POOL.clear()
    FUTURES.clear()


def facts(**kw):
    return types.SimpleNamespace(**kw)


def max_overlap(runs):
    """The most runs that were live at once, from the recorded start and end times (a run is live from its start up to its end)."""
    moments = []
    for run in runs:
        if run['started']:
            moments.append((run['started'], 1))
            moments.append((run['ended'] or '9999', -1))
    live = peak = 0
    for _, step in sorted(moments, key=lambda item: (item[0], item[1])):   # an end before a start of the same second
        live += step
        peak = max(peak, live)
    return peak


# ------------------------------------------------------------------------------------------------------------------------ scenarios

@scenario
def main_flow():
    """Three tasks from `submit` to verified: a reader returns the first (submitted again as revision 2); the second has a hidden test that
    fails first and passes after a repair round (a real seal run); the third runs beside them. In the middle the dispatcher is killed."""
    s = QScene(MODULE, 'read = true\ntick_seconds = 1\ndefault_budget_usd = 1.5\ndefault_limit_minutes = 30\n')
    f = facts(s=s)
    s.script({'contains:/tasks/alpha/r1.md': [SAY_RETURN], 'contains:/tasks/gamma/r1.md': [{'sleep': 10}],
              'contains:/tasks/alpha/r2.md': [{'sleep': 10}],   # alpha's run stays live long enough to be seen running and killed
              'seal-tokenizer-fix-r1:hidden-tests': [{'write': {'tests/hidden/test_hidden.py': ts.HIDDEN_TESTS}}],
              'task-tokenizer-fix-r1:visible-tests': [{'write': {'tests/index/test_visible.py': ts.VISIBLE}}],
              'task-tokenizer-fix-r1:work': [{'write': {'src/index/text/tok.py': ts.TOKENIZER['bad']}}],
              'task-tokenizer-fix-r1:hidden-fix1': [{'write': {'src/index/text/tok.py': ts.TOKENIZER['good']}}]})
    s.preseal(plain_task('alpha', 2), {'test_hidden.py': plain_hidden('src/alpha/')})
    s.preseal(plain_task('gamma'), {'test_hidden.py': plain_hidden('src/gamma/')})
    f.refused = {'unknown dependency': s.submit(plain_task('delta', depends='[nobody]')),
                 'not a task': s.q('submit', os.path.join(s.home, 'missing.md'))}
    first = [s.submit(plain_task('alpha', 1)), s.submit(s.tokenizer_task()), s.submit(plain_task('gamma'))]
    f.submitted = [item.stdout for item in first]
    f.again = [s.submit(plain_task('gamma'), 'gamma-again.md'), s.submit(s.tokenizer_task(), 'tokenizer-again.md')]
    began = time.time()
    f.first_tick = s.tick()
    f.first_tick_seconds = time.time() - began
    f.read_started = {name: [e for e in s.events(name) if 'read_pid' in e['facts'] and e['facts']['read_pid']] for name in ('alpha', 'tokenizer-fix', 'gamma')}
    f.states_after_first_tick = {name: item['state'] for name, item in s.tasks().items()}
    f.after_first_tick = s.until(lambda t: t['alpha']['state'] == 'returned', 'alpha returned by its reader')
    f.alpha1 = s.submit(plain_task('alpha', 1), 'alpha-again.md')
    f.alpha2 = s.submit(plain_task('alpha', 2))
    f.depends = s.st()
    server = s.serve()
    f.second = None
    f.at_kill = s.until(lambda t: t['alpha']['state'] == 'running' and t['gamma']['state'] in ('running', 'verified'), 'alpha running',
                        ticks=False)
    f.second = s.q('serve', '--once')
    f.folders_at_kill = s.run_names()
    server.send_signal(signal.SIGKILL)
    f.killed = server.wait()
    f.server_out = server.stdout.read()
    f.second_server = s.serve()
    f.verified = s.until(lambda t: all(t[name]['state'] == 'verified' for name in ('alpha', 'tokenizer-fix', 'gamma')), 'all verified',
                         ticks=False)
    f.refused_while_running = s.q('serve', '--once')
    f.drain = s.ok('drain')
    f.second_server.wait(timeout=600)
    f.drained = (f.second_server.returncode, f.second_server.stdout.read())
    f.folders = s.run_names()
    f.events = {name: s.events(name) for name in ('alpha', 'tokenizer-fix', 'gamma')}
    f.reports = {name: s.report(name) for name in ('task-alpha-r2', 'task-tokenizer-fix-r1', 'task-gamma-r1')}
    f.branches = s.git('branch', '--list', 'task/*')
    f.tasks_table = s.query('SELECT id, revision, state, outcome, attempts, result_commit, sealed_key FROM tasks ORDER BY id, revision')
    f.events_table = s.query('SELECT id, revision, seq, state, who FROM task_events ORDER BY id, revision, seq')
    f.v_tasks = s.query('SELECT id, revision, runs, sessions, cost_usd, cost_seal_usd, cost_run_usd, repair_rounds FROM v_tasks ORDER BY id, revision')
    database = os.path.join(s.runs, 'pangoloop.db')
    with sqlite3.connect(database) as conn:
        conn.execute('DELETE FROM tasks')
        conn.execute('DELETE FROM task_events')
    f.emptied = s.query('SELECT COUNT(*) AS n FROM tasks')
    f.sync = s.pangoloop('db', 'sync')
    f.rebuilt = s.query('SELECT id, revision, state FROM tasks ORDER BY id, revision')
    f.rebuilt_events = s.query('SELECT COUNT(*) AS n FROM task_events')
    f.ledger = json.loads(s.ok('ledger', '--json').stdout)
    f.ledger_text = s.ok('ledger').stdout
    f.seal_state = s.key_state('tokenizer-fix-r1')
    f.head = s.head()
    f.full = s.full()
    f.plain_json = s.st()
    return f


@scenario
def overlap_and_depends():
    """Two tasks whose scopes overlap never run together, and a task that depends on another waits for it; `status` says what each waits for."""
    s = QScene(MODULE, 'read = false\n')
    f = facts(s=s)
    texts = {'over1': plain_task('over1', folder='src/over/'), 'over2': plain_task('over2', folder='src/over/sub/'),
             'zed': plain_task('zed', depends='[over1]')}
    for name, text in texts.items():
        folder = {'over1': 'src/over/', 'over2': 'src/over/sub/', 'zed': 'src/zed/'}[name]
        s.preseal(text, {'test_hidden.py': plain_hidden(folder)})
    for text in texts.values():
        s.submit(text)
    f.first = s.until(lambda t: t['over1']['state'] == 'running', 'over1 running')
    f.early = s.st()
    f.early_full = s.full()
    f.verified = s.until(lambda t: t['over1']['state'] == 'verified' and t['zed']['state'] in ('running', 'verified'), 'zed started')
    f.mid = s.st()
    f.zed_before_done = s.events('zed')
    f.done = s.ok('done', 'over1')
    f.done_at = time.time()
    f.end = s.until(lambda t: t['over1']['state'] == 'done' and all(t[name]['state'] == 'verified' for name in ('over2', 'zed')), 'all verified')
    f.events = {name: s.events(name) for name in texts}
    f.not_in_progress = s.q('done', 'zed')
    return f


@scenario
def places():
    """max_running = 2 with four tasks: never more than two live runs."""
    s = QScene(MODULE, 'read = false\nmax_running = 2\n')
    f = facts(s=s, peak_status=0, peak_runs=0)
    names = ['p1', 'p2', 'p3', 'p4']
    for name in names:
        s.preseal(plain_task(name), {'test_hidden.py': plain_hidden(f'src/{name}/')})
        s.submit(plain_task(name))

    def watch(tasks):
        f.peak_status = max(f.peak_status, sum(1 for item in tasks.values() if item['state'] == 'running'))
        f.peak_runs = max(f.peak_runs, sum(1 for run in s.runs_status() if run['state'] == 'running'))
        return all(tasks[name]['state'] == 'verified' for name in names)
    f.end = s.until(watch, 'four verified')
    f.recorded_peak = max_overlap(s.runs_status())
    f.runs = [run for run in s.runs_status() if run['name'].startswith('task-')]
    f.waits = None
    h.write_plan(s.folder, 'checks.md', h.SCRIPT_PLAN)   # a run of the project that belongs to no task
    f.plain = s.pangoloop('run', 'checks', '--name', 'plainrun')
    f.full = s.full()
    return f


@scenario
def waiting():
    """A request left unanswered past the limit: the task waits, its place goes to another task, and `queue answer` resumes it."""
    s = QScene(MODULE, 'read = false\nmax_running = 1\nask_wait_hours = 0.0006\n')
    f = facts(s=s)
    for name in ('asker', 'other'):
        s.preseal(plain_task(name), {'test_hidden.py': plain_hidden(f'src/{name}/')})
    s.script({'task-asker-r1:work': [{'say': 'NEEDS HUMAN: which spelling do we keep?'}, WORK('src/asker/')]})
    s.submit(plain_task('asker'))
    s.submit(plain_task('other'))
    f.running = s.until(lambda t: t['asker']['state'] == 'running', 'asker running')
    f.blocked = s.st()
    f.waiting = s.until(lambda t: t['asker']['state'] == 'waiting', 'asker waiting')
    f.waiting_full = s.full()
    f.other = s.until(lambda t: t['other']['state'] in ('running', 'verified'), 'other started while asker waits')
    f.other_done = s.until(lambda t: t['other']['state'] == 'verified', 'other verified')
    f.asks = s.asks()
    ask = next(item for item in f.asks if item['kind'] == 'request')
    f.ask_id = ask['id']
    f.not_person = s.q('answer', ask['id'], '--text', 'keep the old one')
    f.not_frozen = s.q('answer', ask['id'], '--by', 'person', '--text', 'keep the old one', '--unfreeze', 'no/such/file.txt')
    f.state_after_refusals = s.tasks()['asker']['state']
    f.answer = s.q('answer', ask['id'], '--by', 'person', '--text', 'keep the old one', '--unfreeze', 'src/asker/visible-tests.txt')
    f.resumed = s.st()
    f.end = s.until(lambda t: t['asker']['state'] == 'verified', 'asker verified')
    f.events = s.events('asker')
    answer_file = os.path.join(s.run_folder('task-asker-r1'), 'human', ask['id'].split(':')[1] + '.answer.txt')
    with open(answer_file) as handle:
        f.answer_text = handle.read()
    f.runs = [run for run in s.runs_status() if run['name'].startswith('task-')]
    return f


@scenario
def failures():
    """A failed task names the node and the end of the output; `rule --drop-test`, `rule --retry` and `return` judge it; `asks` shows a run's
    request and the dispatcher's asks together."""
    s = QScene(MODULE, 'read = false\nmax_running = 4\n')
    f = facts(s=s)
    s.preseal(plain_task('f1'), {'test_hidden.py': plain_hidden('src/f1/'), 'test_wrong.py': WRONG_HIDDEN})
    for name in ('f2', 'g'):
        s.preseal(plain_task(name), {'test_hidden.py': plain_hidden(f'src/{name}/')})
    s.preseal(plain_task('f3'), {'test_hidden.py': plain_hidden('src/f3/')})
    s.preseal(plain_task('f3', 2), {'test_hidden.py': plain_hidden('src/f3/')})
    nothing = {'task-f2-r1:work': ['nothing'], 'task-f2-r1:hidden-fix1': ['nothing'],
               'task-f3-r1:work': ['nothing'], 'task-f3-r1:hidden-fix1': ['nothing'],
               'task-g-r1:work': [{'say': 'NEEDS HUMAN: should the file be called work.txt?'}, WORK('src/g/')]}
    s.script(nothing)
    for name in ('f1', 'f2', 'f3', 'g'):
        s.submit(plain_task(name))
    f.together = s.until(lambda t: all(t[name]['state'] == 'failed' for name in ('f1', 'f2', 'f3'))
                         and any(a['kind'] == 'request' for a in s.asks()), 'three failed and a request open')
    f.asks = s.asks()
    f.together_full = s.full()
    f.status_text = s.ok('status').stdout
    f.f1_events = s.events('f1')
    f.f2_events = s.events('f2')
    f.not_failed = s.q('rule', 'g', '--retry')
    f.no_reason = s.q('rule', 'f1', '--drop-test', 'tests/hidden/test_hidden.py')
    f.no_such_file = s.q('rule', 'f1', '--drop-test', 'tests/hidden/nothing.py', '--reason', 'there is none')
    f.drop = s.q('rule', 'f1', '--drop-test', 'tests/hidden/test_wrong.py', '--reason', 'it asserts that 1 equals 2')
    assert f.drop.returncode == 0, f'rule --drop-test: exit {f.drop.returncode}\n{f.drop.stdout}{f.drop.stderr}\n{s.dump(s.st())}'
    f.judged = s.q('answer', 'f2:failed', '--text', 'a flaky start, will retry')
    f.asks_after_judging = [a['id'] for a in s.asks()]
    f.retry = s.q('rule', 'f2', '--retry', '--reason', 'try it again')
    f.returned = s.q('return', 'f3', '--reason', 'the approach is wrong; the task is rewritten')
    f.return_without_reason = s.q('return', 'g')
    g_request = next(a['id'] for a in s.asks() if a['kind'] == 'request')
    f.g_answer = s.q('answer', g_request, '--by', 'person', '--text', 'yes, work.txt')
    f.f3_again = s.submit(plain_task('f3', 2))
    f.resubmit_old = s.submit(plain_task('f3', 1), 'f3-old.md')
    f.end = s.until(lambda t: all(t[name]['state'] == 'verified' for name in ('f1', 'f2', 'g', 'f3')), 'all verified')
    f.events = {name: s.events(name) for name in ('f1', 'f2', 'f3', 'g')}
    f.f1_branch = s.git('rev-parse', 'task/f1-r1')
    f.f1_tree = s.git('ls-tree', '-r', '--name-only', 'task/f1-r1')
    f.f1_count = s.git('rev-list', '--count', f'{s.base}..task/f1-r1')
    f.dropped = s.manifest('f1-r1').get('dropped')
    f.runs = s.run_names()
    f.f2_labels = s.report('task-f2-r1-a2')['labels']
    f.ledger = json.loads(s.ok('ledger', '--json').stdout)
    f.end_full = s.full()
    return f


def write_request(s, run, number, state='open', answer=None):
    """A request file of a run, as the engine writes it (and, with `answer`, the answer file beside it)."""
    folder = os.path.join(s.run_folder(run), 'human')
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, f'work-{number}.json'), 'w') as handle:
        json.dump({'node': 'work', 'worker': f'work-{number}', 'asked_at': '2026-12-05T10:00:00Z', 'request': 'a question left by hand',
                   'state': state, 'for': 'coordinator'}, handle)
    if answer is not None:
        with open(os.path.join(folder, f'work-{number}.answer.txt'), 'w') as handle:
            handle.write(answer)


def request_asks(s):
    return sorted(item['id'] for item in s.asks() if item['kind'] == 'request')


@scenario
def ended_requests():
    """A task that is returned or cancelled while its run waits for an answer: the request is closed and is no ask, and `asks --wait` does
    not return for it. `rule --retry` closes the requests of the run it leaves behind. A request of a run of an older revision, or written
    into a run of an ended task by hand, is no ask either."""
    s = QScene(MODULE, 'read = false\nmax_running = 4\n')
    f = facts(s=s)
    for name in ('e1', 'e2', 'e4', 'e5'):
        s.preseal(plain_task(name), {'test_hidden.py': plain_hidden(f'src/{name}/')})
    s.preseal(plain_task('e5', 2), {'test_hidden.py': plain_hidden('src/e5/')})
    ask = {'say': 'NEEDS HUMAN: which spelling should the file have?'}
    s.script({'task-e1-r1:work': [ask, WORK('src/e1/')], 'task-e2-r1:work': [ask, WORK('src/e2/')],
              'task-e4-r1:work': ['nothing'], 'task-e4-r1:hidden-fix1': ['nothing'],
              'task-e5-r1:work': ['nothing'], 'task-e5-r1:hidden-fix1': ['nothing']})
    for name in ('e1', 'e2'):
        s.submit(plain_task(name))
    s.until(lambda t: len(request_asks(s)) == 2, 'two requests open')
    f.before = request_asks(s)
    f.wait_before = s.q('asks', '--wait', '--timeout', '20', '--poll', '0.5', '--json')
    f.returned = s.q('return', 'e1', '--reason', 'the approach is wrong')
    f.after_return = request_asks(s)
    f.cancelled = s.q('cancel', 'e2')
    f.after_cancel = request_asks(s)
    f.wait_after = s.q('asks', '--wait', '--timeout', '3', '--poll', '0.5', '--json')
    f.status_after = s.ok('status').stdout
    f.status_json_after = [a['id'] for a in s.st()['asks'] if a['kind'] == 'request']
    f.full_after = [a['id'] for a in s.full()['asks'] if a['kind'] == 'request']
    f.files = {name: h.read_json(os.path.join(s.run_folder(f'task-{name}-r1'), 'human', 'work-1.json')) for name in ('e1', 'e2')}
    f.list_e1 = h.pangoloop('requests', 'list', 'task-e1-r1', '--json', cwd=s.folder, env=s.env)
    # a request written into the run of an ended task is no ask, whatever the file says
    write_request(s, 'task-e1-r1', 7)
    f.after_hand_written = request_asks(s)
    f.wait_hand_written = s.q('asks', '--wait', '--timeout', '3', '--poll', '0.5', '--json')
    # a failed task: two requests in its run, one answered; `rule --retry` closes the open one only
    s.submit(plain_task('e4'))
    s.until(lambda t: t['e4']['state'] == 'failed', 'e4 failed')
    write_request(s, 'task-e4-r1', 3)
    write_request(s, 'task-e4-r1', 4, answer='the answer\n')
    f.e4_before = request_asks(s)
    f.e4_retry = s.q('rule', 'e4', '--retry', '--reason', 'try it again')
    f.e4_files = {number: h.read_json(os.path.join(s.run_folder('task-e4-r1'), 'human', f'work-{number}.json')) for number in (3, 4)}
    # a failed task whose request is not closed by any command: its higher revision is submitted over it
    s.submit(plain_task('e5'))
    s.until(lambda t: t['e5']['state'] == 'failed', 'e5 failed')
    write_request(s, 'task-e5-r1', 5)
    f.e5_before = request_asks(s)
    f.e5_returned = s.q('return', 'e5', '--reason', 'rewritten')
    write_request(s, 'task-e5-r1', 6)   # the old revision's run gets another open request after it was returned
    s.script({})
    s.submit(plain_task('e5', 2))
    s.until(lambda t: t['e5']['state'] == 'verified', 'e5 revision 2 verified')
    f.e5_after = request_asks(s)
    f.e5_full = [a['id'] for a in s.full()['asks'] if a['kind'] == 'request']
    f.events = {name: s.events(name) for name in ('e1', 'e2')}
    return f


@scenario
def controls():
    """cancel and return stop a live run; hold, release, pause, unpause and drain."""
    s = QScene(MODULE, 'read = false\nmax_running = 3\n')
    f = facts(s=s)
    names = ['c1', 'c2', 'c3', 'c4', 'c5', 'c6']
    for name in names:
        s.preseal(plain_task(name), {'test_hidden.py': plain_hidden(f'src/{name}/')})
    s.preseal(plain_task('c2', 2), {'test_hidden.py': plain_hidden('src/c2/')})
    for name in ('c1', 'c2', 'c3'):
        s.submit(plain_task(name))
    f.hold = s.ok('hold', 'c3')
    f.running = s.until(lambda t: t['c1']['state'] == 'running' and t['c2']['state'] == 'running', 'c1 and c2 running')
    f.hold_running = s.q('hold', 'c1')
    f.c3_held = s.st()
    f.c3_held_full = s.full()
    f.c3_folders = [name for name in s.run_names() if 'c3' in name]
    live = {}
    for name in ('c1', 'c2'):
        lock = h.read_json(os.path.join(s.run_folder(f'task-{name}-r1'), 'lock.json'))
        live[name] = lock['pid']
    f.pids = live
    f.cancel = s.ok('cancel', 'c1')
    f.return_ = s.ok('return', 'c2', '--reason', 'the scope was wrong')
    f.cancel_again = s.q('cancel', 'c1')

    def stopped(tasks):
        return all(run['state'] != 'running' for run in s.runs_status() if run['name'] in ('task-c1-r1', 'task-c2-r1'))
    f.stopped = h.wait_for(lambda: stopped(None), 120, 0.5)
    f.alive_after = {}
    for name, pid in live.items():
        try:
            os.kill(pid, 0)
            f.alive_after[name] = True
        except OSError:
            f.alive_after[name] = False
    f.states = s.tasks()
    f.pause = s.ok('pause')
    s.submit(plain_task('c4'))
    f.release = s.ok('release', 'c3')
    for _ in range(2):
        s.tick()
    f.paused = s.st()
    f.paused_full = s.full()
    f.unpause = s.ok('unpause')
    f.restarted = s.until(lambda t: t['c3']['state'] in ('running', 'verified') and t['c4']['state'] in ('running', 'verified'), 'c3 and c4 start')
    f.c2_again = s.submit(plain_task('c2', 2))
    f.verified = s.until(lambda t: all(t[name]['state'] == 'verified' for name in ('c3', 'c4', 'c2')), 'c2, c3 and c4 verified')
    s.submit(plain_task('c5'))
    s.tick()
    f.c5 = s.tasks()['c5']['state']
    f.drain = s.ok('drain')
    s.submit(plain_task('c6'))
    server = s.serve(tick='1')
    server.wait(timeout=900)
    f.served = (server.returncode, server.stdout.read(), server.stderr.read())
    f.final = s.tasks()
    f.events_c1 = s.events('c1')
    f.events_c2 = s.events('c2')
    f.c6_folder = [name for name in s.run_names() if 'c6' in name]
    f.pause_after_drain = s.st()
    return f


@scenario
def merging():
    """With `merge = "auto"` and a merge stage (a stand-in module): a verified task goes to done, one at a time in the order tasks were
    verified; exit 3 keeps it merging and it finishes on a later tick; a failure is an ask; a held task does not merge."""
    s = QScene(MODULE, 'read = false\nmerge = "auto"\nmerge_retry_seconds = 1\n')
    f = facts(s=s)
    log = os.path.join(s.home, 'merge.log')
    script = os.path.join(s.home, 'merge.json')
    with open(script, 'w') as handle:
        json.dump({'m2': [3, 0], 'm4': [1, 0], 'm6': [2]}, handle)
    s.env = dict(s.env, STANDIN_LOG=log, STANDIN_MERGE=script)
    for name in ('m1', 'm2', 'm3', 'm4', 'm5', 'm6'):
        s.ok('submit', s.write_task(f'{name}.md', plain_task(name)))

    def standin(*args):
        return subprocess.run([sys.executable, STANDIN, *args], cwd=s.folder, env=s.env, capture_output=True, text=True, timeout=600)

    def fake_verified(name, offset, **extra):
        """The events of a task that went through the stages and ended verified `offset` seconds ago (no run was made)."""
        events = s.events(name)
        base = events[-1]['t'] - offset
        lines = []
        for number, (state, why) in enumerate((('sealing', 'x'), ('ready', 'x'), ('running', 'x'), ('verified', 'verified: branch x')), 1):
            facts_ = {'attempt': 1, 'run': f'task-{name}-r1', 'result_commit': 'c0ffee' * 6 + '0000', 'result_branch': f'task/{name}-r1'} \
                if state in ('running', 'verified') else {}
            if state == 'verified':
                facts_.update(extra)
            lines.append(json.dumps({'seq': len(events) + number, 'at': '2026-12-03T00:00:00Z', 't': round(base + number * 0.01, 3), 'id': name,
                                     'revision': 1, 'state': state, 'who': 'dispatcher', 'why': why, 'facts': facts_}))
        with open(os.path.join(s.queue_dir, 'tasks', name, 'events.jsonl'), 'a') as handle:
            handle.write('\n'.join(lines) + '\n')

    for name, offset, extra in (('m2', 50, {}), ('m1', 40, {}), ('m3', 30, {}), ('m4', 20, {}), ('m5', 10, {'outcome': 'missed'}), ('m6', 5, {})):
        fake_verified(name, offset, **extra)
    f.hold = s.ok('hold', 'm3')
    s.ok('hold', 'm6')
    f.before = s.st()
    f.tick1 = standin('queue', 'serve', '--once')
    f.after1 = s.st()
    f.asks1 = s.asks()

    def run_until(check, what):
        end = time.time() + 300
        while time.time() < end:
            done = standin('queue', 'serve', '--once')
            assert done.returncode == 0, done.stdout + done.stderr
            if check(s.tasks()):
                return s.tasks()
            time.sleep(0.4)
        raise AssertionError(f'{what}: the tasks were {[(k, v["state"]) for k, v in s.tasks().items()]}')

    f.m2_m1 = run_until(lambda t: t['m2']['state'] == 'done' and t['m1']['state'] == 'done', 'm1 and m2 done')
    f.failed = run_until(lambda t: t['m4']['state'] == 'merging' and any(a['id'] == 'm4:merge-failed' for a in s.asks()), 'm4 failed')
    f.asks_failed = s.asks()
    f.status_text = s.ok('status').stdout
    f.answer = s.ok('answer', 'm4:merge-failed', '--text', 'the replay is fixed now')
    f.m4 = run_until(lambda t: t['m4']['state'] == 'done', 'm4 done')
    f.mid = s.tasks()
    f.missed_asks = [a['id'] for a in s.asks()]
    f.answer_missed = s.ok('answer', 'm5:missed', '--text', 'the result is still worth keeping')
    f.m5 = run_until(lambda t: t['m5']['state'] == 'done', 'm5 done')
    f.log_before_release = open(log).read().splitlines()
    f.release = s.ok('release', 'm3')
    f.m3 = run_until(lambda t: t['m3']['state'] == 'done', 'm3 done')
    s.ok('release', 'm6')
    f.refused = run_until(lambda t: t['m6']['state'] == 'merging' and any(a['id'] == 'm6:merge-failed' for a in s.asks()), 'm6 refused')
    f.refused_ask = next(a for a in s.asks() if a['id'] == 'm6:merge-failed')
    f.log = [json.loads(line) for line in open(log).read().splitlines()]
    f.events = {name: s.events(name) for name in ('m1', 'm2', 'm3', 'm4', 'm5', 'm6')}
    f.tasks_table = s.query('SELECT id, state, outcome, merge_facts FROM tasks ORDER BY id')
    return f


def story(events, *names):
    """The events of the named tasks, one line each (state, who, why, the time from the first event), for the message of an assertion."""
    lines = []
    for name in names:
        items = events[name] if isinstance(events, dict) else events
        began = items[0]['t'] if items else 0
        lines.append(f'--- {name}')
        for event in items:
            facts = ','.join(sorted(key for key, value in event['facts'].items() if value is not None))[:80]
            lines.append(f'  +{event["t"] - began:6.1f}s {event["state"] or "-":<9} {event["who"]:<10} {str(event["why"])[:110]}  [{facts}]')
    return '\n'.join(lines)


def seconds_by_state(events):
    """The seconds a task spent in each state, as the queue folds them from the events."""
    from pangoloop import queue as queue_module
    return queue_module.fold(events).seconds


def seal_script(names, work_sleep=0.0, seal_sleep=0.0):
    """The stand-in's script for tasks that are really sealed: the hidden tests of each, and (the work sleeping a while) its file."""
    script = {}
    for name in names:
        script[f'seal-{name}-r1:hidden-tests'] = [{'sleep': seal_sleep, 'write': {'tests/hidden/test_hidden.py': plain_hidden(f'src/{name}/')}}]
        script[f'task-{name}-r1:work'] = [{'sleep': work_sleep, **WORK(f'src/{name}/')}]
    return script


def recorded(scene, stage):
    """[{'started', 'ended'}] of the runs of the stage, from the record of runs (a seal run's folder is gone after it sealed)."""
    return scene.query("SELECT r.run, r.started_epoch AS started, r.ended_epoch AS ended FROM runs r JOIN run_labels l ON l.run_key = r.run_key "
                       f"AND l.name = 'stage' AND l.value = '{stage}' ORDER BY r.started_epoch")


@scenario
def seal_pipeline():
    """Three tasks that are really sealed with `max_sealing = 2` and `max_running = 3`: two seal runs side by side and the third waits (and
    status says so); then all three run at once."""
    s = QScene(MODULE, 'read = false\nmax_running = 3\nmax_sealing = 2\ntick_seconds = 1\n')
    f = facts(s=s, wait=None, text=None, peak_status=0)
    names = ['q1', 'q2', 'q3']
    s.script(seal_script(names, work_sleep=35, seal_sleep=7))
    for name in names:
        s.submit(plain_task(name))

    def watch(tasks):
        data = s.last
        f.peak_status = max(f.peak_status, data['sealing'])
        waiting = [reason for item in data['tasks'] for reason in item['waits_for'] if 'sealing places are taken' in reason]
        if waiting and f.wait is None:
            f.wait = waiting[0]
            f.text = s.ok('status').stdout
        return all(tasks[name]['state'] == 'verified' for name in names)
    f.end = s.until(watch, 'three verified', seconds=LIMIT)
    f.seals = recorded(s, 'seal')
    f.runs = recorded(s, 'run')
    f.peak_seals = max_overlap([{'started': r['started'], 'ended': r['ended']} for r in f.seals])
    f.peak_runs = max_overlap([{'started': r['started'], 'ended': r['ended']} for r in f.runs])
    f.events = {name: s.events(name) for name in names}
    f.seconds = {name: seconds_by_state(f.events[name]) for name in names}
    f.record = {row['id']: json.loads(row['seconds_in']) for row in s.query('SELECT id, seconds_in FROM tasks')}
    return f


@scenario
def blocked_dependency():
    """Readers that really run (a reader sleeps 3 s) and a task that depends on a slow one: it is `reading` only while its reader lives, then
    `blocked` with the reason, and the dispatcher is killed and replaced while it waits: it is picked up again without a second read."""
    s = QScene(MODULE, 'read = true\nmerge = "auto"\nmerge_retry_seconds = 1\nmax_running = 3\nmax_sealing = 2\ntick_seconds = 1\n')
    f = facts(s=s)
    script = seal_script(['wa', 'wb'], work_sleep=0, seal_sleep=0)
    script['task-wa-r1:work'] = [{'sleep': 25, **WORK('src/wa/')}]
    script['contains:/tasks/wb/r1.md'] = [{'sleep': 3}]
    s.script(script)
    s.submit(plain_task('wa'))
    s.submit(plain_task('wb', scope=['src/wb/', 'src/wa/']))   # its write scope meets wa's: it is read, then blocked until wa is merged
    server = s.serve()
    # the dispatcher is killed in the middle of a task that waits, not in the middle of starting wa's run (a kill there leaves a run the
    # event does not know of, which only a slow start used to hide): wa must be recorded as running first
    f.blocked = s.until(lambda t: t['wb']['state'] == 'blocked' and t['wa']['state'] == 'running', 'wb blocked and wa running', ticks=False, seconds=LIMIT)
    f.blocked_json = s.st()
    f.blocked_full = s.full()
    f.blocked_text = s.ok('status').stdout
    f.reads_before = len([e for e in s.events('wb') if e['facts'].get('read_pid')])
    f.states_before = [e['state'] for e in s.events('wb') if e['state']]
    server.send_signal(signal.SIGKILL)
    server.wait()
    f.killed_at = time.time()
    f.second_server = s.serve()
    f.takes_over = s.until(lambda t: s.last['dispatcher'].get('pid') == f.second_server.pid, 'the new dispatcher holds the lock', ticks=False)
    f.after_restart = s.st()
    f.story_at_restart = story({name: s.events(name) for name in ('wa', 'wb')}, 'wa', 'wb')
    f.end = s.until(lambda t: all(t[n]['state'] == 'done' for n in ('wa', 'wb')), 'wa and wb done', ticks=False, seconds=LIMIT)
    f.end_full = s.full()
    s.ok('drain')
    f.second_server.wait(timeout=600)
    f.second_out = f.second_server.stdout.read()
    f.events = {name: s.events(name) for name in ('wa', 'wb')}
    f.story = story(f.events, 'wa', 'wb')
    f.seconds = {name: seconds_by_state(f.events[name]) for name in f.events}
    began = next(e for e in f.events['wb'] if e['state'] == 'reading')
    f.reader = {'started': began['facts']['read_started'], 'ended': os.path.getmtime(began['facts']['read_result'])}
    f.reads_after = len([e for e in f.events['wb'] if e['facts'].get('read_pid')])
    f.ledger = json.loads(s.ok('ledger', '--json').stdout)
    f.ledger_text = s.ok('ledger').stdout
    f.record = {row['id']: json.loads(row['seconds_in']) for row in s.query('SELECT id, seconds_in FROM tasks')}
    f.v_tasks = {row['id']: json.loads(row['seconds_in']) for row in s.query('SELECT id, seconds_in FROM v_tasks')}
    return f


@scenario
def seal_order():
    """With the real merge: a task whose hidden tests must see the code of another (`depends_on`), and one whose scope overlaps an earlier
    task's, are sealed only after that task is merged, on the tip that has it; a task with nothing in common is sealed at once."""
    s = QScene(MODULE, 'read = false\nmerge = "auto"\nmerge_retry_seconds = 1\nmax_running = 3\nmax_sealing = 3\ntick_seconds = 1\n')
    f = facts(s=s, waits=[])
    names = ['oa', 'ob', 'oc', 'od']
    script = seal_script(names, work_sleep=0, seal_sleep=0)
    script['task-oa-r1:work'] = [{'sleep': 10, **WORK('src/oa/')}]
    script['seal-oc-r1:hidden-tests'] = [{'write': {'tests/hidden/test_hidden.py': plain_hidden('src/oa/sub/')}}]
    script['task-oc-r1:work'] = [WORK('src/oa/sub/')]
    s.script(script)
    s.submit(plain_task('oa'))
    s.submit(plain_task('ob', depends='[oa]'))
    s.submit(plain_task('oc', folder='src/oa/sub/'))
    s.submit(plain_task('od'))

    def watch(tasks):
        if tasks['oa']['state'] != 'done':
            f.waits.append({name: list(tasks[name]['waits_for']) for name in ('ob', 'oc')} | {'states': {n: t['state'] for n, t in tasks.items()}})
        return all(tasks[name]['state'] == 'done' for name in names)
    f.end = s.until(watch, 'all done', seconds=LIMIT + 120)
    f.events = {name: s.events(name) for name in names}
    f.log = s.git('log', '--reverse', '--format=%H%x1f%b%x1e', f'{s.base}..main')
    f.seal_bases = {name: next((e['facts'].get('seal_base') for e in f.events[name] if e['facts'].get('seal_base')), None) for name in names}
    f.notes = {name: s.manifest(f'{name}-r1')['notes'] for name in names}
    f.a_commit = next(item.split('\x1f')[0] for item in f.log.split('\x1e') if 'Task: oa r1' in item).strip()
    f.ancestors = {name: subprocess.run(['git', 'merge-base', '--is-ancestor', f.a_commit, f.seal_bases[name]], cwd=s.folder).returncode == 0
                   for name in names}
    return f


def merge_run_of(runs: dict) -> dict:
    """The one run of the merge stage among `runs` ({name: run}). Two tasks that do not touch each other's files merge one after the other, and
    only the second finds the branch moved and needs a merge run; which of the two is second depends on which run ended first, so no test may
    name `merge-n2-r1`: under load it was `merge-n1-r1` (December 5, 2026, the KeyError seen twice in whole runs, never alone)."""
    found = [run for run in runs.values() if run['stage'] == 'merge']
    assert len(found) == 1, sorted(runs)
    return found[0]


@scenario
def no_prices():
    """No model has a price (the stand-in reports no cost): the clean merge run records 0.0, which must not make a task's cost known."""
    s = QScene(MODULE, 'read = false\nmerge = "auto"\nmerge_retry_seconds = 1\nmax_running = 2\n')
    s.env['STUB_NO_COST'] = '1'
    f = facts(s=s)
    for name in ('n1', 'n2'):
        s.preseal(plain_task(name), {'test_hidden.py': plain_hidden(f'src/{name}/')})
        s.submit(plain_task(name))
    f.end = s.until(lambda t: all(t[n]['state'] == 'done' for n in ('n1', 'n2')), 'both done', seconds=LIMIT)
    f.ledger = json.loads(s.ok('ledger', '--json').stdout)
    f.ledger_text = s.ok('ledger').stdout
    f.v_tasks = s.query('SELECT id, cost_usd, cost_partial, cost_known_usd, model_sessions, sessions_without_cost, cost_merge_usd FROM v_tasks ORDER BY id')
    f.merge_rows = s.query("SELECT run, stage, cost_usd, sessions, model_sessions, sessions_without_cost FROM v_task_runs WHERE stage = 'merge'")
    f.full = s.full()
    f.v_runs = s.query("SELECT run, wall_seconds, waited_seconds, working_seconds, slot, cost_usd, cost_unknown_reason FROM v_runs ORDER BY run")
    f.reports = {name: s.report(name) for name in s.run_names()}
    f.api = s.api_queue()
    f.api_full = s.full()
    return f


def baseline_record(scene, tip):
    """The baseline record of the tip, read through the baseline module's own functions in the project's folder and environment
    (None when there is none)."""
    code = ("import json, sys\nfrom pangoloop import config, taskbaseline\ncfg = config.load()\n"
            "print(json.dumps(taskbaseline.read_cache(taskbaseline.cache_file(sys.argv[1], taskbaseline.commands_of(cfg)))))\n")
    done = subprocess.run([sys.executable, '-c', code, tip], cwd=scene.folder, env=scene.env,
                          capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


@scenario
def missing_template():
    """A project made before the merge templates existed: `submit` refuses with the sentence that names `task templates --write-missing`; `serve`
    pauses the queue with one ask and a task is not failed for it; with the template back and `unpause` the task goes on."""
    s = QScene(MODULE, 'read = false\nmerge = "auto"\nmerge_retry_seconds = 1\ntick_seconds = 1\n')
    f = facts(s=s)
    s.preseal(plain_task('m1'), {'test_hidden.py': plain_hidden('src/m1/')})
    path = os.path.join(s.folder, '.pangoloop', 'templates', 'merge-clean.md')
    with open(path) as handle:
        shipped = handle.read()
    os.remove(path)
    task_path = s.write_task('m1.md', plain_task('m1'))
    f.submit = s.q('submit', task_path)
    f.listed = s.st()['tasks']
    with open(path, 'w') as handle:
        handle.write(shipped)
    s.ok('submit', task_path)
    os.remove(path)
    f.serve = s.tick()
    f.paused = s.st()
    f.asks = s.asks()
    f.status_text = s.ok('status').stdout
    f.events = s.events('m1')
    with open(path, 'w') as handle:
        handle.write(shipped)
    s.ok('unpause')
    f.end = s.until(lambda t: t['m1']['state'] == 'done', 'm1 done after the template is back', seconds=LIMIT)
    return f


@scenario
def real_merge():
    """The real merge stage (stub runner): two tasks with separate scopes go from `submit` to `done` and main gets two commits in the order they
    were verified; a task whose file the owner also committed while it ran is joined through the conflict template; an uncommitted file of
    the owner's in the way keeps a task `merging` with the sentence and an ask, and when it is gone the same commit is moved without a new run."""
    s = QScene(MODULE, 'read = false\nmerge = "auto"\nmerge_retry_seconds = 1\nmax_running = 3\n')
    f = facts(s=s)
    names = ['r1', 'r2', 'r3', 'r4']
    for name in names:
        s.preseal(plain_task(name), {'test_hidden.py': plain_hidden(f'src/{name}/')})
    s.script({'merge-r3-r1:replay-rebase1': [WORK('src/r3/')]})
    f.main = s.git('rev-parse', '--abbrev-ref', 'HEAD')
    f.base = s.head()
    f.baseline_run = s.task('baseline')
    f.status_run = s.ok('status').stdout
    f.json_run = s.st()
    for name in ('r1', 'r2'):
        s.submit(plain_task(name))
    f.first = s.until(lambda t: all(t[n]['state'] == 'done' for n in ('r1', 'r2')), 'r1 and r2 done')
    f.after_two = s.git('log', '--reverse', '--format=%H%x1f%P%x1f%s%x1f%b%x1e', f'{f.base}..{f.main}')
    f.merges_two = s.git('rev-list', '--merges', '--count', f'{f.base}..{f.main}')
    f.runs_two = [run for run in s.runs_status() if run['name'].startswith('merge-')]
    f.events_two = {name: s.events(name) for name in ('r1', 'r2')}
    f.tip_two = s.head()
    f.baseline_after_merge = baseline_record(s, f.tip_two)
    f.status_after_merge = s.ok('status').stdout
    f.json_after_merge = s.st()
    f.checkout_files = s.git('status', '--porcelain')
    for name in ('r3', 'r4'):
        s.submit(plain_task(name))
    s.until(lambda t: t['r3']['state'] == 'running' and t['r4']['state'] == 'running', 'r3 and r4 running')
    work = os.path.join(s.folder, 'src', 'r3')
    os.makedirs(work, exist_ok=True)
    with open(os.path.join(work, 'work.txt'), 'w') as handle:
        handle.write('the owner wrote this file first\n')
    s.git('add', 'src/r3/work.txt')
    s.git('commit', '-q', '-m', 'the owner adds a file the task r3 adds too')
    f.owner_commit = s.head()
    f.baseline_owner = baseline_record(s, f.owner_commit)
    f.status_owner = s.ok('status').stdout
    os.makedirs(os.path.join(s.folder, 'src', 'r4'), exist_ok=True)
    blocking = os.path.join(s.folder, 'src', 'r4', 'work.txt')
    with open(blocking, 'w') as handle:
        handle.write('an uncommitted file of the owner\n')

    def blocked(tasks):
        return tasks['r4']['state'] == 'merging' and any('merge-waiting' in a['kind'] for a in s.asks() if a['task'] == 'r4')
    f.blocked = s.until(blocked, 'r4 waits for the owner checkout', seconds=LIMIT)
    f.waiting_status = s.st()
    f.status_text = s.ok('status').stdout
    f.waiting_full = s.full()
    f.ask = next(a for a in s.asks() if a['task'] == 'r4' and a['kind'] == 'merge-waiting')
    f.runs_before = sorted(run['name'] for run in s.runs_status() if run['name'].startswith('merge-r4'))
    f.owner_file = open(blocking).read()
    os.remove(blocking)
    f.end = s.until(lambda t: all(t[n]['state'] == 'done' for n in ('r3', 'r4')), 'r3 and r4 done', seconds=LIMIT)
    f.runs_after = sorted(run['name'] for run in s.runs_status() if run['name'].startswith('merge-r4'))
    f.events = {name: s.events(name) for name in names}
    f.log = s.git('log', '--reverse', '--format=%H%x1f%P%x1f%s%x1f%b%x1e', f'{f.tip_two}..{f.main}')
    f.final_files = s.git('ls-tree', '-r', '--name-only', f.main)
    f.r3_text = s.git('show', f'{f.main}:src/r3/work.txt')
    f.status_clean = s.git('status', '--porcelain')
    f.merge_runs = {run['name']: run for run in s.runs_status() if run['name'].startswith('merge-')}
    f.reports = {name: s.report(name) for name in f.merge_runs}
    f.merge_json = {name: h.read_json(os.path.join(s.run_folder(name), 'merge.json')) for name in f.merge_runs}
    f.v_task_runs = s.query("SELECT id, stage, run, state, verdict, wall_seconds, cost_usd FROM v_task_runs WHERE stage = 'merge' ORDER BY id")
    f.v_tasks = s.query('SELECT id, state, runs, seconds_merge, cost_merge_usd, cost_usd FROM v_tasks ORDER BY id')
    f.end_full = s.full()
    return f


@scenario
def baseline_fault():
    """The commands of the project fail on the base: that is the project's fault. The task is not returned, the queue pauses itself with one
    ask that carries the sentence, and after the cause is fixed and `unpause` the task goes on to verified."""
    toml = ts.TOML.replace('"test -f docs/RULES.md"', '"test -f docs/MISSING.md"') + '\n[queue]\nread = false\ntick_seconds = 1\n'
    s = QScene(MODULE, toml=toml)
    f = facts(s=s)
    s.script({'seal-tokenizer-fix-r1:hidden-tests': [{'write': {'tests/hidden/test_hidden.py': ts.HIDDEN_TESTS}}],
              'task-tokenizer-fix-r1:visible-tests': [{'write': {'tests/index/test_visible.py': ts.VISIBLE}}],
              'task-tokenizer-fix-r1:work': [{'write': {'src/index/text/tok.py': ts.TOKENIZER['bad']}}],
              'task-tokenizer-fix-r1:hidden-fix1': [{'write': {'src/index/text/tok.py': ts.TOKENIZER['good']}}]})
    s.submit(s.tokenizer_task())
    f.status_before = s.ok('status').stdout
    f.paused = s.until(lambda t: any(a['kind'] == 'baseline' for a in s.asks()), 'the baseline ask', seconds=LIMIT)
    f.after = s.st()
    f.text = s.ok('status').stdout
    f.events_after = s.events('tokenizer-fix')
    for _ in range(2):
        s.tick()
    f.events_later = s.events('tokenizer-fix')
    f.asks_later = s.asks()
    f.seal_runs = [name for name in s.run_names() if name.startswith('seal-')]
    path = os.path.join(s.folder, 'pangoloop.toml')
    with open(path) as handle:
        original = handle.read()
    with open(path, 'w') as handle:
        handle.write(original.replace('docs/MISSING.md', 'docs/RULES.md'))
    f.unpause = s.ok('unpause')
    f.end = s.until(lambda t: t['tokenizer-fix']['state'] == 'verified', 'tokenizer-fix verified after unpause', seconds=LIMIT)
    f.final = s.st()
    f.events_end = s.events('tokenizer-fix')
    f.status_end = s.ok('status').stdout
    return f


# ------------------------------------------------------------------------------------------------------------------------ tests

def states(events, revision=None):
    return [e['state'] for e in events if e['state'] and (revision is None or e['revision'] == revision)]


def concurrent_counts(tests_folder, processes=8, rounds=40):
    """The stand-in counts its calls in a file; the readers of one round start together and call it at once. Per round: the exit
    statuses and the numbers the processes were given (the numbers 0 .. n-1 each once when no call is lost and none breaks)."""
    folder = tempfile.mkdtemp()
    code = ("import sys; sys.path.insert(0, sys.argv[1]); import task_stub\n"
            "print(task_stub.counted(sys.argv[2], 'run', ''))\n")
    results = []
    for number in range(rounds):
        log = os.path.join(folder, f'stub{number}.log')
        started = [subprocess.Popen([sys.executable, '-c', code, tests_folder, log], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                   for _ in range(processes)]
        done = [(p.communicate(), p.returncode) for p in started]
        results.append(([code_ for _, code_ in done], sorted(out.strip() for (out, _), _ in done), [err for (_, err), _ in done if err]))
    shutil.rmtree(folder, ignore_errors=True)
    return results


class StandInCounter(unittest.TestCase):
    def test_calls_that_start_together_get_each_their_own_number_and_none_breaks(self):
        """The readers of one round of a task file start at once and share one script of the stand-in. Before this test the counter was
        read, changed and written without a lock, a call that read the file while another had just emptied it crashed (exit 1) and the
        reader was counted as not having answered: a needless second round of reading on a cold start."""
        for codes, numbers, errors in concurrent_counts(os.path.dirname(os.path.abspath(__file__))):
            self.assertEqual(codes, [0] * 8, str(errors[:2]))
            self.assertEqual(numbers, sorted(str(n) for n in range(8)), 'a number was given twice: a lost update')


class WaitingStates(unittest.TestCase):
    """A task that only waits is `blocked`: `reading` lasts while its reader lives and `sealing` while its seal run does."""

    def test_a_task_waiting_for_its_dependency_is_blocked_not_reading(self):
        f = got('blocked_dependency')
        why = '\n' + f.story
        states = [e['state'] for e in f.events['wb'] if e['state']]
        self.assertEqual(states[:4], ['submitted', 'reading', 'blocked', 'sealing'], str(states) + why)
        life = f.reader['ended'] - f.reader['started']
        self.assertGreaterEqual(life, 2, 'the reader slept 3 s' + why)
        reading_start = next(e['t'] for e in f.events['wb'] if e['state'] == 'reading')
        reading_end = next(e['t'] for e in f.events['wb'] if e['state'] == 'blocked')
        wa_done = next(e['t'] for e in f.events['wa'] if e['state'] == 'done')
        sealing_start = next(e['t'] for e in f.events['wb'] if e['state'] == 'sealing')
        self.assertGreaterEqual(reading_end, f.reader['ended'] - 0.5, 'reading lasts at least as long as the reader lives' + why)
        self.assertLess(reading_end - f.reader['ended'], 30, 'and not on after it: the dispatcher noticed the answer within some ticks' + why)
        self.assertEqual(round(f.seconds['wb']['reading'], 1), round(reading_end - reading_start, 1), str(f.seconds['wb']) + why)
        self.assertLess(reading_end, wa_done, 'the reader was done before wa was merged' + why)
        self.assertGreater(f.seconds['wb']['blocked'], 0, 'the wait for wa is in `blocked`: ' + str(f.seconds['wb']) + why)
        self.assertGreaterEqual(sealing_start, wa_done, 'sealed only after wa was merged' + why)

    def test_status_text_and_json_say_blocked_with_the_reason_and_the_task_waited_for(self):
        f = got('blocked_dependency')
        self.assertEqual(f.blocked_json['version'], 2)
        item = next(i for i in f.blocked_json['tasks'] if i['id'] == 'wb')
        self.assertEqual(item['state'], 'blocked')
        self.assertTrue(any('wa' in reason for reason in item['waits_for']), item['waits_for'])
        self.assertTrue(any(line.startswith('  wb r1  blocked') for line in f.blocked_text.splitlines()), f.blocked_text)
        self.assertIn('waits: the earlier task wa', f.blocked_text)
        self.assertEqual(f.blocked_json['reading'], 0, 'no reader lives')

    def test_a_dispatcher_killed_while_a_task_waits_is_replaced_without_a_second_read(self):
        f = got('blocked_dependency')
        why = '\nat the restart:\n' + f.story_at_restart + '\nat the end:\n' + f.story + '\nthe second dispatcher said:\n' + f.second_out[-1500:]
        self.assertEqual(f.reads_before, 1, 'readers started before the kill' + why)
        self.assertEqual(f.reads_after, 1, 'the task found in `blocked` was not read again' + why)
        after = next(i for i in f.after_restart['tasks'] if i['id'] == 'wb')
        self.assertIn(after['state'], ('blocked', 'sealing', 'ready', 'running', 'verified', 'merging', 'done'), after['state'] + why)
        self.assertNotEqual(after['state'], 'reading', why)
        self.assertEqual(f.states_before.count('reading'), 1, str(f.states_before) + why)
        self.assertEqual([e['state'] for e in f.events['wb'] if e['state']].count('reading'), 1, why)
        self.assertEqual(f.end['wb']['state'], 'done', why)

    def test_the_ledger_and_the_record_count_the_seconds_of_blocked(self):
        f = got('blocked_dependency')
        self.assertIn('blocked', f.ledger['totals']['seconds_by_state'])
        self.assertGreater(f.ledger['totals']['seconds_by_state']['blocked'], 0, f.story)
        self.assertIn('blocked', f.ledger_text)
        self.assertGreater(f.record['wb']['blocked'], 0, f.story)
        self.assertEqual(f.record['wb'], f.v_tasks['wb'])
        for name in ('wa', 'wb'):
            self.assertLess(f.record[name].get('reading', 0), (f.reader['ended'] - f.reader['started']) + 30, f.story)

    def test_a_task_that_waits_for_a_sealing_place_is_blocked_and_sealing_lasts_as_long_as_its_seal_run(self):
        f = got('seal_pipeline')
        waited = [name for name in f.events if 'blocked' in [e['state'] for e in f.events[name]]]
        self.assertEqual(len(waited), 1, 'one of three tasks had no sealing place: ' + str({n: [e['state'] for e in f.events[n] if e['state']] for n in f.events}))
        name = waited[0]
        seconds = f.seconds[name]
        why = '\n' + story(f.events, name) + '\nseal runs: ' + str([(r['run'], round(r['started'], 1), round(r['ended'], 1)) for r in f.seals])
        self.assertGreater(seconds['blocked'], 0, str(seconds) + why)
        run = next(r for r in f.seals if r['run'] == f'seal-{name}-r1')
        others = [r['ended'] for r in f.seals if r['run'] != run['run']]
        sealing_start = next(e['t'] for e in f.events[name] if e['state'] == 'sealing')
        ready = next(e['t'] for e in f.events[name] if e['state'] == 'ready')
        self.assertGreaterEqual(sealing_start, min(others) - 2, 'it entered `sealing` only when another seal run had ended' + why)
        self.assertGreaterEqual(run['started'], sealing_start - 2, 'its seal run started when it entered `sealing`' + why)
        self.assertGreaterEqual(ready, run['ended'] - 2, why)
        self.assertLess(ready - run['ended'], 30, 'and `sealing` ended when its run did, not much later' + why)
        self.assertEqual(round(seconds['sealing'], 1), round(ready - sealing_start, 1), str(seconds) + why)
        self.assertEqual(round(f.record[name]['blocked'], 1), round(seconds['blocked'], 1))
        for other in f.events:
            self.assertNotIn('sealing places', ' '.join(str(e['why']) for e in f.events[other] if e['state'] == 'sealing'))


class SealPipeline(unittest.TestCase):
    def test_two_seal_runs_side_by_side_and_the_third_waits_and_status_says_so(self):
        f = got('seal_pipeline')
        self.assertEqual(f.peak_seals, 2, [(r['run'], r['started'], r['ended']) for r in f.seals])
        self.assertEqual(f.peak_status, 2)
        self.assertIn('all 2 sealing places are taken', f.wait)
        self.assertIn('sealing 2 of 2', f.text)
        third = max(f.seals, key=lambda r: r['started'])
        first_end = min(r['ended'] for r in f.seals)
        self.assertGreaterEqual(third['started'], first_end - 1, 'the third seal run starts when a place is free')

    def test_the_tasks_then_run_three_at_once(self):
        f = got('seal_pipeline')
        self.assertEqual(f.peak_runs, 3, [(r['run'], r['started'], r['ended']) for r in f.runs])
        self.assertTrue(all(f.end[name]['state'] == 'verified' for name in ('q1', 'q2', 'q3')))


class SealOrder(unittest.TestCase):
    def test_a_dependent_task_waits_before_sealing_and_status_says_for_which(self):
        f = got('seal_order')
        early = [w for w in f.waits if w['states']['oa'] in ('running', 'ready', 'sealing', 'verified', 'merging')]
        self.assertTrue(any(any(' oa' in reason or 'oa,' in reason for reason in w['ob']) for w in early), f.waits[:3])
        self.assertTrue(any(w['states']['ob'] == 'blocked' for w in f.waits), 'a task that only waits is `blocked`, not `submitted` or `sealing`')
        self.assertFalse(any(w['states']['ob'] in ('sealing', 'reading') for w in f.waits))
        done = next(e['t'] for e in f.events['oa'] if e['state'] == 'done')
        sealing = next(e['t'] for e in f.events['ob'] if e['state'] == 'sealing')
        self.assertGreaterEqual(sealing, done, 'not sealed before the task it builds on is merged')

    def test_the_hidden_tests_base_contains_the_dependencys_commit(self):
        f = got('seal_order')
        self.assertTrue(f.ancestors['ob'], 'the seal run of ob started on a tip that has the commit of oa')
        self.assertEqual(f.notes['ob']['base'], f.seal_bases['ob'], 'the sealed set says the same base')
        self.assertFalse(f.ancestors['od'], 'a task with nothing in common was sealed before oa was merged')

    def test_an_earlier_task_with_an_overlapping_scope_is_waited_for_too(self):
        f = got('seal_order')
        done = next(e['t'] for e in f.events['oa'] if e['state'] == 'done')
        sealing = next(e['t'] for e in f.events['oc'] if e['state'] == 'sealing')
        self.assertGreaterEqual(sealing, done)
        self.assertTrue(any(any('overlaps' in reason and 'oa' in reason for reason in w['oc']) for w in f.waits))
        self.assertTrue(f.ancestors['oc'])

    def test_a_task_with_nothing_in_common_is_sealed_at_once(self):
        f = got('seal_order')
        done = next(e['t'] for e in f.events['oa'] if e['state'] == 'done')
        sealing = next(e['t'] for e in f.events['od'] if e['state'] == 'sealing')
        self.assertLess(sealing, done)


class Costs(unittest.TestCase):
    def test_an_unknown_cost_is_never_shown_as_zero_dollars(self):
        f = got('no_prices')
        for row in f.v_tasks:
            self.assertIsNone(row['cost_usd'], row)
            self.assertEqual(row['cost_partial'], 0)
            self.assertGreater(row['sessions_without_cost'], 0)
        self.assertTrue(any(row['sessions'] == 0 and row['cost_usd'] == 0 for row in f.merge_rows), f.merge_rows)
        totals = f.ledger['totals']
        self.assertIsNone(totals['cost_usd'])
        self.assertEqual((totals['tasks_with_known_cost'], totals['tasks_with_unknown_cost']), (0, 2))
        self.assertNotIn('$0.0000', f.ledger_text)
        self.assertIn('cost: not known', f.ledger_text)
        self.assertIn('[prices]', f.ledger_text)
        self.assertTrue(f.ledger['unpriced_route_models'], 'the routes of the scene have models with no price')
        for model in f.ledger['unpriced_route_models']:
            self.assertIn(f'`"{model}" = {{ input = <usd>, output = <usd>, cache_read = <usd>, cache_write = <usd> }}`', f.ledger_text, 'the exact key that is missing')
        for item in f.ledger['tasks']:
            self.assertIsNone(item['cost_usd'])


class ThreeTasksToVerified(unittest.TestCase):
    def test_submit_prints_the_task_and_refuses_what_cannot_be_queued(self):
        f = got('main_flow')
        self.assertIn('submitted alpha, revision 1 (code)', f.submitted[0])
        self.assertEqual(f.refused['unknown dependency'].returncode, 2)
        self.assertIn('nobody', f.refused['unknown dependency'].stderr)
        self.assertIn('no task in the queue', f.refused['unknown dependency'].stderr)
        self.assertEqual(f.refused['not a task'].returncode, 2)
        self.assertEqual([item.returncode for item in f.again], [2, 2], 'an id in use is refused')
        self.assertIn('already used', f.again[0].stderr)
        self.assertEqual(f.alpha1.returncode, 2)
        self.assertIn('`revision: 2`', f.alpha1.stderr, 'a returned task asks for a higher revision')

    def test_reading_is_a_process_of_its_own_and_the_tasks_are_read_at_once(self):
        f = got('main_flow')
        for name in ('alpha', 'tokenizer-fix', 'gamma'):
            self.assertEqual(len(f.read_started[name]), 1, f'{name}: a reading process was started in the very first tick')
        self.assertEqual(f.states_after_first_tick['gamma'], 'reading', 'its reader sleeps 10 s: the tick did not wait for it')
        pids = [f.read_started[name][0]['facts']['read_pid'] for name in f.read_started]
        self.assertEqual(len(set(pids)), 3, 'three readings side by side (max_reading is 3)')

    def test_a_reader_returns_a_task_and_a_higher_revision_starts_afresh(self):
        f = got('main_flow')
        self.assertEqual(f.after_first_tick['alpha']['state'], 'returned')
        first = [e for e in f.events['alpha'] if e['revision'] == 1]
        self.assertEqual(states(first), ['submitted', 'reading', 'returned'])
        self.assertIn('VERDICT: RETURN', first[-1]['why'])
        self.assertTrue(first[-1]['facts'].get('reader'))
        self.assertEqual(f.alpha2.returncode, 0, f.alpha2.stderr)
        second = states(f.events['alpha'], 2)
        self.assertEqual(second[0], 'submitted')
        self.assertEqual(second[-1], 'verified')
        for state in ('reading', 'sealing', 'ready', 'running'):
            self.assertIn(state, second)
        self.assertEqual(f.events['alpha'][-1]['revision'], 2)
        self.assertEqual(f.verified['alpha']['revision'], 2)

    def test_the_hidden_test_fails_first_and_a_repair_round_makes_it_pass(self):
        f = got('main_flow')
        events = f.events['tokenizer-fix']
        self.assertEqual([state for state in states(events) if state in ('submitted', 'reading', 'sealing', 'ready', 'running', 'verified')],
                         ['submitted', 'reading', 'sealing', 'ready', 'running', 'verified'])
        by_state = {e['state']: e for e in events if e['state']}
        self.assertEqual(by_state['verified']['facts']['result_branch'], 'task/tokenizer-fix-r1')
        self.assertIn('task/tokenizer-fix-r1', f.branches)
        self.assertEqual(f.seal_state, 'closed')
        row = next(item for item in f.v_tasks if item['id'] == 'tokenizer-fix')
        self.assertGreaterEqual(row['repair_rounds'], 1, 'the hidden check failed first and the repair worker fixed it')
        self.assertEqual(f.reports['task-tokenizer-fix-r1']['verdict'], 'verified')

    def test_the_task_that_ran_beside_them_is_verified_too(self):
        f = got('main_flow')
        self.assertIn('gamma', f.verified)
        self.assertEqual(states(f.events['gamma'])[-1], 'verified')

    def test_a_killed_dispatcher_is_replaced_and_no_task_gets_a_second_run(self):
        f = got('main_flow')
        self.assertEqual(f.killed, -signal.SIGKILL)
        self.assertGreaterEqual(len([name for name in f.folders_at_kill if name.startswith('task-')]), 1, 'a run was live when it was killed')
        self.assertEqual([name for name in f.folders if name.startswith(('task-', 'seal-'))],
                         ['task-alpha-r2', 'task-gamma-r1', 'task-tokenizer-fix-r1'])
        for name in ('alpha', 'tokenizer-fix', 'gamma'):
            starts = [e for e in f.events[name] if e['state'] == 'running']
            self.assertEqual(len(starts), 1, f'{name} has one run: {[e["why"] for e in starts]}')
            self.assertEqual(starts[0]['facts']['attempt'], 1)

    def test_a_second_dispatcher_is_refused_and_says_who_holds_the_lock(self):
        f = got('main_flow')
        for done in (f.second, f.refused_while_running):
            self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
            self.assertIn('already', done.stderr)
            self.assertRegex(done.stderr, r'pid \d+')

    def test_drain_makes_serve_exit_when_nothing_runs(self):
        f = got('main_flow')
        self.assertIn('paused', f.drain.stdout)
        self.assertEqual(f.drained[0], 0)
        self.assertIn('drained', f.drained[1])

    def test_limits_reach_the_runs(self):
        f = got('main_flow')
        seal_cost = next(e['facts']['seal_cost_usd'] for e in f.events['tokenizer-fix'] if e['state'] == 'ready')
        self.assertIsNotNone(seal_cost, 'the seal run has a known cost')
        header = f.reports['task-tokenizer-fix-r1']['limits']
        self.assertAlmostEqual(header['max_cost_usd'], round(2.0 - seal_cost, 6), places=6)
        self.assertEqual(header['run_seconds'], 90 * 60)
        defaults = f.reports['task-alpha-r2']['limits']
        self.assertEqual(defaults['max_cost_usd'], 1.5)
        self.assertEqual(defaults['run_seconds'], 30 * 60)
        self.assertEqual(f.reports['task-gamma-r1']['limits']['max_cost_usd'], 1.5)

    def test_the_tables_and_the_view_hold_what_the_events_say(self):
        f = got('main_flow')
        rows = {(item['id'], item['revision']): item for item in f.tasks_table}
        self.assertEqual(sorted(rows), [('alpha', 1), ('alpha', 2), ('gamma', 1), ('tokenizer-fix', 1)])
        self.assertEqual(rows[('alpha', 1)]['state'], 'returned')
        self.assertEqual(rows[('alpha', 1)]['outcome'], 'returned')
        for key in (('alpha', 2), ('gamma', 1), ('tokenizer-fix', 1)):
            self.assertEqual(rows[key]['state'], 'verified')
            self.assertIsNone(rows[key]['outcome'])
            self.assertEqual(rows[key]['attempts'], 1)
        self.assertEqual(rows[('tokenizer-fix', 1)]['sealed_key'], 'tokenizer-fix-r1')
        self.assertEqual(len(rows[('tokenizer-fix', 1)]['result_commit']), 40)
        wanted = sum(len(f.events[name]) for name in f.events)
        self.assertEqual(len(f.events_table), wanted)
        for name in f.events:
            mine = [item['state'] for item in f.events_table if item['id'] == name and item['revision'] == f.events[name][-1]['revision']]
            self.assertEqual(mine, [e['state'] for e in f.events[name] if e['revision'] == f.events[name][-1]['revision']])
        view = {(item['id'], item['revision']): item for item in f.v_tasks}
        self.assertEqual(view[('tokenizer-fix', 1)]['runs'], 2, 'the seal run and the run')
        self.assertIsNotNone(view[('tokenizer-fix', 1)]['cost_seal_usd'])
        self.assertIsNotNone(view[('tokenizer-fix', 1)]['cost_run_usd'])
        self.assertAlmostEqual(view[('tokenizer-fix', 1)]['cost_usd'],
                               view[('tokenizer-fix', 1)]['cost_seal_usd'] + view[('tokenizer-fix', 1)]['cost_run_usd'], places=6)
        self.assertEqual(view[('alpha', 2)]['runs'], 1, 'a pre-sealed task has no seal run, only its own')
        self.assertEqual(f.emptied[0]['n'], 0)
        self.assertEqual(f.sync.returncode, 0, f.sync.stdout + f.sync.stderr)
        self.assertIn('task revisions written', f.sync.stdout)
        self.assertEqual([(item['id'], item['revision'], item['state']) for item in f.rebuilt],
                         [(item['id'], item['revision'], item['state']) for item in f.tasks_table])
        self.assertEqual(f.rebuilt_events[0]['n'], wanted)

    def test_the_ledger_totals_what_the_record_holds(self):
        f = got('main_flow')
        ledger = f.ledger
        self.assertEqual(ledger['version'], 1)
        self.assertEqual(ledger['tasks_by_outcome'], {'returned': 1, 'verified': 3})
        self.assertEqual(ledger['totals']['tasks'], 4)
        self.assertGreaterEqual(ledger['totals']['repair_rounds'], 1)
        self.assertEqual(ledger['totals']['dropped_tests'], 0)
        known = {(item['id'], item['revision']): item for item in ledger['tasks']}
        self.assertGreater(known[('tokenizer-fix', 1)]['seconds'], 0)
        self.assertIsNone(known[('alpha', 1)]['cost_usd'], 'a task that never ran has no known cost, which is not zero')
        self.assertIn('4 task revisions', f.ledger_text)


class OverlapAndDependencies(unittest.TestCase):
    def test_two_tasks_with_overlapping_scopes_never_run_together_and_status_says_what_waits(self):
        f = got('overlap_and_depends')
        early = {item['id']: item for item in f.early['tasks']}
        self.assertEqual(early['over2']['state'], 'ready')
        self.assertTrue(any('over1' in reason and 'write scope overlaps' in reason for reason in early['over2']['waits_for']), early['over2'])
        mid = {item['id']: item for item in f.mid['tasks']}
        self.assertEqual(mid['over1']['state'], 'verified')
        self.assertEqual(mid['over2']['state'], 'ready', 'with merge off the second starts only after `queue done` of the first')
        self.assertTrue(any('over1' in reason and 'not merged' in reason for reason in mid['over2']['waits_for']), mid['over2'])
        starts = {name: next(e['t'] for e in events if e['state'] == 'running') for name, events in f.events.items()}
        done = next(e['t'] for e in f.events['over1'] if e['state'] == 'done')
        self.assertGreater(starts['over2'], done)
        self.assertEqual(f.events['over1'][-1]['who'], 'main-agent')
        self.assertEqual(f.events['over1'][-1]['facts'].get('merged_by_hand'), True)

    def test_a_dependent_task_waits_for_the_task_it_names(self):
        f = got('overlap_and_depends')
        early = {item['id']: item for item in f.early['tasks']}
        self.assertEqual(early['zed']['state'], 'ready')
        self.assertTrue(any('over1' in reason for reason in early['zed']['waits_for']), early['zed'])
        verified = next(e['t'] for e in f.events['over1'] if e['state'] == 'verified')
        started = next(e['t'] for e in f.events['zed'] if e['state'] == 'running')
        self.assertGreaterEqual(started, verified, 'with merge off a verified dependency is enough')
        self.assertEqual(f.end['zed']['state'], 'verified')

    def test_done_is_for_verified_tasks_only(self):
        f = got('overlap_and_depends')
        self.assertEqual(f.not_in_progress.returncode, 0, 'zed is verified by then')
        self.assertIn('done', f.not_in_progress.stdout)


class Places(unittest.TestCase):
    def test_never_more_than_max_running_runs_live(self):
        f = got('places')
        self.assertEqual(f.peak_status, 2, 'two tasks ran at once')
        self.assertLessEqual(f.peak_runs, 2)
        self.assertLessEqual(f.recorded_peak, 2)
        self.assertGreaterEqual(f.recorded_peak, 2, 'the recorded times show two live at once')
        self.assertEqual(len(f.runs), 4)
        self.assertTrue(all(run['verdict'] == 'verified' for run in f.runs))


class WaitingForAnAnswer(unittest.TestCase):
    def test_the_place_is_taken_by_another_task_and_answer_resumes_the_run(self):
        f = got('waiting')
        blocked = {item['id']: item for item in f.blocked['tasks']}
        self.assertEqual(blocked['other']['state'], 'ready')
        self.assertTrue(any('all 1 places are taken' in reason for reason in blocked['other']['waits_for']), blocked['other'])
        self.assertEqual(f.waiting['asker']['state'], 'waiting')
        self.assertIn('nobody answered', f.waiting['asker']['last_event']['why'])
        self.assertIn(f.other['other']['state'], ('running', 'verified'))
        self.assertEqual(f.other_done['asker']['state'], 'waiting', 'the asker still waits when the other task is verified')
        self.assertEqual(f.end['asker']['state'], 'verified')
        states_ = states(f.events)
        self.assertEqual(states_[-3:], ['waiting', 'running', 'verified'])
        self.assertEqual(f.runs and sorted(run['name'] for run in f.runs), ['task-asker-r1', 'task-other-r1'], 'the same run went on, not a second one')

    def test_the_ask_lists_the_request_and_the_refusals_leave_it_open(self):
        f = got('waiting')
        ask = next(item for item in f.asks if item['kind'] == 'request')
        self.assertEqual((ask['task'], ask['for'], ask['node'], ask['run']), ('asker', 'person', 'work', 'task-asker-r1'))
        self.assertIn('which spelling', ask['question'])
        self.assertEqual(f.not_person.returncode, 1)
        self.assertIn('for the person', f.not_person.stderr)
        self.assertEqual(f.not_frozen.returncode, 1)
        self.assertIn('not frozen', f.not_frozen.stderr)
        self.assertEqual(f.state_after_refusals, 'waiting')

    def test_answer_with_unfreeze_writes_the_ruling_and_resumes(self):
        f = got('waiting')
        self.assertEqual(f.answer.returncode, 0, f.answer.stdout + f.answer.stderr)
        self.assertIn('answered', f.answer.stdout)
        self.assertIn('keep the old one', f.answer_text)
        self.assertIn('no longer frozen', f.answer_text)
        self.assertIn('src/asker/visible-tests.txt', f.answer_text)
        self.assertEqual({item['id']: item for item in f.resumed['tasks']}['asker']['state'], 'running')
        answered = [e for e in f.events if e['facts'].get('answered_request')]
        self.assertEqual(len(answered), 1)
        self.assertEqual(answered[0]['who'], 'person')


class FailedTasks(unittest.TestCase):
    def test_the_event_names_the_node_and_the_end_of_the_output(self):
        f = got('failures')
        failed = next(e for e in f.f1_events if e['state'] == 'failed')
        self.assertEqual(failed['who'], 'dispatcher')
        self.assertIn('node hidden', failed['why'])
        self.assertIn('(tests failed)', failed['why'])
        self.assertIn('the output is in the run folder', failed['why'])
        self.assertNotIn('FAILED', failed['why'])
        self.assertNotIn('AssertionError', failed['why'])
        self.assertIn('hidden', failed['facts']['failed_nodes'])
        command = failed['facts']['failing_commands'][0]
        self.assertEqual(command['node'], 'hidden')
        self.assertNotIn('tail', command)
        self.assertEqual(failed['facts']['failed_run'], 'task-f1-r1')

    def test_asks_show_a_requests_and_the_dispatchers_asks_together(self):
        f = got('failures')
        kinds = sorted((item['kind'], item['task']) for item in f.asks)
        self.assertEqual(kinds, [('failed', 'f1'), ('failed', 'f2'), ('failed', 'f3'), ('request', 'g')])
        request = next(item for item in f.asks if item['kind'] == 'request')
        self.assertEqual(request['for'], 'person')
        self.assertTrue(request['id'].startswith('task-g-r1:'))
        self.assertIsNotNone(request['waited_seconds'])
        failed = next(item for item in f.asks if item['id'] == 'f1:failed')
        self.assertIn('node hidden', failed['question'])
        self.assertIn('rule f1 --drop-test', failed['question'])
        self.assertIn(request['id'], f.status_text)
        self.assertIn('f1:failed', f.status_text)

    def test_a_wrong_hidden_test_is_dropped_and_the_same_result_is_verified(self):
        f = got('failures')
        self.assertEqual(f.drop.returncode, 0, f.drop.stdout + f.drop.stderr)
        self.assertIn('removed tests/hidden/test_wrong.py', f.drop.stdout)
        self.assertEqual(f.no_reason.returncode, 1)
        self.assertIn('--reason', f.no_reason.stderr)
        self.assertEqual(f.no_such_file.returncode, 1)
        notes = [e for e in f.events['f1'] if e['state'] is None and 'rule --drop-test tests/hidden/nothing.py' in str(e['why'])]
        self.assertEqual(len(notes), 1, 'a refused ruling is written to the events with its reason')
        self.assertTrue(notes[0]['facts']['refused'])
        self.assertFalse(notes[0]['facts']['dropped'])
        self.assertEqual([e for e in f.events['f1'] if 'rule --drop-test' in str(e['why']) and 'needs --reason' in str(e['why'])], [])
        self.assertEqual(f.not_failed.returncode, 1)
        self.assertIn('a ruling is for a failed task', f.not_failed.stderr)
        events = f.events['f1']
        self.assertEqual(states(events)[-3:], ['failed', 'running', 'verified'])
        recheck = next(e for e in events if e['state'] == 'running' and e['facts'].get('recheck'))
        self.assertEqual(recheck['facts']['dropped_test'], 'tests/hidden/test_wrong.py')
        self.assertEqual(recheck['facts']['recheck_of'], 'task-f1-r1')
        self.assertTrue(recheck['facts']['run'].startswith('final-f1-r1'))
        verified = events[-1]
        self.assertEqual(verified['state'], 'verified')
        self.assertEqual(f.end['f1']['result_commit'], f.f1_branch, 'the task is verified with the result it had')
        self.assertEqual(recheck['facts']['result_commit'], f.f1_branch)
        self.assertIn('src/f1/work.txt', f.f1_tree)
        self.assertEqual(f.f1_count, '1')
        dropped = f.dropped
        self.assertEqual([item['path'] for item in dropped], ['tests/hidden/test_wrong.py'])
        self.assertIn('1 equals 2', dropped[0]['reason'])
        self.assertEqual(f.ledger['totals']['dropped_tests'], 1)
        self.assertEqual(f.ledger['dropped_tests'][0]['file'], 'tests/hidden/test_wrong.py')

    def test_retry_runs_attempt_two_of_the_same_revision(self):
        f = got('failures')
        self.assertEqual(f.retry.returncode, 0, f.retry.stdout + f.retry.stderr)
        events = f.events['f2']
        self.assertEqual(states(events), ['submitted', 'sealing', 'ready', 'running', 'failed', 'ready', 'running', 'verified'])
        runs = [e['facts']['run'] for e in events if e['state'] == 'running']
        self.assertEqual(runs, ['task-f2-r1', 'task-f2-r1-a2'])
        self.assertEqual(events[-1]['facts'].get('result_branch'), 'task/f2-r1-a2')
        self.assertEqual(f.f2_labels['attempt'], '2')
        self.assertIn('task-f2-r1-a2', f.runs)
        self.assertEqual(f.judged.returncode, 0, f.judged.stderr)
        self.assertNotIn('f2:failed', f.asks_after_judging, 'a judged ask is not asked again')
        self.assertIn('f3:failed', f.asks_after_judging)

    def test_return_then_a_higher_revision_starts_afresh(self):
        f = got('failures')
        self.assertEqual(f.returned.returncode, 0, f.returned.stderr)
        self.assertEqual(f.return_without_reason.returncode, 2)
        self.assertEqual(f.f3_again.returncode, 0, f.f3_again.stderr)
        self.assertEqual(f.resubmit_old.returncode, 2, 'revision 1 is returned; only a higher one is accepted')
        events = f.events['f3']
        self.assertEqual(states(events, 1)[-2:], ['failed', 'returned'])
        self.assertEqual([e for e in events if e['state'] == 'returned'][0]['facts']['reason'], 'the approach is wrong; the task is rewritten')
        self.assertEqual(states(events, 2)[0], 'submitted')
        self.assertEqual(states(events, 2)[-1], 'verified')
        self.assertIn('task-f3-r2', f.runs)

    def test_an_answer_to_a_live_runs_request_goes_to_that_run(self):
        f = got('failures')
        self.assertEqual(f.g_answer.returncode, 0, f.g_answer.stdout + f.g_answer.stderr)
        events = f.events['g']
        self.assertEqual(states(events)[-2:], ['running', 'verified'])
        self.assertEqual(len([e for e in events if e['state'] == 'running']), 1, 'the run was never stopped, so it was not started again')


class EndedRequests(unittest.TestCase):
    def test_a_returned_task_closes_its_open_request_and_asks_wait_does_not_return_for_it(self):
        f = got('ended_requests')
        self.assertEqual(len(f.before), 2, f.before)
        self.assertEqual(f.wait_before.returncode, 0, 'asks --wait returns at once while a request is open')
        self.assertEqual(f.returned.returncode, 0, f.returned.stdout + f.returned.stderr)
        self.assertIn('closed 1 open request of its runs as superseded (task-e1-r1:work-1)', f.returned.stdout)
        self.assertEqual(f.after_return, [f.before[1]], 'only the request of the other task is open')
        file = f.files['e1']
        self.assertEqual((file['state'], file['superseded_by']), ('superseded', 'queue return'))
        self.assertRegex(file['superseded_at'], r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$')
        self.assertEqual(f.wait_after.returncode, 3, 'nothing is open any more, so --wait runs out its time: ' + f.wait_after.stdout)
        self.assertIn('"timeout": true', f.wait_after.stdout)

    def test_a_cancelled_task_closes_its_open_request_too(self):
        f = got('ended_requests')
        self.assertEqual(f.cancelled.returncode, 0, f.cancelled.stdout + f.cancelled.stderr)
        self.assertIn('closed 1 open request of its runs as superseded (task-e2-r1:work-1)', f.cancelled.stdout)
        self.assertEqual(f.after_cancel, [])
        self.assertEqual((f.files['e2']['state'], f.files['e2']['superseded_by']), ('superseded', 'queue cancel'))

    def test_status_in_every_form_does_not_list_the_closed_requests(self):
        f = got('ended_requests')
        self.assertNotIn('task-e1-r1', f.status_after)
        self.assertNotIn('task-e2-r1', f.status_after)
        self.assertEqual(f.status_json_after, [])
        self.assertEqual(f.full_after, [])

    def test_requests_list_of_the_run_itself_shows_what_the_file_says(self):
        f = got('ended_requests')
        self.assertEqual(f.list_e1.returncode, 0, f.list_e1.stderr)
        listed = [json.loads(line) for line in f.list_e1.stdout.splitlines()]
        self.assertEqual([(item['id'], item['state']) for item in listed], [('work-1', 'superseded')])

    def test_a_request_written_by_hand_into_the_run_of_an_ended_task_is_no_ask(self):
        f = got('ended_requests')
        self.assertEqual(f.after_hand_written, [])
        self.assertEqual(f.wait_hand_written.returncode, 3, f.wait_hand_written.stdout)

    def test_retry_closes_the_open_requests_of_the_run_it_leaves_and_not_an_answered_one(self):
        f = got('ended_requests')
        self.assertEqual(f.e4_before, ['task-e4-r1:work-3'], 'the open request of a failed task is an ask; the answered one is not')
        self.assertEqual(f.e4_retry.returncode, 0, f.e4_retry.stdout + f.e4_retry.stderr)
        self.assertIn('closed 1 open request of its runs as superseded (task-e4-r1:work-3)', f.e4_retry.stdout)
        self.assertEqual((f.e4_files[3]['state'], f.e4_files[3]['superseded_by']), ('superseded', 'queue rule --retry'))
        self.assertEqual(f.e4_files[4]['state'], 'open', 'a request that was answered is left alone')
        self.assertNotIn('superseded_at', f.e4_files[4])

    def test_a_request_of_a_run_of_an_older_revision_is_no_ask(self):
        f = got('ended_requests')
        self.assertEqual(f.e5_before, ['task-e5-r1:work-5'])
        self.assertEqual(f.e5_returned.returncode, 0, f.e5_returned.stdout + f.e5_returned.stderr)
        self.assertEqual(f.e5_after, [], 'revision 2 is verified and revision 1 left an open request by hand')
        self.assertEqual(f.e5_full, [])


class Controls(unittest.TestCase):
    def test_cancel_and_return_stop_a_live_run_and_nothing_of_it_stays_live(self):
        f = got('controls')
        self.assertIn('cancelled', f.cancel.stdout)
        self.assertIn('returned', f.return_.stdout)
        self.assertTrue(f.stopped, 'the runs ended')
        self.assertEqual(f.alive_after, {'c1': False, 'c2': False}, 'the engines of both runs are gone')
        self.assertEqual(f.states['c1']['state'], 'cancelled')
        self.assertEqual(f.states['c2']['state'], 'returned')
        self.assertEqual(f.cancel_again.returncode, 1)
        self.assertEqual(next(e for e in f.events_c2 if e['state'] == 'returned')['facts']['reason'], 'the scope was wrong')
        self.assertEqual(f.events_c1[-1]['state'], 'cancelled')
        self.assertEqual(f.events_c1[-1]['who'], 'main-agent')
        self.assertEqual(states(f.events_c2, 2)[-1], 'verified', 'a higher revision started afresh')

    def test_hold_and_release(self):
        f = got('controls')
        self.assertIn('held', f.hold.stdout)
        self.assertEqual(f.hold_running.returncode, 0, 'a running task is marked to be held when its run ends')
        self.assertIn('held when its run ends', f.hold_running.stdout)
        held = {item['id']: item for item in f.c3_held['tasks']}['c3']
        self.assertEqual(held['state'], 'held')
        self.assertEqual(f.c3_folders, [], 'a held task does not start')
        self.assertIn('released', f.release.stdout)

    def test_pause_stops_new_stages_and_unpause_goes_on(self):
        f = got('controls')
        self.assertTrue(f.paused['paused'])
        paused = {item['id']: item for item in f.paused['tasks']}
        self.assertEqual(paused['c4']['state'], 'submitted', 'nothing starts while the queue is paused')
        self.assertEqual(paused['c3']['state'], 'submitted', 'a released task waits for unpause too')
        self.assertIn('goes on', f.unpause.stdout)
        self.assertIn(f.restarted['c3']['state'], ('running', 'verified'))

    def test_drain_exits_when_nothing_runs_and_starts_nothing_new(self):
        f = got('controls')
        self.assertEqual(f.c5, 'running')
        self.assertEqual(f.served[0], 0, f.served[2])
        self.assertIn('drained', f.served[1])
        self.assertEqual(f.final['c5']['state'], 'verified', 'the run that was live was waited for')
        self.assertEqual(f.final['c6']['state'], 'submitted', 'a task submitted after the drain did not start')
        self.assertEqual(f.c6_folder, [])
        self.assertTrue(f.pause_after_drain['paused'])
        self.assertTrue(f.pause_after_drain['draining'])


class Merging(unittest.TestCase):
    def test_a_verified_task_is_merged_one_at_a_time_in_the_order_they_were_verified(self):
        f = got('merging')
        self.assertEqual(f.tick1.returncode, 0, f.tick1.stderr)
        after = {item['id']: item for item in f.after1['tasks']}
        self.assertEqual(after['m2']['state'], 'merging', 'm2 was verified first; exit 3 keeps it merging')
        self.assertEqual(after['m1']['state'], 'verified', 'one at a time')
        self.assertEqual(after['m3']['state'], 'held')
        self.assertTrue(any('uncommitted changes in the way' in line for line in after['m2']['waits_for']), after['m2'])
        self.assertIn('merge-waiting', [item['kind'] for item in f.asks1])
        self.assertEqual([item['task'] for item in f.log[:3]], ['m2', 'm2', 'm1'], 'm2 once with exit 3, again with 0, then m1')
        self.assertEqual([item['code'] for item in f.log[:3]], [3, 0, 0])
        self.assertEqual(f.m2_m1['m1']['state'], 'done')

    def test_the_stage_is_called_with_the_task_file_the_attempt_the_target_and_the_project(self):
        f = got('merging')
        first = f.log[0]
        self.assertEqual((first['attempt'], first['target'], first['file'], first['report_only']), (1, 'main', 'r1.md', False))
        self.assertEqual(first['root'], os.path.realpath(f.s.folder))
        done = next(e for e in f.events['m1'] if e['state'] == 'done')
        self.assertEqual(done['facts']['merge'], {'merged': True, 'call': 1})
        self.assertEqual(states(f.events['m2'])[-3:], ['verified', 'merging', 'done'])

    def test_a_failed_merge_is_an_ask_and_an_answer_tries_again(self):
        f = got('merging')
        asks = {item['id']: item for item in f.asks_failed}
        self.assertIn('m4:merge-failed', asks)
        self.assertIn('the replay did not apply', asks['m4:merge-failed']['question'])
        self.assertIn('m4:merge-failed', f.status_text)
        self.assertEqual(f.mid['m4']['state'], 'done')
        calls = [item['code'] for item in f.log if item['task'] == 'm4']
        self.assertEqual(calls, [1, 0], 'not tried again until it was answered')

    def test_a_held_task_does_not_merge_until_released(self):
        f = got('merging')
        self.assertNotIn('"task": "m3"', '\n'.join(f.log_before_release))
        self.assertEqual(f.m3['m3']['state'], 'done')
        self.assertIn('m3', [item['task'] for item in f.log])

    def test_a_missed_experiment_waits_for_a_judgement_before_it_merges(self):
        f = got('merging')
        self.assertIn('m5:missed', f.missed_asks)
        calls = [(item['code'], item['report_only']) for item in f.log if item['task'] == 'm5']
        self.assertEqual(calls, [(0, True)], 'a missed experiment is merged as its report only')
        judged = [e for e in f.events['m5'] if e['facts'].get('judged')]
        self.assertEqual(judged[0]['facts']['judged'], 'missed')
        self.assertEqual(f.m5['m5']['state'], 'done')

    def test_a_refusal_of_the_merge_stage_is_an_ask_with_the_sentence(self):
        f = got('merging')
        self.assertIn('refused before anything started', f.refused_ask['question'])
        self.assertEqual([item['code'] for item in f.log if item['task'] == 'm6'], [2], 'not tried again until answered')

    def test_the_record_holds_the_merge_facts(self):
        f = got('merging')
        rows = {item['id']: item for item in f.tasks_table}
        self.assertEqual({name: item['state'] for name, item in rows.items()},
                         {**{name: 'done' for name in ('m1', 'm2', 'm3', 'm4', 'm5')}, 'm6': 'merging'})
        self.assertEqual(rows['m1']['outcome'], 'done')
        self.assertEqual(json.loads(rows['m1']['merge_facts']), {'merged': True, 'call': 1})


class RealMerge(unittest.TestCase):
    def test_two_tasks_go_from_submit_to_done_and_main_gets_two_commits_in_the_order_they_were_verified(self):
        f = got('real_merge')
        self.assertEqual(f.main, 'main')
        commits = [item.split('\x1f') for item in f.after_two.split('\x1e') if item.strip()]
        self.assertEqual(len(commits), 2, f.after_two)
        self.assertEqual(f.merges_two, '0', 'the branch stays linear')
        order = sorted(('r1', 'r2'), key=lambda name: next(e['t'] for e in f.events_two[name] if e['state'] == 'verified'))
        for found, name in zip(commits, order):
            self.assertIn(f'Task: {name} r1', found[3], 'each commit carries the trailer of its task')
            self.assertIn(f'Make the work of {name} exist', found[2])
        self.assertEqual(commits[1][1].strip(), commits[0][0].strip(), 'the second commit is on top of the first')
        self.assertEqual(commits[0][1].strip(), f.base)
        for name in ('r1', 'r2'):
            self.assertEqual(states(f.events_two[name])[-3:], ['verified', 'merging', 'done'])
        self.assertEqual(f.checkout_files, '', 'the owner checkout is clean: git moved it by fast-forward')

    def test_only_the_task_that_found_the_branch_moved_needs_a_merge_run(self):
        f = got('real_merge')
        order = sorted(('r1', 'r2'), key=lambda name: next(e['t'] for e in f.events_two[name] if e['state'] == 'verified'))
        self.assertEqual([run['name'] for run in f.runs_two], [f'merge-{order[1]}-r1'], 'the first moves main by itself, the second is checked again')
        self.assertTrue(all(run['verdict'] == 'verified' for run in f.runs_two))

    def test_a_conflict_with_what_the_owner_committed_is_joined_through_the_conflict_template(self):
        f = got('real_merge')
        self.assertEqual(f.r3_text.strip(), 'made by the stand-in', 'the worker joined the two files')
        self.assertEqual(f.reports['merge-r3-r1']['labels']['conflict'], 'yes')
        self.assertEqual(f.merge_json['merge-r3-r1']['conflict_files'], ['src/r3/work.txt'])
        self.assertEqual(f.reports['merge-r3-r1']['verdict'], 'verified')
        self.assertEqual(states(f.events['r3'])[-3:], ['verified', 'merging', 'done'])
        commits = [item.split('\x1f') for item in f.log.split('\x1e') if item.strip()]
        self.assertIn('Task: r3 r1', ' '.join(item[3] for item in commits))
        self.assertIn('src/r3/work.txt', f.final_files)

    def test_an_uncommitted_file_in_the_way_keeps_the_task_merging_with_the_sentence_and_an_ask(self):
        f = got('real_merge')
        self.assertEqual(f.blocked['r4']['state'], 'merging')
        item = {x['id']: x for x in f.waiting_status['tasks']}['r4']
        self.assertTrue(any('revert that change' in line or 'in the way' in line for line in item['waits_for']), item['waits_for'])
        self.assertIn(f.ask['kind'], ('merge-waiting',))
        self.assertIn('merge-waiting', f.status_text)
        self.assertEqual(f.owner_file, 'an uncommitted file of the owner\n', 'the owner file was never touched')
        self.assertEqual(f.end['r4']['state'], 'done')
        self.assertEqual(f.runs_after, f.runs_before, 'a later tick moved the same commit and started no new merge run')
        self.assertEqual(len(f.runs_before), 1)
        self.assertEqual(f.status_clean, '', 'after the owner removed the file the checkout is clean again')

    def test_the_record_counts_the_merge_runs_under_the_stage_merge(self):
        f = got('real_merge')
        stages = {item['run']: item for item in f.v_task_runs}
        self.assertEqual(sorted(stages), sorted(f.merge_runs))
        self.assertEqual(len(stages), 3, 'one for the second task, the conflict, and the blocked one')
        for item in stages.values():
            self.assertEqual((item['stage'], item['verdict']), ('merge', 'verified'))
            self.assertIsInstance(item['wall_seconds'], float, 'a number, not NULL; a clean merge may take less than the clock\'s step')
            self.assertGreaterEqual(item['wall_seconds'], 0)
        view = {item['id']: item for item in f.v_tasks}
        for name in ('r3', 'r4'):
            self.assertIsInstance(view[name]['seconds_merge'], float)
            self.assertGreaterEqual(view[name]['seconds_merge'], 0)
            self.assertEqual(view[name]['state'], 'done')
        self.assertIsNotNone(view['r3']['cost_merge_usd'], 'the conflict run has a model session with a cost')
        self.assertIsNone(view['r4']['cost_merge_usd'], 'a clean merge run has no model session: it adds nothing and proves nothing')
        self.assertEqual(sum(1 for item in view.values() if item['seconds_merge'] is not None), 3)


class MissingTemplate(unittest.TestCase):
    def test_submit_refuses_and_names_the_command_that_writes_the_missing_templates(self):
        f = got('missing_template')
        self.assertEqual(f.submit.returncode, 1)
        self.assertIn('merge-clean.md', f.submit.stderr)
        self.assertIn('task templates --write-missing', f.submit.stderr)
        self.assertEqual(f.listed, [], 'nothing was queued')

    def test_serve_pauses_the_queue_with_one_ask_and_no_task_fails(self):
        f = got('missing_template')
        self.assertIn('task templates --write-missing', f.serve.stdout)
        self.assertTrue(f.paused['paused'])
        asks = [a for a in f.asks if a['kind'] == 'templates']
        self.assertEqual(len(asks), 1, f.asks)
        self.assertIn('task templates --write-missing', asks[0]['question'])
        self.assertIn('PAUSED', f.status_text)
        self.assertNotIn('failed', [e['state'] for e in f.events])
        self.assertEqual([e['state'] for e in f.events if e['state']], ['submitted'])

    def test_with_the_template_back_and_unpaused_the_task_goes_on_to_done(self):
        f = got('missing_template')
        self.assertEqual(f.end['m1']['state'], 'done')


class BaselineLine(unittest.TestCase):
    def test_after_a_merge_status_prints_the_recorded_pass_for_the_new_tip(self):
        f = got('real_merge')
        self.assertIsNotNone(f.baseline_after_merge, 'the merge recorded the baseline of the new tip')
        self.assertEqual(f.baseline_after_merge['source'], 'merge')
        lines = [line for line in f.status_after_merge.splitlines() if line.startswith('baseline:')]
        self.assertEqual(len(lines), 1, f.status_after_merge)
        self.assertIn(f'passed on {f.main} {f.tip_two[:10]}', lines[0])
        self.assertRegex(lines[0], r'the merge of r[12] r1 checked the merged tree at \d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ')
        self.assertIn('whether the checks leave the tree clean was not checked', lines[0])
        self.assertNotIn('not checked yet', lines[0])
        self.assertEqual((f.json_after_merge['baseline']['source'], f.json_after_merge['baseline']['passed'], f.json_after_merge['baseline']['clean_checked']),
                         ('merge', True, False))
        self.assertRegex(f.json_after_merge['baseline']['task'], r'r[12] r1')
        self.assertEqual(f.json_after_merge['baseline']['tip'], f.tip_two)

    def test_a_full_check_is_printed_as_one_with_its_time_and_without_the_merge_caveat(self):
        f = got('real_merge')
        self.assertEqual(f.baseline_run.returncode, 0, f.baseline_run.stdout + f.baseline_run.stderr)
        lines = [line for line in f.status_run.splitlines() if line.startswith('baseline:')]
        self.assertEqual(len(lines), 1, f.status_run)
        self.assertIn(f'passed on {f.main} {f.base[:10]}: a full check', lines[0])
        self.assertRegex(lines[0], r'at \d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ')
        self.assertNotIn('merge', lines[0])
        baseline = f.json_run['baseline']
        self.assertEqual((baseline['source'], baseline['passed'], baseline['tip']), ('run', True, f.base))
        self.assertTrue(baseline['clean_checked'])

    def test_a_commit_by_the_owner_makes_status_say_not_checked_yet_and_not_have_not_passed(self):
        f = got('real_merge')
        self.assertIsNone(f.baseline_owner, 'nobody checked the tip the owner made')
        lines = [line for line in f.status_owner.splitlines() if line.startswith('baseline:')]
        self.assertEqual(len(lines), 1, f.status_owner)
        self.assertIn(f'not checked yet on {f.main} {f.owner_commit[:10]}', lines[0])
        self.assertNotIn('have not passed', f.status_owner)


class BaselineFault(unittest.TestCase):
    def test_a_fault_of_the_project_pauses_the_queue_and_does_not_return_the_task(self):
        f = got('baseline_fault')
        self.assertTrue(f.after['paused'])
        task = {item['id']: item for item in f.after['tasks']}['tokenizer-fix']
        self.assertEqual(task['state'], 'sealing')
        self.assertNotIn('returned', states(f.events_after))
        self.assertNotIn('seal_failures', ' '.join(json.dumps(e['facts']) for e in f.events_after))
        asks = [a for a in f.after['asks'] if a['kind'] == 'baseline']
        self.assertEqual(len(asks), 1)
        self.assertIn('baseline fault', asks[0]['question'])
        self.assertIn('docs/MISSING.md', asks[0]['question'], 'the sentence names the command that failed')
        self.assertIn('unpause', asks[0]['question'])
        self.assertIn(asks[0]['id'], f.text)
        self.assertIn('PAUSED', f.text)
        self.assertEqual(f.seal_runs, [], 'no seal run was started')

    def test_a_paused_queue_does_nothing_more_and_keeps_one_ask(self):
        f = got('baseline_fault')
        self.assertEqual(len(f.events_later), len(f.events_after), 'two more ticks wrote nothing')
        self.assertEqual([a['kind'] for a in f.asks_later], ['baseline'])

    def test_unpause_goes_on_and_the_task_is_verified(self):
        f = got('baseline_fault')
        self.assertIn('goes on', f.unpause.stdout)
        self.assertEqual(f.end['tokenizer-fix']['state'], 'verified')
        self.assertEqual(f.final['asks'], [])
        self.assertFalse(f.final['paused'])
        self.assertNotIn('returned', states(f.events_end))
        self.assertTrue(any('baseline is checked again' in str(e['why']) for e in f.events_end))


class MissingMainBranch(unittest.TestCase):
    """`[tasks] checks` is set and `[queue] main_branch` names a branch the repository does not have (here `trunk`, while there is only
    `main`): the status says so instead of "names no command", `submit` and `task merge --into` refuse with the same sentence, and
    `serve` pauses the queue with one ask."""

    def setUp(self):
        self.s = QScene(self, 'read = false\nmain_branch = "trunk"\n')
        self.sentence = 'the branch `trunk` of `[queue] main_branch` does not exist in this repository; the branches that do: main.'

    def test_status_says_the_branch_is_missing_and_not_that_no_command_is_named(self):
        s = self.s
        text = s.ok('status').stdout
        last = text.strip().splitlines()[-1]
        self.assertIn(self.sentence, last)
        self.assertIn('Set `main_branch` under `[queue]`', last)
        self.assertNotIn('names no command', text)
        data = s.st()
        self.assertIn(self.sentence, data['main_branch_fault'])
        self.assertIsNone(data['baseline'])

    def test_submit_refuses_with_the_sentence_and_queues_nothing(self):
        s = self.s
        done = s.submit(plain_task('one'))
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn(self.sentence, done.stderr)
        self.assertEqual(s.st()['tasks'], [])

    def test_serve_pauses_with_one_ask_that_has_the_sentence(self):
        s = self.s
        done = s.tick()
        self.assertIn(self.sentence, done.stdout)
        self.assertTrue(s.st()['paused'])
        asks = [a for a in s.asks() if a['kind'] == 'main-branch']
        self.assertEqual(len(asks), 1, s.asks())
        self.assertEqual(asks[0]['id'], 'queue:main-branch')
        self.assertIn(self.sentence, asks[0]['question'])
        self.assertEqual(len(s.asks()), 1)

    def test_the_list_of_branches_is_five_at_most(self):
        # (the class's scene has a missing branch; the scenes of the identity tests are their own)
        s = self.s
        for name in ('b1', 'b2', 'b3', 'b4', 'b5', 'b6'):
            s.git('branch', name)
        last = s.ok('status').stdout.strip().splitlines()[-1]
        self.assertIn('the branches that do: b1, b2, b3, b4, b5 (and 2 more).', last)

    def test_task_merge_into_a_missing_branch_is_refused_with_the_same_sentence(self):
        s = self.s
        done = s.task('merge', s.task_file, '--into', 'trunk')
        self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
        text = done.stdout + done.stderr
        self.assertIn('the branch `trunk` named by `--into` does not exist in this repository; the branches that do: main.', text)
        self.assertIn('Set `main_branch` under `[queue]`', text)


class Basics(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        support.quiet_resource_warnings()
        cls.s = QScene(ts.Hold(cls.addClassCleanup), 'read = false\n')

    def test_status_json_has_a_version_and_the_documented_fields(self):
        s = QScene(self, 'read = false\n')
        data = s.st()
        self.assertEqual(data['version'], 2)
        for key in ('project', 'queue', 'dispatcher', 'paused', 'draining', 'max_running', 'merge', 'running', 'asks', 'tasks'):
            self.assertIn(key, data)
        self.assertEqual(data['max_running'], 3)
        self.assertEqual(data['merge'], 'off')
        self.assertEqual(data['dispatcher']['running'], False)
        self.assertEqual(data['tasks'], [])
        asks = json.loads(s.ok('asks', '--json').stdout)
        self.assertEqual((asks['version'], asks['asks']), (1, []))
        self.assertIn('(no open asks)', s.ok('asks').stdout)
        self.assertIn('(none)', s.ok('status').stdout)
        self.assertEqual(data['baseline']['passed'], False)
        self.assertEqual(len(data['baseline']['tip']), 40)
        last = s.ok('status').stdout.strip().splitlines()[-1]
        self.assertTrue(last.startswith('baseline: not checked yet on main'), last)

    def test_a_submitted_task_shows_in_status_with_its_fields(self):
        s = self.s
        done = s.submit(plain_task('shown', header='budget_usd: 1.0\n'))
        self.assertEqual(done.returncode, 0, done.stderr)
        item = s.tasks()['shown']
        for key in ('id', 'revision', 'type', 'title', 'state', 'since', 'attempt', 'run', 'slot', 'depends_on', 'write_scope', 'waits_for',
                    'last_event', 'result_branch', 'result_commit', 'held_from'):
            self.assertIn(key, item)
        self.assertEqual((item['state'], item['revision'], item['write_scope']), ('submitted', 1, ['src/shown/']))
        self.assertEqual(item['last_event']['who'], 'main-agent')
        self.assertTrue(os.path.isfile(os.path.join(s.queue_dir, 'tasks', 'shown', 'r1.md')))
        again = s.submit(plain_task('shown'), 'shown-again.md')
        self.assertEqual(again.returncode, 2)
        self.assertEqual(len(s.events('shown')), 1, 'a refused submit writes nothing')

    def test_a_task_that_owns_the_hidden_tests_folder_is_refused(self):
        s = self.s
        for scope in ('tests/hidden/', 'tests/', 'tests/hidden/extra/'):
            done = s.submit(plain_task('owner-' + str(abs(hash(scope))), scope=[scope]))
            self.assertEqual(done.returncode, 2, scope)
            self.assertIn('hidden tests folder `tests/hidden/`', done.stderr)
        ok = s.submit(plain_task('fine-scope', scope=['tests/index/', 'src/fine/']))
        self.assertEqual(ok.returncode, 0, ok.stderr)

    def test_by_is_recorded_and_a_command_that_does_not_apply_is_refused(self):
        s = self.s
        s.submit(plain_task('byname'))
        done = s.q('hold', 'byname', '--by', 'the-owner')
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(s.events('byname')[-1]['who'], 'the-owner')
        self.assertEqual(s.q('release', 'shown').returncode, 1)
        self.assertIn('no task', s.q('hold', 'nothing-here').stderr)
        self.assertEqual(s.q('done', 'byname').returncode, 1)
        self.assertEqual(s.q('rule', 'byname').returncode, 2)

    def test_the_queue_table_is_checked_by_config(self):
        s = self.s
        shown = s.pangoloop('config')
        self.assertEqual(shown.returncode, 0, shown.stderr)
        path = os.path.join(s.folder, 'pangoloop.toml')
        with open(path) as handle:
            original = handle.read()
        try:
            for bad, word in (('max_running = 0', 'max_running'), ('merge = "sometimes"', 'merge'), ('colour = 1', 'queue'),
                              ('ask_wait_hours = "soon"', 'ask_wait_hours')):
                with open(path, 'w') as handle:
                    handle.write(original.replace('read = false', 'read = false\n' + bad))
                done = s.pangoloop('config')
                self.assertEqual(done.returncode, 2, bad)
                self.assertIn(word, done.stderr)
        finally:
            with open(path, 'w') as handle:
                handle.write(original)

    def test_help_and_the_known_command(self):
        s = self.s
        done = s.pangoloop('queue', '--help')
        self.assertEqual(done.returncode, 0)
        for word in ('submit', 'status', 'asks', 'answer', 'hold', 'release', 'return', 'rule', 'cancel', 'pause', 'unpause', 'drain',
                     'done', 'plan', 'ledger', 'serve'):
            self.assertIn(word, done.stdout)
        self.assertEqual(s.pangoloop('queue').returncode, 2)
        self.assertEqual(s.pangoloop('queue', 'nothing').returncode, 2)
        planned = s.q('plan', s.task_file)
        self.assertEqual(planned.returncode, 0, planned.stdout + planned.stderr)
        self.assertIn('### visible-tests', planned.stdout)


STAGE_NAMES = ['read', 'seal', 'run', 'hidden', 'merge']
STAGE_STATES = {'not_reached', 'live', 'done', 'failed', 'waiting', 'asks'}
ADDED_TO_A_TASK = {'events', 'stages', 'runs', 'limit', 'stop', 'ask_ids', 'blocks'}


def task_of(data, name):
    return next(item for item in data['tasks'] if item['id'] == name)


def settled(value):
    """The document without its time and with every fraction of a second (a float) set to 0: two documents taken one after the other are
    equal then when nothing but time passed."""
    if isinstance(value, dict):
        return {key: settled(item) for key, item in value.items() if key != 'as_of'}
    if isinstance(value, list):
        return [settled(item) for item in value]
    return 0.0 if isinstance(value, float) else value


class QueueData(unittest.TestCase):
    """`queue status --json --full` and `GET /api/queue`: the document of the page (pangoloop/queuedata.py says every rule)."""

    def test_every_key_of_status_data_is_kept_and_the_new_ones_are_added(self):
        f = got('main_flow')
        plain, full = f.plain_json, f.full
        self.assertEqual(set(full) - set(plain), {'plain_runs', 'totals', 'timeline', 'as_of'})
        for key in plain:
            if key not in ('tasks', 'asks'):
                self.assertEqual(full[key], plain[key], key)
        self.assertEqual([ask['id'] for ask in full['asks']], [ask['id'] for ask in plain['asks']])
        self.assertEqual([item['id'] for item in full['tasks']], [item['id'] for item in plain['tasks']])
        for old, new in zip(plain['tasks'], full['tasks']):
            for key, value in old.items():
                self.assertEqual(new[key], value, (old['id'], key))
            self.assertEqual(set(new) - set(old), ADDED_TO_A_TASK)
        self.assertNotIn('totals', plain, 'the plain form is what it was')
        self.assertNotIn('timeline', plain)

    def test_the_full_form_needs_json_and_the_plain_form_has_none_of_it(self):
        f = got('main_flow')
        refused = f.s.q('status', '--full')
        self.assertEqual(refused.returncode, 2, refused.stdout + refused.stderr)
        self.assertIn('--json', refused.stderr)
        self.assertIn('[--json [--full]]', f.s.q('--help').stdout)

    def test_a_task_that_has_no_run_yet_has_five_stages_and_no_runs(self):
        overlap, controls, blocked = got('overlap_and_depends'), got('controls'), got('blocked_dependency')
        for name, data, state, stage in (('over2', overlap.early_full, 'ready', 'run'), ('zed', overlap.early_full, 'ready', 'run'),
                                         ('c4', controls.paused_full, 'submitted', 'seal'), ('wb', blocked.blocked_full, 'blocked', 'seal')):
            item = task_of(data, name)
            self.assertEqual(item['state'], state, name)
            self.assertEqual(list(item['stages']), STAGE_NAMES, name)
            self.assertEqual(item['runs'], [], name)
            self.assertTrue(item['waits_for'], name)
            self.assertIsNone(item['limit'])
            self.assertIsNone(item['stop'])
            self.assertEqual(item['stages'][stage]['state'], 'waiting', (name, item['stages']))
            self.assertEqual(item['stages']['hidden']['state'], 'not_reached')
            self.assertIsNone(item['stages']['hidden']['seconds'], 'the hidden check has not run: no number, not 0')
            self.assertTrue(all(one['state'] in STAGE_STATES for one in item['stages'].values()), item['stages'])
            self.assertEqual(item['events'][-1]['open'], True)
            self.assertGreaterEqual(item['events'][-1]['seconds'], 0)
        waits = task_of(controls.paused_full, 'c4')['stages']['seal']['waited_seconds']
        self.assertGreater(waits, 0, 'the time in `submitted` is waiting time of the next stage')

    def test_blocks_is_the_reverse_of_waits_for(self):
        overlap, blocked = got('overlap_and_depends').early_full, got('blocked_dependency').blocked_full
        self.assertEqual(task_of(overlap, 'over1')['blocks'], ['over2', 'zed'])
        self.assertEqual(task_of(overlap, 'over2')['blocks'], [])
        self.assertEqual(task_of(blocked, 'wa')['blocks'], ['wb'])
        self.assertIn('the earlier task wa', task_of(blocked, 'wb')['waits_for'][0])
        for data in (overlap, blocked):
            for item in data['tasks']:
                for name in item['blocks']:
                    self.assertIn(item['id'], ' '.join(task_of(data, name)['waits_for']), (item['id'], name))

    def test_a_task_through_every_stage_to_done_with_reading_and_merging_on(self):
        f = got('blocked_dependency')
        item = task_of(f.end_full, 'wb')
        self.assertEqual(item['state'], 'done')
        for name in STAGE_NAMES:
            self.assertEqual(item['stages'][name]['state'], 'done', (name, item['stages']))
            self.assertIsInstance(item['stages'][name]['seconds'], float, name)
        self.assertEqual([run['stage'] for run in item['runs']], ['seal', 'run'], 'the seal run (read from the record) and the task run')
        self.assertEqual([run['verdict'] for run in item['runs']], ['verified'] * 2)
        self.assertTrue(all(run['live'] is False and run['slot'] is not None for run in item['runs']), 'a finished run keeps its slot')
        self.assertEqual(item['stages']['run']['seconds'], item['runs'][1]['working_seconds'])
        self.assertEqual([event['state'] for event in item['events'] if event['state']][-1], 'done')
        self.assertEqual(len(item['events']), len(f.events['wb']), 'every event, notes included')
        self.assertEqual(item['events'][-1], {'at': f.events['wb'][-1]['at'], 'state': 'done', 'who': 'dispatcher',
                                                'why': f.events['wb'][-1]['why'], 'seconds': None, 'open': False})
        self.assertTrue(all(event['why'] == raw['why'] for event, raw in zip(item['events'], f.events['wb'])), 'the whole text')
        self.assertIsNone(item['stop'])
        self.assertEqual(task_of(f.end_full, 'wa')['stages']['merge']['state'], 'done')
        lanes = {span['lane'] for span in f.end_full['timeline'] if span['task'] == 'wb'}
        self.assertEqual(lanes, {'read', 'seal', 'run'})
        merged = got('real_merge').end_full   # a merge that replays the commit is a run of its own, in order after the task's run
        self.assertEqual([run['stage'] for run in task_of(merged, 'r3')['runs']], ['run', 'merge'])
        spans = [span for span in merged['timeline'] if span['task'] == 'r3' and span['lane'] == 'merge']
        self.assertEqual([span['run'] for span in spans], ['merge-r3-r1'])
        self.assertIsNotNone(spans[0]['slot'])
        self.assertEqual(task_of(merged, 'r3')['stages']['merge']['state'], 'done')
        for span in f.end_full['timeline']:
            self.assertEqual(set(span), {'lane', 'slot', 'task', 'run', 'stage', 'started', 'ended', 'state'})
            self.assertIsNotNone(span['ended'], 'nothing is live at the end')

    def test_the_hidden_check_is_the_node_that_runs_the_sealed_tests_and_its_failed_round_is_counted(self):
        f = got('main_flow')
        tokenizer = task_of(f.full, 'tokenizer-fix')
        self.assertEqual(tokenizer['stages']['hidden']['state'], 'done')
        self.assertEqual(tokenizer['stages']['hidden']['failed_rounds'], 1, 'the hidden test failed first and passed after a repair round')
        self.assertEqual(task_of(f.full, 'gamma')['stages']['hidden']['failed_rounds'], 0)
        self.assertIsNone(tokenizer['stages']['hidden']['attempts'])
        self.assertEqual([stage for stage in STAGE_NAMES if tokenizer['stages'][stage]['state'] == 'done'], ['read', 'seal', 'run', 'hidden'])
        self.assertEqual(tokenizer['stages']['merge']['state'], 'waiting', 'verified, and the queue does not merge: the owner does')
        seals = [span for span in f.full['timeline'] if span['task'] == 'tokenizer-fix' and span['lane'] == 'seal']
        self.assertEqual([(span['run'], span['stage'], span['state']) for span in seals], [('seal-tokenizer-fix-r1', 'seal', 'verified')])
        self.assertIsNotNone(seals[0]['slot'])
        self.assertEqual([run['stage'] for run in tokenizer['runs']], ['seal', 'run'], 'seal runs come first')
        self.assertIsNone(tokenizer['stages']['merge']['waited_seconds'], 'that wait is not the queue\'s')
        from pangoloop import queuedata
        folder = support.temp_dir(self)
        plan = os.path.join(folder, 'plan.md')
        shipped = h.SCRIPT_PLAN.replace('- VERIFY: `true`', "- VERIFY: `pangoloop sealed run key-r1 -- 'true'`")
        for text, expected in ((shipped, ['accept']), (h.SCRIPT_PLAN, []),
                               (h.SCRIPT_PLAN.replace('- STEPS: run `true`', "- STEPS: run `pangoloop sealed run key-r1 -- 'true'`"), [])):
            with open(plan, 'w') as handle:
                handle.write(text)
            self.assertEqual(queuedata.hidden_nodes(folder), expected, 'an acceptance node whose VERIFY runs `sealed run`; a script step is not it')

    def test_a_task_with_two_run_attempts_lists_both(self):
        f = got('failures')
        item = task_of(f.end_full, 'f2')
        runs = [run for run in item['runs'] if run['stage'] == 'run']
        self.assertEqual([run['run'] for run in runs], ['task-f2-r1', 'task-f2-r1-a2'])
        self.assertEqual([run['attempt'] for run in runs], [1, 2])
        self.assertEqual([run['verdict'] for run in runs], ['not_verified', 'verified'])
        self.assertEqual(item['stages']['run']['attempts'], 2)
        self.assertEqual(item['stages']['run']['seconds'], round(sum(run['working_seconds'] for run in runs), 1))
        self.assertEqual(item['limit']['run'], 'task-f2-r1-a2', 'the limit and the time used are those of the last run')
        self.assertIsNone(task_of(f.end_full, 'g')['stages']['run']['attempts'])

    def test_a_failed_task_has_the_sentences_of_its_stop_and_its_ask(self):
        data = got('failures').together_full
        for name in ('f1', 'f2', 'f3'):
            item = task_of(data, name)
            self.assertEqual(item['state'], 'failed')
            self.assertEqual(item['stages']['run']['state'], 'failed')
            self.assertEqual(item['stop'][0], item['events'][-1]['why'], 'the engine\'s own sentence for the end of the run')
            self.assertIn(f'`queue rule {name} --retry`', item['stop'][-1])
            self.assertEqual(item['ask_ids'], [f'{name}:failed'])
            self.assertIn(f'{name}:failed', [ask['id'] for ask in data['asks']])
        self.assertEqual(task_of(data, 'f1')['stages']['hidden']['state'], 'failed', 'the sealed tests failed')
        self.assertGreaterEqual(task_of(data, 'f1')['stages']['hidden']['failed_rounds'], 1)
        self.assertEqual(task_of(data, 'f2')['stages']['hidden']['state'], 'not_reached', 'the work failed before the hidden check')
        self.assertIsNone(task_of(data, 'g')['stop'])

    def test_an_open_ask_of_a_live_run_is_the_state_asks_of_the_run_stage(self):
        data = got('failures').together_full
        item = task_of(data, 'g')
        ids = [ask['id'] for ask in data['asks'] if ask['task'] == 'g']
        self.assertEqual(len(ids), 1)
        self.assertEqual(item['state'], 'running')
        self.assertEqual(item['ask_ids'], ids)
        self.assertEqual(item['stages']['run']['state'], 'asks')
        run = item['runs'][0]
        self.assertTrue(run['live'])
        self.assertEqual(run['open_requests'], 1)
        self.assertIn('waiting for human', [node['state'] for node in run['nodes']])
        waits = [span for span in data['timeline'] if span['task'] == 'g' and span['state'] == 'waiting_for_answer']
        self.assertEqual(len(waits), 1)
        self.assertEqual((waits[0]['lane'], waits[0]['run'], waits[0]['ended'], waits[0]['slot']), ('run', 'task-g-r1', None, run['slot']))
        live = [span for span in data['timeline'] if span['task'] == 'g' and span['state'] == 'live']
        self.assertEqual([span['ended'] for span in live], [None], 'a live span has no end')

    def test_a_waiting_task_and_the_three_kinds_of_seconds_kept_apart(self):
        data = got('waiting').waiting_full
        asker = task_of(data, 'asker')
        self.assertEqual(asker['state'], 'waiting')
        self.assertEqual(asker['stages']['run']['state'], 'asks')
        self.assertFalse(asker['runs'][0]['live'])
        self.assertEqual(asker['runs'][0]['verdict'], 'no_answer_from_human')
        self.assertGreater(asker['runs'][0]['waited_seconds'], 0)
        totals = data['totals']
        self.assertEqual(totals['tasks_by_state'], {'running': 1, 'waiting': 1})
        stay = lambda states: sum(event['seconds'] for item in data['tasks'] for event in item['events'] if event['state'] in states)   # noqa: E731
        answers = sum(run['waited_seconds'] for item in data['tasks'] for run in item['runs']) + stay(('waiting',))
        self.assertAlmostEqual(totals['waited_for_answers_seconds'], answers, delta=0.5)
        self.assertGreaterEqual(totals['waited_for_answers_seconds'], asker['runs'][0]['waited_seconds'])
        self.assertAlmostEqual(totals['waited_in_queue_seconds'], stay(('submitted', 'blocked', 'ready')), delta=0.5)
        worked = [item['stages'][stage]['seconds'] for item in data['tasks'] for stage in ('read', 'seal', 'run', 'merge')]
        self.assertAlmostEqual(totals['working_seconds'], sum(seconds for seconds in worked if seconds is not None), delta=0.5)
        # The two totals are checked above against their own sources. They are not compared with each other: both are rounded to a tenth of a
        # second and under load they came out equal twice (3.5 and 3.5), which says nothing about how they are counted.
        self.assertEqual(sum(totals['tasks_by_state'].values()), len(data['tasks']))

    def test_a_merge_that_waits_for_the_owner_is_an_ask_of_the_merge_stage(self):
        item = task_of(got('real_merge').waiting_full, 'r4')
        self.assertEqual(item['state'], 'merging')
        self.assertEqual(item['ask_ids'], ['r4:merge-waiting'])
        self.assertEqual({name: item['stages'][name]['state'] for name in STAGE_NAMES},
                         {'read': 'not_reached', 'seal': 'done', 'run': 'done', 'hidden': 'done', 'merge': 'asks'})
        self.assertEqual(task_of(got('real_merge').end_full, 'r4')['stages']['merge']['state'], 'done')

    def test_a_held_task_stands_where_it_stood_and_a_cancelled_one_ended_in_its_stage(self):
        controls = got('controls')
        held = task_of(controls.c3_held_full, 'c3')
        self.assertEqual(held['state'], 'held')
        self.assertEqual([name for name in STAGE_NAMES if held['stages'][name]['state'] == 'waiting'], ['seal'])
        self.assertIsNone(held['stop'], 'held before it ever ran: no run to say why it stopped')
        cancelled = task_of(controls.paused_full, 'c1')
        self.assertEqual(cancelled['state'], 'cancelled')
        self.assertEqual({name: cancelled['stages'][name]['state'] for name in ('read', 'seal', 'run', 'merge')},
                         {'read': 'not_reached', 'seal': 'done', 'run': 'failed', 'merge': 'not_reached'})
        self.assertIn(cancelled['stages']['hidden']['state'], ('not_reached', 'failed', 'done'),
                      'it depends on the node the stop found (a fast machine ends the hidden node before the stop)')
        self.assertIsNone(cancelled['events'][-1]['seconds'], 'a task that is over does not go on staying in a state')
        self.assertFalse(cancelled['events'][-1]['open'])

    def test_a_run_made_with_plain_run_is_listed_apart_from_the_tasks(self):
        f = got('places')
        self.assertEqual(f.plain.returncode, 0, f.plain.stdout + f.plain.stderr)
        self.assertEqual(f.full['plain_runs'], [{'name': 'plainrun', 'state': 'verified', 'verdict': 'verified',
                                                 'started': f.full['plain_runs'][0]['started'], 'live': False}])
        self.assertTrue(f.full['plain_runs'][0]['started'])
        self.assertNotIn('plainrun', [run['run'] for item in f.full['tasks'] for run in item['runs']])
        self.assertNotIn('plainrun', [span['run'] for span in f.full['timeline']])
        self.assertTrue(all(item['runs'] for item in f.full['tasks']))

    def test_a_cost_that_is_not_known_is_null_with_its_words_and_the_numbers_are_the_reports(self):
        f = got('no_prices')
        runs = {run['run']: run for item in f.full['tasks'] for run in item['runs']}
        task_run = runs['task-n1-r1']
        self.assertIsNone(task_run['cost_usd'], 'not 0')
        self.assertTrue(task_run['cost_text'].startswith('not known'), task_run['cost_text'])
        self.assertIn('no price', task_run['cost_unknown_reason'])
        merge = merge_run_of(runs)
        self.assertEqual(merge['cost_usd'], 0.0)
        self.assertIn('no model session ran', merge['cost_text'])
        totals = f.full['totals']
        self.assertIsNone(totals['cost_usd'])
        self.assertFalse(totals['cost_partial'], 'a known part of 0 says nothing')
        self.assertTrue(totals['cost_text'].startswith('not known'), totals['cost_text'])
        rows = {row['run']: row for row in f.v_runs}
        for name, run in runs.items():
            report, row = f.reports[name], rows[name]
            for key in ('wall_seconds', 'waited_seconds', 'working_seconds', 'slot'):
                self.assertEqual(run[key], report[key], (name, key))
            self.assertEqual(run['cost_usd'], report['cost']['usd'], name)
            self.assertEqual((run['wall_seconds'], run['waited_seconds'], run['working_seconds'], run['cost_usd'], run['cost_unknown_reason']),
                             (row['wall_seconds'], row['waited_seconds'], row['working_seconds'], row['cost_usd'], row['cost_unknown_reason']), name)
            self.assertEqual(str(run['slot']), str(row['slot']))
            self.assertEqual(run['verdict'], report['verdict'])
            self.assertEqual([node['id'] for node in run['nodes']], [node['id'] for node in report['nodes']])

    def test_the_merge_run_is_found_by_its_stage_whichever_task_merged_second(self):
        run = {'stage': 'run', 'cost_usd': None}
        for second in ('n1', 'n2'):
            first = 'n2' if second == 'n1' else 'n1'
            runs = {f'task-{first}-r1': run, f'task-{second}-r1': run, f'merge-{second}-r1': {'stage': 'merge', 'cost_usd': 0.0}}
            self.assertEqual(merge_run_of(runs)['cost_usd'], 0.0, second)
        with self.assertRaises(AssertionError):
            merge_run_of({'task-n1-r1': run})   # a first merge needs no run: no merge run at all is a fault of the scenario, said plainly

    def test_get_api_queue_is_the_document_of_the_full_status(self):
        f = got('no_prices')
        code, body = f.api
        self.assertEqual(code, 200)
        self.assertEqual(settled(body), settled(f.api_full))
        self.assertEqual(set(body['tasks'][0]) & ADDED_TO_A_TASK, ADDED_TO_A_TASK)

    def test_a_project_with_no_queue_gives_a_null_queue(self):
        s = QScene(self)
        code, body = s.api_queue()
        self.assertEqual((code, body), (200, {'queue': None}))
        s.ok('pause')   # a queue folder with no task submitted is no queue yet
        self.assertEqual(s.api_queue(), (200, {'queue': None}))

    def test_a_finished_runs_facts_are_kept_until_its_files_change(self):
        from pangoloop import queuedata
        f = got('no_prices')
        folder = f.s.run_folder('task-n1-r1')
        first = queuedata.load_run(folder)
        self.assertIs(queuedata.load_run(folder), first, 'the same facts, not read again')
        later = time.time() + 5
        os.utime(os.path.join(folder, 'result.json'), (later, later))
        again = queuedata.load_run(folder)
        self.assertIsNot(again, first)
        self.assertEqual(again['data']['run'], first['data']['run'])


class QueueDocumentCostTests(unittest.TestCase):
    """What one making of the page's document costs is counted, never timed: each task file is parsed at most once, and at most a few
    `ps` processes are started, however many tasks and runs the queue has."""

    def make(self, scene):
        from unittest import mock
        from pangoloop import queue, taskstages, tasks
        parsed, started = [], []
        real_parse, real_run = tasks.parse, subprocess.run

        def parse(text, path=None):
            parsed.append(path)
            return real_parse(text, path)

        def run(*args, **kwargs):
            if args and isinstance(args[0], list) and args[0][:1] == ['ps']:
                started.append(args[0])
            return real_run(*args, **kwargs)

        with mock.patch.dict(os.environ, {**scene.env, 'PANGOLOOP_PROJECT': scene.folder}), mock.patch.object(tasks, 'parse', parse), \
                mock.patch.object(subprocess, 'run', run), mock.patch.dict(taskstages._TASKS, clear=True):
            here = os.getcwd()
            os.chdir(scene.folder)
            try:
                self.assertIsNotNone(queue.document()['queue'] or None, 'the scene has a queue')
                first = (list(parsed), list(started))
                del parsed[:], started[:]
                queue.document()
            finally:
                os.chdir(here)
            return first, (list(parsed), list(started))

    def test_one_making_parses_each_task_file_at_most_once(self):
        scene = QScene(self, 'read = false\nmax_running = 1\nmax_sealing = 1\n')
        for name in ('a', 'b', 'c', 'd', 'e'):
            scene.ok('submit', scene.write_task(f'{name}.md', plain_task(name, scope=['src/shared/', f'src/{name}/'])))
        (parsed, started), (again_parsed, again_started) = self.make(scene)
        self.assertGreaterEqual(len(parsed), 5, 'a scene with several task files')
        self.assertEqual(len(parsed), len(set(parsed)), 'no file twice')
        self.assertEqual(started, [], 'no engine, no ps')
        self.assertEqual(again_parsed, [], 'a file that did not change is not parsed again')

    def test_many_engines_are_asked_about_with_one_ps(self):
        from unittest import mock
        from pangoloop import resume, status
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        sleepers = [subprocess.Popen(['sleep', '30']) for _ in range(6)]
        self.addCleanup(lambda: [(one.kill(), one.wait()) for one in sleepers])
        runs = []
        for number, sleeper in enumerate(sleepers):
            run = os.path.join(folder, f'run{number}')
            os.makedirs(run)
            with open(os.path.join(run, 'lock.json'), 'w') as handle:
                json.dump({'pid': sleeper.pid, 'process_started': resume._ps(sleeper.pid, 'lstart')}, handle)
            runs.append(run)
        started, real_run = [], subprocess.run

        def run(*args, **kwargs):
            if args and isinstance(args[0], list) and args[0][:1] == ['ps']:
                started.append(args[0])
            return real_run(*args, **kwargs)

        with mock.patch.object(subprocess, 'run', run), resume.liveness_memo():
            self.assertTrue(all(status.engine_alive(one) for one in runs))
            self.assertTrue(all(status.engine_alive(one) for one in runs), 'asked again: the same answers')
        self.assertEqual(len(started), 1, started)
        sleepers[0].kill()
        sleepers[0].wait()
        self.assertFalse(status.engine_alive(runs[0]), 'outside the block a process that ended is seen at once')
        self.assertTrue(status.engine_alive(runs[1]))

    def test_the_memo_of_liveness_lasts_for_its_block_only(self):
        from unittest import mock
        from pangoloop import resume
        asked = []
        with mock.patch.object(resume, '_alive', lambda pid, started, memo=None: asked.append(pid) or True):
            self.assertTrue(resume.process_alive(os.getpid()))
            self.assertTrue(resume.process_alive(os.getpid()))
            self.assertEqual(len(asked), 2, 'outside a block every question is asked')
            del asked[:]
            with resume.liveness_memo():
                resume.process_alive(os.getpid())
                resume.process_alive(os.getpid())
                with resume.liveness_memo():
                    resume.process_alive(os.getpid())
                self.assertEqual(len(asked), 1)
            resume.process_alive(os.getpid())
            self.assertEqual(len(asked), 2, 'after the block the answer is asked for again')

    def test_a_changed_task_file_is_parsed_again_and_each_caller_has_its_own_copy(self):
        from pangoloop import taskstages
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        path = os.path.join(folder, 'a.md')
        with open(path, 'w') as handle:
            handle.write(plain_task('a'))
        first = taskstages.load_task(path)
        first.title = 'damaged by a caller'
        first.write_scope.append('elsewhere/')
        second = taskstages.load_task(path)
        self.assertEqual(second.title, 'Make the work of a exist')
        self.assertEqual(second.write_scope, ['src/a/'])
        with open(path, 'w') as handle:
            handle.write(plain_task('a', folder='src/other/'))
        self.assertEqual(taskstages.load_task(path).write_scope, ['src/other/'])


class MergeWithoutAnIdentityTests(unittest.TestCase):
    """`merge = "auto"` in a project folder with no git identity: every merge would be refused when its task is verified, perhaps an hour
    after submit. `status` and the start of `serve` say so at once, with the commands that set it."""

    def test_status_and_serve_say_it_before_any_task_is_verified(self):
        s = QScene(self, 'read = false\nmerge = "auto"\n', identity=False)
        data = s.st()
        self.assertEqual(data['merge'], 'auto')
        for word in ('no git identity', 'user.name', 'user.email', 'git config user.name "..."'):
            self.assertIn(word, data['merge_fault'])
        lines = s.ok('status').stdout.splitlines()
        self.assertTrue(lines[1].startswith('merge: every merge will be refused until this is set: the project has no git identity'), lines[:3])
        said = s.tick().stdout
        self.assertIn('pangoloop queue: every merge will be refused until this is set: the project has no git identity', said)
        self.assertFalse(s.st()['paused'], 'reading, sealing and runs go on; only the merge needs it')
        s.git('config', 'user.name', 'Owner One')
        self.assertIn('user.email', s.st()['merge_fault'])
        self.assertNotIn('user.name', s.st()['merge_fault'].split('not set')[0])
        s.git('config', 'user.email', 'owner@example.test')
        self.assertIsNone(s.st()['merge_fault'])
        self.assertNotIn('every merge will be refused', s.ok('status').stdout + s.tick().stdout)

    def test_with_merge_off_nothing_is_said(self):
        s = QScene(self, 'read = false\nmerge = "off"\n', identity=False)
        self.assertIsNone(s.st()['merge_fault'])
        self.assertNotIn('every merge', s.ok('status').stdout + s.tick().stdout)


if __name__ == '__main__':
    unittest.main()
