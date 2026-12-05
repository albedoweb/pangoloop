"""Trees that do not check out everything (December 5, 2026): `[paths] trees_exclude = ["reports/", "single.dat"]`. No tree of the engine
holds those tracked paths (the run's workspace, each node's worktree, the check trees, the sealed tree); the commits made in such a
tree keep them as the parent has them; the owner's checkout and the repository's shared configuration are not touched.

The first part runs the engine (tests/resume_driver.py, the model replaced by a stub) on a temporary repository that has a tracked
folder of a few files and one excluded single file. The second part works on trees by hand with real git (what a worker's plain
git commands do there). The third part is the task stages and the refusals."""
import json
import os
import subprocess
import sys
import unittest

import helpers
import project_helpers as h
import support
import test_isolated_runs as iso
import test_slot_trees as st
import test_task_merge as tm
import test_task_stages as ts
from pangoloop import config, projectenv, sparse, slottrees, taskbaseline, taskstages

EXCLUDED = ['reports', 'single.dat']
FILES = {'base.txt': 'base\n', '.gitignore': 'out/\n', 'reports/r1.txt': 'one\n', 'reports/deep/r2.txt': 'two\n',
         'reports/r3.txt': 'three\n', 'single.dat': 'single\n'}
SETTING = '\n[paths]\ntrees_exclude = ["reports/", "single.dat"]\n'
VERIFY = '`test -f a.txt && test -f b.txt && test ! -e reports && test ! -e single.dat && test -f base.txt`'


def setUpModule():
    support.quiet_resource_warnings()


def nodes():
    return (helpers.node_text('a', write_scope='a.txt'), helpers.node_text('b', write_scope='b.txt'),
            helpers.node_text('acc', role='acceptance', deps='a, b', write_scope='nothing', VERIFY=VERIFY))


def read(path):
    with open(path, 'rb') as handle:
        return handle.read()


class XScene(iso.Scene):
    """A temporary repository with a tracked folder and a tracked single file, and a run that leaves those out."""

    def __init__(self, test, *plan_nodes, trees=None, excluded='["reports/", "single.dat"]', files=None):
        super().__init__(test, *(plan_nodes or nodes()), files=files or FILES)
        self.trees = trees
        self.write_config(excluded)
        self.config_before = read(os.path.join(self.repo, '.git', 'config'))

    def write_config(self, excluded):
        self.config_file = os.path.join(self.home, 'with-exclude.toml')
        with open(os.path.join(support.ROOT, 'tests', 'fixtures', 'routes-hermes.toml')) as routes, open(self.config_file, 'w') as handle:
            handle.write(routes.read() + ('\n[paths]\ntrees_exclude = ' + excluded + '\n' if excluded is not None else ''))

    def environment(self, name, **extra):
        extra.setdefault('PANGOLOOP_CONFIG', self.config_file)
        if self.trees:
            extra.setdefault('PANGOLOOP_TREES', self.trees)
        return super().environment(name, **extra)

    def slot_tree(self, *parts):
        return os.path.join(os.path.realpath(self.runs), '.slots', '0', 'trees', *parts)

    def names(self, rev):
        return helpers.vcs(self.repo, 'ls-tree', '-r', '--name-only', rev).split()

    def changed(self, one, two):
        return helpers.vcs(self.repo, 'diff', '--name-only', one, two).split()

    def full_and_clean(self):
        for path in FILES:
            self.test.assertTrue(os.path.exists(os.path.join(self.repo, path)), f'{path} is in the owner\'s checkout')
        self.test.assertEqual(self.git('status', '--porcelain', '--untracked-files=all'), '')


