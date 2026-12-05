"""Every section of a task card reaches every worker (December 5, 2026). The shipped templates gave the workers only Goal, Acceptance criteria and
Constraints; Notes and the sections a card adds were read by the readers alone. Now the shipped templates end the statement with
`{{task.other_sections}}`, and `task check` and `queue submit` refuse a card with a section that no plan made from the project's templates holds."""
import json
import os
import subprocess
import sys
import unittest

import project_helpers as h
import support
import test_task_stages as ts
from pangoloop import answercheck, example_templates, preflight, tasks, taskstages
from test_queue import QScene, plain_task

CARD_WITH_SECTIONS = plain_task('sec').replace('## Constraints\nChange only the write scope.\n', (
    '## Constraints\nChange only the write scope.\n\n## Notes\nThe sample data lives in data/sample.csv (do not rename it).\n\n'
    '## Must not change\nThe public function `parse` keeps its signature.\n\n## History\nThe first try used a regex.\n'))
THREE_ONLY = plain_task('three')
OLD_SHAPE_MARK = '\n{{task.other_sections}}\n'


class Shipped(unittest.TestCase):
    def test_every_shipped_template_holds_every_section_once_in_its_statement(self):
        task = tasks.parse(CARD_WITH_SECTIONS)
        self.assertEqual(list(task.sections), ['Goal', 'Acceptance criteria', 'Constraints', 'Notes', 'Must not change', 'History'])
        for name, template in example_templates.TEMPLATES.items():
            self.assertEqual(tasks.sections_lost(template, task), [], name)
            values = tasks._values(task, None)
            dummy = {found.group(1): 'x' for found in tasks.PLACE.finditer(template) if found.group(1) not in values}
            text, checked = tasks._render(template, task, dummy)
            statement = text.split('\n## Task statement', 1)[1]
            for title, body in task.sections.items():
                self.assertEqual(statement.count(body.strip()), 1, (name, title))
            for title in ('Notes', 'Must not change', 'History'):
                self.assertIn(f'\n## {title}\n', statement, (name, title))
            order = [statement.index(f'## {title}') for title in ('Notes', 'Must not change', 'History')]
            self.assertEqual(order, sorted(order), name)
            self.assertIn('\nCriteria:\n', statement, 'the label the answer check reads stays')
            self.assertIn('\nConstraints:\n', statement)
            print(f'{name}: holds', ', '.join(task.sections))

    def test_a_card_with_three_sections_makes_the_same_statement_as_before_with_nothing_added(self):
        task = tasks.parse(THREE_ONLY)
        for name, template in example_templates.TEMPLATES.items():
            text = tasks._render(template, task, {found.group(1): 'x' for found in tasks.PLACE.finditer(template)
                                                  if found.group(1) not in tasks._values(task, None)})[0]
            self.assertNotIn('## Notes', text, name)
            self.assertEqual(tasks.sections_lost(template, task), [], name)

    def test_the_answer_check_still_reads_the_criteria_with_other_sections_in_the_statement(self):
        from pangoloop import answercheck
        task = tasks.parse(CARD_WITH_SECTIONS.replace('## Notes\n', '## Notes\n1. a numbered line in the notes.\n'))
        template = example_templates.CODE
        values = tasks._values(task, None)
        dummy = {found.group(1): 'x' for found in tasks.PLACE.finditer(template) if found.group(1) not in values}
        text = tasks._render(template, task, dummy)[0]
        self.assertEqual(answercheck.criteria_numbers(text), [1])


