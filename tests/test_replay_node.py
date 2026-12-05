"""A build node that starts from a commit (`replay: <commit>`): the engine applies the commit's change to the node's copy without
committing it. A clean replay is accepted with no worker; a conflict goes to a worker with the files that carry markers and the
task a stopped rebase gives; no marker may be left; the worker's write scope is the commit's files and the conflicting ones; a
commit that does not exist stops the run before anything is made.

The engine runs in this process with the model replaced by a stub (tests/engine_stub.py), isolated, in a repository whose branch
`side` holds the commit to replay."""
import contextlib
import io
import os
import unittest

import engine_stub
import helpers
import support
from pangoloop import plan, preflight

BASE_FILES = {'f.txt': 'one\ntwo\nthree\n', 'g.txt': 'g\n', 'keep.txt': 'keep\n'}


def put(folder, path, text='x\n'):
    target = os.path.join(folder, path)
    os.makedirs(os.path.dirname(target), exist_ok=True)
    with open(target, 'w') as handle:
        handle.write(text)


def get(folder, path):
    with open(os.path.join(folder, path)) as handle:
        return handle.read()


def setUpModule():
    support.quiet_resource_warnings()


class Scene(unittest.TestCase):
    """A repository on `work` with the base commit; `side` is one commit on the base that changes `f.txt` (line two), adds `n.txt`
    and changes `g.txt`. Then `work` moves on: a change of `keep.txt` (conflict=False) or of `f.txt` line two (conflict=True)."""

    def setUp(self):
        self.home = support.temp_dir(self)
        self.repo = helpers.make_repo(self.home, files=BASE_FILES)
        self.base = self.vcs('rev-parse', 'HEAD').strip()
        self.vcs('checkout', '-q', '-b', 'side')
        put(self.repo, 'f.txt', 'one\ntwo-side\nthree\n')
        put(self.repo, 'n.txt', 'new\n')
        put(self.repo, 'g.txt', 'g2\n')
        self.vcs('add', '-A')
        self.vcs('commit', '-q', '-m', 'the side change')
        self.side = self.vcs('rev-parse', 'HEAD').strip()
        self.vcs('checkout', '-q', 'work')

    def vcs(self, *args):
        return helpers.vcs(self.repo, *args)

    def move_work(self, conflict):
        if conflict:
            put(self.repo, 'f.txt', 'one\ntwo-work\nthree\n')
        else:
            put(self.repo, 'keep.txt', 'keep2\n')
        self.vcs('add', '-A')
        self.vcs('commit', '-q', '-m', 'work moves on')

    def make(self, behave=None, replay='side', resume_options=None, env=None, nodes=None):
        sg = engine_stub.engine(self, self.home, SG_NODE_WORKTREES='1', PANGOLOOP_ISOLATED='1', **(env or {}))
        cls = engine_stub.stub_class(sg, behave)
        nodes = nodes or [helpers.node_text('replay', write_scope='nothing', replay=replay)]
        path = helpers.write_plan(self.home, *nodes)
        run = cls(path, self.repo, 'r', resume_options)
        sg.CURRENT = run
        return sg, run, cls.calls

    def go(self, sg, run):
        verdict = run.execute()
        run.leave_as_uncommitted()
        if verdict == 'verified':
            verdict = run.make_result(verdict)
        sg.write_result(run, verdict, run.status)
        return verdict

    def result(self):
        return helpers.read_json(f'{self.home}/runs/r/result.json')

    def state(self):
        return helpers.read_json(f'{self.home}/runs/r/state.json')

    def changed(self, run):
        return sorted(self.vcs('diff', '--name-only', run.base, run.result_commit).split())


def resolving(node, prompt, cwd, calls):
    """A worker that joins both lines of `f.txt`."""
    put(cwd, 'f.txt', 'one\ntwo-work and two-side\nthree\n')


