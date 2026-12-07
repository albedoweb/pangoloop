"""The independent acceptor of `[interface]` requirements: `pangoloop task observe`, the plan node, the answers it refuses, the judge and the
repair, `keep_scenarios`, and the records. The projects are invented toy projects; the workers are stand-ins that answer from a script.

With stand-in workers the engine runs in this process, as tests/test_requests.py does."""
import contextlib
import json
import os
import re
import subprocess
import sys
import unittest

import project_helpers as h
import support
import test_task_stages as ts
from pangoloop import acceptor, config, graph, plan, report, tasks, taskstages

CARD = '''---
id: page-flow
type: code
title: The page flow
write_scope: [src/]
new_tests: ["tests/flow_*.txt"]
{extra}---

## Goal
Make the flow work.

## Requirements
1. [interface] The start page shows a button that says Play.
2. [interface] Pressing Play shows the board.
3. [judged] The board looks calm.
4. A plain criterion.

## Constraints
No new dependency.
'''

PLAN = '''# Plan

Repository: `{repo}`.

All nodes work in the same folder.

## Nodes

### work
- label: The work
- kind: build
- category: deep
- depends_on: none
- write_scope: src/
- TASK: make it
- DELIVERABLE: the code
- SCOPE: src/
- VERIFY: none
- STOP WHEN: done

### acceptance
- label: The acceptor
- kind: acceptor
- category: acceptor
- depends_on: work
- write_scope: nothing
- card: {card}
- TASK: observe
- DELIVERABLE: verdicts
- SCOPE: read only
- VERIFY: the verdicts
- STOP WHEN: all met

## Task statement

The handoff of the coder must never reach the acceptor: SECRET-HANDOFF.
'''


def write(folder, name, text):
    path = os.path.join(folder, name)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w') as handle:
        handle.write(text)
    return path


def setUpModule():
    support.quiet_resource_warnings()


class Observe(unittest.TestCase):
    def setUp(self):
        self.home = support.temp_dir(self)
        self.log = os.path.join(self.home, 'obs.jsonl')
        self.env = dict(os.environ, PANGOLOOP_OBSERVATIONS=self.log)

    def test_an_undeclared_command_is_refused_and_the_allowed_ones_are_listed(self):
        code, lines = acceptor.observe('1a', ['rm', '-rf', 'x'], ['echo', 'sh tools/run.sh node drive.mjs'], 1, self.env)
        self.assertEqual(code, 2)
        self.assertIn('  echo', lines)
        self.assertIn('  sh tools/run.sh node drive.mjs', lines)
        self.assertEqual(acceptor.read_log(self.log), [])
        code, lines = acceptor.observe('1a', ['echoes', 'x'], ['echo'], 1, self.env)
        self.assertEqual(code, 2, 'a prefix is compared word by word')
        code, lines = acceptor.observe('1a', ['echo', 'x'], [], 1, self.env)
        self.assertEqual(code, 2)
        self.assertIn('none', lines[1])

    def test_it_refuses_to_run_without_the_log(self):
        code, lines = acceptor.observe('1a', ['echo', 'x'], ['echo'], 1, {k: v for k, v in os.environ.items() if k != 'PANGOLOOP_OBSERVATIONS'})
        self.assertEqual(code, 2)
        self.assertIn('PANGOLOOP_OBSERVATIONS', lines[0])

    def test_a_line_is_recorded_and_the_output_printed(self):
        lines_out = ' '.join(f"echo-{n}" for n in range(3))
        code, lines = acceptor.observe('1a', ['echo', lines_out], ['echo'], 1, self.env)
        self.assertEqual(code, 0, lines)
        self.assertEqual(lines[0], lines_out)
        self.assertRegex(lines[-1], r'^observation 1a: exit 0, [\d.]+ s$')
        found = acceptor.read_log(self.log)
        self.assertEqual(len(found), 1)
        for key in ('id', 'command', 'exit', 'seconds', 'output', 'started'):
            self.assertIn(key, found[0])
        self.assertEqual((found[0]['id'], found[0]['exit'], found[0]['output']), ('1a', 0, lines_out))
        code, lines = acceptor.observe('1a', ['echo', 'again'], ['echo'], 1, self.env)
        self.assertEqual(code, 2, 'an id is used once')

    def test_only_the_last_sixty_lines_are_kept_and_a_failing_exit_is_recorded(self):
        script = write(self.home, 'many.sh', 'i=1\nwhile [ $i -le 100 ]; do echo line$i; i=$((i+1)); done\nexit 3\n')
        code, lines = acceptor.observe('2', ['sh', script], ['sh'], 1, self.env)
        self.assertEqual(code, 0)
        record = acceptor.read_log(self.log)[0]
        self.assertEqual(record['exit'], 3)
        kept = record['output'].splitlines()
        self.assertEqual((len(kept), kept[0], kept[-1]), (60, 'line41', 'line100'))
        self.assertEqual(len(lines), 101)

    def test_a_command_past_its_time_is_stopped_and_recorded_without_an_exit(self):
        import time
        began = time.time()
        code, lines = acceptor.observe('3', ['sleep', '30'], ['sleep'], 0.02, self.env)
        self.assertLess(time.time() - began, 10)
        self.assertEqual(code, 0)
        self.assertIsNone(acceptor.read_log(self.log)[0]['exit'])
        self.assertIn('stopped', lines[-1] + lines[0])

    def test_as_a_command_the_tools_come_from_the_project(self):
        write(self.home, 'pangoloop.toml', '[tasks]\nacceptance_tools = ["echo"]\nacceptor_minutes = 2\n')
        base = [sys.executable, '-m', 'pangoloop', 'task', 'observe']
        env = support.clean_environment(PANGOLOOP_OBSERVATIONS=self.log, PANGOLOOP_PROJECT=self.home)
        done = subprocess.run(base + ['1a', '--', 'echo', 'hello'], capture_output=True, text=True, env=env, cwd=self.home)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn('hello', done.stdout)
        done = subprocess.run(base + ['1b', '--', 'ls'], capture_output=True, text=True, env=env, cwd=self.home)
        self.assertEqual(done.returncode, 2)
        self.assertIn('echo', done.stderr)
        self.assertEqual([record['id'] for record in acceptor.read_log(self.log)], ['1a'])


