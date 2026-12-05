"""The merge stage of a task (`pangoloop task merge`): a verified task, one commit on its branch, goes into the project's main branch as one
commit, with the checks run again when the branch has moved, a worker for a conflict, and nothing of the owner's checkout overwritten.

The project is the small text-indexing repository of tests/test_task_stages.py, made by `pangoloop init`. One real task goes through
seal, run and merge. The other tasks are made verified by a plan with one script node that writes their files (a run with the labels,
the branch and the result commit of a task run, in a second or two); the merge runs themselves are real, with the stand-in for the
model of tests/task_stub.py. The scenarios start together in setUpModule, and each test reads the facts of its scenario. No repository
here has a remote: nothing is pushed, and the files of a project folder change only by git's own fast-forward."""
import concurrent.futures
import fcntl
import json
import os
import subprocess
import sys
import time
import types
import unittest
from unittest import mock

import project_helpers as h
import support
import test_task_stages as ts
from pangoloop import taskmerge, taskstages

TASK_BRANCH = 'task/{id}-r{revision}'
OWNER = ('Owner One', 'owner@example.test')

APPLY = ('import json\nimport os\nimport sys\n\nfor path, text in json.load(open(sys.argv[1])).items():\n'
         '    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)\n    with open(path, "w") as handle:\n        handle.write(text)\n')
FAKE_PLAN = '''# Plan: a task made verified for a test

Repository: `{{{{REPO}}}}`, branch `{{{{BRANCH}}}}`.

All nodes work in the same folder, the repository folder.

## Nodes

### do
- label: Write the files
- kind: script
- depends_on: none
- write_scope: **
- STEPS: {steps}
{final}
## Task statement

Nothing to do.
'''
FINAL = '''
### final
- label: The measurement
- kind: script
- depends_on: do
- write_scope: nothing
- STEPS: run `echo "PANGOLOOP-OUTCOME: {outcome}"`
'''
ALPHA_TOK = 'def tokenize(text):\n    return [w.strip(\',"\') for w in text.split()]\n'
GAMMA_TOK = 'def tokenize(text):\n    return [w.lower() for w in text.split()]\n'
EPSILON_TOK = 'def tokenize(text):\n    return [w.upper() for w in text.split()]\n'
JOINED_TOK = 'def tokenize(text):\n    return [w.strip(\',"\').lower() for w in text.split()]\n'
HEAD = ("import os\nimport sys\nimport unittest\n\n"
        "sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '..', 'src'))\n")


def hidden_test(import_line, body):
    return f'{HEAD}{import_line}\n\n\nclass Hidden(unittest.TestCase):\n    def test_it(self):\n        {body}\n'


def visible_test(name, import_line, body):
    return f'{HEAD}{import_line}\n\n\nclass {name}(unittest.TestCase):\n    def test_it(self):\n        {body}\n'


TOK = 'from index.text.tok import tokenize'
TASKS = {
    'alpha': {'work': {'src/index/text/tok.py': ALPHA_TOK,
                       'tests/index/test_alpha.py': visible_test('Alpha', TOK, "self.assertEqual(tokenize('a, b'), ['a', 'b'])")},
              'hidden': hidden_test(TOK, "self.assertEqual(tokenize('a, b'), ['a', 'b'])")},
    'beta': {'work': {'src/index/text/words.py': 'def count_words(text):\n    return len(text.split())\n',
                      'docs/RULES.md': 'Words are split on white space.\nWords are counted too.\n',
                      'tests/index/test_beta.py': visible_test('Beta', 'from index.text.words import count_words',
                                                               "self.assertEqual(count_words('a b'), 2)")},
             'hidden': hidden_test('from index.text.words import count_words', "self.assertEqual(count_words('a b'), 2)")},
    'gamma': {'work': {'src/index/text/tok.py': GAMMA_TOK,
                       'tests/index/test_gamma.py': visible_test('Gamma', TOK, "self.assertEqual(tokenize('A b'), ['a', 'b'])")},
              'hidden': hidden_test(TOK, "self.assertEqual(tokenize('A b'), ['a', 'b'])")},
    'delta': {'work': {'src/index/text/extra.py': 'VALUE = 1\n',
                       'tests/index/test_delta.py': visible_test('Delta', TOK, "self.assertEqual(tokenize('x, y'), ['x,', 'y'])")},
              'hidden': hidden_test('from index.text.extra import VALUE', 'self.assertEqual(VALUE, 1)')},
    'epsilon': {'work': {'src/index/text/tok.py': EPSILON_TOK,
                         'tests/index/test_epsilon.py': visible_test('Epsilon', TOK, "self.assertEqual(tokenize('a'), ['A'])")},
                'hidden': hidden_test(TOK, "self.assertEqual(tokenize('a'), ['A'])")},
}
ADVANCE = ('#!/bin/sh\n# the first time it runs, the branch main moves on (a commit that adds docs/MOVED.md), as another person would do it\n'
           'marker="$PANGOLOOP_REPO/.git/advanced-once"\n[ -e "$marker" ] && exit 0\ntouch "$marker"\ncd "$PANGOLOOP_REPO" || exit 1\n'
           'temp="$(mktemp -d)"\nexport GIT_INDEX_FILE="$temp/index"\ngit read-tree main\n'
           'blob="$(echo moved | git hash-object -w --stdin)"\ngit update-index --add --cacheinfo "100644,$blob,docs/MOVED.md"\n'
           'tree="$(git write-tree)"\nunset GIT_INDEX_FILE\n'
           'commit="$(git -c user.name=other -c user.email=other@example.test commit-tree "$tree" -p main -m "somebody else moves main")"\n'
           'git update-ref refs/heads/main "$commit"\n')
ADVANCING_TOML = ts.TOML.replace('"test -f docs/RULES.md"]', '"test -f docs/RULES.md", "sh bench/advance.sh"]')


