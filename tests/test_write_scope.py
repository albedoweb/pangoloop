"""The engine enforces `write_scope` (December 3, 2026): the scope as a list of paths (plan.scope_of), the check after every
worker with node worktrees (one call to put files back, then the engine restores them and the node fails), `freeze: yes` and
`--unfreeze`, the switch PANGOLOOP_ENFORCE_SCOPE and the static warning of a scope the engine cannot read. Stubs stand in for the
model; the stub's `behave(node, prompt, cwd, calls)` writes files into the folder it is given (`cwd` is None for a worker that
runs in the repository folder itself)."""
import contextlib
import io
import json
import os
import threading
import time
import unittest

import engine_stub
import helpers
import support
from pangoloop import plan, preflight, requests as rq, resume, rulings, scopecheck

WORKTREES = {'SG_NODE_WORKTREES': '1'}
BASE_FILES = {'base.txt': 'base\n', 'src/keep.py': 'keep\n', 'tests/t.py': 't\n', 'shared.txt': 'line\n'}


def put(folder, path, text='x\n'):
    target = os.path.join(folder, path)
    os.makedirs(os.path.dirname(target), exist_ok=True)
    with open(target, 'w') as handle:
        handle.write(text)


def get(folder, path):
    with open(os.path.join(folder, path)) as handle:
        return handle.read()


def fixing(prompt):
    return 'Put back the files outside your write scope' in prompt


class ScopeOf(unittest.TestCase):
    def entries(self, text):
        found = plan.scope_of({'write_scope': text})
        return None if found is None else found.entries

    def test_paths_folders_patterns_and_backticks(self):
        self.assertEqual(self.entries('src/a.py, `tests/`, crates/*/src/**, docs'),
                         ['src/a.py', 'tests/', 'crates/*/src/**', 'docs'])
        self.assertEqual(self.entries('./a.py,`b.py`'), ['a.py', 'b.py'])

    def test_nothing_and_none_are_the_empty_scope(self):
        for text in ('nothing', 'none', 'None.', ' Nothing '):
            with self.subTest(text=text):
                found = plan.scope_of({'write_scope': text})
                self.assertFalse(found)
                self.assertFalse(found.allows('a.txt'))

    def test_prose_and_refused_entries_are_not_readable(self):
        for text in ('only the tests of this node', 'the files part M names', '', '/etc/passwd', '../x', 'a/../b', 'a,,b',
                     '~/x', 'C:\\x', 'a b.txt', 'src/ and tests/', '"quoted"'):
            with self.subTest(text=text):
                self.assertIsNone(plan.scope_of({'write_scope': text}))
        self.assertIsNone(plan.scope_of({}))

    def test_allows(self):
        scope = plan.scope_of({'write_scope': 'src, tests/, docs/*.md, **/gen.rs, a?.txt'})
        for path in ('src/a.py', 'src', 'tests/x/y.py', 'docs/a.md', 'deep/er/gen.rs', 'gen.rs', 'ab.txt'):
            with self.subTest(path=path):
                self.assertTrue(scope.allows(path))
        for path in ('srcx/a.py', 'docs/a/b.md', 'docs/a.txt', 'abc.txt', 'other.py', 'test/a.py'):
            with self.subTest(path=path):
                self.assertFalse(scope.allows(path))

    def test_freeze_is_yes_or_no_and_for_a_build_node(self):
        def parse(**fields):
            return plan.parse_nodes(open(helpers.write_plan(support.temp_dir(self), helpers.node_text('a', **fields))).read())
        self.assertEqual(parse(freeze='yes')[0]['freeze'], 'yes')
        self.assertEqual(parse()[0]['freeze'], '')
        with self.assertRaises(SystemExit) as stop:
            parse(freeze='maybe')
        self.assertIn('freeze', str(stop.exception.code))
        with self.assertRaises(SystemExit) as stop:
            parse(role='review', freeze='yes')
        self.assertIn('build node', str(stop.exception.code))