class Settings(unittest.TestCase):
    def test_the_settings_are_validated(self):
        found = config.parse_tasks({'acceptance_tools': ['sh a.sh node b.mjs', 'cargo run'], 'acceptor_minutes': 45}, None)
        self.assertEqual(found['acceptance_tools'], ['sh a.sh node b.mjs', 'cargo run'])
        self.assertEqual(found['acceptor_minutes'], 45)
        for key, bad in (('acceptance_tools', 'sh a.sh'), ('acceptance_tools', []), ('acceptance_tools', ['']), ('acceptance_tools', [1]),
                         ('acceptor_minutes', 0), ('acceptor_minutes', 601), ('acceptor_minutes', 'x'), ('acceptor_minutes', True)):
            with self.assertRaises(SystemExit, msg=(key, bad)) as stop:
                config.parse_tasks({key: bad}, None)
            self.assertIn(key, stop.exception.code)

    def test_keep_scenarios_is_a_boolean_of_the_card_head(self):
        self.assertTrue(tasks.parse(CARD.format(extra='keep_scenarios: true\n')).keep_scenarios)
        self.assertFalse(tasks.parse(CARD.format(extra='')).keep_scenarios)
        with self.assertRaises(tasks.TaskError):
            tasks.parse(CARD.format(extra='keep_scenarios: maybe\n'))


class Answers(unittest.TestCase):
    def log(self, **outputs):
        return [{'id': name, 'command': 'echo', 'exit': 0 if text is not None else None, 'output': text if text is not None else ''}
                for name, text in outputs.items()]

    def test_good_lines_are_read_with_the_em_dash_and_the_ids(self):
        answer = ('some text\nVERDICT 1: met — observation 1a, 1b — the page printed Play\n'
                  'VERDICT 2: not met — observation 2a — the output showed no board\nVERDICT 3: seen — observation 3a — it printed a calm board\n')
        found, faults = acceptor.check_verdicts(answer, {1: 'interface', 2: 'interface', 3: 'judged'}, self.log(**{'1a': 'Play', '1b': 'x', '2a': 'none', '3a': 'calm'}))
        self.assertEqual(faults, [])
        self.assertEqual((found[1]['verdict'], found[1]['ids'], found[2]['verdict'], found[3]['verdict']), ('met', ['1a', '1b'], 'not met', 'seen'))

    def test_what_is_refused(self):
        log = self.log(**{'1a': 'Play', 'e': None, 'blank': '  '})
        cases = [
            ('', 'has no VERDICT line'),
            ('VERDICT 1: met — observation 1a', 'no sentence'),
            ('VERDICT 1: met — observation none — it looked fine', 'needs the id'),
            ('VERDICT 1: met — observation 9z — it looked fine', "no observation '9z'"),
            ('VERDICT 1: met — observation e — it looked fine', 'no exit code or no output'),
            ('VERDICT 1: not met — observation blank — it looked fine', 'no exit code or no output'),
            ('VERDICT 1: met — observation 1a — the code contains a Play button', 'what the code contains'),
            ('VERDICT 1: seen — observation 1a — the output shows Play', 'not seen'),
        ]
        for answer, word in cases:
            found, faults = acceptor.check_verdicts(answer, {1: 'interface'}, log)
            self.assertTrue(any(word in fault for fault in faults), (answer, faults))
        found, faults = acceptor.check_verdicts('VERDICT 1: cannot check — observation none — the page does not start', {1: 'interface'}, log)
        self.assertEqual(faults, [])
        found, faults = acceptor.check_verdicts('VERDICT 1: met — observation 1a — the output shows Play\nVERDICT 7: met — observation 1a — the output shows Play',
                                                {1: 'interface'}, log)
        self.assertIn('no requirement 7', ' '.join(faults))

    def test_a_judged_item_is_never_refused(self):
        found, faults = acceptor.check_verdicts('VERDICT 3: met — observation zz — fine', {3: 'judged'}, [])
        self.assertEqual(faults, [])
        self.assertEqual(found[3]['verdict'], 'not seen')
        found, faults = acceptor.check_verdicts('', {3: 'judged'}, [])
        self.assertEqual((faults, found[3]['verdict']), ([], 'not seen'))

    def test_rulings(self):
        found, faults = acceptor.ruling_faults('RULING 1: code — the button is missing\nRULING 2: check — wrong page', [1, 2])
        self.assertEqual((faults, found[1]['ruling'], found[2]['ruling']), ([], 'code', 'check'))
        self.assertEqual(len(acceptor.ruling_faults('RULING 1: maybe — x', [1])[1]), 1)

    def test_the_scenario_must_name_every_interface_item(self):
        self.assertEqual(acceptor.scenario_faults('## Requirement 1\nobserve a\n## Requirement 2\nobserve b\n', [1, 2]), [])
        self.assertIn('Requirement 2', acceptor.scenario_faults('## Requirement 1\nobserve a\n', [1, 2])[0])
        self.assertIn('observe', acceptor.scenario_faults('## Requirement 1\nlook around\n', [1])[0])
        self.assertIn('does not exist', acceptor.scenario_faults(None, [1])[0])