class EngineTrees(unittest.TestCase):
    def check_run(self, trees):
        s = XScene(self, trees=trees)
        before = s.project_facts()
        code, output = s.run('x1')
        self.assertEqual(code, 0, output)
        self.assertIn('trees_exclude: reports, single.dat are not checked out in the trees of this run', output, 'the log says it once')
        self.assertEqual(s.result('x1')['verdict'], 'verified', 'the acceptance saw no excluded path in its tree')
        state = s.state('x1')
        self.assertEqual(s.changed(state['base'], state['result_commit']), ['a.txt', 'b.txt'], 'the result holds only the work')
        for path in FILES:
            self.assertIn(path, s.names(state['result_commit']))
        for path in ('reports/r1.txt', 'reports/deep/r2.txt', 'single.dat'):
            self.assertEqual(helpers.vcs(s.repo, 'rev-parse', f'{state["result_commit"]}:{path}'),
                             helpers.vcs(s.repo, 'rev-parse', f'{state["base"]}:{path}'), path)
        diff = helpers.vcs(s.repo, 'diff', '--stat', state['base'], state['result_commit'])
        self.assertNotIn('reports', diff)
        self.assertNotIn('single.dat', diff)
        self.assertEqual(s.project_facts()['head'], before['head'])
        s.full_and_clean()
        self.assertEqual(read(os.path.join(s.repo, '.git', 'config')), s.config_before, 'the shared configuration is as it was')
        self.assertNotIn('worktreeconfig', read(os.path.join(s.repo, '.git', 'config')).decode().lower())
        return s

    def test_run_mode_makes_no_excluded_path_and_the_commits_keep_it(self):
        s = self.check_run(None)
        self.assertEqual(s.state('x1')['trees_exclude'], ['reports', 'single.dat'],
                         'the facts of the run name the list')
        code, output = s.command('report', 'x1', '--json')
        self.assertEqual(code, 0, output)
        self.assertEqual(json.loads(output)['trees_exclude'], ['reports', 'single.dat'])

    def test_slot_mode_keeps_sparse_trees_and_every_node_tree_is_sparse_too(self):
        s = self.check_run('slot')
        for tree in slottrees.all_trees(os.path.realpath(s.runs), 0):
            self.assertTrue(os.path.exists(os.path.join(tree, 'base.txt')), tree)
            self.assertFalse(os.path.exists(os.path.join(tree, 'reports')), tree)
            self.assertFalse(os.path.exists(os.path.join(tree, 'single.dat')), tree)
        self.assertTrue(s.slot_tree('n', 'a'), 'node trees exist')
        status = helpers.vcs(s.slot_tree('root'), 'status', '--porcelain', '--untracked-files=all')
        self.assertEqual(status.replace('?? out/', '').strip(), '', 'a plain git status of the kept tree names no excluded path')

    def test_an_empty_list_touches_no_git_setting_and_changes_nothing(self):
        plain = (helpers.node_text('a', write_scope='a.txt'), helpers.node_text('b', write_scope='b.txt'),
                 helpers.node_text('acc', role='acceptance', deps='a, b', write_scope='nothing', VERIFY='`test -f a.txt && test -f reports/r1.txt`'))
        for trees in (None, 'slot'):
            s = XScene(self, *plain, trees=trees, excluded=None)
            code, output = s.run('e1')
            self.assertEqual(code, 0, output)
            self.assertNotIn('trees_exclude', output)
            self.assertNotIn('trees_exclude', s.state('e1'))
            self.assertEqual(read(os.path.join(s.repo, '.git', 'config')), s.config_before)
            for tree in ([s.slot_tree('root')] if trees else []):
                self.assertTrue(os.path.exists(os.path.join(tree, 'reports', 'r1.txt')), 'everything is checked out')
                self.assertFalse(os.path.exists(sparse.patterns_file(tree)), 'no patterns were ever written')
        s = XScene(self, *plain, excluded='[]')
        self.assertEqual(s.run('e1')[0], 0)
        self.assertEqual(read(os.path.join(s.repo, '.git', 'config')), s.config_before)

    def test_a_changed_list_applies_in_both_directions_in_a_kept_tree(self):
        plain = (helpers.node_text('a', write_scope='a.txt'), helpers.node_text('b', write_scope='b.txt'),
                 helpers.node_text('acc', role='acceptance', deps='a, b', write_scope='nothing', VERIFY='`test -f a.txt && test -f b.txt`'))
        s = XScene(self, *plain, trees='slot', excluded='["reports/"]')
        self.assertEqual(s.run('c1')[0], 0)
        root = s.slot_tree('root')
        self.assertFalse(os.path.exists(os.path.join(root, 'reports')))
        self.assertTrue(os.path.exists(os.path.join(root, 'single.dat')))
        s.write_config('["reports/", "single.dat"]')
        code, output = s.run('c2')
        self.assertEqual(code, 0, output)
        self.assertEqual(s.state('c2')['workspace'], root, 'the same kept tree')
        self.assertFalse(os.path.exists(os.path.join(root, 'single.dat')), 'a path added to the list is gone from the tree')
        self.assertFalse(os.path.exists(os.path.join(root, 'reports')))
        s.write_config('["single.dat"]')
        code, output = s.run('c3')
        self.assertEqual(code, 0, output)
        self.assertTrue(os.path.exists(os.path.join(root, 'reports', 'deep', 'r2.txt')), 'a path taken out of the list is back')
        self.assertFalse(os.path.exists(os.path.join(root, 'single.dat')))
        s.write_config(None)
        code, output = s.run('c4')
        self.assertEqual(code, 0, output)
        self.assertTrue(os.path.exists(os.path.join(root, 'single.dat')), 'an empty list brings everything back')
        self.assertTrue(os.path.exists(os.path.join(root, 'reports', 'r3.txt')))
        state = s.state('c4')
        self.assertEqual(s.changed(state['base'], state['result_commit']), ['a.txt', 'b.txt'])
        s.full_and_clean()
        self.assertEqual(read(os.path.join(s.repo, '.git', 'config')), s.config_before)

    def test_a_cleanup_of_a_parked_sparse_run_works_and_the_next_run_is_sparse(self):
        s = XScene(self, trees='slot')
        s.run('p1', env=s.behave('p1', a=['fail']))
        code, output = s.command('cleanup', 'p1', '--workspace')
        self.assertEqual(code, 0, output)
        code, output = s.run('p2')
        self.assertEqual(code, 0, output)
        self.assertFalse(os.path.exists(s.slot_tree('root', 'reports')))
        s.full_and_clean()


MOVER = ('#!/bin/sh\n# moves the tip of the workspace on: a commit that changes one file of the excluded folder and adds another there, as a\n'
         '# base that moved would; it waits until node a has been started from the old tip\n'
         'until grep -q \'"node": "a"\' "$STUB_DIR/calls.jsonl" 2>/dev/null; do sleep 0.1; done\n'
         'cd "$PANGOLOOP_WORKSPACE" || exit 1\n'
         'temp="$(mktemp -d)"\nexport GIT_INDEX_FILE="$temp/index"\ngit read-tree HEAD || exit 1\n'
         'one="$(echo changed-on-the-base | git hash-object -w --stdin)"\ntwo="$(echo added-on-the-base | git hash-object -w --stdin)"\n'
         'git update-index --cacheinfo "100644,$one,reports/r1.txt" || exit 1\n'
         'git update-index --add --cacheinfo "100644,$two,reports/added/new.txt" || exit 1\n'
         'tree="$(git write-tree)"\nunset GIT_INDEX_FILE\n'
         'commit="$(git -c user.name=o -c user.email=o@o commit-tree "$tree" -p HEAD -m "the base moves inside the excluded folder")"\n'
         'git reset -q --hard "$commit"\n')


def moved_nodes():
    return (helpers.script_node('mover', 'run `sh mover.sh`', write_scope='**'), helpers.node_text('a', write_scope='a.txt'),
            helpers.node_text('b', deps='a', write_scope='b.txt'),
            helpers.node_text('acc', role='acceptance', deps='b, mover', write_scope='nothing', VERIFY='`test -f a.txt && test -f b.txt`'))


class BaseMovedInsideTheExcludedFolder(unittest.TestCase):
    """The everyday case: the base changes and adds files inside the excluded folder while node a works, so a's branch is rebased onto it."""

    def check(self, trees):
        s = XScene(self, *moved_nodes(), trees=trees, files=dict(FILES, **{'mover.sh': MOVER}))
        behavior = s.behave('m1', a=['delay:4'])
        code, output = s.run('m1', env=behavior)
        self.assertEqual(code, 0, output)
        self.assertEqual(s.result('m1')['verdict'], 'verified')
        state = s.state('m1')
        result = state['result_commit']
        moved = helpers.vcs(s.repo, 'rev-list', '--all', '--max-count=1', '--grep=the base moves').strip()   # the result is one commit on the old base
        self.assertTrue(moved, 'the commit that moved the base exists')
        self.assertEqual(s.changed(state['base'], result), ['a.txt', 'b.txt'], 'the result is the run\'s base and the work')
        self.assertNotIn('reports', helpers.vcs(s.repo, 'diff', '--stat', state['base'], result))
        self.assertEqual(helpers.vcs(s.repo, 'show', f'{result}:reports/r1.txt'), 'one\n', 'the excluded files are the run\'s base\'s, as the engine keeps the base fixed')
        self.assertNotIn('reports/added/new.txt', s.names(result))
        self.assertEqual(helpers.vcs(s.repo, 'show', f'{result}:reports/deep/r2.txt'), 'two\n')
        self.assertEqual(helpers.vcs(s.repo, 'show', f'{result}:single.dat'), 'single\n')
        self.assertEqual(s.changed(state['base'], moved), ['reports/added/new.txt', 'reports/r1.txt'])
        trees = [os.path.join(os.path.realpath(s.runs), 'm1', 'root')] if not trees else slottrees.all_trees(os.path.realpath(s.runs), 0)
        for tree in trees:   # git wrote no excluded file into any tree: the rebase did its work in the index
            if os.path.isdir(tree):
                self.assertFalse(os.path.exists(os.path.join(tree, 'reports')), tree)
                self.assertFalse(os.path.exists(os.path.join(tree, 'single.dat')), tree)
        s.full_and_clean()
        self.assertEqual(read(os.path.join(s.repo, '.git', 'config')), s.config_before)
        return s

    def test_in_run_mode(self):
        self.check(None)

    def test_in_slot_mode_and_the_next_run_finds_the_kept_trees_sparse(self):
        s = self.check('slot')
        plain = helpers.write_plan(s.home, *nodes(), name='plain.md')   # the acceptance of `nodes()` fails when an excluded path is in its tree
        code, output = s.run('m2', plan=plain)
        self.assertEqual(code, 0, output)
        for tree in slottrees.all_trees(os.path.realpath(s.runs), 0):
            self.assertFalse(os.path.exists(os.path.join(tree, 'reports')), tree)