class EngineCase(unittest.TestCase):
    def setUp(self):
        self.home = support.temp_dir(self)
        self.repo = helpers.make_repo(self.home, files=BASE_FILES)
        self.real = os.path.realpath(self.repo)

    def make(self, *nodes, env=None, behave=None, resume_options=None, plan_file=None):
        sg = engine_stub.engine(self, self.home, **dict(WORKTREES, **(env or {})))
        cls = engine_stub.stub_class(sg, behave)
        path = plan_file or helpers.write_plan(self.home, *nodes)
        run = cls(path, self.repo, 'r', resume_options)
        sg.CURRENT = run
        return sg, run, cls.calls

    def go(self, sg, run):
        verdict = run.execute()
        sg.write_result(run, verdict, run.status)
        return verdict

    def run_plan(self, *nodes, **kwargs):
        sg, run, calls = self.make(*nodes, **kwargs)
        return run, self.go(sg, run), calls

    def result(self):
        return helpers.read_json(f'{self.home}/runs/r/result.json')

    def state(self):
        return helpers.read_json(f'{self.home}/runs/r/state.json')


class BuildNode(EngineCase):
    def test_a_file_put_back_by_the_second_call_lets_the_node_pass(self):
        def behave(node, prompt, cwd, calls):
            if fixing(prompt):
                os.remove(f'{cwd}/oops.txt')
            else:
                put(cwd, 'src/a.py')
                put(cwd, 'oops.txt')
        run, verdict, calls = self.run_plan(helpers.node_text('a', write_scope='src/'), behave=behave)
        self.assertEqual((verdict, run.status), ('verified', {'a': 'accepted'}))
        self.assertEqual([c['node'] for c in calls], ['a', 'a'], 'the worker is called once more')
        self.assertIn('`oops.txt` (new: delete it)', calls[1]['prompt'])
        self.assertIn('git checkout', calls[1]['prompt'])
        self.assertTrue(calls[1]['cwd'].endswith('/wt/a'), 'in the same folder')
        self.assertEqual(calls[0]['cwd'], calls[1]['cwd'])
        self.assertTrue(os.path.exists(f'{self.real}/src/a.py'))
        self.assertFalse(os.path.exists(f'{self.real}/oops.txt'))
        checks = self.result()['scope_checks']
        self.assertEqual(len(checks), 1)
        self.assertEqual((checks[0]['node'], checks[0]['files_outside'], checks[0]['second_call'], checks[0]['fixed']),
                         ('a', ['oops.txt'], True, True))
        self.assertTrue(checks[0]['worker'])
        self.assertEqual(self.state()['nodes']['a']['scope_checks'][0]['fixed'], True)

    def test_files_still_outside_fail_the_node_and_are_put_back_by_the_engine(self):
        def behave(node, prompt, cwd, calls):
            if not fixing(prompt):
                put(cwd, 'src/a.py', 'mine\n')
                put(cwd, 'oops.txt')
                put(cwd, 'base.txt', 'changed\n')
                os.remove(f'{cwd}/shared.txt')
        run, verdict, calls = self.run_plan(helpers.node_text('a', write_scope='src/'), helpers.node_text('b', deps='a'),
                                            behave=behave)
        self.assertEqual((verdict, run.status), ('not_verified', {'a': 'failed', 'b': 'waiting'}))
        self.assertEqual([c['node'] for c in calls], ['a', 'a'], 'once more, not more')
        reason = self.result()['node_reasons']['a']
        for name in ('oops.txt', 'base.txt', 'shared.txt'):
            self.assertIn(name, reason)
        self.assertNotIn('src/a.py', reason)
        copy = f'{self.home}/runs/r/wt/a'
        self.assertFalse(os.path.exists(f'{copy}/oops.txt'))
        self.assertEqual(get(copy, 'base.txt'), 'base\n')
        self.assertEqual(get(copy, 'shared.txt'), 'line\n')
        self.assertEqual(get(copy, 'src/a.py'), 'mine\n', 'what is inside the scope stays')
        check = self.result()['scope_checks'][0]
        self.assertEqual((check['second_call'], check['fixed']), (True, False))
        self.assertEqual(sorted(check['restored']), ['base.txt', 'oops.txt', 'shared.txt'])
        self.assertEqual(self.state()['nodes']['a']['reason'], reason)

    def test_the_prompt_says_the_engine_checks_and_lists_nothing_it_does_not_have(self):
        run, verdict, calls = self.run_plan(helpers.node_text('a', write_scope='src/, tests/*.py'),
                                            behave=lambda node, prompt, cwd, c: put(cwd, 'src/a.py'))
        self.assertEqual(verdict, 'verified')
        self.assertIn('The engine checks your write scope', calls[0]['prompt'])
        self.assertIn('`src/`, `tests/*.py`', calls[0]['prompt'])
        self.assertNotIn('Frozen files', calls[0]['prompt'])
        self.assertEqual(self.result()['scope_checks'][0]['files_outside'], [])

    def test_a_list_longer_than_thirty_files_says_and_n_more(self):
        def behave(node, prompt, cwd, calls):
            if not fixing(prompt):
                put(cwd, 'src/a.py')
                for number in range(35):
                    put(cwd, f'junk/f{number:02d}.txt')
        run, verdict, calls = self.run_plan(helpers.node_text('a', write_scope='src/'), behave=behave)
        self.assertEqual(verdict, 'not_verified')
        self.assertIn('- and 5 more', calls[1]['prompt'])
        self.assertIn('and 5 more', self.result()['node_reasons']['a'])

    def test_a_node_whose_scope_is_nothing_may_change_nothing(self):
        run, verdict, calls = self.run_plan(helpers.node_text('a', write_scope='nothing'),
                                            behave=lambda node, prompt, cwd, c: None if fixing(prompt) else put(cwd, 'new.txt'))
        self.assertEqual(verdict, 'not_verified')
        self.assertIn('new.txt', self.result()['node_reasons']['a'])


