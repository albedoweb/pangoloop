"""A command started from inside a tree the engine made for a project (a run's workspace, a node's tree, a check tree, in either mode of
`[paths] trees`) works for that project, not for the tree (December 4, 2026).

Such a tree is a linked worktree of the project and holds the project's own committed `pangoloop.toml`, so the search from the
current folder upward stopped there and took the tree for the project: `sealed list` and `sealed run` derived the store's key from
the tree's folder and found nothing. A worktree somebody made by hand is no such tree: it stays its own project. `PANGOLOOP_PROJECT`
and `--project` still win over all of it. A worker session stays refused for `sealed`."""
import json
import os
import subprocess
import sys
import unittest
from unittest import mock

import helpers
import project_helpers as ph
import support
from pangoloop import project


def setUpModule():
    support.quiet_resource_warnings()


COMMANDS = (('status', '--json'), ('requests', 'list', '--all'), ('queue', 'status', '--json'), ('report', 'r1'),
            ('status', 'r1', '--json'), ('requests', 'list', 'r1'), ('cleanup', 'r1'), ('task', 'templates'), ('sealed', 'list'))


class Scene:
    """A project (a repository with a committed pangoloop.toml), a home folder of its own, a run `r1` in its runs folder, a sealed key,
    and trees made where the engine makes them."""

    def __init__(self, test, mode):
        self.test = test
        self.mode = mode
        base = support.temp_dir(test)
        self.home = os.path.join(base, 'home')
        os.makedirs(self.home)
        toml = '[paths]\ntrees = "slot"\n' if mode == 'slot' else '# a project\n'
        self.root = helpers.make_repo(base, 'proj', {'base.txt': 'base\n', 'pangoloop.toml': toml, '.gitignore': '.pangoloop/\n'})
        self.runs = os.path.join(self.root, '.pangoloop', 'runs')
        os.makedirs(self.runs)
        support.make_run(self.runs, 'r1')
        self.trees = {}
        places = {'slot': {'workspace': ('.slots', '1', 'trees', 'root'), 'node': ('.slots', '1', 'trees', 'n', 'build'),
                           'check': ('.slots', '1', 'trees', 'check')},
                  'run': {'workspace': ('r1', 'root'), 'node': ('r1', 'wt', 'build'), 'check': ('r1', 'check')}}[mode]
        for name, parts in places.items():
            path = os.path.join(self.runs, *parts)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            helpers.vcs(self.root, 'worktree', 'add', '-q', '--detach', path, 'HEAD')
            self.trees[name] = os.path.realpath(path)
        self.key_folder = os.path.join(base, 'keyfiles')
        os.makedirs(self.key_folder)
        with open(os.path.join(self.key_folder, 'hidden.txt'), 'w') as handle:
            handle.write('x\n')
        self.by_hand = os.path.join(base, 'by-hand')   # a worktree of the user's own: no tree of the engine
        helpers.vcs(self.root, 'worktree', 'add', '-q', '--detach', self.by_hand, 'HEAD')
        self.by_hand = os.path.realpath(self.by_hand)
        self.put_key()

    def env(self, **extra):
        env = ph.environment(HOME=self.home)
        env.pop('PANGOLOOP_PROJECT', None)
        env.update(extra)
        return env

    def run(self, cwd, *args, **extra):
        # r1 has no lock, so `status` calls it running only while its folder is younger than status.RECENT_SECONDS; a slow machine
        # would see it stop between two rounds of commands. Each command starts with the folder's time set to now.
        os.utime(os.path.join(self.runs, 'r1'))
        done = subprocess.run([sys.executable, '-m', 'pangoloop', *args], cwd=cwd, env=self.env(**extra), capture_output=True,
                              text=True, timeout=120)
        return done.returncode, done.stdout, done.stderr

    def put_key(self):
        code, out, err = self.run(self.root, 'sealed', 'put', 'k1', self.key_folder)
        self.test.assertEqual(code, 0, err)