class Refusals(unittest.TestCase):
    def refused(self, s, *args, name='z1', said=True):
        code, output = s.run(name, *args)
        self.assertEqual(code, 2, output)
        if said:
            self.assertIn('Nothing was started', output)
        self.assertFalse(os.path.exists(s.folder(name)), 'no run folder was made')
        self.assertEqual(helpers.vcs(s.repo, 'worktree', 'list').strip().count('\n'), 0, 'no worktree was made')
        return output

    def test_a_node_whose_write_scope_lies_in_an_excluded_path_is_named_with_its_field(self):
        s = XScene(self, helpers.node_text('a', write_scope='reports/new.txt, a.txt'), helpers.node_text('b', write_scope='b.txt'))
        out = self.refused(s)
        self.assertIn('node a: `write_scope` names a path that [paths] trees_exclude leaves out of every tree: `reports/new.txt` lies in `reports`', out)
        self.assertIn('take the folder out of `trees_exclude`', out)

    def test_several_offending_paths_are_all_named_and_a_glob_that_can_only_match_inside_counts(self):
        s = XScene(self, helpers.node_text('a', write_scope='reports/**, single.dat, reports/sub/*.txt'))
        out = self.refused(s)
        self.assertIn('node a: `write_scope` names paths that [paths] trees_exclude leaves out of every tree: '
                      '`reports/**` lies in `reports`; `single.dat` lies in `single.dat`; `reports/sub/*.txt` lies in `reports`', out)

    def test_a_scope_that_contains_an_excluded_path_or_a_wide_glob_is_allowed(self):
        s = XScene(self, helpers.node_text('a', write_scope='**'), helpers.node_text('b', write_scope='*.txt, rep*/x'))
        code, output = s.run('ok1')
        self.assertEqual(code, 0, output)

    def test_a_faulty_list_is_one_sentence_and_exit_2(self):
        for bad, word in (('["../x"]', '`..`'), ('["/abs"]', 'not relative'), ('["rep*"]', 'pattern'), ('[""]', 'empty'), ('["."]', 'whole repository'),
                          ('["a", 3]', 'not a string'), ('"reports"', 'must be a list'), ('[".pangoloop/"]', 'engine needs'),
                          ('["pangoloop.toml"]', 'engine needs')):
            s = XScene(self, excluded=bad)
            code, output = s.run('f1')
            self.assertEqual(code, 2, (bad, output))
            self.assertIn(word, output, bad)
            self.assertFalse(os.path.exists(s.folder('f1')))

    def test_hidden_tests_inside_an_excluded_path_is_refused_by_name(self):
        s = XScene(self)
        with open(s.config_file, 'a') as handle:
            handle.write('\n[tasks]\nhidden_tests = "reports/hidden"\n')
        out = self.refused(s, said=False)
        self.assertIn('[tasks] hidden_tests \'reports/hidden\' lies in the excluded path \'reports\' of [paths] trees_exclude', out)

    def test_a_git_too_old_is_refused_with_the_versions(self):
        from unittest import mock
        with mock.patch.object(sparse, 'git_version', return_value=(2, 20, 1)):
            with self.assertRaises(sparse.SparseError) as caught:
                sparse.require_git()
        self.assertIn('needs git 2.31 or newer', str(caught.exception))
        self.assertIn('found git 2.20.1', str(caught.exception))

    def test_a_sparse_project_folder_is_refused(self):
        s = XScene(self)
        info = os.path.join(s.repo, '.git', 'info')
        os.makedirs(info, exist_ok=True)
        with open(os.path.join(info, 'sparse-checkout'), 'w') as handle:
            handle.write('/*\n')
        code, output = s.run('sp1')
        self.assertEqual(code, 2, output)
        self.assertIn('is a sparse checkout itself', output)

    def test_the_wording_of_the_setting_helpers(self):
        self.assertEqual(sparse.normalize('reports/')[0], 'reports')
        self.assertEqual(sparse.normalize('a/./b/')[0], 'a/b')
        self.assertIsNone(sparse.entry_inside('reports', ['single.dat']))
        self.assertEqual(sparse.entry_inside('reports/**', ['reports']), 'reports')
        self.assertIsNone(sparse.entry_inside('**', ['reports']))
        self.assertIsNone(sparse.entry_inside('rep*/x', ['reports']))
        self.assertIsNone(sparse.entry_inside('', ['reports']))


