"""What the readers and the reviewer find can stop a task (written December 5, 2026).

A: the readers' answers are counted by kind. B: `[queue] read_gate` and the ask `read-faults`, in the queue with the stand-in model: the three
values, the two ways out, the reader that asks for a return. C: the readers' text is a role file, and the engine's contract is appended to it.
D: a review's verdict is its LAST `VERDICT:` line, a PASS with a FINDING is refused, and a review of a task card that passes without its table
is refused once. No model and no network: the stand-in of tests/task_stub.py answers every worker.
"""
import concurrent.futures
import os
import re
import types
import unittest

import project_helpers as h
import support
import test_queue as tq
import test_task_stages as ts
from pangoloop import config, plan, preflight, readgate, roles


def setUpModule():
    support.quiet_resource_warnings()
    POOL.append(concurrent.futures.ThreadPoolExecutor(max_workers=3))
    for gate in ('off', 'contradiction', 'any'):
        FUTURES[gate] = POOL[0].submit(gate_scene, gate)


def tearDownModule():
    POOL[0].shutdown(wait=True)
    POOL.clear()
    FUTURES.clear()


POOL: list = []
FUTURES: dict = {}
MODULE = ts.Hold(unittest.addModuleCleanup)


# ---------------------------------------------------------------------------------------------------------------- A: the kinds

class Kinds(unittest.TestCase):
    def kinds_of(self, text):
        return [kind for kind, _ in preflight.fault_items(text)]

    def test_the_kinds_are_read_from_several_ways_of_numbering(self):
        text = '\n'.join(['COUNT: 8', '1. CONTRADICTION: a', '2) Two readings: b', '**3. CANNOT BE MET** c', '### 4. Kind: CONTRADICTION',
                          '5. **Kind: TWO READINGS**', '- 6. cannot be met: f', '**7.** CONTRADICTION: g', '8. Kind: Two Readings: h'])
        self.assertEqual(self.kinds_of(text), ['contradiction', 'two_readings', 'cannot_be_met', 'contradiction', 'two_readings',
                                               'cannot_be_met', 'contradiction', 'two_readings'])
        stats = preflight.fault_stats(text)
        self.assertEqual((stats['count'], stats['contradiction'], stats['two_readings'], stats['cannot_be_met']), (8, 3, 3, 2))

    def test_a_numbered_line_of_no_kind_is_no_fault_and_ends_the_item_before_it(self):
        text = 'COUNT: 1\n1. CONTRADICTION: the goal and the note\n   both places:\n   1. "goal" (line 3)\n2. Summary: one real fault\nplain tail\n'
        items = preflight.fault_items(text)
        self.assertEqual(len(items), 1)
        self.assertIn('both places', items[0][1])
        self.assertNotIn('plain tail', items[0][1], 'a numbered line that is no fault ends the item')
        self.assertEqual(preflight.fault_stats(text)['count'], 1)

    def test_a_declared_count_that_disagrees_is_said_and_the_larger_number_is_used(self):
        more_declared = preflight.fault_stats('COUNT: 3\n1. CONTRADICTION: a\n')
        self.assertEqual((more_declared['count'], more_declared['declared'], more_declared['parsed']), (3, 3, 1))
        line = preflight.fault_line('quick', more_declared)
        self.assertIn('quick: 3 faults (1 contradiction)', line)
        self.assertIn('declares COUNT: 3 and has 1 numbered fault of a known kind, the larger number is used', line)
        more_parsed = preflight.fault_stats('COUNT: 1\n1. CONTRADICTION: a\n2. TWO READINGS: b\n')
        self.assertEqual(more_parsed['count'], 2)
        self.assertIn('declares COUNT: 1 and has 2 numbered faults', preflight.fault_line('quick', more_parsed))
        agreeing = preflight.fault_stats('COUNT: 3\n1. CONTRADICTION: a\n2. TWO READINGS: b\n3. TWO READINGS: c\n')
        self.assertEqual(preflight.fault_line('quick', agreeing), 'quick: 3 faults (1 contradiction, 2 two readings)')
        self.assertEqual(preflight.fault_line('quick', preflight.fault_stats('COUNT: 0\n')), 'quick: 0 faults')

    def test_an_answer_without_a_count_line_is_said_to_have_none(self):
        stats = preflight.fault_stats('I read it and found nothing.')
        self.assertIsNone(stats['declared'])
        self.assertIn('no readable COUNT line', preflight.fault_line('quick', stats))
        with_items = preflight.fault_stats('1. CONTRADICTION: a\n')
        self.assertIn('quick: 1 fault (1 contradiction); no readable COUNT line', preflight.fault_line('quick', with_items))
        self.assertIsNone(preflight.fault_stats('COUNT: many\n')['declared'])