class InsideTrees(unittest.TestCase):
    def check_mode(self, mode):
        s = Scene(self, mode)
        reference = {}
        for args in COMMANDS:
            code, out, err = s.run(s.root, *args)
            self.assertIn(code, (0, 2, 3), (args, err))   # `cleanup` of a run with no state file says so, with 2
            reference[args] = (code, out)
        self.assertIn('k1', reference[('sealed', 'list')][1], 'the key is found from the project itself')
        for name, tree in s.trees.items():
            self.assertTrue(os.path.isfile(os.path.join(tree, 'pangoloop.toml')), 'a tree holds its own pangoloop.toml')
            for args in COMMANDS:
                code, out, err = s.run(tree, *args)
                self.assertEqual((code, out), reference[args], f'{args} from the {name} tree of mode {mode}: {err}')
        return s

    def test_every_command_from_inside_a_tree_of_the_run_mode(self):
        self.check_mode('run')

    def test_every_command_from_inside_a_tree_of_the_slot_mode(self):
        self.check_mode('slot')

    def test_a_subfolder_of_a_tree_too(self):
        s = Scene(self, 'slot')
        os.makedirs(os.path.join(s.trees['node'], 'src', 'deep'))
        code, out, err = s.run(os.path.join(s.trees['node'], 'src', 'deep'), 'sealed', 'list')
        self.assertEqual(code, 0, err)
        self.assertIn('k1', out)

    def test_sealed_run_from_inside_a_tree_finds_the_key(self):
        for mode in ('run', 'slot'):
            s = Scene(self, mode)
            code, out, err = s.run(s.trees['workspace'], 'sealed', 'run', 'k1', '--', 'true')
            self.assertEqual(code, 0, (mode, out, err))
            self.assertNotIn('there is no key', err)

    def test_the_project_variable_and_the_option_still_win(self):
        s = Scene(self, 'run')
        code, out, err = s.run(s.trees['workspace'], 'sealed', 'list', PANGOLOOP_PROJECT=s.trees['workspace'])
        self.assertEqual(code, 0, err)
        self.assertNotIn('k1', out, 'the variable names the tree itself: that is what was asked for')
        code, out, err = s.run(s.trees['workspace'], 'sealed', '--project', s.root, 'list')
        self.assertIn('k1', out)

    def test_a_worktree_made_by_hand_is_its_own_project(self):
        s = Scene(self, 'run')
        self.assertEqual(os.path.realpath(project.find(s.by_hand)), s.by_hand)
        code, out, err = s.run(s.by_hand, 'sealed', 'list')
        self.assertNotIn('k1', out)

    def test_find_names_the_owner_of_every_kind_of_tree(self):
        for mode in ('run', 'slot'):
            s = Scene(self, mode)
            for name, tree in s.trees.items():
                self.assertEqual(project.find(tree), os.path.realpath(s.root), (mode, name))
                self.assertEqual(project.find(os.path.join(tree, '.')), os.path.realpath(s.root))
            self.assertEqual(project.find(s.root), os.path.realpath(s.root))

    def test_the_check_tree_of_the_sealed_store_belongs_to_the_project(self):
        s = Scene(self, 'slot')
        work = os.path.join(s.home, '.pangoloop', 'sealed')
        stores = [os.path.join(work, name) for name in os.listdir(work)]
        self.assertEqual(len(stores), 1)
        tree = os.path.join(stores[0], '.work', 'slot-1')
        os.makedirs(os.path.dirname(tree), exist_ok=True)
        helpers.vcs(s.root, 'worktree', 'add', '-q', '--detach', tree, 'HEAD')
        with mock.patch.dict(os.environ, {'HOME': s.home}):
            self.assertEqual(project.find(tree), os.path.realpath(s.root))

    def test_a_worker_session_stays_refused(self):
        s = Scene(self, 'slot')
        for place in (s.trees['workspace'], s.trees['node']):
            code, out, err = s.run(place, 'sealed', 'list', PANGOLOOP_WORKER='01-build')
            self.assertEqual(code, 2)
            self.assertIn('never by a worker', err)
            self.assertNotIn('k1', out)


if __name__ == '__main__':
    unittest.main()