class ByHand(unittest.TestCase):
    """What git does in a sparse tree, with the settings the engine gives it."""

    def setUp(self):
        self.home = support.temp_dir(self)
        self.repo = helpers.make_repo(self.home, files=FILES)
        helpers.vcs(self.repo, 'checkout', '-q', '-b', 'other')
        with open(os.path.join(self.repo, 'reports', 'r1.txt'), 'w') as handle:
            handle.write('changed elsewhere\n')
        helpers.vcs(self.repo, 'commit', '-qam', 'the other side changes a report')
        self.other = helpers.vcs(self.repo, 'rev-parse', 'HEAD').strip()
        helpers.vcs(self.repo, 'checkout', '-q', 'work')
        self.base = helpers.vcs(self.repo, 'rev-parse', 'HEAD').strip()
        self.config_before = read(os.path.join(self.repo, '.git', 'config'))
        self.saved = dict(os.environ)
        self.addCleanup(self.restore)
        sparse.enable_env(EXCLUDED)
        self.tree = os.path.join(self.home, 'tree')
        sparse.add_tree(self.repo, self.tree, self.base, EXCLUDED, 'side')

    def restore(self):
        os.environ.clear()
        os.environ.update(self.saved)

    def git(self, *args, cwd=None, check=True):
        done = subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@t', *args], cwd=cwd or self.tree, capture_output=True, text=True)
        if check:
            self.assertEqual(done.returncode, 0, (args, done.stderr))
        return done

    def sparse_now(self):
        self.assertFalse(os.path.exists(os.path.join(self.tree, 'reports')), 'the folder did not come back')
        self.assertFalse(os.path.exists(os.path.join(self.tree, 'single.dat')))

    def test_the_excluded_paths_never_existed_in_the_tree(self):
        hook = os.path.join(self.repo, '.git', 'hooks', 'post-checkout')
        log = os.path.join(self.home, 'hook.log')
        with open(hook, 'w') as handle:
            handle.write(f'#!/bin/sh\nfor p in reports single.dat; do [ -e "$p" ] && echo "$p present" >> {log}; done\necho ran >> {log}\nexit 0\n')
        os.chmod(hook, 0o755)
        other = os.path.join(self.home, 'tree2')
        sparse.add_tree(self.repo, other, self.base, EXCLUDED)
        self.assertEqual(open(log).read().split(), ['ran'], 'the hook ran at the checkout and found no excluded path')
        self.assertFalse(os.path.exists(os.path.join(other, 'reports')))

    def test_commits_keep_the_excluded_paths_as_the_parent_has_them(self):
        with open(os.path.join(self.tree, 'a.txt'), 'w') as handle:
            handle.write('a\n')
        self.git('add', '-A')
        self.git('commit', '-qm', 'work')
        self.assertEqual(self.git('diff', '--name-status', self.base, 'HEAD').stdout.split(), ['A', 'a.txt'])
        with open(os.path.join(self.tree, 'b.txt'), 'w') as handle:
            handle.write('b\n')
        self.git('add', '-A')
        self.git('commit', '-qm', 'second')
        self.assertEqual(self.git('diff', '--name-status', self.base, 'HEAD').stdout.split(), ['A', 'a.txt', 'A', 'b.txt'])
        self.git('stash', '-u', check=False)
        self.sparse_now()
        self.assertEqual(self.git('status', '--porcelain').stdout, '')

    def test_the_temporary_index_flows_of_the_engine_keep_the_excluded_paths(self):
        from pangoloop import resume
        folder = os.path.join(self.home, 'runfolder')
        os.makedirs(folder)
        with open(os.path.join(self.tree, 'a.txt'), 'w') as handle:
            handle.write('a\n')
        made = resume.work_tree(self.tree, folder, None)
        listed = self.git('ls-tree', '-r', '--name-only', made).stdout.split()
        for path in FILES:
            self.assertIn(path, listed)
        self.assertIn('a.txt', listed)
        self.assertEqual(self.git('diff-tree', '--name-status', '-r', self.base, made).stdout.split(), ['A', 'a.txt'])

    def test_a_scope_check_and_a_freeze_never_see_an_excluded_path_as_changed(self):
        from pangoloop import scopecheck
        found = self.git('status', '--porcelain', '--untracked-files=all').stdout
        self.assertEqual(found, '')
        self.assertNotIn('reports', scopecheck.__doc__ or '')
        with open(os.path.join(self.tree, 'a.txt'), 'w') as handle:
            handle.write('a\n')
        listed = self.git('diff', '--name-status', 'HEAD').stdout
        self.assertEqual(listed, '')
        self.assertEqual(self.git('status', '--porcelain', '--untracked-files=all').stdout.strip(), '?? a.txt')

    def test_a_cherry_pick_and_a_rebase_that_meet_a_change_in_an_excluded_path(self):
        with open(os.path.join(self.tree, 'a.txt'), 'w') as handle:
            handle.write('a\n')
        self.git('add', '-A')
        self.git('commit', '-qm', 'work')
        mine = self.git('rev-parse', 'HEAD').stdout.strip()
        done = self.git('rebase', self.other)
        self.sparse_now()
        self.assertEqual(self.git('show', 'HEAD:reports/r1.txt').stdout, 'changed elsewhere\n', 'the other side\'s change is in the commit')
        self.assertEqual(self.git('diff', '--name-only', self.other, 'HEAD').stdout.split(), ['a.txt'])
        self.assertEqual(self.git('status', '--porcelain').stdout, '')
        self.git('checkout', '-q', '-f', '-B', 'side', self.base)
        self.sparse_now()
        self.git('cherry-pick', self.other)
        self.sparse_now()
        self.assertEqual(self.git('show', 'HEAD:reports/r1.txt').stdout, 'changed elsewhere\n')
        self.assertEqual(self.git('status', '--porcelain').stdout, '')
        self.git('checkout', '-q', '-f', '-B', 'side', self.base)   # the engine's own re-pointing still works afterwards
        self.sparse_now()
        self.assertEqual(done.returncode, 0)
        self.assertTrue(mine)

    def test_a_conflict_inside_an_excluded_path_fails_cleanly_and_the_tree_stays_sparse(self):
        helpers.vcs(self.repo, 'checkout', '-q', 'work')
        with open(os.path.join(self.repo, 'reports', 'r1.txt'), 'w') as handle:
            handle.write('changed here\n')
        helpers.vcs(self.repo, 'commit', '-qam', 'work changes the same report')
        main_tip = helpers.vcs(self.repo, 'rev-parse', 'HEAD').strip()
        self.git('checkout', '-q', '-f', '-B', 'side', main_tip)
        done = self.git('merge', self.other, check=False)
        self.assertNotEqual(done.returncode, 0, 'git reports the conflict')
        self.assertIn('reports/r1.txt', done.stdout + done.stderr)
        self.assertEqual(self.git('status', '--porcelain').stdout.strip(), 'UU reports/r1.txt', 'git names the conflict in the excluded path')
        self.assertIn('<<<<<<<', open(os.path.join(self.tree, 'reports', 'r1.txt')).read(), 'git writes the conflicted file, and only it')
        self.assertFalse(os.path.exists(os.path.join(self.tree, 'reports', 'r3.txt')))
        self.assertFalse(os.path.exists(os.path.join(self.tree, 'single.dat')))
        self.git('merge', '--abort')
        self.assertEqual(self.git('status', '--porcelain').stdout, '')
        self.git('checkout', '-q', '-f', '-B', 'side', self.base)   # the engine's re-pointing puts the tree back to sparse
        self.sparse_now()

    def test_the_owners_checkout_and_the_shared_configuration_are_untouched(self):
        self.assertEqual(read(os.path.join(self.repo, '.git', 'config')), self.config_before)
        for path in FILES:
            self.assertTrue(os.path.exists(os.path.join(self.repo, path)))
        self.assertEqual(helpers.vcs(self.repo, 'status', '--porcelain'), '')
        self.assertEqual(helpers.vcs(self.repo, 'ls-files', '-v').count('S '), 0, 'no skip-worktree bit in the owner\'s index')

    def test_the_environment_is_appended_to_an_existing_git_config_count(self):
        env = {'GIT_CONFIG_COUNT': '1', 'GIT_CONFIG_KEY_0': 'user.name', 'GIT_CONFIG_VALUE_0': 'x'}
        self.assertTrue(sparse.add_to(env, EXCLUDED))
        self.assertEqual(env['GIT_CONFIG_COUNT'], '3')
        self.assertEqual(env['GIT_CONFIG_KEY_0'], 'user.name')
        self.assertEqual(env['GIT_CONFIG_KEY_1'], 'core.sparseCheckout')
        self.assertFalse(sparse.add_to(env, EXCLUDED), 'once')
        self.assertFalse(sparse.add_to({}, []), 'an empty list adds nothing')


