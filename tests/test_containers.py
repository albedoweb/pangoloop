"""`[container]` (pangoloop/containers.py): the project's own commands in a container with limits. A stand-in runtime (tests/container_stub.py)
is copied into a temporary folder and named in `runtime`; the real Docker is never called. The projects are invented toy projects."""
import contextlib
import fcntl
import json
import os
import shutil
import stat
import sys
import threading
import time
import unittest
from unittest import mock

import project_helpers as h
import support
import test_measure
from pangoloop import config, containers, doctor, lifecycle, measure, queue
from pangoloop.runners import hermes

STUB_SOURCE = os.path.join(support.ROOT, 'tests', 'container_stub.py')


def setUpModule():
    support.quiet_resource_warnings()


def make_stub(test) -> tuple[str, str]:
    """(the path of a copy of the stand-in runtime, its state folder)."""
    folder = support.temp_dir(test)
    path = os.path.join(folder, 'fakeruntime')
    with open(STUB_SOURCE) as source, open(path, 'w') as target:
        target.write(f'#!{sys.executable}\n' + source.read())
    os.chmod(path, 0o755)
    return path, os.path.join(folder, 'state')


def calls(state: str) -> list[list[str]]:
    try:
        with open(os.path.join(state, 'log.jsonl')) as handle:
            return [json.loads(line) for line in handle]
    except OSError:
        return []


def containers_left(state: str) -> list[str]:
    return sorted(name for name in os.listdir(state) if os.path.isdir(os.path.join(state, name))) if os.path.isdir(state) else []


def settings_for(runtime: str, **extra) -> dict:
    table = {'runtime': runtime, 'image': 'toy-checks:1'}
    table.update(extra)
    return config.parse_container(table, None)


class Scene(unittest.TestCase):
    """A stand-in runtime, a home folder of its own (the slots are kept under it) and quick polls."""

    def setUp(self):
        self.runtime, self.state = make_stub(self)
        self.home = support.temp_dir(self)
        self.tree = os.path.join(support.temp_dir(self), 'tree')
        os.makedirs(os.path.join(self.tree, 'src'))
        with open(os.path.join(self.tree, 'src', 'a.txt'), 'w') as handle:
            handle.write('alpha\n')
        patches = [mock.patch.dict(os.environ, {'HOME': self.home}), mock.patch.object(containers, 'STATS_SECONDS', 0.05),
                   mock.patch.object(containers, 'SLOT_POLL_SECONDS', 0.05)]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def run_in(self, command, settings=None, env=None, timeout=30, label='run-a', **extra):
        settings = settings or settings_for(self.runtime, **extra)
        return containers.run(settings, command, self.tree, env or {}, timeout, label, say=lambda line: None)

    def create_call(self):
        found = [item for item in calls(self.state) if item[0] == 'create']
        self.assertEqual(len(found), 1, calls(self.state))
        return found[0]


class Validation(unittest.TestCase):
    def refused(self, table):
        with self.assertRaises(SystemExit) as caught:
            config.parse_container(table, 'pangoloop.toml')
        return str(caught.exception.code)

    def test_absent_means_nothing_and_a_full_table_is_filled_in(self):
        self.assertEqual(config.parse_container(None, None), {})
        found = config.parse_container({'image': 'x:1'}, None)
        self.assertEqual((found['runtime'], found['network'], found['workdir'], found['max_containers'], found['applies']),
                         ('docker', 'bridge', '/work', 1, ['checks', 'tests_compile', 'measure', 'observe']))
        full = {'runtime': '/usr/local/bin/docker', 'image': 'x:1', 'memory': '6g', 'cpus': 4, 'pids': 2048, 'network': 'none',
                'volumes': ['cargo-registry:/usr/local/cargo/registry', 'cache:/work/target:ro'], 'workdir': '/src',
                'outputs': ['web/test-results/', 'report.txt'], 'applies': ['checks', 'measure'], 'max_containers': 2, 'tree': 'copy'}
        self.assertEqual(found['tree'], 'mount')
        self.assertEqual(config.parse_container(full, None), full)

    def test_every_wrong_value_is_refused_with_a_sentence(self):
        cases = [({}, 'needs `image`'), ({'image': ''}, 'container.image must be non-empty text'),
                 ({'image': 'x', 'colour': 1}, 'must be a table with the keys'),
                 ({'image': 'x', 'memory': 'lots'}, 'container.memory must be a size'), ({'image': 'x', 'memory': 6}, 'container.memory must be a size'),
                 ({'image': 'x', 'cpus': 0}, 'container.cpus must be a positive number'), ({'image': 'x', 'cpus': True}, 'container.cpus must be a positive number'),
                 ({'image': 'x', 'pids': -1}, 'container.pids must be a positive whole number'),
                 ({'image': 'x', 'max_containers': 0}, 'container.max_containers must be a positive whole number'),
                 ({'image': 'x', 'network': 'host'}, 'container.network must be "bridge" or "none"'),
                 ({'image': 'x', 'workdir': 'work'}, 'container.workdir must be an absolute path'),
                 ({'image': 'x', 'volumes': ['/Users/me/cache:/work/cache']}, 'is not a named volume'),
                 ({'image': 'x', 'volumes': ['./cache:/work/cache']}, 'is not a named volume'),
                 ({'image': 'x', 'volumes': ['~/cache:/work/cache']}, 'is not a named volume'),
                 ({'image': 'x', 'volumes': ['cache']}, 'is not a named volume'),
                 ({'image': 'x', 'outputs': ['../x']}, 'container.outputs'), ({'image': 'x', 'outputs': ['/abs']}, 'container.outputs'),
                 ({'image': 'x', 'applies': ['checks', 'deploy']}, 'not known: [\'deploy\']'),
                 ({'image': 'x', 'applies': 'checks'}, 'container.applies must be a list of non-empty texts'), ({'image': 'x', 'tree': 'bind'}, 'container.tree must be "mount"'), ({'image': 'x', 'tree': True}, 'container.tree must be "mount"')]
        for table, sentence in cases:
            self.assertIn(sentence, self.refused(table), table)

    def test_the_file_is_read_and_shown_and_a_hint_names_a_swallowed_key(self):
        home = support.temp_dir(self)
        with open(os.path.join(home, 'pangoloop.toml'), 'w') as handle:
            handle.write('[container]\nimage = "x:1"\nmemory = "2g"\n')
        loaded = config.load({}, home)
        self.assertEqual((loaded.container['image'], loaded.container['memory']), ('x:1', '2g'))
        self.assertIn("container.image = 'x:1'", loaded.describe())
        with open(os.path.join(home, 'pangoloop.toml'), 'w') as handle:
            handle.write('[container]\nimage = "x:1"\n[container.extra]\nmemory = "2g"\n')
        with self.assertRaises(SystemExit) as caught:
            config.load({}, home)
        self.assertIn('`memory` is a key of [container]', str(caught.exception.code))
        self.assertEqual(config.load({}, support.temp_dir(self)).container, {})