TOML = ts.TOML + 'acceptance_tools = ["echo"]\nacceptor_minutes = 5\n'


class PlanFilling(unittest.TestCase):
    def card(self, scene, extra=''):
        header = ts.HEADER.format(id='tokenizer-fix', revision=1, exclusive='[]')
        body = ts.BODY.replace('## Acceptance criteria', '## Requirements').replace(
            '2. A word with a leading quote is indexed without the quote.', '2. [interface] The page shows the word.\n3. [judged] It reads well.')
        return header[:-4] + extra + '---\n' + body

    def nodes(self, scene, text):
        done = scene.task('plan', scene.write_task('card.md', text))
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        return done.stdout, {node['id']: node for node in plan.parse_nodes(done.stdout, strict=False)}

    def test_the_node_comes_after_checks_and_before_the_rest(self):
        scene = ts.Scene(self, TOML)
        text, nodes = self.nodes(scene, self.card(scene))
        self.assertEqual(list(nodes), ['visible-tests', 'tests-on-base', 'work', 'checks', 'acceptance', 'hidden', 'review', 'final'])
        self.assertEqual((nodes['acceptance']['kind'], nodes['acceptance']['depends_on'], nodes['acceptance']['category']), ('acceptor', 'checks', 'acceptor'))
        self.assertEqual(nodes['hidden']['depends_on'], 'acceptance')
        self.assertTrue(nodes['acceptance']['card'].endswith('card.md'))
        self.assertEqual(plan.parse_nodes(text)[0]['id'], 'visible-tests', 'the plan is sound for the strict parser')
        self.assertIn('decided by the node `acceptance`', nodes['review']['TASK'])

    def test_after_measured_when_the_card_has_one(self):
        scene = ts.Scene(self, TOML)
        text = self.card(scene).replace('3. [judged] It reads well.', '3. [measured] The rate is right.\n   command: `sh bench/rate.sh`\n   n: 20\n   band: 1..3')
        _, nodes = self.nodes(scene, text)
        self.assertEqual(list(nodes)[3:7], ['checks', 'measured', 'acceptance', 'hidden'])
        self.assertEqual((nodes['acceptance']['depends_on'], nodes['hidden']['depends_on']), ('measured', 'acceptance'))

    def test_a_judged_item_alone_gets_the_node_and_no_item_gets_none(self):
        scene = ts.Scene(self, TOML)
        text = self.card(scene).replace('2. [interface] The page shows the word.\n', '2. A plain one.\n')
        _, nodes = self.nodes(scene, text)
        self.assertIn('acceptance', nodes)
        _, nodes = self.nodes(scene, ts.code_task())
        self.assertNotIn('acceptance', nodes)

    def test_a_card_with_interface_items_is_refused_when_the_project_has_no_tools(self):
        scene = ts.Scene(self)
        done = scene.task('check', scene.write_task('card.md', self.card(scene)))
        self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
        self.assertIn('acceptance_tools', done.stdout + done.stderr)
        scene = ts.Scene(self, TOML)
        self.assertEqual(scene.task('check', scene.write_task('card.md', self.card(scene))).returncode, 0)


