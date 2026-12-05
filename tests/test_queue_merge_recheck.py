"""The merge's final checks that fail on a replayed result because of a flaky check of the project (December 5, 2026), and what the failed merge run
leaves behind. Two tasks meet in `src/shared/`; x merges first, y is replayed on the tip it made, and the project's check (a stand-in that fails in
a merge run a set number of times, like a flaky test) fails there.

  default   `[tasks] merge_recheck` not set (0), trees = "slot": y is stale at once, the dispatcher runs it again (attempt 2); the merge run of attempt 1
            must not keep its slot parked for ever
  once      merge_recheck = 1, one flake: the checks run again on the same tree, pass, y merges in its first attempt
  twice     merge_recheck = 1, two flakes, stale_retries = 0: y is failed with "(failed twice)"
"""
import concurrent.futures
import json
import os
import unittest

import support
import test_queue_overlap as ov
import test_task_stages as ts
from test_queue import LIMIT, QScene

FUTURES: dict = {}
POOL: list = []

CHECK = '''#!/bin/sh
# the project's check with a flaky test: in a merge run (the task is replayed on a moved tip) it fails while the file fails-<task> holds a number
# above 0, and counts it down
here="$(dirname "$0")"
case "$PANGOLOOP_RUN" in
  merge-*) ;;
  *) exit 0 ;;
esac
id=$(echo "$PANGOLOOP_RUN" | sed -E 's/^merge-(.*)-r[0-9]+.*$/\\1/')
n=$(cat "$here/fails-$id" 2>/dev/null || echo 0)
if [ "$n" -gt 0 ]; then
  echo $((n - 1)) > "$here/fails-$id"
  echo "FLAKY-CHECK: the check of the project failed for $id in a merge run (stand-in), $n to go"
  exit 1
fi
exit 0
'''


def setUpModule():
    support.quiet_resource_warnings()
    POOL.append(concurrent.futures.ThreadPoolExecutor(max_workers=3))
    for name in ('default', 'once', 'twice'):
        FUTURES[name] = POOL[0].submit(scene, name)


def tearDownModule():
    POOL[0].shutdown(wait=True)
    POOL.clear()
    FUTURES.clear()


def got(name):
    return FUTURES[name].result()


def scene(name):
    hold = ts.Hold(unittest.addModuleCleanup)
    directory = support.temp_dir(hold)
    script = os.path.join(directory, 'check.sh')
    with open(script, 'w') as handle:
        handle.write(CHECK)
    with open(os.path.join(directory, 'fails-y'), 'w') as handle:
        handle.write(f'{2 if name == "twice" else 1}\n')
    toml = ts.TOML.replace('"test -f docs/RULES.md"]', f'"test -f docs/RULES.md", "sh {script}"]')
    if name != 'default':
        toml = toml.replace('[tasks]', '[tasks]\nmerge_recheck = 1', 1)
    queue = ov.QUEUE + ('stale_retries = 0\n' if name == 'twice' else '')
    s = QScene(hold, toml=toml + '\n[queue]\n' + queue)
    if name == 'default':
        s.env['PANGOLOOP_TREES'] = 'slot'
    f = ov.facts(s=s, name=name)
    plan = {}
    plan.update(ov.seal_of('x', ov.plain_hidden('src/x/')))
    plan.update(ov.seal_of('y', ov.plain_hidden('src/y/')))
    plan.update(ov.work_of('x', extra={'src/shared/x.txt': 'x\n'}))
    plan.update(ov.work_of('y', sleep=14))
    plan.update(ov.work_of('y', attempt='-a2'))
    s.script(plan)
    s.submit(ov.shared_task('x'))
    s.submit(ov.shared_task('y'))
    f.json_once = None
    f.parked_with_merge_run_while_waiting = []

    def watch(tasks):
        item = tasks['y']
        if name == 'once' and f.json_once is None:
            seen = [i for i in s.st()['tasks'] if i['id'] == 'y'][0].get('merge_checks_failed_once')
            f.json_once = seen or None
        return item['state'] == ('failed' if name == 'twice' else 'done') and tasks['x']['state'] == 'done'
    f.end = s.until(watch, f'{name}: y ended', seconds=LIMIT + 300)
    f.events = s.events('y')
    f.status_json = [item for item in s.st()['tasks'] if item['id'] == 'y'][0]
    f.status_text = s.ok('status').stdout
    f.parked_end = [(p['slot'], p['run']) for p in s.st().get('parked_slots', [])]
    f.merge_runs = sorted(n for n in os.listdir(s.runs) if n.startswith('merge-'))
    f.runs_dir = s.runs
    return f