class Clean(Scene):
    def test_a_clean_replay_is_accepted_with_no_worker_and_the_change_is_the_commits(self):
        self.move_work(conflict=False)
        sg, run, calls = self.make()
        self.assertEqual(self.go(sg, run), 'verified', run.status)
        self.assertEqual(calls, [], 'no worker was called')
        self.assertEqual(self.changed(run), ['f.txt', 'g.txt', 'n.txt'])
        self.assertEqual(self.vcs('show', f'{run.result_commit}:f.txt'), 'one\ntwo-side\nthree\n')
        self.assertEqual(self.vcs('show', f'{run.result_commit}:keep.txt'), 'keep2\n', 'what work had done is kept')
        self.assertEqual(self.vcs('rev-list', '--count', f'{run.base}..{run.result_commit}').strip(), '1')

    def test_the_record_says_replayed_with_the_commit_and_no_session(self):
        sg, run, calls = self.make()
        self.assertEqual(self.go(sg, run), 'verified')
        fact = self.result()['own_copies'][0]
        self.assertEqual((fact['replayed'], fact['sessions'], fact['conflict_files']), (self.side, 0, 0))
        self.assertEqual(self.state()['nodes']['replay']['replayed'], {'commit': self.side, 'sessions': 0})
        self.assertEqual([w for w in self.result()['workers'] if w.get('node') == 'replay'], [])

    def replayed_by(self, name):
        sg, run, calls = self.make(replay=name)
        self.assertEqual(self.go(sg, run), 'verified', run.status)
        self.assertEqual(self.changed(run), ['f.txt', 'g.txt', 'n.txt'])
        self.assertEqual(self.result()['own_copies'][0]['replayed'], self.side)

    def test_a_short_commit_id_names_the_commit(self):
        self.replayed_by(self.side[:9])

    def test_a_branch_name_names_the_commit(self):
        self.replayed_by('side')

    def test_a_tag_name_names_the_commit(self):
        self.vcs('tag', 'v1', self.side)
        self.replayed_by('v1')

    def test_a_node_that_replays_does_not_need_a_change_rule_and_others_run_after_it(self):
        nodes = [helpers.node_text('replay', write_scope='nothing', replay='side'),
                 helpers.node_text('after', deps='replay', write_scope='after.txt')]
        sg, run, calls = self.make(nodes=nodes, behave=lambda node, prompt, cwd, c: put(cwd, 'after.txt'))
        self.assertEqual(self.go(sg, run), 'verified', run.status)
        self.assertEqual([c['node'] for c in calls], ['after'])
        self.assertEqual(self.changed(run), ['after.txt', 'f.txt', 'g.txt', 'n.txt'])


class Conflict(Scene):
    def setUp(self):
        super().setUp()
        self.move_work(conflict=True)

    def test_a_worker_gets_the_files_with_markers_and_the_conflict_task_and_resolves_them(self):
        sg, run, calls = self.make(behave=resolving)
        self.assertEqual(self.go(sg, run), 'verified', run.status)
        self.assertEqual([c['node'] for c in calls], ['replay-rebase1'])
        prompt = calls[0]['prompt']
        self.assertIn('stopped on conflicts in: `f.txt`', prompt)
        self.assertIn('conflict markers', prompt)
        self.assertIn('the replayed change', prompt)
        self.assertIn(self.side[:10], prompt)
        self.assertIn('Leave no marker behind', prompt)
        self.assertTrue(calls[0]['cwd'].endswith('/wt/replay'))
        self.assertEqual(self.vcs('show', f'{run.result_commit}:f.txt'), 'one\ntwo-work and two-side\nthree\n')
        self.assertEqual(self.vcs('show', f'{run.result_commit}:n.txt'), 'new\n', 'the clean files of the commit came with it')
        fact = self.result()['own_copies'][0]
        self.assertEqual((fact['replayed'], fact['conflict_paths'], fact['sessions']), (self.side, ['f.txt'], 1))

    def test_the_rebase_conflict_task_is_the_same_text(self):
        from pangoloop import graph
        rebase = graph.conflict_task(['a.txt', 'b.txt'])
        replay = graph.conflict_task(['a.txt', 'b.txt'], self.side)
        for text in (rebase, replay):
            self.assertIn('`a.txt`, `b.txt`', text)
            self.assertIn('Resolve every conflict so that both hold', text)
            self.assertIn('Leave no marker behind', text)
            self.assertIn('Then run the VERIFY of your node again.', text)
        self.assertIn('the coordinator is rebasing your work', rebase)
        self.assertIn('the replayed change', replay)

    def test_a_marker_left_after_the_worker_fails_the_node(self):
        sg, run, calls = self.make(behave=lambda node, prompt, cwd, c: None)
        self.assertEqual(self.go(sg, run), 'not_verified')
        self.assertEqual(run.status, {'replay': 'failed'})
        self.assertEqual(len(calls), 1 + plan.MAX_REPAIRS)
        reason = self.result()['node_reasons']['replay']
        self.assertIn('conflict markers in f.txt', reason)
        self.assertIsNone(run.result_commit)

    def test_a_second_session_can_finish_what_the_first_left(self):
        def behave(node, prompt, cwd, calls):
            if len(calls) > 1:
                resolving(node, prompt, cwd, calls)
        sg, run, calls = self.make(behave=behave)
        self.assertEqual(self.go(sg, run), 'verified', run.status)
        self.assertEqual([c['node'] for c in calls], ['replay-rebase1', 'replay-rebase2'])

    def test_a_file_the_worker_changes_outside_the_commit_and_the_conflict_is_put_back_or_fails_the_node(self):
        def behave(node, prompt, cwd, calls):
            resolving(node, prompt, cwd, calls)
            put(cwd, 'keep.txt', 'the worker was here\n')
        sg, run, calls = self.make(behave=behave)
        self.assertEqual(self.go(sg, run), 'not_verified')
        self.assertEqual(run.status, {'replay': 'failed'})
        self.assertIn('write scope', self.result()['node_reasons']['replay'])
        self.assertIn('keep.txt', self.result()['node_reasons']['replay'])
        self.assertIn('Put back the files outside your write scope', calls[1]['prompt'])
        checks = self.result()['scope_checks']
        self.assertEqual((checks[0]['node'], checks[0]['files_outside']), ('replay', ['keep.txt']))

    def test_the_files_of_the_commit_are_inside_the_scope_of_the_worker(self):
        def behave(node, prompt, cwd, calls):
            resolving(node, prompt, cwd, calls)
            put(cwd, 'g.txt', 'g3\n')   # a file of the replayed commit that applied cleanly: allowed
        sg, run, calls = self.make(behave=behave)
        self.assertEqual(self.go(sg, run), 'verified', run.status)
        self.assertEqual(self.vcs('show', f'{run.result_commit}:g.txt'), 'g3\n')

    def test_a_delete_and_modify_conflict_goes_to_the_worker_too(self):
        self.vcs('checkout', '-q', '-b', 'deleter', self.base)
        self.vcs('rm', '-q', 'keep.txt')
        self.vcs('commit', '-q', '-m', 'delete keep')
        self.vcs('checkout', '-q', 'work')
        put(self.repo, 'keep.txt', 'keep changed on work\n')
        self.vcs('commit', '-qam', 'work changes keep')
        sg, run, calls = self.make(behave=lambda node, prompt, cwd, c: os.remove(f'{cwd}/keep.txt'), replay='deleter')
        self.assertEqual(self.go(sg, run), 'verified', run.status)
        self.assertEqual([c['node'] for c in calls], ['replay-rebase1'])
        self.assertIn('`keep.txt`', calls[0]['prompt'])
        self.assertIn('keep.txt', self.changed(run))