class UpstreamScope(EngineCase):
    def nodes(self):
        return (helpers.node_text('a', write_scope='src/'), helpers.node_text('b', deps='a', write_scope='tests/'),
                helpers.node_text('acc', role='acceptance', deps='b', write_scope='nothing',
                                  VERIFY='`grep -q ok src/keep.py && grep -q ok tests/t.py`'))

    def test_a_repair_worker_of_an_acceptance_node_may_change_files_of_the_nodes_upstream(self):
        def behave(node, prompt, cwd, calls):
            if node == 'a':
                put(cwd, 'src/new.py')
            elif node == 'b':
                put(cwd, 'tests/new.py')
            elif node == 'acc-fix1':
                put(self.real, 'src/keep.py', 'ok\n')
                put(self.real, 'tests/t.py', 'ok\n')
        run, verdict, calls = self.run_plan(*self.nodes(), behave=behave)
        self.assertEqual((verdict, run.status['acc']), ('verified', 'accepted'), run.status)
        fix = [c for c in calls if c['node'] == 'acc-fix1']
        self.assertEqual(len(fix), 1)
        self.assertIn('`src/`, `tests/`', fix[0]['prompt'], 'the scope the repair worker is told: the union upstream')
        checks = [c for c in self.result()['scope_checks'] if c['who'] == 'repair']
        self.assertEqual([c['files_outside'] for c in checks], [[]])

    def test_and_not_another_file(self):
        def behave(node, prompt, cwd, calls):
            if node == 'a':
                put(cwd, 'src/new.py')
            elif node == 'b':
                put(cwd, 'tests/new.py')
            elif node == 'acc-fix1' and not fixing(prompt):
                put(self.real, 'src/keep.py', 'ok\n')
                put(self.real, 'tests/t.py', 'ok\n')
                put(self.real, 'docs/stray.md')
                put(self.real, 'base.txt', 'edited\n')
        run, verdict, calls = self.run_plan(*self.nodes(), behave=behave)
        self.assertEqual((verdict, run.status['acc']), ('not_verified', 'failed'))
        self.assertEqual([c['node'] for c in calls if c['node'].startswith('acc')], ['acc-fix1', 'acc-fix1'])
        reason = self.result()['node_reasons']['acc']
        self.assertIn('docs/stray.md', reason)
        self.assertIn('base.txt', reason)
        self.assertNotIn('src/keep.py', reason)
        self.assertFalse(os.path.exists(f'{self.real}/docs/stray.md'))
        self.assertEqual(get(self.real, 'base.txt'), 'base\n')
        self.assertEqual(get(self.real, 'src/keep.py'), 'ok\n')

    def test_an_unreadable_scope_upstream_means_no_check_for_the_repair(self):
        def behave(node, prompt, cwd, calls):
            if node == 'a':
                put(cwd, 'src/new.py')
            elif node == 'b':
                put(cwd, 'anywhere/new.py')
            elif node == 'acc-fix1':
                put(self.real, 'src/keep.py', 'ok\n')
                put(self.real, 'tests/t.py', 'ok\n')
                put(self.real, 'docs/anything.md')
        run, verdict, calls = self.run_plan(helpers.node_text('a', write_scope='src/'),
                                            helpers.node_text('b', deps='a', write_scope='whatever the task says'),
                                            *self.nodes()[2:], behave=behave)
        self.assertEqual(verdict, 'verified', run.status)
        self.assertEqual([c['node'] for c in calls if c['node'].startswith('acc')], ['acc-fix1'])


