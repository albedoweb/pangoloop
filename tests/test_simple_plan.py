"""The simple plan of a code task with `seal: off` (`code-simple.md`), the node field `skip_if_same_tree`, the nodes listed by
`pangoloop task plan`, and the report lines of a skipped node.

The projects are invented toy projects (tests/test_task_stages.py); the engine runs in this process with the model replaced by a stub."""
import contextlib
import io
import os
import re
import unittest

import engine_stub
import helpers
import project_helpers as h
import support
import test_task_stages as ts
from pangoloop import config, plan, report, tasks, taskstages


def setUpModule():
    support.quiet_resource_warnings()


def off_card(extra=''):
    return ts.code_task().replace('ui: false', 'ui: false\nseal: off' + extra)


MEASURED = ('\n## Requirements\n1. A word with a trailing comma is indexed without the comma.\n'
            '2. [measured] The rate is right.\n   command: `sh bench/rate.sh`\n   n: 20\n   band: 1..3\n3. [judged] It reads well.\n')


class TemplateChoice(unittest.TestCase):
    def test_seal_off_takes_the_simple_template_and_full_takes_code_md(self):
        full = tasks.parse(ts.code_task())
        off = tasks.parse(off_card())
        self.assertEqual(taskstages.template_for(off, 'run', {}), 'code-simple.md')
        self.assertEqual(taskstages.template_for(full, 'run', {}), 'code.md')
        self.assertEqual(taskstages.template_for(full, 'run'), 'code.md')
        self.assertEqual(taskstages.template_for(full, 'seal', {'seal': 'off'}), 'code-seal.md', 'the seal stage has one template')

    def test_the_project_setting_decides_when_the_card_is_silent_and_the_card_wins(self):
        full, off = tasks.parse(ts.code_task()), tasks.parse(off_card())
        self.assertEqual(taskstages.template_for(full, 'run', {'seal': 'off'}), 'code-simple.md')
        self.assertEqual(taskstages.template_for(off, 'run', {'seal': 'full'}), 'code-simple.md')
        card = tasks.parse(ts.code_task().replace('ui: false', 'ui: false\nseal: full'))
        self.assertEqual(taskstages.template_for(card, 'run', {'seal': 'off'}), 'code.md')

    def test_an_experiment_never_takes_it(self):
        task = tasks.parse(ts.EXPERIMENT)
        self.assertEqual(taskstages.template_for(task, 'run', {'seal': 'off'}), 'experiment.md')


