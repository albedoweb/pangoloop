"""The engine as one installed command: the tool sets a project names (`[runner.hermes] toolsets`), the project's `[engine]
minimum`, `version --json`, and the engine started from a copy of the package that is on no PYTHONPATH (added December 5, 2026).

Stand-in workers only: no model, no network, no `hermes` command."""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tomllib
import unittest

import project_helpers as h
import support

import pangoloop
from pangoloop import config, plan
from pangoloop.runners import get_runner

FOUND_IN = os.path.join(support.ROOT, 'pangoloop')


def write(folder: str, text: str, name: str = 'pangoloop.toml') -> str:
    path = os.path.join(folder, name)
    with open(path, 'w') as handle:
        handle.write(text)
    return path


class ToolSets(unittest.TestCase):
    def setUp(self):
        self.home = support.temp_dir(self)

    def load(self, text=None):
        if text is None:
            return config.load({'PANGOLOOP_CONFIG': 'none'}, self.home)
        return config.load({'PANGOLOOP_CONFIG': write(self.home, text)}, self.home)

    def test_the_built_in_value_names_no_plug_in_and_the_ui_category_adds_vision(self):
        cfg = self.load()
        self.assertEqual((plan.TOOLSETS, cfg.toolsets, cfg.sources['runner.hermes.toolsets']), ('file,terminal', 'file,terminal', 'default'))
        self.assertEqual(plan.category_toolsets(cfg.toolsets), {'ui': 'file,terminal,vision'})

    def test_a_project_adds_its_own_and_ui_gets_it_plus_vision_once(self):
        cfg = self.load('[runner.hermes]\ntoolsets = "file,terminal,extra-tools"\n')
        self.assertEqual(cfg.toolsets, 'file,terminal,extra-tools')
        self.assertEqual(plan.category_toolsets(cfg.toolsets), {'ui': 'file,terminal,extra-tools,vision'})
        self.assertEqual(plan.category_toolsets('file,vision,extra_1'), {'ui': 'file,vision,extra_1'})   # vision is not added twice

    def test_spaces_around_names_are_dropped(self):
        self.assertEqual(self.load('[runner.hermes]\ntoolsets = " file , terminal,extra-tools "\n').toolsets, 'file,terminal,extra-tools')

    def test_an_empty_value_or_a_bad_name_is_refused_with_the_key_and_the_value(self):
        for value in ('""', '"  "', '"file,,terminal"', '"file terminal"', '"file;rm"', '"file,terminal,"', '"a/b"', '3', '["file"]'):
            with self.assertRaises(SystemExit, msg=value) as stop:
                self.load(f'[runner.hermes]\ntoolsets = {value}\n')
            self.assertIn('[runner.hermes] toolsets', stop.exception.code, value)
            self.assertIn(repr(tomllib.loads(f'v = {value}')['v']), stop.exception.code, value)

    def test_config_shows_the_effective_value_and_where_it_came_from(self):
        path = write(self.home, '[runner.hermes]\ntoolsets = "file,terminal,extra-tools"\n')
        shown = config.load({'PANGOLOOP_CONFIG': path}, self.home).describe()
        line = [item for item in shown.splitlines() if item.startswith('runner.hermes.toolsets')][0]
        self.assertIn("'file,terminal,extra-tools'", line)
        self.assertIn(f'[file {path}]', line)
        default = [item for item in self.load().describe().splitlines() if item.startswith('runner.hermes.toolsets')][0]
        self.assertIn("'file,terminal'", default)
        self.assertTrue(default.endswith('[default]'), default)

    def test_the_hermes_runner_accepts_the_key_and_still_refuses_others(self):
        get_runner('hermes', {'profile': 'a', 'toolsets': 'file'})
        with self.assertRaises(SystemExit) as stop:
            get_runner('hermes', {'toolset': 'file'})
        self.assertIn('toolsets', stop.exception.code)

    def test_the_claude_code_runner_has_no_tool_for_a_third_name_and_says_so(self):
        from pangoloop.runners.claude_code import tools_for, unmapped_toolsets
        self.assertEqual(tools_for('file,terminal,extra-tools'), ['Read', 'Edit', 'Write', 'Glob', 'Grep', 'Bash'])
        self.assertEqual(unmapped_toolsets('file,terminal,extra-tools'), ['extra-tools'])

    def engine_with(self, text):
        path = write(self.home, text)
        previous = os.environ['PANGOLOOP_CONFIG']
        os.environ['PANGOLOOP_CONFIG'] = path
        self.addCleanup(os.environ.__setitem__, 'PANGOLOOP_CONFIG', previous)
        spec = importlib.util.spec_from_file_location('graph_toolsets', os.path.join(support.ROOT, 'pangoloop', 'graph.py'))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def run_two_nodes(self, text):
        """The `-t` of every worker command of a run with a `ui` node and a default node."""
        self.home = support.temp_dir(self)   # a folder of its own for each run of this helper
        sg = self.engine_with(text)
        sg.RUNS = f'{self.home}/runs'
        sg.START_GAP_SECONDS = 0
        os.makedirs(sg.RUNS)
        repo = f'{self.home}/repo'
        os.makedirs(repo)
        subprocess.run(['git', 'init', '-q', '-b', 'work'], cwd=repo, check=True)
        subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-q', '--allow-empty', '-m', 'b'], cwd=repo, check=True)
        node = ('### {id}\n- label: {id}\n- category: {category}\n- role: build\n- depends_on: {after}\n- write_scope: x\n- TASK: t\n'
                '- DELIVERABLE: d\n- SCOPE: s\n- VERIFY: v\n- STOP WHEN: w\n\n')
        with open(f'{self.home}/plan.md', 'w') as handle:
            handle.write('# Plan\n\nAll nodes work in the same folder.\n\n## Nodes\n\n' + node.format(id='a', category='ui', after='none')
                         + node.format(id='b', category='deep', after='a') + '## Task statement\n\nnothing\n')
        seen = []

        class StubRun(sg.Run):
            def spawn(self, command, events, errors, cwd=None):
                seen.append(list(command))
                events.write(json.dumps({'type': 'result', 'text': 'done', 'exit_code': 0}) + '\n')
                events.flush()
                return subprocess.Popen(['true'])

        self.assertEqual(StubRun(f'{self.home}/plan.md', repo, 'r1').execute(), 'verified')
        return [command[command.index('-t') + 1] for command in seen]

    def test_every_worker_of_a_run_gets_the_resolved_value(self):
        routes = '[routes]\ndefault = "coder-model@stub-provider"\nreview = "reviewer-model@stub-provider"\nui = "ui-model-stub@stub-provider"\n'
        self.assertEqual(self.run_two_nodes(routes), ['file,terminal,vision', 'file,terminal'])

    def test_a_project_value_reaches_every_worker_and_the_ui_one_gets_vision_once(self):
        routes = '[routes]\ndefault = "coder-model@stub-provider"\nreview = "reviewer-model@stub-provider"\nui = "ui-model-stub@stub-provider"\n'
        self.assertEqual(self.run_two_nodes('[runner.hermes]\ntoolsets = "file,terminal,extra-tools"\n' + routes),
                         ['file,terminal,extra-tools,vision', 'file,terminal,extra-tools'])
        self.assertEqual(self.run_two_nodes('[runner.hermes]\ntoolsets = "file,vision,terminal"\n' + routes),
                         ['file,vision,terminal', 'file,vision,terminal'])


