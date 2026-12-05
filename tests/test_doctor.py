"""`pangoloop doctor`: every check in its ok and failing form, the exit statuses, `--json`, `--live` with a stand-in `hermes`, and
that nothing is written into the project (added December 5, 2026).

Stand-ins only: a script called `hermes` and one called `git` (which answers `--version` as it is told and runs the real git for
everything else) are put first on PATH; no model, no network, no real `hermes`."""
import json
import os
import shutil
import stat
import subprocess
import sys
import unittest

import project_helpers as h
import support
from engine_stub import tree

FAKE_HERMES = '''#!{python}
import json, os, sys
argv = sys.argv[1:]
profile = None
if argv[:1] == ['-p']:
    profile, argv = argv[1], argv[2:]
if argv[:2] == ['profile', 'list']:
    if os.environ.get('FAKE_LIST_FAIL'):
        sys.stderr.write('boom: no profiles here\\nsecond line\\n')
        sys.exit(3)
    sys.stdout.write(open(os.environ['FAKE_LIST']).read())
    sys.exit(0)
if argv[:1] == ['chat']:
    with open(os.environ['FAKE_LOG'], 'a') as log:
        log.write(json.dumps({{'argv': argv, 'cwd': os.getcwd(), 'profile': profile, 'git': os.path.isdir('.git'),
                              'tmpdir': os.environ.get('TMPDIR')}}) + '\\n')
    model = argv[argv.index('-m') + 1]
    if os.environ.get('FAKE_ERR') and model in os.environ.get('FAKE_ERR_MODELS', model).split(','):
        if os.environ.get('FAKE_SAID'):   # a runner that says why in its answer and prints little to stderr
            print(json.dumps({{'type': 'result', 'text': os.environ['FAKE_SAID'], 'exit_code': 1}}))
        sys.stderr.write(os.environ['FAKE_ERR'] + '\\nmore\\n')
        sys.exit(int(os.environ.get('FAKE_EXIT', '1')))
    answer = 'READY' if model not in os.environ.get('FAKE_WRONG_MODELS', '').split(',') else 'I am not ready'
    print(json.dumps({{'type': 'system', 'subtype': 'init', 'model': model}}))
    print(json.dumps({{'type': 'result', 'text': answer, 'exit_code': 0}}))
    sys.exit(0)
sys.exit(9)
'''

FAKE_GIT = '''#!/bin/sh
if [ "$1" = "--version" ] && [ -n "$FAKE_GIT_VERSION" ]; then
  echo "$FAKE_GIT_VERSION"
  exit 0
fi
exec {real} "$@"
'''

ROUTES = ('[routes]\ndefault = "coder-model@stub-provider"\nreview = "reviewer-model@stub-provider"\n'
          'ui = "ui-model-stub@stub-provider"\n')
PRICES = '[prices]\n' + ''.join(f'"{m}" = {{ input = 1, output = 2, cache_read = 0.1, cache_write = 1 }}\n'
                                for m in ('coder-model', 'reviewer-model', 'ui-model-stub'))
HERMES = '[runner]\nname = "hermes"\n\n[runner.hermes]\nprofile = "workers"\n\n[isolation]\nmode = "off"   # the canary has tests of its own (test_isolation.py)\n\n'
LIST = 'Profiles\n  NAME        MODEL\n  default     -\n  workers     some-model\n'


def script(path: str, text: str) -> None:
    with open(path, 'w') as handle:
        handle.write(text)
    os.chmod(path, 0o755)