class CheckTrees(unittest.TestCase):
    def setUp(self):
        self.home = support.temp_dir(self)
        self.repo = helpers.make_repo(self.home, files=FILES)
        self.base = helpers.vcs(self.repo, 'rev-parse', 'HEAD').strip()
        self.runs = os.path.join(self.home, 'runs')
        os.makedirs(self.runs)
        self.saved = dict(os.environ)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(self.saved)))

    def cfg(self, trees, excluded=EXCLUDED):
        cfg = config.Config()
        cfg.paths['trees'] = trees
        cfg.trees_exclude = list(excluded)
        return cfg

    def test_the_check_tree_of_the_baseline_in_both_modes_leaves_the_excluded_paths_out(self):
        for mode in ('run', 'slot'):
            os.environ['PANGOLOOP_TREES'] = mode
            with projectenv.outside(self.repo, self.cfg(mode), 'baseline-x', self.base, self.runs, tree=True) as outside:
                self.assertEqual(outside.excluded, EXCLUDED)
                if outside.tree:
                    self.assertTrue(os.path.exists(os.path.join(outside.copy, 'base.txt')))
                else:
                    taskbaseline.make_copy(self.repo, self.base, outside.copy, outside.excluded)
                    self.assertTrue(os.path.exists(os.path.join(outside.copy, 'base.txt')))
                self.assertFalse(os.path.exists(os.path.join(outside.copy, 'reports')), mode)
                self.assertFalse(os.path.exists(os.path.join(outside.copy, 'single.dat')), mode)
                self.assertIn('GIT_CONFIG_COUNT', outside.env)
                self.assertEqual(taskbaseline.leftovers(outside.copy), [], mode)

    def test_the_archive_of_the_base_check_leaves_the_excluded_paths_out(self):
        self.assertEqual(sparse.archive_pathspecs([]), [])
        archive = subprocess.run(['git', 'archive', '--format=tar', self.base, *sparse.archive_pathspecs(EXCLUDED)], cwd=self.repo,
                                 capture_output=True)
        names = subprocess.run(['tar', '-t'], input=archive.stdout, capture_output=True).stdout.decode().split()
        self.assertIn('base.txt', names)
        self.assertFalse([name for name in names if name.startswith('reports') or name == 'single.dat'])

    def test_an_empty_list_changes_the_copy_not_at_all(self):
        with projectenv.outside(self.repo, self.cfg('run', []), 'baseline-y', self.base, self.runs, tree=True) as outside:
            self.assertEqual(outside.excluded, [])
            self.assertNotIn('GIT_CONFIG_COUNT', {k: v for k, v in outside.env.items() if k not in self.saved})


class Sealed(unittest.TestCase):
    def setUp(self):
        self.home = support.temp_dir(self)
        files = dict(FILES, **{'pangoloop.toml': SETTING + '[env]\nWHERE = "{cwd}"\n'})
        self.repo = helpers.make_repo(self.home, files=files)
        self.store = os.path.join(self.home, 'store')
        self.runs = os.path.join(self.home, 'runs')
        self.env = support.clean_environment(PANGOLOOP_SEALED=self.store, PANGOLOOP_RUNS=self.runs, HOME=self.home)
        self.env.pop('PANGOLOOP_CONFIG', None)
        source = os.path.join(self.home, 'src')
        os.makedirs(source)
        with open(os.path.join(source, 'sealed.txt'), 'w') as handle:
            handle.write('secret\n')
        done = self.cli('sealed', 'put', 'k', source)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.config_before = read(os.path.join(self.repo, '.git', 'config'))

    def cli(self, *args, **env):
        return subprocess.run([sys.executable, '-m', 'pangoloop', *args], capture_output=True, text=True, cwd=self.repo,
                              env=dict(self.env, **env), timeout=90)

    def test_sealed_run_by_hand_has_no_excluded_path_in_either_mode_and_leaves_the_project_alone(self):
        probe = 'test -f sealed.txt && test -f base.txt && test ! -e reports && test ! -e single.dat && echo sparse-ok; git status --porcelain'
        for mode in ('run', 'slot', 'slot'):
            done = self.cli('sealed', 'run', 'k', '--', probe, PANGOLOOP_TREES=mode)
            self.assertEqual(done.returncode, 0, (mode, done.stdout + done.stderr))
            self.assertIn('sparse-ok', done.stdout, mode)
            self.assertNotIn('reports', done.stdout.replace('sparse-ok', ''), 'git status in the tree names no excluded path')
        self.assertEqual(read(os.path.join(self.repo, '.git', 'config')), self.config_before)
        self.assertEqual(helpers.vcs(self.repo, 'status', '--porcelain').strip(), '')
        self.assertTrue(os.path.exists(os.path.join(self.repo, 'reports', 'r1.txt')))

    def test_sealed_run_by_hand_says_once_before_the_output_that_the_tree_lacks_the_paths_and_says_nothing_with_none(self):
        for mode in ('run', 'slot'):
            done = self.cli('sealed', 'run', 'k', '--', 'echo the-command-output', PANGOLOOP_TREES=mode)
            self.assertEqual(done.returncode, 0, (mode, done.stdout + done.stderr))
            said = [line for line in done.stderr.splitlines() if line.startswith('trees_exclude:')]
            self.assertEqual(len(said), 1, (mode, done.stderr))
            self.assertEqual(said[0], sparse.notice(['reports', 'single.dat'], 'the tree of this check'))
            self.assertIn('are not checked out in the tree of this check', said[0])
            self.assertNotIn('trees_exclude', done.stdout)
            self.assertIn('the-command-output', done.stdout)
        with open(os.path.join(self.repo, 'pangoloop.toml'), 'w') as handle:
            handle.write('[env]\nWHERE = "{cwd}"\n')
        done = self.cli('sealed', 'run', 'k', '--', 'echo the-command-output')
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertNotIn('trees_exclude', done.stdout + done.stderr)