class FilledPlan(unittest.TestCase):
    def plan_of(self, scene, text, *args):
        done = scene.task('plan', scene.write_task('card.md', text), *args)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        return done.stdout, {node['id']: node for node in plan.parse_nodes(done.stdout, strict=False)}

    def test_the_simple_plan_has_exactly_work_checks_review_final(self):
        scene = ts.Scene(self)
        text, nodes = self.plan_of(scene, off_card())
        self.assertEqual(list(nodes), ['work', 'checks', 'review', 'final'])
        self.assertEqual(nodes['work']['depends_on'], 'none')
        self.assertEqual(nodes['review']['depends_on'], 'checks')
        self.assertEqual(nodes['final']['depends_on'], 'review')
        self.assertEqual(nodes['final']['skip_if_same_tree'], 'checks')
        self.assertNotIn('pangoloop sealed', text)
        self.assertEqual(plan.parse_nodes(text.split('\nNodes and the route')[0])[0]['id'], 'work', 'sound for the strict parser')

    def test_the_project_setting_alone_makes_the_same_plan(self):
        scene = ts.Scene(self, ts.TOML + 'seal = "off"\n')
        _, nodes = self.plan_of(scene, ts.code_task())
        self.assertEqual(list(nodes), ['work', 'checks', 'review', 'final'])

    def test_full_keeps_the_old_plan(self):
        scene = ts.Scene(self)
        _, nodes = self.plan_of(scene, ts.code_task())
        self.assertEqual(list(nodes), ['visible-tests', 'tests-on-base', 'work', 'checks', 'hidden', 'review', 'final'])
        self.assertEqual(nodes['final']['skip_if_same_tree'], '')

    def test_the_coders_task_holds_the_test_sentences_and_the_scope_has_the_places_for_tests(self):
        scene = ts.Scene(self, ts.TOML + 'new_tests = ["tests/new/{id}_test.py"]\n')
        _, nodes = self.plan_of(scene, off_card())
        work = nodes['work']['TASK']
        self.assertIn('write the tests for it', work)
        self.assertIn('Every criterion that a test can pin gets one test', work)
        self.assertIn('NEW files only', work)
        self.assertIn('tests/new/tokenizer-fix_test.py', work)
        self.assertIn('`[measured]` gets no test', work)
        self.assertIn('`[judged]` gets none', work)
        self.assertIn('tests/new/tokenizer-fix_test.py', nodes['work']['write_scope'])
        self.assertIn('src/index/text/', nodes['work']['write_scope'])
        self.assertEqual(nodes['work']['VERIFY'], nodes['checks']['VERIFY'])

    def test_a_card_with_measured_items_gets_measured_and_the_guard(self):
        scene = ts.Scene(self)
        card = off_card('\nmeasure_paths: [bench/]\ntests_may_change: [tests/index/test_base.py]')
        card = card.replace(card[card.index('\n## Acceptance criteria'):card.index('\n## Constraints')], MEASURED)
        text, nodes = self.plan_of(scene, card)
        self.assertEqual(list(nodes), ['work', 'checks', 'measured', 'acceptance', 'review', 'final'])
        self.assertEqual(nodes['acceptance']['depends_on'], 'measured')
        self.assertEqual(nodes['review']['depends_on'], 'acceptance')
        self.assertIn('diff-guard', nodes['checks']['VERIFY'])
        self.assertTrue(nodes['final']['STEPS'].startswith('run `pangoloop task diff-guard'), nodes['final']['STEPS'])
        self.assertIn('Existing tests this task may change or delete: `tests/index/test_base.py`', nodes['work']['TASK'])

    def test_task_plan_lists_the_nodes_with_their_routes(self):
        scene = ts.Scene(self)
        text, _ = self.plan_of(scene, off_card())
        listing = text.split('Nodes and the route each one resolves to:\n')[1].splitlines()
        by_id = {line.split()[0]: line.split() for line in listing if line.strip()}
        self.assertEqual(list(by_id), ['work', 'checks', 'review', 'final'])
        self.assertEqual(by_id['work'][1:4], ['build', 'coder', 'default'])
        self.assertEqual(by_id['checks'][1], 'acceptance')
        self.assertEqual(by_id['checks'][-1], 'engine')
        self.assertEqual(by_id['final'][-1], 'engine')
        self.assertEqual(by_id['review'][1:3], ['review', 'reviewer'])
        for node in ('work', 'review'):
            self.assertRegex(by_id[node][-1], r'^[^\s@]+(@\S+)?$')
            self.assertNotEqual(by_id[node][-1], 'engine')

    def test_node_routes_take_the_projects_routes(self):
        class Cfg:
            def routes_table(self):
                return {'review': ('judge', 'prov'), 'ui': ('painter', 'prov')}, ('builder', 'prov')
        scene = ts.Scene(self)
        text, _ = self.plan_of(scene, off_card().replace('ui: false', 'ui: true'))
        body = text.split('\nNodes and the route')[0]
        found = {item['id']: item for item in taskstages.node_routes(body, Cfg())}
        self.assertEqual(found['work']['route'], 'painter@prov')
        self.assertEqual(found['review']['route'], 'judge@prov')
        self.assertEqual((found['checks']['route'], found['final']['route']), ('engine', 'engine'))


class Shipped(unittest.TestCase):
    def test_init_writes_it_and_task_templates_lists_it(self):
        folder, env = h.make_project(self)
        path = os.path.join(folder, '.pangoloop', 'templates', 'code-simple.md')
        self.assertTrue(os.path.isfile(path))
        done = h.pangoloop('task', 'templates', cwd=folder, env=env)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertRegex(done.stdout, r'code-simple\.md\s+same')
        os.remove(path)
        done = h.pangoloop('task', 'templates', cwd=folder, env=env)
        self.assertRegex(done.stdout, r'code-simple\.md\s+missing')
        done = h.pangoloop('task', 'templates', '--write-missing', cwd=folder, env=env)
        self.assertTrue(os.path.isfile(path))
        with open(path, 'a') as handle:
            handle.write('\n# mine\n')
        done = h.pangoloop('task', 'templates', cwd=folder, env=env)
        self.assertRegex(done.stdout, r'code-simple\.md\s+differs')

    def test_a_project_without_the_file_is_told_when_a_task_with_seal_off_runs(self):
        scene = ts.Scene(self)
        os.remove(os.path.join(scene.folder, '.pangoloop', 'templates', 'code-simple.md'))
        done = scene.task('plan', scene.write_task('card.md', off_card()))
        self.assertNotEqual(done.returncode, 0)
        self.assertIn('code-simple.md', done.stdout + done.stderr)