class Doctor(unittest.TestCase):
    def setUp(self):
        self.home = support.temp_dir(self)
        self.bin = os.path.join(self.home, 'bin')
        os.makedirs(self.bin)
        script(os.path.join(self.bin, 'hermes'), FAKE_HERMES.format(python=sys.executable))
        script(os.path.join(self.bin, 'git'), FAKE_GIT.format(real=shutil.which('git')))
        self.list = os.path.join(self.home, 'profiles.txt')
        with open(self.list, 'w') as handle:
            handle.write(LIST)
        self.log = os.path.join(self.home, 'hermes.log')
        self.tmp = os.path.join(self.home, 'tmp')
        os.makedirs(self.tmp)
        self.sealed = os.path.join(self.home, 'sealed-store')
        self.extra = {}

    def project(self, toml: str, name: str = 'proj') -> str:
        folder = h.toy_repository(self.home, name)
        with open(os.path.join(folder, 'pangoloop.toml'), 'w') as handle:
            handle.write(toml)
        h.git(folder, 'add', '-A')
        h.git(folder, 'commit', '-q', '-m', 'project')
        return folder

    def env(self, **extra) -> dict:
        env = h.environment(TMPDIR=self.tmp, FAKE_LIST=self.list, FAKE_LOG=self.log, PANGOLOOP_SEALED=self.sealed,
                            GIT_CONFIG_GLOBAL=os.path.join(self.home, 'no-global'), GIT_CONFIG_NOSYSTEM='1', HOME=self.home)
        env['PATH'] = self.bin + os.pathsep + os.path.dirname(shutil.which('git')) + os.pathsep + '/usr/bin:/bin'
        env.update(self.extra)
        env.update(extra)
        return env

    def states(self, folder: str, *args: str, **extra):
        done = h.pangoloop('doctor', '--json', *args, cwd=folder, env=self.env(**extra))
        rows = {row['check']: row for row in json.loads(done.stdout)} if done.stdout.strip() else {}
        return done, rows

    # ---- the whole

    def test_a_good_set_up_has_no_failure_and_exit_0(self):
        folder = self.project(HERMES + ROUTES + PRICES)
        done, rows = self.states(folder)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual({row['state'] for row in rows.values()} - {'ok', 'skipped', 'warn'}, set())
        for check in ('project', 'engine', 'git', 'main branch', 'runner command', 'runner profile', 'routes', 'prices'):
            self.assertEqual(rows[check]['state'], 'ok', rows[check])
        self.assertEqual(rows['git identity']['state'], 'skipped')
        self.assertEqual(rows['sealed store']['state'], 'skipped')
        live = [row for name, row in rows.items() if name.startswith('live ')]
        self.assertEqual(len(live), 3)
        for row in live:
            self.assertEqual((row['state'], row['detail']), ('skipped', 'run with --live; it starts one small model session for each route'))
        self.assertFalse(os.path.exists(self.log), 'no model session without --live')

    def test_the_plain_form_is_one_line_for_each_check(self):
        folder = self.project(HERMES + ROUTES + PRICES)
        done = h.pangoloop('doctor', cwd=folder, env=self.env())
        lines = done.stdout.splitlines()
        self.assertEqual(len(lines), len(json.loads(h.pangoloop('doctor', '--json', cwd=folder, env=self.env()).stdout)))
        for line in lines:
            self.assertIn(line.split()[0], ('ok', 'FAIL', 'skipped', 'warn'))
        self.assertTrue(any(line.startswith('skipped') and 'run with --live' in line for line in lines))

    def test_json_is_a_list_of_check_state_detail(self):
        folder = self.project(HERMES + ROUTES + PRICES)
        done = h.pangoloop('doctor', '--json', cwd=folder, env=self.env())
        data = json.loads(done.stdout)
        self.assertIsInstance(data, list)
        for item in data:
            self.assertEqual(sorted(item), ['check', 'detail', 'state'])
            self.assertIn(item['state'], ('ok', 'FAIL', 'skipped', 'warn'))

    def test_no_project_is_exit_2(self):
        done = h.pangoloop('doctor', cwd=self.home, env=self.env())
        self.assertEqual(done.returncode, 2)
        self.assertIn('no project', done.stderr)
        self.assertEqual(h.pangoloop('doctor', '--project', os.path.join(self.home, 'nowhere'), cwd=self.home, env=self.env()).returncode, 2)

    def test_the_project_option_names_the_project(self):
        folder = self.project(HERMES + ROUTES + PRICES)
        done = h.pangoloop('doctor', '--project', folder, cwd=self.home, env=self.env())
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    def test_nothing_is_written_into_the_project(self):
        folder = self.project(HERMES + ROUTES + PRICES + '[tasks]\nhidden_tests = "tests/hidden"\n')
        before = tree(folder)
        for args in ((), ('--live',), ('--json',)):
            h.pangoloop('doctor', *args, cwd=folder, env=self.env())
        self.assertEqual(tree(folder), before)
        self.assertEqual(h.git(folder, 'status', '--porcelain'), '')

    # ---- 1 and 2: the project, the engine

    def test_a_fault_in_the_configuration_is_the_failure_of_the_project_check(self):
        folder = self.project(HERMES + ROUTES + '[limits]\nmax_turns = "many"\n')
        done, rows = self.states(folder)
        self.assertEqual(done.returncode, 1)
        self.assertEqual(rows['project']['state'], 'FAIL')
        self.assertIn('max_turns', rows['project']['detail'])
        self.assertEqual(rows['routes']['state'], 'skipped')

    def test_the_rows_skipped_for_a_configuration_that_did_not_load_carry_its_sentence(self):
        folder = self.project(HERMES + ROUTES + '[limits]\nnode_limit_seconds = 100\n[limits.by_type]\nmax_turns = 200\n')
        done, rows = self.states(folder)
        print('ISOLATION ROW:', rows['isolation']['detail'][:200])
        self.assertEqual(rows['isolation']['state'], 'skipped')
        self.assertIn("the configuration did not load: ", rows['isolation']['detail'])
        self.assertIn("[limits.by_type] 'max_turns' is not a task type", rows['isolation']['detail'])
        self.assertIn('`max_turns` is a key of [limits]', rows['isolation']['detail'])
        self.assertEqual(rows['isolation']['detail'].split(': ', 1)[1], rows['project']['detail'], 'the sentence of the project row, whole')

    def test_an_engine_older_than_the_project_wants_fails_with_the_sentence_of_the_stop(self):
        folder = self.project('[engine]\nminimum = "9.9.9"\n' + HERMES + ROUTES + PRICES)
        done, rows = self.states(folder)
        self.assertEqual(done.returncode, 1)
        self.assertEqual(rows['engine']['state'], 'FAIL')
        for part in ('9.9.9', 'uv tool upgrade pangoloop', 'pipx upgrade pangoloop', 'pangoloop version', os.path.join(support.ROOT, 'pangoloop')):
            self.assertIn(part, rows['engine']['detail'])
        self.assertEqual(rows['project']['state'], 'ok')   # the file itself reads

    def test_the_engine_line_is_ok_with_a_minimum_the_engine_meets(self):
        folder = self.project('[engine]\nminimum = "0.2.1"\n' + HERMES + ROUTES + PRICES)
        done, rows = self.states(folder)
        self.assertEqual(rows['engine']['state'], 'ok')
        self.assertIn('0.2.1', rows['engine']['detail'])

    def test_a_malformed_minimum_fails_the_engine_check(self):
        folder = self.project('[engine]\nminimum = "soon"\n' + HERMES + ROUTES + PRICES)
        done, rows = self.states(folder)
        self.assertEqual((rows['engine']['state'], rows['project']['state']), ('FAIL', 'FAIL'))
        self.assertIn('[engine] minimum', rows['engine']['detail'])

    # ---- 3 and 4: git, the main branch, the identity

    def test_git_that_is_too_old_for_trees_exclude_fails_and_a_new_enough_one_is_ok(self):
        folder = self.project(HERMES + ROUTES + PRICES + '[paths]\ntrees_exclude = ["reports/"]\n')
        done, rows = self.states(folder, FAKE_GIT_VERSION='git version 2.20.1')
        self.assertEqual((done.returncode, rows['git']['state']), (1, 'FAIL'))
        self.assertIn('2.31', rows['git']['detail'])
        done, rows = self.states(folder, FAKE_GIT_VERSION='git version 2.39.0')
        self.assertEqual(rows['git']['state'], 'ok')
        done, rows = self.states(self.project(HERMES + ROUTES + PRICES, 'plain'), FAKE_GIT_VERSION='git version 2.20.1')
        self.assertEqual(rows['git']['state'], 'ok')   # the old git is enough where the project does not use trees_exclude

    def test_a_git_that_does_not_answer_fails(self):
        folder = self.project(HERMES + ROUTES + PRICES)
        done, rows = self.states(folder, FAKE_GIT_VERSION='no idea')
        self.assertEqual(rows['git']['state'], 'FAIL')
        self.assertEqual(rows['main branch']['state'], 'skipped')

    def test_the_main_branch_must_exist(self):
        folder = self.project(HERMES + ROUTES + PRICES + '[queue]\nmain_branch = "trunk"\n')
        done, rows = self.states(folder)
        self.assertEqual((done.returncode, rows['main branch']['state']), (1, 'FAIL'))
        self.assertIn('trunk', rows['main branch']['detail'])
        h.git(folder, 'branch', 'trunk')
        self.assertEqual(self.states(folder)[1]['main branch']['state'], 'ok')

    def test_with_merge_auto_the_project_needs_a_git_identity(self):
        folder = self.project(HERMES + ROUTES + PRICES + '[queue]\nmerge = "auto"\n')
        done, rows = self.states(folder)
        self.assertEqual((done.returncode, rows['git identity']['state']), (1, 'FAIL'))
        self.assertIn('git config user.name', rows['git identity']['detail'])
        h.git(folder, 'config', 'user.name', 'Someone')
        h.git(folder, 'config', 'user.email', 'someone@example.invalid')
        done, rows = self.states(folder)
        self.assertEqual((done.returncode, rows['git identity']['state']), (0, 'ok'))

    # ---- 5: the runner

    def test_the_runner_command_must_be_on_path(self):
        folder = self.project(HERMES + ROUTES + PRICES)
        os.remove(os.path.join(self.bin, 'hermes'))
        done, rows = self.states(folder)
        self.assertEqual((done.returncode, rows['runner command']['state']), (1, 'FAIL'))
        self.assertIn('hermes', rows['runner command']['detail'])
        self.assertEqual(rows['runner profile']['state'], 'skipped')

    def test_a_named_profile_must_be_in_the_list_as_a_whole_word_of_its_first_column(self):
        folder = self.project(HERMES + ROUTES + PRICES)
        for text, state in (('NAME  MODEL\n  workers-old   m\n  xworkers   m\n  workers2  m\n', 'FAIL'),
                            ('NAME  MODEL\n default   m\n workers   workers-model\n', 'ok'),
                            ('NAME  MODEL\n * workers   m\n', 'ok'),
                            ('NAME  MODEL\n  other   workers\n', 'FAIL'),   # the name in another column is not the profile
                            ('', 'FAIL')):
            with open(self.list, 'w') as handle:
                handle.write(text)
            done, rows = self.states(folder)
            self.assertEqual(rows['runner profile']['state'], state, text)
            self.assertEqual(done.returncode, 1 if state == 'FAIL' else 0, text)
        self.assertIn("'workers'", rows['runner profile']['detail'])

    def test_a_profile_listing_that_fails_is_skipped_with_its_first_line(self):
        folder = self.project(HERMES + ROUTES + PRICES)
        done, rows = self.states(folder, FAKE_LIST_FAIL='1')
        self.assertEqual(rows['runner profile']['state'], 'skipped')
        self.assertIn('boom: no profiles here', rows['runner profile']['detail'])
        self.assertNotIn('second line', rows['runner profile']['detail'])
        self.assertEqual(done.returncode, 0)

    def test_no_profile_named_is_ok(self):
        folder = self.project('[runner]\nname = "hermes"\n' + ROUTES + PRICES)
        done, rows = self.states(folder, FAKE_LIST_FAIL='1')
        self.assertEqual(rows['runner profile']['state'], 'ok')

    def test_the_claude_code_runner_needs_its_binary(self):
        text = '[runner]\nname = "claude-code"\n[routes]\ndefault = "sonnet"\nreview = "opus"\nui = "opus"\n'
        folder = self.project(text + '[runner.claude_code]\nbinary = "claude-not-here"\n')
        done, rows = self.states(folder)
        self.assertEqual((done.returncode, rows['runner command']['state']), (1, 'FAIL'))
        self.assertIn('claude-not-here', rows['runner command']['detail'])
        script(os.path.join(self.bin, 'claude-here'), '#!/bin/sh\nexit 0\n')
        folder = self.project(text + '[runner.claude_code]\nbinary = "claude-here"\n', 'second')
        self.assertEqual(self.states(folder)[1]['runner command']['state'], 'ok')
        self.assertNotIn('runner profile', self.states(folder)[1])

    # ---- 6: the routes

    def test_a_placeholder_route_fails_with_the_engines_own_sentence(self):
        folder = self.project(HERMES + '[routes]\ndefault = "coder-model@stub-provider"\n' + PRICES)
        done, rows = self.states(folder)
        self.assertEqual((done.returncode, rows['routes']['state']), (1, 'FAIL'))
        self.assertIn('still a placeholder', rows['routes']['detail'])
        self.assertIn('review = "model@provider"', rows['routes']['detail'])

    def test_a_missing_price_is_ok_with_a_note_not_a_failure(self):
        folder = self.project(HERMES + ROUTES)
        done, rows = self.states(folder)
        self.assertEqual((done.returncode, rows['prices']['state']), (0, 'ok'))
        self.assertIn('cost will be not known', rows['prices']['detail'])
        self.assertIn('coder-model', rows['prices']['detail'])

    # ---- 7: the sealed store

    def test_the_sealed_store_is_checked_when_hidden_tests_are_set(self):
        folder = self.project(HERMES + ROUTES + PRICES + '[tasks]\nhidden_tests = "tests/hidden"\n')
        done, rows = self.states(folder)   # the store is not made yet: its place can be
        self.assertEqual((done.returncode, rows['sealed store']['state']), (0, 'ok'))
        self.assertFalse(os.path.exists(self.sealed), 'doctor makes no store')
        os.makedirs(self.sealed)
        self.assertEqual(self.states(folder)[1]['sealed store']['state'], 'ok')
        self.assertEqual(os.listdir(self.sealed), [])
        os.chmod(self.sealed, stat.S_IRUSR | stat.S_IXUSR)
        self.addCleanup(os.chmod, self.sealed, 0o700)
        if os.geteuid() != 0:
            done, rows = self.states(folder)
            self.assertEqual((done.returncode, rows['sealed store']['state']), (1, 'FAIL'))
            self.assertIn('sealed store', rows['sealed store']['detail'])

    def test_a_store_that_cannot_be_made_fails(self):
        folder = self.project(HERMES + ROUTES + PRICES + '[tasks]\nhidden_tests = "tests/hidden"\n')
        blocker = os.path.join(self.home, 'a-file')
        open(blocker, 'w').close()
        done, rows = self.states(folder, PANGOLOOP_SEALED=os.path.join(blocker, 'store'))
        self.assertEqual((done.returncode, rows['sealed store']['state']), (1, 'FAIL'))

    # ---- 8: live

    def live_log(self):
        with open(self.log) as handle:
            return [json.loads(line) for line in handle]

    def test_live_asks_every_distinct_route_once_the_way_a_worker_is_started(self):
        folder = self.project('[runner]\nname = "hermes"\n\n[runner.hermes]\nprofile = "workers"\ntoolsets = "file,terminal,extra-tools"\n\n[isolation]\nmode = "off"\n\n'
                              + ROUTES + PRICES)
        done, rows = self.states(folder, '--live')
        self.assertEqual(done.returncode, 0, done.stdout)
        live = {name: row for name, row in rows.items() if name.startswith('live ')}
        self.assertEqual(len(live), 3)
        self.assertEqual({row['state'] for row in live.values()}, {'ok'})
        calls = self.live_log()
        self.assertEqual(sorted(call['argv'][call['argv'].index('-m') + 1] for call in calls), ['coder-model', 'reviewer-model', 'ui-model-stub'])
        tools = {call['argv'][call['argv'].index('-m') + 1]: call['argv'][call['argv'].index('-t') + 1] for call in calls}
        self.assertEqual(tools, {'coder-model': 'file,terminal,extra-tools', 'reviewer-model': 'file,terminal,extra-tools',
                                 'ui-model-stub': 'file,terminal,extra-tools,vision'})
        for call in calls:
            self.assertEqual(call['profile'], 'workers')
            self.assertTrue(call['git'], 'a scratch git repository')
            self.assertTrue(call['cwd'].startswith(os.path.realpath(self.tmp)), call['cwd'])
            self.assertFalse(call['cwd'].startswith(os.path.realpath(folder)))
        self.assertEqual(os.listdir(self.tmp), [], 'the scratch folder is removed afterwards')

    def test_routes_that_share_a_model_are_asked_once(self):
        folder = self.project(HERMES + '[routes]\ndefault = "coder-model@stub-provider"\nreview = "coder-model@stub-provider"\n'
                              'ui = "ui-model-stub@stub-provider"\n' + PRICES)
        done, rows = self.states(folder, '--live')
        self.assertEqual(len(self.live_log()), 2)
        self.assertEqual(len([name for name in rows if name.startswith('live ')]), 2)

    def test_live_a_wrong_answer_fails_and_names_the_route(self):
        folder = self.project(HERMES + ROUTES + PRICES)
        done, rows = self.states(folder, '--live', FAKE_WRONG_MODELS='reviewer-model')
        self.assertEqual(done.returncode, 1)
        failed = [row for row in rows.values() if row['state'] == 'FAIL']
        self.assertEqual(len(failed), 1)
        self.assertIn('reviewer-model@stub-provider', failed[0]['detail'])
        self.assertIn('READY', failed[0]['detail'])
        self.assertIn('I am not ready', failed[0]['detail'])
        self.assertEqual(os.listdir(self.tmp), [])

    def test_live_a_failing_session_shows_the_exit_status_and_the_first_line_of_the_error(self):
        folder = self.project(HERMES + ROUTES + PRICES)
        done, rows = self.states(folder, '--live', FAKE_ERR='no such provider: stub-provider', FAKE_EXIT='7', FAKE_ERR_MODELS='ui-model-stub')
        self.assertEqual(done.returncode, 1)
        failed = [row for row in rows.values() if row['state'] == 'FAIL']
        self.assertEqual(len(failed), 1)
        self.assertIn('ui-model-stub@stub-provider', failed[0]['detail'])
        self.assertIn('exit status 7', failed[0]['detail'])
        self.assertIn('no such provider: stub-provider', failed[0]['detail'])
        self.assertNotIn('more', failed[0]['detail'])
        self.assertEqual(os.listdir(self.tmp), [], 'the scratch folder is removed after a failure too')

    def test_live_a_failing_session_that_says_why_in_its_answer_is_quoted(self):
        folder = self.project(HERMES + ROUTES + PRICES)
        done, rows = self.states(folder, '--live', FAKE_ERR='Session: local-123', FAKE_EXIT='1', FAKE_ERR_MODELS='coder-model',
                                 FAKE_SAID='No usable credentials found for the provider.\nSet the key in the profile.')
        failed = [row for row in rows.values() if row['state'] == 'FAIL']
        self.assertEqual(len(failed), 1, rows)
        self.assertIn("exit status 1 and said: 'No usable credentials found for the provider. Set the key in the profile.'", failed[0]['detail'])
        self.assertIn('Session: local-123', failed[0]['detail'])

    def test_live_skips_a_placeholder_route_and_costs_nothing_for_it(self):
        folder = self.project(HERMES + '[routes]\ndefault = "coder-model@stub-provider"\n' + PRICES)
        done, rows = self.states(folder, '--live')
        self.assertEqual(rows['routes']['state'], 'FAIL')
        skipped = [row for name, row in rows.items() if name.startswith('live ') and row['state'] == 'skipped']
        self.assertTrue(skipped)
        self.assertEqual(len(self.live_log()), 1)   # only the route that is not a placeholder


if __name__ == '__main__':
    unittest.main()
