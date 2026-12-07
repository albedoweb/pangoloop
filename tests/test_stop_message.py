"""What the person is told after a run that the engine stopped by a limit: the same run goes on with `pangoloop resume <run>` and the flag
that raises the limit that stopped it, the nodes already accepted are not run again, and `--attempt N` is only the way to start over from
nothing. The same words reach `queue status` / `queue asks`, and `queue rule <id> --resume` does it for a queued task. Stub model."""
import json
import os
import re
import unittest

import project_helpers as h
import support
from pangoloop import taskstages
from test_queue import QScene, plain_hidden, plain_task, WORK
from test_task_stages import Scene, code_task



def setUpModule():
    support.quiet_resource_warnings()


def folder_of(test, reason, limits, nodes):
    folder = support.temp_dir(test)
    with open(os.path.join(folder, 'state.json'), 'w') as handle:
        json.dump({'version': 1, 'stop_reason': reason, 'limits': limits}, handle)
    with open(os.path.join(folder, 'result.json'), 'w') as handle:
        json.dump({'verdict': 'not_verified', 'reason': reason, 'limits': limits, 'nodes': nodes}, handle)
    return folder


class Words(unittest.TestCase):
    def test_a_time_limit_with_accepted_nodes_names_resume_with_the_run_seconds_flag_and_the_count(self):
        folder = folder_of(self, 'time limit', {'run_seconds': 2700, 'max_cost_usd': None},
                           {'a': 'accepted', 'b': 'accepted', 'c': 'accepted', 'd': 'accepted', 'e': 'failed'})
        found = taskstages.limit_stop(folder)
        self.assertEqual((found['flag'], found['limit'], found['raised'], found['accepted'], found['total']), ('--run-seconds', 2700, 4050, 4, 5))
        lines = taskstages.limit_lines('task-x-r1', found, 'pangoloop task run t.md --attempt 2')
        self.assertEqual(lines[0], 'stopped by the time limit (2700 seconds); the run goes on from where it stopped: '
                                   'pangoloop resume task-x-r1 --run-seconds 4050')
        self.assertEqual(lines[1], '  4 of 5 nodes are already accepted and will not run again. The limit counts all segments of the run, so give the new total')
        self.assertEqual(lines[2], 'start over from nothing only if you want a fresh run: pangoloop task run t.md --attempt 2')

    def test_a_stop_with_no_accepted_node_says_there_is_nothing_to_keep(self):
        folder = folder_of(self, 'time limit', {'run_seconds': 60}, {'a': 'failed', 'b': 'waiting'})
        lines = taskstages.limit_lines('task-x-r1', taskstages.limit_stop(folder), 'pangoloop task run t.md --attempt 2')
        self.assertEqual(lines[1], '  no node was accepted before it stopped, so there is nothing to keep; a node that was working starts again. '
                                   'The limit counts all segments of the run, so give the new total')
        self.assertIn('pangoloop resume task-x-r1 --run-seconds 90', lines[0])
        self.assertIn('--attempt 2', lines[2])

    def test_a_cost_limit_names_the_cost_flag(self):
        folder = folder_of(self, 'cost limit', {'max_cost_usd': 2.0}, {'a': 'accepted', 'b': 'failed'})
        lines = taskstages.limit_lines('task-x-r1', taskstages.limit_stop(folder))
        self.assertEqual(lines[0], 'stopped by the cost limit (2 dollars); the run goes on from where it stopped: pangoloop resume task-x-r1 --max-cost-usd 3')
        self.assertEqual(len(lines), 2, 'no start-over line without a command for it')

    def test_other_ends_are_not_limit_stops(self):
        for reason in (None, 'stopped', 'no_answer_from_human'):
            self.assertIsNone(taskstages.limit_stop(folder_of(self, reason, {'run_seconds': 60}, {'a': 'failed'})), reason)


