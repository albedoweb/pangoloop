"""The task file (parse and check), the overlap of write scopes, and the plan made from a template. No model is called."""
import contextlib
import io
import os
import tempfile
import unittest

import support
from pangoloop import plan, tasks

FIXTURES = os.path.join(support.ROOT, 'tests', 'fixtures', 'tasks')
BODY = ('## Goal\nDo the thing.\n\n## Acceptance criteria\n1. It works.\n2. It is tested.\n\n'
        '## Constraints\nNo new files.\n')
HEADER = 'id: my-task\ntype: code\ntitle: A title\nwrite_scope: [src/]\n'


def fixture(name: str) -> str:
    with open(os.path.join(FIXTURES, name)) as handle:
        return handle.read()


def make(header: str = HEADER, body: str = BODY) -> str:
    return f'---\n{header}---\n{body}'


def faults_of(text: str) -> list[str]:
    try:
        tasks.parse(text)
    except tasks.TaskError as error:
        return error.faults
    return []


class ParseTests(unittest.TestCase):
    def test_code_example_with_defaults_and_body(self):
        task = tasks.parse(fixture('code-task.md'), 'code-task.md')
        self.assertEqual((task.id, task.revision, task.type), ('tokenizer-fix', 1, 'code'))
        self.assertEqual(task.title, 'Tokenizer and Stemmer must not break "index the word"')
        self.assertEqual(task.write_scope, ['src/index/text/', 'tests/index/'])
        self.assertEqual((task.read_also, task.budget_usd, task.limit_minutes, task.ui, task.exclusive, task.depends_on),
                         (['docs/RULES.md'], 2.0, 90, False, [], []))
        self.assertEqual(set(task.sections), {'Goal', 'Acceptance criteria', 'Constraints', 'Notes'})
        self.assertEqual([c.number for c in task.criteria], [1, 2, 3])
        self.assertEqual(task.criteria[1].text, 'A word with a leading quote does the same\n   when it starts a line.')
        self.assertTrue(task.body.startswith('\n## Goal'))
        self.assertIsNone(task.measure)

    def test_defaults_when_optional_fields_are_absent(self):
        task = tasks.parse(make())
        self.assertEqual((task.revision, task.depends_on, task.read_also, task.budget_usd, task.limit_minutes, task.ui,
                          task.exclusive), (1, [], [], None, None, False, []))
        self.assertEqual(task.sections.get('Notes', ''), '')

    def test_experiment_example(self):
        task = tasks.parse(fixture('experiment-task.md'))
        self.assertEqual(task.type, 'experiment')
        self.assertEqual((task.seeds_work, task.seeds_held_out), (30, 30))
        self.assertIn('{seeds}', task.measure)

    def test_crlf_file(self):
        self.assertEqual(tasks.parse(make().replace('\n', '\r\n')).id, 'my-task')