class OneCommand(Scene):
    def test_the_create_call_has_the_limits_labels_volumes_and_the_env_file_not_dash_e(self):
        code, output, seconds, record = self.run_in(
            'echo hi', env={'SG_TOKEN': 'sekrit-value', 'PANGOLOOP_RUN': 'run-a'}, memory='6g', cpus=4, pids=2048, network='none',
            volumes=['cargo-registry:/usr/local/cargo/registry', 'target-cache:/work/target'])
        self.assertEqual((code, output.strip()), (0, 'hi'))
        argv = self.create_call()
        text = ' '.join(argv)
        for part in ('--memory 6g', '--memory-swap 6g', '--cpus 4', '--pids-limit 2048', '--network none', '-w /work',
                     '-v cargo-registry:/usr/local/cargo/registry', '-v target-cache:/work/target', '--label pangoloop.run=run-a',
                     '--label pangoloop.project='):
            self.assertIn(part, text)
        self.assertEqual(argv[-4:], ['toy-checks:1', 'sh', '-c', 'echo hi'])
        self.assertNotIn('-e', argv)
        self.assertNotIn('--env', argv)
        self.assertFalse(any('sekrit-value' in item for call in calls(self.state) for item in call), 'a value of the environment is in an argument')
        self.assertEqual((record['image'], record['memory'], record['cpus'], record['pids'], record['network']), ('toy-checks:1', '6g', 4, 2048, 'none'))

    def test_the_env_file_holds_the_variables_has_mode_0600_and_is_gone_after(self):
        seen = {}
        original = containers.write_env_file

        def spy(env):
            path = original(env)
            seen['path'] = path
            seen['mode'] = stat.S_IMODE(os.stat(path).st_mode)
            return path
        with mock.patch.object(containers, 'write_env_file', spy):
            code, output, _, _ = self.run_in('echo "$SG_TOKEN"', env={'SG_TOKEN': 'sekrit-value'})
        self.assertEqual((code, output.strip()), (0, 'sekrit-value'))   # the stand-in read the file: the command saw the value
        self.assertEqual(seen['mode'], 0o600)
        self.assertFalse(os.path.exists(seen['path']))
        self.assertIn('--env-file', self.create_call())

    def test_only_the_engines_variables_go_in_not_the_hosts(self):
        cfg = config.Config()
        cfg.container = settings_for(self.runtime)
        cfg.env = {'DATABASE_URL': 'x'}
        host = {'PATH': '/bin', 'HOME': '/home/me', 'API_KEY': 'k', 'DATABASE_URL': 'sqlite://', 'PANGOLOOP_RUN': 'r', 'SG_X': '1', 'SG_BAD': 'a\nb'}
        self.assertEqual(containers.container_env(cfg, host), {'DATABASE_URL': 'sqlite://', 'PANGOLOOP_RUN': 'r', 'SG_X': '1'})

    def test_the_tree_is_copied_in_and_the_outputs_come_back_and_a_missing_one_is_skipped(self):
        command = 'cat src/a.txt > seen.txt; mkdir -p web/test-results; echo shot > web/test-results/one.png; echo r > report.txt'
        code, _, _, _ = self.run_in(command, outputs=['web/test-results/', 'report.txt', 'never/made/'], tree='copy')
        self.assertEqual(code, 0)
        with open(os.path.join(self.tree, 'web', 'test-results', 'one.png')) as handle:
            self.assertEqual(handle.read(), 'shot\n')
        with open(os.path.join(self.tree, 'report.txt')) as handle:
            self.assertEqual(handle.read(), 'r\n')
        self.assertFalse(os.path.exists(os.path.join(self.tree, 'seen.txt')), 'a file that is not an output must stay in the container')
        self.assertFalse(os.path.exists(os.path.join(self.tree, 'never')))
        cp_in = [item for item in calls(self.state) if item[0] == 'cp'][0]
        self.assertEqual(cp_in[1:3], ['-a', '-'])
        self.assertTrue(cp_in[3].endswith(':/work'))
        self.assertEqual(containers_left(self.state), [])

    def test_outputs_come_back_also_when_the_command_fails(self):
        code, _, _, _ = self.run_in('mkdir -p out; echo x > out/log.txt; exit 3', outputs=['out/'])
        self.assertEqual(code, 3)
        self.assertTrue(os.path.exists(os.path.join(self.tree, 'out', 'log.txt')))

    def test_the_container_is_removed_on_success_failure_and_timeout(self):
        self.assertEqual(self.run_in('true')[0], 0)
        self.assertEqual(self.run_in('exit 7')[0], 7)
        began = time.time()
        code, output, _, record = self.run_in('sleep 30', timeout=1)
        self.assertEqual(code, 124)
        self.assertLess(time.time() - began, 15)
        self.assertIn('no result after 1 seconds', output)
        verbs = [item[0] for item in calls(self.state)]
        self.assertEqual(verbs.count('create'), 3)
        self.assertEqual(verbs.count('rm'), 3)
        self.assertEqual(verbs.count('kill'), 1)
        self.assertEqual(containers_left(self.state), [])
        self.assertEqual(record['exit'], 124)

    def test_a_runtime_that_cannot_create_is_an_error_naming_it_and_the_command_does_not_run_on_the_host(self):
        marker = os.path.join(self.tree, 'host-ran')
        os.makedirs(self.state)
        open(os.path.join(self.state, 'no_create'), 'w').close()
        code, output, _, record = self.run_in(f'touch {marker}')
        self.assertEqual(code, containers.FAILED)
        self.assertIn(f'`{self.runtime} create` failed', output)
        self.assertFalse(os.path.exists(marker))
        self.assertIn('stub refuses', record['error'])

    def test_a_missing_runtime_is_an_error_naming_it_never_a_run_on_the_host(self):
        marker = os.path.join(self.tree, 'host-ran')
        code, output, _, _ = self.run_in(f'touch {marker}', settings=settings_for('/nonexistent/containerd-stub'))
        self.assertEqual(code, containers.FAILED)
        self.assertIn('the container runtime `/nonexistent/containerd-stub` was not found', output)
        self.assertFalse(os.path.exists(marker))

    def test_the_peak_memory_is_read_while_the_command_runs(self):
        os.makedirs(self.state)
        with open(os.path.join(self.state, 'memory'), 'w') as handle:
            handle.write('300MiB / 6GiB\n')
        code, _, _, record = self.run_in('sleep 0.4')
        self.assertEqual(code, 0)
        self.assertEqual(record['peak_memory_bytes'], 300 * 1024 ** 2)
        self.assertEqual(record['peak_memory'], '300.0MiB')
        self.assertTrue(any(item[0] == 'stats' for item in calls(self.state)))
        self.assertEqual((containers.memory_bytes('1.5GiB / 6GiB'), containers.memory_bytes('2kB'), containers.memory_bytes('nonsense')),
                         (1610612736, 2000, None))