class Decision(unittest.TestCase):
    ONE = 'COUNT: 1\n1. TWO READINGS: "about" can mean two things\n'
    TWO = 'COUNT: 2\n1. CONTRADICTION: the goal says A (line 2) and the constraint says not A (line 9)\n2. CANNOT BE MET: never defined\n'
    CLEAN = 'COUNT: 0\n'

    def test_off_never_stops_and_contradiction_stops_only_for_a_contradiction_of_any_reader(self):
        answers = {'quick': self.ONE, 'careful': self.TWO}
        self.assertIsNone(readgate.decide(answers, 'off', 'x/summary.md'))
        stop = readgate.decide(answers, 'contradiction', 'x/summary.md')
        self.assertEqual(stop['hit'], ['careful'])
        self.assertEqual(stop['readers']['quick']['two_readings'], 1)
        self.assertEqual(stop['readers']['careful']['contradiction'], 1)
        self.assertIn('the goal says A', stop['quote']['careful'])
        self.assertNotIn('never defined', stop['quote']['careful'], 'only the faults of the kind that stops it are quoted')
        self.assertIsNone(readgate.decide({'quick': self.ONE, 'careful': self.CLEAN}, 'contradiction', 'x'))

    def test_any_stops_for_any_fault_for_no_count_line_and_for_a_reader_that_did_not_answer(self):
        self.assertEqual(readgate.decide({'quick': self.ONE, 'careful': self.CLEAN}, 'any', 'x')['hit'], ['quick'])
        self.assertEqual(readgate.decide({'quick': self.CLEAN, 'careful': 'no count here'}, 'any', 'x')['hit'], ['careful'])
        self.assertIsNone(readgate.decide({'quick': self.CLEAN, 'careful': self.CLEAN}, 'any', 'x'))
        stop = readgate.decide({'quick': self.CLEAN}, 'any', 'x', failed='a reader gave no answer')
        self.assertEqual((stop['hit'], stop['failed']), ([], 'a reader gave no answer'))
        self.assertIsNone(readgate.decide({'quick': self.CLEAN}, 'contradiction', 'x', failed='a reader gave no answer'),
                          'a reader that did not answer stops a task under `any` only')

    def test_the_quote_is_the_first_1500_characters(self):
        text = readgate.quote('COUNT: 1\n1. CONTRADICTION: ' + 'x' * 3000, 'contradiction')
        self.assertEqual(len(text), readgate.QUOTE_LIMIT + len(' ...'))
        self.assertTrue(text.startswith('1. CONTRADICTION: xxx'))

    def test_the_ask_names_the_counts_the_quote_the_file_and_the_two_ways_out(self):
        stop = readgate.decide({'quick': self.ONE, 'careful': self.TWO}, 'contradiction', '/runs/.task-reads/t-r1/summary.md')
        text = readgate.ask_text('t', stop)
        for part in ('`[queue] read_gate = "contradiction"`', 'quick: 1 fault (1 two readings)', 'careful: 2 faults (1 contradiction, 1 cannot be met)',
                     'the goal says A (line 2)', '/runs/.task-reads/t-r1/summary.md', '`queue return t --reason ...`',
                     '`queue rule t --accept-reading --reason ...`'):
            self.assertIn(part, text)


class Setting(unittest.TestCase):
    def test_read_gate_is_off_by_default_and_takes_the_four_words_only(self):
        self.assertEqual(config.parse_queue(None, None)['read_gate'], 'off')
        for word in ('off', 'verdict', 'contradiction', 'any'):
            self.assertEqual(config.parse_queue({'read_gate': word}, None)['read_gate'], word)
        with self.assertRaises(SystemExit) as stop:
            config.parse_queue({'read_gate': 'sometimes'}, None)
        self.assertIn('queue.read_gate must be "off"', str(stop.exception))


# ---------------------------------------------------------------------------------------------------------------- B: the queue

CONTRA = ('COUNT: 2\n1. CONTRADICTION: the goal says "keep the cache" (line 4) and the constraint says "do not keep state" (line 12)\n'
          '2. TWO READINGS: "exact" is not defined\n')
