"""`queue rule <id> --recheck --reason ...` (December 5, 2026): the final checks of a failed task run again on the SAME result, by a ruling, with no worker
session. One project; the project's own check script (a stand-in that fails a set number of times in the final stage only, like a flaky test)
decides what each task meets:
  fa  the final checks fail once, then pass         fb  twice, then pass (the first recheck under a pause, the second under a held type)
  fc  fail every time (the third ruling is refused)  fw  a worker node fails                fr  the review does not pass
  fh  the hidden tests fail (nothing was written)"""
import hashlib
import json
import os
import re
import tempfile
import unittest

import support
import test_queue as tq
import test_task_stages as ts

CHECK = '''#!/bin/sh
# a project's check with a flaky test: in the final stage only (the run has been reviewed, or it is a final run of the queue) it fails
# while the file fails-<task> holds a number above 0, and counts it down; the task fw fails everywhere
here="$(dirname "$0")"
id=$(echo "$PANGOLOOP_RUN" | sed -E 's/^(task|final)-(.*)-r[0-9]+.*$/\\2/')
[ "$id" = fw ] && { echo "FLAKY-CHECK: the project's check fails for fw"; exit 1; }
case "$PANGOLOOP_RUN" in
  final-*) stage=final ;;
  *) ls "$PANGOLOOP_RUN_DIR/workers" 2>/dev/null | grep -q -- '-review$' && stage=final ;;
esac
[ -z "$stage" ] && exit 0
n=$(cat "$here/fails-$id" 2>/dev/null || echo 0)
if [ "$n" -gt 0 ]; then
  echo $((n - 1)) > "$here/fails-$id"
  echo "FLAKY-CHECK: the check of the project failed for $id (stand-in), $n to go"
  exit 1
fi
exit 0
'''


