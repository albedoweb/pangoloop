"""Trees that keep their place (December 4, 2026): `[paths] trees = "slot"`. A run's workspace and node worktrees stand under
`<runs>/.slots/<N>/trees/` and are re-pointed in place for each run, so that a compiled project's builds stay warm; a run that does
not end verified keeps its slot (it is PARKED) until `resume` or `cleanup --workspace`.

The engine runs in processes of its own (tests/resume_driver.py, the model replaced by a stub). The "build" stand-in is a script
node that counts its calls in an ignored folder of its own tree: the count only grows when the tree is the one the last run used."""
import json
import os
import shutil
import signal
import subprocess
import sys
import time
import types
import unittest
from unittest import mock

import helpers
import support
import test_isolated_runs as iso
from pangoloop import config, projectenv, resume, slots, slottrees

BUILD = ('run `mkdir -p out; n=$(cat out/count 2>/dev/null || echo 0); echo $((n+1)) > out/count; '
         'test -f out/object || cp base.txt out/object`')


def setUpModule():
    support.quiet_resource_warnings()


def build_nodes():
    return (helpers.script_node('build', BUILD), helpers.node_text('a', deps='build', write_scope='a.txt'))


class SlotScene(iso.Scene):
    def __init__(self, test, *nodes, trees='slot', **kw):
        super().__init__(test, *(nodes or build_nodes()), files={'base.txt': 'base\n', '.gitignore': 'out/\n'}, **kw)
        self.trees = trees

    def environment(self, name, **extra):
        if self.trees:
            extra.setdefault('PANGOLOOP_TREES', self.trees)
        return super().environment(name, **extra)

    def slot_folder(self, number=0):
        return os.path.join(os.path.realpath(self.runs), '.slots', str(number))

    def claim(self, number=0):
        return slots.read_claim(os.path.realpath(self.runs), number)

    def tree(self, *parts, number=0):
        return os.path.join(self.slot_folder(number), 'trees', *parts)

    def count(self, number=0):
        with open(self.tree('n', 'build', 'out', 'count', number=number)) as handle:
            return int(handle.read())

    def head_of(self, path):
        return helpers.vcs(path, 'rev-parse', '--abbrev-ref', 'HEAD').strip()


class Places(unittest.TestCase):
    def test_the_default_is_the_run_folder_and_writes_no_slot_state(self):
        s = SlotScene(self, trees=None)
        code, output = s.run('d1')
        self.assertEqual(code, 0, output)
        state = s.state('d1')
        self.assertEqual(state['workspace'], os.path.join(os.path.realpath(s.runs), 'd1', 'root'))
        for key in ('trees', 'trees_released', 'trees_note'):
            self.assertNotIn(key, state, 'the default writes the files it always wrote')
        self.assertFalse(os.path.exists(s.tree()), 'no tree is made under the slot')
        self.assertIsNone(s.claim())
        self.assertTrue(os.path.isdir(os.path.join(s.folder('d1'), 'root')))

    def test_the_setting_is_validated_and_the_variable_wins(self):
        with mock.patch.dict(os.environ, {'PANGOLOOP_TREES': 'sideways'}):
            with self.assertRaises(SystemExit) as caught:
                config.load()
        self.assertIn('paths.trees', str(caught.exception))
        with mock.patch.dict(os.environ, {'PANGOLOOP_TREES': 'slot'}):
            self.assertEqual(config.load().paths['trees'], 'slot')
            self.assertEqual(slottrees.mode(None), 'slot')
        with mock.patch.dict(os.environ, {'PANGOLOOP_TREES': ''}):
            self.assertEqual(slottrees.mode(None), 'run')

    def test_node_ids_become_safe_path_parts_that_never_meet(self):
        self.assertEqual(slottrees.tree_name('build-1.x'), 'build-1.x')
        odd = [slottrees.tree_name(name) for name in ('a/b', 'a_b', '..', 'x.lock', 'a b')]
        self.assertEqual(len(set(odd)), len(odd))
        for part in odd:
            self.assertNotIn('/', part)
            self.assertNotIn(part, ('.', '..'))
            self.assertFalse(part.endswith('.lock'))


