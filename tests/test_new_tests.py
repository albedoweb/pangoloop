"""Where the new visible test files of a task go: `[tasks] new_tests` (path patterns with `{id}`), the header field `new_tests:` that
replaces it for one task, the places given to the node that writes the visible tests as its write scope, and the refusal of a code task
whose `write_scope` names only files that exist (the node, which writes new files only, would have no path for one)."""
import os
import re
import unittest

import support
from pangoloop import tasks
from test_task_stages import TOML, Scene, code_task


def setUpModule():
    support.quiet_resource_warnings()


ONLY_A_FILE = code_task().replace('  - src/index/text/\n  - tests/index/\n', '  - src/index/text/tok.py\n  - tests/index/test_old.py\n')


def with_new_tests(*patterns):
    return TOML.replace('hidden_tests = ', 'new_tests = [' + ', '.join(f'"{p}"' for p in patterns) + ']\nhidden_tests = ')


def node_scope(plan_text, node):
    block = plan_text.split(f'### {node}\n', 1)[1].split('\n### ', 1)[0]
    return re.search(r'^- write_scope: (.*)$', block, re.M).group(1)


class Where(unittest.TestCase):
    def scene(self, toml=TOML, task_text=ONLY_A_FILE):
        s = Scene(self, toml=toml, files={'tests/index/test_old.py': 'import unittest\n'})
        s.task_text = s.write_task('only-files.md', task_text)
        return s

    def test_a_task_with_only_existing_files_in_its_scope_is_refused_by_check_plan_and_run_naming_the_setting_and_the_field(self):
        s = self.scene()
        for args in (('check',), ('plan',), ('seal', '--no-baseline'), ('run',)):
            done = s.task(args[0], s.task_text, *args[1:])
            self.assertEqual(done.returncode, 2, (args, done.stdout, done.stderr))
            text = done.stdout + done.stderr
            self.assertIn('names only files that exist', text, args)
            self.assertIn('`new_tests:', text)
            self.assertIn('`new_tests = ', text)
            self.assertIn('under `[tasks]`', text)
            self.assertIn('src/index/text/tok.py, tests/index/test_old.py', text)

    def test_a_folder_a_pattern_or_a_new_path_in_the_scope_is_a_place_for_a_new_file(self):
        for scope in ('  - src/index/text/\n', '  - tests/index/test_*.py\n', '  - tests/index/test_brand_new.py\n'):
            text = code_task().replace('  - src/index/text/\n  - tests/index/\n', '  - src/index/text/tok.py\n' + scope)
            s = self.scene(task_text=text)
            done = s.task('check', s.task_text)
            self.assertEqual(done.returncode, 0, (scope, done.stdout, done.stderr))

    def test_the_setting_gives_the_place_and_the_visible_node_gets_it_with_the_write_scope_and_the_work_node_does_not(self):
        s = self.scene(with_new_tests('tests/index/{id}_*.py'))
        self.assertEqual(s.task('check', s.task_text).returncode, 0)
        done = s.task('plan', s.task_text)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(node_scope(done.stdout, 'visible-tests'),
                         'src/index/text/tok.py, tests/index/test_old.py, tests/index/tokenizer-fix_*.py')
        self.assertEqual(node_scope(done.stdout, 'work'), 'src/index/text/tok.py, tests/index/test_old.py')

    def test_the_header_field_replaces_the_setting_for_that_task_and_an_empty_one_removes_it(self):
        s = self.scene(with_new_tests('tests/index/{id}_*.py'))
        own = s.write_task('own.md', ONLY_A_FILE.replace('exclusive: []\n', 'exclusive: []\nnew_tests: ["tests/extra/{id}-*.py", tests/extra/more/]\n'))
        done = s.task('plan', own)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(node_scope(done.stdout, 'visible-tests'),
                         'src/index/text/tok.py, tests/index/test_old.py, tests/extra/tokenizer-fix-*.py, tests/extra/more/')
        none = s.write_task('none.md', ONLY_A_FILE.replace('exclusive: []\n', 'exclusive: []\nnew_tests: []\n'))
        refused = s.task('check', none)
        self.assertEqual(refused.returncode, 2, refused.stdout + refused.stderr)
        self.assertIn('names only files that exist', refused.stdout + refused.stderr)

    def test_a_bad_pattern_is_refused_in_the_header_and_in_the_settings(self):
        s = self.scene()
        bad = s.write_task('bad.md', ONLY_A_FILE.replace('exclusive: []\n', 'exclusive: []\nnew_tests: ["../x", "tests/{name}_*.py"]\n'))
        done = s.task('check', bad)
        self.assertEqual(done.returncode, 2)
        text = done.stdout + done.stderr
        self.assertIn("`new_tests` entry '../x'", text)
        self.assertIn('{name}', text)
        t = self.scene(with_new_tests('/abs/{id}_*.py'))
        done = t.task('check', t.task_text)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn('tasks.new_tests entry', done.stdout + done.stderr)

    def test_two_tasks_with_the_projects_pattern_for_new_tests_do_not_overlap_by_it(self):
        # what the queue compares (own_scope) for two tasks with separate write scopes and one project pattern with {id}:
        # the patterns share a folder and differ in the id, so no file fits both, and the tasks may run together
        settings = {'new_tests': ['web/tests/vt_{id}*.test.mjs', 'crates/*/tests/vt_{id}*.rs']}
        one = tasks.parse(code_task(id='fix-menu').replace('  - src/index/text/\n  - tests/index/\n', '  - web/src/menu.js\n  - web/tests/menu.test.mjs\n'))
        two = tasks.parse(code_task(id='fix-report').replace('  - src/index/text/\n  - tests/index/\n', '  - web/src/report.js\n  - web/tests/report.test.mjs\n'))
        self.assertEqual(tasks.own_scope(one, settings)[-2:], ['web/tests/vt_fix-menu*.test.mjs', 'crates/*/tests/vt_fix-menu*.rs'])
        self.assertIsNone(tasks.scopes_meet(tasks.own_scope(one, settings), tasks.own_scope(two, settings)))
        longer = tasks.parse(code_task(id='fix-menu-again').replace('  - src/index/text/\n  - tests/index/\n', '  - web/src/other.js\n'))
        self.assertEqual(tasks.scopes_meet(tasks.own_scope(one, settings), tasks.own_scope(longer, settings)),
                         ('web/tests/vt_fix-menu*.test.mjs', 'web/tests/vt_fix-menu-again*.test.mjs'),
                         'an id that starts another id: a test file of the longer id fits the shorter pattern too')

    def test_the_places_count_as_the_tasks_own_scope_for_overlap(self):
        task = tasks.parse(ONLY_A_FILE.replace('exclusive: []\n', 'exclusive: []\nnew_tests: ["tests/extra/{id}-*.py"]\n'))
        other = tasks.parse(code_task(id='other').replace('  - src/index/text/\n  - tests/index/\n', '  - tests/extra/\n'))
        self.assertFalse(tasks.scopes_overlap(task.write_scope, other.write_scope))
        self.assertTrue(tasks.scopes_overlap(tasks.own_scope(task, {}), tasks.own_scope(other, {})))
        self.assertEqual(tasks.expand_new_tests(task, {'new_tests': ['x/{id}/']}), ['tests/extra/tokenizer-fix-*.py'])
        plain = tasks.parse(code_task())
        self.assertEqual(tasks.expand_new_tests(plain, {'new_tests': ['x/{id}/']}), ['x/tokenizer-fix/'])

    def test_a_run_whose_visible_tests_go_to_the_new_place_is_verified_and_the_tests_are_in_the_result(self):
        s = self.scene(with_new_tests('tests/index/test_*.py'))
        done = s.seal()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        s.script(s.work_script())
        done = s.task('run', s.task_text)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        files = s.git('ls-tree', '-r', '--name-only', 'task/tokenizer-fix-r1').split()
        self.assertIn('tests/index/test_visible.py', files)


if __name__ == '__main__':
    unittest.main()