TWO = 'COUNT: 1\n1. TWO READINGS: "about" can mean two things\n'
MISCOUNT = 'COUNT: 1\n1. CONTRADICTION: a vs b\n2. TWO READINGS: c\n'
LONG = 'COUNT: 1\n1. CONTRADICTION: ' + 'x' * 3000 + '\n'
BODIES = {'cont': CONTRA, 'two': TWO, 'clean': 'COUNT: 0\n', 'nocount': 'I read it. Nothing to report.', 'miscount': MISCOUNT, 'long': LONG}
EXPECTED = {   # the state of each task when its reading is over, for each value of the setting (they all wait for `zz`, which is held)
    'off': {'cont': 'blocked', 'two': 'blocked', 'clean': 'blocked', 'nocount': 'blocked', 'miscount': 'blocked', 'long': 'blocked',
            'dead': 'blocked', 'retn': 'returned'},
    'contradiction': {'cont': 'held', 'two': 'blocked', 'clean': 'blocked', 'nocount': 'blocked', 'miscount': 'held', 'long': 'held',
                      'dead': 'blocked', 'retn': 'returned'},
    'any': {'cont': 'held', 'two': 'held', 'clean': 'blocked', 'nocount': 'held', 'miscount': 'held', 'long': 'held',
            'dead': 'held', 'retn': 'returned'}}


def gate_scene(gate):
    """One project and the same eight tasks for every value of `read_gate`; the readers' answers are scripted by the task's file name."""
    s = tq.QScene(MODULE, 'read = true\ntick_seconds = 1\nmax_reading = 8\n' + ('' if gate == 'off' else f'read_gate = "{gate}"\n'))
    f = types.SimpleNamespace(s=s, gate=gate)
    script = {f'contains:/tasks/{name}/r1.md': [{'say': body}] for name, body in BODIES.items()}
    script['contains:/tasks/dead/r1.md'] = ['fail']
    script['contains:/tasks/retn/r1.md'] = [tq.SAY_RETURN]
    s.script(script)
    s.submit(tq.plain_task('zz'))
    s.ok('hold', 'zz')
    for name in EXPECTED[gate]:
        s.submit(tq.plain_task(name, scope=[f'src/{name}/', 'src/zz/']))   # its write scope meets zz's: it is read, then blocked until zz is merged
    wanted = EXPECTED[gate]
    f.states = s.until(lambda t: all(t[name]['state'] == word for name, word in wanted.items()), 'every reading is over', seconds=420)
    f.status_text = s.ok('status').stdout
    f.asks = {item['id']: item for item in s.asks()}
    f.full = s.full()
    f.events = {name: s.events(name) for name in wanted}
    return f


def facts_of(gate):
    return FUTURES[gate].result()


class ReadsAreKept(unittest.TestCase):
    """Whatever the setting, the kinds are kept in the task's facts, in the page's document and in `queue status`."""

    def test_the_counts_by_kind_are_in_the_facts_of_every_task_under_every_value(self):
        for gate in ('off', 'contradiction', 'any'):
            f = facts_of(gate)
            done = [e for e in f.events['cont'] if e['facts'].get('read_readers')][-1]
            readers = done['facts']['read_readers']
            self.assertEqual(sorted(readers), ['careful', 'quick'], gate)
            self.assertEqual(readers['quick'], {'count': 2, 'contradiction': 1, 'two_readings': 1, 'cannot_be_met': 0, 'declared': 2, 'parsed': 2}, gate)

    def test_the_document_of_the_page_and_the_status_show_them(self):
        f = facts_of('off')
        tasks = {item['id']: item for item in f.full['tasks']}
        self.assertEqual(tasks['cont']['readers']['careful']['contradiction'], 1)
        self.assertEqual(tasks['two']['readers']['quick']['two_readings'], 1)
        self.assertIn('read: quick: 2 faults (1 contradiction, 1 two readings)', f.status_text)
        self.assertIn('read: careful: 1 fault (1 two readings)', f.status_text)
        self.assertEqual(f.full['read_gate'], 'off')

    def test_a_declared_count_that_disagrees_with_the_items_is_said_in_the_line(self):
        self.assertIn('quick: 2 faults (1 contradiction, 1 two readings); the answer declares COUNT: 1 and has 2 numbered faults',
                      facts_of('off').status_text)

    def test_a_reader_without_a_count_line_is_said_to_have_none(self):
        self.assertIn('read: quick: no readable COUNT line, and no numbered fault in the answer', facts_of('off').status_text)


