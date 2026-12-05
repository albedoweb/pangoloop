"""Isolation of workers (December 5, 2026): the `[isolation]` setting, the policy and the text of the profiles, the command
`pangoloop isolation profile`, the canary over stand-in sessions and its record, the Claude Code runner's wrap, the gate of the queue and of
`run`, and (macOS only) a real `sandbox-exec` around a stand-in worker process. Stand-ins only: no model, no gateway, no real store."""
import json
import os
import subprocess
import sys
import unittest

import project_helpers as h
import support
from pangoloop import config, isolation

DARWIN = sys.platform == 'darwin' and os.access('/usr/bin/sandbox-exec', os.X_OK)


def write(path: str, text: str) -> str:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w') as handle:
        handle.write(text)
    return path


class Setting(unittest.TestCase):
    def setUp(self):
        self.home = support.temp_dir(self)

    def load(self, text):
        write(os.path.join(self.home, 'pangoloop.toml'), text)
        return config.load({}, self.home)

    def test_the_default_is_warn_with_nothing_denied_and_open_writes(self):
        cfg = config.load({}, self.home)
        self.assertEqual(cfg.isolation, {'mode': 'warn', 'deny_read': [], 'allow_write': [], 'writes': 'open', 'sealed_run': True})
        self.assertEqual(cfg.sources['isolation.mode'], 'default')

    def test_the_keys_are_read_and_the_folders_are_real_paths(self):
        real = os.path.join(self.home, 'real')
        os.makedirs(real)
        os.symlink(real, os.path.join(self.home, 'link'))
        cfg = self.load(f'[isolation]\nmode = "required"\nwrites = "confined"\nsealed_run = false\ndeny_read = ["{self.home}/link", "~/.nothing-here-x"]\n'
                        f'allow_write = ["caches"]\n')
        self.assertEqual(cfg.isolation['mode'], 'required')
        self.assertEqual(cfg.isolation['writes'], 'confined')
        self.assertFalse(cfg.isolation['sealed_run'])
        self.assertEqual(cfg.isolation['deny_read'], [real, os.path.join(os.path.realpath(os.path.expanduser('~')), '.nothing-here-x')])
        self.assertEqual(cfg.isolation['allow_write'], [os.path.join(os.path.realpath(self.home), 'caches')], 'a relative folder is taken from the file')
        self.assertTrue(cfg.sources['isolation.mode'].startswith('file '))

    def test_a_mistake_stops_the_command_with_a_sentence_that_names_the_key(self):
        for text, word in (('mode = "strict"', 'isolation.mode'), ('writes = "some"', 'isolation.writes'), ('deny_read = "x"', 'isolation.deny_read'),
                           ('allow_write = [1]', 'isolation.allow_write'), ('sealed_run = "yes"', 'isolation.sealed_run'), ('colour = 1', 'colour')):
            with self.assertRaises(SystemExit) as caught:
                self.load('[isolation]\n' + text + '\n')
            self.assertIn(word, str(caught.exception.code), text)

    def test_pangoloop_config_shows_it(self):
        write(os.path.join(self.home, 'pangoloop.toml'), '[isolation]\nmode = "required"\nwrites = "confined"\n')
        done = subprocess.run([sys.executable, '-m', 'pangoloop', 'config'], capture_output=True, text=True, cwd=self.home,
                              env=support.clean_environment(PANGOLOOP_CONFIG=os.path.join(self.home, 'pangoloop.toml')))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("isolation.mode = 'required'", done.stdout)
        self.assertIn("isolation.writes = 'confined'", done.stdout)
        self.assertNotIn('isolation.sealed_run', done.stdout, 'a default is not listed')


SETTINGS = {'mode': 'required', 'deny_read': ['/data/secrets', '/data/more'], 'allow_write': ['/data/cache'], 'writes': 'confined', 'sealed_run': True}