class Sequence(unittest.TestCase):
    def test_two_runs_one_after_the_other_build_warm_in_the_same_place(self):
        s = SlotScene(self)
        before = s.project_facts()
        code, output = s.run('r1')
        self.assertEqual(code, 0, output)
        workspace = s.state('r1')['workspace']
        self.assertEqual(workspace, s.tree('root'))
        self.assertEqual(s.count(), 1)
        stamp = os.stat(os.path.join(workspace, 'base.txt')).st_mtime_ns
        object_stamp = os.stat(s.tree('n', 'build', 'out', 'object')).st_mtime_ns
        state = s.state('r1')
        self.assertTrue(state['trees_released'])
        self.assertIn('given back to slot 0', state['trees_note'])
        self.assertIsNone(s.claim(), 'a verified run gives the claim back')
        self.assertEqual(s.head_of(workspace), 'HEAD', 'the workspace is detached in place')
        self.assertEqual(s.head_of(s.tree('n', 'build')), 'HEAD')
        time.sleep(0.05)
        code, output = s.run('r2')
        self.assertEqual(code, 0, output)
        self.assertEqual(s.state('r2')['workspace'], workspace, 'the same absolute path')
        self.assertEqual(s.count(), 2, 'the second run found the first one\'s build output')
        self.assertEqual(os.stat(os.path.join(workspace, 'base.txt')).st_mtime_ns, stamp, 'unchanged files keep their times')
        self.assertEqual(os.stat(s.tree('n', 'build', 'out', 'object')).st_mtime_ns, object_stamp)
        self.assertEqual(s.result('r2')['verdict'], 'verified')
        self.assertEqual(s.result_tree('r1'), s.result_tree('r2'))
        self.assertEqual(s.project_facts(), before, 'the project folder is untouched')
        self.assertIn('re-pointed in place', output)
        s.assert_no_broken_worktree()

    def test_a_damaged_tree_is_made_again(self):
        s = SlotScene(self)
        self.assertEqual(s.run('g1')[0], 0)
        os.remove(os.path.join(s.tree('root'), '.git'))
        code, output = s.run('g2')
        self.assertEqual(code, 0, output)
        self.assertEqual(s.result('g2')['verdict'], 'verified')
        self.assertEqual(s.head_of(s.tree('root')), 'HEAD')
        s.assert_no_broken_worktree()

    def test_the_whole_trees_folder_of_a_slot_deleted_by_hand_is_made_again(self):
        s = SlotScene(self)
        self.assertEqual(s.run('w1')[0], 0)
        shutil.rmtree(s.tree())
        code, output = s.run('w2')
        self.assertEqual(code, 0, output)
        self.assertEqual(s.result('w2')['verdict'], 'verified')
        self.assertEqual(s.count(), 1, 'a cold build: the old build output went with the folder')
        self.assertEqual(s.head_of(s.tree('root')), 'HEAD')
        self.assertEqual(s.head_of(s.tree('n', 'build')), 'HEAD')
        s.assert_no_broken_worktree()
        code, output = s.run('w3')
        self.assertEqual(code, 0, output)
        self.assertEqual(s.count(), 2, 'warm again')

    def test_land_works_without_the_workspace_of_a_run_that_gave_its_trees_back(self):
        s = SlotScene(self)
        self.assertEqual(s.run('l1')[0], 0)
        code, output = s.command('land', 'l1')
        self.assertEqual(code, 0, output)
        self.assertEqual(s.git('status', '--porcelain', '--untracked-files=all').splitlines(), ['?? a.txt'])
        self.assertTrue(os.path.isdir(s.tree('root')), 'the tree stays with the slot')
        self.assertTrue(s.state('l1')['landed'])


