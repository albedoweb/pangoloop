"""What the reader is told of a card's dependencies (December 5, 2026, changed in 0.3.19): a task with `depends_on` is not read until every
predecessor is done, so a dependant of an unmerged or cancelled task stays `submitted` with a sentence naming it and no reader is called; a
dependant whose predecessors are all done is read and gets no paragraph about unmerged dependencies. One project, `merge = "off"`, the stand-in
model. zz is held (never merged), dm is merged (`queue done`), cx is cancelled; then four cards are submitted: c1 depends on zz and dm, c0 on
nothing, c2 on cx and zz, c3 on dm alone."""
import json
import os
import unittest

import support
import test_queue as tq
import test_task_stages as ts

MODULE = ts.Hold(unittest.addModuleCleanup)
SCENE: list = []


def scene():
    if SCENE:
        return SCENE[0]
    support.quiet_resource_warnings()
    s = tq.QScene(MODULE, 'read = true\ntick_seconds = 1\nmax_reading = 8\nmerge = "off"\n')
    s.cards = {}
    s.submit(tq.plain_task('zz'))
    s.ok('hold', 'zz')
    s.preseal(tq.plain_task('dm'), {'test_hidden.py': tq.plain_hidden('src/dm/')})
    s.submit(tq.plain_task('dm'))
    s.until(lambda t: t['dm']['state'] == 'verified', 'dm verified', seconds=420)
    s.ok('done', 'dm')
    s.submit(tq.plain_task('cx'))
    s.ok('cancel', 'cx')
    for name, depends in (('c1', '[zz, dm]'), ('c0', '[]'), ('c2', '[cx, zz]'), ('c3', '[dm]')):
        s.cards[name] = tq.plain_task(name, depends=depends)
        s.submit(s.cards[name])
    s.until(lambda t: all(t[name]['state'] not in ('reading', 'submitted') for name in ('c0', 'c3')), 'the cards without an open predecessor are read', seconds=420)
    for _ in range(3):   # a few more passes: the waiting ones must still not be read
        s.tick()
    s.final = s.tasks()
    SCENE.append(s)
    return s


def prompt_of(s, name):
    """The prompt the stand-in reader was given for the card `name` (the log line whose prompt holds the card's file in the queue)."""
    with open(s.env['STUB_LOG']) as handle:
        lines = [json.loads(line) for line in handle if line.strip()]
    found = [item['prompt'] for item in lines if not item.get('node') and f'/tasks/{name}/r1.md' in item['prompt']]
    assert found, f'no reader of {name} was called: {len(lines)} calls'
    return found[0]


class ReadNote(unittest.TestCase):
    def test_a_dependant_of_an_unmerged_task_stays_submitted_and_names_it(self):
        s = scene()
        item = s.final['c1']
        self.assertEqual(item['state'], 'submitted')
        self.assertTrue(any('depends on zz' in reason and 'not read until zz is' in reason for reason in item['waits_for']), item['waits_for'])
        self.assertFalse(any('dm' in reason for reason in item['waits_for']), 'the merged predecessor is not named: ' + repr(item['waits_for']))
        with self.assertRaises(AssertionError):
            prompt_of(s, 'c1')   # no reader was called

    def test_a_dependant_of_a_cancelled_task_stays_submitted_and_names_it(self):
        s = scene()
        item = s.final['c2']
        self.assertEqual(item['state'], 'submitted')
        self.assertTrue(any('depends on cx, which is cancelled' in reason for reason in item['waits_for']), item['waits_for'])
        with self.assertRaises(AssertionError):
            prompt_of(s, 'c2')

    def test_a_card_with_none_or_with_all_done_is_read_and_gets_no_paragraph(self):
        s = scene()
        for name in ('c0', 'c3'):
            self.assertNotIn(s.final[name]['state'], ('submitted', 'reading'), name)
            self.assertNotIn('This card starts only after', prompt_of(s, name), name)

    def test_the_cards_own_text_is_byte_identical_to_the_card(self):
        s = scene()
        for name in ('c0', 'c1', 'c2', 'c3'):
            path = os.path.join(s.queue_dir, 'tasks', name, 'r1.md')
            with open(path) as handle:
                self.assertEqual(handle.read(), s.cards[name], name)
            self.assertNotIn('This card starts only after', s.cards[name])

    def test_a_reading_by_hand_knows_no_queue_and_says_nothing(self):
        from pangoloop import preflight
        os.environ.pop('PANGOLOOP_READ_NOTE', None)
        self.assertNotIn('This card starts', preflight.engine_contract('verdict'))
        self.assertEqual(preflight.dependency_note([], []), '')
