"""Four small changes of the seal and the task runs: the seal texts for a compiled language (`tests_compile_on_base = "may-fail"`),
`[tasks] check_retries`, `<role>.add.md` additions to a role, and the run folder of a seal that did not seal kept in the store."""
import contextlib
import io
import os
import re
import tomllib
import unittest

import project_helpers as h
import support
import test_task_stages as ts
from pangoloop import config, preflight, roles, sealed, taskstages
from test_tests_compile import FAILING, MAY_FAIL, Scene3


def setUpModule():
    support.quiet_resource_warnings()


class CompiledLanguageSealTexts(unittest.TestCase):
    def test_with_may_fail_the_writer_and_the_reader_are_told_a_compile_failure_is_the_proof(self):
        s = Scene3(self, MAY_FAIL)
        done = s.seal()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        writer, reader = s.prompt_of('hidden-tests'), s.prompt_of('read-tests')
        self.assertIn('may fail to COMPILE on the base', writer)
        self.assertIn("the compiler's own text that names the missing item", writer)
        self.assertIn('never a file, a line number, or a count', writer)
        self.assertIn('does not compile on the base only because it uses a name the task statement says the task adds is NOT a finding', reader)
        self.assertIn('the tolerated compile result shown to you is expected', reader)

    def test_without_it_the_texts_are_as_they_were(self):
        s = Scene3(self, FAILING.replace('python3 \\"$COMPILE_PY\\"', 'python3 \\"$GOOD_PY\\"'))
        done = s.seal()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        for node in ('hidden-tests', 'read-tests'):
            text = s.prompt_of(node)
            self.assertNotIn('COMPILE on the base', text)
            self.assertNotIn('is NOT a finding', text)

    def test_the_proof_accepts_a_compile_failure_that_holds_the_stated_compiler_text(self):
        home = support.temp_dir(self)
        folder = os.path.join(home, 'hidden')
        os.makedirs(folder)
        with open(os.path.join(folder, taskstages.REASON_FILE), 'w') as handle:
            handle.write('criterion 1: error[E0425]: cannot find function `new_api` in this scope\n')
        command = 'echo "error[E0425]: cannot find function \\`new_api\\` in this scope" >&2; exit 101'
        said = io.StringIO()
        with contextlib.redirect_stdout(said):
            code = taskstages.base_reason([folder, '--mode', 'required', '--', command])
        self.assertEqual(code, 0, said.getvalue())
        other = 'echo "error[E0432]: unresolved import" >&2; exit 101'
        said = io.StringIO()
        with contextlib.redirect_stdout(said):
            code = taskstages.base_reason([folder, '--mode', 'required', '--', other])
        self.assertEqual(code, 1, 'a compile failure for another reason is still refused')