class Reviewer(EngineCase):
    def nodes(self):
        return helpers.node_text('a', write_scope='src/'), helpers.node_text('rev', role='review', deps='a', write_scope='nothing')

    def test_a_reviewer_that_writes_a_file_fails_its_node(self):
        def behave(node, prompt, cwd, calls):
            if node == 'a':
                put(cwd, 'src/a.py')
            elif node == 'rev' and not fixing(prompt):
                put(self.real, 'review-note.txt')
                return 'VERDICT: PASS'
        run, verdict, calls = self.run_plan(*self.nodes(), behave=behave)
        self.assertEqual((verdict, run.status['rev']), ('not_verified', 'failed'))
        self.assertIn('you change no file', calls[1]['prompt'])
        self.assertIn('review-note.txt', self.result()['node_reasons']['rev'])
        self.assertFalse(os.path.exists(f'{self.real}/review-note.txt'))

    def test_a_reviewer_that_puts_it_back_keeps_its_verdict(self):
        def behave(node, prompt, cwd, calls):
            if node == 'a':
                put(cwd, 'src/a.py')
            elif node == 'rev':
                if fixing(prompt):
                    os.remove(f'{self.real}/review-note.txt')
                else:
                    put(self.real, 'review-note.txt')
                    return 'VERDICT: PASS'
        run, verdict, calls = self.run_plan(*self.nodes(), behave=behave)
        self.assertEqual(verdict, 'verified', run.status)
        self.assertEqual(run.verdicts, ['PASS'])


class RebaseWorker(EngineCase):
    def test_a_rebase_worker_may_change_a_conflicting_file_outside_the_scope(self):
        """The scope of b is patched to read `*.txt` while its first worker runs and `b.txt` afterwards, so that the file that
        conflicts (shared.txt) is outside its scope when the rebase worker resolves it: the only way a conflicting file can be
        outside a scope."""
        def behave(node, prompt, cwd, calls):
            if node == 'a':
                put(cwd, 'shared.txt', 'A\n')
                put(cwd, 'a.txt')
            elif node == 'b':
                for _ in range(600):   # b ends after a was accepted: its copy was made from the older work
                    if run.status.get('a') == 'accepted':
                        break
                    time.sleep(0.05)
                put(cwd, 'shared.txt', 'B\n')
                put(cwd, 'b.txt')
            elif node == 'b-rebase1':
                put(cwd, 'shared.txt', 'A and B\n')
        sg, run, calls = self.make(helpers.node_text('a', write_scope='a.txt, shared.txt'),
                                   helpers.node_text('b', write_scope='*.txt'), behave=behave)
        real, seen = sg.scope_of, []

        def patched(node):
            if node['id'] == 'b':
                seen.append(1)
                return real({'write_scope': '*.txt' if len(seen) == 1 else 'b.txt'})
            return real(node)
        sg.scope_of = patched
        self.assertEqual(self.go(sg, run), 'verified', run.status)
        self.assertIn('b-rebase1', [c['node'] for c in calls])
        self.assertEqual([c['node'] for c in calls].count('b-rebase1'), 1, 'no second call: the conflicting file is allowed')
        self.assertEqual(get(self.real, 'shared.txt'), 'A and B\n')
        rebase = [c for c in self.result()['scope_checks'] if c['who'] == 'repair']
        self.assertEqual([c['files_outside'] for c in rebase], [[]])

    def test_a_rebase_worker_may_not_change_other_files_outside_the_scope(self):
        def behave(node, prompt, cwd, calls):
            if node == 'a':
                put(cwd, 'shared.txt', 'A\n')
                put(cwd, 'a.txt')
            elif node == 'b':
                for _ in range(600):
                    if run.status.get('a') == 'accepted':
                        break
                    time.sleep(0.05)
                put(cwd, 'shared.txt', 'B\n')
                put(cwd, 'b.txt')
            elif node == 'b-rebase1' and not fixing(prompt):
                put(cwd, 'shared.txt', 'A and B\n')
                put(cwd, 'wander.txt')
        sg, run, calls = self.make(helpers.node_text('a', write_scope='a.txt, shared.txt'),
                                   helpers.node_text('b', write_scope='b.txt, shared.txt'), behave=behave)
        self.assertEqual(self.go(sg, run), 'not_verified')
        self.assertEqual(run.status, {'a': 'accepted', 'b': 'failed'})
        self.assertIn('wander.txt', self.result()['node_reasons']['b'])
        self.assertNotIn('shared.txt', self.result()['node_reasons']['b'])
        self.assertEqual([c['node'] for c in calls].count('b-rebase1'), 2)


