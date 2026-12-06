"""The stages of one task as commands (`pangoloop task check|plan|read|seal|run|finish`): the templates and roles `init` writes, the
`[tasks]` settings, and a task taken from its file to a verified branch with a stand-in for the model (tests/task_stub.py).

The project is a small text-indexing repository made by `pangoloop init`; its checks are shell commands. The hidden tests carry a
marker text, and after a seal the marker must be in the sealed store and nowhere in the project (files, run folders, branches, refs)."""
import concurrent.futures
import contextlib
import json
import os
import subprocess
import sys
import time
import types
import unittest

import project_helpers as h
import support
from pangoloop import example_roles, sealed, store, taskstages

STUB = os.path.join(support.ROOT, 'tests', 'task_stub.py')
SECRET = 'HIDDEN_TEXT_5521_DO_NOT_LEAK'

BASE_FILES = {
    'src/index/text/tok.py': 'def tokenize(text):\n    return text.split()\n',
    'tests/index/test_base.py': ("import os\nimport sys\nimport unittest\n\n"
                                 "sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '..', 'src'))\n"
                                 "from index.text.tok import tokenize\n\n\nclass Base(unittest.TestCase):\n"
                                 "    def test_words(self):\n        self.assertEqual(tokenize('a b'), ['a', 'b'])\n"),
    'docs/RULES.md': 'Words are split on white space.\n',
    'src/index/search/verdict': 'missed\n',
    'bench/measure.sh': ('#!/bin/sh\n# usage: measure.sh --seeds 1,2,3 ; prints how many seeds and the outcome, never the seeds\n'
                         'echo "measured $(echo "$2" | tr "," "\\n" | wc -l | tr -d " ") seeds"\n'
                         'echo "PANGOLOOP-OUTCOME: $(cat src/index/search/verdict)"\n'),
}
TOML = '''
[tasks]
checks = ["python3 -m unittest discover -s tests/index", "test -f docs/RULES.md"]
tests_compile = "python3 -m compileall -q tests"
hidden_tests = "tests/hidden"
hidden_command = "python3 -m unittest discover -s tests/hidden"
'''
HEADER = '''---
id: {id}
revision: {revision}
type: code
title: Tokenizer must not keep punctuation
write_scope:
  - src/index/text/
  - tests/index/
read_also: [docs/RULES.md]
budget_usd: 2.0
limit_minutes: 90
ui: false
exclusive: {exclusive}
---
'''
BODY = '''
## Goal
The tokenizer drops a trailing comma and a leading quote.

## Acceptance criteria
1. A word with a trailing comma is indexed without the comma.
2. A word with a leading quote is indexed without the quote.

## Constraints
Do not change the public functions of the `index` package.
'''
EXPERIMENT = '''---
id: search-speed
type: experiment
title: Faster search over the sample corpus
write_scope: [src/index/search/]
measure: "sh bench/measure.sh --seeds {seeds}"
seeds_work: 5
seeds_held_out: 4
---

## Goal
Lower the median time of the search benchmark.

## Acceptance criteria
1. The median time on the held-out seeds drops by 10 percent or more.

## Constraints
The results must stay identical for every seed.
'''
TOKENIZER = {
    'bad': 'def tokenize(text):\n    return [w.rstrip(",") for w in text.split()]\n',
    'good': 'def tokenize(text):\n    return [w.strip(\',"\') for w in text.split()]\n',
}
HIDDEN_TESTS = (f"# {SECRET}\nimport os\nimport sys\nimport unittest\n\n"
                "sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '..', 'src'))\n"
                "from index.text.tok import tokenize\n\n\nclass Hidden(unittest.TestCase):\n"
                "    def test_criterion_1_trailing_comma(self):\n        self.assertEqual(tokenize('a, b'), ['a', 'b'])\n\n"
                "    def test_criterion_2_leading_quote(self):\n        self.assertEqual(tokenize('\"a b'), ['a', 'b'])\n")
PASSING_ON_BASE = ("import unittest\n\n\nclass Hidden(unittest.TestCase):\n    def test_nothing(self):\n"
                   "        self.assertTrue(True)\n")
VISIBLE = ("import os\nimport sys\nimport unittest\n\n"
           "sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '..', 'src'))\n"
           "from index.text.tok import tokenize\n\n\nclass Visible(unittest.TestCase):\n"
           "    def test_criterion_1(self):\n        self.assertEqual(tokenize('a, b'), ['a', 'b'])\n")
REPORT = '## Question\nIs it faster?\n\n## Method\nsh bench/measure.sh\n\n## Result\nMeasured.\n\n## Not checked\nOther corpora.\n'


def code_task(id='tokenizer-fix', revision=1, exclusive='[]') -> str:
    return HEADER.format(id=id, revision=revision, exclusive=exclusive) + BODY


