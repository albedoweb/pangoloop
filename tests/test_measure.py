"""Requirement cards with measured requirements, `pangoloop task measure`, and the guard on the diff (`pangoloop task diff-guard`):
the card syntax, the command and its record, the plan a card makes, the guard, the run's time limit, and the report lines.

The projects are invented toy projects; every command is a shell one-liner."""
import contextlib
import io
import json
import os
import subprocess
import sys
import unittest

import project_helpers as h
import support
import test_task_stages as ts
from pangoloop import measure, plan, report, tasks

CARD = '''---
id: bot-rate
type: code
title: Tune the sample solver
write_scope: [core/src/]
{extra}---

## Goal
Tune it.

## {section}
1. [measured] The sample solver finds the target in 40 to 65 % of runs.
   command: `{command}`
   n: 200
   band: 40..65
2. [interface] The solver has a `tune` function.
3. [judged] The play looks natural.
4. A plain criterion.

## Constraints
No new dependency.
'''


def card_text(extra='', section='Requirements', command='sh bench/measure/rate.sh alpha'):
    return CARD.format(extra=extra, section=section, command=command)


def write(folder, name, text):
    path = os.path.join(folder, name)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w') as handle:
        handle.write(text)
    return path


def setUpModule():
    support.quiet_resource_warnings()


class Parsing(unittest.TestCase):
    def test_a_good_card_with_every_kind_and_the_header_fields(self):
        extra = ('tests_may_change: [core/tests/table_cases.rs, "core/tests/alpha_*.rs"]\n'
                 'measure_paths: [bench/measure/, core/src/solver/]\nmeasure_minutes: 40\n')
        task = tasks.parse(card_text(extra))
        self.assertEqual(task.tests_may_change, ['core/tests/table_cases.rs', 'core/tests/alpha_*.rs'])
        self.assertEqual(task.measure_paths, ['bench/measure/', 'core/src/solver/'])
        self.assertEqual(task.measure_minutes, 40)
        first = task.criteria[0]
        self.assertEqual((first.kind, first.command, first.n, first.band), ('measured', 'sh bench/measure/rate.sh alpha', 200, (40.0, 65.0)))
        self.assertEqual([item.kind for item in task.criteria], ['measured', 'interface', 'judged', None])
        self.assertEqual(tasks.parse(card_text()).measure_minutes, 30)

    def test_requirements_stands_in_for_acceptance_criteria_and_both_are_refused(self):
        task = tasks.parse(card_text(section='Acceptance criteria'))
        self.assertEqual(len(task.criteria), 4)
        self.assertIn('Acceptance criteria', task.sections)
        self.assertIn('Acceptance criteria', tasks.parse(card_text()).sections)
        both = card_text() + '\n## Acceptance criteria\n1. Another.\n'
        with self.assertRaises(tasks.TaskError) as error:
            tasks.parse(both)
        self.assertIn('both `## Acceptance criteria`', '\n'.join(error.exception.faults))

    def test_a_measured_item_without_command_n_or_band_is_refused_by_name(self):
        for lines, word in (('   n: 200\n   band: 40..65\n', 'command'), ('   command: `x`\n   band: 40..65\n', 'n:'),
                            ('   command: `x`\n   n: 0\n   band: 40..65\n', 'n:'), ('   command: `x`\n   n: 5\n', 'band'),
                            ('   command: `x`\n   n: 5\n   band: 65..40\n', 'band'), ('   command: x\n   n: 5\n   band: 1..2\n', 'command'),
                            ('   command: `x`\n   n: 5\n   band: a..b\n', 'band')):
            text = card_text().replace('   command: `sh bench/measure/rate.sh alpha`\n   n: 200\n   band: 40..65\n', lines)
            with self.assertRaises(tasks.TaskError, msg=lines) as error:
                tasks.parse(text)
            faults = '\n'.join(error.exception.faults)
            self.assertIn('requirement 1 is `[measured]`', faults)
            self.assertIn(word, faults)

    def test_bad_header_values_are_refused(self):
        for line in ('measure_minutes: 0', 'measure_minutes: 601', 'measure_minutes: soon', 'measure_paths: [/abs/path]', 'tests_may_change: [..]'):
            with self.assertRaises(tasks.TaskError, msg=line):
                tasks.parse(card_text(line + '\n'))
        self.assertEqual(tasks.parse(card_text('measure_minutes: 600\n')).measure_minutes, 600)