class Frozen(EngineCase):
    def nodes(self):
        return (helpers.node_text('a', write_scope='lib/', freeze='yes'),
                helpers.node_text('b', deps='a', write_scope='lib/, extra/'))

    def behave_touching_lib(self, node, prompt, cwd, calls):
        if node == 'a':
            put(cwd, 'lib/core.py', 'v1\n')
            put(cwd, 'lib/other.py', 'o\n')
        elif node == 'b' and not fixing(prompt):
            put(cwd, 'lib/core.py', 'v2\n')
            put(cwd, 'extra/x.txt')

    def test_a_later_node_that_changes_a_frozen_file_fails(self):
        run, verdict, calls = self.run_plan(*self.nodes(), behave=self.behave_touching_lib)
        self.assertEqual(run.status, {'a': 'accepted', 'b': 'failed'})
        self.assertEqual(run.frozen, {'lib/core.py': 'a', 'lib/other.py': 'a'})
        reason = self.result()['node_reasons']['b']
        self.assertIn('lib/core.py` (frozen)', reason)
        self.assertNotIn('extra/x.txt', reason)
        self.assertEqual(get(f'{self.home}/runs/r/wt/b', 'lib/core.py'), 'v1\n')
        self.assertEqual(get(f'{self.home}/runs/r/wt/b', 'extra/x.txt'), 'x\n')
        self.assertEqual(self.result()['frozen'], {'lib/core.py': 'a', 'lib/other.py': 'a'})
        self.assertEqual(self.state()['frozen'], self.result()['frozen'])
        b_prompt = [c for c in calls if c['node'] == 'b'][0]['prompt']
        self.assertIn('Frozen files', b_prompt)
        self.assertIn('`lib/core.py`, `lib/other.py`', b_prompt)
        self.assertNotIn('Frozen files', [c for c in calls if c['node'] == 'a'][0]['prompt'])

    def test_a_node_without_freeze_freezes_nothing(self):
        run, verdict, _ = self.run_plan(helpers.node_text('a', write_scope='lib/'), helpers.node_text('b', deps='a', write_scope='lib/, extra/'),
                                        behave=self.behave_touching_lib)
        self.assertEqual((verdict, run.frozen), ('verified', {}))

    def test_a_resume_keeps_the_frozen_list(self):
        self.run_plan(*self.nodes(), behave=self.behave_touching_lib)
        sg, run, calls = self.make(*self.nodes(), resume_options={'reset_rounds': False, 'accept_plan_changes': False},
                                   behave=lambda node, prompt, cwd, c: put(cwd, 'extra/y.txt'))
        self.assertEqual(run.frozen, {'lib/core.py': 'a', 'lib/other.py': 'a'})
        self.assertEqual(self.go(sg, run), 'verified', run.status)
        self.assertEqual([c['node'] for c in calls], ['b'])
        self.assertIn('Frozen files', calls[0]['prompt'])

    def test_unfreeze_through_an_answered_request_lets_the_same_change_pass(self):
        def behave(node, prompt, cwd, calls):
            if node == 'b' and 'COORDINATOR>>>' not in prompt:
                put(cwd, 'lib/core.py', 'v2\n')
                return 'NEEDS COORDINATOR: may I change lib/core.py?'
            return self.behave_touching_lib(node, prompt, cwd, calls) if node == 'a' else None
        sg, run, calls = self.make(*self.nodes(), env={'SG_HUMAN': '1'}, behave=behave)
        answered = []

        def coordinator():
            for _ in range(800):
                items = rq.open_requests(run.out)
                if items:
                    with contextlib.redirect_stdout(io.StringIO()):
                        answered.append(rq.cmd_answer(run.out, items[0]['id'], 'yes, change it', by='coordinator',
                                                      unfreeze=['lib/core.py']))
                    return
                time.sleep(0.05)
        thread = threading.Thread(target=coordinator, daemon=True)
        thread.start()
        self.assertEqual(self.go(sg, run), 'verified', run.status)
        thread.join(5)
        self.assertEqual(answered, [0])
        self.assertEqual(get(self.real, 'lib/core.py'), 'v2\n')
        self.assertEqual(run.frozen, {'lib/other.py': 'a'})
        self.assertEqual(self.state()['frozen'], {'lib/other.py': 'a'})
        ruling = rulings.load(run.out)[0]
        self.assertIn('yes, change it', ruling['answer'])
        self.assertIn('`lib/core.py`', ruling['answer'])
        self.assertIn('no longer frozen', ruling['answer'])
        self.assertIn('no longer frozen', [c for c in calls if c['node'] == 'b'][1]['prompt'], 'the next worker reads it')
        self.assertEqual([item['path'] for item in scopecheck.read_unfreezes(run.out)], ['lib/core.py'])

    def test_a_ruling_can_unfreeze_too_and_a_file_that_is_not_frozen_is_refused(self):
        folder = support.make_run(self.home, 'fake', requests={'a-1': dict(support.request_info(), **{'for': 'coordinator'})})
        resume.write_state(folder, {'version': resume.STATE_VERSION, 'frozen': {'lib/core.py': 'a', 'lib/o.py': 'a'},
                                    'unfrozen_applied': 0})
        err = io.StringIO()
        self.assertEqual(rq.cmd_rule(folder, 'ok', unfreeze=['nowhere.py'], err=err), 1)
        self.assertIn('nowhere.py is not frozen', err.getvalue())
        self.assertEqual(rulings.load(folder), [], 'nothing was written')
        out = io.StringIO()
        self.assertEqual(rq.cmd_rule(folder, 'core may change', unfreeze=['./lib/core.py'], out=out), 0)
        text = rulings.load(folder)[0]['answer']
        self.assertIn('core may change', text)
        self.assertIn('`lib/core.py`', text)
        err = io.StringIO()
        self.assertEqual(rq.cmd_rule(folder, 'again', unfreeze=['lib/core.py'], err=err), 1, 'already unfrozen, not applied yet')
        self.assertEqual(rq.cmd_answer(folder, 'a-1', 'x', unfreeze=['lib/core.py'], err=err), 1)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(rq.cmd_answer(folder, 'a-1', 'ok', unfreeze=['lib/o.py'], err=err), 0)
        self.assertEqual(scopecheck.frozen_now(folder), {})
        self.assertEqual(rq.cmd_rule(folder, 'x', unfreeze=['lib/o.py'], err=io.StringIO()), 1)