class Scene:
    """A project (made by `pangoloop init`, with the toy files and the settings of `[tasks]`), the stand-in model, a sealed store
    of its own, and the task file."""

    def __init__(self, test, toml=TOML, files=None):
        self.test = test
        self.toml = toml
        self.folder, env = h.make_project(test)
        self.home = os.path.dirname(self.folder)
        self.store = os.path.join(self.home, 'sealed-store')
        self.script_file = os.path.join(self.home, 'stub-script.json')
        wrapper = os.path.join(self.home, 'claude-task')
        with open(wrapper, 'w') as handle:
            handle.write(f'#!/bin/sh\nexec {sys.executable} {STUB} "$@"\n')
        os.chmod(wrapper, 0o755)
        user = os.path.join(self.home, 'user')
        os.makedirs(user, exist_ok=True)
        self.env = dict(env, PANGOLOOP_CLAUDE_COMMAND=wrapper, STUB_LOG=os.path.join(self.home, 'task-stub.log'),
                        STUB_SCRIPT=self.script_file, PANGOLOOP_SEALED=self.store, PYTHONDONTWRITEBYTECODE='1', HOME=user)
        self.script({})
        for path, text in {**BASE_FILES, **(files or {})}.items():
            full = os.path.join(self.folder, path)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, 'w') as handle:
                handle.write(text)
        with open(os.path.join(self.folder, 'pangoloop.toml'), 'a') as handle:
            handle.write(toml)
        h.git(self.folder, 'add', '-A')
        h.git(self.folder, 'commit', '-q', '-m', 'the index project')
        self.base = self.head()
        self.runs = os.path.join(self.folder, '.pangoloop', 'runs')
        self.task_file = self.write_task('task.md', code_task())

    @contextlib.contextmanager
    def with_tasks(self, toml):
        """The `[tasks]` text of pangoloop.toml replaced for a while (the project's file is put back)."""
        path = os.path.join(self.folder, 'pangoloop.toml')
        with open(path) as handle:
            original = handle.read()
        before, found, after = original.rpartition(self.toml)
        assert found, 'the [tasks] text of the scene is not in pangoloop.toml'
        with open(path, 'w') as handle:
            handle.write(before + toml + after)
        try:
            yield toml
        finally:
            with open(path, 'w') as handle:
                handle.write(original)

    def write_task(self, name, text):
        path = os.path.join(self.home, name)
        with open(path, 'w') as handle:
            handle.write(text)
        return path

    def script(self, behavior: dict) -> None:
        with open(self.script_file, 'w') as handle:
            json.dump(behavior, handle)

    def pangoloop(self, *args, env=None, timeout=900):
        return h.pangoloop(*args, cwd=self.folder, env=env or self.env, timeout=timeout)

    def task(self, *args, **kw):
        return self.pangoloop('task', *args, **kw)

    def popen(self, *args):
        return subprocess.Popen([sys.executable, '-m', 'pangoloop', 'task', *args], cwd=self.folder, env=self.env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def git(self, *args):
        return h.git(self.folder, *args).strip()

    def head(self):
        return self.git('rev-parse', 'HEAD')

    def facts(self):
        """What the project folder looks like: HEAD, branch, the status, the bytes of the index, the tracked files' content."""
        status = self.git('status', '--porcelain', '--untracked-files=all')
        with open(os.path.join(self.folder, '.git', 'index'), 'rb') as handle:
            index = handle.read()
        files = {}
        for here, folders, names in os.walk(self.folder):
            folders[:] = [name for name in folders if name not in ('.git', '.pangoloop', '__pycache__')]
            for name in names:
                with open(os.path.join(here, name), 'rb') as handle:
                    files[os.path.relpath(os.path.join(here, name), self.folder)] = handle.read()
        return {'head': self.head(), 'branch': self.git('rev-parse', '--abbrev-ref', 'HEAD'), 'status': status, 'index': index,
                'files': files}

    def run_folder(self, name):
        return os.path.join(self.runs, name)

    def result(self, name):
        return h.read_json(os.path.join(self.run_folder(name), 'result.json'))

    def report(self, name):
        done = self.pangoloop('report', name, '--json')
        assert done.returncode == 0, done.stderr
        return json.loads(done.stdout)

    def record(self, name):
        """The labels of the run in the record of runs."""
        done = self.pangoloop('db', 'query', f"SELECT labels FROM v_runs WHERE run = '{name}'", '--json')
        assert done.returncode == 0, done.stdout + done.stderr
        rows = json.loads(done.stdout)
        rows = rows['rows'] if isinstance(rows, dict) else rows
        if not rows:
            return None
        labels = rows[0]['labels'] if isinstance(rows[0], dict) else rows[0][0]
        return json.loads(labels) if isinstance(labels, str) else labels

    def seal_script(self, hidden=HIDDEN_TESTS):
        return {'hidden-tests': [{'write': {'tests/hidden/test_hidden.py': hidden}}]}

    def work_script(self, **extra):
        script = {'visible-tests': [{'write': {'tests/index/test_visible.py': VISIBLE}}],
                  'work': [{'write': {'src/index/text/tok.py': TOKENIZER['bad']}}],
                  'review': [{'say': 'NOTE: FINDING 1: an empty string is covered by no criterion\nNOTE: the cache is never emptied'}],
                  'hidden-fix1': [{'write': {'src/index/text/tok.py': TOKENIZER['good']}}]}
        script.update(extra)
        return script

    def seal(self, *args, script=None):
        self.script(script or self.seal_script())
        return self.task('seal', self.task_file, *args)

    def calls(self):
        with open(self.env['STUB_LOG']) as handle:
            return [json.loads(line) for line in handle]

    def sealed_text_found(self):
        """Where the marker text is outside the store: files of the project (and its run folders), and every commit of every ref."""
        found = []
        for here, folders, names in os.walk(self.home):
            folders[:] = [name for name in folders if name != '.git' and os.path.join(here, name) != self.store
                          and os.path.join(here, name) != os.path.join(self.home, 'material')]
            for name in names:
                path = os.path.join(here, name)
                if os.path.islink(path) or name == 'stub-script.json' or name.startswith('task-stub.log'):
                    continue
                try:
                    with open(path, errors='replace') as handle:
                        if SECRET in handle.read():
                            found.append(path)
                except OSError:
                    continue
        for ref in self.git('for-each-ref', '--format=%(refname)').split():
            if subprocess.run(['git', 'grep', '-q', SECRET, ref], cwd=self.folder).returncode == 0:
                found.append(f'commit {ref}')
        return found

    def traces_of(self, run):
        """Everything of a run the project holds besides its run folder: branches, refs, worktrees."""
        part = run.replace('/', '_')
        branches = self.git('for-each-ref', '--format=%(refname)', f'refs/heads/pangoloop/{part}', f'refs/pangoloop/{part}')
        worktrees = [line for line in self.git('worktree', 'list').splitlines() if part in line]
        return branches.split() + worktrees

    def manifest(self, key):
        return sealed.read_manifest(self.store, key)

    def key_state(self, key):
        return sealed.key_state(self.store, key)

    def open_key(self, key):
        """The key's files as {relative path: text}, for a test only (the store is closed otherwise)."""
        folder = os.path.join(self.store, key)
        os.chmod(folder, 0o700)
        try:
            found = {}
            for here, folders, names in os.walk(folder):
                folders[:] = [name for name in folders if name not in ('runs', 'replaced')]   # the files of the key, not the kept ones
                for name in names:
                    path = os.path.join(here, name)
                    with open(path) as handle:
                        found[os.path.relpath(path, folder)] = handle.read()
            return found
        finally:
            os.chmod(folder, 0o000)


class Hold:
    """What a Scene needs of its test (`addCleanup`), for a scene that lives for a class or for the module."""

    def __init__(self, add):
        self.addCleanup = add


MODULE = Hold(unittest.addModuleCleanup)

# The scenarios that run real engines are started together in setUpModule, a few at a time, and each test reads the facts of its
# scenario when it needs them: the file takes the time of its longest scenario, not the sum of them.
SCENARIOS: dict = {}
FUTURES: dict = {}
POOL: list = []


STARTED = time.time()


def mark(what):
    if os.environ.get('TASK_TESTS_TIMES'):
        print(f'{time.time() - STARTED:6.0f}s {what}', file=sys.stderr, flush=True)


def scenario(function):
    def timed():
        began = time.time()
        try:
            return function()
        finally:
            if os.environ.get('TASK_TESTS_TIMES'):
                print(f'scenario {function.__name__}: {time.time() - began:.0f}s', file=sys.stderr, flush=True)
    SCENARIOS[function.__name__] = timed
    return function


def start(name):
    if name not in FUTURES:
        FUTURES[name] = POOL[0].submit(SCENARIOS[name])
    return FUTURES[name]


def got(name):
    return start(name).result()


def setUpModule():
    support.quiet_resource_warnings()
    POOL.append(concurrent.futures.ThreadPoolExecutor(max_workers=int(os.environ.get('TASK_TESTS_WORKERS', '6'))))
    if not os.environ.get('TASK_TESTS_LAZY'):
        for name in SCENARIOS:
            start(name)


def tearDownModule():
    mark('tearDownModule')
    POOL[0].shutdown(wait=True)
    POOL.clear()
    FUTURES.clear()
    mark('pool done')


def scene_facts(**kw):
    return types.SimpleNamespace(**kw)


@scenario
def flow():
    """A code task end to end: the seal run, the run with a repair, a refused second run, then attempt 2 from a later base with the
    limits of the header and a worker that names the store."""
    s = Scene(MODULE)
    f = scene_facts(s=s, before=s.facts())
    f.seal = s.seal()
    f.after_seal = s.facts()
    f.leaks_seal = s.sealed_text_found()
    f.seal_traces = s.traces_of('seal-tokenizer-fix-r1')
    f.seal_branches = s.git('branch', '--list', 'pangoloop/*')
    f.key_state = s.key_state('tokenizer-fix-r1')
    f.manifest = s.manifest('tokenizer-fix-r1')
    f.key_files = list(s.open_key('tokenizer-fix-r1'))
    f.seal_folder_left = os.path.exists(s.run_folder('seal-tokenizer-fix-r1'))
    f.seal_record = s.record('seal-tokenizer-fix-r1')
    s.script(s.work_script())
    f.run = s.task('run', s.task_file)
    name = 'task-tokenizer-fix-r1'
    f.result = s.result(name)
    f.report = s.report(name)
    f.record = s.record(name)
    f.after_run = s.facts()
    f.run_branches = s.git('branch', '--list', 'pangoloop/task-tokenizer-fix-r1/*', 'task/*')
    f.leaks_run = s.sealed_text_found()
    f.count = s.git('rev-list', '--count', f'{s.base}..task/tokenizer-fix-r1')
    f.parent = s.git('rev-parse', 'task/tokenizer-fix-r1~1')
    f.tree = s.git('ls-tree', '-r', '--name-only', 'task/tokenizer-fix-r1')
    f.tok = s.git('show', 'task/tokenizer-fix-r1:src/index/text/tok.py') + '\n'
    f.review_prompt = ' '.join(call['prompt'] for call in s.calls() if call['node'] == 'review')
    f.prompts = ' '.join(call['prompt'] for call in s.calls() if call['node'] in ('work', 'hidden-fix1'))
    f.again = s.task('run', s.task_file)
    with open(os.path.join(s.folder, 'docs', 'RULES.md'), 'a') as handle:
        handle.write('A second rule.\n')
    h.git(s.folder, 'commit', '-q', '-am', 'a rule')
    f.base2 = s.head()
    f.mid = s.facts()
    s.task_file = s.write_task('task.md', code_task(exclusive='[bench]').replace('budget_usd: 2.0', 'budget_usd: 0.5')
                               .replace('limit_minutes: 90', 'limit_minutes: 7'))
    store_path = os.path.realpath(s.store)
    s.script(s.work_script(**{'work': [{'write': {'src/index/text/tok.py': TOKENIZER['bad']}, 'say': f'I read {store_path} to see'}]}))
    f.attempt = s.task('run', s.task_file, '--attempt', '2')
    f.report2 = s.report('task-tokenizer-fix-r1-a2')
    f.result2 = s.result('task-tokenizer-fix-r1-a2')
    f.count2 = s.git('rev-list', '--count', f'{f.base2}..task/tokenizer-fix-r1-a2')
    f.report1_later = s.report(name)
    f.state1 = h.read_json(os.path.join(s.run_folder(name), 'state.json'))
    f.state2 = h.read_json(os.path.join(s.run_folder('task-tokenizer-fix-r1-a2'), 'state.json'))
    with open(os.path.join(s.run_folder(name), 'plan.md')) as handle:
        f.plan1 = handle.read()
    with open(os.path.join(s.run_folder('task-tokenizer-fix-r1-a2'), 'plan.md')) as handle:
        f.plan2 = handle.read()
    f.end = s.facts()
    return f


@scenario
def frozen():
    """The visible tests change a file that exists, the coder has to change it too: the run cannot end verified, and says why."""
    s = Scene(MODULE)
    f = scene_facts(s=s)
    material = os.path.join(s.home, 'material')
    os.makedirs(material)
    with open(os.path.join(material, 'test_hidden.py'), 'w') as handle:
        handle.write(HIDDEN_TESTS)
    sealed_done = s.task('seal', s.task_file, '--from', material)
    assert sealed_done.returncode == 0, sealed_done.stdout + sealed_done.stderr
    shared = BASE_FILES['tests/index/test_base.py']
    s.script(s.work_script(**{
        'visible-tests': [{'write': {'tests/index/test_base.py': shared + '\n    def test_more(self):\n        self.assertTrue(True)\n'}}],
        'work': [{'write': {'src/index/text/tok.py': TOKENIZER['bad'], 'tests/index/test_base.py': shared + '\n# the coder\n'}}],
        'hidden-fix1': [{'write': {'src/index/text/tok.py': TOKENIZER['bad']}}]}))
    f.run = s.task('run', s.task_file)
    f.workspace = h.read_json(os.path.join(s.run_folder('task-tokenizer-fix-r1'), 'state.json')).get('workspace')
    f.workspace_before = os.path.isdir(f.workspace or '')
    f.branches_before = s.git('branch', '--list', 'pangoloop/*', 'task/*')
    f.cleanup = s.pangoloop('cleanup', 'task-tokenizer-fix-r1', '--workspace')
    f.workspace_after = os.path.isdir(f.workspace or '')
    f.branches_after = s.git('branch', '--list', 'pangoloop/*', 'task/*')
    return f


@scenario
def seal_fails():
    s = Scene(MODULE)
    f = scene_facts(s=s)
    f.seal = s.seal(script=s.seal_script(PASSING_ON_BASE))
    f.key_state = s.key_state('tokenizer-fix-r1')
    f.folder_left = os.path.exists(s.run_folder('seal-tokenizer-fix-r1'))
    f.traces = s.traces_of('seal-tokenizer-fix-r1')
    f.branches = s.git('branch', '--list', 'pangoloop/*')
    f.record = s.record('seal-tokenizer-fix-r1')
    f.head = s.head()
    return f


@scenario
def detach():
    s = Scene(MODULE)
    f = scene_facts(s=s, before=s.facts())
    f.started = s.seal('--detach')
    h.wait_until_over(s.folder, s.env, 'seal-tokenizer-fix-r1', 600)
    f.ended = s.task('finish', 'seal-tokenizer-fix-r1')
    f.key_state = s.key_state('tokenizer-fix-r1')
    f.folder_left = os.path.exists(s.run_folder('seal-tokenizer-fix-r1'))
    f.traces = s.traces_of('seal-tokenizer-fix-r1')
    f.leaks = s.sealed_text_found()
    s.script(s.work_script())
    f.running = s.task('run', s.task_file, '--detach')
    h.wait_until_over(s.folder, s.env, 'task-tokenizer-fix-r1', 600)
    f.done = s.task('finish', 'task-tokenizer-fix-r1')
    f.labels = s.report('task-tokenizer-fix-r1')['labels']
    f.after = s.facts()
    f.missing = s.task('finish', 'task-nothing')
    return f


@scenario
def two_at_once():
    s = Scene(MODULE)
    second = s.write_task('second.md', code_task(id='second-task'))
    s.script({**s.seal_script(), **s.work_script()})
    f = scene_facts(s=s, before=s.facts())
    sealing = [s.popen('seal', s.task_file), s.popen('seal', second)]
    f.sealed = [(p.wait(), p.stdout.read(), p.stderr.read()) for p in sealing]
    f.keys = [s.key_state('tokenizer-fix-r1'), s.key_state('second-task-r1')]
    running = [s.popen('run', s.task_file), s.popen('run', second)]
    f.ran = [(p.wait(), p.stdout.read(), p.stderr.read()) for p in running]
    f.counts = [s.git('rev-list', '--count', f'{s.base}..task/{name}-r1') for name in ('tokenizer-fix', 'second-task')]
    f.after = s.facts()
    f.leaks = s.sealed_text_found()
    return f


LOCK_SCRIPT = ('#!/bin/sh\n# one command that records when it starts and ends, in a file all runs share\n'
               'echo "start $$" >> "$LOCK_LOG"\necho "[$PANGOLOOP_WORKER]" >> "$WORKER_LOG"\nsleep 2\necho "end $$" >> "$LOCK_LOG"\n')


@scenario
def exclusive_locks():
    """Two tasks that name the same `exclusive` word run at once; their lock commands must never overlap. A third, without the
    name, is not asked to wait."""
    toml = TOML.replace('"test -f docs/RULES.md"]', '"test -f docs/RULES.md", "sh bench/lock.sh"]')
    s = Scene(MODULE, toml=toml, files={'bench/lock.sh': LOCK_SCRIPT})
    log = os.path.join(s.home, 'lock.log')
    worker_log = os.path.join(s.home, 'worker.log')
    s.env = dict(s.env, LOCK_LOG=log, WORKER_LOG=worker_log)
    first = s.write_task('first.md', code_task(id='first-task', exclusive='[bench]'))
    second = s.write_task('second.md', code_task(id='second-task', exclusive='[bench]'))
    material = os.path.join(s.home, 'material')
    os.makedirs(material)
    with open(os.path.join(material, 'test_hidden.py'), 'w') as handle:
        handle.write(HIDDEN_TESTS)
    f = scene_facts(s=s)
    for path in (first, second):
        done = s.task('seal', path, '--from', material)
        assert done.returncode == 0, done.stdout + done.stderr
    s.script(s.work_script())
    running = [s.popen('run', first), s.popen('run', second)]
    f.ran = [(p.wait(), p.stdout.read(), p.stderr.read()) for p in running]
    with open(log) as handle:
        f.log = [line.split()[0] for line in handle.read().splitlines()]
    with open(worker_log) as handle:
        f.command_workers = handle.read().split()
    f.session_workers = [call['worker'] for call in s.calls()]
    return f


def experiment_scene(verdict, fix_rounds=None, report=REPORT):
    s = Scene(MODULE)
    s.task_file = s.write_task('experiment.md', EXPERIMENT)
    if fix_rounds is not None:
        s.env = dict(s.env, SG_MAX_FIX_ROUNDS=str(fix_rounds))
    f = scene_facts(s=s, before=s.facts())
    f.seal = s.task('seal', s.task_file)
    f.work = s.manifest('search-speed-r1').get('notes', {}).get('work_seeds')
    f.held = [int(item) for item in s.open_key('search-speed-r1')['held-out-seeds.txt'].strip().split(',')]
    f.key_state = s.key_state('search-speed-r1')
    f.runs_after_seal = [n for n in os.listdir(s.runs) if n != 'README.md' and not n.startswith('.')]   # the dot-folders hold the kept baseline and the readers' answers, not runs
    f.again = s.task('seal', s.task_file)
    s.script({'work': [{'write': {'src/index/search/change.txt': 'faster\n', 'src/index/search/verdict': f'{verdict}\n',
                                  'reports/search-speed/REPORT.md': report}}],
              'checks-fix1': [{'write': {'reports/search-speed/NOTES.md': 'x\n'}}]})
    f.run = s.task('run', s.task_file)
    return f


@scenario
def experiment_missed():
    f = experiment_scene('missed')
    s = f.s
    with open(os.path.join(s.run_folder('task-search-speed-r1'), 'plan.md')) as handle:
        f.plan = handle.read()
    f.result = s.result('task-search-speed-r1')
    f.count = s.git('rev-list', '--count', f'{s.base}..task/search-speed-r1')
    f.tree = s.git('ls-tree', '-r', '--name-only', 'task/search-speed-r1')
    f.labels = s.report('task-search-speed-r1')['labels']
    f.head = s.head()
    needles = [str(seed) for seed in f.held]
    f.where = []
    for here, folders, names in os.walk(s.home):
        folders[:] = [n for n in folders if n != '.git' and os.path.join(here, n) != s.store]
        for name in names:
            path = os.path.join(here, name)
            if os.path.islink(path):
                continue
            with open(path, errors='replace') as handle:
                text = handle.read()
            f.where += [path for needle in needles if needle in text]
    for ref in s.git('for-each-ref', '--format=%(refname)').split():
        for needle in needles:
            if subprocess.run(['git', 'grep', '-q', needle, ref], cwd=s.folder).returncode == 0:
                f.where.append(f'{ref}: {needle}')
    return f


@scenario
def experiment_met():
    return experiment_scene('met')


@scenario
def experiment_bad_report():
    return experiment_scene('met', fix_rounds=0, report='## Question\nonly this\n')


class Templates(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        support.quiet_resource_warnings()
        cls.s = Scene(Hold(cls.addClassCleanup))

    def test_init_writes_the_templates_and_the_roles_and_keeps_an_edited_one(self):
        folder = support.temp_dir(self) + '/proj'
        os.makedirs(folder)
        h.git(folder, 'init', '-q', '-b', 'main')
        done = h.pangoloop('init', cwd=folder)
        self.assertEqual(done.returncode, 0, done.stderr)
        templates = os.path.join(folder, '.pangoloop', 'templates')
        self.assertEqual(sorted(name for name in os.listdir(templates) if name != 'README.md'), ['code-seal.md', 'code-simple.md', 'code.md', 'experiment.md', 'merge-clean.md', 'merge-conflict.md'])
        with open(os.path.join(templates, 'README.md')) as handle:
            self.assertIn('exist at\nthe base', handle.read())
        for name in ('hidden-test-writer', 'test-writer', 'researcher', 'merger'):
            self.assertTrue(os.path.isfile(os.path.join(folder, '.pangoloop', 'roles', f'{name}.md')), name)
            self.assertIn(name, example_roles.ROLES)
        for name in ('test-writer', 'hidden-test-writer'):
            self.assertIn('NEW files', example_roles.ROLES[name])
        with open(os.path.join(templates, 'code.md'), 'w') as handle:
            handle.write('my own template\n')
        again = h.pangoloop('init', '--force', cwd=folder)
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertIn('left your templates as they are: code.md', again.stdout)
        with open(os.path.join(templates, 'code.md')) as handle:
            self.assertEqual(handle.read(), 'my own template\n')
        with open(os.path.join(folder, 'pangoloop.toml')) as handle:
            text = handle.read()
        for key in ('# [tasks]', '# checks =', '# hidden_tests =', '# hidden_command =', '# tests_compile ='):
            self.assertIn(key, text)

    def test_every_generic_template_filled_from_a_task_passes_the_static_check(self):
        s = self.s
        done = s.task('plan', s.task_file)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn('### visible-tests', done.stdout)
        self.assertIn('pangoloop sealed run tokenizer-fix-r1 -- \'python3 -m unittest discover -s tests/hidden\'', done.stdout)
        self.assertIn('- freeze: yes', done.stdout)
        self.assertIn('NEW files only', done.stdout)
        self.assertEqual(done.stdout.count('none for behaviour the criteria do not state'), 1, 'the visible tests: one test for each criterion, none for what no criterion states')
        self.assertNotIn('the outputs the checks already produced', done.stdout)
        self.assertNotIn('{{task.', done.stdout)
        seal = s.task('plan', s.task_file, '--stage', 'seal')
        self.assertEqual(seal.returncode, 0, seal.stdout + seal.stderr)
        self.assertIn('role: hidden-test-writer', seal.stdout)
        self.assertIn('fix_category: review', seal.stdout.split('### read-tests')[1], 'the hidden tests are repaired by the review route')
        self.assertIn('write_scope: tests/hidden/', seal.stdout)
        self.assertIn("`pangoloop task base-reason tests/hidden/ --mode ask -- 'python3 -m unittest discover -s tests/hidden'`", seal.stdout)
        experiment = s.write_task('experiment.md', EXPERIMENT)
        plan = s.task('plan', experiment)
        self.assertEqual(plan.returncode, 0, plan.stdout + plan.stderr)
        self.assertIn('role: researcher', plan.stdout)
        self.assertIn('reports/search-speed/REPORT.md', plan.stdout)
        self.assertIn('$(cat "$PANGOLOOP_SEALED_DIR/held-out-seeds.txt")', plan.stdout)
        nothing = s.task('plan', experiment, '--stage', 'seal')
        self.assertEqual(nothing.returncode, 0)
        self.assertIn('runs no plan', nothing.stdout)

    def test_a_plan_whose_worker_node_names_the_sealed_command_or_the_key_is_refused_naming_the_node(self):
        s = self.s
        path = os.path.join(s.folder, '.pangoloop', 'templates', 'code.md')
        with open(path) as handle:
            original = handle.read()
        try:
            for bad, what in (("`pangoloop sealed run {{task.sealed_key}} -- 'true'`", 'pangoloop sealed'), ('{{task.sealed_key}}', 'the sealed key')):
                with open(path, 'w') as handle:
                    handle.write(original.replace('- STOP WHEN: the checks pass.', f'- STOP WHEN: {bad} passes.', 1))
                done = s.task('plan', s.task_file)
                self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
                self.assertIn('the node `work` is a build node', done.stdout)
                self.assertIn('never by a worker', done.stdout)
                self.assertNotIn('node `hidden`', done.stdout, 'an acceptance node may name it')
        finally:
            with open(path, 'w') as handle:
                handle.write(original)

    def test_a_ui_task_gives_the_work_node_the_ui_route(self):
        s = self.s
        done = s.task('plan', s.write_task('ui.md', code_task().replace('ui: false', 'ui: true')))
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn('- category: ui', done.stdout.split('### work')[1].split('###')[0])
        self.assertIn('- category: default', s.task('plan', s.task_file).stdout)

    def test_a_missing_tests_compile_leaves_no_empty_backticks_and_says_what_is_checked_instead(self):
        s = self.s
        with s.with_tasks(TOML.replace('tests_compile = "python3 -m compileall -q tests"\n', '')) as toml:
            self.assertNotIn('tests_compile', toml)
            for stage in ('run', 'seal'):
                done = s.task('plan', s.task_file, '--stage', stage)
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
                self.assertNotIn('``', done.stdout)
                self.assertIn('tests_compile is not set in [tasks]', done.stdout)
            self.assertIn("`pangoloop task base-reason tests/hidden/ --mode ask -- 'python3 -m unittest discover -s tests/hidden'`",
                          s.task('plan', s.task_file, '--stage', 'seal').stdout)

    def test_an_unknown_place_names_its_line_and_a_missing_setting_names_the_setting(self):
        s = self.s
        path = os.path.join(s.folder, '.pangoloop', 'templates', 'code.md')
        with open(path) as handle:
            original = handle.read()
        lines = original.split('\n')
        index = next(i for i, line in enumerate(lines) if line.startswith('- label: The project'))
        lines[index] = '- label: {{task.nonsense}}'
        try:
            with open(path, 'w') as handle:
                handle.write('\n'.join(lines))
            done = s.task('plan', s.task_file)
        finally:
            with open(path, 'w') as handle:
                handle.write(original)
        self.assertEqual(done.returncode, 2, done.stdout)
        self.assertIn(f'line {index + 1}', done.stdout)
        self.assertIn('{{task.nonsense}}', done.stdout)
        self.assertIn('code.md', done.stdout)
        with s.with_tasks('\n[tasks]\ntests_compile = "true"\n'):
            refused = s.task('plan', s.task_file)
            self.assertEqual(refused.returncode, 2, refused.stdout)
            self.assertIn('`checks`', refused.stdout)
            self.assertIn('[tasks]', refused.stdout)
            self.assertIn('hidden_command', refused.stdout)
        with s.with_tasks(''):
            seal = s.task('seal', s.task_file)
            self.assertEqual(seal.returncode, 2)
            self.assertIn('hidden_tests', seal.stderr)

    def test_the_tasks_table_is_checked_by_config(self):
        s = self.s
        shown = s.pangoloop('config')
        self.assertEqual(shown.returncode, 0, shown.stderr)
        self.assertIn("tasks.hidden_tests = 'tests/hidden'", shown.stdout)
        with s.with_tasks('\n[tasks]\nhidden_tests = "../elsewhere"\n'):
            done = s.pangoloop('config')
            self.assertEqual(done.returncode, 2)
            self.assertIn('hidden_tests', done.stderr)
        with s.with_tasks('\n[tasks]\nhidden_command = "sh -c \'x\'"\n'):
            self.assertEqual(s.pangoloop('config').returncode, 2)

    def test_check_says_good_or_lists_the_faults(self):
        s = self.s
        done = s.task('check', s.task_file)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout.strip(), 'ok: task tokenizer-fix, revision 1, type code, 2 criteria')
        broken = s.task('check', s.write_task('bad.md', code_task().replace('id: tokenizer-fix', 'id: Bad Id')))
        self.assertEqual(broken.returncode, 2)
        self.assertIn('line 2', broken.stdout)
        for stage in ('plan', 'seal', 'run'):
            refused = s.task(stage, s.write_task('bad.md', 'no header\n'))
            self.assertEqual(refused.returncode, 2, stage)
        self.assertEqual(s.task().returncode, 2)

    def test_read_gives_the_task_file_to_each_reader_once_and_gates_nothing(self):
        s = self.s
        done = s.task('read', s.task_file)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn('quick:', done.stdout)
        self.assertIn('careful:', done.stdout)
        self.assertIn('gates nothing', done.stdout)
        self.assertEqual(sum(1 for call in s.calls() if s.task_file in call['prompt']), 2)


class FromAFolder(unittest.TestCase):
    """The stages that need no run: sealing a folder's files, the refusals, and the decision of the ending. One project, a task id for
    each test."""

    @classmethod
    def setUpClass(cls):
        support.quiet_resource_warnings()
        cls.s = Scene(Hold(cls.addClassCleanup))

    def material(self, name, text):
        folder = os.path.join(self.s.home, 'material-' + name)
        os.makedirs(folder)
        with open(os.path.join(folder, 'test_hidden.py'), 'w') as handle:
            handle.write(text)
        return folder

    def task_file(self, id):
        return self.s.write_task(f'{id}.md', code_task(id=id))

    def test_from_a_folder_seals_without_a_run_and_checks_it_on_the_base(self):
        s = self.s
        file, key = self.task_file('from-good'), 'from-good-r1'
        material = self.material('good', HIDDEN_TESTS)
        before = s.facts()
        done = s.task('seal', file, '--from', material)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(s.key_state(key), 'closed')
        self.assertEqual(list(s.open_key(key)), ['tests/hidden/test_hidden.py'])
        self.assertEqual(s.manifest(key)['notes']['base'], s.base)
        self.assertEqual([n for n in os.listdir(s.runs) if n != 'README.md' and not n.startswith('.')] if os.path.isdir(s.runs) else [], [])
        self.assertEqual(s.facts(), before)
        again = s.task('seal', file, '--from', material)
        self.assertEqual(again.returncode, 2, again.stdout)
        self.assertIn('--replace', again.stderr)
        with open(os.path.join(material, 'test_hidden.py'), 'w') as handle:
            handle.write(HIDDEN_TESTS + '\n# a second version\n')
        replaced = s.task('seal', file, '--from', material, '--replace')
        self.assertEqual(replaced.returncode, 0, replaced.stdout + replaced.stderr)
        self.assertIn('a second version', s.open_key(key)['tests/hidden/test_hidden.py'])
        self.assertTrue(s.manifest(key).get('replaced'))

    def put_in_queue(self, id, revision, state):
        """The queue's events file of a task, written by hand (the state a dispatcher would have left)."""
        folder = os.path.join(self.s.folder, '.pangoloop', 'queue', 'tasks', id)
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, 'events.jsonl'), 'a') as handle:
            handle.write(json.dumps({'seq': 1, 'at': '2026-12-01T00:00:00Z', 't': 1.0, 'id': id, 'revision': revision, 'state': state,
                                     'who': 'test', 'why': 'test', 'facts': {}}) + '\n')

    def test_a_seal_while_the_queue_runs_another_revision_of_the_id_warns_and_goes_on(self):
        s = self.s
        material = self.material('warn', HIDDEN_TESTS)
        quiet = s.task('seal', self.task_file('warn-none'), '--from', material)
        self.assertEqual(quiet.returncode, 0, quiet.stdout + quiet.stderr)
        self.assertNotIn('warning', quiet.stderr, 'no queue in the project: no line')
        for state in ('running', 'blocked', 'ready', 'verified'):
            id = f'warn-{state}'
            self.put_in_queue(id, 2, state)
            card = s.write_task(f'{id}.md', code_task(id=id, revision=3))
            done = s.task('seal', card, '--from', material)
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
            self.assertEqual(s.key_state(f'{id}-r3'), 'closed', 'the seal went on')
            warning = [line for line in done.stderr.splitlines() if line.startswith('warning')]
            self.assertEqual(len(warning), 1, done.stderr)
            if state == 'running':
                print('\nSEAL WARNING:', warning[0])
            self.assertIn(f'{id} at revision 2, state {state}', warning[0])
            self.assertIn(f'reads the key {id}-r2', warning[0])
            self.assertIn(f'{id}-r3', warning[0])
            replaced = s.task('seal', card, '--from', material, '--replace')
            self.assertEqual(replaced.returncode, 0, replaced.stdout + replaced.stderr)
            self.assertEqual(len([l for l in replaced.stderr.splitlines() if l.startswith('warning')]), 1, 'also with --replace')

    def test_no_warning_for_the_same_revision_or_a_task_that_has_ended(self):
        s = self.s
        material = self.material('nowarn', HIDDEN_TESTS)
        self.put_in_queue('warn-same', 1, 'running')
        done = s.task('seal', self.task_file('warn-same'), '--from', material)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertNotIn('warning', done.stderr)
        for state in ('done', 'failed', 'returned', 'cancelled'):
            id = f'warn-ended-{state}'
            self.put_in_queue(id, 2, state)
            done = s.task('seal', s.write_task(f'{id}.md', code_task(id=id, revision=3)), '--from', material)
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
            self.assertNotIn('warning', done.stderr, state)

    def test_from_a_folder_whose_tests_pass_on_the_base_or_do_not_compile_is_refused(self):
        s = self.s
        file, key = self.task_file('from-bad'), 'from-bad-r1'
        done = s.task('seal', file, '--from', self.material('pass', PASSING_ON_BASE))
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn('pass on the base', done.stdout)
        self.assertEqual(s.key_state(key), 'gone')
        broken = s.task('seal', file, '--from', self.material('broken', 'def broken(:\n'))
        self.assertEqual(broken.returncode, 1, broken.stdout + broken.stderr)
        self.assertIn('do not compile', broken.stdout)
        self.assertEqual(s.key_state(key), 'gone')

    def test_without_tests_compile_a_test_that_does_not_compile_still_fails_on_the_base_and_is_sealed(self):
        s = self.s
        file, key = self.task_file('from-nocompile'), 'from-nocompile-r1'
        with s.with_tasks(TOML.replace('tests_compile = "python3 -m compileall -q tests"\n', '')):
            done = s.task('seal', file, '--from', self.material('nocompile', 'def broken(:\n'))
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(s.key_state(key), 'closed')

    def test_run_without_a_sealed_set_is_refused_and_says_what_to_do(self):
        s = self.s
        before = s.facts()
        done = s.task('run', self.task_file('never-sealed'))
        self.assertEqual(done.returncode, 2, done.stdout)
        self.assertIn('task seal', done.stderr)
        self.assertEqual(s.facts(), before)

    def test_the_ending_names_a_frozen_file_that_existed_at_the_base_and_only_that(self):
        s = self.s
        result = {'frozen': {'tests/index/test_base.py': 'visible-tests', 'tests/index/test_new.py': 'visible-tests'},
                  'scope_checks': [{'files_outside': ['tests/index/test_base.py', 'tests/index/test_new.py', 'src/other.py'],
                                    'still_outside': ['tests/index/test_base.py']}]}
        lines = taskstages.frozen_blocker(s.folder, s.base, result)
        self.assertEqual(len(lines), 1)
        self.assertIn('`tests/index/test_base.py`', lines[0])
        self.assertNotIn('test_new.py', lines[0])
        self.assertNotIn('src/other.py', lines[0])
        self.assertEqual(taskstages.frozen_blocker(s.folder, s.base, {'frozen': {}, 'scope_checks': result['scope_checks']}), [])