class FaultTests(unittest.TestCase):
    def one(self, text: str, *needles: str):
        found = faults_of(text)
        self.assertTrue(any(all(n in fault for n in needles) for fault in found), (needles, found))
        return found

    def test_missing_required_field(self):
        self.one(make('id: a\ntype: code\ntitle: t\n'), '`write_scope`', 'lines 1 to 5')

    def test_unknown_field(self):
        self.one(make(HEADER + 'colour: red\n'), 'line 6', '`colour`', 'unknown')

    def test_wrong_kinds(self):
        for line, field in (('revision: 0', 'revision'), ('revision: two', 'revision'), ('budget_usd: -1', 'budget_usd'),
                            ('budget_usd: lots', 'budget_usd'), ('limit_minutes: 1.5', 'limit_minutes'),
                            ('ui: yes', 'ui'), ('exclusive: [a b]', 'exclusive'), ('depends_on: other', 'depends_on'),
                            ('type: bug', 'type'), ('id: Bad_Id', 'id'), ('id: 7x', 'id'), ('title: 5', 'title')):
            key = line.split(':')[0]
            base = ''.join(l + '\n' for l in HEADER.splitlines() if not l.startswith(key + ':'))
            self.one(make(base + line + '\n'), 'line 5' if key in HEADER.replace(':', ' ').split() else 'line 6', f'`{field}`')

    def test_id_too_long(self):
        self.one(make(HEADER.replace('my-task', 'a' * 61)), 'line 2', '`id`')

    def test_experiment_fields_on_code_task(self):
        self.one(make(HEADER + 'seeds_work: 3\n'), 'line 6', '`seeds_work`', 'experiment')
        self.one(make(HEADER + 'measure: "x {seeds}"\n'), 'line 6', '`measure`')

    def test_experiment_fields_missing(self):
        text = make(HEADER.replace('code', 'experiment'))
        found = faults_of(text)
        for key in tasks.EXPERIMENT_ONLY:
            self.assertTrue(any(f'`{key}`' in fault and 'lacks' in fault for fault in found), (key, found))

    def test_measure_needs_seeds_place(self):
        header = HEADER.replace('code', 'experiment') + 'measure: run-it\nseeds_work: 3\nseeds_held_out: 3\n'
        self.one(make(header), 'line 6', '`measure`', '{seeds}')

    def test_seeds_must_be_positive_integers(self):
        header = HEADER.replace('code', 'experiment') + 'measure: "r {seeds}"\nseeds_work: 0\nseeds_held_out: 3.5\n'
        found = faults_of(make(header))
        self.assertTrue(any('line 7' in f and '`seeds_work`' in f for f in found), found)
        self.assertTrue(any('line 8' in f and '`seeds_held_out`' in f for f in found), found)

    def test_bad_paths(self):
        for entry, why in (('/etc/x', 'absolute'), ('a/../b', '..'), ('src/.git/x', '.git'), ('.git', '.git'),
                           ('""', 'empty'), ('.', 'whole repository'), ('/', 'whole repository'), ('"*"', 'whole repository'),
                           ('"**"', 'whole repository')):
            self.one(make(HEADER.replace('[src/]', f'[{entry}]')), 'line 5', '`write_scope`', why)
        self.one(make(HEADER + 'read_also: [/abs]\n'), 'line 6', '`read_also`', 'absolute')
        self.one(make(HEADER + 'read_also: [../x]\n'), 'line 6', '`read_also`', '..')
        self.one(make(HEADER + 'read_also: [.git/config]\n'), 'line 6', '`read_also`', '.git')
        self.one(make(HEADER + 'read_also: [""]\n'), 'line 6', '`read_also`', 'empty')

    def test_read_also_may_be_the_whole_tree_name_but_not_write_scope_empty_list(self):
        self.one(make(HEADER.replace('[src/]', '[]')), 'line 5', '`write_scope`', 'empty')

    def test_depends_on_itself(self):
        self.one(make(HEADER + 'depends_on: [my-task]\n'), 'line 6', 'depends on itself')

    def test_missing_sections(self):
        for name in ('Goal', 'Acceptance criteria', 'Constraints'):
            body = ''.join(part for part in BODY.split('\n\n') if not part.startswith(f'## {name}'))
            self.one(make(body=body + '\n'), f'`## {name}`', 'lacks')

    def test_duplicate_section(self):
        found = self.one(make(body=BODY + '\n## Goal\nAgain.\n'), 'line 17', '`## Goal`', 'twice')
        self.assertEqual(len(found), 1)

    def test_empty_section(self):
        self.one(make(body=BODY.replace('No new files.\n', '')), '`## Constraints`', 'no text')

    def test_criteria_without_number(self):
        body = BODY.replace('1. It works.\n2. It is tested.\n', 'It works.\n')
        self.one(make(body=body), '`## Acceptance criteria`', 'numbered item')

    def test_criteria_numbers_must_run(self):
        self.one(make(body=BODY.replace('2. It', '3. It')), 'line 12', 'numbered 3 but should be 2')
        self.one(make(body=BODY.replace('1. It works', '2. It works').replace('2. It is', '3. It is')), 'line 11', 'numbered 2 but should be 1')

    def test_headings_in_fenced_blocks_are_not_sections(self):
        body = BODY.replace('No new files.', 'No new files.\n```\n## Goal\n```')
        self.assertEqual(faults_of(make(body=body)), [])

    def test_long_line(self):
        body = BODY.replace('Do the thing.', 'x' * 1201)
        found = self.one(make(body=body), 'line 8', '1201 characters')
        self.assertEqual(len(found), 1)
        self.assertEqual(faults_of(make(body=BODY.replace('Do the thing.', 'x' * 1200))), [])

    def test_the_limit_is_the_static_checks(self):
        from pangoloop import preflight
        self.assertEqual(tasks.MAX_LINE, preflight.LONG_LINE)

    def test_body_lines_that_split_a_plan(self):
        found = self.one(make(body=BODY + '\n## Nodes\n'), 'line 17', 'reword')
        self.assertEqual(len(found), 1)
        self.one(make(body=BODY + '\n## Task statement and more\n'), 'line 17', 'reword')
        self.assertEqual(faults_of(make(body=BODY + '\n### Nodes\n## Nodes of the grid\n')), [])

    def test_criteria_in_a_code_fence(self):
        body = BODY.replace('2. It is tested.\n', '2. It is tested:\n```\n1. not a criterion\n7. nor this\n```\n3. Third.\n')
        task = tasks.parse(make(body=body))
        self.assertEqual([c.number for c in task.criteria], [1, 2, 3])
        self.assertIn('1. not a criterion', task.criteria[1].text)
        self.assertNotIn('Third', task.criteria[1].text)
        tilde = body.replace('```', '~~~')
        self.assertEqual([c.number for c in tasks.parse(make(body=tilde)).criteria], [1, 2, 3])

    def test_header_not_opened_or_closed(self):
        self.one('id: x\n', 'line 1', '`---`')
        self.one('---\nid: x\n', 'never closed')

    def test_three_faults_are_all_reported(self):
        text = make('id: my-task\ntype: bug\ntitle: t\nwrite_scope: [/abs]\ncolour: red\n',
                    body=BODY.replace('## Constraints\nNo new files.\n', ''))
        found = faults_of(text)
        self.assertGreaterEqual(len(found), 4)
        for needle in ('`type`', '/abs', '`colour`', '`## Constraints`'):
            self.assertTrue(any(needle in fault for fault in found), (needle, found))

    def test_path_is_a_prefix_of_every_fault(self):
        with self.assertRaises(tasks.TaskError) as caught:
            tasks.parse(make(HEADER + 'colour: red\n'), 'task.md')
        self.assertTrue(all(fault.startswith('task.md: line 6') or fault.startswith('task.md:') for fault in caught.exception.faults))

    def test_check_against_the_queue(self):
        task = tasks.parse(make(HEADER + 'depends_on: [other, third]\n'))
        found = tasks.check_against(task, {'other'}, {'my-task'})
        self.assertEqual(len(found), 2)
        self.assertTrue(any('line 2' in f and "'my-task'" in f and 'already' in f for f in found), found)
        self.assertTrue(any('line 6' in f and "'third'" in f for f in found), found)
        self.assertEqual(tasks.check_against(task, {'other', 'third'}, set()), [])