class Measure(unittest.TestCase):
    def setUp(self):
        self.home = support.temp_dir(self)

    def run_card(self, command, extra='', item=1, out=None, env=None):
        path = write(self.home, 'card.md', card_text(extra, command=command))
        out = out or os.path.join(self.home, 'record.json')
        code, lines = measure.measure(path, item, out, dict(os.environ, **(env or {})))
        return code, lines, out

    def record(self, out):
        with open(out) as handle:
            return json.load(handle)

    def test_inside_the_band(self):
        code, lines, out = self.run_card('echo warming up; echo VALUE 52.5; echo')
        self.assertEqual(code, 0, lines)
        self.assertRegex(lines[0], r'^requirement 1: 52\.5 in 40\.\.65 \(n 200, seed base \d+, \d+ s\)$')
        record = self.record(out)
        for key in ('item', 'text', 'value', 'n', 'seed_base', 'band', 'seconds', 'inside', 'outside_by', 'command', 'exit'):
            self.assertIn(key, record)
        self.assertEqual((record['item'], record['value'], record['n'], record['band'], record['inside'], record['exit']),
                         (1, 52.5, 200, [40.0, 65.0], True, 0))
        self.assertEqual(record['text'], 'The sample solver finds the target in 40 to 65 % of runs.')
        self.assertIn(f"seed base {record['seed_base']}", lines[0])

    def test_outside_the_band_says_by_how_much(self):
        code, lines, out = self.run_card('echo VALUE 68')
        self.assertEqual(code, 1)
        self.assertRegex(lines[0], r'^requirement 1: 68\.0 outside 40\.\.65 by 3\.0 \(n 200, seed base \d+, \d+ s\)$')
        record = self.record(out)
        self.assertEqual((record['inside'], record['outside_by']), (False, 3.0))
        code, lines, out = self.run_card('echo VALUE 31.5')
        self.assertIn('31.5 outside 40..65 by 8.5', lines[0])

    def test_a_bad_last_line_is_a_fault_naming_what_came(self):
        code, lines, out = self.run_card('echo VALUE 50; echo done')
        self.assertEqual(code, 1)
        self.assertIn('must be `VALUE <number>`', lines[0])
        self.assertIn("'done'", lines[0])
        self.assertIsNone(self.record(out)['value'])
        code, lines, _ = self.run_card('true')
        self.assertIn('printed nothing', lines[0])
        code, lines, _ = self.run_card('echo VALUE nan')
        self.assertEqual(code, 1)

    def test_a_failed_command_without_a_value_line_is_a_fault_and_with_one_the_value_counts(self):
        code, lines, out = self.run_card('echo broke >&2; exit 3')
        self.assertEqual(code, 1)
        self.assertIn('exited 3', lines[0])
        self.assertIn('broke', lines[0])
        self.assertEqual(self.record(out)['exit'], 3)
        code, lines, _ = self.run_card('echo VALUE 50; exit 3')
        self.assertEqual(code, 0, lines)

    def test_a_command_past_its_time_is_stopped(self):
        import time
        began = time.time()
        code = measure.run_command('sleep 30', dict(os.environ), 0.02)[0]
        self.assertIsNone(code)
        self.assertLess(time.time() - began, 10)

    def test_the_time_limit_gives_a_fault_and_a_record(self):
        original = measure.run_command
        measure.run_command = lambda command, env, minutes, cwd=None: (None, '', '', 1805.0)
        try:
            code, lines, out = self.run_card('sleep 99999')
        finally:
            measure.run_command = original
        self.assertEqual(code, 1)
        self.assertIn('did not end in 30 minutes', lines[0])
        self.assertEqual(self.record(out)['exit'], None)

    def test_the_environment_and_a_fresh_seed_base_each_time(self):
        command = 'echo "$PANGOLOOP_SEED_BASE $PANGOLOOP_N" > env.txt; echo VALUE 50'
        seen = []
        for _ in range(2):
            with contextlib.chdir(self.home):
                code, lines, out = self.run_card(command)
            self.assertEqual(code, 0, lines)
            base, n = open(os.path.join(self.home, 'env.txt')).read().split()
            self.assertEqual(n, '200')
            self.assertEqual(int(base), self.record(out)['seed_base'])
            self.assertTrue(0 <= int(base) < 2 ** 31)
            seen.append(base)
        self.assertNotEqual(seen[0], seen[1])

    def test_the_default_record_is_in_the_run_folder_when_the_environment_names_it(self):
        run = os.path.join(self.home, 'run')
        os.makedirs(run)
        path = write(self.home, 'card.md', card_text(command='echo VALUE 50'))
        code, lines = measure.measure(path, 1, None, dict(os.environ, PANGOLOOP_RUN_DIR=run))
        self.assertEqual(code, 0)
        self.assertTrue(os.path.exists(os.path.join(run, 'measured-1.json')))
        with contextlib.chdir(self.home):
            measure.measure(path, 1, None, {k: v for k, v in os.environ.items() if k != 'PANGOLOOP_RUN_DIR'})
        self.assertTrue(os.path.exists(os.path.join(self.home, 'measured-1.json')))

    def test_an_item_that_is_not_measured_or_not_there_is_refused(self):
        path = write(self.home, 'card.md', card_text())
        self.assertEqual(measure.measure(path, 2, os.path.join(self.home, 'x.json'))[0], 1)
        self.assertIn('no requirement 9', measure.measure(path, 9, os.path.join(self.home, 'x.json'))[1][0])

    def test_as_a_command(self):
        path = write(self.home, 'card.md', card_text(command='echo VALUE 41'))
        done = subprocess.run([sys.executable, '-m', 'pangoloop', 'task', 'measure', path, '1', '--out', os.path.join(self.home, 'o.json')],
                              capture_output=True, text=True, env=support.clean_environment(), cwd=self.home)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn('requirement 1: 41.0 in 40..65', done.stdout)