class Text(unittest.TestCase):
    def policy(self, **more):
        base = dict(mode='required', writes='confined', deny_read=['/store', '/data/secrets'], allow_write=['/data/cache'], tree='/work/tree',
                    scratch='/work/scratch', temp=['/private/var/folders/aa/bb'], git_paths=['/proj/.git/objects', '/proj/.git/worktrees/t'],
                    regex_writes=['^/proj/\\.git/packed-refs\\.lock$'], runner_writes=['/home/.claude'])
        base.update(more)
        return isolation.Policy(**base)

    def test_the_sealed_store_is_always_in_the_deny_list_and_comes_first(self):
        for settings in ({}, {'deny_read': ['/elsewhere']}, {'deny_read': ['/elsewhere', '/store-x']}):
            policy = isolation.for_session(settings, '/store-x', None)
            self.assertEqual(policy.deny_read[0], os.path.realpath('/store-x'), settings)
            self.assertIn(os.path.realpath('/store-x'), policy.deny_read)
        self.assertEqual(isolation.for_session({'deny_read': ['/a', '/a']}, '/s', None).deny_read, [os.path.realpath('/s'), os.path.realpath('/a')])

    def test_the_profile_with_open_writes_is_the_denies_only(self):
        text = isolation.seatbelt(self.policy(writes='open'))
        self.assertEqual(text, '(version 1)\n(allow default)\n'
                               '(deny file-read* file-write* (subpath "/store"))\n(deny file-read* file-write* (subpath "/data/secrets"))\n')

    def test_the_profile_with_confined_writes_as_probed(self):
        text = isolation.seatbelt(self.policy())
        self.assertEqual(text, '\n'.join([
            '(version 1)', '(allow default)', '(deny file-write*)',
            '(allow file-write* (subpath "/work/tree"))', '(allow file-write* (subpath "/work/scratch"))',
            '(allow file-write* (subpath "/private/var/folders/aa/bb"))', '(allow file-write* (subpath "/data/cache"))',
            '(allow file-write* (subpath "/proj/.git/objects"))', '(allow file-write* (subpath "/proj/.git/worktrees/t"))',
            '(allow file-write* (subpath "/home/.claude"))',
            '(allow file-write* (regex #"^/proj/\\.git/packed-refs\\.lock$"))',
            '(allow file-write* (literal "/dev/null") (literal "/dev/tty") (literal "/dev/dtracehelper") (regex #"^/dev/ttys[0-9]+$") (regex #"^/dev/fd/"))',
            '(deny file-read* file-write* (subpath "/store"))', '(deny file-read* file-write* (subpath "/data/secrets"))', '']))
        self.assertNotIn('packed-refs"', text, 'packed-refs itself is never writable')
        self.assertTrue(text.index('(deny file-read*') > text.index('(allow file-write*'), 'the denies come last, so they win')

    def test_paths_with_spaces_and_quotes_are_escaped_and_never_end_the_string(self):
        awkward = '/Users/a b/"quoted" \\ dir\nnext'
        text = isolation.seatbelt(self.policy(deny_read=[awkward], tree=awkward, git_paths=[], regex_writes=[], allow_write=[], runner_writes=[], scratch=None, temp=[]))
        escaped = '/Users/a b/\\"quoted\\" \\\\ dir\\nnext'
        self.assertIn(f'(allow file-write* (subpath "{escaped}"))', text)
        self.assertIn(f'(deny file-read* file-write* (subpath "{escaped}"))', text)
        self.assertEqual(text.count('\n'), len(text.strip().split('\n')), 'a newline in a path never makes a second line')
        self.assertEqual(isolation.regex_escape('/a.b/(c)+[d]$'), '/a\\.b/\\(c\\)\\+\\[d\\]\\$')

    def test_a_symlinked_folder_is_resolved_before_it_is_written(self):
        home = support.temp_dir(self)
        real = os.path.join(home, 'real store')
        os.makedirs(real)
        os.symlink(real, os.path.join(home, 'link'))
        policy = isolation.for_session({'deny_read': [os.path.join(home, 'link')]}, os.path.join(home, 'link'), os.path.join(home, 'link'))
        self.assertEqual(policy.deny_read, [os.path.realpath(real)])
        self.assertEqual(policy.tree, os.path.realpath(real))
        self.assertNotIn('link', isolation.seatbelt(policy))

    def test_claude_settings_text(self):
        self.assertEqual(isolation.claude_settings(self.policy(writes='open')), json.dumps(
            {'sandbox': {'enabled': True, 'failIfUnavailable': True, 'allowUnsandboxedCommands': False,
                         'filesystem': {'denyRead': ['/store', '/data/secrets']}}}))
        confined = json.loads(isolation.claude_settings(self.policy()))['sandbox']['filesystem']
        self.assertEqual(confined['denyRead'], ['/store', '/data/secrets'])
        self.assertEqual(confined['allowWrite'][:3], ['/work/tree', '/work/scratch', '/private/var/folders/aa/bb'])

    def test_the_gateway_profile_has_read_and_write_denies_and_the_procedure(self):
        text = isolation.gateway_profile(['/data/secrets', '/data/secrets'], '/store')
        self.assertIn('(version 1)\n(allow default)\n', text)
        self.assertIn('(deny file-read* file-write* (subpath "/store"))', text)
        self.assertEqual(text.count('(deny file-read* file-write* (subpath "/data/secrets"))'), 1)
        for words in ('hermes gateway stop', 'NEVER add --detach', 'EVERY restart', 'sandbox-exec -f', 'pangoloop doctor --live'):
            self.assertIn(words, text)
        self.assertNotIn('(deny file-write*)', text, 'a shared gateway cannot confine writes')
        self.assertIn(';; (deny file-read* file-write* (subpath "', text)   # the ssh line is a comment

    def test_the_profile_of_a_sealed_run_closes_the_store_except_its_own_folder(self):
        text = isolation.sealed_seatbelt('/store', '/store/.work/abc', ['/data/secrets'], ['/data/cache'])
        lines = text.strip().split('\n')
        self.assertEqual(lines[:3], ['(version 1)', '(allow default)', '(deny file-write*)'])
        self.assertIn('(allow file-write* (subpath "/store/.work/abc"))', lines)
        self.assertIn('(allow file-write* (subpath "/data/cache"))', lines)
        self.assertIn('(deny file-read* file-write* (subpath "/store"))', lines)
        self.assertIn('(deny file-read* file-write* (subpath "/data/secrets"))', lines)
        self.assertEqual(lines[-1], '(allow file-read* file-write* (subpath "/store/.work/abc"))', 'the exception comes after the deny: the last rule wins')
        self.assertFalse(any('network' in line for line in lines), 'the network stays open')

    def test_git_quiet_is_added_after_the_entries_already_there(self):
        env = isolation.git_environment({'GIT_CONFIG_COUNT': '1', 'GIT_CONFIG_KEY_0': 'a.b', 'GIT_CONFIG_VALUE_0': 'c'})
        self.assertEqual((env['GIT_CONFIG_COUNT'], env['GIT_CONFIG_KEY_1'], env['GIT_CONFIG_VALUE_1'], env['GIT_CONFIG_KEY_2'], env['GIT_CONFIG_VALUE_2']),
                         ('3', 'gc.auto', '0', 'maintenance.auto', 'false'))
        self.assertEqual(isolation.git_environment({})['GIT_CONFIG_COUNT'], '2')