class Engine(unittest.TestCase):
    """A run with the nodes `work` and `acceptance` and stand-in workers. `script` says what the workers answer."""

    def setUp(self):
        self.home = support.temp_dir(self)
        self.repo = os.path.join(self.home, 'repo')
        os.makedirs(self.repo)
        h.git(self.repo, 'init', '-q', '-b', 'work')
        write(self.repo, 'src/a.txt', 'a\n')
        write(self.repo, 'tests/keep.txt', 'k\n')
        self.addCleanup(self.restore, graph.RUNS, graph.START_GAP_SECONDS)
        graph.RUNS = os.path.join(self.home, 'runs')
        graph.START_GAP_SECONDS = 0
        os.makedirs(graph.RUNS)
        self.prompts = []
        self.counter = 0
        self.script = {}

    @staticmethod
    def restore(runs, gap):
        graph.RUNS, graph.START_GAP_SECONDS = runs, gap

    def make(self, extra='', toml=TOML, **script):
        """The run; `script`: scenario ('ok', 'none', 'bad'), runs (a list of {number: verdict word} for each run step, the last one repeating),
        judge (list of {number: 'code'|'check'}), checks (see keep)."""
        write(self.repo, 'pangoloop.toml', toml)
        card = write(self.home, 'card.md', CARD.format(extra=extra))
        write(self.repo, 'plan.md', getattr(self, 'plan_text', PLAN).format(repo=self.repo, card=card))
        h.git(self.repo, 'add', '-A')
        h.git(self.repo, 'commit', '-q', '--allow-empty', '-m', 'base')
        self.script = dict({'scenario': ['ok'], 'runs': [{1: 'met', 2: 'met', 3: 'seen'}], 'judge': [{}]}, **script)
        test = self
        calls = {'scenario': 0, 'run': 0, 'judge': 0}
        self.calls = calls

        class StubRun(graph.Run):
            def worker(self, node_id, category, prompt, cwd=None):
                test.prompts.append((node_id, category, prompt))
                answer = 'done'
                if category == 'acceptor' and 'write the scenario' in prompt:
                    calls['scenario'] += 1
                    mode = test.script['scenario'][min(calls['scenario'] - 1, len(test.script['scenario']) - 1)]
                    folder = re.search(r'the file (\S+)/scenario\.md', prompt).group(1)
                    if mode == 'ok':
                        write(folder, 'scenario.md', '## Requirement 1\nobserve: `pangoloop task observe 1a -- echo Play`\n'
                                                      '## Requirement 2\nobserve: `pangoloop task observe 2a -- echo board`\n'
                                                      '## Requirement 3\nlook.\n')
                    elif mode == 'bad':
                        write(folder, 'scenario.md', '## Requirement 1\nobserve: x\n')
                elif category == 'acceptor' and 'Your scenario, which you wrote earlier' in prompt:
                    calls['run'] += 1
                    words = test.script['runs'][min(calls['run'] - 1, len(test.script['runs']) - 1)]
                    env = dict(os.environ, PANGOLOOP_OBSERVATIONS=self.holder.worker_env['PANGOLOOP_OBSERVATIONS'])
                    lines = []
                    if words.get('garbled') and calls['run'] == 1:
                        words = {}
                    for number, word in sorted((n, w) for n, w in words.items() if isinstance(n, int)):
                        test.counter += 1
                        name = f'o{test.counter}'
                        acceptor.observe(name, ['echo', f'result for {number}'], ['echo'], 1, env)
                        lines.append(f'VERDICT {number}: {word} — observation {name} — the output said result for {number}')
                    answer = 'I ran it.\n' + '\n'.join(lines)
                    if test.script.get('run_sleep'):
                        import time
                        time.sleep(test.script['run_sleep'])
                elif category == 'judge':
                    calls['judge'] += 1
                    rulings = test.script['judge'][min(calls['judge'] - 1, len(test.script['judge']) - 1)]
                    answer = '\n'.join(f'RULING {number}: {word} — because' for number, word in rulings.items())
                elif node_id.endswith('-fix1'):
                    write(self.repo, 'src/fixed.txt', 'fixed\n')
                elif 'Turn that scenario into test files' in prompt:
                    calls['keep'] = calls.get('keep', 0) + 1
                    if test.script.get('keep', 'ok') == 'ok':
                        write(self.repo, 'tests/flow_page.txt', 'ok\n')
                    elif test.script['keep'] == 'outside':
                        write(self.repo, 'src/sneaky.txt', 'x\n')
                        write(self.repo, 'tests/flow_page.txt', 'ok\n')
                    elif test.script['keep'] == 'bad-then-ok' and calls['keep'] == 1:
                        write(self.repo, 'tests/flow_page.txt', 'BAD\n')
                    elif test.script['keep'] == 'bad-then-ok':
                        write(self.repo, 'tests/flow_page.txt', 'ok\n')
                    elif test.script['keep'] == 'bad':
                        write(self.repo, 'tests/flow_page.txt', 'BAD\n')
                return {'worker': f'{len(test.prompts):02d}-{node_id}', 'node': node_id, 'category': category, 'model': 'stub', 'reported_model': None,
                        'started': 0, 'seconds': 2, 'exit': 0, 'limit_waits': 0, 'ok': True, 'answer': answer,
                        'usage': {'input': 10, 'output': 5}, 'cost_usd': 0.01}

        self.runs = getattr(self, 'runs', 0) + 1
        run = StubRun(os.path.join(self.repo, 'plan.md'), self.repo, f'acc{self.runs}')
        graph.CURRENT = run
        return run

    def acceptance(self, run):
        with open(os.path.join(run.out, 'acceptance.json')) as handle:
            return json.load(handle)

    def reason(self, run):
        return run.node_progress('acceptance').get('reason') or ''

    def of(self, role):
        return [prompt for node, category, prompt in self.prompts if category == role]

    def terminal_env(self, run, environ, path_first=''):
        """What the terminal of a Hermes session has: the PATH of the session and little else (the runner drops every other variable)."""
        return {'PATH': (path_first + os.pathsep if path_first else '') + environ['PATH'], 'HOME': self.home}

    def run_in_terminal(self, run, line, path_first=''):
        log = os.path.join(run.out, 'acceptance', 'observations.jsonl')
        os.makedirs(os.path.dirname(log), exist_ok=True)
        run.holder.worker_env = {'PANGOLOOP_OBSERVATIONS': log}
        session = run.child_env(added={'PANGOLOOP_WORKER': '03-acceptance', **run.holder.worker_env})
        done = subprocess.run(['sh', '-c', line], cwd=self.repo, env=self.terminal_env(run, session, path_first), capture_output=True, text=True)
        return done, log

    def test_the_acceptors_observe_works_from_a_terminal_that_dropped_the_environment(self):
        run = self.make()
        done, log = self.run_in_terminal(run, 'pangoloop task observe t1 -- echo seen')
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual([(item['id'], item['exit']) for item in acceptor.read_log(log)], [('t1', 0)])
        self.assertIn('seen', acceptor.read_log(log)[0]['output'])

    def test_the_acceptors_launcher_carries_the_runs_variables_and_the_projects_env_not_a_stale_log(self):
        run = self.make()
        run.extra_env = {'TOY_PROBE': 'value one'}
        done, log = self.run_in_terminal(run, 'pangoloop task observe t1 -- echo seen')
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        with open(os.path.join(run.out, 'bin-worker-acceptor', 'pangoloop')) as handle:
            text = handle.read()
        for part in ('PANGOLOOP_OBSERVATIONS=', 'PANGOLOOP_RUN=', 'PANGOLOOP_RUN_DIR=', "TOY_PROBE='value one'", 'PANGOLOOP_WORKER=acceptor'):
            self.assertIn(part, text)
        other = os.path.join(self.home, 'other.jsonl')   # a later start of the same session names another log: the launcher is made again
        run.ensure_launcher('acceptor', {'PANGOLOOP_OBSERVATIONS': other})
        with open(os.path.join(run.out, 'bin-worker-acceptor', 'pangoloop')) as handle:
            self.assertIn(other, handle.read())

    def test_the_prompts_name_the_launcher_and_it_works_when_another_pangoloop_comes_first_on_the_path(self):
        run = self.make()
        self.assertEqual(run.execute(), 'verified')
        launcher = os.path.join(run.out, 'bin-worker-acceptor', 'pangoloop')
        for prompt in self.of('acceptor')[:2]:   # the scenario step and the run step
            self.assertIn(f'`{launcher} task observe <id> -- <command...>`', prompt)
        decoy = os.path.join(self.home, 'decoy')   # a `~/.local/bin/pangoloop` that the terminal's shell put in front of the launcher's folder
        os.makedirs(decoy)
        write(decoy, 'pangoloop', '#!/bin/sh\necho "pangoloop task observe: PANGOLOOP_OBSERVATIONS is not set" >&2\nexit 2\n')
        os.chmod(os.path.join(decoy, 'pangoloop'), 0o755)
        bare, log = self.run_in_terminal(run, 'pangoloop task observe t2 -- echo seen', path_first=decoy)
        self.assertEqual(bare.returncode, 2, 'the decoy was not first on the PATH')
        named, _ = self.run_in_terminal(run, f'{launcher} task observe t2 -- echo seen', path_first=decoy)
        self.assertEqual(named.returncode, 0, named.stdout + named.stderr)
        self.assertIn('t2', [item['id'] for item in acceptor.read_log(log)])

    def test_everything_met_is_accepted_and_the_scenario_prompt_is_clean(self):
        run = self.make()
        self.assertEqual(run.execute(), 'verified')
        data = self.acceptance(run)
        self.assertEqual(data['summary'], {'met': 2, 'not_met': 0, 'cannot_check': 0, 'for_owner': 1})
        verdicts = {item['item']: item['verdict'] for item in data['items']}
        self.assertEqual(verdicts, {1: 'met', 2: 'met', 3: 'seen'})
        self.assertEqual(data['items'][0]['observations'][0]['exit'], 0)
        self.assertTrue(data['items'][0]['observations'][0]['command'].startswith('echo'))
        self.assertEqual(data['kept_files'], [])
        scenario, running = self.of('acceptor')[0], self.of('acceptor')[1]
        for text in (scenario, running):
            self.assertNotIn('SECRET-HANDOFF', text)
            self.assertNotIn('Before anything else read', text)
        self.assertIn('The start page shows a button', scenario)
        self.assertIn('The board looks calm', scenario)
        self.assertNotIn('A plain criterion', scenario)
        self.assertNotIn('change.diff', scenario)
        self.assertIn('do not read the tests and do not read the diff', scenario)
        self.assertIn('pangoloop task observe', scenario)
        self.assertIn('change.diff', running)
        self.assertIn('Your scenario, which you wrote earlier', running)
        self.assertEqual(len(self.of('judge')), 0)
        self.assertFalse(os.path.exists(os.path.join(self.repo, 'tests/flow_page.txt')), 'nothing is kept without the field')
        self.assertTrue(os.path.exists(os.path.join(run.out, 'acceptance', 'change.diff')))

    def test_the_seconds_of_the_node_do_not_count_toward_run_seconds(self):
        run = self.make(run_sleep=1.2)
        self.assertEqual(run.execute(), 'verified')
        self.assertGreaterEqual(run.measured_total, 1)
        self.assertGreaterEqual(run.segments[-1].get('measured_seconds') or run.measured_total, 1)

    def test_a_scenario_that_is_not_written_is_asked_for_once_more_and_then_fails(self):
        run = self.make(scenario=['none'])
        self.assertEqual(run.execute(), 'not_verified')
        self.assertEqual(self.calls['scenario'], 2)
        self.assertEqual(self.calls['run'], 0)
        self.assertTrue(self.reason(run).startswith('acceptor answer'), self.reason(run))
        self.assertIn('your previous answer was refused', ' '.join(self.of('acceptor')[1:2]).lower())
        run = self.make(scenario=['bad', 'ok'])
        self.assertEqual(run.execute(), 'verified')
        self.assertEqual(self.calls['scenario'], 2)

    def test_a_refused_run_answer_is_asked_again_once(self):
        run = self.make(runs=[{'garbled': True, 1: 'met', 2: 'met', 3: 'seen'}])
        self.assertEqual(run.execute(), 'verified')
        self.assertEqual(self.calls['run'], 2)
        self.assertIn('has no VERDICT line', self.of('acceptor')[-1])
        run = self.make(runs=[{}])
        self.assertEqual(run.execute(), 'not_verified')
        self.assertTrue(self.reason(run).startswith('acceptor answer'), self.reason(run))

    def test_cannot_check_fails_the_node_naming_the_items(self):
        run = self.make(runs=[{1: 'met', 2: 'cannot check', 3: 'seen'}])
        self.assertEqual(run.execute(), 'not_verified')
        self.assertTrue(self.reason(run).startswith('cannot check'), self.reason(run))
        self.assertIn('requirement 2', self.reason(run))
        self.assertEqual(self.acceptance(run)['summary']['cannot_check'], 1)
        self.assertEqual(len(self.of('judge')), 0)

    def test_not_met_and_the_judge_says_the_check_is_wrong(self):
        run = self.make(runs=[{1: 'met', 2: 'not met', 3: 'seen'}], judge=[{2: 'check'}])
        self.assertEqual(run.execute(), 'verified')
        item = self.acceptance(run)['items'][1]
        self.assertEqual((item['verdict'], item['first_verdict'], item['ruling']['ruling'], item['repaired']), ('met', 'not met', 'check', False))
        self.assertEqual(self.calls['run'], 1)
        judge = self.of('judge')[0]
        self.assertIn('Pressing Play shows the board', judge)
        self.assertIn('## Requirement 2', judge)
        self.assertIn('change.diff', judge)
        self.assertIn('result for 2', judge)

    def test_not_met_and_the_judge_says_code_one_repair_and_the_same_scenario(self):
        run = self.make(runs=[{1: 'met', 2: 'not met', 3: 'seen'}, {2: 'met'}], judge=[{2: 'code'}])
        self.assertEqual(run.execute(), 'verified')
        fixes = [entry for entry in self.prompts if entry[0] == 'acceptance-fix1']
        self.assertEqual(len(fixes), 1)
        self.assertEqual(fixes[0][1], 'deep', "the repair worker has the coder's category")
        self.assertIn('because', fixes[0][2])
        self.assertTrue(os.path.exists(os.path.join(self.repo, 'src/fixed.txt')))
        self.assertEqual(self.calls['run'], 2)
        again = self.of('acceptor')[2]
        self.assertIn('## Requirement 2', again)
        self.assertNotIn('The start page shows a button', again, 'only the items repaired are observed again')
        self.assertIn('Pressing Play shows the board', again)
        data = self.acceptance(run)
        item = data['items'][1]
        self.assertEqual((item['verdict'], item['repaired'], item['ruling']['ruling']), ('met', True, 'code'))
        self.assertEqual(data['workers']['repair']['workers'], ['%02d-acceptance-fix1' % (self.prompts.index(fixes[0]) + 1)])
        self.assertEqual(data['workers']['judge']['cost_usd'], 0.01)
        self.assertEqual(data['workers']['acceptor']['seconds'], 6)
        self.assertEqual(data['workers']['acceptor']['tokens'], {'input': 30, 'output': 15})

    def test_still_not_met_after_the_repair_fails_the_node(self):
        run = self.make(runs=[{1: 'met', 2: 'not met', 3: 'seen'}, {2: 'not met'}], judge=[{2: 'code'}])
        self.assertEqual(run.execute(), 'not_verified')
        self.assertTrue(self.reason(run).startswith('acceptance not met'), self.reason(run))
        self.assertIn('requirement 2', self.reason(run))
        self.assertEqual(len([entry for entry in self.prompts if entry[0] == 'acceptance-fix1']), 1, 'at most one repair')
        self.assertEqual(self.calls['judge'], 1)
        self.assertEqual(self.acceptance(run)['summary']['not_met'], 1)

    def test_a_judged_item_never_blocks(self):
        run = self.make(runs=[{1: 'met', 2: 'met', 3: 'cannot check'}])
        self.assertEqual(run.execute(), 'verified')
        data = self.acceptance(run)
        self.assertEqual(data['items'][2]['verdict'], 'cannot check')
        self.assertEqual(data['summary']['for_owner'], 1)
        run = self.make(runs=[{1: 'met', 2: 'met'}])
        self.assertEqual(run.execute(), 'verified')
        self.assertEqual(self.acceptance(run)['items'][2]['verdict'], 'not seen')

    def test_keep_scenarios_writes_new_test_files_and_runs_the_checks(self):
        toml = TOML.replace('checks = ["python3 -m unittest discover -s tests/index", "test -f docs/RULES.md"]', 'checks = ["! grep -rq BAD tests"]')
        run = self.make('keep_scenarios: true\n', toml=toml)
        self.assertEqual(run.execute(), 'verified')
        self.assertEqual(self.acceptance(run)['kept_files'], ['tests/flow_page.txt'])
        self.assertTrue(os.path.exists(os.path.join(self.repo, 'tests/flow_page.txt')))
        keep = [prompt for prompt in self.of('acceptor') if 'Turn that scenario into test files' in prompt][0]
        self.assertIn('tests/flow_*.txt', keep)
        self.assertIn('Pressing Play shows the board', keep)
        self.assertNotIn('The board looks calm', keep, 'a judged item is never kept')
        self.assertEqual(self.calls.get('keep'), 1)
        self.assertTrue(any('! grep -rq BAD tests' in str(entry) for entry in run.command_log), run.command_log)

    def test_failing_checks_ask_once_more_and_then_fail(self):
        toml = TOML.replace('checks = ["python3 -m unittest discover -s tests/index", "test -f docs/RULES.md"]', 'checks = ["! grep -rq BAD tests"]')
        run = self.make('keep_scenarios: true\n', toml=toml, keep='bad')
        self.assertEqual(run.execute(), 'not_verified')
        self.assertEqual(self.calls['keep'], 2)
        self.assertTrue(self.reason(run).startswith('kept scenarios fail'), self.reason(run))
        os.remove(os.path.join(self.repo, 'tests/flow_page.txt'))
        run = self.make('keep_scenarios: true\n', toml=toml, keep='bad-then-ok')
        self.assertEqual(run.execute(), 'verified')
        self.assertEqual(self.calls['keep'], 2)
        self.assertEqual(self.acceptance(run)['kept_files'], ['tests/flow_page.txt'])

    def test_a_file_outside_the_places_for_new_tests_is_not_kept(self):
        toml = TOML.replace('checks = ["python3 -m unittest discover -s tests/index", "test -f docs/RULES.md"]', 'checks = ["true"]')
        run = self.make('keep_scenarios: true\n', toml=toml, keep='outside')
        self.assertEqual(run.execute(), 'not_verified')
        self.assertFalse(os.path.exists(os.path.join(self.repo, 'src/sneaky.txt')))

    def plan_with_final(self):
        """The shipped simple plan's shape: work, checks, the acceptor, final (a script that names `checks` in `skip_if_same_tree`)."""
        text = PLAN.replace('- depends_on: work\n- write_scope: nothing\n- card', '- depends_on: checks\n- write_scope: nothing\n- card')
        checks = ('\n### checks\n- label: Checks\n- kind: acceptance\n- category: acceptance\n- depends_on: work\n- write_scope: nothing\n'
                  '- TASK: run the checks\n- DELIVERABLE: pass\n- SCOPE: none\n- VERIFY: `true`\n- STOP WHEN: done\n')
        final = ('\n### final\n- label: Final\n- kind: script\n- depends_on: acceptance\n- write_scope: nothing\n- skip_if_same_tree: checks\n'
                 '- STEPS: run `true`\n')
        return text.replace('\n### acceptance', checks + '\n### acceptance', 1).replace('\n## Task statement', final + '\n## Task statement', 1)

    def test_final_compares_with_checks_across_the_acceptor_node(self):
        self.plan_text = self.plan_with_final()
        run = self.make(runs=[{1: 'met', 2: 'met', 3: 'seen'}])
        self.assertEqual(run.execute(), 'verified')
        self.assertEqual(run.status['final'], 'accepted')
        self.assertEqual(run.node_progress('final').get('skipped'), 'same tree as checks', 'nothing changed since the checks: final is skipped')

    def test_a_repair_by_the_judges_code_ruling_changes_the_tree_so_final_runs(self):
        self.plan_text = self.plan_with_final()
        run = self.make(runs=[{1: 'met', 2: 'not met', 3: 'seen'}, {2: 'met'}], judge=[{2: 'code'}])
        self.assertEqual(run.execute(), 'verified')
        self.assertTrue(os.path.exists(os.path.join(self.repo, 'src/fixed.txt')))
        self.assertEqual(run.status['final'], 'accepted')
        self.assertFalse(run.node_progress('final').get('skipped'), 'the repair changed the tree: final ran')

    def test_the_report_and_the_facts_carry_the_record(self):
        run = self.make(runs=[{1: 'met', 2: 'not met', 3: 'seen'}, {2: 'met'}], judge=[{2: 'code'}])
        self.assertEqual(run.execute(), 'verified')
        graph.write_result(run, 'verified', dict(run.status))
        data = report.build(run.out)
        self.assertEqual(data['acceptance']['summary'], {'met': 2, 'not_met': 0, 'cannot_check': 0, 'for_owner': 1})
        self.assertEqual(data['acceptance']['workers']['repair']['seconds'], 2)
        with open(os.path.join(run.out, 'result.json')) as handle:
            self.assertEqual(json.load(handle)['acceptor']['summary']['met'], 2)
        block = data['timing']   # pangoloop/timing.py reads the acceptor's real record: per-item verdicts, the judge's ruling, the repair
        self.assertEqual(block['who_was_wrong'], [{'source': 'acceptance', 'item': 2, 'who': 'code'}])
        self.assertEqual(block['judged'], [{'item': 'The board looks calm.', 'saw': 'the output said result for 3', 'observations': ['o3']}])
        self.assertIn('wrong: requirement 2: code', '\n'.join(report.timing_lines(data)))
        lines = acceptor.record_lines(acceptor.record_of(run.out))
        self.assertEqual(lines[0], 'acceptance: met 2, not met 0, cannot check 0, for the owner 1')
        self.assertIn('repaired', lines[2])
        self.assertEqual(taskstages.node_class('acceptance', {'node_reasons': {'acceptance': 'cannot check: requirement 2'}}, {'acceptance': 'acceptor'}),
                         'cannot check')


class Doctor(unittest.TestCase):
    def test_a_warning_when_the_acceptor_has_the_coders_route(self):
        folder, env = h.make_project(self)
        write(folder, 'pangoloop.toml', open(os.path.join(folder, 'pangoloop.toml')).read() + '\n[tasks]\nacceptance_tools = ["echo"]\n')
        done = h.pangoloop('doctor', '--json', cwd=folder, env=env)
        rows = {row['check']: row for row in json.loads(done.stdout)}
        self.assertIn('acceptor route', rows, done.stdout)
        self.assertEqual(rows['acceptor route']['state'], 'warn')


if __name__ == '__main__':
    unittest.main()