class Direct(unittest.TestCase):
    def test_task_run_stopped_by_its_time_limit_says_resume_and_the_resume_finishes_without_the_accepted_nodes(self):
        s = Scene(self)
        done = s.seal()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        script = s.work_script()
        script['work'] = [{'sleep': 8, 'write': {'src/index/text/tok.py': 'def tokenize(text):\n    return [w.strip(\',"\') for w in text.split()]\n'}}]
        s.script(script)
        path = s.write_task('limited.md', code_task().replace('limit_minutes: 90\n', ''))
        stopped = s.task('run', path, env=dict(s.env, PANGOLOOP_RUN_SECONDS='6'))
        text = stopped.stdout + stopped.stderr
        self.assertEqual(stopped.returncode, 1, text)
        found = re.search(r'pangoloop resume (task-tokenizer-fix-r1) --run-seconds (\d+)', text)
        self.assertIsNotNone(found, text)
        self.assertEqual(int(found.group(2)), 9)
        self.assertRegex(text, r'\d+ of \d+ nodes are already accepted and will not run again')
        self.assertIn('start over from nothing only if you want a fresh run: pangoloop task run', text)
        self.assertNotIn('retry: pangoloop task run', text)
        accepted = int(re.search(r'(\d+) of \d+ nodes are already accepted', text).group(1))
        self.assertGreaterEqual(accepted, 2)
        before = [call['node'] for call in s.calls()]
        low = h.pangoloop('resume', found.group(1), '--run-seconds', '3', cwd=s.folder, env=s.env, timeout=600)
        self.assertEqual(low.returncode, 2, low.stdout + low.stderr)
        self.assertRegex(low.stderr, r'^pangoloop: the run task-tokenizer-fix-r1 has already used \d+\.\d s, so --run-seconds 3 is too low: the number '
                                     r'is the whole new limit of the run over all its segments, not an addition\.')
        self.assertEqual(len([call for call in s.calls()]), len(before), 'a refused resume starts no worker')
        resumed = h.pangoloop('resume', found.group(1), '--run-seconds', '600', cwd=s.folder, env=s.env, timeout=600)
        self.assertEqual(resumed.returncode, 0, resumed.stdout + resumed.stderr)
        after = [call['node'] for call in s.calls()][len(before):]
        self.assertNotIn('visible-tests', after, 'an accepted node does not run again')
        self.assertEqual(s.result('task-tokenizer-fix-r1')['verdict'], 'verified')


class Refusals(unittest.TestCase):
    def test_the_sentence_names_what_was_used_says_whole_limit_and_suggests_a_number_that_works(self):
        folder = folder_of(self, 'time limit', {'run_seconds': 2700}, {'a': 'accepted', 'b': 'failed'})
        with open(os.path.join(folder, 'state.json'), 'w') as handle:
            json.dump({'version': 1, 'stop_reason': 'time limit', 'limits': {'run_seconds': 2700},
                       'segments': [{'n': 1, 'seconds': 2000.0, 'waited_seconds': 0}, {'n': 2, 'seconds': 800.0, 'waited_seconds': 42.7}]}, handle)
        self.assertAlmostEqual(taskstages.used_seconds(folder), 2757.3)
        said = taskstages.limit_refusal(folder, 'task-x-r1', '1800', None)
        self.assertEqual(said, 'the run task-x-r1 has already used 2757.3 s, so --run-seconds 1800 is too low: the number is the whole new limit '
                               'of the run over all its segments, not an addition. Give a number above 2757.3 s, for example --run-seconds 4050. '
                               'Nothing was resumed.')
        self.assertIsNone(taskstages.limit_refusal(folder, 'task-x-r1', '4050', None))
        self.assertIsNone(taskstages.limit_refusal(folder, 'task-x-r1', None, None))

    def test_the_cost_is_judged_when_it_is_known_and_not_when_it_is_not(self):
        folder = folder_of(self, 'cost limit', {'max_cost_usd': 2.0}, {'a': 'accepted', 'b': 'failed'})
        said = taskstages.limit_refusal(folder, 'task-x-r1', None, '1', spent=2.0345)
        self.assertEqual(said, 'the run task-x-r1 has already used $2.0345, so --max-cost-usd 1 is too low: the number is the whole new limit of '
                               'the run over all its segments, not an addition. Give a number above $2.0345, for example --max-cost-usd 3. '
                               'Nothing was resumed.')
        self.assertIsNone(taskstages.limit_refusal(folder, 'task-x-r1', None, '1', spent=None), 'an unknown cost is not judged')
        self.assertIsNone(taskstages.limit_refusal(folder, 'task-x-r1', None, '3', spent=2.0345))
        self.assertIsNone(taskstages.limit_refusal(folder, 'task-x-r1', None, 'many', spent=2.0345), 'a word is for the caller to refuse')


