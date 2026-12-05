"""What the reader is told of a card's dependencies (December 5, 2026): the engine's own words, beside its contract and never inside the card. One
project, `merge = "off"`, the stand-in model. zz is held (never merged), dm is merged (`queue done`), cx is cancelled; then four cards are read:
c1 depends on zz and dm, c0 on nothing, c2 on cx and zz, c3 on dm alone."""
import json
import os
import unittest

import support
import test_queue as tq
import test_task_stages as ts

MODULE = ts.Hold(unittest.addModuleCleanup)
SCENE: list = []
NOTE = ('This card starts only after these tasks have merged: zz. They are not merged yet, so what the card says they add is not in the code now. '
        'That is no fault of the card: do not return it for things that are absent today and that the card says its dependencies bring. '
        'A criterion that could not be met even after them is still a fault.')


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
    s.until(lambda t: all(t[name]['state'] != 'reading' and t[name]['state'] != 'submitted' for name in ('c1', 'c0', 'c2', 'c3')), 'the cards are read', seconds=420)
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
    def test_only_the_unmerged_dependency_is_named_and_the_merged_one_is_not(self):
        text = prompt_of(scene(), 'c1')
        print('\nC1:', text[text.index('This card starts'):][:200])
        self.assertIn(NOTE, text)
        self.assertNotIn('dm', NOTE)
        self.assertNotIn('tasks have merged: zz, dm', text)

    def test_a_card_with_none_or_with_all_merged_gets_no_paragraph(self):
        s = scene()
        for name in ('c0', 'c3'):
            self.assertNotIn('This card starts only after', prompt_of(s, name), name)

    def test_a_cancelled_dependency_is_named_apart_and_is_a_reason_to_return(self):
        text = prompt_of(scene(), 'c2')
        print('C2:', text[text.index('This card starts'):][:400])
        self.assertIn(NOTE, text)
        self.assertIn('cx was cancelled: the card cannot start as written. That is something to return the card for.', text)

    def test_the_cards_own_text_is_byte_identical_to_the_card(self):
        s = scene()
        for name in ('c1', 'c2'):
            path = os.path.join(s.queue_dir, 'tasks', name, 'r1.md')
            with open(path) as handle:
                self.assertEqual(handle.read(), s.cards[name], name)
            self.assertNotIn('This card starts only after', s.cards[name])

    def test_a_reading_by_hand_knows_no_queue_and_says_nothing(self):
        from pangoloop import preflight
        os.environ.pop('PANGOLOOP_READ_NOTE', None)
        self.assertNotIn('This card starts', preflight.engine_contract('verdict'))
        self.assertEqual(preflight.dependency_note([], []), '')