class Together(unittest.TestCase):
    def test_two_runs_at_once_have_trees_of_their_own(self):
        s = SlotScene(self)
        slow = s.behave('t1', a=['delay:3'])
        first = s.start('t1', env=slow)
        s.wait_for(os.path.join(s.slot_folder(0), 'claim.json'))
        second = s.start('t2')
        for process in (first, second):
            code, output = s.finish(process)
            self.assertEqual(code, 0, output)
        self.assertEqual(s.state('t1')['workspace'], s.tree('root', number=0))
        self.assertEqual(s.state('t2')['workspace'], s.tree('root', number=1))
        self.assertEqual((s.count(0), s.count(1)), (1, 1))
        self.assertEqual(s.result_tree('t1'), s.result_tree('t2'))
        s.assert_no_broken_worktree()


class Parking(unittest.TestCase):
    def failed(self, s, name='p1', behavior=None):
        env = s.behave(name, **(behavior or {'a': ['fail']}))
        code, output = s.run(name, env=env)
        self.assertNotEqual(s.result(name)['verdict'], 'verified', output)
        return code, output

    def test_a_run_that_did_not_end_verified_keeps_its_slot_and_the_next_run_goes_elsewhere(self):
        s = SlotScene(self)
        self.failed(s)
        self.assertEqual(s.claim()['run'], 'p1')
        self.assertFalse(s.state('p1').get('trees_released'))
        self.assertEqual(s.head_of(s.tree('root')), 'pangoloop/p1/result', 'the tree is left as it was')
        code, output = s.run('p2')
        self.assertEqual(code, 0, output)
        self.assertEqual(s.state('p2')['slot'], 1)
        self.assertEqual(s.state('p2')['workspace'], s.tree('root', number=1))
        self.assertEqual(s.claim()['run'], 'p1', 'the parked slot is still the first run\'s')

    def test_resume_takes_its_own_slot_again(self):
        s = SlotScene(self)
        process = s.start('p1', env=s.behave('p1', a=['sleep']))
        s.wait_for(os.path.join(s.stub('p1'), 'a.started'))
        self.assertEqual(s.command('stop', 'p1')[0], 0)
        s.finish(process)
        self.assertEqual(s.claim()['run'], 'p1')
        self.assertEqual(s.run('p2')[0], 0)   # takes slot 1: slot 0 is parked
        self.assertEqual(s.state('p2')['slot'], 1)
        code, output = s.run('p1', '--resume')
        self.assertEqual(code, 0, output)
        self.assertEqual(s.state('p1')['slot'], 0)
        self.assertEqual(s.result('p1')['verdict'], 'verified')
        self.assertIsNone(s.claim(), 'its trees were given back at the verified end')
        self.assertTrue(s.state('p1')['trees_released'])

    def test_resume_is_refused_with_a_sentence_when_a_live_process_holds_the_slot(self):
        s = SlotScene(self)
        self.failed(s)
        held = slots.try_lock(os.path.join(slots.folder_of(os.path.realpath(s.runs)), 'slot-0'))
        self.assertIsNotNone(held)
        try:
            code, output = s.run('p1', '--resume')
        finally:
            held.close()
        self.assertNotEqual(code, 0)
        self.assertIn('slot 0 is held by a live process', output)
        self.assertEqual(s.claim()['run'], 'p1', 'nothing was touched')

    def test_cleanup_workspace_frees_the_slot_and_keeps_the_trees_in_place(self):
        s = SlotScene(self)
        self.failed(s)
        code, output = s.command('cleanup', 'p1', '--workspace')
        self.assertEqual(code, 0, output)
        self.assertIn('detached and cleaned in place, not deleted', output)
        self.assertNotIn('no children recorded', output, 'with --workspace the sentence is left out')
        self.assertIsNone(s.claim())
        self.assertTrue(os.path.isdir(s.tree('root')))
        self.assertTrue(os.path.isdir(s.tree('n', 'build', 'out')), 'ignored build output stays')
        self.assertEqual(s.head_of(s.tree('root')), 'HEAD')
        self.assertTrue(s.state('p1')['trees_released'])
        code, output = s.run('p2')
        self.assertEqual(code, 0, output)
        self.assertEqual(s.state('p2')['slot'], 0)
        self.assertEqual(s.count(), 2, 'warm after the cleanup too')
        code, output = s.run('p1', '--resume')
        self.assertNotEqual(code, 0)
        self.assertIn('given back to slot 0', output)

    def test_stop_leaves_the_slot_parked(self):
        s = SlotScene(self)
        process = s.start('p1', env=s.behave('p1', a=['sleep']))
        s.wait_for(os.path.join(s.stub('p1'), 'a.started'))
        code, output = s.command('stop', 'p1')
        self.assertEqual(code, 0, output)
        s.finish(process)
        self.assertEqual(s.claim()['run'], 'p1')
        self.assertEqual([item['run'] for item in slots.parked_slots(os.path.realpath(s.runs)) if not item['held']], ['p1'])

    def test_a_slot_whose_run_folder_is_gone_is_taken_and_the_claim_dropped_with_a_line(self):
        s = SlotScene(self)
        self.failed(s)
        import shutil
        shutil.rmtree(s.folder('p1'))
        code, output = s.run('p2')
        self.assertEqual(code, 0, output)
        self.assertEqual(s.state('p2')['slot'], 0)
        self.assertIn("slot 0: the claim of the run p1 is dropped, its run folder is gone", output)
        s.assert_no_broken_worktree()

    def test_a_killed_engine_leaves_the_slot_parked(self):
        s = SlotScene(self)
        process = s.start('k1', env=s.behave('k1', a=['sleep']))
        s.wait_for(os.path.join(s.stub('k1'), 'a.started'))
        os.killpg(process.pid, signal.SIGKILL)
        process.wait()
        self.assertEqual(s.claim()['run'], 'k1')
        code, output = s.run('k2')
        self.assertEqual(code, 0, output)
        self.assertEqual(s.state('k2')['slot'], 1)