class MScene(ts.Scene):
    """The scene of tests/test_task_stages.py, with an identity in the project, the makers of verified tasks and the merge command."""

    def __init__(self, test, toml=ts.TOML, files=None, identity=True):
        super().__init__(test, toml=toml, files=files)
        if identity:
            self.git('config', 'user.name', OWNER[0])
            self.git('config', 'user.email', OWNER[1])
        self.apply = os.path.join(self.home, 'apply.py')
        with open(self.apply, 'w') as handle:
            handle.write(APPLY)
        self.paths: dict = {}
        self.begun = time.time()

    def define(self, id, work=None, hidden=None):
        """A code task: its file, its sealed set (from a folder, checked on the base), and the files its verified run will hold."""
        spec = TASKS[id]
        path = self.write_task(f'{id}.md', ts.code_task(id=id).replace('title: Tokenizer must not keep punctuation', f'title: Task {id}'))
        material = os.path.join(self.home, f'material-{id}')
        os.makedirs(material, exist_ok=True)
        with open(os.path.join(material, 'test_hidden.py'), 'w') as handle:
            handle.write(hidden or spec['hidden'])
        done = self.task('seal', path, '--from', material, '--no-baseline')   # a check of this project moves the real branch
        assert done.returncode == 0, done.stdout + done.stderr
        self.paths[id] = (path, work or spec['work'])
        return path

    def fake_command(self, id, files, revision=1, attempt=1, fail=False, outcome=None, kind='code', base=None):
        name, branch = taskstages.run_names(types.SimpleNamespace(id=id, revision=revision), attempt, 'run')
        spec = os.path.join(self.home, f'{name}.files.json')
        with open(spec, 'w') as handle:
            json.dump(files, handle)
        steps = f'run `{sys.executable} {self.apply} {spec}`' + (' ; run `false`' if fail else '')
        final = FINAL.format(outcome=outcome) if outcome else ''
        plan = os.path.join(self.home, f'{name}.plan.md')
        with open(plan, 'w') as handle:
            handle.write(FAKE_PLAN.format(steps=steps, final=final))
        command = [sys.executable, '-m', 'pangoloop', 'run', plan, '--project', self.folder, '--name', name, '--base', base or self.base,
                   '--branch', branch, '--no-land']
        for label, value in (('task', id), ('revision', revision), ('type', kind), ('stage', 'run'), ('attempt', attempt)):
            command += ['--label', f'{label}={value}']
        return name, command

    def fake_runs(self, *items):
        """Verified (or failing) runs of the tasks, started together. items: (id, keyword arguments of fake_command)."""
        started = []
        for id, kw in items:
            files = kw.pop('files', None) or self.paths[id][1]
            name, command = self.fake_command(id, files, **kw)
            started.append((name, subprocess.Popen(command, cwd=self.folder, env=self.env, stdout=subprocess.PIPE,
                                                   stderr=subprocess.STDOUT, text=True)))
        out = {}
        for name, process in started:
            out[name] = (process.wait(), process.stdout.read())
        return out

    def merge(self, id, *args, **kw):
        return self.task('merge', self.paths[id][0], *args, **kw)

    def good(self, done):
        assert done.returncode == 0, done.stdout + done.stderr
        return done

    def commit_facts(self, rev='main'):
        text = self.git('log', '-1', '--format=%H|%P|%an|%ae|%cn|%ce|%s|%b', rev)
        found = text.split('|', 7)
        return {'commit': found[0], 'parents': found[1].split(), 'author': (found[2], found[3]), 'committer': (found[4], found[5]),
                'subject': found[6], 'body': found[7].strip()}

    def merge_runs(self):
        return sorted(name for name in os.listdir(self.runs) if name.startswith('merge-')) if os.path.isdir(self.runs) else []

    def facts_file(self, run):
        return h.read_json(os.path.join(self.run_folder(run), 'merge.json'))

    def calls(self):
        """The calls of the stand-in model (none at all when no worker was asked)."""
        return super().calls() if os.path.exists(self.env['STUB_LOG']) else []

    def stub_calls(self, run):
        return [call for call in self.calls() if call['run'] == run]

    def linear(self):
        """The history of main since the base: [(commit, parents)], oldest first."""
        lines = self.git('log', '--reverse', '--format=%H %P', f'{self.base}..main').splitlines()
        return [(line.split()[0], line.split()[1:]) for line in lines]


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
    POOL.append(concurrent.futures.ThreadPoolExecutor(max_workers=int(os.environ.get('TASK_TESTS_WORKERS', '7'))))
    if not os.environ.get('TASK_TESTS_LAZY'):
        for name in SCENARIOS:
            got_future(name)


def got_future(name):
    if name not in FUTURES:
        FUTURES[name] = POOL[0].submit(SCENARIOS[name])
    return FUTURES[name]


def tearDownModule():
    POOL[0].shutdown(wait=True)
    POOL.clear()
    FUTURES.clear()


def facts_of(**kw):
    return types.SimpleNamespace(**kw)


# ---------------------------------------------------------------- the scenarios

@scenario
def flow():
    """One real task end to end: seal, run, merge. The branch has not moved since the base."""
    s = MScene(MODULE)
    f = facts_of(s=s)
    s.good(s.seal())
    s.script(s.work_script())
    s.good(s.task('run', s.task_file))
    f.task_tip = s.git('rev-parse', 'task/tokenizer-fix-r1')
    f.task_tree = s.git('rev-parse', 'task/tokenizer-fix-r1^{tree}')
    f.before = s.facts()
    f.calls_before = len(s.calls())
    f.merged = s.task('merge', s.task_file)
    f.after = s.facts()
    f.baseline = s.task('baseline')
    f.baseline_forced = s.task('baseline', '--force')
    f.commit = s.commit_facts()
    f.main_tree = s.git('rev-parse', 'main^{tree}')
    f.runs = s.merge_runs()
    f.json = s.facts_file('task-tokenizer-fix-r1')
    f.task_branch_after = s.git('rev-parse', 'task/tokenizer-fix-r1')
    f.again = s.task('merge', s.task_file)
    f.calls_after = len(s.calls())
    f.refs = s.git('for-each-ref', '--format=%(refname)')
    return f


@scenario
def sequence():
    """Five tasks verified on the same base, merged one after the other into a branch that moves: a fast one into a checkout with
    changes of the owner's, one the owner's change blocks and then lets through, one that conflicts and is joined by a worker, one whose
    conflict is not resolved, and one that conflicts with nothing in the text and still fails the checks."""
    s = MScene(MODULE)
    f = facts_of(s=s)
    for id in TASKS:
        s.define(id)
    ran = s.fake_runs(*[(id, {}) for id in TASKS])
    assert all(code == 0 for code, _ in ran.values()), ran
    f.base = s.base
    # a: the branch has not moved; the owner has a changed tracked file and an untracked file that the merge does not touch
    measure = os.path.join(s.folder, 'bench', 'measure.sh')
    with open(measure, 'a') as handle:
        handle.write('# the owner is working here\n')
    with open(os.path.join(s.folder, 'notes.txt'), 'w') as handle:
        handle.write('my notes\n')
    f.a_before = s.facts()
    f.a = s.merge('alpha')
    f.a_after = s.facts()
    f.a_commit = s.commit_facts()
    f.a_runs = s.merge_runs()
    s.git('checkout', '--', 'bench/measure.sh')
    os.remove(os.path.join(s.folder, 'notes.txt'))
    # b: the branch moved; the merge run replays and checks; the owner's change to docs/RULES.md blocks the move
    rules = os.path.join(s.folder, 'docs', 'RULES.md')
    with open(rules, 'a') as handle:
        handle.write('The owner is writing this line.\n')
    f.b_before = s.facts()
    f.b_tip_before = s.git('rev-parse', 'main')
    f.b_blocked = s.merge('beta')
    f.b_blocked_after = s.facts()
    f.b_tip_blocked = s.git('rev-parse', 'main')
    f.b_runs_blocked = s.merge_runs()
    f.b_calls_blocked = len(s.calls())
    f.b_pending = s.git('for-each-ref', '--format=%(refname)', 'refs/pangoloop/merge')
    s.git('checkout', '--', 'docs/RULES.md')
    f.b_before_second = s.facts()
    f.b = s.merge('beta')
    f.b_runs = s.merge_runs()
    f.b_calls = len(s.calls())
    f.b_commit = s.commit_facts()
    f.b_baseline = s.task('baseline')
    f.b_json = s.facts_file('merge-beta-r1')
    f.b_pending_after = s.git('for-each-ref', '--format=%(refname)', 'refs/pangoloop/merge')
    f.b_workspace = os.path.exists(os.path.join(s.run_folder('merge-beta-r1'), 'root'))
    f.b_branches = s.git('branch', '--list', 'merge/*', 'pangoloop/merge-*')
    with open(os.path.join(s.run_folder('merge-beta-r1'), 'plan.md')) as handle:
        f.b_plan = handle.read()
    f.b_labels = s.report('merge-beta-r1')['labels']
    f.b_result = s.result('merge-beta-r1')
    f.b_final_commands = commands_of(s, 'merge-beta-r1', 'final')
    f.b_tree_files = s.git('ls-tree', '-r', '--name-only', 'main').split()
    # c: a conflict with alpha's change of tok.py, joined by the worker
    s.script({'replay-rebase1': [{'write': {'src/index/text/tok.py': JOINED_TOK}}]})
    f.c_before = s.facts()
    f.c = s.merge('gamma')
    f.c_commit = s.commit_facts()
    f.c_json = s.facts_file('merge-gamma-r1')
    f.c_result = s.result('merge-gamma-r1')
    f.c_calls = [call['node'] for call in s.stub_calls('merge-gamma-r1')]
    f.c_labels = s.report('merge-gamma-r1')['labels']
    f.c_tok = s.git('show', 'main:src/index/text/tok.py') + '\n'
    with open(os.path.join(s.run_folder('merge-gamma-r1'), 'plan.md')) as handle:
        f.c_plan = handle.read()
    f.c_prompt = next(call['prompt'] for call in s.stub_calls('merge-gamma-r1') if call['node'] == 'replay-rebase1')
    # d: a conflict nobody resolves
    s.script({'replay-rebase1': ['nothing']})
    f.d_tip_before = s.git('rev-parse', 'main')
    f.d_before = s.facts()
    f.d = s.merge('epsilon')
    f.d_after = s.facts()
    f.d_tip_after = s.git('rev-parse', 'main')
    f.d_json = s.facts_file('merge-epsilon-r1')
    f.d_result = s.result('merge-epsilon-r1')
    # e: no conflict in the text, and the merged result fails the checks
    f.e_before = s.facts()
    f.e = s.merge('delta')
    f.e_after = s.facts()
    f.e_json = s.facts_file('merge-delta-r1')
    f.e_result = s.result('merge-delta-r1')
    f.e_labels = s.report('merge-delta-r1')['labels']
    f.history = s.linear()
    f.tips = {id: s.git('rev-parse', f'task/{id}-r1') for id in TASKS}
    return f