class FieldValidation(unittest.TestCase):
    def nodes(self, named):
        return [helpers.node_text('a'), helpers.node_text('b', deps='a', skip_if_same_tree=named)]

    def parse(self, *nodes):
        return plan.parse_nodes(open(helpers.write_plan(support.temp_dir(self), *nodes)).read())

    def test_an_earlier_node_is_fine(self):
        self.assertEqual(self.parse(*self.nodes('a'))[1]['skip_if_same_tree'], 'a')

    def test_a_later_unknown_or_own_node_is_refused(self):
        for named in ('b', 'zzz', 'c'):
            with self.subTest(named=named), self.assertRaises(SystemExit) as stop:
                self.parse(*self.nodes(named), helpers.node_text('c', deps='b'))
            self.assertIn('skip_if_same_tree', str(stop.exception.code))
            self.assertIn(repr(named), str(stop.exception.code))

    def test_a_node_without_the_field_has_it_empty(self):
        self.assertEqual(self.parse(helpers.node_text('a'))[0]['skip_if_same_tree'], '')


class Engine(unittest.TestCase):
    def setUp(self):
        self.home = support.temp_dir(self)
        self.repo = helpers.make_repo(self.home, files={'keep.txt': 'k\n'})
        self.flag = os.path.join(self.home, 'flag')

    def nodes(self, middle=None):
        found = [helpers.node_text('a', write_scope='a.txt'),
                 helpers.node_text('checks', role='acceptance', deps='a', write_scope='nothing', VERIFY='`test -f a.txt`')]
        deps = 'checks'
        if middle:
            found.append(middle)
            deps = 'mid'
        found.append(helpers.script_node('final', 'run `test -f a.txt`', deps=deps, skip_if_same_tree='checks'))
        return found

    def make(self, nodes, behave=None, resume_options=None):
        sg = engine_stub.engine(self, self.home, SG_NODE_WORKTREES='1', PANGOLOOP_ISOLATED='1')
        cls = engine_stub.stub_class(sg, behave)
        run = cls(helpers.write_plan(self.home, *nodes), self.repo, 'r', resume_options)
        sg.CURRENT = run
        return sg, run, cls.calls

    def go(self, sg, run):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            verdict = run.execute()
            run.leave_as_uncommitted()
            if verdict == 'verified':
                verdict = run.make_result(verdict)
            sg.write_result(run, verdict, run.status)
        return verdict, out.getvalue()

    def state(self):
        return helpers.read_json(f'{self.home}/runs/r/state.json')

    @staticmethod
    def writes(name):
        def behave(node, prompt, cwd, calls):
            if node == 'a' or node.startswith(name):
                with open(os.path.join(cwd or '.', 'a.txt' if node == 'a' else 'b.txt'), 'w') as handle:
                    handle.write(node)
        return behave

    def test_final_is_skipped_when_the_tree_did_not_change_after_checks(self):
        sg, run, calls = self.make(self.nodes(), behave=self.writes('a'))
        verdict, printed = self.go(sg, run)
        self.assertEqual((verdict, run.status), ('verified', {'a': 'accepted', 'checks': 'accepted', 'final': 'accepted'}))
        self.assertIn('final: skipped: same tree as checks', printed)
        self.assertNotIn('final', [record['node'] for record in run.records], 'no script worker was recorded')
        state = self.state()['nodes']
        self.assertEqual(state['final']['skipped'], 'same tree as checks')
        self.assertTrue(state['checks']['tree'])
        self.assertEqual(state['final']['status'], 'accepted')
        self.assertIsNone(state['a'].get('skipped'))

    def test_final_runs_when_a_node_changed_the_tree_after_checks(self):
        mid = helpers.node_text('mid', deps='checks', write_scope='b.txt')
        sg, run, calls = self.make(self.nodes(mid), behave=self.writes('mid'))
        verdict, printed = self.go(sg, run)
        self.assertEqual(verdict, 'verified', run.status)
        self.assertNotIn('skipped', printed)
        self.assertIn('final', [record['node'] for record in run.records])
        self.assertIsNone(self.state()['nodes']['final'].get('skipped'))

    def test_final_runs_when_a_repair_after_checks_changed_the_tree(self):
        mid = helpers.node_text('mid', role='acceptance', deps='checks', write_scope='nothing', VERIFY='`grep -q repaired a.txt`')

        def behave(node, prompt, cwd, calls):
            if node == 'a':
                with open(os.path.join(cwd or run.repo, 'a.txt'), 'w') as handle:
                    handle.write('a')
            elif node.startswith('mid-fix'):
                with open(os.path.join(cwd or run.repo, 'a.txt'), 'w') as handle:
                    handle.write('repaired')

        sg, run, calls = self.make(self.nodes(mid), behave=behave)
        verdict, printed = self.go(sg, run)
        self.assertEqual(verdict, 'verified', run.status)
        self.assertIn('mid-fix1', [call['node'] for call in calls])
        self.assertNotIn('skipped', printed)
        self.assertIn('final', [record['node'] for record in run.records])

    def test_a_resume_keeps_the_fingerprint(self):
        gate = helpers.script_node('gate', f'run `test -f {self.flag}`', deps='checks')
        nodes = self.nodes(gate)
        nodes[-1] = nodes[-1].replace('depends_on: mid', 'depends_on: gate')
        sg, run, calls = self.make(nodes, behave=self.writes('a'))
        verdict, _ = self.go(sg, run)
        self.assertEqual(verdict, 'not_verified')
        tree = self.state()['nodes']['checks']['tree']
        self.assertTrue(tree)
        open(self.flag, 'w').close()
        sg, run, calls = self.make(nodes, resume_options={'reset_rounds': False, 'accept_plan_changes': False})
        verdict, printed = self.go(sg, run)
        self.assertEqual(verdict, 'verified', run.status)
        self.assertEqual(calls, [], 'no worker was called again')
        self.assertIn('final: skipped: same tree as checks', printed)
        self.assertEqual(self.state()['nodes']['checks']['tree'], tree)

    def test_a_node_that_is_not_accepted_again_loses_its_fingerprint_on_resume(self):
        gate = helpers.script_node('gate', f'run `test -f {self.flag}`', deps='checks')
        nodes = self.nodes(gate)
        nodes[-1] = nodes[-1].replace('depends_on: mid', 'depends_on: gate')
        sg, run, calls = self.make(nodes, behave=self.writes('a'))
        self.go(sg, run)
        resume_state = self.state()
        resume_state['nodes']['gate']['tree'] = 'stale'
        from pangoloop import resume
        resume.write_state(f'{self.home}/runs/r', resume_state)
        open(self.flag, 'w').close()
        sg, run, calls = self.make(nodes, resume_options={'reset_rounds': False, 'accept_plan_changes': False})
        self.assertEqual(self.go(sg, run)[0], 'verified', run.status)
        self.assertIsNone(self.state()['nodes']['gate'].get('tree'))

    def test_the_report_shows_the_skipped_node_and_tokens(self):
        sg, run, calls = self.make(self.nodes(), behave=self.writes('a'))
        self.go(sg, run)
        data = report.build(f'{self.home}/runs/r')
        by_id = {node['id']: node for node in data['nodes']}
        self.assertEqual(by_id['final']['skipped'], 'same tree as checks')
        self.assertIsNone(by_id['a']['skipped'])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            report.show(data)
        lines = {line.split()[0]: line for line in out.getvalue().splitlines() if line.startswith('  ') and line.split()}
        self.assertIn('skipped: same tree as checks', lines['final'])
        self.assertNotIn('skipped', lines['a'])
        self.assertIn('?/?', lines['a'], 'a model session whose tokens the stub did not state')
        self.assertRegex(lines['checks'], r'\s-\s+(-)\s')

    def test_tokens_column_words(self):
        self.assertEqual(report.tokens_column({'sessions': 0, 'tokens': {}}), '-')
        self.assertEqual(report.tokens_column({'sessions': 2, 'tokens': {'input': 120, 'output': 7}}), '120/7')
        self.assertEqual(report.tokens_column({'sessions': 1, 'tokens': {'input': None, 'output': 7}}), '?/7')


if __name__ == '__main__':
    unittest.main()