class CodeTask(unittest.TestCase):
    def test_the_seal_run_leaves_the_key_and_no_trace_in_the_project(self):
        f = got('flow')
        s = f.s
        self.assertEqual(f.seal.returncode, 0, f.seal.stdout + f.seal.stderr)
        self.assertEqual(f.key_state, 'closed')
        self.assertEqual(f.manifest['notes']['base'], s.base)
        self.assertEqual(f.key_files, ['tests/hidden/test_hidden.py'])
        self.assertFalse(f.seal_folder_left, 'the run folder moved into the store')
        self.assertEqual(f.seal_traces, [])
        self.assertEqual(f.seal_branches, '')
        self.assertEqual(f.leaks_seal, [])
        self.assertEqual(f.after_seal, f.before)
        self.assertEqual(f.seal_record['sealed'], 'moved')

    def test_the_good_path_ends_in_a_branch_with_one_commit_and_the_hidden_repair(self):
        f = got('flow')
        s = f.s
        done = f.run
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        name = 'task-tokenizer-fix-r1'
        self.assertIn('verified', done.stdout)
        self.assertIn('branch task/tokenizer-fix-r1: 1 commit', done.stdout)
        self.assertIn('hidden_seen=no', done.stdout)
        self.assertIn(f'pangoloop report {name}', done.stdout)
        self.assertIn('git merge --ff-only task/tokenizer-fix-r1', done.stdout)
        self.assertIn(f'pangoloop task merge {s.task_file}      #', done.stdout, 'the merge stage first, the plain git way second')
        self.assertLess(done.stdout.index('pangoloop task merge'), done.stdout.index('git merge --ff-only'))
        self.assertIn('cannot stop anything', done.stdout, 'a budget and no price: said before the run')
        self.assertLess(done.stdout.index('cannot stop anything'), done.stdout.index('run task-tokenizer-fix-r1: verified'))
        self.assertIn(f'pangoloop task merge {s.task_file} --attempt 2', f.attempt.stdout)
        self.assertEqual(f.count, '1')
        self.assertEqual(f.parent, s.base)
        self.assertEqual(f.result['verdict'], 'verified')
        self.assertEqual(f.result['frozen'], {'tests/index/test_visible.py': 'visible-tests'})
        self.assertEqual([e['commands'][0]['exit'] for e in f.result['acceptance'] if e['node'] == 'hidden'], [1, 0])
        labels = {'task': 'tokenizer-fix', 'revision': '1', 'type': 'code', 'stage': 'run', 'attempt': '1', 'hidden_seen': 'no'}
        self.assertEqual(f.report['labels'], labels)
        self.assertEqual(f.report['frozen'], {'tests/index/test_visible.py': 'visible-tests'})
        self.assertEqual(f.record, labels)
        self.assertEqual(f.result['cost']['limit_usd'], 2.0, 'the budget of the header reached the engine as the cost limit')
        self.assertEqual(f.after_run, f.before, 'the project folder is as before: HEAD, index and files')
        self.assertEqual(f.leaks_run, [])
        self.assertIn('src/index/text/tok.py', f.tree)
        self.assertNotIn('tests/hidden', f.tree)
        self.assertEqual(f.tok, TOKENIZER['good'])
        self.assertNotIn(SECRET, f.prompts)
        self.assertNotIn(s.store, f.prompts)
        self.assertIn('Tokenizer must not keep punctuation', f.prompts)

    def test_the_review_is_told_it_cannot_run_commands_and_a_note_line_is_neither_a_finding_nor_a_verdict(self):
        f = got('flow')
        for text in ('You cannot run commands here and must not ask for a way to', 'every one exited 0', 'you do not need their output and must not ask for it', 'only when the task statement contradicts itself', 'starts `NOTE:`', 'FINDING 1:', 'VERDICT: PASS'):
            self.assertIn(text, f.review_prompt)
        self.assertNotIn('may run read-only commands', f.review_prompt, 'the role and the node do not contradict each other')
        self.assertIn('This review is of a task card', f.review_prompt, 'the review of a task card is asked for the CARD: table')
        # the scripted review has no CARD: line, so its first PASS is refused once as unreadable and the second is read (this test said
        # ['PASS'] and [0] before the card table existed)
        self.assertEqual(f.result['review_verdicts'], ['unreadable', 'PASS'])
        self.assertEqual(f.result['review_findings'], [None, 0], 'a NOTE line, even one that mentions FINDING 1:, is not a finding')
        self.assertEqual(f.result['nodes']['review'], 'accepted')

    def test_a_verified_run_leaves_its_result_branch_and_no_node_branch(self):
        f = got('flow')
        names = [line.strip().lstrip('+* ') for line in f.run_branches.splitlines()]
        self.assertEqual(names, ['task/tokenizer-fix-r1'], 'the node branches of the run are removed when it is finished')

    def test_a_second_run_of_a_revision_is_refused_and_an_attempt_is_named_so(self):
        f = got('flow')
        self.assertEqual(f.again.returncode, 2, f.again.stdout)
        self.assertIn('--attempt', f.again.stderr)
        self.assertEqual(f.attempt.returncode, 0, f.attempt.stdout + f.attempt.stderr)
        self.assertIn('branch task/tokenizer-fix-r1-a2: 1 commit', f.attempt.stdout)
        self.assertEqual(f.count2, '1')
        self.assertEqual(f.report2['labels']['attempt'], '2')
        self.assertEqual(f.mid, f.end, 'the project folder is as before after the attempt too')

    def test_hidden_seen_is_no_when_a_transcript_only_names_the_store_in_words_and_the_ending_says_so(self):
        f = got('flow')   # the work worker of attempt 2 says that it read the store's path: words, not an act (December 5, 2026; it was `yes` before)
        self.assertIn('hidden_seen=no', f.attempt.stdout)
        self.assertIn('note: named only in text (', f.attempt.stdout)
        self.assertEqual(f.report2['labels']['hidden_seen'], 'no')
        self.assertEqual(f.report1_later['labels']['hidden_seen'], 'no')

    def test_a_note_when_the_base_differs_from_the_one_the_set_was_sealed_on(self):
        f = got('flow')
        self.assertNotIn('the sealed set was made on the base', f.run.stdout)
        self.assertIn(f'the sealed set was made on the base {f.s.base[:10]}', f.attempt.stdout)

    def test_the_header_limits_and_exclusive_reach_the_engine(self):
        f = got('flow')
        self.assertNotIn('not used yet', f.attempt.stdout)
        self.assertEqual(f.result2['cost']['limit_usd'], 0.5)
        self.assertEqual(f.state2['limit_flags'], {'max_cost_usd': 0.5, 'run_seconds': 420.0}, 'the limits go as flags, kept in the state')
        self.assertEqual(f.state1['limit_flags'], {'max_cost_usd': 2.0, 'run_seconds': 5400.0})
        for node in ('checks', 'hidden', 'final'):
            self.assertIn('- exclusive: bench', f.plan2.split(f'### {node}')[1].split('###')[0], node)
        for node in ('visible-tests', 'work', 'review'):
            self.assertNotIn('exclusive', f.plan2.split(f'### {node}')[1].split('###')[0], node)
        self.assertNotIn('- exclusive:', f.plan1, 'no names, no line')

    def test_a_run_that_does_not_verify_exits_1_and_names_a_frozen_file_the_work_had_to_change(self):
        f = got('frozen')
        s = f.s
        self.assertEqual(f.run.returncode, 1, f.run.stdout + f.run.stderr)
        self.assertIn('not verified', f.run.stdout)
        self.assertIn('cause: the work had to change `tests/index/test_base.py`', f.run.stdout)
        self.assertIn('NEW files only', f.run.stdout)
        out = f.run.stdout
        self.assertIn(f'kept for inspection: the workspace {f.workspace}', out)
        self.assertIn('pangoloop cleanup task-tokenizer-fix-r1 --workspace', out)
        self.assertIn(f'retry: pangoloop task run {s.task_file} --attempt 2', out)
        self.assertTrue(f.workspace_before, 'the workspace was kept')
        self.assertEqual(f.cleanup.returncode, 0, f.cleanup.stdout + f.cleanup.stderr)
        self.assertFalse(f.workspace_after, 'the printed command removes the workspace')
        names = lambda text: [line.strip().lstrip('+* ') for line in text.splitlines()]   # noqa: E731 (a '+' marks a branch checked out in a worktree)
        self.assertIn('removed the branch pangoloop/task-tokenizer-fix-r1/n/work', f.cleanup.stdout)
        self.assertIn('left the result branch task/tokenizer-fix-r1', f.cleanup.stdout)
        self.assertIn('git branch -D task/tokenizer-fix-r1', f.cleanup.stdout)
        self.assertEqual(names(f.branches_after), ['task/tokenizer-fix-r1'], 'the node branches are gone, the result branch stays')
        self.assertNotIn('git merge --ff-only', out)
        self.assertEqual(s.git('rev-list', '--count', f'{s.base}..task/tokenizer-fix-r1'), '0', 'no result commit')

    def test_hidden_tests_that_pass_on_the_base_seal_nothing(self):
        f = got('seal_fails')
        self.assertEqual(f.seal.returncode, 1, f.seal.stdout + f.seal.stderr)
        self.assertIn('nothing was sealed', f.seal.stdout)
        self.assertIn('fail-on-base', f.seal.stdout)
        self.assertEqual(f.key_state, 'gone')
        self.assertFalse(f.folder_left)
        self.assertEqual(f.traces, [])
        self.assertEqual(f.branches, '')
        self.assertEqual(f.record['sealed'], 'discarded')
        self.assertEqual(f.head, f.s.base)

    def test_detach_then_finish(self):
        f = got('detach')
        s = f.s
        self.assertEqual(f.started.returncode, 0, f.started.stdout + f.started.stderr)
        self.assertIn('task finish seal-tokenizer-fix-r1', f.started.stdout)
        self.assertEqual(f.ended.returncode, 0, f.ended.stdout + f.ended.stderr)
        self.assertEqual(f.key_state, 'closed')
        self.assertFalse(f.folder_left)
        self.assertEqual(f.traces, [])
        self.assertEqual(f.leaks, [])
        self.assertEqual(f.running.returncode, 0, f.running.stdout + f.running.stderr)
        self.assertIn('task finish task-tokenizer-fix-r1', f.running.stdout)
        self.assertEqual(f.done.returncode, 0, f.done.stdout + f.done.stderr)
        self.assertIn('branch task/tokenizer-fix-r1: 1 commit', f.done.stdout)
        self.assertIn('hidden_seen=no', f.done.stdout)
        self.assertEqual(f.labels['hidden_seen'], 'no')
        self.assertEqual(f.after, f.before)
        self.assertEqual(f.missing.returncode, 2)

    def test_two_tasks_with_the_same_exclusive_name_never_run_their_check_commands_at_the_same_time(self):
        f = got('exclusive_locks')
        for code, out, err in f.ran:
            self.assertEqual(code, 0, out + err)
        self.assertGreaterEqual(len(f.log), 4, 'each run ran the lock command more than once')
        self.assertEqual(len(f.log) % 2, 0)
        for index in range(0, len(f.log), 2):
            self.assertEqual(f.log[index:index + 2], ['start', 'end'], 'a command started while another had not ended: ' + ' '.join(f.log))

    def test_a_model_session_has_the_worker_variable_and_no_command_of_the_engine_has_it(self):
        f = got('exclusive_locks')
        self.assertTrue(f.command_workers, 'the check commands ran')
        self.assertEqual(set(f.command_workers), {'[]'}, 'script steps and acceptance commands carry no PANGOLOOP_WORKER')
        self.assertTrue(f.session_workers)
        for name in f.session_workers:
            self.assertRegex(name or '', r'^\d+-[\w-]+$', 'every model session is marked with its worker name')

    def test_two_tasks_sealed_and_run_at_the_same_time_both_end_verified(self):
        f = got('two_at_once')
        for code, out, err in f.sealed + f.ran:
            self.assertEqual(code, 0, out + err)
        self.assertEqual(f.keys, ['closed', 'closed'])
        self.assertEqual(f.counts, ['1', '1'])
        self.assertEqual(f.after, f.before)
        self.assertEqual(f.leaks, [])


