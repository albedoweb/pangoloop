"""A task a reader returned is an ask (December 5, 2026): `<task>:returned`, for the main agent, with the reader's answer and the three ways out;
`queue rule --accept-reading --reason` revives the same revision (it is not read again); a return by hand is no ask. In the queue with the
stand-in model, `read_gate = "verdict"`; every task's write scope meets that of `zz`, which is held, so none goes past reading."""
import re
import unittest

import support
import test_queue as tq
import test_task_stages as ts

MODULE = ts.Hold(unittest.addModuleCleanup)
REASON = 'The card names two different files for the same output (the goal says a.txt, the criterion says b.txt).'
LONG_ANSWER = 'x' * 3000 + '\nVERDICT: RETURN'
SCENE: list = []


def scene():
    """One project for all the tests of the file: three tasks a reader returns, one returned by hand, one read and let through."""
    if SCENE:
        return SCENE[0]
    support.quiet_resource_warnings()
    s = tq.QScene(MODULE, 'read = true\ntick_seconds = 1\nmax_reading = 8\nread_gate = "verdict"\n')
    script = {f'contains:/tasks/{name}/r1.md': [{'say': f'COUNT: 1\n1. CONTRADICTION: {REASON}\nVERDICT: RETURN'}] for name in ('acc', 'higher', 'gone', 'show')}
    script['contains:/tasks/long/r1.md'] = [{'say': LONG_ANSWER}]
    script['contains:/tasks/hand/r1.md'] = [{'say': 'COUNT: 0'}]
    script['contains:/tasks/higher/r2.md'] = [{'say': 'COUNT: 0'}]
    s.script(script)
    s.submit(tq.plain_task('zz'))
    s.ok('hold', 'zz')
    for name in ('acc', 'higher', 'gone', 'show', 'long', 'hand'):
        s.submit(tq.plain_task(name, scope=['src/zz/', f'src/{name}/']))   # a write scope that meets the held task's keeps each one blocked after reading
    s.until(lambda t: all(t[name]['state'] == 'returned' for name in ('acc', 'higher', 'gone', 'show', 'long')) and t['hand']['state'] == 'blocked',
            'the readers are done', seconds=420)
    s.ok('return', 'hand', '--reason', 'by hand')
    SCENE.append(s)
    return s


def started(s, name):
    return [e for e in s.events(name) if 'the readers start reading' in str(e['why'])]