class HeaderSubsetTests(unittest.TestCase):
    def header(self, *lines: str) -> dict:
        task = tasks.parse(make('id: my-task\ntype: code\nwrite_scope: [src/]\n' + '\n'.join(lines) + '\n'))
        return task

    def test_quotes_and_comments(self):
        task = self.header('title: "Say \\"hi\\": a # not a comment"   # but this is')
        self.assertEqual(task.title, 'Say "hi": a # not a comment')
        self.assertEqual(self.header("title: 'it''s fine'").title, "it's fine")
        self.assertEqual(self.header('title: it is a # comment').title, 'it is a')
        self.assertEqual(self.header('title: C#sharp and don\'t').title, "C#sharp and don't")

    def test_an_unquoted_colon_and_space_in_a_required_field_is_one_message_that_names_the_line_and_says_to_quote(self):
        for field, value in (('title', 'Fix: the thing'), ('id', 'a: b')):
            lines = {'id': 'id: my-task', 'type': 'type: code', 'title': 'title: t', 'write_scope': 'write_scope: [src/]'}
            lines[field] = f'{field}: {value}'
            faults = faults_of(make('\n'.join(lines.values()) + '\n'))
            self.assertEqual(len(faults), 1, faults)
            self.assertIn(f'line {list(lines).index(field) + 2}', faults[0])
            self.assertIn(f'`{field}`', faults[0])
            self.assertIn('put the value in quotes', faults[0])
            self.assertIn(f'`{field}: "{value}"`', faults[0], 'the message shows the corrected line')
            self.assertNotIn('lacks the required field', faults[0])

    def test_a_list_with_an_unquoted_colon_says_to_quote_the_item_and_other_fields_are_one_message_too(self):
        faults = faults_of(make('id: my-task\ntype: code\ntitle: t\nwrite_scope: [a: b]\n'))
        self.assertEqual(len(faults), 1, faults)
        self.assertIn('put that item in quotes inside the brackets', faults[0])
        faults = faults_of(make('id: my-task\ntype: code\ntitle: t\nwrite_scope: [src/]\ntests_compile: cargo test: now\n'))
        self.assertEqual(len(faults), 1, faults)
        self.assertIn('`tests_compile: "cargo test: now"`', faults[0])

    def test_a_missing_required_field_is_still_reported(self):
        faults = faults_of(make('id: my-task\ntype: code\nwrite_scope: [src/]\n'))
        self.assertEqual(len(faults), 1)
        self.assertIn('lacks the required field `title`', faults[0])

    def test_quoted_number_is_a_string(self):
        task = self.header('title: "12"')
        self.assertEqual(task.title, '12')

    def test_both_list_forms_and_comments_and_blank_lines(self):
        task = tasks.parse(make('id: my-task\ntype: code\ntitle: t\n\n# a comment line\nwrite_scope:\n  - a/   # one\n\n  - "b c/"\n'
                                'read_also: [x, \'y z\', "w, v"]  # inline\nexclusive: []\n'))
        self.assertEqual(task.write_scope, ['a/', 'b c/'])
        self.assertEqual(task.read_also, ['x', 'y z', 'w, v'])

    def test_unindented_list_items(self):
        task = tasks.parse(make('id: my-task\ntype: code\ntitle: t\nwrite_scope:\n- a/\n- b/\n'))
        self.assertEqual(task.write_scope, ['a/', 'b/'])

    def test_numbers_and_booleans(self):
        task = self.header('title: t', 'budget_usd: 3', 'limit_minutes: 5', 'ui: true')
        self.assertEqual((task.budget_usd, task.limit_minutes, task.ui), (3, 5, True))

    def refused(self, header: str, line: int, *needles: str):
        found = faults_of(make(header))
        self.assertTrue(any(f'line {line}' in f and all(n in f for n in needles) for f in found), (header, found))

    def test_refused_constructs(self):
        base = 'id: my-task\ntype: code\ntitle: t\nwrite_scope: [src/]\n'
        self.refused(base + 'read_also:\n  nested: map\n', 7, 'indented')
        self.refused(base + 'extra: |\n  text\n', 6, 'multi-line')
        self.refused(base + 'extra: &anchor x\n', 6, 'anchor')
        self.refused(base + 'extra: *anchor\n', 6, 'anchor')
        self.refused(base + 'extra: {a: 1}\n', 6, 'nested')
        self.refused(base + 'extra: [[a], b]\n', 6, 'nested')
        self.refused(base + 'extra: a: b\n', 6, 'colon')
        self.refused(base + 'id: other\n', 6, 'twice', 'line 2')
        self.refused('id: my-task\n\ttype: code\n', 3, 'tab')
        self.refused(base + 'extra: "open\n', 6, 'never closed')
        self.refused(base + 'extra: "a" b\n', 6, 'closing')
        self.refused(base + 'extra: [a, b\n', 6, '`]`')
        self.refused(base + 'extra: [a,, b]\n', 6, 'empty item')
        self.refused(base + 'just words\n', 6, '`key: value`')
        self.refused(base + '- stray\n', 6, 'no key')
        self.refused(base + 'extra:\nnext: 1\n', 6, 'no value')