class Guard(unittest.TestCase):
    def setUp(self):
        self.home = support.temp_dir(self)
        self.repo = os.path.join(self.home, 'repo')
        os.makedirs(self.repo)
        h.git(self.repo, 'init', '-q')
        write(self.repo, 'core/tests/table_cases.rs', 'fn a() {\n    assert_eq!(1, 1);\n    assert!(true);\n}\n')
        write(self.repo, 'core/tests/alpha_one.rs', '#[test]\nfn a() {\n    assert_ne!(1, 2);\n}\n')
        write(self.repo, 'page/tests/a.test.mjs', "test('a', () => {\n  expect(1).toBe(1);\n  assert.ok(true);\n});\n")
        write(self.repo, 'tests/test_x.py', 'import unittest\n\n\nclass T(unittest.TestCase):\n    def test_a(self):\n        self.assertEqual(1, 1)\n        assert True\n')
        write(self.repo, 'bench/measure/rate.sh', 'echo VALUE 50\n')
        write(self.repo, 'core/src/solver/mod.rs', 'fn solver() {}\n')
        write(self.repo, 'core/src/lib.rs', 'fn lib() {}\n')
        h.git(self.repo, 'add', '-A')
        h.git(self.repo, 'commit', '-q', '-m', 'base')
        self.base = h.git(self.repo, 'rev-parse', 'HEAD').strip()
        self.paths = ['core/tests/', 'page/tests/**/*.test.mjs', 'tests/']

    def faults(self, measure_paths=(), may=(), test_paths=None):
        return measure.guard(self.repo, self.base, list(measure_paths), list(may), self.paths if test_paths is None else test_paths)

    def test_a_measure_path_touched_changed_added_deleted_committed_or_not(self):
        self.assertEqual(self.faults(['bench/measure/', 'core/src/solver/']), [])
        write(self.repo, 'bench/measure/rate.sh', 'echo VALUE 99\n')
        write(self.repo, 'core/src/solver/new.rs', 'fn n() {}\n')
        os.remove(os.path.join(self.repo, 'core/src/solver/mod.rs'))
        found = self.faults(['bench/measure/', 'core/src/solver/'])
        self.assertEqual(len(found), 3, found)
        for path in ('bench/measure/rate.sh', 'core/src/solver/new.rs', 'core/src/solver/mod.rs'):
            self.assertTrue(any(line.startswith(path) for line in found), found)
        h.git(self.repo, 'add', '-A')
        h.git(self.repo, 'commit', '-q', '-m', 'work')
        self.assertEqual(len(self.faults(['bench/measure/', 'core/src/solver/'])), 3, 'committed changes count too')
        self.assertEqual(self.faults(['core/src/lib.rs']), [])

    def test_an_existing_test_deleted_weakened_or_skipped(self):
        os.remove(os.path.join(self.repo, 'core/tests/alpha_one.rs'))
        write(self.repo, 'core/tests/table_cases.rs', 'fn a() {\n    assert_eq!(1, 1);\n}\n')
        write(self.repo, 'page/tests/a.test.mjs', "test('a', () => {\n  expect(1).toBe(1);\n  assert.ok(true);\n});\ntest.skip('b', () => {});\n")
        write(self.repo, 'tests/test_x.py', 'import unittest\n\n\nclass T(unittest.TestCase):\n    @unittest.skip("no")\n    def test_a(self):\n        self.assertEqual(1, 1)\n        assert True\n')
        found = '\n'.join(self.faults())
        self.assertIn('core/tests/alpha_one.rs: an existing test is deleted', found)
        self.assertIn('core/tests/table_cases.rs: an existing test lost assertions (2 on the base, 1 now)', found)
        self.assertIn('page/tests/a.test.mjs: an existing test gained a skip (0 on the base, 1 now)', found)
        self.assertIn('tests/test_x.py: an existing test gained a skip', found)

    def test_tests_may_change_allows_and_new_test_files_are_free(self):
        os.remove(os.path.join(self.repo, 'core/tests/alpha_one.rs'))
        write(self.repo, 'core/tests/table_cases.rs', 'fn a() {}\n')
        self.assertEqual(len(self.faults()), 2)
        self.assertEqual(self.faults(may=['core/tests/table_cases.rs', 'core/tests/alpha_*.rs']), [])
        write(self.repo, 'core/tests/new_test.rs', '#[ignore]\nfn a() {}\n')
        write(self.repo, 'tests/test_new.py', 'def test():\n    pass\n')
        self.assertEqual(self.faults(may=['core/tests/table_cases.rs', 'core/tests/alpha_*.rs']), [])

    def test_more_assertions_and_a_file_that_is_not_a_test_are_fine(self):
        write(self.repo, 'core/tests/table_cases.rs', 'fn a() {\n    assert_eq!(1, 1);\n    assert!(true);\n    assert!(true);\n}\n')
        write(self.repo, 'core/src/lib.rs', 'fn lib() { }\n')
        self.assertEqual(self.faults(), [])

    def test_without_settings_there_is_no_guard(self):
        os.remove(os.path.join(self.repo, 'core/tests/alpha_one.rs'))
        write(self.repo, 'bench/measure/rate.sh', 'x\n')
        card = write(self.home, 'card.md', card_text())
        code, lines = measure.diff_guard(card, self.base, self.repo)
        self.assertEqual(code, 0, lines)
        plain = tasks.parse(ts.code_task())
        text = '## Nodes\n\n### checks\n- VERIFY: `true`\n\n## Task statement\n'
        self.assertEqual(measure.shape_plan(text, plain, self.base, []), text)

    def test_the_command_reads_the_card_and_the_projects_test_paths(self):
        card = write(self.home, 'card.md', card_text('measure_paths: [bench/measure/]\ntests_may_change: [core/tests/alpha_*.rs]\n'))
        write(self.repo, 'pangoloop.toml', '[tasks]\ntest_paths = ["core/tests/"]\n')
        os.remove(os.path.join(self.repo, 'core/tests/alpha_one.rs'))
        write(self.repo, 'core/tests/table_cases.rs', 'fn a() {}\n')
        write(self.repo, 'bench/measure/rate.sh', 'x\n')
        done = subprocess.run([sys.executable, '-m', 'pangoloop', 'task', 'diff-guard', card, '--base', self.base], capture_output=True, text=True,
                              env=support.clean_environment(), cwd=self.repo)
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn('bench/measure/rate.sh', done.stdout)
        self.assertIn('core/tests/table_cases.rs: an existing test lost assertions', done.stdout)
        self.assertNotIn('alpha_one', done.stdout)
        self.assertIn('2 faults', done.stdout)