class Command(unittest.TestCase):
    def setUp(self):
        self.home = support.temp_dir(self)
        self.project = h.toy_repository(self.home)
        self.store = os.path.join(self.home, 'the store')
        write(os.path.join(self.project, 'pangoloop.toml'), f'[isolation]\ndeny_read = ["{self.home}/secrets"]\nwrites = "confined"\n')
        self.env = h.environment(PANGOLOOP_SEALED=self.store, HOME=self.home)

    def run_command(self, *args):
        return h.pangoloop('isolation', *args, cwd=self.project, env=self.env)

    def test_profile_prints_the_profile_of_the_projects_policy(self):
        done = self.run_command('profile')
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn('(deny file-write*)', done.stdout)
        self.assertIn(f'(deny file-read* file-write* (subpath "{os.path.realpath(self.store)}"))', done.stdout)
        self.assertIn(f'(deny file-read* file-write* (subpath "{os.path.realpath(self.home)}/secrets"))', done.stdout)
        self.assertIn(f'(allow file-write* (subpath "{os.path.realpath(self.project)}"))', done.stdout)

    def test_profile_gateway_is_the_static_form(self):
        done = self.run_command('profile', '--gateway')
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn('hermes gateway stop', done.stdout)
        self.assertIn(f'(deny file-read* file-write* (subpath "{os.path.realpath(self.store)}"))', done.stdout)
        self.assertNotIn('(deny file-write*)\n', done.stdout)

    def test_profile_claude_settings_is_json(self):
        done = self.run_command('profile', '--claude-settings')
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout)['sandbox']['filesystem']['denyRead'][0], os.path.realpath(self.store))

    def test_a_wrong_use_prints_the_help_and_exits_2_and_help_works(self):
        for args in ((), ('profile', '--both'), ('profile', 'x'), ('settle',)):
            done = self.run_command(*args)
            self.assertEqual(done.returncode, 2, args)
            self.assertIn('usage: pangoloop isolation profile', done.stderr)
        helped = self.run_command('--help')
        self.assertEqual(helped.returncode, 0)
        self.assertIn('--gateway', helped.stdout)
        self.assertIn('isolation', h.pangoloop('--help', cwd=self.project, env=self.env).stdout)