class ScriptNode(EngineCase):
    def test_a_step_that_leaves_the_scope_fails_the_node(self):
        run, verdict, calls = self.run_plan(helpers.script_node('s', 'run `mkdir -p out && echo y > out/o.txt && echo z > stray.txt`',
                                                                 write_scope='out/'),
                                            helpers.node_text('b', deps='s'))
        self.assertEqual((verdict, run.status), ('not_verified', {'s': 'failed', 'b': 'waiting'}))
        self.assertIn('stray.txt', self.result()['node_reasons']['s'])
        self.assertNotIn('out/o.txt', self.result()['node_reasons']['s'])
        self.assertFalse(os.path.exists(f'{self.home}/runs/r/wt/s/stray.txt'))
        self.assertTrue(os.path.exists(f'{self.home}/runs/r/wt/s/out/o.txt'))
        check = self.result()['scope_checks'][0]
        self.assertEqual((check['who'], check['files_outside'], check['second_call']), ('script', ['stray.txt'], False))
        self.assertEqual(calls, [])

    def test_a_step_inside_the_scope_passes(self):
        run, verdict, _ = self.run_plan(helpers.script_node('s', 'run `mkdir -p out && echo y > out/o.txt` ; delete base.txt',
                                                             write_scope='out/, base.txt'))
        self.assertEqual(verdict, 'verified')

    def test_a_delete_outside_the_scope_fails(self):
        run, verdict, _ = self.run_plan(helpers.script_node('s', 'delete base.txt', write_scope='out/'))
        self.assertEqual(verdict, 'not_verified')
        self.assertIn('base.txt', self.result()['node_reasons']['s'])
        self.assertTrue(os.path.exists(f'{self.home}/runs/r/wt/s/base.txt'), 'the engine put it back')