class GateOff(unittest.TestCase):
    def test_off_goes_on_whatever_the_readers_say_and_asks_nothing(self):
        f = facts_of('off')
        for name, word in EXPECTED['off'].items():
            self.assertEqual(f.states[name]['state'], word, name)
        self.assertEqual([ask for ask in f.asks if ask.endswith('read-faults')], [])

    def test_a_reader_that_returns_the_task_returns_it(self):
        for gate in ('off', 'contradiction', 'any'):
            f = facts_of(gate)
            self.assertEqual(f.states['retn']['state'], 'returned', gate)
            self.assertTrue(any('a reader returned the task' in str(e['why']) for e in f.events['retn']), gate)


class GateContradiction(unittest.TestCase):
    def test_only_the_tasks_with_a_contradiction_wait(self):
        f = facts_of('contradiction')
        for name, word in EXPECTED['contradiction'].items():
            self.assertEqual(f.states[name]['state'], word, name)
        self.assertEqual(sorted(ask.split(':')[0] for ask in f.asks if ask.endswith(':read-faults')), ['cont', 'long', 'miscount'])
        self.assertEqual(f.states['cont']['held_from'], 'reading')

    def test_the_ask_has_its_own_kind_the_counts_the_quote_the_file_and_the_choices(self):
        f = facts_of('contradiction')
        ask = f.asks['cont:read-faults']
        self.assertEqual((ask['kind'], ask['for'], ask['task']), ('read-faults', 'main-agent', 'cont'))
        text = ask['question']
        self.assertIn('`[queue] read_gate = "contradiction"` stops the task before sealing', text)
        self.assertIn('quick: 2 faults (1 contradiction, 1 two readings)', text)
        self.assertIn('careful: 2 faults (1 contradiction, 1 two readings)', text)
        self.assertIn('quick, the contradictions (the first 1500 characters):', text)
        self.assertIn('the goal says "keep the cache" (line 4)', text)
        self.assertNotIn('"exact" is not defined', text, 'the faults of the other kinds are not quoted')
        summary = re.search(r'The whole answers: (\S+)', text).group(1)
        self.assertTrue(os.path.isfile(summary), summary)
        with open(summary) as handle:
            self.assertIn('"exact" is not defined', handle.read())
        self.assertIn('`queue return cont --reason ...`', text)
        self.assertIn('`queue rule cont --accept-reading --reason ...`', text)

    def test_the_quote_is_cut_at_1500_characters(self):
        text = facts_of('contradiction').asks['long:read-faults']['question']
        self.assertIn('x' * 1400, text)
        self.assertNotIn('x' * 1600, text)

    def test_the_page_document_shows_the_ask_like_the_others(self):
        f = facts_of('contradiction')
        self.assertIn('cont:read-faults', [ask['id'] for ask in f.full['asks']])
        task = {item['id']: item for item in f.full['tasks']}['cont']
        self.assertEqual(task['ask_ids'], ['cont:read-faults'])
        self.assertEqual(task['stages']['read']['state'], 'asks')
        self.assertIn('open asks', f.status_text)
        self.assertIn('cont:read-faults  [read-faults, for main-agent', f.status_text)

    def test_accepting_the_reading_needs_a_reason_records_who_and_why_and_lets_the_task_go_on(self):
        s = facts_of('contradiction').s
        refused = s.q('rule', 'cont', '--accept-reading')
        self.assertEqual(refused.returncode, 1, refused.stdout)
        self.assertIn('--accept-reading needs --reason', refused.stderr)
        not_held = s.q('rule', 'two', '--accept-reading', '--reason', 'x')
        self.assertEqual(not_held.returncode, 1)
        self.assertIn('is for a task held because the readers found faults', not_held.stderr)
        released = s.q('release', 'cont')
        self.assertEqual(released.returncode, 1)
        self.assertIn('`release` would skip the decision', released.stderr)
        answered = s.q('answer', 'cont:read-faults', '--text', 'fine')
        self.assertEqual(answered.returncode, 1)
        self.assertIn('is not answered with text', answered.stderr)
        done = s.q('rule', 'cont', '--accept-reading', '--reason', 'the cache is the goal; the constraint is about the write scope', '--by', 'agent-x')
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn('cont: held -> reading; the card stands, accepted by agent-x', done.stdout)
        tasks = s.until(lambda t: t['cont']['state'] == 'blocked', 'cont goes on', seconds=120)
        events = s.events('cont')
        accepted = [e for e in events if e['facts'].get('read_accepted')][0]
        self.assertEqual(accepted['facts']['read_accepted']['by'], 'agent-x')
        self.assertIn('the cache is the goal', accepted['facts']['read_accepted']['reason'])
        self.assertEqual(accepted['facts']['read_accepted']['gate'], 'contradiction')
        self.assertEqual([e['state'] for e in events if e['state']][-4:], ['reading', 'held', 'reading', 'blocked'])
        self.assertNotIn('cont:read-faults', {ask['id'] for ask in s.asks()})
        self.assertIn('zz', tasks['cont']['waits_for'][0])

    def test_return_ends_a_held_task_and_a_higher_revision_is_read_again(self):
        s = facts_of('contradiction').s
        done = s.q('return', 'miscount', '--reason', 'the card contradicts itself')
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(s.tasks()['miscount']['state'], 'returned')
        self.assertNotIn('miscount:read-faults', {ask['id'] for ask in s.asks()})