# ---------------------------------------------------------------- the task stages

TASK_TOML = ts.TOML + '\n[paths]\ntrees_exclude = ["reports/", "single.dat", "docs/generated/"]\n'
TASK_FILES = {'reports/r1.txt': 'one\n', 'reports/r2.txt': 'two\n', 'single.dat': 'single\n', 'docs/generated/g.txt': 'generated\n'}


def task_text(read_also='[docs/RULES.md]', scope='[src/index/text/, tests/index/]', extra=''):
    return ts.code_task().replace('write_scope:\n  - src/index/text/\n  - tests/index/\n', f'write_scope: {scope}\n') \
        .replace('read_also: [docs/RULES.md]\n', f'read_also: {read_also}\n{extra}')


class TaskRefusals(unittest.TestCase):
    def setUp(self):
        self.s = ts.Scene(self, toml=TASK_TOML, files=TASK_FILES)

    def refuse(self, text, field, *named, stages=('check', 'plan')):
        path = self.s.write_task('bad.md', text)
        for stage in stages:
            done = self.s.task(stage, path)
            self.assertNotEqual(done.returncode, 0, (stage, done.stdout))
            out = done.stdout + done.stderr
            self.assertIn(f'task tokenizer-fix: `{field}` names', out, stage)
            self.assertIn('[paths] trees_exclude', out)
            for item in named:
                self.assertIn(item, out, stage)
            self.assertIn('Take the path out of `' + field + '`, or take the folder out of `trees_exclude`', out)
        return out

    def test_a_read_also_path_in_an_excluded_folder_is_named_with_its_field(self):
        out = self.refuse(task_text(read_also='[docs/RULES.md, reports/r1.txt, single.dat]'), 'read_also',
                          'paths that [paths] trees_exclude leaves out of every tree: `reports/r1.txt` lies in `reports`; `single.dat` lies in `single.dat`')
        self.assertNotIn('`docs/RULES.md` lies', out)

    def test_a_write_scope_and_a_new_tests_path_are_named_with_their_fields(self):
        self.refuse(task_text(scope='[src/index/text/, reports/new/]'), 'write_scope',
                    'a path that [paths] trees_exclude leaves out of every tree: `reports/new/` lies in `reports`')
        self.refuse(task_text(extra='new_tests: ["docs/generated/{id}_*.py"]\n'), 'new_tests', '`docs/generated/tokenizer-fix_*.py` lies in `docs/generated`')

    def test_queue_submit_refuses_the_same_task_before_anything_is_made(self):
        path = self.s.write_task('bad.md', task_text(read_also='[reports/r2.txt]'))
        done = self.s.pangoloop('queue', 'submit', path)
        self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
        self.assertIn('task tokenizer-fix: `read_also` names a path that [paths] trees_exclude leaves out of every tree: `reports/r2.txt` lies in `reports`',
                      done.stdout + done.stderr)

    def test_a_scope_that_contains_an_excluded_folder_is_allowed(self):
        path = self.s.write_task('wide.md', task_text(scope='[src/index/text/, tests/index/, docs/]'))
        done = self.s.task('check', path)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    def test_hidden_tests_inside_an_excluded_path_is_refused_naming_the_setting(self):
        toml = TASK_TOML.replace('hidden_tests = "tests/hidden"', 'hidden_tests = "reports/hidden"')
        s = ts.Scene(self, toml=toml, files=TASK_FILES)
        done = s.task('check', s.task_file)
        self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
        self.assertIn('[tasks] hidden_tests \'reports/hidden\' lies in the excluded path \'reports\' of [paths] trees_exclude', done.stdout + done.stderr)

    def test_the_project_setting_new_tests_inside_an_excluded_path_is_refused_naming_both_settings(self):
        toml = TASK_TOML.replace('hidden_command =', 'new_tests = ["reports/{id}_*.py"]\nhidden_command =')
        s = ts.Scene(self, toml=toml, files=TASK_FILES)
        done = s.task('check', s.task_file)
        self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
        self.assertIn('[tasks] new_tests entry \'reports/{id}_*.py\' lies in the excluded path \'reports\' of [paths] trees_exclude',
                      done.stdout + done.stderr)
        ok = ts.Scene(self, toml=TASK_TOML.replace('hidden_command =', 'new_tests = ["tests/index/{id}_*.py"]\nhidden_command ='), files=TASK_FILES)
        self.assertEqual(ok.task('check', ok.task_file).returncode, 0)

    def test_config_shows_the_list(self):
        done = self.s.pangoloop('config')
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertRegex(done.stdout, r'paths\.trees_exclude\s+\[?.*reports')


class TaskBaseline(unittest.TestCase):
    def test_the_baseline_runs_on_a_sparse_copy_and_names_the_paths_when_a_command_cannot_find_one(self):
        s = ts.Scene(self, toml=TASK_TOML, files=TASK_FILES)
        done = s.task('baseline')
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        for mode in ('run', 'slot'):
            env = dict(s.env, PANGOLOOP_TREES=mode)
            bad = TASK_TOML.replace('"test -f docs/RULES.md"]', '"test -f docs/RULES.md", "test -f reports/r1.txt"]')
            with s.with_tasks(bad):
                done = s.pangoloop('task', 'baseline', '--force', env=env)
            self.assertEqual(done.returncode, 2, (mode, done.stdout + done.stderr))
            self.assertIn('not checked out in this tree ([paths] trees_exclude): reports, single.dat, docs/generated', done.stderr, mode)
        self.assertEqual(s.git('status', '--porcelain', '--untracked-files=all'), '')
        self.assertTrue(os.path.exists(os.path.join(s.folder, 'reports', 'r1.txt')))


