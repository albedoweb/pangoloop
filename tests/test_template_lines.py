"""The lines of the shipped templates, once the places are filled, and the refusal of a plan whose line is too long.

A worker's file tool cuts a line much longer than `preflight.LONG_LINE` (1,200 characters). A project adds a sentence of its own to a
shipped template, and a task fills places with its own paths; so a shipped line, once filled for an ordinary task, must leave the project
room: no line of any plan made from a shipped template is longer than 700 characters."""
import os
import unittest

import support
from pangoloop import config, example_templates, plan, tasks, taskstages
from test_task_stages import Scene, code_task

LIMIT = 700
CRITERIA = '\n'.join(f'{number}. ' + ('Criterion text that says what must hold, in a plain sentence of a task. ' * 3)[:117] for number in range(1, 11))
RULE = 'A rule of the project that is long enough to count as one line of three hundred characters, with no break in it. ' * 3
HEADER = ('---\nid: sample-task\ntype: {type}\ntitle: A task of ordinary size\nwrite_scope: [src/index/, src/lib/core/, tests/index/]\n'
          'read_also: [docs/RULES.md, docs/DESIGN.md]\n{extra}---\n')
BODY = f'## Goal\nDo the thing, in a few words.\n\n## Acceptance criteria\n{CRITERIA}\n\n## Constraints\n{RULE[:300]}\nMore.\n'
SETTINGS = {'checks': ['python3 -m unittest discover -s tests', 'python3 -m compileall -q src'], 'tests_compile': 'python3 -m compileall -q tests',
            'hidden_tests': 'tests/hidden', 'hidden_command': 'python3 -m unittest discover -s tests/hidden', 'new_tests': ['tests/{id}_test.py']}


def task_of(kind):
    extra = 'measure: sh bench/measure.sh --seeds {seeds}\nseeds_work: 3\nseeds_held_out: 3\n' if kind == 'experiment' else ''
    return tasks.parse(HEADER.format(type=kind, extra=extra) + BODY, 'sample.md')


def places_of(task):
    cfg = config.Config()
    cfg.tasks = dict(SETTINGS)
    extra = taskstages.extras(task, cfg, [1, 2, 3] if task.type == 'experiment' else None)
    checks = [f'`{command}`' for command in SETTINGS['checks']]
    extra.update(merge_commit='abcdef1234', merge_verify=' '.join(checks), merge_steps=' ; '.join('run ' + c for c in checks), merge_checks=' '.join(checks))
    return extra


class ShippedLines(unittest.TestCase):
    def test_no_line_of_a_plan_made_from_a_shipped_template_is_longer_than_700_characters(self):
        for name, template in example_templates.TEMPLATES.items():
            task = task_of('experiment' if name.startswith('experiment') else 'code')
            extra = places_of(task)
            lines = template.split('\n')
            for number, line in enumerate(lines, 1):
                filled = tasks._render(line, task, extra)[0]
                longest = max(len(part) for part in filled.split('\n'))
                self.assertLessEqual(longest, LIMIT, f'{name} line {number} is {longest} characters once filled (limit {LIMIT}): {line[:80]}...')
            plan_text = tasks._render(template, task, extra)[0]
            for number, line in enumerate(plan_text.split('\n'), 1):
                self.assertLessEqual(len(line), LIMIT, f'the plan made from {name}: line {number} is {len(line)} characters')

    def test_a_place_that_carries_a_projects_text_stands_on_its_own_line_in_a_field(self):
        for name, template in example_templates.TEMPLATES.items():
            lines = template.split('\n')
            for number, line in enumerate(lines, 1):
                carried = [p for p in tasks.PLACE.findall(line) if p in ('read_also', 'hidden_command', 'report_path', 'measure_work')]
                if carried and len(line) > 300:
                    self.fail(f'{name} line {number} has the place {carried[0]} in a line of {len(line)} characters; put it on a line of its own')

    def test_a_node_field_goes_on_in_indented_lines(self):
        text = ('# Plan\n\n## Nodes\n\n### a\n- label: x\n- kind: build\n- role: coder\n- depends_on: none\n- write_scope: src/\n'
                '- TASK: First paragraph.\n  Second paragraph.\n  Third.\n- DELIVERABLE: d\n- SCOPE: s\n- VERIFY: none\n- STOP WHEN: done\n\n## Task statement\n')
        node = plan.parse_nodes(text)[0]
        self.assertEqual(node['TASK'], 'First paragraph.\nSecond paragraph.\nThird.')
        self.assertEqual(node['DELIVERABLE'], 'd', 'a field after the indented lines is its own')


class TheRefusal(unittest.TestCase):
    def scene(self):
        return Scene(self)

    def template_path(self, s, name):
        return os.path.join(s.folder, '.pangoloop', 'templates', name)

    def test_a_long_line_from_a_filled_place_says_the_template_is_as_shipped_and_names_the_place(self):
        s = self.scene()
        paths = ''.join(f'\n  - docs/{"x" * 40}{number}.md' for number in range(30))
        path = s.write_task('long.md', code_task().replace('read_also: [docs/RULES.md]', f'read_also:{paths}'))
        done = s.task('plan', path, '--stage', 'seal')
        self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
        text = done.stdout + done.stderr
        self.assertIn('more than 1200', text)
        self.assertIn('is as the package ships it', text)
        self.assertIn('the place `{{task.read_also}}` fills', text)
        self.assertIn('code-seal.md', text)

    def test_a_long_line_from_the_projects_own_sentence_says_the_line_is_not_the_shipped_one_and_how_to_see_it(self):
        s = self.scene()
        shipped = example_templates.TEMPLATES['code-seal.md']
        mine = shipped.replace('  Also read:\n  {{task.read_also}}\n', '  Also read:\n  {{task.read_also}}\n  ' + 'The project says this, and then more. ' * 40 + '\n')
        with open(self.template_path(s, 'code-seal.md'), 'w') as handle:
            handle.write(mine)
        done = s.task('plan', s.task_file, '--stage', 'seal')
        self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
        text = done.stdout + done.stderr
        self.assertIn('is not the shipped line', text)
        self.assertIn('task templates --diff code-seal.md', text)
        self.assertIn('--write-differing', text)
        self.assertIn('no place', text, 'the line holds its own characters and fills no place')

    def test_the_line_number_of_the_template_is_the_one_of_the_file_the_person_edits(self):
        s = self.scene()
        mine = example_templates.TEMPLATES['code-seal.md'].replace('The code does not exist yet', 'Z' * 1300 + ' The code does not exist yet')
        with open(self.template_path(s, 'code-seal.md'), 'w') as handle:
            handle.write(mine)
        done = s.task('plan', s.task_file, '--stage', 'seal')
        self.assertEqual(done.returncode, 2)
        want = next(number for number, line in enumerate(mine.split('\n'), 1) if 'ZZZZ' in line)
        self.assertIn(f'line {want} of code-seal.md is not the shipped line', done.stdout + done.stderr)


if __name__ == '__main__':
    unittest.main()