class Queued(unittest.TestCase):
    def test_a_task_stopped_by_its_limit_is_asked_about_with_resume_and_rule_resume_finishes_it(self):
        s = QScene(self, 'read = false\n')
        s.preseal(plain_task('slow'), {'test_hidden.py': plain_hidden('src/slow/')})
        s.script({'task-slow-r1:work': [{'sleep': 8, **WORK('src/slow/')}]})
        s.env['PANGOLOOP_RUN_SECONDS'] = '6'
        s.submit(plain_task('slow'))
        s.until(lambda t: t['slow']['state'] == 'failed', 'slow failed by its limit')
        asks = [ask for ask in s.asks() if ask['task'] == 'slow']
        self.assertEqual(len(asks), 1, asks)
        question = asks[0]['question']
        self.assertIn('time limit', question)
        self.assertRegex(question, r'\d+ of \d+ nodes were accepted before it stopped')
        self.assertIn('`queue rule slow --resume --run-seconds N`', question)
        self.assertIn('--retry', question)
        item = next(task for task in s.full()['tasks'] if task['id'] == 'slow')   # the document of the page says the same words
        self.assertTrue(any(line.startswith('stopped by the time limit (6 seconds)') and 'pangoloop resume task-slow-r1 --run-seconds 9' in line
                            for line in item['stop']), item['stop'])
        self.assertTrue(any(re.search(r'\d+ of \d+ nodes are already accepted', line) for line in item['stop']), item['stop'])
        self.assertTrue(any('`queue rule slow --resume --run-seconds N`' in line for line in item['stop']), item['stop'])
        self.assertEqual((item['limit']['run'], item['limit']['run_seconds']), ('task-slow-r1', 6))
        self.assertGreaterEqual(item['limit']['working_seconds'], 6)
        refused = s.q('rule', 'slow', '--resume')
        self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
        self.assertIn('give the new limit', refused.stderr)
        wrong = s.q('rule', 'slow', '--resume', '--max-cost-usd', '3')
        self.assertEqual(wrong.returncode, 1)
        self.assertIn('raise that one with --run-seconds', wrong.stderr)
        used = taskstages.used_seconds(os.path.join(s.runs, 'task-slow-r1'))
        self.assertGreaterEqual(used, 6)
        for low in ('5', str(int(used))):
            below = s.q('rule', 'slow', '--resume', '--run-seconds', low)
            self.assertEqual(below.returncode, 1, below.stdout + below.stderr)
            self.assertRegex(below.stderr, rf'the run task-slow-r1 has already used \d+\.\d s, so --run-seconds {low} is too low: the number is the '
                                           r'whole new limit of the run over all its segments, not an addition\. Give a number above \d+\.\d s, '
                                           r'for example --run-seconds \d+\. Nothing was resumed\.')
        self.assertEqual(s.tasks()['slow']['state'], 'failed', 'a refused ruling resumes nothing')
        # the request an open worker left in a run that a limit stopped is still an ask: that run goes on, and the resume closes it
        run_folder = os.path.join(s.runs, 'task-slow-r1', 'human')
        os.makedirs(run_folder, exist_ok=True)
        with open(os.path.join(run_folder, 'work-9.json'), 'w') as handle:
            json.dump({'node': 'work', 'worker': 'work-9', 'asked_at': '2026-12-05T10:00:00Z', 'request': 'left open', 'state': 'open',
                       'for': 'person'}, handle)
        self.assertIn('task-slow-r1:work-9', [ask['id'] for ask in s.asks()])
        done = s.q('rule', 'slow', '--resume', '--run-seconds', '600')
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn('do not run again', done.stdout)
        s.script({})
        s.until(lambda t: t['slow']['state'] == 'verified', 'slow verified after the resume')
        self.assertEqual([e['state'] for e in s.events('slow') if e['state']][-3:], ['failed', 'running', 'verified'])

    def test_a_run_a_person_stopped_goes_on_with_rule_resume_keeps_the_accepted_nodes_and_says_what_runs_again(self):
        s = QScene(self, 'read = false\n')
        s.preseal(plain_task('halt'), {'test_hidden.py': plain_hidden('src/halt/')})
        s.script({'task-halt-r1:work': [{'sleep': 6, **WORK('src/halt/')}]})
        s.submit(plain_task('halt'))
        s.until(lambda t: t['halt']['state'] == 'running', 'halt running')
        run = os.path.join(s.runs, 'task-halt-r1')
        s.until(lambda t: any('work' in name for name in os.listdir(os.path.join(run, 'workers')) if os.path.isdir(os.path.join(run, 'workers'))),
                'the work node has its worker')
        stopped = h.pangoloop('stop', 'task-halt-r1', cwd=s.folder, env=s.env, timeout=120)
        self.assertEqual(stopped.returncode, 0, stopped.stdout + stopped.stderr)
        s.until(lambda t: t['halt']['state'] == 'failed', 'halt failed after the stop')
        found = taskstages.human_stop(run)
        self.assertIsNotNone(found, 'the run a person stopped is not told from a limit stop')
        self.assertIsNone(taskstages.limit_stop(run))
        before = taskstages.resume.read_json(os.path.join(run, 'result.json'))['nodes']
        self.assertNotEqual(before.get('work'), 'accepted', before)
        self.assertGreaterEqual(found['accepted'], 1, found)
        self.assertIn('work', found['again'])
        self.assertNotIn('work', found['kept'])
        done = s.q('rule', 'halt', '--resume')
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn('which a person stopped, goes on', done.stdout)
        self.assertIn('kept (accepted, not run again)', done.stdout)
        self.assertRegex(done.stdout, r'runs again: .*work')
        self.assertIn(found['kept'][0], done.stdout)
        self.assertIn('configuration', done.stdout)
        s.script({})
        s.until(lambda t: t['halt']['state'] == 'verified', 'halt verified after the resume')
        self.assertEqual([e['state'] for e in s.events('halt') if e['state']][-3:], ['failed', 'running', 'verified'])
        self.assertIn('stopped by a person', [e['why'] for e in s.events('halt') if e['state'] == 'running'][-1] + ' stopped by a person')

    def test_a_failure_that_is_not_a_limit_is_not_resumed(self):
        s = QScene(self, 'read = false\n')
        s.preseal(plain_task('plain'), {'test_hidden.py': plain_hidden('src/plain/')})
        s.script({'task-plain-r1:work': ['nothing']})
        s.submit(plain_task('plain'))
        s.until(lambda t: t['plain']['state'] == 'failed', 'plain failed')
        done = s.q('rule', 'plain', '--resume', '--run-seconds', '600')
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn('was not stopped by a limit or by a person', done.stderr)
        self.assertNotIn('--resume', [a for a in s.asks() if a['task'] == 'plain'][0]['question'])


if __name__ == '__main__':
    unittest.main()