def commands_of(s, run, node):
    """The commands a script node of the run ran, from its transcript."""
    folder = os.path.join(s.run_folder(run), 'workers')
    found = []
    for name in sorted(os.listdir(folder)):
        if name.endswith('-' + node):
            with open(os.path.join(folder, name, 'events.jsonl')) as handle:
                for line in handle:
                    event = json.loads(line)
                    if event.get('type') == 'tool_use':
                        found.append(event['input']['command'])
    return found


@scenario
def moves():
    """The project folder is off the branch, so no checkout has it: the branch is moved with update-ref. Then a branch that moves while the
    merge run works (a check of the project does it): the stage starts again."""
    s = MScene(MODULE, toml=ADVANCING_TOML, files={'bench/advance.sh': ADVANCE})
    f = facts_of(s=s)
    for id in ('alpha', 'beta'):
        s.define(id)
    ran = s.fake_runs(('alpha', {}), ('beta', {}))
    assert all(code == 0 for code, _ in ran.values()), ran
    s.git('checkout', '--detach')
    with open(os.path.join(s.folder, 'notes.txt'), 'w') as handle:
        handle.write('my notes\n')
    f.before = s.facts()
    f.worktrees = s.git('worktree', 'list', '--porcelain')
    f.a = s.merge('alpha')
    f.a_after = s.facts()
    f.a_tip = s.git('rev-parse', 'main')
    f.a_json = s.facts_file('task-alpha-r1')
    f.b = s.merge('beta')
    f.b_after = s.facts()
    f.b_json = s.facts_file('merge-beta-r1-try2') if os.path.isdir(s.run_folder('merge-beta-r1-try2')) else None
    f.runs = s.merge_runs()
    f.history = s.linear()
    f.moved_files = s.git('ls-tree', '-r', '--name-only', 'main').split()
    f.reflog = s.git('reflog', 'show', 'main', '-n', '3')
    return f


@scenario
def killed_merges():
    """A merge that ends exactly where a dispatcher could be killed: after the merge run is written down and before it starts, then (the
    same task, the next call) after it started and before the call saw its end. The third call waits for the run that is there."""
    s = MScene(MODULE)
    f = facts_of(s=s)
    for id in ('beta', 'delta'):
        s.define(id)
    ran = s.fake_runs(('beta', {}), ('delta', {}))
    assert all(code == 0 for code, _ in ran.values()), ran
    s.good(s.merge('beta'))   # the branch moves on: delta needs a merge run
    intent = os.path.join(s.run_folder('task-delta-r1'), taskmerge.RUN_INTENT_FILE)
    f.intent_exists = lambda: os.path.exists(intent)
    f.first = s.merge('delta', env=dict(s.env, PANGOLOOP_KILL_AT='merge:after-record'))
    f.first_runs = s.merge_runs()
    f.first_intent = h.read_json(intent) if os.path.exists(intent) else None
    f.second = s.merge('delta', env=dict(s.env, PANGOLOOP_KILL_AT='merge:launched'))
    f.second_runs = s.merge_runs()
    f.second_intent = h.read_json(intent) if os.path.exists(intent) else None
    f.tip_at_kill = s.git('rev-parse', 'main')
    f.third = s.merge('delta')
    f.third_runs = s.merge_runs()
    f.intent_after = os.path.exists(intent)
    f.history = s.linear()
    f.json = s.facts_file('merge-delta-r1')
    return f


@scenario
def two_at_once():
    """Two merges started together, while a third party holds the lock: both say that they wait and for whom; then both end, one
    after the other, and the history is linear."""
    s = MScene(MODULE)
    f = facts_of(s=s)
    for id in ('alpha', 'beta'):
        s.define(id)
    ran = s.fake_runs(('alpha', {}), ('beta', {}))
    assert all(code == 0 for code, _ in ran.values()), ran
    common = os.path.join(s.folder, '.git')
    path = os.path.join(common, 'pangoloop-merge-main.lock')
    handle = os.open(path, os.O_CREAT | os.O_RDWR, 0o644)
    fcntl.flock(handle, fcntl.LOCK_EX)
    os.write(handle, json.dumps({'task': 'a-holder r1', 'pid': 4242}).encode())
    processes = [s.popen('merge', s.paths[id][0]) for id in ('alpha', 'beta')]
    f.waiting = [process.stdout.readline() for process in processes]   # each says it waits, before anything else
    f.tips_while_held = s.git('rev-parse', 'main')
    os.close(handle)   # released
    f.ended = [(process.wait(), process.stdout.read(), process.stderr.read()) for process in processes]
    f.history = s.linear()
    f.after = s.facts()
    f.commits = [s.commit_facts(commit) for commit, _ in f.history]
    f.runs = s.merge_runs()
    f.jsons = {name: s.facts_file(name) for name in ('task-alpha-r1', 'task-beta-r1', *f.runs) if os.path.exists(
        os.path.join(s.run_folder(name), 'merge.json'))}
    f.lock_after = open(path).read()
    return f