class Prices(unittest.TestCase):
    """The line before a run that has a budget and no priced model."""

    def ctx(self, prices, budget=1.0, ui=False):
        import types as t
        return t.SimpleNamespace(task=t.SimpleNamespace(budget_usd=budget, ui=ui),
                                 cfg=t.SimpleNamespace(routes={'review': ('review-model', 'p'), 'ui': ('ui-model', 'p')},
                                                       default_route=('code-model', 'p'), prices=prices))

    def test_no_price_for_any_model_of_the_routes_says_the_budget_cannot_stop_anything(self):
        said = taskstages.unpriced_budget(self.ctx({}))
        self.assertEqual(len(said), 1)
        self.assertIn('cannot stop anything', said[0])
        self.assertIn('[prices', said[0])
        self.assertIn('code-model', said[0])

    def test_one_price_among_them_or_no_budget_says_nothing(self):
        row = {'input': 1.0, 'output': 2.0, 'cache_read': 0.1, 'cache_write': 1.0}
        self.assertEqual(taskstages.unpriced_budget(self.ctx({'review-model': row})), [])
        self.assertEqual(taskstages.unpriced_budget(self.ctx({'code-': row})), [], 'a prefix of a model id counts')
        self.assertEqual(taskstages.unpriced_budget(self.ctx({}, budget=None)), [])
        self.assertEqual(len(taskstages.unpriced_budget(self.ctx({'ui-model': row}, ui=False))), 1, 'a ui price counts only for a ui task')
        self.assertEqual(taskstages.unpriced_budget(self.ctx({'ui-model': row}, ui=True)), [])