class MergeRecheck(unittest.TestCase):
    def test_default_the_flake_makes_the_task_stale_and_a_second_attempt_runs(self):
        f = got('default')
        stale = [e for e in f.events if 'its result was right on its base' in str(e['why'])]
        print('DEFAULT STALE:', stale[0]['why'][:300] if stale else None)
        self.assertTrue(stale, [e['why'] for e in f.events])
        self.assertIn('the final checks fail on the replayed result)', stale[0]['why'])
        self.assertNotIn('failed twice', str(f.events))
        self.assertNotIn('merge_checks_failed_once', json.dumps([e['facts'] for e in f.events]))

    def test_a_merge_run_that_failed_does_not_keep_its_slot_when_the_task_goes_on(self):
        f = got('default')
        print('PARKED at the end:', f.parked_end)
        self.assertEqual([run for _, run in f.parked_end if run.startswith('merge-')], [], 'no merge run is parked at the end')
        freed = [e for e in f.events if 'the parked slot' in str(e['why']) and 'merge-y-r1' in str(e['why'])]
        print('FREED:', freed[0]['why'] if freed else None)
        self.assertTrue(freed, 'an event says the slot of the merge run was freed')
        self.assertEqual(freed[0]['facts']['run'], 'merge-y-r1')
        self.assertNotIn('merge-y-r1', f.status_text)

    def test_one_flake_the_checks_run_again_on_the_same_tree_and_the_task_merges_first_time(self):
        f = got('once')
        passed = [e for e in f.events if 'failed once on the replayed result and passed when run again' in str(e['why'])]
        print('ONCE:', passed[0]['why'] if passed else None)
        self.assertEqual(len(passed), 1, [e['why'] for e in f.events])
        self.assertRegex(passed[0]['why'], r'^the final checks failed once on the replayed result and passed when run again: .*check\.sh.*exit 1')
        entry = passed[0]['facts']['merge_checks_failed_once'][0]
        self.assertEqual(set(entry) - {'first_line'}, {'at', 'first_failure'})
        self.assertIn('FLAKY-CHECK', entry['first_failure'])
        self.assertEqual(f.status_json['merge_checks_failed_once'][0]['at'], entry['at'], 'queue status --json carries it')
        self.assertEqual(f.status_json['attempt'], 1, 'no second attempt')
        self.assertEqual(f.events[-1]['state'], 'done')
        self.assertFalse([e for e in f.events if 'its result was right on its base' in str(e['why'])])

    def test_both_outputs_stay_in_the_merge_runs_folder(self):
        f = got('once')
        self.assertEqual(f.merge_runs, ['merge-y-r1'], 'one merge run, resumed in place')
        workers = os.path.join(f.runs_dir, 'merge-y-r1', 'workers')
        finals = sorted(n for n in os.listdir(workers) if n.endswith('-final'))
        print('FINAL WORKERS:', finals)
        self.assertEqual(len(finals), 2)
        texts = [open(os.path.join(workers, n, 'answer.md')).read() for n in finals]
        self.assertIn('FAILED', texts[0])
        self.assertNotIn('FAILED', texts[1])

    def test_two_flakes_are_stale_exactly_as_before_and_the_sentence_says_failed_twice(self):
        f = got('twice')
        failed = [e for e in f.events if e['state'] == 'failed']
        print('TWICE:', failed[-1]['why'][:400])
        self.assertIn('the final checks fail on the replayed result (failed twice)', failed[-1]['why'])
        self.assertFalse([e for e in f.events if 'passed when run again' in str(e['why'])])
        self.assertFalse(f.status_json.get('merge_checks_failed_once'))
        self.assertEqual(f.merge_runs, ['merge-y-r1'])


class Settings(unittest.TestCase):
    def test_merge_recheck_is_zero_or_one(self):
        from pangoloop import config
        self.assertEqual(config.parse_tasks({'merge_recheck': 1}, None), {'merge_recheck': 1})
        for value in (2, -1, True, 'yes', 0.5):
            with self.assertRaises(SystemExit) as caught:
                config.parse_tasks({'merge_recheck': value}, None)
            self.assertIn('tasks.merge_recheck must be 0', str(caught.exception.code))