@scenario
def refusals():
    """What is refused, with the project's identity and the old git; a merge started with --detach."""
    s = MScene(MODULE, identity=False)
    f = facts_of(s=s)
    for id in ('alpha', 'beta', 'gamma'):
        s.define(id)
    ran = s.fake_runs(('alpha', {}), ('beta', {'fail': True}), ('gamma', {}))
    f.ran = ran
    f.before = s.facts()
    f.tip = s.git('rev-parse', 'main')
    f.no_identity = s.merge('alpha')
    f.after_refusal = s.facts()
    f.tip_after_refusal = s.git('rev-parse', 'main')
    s.git('config', 'user.email', OWNER[1])
    f.no_name = s.merge('alpha')
    s.git('config', 'user.name', OWNER[0])
    f.not_verified = s.merge('beta')
    f.never_run = s.task('merge', s.write_task('never.md', ts.code_task(id='never-run')))
    # a branch with two commits: gamma's branch gets one more commit
    tip = s.git('rev-parse', 'task/gamma-r1')
    extra = s.git('commit-tree', f'{tip}^{{tree}}', '-p', tip, '-m', 'a second commit')
    s.git('update-ref', 'refs/heads/task/gamma-r1', extra)
    f.two_commits = s.merge('gamma')
    f.no_branch = s.merge('alpha', '--into', 'no-such-branch')
    f.report_only_code = s.merge('alpha', '--report-only')
    f.bad_attempt = s.merge('alpha', '--attempt', '0')
    f.unknown_attempt = s.merge('alpha', '--attempt', '7')
    f.facts_untouched = s.facts()
    f.attempt_two = s.fake_runs(('beta', {'attempt': 2}))
    f.merged_attempt = s.merge('beta', '--attempt', '2')
    f.attempt_commit = s.commit_facts()
    f.twice = s.merge('beta', '--attempt', '2')
    f.twice_first = s.merge('beta')
    f.tip_before_detach = s.git('rev-parse', 'main')
    f.detached = s.merge('alpha', '--detach')
    f.detached_ended = h.wait_for(lambda: s.git('rev-parse', 'main') != f.tip_before_detach or None, 240, 0.5)
    f.detached_log = None
    if f.detached.returncode == 0:
        logs = [n for n in os.listdir(s.runs) if n.startswith('.merge-alpha')]
        f.detached_log = open(os.path.join(s.runs, logs[0])).read() if logs else None
    f.detached_commit = s.commit_facts()
    return f


@scenario
def experiments():
    """An experiment that missed its target is not merged by itself, `--report-only` takes the report alone, one that met merges whole."""
    s = MScene(MODULE)
    f = facts_of(s=s)
    s.define('alpha')
    for id, text in (('search-speed', ts.EXPERIMENT), ('second-search', ts.EXPERIMENT.replace('id: search-speed', 'id: second-search')),
                     ('third-search', ts.EXPERIMENT.replace('id: search-speed', 'id: third-search')),
                     ('fourth-search', ts.EXPERIMENT.replace('id: search-speed', 'id: fourth-search'))):
        s.paths[id] = (s.write_task(f'{id}.md', text), {'src/index/search/change.txt': 'faster\n', f'reports/{id}/REPORT.md': ts.REPORT,
                                                         f'reports/{id}/data.csv': '1,2\n'})
    ran = s.fake_runs(('alpha', {}), ('search-speed', {'outcome': 'missed', 'kind': 'experiment'}),
                      ('second-search', {'outcome': 'met', 'kind': 'experiment'}), ('third-search', {'kind': 'experiment'}),
                      ('fourth-search', {'outcome': 'missed', 'kind': 'experiment'}))
    assert all(code == 0 for code, _ in ran.values()), ran
    f.head0 = s.facts()
    f.missed = s.merge('search-speed')
    f.missed_facts = s.facts()
    f.no_reason = s.merge('search-speed', '--accept-missed')
    f.both = s.merge('search-speed', '--accept-missed', '--reason', 'x', '--report-only')
    f.code_refused = s.merge('alpha', '--accept-missed', '--reason', 'x')
    f.met_refused = s.merge('second-search', '--accept-missed', '--reason', 'x')
    f.none_refused = s.merge('third-search', '--accept-missed', '--reason', 'x')
    f.refusals_facts = s.facts()
    f.no_outcome = s.merge('third-search')
    # the branch moves, then the report alone goes in on top of it
    s.good(s.merge('alpha'))
    f.alpha_tip = s.git('rev-parse', 'main')
    f.report_only = s.merge('search-speed', '--report-only')
    f.report_commit = s.commit_facts()
    f.report_changed = s.git('diff', '--name-only', f.alpha_tip, 'main').split()
    f.report_tree = s.git('ls-tree', '-r', '--name-only', 'main').split()
    f.report_json = s.facts_file('task-search-speed-r1')
    f.met = s.merge('second-search')
    f.met_tree = s.git('ls-tree', '-r', '--name-only', 'main').split()
    f.met_commit = s.commit_facts()
    f.accepted = s.merge('fourth-search', '--accept-missed', '--reason', 'the speed-up is real\n  although the target was missed')
    f.accepted_tree = s.git('ls-tree', '-r', '--name-only', 'main').split()
    f.accepted_commit = s.commit_facts()
    f.accepted_json = s.facts_file('merge-fourth-search-r1')
    return f


@scenario
def worktree():
    """The owner's checkout is another worktree (the project folder is off the branch): a change there that the merge touches blocks it."""
    s = MScene(MODULE)
    f = facts_of(s=s)
    s.define('beta')
    ran = s.fake_runs(('beta', {}))
    assert all(code == 0 for code, _ in ran.values()), ran
    s.git('checkout', '--detach')
    owner = os.path.join(s.home, 'owner-checkout')
    s.git('worktree', 'add', owner, 'main')
    rules = os.path.join(owner, 'docs', 'RULES.md')
    with open(rules, 'a') as handle:
        handle.write('Owner edit.\n')
    with open(rules, 'rb') as handle:
        f.bytes_before = handle.read()
    f.owner = os.path.realpath(owner)
    f.project_before = s.facts()
    f.status_before = h.git(owner, 'status', '--porcelain')
    f.blocked = s.merge('beta')
    with open(rules, 'rb') as handle:
        f.bytes_after = handle.read()
    f.status_after = h.git(owner, 'status', '--porcelain')
    f.tip_after_blocked = s.git('rev-parse', 'main')
    f.project_after = s.facts()
    f.pending = os.path.exists(os.path.join(s.run_folder('task-beta-r1'), 'merge-pending.json'))
    h.git(owner, 'checkout', '--', 'docs/RULES.md')
    f.second = s.merge('beta')
    f.merged_in_owner = open(os.path.join(owner, 'docs', 'RULES.md')).read()
    f.json = s.facts_file('task-beta-r1')
    f.runs = s.merge_runs()
    f.tip_after = s.git('rev-parse', 'main')
    f.pending_after = os.path.exists(os.path.join(s.run_folder('task-beta-r1'), 'merge-pending.json'))
    return f


# ---------------------------------------------------------------- the tests