class EngineMinimum(unittest.TestCase):
    def setUp(self):
        self.home = support.temp_dir(self)
        self.env = h.environment()

    def project(self, text):
        write(self.home, text)
        return self.home

    def command(self, *args):
        return h.pangoloop(*args, cwd=self.home, env=self.env)

    def test_lower_equal_and_higher_versions(self):
        for minimum, accepted in (('0.1.0', True), ('0.2.0', True), ('0.2.1', True), ('0.2', True), ('0.2.1.0', True), ('0.2.2', True),
                                  ('0.3.0', True), ('0.3.1', True), ('0.3.2', True), ('0.3.3', True), ('0.3.4', True), ('0.3.5', True), ('0.3.6', True), ('0.3.7', True), ('0.3.8', True), ('0.3.9', True), ('0.3.10', True), ('0.3.11', True), ('0.3.12', True), ('0.3.13', True), ('0.3.14', True), ('0.3.15', True), ('0.3.16', True), ('0.3.17', True), ('0.3.19', True), ('0.3.20', True), ('0.3.21', True), ('0.3.22', False), ('0.4.0', False), ('0.10.0', False), ('1', False), ('1.0.0', False)):
            self.project(f'[engine]\nminimum = "{minimum}"\n')
            done = self.command('config')
            self.assertEqual(done.returncode, 0 if accepted else 2, (minimum, done.stderr))

    def test_no_table_means_nothing_is_checked(self):
        self.project('[runner]\nname = "claude-code"\n')
        self.assertEqual(self.command('config').returncode, 0)

    def test_the_message_names_the_file_the_key_both_versions_the_folder_and_what_to_do(self):
        path = self.project('[engine]\nminimum = "9.9.9"\n') and os.path.join(self.home, 'pangoloop.toml')
        done = self.command('config')
        self.assertEqual((done.returncode, done.stdout), (2, ''))
        for part in (os.path.realpath(path), '[engine] minimum', '"9.9.9"', 'needs pangoloop 9.9.9 or newer',
                     f'pangoloop {pangoloop.__version__} is running', FOUND_IN, 'uv tool upgrade pangoloop', 'pipx upgrade pangoloop',
                     '`pangoloop version` shows what runs'):
            self.assertIn(part, done.stderr.replace(self.home, os.path.realpath(self.home)), part)
        self.assertEqual(len(done.stderr.strip().splitlines()), 1)

    def test_any_command_that_loads_the_configuration_stops(self):
        self.project('[engine]\nminimum = "9.9.9"\n')
        for args in (('queue', 'status'), ('queue', 'ledger'), ('preflight', 'x.md')):
            done = self.command(*args)
            self.assertEqual(done.returncode, 2, (args, done.stderr))
            self.assertIn('9.9.9', done.stderr, args)

    def test_a_malformed_value_names_the_key(self):
        for value in ('"abc"', '"0.2."', '"v0.2.1"', '""', '2', '"0.2.1-beta"', '["0.2.1"]'):
            self.project(f'[engine]\nminimum = {value}\n')
            done = self.command('config')
            self.assertEqual(done.returncode, 2, value)
            self.assertIn('[engine] minimum', done.stderr, value)

    def test_an_unknown_key_in_the_table_is_refused(self):
        self.project('[engine]\nminimum = "0.2.1"\nmaximum = "1.0"\n')
        done = self.command('config')
        self.assertEqual(done.returncode, 2)
        self.assertIn('[engine]', done.stderr)

    def test_version_and_help_work_whatever_the_file_says(self):
        self.project('[engine]\nminimum = "9.9.9"\n')
        self.assertEqual(self.command('version').stdout, f'pangoloop {pangoloop.__version__}\n')
        for args in (('--help',), ('help',), ('run', '--help'), ('queue', '--help'), ('config', '--help'), ('doctor', '--help'),
                     ('task', '--help'), ('status', '--help')):
            done = self.command(*args)
            self.assertEqual(done.returncode, 0, (args, done.stderr))
            self.assertIn('usage', done.stdout.lower(), args)
        self.assertEqual(self.command('version', '--json').returncode, 0)

    def test_init_writes_the_table_with_the_version_that_made_the_project(self):
        done = self.command('init')
        self.assertEqual(done.returncode, 0, done.stderr)
        with open(os.path.join(self.home, 'pangoloop.toml'), 'rb') as handle:
            self.assertEqual(tomllib.load(handle)['engine'], {'minimum': pangoloop.__version__})
        self.assertEqual(self.command('config').returncode, 0)   # the project it made runs under the engine that made it

    def test_version_json_is_one_object_and_plain_version_stays_one_line(self):
        plain = self.command('version')
        self.assertEqual(plain.stdout, f'pangoloop {pangoloop.__version__}\n')
        done = self.command('version', '--json')
        self.assertEqual(len(done.stdout.strip().splitlines()), 1)
        info = json.loads(done.stdout)
        self.assertEqual(info, {'version': pangoloop.__version__, 'package': FOUND_IN, 'python': sys.executable})