class CheckRetries(unittest.TestCase):
    def run_plan(self, retries, command):
        folder, env = h.make_project(self)
        if retries is not None:
            with open(os.path.join(folder, 'pangoloop.toml'), 'a') as handle:
                handle.write(f'\n[tasks]\ncheck_retries = {retries}\n')
        plan = h.SCRIPT_PLAN.replace('- VERIFY: `true`', f'- VERIFY: `{command}`\n- fix_rounds: 0')
        h.write_plan(folder, 'checks.md', plan)
        h.git(folder, 'add', '-A')
        h.git(folder, 'commit', '-q', '-m', 'plan')
        done = h.pangoloop('run', 'checks', cwd=folder, env=env)
        name = re.match(r'run: (checks-\d{8}-\d{6})\n', done.stdout)
        self.assertTrue(name, done.stdout + done.stderr)
        result = h.read_json(os.path.join(folder, '.pangoloop', 'runs', name.group(1), 'result.json'))
        return done, result

    def flaky(self):
        counter = os.path.join(support.temp_dir(self), 'count')
        return f'n=$(cat {counter} 2>/dev/null || echo 0); echo $((n+1)) > {counter}; [ $n -ge 1 ]'

    def test_one_retry_passes_a_command_that_fails_once_and_records_it(self):
        done, result = self.run_plan(1, self.flaky())
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        item = result['acceptance'][0]['commands'][0]
        self.assertEqual(item['exit'], 0)
        self.assertEqual([r['exit'] for r in item['retries']], [1])
        self.assertIn('passed on retry 1', done.stdout)

    def test_no_retries_fails_as_before(self):
        done, result = self.run_plan(None, self.flaky())
        self.assertNotEqual(done.returncode, 0, done.stdout)
        self.assertNotIn('retries', result['acceptance'][0]['commands'][0])

    def test_a_command_that_always_fails_runs_one_more_time_than_the_retries(self):
        counter = os.path.join(support.temp_dir(self), 'count')
        done, result = self.run_plan(2, f'echo x >> {counter}; false')
        self.assertNotEqual(done.returncode, 0, done.stdout)
        with open(counter) as handle:
            self.assertEqual(len(handle.read().split()), 3)
        self.assertEqual(len(result['acceptance'][0]['commands'][0]['retries']), 2)

    def test_the_report_names_the_command_that_passed_only_on_a_retry(self):
        from pangoloop import report
        rounds = report.acceptance_rounds([{'round': 0, 'commands': [{'command': 'make check', 'exit': 0, 'retries': [{'exit': 1, 'seconds': 2}]}]}])
        self.assertTrue(rounds[0]['passed'])
        self.assertEqual(rounds[0]['passed_on_retry'], ['make check'])

    def test_a_wrong_value_is_a_configuration_error(self):
        for value in ('4', '-1', '"two"', 'true'):
            with self.assertRaises(SystemExit) as stop:
                config.parse_tasks({'check_retries': tomllib.loads(f'x = {value}')['x']}, 'pangoloop.toml')
            self.assertIn('tasks.check_retries must be a whole number from 0', str(stop.exception))


class RoleAdditions(unittest.TestCase):
    ROLE = '---\nkind: build\ndescription: a builder\n---\nBuild it.\n'

    def folder(self):
        folder = os.path.join(support.temp_dir(self), 'roles')
        os.makedirs(folder)
        return folder

    def write(self, folder, name, text):
        with open(os.path.join(folder, name), 'w') as handle:
            handle.write(text)

    def node_prompt(self, folder):
        text = ('# Plan\n\n## Nodes\n\n### a\n- label: a\n- kind: build\n- role: maker\n- depends_on: none\n- write_scope: **\n'
                '- TASK: t\n- DELIVERABLE: d\n- SCOPE: s\n- VERIFY: v\n- STOP WHEN: w\n')
        from pangoloop.plan import parse_nodes
        node = parse_nodes(text, roles=roles.load(folder))[0]
        return roles.section(node, '/repo', 'main')

    def test_an_addition_reaches_a_build_node_prompt_after_the_role_text(self):
        folder = self.folder()
        self.write(folder, 'maker.md', self.ROLE)
        self.assertNotIn('Our rule', self.node_prompt(folder), 'no file, no change')
        self.write(folder, 'maker.add.md', 'Our rule: small steps.\n')
        self.assertEqual(sorted(roles.load(folder)), ['maker'], 'the addition is not a role')
        prompt = self.node_prompt(folder)
        self.assertLess(prompt.index('Build it.'), prompt.index('Our rule: small steps.'))

    def test_an_addition_reaches_the_reader_prompt_with_the_shipped_text_and_with_the_projects_own(self):
        folder = self.folder()
        old = os.environ.get('PANGOLOOP_ROLES')
        os.environ['PANGOLOOP_ROLES'] = folder
        self.addCleanup(lambda: os.environ.__setitem__('PANGOLOOP_ROLES', old) if old is not None else os.environ.pop('PANGOLOOP_ROLES', None))
        self.assertNotIn('Our rule', preflight.prompt_for('card.md'))
        self.write(folder, 'reader.add.md', 'Our rule: name the file.\n')
        shipped = preflight.prompt_for('card.md')
        self.assertLess(shipped.index(preflight.BUILTIN_TEXT[-40:]), shipped.index('Our rule: name the file.'))
        self.write(folder, 'reader.md', '---\nkind: review\n---\nRead $FILE closely.\n')
        own = preflight.prompt_for('card.md')
        self.assertIn('Read card.md closely.', own)
        self.assertIn('Our rule: name the file.', own)

    def test_doctor_names_the_additions(self):
        from pangoloop import doctor
        folder, env = h.make_project(self)
        self.assertEqual(doctor.role_additions_check(folder), [])
        self.write(os.path.join(folder, '.pangoloop', 'roles'), 'reviewer.add.md', 'Be brief.\n')
        rows = doctor.role_additions_check(folder)
        self.assertIn('reviewer.add.md', rows[0]['detail'])