class GateAny(unittest.TestCase):
    def test_any_fault_a_missing_count_line_and_a_reader_that_never_answered_all_wait(self):
        f = facts_of('any')
        for name, word in EXPECTED['any'].items():
            self.assertEqual(f.states[name]['state'], word, name)
        self.assertEqual(sorted(ask.split(':')[0] for ask in f.asks if ask.endswith(':read-faults')),
                         ['cont', 'dead', 'long', 'miscount', 'nocount', 'two'])

    def test_the_ask_of_a_task_with_no_count_line_and_of_one_whose_readers_did_not_answer_say_so(self):
        f = facts_of('any')
        self.assertIn('quick: no readable COUNT line, and no numbered fault in the answer', f.asks['nocount:read-faults']['question'])
        self.assertIn('`[queue] read_gate = "any"`', f.asks['two:read-faults']['question'])
        self.assertIn('the readers did not all answer', f.asks['dead:read-faults']['question'])
        self.assertIn('two readings', f.asks['two:read-faults']['question'])

    def test_a_task_held_for_its_readers_can_be_accepted_or_returned(self):
        s = facts_of('any').s
        self.assertEqual(s.q('rule', 'nocount', '--accept-reading', '--reason', 'nothing to report is fine').returncode, 0)
        self.assertEqual(s.q('return', 'two', '--reason', 'reword it').returncode, 0)
        states = s.tasks()
        self.assertEqual(states['two']['state'], 'returned')
        self.assertNotEqual(states['nocount']['state'], 'held')


# ---------------------------------------------------------------------------------------------------------------- C: the role file