class OverlapTests(unittest.TestCase):
    def test_named_cases(self):
        self.assertTrue(tasks.scopes_overlap(['src/index'], ['src/index/text']))
        self.assertTrue(tasks.scopes_overlap(['src/index/text'], ['src/index']))
        self.assertFalse(tasks.scopes_overlap(['src/index'], ['src/indexer']))
        self.assertFalse(tasks.scopes_overlap(['*.md'], ['docs/x.txt']), '`*` does not go across `/`: `*.md` allows nothing under docs')
        self.assertTrue(tasks.scopes_overlap(['*.md'], ['README.md']))

    def test_equal_and_trailing_slashes(self):
        self.assertTrue(tasks.scopes_overlap(['a/b'], ['a/b']))
        self.assertTrue(tasks.scopes_overlap(['a/b/'], ['a/b']))
        self.assertTrue(tasks.scopes_overlap(['a/'], ['a/b/c/']))
        self.assertFalse(tasks.scopes_overlap(['a/b/'], ['a/c/']))

    def test_disjoint_siblings(self):
        self.assertFalse(tasks.scopes_overlap(['src/a.py'], ['src/b.py']))
        self.assertFalse(tasks.scopes_overlap(['docs'], ['src']))

    def test_files_and_folders(self):
        self.assertTrue(tasks.scopes_overlap(['src/a.py'], ['src']))
        self.assertFalse(tasks.scopes_overlap(['src/a.py'], ['src/a.py.bak']))

    def test_patterns(self):
        self.assertFalse(tasks.scopes_overlap(['src/*.py'], ['src/deep/x.py']), 'a write scope `src/*.py` does not allow src/deep/x.py')
        self.assertTrue(tasks.scopes_overlap(['src/*.py'], ['src/x.py']))
        self.assertTrue(tasks.scopes_overlap(['src/*'], ['src/deep/x.py']), 'a folder the pattern matches, and what is under it')
        self.assertTrue(tasks.scopes_overlap(['src/**/test_*.py'], ['src/a']))
        self.assertFalse(tasks.scopes_overlap(['src/*.py'], ['docs/a.py']))
        self.assertTrue(tasks.scopes_overlap(['**/*.rs'], ['anything/at/all']))
        self.assertFalse(tasks.scopes_overlap(['?x/y'], ['q']))
        self.assertTrue(tasks.scopes_overlap(['?x/y'], ['ax']))
        self.assertTrue(tasks.scopes_overlap(['[ab]/x'], ['zzz']))
        self.assertTrue(tasks.scopes_overlap(['*'], ['x']))

    def test_two_patterns_in_one_folder_meet_only_when_a_name_can_fit_both(self):
        # each task's new tests are a pattern with its id in one shared folder: they must not make every pair of tasks overlap
        one = ['web/src/core/export.js', 'web/tests/vt_fix-report*.test.mjs', 'web/tests/export.test.mjs']
        two = ['web/src/core/menu.js', 'web/tests/menu.test.mjs', 'web/tests/vt_fix-menu*.test.mjs', 'docs/UI.md']
        three = ['web/src/ui/controls.js', 'web/src/ui/settings.js', 'web/tests/vt_fix-main*.test.mjs']
        for a, b in ((one, two), (one, three), (two, three)):
            self.assertIsNone(tasks.scopes_meet(a, b), (a, b))
            self.assertIsNone(tasks.scopes_meet(b, a))
        self.assertEqual(tasks.scopes_meet(one, ['web/tests/']), ('web/tests/vt_fix-report*.test.mjs', 'web/tests/'))
        self.assertEqual(tasks.scopes_meet(['web/tests/vt_fix*.test.mjs'], ['web/tests/vt_fix-menu*.test.mjs']),
                         ('web/tests/vt_fix*.test.mjs', 'web/tests/vt_fix-menu*.test.mjs'), 'an id that starts another id: one name fits both')
        self.assertTrue(tasks.scopes_overlap(['web/tests/vt_a*.test.mjs'], ['web/tests/vt_a-extra.test.mjs']), 'a pattern and a file it matches')
        self.assertFalse(tasks.scopes_overlap(['web/tests/vt_a*.test.mjs'], ['web/tests/vt_b.test.mjs']))
        self.assertFalse(tasks.scopes_overlap(['tests/*.py'], ['tests/*.rs']), 'the ends differ')
        self.assertTrue(tasks.scopes_overlap(['tests/a*'], ['tests/*b']), 'a name can start with a and end with b')
        self.assertFalse(tasks.scopes_overlap(['crates/*/tests/vt_a*.rs'], ['crates/*/tests/vt_b*.rs']))
        self.assertTrue(tasks.scopes_overlap(['crates/*/tests/vt_a*.rs'], ['crates/core/tests/']))
        self.assertFalse(tasks.scopes_overlap(['crates/*/tests/vt_a*.rs'], ['crates/core/src/']))
        self.assertTrue(tasks.scopes_overlap(['a/**/x*.py'], ['a/b/y.py']), 'cut at `**`: the folder a holds all it can match')
        self.assertTrue(tasks.scopes_overlap(['a?c'], ['abc']))
        self.assertFalse(tasks.scopes_overlap(['a?c'], ['abd']))

    def test_the_rule_never_calls_apart_two_entries_that_allow_one_path(self):
        # the write scope of a plan (plan.Scope) is what the engine enforces: whenever two entries both allow some path, they must meet
        from pangoloop.plan import Scope
        entries = ['src/', 'src/a.py', 'src/*.py', 'src/*', 'src/a*', 'src/*b.py', 'src/?.py', 'src/deep/x.py', 'src/**/x.py', '*.md',
                   'docs/', 'tests/vt_a*.test.mjs', 'tests/vt_ab*.test.mjs', 'tests/vt_b*.test.mjs', 'tests/', '*', '**/x.py', 'tests/*/x.py']
        paths = ['src/a.py', 'src/ab.py', 'src/b.py', 'src/deep/x.py', 'src/x.py', 'README.md', 'docs/x.md', 'tests/vt_a1.test.mjs',
                 'tests/vt_ab1.test.mjs', 'tests/vt_b1.test.mjs', 'tests/unit/x.py', 'x.py', 'src/a/x.py', 'src/q.py']
        for first in entries:
            for second in entries:
                shared = [path for path in paths if Scope([first]).allows(path) and Scope([second]).allows(path)]
                if shared:
                    self.assertTrue(tasks.scopes_overlap([first], [second]), (first, second, shared))

    def test_pattern_inside_a_component_is_cautious(self):
        self.assertTrue(tasks.scopes_overlap(['src/ma*'], ['src/main.py']))
        self.assertFalse(tasks.scopes_overlap(['src/ma*'], ['lib/main.py']))

    def test_any_pair_of_entries(self):
        self.assertTrue(tasks.scopes_overlap(['a', 'b/c'], ['x', 'b/c/d']))
        self.assertFalse(tasks.scopes_overlap(['a', 'b'], ['x', 'y']))

    def test_leading_dot_slash(self):
        self.assertTrue(tasks.scopes_overlap(['./a'], ['a/b']))

    def test_empty_scope(self):
        self.assertFalse(tasks.scopes_overlap([], ['a']))