class Slots(Scene):
    def hold(self, number=0):
        folder = os.path.join(self.home, '.pangoloop', 'containers')
        os.makedirs(folder, exist_ok=True)
        descriptor = os.open(os.path.join(folder, f'slot-{number}.lock'), os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        self.addCleanup(os.close, descriptor)
        return descriptor

    def test_a_second_caller_waits_and_the_wait_is_recorded_and_not_in_the_commands_time(self):
        descriptor = self.hold()
        found = {}
        thread = threading.Thread(target=lambda: found.update(done=self.run_in('sleep 0.2')))
        thread.start()
        time.sleep(3.0)   # well above what the stand-in runtime itself takes on a slow runner
        self.assertEqual(calls(self.state), [], 'the command started before the slot was free')
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        thread.join(30)
        code, _, seconds, record = found['done']
        self.assertEqual(code, 0)
        self.assertGreaterEqual(record['waited_seconds'], 2.9)
        self.assertLess(record['wall_seconds'], 2.5, 'the wait is counted in the time of the command')
        self.assertLessEqual(seconds, 2)

    def test_two_slots_do_not_wait_when_one_is_held(self):
        self.hold(0)
        _, _, _, record = self.run_in('true', max_containers=2)
        self.assertLess(record['waited_seconds'], 0.5)

    def test_a_wait_that_is_given_up_is_an_error_not_a_run_on_the_host(self):
        self.hold()
        marker = os.path.join(self.tree, 'host-ran')
        code, output, _, _ = containers.run(settings_for(self.runtime), f'touch {marker}', self.tree, {}, 5, 'r', give_up=lambda: True, say=lambda line: None)
        self.assertEqual(code, containers.FAILED)
        self.assertIn('stopped while the command waited', output)
        self.assertFalse(os.path.exists(marker))


class EmptyApplies(Scene):
    def test_an_empty_applies_is_accepted_and_nothing_goes_into_a_container(self):
        settings = config.parse_container({'image': 'x:1', 'applies': []}, None)
        self.assertEqual(settings['applies'], [])
        cfg = config.Config()
        cfg.container = settings_for(self.runtime, applies=[])
        cfg.tasks = {'checks': ['sh check.sh'], 'tests_compile': 'cargo test --no-run'}
        self.assertIsNone(containers.kind_of(cfg, 'sh check.sh'))
        for kind in ('checks', 'tests_compile', 'measure', 'observe'):
            self.assertIsNone(containers.maybe_run(cfg, kind, 'sh check.sh', self.tree, {}, 5, 'r'))
        self.assertEqual(calls(self.state), [])

    def test_the_doctor_says_so_in_one_line_and_does_not_ask_the_runtime(self):
        cfg = config.Config()
        cfg.container = settings_for(self.runtime, applies=[])
        rows = containers.doctor_rows(cfg)
        self.assertEqual([(row['state'], row['detail']) for row in rows], [('ok', '[container] applies is empty: no stage runs in a container')])
        self.assertEqual(calls(self.state), [])

    def test_the_file_with_an_empty_applies_loads(self):
        home = support.temp_dir(self)
        with open(os.path.join(home, 'pangoloop.toml'), 'w') as handle:
            handle.write('[container]\nimage = "x:1"\napplies = []\n')
        self.assertEqual(config.load({}, home).container['applies'], [])


class Where(Scene):
    def cfg(self, **extra):
        cfg = config.Config()
        cfg.container = settings_for(self.runtime, **extra)
        cfg.tasks = {'checks': ['sh check.sh', 'pangoloop sealed run k -- make test', 'python3 -m pangoloop task check x.md'], 'tests_compile': 'cargo test --no-run'}
        return cfg

    def test_without_the_table_nothing_is_called(self):
        cfg = config.Config()
        cfg.tasks = {'checks': ['sh check.sh']}
        self.assertIsNone(containers.kind_of(cfg, 'sh check.sh'))
        self.assertIsNone(containers.maybe_run(cfg, 'checks', 'sh check.sh', self.tree, {}, 5, 'r'))
        self.assertEqual(calls(self.state), [])
        self.assertFalse(os.path.exists(os.path.join(self.home, '.pangoloop')))

    def test_a_listed_command_is_a_check_an_engine_command_and_an_unlisted_one_are_not(self):
        cfg = self.cfg()
        self.assertEqual(containers.kind_of(cfg, 'sh check.sh'), 'checks')
        self.assertEqual(containers.kind_of(cfg, '  sh check.sh '), 'checks')
        self.assertEqual(containers.kind_of(cfg, 'cargo test --no-run'), 'tests_compile')
        self.assertIsNone(containers.kind_of(cfg, 'pangoloop sealed run k -- make test'))
        self.assertIsNone(containers.kind_of(cfg, 'python3 -m pangoloop task check x.md'))
        self.assertIsNone(containers.kind_of(cfg, 'sh other.sh'))
        self.assertIsNone(containers.maybe_run(cfg, 'checks', 'pangoloop task observe x -- sh y', self.tree, {}, 5, 'r'))

    def test_applies_limits_the_kinds(self):
        cfg = self.cfg(applies=['measure'])
        self.assertIsNone(containers.kind_of(cfg, 'sh check.sh'))
        self.assertIsNone(containers.maybe_run(cfg, 'checks', 'sh check.sh', self.tree, {}, 5, 'r'))
        self.assertIsNone(containers.maybe_run(cfg, 'observe', 'sh check.sh', self.tree, {}, 5, 'r'))
        self.assertEqual(calls(self.state), [])
        code, _, _, _ = containers.maybe_run(cfg, 'measure', 'true', self.tree, {}, 5, 'r')
        self.assertEqual(code, 0)

    def test_observe_is_called_the_same_way(self):
        done = containers.maybe_run(self.cfg(), 'observe', 'echo seen', self.tree, {}, 5, 'run-o')
        self.assertEqual((done[0], done[1].strip()), (0, 'seen'))

    def observation_env(self):
        return dict(os.environ, PANGOLOOP_OBSERVATIONS=os.path.join(self.home, 'obs.jsonl'))

    def test_the_acceptors_observe_runs_in_the_container_when_the_table_applies_it(self):
        from pangoloop import acceptor
        code, lines = acceptor.observe('1a', ['echo', 'seen'], ['echo'], 1, self.observation_env(), cwd=self.tree, cfg=self.cfg())
        self.assertEqual(code, 0, lines)
        self.assertIn('seen', lines)
        self.assertEqual([item[0] for item in calls(self.state)].count('create'), 1)
        record = acceptor.read_log(os.path.join(self.home, 'obs.jsonl'))[0]
        self.assertEqual((record['id'], record['exit']), ('1a', 0))
        self.assertIn('seen', record['output'])
        self.assertEqual(record['container']['image'], 'toy-checks:1')

    def test_the_acceptors_observe_stays_on_the_host_without_observe_in_applies(self):
        from pangoloop import acceptor
        code, lines = acceptor.observe('1a', ['echo', 'seen'], ['echo'], 1, self.observation_env(), cwd=self.tree, cfg=self.cfg(applies=['checks']))
        self.assertEqual(code, 0, lines)
        self.assertEqual(calls(self.state), [])
        self.assertNotIn('container', acceptor.read_log(os.path.join(self.home, 'obs.jsonl'))[0])
        code, _ = acceptor.observe('1b', ['echo', 'again'], ['echo'], 1, self.observation_env(), cwd=self.tree)
        self.assertEqual((code, calls(self.state)), (0, []))


class TreeModes(Scene):
    """`[container] tree`: `mount` (the default) binds the run's own tree, `copy` puts in a copy owned by the image's user."""

    def git_tree(self):
        """A git repository with a tracked file, an ignored one and an untracked one; (the folder, its path)."""
        folder = os.path.join(support.temp_dir(self), 'repo')
        os.makedirs(os.path.join(folder, 'reports'))
        os.makedirs(os.path.join(folder, 'build'))
        for name, text in (('a.txt', 'alpha\n'), ('.gitignore', 'build/\n'), ('reports/big.png', 'png\n'), ('build/out.o', 'obj\n')):
            with open(os.path.join(folder, name), 'w') as handle:
                handle.write(text)
        h.git(folder, 'init', '-q', '-b', 'work')
        h.git(folder, 'add', 'a.txt', '.gitignore', 'reports/big.png')
        h.git(folder, 'commit', '-q', '-m', 'one')
        with open(os.path.join(folder, 'new.txt'), 'w') as handle:
            handle.write('untracked\n')
        return folder

    def test_the_default_is_a_bind_mount_what_the_command_writes_is_on_the_host_and_nothing_is_copied(self):
        code, output, _, record = self.run_in('echo built > product.bin; mkdir -p shots; echo s > shots/one.png; cat src/a.txt', outputs=['shots/'])
        self.assertEqual((code, output.strip()), (0, 'alpha'))
        self.assertIn(f'{os.path.abspath(self.tree)}:/work', self.create_call())
        self.assertEqual(self.create_call().count('-v'), 1, 'a plain checkout needs no second mount')
        with open(os.path.join(self.tree, 'product.bin')) as handle:
            self.assertEqual(handle.read(), 'built\n')
        self.assertTrue(os.path.exists(os.path.join(self.tree, 'shots', 'one.png')))
        self.assertNotIn('cp', [item[0] for item in calls(self.state)], 'a mounted tree is not copied, and outputs are on the host already')
        self.assertEqual(record['tree'], 'mount')
        self.assertEqual(containers_left(self.state), [])
        self.assertTrue(os.path.exists(os.path.join(self.tree, 'src', 'a.txt')), 'removing the container must not remove the mounted tree')

    def test_a_linked_worktree_gets_the_main_git_folder_read_only_at_its_own_path(self):
        main = self.git_tree()
        tree = os.path.join(support.temp_dir(self), 'wt')
        h.git(main, 'worktree', 'add', '-q', '-b', 'side', tree)
        self.tree = tree
        code, _, _, _ = self.run_in('true')
        self.assertEqual(code, 0)
        common = os.path.realpath(os.path.join(main, '.git'))
        argv = self.create_call()
        mounts = [argv[index + 1] for index, item in enumerate(argv) if item == '-v']
        self.assertEqual(mounts, [f'{os.path.abspath(tree)}:/work', f'{common}:{common}:ro'])

    def test_tree_copy_is_owned_by_the_images_user_and_leaves_out_git_what_git_ignores_and_trees_exclude(self):
        folder = self.git_tree()
        os.makedirs(self.state, exist_ok=True)
        with open(os.path.join(self.state, 'user'), 'w') as handle:
            handle.write('1234:5678\n')
        self.tree = folder
        settings = settings_for(self.runtime, tree='copy')
        code, output, _, record = containers.run(settings, 'find . -type f | sort; ls -a', folder, {}, 30, 'run-c', say=lambda line: None, exclude=['reports/'])
        self.assertEqual(code, 0, output)
        listed = output.split()
        self.assertIn('./a.txt', listed)
        self.assertIn('./new.txt', listed, 'an untracked file that git does not ignore is part of the tree the worker made')
        self.assertIn('./.gitignore', listed)
        for left_out in ('./build/out.o', './reports/big.png'):
            self.assertNotIn(left_out, listed)
        self.assertFalse([item for item in listed if item.startswith('./.git/')], 'the copy holds no .git')
        self.assertNotIn('.git', listed)
        self.assertEqual(record['tree'], 'copy')
        self.assertNotIn('-v', self.create_call(), 'a copy mounts nothing')
        self.assertTrue(os.path.exists(os.path.join(folder, 'a.txt')))

    def test_tree_copy_gives_every_entry_the_user_of_the_image(self):
        folder = self.git_tree()
        os.makedirs(self.state, exist_ok=True)
        with open(os.path.join(self.state, 'user'), 'w') as handle:
            handle.write('1234:5678\n')
        seen = {}
        original = containers.copy_in

        def spy(runtime, settings, container, tree, exclude):
            original(runtime, settings, container, tree, exclude)
            with open(os.path.join(self.state, container, 'owners.json')) as handle:
                seen.update(json.load(handle))
        with mock.patch.object(containers, 'copy_in', spy):
            code, _, _, _ = containers.run(settings_for(self.runtime, tree='copy'), 'true', folder, {}, 30, 'run-c', say=lambda line: None)
        self.assertEqual(code, 0)
        self.assertIn('a.txt', seen)
        self.assertIn('.', seen)
        self.assertEqual({tuple(value) for value in seen.values()}, {(1234, 5678)})

    def test_tree_copy_is_an_error_naming_the_cause_when_the_images_user_cannot_be_read(self):
        os.makedirs(self.state, exist_ok=True)
        with open(os.path.join(self.state, 'user'), 'w') as handle:
            handle.write('nonsense\n')
        code, output, _, _ = self.run_in('true', tree='copy')
        self.assertEqual(code, containers.FAILED)
        self.assertIn('could not read the user of the image `toy-checks:1`', output)


class Engine(unittest.TestCase):
    """The engine itself: an acceptance node, the measure command, `stop`, the sweep, the doctor."""

    def setUp(self):
        self.runtime, self.state = make_stub(self)
        self.folder, self.env = h.make_project(self)
        self.home = support.temp_dir(self)
        self.where = os.path.join(support.temp_dir(self), 'pwd.txt')
        wrapper = os.path.join(support.temp_dir(self), 'bin')
        os.makedirs(wrapper)
        with open(os.path.join(wrapper, 'pangoloop'), 'w') as handle:
            handle.write(f'#!/bin/sh\nexec {sys.executable} -m pangoloop "$@"\n')
        os.chmod(os.path.join(wrapper, 'pangoloop'), 0o755)
        self.env.update(HOME=self.home, PATH=wrapper + os.pathsep + self.env.get('PATH', ''))

    def configure(self, extra=''):
        with open(os.path.join(self.folder, 'pangoloop.toml'), 'a') as handle:
            handle.write(f'\n[tasks]\nchecks = ["sh check.sh", "pangoloop --help"]\n\n[env]\nWHERE_FILE = "{self.where}"\n\n'
                         f'[container]\nruntime = "{self.runtime}"\nimage = "toy-checks:1"\nmemory = "1g"\n{extra}')
        with open(os.path.join(self.folder, 'check.sh'), 'w') as handle:
            handle.write('pwd > "$WHERE_FILE"\n')
        h.git(self.folder, 'add', '-A')
        h.git(self.folder, 'commit', '-q', '-m', 'container')

    def run_checks(self):
        plan = h.SCRIPT_PLAN.replace('- VERIFY: `true`', '- VERIFY: `sh check.sh` `pangoloop --help`')
        h.write_plan(self.folder, 'checks.md', plan)
        h.git(self.folder, 'add', '-A')
        h.git(self.folder, 'commit', '-q', '-m', 'plan')
        done = h.pangoloop('run', 'checks', cwd=self.folder, env=self.env)
        runs = os.path.join(self.folder, '.pangoloop', 'runs')
        [name] = [item for item in os.listdir(runs) if item.startswith('checks-')]
        return done, name, h.read_json(os.path.join(runs, name, 'result.json'))

    def test_a_check_of_an_acceptance_node_runs_in_a_container_and_an_engine_command_does_not(self):
        self.configure('tree = "copy"\n')
        done, name, result = self.run_checks()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        with open(self.where) as handle:
            self.assertTrue(handle.read().startswith(os.path.join(os.path.dirname(self.state), 'state')), 'the check ran on the host')
        self.assertEqual([item[0] for item in calls(self.state)].count('create'), 1)
        [box] = result['containers']
        self.assertEqual((box['image'], box['memory'], box['exit'], box['kind']), ('toy-checks:1', '1g', 0, 'acceptance command'))
        self.assertIn('waited_seconds', box)
        commands = result['acceptance'][0]['commands']
        self.assertEqual(commands[0]['container']['image'], 'toy-checks:1')
        self.assertNotIn('container', commands[1])
        self.assertIn('in a container (toy-checks:1)', done.stdout)
        self.assertEqual(containers_left(self.state), [])
        shown = h.pangoloop('report', name, cwd=self.folder, env=self.env)
        self.assertIn('container ', shown.stdout)
        as_json = h.pangoloop('report', name, '--json', cwd=self.folder, env=self.env)
        self.assertEqual(json.loads(as_json.stdout)['containers'][0]['image'], 'toy-checks:1')

    def test_the_wait_for_a_slot_is_added_waited_time_of_the_run_and_not_run_seconds(self):
        self.configure()
        folder = os.path.join(self.home, '.pangoloop', 'containers')
        os.makedirs(folder, exist_ok=True)
        descriptor = os.open(os.path.join(folder, 'slot-0.lock'), os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        self.addCleanup(os.close, descriptor)
        timer = threading.Timer(9.0, lambda: fcntl.flock(descriptor, fcntl.LOCK_UN))   # the engine starts 1-3 s before it waits; the lock is let go at 9 s, the wait must be 4.5 s or more
        timer.start()
        self.addCleanup(timer.cancel)
        began = time.time()
        done, name, result = self.run_checks()
        elapsed = time.time() - began
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        [box] = result['containers']
        self.assertGreaterEqual(box['waited_seconds'], 4.5)
        run_folder = os.path.join(self.folder, '.pangoloop', 'runs', name)
        segments = [item for item in h.read_json(os.path.join(run_folder, 'state.json'))['segments']]
        self.assertGreaterEqual(sum(item.get('added_wait_seconds', 0) for item in segments), 4.5)
        self.assertLessEqual(result['limits']['run_seconds_used'], elapsed - box['waited_seconds'] + 1.0, 'the wait is not in run_seconds')
        shown = json.loads(h.pangoloop('report', name, '--json', cwd=self.folder, env=self.env).stdout)
        self.assertGreaterEqual(shown['timing']['waited']['added'], 4.5)

    def test_without_the_table_the_same_run_calls_no_runtime(self):
        with open(os.path.join(self.folder, 'pangoloop.toml'), 'a') as handle:
            handle.write(f'\n[tasks]\nchecks = ["sh check.sh"]\n\n[env]\nWHERE_FILE = "{self.where}"\n')
        with open(os.path.join(self.folder, 'check.sh'), 'w') as handle:
            handle.write('pwd > "$WHERE_FILE"\n')
        h.git(self.folder, 'add', '-A')
        h.git(self.folder, 'commit', '-q', '-m', 'no container')
        plan = h.SCRIPT_PLAN.replace('- VERIFY: `true`', '- VERIFY: `sh check.sh`')
        h.write_plan(self.folder, 'checks.md', plan)
        h.git(self.folder, 'add', '-A')
        h.git(self.folder, 'commit', '-q', '-m', 'plan')
        done = h.pangoloop('run', 'checks', cwd=self.folder, env=self.env)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertTrue(os.path.exists(self.where))
        self.assertEqual(calls(self.state), [])
        self.assertNotIn('containers', h.read_json(os.path.join(self.folder, '.pangoloop', 'runs',
                                                                [n for n in os.listdir(os.path.join(self.folder, '.pangoloop', 'runs')) if n.startswith('checks-')][0], 'result.json')))

    def test_measure_goes_through_the_container(self):
        self.configure('tree = "copy"\n')
        card = test_measure.write(support.temp_dir(self), 'card.md', test_measure.card_text(command='pwd > "$WHERE_FILE"; echo VALUE 50'))
        out = os.path.join(support.temp_dir(self), 'measured.json')
        environ = dict(self.env, PANGOLOOP_PROJECT=self.folder, WHERE_FILE=self.where)
        before = os.getcwd()
        os.chdir(self.folder)
        try:
            code, lines = measure.measure(card, 1, out, environ)
        finally:
            os.chdir(before)
        self.assertEqual(code, 0, lines)
        record = h.read_json(out)
        self.assertEqual((record['value'], record['inside'], record['container']['image']), (50.0, True, 'toy-checks:1'))
        with open(self.where) as handle:
            self.assertIn(os.path.join(os.path.dirname(self.state), 'state'), handle.read())
        self.assertEqual([item[0] for item in calls(self.state)].count('create'), 1)

    def test_measure_is_not_in_a_container_when_applies_leaves_it_out(self):
        self.configure("applies = ['checks']\n")
        card = test_measure.write(support.temp_dir(self), 'card.md', test_measure.card_text(command='echo VALUE 50'))
        out = os.path.join(support.temp_dir(self), 'measured.json')
        before = os.getcwd()
        os.chdir(self.folder)
        try:
            code, lines = measure.measure(card, 1, out, dict(self.env, PANGOLOOP_PROJECT=self.folder))
        finally:
            os.chdir(before)
        self.assertEqual(code, 0, lines)
        self.assertNotIn('container', h.read_json(out))
        self.assertEqual(calls(self.state), [])

    def make_container(self, run):
        """A container of the stand-in labelled with `run`, left behind as an engine that was killed would leave it."""
        done = containers.call(self.runtime, 'create', '--label', f'pangoloop.run={run}', '-w', '/work', 'toy-checks:1', 'sh', '-c', 'true')
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_stop_removes_the_containers_of_the_run_and_only_those(self):
        self.configure()
        self.make_container('the-run')
        self.make_container('the-run')
        self.make_container('another-run')
        folder = support.make_run(support.temp_dir(self), 'the-run')
        with open(os.path.join(folder, 'state.json'), 'w') as handle:
            json.dump({'version': 1, 'run': 'the-run', 'repo': self.folder}, handle)
        with mock.patch.dict(os.environ, {'PANGOLOOP_PROJECT': self.folder, 'HOME': self.home,
                                      'PANGOLOOP_CONFIG': os.path.join(self.folder, 'pangoloop.toml')}):
            with mock.patch('pangoloop.resume.read_state', return_value={'run': 'the-run', 'repo': self.folder, 'children': {}}), \
                    mock.patch.object(lifecycle, '_live_engine', return_value=None):
                code, lines, errors = lifecycle.stop(folder)
        self.assertEqual((code, errors), (0, []))
        self.assertIn('removed 2 containers of the run', lines)
        [left] = containers_left(self.state)
        self.assertIn('pangoloop.run=another-run', json.load(open(os.path.join(self.state, left, 'info.json')))['labels'])

    def test_the_end_of_a_run_removes_what_a_killed_command_left(self):
        self.configure()
        self.make_container('checks-leftover')
        stand_in = mock.Mock(cfg=config.load({'PANGOLOOP_PROJECT': self.folder, 'PANGOLOOP_CONFIG': ''}, self.folder), runs=self.home, say=mock.Mock())
        with mock.patch.dict(os.environ, {'HOME': self.home}):
            found = queue.Queue.sweep_containers(stand_in, 'checks-leftover')
        self.assertEqual(found, 1)
        self.assertEqual(containers_left(self.state), [])
        stand_in.say.assert_called_once()
        self.assertEqual(queue.Queue.sweep_containers(mock.Mock(cfg=config.Config(), runs=self.home, say=mock.Mock()), 'x'), 0)

    def test_the_doctor_checks_the_runtime_and_the_image_only_when_the_table_is_set(self):
        self.assertEqual(doctor.container_checks(config.load({'PANGOLOOP_PROJECT': self.folder, 'PANGOLOOP_CONFIG': ''}, self.folder)), [])
        self.configure()
        cfg = config.load({'PANGOLOOP_PROJECT': self.folder, 'PANGOLOOP_CONFIG': ''}, self.folder)
        rows = doctor.container_checks(cfg)
        self.assertEqual([(row['check'], row['state']) for row in rows], [('container runtime', 'ok'), ('container image', 'ok')])
        os.makedirs(self.state, exist_ok=True)
        open(os.path.join(self.state, 'no_image'), 'w').close()
        rows = doctor.container_checks(cfg)
        self.assertEqual([row['state'] for row in rows], ['ok', 'FAIL'])
        self.assertIn('toy-checks:1', rows[1]['detail'])
        open(os.path.join(self.state, 'no_daemon'), 'w').close()
        rows = doctor.container_checks(cfg)
        self.assertEqual([row['state'] for row in rows], ['FAIL', 'skipped'])
        gone = config.load({'PANGOLOOP_PROJECT': self.folder, 'PANGOLOOP_CONFIG': ''}, self.folder)
        gone.container = dict(gone.container, runtime='/nonexistent/containerd-stub')
        self.assertIn('was not found', doctor.container_checks(gone)[0]['detail'])
        done = h.pangoloop('doctor', cwd=self.folder, env=self.env)
        self.assertIn('container runtime', done.stdout)


SESSION = 'local-02c2650afb57' + 'a1b2c3d4e5f6a7b8c9d0e1f2'   # 42 characters, as the `session_id` of a `result` event


class WorkersInContainers(Scene):
    """`[runner.hermes] profiles` and the removal of the containers a Hermes worker leaves."""

    def hermes_container(self, profile, task, source):
        done = containers.call(self.runtime, 'create', '--label', 'hermes-agent=1', '--label', f'hermes-profile={profile}',
                               '--label', f'hermes-task-id={task}', '-v', f'{source}:/workspace', 'toy-checks:1', 'sh', '-c', 'true')
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout.strip()

    def cfg(self, table=True, profiles=None):
        cfg = config.Config()
        if table:
            cfg.container = settings_for(self.runtime)
        if profiles:
            cfg.runner_settings['hermes'] = {'profiles': profiles}
        return cfg

    def test_the_command_takes_the_profile_of_the_category_and_falls_back_to_profile(self):
        runner = hermes.HermesRunner().configured({'profile': 'base', 'profiles': {'review': 'host-profile', 'ui': 'box'}})
        args = dict(session='s', model='m', provider='p', prompt_file='f', toolsets='file', max_turns=5)
        self.assertEqual(runner.command(category='review', **args)[:3], ['hermes', '-p', 'host-profile'])
        self.assertEqual(runner.command(category='ui', **args)[2], 'box')
        self.assertEqual(runner.command(category='deep', **args)[2], 'base')
        self.assertEqual(runner.command(**args)[2], 'base')
        plain = hermes.HermesRunner().configured({'profile': 'base'})
        self.assertEqual(plain.command(category='review', **args), plain.command(**args))
        self.assertEqual(hermes.HermesRunner().command(category='review', **args)[:2], ['hermes', 'chat'])

    def test_profiles_are_validated(self):
        home = support.temp_dir(self)

        def load(text):
            with open(os.path.join(home, 'pangoloop.toml'), 'w') as handle:
                handle.write(text)
            return config.load({}, home)
        loaded = load('[routes]\ndefault = "m@p"\naccept = "m@p"\n[runner.hermes]\nprofile = "base"\n[runner.hermes.profiles]\nreview = "a-box"\naccept = "host"\n')
        self.assertEqual(loaded.runner_settings['hermes']['profiles'], {'review': 'a-box', 'accept': 'host'})
        for text, sentence in (('[runner.hermes.profiles]\nplanner = "x"\n', "'planner' is not a category"),
                               ('[runner.hermes.profiles]\nreview = ""\n', 'profiles.review must be the name of a Hermes profile'),
                               ('[runner.hermes.profiles]\nreview = 3\n', 'profiles.review must be the name'),
                               ('[runner.hermes]\nprofiles = "x"\n', 'profiles must be a table')):
            with self.assertRaises(SystemExit) as caught:
                load(text)
            self.assertIn(sentence, str(caught.exception.code))

    def test_the_doctor_checks_every_named_profile(self):
        bin_folder = support.temp_dir(self)
        with open(os.path.join(bin_folder, 'hermes'), 'w') as handle:
            handle.write('#!/bin/sh\nprintf " Profile  Model\\n base  x\\n host-profile  y\\n"\n')
        os.chmod(os.path.join(bin_folder, 'hermes'), 0o755)
        runner = hermes.HermesRunner().configured({'profile': 'base', 'profiles': {'review': 'host-profile', 'ui': 'missing-box'}})
        with mock.patch.dict(os.environ, {'PATH': bin_folder + os.pathsep + os.environ['PATH']}):
            rows = {name: (state, detail) for name, state, detail in runner.check_setup()}
        self.assertEqual(rows['runner profile'][0], 'ok')
        self.assertEqual(rows['runner profile (review)'][0], 'ok')
        self.assertEqual(rows['runner profile (ui)'][0], 'FAIL')
        self.assertIn("'missing-box'", rows['runner profile (ui)'][1])

    def test_a_session_id_removes_its_container_and_no_other(self):
        mine = self.hermes_container('box', 'profile_box_' + SESSION[:30] + '_x', '/host_mnt/path/to/proj')
        other_session = self.hermes_container('box', 'profile_box_local-ffffffffffff0000000000000000', '/path/to/proj')
        other_profile = self.hermes_container('else', 'profile_else_' + SESSION[:30], '/path/to/proj')
        self.assertEqual(containers.remove_worker_boxes(self.cfg(), 'box', SESSION, '/path/to/proj'), 1)
        self.assertEqual(containers_left(self.state), sorted([other_session, other_profile]))
        filters = [item for item in calls(self.state) if item[0] == 'ps'][0]
        self.assertEqual(filters, ['ps', '-aq', '--filter', 'label=hermes-agent=1', '--filter', 'label=hermes-profile=box'])
        self.assertEqual(mine not in containers_left(self.state), True)

    def test_without_a_session_id_the_workspace_mount_is_the_workers_folder(self):
        here = self.hermes_container('box', 'profile_box_unknown', '/host_mnt' + self.tree)
        away = self.hermes_container('box', 'profile_box_unknown2', self.tree + '-elsewhere')
        self.assertEqual(containers.remove_worker_boxes(self.cfg(), 'box', '', self.tree), 1)
        self.assertEqual(containers_left(self.state), [away])
        self.assertEqual(containers.session_id_of(os.path.join(self.home, 'no-such-events')), '')
        events = os.path.join(self.home, 'events.jsonl')
        with open(events, 'w') as handle:
            handle.write(json.dumps({'type': 'text', 'text': 'x'}) + '\n' + json.dumps({'type': 'result', 'session_id': SESSION, 'exit_code': 0}) + '\n')
        self.assertEqual(containers.session_id_of(events), SESSION)

    def test_the_container_of_an_ended_run_is_swept_and_a_live_run_is_not_asked_about(self):
        runs = os.path.join(self.home, 'runs')
        gone = self.hermes_container('box', 'profile_box_a', f'{runs}/old-run/wt/node-a')
        also = self.hermes_container('box', 'profile_box_b', f'/host_mnt{runs}/old-run/root')
        kept = self.hermes_container('box', 'profile_box_c', f'{runs}/other-run/root')
        outside = self.hermes_container('box', 'profile_box_d', f'{runs}/old-run-2/root')
        self.assertEqual(containers.remove_worker_boxes_of_run(self.cfg(), runs, 'old-run'), 2)
        self.assertEqual(containers_left(self.state), sorted([kept, outside]))
        stand_in = mock.Mock(cfg=self.cfg(), runs=runs, say=mock.Mock())
        self.assertEqual(queue.Queue.sweep_containers(stand_in, 'other-run'), 1)
        self.assertEqual(containers_left(self.state), [outside])

    def test_nothing_is_called_without_the_table_and_without_profiles_and_a_missing_runtime_is_silent(self):
        bare = config.Config()
        self.assertEqual(containers.remove_worker_boxes(bare, 'box', SESSION, self.tree), 0)
        self.assertEqual(containers.remove_worker_boxes_of_run(bare, self.home, 'r'), 0)
        self.assertEqual(calls(self.state), [])
        with mock.patch.object(containers.shutil, 'which', return_value=None), mock.patch.object(containers, 'DOCKER_PLACES', ('/nonexistent/docker',)):
            self.assertIsNone(containers.find_runtime(self.cfg(table=False, profiles={'review': 'box'})))
            self.assertEqual(containers.remove_worker_boxes(self.cfg(table=False, profiles={'review': 'box'}), 'box', SESSION, self.tree), 0)
        self.assertEqual(containers.find_runtime(self.cfg()), self.runtime)
        self.assertEqual(calls(self.state), [])


if __name__ == '__main__':
    unittest.main()