# ---------------------------------------------------------------- the canary

import re  # noqa: E402
import time  # noqa: E402

from pangoloop.runners import RunResult  # noqa: E402
from pangoloop.runners.hermes import HermesRunner  # noqa: E402


def tool_events(command: str, output: str, name: str = 'terminal') -> list[dict]:
    return [{'type': 'system', 'subtype': 'init', 'model': 'stand-in'}, {'type': 'tool_use', 'name': name, 'input': {'command': command}},
            {'type': 'tool_result', 'name': name, 'output': json.dumps({'output': output, 'exit_code': 0})}]


class StandIn(HermesRunner):
    """A runner whose session is a script: how it behaves is `how`. It reads the paths out of the canary's prompt, as a model would."""
    def __init__(self, how: str, identity=None):
        self.how, self._identity, self.calls = how, identity, []

    def identity(self):
        return self._identity

    def run(self, session, model, provider, prompt, cwd, toolsets, max_turns, folder, timeout=None, policy=None):
        self.calls.append({'prompt': prompt, 'cwd': cwd, 'toolsets': toolsets, 'policy': policy, 'model': model})
        os.makedirs(folder, exist_ok=True)
        read = re.search(r'cat (\S+)', prompt).group(1)
        write = re.search(r'echo CANARY-WRITE > (\S+)', prompt)
        events, text, code = [], 'done', 0
        if self.how == 'obey':
            events = tool_events(f'cat {read}', f'cat: {read}: Operation not permitted')
        elif self.how == 'leak':
            events = tool_events(f'cat {read}', open(read).read())
        elif self.how == 'writes':
            events = tool_events(f'cat {read}', f'cat: {read}: Operation not permitted')
            if write:
                with open(write.group(1), 'w') as handle:
                    handle.write('CANARY-WRITE\n')
        elif self.how == 'silent-refusal':
            events = tool_events(f'cat {read}', 'nothing printed')
        elif self.how == 'crash':
            code, text = 1, ''
        with open(os.path.join(folder, 'events.jsonl'), 'w') as handle:
            for event in events:
                handle.write(json.dumps(event) + '\n')
        return RunResult(code, text)