class NoticeOutsideARun(unittest.TestCase):
    """The baseline and the seal's check on the base make a tree outside a run: each says, in one line before the commands' output, what
    the tree lacks (the sentence of a run, from `sparse.notice`), and the baseline's record carries the list."""

    def said(self, text):
        return [line for line in text.splitlines() if line.startswith('trees_exclude:')]

    def test_the_baseline_says_it_once_first_in_both_modes_and_the_record_carries_the_list(self):
        s = ts.Scene(self, toml=TASK_TOML, files=TASK_FILES)
        for mode in ('run', 'slot'):
            done = s.pangoloop('task', 'baseline', '--force', env=dict(s.env, PANGOLOOP_TREES=mode))
            self.assertEqual(done.returncode, 0, (mode, done.stdout + done.stderr))
            lines = done.stdout.splitlines()
            self.assertEqual(len(self.said(done.stdout)), 1, (mode, done.stdout))
            self.assertTrue(lines[0].startswith('trees_exclude: reports, single.dat, docs/generated are not checked out in the tree of this check'), lines[0])
            self.assertEqual(lines[0], sparse.notice(['reports', 'single.dat', 'docs/generated'], 'the tree of this check'))
            self.assertLess(0, next(i for i, line in enumerate(lines) if ' in all' in line))
        cached = s.pangoloop('task', 'baseline')
        self.assertEqual(self.said(cached.stdout), [], 'a pass that is read from the record makes no tree')
        status = s.pangoloop('queue', 'status', '--json')
        self.assertEqual(status.returncode, 0, status.stdout + status.stderr)
        self.assertEqual(json.loads(status.stdout)['baseline']['trees_exclude'], ['reports', 'single.dat', 'docs/generated'])
        text = s.pangoloop('queue', 'status')
        self.assertIn('the trees did not hold reports, single.dat, docs/generated ([paths] trees_exclude)', text.stdout)

    def test_the_baseline_with_an_empty_list_says_nothing_and_its_record_has_none(self):
        s = ts.Scene(self)
        done = s.task('baseline', '--force')
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(self.said(done.stdout + done.stderr), [])
        status = s.pangoloop('queue', 'status', '--json')
        self.assertEqual(json.loads(status.stdout)['baseline']['trees_exclude'], [])
        self.assertNotIn('the trees did not hold', s.pangoloop('queue', 'status').stdout)

    def test_a_baseline_that_fails_says_it_first_too(self):
        s = ts.Scene(self, toml=TASK_TOML, files=TASK_FILES)
        bad = TASK_TOML.replace('"test -f docs/RULES.md"]', '"test -f docs/RULES.md", "test -f reports/r1.txt"]')
        with s.with_tasks(bad):
            done = s.task('baseline', '--force')
        self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
        self.assertEqual(len(self.said(done.stderr)), 1)
        self.assertIn('not checked out in this tree ([paths] trees_exclude)', done.stderr, 'the failure still names the paths a check could not find')
        self.assertTrue(done.stderr.lstrip().startswith('trees_exclude:'), done.stderr[:200])

    def test_the_seals_check_on_the_base_says_it_once_first_in_both_modes_and_says_nothing_with_none(self):
        for toml, count in ((TASK_TOML, 1), (ts.TOML, 0)):
            for mode in ('run', 'slot'):
                s = tm.MScene(self, toml=toml, files=TASK_FILES)
                s.env['PANGOLOOP_TREES'] = mode
                material = os.path.join(s.home, 'material')
                os.makedirs(material)
                with open(os.path.join(material, 'test_hidden.py'), 'w') as handle:
                    handle.write(tm.hidden_test(tm.TOK, "self.assertEqual(tokenize('a, b'), ['a', 'b'])"))
                done = s.task('seal', s.task_file, '--from', material, '--no-baseline')
                self.assertEqual(done.returncode, 0, (mode, done.stdout + done.stderr))
                self.assertEqual(len(self.said(done.stdout)), count, (mode, done.stdout))
                if count:
                    self.assertTrue(done.stdout.lstrip().startswith('trees_exclude: reports, single.dat, docs/generated are not checked out'), done.stdout[:200])
                    self.assertLess(done.stdout.index('trees_exclude:'), done.stdout.index('checked on a copy of the base'))


class SealOnBase(unittest.TestCase):
    def test_the_check_of_the_hidden_tests_on_the_base_runs_in_a_copy_without_the_excluded_paths(self):
        probe = 'test ! -e reports && test ! -e single.dat && test ! -e docs/generated && test -f docs/RULES.md && python3 -m compileall -q tests'
        toml = TASK_TOML.replace('tests_compile = "python3 -m compileall -q tests"', f'tests_compile = "{probe}"')
        self.assertIn(probe, toml)
        for mode in (None, 'slot'):
            s = tm.MScene(self, toml=toml, files=TASK_FILES)
            if mode:
                s.env['PANGOLOOP_TREES'] = mode
            material = os.path.join(s.home, 'material')
            os.makedirs(material)
            with open(os.path.join(material, 'test_hidden.py'), 'w') as handle:
                handle.write(tm.hidden_test(tm.TOK, "self.assertEqual(tokenize('a, b'), ['a', 'b'])"))
            done = s.task('seal', s.task_file, '--from', material, '--no-baseline')   # `--from`: the check on a copy of the base (check_on_base)
            self.assertEqual(done.returncode, 0, (mode, done.stdout + done.stderr))


class TaskMerge(unittest.TestCase):
    def test_the_task_branch_and_the_merge_commit_keep_the_excluded_paths_and_land_leaves_them_alone(self):
        s = tm.MScene(self, toml=TASK_TOML, files=TASK_FILES)
        s.good(s.seal())
        s.script(s.work_script())
        s.good(s.task('run', s.task_file))
        tip = s.git('rev-parse', 'task/tokenizer-fix-r1')
        for path in TASK_FILES:
            self.assertEqual(s.git('rev-parse', f'{tip}:{path}'), s.git('rev-parse', f'{s.base}:{path}'), path)
        names = s.git('diff', '--name-only', s.base, tip).split()
        self.assertFalse([name for name in names if name.startswith(('reports', 'docs/generated')) or name == 'single.dat'], names)
        before = {path: open(os.path.join(s.folder, path)).read() for path in TASK_FILES}
        s.good(s.task('merge', s.task_file))
        self.assertEqual(s.git('diff', '--name-only', s.base, 'main').split(), names, 'the merge commit holds the work only')
        for path in TASK_FILES:
            self.assertEqual(open(os.path.join(s.folder, path)).read(), before[path], f'{path} in the owner\'s checkout')
        self.assertEqual(s.git('status', '--porcelain', '--untracked-files=all'), '')
        self.assertNotIn('extensions', open(os.path.join(s.folder, '.git', 'config')).read())