class Returned(unittest.TestCase):
    def test_a_reader_return_opens_the_ask_with_the_readers_text_and_the_three_ways_out(self):
        s = scene()
        asks = {item['id']: item for item in s.asks()}
        ask = asks['show:returned']
        print('\nASK:', ask['question'])
        self.assertEqual((ask['kind'], ask['for'], ask['task'], ask['revision']), ('returned', 'main-agent', 'show', 1))
        self.assertIn('the reader ', ask['question'])
        self.assertIn(REASON, ask['question'])
        self.assertIn('Fix the card and `queue submit` a higher revision', ask['question'])
        self.assertIn('`queue rule show --accept-reading --reason ...`', ask['question'])
        self.assertIn('`queue cancel show`', ask['question'])
        summary = re.search(r'The whole answers: (\S+)', ask['question']).group(1)
        self.assertTrue(summary)
        facts = [e for e in s.events('show') if e['state'] == 'returned'][0]
        self.assertEqual(facts['facts']['returned_by'], 'reader')
        self.assertTrue(facts['why'].startswith('a reader returned the task: '), facts['why'])

    def test_the_reader_text_is_cut_at_the_limit_of_the_read_faults_ask(self):
        text = {item['id']: item for item in scene().asks()}['long:returned']['question']
        self.assertIn('x' * 1400, text)
        self.assertNotIn('x' * 1600, text)
        self.assertIn(' ...', text)

    def test_a_return_by_hand_opens_no_ask_and_accepting_it_is_refused_with_who_returned_it(self):
        s = scene()
        self.assertNotIn('hand:returned', {item['id'] for item in s.asks()})
        done = s.q('rule', 'hand', '--accept-reading', '--reason', 'x')
        print('\nREFUSED:', done.stderr.strip())
        self.assertEqual(done.returncode, 1)
        self.assertIn('hand was returned by', done.stderr)
        self.assertIn('higher revision', done.stderr)
        self.assertEqual(s.tasks()['hand']['state'], 'returned')

    def test_answer_and_retry_are_refused_with_the_commands_that_end_the_ask(self):
        s = scene()
        done = s.q('answer', 'show:returned', '--text', 'fine')
        print('\nANSWER:', done.stderr.strip())
        self.assertEqual(done.returncode, 1)
        self.assertIn('is not answered with text', done.stderr)
        for part in ('queue submit', '`queue rule show --accept-reading --reason ...`', '`queue cancel show`'):
            self.assertIn(part, done.stderr)
        self.assertEqual(s.q('retry', 'show:returned').returncode, 1)

    def test_the_status_line_says_see_asks_and_the_page_data_lists_the_ask(self):
        s = scene()
        line = s.tasks()['long']['waits_for']
        print('\nWAITS_FOR:', line)
        self.assertTrue(line and '(see asks)' in line[0], line)
        full = s.full()
        self.assertIn('show:returned', [ask['id'] for ask in full['asks']])
        task = {item['id']: item for item in full['tasks']}['show']
        self.assertEqual(task['ask_ids'], ['show:returned'])
        self.assertEqual(task['stages']['read']['state'], 'asks')
        text = s.ok('status').stdout
        self.assertIn('show:returned  [returned, for main-agent', text)

    def test_a_higher_revision_closes_the_ask(self):
        s = scene()
        self.assertIn('higher:returned', {item['id'] for item in s.asks()})
        s.submit(tq.plain_task('higher', revision=2, scope=['src/zz/', 'src/higher/']))
        s.until(lambda t: t['higher']['state'] == 'blocked' and t['higher']['revision'] == 2, 'revision 2 is read')
        self.assertNotIn('higher:returned', {item['id'] for item in s.asks()})

    def test_cancel_gives_the_task_up_and_closes_the_ask(self):
        s = scene()
        done = s.ok('cancel', 'gone')
        print('\nCANCEL:', done.stdout.strip().splitlines()[0])
        self.assertEqual(s.tasks()['gone']['state'], 'cancelled')
        self.assertNotIn('gone:returned', {item['id'] for item in s.asks()})

    def test_cancel_of_a_task_returned_by_hand_ends_it_cancelled(self):
        s = scene()
        done = s.q('cancel', 'hand')
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn('returned -> cancelled', done.stdout)
        self.assertEqual(s.tasks()['hand']['state'], 'cancelled')

    def test_accepting_needs_a_reason_then_the_same_revision_goes_on_and_is_not_read_again(self):
        s = scene()
        before = len(started(s, 'acc'))
        self.assertEqual(before, 1)
        refused = s.q('rule', 'acc', '--accept-reading')
        print('\nNO REASON:', refused.stderr.strip())
        self.assertEqual(refused.returncode, 1)
        self.assertIn('--accept-reading needs --reason', refused.stderr)
        self.assertEqual(s.tasks()['acc']['state'], 'returned')
        done = s.q('rule', 'acc', '--accept-reading', '--reason', 'the criterion is the file to make; the goal only names it', '--by', 'agent-x')
        print('ACCEPTED:', done.stdout.strip())
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn('acc: returned -> reading; the card stands, accepted by agent-x', done.stdout)
        tasks = s.until(lambda t: t['acc']['state'] == 'blocked', 'acc goes on', seconds=120)
        self.assertEqual(tasks['acc']['revision'], 1)
        events = s.events('acc')
        accepted = [e for e in events if e['facts'].get('read_accepted')][0]
        self.assertEqual(accepted['who'], 'agent-x')
        self.assertEqual(accepted['facts']['read_accepted']['by'], 'agent-x')
        self.assertIn('the criterion is the file to make', accepted['facts']['read_accepted']['reason'])
        self.assertIn('the criterion is the file to make', accepted['why'])
        self.assertEqual([e['state'] for e in events if e['state']][-3:], ['returned', 'reading', 'blocked'])
        self.assertEqual(len(started(s, 'acc')), before, 'no second reading')
        self.assertNotIn('acc:returned', {item['id'] for item in s.asks()})
        again = s.q('rule', 'acc', '--accept-reading', '--reason', 'x')
        self.assertEqual(again.returncode, 1)


if __name__ == '__main__':
    unittest.main()