class InstalledCopy(unittest.TestCase):
    """The package copied into a folder that is on no PYTHONPATH, started by a launcher that puts it on sys.path: the engine's own
    children (the detached engine, the command a node runs) come from where the package was loaded, not from the environment.
    The existing test `test_pangoloop_is_a_command_in_a_node_even_where_no_executable_is_installed` covers only the node's command,
    with the engine itself started from the checkout; this one starts everything from the copy."""

    def setUp(self):
        self.home = support.temp_dir(self)
        site = os.path.join(self.home, 'site')
        os.makedirs(site)
        shutil.copytree(FOUND_IN, os.path.join(site, 'pangoloop'), ignore=shutil.ignore_patterns('__pycache__'))
        self.launcher = os.path.join(self.home, 'launch.py')
        with open(self.launcher, 'w') as handle:
            handle.write(f'import sys\nsys.path.insert(0, {site!r})\nfrom pangoloop.cli import main\nsys.exit(main())\n')
        self.elsewhere = os.path.join(self.home, 'elsewhere')
        os.makedirs(self.elsewhere)
        self.env = h.environment()
        self.env.pop('PYTHONPATH', None)
        self.env['PATH'] = '/usr/bin:/bin'

    def pangoloop(self, *args, cwd=None):
        return subprocess.run([sys.executable, self.launcher, *args], capture_output=True, text=True, cwd=cwd or self.elsewhere,
                              env=self.env, timeout=120)

    def test_the_copy_says_where_it_was_loaded_from(self):
        done = self.pangoloop('version', '--json')
        self.assertEqual(json.loads(done.stdout)['package'], os.path.join(os.path.realpath(self.home), 'site', 'pangoloop'))

    def test_a_detached_engine_and_a_command_in_a_node_start_from_the_copy(self):
        folder = h.toy_repository(self.home)
        done = self.pangoloop('init', '--preset', 'claude-code-only', cwd=folder)
        self.assertEqual(done.returncode, 0, done.stderr)
        plan_text = h.SCRIPT_PLAN.replace('- STEPS: run `true`', '- STEPS: run `pangoloop version > "$PANGOLOOP_RUN_DIR/ver.out"`')
        h.write_plan(folder, 'copy.md', plan_text)
        h.git(folder, 'add', '-A')
        h.git(folder, 'commit', '-q', '-m', 'project')
        done = self.pangoloop('run', 'copy', '--detach', '--name', 'c1', cwd=folder)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        state = None

        def over():
            nonlocal state
            state = json.loads(self.pangoloop('status', 'c1', '--json', cwd=folder).stdout)
            return state if state['state'] != 'running' else None
        self.assertTrue(h.wait_for(over, 90, 0.5), state)
        self.assertEqual(state['verdict'], 'verified', state)
        with open(os.path.join(folder, '.pangoloop', 'runs', 'c1', 'ver.out')) as handle:
            self.assertEqual(handle.read().strip(), f'pangoloop {pangoloop.__version__}')


if __name__ == '__main__':
    unittest.main()