class MainMovedInsideTheExcludedFolder(unittest.TestCase):
    """Between `task run` and `task merge` main gains a commit that changes one file of an excluded folder and adds another there."""

    def scene(self, trees):
        s = tm.MScene(self, toml=TASK_TOML, files=TASK_FILES)
        if trees:
            s.env['PANGOLOOP_TREES'] = trees
        return s

    def move_main(self, s):
        for path, text in (('reports/r1.txt', 'changed on main\n'), ('reports/added/new.txt', 'added on main\n'), ('docs/generated/g.txt', 'generated, changed\n')):
            full = os.path.join(s.folder, path)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, 'w') as handle:
                handle.write(text)
        s.git('add', '-A')
        s.git('commit', '-qm', 'main changes and adds files in the excluded folder')
        return s.git('rev-parse', 'HEAD')

    def check(self, trees):
        s = self.scene(trees)
        s.good(s.seal())
        s.script(s.work_script())
        s.good(s.task('run', s.task_file))
        moved = self.move_main(s)
        asked = len(s.calls())
        merged = s.task('merge', s.task_file)
        self.assertEqual(merged.returncode, 0, merged.stdout + merged.stderr)
        self.assertEqual(len(s.calls()), asked, 'no worker was asked: the merge needed no conflict request')
        self.assertNotIn('conflict', merged.stdout.lower().replace('no conflict', '').replace('without a conflict', ''), merged.stdout)
        self.assertEqual(s.git('rev-parse', 'main~1'), moved, 'the merge commit stands on the moved main')
        work = s.git('diff', '--name-only', moved, 'main').split()
        self.assertTrue(work and not [name for name in work if name.startswith(('reports', 'docs/generated')) or name == 'single.dat'], work)
        self.assertEqual(s.git('show', 'main:reports/r1.txt'), 'changed on main')
        self.assertEqual(s.git('show', 'main:reports/added/new.txt'), 'added on main')
        self.assertEqual(s.git('show', 'main:docs/generated/g.txt'), 'generated, changed')
        self.assertEqual(s.git('show', 'main:single.dat'), 'single')
        for path, text in (('reports/r1.txt', 'changed on main\n'), ('reports/added/new.txt', 'added on main\n'), ('reports/r2.txt', 'two\n')):
            with open(os.path.join(s.folder, path)) as handle:
                self.assertEqual(handle.read(), text, f'{path} in the owner\'s checkout')
        self.assertEqual(s.git('status', '--porcelain', '--untracked-files=all'), '')
        self.assertNotIn('extensions', open(os.path.join(s.folder, '.git', 'config')).read())
        return s

    def test_the_merge_in_run_mode(self):
        self.check(None)

    def test_the_merge_in_slot_mode_leaves_the_kept_trees_sparse(self):
        s = self.check('slot')
        trees = slottrees.all_trees(s.runs, 0)
        self.assertTrue(trees, 'the slot keeps trees')
        for tree in trees:
            self.assertFalse(os.path.exists(os.path.join(tree, 'reports')), tree)
            self.assertFalse(os.path.exists(os.path.join(tree, 'single.dat')), tree)
            self.assertFalse(os.path.exists(os.path.join(tree, 'docs', 'generated')), tree)
            self.assertTrue(os.path.exists(os.path.join(tree, 'docs', 'RULES.md')), tree)


class ExperimentReportFolder(unittest.TestCase):
    """The engine puts an experiment task's report in `<[tasks] reports>/<id>/` and into its work node's write scope: a folder that
    `trees_exclude` leaves out is refused when the task is checked or submitted, not when its run is to start."""

    def refused(self, s, path):
        for done in (s.task('check', path), s.pangoloop('queue', 'submit', path)):
            out = done.stdout + done.stderr
            self.assertNotEqual(done.returncode, 0, out)
            self.assertIn('task search-speed: the report folder `reports/search-speed/` of this experiment lies in `reports`, which [paths] trees_exclude', out)
            self.assertIn("puts the report of an experiment task in `<reports>/<task id>/` and adds that folder to the work node's write scope", out)
            self.assertIn('Name another folder with `reports = "..."` under `[tasks]` in pangoloop.toml, or take `reports` out of `trees_exclude`', out)
        return out

    def test_the_default_folder_in_an_excluded_path_is_refused_at_check_and_at_submit(self):
        s = ts.Scene(self, toml=TASK_TOML, files=TASK_FILES)
        out = self.refused(s, s.write_task('exp.md', ts.EXPERIMENT))
        print('REPORT FOLDER SENTENCE:', ' '.join(out.split())[:420])

    def test_another_folder_is_accepted_and_the_plan_and_the_report_check_use_it(self):
        toml = TASK_TOML.replace('hidden_command =', 'reports = "notes/out"\nhidden_command =')
        s = ts.Scene(self, toml=toml, files=TASK_FILES)
        path = s.write_task('exp.md', ts.EXPERIMENT)
        self.assertEqual(s.task('check', path).returncode, 0)
        done = s.task('plan', path)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn('write_scope: src/index/search/, notes/out/search-speed/', done.stdout)
        self.assertIn('test -f notes/out/search-speed/REPORT.md', done.stdout)
        self.assertNotIn('reports/search-speed', done.stdout)
        self.assertIn('tasks.reports', s.pangoloop('config').stdout)
        submitted = s.pangoloop('queue', 'submit', path)
        self.assertEqual(submitted.returncode, 0, submitted.stdout + submitted.stderr)

    def test_a_project_without_trees_exclude_is_unchanged(self):
        s = ts.Scene(self, toml=ts.TOML)
        path = s.write_task('exp.md', ts.EXPERIMENT)
        self.assertEqual(s.task('check', path).returncode, 0)
        done = s.task('plan', path)
        self.assertIn('reports/search-speed/REPORT.md', done.stdout)
        self.assertNotIn('tasks.reports', s.pangoloop('config').stdout, 'the default is not printed as a setting')

    def test_a_project_with_no_experiment_is_not_stopped_by_an_excluded_default(self):
        s = ts.Scene(self, toml=TASK_TOML, files=TASK_FILES)
        self.assertEqual(s.task('check', s.task_file).returncode, 0, 'a code task, `reports` is in trees_exclude')
        self.assertEqual(s.pangoloop('config').returncode, 0)

    def test_the_setting_is_validated(self):
        for value, said in (('"../x"', "tasks.reports '../x' must be a folder inside the repository"),
                            ('"/abs"', 'must be a folder inside the repository'), ('""', 'tasks.reports must be a folder'),
                            ('"tests/hidden/r"', 'lies inside tasks.hidden_tests')):
            s = ts.Scene(self, toml=ts.TOML.replace('hidden_command =', f'reports = {value}\nhidden_command ='))
            done = s.pangoloop('config')
            self.assertEqual(done.returncode, 2, (value, done.stdout + done.stderr))
            self.assertIn(said, done.stdout + done.stderr)


if __name__ == '__main__':
    unittest.main()