class Rechecks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        support.quiet_resource_warnings()
        hold = ts.Hold(cls.addClassCleanup)
        cls.dir = support.temp_dir(hold)
        cls.script = os.path.join(cls.dir, 'check.sh')
        with open(cls.script, 'w') as handle:
            handle.write(CHECK)
        for name, number in (('fa', 1), ('fb', 2), ('fc', 9)):
            with open(os.path.join(cls.dir, f'fails-{name}'), 'w') as handle:
                handle.write(f'{number}\n')
        toml = ts.TOML.replace('"test -f docs/RULES.md"]', f'"test -f docs/RULES.md", "sh {cls.script}"]') + \
            '\n[queue]\nread = false\nmerge = "auto"\nmerge_retry_seconds = 1\nmax_running = 6\n'
        s = cls.s = tq.QScene(hold, toml=toml)
        cls.out = out = {}
        names = ('fa', 'fb', 'fc', 'fw', 'fr', 'fd')
        for name in names:
            s.preseal(tq.plain_task(name), {'test_hidden.py': tq.plain_hidden(f'src/{name}/')} | ({'test_wrong.py': tq.WRONG_HIDDEN} if name == 'fd' else {}))
        s.script({'task-fr-r1:review': ['changes', 'changes', 'changes', 'changes']})
        for name in names:
            s.submit(tq.plain_task(name))
        s.until(lambda t: all(t[name]['state'] == 'failed' for name in names), 'six failed')
        out['asks'] = {item['task']: item['question'] for item in s.asks() if item['kind'] == 'failed'}
        out['failed'] = {name: s.events(name)[-1] for name in names}
        out['no_reason'] = s.q('rule', 'fa', '--recheck')
        out['hash_before'] = {name: cls.first_record(s, name) for name in ('fa', 'fd')}   # the first run's record as it ended
        out['refused'] = {name: s.q('rule', name, '--recheck', '--reason', 'a flaky test') for name in ('fw', 'fr')}
        out['not_failed'] = None
        # fa: once
        out['fa_commit_before'] = None
        out['fa_rule'] = s.q('rule', 'fa', '--recheck', '--reason', 'a flaky test of the project; it passed minutes earlier')
        out['fa_start'] = s.events('fa')[-1]
        s.until(lambda t: t['fa']['state'] == 'done', 'fa verified and merged')
        out['fa_events'] = s.events('fa')
        out['fa_task'] = s.tasks()['fa']
        # fb: the first recheck under a pause, the second under a held type
        s.ok('pause')
        out['fb_first'] = s.q('rule', 'fb', '--recheck', '--reason', 'flaky once')
        s.until(lambda t: t['fb']['state'] == 'failed' and len(s.events('fb')) and 'failed again' in str(s.events('fb')[-1]['why']), 'fb failed again')
        out['fb_again'] = s.events('fb')[-1]
        out['fb_ask'] = [item['question'] for item in s.asks() if item['task'] == 'fb' and item['kind'] == 'failed']
        s.ok('hold', '--type', 'code', '--reason', 'a held type')
        out['fb_second'] = s.q('rule', 'fb', '--recheck', '--reason', 'flaky twice')
        seen = out['fb_seen'] = {}

        def look(tasks):   # looks at the status in the very poll that finds the task verified, before the dispatcher's next tick merges it
            if tasks['fb']['state'] == 'verified' and not seen:
                seen.update(status=s.ok('status').stdout, json=[item for item in s.st()['tasks'] if item['id'] == 'fb'][0],
                            full=[item for item in s.full()['tasks'] if item['id'] == 'fb'][0])
            return tasks['fb']['state'] in ('verified', 'merging', 'done')
        s.until(look, 'fb verified under a held type and a pause')
        out['fb_events'] = s.events('fb')
        s.ok('release', '--type', 'code')
        s.ok('unpause')
        # fc: three failures, the third ruling refused
        out['fc_first'] = s.q('rule', 'fc', '--recheck', '--reason', 'once')
        s.until(lambda t: t['fc']['state'] == 'failed' and 'run 2 of 3' in str(s.events('fc')[-1]['why']), 'fc run 2')
        out['fc_second'] = s.q('rule', 'fc', '--recheck', '--reason', 'twice')
        s.until(lambda t: t['fc']['state'] == 'failed' and 'run 3 of 3' in str(s.events('fc')[-1]['why']), 'fc run 3')
        out['fc_asks'] = [item['question'] for item in s.asks() if item['task'] == 'fc' and item['kind'] == 'failed']
        out['fc_third'] = s.q('rule', 'fc', '--recheck', '--reason', 'a third time')
        out['fc_events'] = s.events('fc')
        out['runs'] = s.run_names()
        out['fa_final_state'] = None
        s.until(lambda t: t['fa']['state'] == 'done', 'fa done')
        # fd: the old path, `--drop-test` with the merge on (a verified result from another run than the task's own)
        out['fd_rule'] = s.q('rule', 'fd', '--drop-test', 'tests/hidden/test_wrong.py', '--reason', 'it asserts that 1 equals 2')
        s.until(lambda t: t['fd']['state'] == 'done', 'fd verified by the final run and merged')
        out['fd_events'] = s.events('fd')
        out['fd_status'] = s.ok('status').stdout
        out['fa_status'] = out['fa_status_line'] = s.ok('status').stdout
        out['hash_after'] = {name: cls.first_record(s, name) for name in ('fa', 'fd')}
        out['reports'] = {name: s.pangoloop('report', f'task-{name}-r1').stdout for name in ('fa', 'fd')}
        out['report_json'] = json.loads(s.pangoloop('report', 'task-fa-r1', '--json').stdout)
        out['ledger'] = s.ok('ledger').stdout
        out['ledger_json'] = json.loads(s.ok('ledger', '--json').stdout)
        out['full'] = s.full()

    def test_the_ask_offers_recheck_only_where_it_would_be_accepted(self):
        for name in ('fa', 'fb', 'fc'):
            self.assertIn(f'queue rule {name} --recheck --reason', self.out['asks'][name], name)
        for name in ('fw', 'fr'):
            self.assertNotIn('--recheck', self.out['asks'][name], name)
        self.assertIn('queue rule fa --drop-test', self.out['asks']['fa'])

    @staticmethod
    def first_record(s, name):
        """(sha256 of result.json, state.json without the two keys that removing the failed run's workspace sets) of the task's own first run."""
        folder = os.path.join(s.runs, f'task-{name}-r1')
        with open(os.path.join(folder, 'state.json')) as handle:
            state = {key: value for key, value in json.load(handle).items() if key not in ('workspace_removed', 'leftover_worktrees')}
        return hashlib.sha256(open(os.path.join(folder, 'result.json'), 'rb').read()).hexdigest(), json.dumps(state, sort_keys=True)

    def test_a_ruling_needs_a_reason(self):
        self.assertEqual(self.out['no_reason'].returncode, 1)
        self.assertIn('--recheck needs --reason', self.out['no_reason'].stderr)

    def test_a_failure_anywhere_else_is_refused_with_its_own_sentence_and_names_retry(self):
        sentences = {name: done.stderr.strip() for name, done in self.out['refused'].items()}
        for name, text in sentences.items():
            print(f'REFUSED {name}:', text)
            self.assertEqual(self.out['refused'][name].returncode, 1, name)
            self.assertIn(f'queue rule {name} --retry', text)
        self.assertIn('node checks is an acceptance node: when it fails a repair worker (a model session) works on the result', sentences['fw'])
        self.assertIn('the review (node review) did not pass: that is a judgement', sentences['fr'])

    def test_one_flaky_failure_one_ruling_the_task_is_verified_and_merges_with_the_facts(self):
        start = self.out['fa_start']
        print('START:', start['why'])
        self.assertEqual(start['state'], 'running')
        entry = start['facts']['rechecked'][0]
        self.assertEqual((entry['node'], entry['reason']), ('final', 'a flaky test of the project; it passed minutes earlier'))
        self.assertIn('FLAKY-CHECK', entry['first_failure'])
        self.assertLessEqual(len(entry['first_failure']), 300)
        events = self.out['fa_events']
        passed = [event for event in events if 'were run again on the same result' in str(event['why'])]
        self.assertEqual(len(passed), 1)
        print('PASSED:', passed[0]['why'])
        self.assertRegex(passed[0]['why'], r'^the final checks were run again on the same result by \S+: a flaky test of the project; it passed minutes '
                                          r'earlier; they passed \(the first run had failed: run `?.*check\.sh`?: exit 1')
        self.assertEqual(passed[0]['state'], 'verified')
        self.assertEqual(passed[0]['facts']['rechecked'][0]['result'], 'passed')
        self.assertEqual(self.out['fa_task']['result_commit'], start['facts']['result_commit'], 'the same commit before and after')
        self.assertEqual(self.s.git('rev-parse', 'task/fa-r1'), start['facts']['result_commit'], 'the branch the merge read is the result checked')
        self.assertEqual(events[-1]['state'], 'done', 'it merged as any verified task')

    def test_the_first_run_stays_as_it_ended_and_the_final_run_says_verified(self):
        for name, final in (('fa', 'final-fa-r1-1'), ('fd', 'final-fd-r1-1')):
            print('HASH', name, self.out['hash_before'][name][0][:12], self.out['hash_after'][name][0][:12])
            self.assertEqual(self.out['hash_after'][name], self.out['hash_before'][name], f'{name}: result.json of the first run is byte-identical, and its state.json too (the housekeeping of removing its workspace aside)')
            with open(os.path.join(self.s.runs, f'task-{name}-r1', 'result.json')) as handle:
                first = json.load(handle)
            self.assertEqual(first['verdict'], 'not_verified', name)
            self.assertNotIn('verdict_was', first)
            with open(os.path.join(self.s.runs, final, 'result.json')) as handle:
                self.assertEqual(json.load(handle)['verdict'], 'verified', name)

    def test_a_dropped_test_with_the_merge_on_merges_the_result_the_final_run_verified(self):
        events = self.out['fd_events']
        self.assertEqual(self.out['fd_rule'].returncode, 0, self.out['fd_rule'].stderr)
        self.assertEqual(events[-1]['state'], 'done')
        passed = [event for event in events if 'passed again on the same result' in str(event['why'])]
        print('DROP PASSED:', passed[0]['why'])
        self.assertIn('the first run task-fd-r1 ended not verified', passed[0]['why'])
        self.assertEqual(passed[0]['facts']['verified_by_run'], 'final-fd-r1-1')

    def test_report_ledger_and_the_status_json_name_both_runs(self):
        for name, final in (('fa', 'final-fa-r1-1'), ('fd', 'final-fd-r1-1')):
            line = [item for item in self.out['reports'][name].splitlines() if item.startswith('run ')][0]
            print('REPORT:', line)
            self.assertRegex(line, rf'^run task-{name}-r1: .*\(verdict not_verified\); verified by {final}; the first run task-{name}-r1 ended not verified$')
            row = [item for item in self.out['ledger'].splitlines() if item.strip().startswith(f'{name} r1')][0]
            print('LEDGER:', row.strip()[-90:])
            self.assertTrue(row.endswith(f'verified by {final}; the first run task-{name}-r1 ended not verified'), row)
            found = [item for item in self.out['ledger_json']['tasks'] if item['id'] == name][0]
            self.assertEqual((found['verified_by'], found['first_run']), (final, f'task-{name}-r1'))
            task = [item for item in self.out['full']['tasks'] if item['id'] == name][0]
            self.assertEqual((task['verified_by'], task['first_run']), (final, f'task-{name}-r1'), 'the page reads these two')
        self.assertEqual(self.out['report_json']['verified_by'], 'final-fa-r1-1')
        self.assertEqual(self.out['report_json']['verdict'], 'not_verified', 'the first run is shown as it ended')

    def test_status_names_both_runs_where_another_run_verified_the_result(self):
        lines = self.out['fd_status'].splitlines()
        for name, final in (('fa', 'final-fa-r1-1'), ('fd', 'final-fd-r1-1')):
            want = f'      verified by {final}; the first run task-{name}-r1 ended not verified'
            print('STATUS LINE:', want.strip())
            self.assertIn(want, lines)

    def test_status_says_verified_rechecked_in_the_text_and_the_json(self):
        seen = self.out['fb_seen']
        line = [item for item in seen['status'].splitlines() if item.strip().startswith('fb ')][0]
        print('STATUS:', line.strip()[:90])
        self.assertIn('verified (rechecked)', line)
        self.assertEqual([item['result'] for item in seen['json']['rechecked']], ['failed', 'passed'])
        self.assertEqual([item['result'] for item in seen['full']['rechecked']], ['failed', 'passed'], 'the page reads the same fact')

    def test_two_failures_then_a_pass_under_a_pause_and_a_held_type(self):
        again = self.out['fb_again']
        print('AGAIN:', again['why'])
        self.assertRegex(again['why'], r'^the final checks failed again on the same result \(run 2 of 3\): ')
        self.assertTrue(any('the final checks failed again on the same result (run 2 of 3)' in question for question in self.out['fb_ask']))
        self.assertEqual(self.out['fb_second'].returncode, 0, self.out['fb_second'].stderr)
        passed = [event for event in self.out['fb_events'] if 'they passed' in str(event['why'])]
        self.assertEqual(len(passed), 1)
        self.assertEqual([item['result'] for item in passed[0]['facts']['rechecked']], ['failed', 'passed'])
        self.assertEqual(passed[0]['facts']['rechecked'][0]['first_failure'], passed[0]['facts']['rechecked'][1]['first_failure'], 'the first output is kept')
        self.assertIn('last_failure', passed[0]['facts']['rechecked'][0])

    def test_the_third_ruling_is_refused_and_the_task_stays_failed(self):
        third = self.out['fc_third']
        print('THIRD:', third.stderr.strip())
        self.assertEqual(third.returncode, 1)
        self.assertEqual(third.stderr.strip(), 'the final checks failed three times on this result; that is not a flake: `--retry`, or fix the check')
        self.assertEqual(self.out['fc_events'][-1]['state'], 'failed')
        self.assertIn('run 3 of 3', str(self.out['fc_events'][-1]['why']))
        self.assertNotIn('--recheck', self.out['fc_asks'][0], 'the ask no longer offers it')

    def test_each_attempt_keeps_the_output_of_every_run_in_its_folder(self):
        runs = self.out['runs']
        for name in ('task-fc-r1', 'final-fc-r1-1', 'final-fc-r1-2'):
            self.assertIn(name, runs)
        for name in ('final-fc-r1-1', 'final-fc-r1-2'):
            self.assertTrue(os.path.isdir(os.path.join(self.s.runs, name, 'workers')))
        self.assertTrue(all('FLAKY-CHECK' in open(os.path.join(self.s.runs, name, 'workers', sorted(os.listdir(os.path.join(self.s.runs, name, 'workers')))[0],
                                                                  'answer.md')).read() for name in ('final-fc-r1-1', 'final-fc-r1-2')))