class OneRealTask(unittest.TestCase):
    """The branch has not moved since the base: the verified tree is the result."""

    def test_after_a_merge_the_baseline_of_the_new_tip_is_passed_from_the_merge_and_runs_no_command(self):
        f = got('flow')
        for done in (f.baseline, got('sequence').b_baseline):
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
            self.assertIn('passed by the merge', done.stdout)
            self.assertIn('that the checks leave the tree clean', done.stdout)
            self.assertNotIn('in all', done.stdout, 'no command ran: no timings')
        self.assertIn('every command passed', f.baseline_forced.stdout, 'with --force the checks run, the copy is looked at')
        self.assertRegex(f.baseline.stdout, r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ')
        self.assertTrue(got('sequence').b_json['baseline_recorded'])

    def test_the_branch_gets_one_commit_whose_tree_is_the_tasks_and_no_merge_run_is_made(self):
        f = got('flow')
        self.assertEqual(f.merged.returncode, 0, f.merged.stdout + f.merged.stderr)
        self.assertEqual(f.commit['parents'], [f.s.base])
        self.assertEqual(f.main_tree, f.task_tree)
        self.assertEqual(f.runs, [])
        self.assertEqual(f.calls_after, f.calls_before, 'no worker was asked')
        self.assertIn('nothing ran again', f.merged.stdout)
        self.assertEqual(f.json['starts'], 1)
        self.assertFalse(f.json['moved_since_base'])
        self.assertFalse(f.json['checks_ran'])
        self.assertIsNone(f.json['merge_run'])
        self.assertEqual((f.json['old_tip'], f.json['new_tip']), (f.s.base, f.commit['commit']))
        self.assertEqual(f.json['code'], 0)
        for part in ('lock_wait', 'commit', 'move', 'total'):
            self.assertIn(part, f.json['seconds'])
        self.assertEqual(f.task_branch_after, f.task_tip, 'the task\'s branch stays')

    def test_the_message_is_the_title_and_the_task_and_the_identity_is_the_projects(self):
        f = got('flow')
        self.assertEqual(f.commit['subject'], 'Tokenizer must not keep punctuation')
        self.assertEqual(f.commit['body'], 'Task: tokenizer-fix r1')
        self.assertEqual(f.commit['author'], OWNER)
        self.assertEqual(f.commit['committer'], OWNER)

    def test_the_project_folder_changes_only_by_the_fast_forward(self):
        f = got('flow')
        self.assertEqual(f.after['branch'], 'main')
        self.assertEqual(f.after['status'], '')
        self.assertEqual(f.after['head'], f.commit['commit'])
        changed = {path for path in f.after['files'] if f.after['files'][path] != f.before['files'].get(path)}
        self.assertEqual(changed, {'src/index/text/tok.py', 'tests/index/test_visible.py'})
        self.assertIn(b'strip', f.after['files']['src/index/text/tok.py'])
        self.assertIn('git merge --ff-only', f.merged.stdout)
        self.assertEqual(f.refs.split().count('refs/heads/main'), 1)
        self.assertNotIn('refs/pangoloop/merge', f.refs, 'the prepared commit is not kept after the move')
        self.assertNotIn('remotes', f.refs)

    def test_a_task_that_is_merged_is_not_merged_again(self):
        f = got('flow')
        self.assertEqual(f.again.returncode, 2, f.again.stdout)
        self.assertIn('already', f.again.stderr)
        self.assertEqual(f.s.git('rev-parse', 'main'), f.commit['commit'])


class TheBranchMoved(unittest.TestCase):
    def test_a_merge_run_replays_checks_again_and_the_commit_sits_on_the_new_tip(self):
        f = got('sequence')
        self.assertEqual(f.b.returncode, 0, f.b.stdout + f.b.stderr)
        self.assertEqual(f.b_runs, ['merge-beta-r1'])
        self.assertEqual(f.b_commit['parents'], [f.a_commit['commit']])
        self.assertEqual(f.b_json['conflict'], False)
        self.assertTrue(f.b_json['moved_since_base'])
        self.assertTrue(f.b_json['checks_ran'])
        self.assertEqual(f.b_json['merge_run'], 'merge-beta-r1')
        self.assertEqual(f.b_json['merge_tree'], 'git merge-tree')
        self.assertEqual(f.b_labels, {'task': 'beta', 'revision': '1', 'type': 'code', 'stage': 'merge', 'attempt': '1', 'conflict': 'no'})
        self.assertEqual(f.b_result['verdict'], 'verified')
        self.assertEqual(f.b_result['nodes'], {'replay': 'accepted', 'final': 'accepted'})

    def test_the_replay_node_made_no_session_and_the_final_node_ran_the_checks_and_the_hidden_command(self):
        f = got('sequence')
        self.assertEqual(f.b_result['own_copies'][0]['sessions'], 0)
        self.assertEqual(f.b_result['own_copies'][0]['replayed'], f.tips['beta'])
        self.assertIn('- replay: ' + f.tips['beta'], f.b_plan)
        self.assertIn('role: merger', f.b_plan)
        commands = ' | '.join(f.b_final_commands)
        self.assertIn('python3 -m unittest discover -s tests/index', commands)
        self.assertIn('test -f docs/RULES.md', commands)
        self.assertIn('pangoloop sealed run beta-r1 -- ', commands)
        self.assertIn('tests/hidden', commands)

    def test_the_merged_tree_holds_both_tasks_and_the_workspace_and_branches_of_the_run_are_gone(self):
        f = got('sequence')
        for path in ('src/index/text/tok.py', 'tests/index/test_alpha.py', 'src/index/text/words.py', 'tests/index/test_beta.py'):
            self.assertIn(path, f.b_tree_files)
        self.assertFalse(f.b_workspace)
        self.assertEqual(f.b_branches.strip(), '')
        self.assertTrue(os.path.isdir(os.path.join(f.s.runs, 'merge-beta-r1')), 'the run folder stays as the record')
        self.assertEqual(f.b_pending_after.strip(), '')

    def test_the_facts_file_has_the_old_and_new_tip_the_run_and_the_seconds(self):
        f = got('sequence')
        facts = f.c_json
        self.assertEqual((facts['old_tip'], facts['new_tip']), (f.b_commit['commit'], f.c_commit['commit']))
        self.assertEqual((facts['starts'], facts['conflict_files'], facts['base']), (1, ['src/index/text/tok.py'], f.base))
        self.assertEqual((facts['task'], facts['revision'], facts['attempt'], facts['branch']), ('gamma', 1, 1, 'main'))
        for part in ('lock_wait', 'merge_tree', 'merge_run', 'commit', 'move', 'total'):
            self.assertIn(part, facts['seconds'])
        self.assertEqual(facts['merge_run'], 'merge-gamma-r1')
        self.assertTrue(facts['checks_ran'])
        self.assertIn('merged:', f.c.stdout)
        self.assertIn('checked the merged result again', f.c.stdout)
        self.assertIn('files in conflict: src/index/text/tok.py', f.c.stdout)


class AConflict(unittest.TestCase):
    def test_a_conflict_is_joined_by_the_worker_reviewed_and_checked(self):
        f = got('sequence')
        self.assertEqual(f.c.returncode, 0, f.c.stdout + f.c.stderr)
        self.assertEqual(f.c_tok, JOINED_TOK)
        self.assertEqual(f.c_json['conflict'], True)
        self.assertEqual(f.c_json['conflict_files'], ['src/index/text/tok.py'])
        self.assertEqual(f.c_labels['conflict'], 'yes')
        self.assertIn('review', f.c_calls, 'the review node ran')
        self.assertIn('replay-rebase1', f.c_calls)
        self.assertEqual(f.c_result['nodes'], {'replay': 'accepted', 'checks': 'accepted', 'review': 'accepted', 'final': 'accepted'})
        self.assertEqual(f.c_result['review_verdicts'], ['unreadable', 'PASS'], 'the review of the join has no CARD: line: refused once, then read')
        self.assertEqual(f.c_commit['parents'], [f.b_commit['commit']])
        self.assertIn('role: merger', f.c_plan)
        self.assertIn('Task: gamma r1', f.c_commit['body'])

    def test_the_worker_got_the_files_with_markers_and_the_task_of_a_stopped_rebase(self):
        f = got('sequence')
        self.assertIn('stopped on conflicts in: `src/index/text/tok.py`', f.c_prompt)
        self.assertIn('conflict markers', f.c_prompt)
        self.assertIn('Leave no marker behind', f.c_prompt)
        self.assertIn(f.tips['gamma'][:10], f.c_prompt)

    def test_a_conflict_nobody_resolves_ends_with_exit_1_and_the_branch_did_not_move(self):
        f = got('sequence')
        self.assertEqual(f.d.returncode, 1, f.d.stdout + f.d.stderr)
        self.assertEqual(f.d_tip_after, f.d_tip_before)
        self.assertEqual(f.d_after, f.d_before, 'the project folder is as it was')
        self.assertEqual(f.d_json['conflict'], True)
        self.assertEqual(f.d_json['conflict_files'], ['src/index/text/tok.py'])
        self.assertEqual(f.d_json['code'], 1)
        self.assertEqual(f.d_result['nodes']['replay'], 'failed')
        self.assertIn('conflict markers', f.d.stdout)
        self.assertIn('replay', f.d.stdout)
        self.assertIn('nothing was moved', f.d.stdout)

    def test_a_red_check_without_a_conflict_means_the_two_tasks_do_not_fit(self):
        f = got('sequence')
        self.assertEqual(f.e.returncode, 1, f.e.stdout + f.e.stderr)
        self.assertEqual(f.e_json['conflict'], False)
        self.assertEqual(f.e_json['conflict_files'], [])
        self.assertTrue(f.e_json['moved_since_base'])
        self.assertEqual(f.e_labels['conflict'], 'no')
        self.assertEqual(f.e_result['nodes']['final'], 'failed')
        self.assertEqual(f.e_after, f.e_before)
        self.assertIn('do not fit', f.e.stdout)
        self.assertIn('final', f.e.stdout)
        self.assertIn('FAILED (failures=1)', f.e.stdout, 'the end of the output of the failing command is in the report')
        self.assertEqual(f.history[-1][0], f.c_commit['commit'], 'main stays where the last merge left it')

    def test_the_history_is_linear_one_commit_for_each_merged_task(self):
        f = got('sequence')
        self.assertEqual(len(f.history), 3)
        for commit, parents in f.history:
            self.assertEqual(len(parents), 1)
        self.assertEqual([parents[0] for _, parents in f.history[1:]], [commit for commit, _ in f.history[:-1]])
        self.assertEqual(f.history[0][1], [f.base])


class TheOwnersCheckout(unittest.TestCase):
    def test_a_change_to_a_file_the_merge_touches_blocks_the_move_and_nothing_is_lost(self):
        f = got('sequence')
        self.assertEqual(f.b_blocked.returncode, 3, f.b_blocked.stdout + f.b_blocked.stderr)
        self.assertEqual(f.b_blocked_after, f.b_before, 'bytes of the files, the index, HEAD and the status are as they were')
        self.assertEqual(f.b_tip_before, f.b_tip_blocked)
        self.assertIn(os.path.realpath(f.s.folder), f.b_blocked.stdout)
        self.assertIn('docs/RULES.md', f.b_blocked.stdout)
        self.assertIn('Nothing was moved', f.b_blocked.stdout)
        self.assertIn('the same command again', f.b_blocked.stdout)
        self.assertEqual(f.b_pending.split(), [f'refs/pangoloop/merge/beta-r1'], 'the commit is kept')

    def test_a_second_call_after_the_owner_reverts_finishes_the_same_commit_with_no_new_run(self):
        f = got('sequence')
        self.assertEqual(f.b.returncode, 0, f.b.stdout + f.b.stderr)
        self.assertEqual(f.b_runs_blocked, ['merge-beta-r1'])
        self.assertEqual(f.b_runs, ['merge-beta-r1'], 'no new run')
        self.assertEqual(f.b_calls, f.b_calls_blocked, 'no worker was asked again')
        self.assertIn('nothing is run again', f.b.stdout)
        self.assertTrue(f.b_json['finished_from_earlier'])
        self.assertTrue(f.b_json['checks_ran'], 'the checks of the earlier call stay in the facts')
        self.assertEqual(f.b_json['code'], 0)
        self.assertEqual(f.b_json['new_tip'], f.b_commit['commit'])
        self.assertEqual(f.b_pending_after.strip(), '')
        self.assertEqual(f.s.git('show', 'main:docs/RULES.md') + '\n', 'Words are split on white space.\nWords are counted too.\n')

    def test_a_change_to_another_file_and_an_untracked_file_do_not_block_and_stay_as_they_were(self):
        f = got('sequence')
        self.assertEqual(f.a.returncode, 0, f.a.stdout + f.a.stderr)
        self.assertEqual(f.a_runs, [])
        self.assertEqual(f.a_after['head'], f.a_commit['commit'])
        for path in ('bench/measure.sh', 'notes.txt'):
            self.assertEqual(f.a_after['files'][path], f.a_before['files'][path], path)
        self.assertNotEqual(f.a_after['index'], f.a_before['index'], 'the fast-forward updated the index for the merged files')
        status = f.a_after['status'].splitlines()
        self.assertEqual(sorted(line.strip() for line in status), ['?? notes.txt', 'M bench/measure.sh'])
        self.assertEqual(f.a_after['files']['src/index/text/tok.py'], ALPHA_TOK.encode())

    def test_another_worktree_that_has_the_branch_is_the_checkout_that_is_asked(self):
        f = got('worktree')
        self.assertEqual(f.blocked.returncode, 3, f.blocked.stdout + f.blocked.stderr)
        self.assertIn(f.owner, f.blocked.stdout)
        self.assertIn('docs/RULES.md', f.blocked.stdout)
        self.assertEqual(f.bytes_after, f.bytes_before)
        self.assertEqual(f.status_after, f.status_before)
        self.assertEqual(f.project_after, f.project_before)
        self.assertTrue(f.pending)
        self.assertEqual(f.second.returncode, 0, f.second.stdout + f.second.stderr)
        self.assertEqual(f.merged_in_owner, 'Words are split on white space.\nWords are counted too.\n')
        self.assertEqual(f.runs, [], 'the branch had not moved: no run at all')
        self.assertTrue(f.json['finished_from_earlier'])
        self.assertFalse(f.pending_after)


class NoCheckoutAndAMovingBranch(unittest.TestCase):
    def test_a_branch_that_no_checkout_has_is_moved_with_update_ref_and_the_folder_is_left_alone(self):
        f = got('moves')
        self.assertEqual(f.a.returncode, 0, f.a.stdout + f.a.stderr)
        self.assertEqual(f.a_after, f.before, 'the detached project folder, its files, index and status are as they were')
        self.assertNotEqual(f.a_tip, f.before['head'])
        self.assertIn('update-ref', f.a.stdout)
        self.assertIn('update-ref', f.a_json['moved_by'])
        self.assertIn('pangoloop task merge: alpha r1', f.reflog)

    def test_a_branch_that_moves_during_the_merge_run_starts_the_stage_again(self):
        f = got('moves')
        self.assertEqual(f.b.returncode, 0, f.b.stdout + f.b.stderr)
        self.assertIn('moved while the merge was being made: starting again', f.b.stdout)
        self.assertEqual(f.runs, ['merge-beta-r1', 'merge-beta-r1-try2'])
        self.assertEqual(f.b_json['starts'], 2)
        self.assertEqual(len(f.history), 3)
        self.assertEqual([parents[0] for _, parents in f.history[1:]], [commit for commit, _ in f.history[:-1]])
        self.assertIn('docs/MOVED.md', f.moved_files)
        self.assertIn('src/index/text/words.py', f.moved_files)
        self.assertEqual(f.b_after, f.before, 'the folder is as it was: the branch was moved by a ref update only')


class KilledMerges(unittest.TestCase):
    """The merge run is written down before it starts, and a call that finds it adopts it: it is never started twice."""

    def test_a_call_that_ends_after_the_record_and_before_the_start_leaves_no_run(self):
        f = got('killed_merges')
        self.assertEqual(f.first.returncode, 137, f.first.stdout + f.first.stderr)
        self.assertEqual(f.first_runs, [], 'nothing was started')
        self.assertEqual(f.first_intent['run'], 'merge-delta-r1')
        self.assertEqual(f.first_intent['tip'], f.tip_at_kill)

    def test_the_next_call_finds_no_trace_and_starts_the_run_under_the_recorded_name(self):
        f = got('killed_merges')
        self.assertEqual(f.second.returncode, 137, f.second.stdout + f.second.stderr)
        self.assertEqual(f.second_runs, ['merge-delta-r1'], 'the recorded name, not a `-try2`')
        self.assertEqual(f.second_intent, f.first_intent)
        self.assertNotIn('earlier call', f.second.stdout)

    def test_a_call_that_finds_the_run_waits_for_it_and_merges_with_its_result_and_starts_no_second_run(self):
        f = got('killed_merges')
        self.assertEqual(f.third.returncode, 0, f.third.stdout + f.third.stderr)
        self.assertIn('was started by an earlier call: waiting for it, not starting it again', f.third.stdout)
        self.assertEqual(f.third_runs, ['merge-delta-r1'], 'no `-try2`: the run of the earlier call was the one checked')
        self.assertTrue(f.json['checks_ran'], f.json)
        self.assertEqual(f.json['merge_run'], 'merge-delta-r1')
        self.assertFalse(f.intent_after, 'the record goes when the run has been seen to its end')
        self.assertEqual(len(f.history), 2)


class TwoMergesAtOnce(unittest.TestCase):
    def test_each_says_that_it_waits_and_for_whom_and_both_end(self):
        f = got('two_at_once')
        for line in f.waiting:
            self.assertIn('waiting for the merge of a-holder r1 (process 4242)', line)
        self.assertEqual(f.tips_while_held, f.s.base, 'nothing moved while the lock was held')
        for code, out, err in f.ended:
            self.assertEqual(code, 0, out + err)

    def test_the_history_is_linear_with_two_commits_and_the_second_was_checked_again(self):
        f = got('two_at_once')
        self.assertEqual(len(f.history), 2)
        for commit, parents in f.history:
            self.assertEqual(len(parents), 1)
        self.assertEqual(f.history[0][1], [f.s.base])
        self.assertEqual(f.history[1][1], [f.history[0][0]])
        self.assertEqual(sorted(commit['body'] for commit in f.commits), ['Task: alpha r1', 'Task: beta r1'])
        self.assertEqual(len(f.runs), 1, 'one of them was merged onto a moved branch')
        moved = [name for name, facts in f.jsons.items() if facts.get('moved_since_base')]
        self.assertEqual(len(moved), 1)
        self.assertEqual(f.after['status'], '')
        self.assertTrue(all(facts['starts'] == 1 for facts in f.jsons.values()))
        self.assertEqual(f.lock_after, '', 'the lock file is empty again')


class IdentityAndRefusals(unittest.TestCase):
    def test_a_project_with_no_identity_is_refused_naming_the_settings_and_nothing_happens(self):
        f = got('refusals')
        self.assertEqual(f.no_identity.returncode, 2, f.no_identity.stdout + f.no_identity.stderr)
        self.assertIn('user.name', f.no_identity.stderr)
        self.assertIn('user.email', f.no_identity.stderr)
        self.assertEqual(f.after_refusal, f.before)
        self.assertEqual(f.tip_after_refusal, f.tip)
        self.assertEqual(f.no_name.returncode, 2)
        self.assertIn('user.name', f.no_name.stderr)
        self.assertNotIn('user.email', f.no_name.stderr)

    def test_a_task_that_is_not_verified_never_ran_or_has_two_commits_is_refused(self):
        f = got('refusals')
        for name, (code, out) in f.ran.items():
            if name == 'task-beta-r1':
                self.assertEqual(code, 1, out)
        self.assertEqual(f.not_verified.returncode, 2, f.not_verified.stdout + f.not_verified.stderr)
        self.assertIn('not verified', f.not_verified.stderr)
        self.assertEqual(f.never_run.returncode, 2)
        self.assertIn('there is no run task-never-run-r1', f.never_run.stderr)
        self.assertEqual(f.two_commits.returncode, 2)
        self.assertIn('holds 2 commits', f.two_commits.stderr)
        self.assertEqual(f.unknown_attempt.returncode, 2)
        self.assertIn('task-alpha-r1-a7', f.unknown_attempt.stderr)
        self.assertEqual(f.bad_attempt.returncode, 2)
        self.assertEqual(f.no_branch.returncode, 2)
        self.assertIn('no-such-branch', f.no_branch.stderr)
        self.assertEqual(f.report_only_code.returncode, 2)
        self.assertIn('--report-only is for an experiment', f.report_only_code.stderr)
        self.assertEqual(f.facts_untouched, f.before)

    def test_an_attempt_is_merged_from_its_own_branch_and_a_task_is_merged_once(self):
        f = got('refusals')
        self.assertEqual(f.merged_attempt.returncode, 0, f.merged_attempt.stdout + f.merged_attempt.stderr)
        self.assertEqual(f.attempt_commit['body'], 'Task: beta r1')
        self.assertEqual(f.attempt_commit['author'], OWNER)
        self.assertEqual(f.twice.returncode, 2)
        self.assertIn('already', f.twice.stderr)
        self.assertEqual(f.twice_first.returncode, 2, 'the first attempt of a task that went in as an attempt is refused as well')

    def test_detach_starts_the_stage_in_the_background_and_it_ends_by_itself(self):
        f = got('refusals')
        self.assertEqual(f.detached.returncode, 0, f.detached.stdout + f.detached.stderr)
        self.assertIn('is running as process', f.detached.stdout)
        self.assertTrue(f.detached_ended, 'the branch moved')
        self.assertEqual(f.detached_commit['body'], 'Task: alpha r1')


class Experiments(unittest.TestCase):
    def test_a_missed_experiment_is_refused_and_the_sentence_offers_report_only(self):
        f = got('experiments')
        self.assertEqual(f.missed.returncode, 2, f.missed.stdout + f.missed.stderr)
        self.assertIn('--report-only', f.missed.stderr)
        self.assertIn('owner or the main agent', f.missed.stderr)
        self.assertEqual(f.missed_facts, f.head0)

    def test_report_only_merges_the_files_under_the_reports_folder_alone(self):
        f = got('experiments')
        self.assertEqual(f.report_only.returncode, 0, f.report_only.stdout + f.report_only.stderr)
        self.assertEqual(f.report_changed, ['reports/search-speed/REPORT.md', 'reports/search-speed/data.csv'])
        self.assertNotIn('src/index/search/change.txt', f.report_tree)
        self.assertEqual(f.report_commit['parents'], [f.alpha_tip])
        self.assertEqual(f.report_commit['body'], 'Task: search-speed r1')
        self.assertTrue(f.report_json['report_only'])
        self.assertFalse(f.report_json['checks_ran'])
        self.assertEqual(f.report_json['outcome'], 'missed')

    def test_an_experiment_that_met_merges_whole_and_one_without_an_outcome_is_refused(self):
        f = got('experiments')
        self.assertEqual(f.met.returncode, 0, f.met.stdout + f.met.stderr)
        self.assertIn('src/index/search/change.txt', f.met_tree)
        self.assertIn('reports/second-search/REPORT.md', f.met_tree)
        self.assertEqual(f.met_commit['body'], 'Task: second-search r1')
        self.assertEqual(f.no_outcome.returncode, 2)
        self.assertIn('PANGOLOOP-OUTCOME', f.no_outcome.stderr)

    def test_a_missed_experiment_is_accepted_whole_by_hand_with_a_reason(self):
        f = got('experiments')
        print('\nREFUSAL HAND:', f.missed.stderr.strip().replace('\n', ' | '))
        self.assertIn('--accept-missed --reason', f.missed.stderr)
        self.assertEqual(f.accepted.returncode, 0, f.accepted.stdout + f.accepted.stderr)
        self.assertIn('src/index/search/change.txt', f.accepted_tree)
        self.assertIn('reports/fourth-search/REPORT.md', f.accepted_tree)
        self.assertEqual(f.accepted_commit['body'], 'Task: fourth-search r1\nAccepted-missed: the speed-up is real although the target was missed')
        self.assertEqual(f.accepted_json['outcome'], 'missed')
        self.assertEqual(f.accepted_json['accepted_missed'], {'reason': 'the speed-up is real although the target was missed'})
        self.assertFalse(f.accepted_json.get('report_only'))

    def test_accept_missed_is_refused_without_a_reason_for_both_flags_and_for_what_did_not_miss(self):
        f = got('experiments')
        for name in ('no_reason', 'both', 'code_refused', 'met_refused', 'none_refused'):
            done = getattr(f, name)
            print(name.upper() + ':', done.stderr.strip().replace('\n', ' | '))
            self.assertEqual(done.returncode, 2, name + done.stdout + done.stderr)
        self.assertIn('needs --reason', f.no_reason.stderr)
        self.assertIn('one of them', f.both.stderr)
        self.assertIn('is a code task', f.code_refused.stderr)
        self.assertIn('has the outcome met', f.met_refused.stderr)
        self.assertIn('PANGOLOOP-OUTCOME', f.none_refused.stderr)
        self.assertEqual(f.refusals_facts, f.head0, 'nothing was merged by a refusal')


class WhatGitSays(unittest.TestCase):
    """`ask_git` with the installed git, and with the answer of an older one."""

    def setUp(self):
        self.home = support.temp_dir(self)
        folder = os.path.join(self.home, 'repo')
        os.makedirs(folder)
        self.folder = folder

        def git(*args):
            return h.git(folder, *args).strip()
        self.g = git
        git('init', '-q', '-b', 'main')
        for path, text in (('a.txt', 'one\ntwo\nthree\n'), ('b.txt', 'b\n'), ('c.txt', 'c\n')):
            with open(os.path.join(folder, path), 'w') as handle:
                handle.write(text)
        git('add', '-A')
        git('commit', '-q', '-m', 'base')
        self.base = git('rev-parse', 'HEAD')
        git('checkout', '-q', '-b', 'task')
        with open(os.path.join(folder, 'a.txt'), 'w') as handle:
            handle.write('one\ntwo-task\nthree\n')
        with open(os.path.join(folder, 'b.txt'), 'w') as handle:
            handle.write('b task\n')
        git('commit', '-qam', 'task')
        self.task = git('rev-parse', 'HEAD')
        git('checkout', '-q', 'main')

    def job(self):
        return types.SimpleNamespace(ctx=types.SimpleNamespace(root=self.folder), base=self.base, commit=self.task)

    def move(self, path, text):
        with open(os.path.join(self.folder, path), 'w') as handle:
            handle.write(text)
        self.g('commit', '-qam', 'main moves')
        return self.g('rev-parse', 'HEAD')

    def test_a_change_that_applies_is_clean_and_one_that_does_not_names_its_files(self):
        clean = self.move('c.txt', 'c moved\n')
        self.assertEqual(taskmerge.ask_git(self.job(), clean)[:2], (False, []))
        conflicting = self.move('a.txt', 'one\ntwo-main\nthree\n')
        found = taskmerge.ask_git(self.job(), conflicting)
        self.assertEqual(found[:2], (True, ['a.txt']))
        self.assertEqual(found[2], 'git merge-tree')

    def test_an_older_git_gets_the_cruder_answer_a_file_changed_on_both_sides_is_a_conflict(self):
        both = self.move('b.txt', 'b main\nand more\nlines\n')
        with mock.patch.object(taskmerge, 'FALLBACK', True):
            found = taskmerge.ask_git(self.job(), both)
            self.assertEqual(found[:2], (True, ['b.txt']))
            self.assertIn('fallback', found[2])
            apart = self.move('c.txt', 'c again\n')
            self.assertEqual(taskmerge.ask_git(self.job(), apart)[:2], (True, ['b.txt']))
        self.g('reset', '-q', '--hard', self.base)
        clean = self.move('c.txt', 'c moved\n')
        with mock.patch.object(taskmerge, 'FALLBACK', True):
            self.assertEqual(taskmerge.ask_git(self.job(), clean)[:2], (False, []))


class TheTemplates(unittest.TestCase):
    def test_init_writes_both_merge_templates_and_a_plan_from_each_passes_the_static_check(self):
        folder = support.temp_dir(self) + '/proj'
        os.makedirs(folder)
        h.git(folder, 'init', '-q', '-b', 'main')
        done = h.pangoloop('init', cwd=folder)
        self.assertEqual(done.returncode, 0, done.stderr)
        templates = os.path.join(folder, '.pangoloop', 'templates')
        for name in ('merge-clean.md', 'merge-conflict.md'):
            self.assertTrue(os.path.isfile(os.path.join(templates, name)), name)
        s = got('sequence').s
        for name, nodes in (('merge-clean.md', ['replay', 'final']), ('merge-conflict.md', ['replay', 'checks', 'review', 'final'])):
            with open(os.path.join(s.folder, '.pangoloop', 'templates', name)) as handle:
                text = handle.read()
            found = [line[4:] for line in text.splitlines() if line.startswith('### ')]
            self.assertEqual(found, nodes, name)
            self.assertIn('- replay: {{task.merge_commit}}', text)
            self.assertIn('- role: merger', text)


if __name__ == '__main__':
    unittest.main()