class ReaderRole(unittest.TestCase):
    CUSTOM = 'You are our own reader. Look for sentences that two people would carry out differently.\n'

    def scene(self):
        s = ts.Scene(self)
        self.path = os.path.join(s.folder, '.pangoloop', 'roles', 'reader.md')
        return s

    def read_prompt(self, s, say='COUNT: 0'):
        s.script({f'contains:{s.task_file}': [{'say': say}]})
        done = s.task('read', s.task_file)
        prompts = [call['prompt'] for call in s.calls() if s.task_file in call['prompt']]
        return done, prompts[-1]

    def test_the_built_in_text_is_the_role_the_listing_shows_and_a_copy_is_the_same(self):
        s = self.scene()
        listing = s.task('templates').stdout
        self.assertRegex(listing, r'(?m)^role\s+reader\.md\s+same$')
        self.assertTrue(os.path.isfile(self.path))
        with open(self.path) as handle:
            self.assertEqual(handle.read(), preflight.example_roles.ROLES['reader'])
        os.remove(self.path)
        self.assertRegex(s.task('templates').stdout, r'(?m)^role\s+reader\.md\s+missing$')
        done, prompt = self.read_prompt(s)   # no file: the built-in text is used
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn('Report only these three kinds of fault:', prompt)
        self.assertIn('When the file is a task card', prompt)
        self.assertEqual(prompt, preflight.PROMPT.replace('$FILE', s.task_file))

    def test_a_project_file_replaces_the_text_and_the_engines_contract_comes_after_it(self):
        s = self.scene()
        with open(self.path, 'w') as handle:
            handle.write('---\nkind: review\ndescription: ours\n---\n' + self.CUSTOM)
        self.assertRegex(s.task('templates').stdout, r'(?m)^role\s+reader\.md\s+differs$')
        self.assertIn('`differs` is yours to keep or not', s.task('templates').stdout)
        done, prompt = self.read_prompt(s)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn(self.CUSTOM.strip(), prompt)
        self.assertNotIn('Report only these three kinds of fault', prompt)
        self.assertLess(prompt.index(self.CUSTOM.strip()), prompt.index('your first line is exactly "COUNT: <number of faults>"'))
        self.assertIn(f'Read the file {s.task_file} in full', prompt)
        self.assertTrue(prompt.rstrip().endswith('If a kind has none, say so in one line at the end.'), 'the contract is the last thing; no sentence that returns cards by default')
        self.assertNotIn('VERDICT: RETURN', prompt)

    def test_a_reader_file_that_cannot_be_used_stops_the_reading_with_its_own_sentence(self):
        s = self.scene()
        with open(self.path, 'w') as handle:
            handle.write('no header here\n')
        done = s.task('read', s.task_file)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn('reader.md cannot be used', done.stdout + done.stderr)

    def test_the_card_part_is_in_the_built_in_text(self):
        text = preflight.BUILTIN_TEXT
        for part in ('Set every criterion against every "must not change" sentence and against the goal', 'named with its file',
                     "covered by a criterion", 'quote both sentences'):
            self.assertIn(part, text)

    def test_task_read_by_hand_prints_a_line_for_each_reader_and_its_exit_code_does_not_change(self):
        s = self.scene()
        done, _ = self.read_prompt(s, 'COUNT: 3\n1. CONTRADICTION: a\n2. TWO READINGS: b\n3. TWO READINGS: c\n')
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn('quick: 3 faults (1 contradiction, 2 two readings)', done.stdout)
        self.assertIn('careful: 3 faults (1 contradiction, 2 two readings)', done.stdout)


# ---------------------------------------------------------------------------------------------------------------- D: the review

REVIEW_TEXTS = types.SimpleNamespace(
    table='CARD: criterion 1 | met | src/index/text/tok.py:3\nCARD: must not change "the tests" | untouched | -\n',
    finding='FINDING 1: the empty string is not handled (src/index/text/tok.py:5)\n')


class Verdicts(unittest.TestCase):
    def test_the_last_verdict_line_is_the_verdict(self):
        self.assertEqual(plan.last_verdict('VERDICT: PASS (first thought)\nbut then\nVERDICT: CHANGES REQUESTED'), 'CHANGES REQUESTED')
        self.assertEqual(plan.last_verdict('VERDICT: CHANGES REQUESTED\nafter all\nVERDICT: PASS'), 'PASS')
        self.assertIsNone(plan.last_verdict('no verdict'))

    def test_pass_with_a_finding_line_is_refused_with_its_reason_and_a_note_line_is_not_a_finding(self):
        said = plan.verdict_refusal('FINDING 1: x\nVERDICT: PASS', 'PASS')
        self.assertIn('A finding that must be fixed means `VERDICT: CHANGES REQUESTED`; a remark that need not be fixed goes on a line that '
                      'starts `NOTE:`', said)
        self.assertIn('has 1 `FINDING <n>:` line,', said)
        self.assertEqual(plan.verdict_refusal('NOTE: a remark\nVERDICT: PASS', 'PASS'), '')
        self.assertEqual(plan.verdict_refusal('FINDING 1: x\nVERDICT: CHANGES REQUESTED', 'CHANGES REQUESTED'), '')

    def test_a_pass_without_the_card_table_is_refused_once_only_for_a_card(self):
        said = plan.verdict_refusal('VERDICT: PASS', 'PASS', card_table=True)
        self.assertIn('without the table: not one line starts with `CARD:`', said)
        self.assertEqual(plan.verdict_refusal('VERDICT: PASS', 'PASS', card_table=True, table_asked=True), '', 'once')
        self.assertEqual(plan.verdict_refusal('CARD: criterion 1 | met | a:1\nVERDICT: PASS', 'PASS', card_table=True), '')
        self.assertEqual(plan.verdict_refusal('VERDICT: PASS', 'PASS', card_table=False), '', 'a plan\'s review is not asked for a table')
        self.assertEqual(plan.verdict_refusal('VERDICT: CHANGES REQUESTED', 'CHANGES REQUESTED', card_table=True), '')

    def test_the_contract_asks_for_the_table_only_in_a_card_review(self):
        card = roles.section({'kind': 'review', 'answer_check': 'card-table'}, '/r', 'b')
        ordinary = roles.section({'kind': 'review'}, '/r', 'b')
        self.assertIn('This review is of a task card', card)
        self.assertIn('`CARD:`', card)
        self.assertNotIn('CARD:', ordinary)
        for text in (card, ordinary):
            self.assertIn('a remark that need not be fixed goes on a line that starts `NOTE:`', text)
            self.assertIn('The last `VERDICT:` line is the verdict', text)
        self.assertEqual(len(re.findall(r'[.;] ', roles.CARD_CONTRACT.split(': ', 1)[1])) <= 8, True)

    def test_the_shipped_card_reviews_say_so_and_other_nodes_do_not(self):
        from pangoloop import example_templates as templates
        self.assertIn('- label: Review\n- kind: review\n- role: reviewer\n- answer_check: card-table\n', templates.CODE)
        self.assertIn('- label: Review the join\n- kind: review\n- role: reviewer\n- answer_check: card-table\n', templates.MERGE_CONFLICT)
        self.assertNotIn('card-table', templates.CODE_SEAL)
        self.assertNotIn('card-table', templates.EXPERIMENT)
        self.assertEqual(len(re.findall(r'(?m)^- answer_check: card-table$', templates.CODE)), 1)