class Switch(EngineCase):
    def behave(self, node, prompt, cwd, calls):
        put(cwd, 'src/a.py')
        put(cwd, 'oops.txt')

    def test_off_records_a_warning_and_fails_nothing(self):
        run, verdict, calls = self.run_plan(helpers.node_text('a', write_scope='src/'), env={'PANGOLOOP_ENFORCE_SCOPE': '0'},
                                            behave=self.behave)
        self.assertEqual((verdict, run.status), ('verified', {'a': 'accepted'}))
        self.assertEqual(len(calls), 1, 'no second call')
        self.assertNotIn('engine checks', calls[0]['prompt'])
        checks = self.result()['scope_checks']
        self.assertEqual((checks[0]['files_outside'], checks[0]['enforced']), (['oops.txt'], False))
        self.assertFalse(self.result()['enforce_scope'])
        self.assertTrue(os.path.exists(f'{self.real}/oops.txt'))

    def test_on_is_the_default(self):
        run, verdict, _ = self.run_plan(helpers.node_text('a', write_scope='src/'), behave=self.behave)
        self.assertEqual(verdict, 'not_verified')
        self.assertTrue(self.result()['enforce_scope'])

    def test_without_node_worktrees_workers_share_a_folder_and_nothing_is_checked(self):
        sg = engine_stub.engine(self, self.home)
        cls = engine_stub.stub_class(sg, lambda node, prompt, cwd, calls: put(self.real, 'oops.txt'))
        run = cls(helpers.write_plan(self.home, helpers.node_text('a', write_scope='src/')), self.repo, 'r')
        sg.CURRENT = run
        self.assertEqual(self.go(sg, run), 'verified')
        self.assertEqual(self.result()['scope_checks'], [])
        self.assertFalse(self.result()['enforce_scope'])


class UnreadableScope(EngineCase):
    NODE = helpers.node_text('a', write_scope='only the tests of this node')

    def test_the_node_is_not_enforced(self):
        run, verdict, calls = self.run_plan(self.NODE, behave=lambda node, prompt, cwd, c: put(cwd, 'anything/at/all.txt'))
        self.assertEqual(verdict, 'verified')
        self.assertEqual(len(calls), 1)
        self.assertNotIn('engine checks', calls[0]['prompt'])
        self.assertEqual(self.result()['scope_checks'], [])

    def test_the_static_check_warns_once_and_strict_makes_it_a_fault(self):
        path = helpers.write_plan(self.home, self.NODE, helpers.node_text('b', deps='a', write_scope='src/'))
        found = [item for item in preflight.check_file(path) if 'write scope' in item]
        self.assertEqual(found, ['the write scope of node a is not a list of paths, so the engine cannot check it'])
        clean = helpers.write_plan(self.home, helpers.node_text('b', write_scope='src/, tests/'), name='clean.md')
        self.assertEqual(preflight.check_file(clean), [])
        shown = io.StringIO()
        with contextlib.redirect_stdout(shown):
            code = preflight.main([path, '--strict', '--out', f'{self.home}/pf'])
        self.assertEqual(code, 2)
        self.assertIn('not a list of paths', shown.getvalue())
        self.assertIn('--strict', shown.getvalue())