class FailedSealFolder(unittest.TestCase):
    def setUp(self):
        home = support.temp_dir(self)
        self.store = os.path.join(home, 'store')
        self.runs = os.path.join(home, 'runs')
        os.makedirs(self.runs)
        old = os.environ.get('PANGOLOOP_SEALED')
        os.environ['PANGOLOOP_SEALED'] = self.store
        self.addCleanup(lambda: os.environ.__setitem__('PANGOLOOP_SEALED', old) if old is not None else os.environ.pop('PANGOLOOP_SEALED', None))

    def run_folder(self, name):
        path = os.path.join(self.runs, name)
        os.makedirs(os.path.join(path, 'workers'))
        with open(os.path.join(path, 'workers', 'answer.md'), 'w') as handle:
            handle.write('hidden text')
        return path

    def test_failed_folders_are_moved_closed_and_pruned_to_five(self):
        kept = [sealed.keep_failed_seal(self.run_folder(f'seal-{number}'), 'tok', 1) for number in range(7)]
        self.assertTrue(all(re.fullmatch(r'failed-seals/tok-r1-\d{8}T\d{6}Z(-\d+)?', item) for item in kept), kept)
        self.assertEqual(len(set(kept)), 7)
        self.assertEqual(os.stat(os.path.join(self.store, 'failed-seals')).st_mode & 0o777, 0)
        left = sealed.failed_seals()
        self.assertEqual(len(left), 5)
        self.assertEqual(['failed-seals/' + name for name in left], kept[2:], 'the oldest two are gone')
        sealed.keep_failed_seal(self.run_folder('other'), 'tok2', 1)
        self.assertEqual(len(sealed.failed_seals()), 6, 'five for each task')
        self.assertFalse(os.path.exists(os.path.join(self.runs, 'seal-0')))
        self.assertEqual(sealed.listing(), [], 'it is no key')
        with self.assertRaises(sealed.Refused):
            sealed.check_key('failed-seals')

    def test_a_seal_that_did_not_seal_moves_its_run_folder_into_the_store_and_says_where(self):
        s = ts.Scene(self)
        done = s.seal(script=s.seal_script(ts.PASSING_ON_BASE))
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertRegex(done.stdout, r'moved into the store as failed-seals/tokenizer-fix-r1-\d{8}T\d{6}Z')
        self.assertIn('pangoloop sealed failed', done.stdout)
        folder = os.path.join(s.store, 'failed-seals')
        self.assertEqual(os.stat(folder).st_mode & 0o777, 0)
        os.chmod(folder, 0o700)
        try:
            self.assertEqual(len(os.listdir(folder)), 1)
        finally:
            os.chmod(folder, 0)
        self.assertFalse(os.path.exists(s.run_folder('seal-tokenizer-fix-r1')))

    def test_a_seal_that_sealed_leaves_no_failed_folder(self):
        s = ts.Scene(self)
        done = s.seal()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertFalse(os.path.exists(os.path.join(s.store, 'failed-seals')))