HIDE = ('run `mkdir -p tests/hidden; echo secret > tests/hidden/x.txt`')


class HiddenScene(SlotScene):
    """A project whose `[tasks] hidden_tests` folder is IGNORED by git; a script node writes a file there, as a worker's hidden test."""

    def __init__(self, test, *nodes, **kw):
        nodes = nodes or (helpers.script_node('hide', HIDE), helpers.node_text('a', deps='hide', write_scope='a.txt'))
        super().__init__(test, *nodes, **kw)
        for name, text in (('.gitignore', 'out/\ntests/hidden/\n'), ('pangoloop.toml', '[tasks]\nhidden_tests = "tests/hidden"\n')):
            with open(os.path.join(self.repo, name), 'w') as handle:
                handle.write(text)
        helpers.vcs(self.repo, 'add', '-A')
        helpers.vcs(self.repo, 'commit', '-q', '-m', 'hidden folder ignored')

    def holders(self, number=0):
        """The trees of the slot that hold a hidden folder."""
        return [tree for tree in slottrees.all_trees(os.path.realpath(self.runs), number)
                if os.path.exists(os.path.join(tree, 'tests', 'hidden'))]


class HiddenTests(unittest.TestCase):
    def test_a_verified_run_leaves_no_hidden_folder_in_any_tree(self):
        s = HiddenScene(self)
        code, output = s.run('h1')
        self.assertEqual(code, 0, output)
        self.assertEqual(s.holders(), [])

    def test_a_failed_run_keeps_them_while_parked_and_cleanup_takes_them_out_of_every_tree(self):
        s = HiddenScene(self)
        s.run('h1', env=s.behave('h1', a=['fail']))
        self.assertIsNotNone(s.claim())
        self.assertTrue(s.holders(), 'while the run is parked its trees are as it left them')
        code, output = s.command('cleanup', 'h1', '--workspace')
        self.assertEqual(code, 0, output)
        self.assertEqual(s.holders(), [])
        code, output = s.run('h2')
        self.assertEqual(code, 0, output)
        self.assertEqual(s.state('h2')['slot'], 0)
        self.assertEqual(s.holders(), [])

    def test_a_killed_engine_then_cleanup_then_the_next_run(self):
        s = HiddenScene(self)
        process = s.start('h1', env=s.behave('h1', a=['sleep']))
        s.wait_for(os.path.join(s.stub('h1'), 'a.started'))
        os.killpg(process.pid, signal.SIGKILL)
        process.wait()
        self.assertTrue(s.holders())
        self.assertEqual(s.command('cleanup', 'h1', '--workspace')[0], 0)
        self.assertEqual(s.holders(), [])
        self.assertEqual(s.run('h2')[0], 0)
        self.assertEqual(s.holders(), [])

    def test_a_run_that_takes_a_slot_whose_claim_was_lost_finds_no_hidden_folder_in_any_tree(self):
        s = HiddenScene(self)
        s.run('h1', env=s.behave('h1', a=['fail']))
        self.assertTrue(s.holders())
        os.remove(os.path.join(s.slot_folder(), 'claim.json'))   # a person removed the marker; the trees are still there
        code, output = s.run('h2', env=s.behave('h2', hide=['ok']))
        self.assertEqual(code, 0, output)
        self.assertEqual(s.holders(), [])

    def test_the_rule_takes_a_tracked_folder_only_when_a_tree_is_put_away(self):
        home = support.temp_dir(self)
        tree = helpers.make_repo(home, files={'base.txt': 'b\n', 'tests/hidden/t.txt': 'tracked\n'})
        slottrees.remove_hidden(tree, 'tests/hidden', tracked=False)
        self.assertTrue(os.path.exists(os.path.join(tree, 'tests', 'hidden', 't.txt')), 'what git tracks came from the base')
        slottrees.remove_hidden(tree, 'tests/hidden', tracked=True)
        self.assertFalse(os.path.exists(os.path.join(tree, 'tests', 'hidden')))
        self.assertIsNone(slottrees.hidden_folder(None))
        self.assertEqual(slottrees.hidden_folder(tree), None)


