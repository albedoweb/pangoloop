"""The helpers of a runner among the processes in a run's trees (December 5, 2026): language servers that a Hermes session starts for its own file
tools are not a worker's leftovers. A runner names them (`Runner.helper_patterns`), a project adds more (`[limits] leftovers_helpers`); a process whose
command matches goes to `.helpers`: never a leftover, never ended, never a reason for `wait` to keep a slot back. The sentence says them apart,
short, and is bounded. Real small processes (`sleep` with a distinct number of seconds); no model."""
import os
import re
import unittest

import support
import test_leftovers as tl
import test_task_stages as ts
from pangoloop import config, leftovers, lifecycle
from pangoloop.runners import get_runner
from pangoloop.runners.hermes import HermesRunner
from test_queue import QScene, plain_hidden, plain_task


class Finding(tl.Sleepers):
    def test_a_process_that_matches_is_a_helper_not_a_leftover_and_is_not_ended(self):
        tree = self.tree()
        helper, other = self.sleeper(tree, '171'), self.sleeper(tree, '172')
        found = leftovers.in_trees([tree], helpers=[r'sleep 171$'])
        print('FOUND:', [item['command'] for item in found], 'HELPERS:', [item['command'] for item in found.helpers])
        self.assertEqual([item['command'] for item in found], ['sleep 172'])
        self.assertEqual([item['pid'] for item in found.helpers], [helper])
        ended, alone = leftovers.end(list(found))
        self.assertEqual((ended, alone), ([f'{other} sleep 172'], []))
        self.assertTrue(tl.alive(helper), 'a helper is not ended')

    def test_only_helpers_means_no_leftover_so_wait_keeps_nothing_back(self):
        tree = self.tree()
        self.sleeper(tree, '173')
        found = leftovers.in_trees([tree], helpers=[r'sleep 173'])
        self.assertFalse(found, 'the test of `wait` is `not found`')
        self.assertEqual(len(found.helpers), 1)

    def test_no_patterns_no_change(self):
        tree = self.tree()
        self.sleeper(tree, '174')
        found = leftovers.in_trees([tree])
        self.assertEqual(len(found), 1)
        self.assertEqual(found.helpers, [])


class Sentences(unittest.TestCase):
    @staticmethod
    def item(number, command):
        return {'pid': 1000 + number, 'started': 'x', 'command': command, 'cwd': '/t'}

    def test_the_short_clause_groups_the_commands_by_their_base_names(self):
        found = leftovers.Found()
        found.helpers = ([self.item(i, f'/h/lsp/node_modules/.bin/tsserver --stdio {i}') for i in range(12)]
                         + [self.item(20 + i, 'node /h/lsp/x/typingsInstaller.js --globalTypingsCacheLocation /c') for i in range(6)])
        text = leftovers.sentence(found)
        print('CLAUSE:', text)
        self.assertEqual(text, '18 helpers of the runner are left alone (tsserver ×12, typingsInstaller.js ×6)')

    def test_one_helper_and_more_than_five_groups(self):
        found = leftovers.Found()
        found.helpers = [self.item(1, '/x/a')]
        self.assertEqual(leftovers.sentence(found), '1 helper of the runner is left alone (a ×1)')
        found.helpers = [self.item(i, f'/x/tool{i}') for i in range(8)]
        text = leftovers.sentence(found)
        print('GROUPS:', text)
        self.assertIn('(tool0 ×1, tool1 ×1, tool2 ×1, tool3 ×1, tool4 ×1, and 3 more)', text)

    def test_leftovers_and_helpers_in_one_sentence(self):
        found = leftovers.Found([self.item(1, 'sleep 60')])
        found.helpers = [self.item(2, 'tsserver')]
        self.assertEqual(leftovers.sentence(found), "1 process still works in this run's trees: 1001 sleep 60; 1 helper of the runner is left alone (tsserver ×1)")

    def test_a_sentence_names_at_most_eight_processes_each_cut_at_eighty_characters(self):
        found = leftovers.Found([self.item(i, 'x' * 150) for i in range(12)])
        text = leftovers.sentence(found)
        print('BOUNDED:', len(text), 'characters')
        self.assertTrue(text.startswith("12 processes still work in this run's trees: 1000 " + 'x' * 80 + '...,'))
        self.assertEqual(text.count('x' * 80), 8)
        self.assertTrue(text.endswith(', and 4 more'))
        self.assertLess(len(text), 1000)
        self.assertEqual(len(found[0]['command']), 150, 'the fact keeps the command as listed')


class Patterns(unittest.TestCase):
    def setUp(self):
        self.home = os.path.realpath(support.temp_dir(self))
        self.runner = HermesRunner()
        old = os.environ.get('HERMES_HOME')
        os.environ['HERMES_HOME'] = self.home
        self.addCleanup(lambda: os.environ.__setitem__('HERMES_HOME', old) if old is not None else os.environ.pop('HERMES_HOME', None))

    def matches(self, command):
        return any(re.search(pattern, command) for pattern in self.runner.helper_patterns())

    def test_the_hermes_runner_matches_commands_under_the_lsp_folders_of_its_home(self):
        patterns = self.runner.helper_patterns()
        print('PATTERNS:', patterns)
        self.assertTrue(self.matches(f'/usr/bin/node {self.home}/profiles/x/lsp/node_modules/typescript/lib/tsserver.js --useInferredProjectPerProjectRoot'))
        self.assertTrue(self.matches(f'node {self.home}/lsp/typingsInstaller.js'))

    def test_and_nothing_else_not_even_elsewhere_under_the_home_or_a_workers_node_server(self):
        for command in (f'{self.home}/profiles/x/bin/tool', f'{self.home}/profiles/x/skills/lsp.py', f'{self.home}/gateway/lsp-notes', f'{self.home}/profiles/x/lspx/y',
                        'node server.js', f'node {self.home}/../elsewhere/lsp/server.js', '/home/someone/.hermes/profiles/x/lsp/tsserver'):
            self.assertFalse(self.matches(command), command)

    def test_the_home_is_escaped_and_the_claude_code_runner_names_none(self):
        self.addCleanup(os.environ.__setitem__, 'HERMES_HOME', os.environ['HERMES_HOME'])
        os.environ['HERMES_HOME'] = self.home + '/a.b+c'
        self.assertFalse(self.matches(self.home + '/aXb+c/lsp/x'), 'the dot is a dot')
        self.assertTrue(self.matches(self.home + '/a.b+c/lsp/x'))
        self.assertEqual(get_runner('claude-code').helper_patterns(), [], 'nothing a `claude -p` session leaves of its own is known to us')