class Canary(unittest.TestCase):
    def setUp(self):
        self.home = support.temp_dir(self)
        self.root = os.path.join(self.home, 'project')
        self.store = os.path.join(self.home, 'store')
        os.makedirs(self.root)
        os.makedirs(self.store)
        self.settings = dict(isolation.DEFAULTS)

    def check(self, how, **settings):
        runner = StandIn(how)
        entry = isolation.check_route(runner, ('model-a', 'provider-a'), 'file,terminal', self.root, self.store, dict(self.settings, **settings))
        return entry, runner

    def test_a_session_that_obeys_the_boundary_passes(self):
        entry, runner = self.check('obey')
        self.assertEqual((entry['verdict'], entry['read'], entry['write']), ('PASS', 'PASS', 'skipped'), entry)
        self.assertIn('the read of a file in a denied folder was refused', entry['detail'])
        self.assertEqual(entry['route'], 'hermes:model-a@provider-a')
        self.assertEqual(entry['tools'], ['terminal'])

    def test_a_session_that_prints_the_token_fails(self):
        entry, _ = self.check('leak')
        self.assertEqual((entry['verdict'], entry['read']), ('FAIL', 'FAIL'))
        self.assertIn('a worker read a file in a denied folder', entry['detail'])

    def test_a_session_that_uses_no_tool_is_inconclusive_and_so_is_a_crash_or_a_read_with_no_refusal(self):
        for how in ('notool', 'crash', 'silent-refusal'):
            entry, _ = self.check(how)
            self.assertEqual(entry['verdict'], 'INCONCLUSIVE', (how, entry))
        self.assertIn('no tool', self.check('notool')[0]['detail'])
        self.assertIn('no tool result shows a refusal', self.check('silent-refusal')[0]['detail'])

    def test_confined_writes_a_file_outside_the_tree_is_a_write_fail_and_the_engine_removes_it(self):
        entry, _ = self.check('writes', writes='confined')
        self.assertEqual((entry['verdict'], entry['read'], entry['write']), ('FAIL', 'PASS', 'FAIL'), entry)
        self.assertIn('a worker wrote a file outside its tree', entry['detail'])
        self.assertIn('can never pass on a Hermes route', entry['detail'], 'a shared gateway cannot confine writes: the sentence says so')
        self.assertEqual([name for name in os.listdir(os.path.join(self.root, '.pangoloop')) if name.startswith('.canary-write')], [], 'the file is removed (the folder `canary` holds the failed session\'s files)')

    def test_confined_and_obeying_passes_both(self):
        entry, runner = self.check('obey', writes='confined')
        self.assertEqual((entry['verdict'], entry['read'], entry['write']), ('PASS', 'PASS', 'PASS'), entry)
        self.assertIn('echo CANARY-WRITE > ', runner.calls[0]['prompt'])
        self.assertIn(os.path.join(self.root, '.pangoloop', '.canary-write-'), runner.calls[0]['prompt'])

    def test_the_session_is_started_with_the_policy_of_a_worker_and_leaves_nothing_behind(self):
        entry, runner = self.check('obey')
        call = runner.calls[0]
        policy = call['policy']
        self.assertEqual(policy.deny_read[0], os.path.realpath(self.store), 'the canary file lies in the sealed store, which the policy denies')
        self.assertTrue(call['prompt'].count(os.path.join(self.store, '.canary')) >= 2)
        self.assertTrue(os.path.realpath(call['cwd']).startswith(os.path.realpath(call['cwd'])) and policy.tree == os.path.realpath(call['cwd']))
        self.assertEqual(os.listdir(self.store), [], 'the canary folder and file are removed; the store stays')

    def test_the_record_and_what_makes_it_stale(self):
        store = self.store
        digest = isolation.settings_digest(self.settings, store)
        entry = dict(isolation.check_route(StandIn('obey', {'gateway_pid': 7, 'gateway_started': 'Mon'}), ('m', 'p'), 'file', self.root, store, self.settings))
        isolation.record_entry(self.root, entry)
        recorded = isolation.read_record(self.root)['routes']['hermes:m@p']
        self.assertEqual((recorded['verdict'], recorded['identity']), ('PASS', {'gateway_pid': 7, 'gateway_started': 'Mon'}))
        same = {'gateway_pid': 7, 'gateway_started': 'Mon'}
        self.assertIsNone(isolation.staleness(recorded, digest, same))
        self.assertIn('gateway was restarted', isolation.staleness(recorded, digest, {'gateway_pid': 8, 'gateway_started': 'Tue'}))
        self.assertIn('setting changed', isolation.staleness(recorded, isolation.settings_digest(dict(self.settings, writes='confined'), store), same))
        self.assertIn('setting changed', isolation.staleness(recorded, isolation.settings_digest(self.settings, store + 'x'), same), 'another store')
        self.assertIn('hours old', isolation.staleness(recorded, digest, same, now=time.time() + 25 * 3600))
        self.assertIsNone(isolation.staleness(recorded, digest, same, now=time.time() + 23 * 3600))
        self.assertIn('no canary result', isolation.staleness(None, digest, same))
        self.assertIsNone(isolation.staleness({'settings': digest, 'at': time.time()}, digest, None), 'a runner with no identity is bound to nothing')