class EnvPlaces(unittest.TestCase):
    """`{cwd}` and `{tree}` of `[env]`: a command or worker sees the folder it starts in and a short name of its tree."""
    TABLE = '[env]\nCWD_IS = "{cwd}"\nTREE_IS = "{tree}"\n'
    NODES = (helpers.script_node('build', 'run `echo "$CWD_IS $TREE_IS" > "$PANGOLOOP_RUN_DIR/build.env"`'),
             helpers.node_text('acc', role='acceptance', deps='build', write_scope='nothing',
                               VERIFY='`echo "$CWD_IS $TREE_IS" > "$PANGOLOOP_RUN_DIR/acc.env"`'))

    def scene(self, mode):
        s = SlotScene(self, *self.NODES, trees=mode)
        config_file = os.path.join(s.home, 'routes.toml')
        with open(os.path.join(support.ROOT, 'tests', 'fixtures', 'routes-hermes.toml')) as handle:
            text = handle.read()
        with open(config_file, 'w') as handle:
            handle.write(text + '\n' + self.TABLE)
        s.config_file = config_file
        return s

    def seen(self, s, name, node):
        with open(os.path.join(s.folder(name), node + '.env')) as handle:
            where, tree = handle.read().split()
        return os.path.realpath(where), tree

    def test_a_node_tree_and_the_root_in_a_slot(self):
        s = self.scene('slot')
        code, output = s.run('e1', env={'PANGOLOOP_CONFIG': s.config_file})
        self.assertEqual(code, 0, output)
        self.assertEqual(self.seen(s, 'e1', 'build'), (os.path.realpath(s.tree('n', 'build')), 'build'))
        self.assertEqual(self.seen(s, 'e1', 'acc'), (os.path.realpath(s.tree('root')), 'root'))

    def test_a_node_tree_and_the_root_in_a_runs_own_folder(self):
        s = self.scene(None)
        code, output = s.run('e1', env={'PANGOLOOP_CONFIG': s.config_file})
        self.assertEqual(code, 0, output)
        run_folder = os.path.realpath(s.folder('e1'))
        self.assertEqual(self.seen(s, 'e1', 'build'), (os.path.join(run_folder, 'wt', 'build'), 'build'))
        self.assertEqual(self.seen(s, 'e1', 'acc'), (os.path.join(run_folder, 'root'), 'root'))

    def test_the_check_tree_in_both_modes_and_a_value_that_names_neither_is_as_it_was(self):
        home = support.temp_dir(self)
        repo = helpers.make_repo(home)
        base = helpers.vcs(repo, 'rev-parse', 'HEAD').strip()
        runs = os.path.join(home, 'runs')
        cfg = types.SimpleNamespace(env={'CWD_IS': '{cwd}', 'TREE_IS': '{tree}', 'PLAIN': 'p-{slot}'})
        for mode in ('slot', 'run'):
            with mock.patch.dict(os.environ, {'PANGOLOOP_TREES': mode}):
                with projectenv.outside(repo, cfg, 'baseline-x', base, runs, tree=True) as outside:
                    self.assertEqual(outside.env['CWD_IS'], outside.copy, mode)
                    self.assertEqual(outside.env['TREE_IS'], 'check', mode)
                    self.assertEqual(outside.env['PLAIN'], 'p-0')

    def test_tree_label_and_the_early_check_of_the_table(self):
        self.assertEqual(projectenv.tree_label('/w/root/sub', '/w/root'), 'root')
        self.assertEqual(projectenv.tree_label('/x/.slots/1/trees/n/build', '/x/.slots/1/trees/root'), 'build')
        self.assertEqual(projectenv.tree_label('/x/run/wt/a b', '/x/run/root'), slottrees.tree_name('a b'))
        self.assertEqual(config.expand_env({'A': '{cwd}|{tree}'}, '/p', 'r', '/rd', '/p/w', 0), {'A': '/p/w|root'})
        self.assertEqual(projectenv.entries_naming({'A': '{cwd}', 'B': 'x', 'C': '{tree}'}, 'cwd', 'tree'), {'A': '{cwd}', 'C': '{tree}'})