class RenderTests(unittest.TestCase):
    def setUp(self):
        self.task = tasks.parse(fixture('code-task.md'))
        self.experiment = tasks.parse(fixture('experiment-task.md'))

    def one(self, template: str, task=None, extra=None) -> str:
        return tasks.render(template, task or self.task, extra)

    def test_every_place(self):
        t = self.task
        cases = {'id': 'tokenizer-fix', 'revision': '1', 'title': t.title, 'type': 'code', 'body': t.body,
                 'goal': t.sections['Goal'], 'criteria': t.sections['Acceptance criteria'],
                 'constraints': t.sections['Constraints'], 'notes': t.sections['Notes'],
                 'write_scope': 'src/index/text/, tests/index/', 'read_also': '`docs/RULES.md`'}
        for name, value in cases.items():
            self.assertEqual(self.one('{{task.%s}}' % name), value, name)
        for name, value in (('measure', self.experiment.measure), ('seeds_work', '30'), ('seeds_held_out', '30')):
            self.assertEqual(self.one('{{task.%s}}' % name, self.experiment), value, name)

    def test_notes_empty_and_read_also_nothing(self):
        task = tasks.parse(make())
        self.assertEqual(self.one('[{{task.notes}}]', task), '[]')
        self.assertEqual(self.one('{{task.read_also}}', task), 'nothing')
        two = tasks.parse(make(HEADER + 'read_also: [a, b/c]\n'))
        self.assertEqual(self.one('{{task.read_also}}', two), '`a`, `b/c`')

    def test_extra_values(self):
        self.assertEqual(self.one('{{task.key}} {{task.seeds}}', extra={'key': 'k1', 'seeds': 7}), 'k1 7')

    def test_unknown_place_names_the_line(self):
        with self.assertRaises(tasks.TaskError) as caught:
            self.one('fine\n\nbad {{task.nope}} here\n{{task.id}} {{task.other}}')
        faults = caught.exception.faults
        self.assertEqual(len(faults), 2)
        self.assertIn('line 3', faults[0])
        self.assertIn('{{task.nope}}', faults[0])
        self.assertIn('line 4', faults[1])

    def test_experiment_place_on_code_task(self):
        with self.assertRaises(tasks.TaskError) as caught:
            self.one('{{task.measure}}')
        self.assertIn('experiment', caught.exception.faults[0])

    def test_value_is_not_scanned_again(self):
        task = tasks.parse(make(body=BODY.replace('Do the thing.', 'Use {{task.id}}, {{REPO}} and {{task.nope}}.')))
        self.assertIn('{{task.nope}}', task.body)
        out = self.one('{{task.goal}}|{{task.body}}', task)
        self.assertEqual(out.count('Use {{task.id}}, {{REPO}} and {{task.nope}}.'), 2)
        self.assertNotIn('my-task', out)

    def test_a_value_that_splits_the_plan_is_refused(self):
        with self.assertRaises(tasks.TaskError) as caught:
            self.one('{{task.key}}', extra={'key': 'a\n## Task statement\nb'})
        self.assertIn('{{task.key}}', caught.exception.faults[0])
        with self.assertRaises(tasks.TaskError):
            self.one('{{task.key}}', extra={'key': '## Nodes'})
        self.assertEqual(self.one('{{task.key}}', extra={'key': '### Nodes'}), '### Nodes')

    def test_engine_places_are_left_alone(self):
        self.assertEqual(self.one('{{REPO}} {{BRANCH}} {{task.id}} {{OTHER}}'), '{{REPO}} {{BRANCH}} tokenizer-fix {{OTHER}}')

    def test_multi_line_value_in_a_node_field_line_is_refused(self):
        template = '## Nodes\n\n### a\n- TASK: {{task.criteria}}\n- SCOPE: {{task.id}}\n'
        with self.assertRaises(tasks.TaskError) as caught:
            self.one(template)
        self.assertEqual(len(caught.exception.faults), 1)
        self.assertIn('line 4', caught.exception.faults[0])
        self.assertIn('{{task.criteria}}', caught.exception.faults[0])

    def test_multi_line_value_is_fine_outside_the_nodes_and_alone_on_a_line(self):
        out = self.one('## Nodes\n\n### a\n- TASK: t\n\n## Task statement\n\n{{task.criteria}}\n- {{task.criteria}}\n')
        self.assertIn('1. A word with a trailing comma', out)
        self.assertIn('\n2. A word with a leading quote does the same\n   when it starts', out)

    def test_one_line_value_in_a_field_line_is_fine(self):
        out = self.one('## Nodes\n\n### a\n- write_scope: {{task.write_scope}}\n')
        self.assertIn('- write_scope: src/index/text/, tests/index/', out)


class PlanTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.task = os.path.join(FIXTURES, 'code-task.md')
        self.template = os.path.join(FIXTURES, 'template.md')

    def test_plan_for_gives_a_plan_that_parses_and_checks_clean(self):
        text = tasks.plan_for(self.task, self.template, {})
        nodes = plan.parse_nodes(text)
        self.assertEqual([node['id'] for node in nodes], ['visible-tests', 'work', 'checks', 'review', 'final'])
        self.assertEqual([node['kind'] for node in nodes], ['build', 'build', 'acceptance', 'review', 'script'])
        self.assertEqual(nodes[1]['label'], 'Tokenizer and Stemmer must not break "index the word"')
        self.assertEqual(nodes[1]['write_scope'], 'src/index/text/, tests/index/')
        self.assertIn('{{REPO}}', text)
        self.assertEqual(tasks.check_plan(text), [])
        self.assertIn('1. A word with a trailing comma', text)

    def test_a_template_with_a_node_field_the_parser_rejects(self):
        with self.assertRaises(tasks.TaskError) as caught:
            tasks.plan_for(self.task, os.path.join(FIXTURES, 'template-bad.md'), {})
        self.assertEqual(len(caught.exception.faults), 1)
        self.assertIn('may_be_empty', caught.exception.faults[0])
        self.assertIn('template-bad.md', caught.exception.faults[0])

    def test_unfilled_place_and_long_line_are_reported(self):
        with open(self.template) as handle:
            template = handle.read().replace('## Task statement', '## Task statement\n\n{{unfilled}}\n' + 'z' * 1300 + '\n')
        faults = tasks.check_plan(tasks.render(template, tasks.parse(fixture('code-task.md'))))
        self.assertTrue(any('placeholder left unfilled: {{unfilled}}' in f for f in faults), faults)
        self.assertTrue(any('1300 characters' in f for f in faults), faults)

    def test_braces_of_the_body_are_not_reported_and_survive(self):
        body = BODY.replace('Do the thing.', 'Print with `println!("{{}}")` and @@x@@.\n- not a field\n')
        path = os.path.join(self.folder.name, 'braces.md')
        with open(path, 'w') as handle:
            handle.write(make(body=body))
        with open(self.template) as handle:
            text = handle.read().replace('{{task.constraints}}', '{{task.body}}')
        template = os.path.join(self.folder.name, 'tb.md')
        with open(template, 'w') as handle:
            handle.write(text)
        plan_text = tasks.plan_for(path, template, {})
        self.assertIn('`println!("{{}}")` and @@x@@.', plan_text)
        self.assertEqual(len(plan_text.split('\n')), len(tasks._render(text, tasks.parse(make(body=body)))[1].split('\n')))
        self.assertEqual(len(plan.parse_nodes(plan_text)), 5)

    def test_unfilled_place_of_the_template_is_still_reported(self):
        template = os.path.join(self.folder.name, 'tu.md')
        with open(self.template) as handle:
            text = handle.read().replace('## Task statement', '## Task statement\n\n{{PLACEHOLDER}}')
        with open(template, 'w') as handle:
            handle.write(text)
        with self.assertRaises(tasks.TaskError) as caught:
            tasks.plan_for(self.task, template, {})
        self.assertTrue(any('{{PLACEHOLDER}}' in f for f in caught.exception.faults), caught.exception.faults)

    def test_a_text_without_nodes(self):
        self.assertTrue(any('## Nodes' in f for f in tasks.check_plan('# Plan\n\nnothing\n')))

    def test_unknown_place_in_the_template_stops_plan_for(self):
        path = os.path.join(self.folder.name, 't.md')
        with open(path, 'w') as handle:
            handle.write('# Plan\n\n{{task.nope}}\n')
        with self.assertRaises(tasks.TaskError) as caught:
            tasks.plan_for(self.task, path, {})
        self.assertIn('line 3', caught.exception.faults[0])

    def test_a_bad_task_stops_plan_for(self):
        path = os.path.join(self.folder.name, 'bad.md')
        with open(path, 'w') as handle:
            handle.write(make(HEADER + 'colour: red\n'))
        with self.assertRaises(tasks.TaskError) as caught:
            tasks.plan_for(path, self.template, {})
        self.assertIn('`colour`', caught.exception.faults[0])


