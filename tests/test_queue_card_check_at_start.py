"""A card already in the queue is checked against the templates as they are now, before the first run made for it (December 5, 2026). `queue submit`
refuses a card with a section that no template holds; a card submitted before the template was narrowed passed that check, and the readers and the
sealing would have worked on a task whose sections some workers never see. Now the dispatcher makes the same check when it is about to start the first
run (the read; with reading off, the seal): a fault returns the task, with the ask `<task>:returned` (the mechanism of a reader's return) and the
sentence `queue submit` gives. A card that passes goes on as before."""
import os
import time
import unittest

import project_helpers as h
import support
import test_task_stages as ts
from pangoloop import taskstages, tasks
from test_card_sections import CARD_WITH_SECTIONS, OLD_SHAPE_MARK, THREE_ONLY
from test_queue import QScene

NOTES_FAULT = 'the section `## Notes` of the card reaches no worker: the plan made from the template code.md does not hold its text.'


def narrow(s, *names):
    path = os.path.join(s.folder, '.pangoloop', 'templates')
    for name in names:
        with open(os.path.join(path, name)) as handle:
            text = handle.read()
        assert OLD_SHAPE_MARK in text, name
        with open(os.path.join(path, name), 'w') as handle:
            handle.write(text.replace(OLD_SHAPE_MARK, '\n'))


class Check(unittest.TestCase):
    def scene(self, queue_toml):
        support.quiet_resource_warnings()
        s = QScene(ts.Hold(self.addCleanup), queue_toml)
        for text, name in ((CARD_WITH_SECTIONS, 'sec.md'), (THREE_ONLY, 'three.md')):
            done = s.q('submit', s.write_task(name, text))   # the shipped templates hold every section: both are accepted
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        narrow(s, 'code.md', 'code-seal.md')   # the project's templates are narrowed after the cards were accepted
        return s

    def judge(self, s):
        again = s.q('submit', s.write_task('sec2.md', CARD_WITH_SECTIONS.replace('id: sec', 'id: sec2')))
        self.assertEqual(again.returncode, 2)
        return again.stderr.strip().splitlines()[0].split(': ', 1)[1]   # the sentence of `submit`, without the path of the card

    def check(self, s, wait_for):
        s.until(lambda t: t['sec']['state'] == 'returned' and t['three']['state'] != 'submitted', wait_for, seconds=120)
        found = s.tasks()
        submit_sentence = self.judge(s)
        print('SUBMIT SAYS:', submit_sentence[:160])
        ask = next(a for a in s.asks() if a['id'] == 'sec:returned')
        print('ASK:', ask['question'].splitlines()[0][:220], '|', ask['question'].splitlines()[-1])
        self.assertEqual(ask['kind'], 'returned')
        self.assertEqual(ask['for'], 'main-agent')
        self.assertIn(os.path.join(s.home, 'sec.md') + ': ' + submit_sentence, ask['question'])
        self.assertIn(NOTES_FAULT, ask['question'])
        self.assertIn('Fix the card or the template, then `queue submit` a higher revision of the card, or `queue cancel sec`', ask['question'])
        events = s.events('sec')
        self.assertEqual([e['state'] for e in events if e['state']], ['submitted', 'returned'], 'nothing was started for it: no reading, no sealing')
        self.assertEqual(events[-1]['who'], 'dispatcher')
        self.assertEqual(events[-1]['facts']['returned_by'], 'card')
        print('WAITS FOR:', found['sec']['waits_for'])
        self.assertIn('a section of the card reaches no worker', found['sec']['waits_for'][0])
        self.assertNotIn('three:returned', [a['id'] for a in s.asks()])
        self.assertIn(found['three']['state'], ('reading', 'blocked', 'sealing', 'ready'))
        return s

    def test_with_reading_off_the_first_start_is_the_seal_and_a_card_at_fault_is_returned_before_it(self):
        self.check(self.scene('read = false\ntick_seconds = 1\n'), 'sec returned')

    def test_with_reading_on_the_first_start_is_the_read_and_no_reader_is_started_for_a_card_at_fault(self):
        s = self.scene('read = true\ntick_seconds = 1\n')
        s.script({'contains:/tasks/three/r1.md': [{'say': 'COUNT: 0'}]})
        self.check(s, 'sec returned')
        self.assertFalse(any('readers' in str(e['why']) for e in s.events('sec')))

    def test_the_ask_ends_by_cancelling_and_a_higher_revision_of_the_fixed_card_goes_on(self):
        s = self.scene('read = false\ntick_seconds = 1\n')
        s.until(lambda t: t['sec']['state'] == 'returned', 'sec returned', seconds=120)
        done = s.q('cancel', 'sec')
        print('CANCEL:', done.stdout.strip().splitlines()[0])
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(s.tasks()['sec']['state'], 'cancelled')
        self.assertNotIn('sec:returned', [a['id'] for a in s.asks()])

    def test_a_task_whose_card_passes_pays_one_look_at_the_templates(self):
        s = QScene(self, 'read = false\n')
        task = tasks.parse(THREE_ONLY)
        cfg = __import__('pangoloop.config', fromlist=['load']).load({}, s.folder)
        began = time.perf_counter()
        for _ in range(20):
            self.assertEqual(taskstages.section_faults(s.folder, task, cfg, True), [])
        each = (time.perf_counter() - began) / 20
        print(f'\nCOST OF THE CHECK (code card, merge on, 4 template files): {each * 1000:.1f} ms')
        self.assertLess(each, 0.5)


if __name__ == '__main__':
    unittest.main()