class StartAndStop(Scene):
    def test_a_resume_starts_the_node_again_from_the_commit(self):
        self.move_work(conflict=True)
        sg, run, calls = self.make(behave=lambda node, prompt, cwd, c: None)
        self.assertEqual(self.go(sg, run), 'not_verified')
        self.assertEqual(len(calls), 1 + plan.MAX_REPAIRS)
        sg, run, calls = self.make(behave=resolving, resume_options={'reset_rounds': False, 'accept_plan_changes': False})
        self.assertEqual(self.go(sg, run), 'verified', run.status)
        self.assertEqual([c['node'] for c in calls], ['replay-rebase1'], 'the replay was done again, then the worker called')
        self.assertEqual(self.vcs('show', f'{run.result_commit}:n.txt'), 'new\n')
        self.assertEqual(self.vcs('show', f'{run.result_commit}:f.txt'), 'one\ntwo-work and two-side\nthree\n')
        self.assertEqual(self.vcs('rev-list', '--count', f'{run.base}..{run.result_commit}').strip(), '1')

    def test_a_commit_that_does_not_exist_is_exit_2_before_anything_is_made(self):
        path = helpers.write_plan(self.home, helpers.node_text('replay', write_scope='nothing', replay='no-such-branch'))
        sg = engine_stub.engine(self, self.home, SG_NODE_WORKTREES='1', PANGOLOOP_ISOLATED='1')
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            code = sg.main([path, self.repo, 'r'])
        self.assertEqual(code, 2)
        self.assertIn("replay 'no-such-branch' does not name a commit", errors.getvalue())
        self.assertIn('Nothing was started', errors.getvalue())
        self.assertFalse(os.path.exists(f'{self.home}/runs/r'))
        self.assertEqual(self.vcs('worktree', 'list').strip().count('\n'), 0, 'no worktree was made')
        self.assertEqual(self.vcs('branch', '--list', 'pangoloop/*').strip(), '')

    def test_replay_is_for_a_build_node_only(self):
        for role in ('review', 'acceptance'):
            with self.subTest(role=role):
                text = open(helpers.write_plan(support.temp_dir(self), helpers.node_text('a', role=role, replay='side'))).read()
                with self.assertRaises(SystemExit) as stop:
                    plan.parse_nodes(text)
                self.assertIn('replay belongs to a build node', str(stop.exception.code))
                self.assertTrue([fault for fault in preflight.check_file(helpers.write_plan(support.temp_dir(self), helpers.node_text(
                    'a', role=role, replay='side'))) if 'replay' in fault])
        script = helpers.script_node('a', 'run `true`', replay='side')
        with self.assertRaises(SystemExit):
            plan.parse_nodes(open(helpers.write_plan(support.temp_dir(self), script)).read())

    def test_the_static_check_takes_an_id_short_or_full_and_a_name_but_not_prose(self):
        for value in ('side', 'task/a-r1', self.side, self.side[:7], 'v1.2', 'HEAD~2'):
            with self.subTest(value=value):
                nodes = plan.parse_nodes(open(helpers.write_plan(support.temp_dir(self), helpers.node_text('a', replay=value))).read())
                self.assertEqual(nodes[0]['replay'], value)
        for value in ('two words', '-x', '--output=/tmp/x'):
            with self.subTest(value=value):
                with self.assertRaises(SystemExit) as stop:
                    plan.parse_nodes(open(helpers.write_plan(support.temp_dir(self), helpers.node_text('a', replay=value))).read())
                self.assertIn('replay is', str(stop.exception.code))
        self.assertEqual(plan.parse_nodes(open(helpers.write_plan(support.temp_dir(self), helpers.node_text('a'))).read())[0]['replay'], '')


if __name__ == '__main__':
    unittest.main()