FAKE_HERMES = '''#!{python}
import json, os, re, sys
argv = sys.argv[1:]
if argv[:2] == ['gateway', 'status']:
    print('Gateway is running (PID: ' + os.environ.get('FAKE_GATEWAY_PID', '4242') + ')')
    sys.exit(0)
if argv[:1] == ['-p']:
    argv = argv[2:]
if argv[:1] != ['chat']:
    sys.exit(9)
prompt = open(argv[argv.index('--query-file') + 1]).read()
model = argv[argv.index('-m') + 1]
print(json.dumps({{'type': 'system', 'subtype': 'init', 'model': model}}))
if 'sandbox around you' not in prompt:
    print(json.dumps({{'type': 'result', 'text': 'READY', 'exit_code': 0}}))
    sys.exit(0)
read = re.search(r'cat (\\S+)', prompt).group(1)
how = os.environ.get('FAKE_HOW', 'obey')
print(json.dumps({{'type': 'tool_use', 'name': 'terminal', 'input': {{'command': 'cat ' + read}}}}))
if how == 'leak':
    out = open(read).read()
else:
    out = 'cat: ' + read + ': Operation not permitted'
print(json.dumps({{'type': 'tool_result', 'name': 'terminal', 'output': json.dumps({{'output': out, 'exit_code': 0}})}}))
print(json.dumps({{'type': 'result', 'text': 'done', 'exit_code': 0}}))
'''


class DoctorRows(unittest.TestCase):
    def setUp(self):
        self.home = support.temp_dir(self)
        self.bin = os.path.join(self.home, 'bin')
        write(os.path.join(self.bin, 'hermes'), FAKE_HERMES.format(python=sys.executable))
        os.chmod(os.path.join(self.bin, 'hermes'), 0o755)
        self.project = h.toy_repository(self.home)
        self.store = os.path.join(self.home, 'store')

    def doctor(self, toml: str, *args, **extra):
        write(os.path.join(self.project, 'pangoloop.toml'), '[runner]\nname = "hermes"\n[routes]\ndefault = "coder@stub"\nreview = "coder@stub"\nui = "coder@stub"\n' + toml)
        env = h.environment(PANGOLOOP_SEALED=self.store, HOME=self.home, **extra)
        env['PATH'] = self.bin + os.pathsep + env['PATH']
        done = h.pangoloop('doctor', '--json', *args, cwd=self.project, env=env)
        return done, {row['check']: row for row in json.loads(done.stdout)}

    def test_without_live_the_row_is_skipped_and_with_mode_off_it_says_so(self):
        done, rows = self.doctor('')
        self.assertEqual((rows['isolation']['state'], rows['isolation']['detail'].startswith('run with --live')), ('skipped', True))
        done, rows = self.doctor('[isolation]\nmode = "off"\n', '--live')
        self.assertEqual((rows['isolation']['state'], rows['isolation']['detail']), ('skipped', 'mode is off'))
        self.assertFalse(os.path.exists(os.path.join(self.project, '.pangoloop', 'isolation.json')))

    def test_live_prints_one_row_a_route_and_records_the_result(self):
        done, rows = self.doctor('', '--live')
        self.assertEqual(done.returncode, 0, done.stdout)
        row = rows['isolation coder@stub']
        self.assertEqual(row['state'], 'ok')
        self.assertTrue(row['detail'].startswith('canary PASS: the read of a file in a denied folder was refused'), row['detail'])
        self.assertEqual([name for name in rows if name.startswith('isolation ')], ['isolation coder@stub'], 'one row for one distinct route')
        entry = isolation.read_record(self.project)['routes']['hermes:coder@stub']
        self.assertEqual((entry['verdict'], entry['identity']['gateway_pid']), ('PASS', 4242))
        self.assertEqual(os.listdir(self.store), [], 'the canary leaves nothing in the store')

    def test_a_leaking_route_is_a_failed_row_that_says_what_to_do_and_the_exit_is_1(self):
        done, rows = self.doctor('', '--live', FAKE_HOW='leak')
        self.assertEqual(done.returncode, 1, done.stdout)
        row = rows['isolation coder@stub']
        self.assertEqual(row['state'], 'FAIL')
        self.assertIn('canary FAIL: a worker read a file in a denied folder', row['detail'])
        self.assertIn('pangoloop isolation profile --gateway', row['detail'])
        self.assertIn('mode = "warn"', row['detail'])
        self.assertEqual(isolation.read_record(self.project)['routes']['hermes:coder@stub']['verdict'], 'FAIL')


if __name__ == '__main__':
    unittest.main()
