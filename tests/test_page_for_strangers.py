"""The page for someone who is not the project it was built for: no `task ?`, nothing about a grader unless a reports folder is
set, a worker coloured and named by the part it played, a cost line that says there is no price table."""
import json
import os
import shutil
import unittest
from unittest import mock

import project_helpers as h
import support
from test_runs_and_pages import start_view

from pangoloop import view

DEMO_PLAN = os.path.join(support.ROOT, 'examples', 'demo', 'plan.md')
TOY_PLAN = os.path.join(support.ROOT, 'examples', 'toy', 'plan.md')


def run_plan(test, plan_path: str, **extra):
    """A project with a plan copied from the examples, run once with the stand-in; (folder, env, the page's address, the run)."""
    folder, env = h.make_project(test)
    env = dict(env, STUB_NO_COST='1', **extra)
    shutil.copy(plan_path, os.path.join(folder, '.pangoloop', 'plans', 'p.md'))
    done = h.pangoloop('run', 'p', '--name', 'r1', cwd=folder, env=env, timeout=180)
    test.assertEqual(done.returncode, 0, done.stdout + done.stderr)
    process, line = start_view(test, folder, env)
    data = json.loads(h.fetch(line + 'api/run/r1')[1])
    return folder, env, line, data


SHARED: dict = {}


def demo_run():
    """(folder, env, the page's address, the run's data) of the demo plan run once with the stand-in, for every test of this file that
    only reads it. If the run fails, each test fails with what it printed."""
    if 'demo' not in SHARED:
        hold = unittest.TestCase()
        hold.addCleanup = unittest.addModuleCleanup   # the folder and the page live until the module is done
        try:
            SHARED['demo'] = run_plan(hold, DEMO_PLAN)
        except BaseException as error:   # an assertion of run_plan carries the engine's output
            SHARED['demo'] = error
    shown = SHARED['demo']
    if isinstance(shown, BaseException):
        raise AssertionError(f'the shared run of the demo plan failed: {type(shown).__name__}: {shown}')
    return shown


class Colours(unittest.TestCase):
    def test_the_class_of_a_worker_is_the_part_it_played(self):
        for category, kind, expected in (('default', 'build', 'coder'), ('simple-work', 'build', 'coder'), ('mine', 'baseline', 'coder'),
                                         ('deep', None, 'coder'), ('review', 'review', 'reviewer'), ('default', 'review', 'reviewer'),
                                         ('ui', 'build', 'interface'), ('default', 'script', 'script'), ('script', None, 'script'),
                                         ('reader', None, 'reader')):
            self.assertEqual(view.route_role(category, kind), expected, (category, kind))
        self.assertNotIn('other', {view.route_role(c, k) for c in ('a', 'b', 'simple-work') for k in ('build', 'baseline', None)})

    def test_a_run_of_the_demo_plan_reads_coder_test_writer_script_reviewer(self):
        _, _, line, data = demo_run()
        workers = {w['node']: w for w in data['workers']}
        self.assertEqual([(workers[n]['role'], workers[n]['role_label']) for n in ('parser', 'tests', 'check', 'review')],
                         [('coder', 'coder'), ('coder', 'test-writer'), ('script', 'script'), ('reviewer', 'reviewer')])
        nodes = {n['id']: n for n in data['nodes']}
        self.assertEqual([nodes[n]['color_role'] for n in ('parser', 'tests', 'check', 'accept', 'review')],
                         ['coder', 'coder', 'script', 'coder', 'reviewer'])
        self.assertEqual(data['by_model']['small-model-5-5']['role'], 'other', 'one model in several roles has no one colour (the page calls it several roles)')

    def test_a_plan_of_the_old_form_with_a_category_of_its_own_is_not_other(self):
        _, _, _, data = run_plan(self, TOY_PLAN)
        by_node = {w['node']: w for w in data['workers']}
        self.assertEqual(by_node['add-double']['role'], 'coder', 'the toy plan says category simple-work, which the preset routes')
        self.assertEqual(by_node['add-double']['role_label'], 'build', 'no role name in a plan of the old form: the kind')
        self.assertNotIn('other', {w['role'] for w in data['workers']})

    def test_the_legend_is_made_of_role_names(self):
        _, _, line, _ = demo_run()
        page = h.fetch(line)[1]
        self.assertIn('rname:w.role_label', page)
        self.assertIn('roles.map(([label, r])', page)