class Config(unittest.TestCase):
    def test_test_paths_is_validated(self):
        from pangoloop import config
        self.assertEqual(config.parse_tasks({'test_paths': ['core/tests/', 'a/**/*.test.mjs']}, None)['test_paths'], ['core/tests/', 'a/**/*.test.mjs'])
        for bad in ('core/tests', [], [''], ['/abs'], ['../x'], ['*'], [1]):
            with self.assertRaises(SystemExit, msg=bad):
                config.parse_tasks({'test_paths': bad}, None)


TOML = ts.TOML + 'test_paths = ["tests/index/"]\n'


class PlanFilling(unittest.TestCase):
    def plan_of(self, scene, text, name='card.md'):
        done = scene.task('plan', scene.write_task(name, text))
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        return done.stdout, {node['id']: node for node in plan.parse_nodes(done.stdout, strict=False)}

    def measured_card(self, extra=''):
        header = ts.HEADER.format(id='tokenizer-fix', revision=1, exclusive='[]')
        body = ts.BODY.replace('## Acceptance criteria', '## Requirements').replace(
            '2. A word with a leading quote is indexed without the quote.',
            '2. [measured] The rate is right.\n   command: `sh bench/rate.sh`\n   n: 20\n   band: 1..3\n3. [judged] It reads well.')
        return header[:-4] + extra + '---\n' + body

    def test_a_card_with_a_measured_item_gets_the_node_after_checks_and_the_chain_stays_linear(self):
        scene = ts.Scene(self)
        text, nodes = self.plan_of(scene, self.measured_card())
        self.assertEqual(list(nodes), ['visible-tests', 'tests-on-base', 'work', 'checks', 'measured', 'acceptance', 'hidden', 'review', 'final'])   # the judged item brings the acceptor's node
        self.assertEqual(nodes['measured']['depends_on'], 'checks')
        self.assertEqual(nodes['acceptance']['depends_on'], 'measured')
        self.assertEqual(nodes['hidden']['depends_on'], 'acceptance')
        self.assertEqual(nodes['review']['depends_on'], 'hidden')
        self.assertEqual(nodes['measured']['kind'], 'acceptance')
        self.assertEqual(nodes['measured']['fix_rounds'], '1')
        self.assertEqual(plan.fix_limit(nodes['measured'], 3), 1)
        self.assertEqual(nodes['measured']['VERIFY'], f'`pangoloop task measure {scene.task_file.replace("task.md", "card.md")} 2`')
        self.assertIn('gets no test', nodes['visible-tests']['TASK'])
        self.assertIn('`[measured]` requirement and a `[judged]` requirement', nodes['visible-tests']['TASK'])
        self.assertIn('decided by the node `measured`', nodes['review']['TASK'])
        self.assertIn('marked `for the owner`', nodes['review']['TASK'])
        self.assertIn('does not change your verdict', nodes['review']['TASK'])

    def test_without_a_measured_item_the_plan_is_what_the_template_makes(self):
        scene = ts.Scene(self)
        plain = scene.task('plan', scene.task_file).stdout
        self.assertNotIn('### measured', plain)
        self.assertNotIn('diff-guard', plain)
        with_tests = ts.Scene(self, TOML)
        self.assertIn('pangoloop task diff-guard', with_tests.task('plan', with_tests.task_file).stdout)

    def test_the_guard_is_the_first_command_of_checks_and_a_step_of_final_and_the_coder_is_told(self):
        scene = ts.Scene(self, TOML)
        text, nodes = self.plan_of(scene, self.measured_card('measure_paths: [bench/]\ntests_may_change: [tests/index/test_base.py]\n'))
        base = scene.base
        command = f'pangoloop task diff-guard {scene.task_file.replace("task.md", "card.md")} --base {base}'
        self.assertTrue(nodes['checks']['VERIFY'].startswith(f'`{command}` `'), nodes['checks']['VERIFY'])
        self.assertTrue(nodes['final']['STEPS'].startswith(f'run `{command}` ; '), nodes['final']['STEPS'])
        self.assertIn('Read-only', nodes['work']['TASK'])
        self.assertIn('`bench/`', nodes['work']['TASK'])
        self.assertIn('Existing tests this task may change or delete: `tests/index/test_base.py`', nodes['work']['TASK'])
        self.assertEqual(plan.parse_nodes(text)[0]['id'], 'visible-tests', 'the plan is sound for the strict parser')

    def test_a_card_with_only_the_guard_header_adds_the_guard_and_no_node(self):
        scene = ts.Scene(self)
        text, nodes = self.plan_of(scene, ts.code_task().replace('ui: false', 'ui: false\nmeasure_paths: [bench/]'))
        self.assertNotIn('measured', nodes)
        self.assertIn('diff-guard', nodes['checks']['VERIFY'])

    def test_the_seal_plan_tells_the_writer_of_hidden_tests(self):
        scene = ts.Scene(self)
        done = scene.task('plan', scene.write_task('card.md', self.measured_card()), '--stage', 'seal')
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn('gets no test', done.stdout)
        self.assertIn('List it among the criteria that get no hidden test', done.stdout)