class InAProject(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        support.quiet_resource_warnings()
        cls.s = QScene(ts.Hold(cls.addClassCleanup), 'read = false\nmerge = "auto"\ntick_seconds = 1\n')
        cls.path = os.path.join(cls.s.folder, '.pangoloop', 'templates')

    def narrow(self, name):
        with open(os.path.join(self.path, name)) as handle:
            text = handle.read()
        self.assertIn(OLD_SHAPE_MARK, text)
        with open(os.path.join(self.path, name), 'w') as handle:   # the old shape: three places only
            handle.write(text.replace(OLD_SHAPE_MARK, '\n'))

    def card(self, text, name):
        path = self.s.write_task(name, text)
        return path

    def test_00_the_shipped_templates_accept_a_card_with_sections(self):
        s = self.s
        path = self.card(CARD_WITH_SECTIONS, 'sec.md')
        done = h.pangoloop('task', 'check', path, cwd=s.folder, env=s.env)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        done = s.q('submit', path)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        listing = h.pangoloop('task', 'templates', cwd=s.folder, env=s.env).stdout
        self.assertNotIn('carries only three', listing)

    def test_10_a_template_in_the_old_shape_refuses_a_card_with_other_sections_and_accepts_three(self):
        s = self.s
        for name in ('code.md', 'code-seal.md', 'merge-clean.md', 'merge-conflict.md'):
            self.narrow(name)
        path = self.card(CARD_WITH_SECTIONS.replace('id: sec', 'id: sec2'), 'sec2.md')
        check = h.pangoloop('task', 'check', path, cwd=s.folder, env=s.env)
        print('\nTASK CHECK:', check.stderr.strip() or check.stdout.strip())
        self.assertNotEqual(check.returncode, 0)
        for title in ('Notes', 'Must not change', 'History'):
            self.assertIn(f'the section `## {title}` of the card reaches no worker: the plan made from the template code.md does not hold its '
                          'text. Put `{{task.body}}` (the whole card) or `{{task.other_sections}}`', check.stdout + check.stderr)
        self.assertIn('or remove the section from the card', check.stdout + check.stderr)
        submit = s.q('submit', path)
        print('SUBMIT:', (submit.stderr.strip() or submit.stdout.strip()).splitlines()[0])
        self.assertEqual(submit.returncode, 2)
        self.assertIn('the section `## Notes` of the card reaches no worker', submit.stderr)
        self.assertNotIn('sec2', s.tasks())
        three = self.card(THREE_ONLY, 'three.md')
        self.assertEqual(h.pangoloop('task', 'check', three, cwd=s.folder, env=s.env).returncode, 0)
        done = s.q('submit', three)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    def test_20_task_templates_and_doctor_say_which_templates_cannot_carry_other_sections(self):
        s = self.s
        listing = h.pangoloop('task', 'templates', cwd=s.folder, env=s.env).stdout
        print('\nTEMPLATES:', [line for line in listing.splitlines() if 'carries' in line][:2])
        self.assertIn('template code.md', listing)
        row = next(line for line in listing.splitlines() if line.startswith('template') and 'code.md' in line)
        self.assertIn('(carries only three sections of a card)', row)
        experiment = next(line for line in listing.splitlines() if 'experiment.md' in line)
        self.assertNotIn('carries only three', experiment)
        doctor = h.pangoloop('doctor', '--json', cwd=s.folder, env=s.env)
        rows = json.loads(doctor.stdout)
        rows = rows['checks'] if isinstance(rows, dict) else rows
        found = [row for row in rows if row['check'] == 'templates']
        print('DOCTOR ROW:', found)
        self.assertEqual([row['state'] for row in found], ['warn'])
        self.assertIn('code.md', found[0]['detail'])
        self.assertIn('{{task.body}}', found[0]['detail'])


FENCED = '```\n7. in a fence\n```\n'
NUMBERED_CARD = plain_task('num').replace('## Constraints\nChange only the write scope.\n', (
    '## Constraints\nChange only the write scope.\n\n## Notes\n1. a numbered line in the notes\n2. another\n3. and another\n\n'
    '## Plan\n1. first step\n2. second step\n' + FENCED))


def statement_of(template, task):
    values = tasks._values(task, None)
    dummy = {found.group(1): 'x' for found in tasks.PLACE.finditer(template) if found.group(1) not in values}
    return tasks._render(template, task, dummy)[0]


class NumberingOfCriteria(unittest.TestCase):
    """`answercheck.criteria_numbers` reads the criteria in a labelled statement, in a body-only statement and in both; and none otherwise."""
    def forms(self):
        task = tasks.parse(NUMBERED_CARD.replace('1. The file src/num/work.txt exists.', '1. The file src/num/work.txt exists.\n2. A second criterion.'))
        head = example_templates.CODE.split('## Task statement\n', 1)[0]
        labelled = example_templates.CODE
        body_only = head + '## Task statement\n\n{{task.body}}\n'
        both = labelled.replace('{{task.other_sections}}', '{{task.body}}')
        return task, labelled, body_only, both

    def test_the_three_forms_give_the_criteria_of_the_card_and_not_the_numbers_of_other_sections(self):
        task, labelled, body_only, both = self.forms()
        got = {name: answercheck.criteria_numbers(statement_of(text, task)) for name, text in
               (('labelled', labelled), ('body only', body_only), ('both', both))}
        print('\nCRITERIA NUMBERS:', got)
        self.assertEqual(got, {'labelled': [1, 2], 'body only': [1, 2], 'both': [1, 2]})

    def test_a_statement_with_neither_has_no_criteria_and_numbered_lines_in_a_fence_or_indented_are_none(self):
        self.assertEqual(answercheck.criteria_numbers('## Task statement\n\nGoal.\n\n1. a list\n2. of things\n'), [])
        text = '## Task statement\n\nCriteria:\n\n1. One.\n   2. indented, a continuation\n```\n3. in a fence\n```\n2. Two.\n\nConstraints:\n\n9. no\n'
        self.assertEqual(answercheck.criteria_numbers(text), [1, 2])
        card = tasks.parse(plain_task('f').replace('1. The file src/f/work.txt exists.', '1. One.\n   2. indented\n```\n3. fenced\n```\n2. Two.'))
        self.assertEqual([item.number for item in card.criteria], [1, 2], 'the card\'s own numbering agrees')
        self.assertEqual(answercheck.criteria_numbers(statement_of(example_templates.CODE, card)), [1, 2])

    def test_no_criteria_is_handled_as_before_the_reading_text_says_none_and_a_test_line_names_no_criterion_of_the_task(self):
        answer = 'TEST: tests/a.py :: test_a -> criterion 1: ok'
        faults = answercheck.faults(answer, ['tests/a.py'], answercheck.criteria_numbers('## Task statement\n\nno numbers\n'), {}, None)
        print('NONE:', faults)
        self.assertTrue(faults)


def write_templates(folder, how):
    for name, text in example_templates.TEMPLATES.items():
        head = text.split('## Task statement\n', 1)[0]
        if how == 'body only':
            text = head + '## Task statement\n\n{{task.body}}\n'
        else:
            text = text.replace('{{task.other_sections}}', '{{task.body}}')
        with open(os.path.join(folder, '.pangoloop', 'templates', name), 'w') as handle:
            handle.write(text)


class BodyForms(unittest.TestCase):
    """A project whose templates carry the card with `{{task.body}}` alone, or after the labelled block (three sections are then there twice)."""
    def run_form(self, how):
        support.quiet_resource_warnings()
        s = QScene(ts.Hold(self.addCleanup), 'read = false\nmerge = "auto"\ntick_seconds = 1\n')
        write_templates(s.folder, how)
        h.pangoloop('task', 'templates', '--write-missing', cwd=s.folder, env=s.env)   # the roles the plans name (the templates are there already)
        path = s.write_task('sec.md', CARD_WITH_SECTIONS)
        check = h.pangoloop('task', 'check', path, cwd=s.folder, env=s.env)
        self.assertEqual(check.returncode, 0, check.stdout + check.stderr)
        self.assertNotIn('reaches no worker', check.stdout + check.stderr)
        submit = s.q('submit', path)
        self.assertEqual(submit.returncode, 0, submit.stdout + submit.stderr)
        listing = h.pangoloop('task', 'templates', cwd=s.folder, env=s.env).stdout
        self.assertNotIn('carries only three', listing)
        rows = json.loads(h.pangoloop('doctor', '--json', cwd=s.folder, env=s.env).stdout)
        rows = rows['checks'] if isinstance(rows, dict) else rows
        self.assertEqual([row for row in rows if row['check'] == 'templates'], [])
        printed = []
        for stage in ('run', 'seal'):   # `task plan` makes the plan through `make_plan`, which runs `tasks.check_plan` on it
            done = h.pangoloop('task', 'plan', path, '--stage', stage, cwd=s.folder, env=s.env)
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
            plan_file = os.path.join(s.folder, f'plan-{stage}.md')
            with open(plan_file, 'w') as handle:
                handle.write(done.stdout)
            self.assertIn('## Must not change', done.stdout)
            code = 'import json, sys\nfrom pangoloop import preflight\nprint(json.dumps(preflight.check_file(sys.argv[1])))\n'
            run = subprocess.run([sys.executable, '-c', code, plan_file], cwd=s.folder, env=s.env, capture_output=True, text=True)   # in the project: its roles
            self.assertEqual(run.returncode, 0, run.stderr)
            printed.append((stage, json.loads(run.stdout)))
        print(f'\n{how}: preflight.check_file of the rendered plans (run, seal):', printed)
        self.assertEqual([found for _, found in printed], [[], []])
        return s

    def test_body_alone_passes_check_submit_listing_doctor_and_the_plan_checks(self):
        self.run_form('body only')

    def test_the_labelled_block_followed_by_body_passes_the_same(self):
        self.run_form('both')


if __name__ == '__main__':
    unittest.main()