class Units(unittest.TestCase):
    def test_take_slot_skips_a_parked_slot_and_a_resume_wants_its_own(self):
        home = support.temp_dir(self)
        runs = os.path.join(home, 'runs')
        os.makedirs(os.path.join(runs, 'old'))
        slots.write_claim(runs, 0, 'old')
        number, handle = slots.take_slot(runs, avoid_claimed=True, run='new')
        self.assertEqual(number, 1)
        handle.close()
        number, handle = slots.take_slot(runs)   # the default mode ignores claims
        self.assertEqual(number, 0)
        handle.close()
        number, handle = slots.take_slot(runs, avoid_claimed=True, run='old', only=0)
        self.assertEqual(number, 0)
        with self.assertRaises(slots.SlotBusy):
            slots.take_slot(runs, avoid_claimed=True, run='old', only=0)   # held now
        handle.close()
        with self.assertRaises(slots.SlotBusy):
            slots.take_slot(runs, avoid_claimed=True, run='other', only=0)   # the claim names another run

    def test_parked_slots_lists_a_claim_without_a_live_holder(self):
        home = support.temp_dir(self)
        runs = os.path.join(home, 'runs')
        slots.write_claim(runs, 2, 'r9')
        self.assertEqual([(item['slot'], item['run'], item['held']) for item in slots.parked_slots(runs)], [(2, 'r9', False)])
        from pangoloop import queue
        self.assertEqual(queue.parked_data(types.SimpleNamespace(runs=runs))['parked_slots'][0]['run'], 'r9')
        self.assertEqual(queue.parked_data(types.SimpleNamespace(runs=os.path.join(home, 'none'))), {})
        data = {'dispatcher': {'running': False}, 'queue': 'q', 'paused': False, 'draining': False, 'running': 0, 'max_running': 1,
                'reading': 0, 'max_reading': 1, 'sealing': 0, 'max_sealing': 1, 'merge': 'off', 'asks': [], 'tasks': [],
                'main_branch_fault': None, 'baseline': None, 'parked_slots': queue.parked_data(types.SimpleNamespace(runs=runs))['parked_slots']}
        text = '\n'.join(queue.show_status(data))
        self.assertIn('parked slots', text)
        self.assertIn('slot 2  run r9', text)

    def test_the_check_tree_of_a_stage_stays_where_it_is_and_nothing_placed_stays_in_it(self):
        home = support.temp_dir(self)
        repo = helpers.make_repo(home, files={'base.txt': 'base\n', '.gitignore': 'out/\nsecret.txt\n'})
        runs = os.path.join(home, 'runs')
        base = helpers.vcs(repo, 'rev-parse', 'HEAD').strip()
        cfg = types.SimpleNamespace(env={'WHAT': '{workspace}'})
        with mock.patch.dict(os.environ, {'PANGOLOOP_TREES': 'slot'}):
            with projectenv.outside(repo, cfg, 'baseline-x', base, runs, tree=True) as outside:
                self.assertTrue(outside.tree)
                self.assertEqual(outside.copy, slottrees.check_path(os.path.abspath(runs), 0))
                self.assertEqual(outside.env['WHAT'], outside.copy)
                os.makedirs(os.path.join(outside.copy, 'out'))
                with open(os.path.join(outside.copy, 'out', 'obj'), 'w') as handle:
                    handle.write('built')
                outside.staged.append('secret.txt')
                with open(os.path.join(outside.copy, 'secret.txt'), 'w') as handle:
                    handle.write('hidden')
                with open(os.path.join(outside.copy, 'stray.txt'), 'w') as handle:
                    handle.write('left by a command')
            self.assertTrue(os.path.exists(os.path.join(outside.copy, 'out', 'obj')), 'build output stays')
            self.assertFalse(os.path.exists(os.path.join(outside.copy, 'secret.txt')), 'a placed file never stays, ignored or not')
            self.assertFalse(os.path.exists(os.path.join(outside.copy, 'stray.txt')))
            with projectenv.outside(repo, cfg, 'baseline-x', base, runs, tree=True) as again:
                self.assertEqual(again.copy, outside.copy)
                self.assertTrue(os.path.exists(os.path.join(again.copy, 'out', 'obj')))
        with projectenv.outside(repo, cfg, 'baseline-x', base, runs, tree=True) as plain:   # the default mode: a temporary folder
            self.assertFalse(plain.tree)
            self.assertNotIn('.slots', plain.copy)