PLAN = """# Plan: x

## Nodes

{nodes}
"""
NODE = """### {id}
- label: {id}
- kind: {kind}
- depends_on: none
- write_scope: nothing
- TASK: t
- DELIVERABLE: d
- SCOPE: s
- VERIFY: {verify}
- STOP WHEN: s
"""
ANSWER = """Script node `final`: 2 steps, 1 done, step 2 failed.
1. run `sh check.sh`
    -> exit 0, 0s
2. {step}
    -> FAILED: exit 1, 2s; the end of its output:
  FLAKY-CHECK: boom
"""


class Refusals(unittest.TestCase):
    """`recheck_refusal` on run folders made by hand: which failure qualifies, and the sentence of each that does not."""

    def folder(self, nodes, words, answer=None):
        folder = os.path.join(support.temp_dir(self), 'task-x-r1')
        os.makedirs(os.path.join(folder, 'workers', '09-final'))
        kinds = {'work': ('build', 'none'), 'checks': ('acceptance', '`ls`'), 'hidden': ('acceptance', "`pangoloop sealed run k -- 'x'`"),
                 'review': ('review', 'none'), 'final': ('script', 'none')}
        with open(os.path.join(folder, 'plan.md'), 'w') as handle:
            handle.write(PLAN.format(nodes='\n'.join(NODE.format(id=name, kind=kinds[name][0], verify=kinds[name][1]) + ('- STEPS: run `true`\n' if name == 'final' else '')
                                                    for name in nodes)))
        with open(os.path.join(folder, 'result.json'), 'w') as handle:
            json.dump({'verdict': 'not_verified', 'nodes': words}, handle)
        if answer:
            with open(os.path.join(folder, 'workers', '09-final', 'answer.md'), 'w') as handle:
                handle.write(answer)
        return folder

    ALL = ('work', 'checks', 'hidden', 'review', 'final')

    def refusal(self, words, answer=None):
        from pangoloop import queue
        return queue.recheck_refusal('x', 'task-x-r1', self.folder(self.ALL, words, answer))

    def words(self, **failed):
        return {name: failed.get(name, 'accepted') for name in self.ALL}

    def test_the_final_checks_failing_alone_at_one_of_the_projects_checks_qualifies(self):
        why, said = self.refusal(self.words(final='failed'), ANSWER.format(step='run `sh flaky.sh`'))
        self.assertIsNone(why)
        self.assertEqual(said['step'], 'run `sh flaky.sh`')
        self.assertIn('FLAKY-CHECK', said['handoff'])

    def test_every_other_failure_is_refused_with_its_own_sentence_and_names_retry(self):
        cases = {
            'a worker node': (self.words(work='failed'), None, 'node work is a worker node: a model session ran in it and its work is what failed'),
            'the checks': (self.words(checks='failed'), None, 'node checks is an acceptance node: when it fails a repair worker'),
            'the hidden tests': (self.words(hidden='failed'), None, 'the hidden tests failed (node hidden): a hidden test that fails is the coder\'s or the test\'s fault'),
            'the review': (self.words(review='failed'), None, 'the review (node review) did not pass: that is a judgement of the result, not a flake'),
            'an earlier node and the final': (self.words(review='failed', final='failed'), ANSWER.format(step='run `sh flaky.sh`'), 'the review (node review) did not pass'),
            'the hidden step of the final': (self.words(final='failed'), ANSWER.format(step="run `pangoloop sealed run k -- 'x'`"),
                                             'the hidden tests failed in the final run (run `pangoloop sealed run k -- \'x\'`: exit 1, 2s)'),
            'a final that said nothing': (self.words(final='failed'), None, 'the final node of task-x-r1 did not say which of its checks failed'),
        }
        for name, (words, answer, sentence) in cases.items():
            why, said = self.refusal(words, answer)
            print(f'REFUSED ({name}):', why)
            self.assertIn(sentence, why or '', name)
            self.assertIn('`queue rule x --retry`', why, name)
            self.assertIsNone(said)