class TwoModes(EngineCase):
    NODE = helpers.node_text('a', write_scope='src/')

    @staticmethod
    def behave(node, prompt, cwd, calls):
        put(cwd, 'src/a.py')
        if not fixing(prompt):
            put(cwd, 'oops.txt')

    def test_a_non_isolated_run_with_node_worktrees_enforces(self):
        run, verdict, calls = self.run_plan(self.NODE, behave=self.behave)
        self.assertEqual((verdict, run.status), ('not_verified', {'a': 'failed'}))
        self.assertFalse(run.isolated)
        self.assertIn('oops.txt', self.result()['node_reasons']['a'])

    def test_an_isolated_run_enforces(self):
        sg, run, calls = self.make(self.NODE, env={'PANGOLOOP_ISOLATED': '1'}, behave=self.behave)
        self.assertTrue(run.isolated)
        self.assertEqual(self.go(sg, run), 'not_verified')
        self.assertIn('oops.txt', self.result()['node_reasons']['a'])
        self.assertEqual([c['node'] for c in calls], ['a', 'a'])

    def test_an_isolated_run_checks_a_worker_in_its_workspace(self):
        def behave(node, prompt, cwd, calls):
            if node == 'a':
                put(cwd, 'src/a.py')
            elif node == 'rev' and not fixing(prompt):
                put(run.repo, 'review-note.txt')
                return 'VERDICT: PASS'
        sg, run, calls = self.make(self.NODE, helpers.node_text('rev', role='review', deps='a', write_scope='nothing'),
                                   env={'PANGOLOOP_ISOLATED': '1'}, behave=behave)
        self.assertEqual(self.go(sg, run), 'not_verified')
        self.assertIn('review-note.txt', self.result()['node_reasons']['rev'])
        self.assertFalse(os.path.exists(f'{run.repo}/review-note.txt'))


class SnapshotHelpers(unittest.TestCase):
    def test_changes_between_two_snapshots_and_restore(self):
        home = support.temp_dir(self)
        repo = helpers.make_repo(home, files=BASE_FILES)
        scratch = f'{home}/scratch'
        before = scopecheck.snapshot(repo, scratch)
        put(repo, 'new/dir/f.txt')
        put(repo, 'base.txt', 'edited\n')
        os.remove(f'{repo}/shared.txt')
        os.chmod(f'{repo}/src/keep.py', 0o755)
        after = scopecheck.snapshot(repo, scratch)
        self.assertEqual(scopecheck.changed_files(repo, before, after),
                         {'new/dir/f.txt': 'added', 'base.txt': 'changed', 'shared.txt': 'deleted', 'src/keep.py': 'changed'})
        self.assertEqual(scopecheck.restore(repo, before, ['new/dir/f.txt', 'base.txt', 'shared.txt', 'src/keep.py']), [])
        self.assertFalse(os.path.exists(f'{repo}/new'), 'the empty folders go too')
        self.assertEqual(scopecheck.changed_files(repo, before, scopecheck.snapshot(repo, scratch)), {})
        self.assertFalse(os.access(f'{repo}/src/keep.py', os.X_OK))

    def test_ignored_files_are_not_a_change(self):
        home = support.temp_dir(self)
        repo = helpers.make_repo(home, files={'.gitignore': 'build/\n', 'a.txt': 'a\n'})
        before = scopecheck.snapshot(repo, f'{home}/scratch')
        put(repo, 'build/out.bin')
        self.assertEqual(scopecheck.changed_files(repo, before, scopecheck.snapshot(repo, f'{home}/scratch')), {})


def setUpModule():
    support.quiet_resource_warnings()


if __name__ == '__main__':
    unittest.main()