class SealedRun(unittest.TestCase):
    def setUp(self):
        self.home = support.temp_dir(self)
        self.repo = helpers.make_repo(self.home, files={'app.txt': 'app\n', '.gitignore': 'out/\nsealed.txt\n',
                                                        'pangoloop.toml': '[env]\nWHICH = "{purpose}"\nWHERE = "{workspace}"\nCWD_IS = "{cwd}"\nTREE_IS = "{tree}"\n'})
        self.store = os.path.join(self.home, 'store')
        self.runs = os.path.join(self.home, 'runs')
        self.env = support.clean_environment(PANGOLOOP_SEALED=self.store, PANGOLOOP_RUNS=self.runs)
        self.env.pop('PANGOLOOP_CONFIG', None)
        source = os.path.join(self.home, 'src')
        os.makedirs(source)
        with open(os.path.join(source, 'sealed.txt'), 'w') as handle:
            handle.write('secret text\n')
        self.cli('sealed', 'put', 'k', source)

    def cli(self, *args, **env):
        done = subprocess.run([sys.executable, '-m', 'pangoloop', *args], capture_output=True, text=True, cwd=self.repo,
                              env=dict(self.env, **env), timeout=60)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr) if args[:2] == ('sealed', 'put') else None
        return done

    def test_slot_mode_keeps_one_tree_and_removes_the_sealed_files_each_time(self):
        probe = 'mkdir -p out; n=$(cat out/count 2>/dev/null || echo 0); echo $((n+1)) > out/count; cat sealed.txt; echo $WHICH $PANGOLOOP_SEALED_RUN'
        first = self.cli('sealed', 'run', 'k', '--', probe, PANGOLOOP_TREES='slot')
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        self.assertIn('secret text', first.stdout)
        self.assertIn('sealed 1', first.stdout, '{purpose} is sealed and PANGOLOOP_SEALED_RUN is 1')
        work = os.path.join(os.path.realpath(self.store), '.work', 'slot-0', 'work')
        self.assertTrue(os.path.isdir(work), 'the tree stays')
        self.assertFalse(os.path.exists(os.path.join(work, 'sealed.txt')), 'the sealed file went before the lock was let go')
        self.assertEqual(os.listdir(os.path.join(os.path.dirname(work))), ['work', 'work'][:0] or ['work'])
        second = self.cli('sealed', 'run', 'k', '--', probe, PANGOLOOP_TREES='slot')
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        with open(os.path.join(work, 'out', 'count')) as handle:
            self.assertEqual(handle.read().strip(), '2', 'the second call built warm')
        self.assertNotIn(self.home, ''.join(os.path.join(root, name) for root, _, names in os.walk(os.path.join(self.repo))
                                          for name in names if name == 'sealed.txt'))

    def test_the_sealed_tree_of_a_slot_deleted_by_hand_is_made_again(self):
        probe = 'mkdir -p out; n=$(cat out/count 2>/dev/null || echo 0); echo $((n+1)) > out/count; echo built'
        self.assertEqual(self.cli('sealed', 'run', 'k', '--', probe, PANGOLOOP_TREES='slot').returncode, 0)
        shutil.rmtree(os.path.join(os.path.realpath(self.store), '.work', 'slot-0'))
        second = self.cli('sealed', 'run', 'k', '--', probe, PANGOLOOP_TREES='slot')
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        self.assertIn('built', second.stdout)
        with open(os.path.join(os.path.realpath(self.store), '.work', 'slot-0', 'work', 'out', 'count')) as handle:
            self.assertEqual(handle.read().strip(), '1', 'cold: the old tree went with the folder')

    def test_cwd_and_tree_name_the_sealed_tree_in_both_modes(self):
        probe = 'echo "$CWD_IS $TREE_IS $(pwd -P)"'
        for mode in ('slot', 'run'):
            done = self.cli('sealed', 'run', 'k', '--', probe, PANGOLOOP_TREES=mode)
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
            where, tree, actual = done.stdout.split()[-3:]
            self.assertEqual(os.path.realpath(where), os.path.realpath(actual), mode)
            self.assertEqual(tree, 'sealed', mode)

    def test_a_killed_call_leaves_nothing_the_next_call_does_not_remove(self):
        run = [sys.executable, '-m', 'pangoloop', 'sealed', 'run', 'k', '--', 'sleep 30']
        child = subprocess.Popen(run, cwd=self.repo, env=dict(self.env, PANGOLOOP_TREES='slot'), stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT, text=True, start_new_session=True)
        work = os.path.join(os.path.realpath(self.store), '.work', 'slot-0', 'work')
        end = time.time() + 30
        while not os.path.exists(os.path.join(work, 'sealed.txt')) and time.time() < end:
            time.sleep(0.05)
        self.assertTrue(os.path.exists(os.path.join(work, 'sealed.txt')))
        os.killpg(child.pid, signal.SIGKILL)
        child.wait()
        done = self.cli('sealed', 'run', 'k', '--', 'test ! -e out/leftover; echo fine', PANGOLOOP_TREES='slot')
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertFalse(os.path.exists(os.path.join(work, 'sealed.txt')))

    def test_the_default_mode_removes_the_tree_and_still_sets_the_variable(self):
        done = self.cli('sealed', 'run', 'k', '--', 'echo $WHICH $PANGOLOOP_SEALED_RUN')
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn('sealed 1', done.stdout)
        left = os.listdir(os.path.join(self.store, '.work'))
        self.assertEqual([name for name in left if os.path.isdir(os.path.join(self.store, '.work', name))], [])


if __name__ == '__main__':
    unittest.main()