class ReviewInARun(unittest.TestCase):
    """The review node of a code task, on the stand-in: what the engine refuses, and how the reviewer is asked again."""

    def run_with(self, review):
        s = ts.Scene(self)
        done = s.seal()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        s.script(s.work_script(review=review))
        run = s.task('run', s.task_file)
        reviews = [call for call in s.calls() if call['node'] == 'review']
        return s, run, reviews

    def test_a_pass_with_a_finding_is_refused_and_the_reviewer_is_asked_again(self):
        s, run, reviews = self.run_with([{'say': REVIEW_TEXTS.table + REVIEW_TEXTS.finding}, {'say': REVIEW_TEXTS.table}])
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertEqual(len(reviews), 2)
        self.assertIn('Your previous answer was refused by the engine, and you are asked again:', reviews[1]['prompt'])
        self.assertIn('A finding that must be fixed means `VERDICT: CHANGES REQUESTED`; a remark that need not be fixed goes on a line that '
                      'starts `NOTE:`', reviews[1]['prompt'])
        self.assertIn('the review is refused', run.stdout + run.stderr)

    def test_with_two_verdict_lines_the_last_one_counts(self):
        s, run, reviews = self.run_with([{'say': REVIEW_TEXTS.table + 'VERDICT: PASS (my first thought)\nFINDING 1: on a second look the empty string fails',
                                          'verdict': 'CHANGES REQUESTED'}, {'say': REVIEW_TEXTS.table}])
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertEqual(len(reviews), 2, 'a first PASS would have ended the review')
        self.assertTrue(any(call['node'] == 'review-fix1' for call in s.calls()), 'the findings went to a fix worker')

    def test_a_pass_without_the_table_is_refused_once_for_a_card_and_then_read(self):
        s, run, reviews = self.run_with([{'say': 'all criteria are met'}])
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertEqual(len(reviews), 2, 'refused once, then the same answer is read')
        self.assertIn('This review is of a task card', reviews[0]['prompt'], 'the first prompt asks for the table')
        self.assertIn('without the table: not one line starts with `CARD:`', reviews[1]['prompt'])

    def test_a_pass_with_the_table_is_read_at_once(self):
        s, run, reviews = self.run_with([{'say': REVIEW_TEXTS.table}])
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertEqual(len(reviews), 1)

    def test_a_review_that_is_not_of_a_task_card_is_not_asked_for_a_table(self):
        s = ts.Scene(self)
        done = s.seal()   # the seal's review of the hidden tests passes with no CARD line, as it did before
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        readers = [call for call in s.calls() if call['node'] == 'read-tests']
        self.assertEqual(len(readers), 1)
        self.assertNotIn('CARD:', readers[0]['prompt'])
        self.assertIn('How to close your review', readers[0]['prompt'])


if __name__ == '__main__':
    unittest.main()