class NoLeftovers(unittest.TestCase):
    def test_no_task_line_and_no_grader_words_in_a_plain_run(self):
        _, _, line, data = demo_run()
        self.assertIsNone(data['task'])
        self.assertIs(data['reports'], False)
        page = h.fetch(line)[1]
        self.assertNotIn("task ${d.task||'?'}", page)
        self.assertIn("d.task ? 'task ' + d.task : ''", page)
        # the words about grading are inside conditions on a reports folder, not in what a plain run says
        self.assertIn("d.reports ? 'model calls are not recorded until graded; tokens are of finished workers'", page)
        self.assertIn("d.reports ? `<td class=\"n faint\">model calls n/a</td>`", page)
        self.assertIn("(data.reports ? 'model calls (until graded), ' : '')", page)
        self.assertIsNone(data['facts']['grade'])
        self.assertIsNone(data['facts']['regrade'])
        self.assertEqual(data['facts']['run'], 'verified')
        self.assertIn('tests', data['facts']['tests']['text'])
        self.assertEqual(data['review_verdicts'], ['PASS'])

    def test_with_a_reports_folder_the_page_says_so(self):
        # `reports` is the page's own setting (RUN_VIEW_REPORTS), not something the run records: the shared run is read again by
        # the function that builds the page's data, with a reports folder set; no second run is needed for that.
        folder, _, _, _ = demo_run()
        with mock.patch.object(view, 'RUNS', os.path.join(folder, '.pangoloop', 'runs')), \
                mock.patch.object(view, 'REPORTS', support.temp_dir(self)):
            data = view.build_run('r1')
        self.assertIs(data['reports'], True)


def data_models(h, line, data):
    """The by-model rows of the run, as the page's script receives them."""
    return list(data['by_model'].values())


class Cost(unittest.TestCase):
    def test_a_stand_in_has_no_cost_and_the_page_says_no_price_table(self):
        _, _, line, data = demo_run()
        self.assertIsNone(data['cost']['usd'])
        self.assertIs(data['has_prices'], False)
        page = h.fetch(line)[1]
        self.assertIn("noTable ? 'not known (no price table)' : 'not known'", page)
        self.assertNotIn("'unknown')", page)
        # the numbers the page prints come from JSON where an unknown cost is null: it never reaches `toFixed` or a "$" as a zero
        self.assertTrue(all(slot['cost'] == 0 and slot['cost_unknown'] > 0 for slot in data_models(h, line, data)))
        self.assertIn("s.cost_unknown?(s.cost?'at least $'", page)
        self.assertIn("'not known')+' ('+s.cost_unknown+' w/o price)'", page)
        self.assertIn("(C.partial ? 'at least ' : '') + '$' + esc(C.usd.toFixed(4))", page)
        self.assertIn("res.cost_partial?'at least ':''", page)
        self.assertNotIn("+ ' + ':'')+s.cost_unknown", page)

    def test_with_prices_in_the_configuration_the_page_knows_it(self):
        # `has_prices` is read from the configuration when the page's data is built: the shared run, read with a configuration that
        # has a price table (the project's own file and a [prices] table), needs no second run. What the engine does with prices is
        # test_cost's.
        folder, _, _, _ = demo_run()
        config_file = os.path.join(support.temp_dir(self), 'pangoloop.toml')
        with open(os.path.join(folder, 'pangoloop.toml')) as handle:
            text = handle.read()
        with open(config_file, 'w') as handle:
            handle.write(text + '\n[prices]\n"small-model" = { input = 1.0, output = 5.0, cache_read = 0.1, cache_write = 1.25 }\n')
        with mock.patch.object(view, 'RUNS', os.path.join(folder, '.pangoloop', 'runs')), \
                mock.patch.dict(os.environ, {'PANGOLOOP_CONFIG': config_file}):
            data = view.build_run('r1')
        self.assertIs(data['has_prices'], True)


class Stub(unittest.TestCase):
    def test_the_stand_in_can_leave_out_the_cost_and_report_the_model_it_was_asked_for(self):
        import subprocess
        import sys
        env = dict(support.clean_environment(), STUB_LOG=os.path.join(support.temp_dir(self), 'log'), STUB_NO_COST='1',
                   STUB_ECHO_MODEL='1')
        done = subprocess.run([sys.executable, os.path.join(support.ROOT, 'tests', 'claude_stub.py'), '-p', 'x', '--model', 'haiku'],
                              capture_output=True, text=True, env=env)
        self.assertEqual(done.returncode, 0)
        self.assertNotIn('total_cost_usd', done.stdout)
        self.assertNotIn('costUSD', done.stdout)
        self.assertIn('"haiku"', done.stdout)
        self.assertNotIn('small-model-5-5', done.stdout)


def setUpModule():
    support.quiet_resource_warnings()
    unittest.addModuleCleanup(SHARED.clear)


if __name__ == '__main__':
    unittest.main()