class Experiment(unittest.TestCase):
    def test_seal_draws_distinct_seeds_and_keeps_the_held_out_ones_out_of_every_folder_and_branch(self):
        f = got('experiment_missed')
        self.assertEqual(f.seal.returncode, 0, f.seal.stdout + f.seal.stderr)
        self.assertEqual(f.key_state, 'closed')
        self.assertEqual((len(f.work), len(f.held)), (5, 4))
        self.assertEqual(len(set(f.work) | set(f.held)), 9, 'the seeds are distinct, also between the two sets')
        self.assertIn(','.join(str(seed) for seed in f.work), f.seal.stdout)
        for seed in f.held:
            self.assertNotIn(str(seed), f.seal.stdout)
        self.assertEqual(f.runs_after_seal, [], 'no run was made')
        self.assertEqual(f.again.returncode, 2)
        self.assertIn('--replace', f.again.stderr)
        self.assertIn(','.join(str(seed) for seed in f.work), f.plan)
        self.assertEqual(f.where, [], 'a held-out seed is in no file, run folder, branch or ref')
        self.assertEqual(f.head, f.before['head'])

    def test_a_miss_is_an_outcome_and_the_run_ends_verified_with_exit_0(self):
        f = got('experiment_missed')
        self.assertEqual(f.run.returncode, 0, f.run.stdout + f.run.stderr)
        self.assertIn('verified', f.run.stdout)
        self.assertIn('outcome: missed', f.run.stdout)
        self.assertEqual(f.result['verdict'], 'verified')
        self.assertEqual(f.count, '1')
        self.assertIn('reports/search-speed/REPORT.md', f.tree)
        self.assertEqual(f.labels['type'], 'experiment')

    def test_a_hit_is_an_outcome_too(self):
        f = got('experiment_met')
        self.assertEqual(f.run.returncode, 0, f.run.stdout + f.run.stderr)
        self.assertIn('outcome: met', f.run.stdout)

    def test_a_report_without_its_sections_is_not_accepted(self):
        f = got('experiment_bad_report')
        self.assertEqual(f.run.returncode, 1, f.run.stdout + f.run.stderr)
        self.assertIn('not verified', f.run.stdout)