class RunSeconds(unittest.TestCase):
    def test_the_seconds_of_a_measuring_command_are_not_counted_toward_the_limit(self):
        folder, env = h.make_project(self)
        text = h.SCRIPT_PLAN.replace('- VERIFY: `true`', '- VERIFY: `sleep 3 # pangoloop task measure x 1` `true`').replace(
            '- STEPS: run `true`', '- STEPS: run `echo \'{\"item\": 1, \"value\": 68.0, \"n\": 200, \"seed_base\": 123456, \"band\": [40.0, 65.0], '
            '\"inside\": false, \"outside_by\": 3.0}\' > "$PANGOLOOP_RUN_DIR/measured-1.json"`')
        h.write_plan(folder, 'measuring.md', text)
        done = h.pangoloop('run', 'measuring', '--name', 'measured', '--no-land', cwd=folder, env=dict(env, PANGOLOOP_RUN_SECONDS='2'))
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        state = h.read_json(os.path.join(folder, '.pangoloop', 'runs', 'measured', 'state.json'))
        self.assertGreaterEqual(state['segments'][-1]['measured_seconds'], 3)
        said = h.pangoloop('report', 'measured', cwd=folder, env=env)
        self.assertIn('measured requirement 1: 68.0 outside 40..65 by 3.0 (n 200, seed base 123456)', said.stdout)
        data = json.loads(h.pangoloop('report', 'measured', '--json', cwd=folder, env=env).stdout)
        self.assertEqual(data['measured'][0]['outside_by'], 3.0)
        other = h.SCRIPT_PLAN.replace('- VERIFY: `true`', '- VERIFY: `sleep 3 # a plain command` `true`')
        h.write_plan(folder, 'plain.md', other)
        done = h.pangoloop('run', 'plain', '--name', 'plain', '--no-land', cwd=folder, env=dict(env, PANGOLOOP_RUN_SECONDS='2'))
        self.assertNotEqual(done.returncode, 0, 'the same seconds in an ordinary command do count')


class ReportLines(unittest.TestCase):
    def test_records_and_lines(self):
        run = support.temp_dir(self)
        with open(os.path.join(run, 'measured-1.json'), 'w') as handle:
            json.dump({'item': 1, 'value': 68.0, 'n': 200, 'seed_base': 123456, 'band': [40.0, 65.0], 'inside': False, 'outside_by': 3.0}, handle)
        with open(os.path.join(run, 'measured-2.json'), 'w') as handle:
            json.dump({'item': 2, 'value': 52.5, 'n': 10, 'seed_base': 7, 'band': [40.0, 65.0], 'inside': True, 'outside_by': None}, handle)
        records = measure.records_of(run)
        self.assertEqual([record['item'] for record in records], [1, 2])
        lines = measure.record_lines(records)
        self.assertEqual(lines[0], 'measured requirement 1: 68.0 outside 40..65 by 3.0 (n 200, seed base 123456)')
        self.assertEqual(lines[1], 'measured requirement 2: 52.5 in 40..65 (n 10, seed base 7)')


if __name__ == '__main__':
    unittest.main()