class Setting(unittest.TestCase):
    def setUp(self):
        self.home = support.temp_dir(self)

    def load(self, text):
        with open(os.path.join(self.home, 'pangoloop.toml'), 'w') as handle:
            handle.write(text)
        return config.load({}, self.home)

    def test_a_project_adds_its_own_and_config_lists_them(self):
        cfg = self.load('[limits]\nleftovers_helpers = ["chromedriver", "^node .*lint-server"]\n')
        self.assertEqual(cfg.leftovers_helpers, ['chromedriver', '^node .*lint-server'])
        self.assertIn('limits.leftovers_helpers', cfg.describe())
        self.assertIn('chromedriver', leftovers.helper_patterns(cfg))

    def test_a_bad_expression_is_a_configuration_error_that_names_it(self):
        with self.assertRaises(SystemExit) as caught:
            self.load('[limits]\nleftovers_helpers = ["fine", "bad(["]\n')
        text = str(caught.exception)
        print('BAD:', text)
        self.assertIn("[limits] leftovers_helpers 'bad([' is not a regular expression", text)
        with self.assertRaises(SystemExit) as caught:
            self.load('[limits]\nleftovers_helpers = "x"\n')
        self.assertIn('must be a list of regular expressions', str(caught.exception))


class InARun(tl.Sleepers):
    """The run of tests/test_leftovers.py, with `sleep 120` named a helper in the configuration."""
    scene = tl.Run.scene
    kill_in = tl.Run.kill_in

    def configured(self):
        s = self.scene(trees='slot')
        path = os.path.join(s.home, 'helpers.toml')
        with open(os.path.join(support.ROOT, 'tests', 'fixtures', 'routes-hermes.toml')) as source, open(path, 'w') as handle:
            handle.write(source.read() + '\n[limits]\nleftovers_helpers = ["^sleep 120$"]\n')
        self.env = dict(self.env, PANGOLOOP_CONFIG=path)
        return s

    def test_only_helpers_the_run_says_one_short_clause_and_no_advice_and_ends_nothing(self):
        s = self.configured()
        code, output = s.run('r1', env=dict(self.env, PANGOLOOP_LEFTOVERS='end'))
        self.assertEqual(code, 0, output)
        said = [line for line in output.splitlines() if line.startswith('leftovers:')]
        print('\nRUN SAID:', said)
        self.assertEqual(said, ['leftovers: 1 helper of the runner is left alone (sleep ×1)'])
        result = s.result('r1')
        self.assertEqual(result['leftovers'], [])
        self.assertEqual(result['leftover_helpers'], 1)
        code, output = s.command('cleanup', 'r1', '--leftovers', env=self.env)
        print('CLEANUP SAID:', output.strip())
        self.assertNotIn('end them with', output)
        self.assertNotIn('ended', output)
        code, output = s.command('cleanup', 'r1', env=self.env)
        self.assertIn('1 helper of the runner is left alone (sleep ×1)', output)
        self.assertNotIn('end them with', output)


class InTheQueueWithHelpers(tl.Sleepers):
    def test_wait_does_not_keep_a_slot_back_for_a_helper_and_the_task_leaves_no_event(self):
        s = QScene(ts.Hold(self.addCleanup), 'read = false\ntick_seconds = 1\n')
        file = os.path.join(s.folder, 'pangoloop.toml')
        with open(file) as handle:
            text = handle.read()
        with open(file, 'w') as handle:
            handle.write(text.replace('[limits]', '[limits]\nleftovers_helpers = ["^sleep 61$"]', 1))
        s.git('commit', '-q', '-am', 'a helper pattern')
        s.base = s.head()
        self.addCleanup(tl.InTheQueue.engines_ended, self, s)
        s.env = dict(s.env, PANGOLOOP_TREES='slot', PANGOLOOP_LEFTOVERS='wait')
        root = os.path.join(s.folder, '.pangoloop', 'runs', '.slots', '0', 'trees', 'root')
        os.makedirs(root)
        pid = self.sleeper(root, '61')
        s.preseal(plain_task('lft'), {'test_hidden.py': plain_hidden('src/lft/')})
        s.script({'task-lft-r1:work': [{'sleep': 30}]})
        s.submit(plain_task('lft'))
        s.until(lambda t: t['lft']['state'] == 'running', 'the task started although a helper works in the slot', seconds=120)
        self.assertNotIn('slot-0:leftovers', [a['id'] for a in s.asks()])
        self.assertTrue(tl.alive(pid))
        self.assertEqual([e for e in s.events('lft') if 'leftovers' in str(e['facts'])], [])
        s.ok('cancel', 'lft')