class MainTests(unittest.TestCase):
    def run_main(self, *argv: str):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = tasks.main(list(argv))
        return code, out.getvalue()

    def test_check_ok(self):
        self.assertEqual(self.run_main('check', os.path.join(FIXTURES, 'code-task.md')), (0, 'ok\n'))

    def test_check_faults(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, 'bad.md')
            with open(path, 'w') as handle:
                handle.write(make(HEADER + 'colour: red\n'))
            code, out = self.run_main('check', path)
        self.assertEqual(code, 2)
        self.assertIn('line 6', out)
        self.assertIn('`colour`', out)

    def test_check_missing_file(self):
        self.assertEqual(self.run_main('check', '/nonexistent/task.md')[0], 2)

    def test_plan_prints_the_plan(self):
        code, out = self.run_main('plan', os.path.join(FIXTURES, 'code-task.md'), '--template',
                                  os.path.join(FIXTURES, 'template.md'))
        self.assertEqual(code, 0)
        self.assertIn('### visible-tests', out)
        self.assertEqual([n['id'] for n in plan.parse_nodes(out)][-1], 'final')

    def test_plan_with_set(self):
        with tempfile.TemporaryDirectory() as folder:
            template = os.path.join(folder, 't.md')
            with open(template, 'w') as handle:
                handle.write('# Plan\n\nkey {{task.key}}\n\n## Nodes\n\n### a\n- label: a\n- kind: script\n- depends_on: none\n'
                             '- write_scope: nothing\n- STEPS: run `true`\n\n## Task statement\n\nnothing\n')
            code, out = self.run_main('plan', os.path.join(FIXTURES, 'code-task.md'), '--template', template, '--set', 'key=k9')
            self.assertEqual(code, 0, out)
            self.assertIn('key k9', out)
            self.assertEqual(self.run_main('plan', os.path.join(FIXTURES, 'code-task.md'), '--template', template)[0], 2)
            self.assertEqual(self.run_main('plan', os.path.join(FIXTURES, 'code-task.md'), '--template', template,
                                           '--set', 'oops')[0], 2)

    def test_plan_faults_exit_2(self):
        code, out = self.run_main('plan', os.path.join(FIXTURES, 'code-task.md'), '--template',
                                  os.path.join(FIXTURES, 'template-bad.md'))
        self.assertEqual(code, 2)
        self.assertIn('may_be_empty', out)


if __name__ == '__main__':
    unittest.main()