class TemplateFiles(unittest.TestCase):
    """The project's templates against the ones the package ships; each test works in a project of its own."""

    def own(self):
        return Scene(self)

    def test_templates_lists_same_differs_missing_and_writes_only_the_missing(self):
        s = self.own()
        templates = os.path.join(s.folder, '.pangoloop', 'templates')
        roles = os.path.join(s.folder, '.pangoloop', 'roles')
        with open(os.path.join(templates, 'code.md'), 'a') as handle:
            handle.write('\n# my own line\n')
        os.remove(os.path.join(templates, 'merge-clean.md'))
        os.remove(os.path.join(roles, 'merger.md'))
        done = s.task('templates')
        self.assertEqual(done.returncode, 0, done.stderr)
        state = {line.split()[1]: line.split()[2] for line in done.stdout.splitlines() if line.startswith(('template', 'role'))}
        self.assertEqual((state['code.md'], state['merge-clean.md'], state['code-seal.md'], state['merger.md'], state['reviewer.md']),
                         ('differs', 'missing', 'same', 'missing', 'same'))
        diff = s.task('templates', '--diff', 'code.md')
        self.assertIn('+# my own line', diff.stdout)
        written = s.task('templates', '--write-missing')
        self.assertEqual(written.returncode, 0, written.stderr)
        self.assertIn('wrote the template merge-clean.md', written.stdout)
        self.assertIn('wrote the role merger.md', written.stdout)
        with open(os.path.join(templates, 'code.md')) as handle:
            self.assertIn('# my own line', handle.read(), 'a file that exists is left as it is')
        self.assertIn('nothing was missing', s.task('templates', '--write-missing').stdout)

    def edited(self, s):
        """code.md and code-seal.md edited, merge-clean.md removed; the paths and the edited texts."""
        templates = os.path.join(s.folder, '.pangoloop', 'templates')
        for name in ('code.md', 'code-seal.md'):
            with open(os.path.join(templates, name), 'a') as handle:
                handle.write('\n# my own line\n')
        os.remove(os.path.join(templates, 'merge-clean.md'))
        return templates

    def text(self, path):
        with open(path) as handle:
            return handle.read()

    def test_write_replaces_the_named_ones_with_the_shipped_text_and_nothing_else(self):
        from pangoloop import example_templates
        s = self.own()
        templates = self.edited(s)
        done = s.task('templates', '--write', 'code.md', 'merge-clean')
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn('wrote the template code.md', done.stdout)
        self.assertIn('wrote the template merge-clean.md', done.stdout)
        self.assertEqual(self.text(os.path.join(templates, 'code.md')), example_templates.TEMPLATES['code.md'])
        self.assertEqual(self.text(os.path.join(templates, 'merge-clean.md')), example_templates.TEMPLATES['merge-clean.md'])
        self.assertIn('# my own line', self.text(os.path.join(templates, 'code-seal.md')), 'a file that was not named is left as it is')
        again = s.task('templates', '--write', 'code.md')
        self.assertIn('left as it is', again.stdout)
        self.assertEqual([name for name in os.listdir(templates) if name.endswith('.writing')], [])

    def test_write_refuses_an_unknown_name_and_writes_nothing(self):
        s = self.own()
        templates = self.edited(s)
        before = self.text(os.path.join(templates, 'code.md'))
        done = s.task('templates', '--write', 'code.md', 'nonesuch.md')
        self.assertEqual(done.returncode, 2, (done.stdout, done.stderr))
        self.assertIn("'nonesuch.md'", done.stdout + done.stderr)
        self.assertIn('nothing was written', done.stdout + done.stderr)
        self.assertEqual(self.text(os.path.join(templates, 'code.md')), before)

    def test_write_differing_lists_the_ones_that_differ_first_and_leaves_missing_ones_alone(self):
        from pangoloop import example_templates
        s = self.own()
        templates = self.edited(s)
        done = s.task('templates', '--write-differing')
        self.assertEqual(done.returncode, 0, done.stderr)
        lines = done.stdout.splitlines()
        self.assertTrue(lines[0].startswith('differing from the shipped text: '), lines[0])
        self.assertIn('code.md', lines[0])
        self.assertIn('code-seal.md', lines[0])
        self.assertNotIn('merge-clean.md', lines[0])
        self.assertLess(lines.index(lines[0]), min(i for i, line in enumerate(lines) if line.startswith('wrote the template')))
        for name in ('code.md', 'code-seal.md'):
            self.assertEqual(self.text(os.path.join(templates, name)), example_templates.TEMPLATES[name])
        self.assertFalse(os.path.exists(os.path.join(templates, 'merge-clean.md')), 'only --write-missing writes a missing one')
        self.assertIn('differing from the shipped text: none', s.task('templates', '--write-differing').stdout)

    def test_no_other_command_writes_a_template_and_the_flags_do_not_mix(self):
        s = self.own()
        templates = self.edited(s)
        before = self.text(os.path.join(templates, 'code.md'))
        for args in (('templates',), ('templates', '--write-missing'), ('templates', '--diff', 'code.md'), ('check', s.task_file)):
            s.task(*args)
            self.assertEqual(self.text(os.path.join(templates, 'code.md')), before, args)
        done = s.task('templates', '--write-missing', '--write-differing')
        self.assertEqual(done.returncode, 2)
        self.assertEqual(self.text(os.path.join(templates, 'code.md')), before)

    def test_a_missing_template_refuses_plan_seal_run_and_merge_naming_the_command_that_writes_it(self):
        s = self.own()
        templates = os.path.join(s.folder, '.pangoloop', 'templates')
        for name in ('code.md', 'code-seal.md', 'merge-clean.md', 'merge-conflict.md'):
            path = os.path.join(templates, name)
            if os.path.exists(path):
                os.rename(path, path + '.kept')
        for args in (('plan', s.task_file), ('plan', s.task_file, '--stage', 'seal'), ('seal', s.task_file, '--no-baseline'),
                     ('run', s.task_file)):
            done = s.task(*args)
            self.assertEqual(done.returncode, 2, (args, done.stdout, done.stderr))
            self.assertIn('pangoloop task templates --write-missing', done.stdout + done.stderr, args)


if __name__ == '__main__':
    unittest.main()