class MergedByHand(unittest.TestCase):
    """`pangoloop task merge` by hand (the queue does not merge: `merge = "off"`) of a result that a ruling's final run verified: the task's own run
    ended not verified, and the merge must not say so and stop (December 5, 2026). One flaky task, one recheck, then the command."""

    @classmethod
    def setUpClass(cls):
        support.quiet_resource_warnings()
        hold = ts.Hold(cls.addClassCleanup)
        directory = support.temp_dir(hold)
        script = os.path.join(directory, 'check.sh')
        with open(script, 'w') as handle:
            handle.write(CHECK)
        with open(os.path.join(directory, 'fails-fh'), 'w') as handle:
            handle.write('1\n')
        toml = ts.TOML.replace('"test -f docs/RULES.md"]', f'"test -f docs/RULES.md", "sh {script}"]') + '\n[queue]\nread = false\nmerge = "off"\nmax_running = 2\n'
        s = cls.s = tq.QScene(hold, toml=toml)
        s.preseal(tq.plain_task('fh'), {'test_hidden.py': tq.plain_hidden('src/fh/')})
        s.submit(tq.plain_task('fh'))
        s.until(lambda t: t['fh']['state'] == 'failed', 'fh failed')
        cls.rule = s.q('rule', 'fh', '--recheck', '--reason', 'flaky')
        s.until(lambda t: t['fh']['state'] == 'verified', 'fh verified by the final run')
        cls.before = s.git('rev-parse', 'main')
        cls.merge = s.pangoloop('task', 'merge', os.path.join(s.home, 'fh-1.md'))
        cls.after = s.git('rev-parse', 'main')

    def test_the_merge_by_hand_reads_the_final_run_and_merges(self):
        print('BY HAND:', self.merge.stdout.strip().splitlines()[-2:] if self.merge.stdout.strip() else self.merge.stderr.strip())
        self.assertEqual(self.rule.returncode, 0, self.rule.stderr)
        self.assertEqual(self.merge.returncode, 0, self.merge.stdout + self.merge.stderr)
        self.assertNotEqual(self.before, self.after, 'main moved')
        self.assertIn('Task: fh r1', self.s.git('log', '-1', '--format=%B', 'main'))
        self.assertNotIn('is not verified', self.merge.stdout + self.merge.stderr)


if __name__ == '__main__':
    unittest.main()
