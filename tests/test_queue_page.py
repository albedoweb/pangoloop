"""The queue view of the page (pangoloop/view.py): the page carries its script, the script parses, its pure functions give the
right words and numbers under node, and the server starts the page in the right layout (the old address /?run=<name> keeps
working). The names in these cases are invented."""
import json
import os
import re
import shutil
import subprocess
import threading
import unittest
import urllib.error
import urllib.request
from unittest import mock

import support

NODE = shutil.which('node')


def page_script():
    from pangoloop import view
    return re.search(r'<script>(.*)</script>', view.PAGE, re.S).group(1)


def pure_block():
    script = page_script()
    start, end = script.index('// QUEUE-PURE-BEGIN'), script.index('// QUEUE-PURE-END')
    return script[start:end]


class ThePage(unittest.TestCase):
    def test_the_page_has_one_script_with_the_queue_view(self):
        from pangoloop import view
        self.assertEqual(view.PAGE.count('<script>'), 1)
        self.assertNotIn('__QUEUE_JS__', view.PAGE)
        for part in ('// QUEUE-PURE-BEGIN', '// QUEUE-PURE-END', 'const START = __START__;', 'let RUN = __RUN__;',
                     'id="qrail"', 'id="qtop"', 'id="runview"', "fetch('/api/queue'", 'function qStart('):
            self.assertIn(part, view.PAGE)

    def test_the_page_is_light_only_with_one_set_of_colours(self):
        from pangoloop import view
        page = view.PAGE
        self.assertNotIn('prefers-color-scheme', page)
        self.assertIn('<meta name="color-scheme" content="light">', page)
        style = page[page.index('<style>'):page.index('</style>')]
        root = style[style.index(':root{'):]
        root = root[:root.index('}')]
        self.assertIn('color-scheme:light;', root)
        rules = style.replace(root, '')
        fixed = set(re.findall(r'#[0-9a-fA-F]{3,8}\b', rules)) - {'#0000', '#0003', '#0004'}
        self.assertEqual(fixed, set(), 'colours outside the tokens')

    def test_no_model_name_on_the_page(self):
        from pangoloop import view
        page = view.PAGE.lower()
        for word in ('gpt', 'claude', 'opus', 'sonnet', 'haiku', 'gemini', 'qwen'):
            self.assertNotIn(word, page, word)

    @unittest.skipUnless(NODE, 'node is not installed')
    def test_the_script_parses_as_left_by_the_server_and_unreplaced(self):
        folder = support.temp_dir(self)
        for name, script in (('served.js', page_script().replace('__RUN__', '"x"').replace('__START__', '{"named":true,"queue":true}')),
                             ('raw.js', page_script())):
            path = os.path.join(folder, name)
            with open(path, 'w') as handle:
                handle.write(script)
            done = subprocess.run([NODE, '--check', path], capture_output=True, text=True)
            self.assertEqual(done.returncode, 0, (name, done.stderr))


CASES = r"""
const out = {};
out.seconds = [null, undefined, NaN, 0, 35, 59.6, 60, 240, 3599, 3600, 4320, 86399, 86400, 183600].map(secondsText);
const now = Date.parse('2026-03-10T15:00:00Z');
out.moments = [momentText('2026-03-10T09:05:00Z', now), momentText('2026-03-09T23:59:00Z', now), momentText('2025-12-31T08:00:00Z', now),
               momentText(null, now), momentText('nonsense', now)];
out.routes = ['', '#', '#/', '#/task/T-1', '#/task/T-1/run/task-T-1-r2', '#/task/T-1/run/task-T-1-r2/node/build', '#/run/probe',
              '#/run/probe/node/a%2Fb', '#node=tests', '#/node/x', '#/task/a%20b', '#/details', '#/details/node/x'].map(parseRoute);
out.hashes = out.routes.map(routeHash);
const tasks = [
  {id: 'A', state: 'running', ask_ids: ['A:1'], blocks: ['B', 'C']},
  {id: 'B', state: 'blocked', blocks: ['D']},
  {id: 'C', state: 'blocked', blocks: []},
  {id: 'D', state: 'blocked', blocks: []},
  {id: 'E', state: 'done'},
  {id: 'F', state: 'held'},
  {id: 'G', state: 'merging', blocks: ['H']},
  {id: 'H', state: 'ready', blocks: ['D', 'X-not-in-queue']},
  {id: 'I', state: 'failed', ask_ids: []},
];
out.groups = groupTasks(tasks).map(g => [g.key, g.tasks.map(t => t.id)]);
const chains = waitChains(tasks);
out.waitsOn = chains.waitsOn; out.behind = chains.behind; out.ends = chains.ends;
out.chain = chainSummary(tasks);
out.loop = chainSummary([{id: 'P', blocks: ['Q']}, {id: 'Q', blocks: ['P']}]);
out.empty = chainSummary([]);
out.waits = waitSummary(['it waits for T-7 (blocked), which it depends on', 'all 2 places are taken',
                         'its hidden tests are written on the tip of main and must see T-3, which is ready']);
out.costs = [costOfRuns([]), costOfRuns([{cost_text: 'at least $0.40 (no price for a model)'}]), costOfRuns([{cost_usd: 1.5}]),
             costOfRuns([{cost_usd: 1.25, cost_partial: false}, {cost_usd: 0.004, cost_partial: false}]),
             costOfRuns([{cost_usd: 2, cost_partial: false}, {cost_usd: null}, {cost_usd: 0.5, cost_partial: true}]),
             costOfRuns([{cost_usd: null}, {cost_usd: null}])];
out.commands = [askCommands({kind: 'request', id: 'task-T-1-r1:a-1', for: 'person'}),
                askCommands({kind: 'request', id: 'task-T-1-r1:a-2', for: 'coordinator'}),
                askCommands({kind: 'failed', question: 'Judge it: `queue rule T-1 --retry`, `pangoloop resume r1`, `ls -la` or `queue rule T-1 --retry`'})];
out.titles = [{kind: 'request', for: 'person'}, {kind: 'request', for: 'coordinator'}, {kind: 'failed'}, {kind: 'something-new'}].map(askTitle);
out.feed = feedItems([{id: 'T', events: [
  {at: '2026-03-10T13:30:00Z', state: 'ready', who: 'dispatcher'}, {at: '2026-03-10T14:10:00Z', state: null, who: 'dispatcher'},
  {at: '2026-03-10T14:20:00Z', state: null, who: 'person'}, {at: '2026-03-10T14:50:00Z', state: 'running', who: 'dispatcher'}]}],
  '2026-03-10T15:00:00Z').map(f => f.event.at);
out.upcoming = [
  upcomingStages({state: 'blocked', stages: {seal: {state: 'waiting'}, run: {state: 'not_reached'}, merge: {state: 'not_reached'}}, runs: []}),
  upcomingStages({state: 'running', stages: {seal: {state: 'done'}, run: {state: 'live'}, merge: {state: 'not_reached'}}, runs: [{stage: 'seal'}, {stage: 'run'}]}),
  upcomingStages({state: 'failed', stages: {merge: {state: 'not_reached'}}, runs: []}),
  upcomingStages({state: 'done', stages: {}, runs: []})];
const span = (lane, slot, run, a, b, state) => ({lane, slot, run, task: 'T', started: `2026-03-10T${a}:00Z`, ended: b ? `2026-03-10T${b}:00Z` : null, state: state || 'verified'});
out.lanes = laneRows([span('read', null, null, '10:00', '10:05'), span('read', null, null, '10:02', '10:04'), span('read', null, null, '10:06', '10:07'),
  span('run', 2, 'r-b', '10:00', null, 'live'), span('run', 0, 'r-a', '10:00', '10:30'), span('run', null, 'r-c', '10:00', '10:10'),
  span('merge', null, 'm', '11:00', '11:01'), span('run', 2, 'r-b', '10:20', null, 'waiting_for_answer')])
  .map(r => [r.label, r.items.map(i => i.run || i.started.slice(11, 16)), r.waits.length]);
const live = [{run: 'x', live: true}], gone = [{run: 'x', live: false}];
const mixed = [
  {id: 'a', state: 'done'}, {id: 'b', state: 'done'}, {id: 'c', state: 'reading'}, {id: 'd', state: 'sealing'}, {id: 'e', state: 'running', runs: live},
  {id: 'f', state: 'merging', runs: live}, {id: 'g', state: 'waiting', runs: live}, {id: 'h', state: 'waiting', runs: gone},
  {id: 'i', state: 'submitted'}, {id: 'j', state: 'blocked'}, {id: 'k', state: 'ready'}, {id: 'l', state: 'verified'},
  {id: 'm', state: 'failed'}, {id: 'n', state: 'held'}, {id: 'o', state: 'held'}, {id: 'p', state: 'returned'}, {id: 'q', state: 'cancelled'},
  {id: 'r', state: 'something-new'}];
out.counts = queueCounts(mixed, [{id: 'q1'}, {id: 'q2'}, {id: 'q3'}]);
out.countsEmpty = queueCounts([], []);
out.cards = overviewGroups(mixed).map(g => [g.key, g.label, g.tasks.map(t => t.id)]);
const L = (used, lim, cost) => ({run: 'x', run_seconds: lim, working_seconds: used, max_cost_usd: cost});
out.limits = [
  limitReading(null, [], null),
  limitReading(L(720, 1800, 2), gone, null),
  limitReading(L(1800, 1800, 2), gone, ['x: the run ended not_verified (time limit)', 'stopped by the time limit (1800 seconds); the run goes on from where it stopped: pangoloop resume x --run-seconds 2700']),
  limitReading(L(600, 1800, 2), gone, ['stopped by the cost limit (2 dollars); the run goes on from where it stopped: pangoloop resume x --max-cost-usd 3']),
  limitReading(L(720, 1800, null), live, null),
  limitReading(L(1500, 1800, null), live, null),
  limitReading(L(1900, 1800, null), live, null),
  limitReading(L(720, null, null), gone, null),
  limitReading(L(720, null, null), live, null),
  limitReading(L(720, 1800, null), [{run: 'other', live: true}], null)];
const every = [
  {id: 'd1', state: 'done', since: '2026-03-10T09:00:00Z'}, {id: 'r1', state: 'running', runs: live, ask_ids: ['r1:a']},
  {id: 'd2', state: 'done', since: '2026-03-10T11:00:00Z'}, {id: 'f1', state: 'failed', ask_ids: ['f1:failed']},
  {id: 'r2', state: 'running', runs: live}, {id: 'w1', state: 'waiting', runs: live}, {id: 'w2', state: 'waiting', runs: gone},
  {id: 'w3', state: 'waiting', runs: gone, ask_ids: ['w3:a']}, {id: 'm1', state: 'merging'}, {id: 's1', state: 'sealing'},
  {id: 'e1', state: 'reading'}, {id: 'b1', state: 'blocked'}, {id: 'u1', state: 'submitted'}, {id: 'y1', state: 'ready'},
  {id: 'v1', state: 'verified'}, {id: 'h1', state: 'held'}, {id: 'h2', state: 'held', ask_ids: ['h2:a']}, {id: 'x1', state: 'returned'},
  {id: 'c1', state: 'cancelled'}, {id: 'd3', state: 'done', since: null}, {id: 'd4', state: 'done', since: '2026-03-10T11:00:00Z'},
  {id: 'z1', state: 'something-new'}];
const pool = every.concat(mixed);
const mixes = [[], mixed, every, pool.filter(t => t.state === 'held'), pool.filter(t => ['waiting', 'something-new'].includes(t.state)),
               pool.filter(t => ['done', 'returned', 'cancelled'].includes(t.state))];
for (let seed = 1; seed <= 40; seed++) mixes.push(pool.filter((t, i) => ((i * 7 + seed * 13) % 5) < (seed % 4) + 1));
out.mixes = mixes.map(m => { const c = queueCounts(m, [{id: 'a'}, {id: 'b'}]); return [m.length, c.total, c.tiles.reduce((a, x) => a + x[2], 0), c.tiles.map(x => x[0]), c.questions]; });
out.rail = railGroups(every).map(g => [g.key, g.label, g.tasks.map(t => t.id)]);
out.railKinds = every.map(t => [t.id, railGroupOf(t), countKind(t)]);
out.railCounts = queueCounts(every, []);
out.railEmpty = railGroups([]);
out.open = {
  first: ['asks', 'running', 'turn', 'merged', 'ended', 'other'].map(k => railOpen(k, {}, false, [])),
  stored: ['merged', 'turn', 'running'].map(k => railOpen(k, {merged: false, turn: true}, false, [])),
  filtering: ['merged', 'turn'].map(k => railOpen(k, {turn: true}, true, [])),
  revealed: ['merged', 'turn'].map(k => railOpen(k, {turn: true}, false, ['turn'])),
  junk: railOpen('merged', {merged: 'yes'}, false, []),
  noStore: railOpen('turn', null, false, null)};
const before = {turn: true};
out.toggled = [railToggle(before, 'merged', false), railToggle(before, 'turn', false), railToggle(null, 'running', true), before];
const groups = railGroups(every), hay = t => t.id + ' ' + t.state;
out.filtered = [railFiltered(groups, '', hay).map(g => [g.key, g.shown.length, g.tasks.length]),
                railFiltered(groups, ' W ', hay).map(g => [g.key, g.shown.map(t => t.id), g.tasks.length]),
                railFiltered(groups, 'nothing-like-it', hay)];
console.log(JSON.stringify(out));
"""


@unittest.skipUnless(NODE, 'node is not installed')
class PureFunctions(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import tempfile
        with tempfile.TemporaryDirectory(prefix='pangoloop-test-') as folder:
            path = os.path.join(folder, 'pure.js')
            with open(path, 'w') as handle:
                handle.write(pure_block() + CASES)
            done = subprocess.run([NODE, path], capture_output=True, text=True, env=dict(support.clean_environment(), TZ='UTC'))
        if done.returncode:
            raise AssertionError(done.stderr)
        cls.out = json.loads(done.stdout)

    def test_seconds_in_a_persons_units_and_null_is_not_known(self):
        self.assertEqual(self.out['seconds'], ['not known', 'not known', 'not known', '0 s', '35 s', '1 min', '1 min', '4 min', '59 min',
                                               '1 h', '1 h 12 min', '23 h 59 min', '1 d', '2 d 3 h'])

    def test_moments_carry_the_date_only_when_it_is_another_day(self):
        self.assertEqual(self.out['moments'], ['09:05', 'Mar 9, 23:59', 'Dec 31 2025, 08:00', 'not known', 'not known'])

    def test_addresses_parse_and_come_back(self):
        views = [(r['view'], r['task'], r['run'], r['node']) for r in self.out['routes']]
        self.assertEqual(views, [(None, None, None, None), (None, None, None, None), ('overview', None, None, None), ('task', 'T-1', None, None),
                                 ('task', 'T-1', 'task-T-1-r2', None), ('task', 'T-1', 'task-T-1-r2', 'build'), ('run', None, 'probe', None),
                                 ('run', None, 'probe', 'a/b'), (None, None, None, 'tests'), ('overview', None, None, None),
                                 ('task', 'a b', None, None), ('details', None, None, None), ('details', None, None, None)])
        self.assertEqual(self.out['hashes'], ['#/', '#/', '#/', '#/task/T-1', '#/task/T-1/run/task-T-1-r2',
                                              '#/task/T-1/run/task-T-1-r2/node/build', '#/run/probe', '#/run/probe/node/a%2Fb', '#/', '#/',
                                              '#/task/a%20b', '#/details', '#/details'])

    def test_the_task_tiles_add_up_to_the_tasks_and_open_questions_are_apart(self):
        c = self.out['counts']
        self.assertEqual((c['total'], c['merged'], c['failed'], c['held'], c['work'], c['waiting'], c['ended'], c['other'], c['questions']),
                         (18, 2, 1, 2, 5, 4, 2, 2, 3))
        self.assertEqual(c['otherStates'], ['waiting with no live run', 'something-new'])
        self.assertEqual(c['tiles'], [['merged', 'merged', 2], ['failed', 'failed', 1], ['held', 'held', 2], ['work', 'in work now', 5],
                                      ['waiting', 'waiting their turn', 4], ['ended', 'returned or cancelled', 2],
                                      ['other', 'other: waiting with no live run, something-new', 2]])
        self.assertEqual(sum(n for _, _, n in c['tiles']), c['total'])
        e = self.out['countsEmpty']
        self.assertEqual((e['total'], e['questions'], e['tiles']), (0, 0, [['merged', 'merged', 0], ['failed', 'failed', 0], ['work', 'in work now', 0],
                                                                         ['waiting', 'waiting their turn', 0]]))

    def test_for_every_mix_the_tiles_sum_to_the_tasks_without_the_questions(self):
        self.assertGreater(len(self.out['mixes']), 40)
        for size, total, tiles_sum, keys, questions in self.out['mixes']:
            self.assertEqual((total, tiles_sum), (size, size))
            self.assertEqual(questions, 2)
            self.assertNotIn('questions', keys)
            self.assertEqual(keys[:2], ['merged', 'failed'])
            self.assertTrue({'work', 'waiting'} <= set(keys))

    def test_the_overview_lists_failed_held_and_the_work_furthest_first(self):
        self.assertEqual(self.out['cards'], [['failed', 'Failed', ['m']], ['held', 'Held', ['n', 'o']], ['merging', 'Merging', ['f']],
                                             ['running', 'Running', ['e', 'g', 'h']], ['sealing', 'Hidden tests are being written', ['d']],
                                             ['reading', 'Being read', ['c']]])

    def test_a_limit_is_said_in_words_and_a_finished_run_has_no_bar(self):
        keys = ('value', 'small', 'bar', 'level', 'cost', 'costLevel')
        got = [None if x is None else tuple(x[k] for k in keys) for x in self.out['limits']]
        self.assertEqual(got, [
            None,
            ('worked 12 min', 'limit 30 min', None, '', 'limit $2.00 per run', ''),
            ('worked 30 min', 'stopped by its limit of 30 min', None, 'bad', 'limit $2.00 per run', ''),
            ('worked 10 min', 'limit 30 min', None, '', 'stopped by its limit of $2.00 per run', 'bad'),
            ('12 min of its 30 min limit', 'as the engine last saved it', 40, '', None, ''),
            ('25 min of its 30 min limit', 'as the engine last saved it', 83.3, 'warn', None, ''),
            ('31 min of its 30 min limit', 'as the engine last saved it', 100, 'bad', None, ''),
            ('worked 12 min', 'the limit of its run is not known', None, '', None, ''),
            ('12 min so far', 'the limit of its run is not known; as the engine last saved it', None, '', None, ''),
            ('worked 12 min', 'limit 30 min', None, '', None, '')])

    def test_the_rail_groups_hold_every_task_once_in_the_order_of_urgency(self):
        self.assertEqual(self.out['rail'], [
            ['asks', 'Asks you', ['r1', 'w3', 'h2']], ['failed', 'Failed', ['f1']], ['held', 'Held', ['h1']],
            ['running', 'Running', ['r2', 'w1']], ['merging', 'Merging', ['m1']], ['sealing', 'Hidden tests are being written', ['s1']],
            ['reading', 'Being read', ['e1']], ['turn', 'Waiting their turn', ['b1', 'u1', 'y1', 'v1']], ['merged', 'Merged', ['d2', 'd4', 'd1', 'd3']],
            ['ended', 'Returned or cancelled', ['x1', 'c1']], ['other', 'Other states', ['w2', 'z1']]])
        ids = [i for _, _, group in self.out['rail'] for i in group]
        self.assertEqual(sorted(ids), sorted(k[0] for k in self.out['railKinds']))
        self.assertEqual(len(ids), self.out['railCounts']['total'])
        self.assertEqual(self.out['railEmpty'], [])

    def test_the_rail_and_the_five_numbers_agree_about_every_task(self):
        same = {'merged': 'merged', 'failed': 'failed', 'turn': 'waiting', 'running': 'work', 'merging': 'work', 'sealing': 'work', 'reading': 'work',
                'held': 'held', 'ended': 'ended', 'other': 'other'}
        for task, group, kind in self.out['railKinds']:
            if group != 'asks':
                self.assertEqual(same[group], kind, task)
        c = self.out['railCounts']
        groups = {g[0]: len(g[2]) for g in self.out['rail']}
        kinds = [k for _, _, k in self.out['railKinds']]
        self.assertEqual(c['merged'], groups['merged'])
        self.assertEqual(c['work'], kinds.count('work'))
        self.assertEqual(c['waiting'], kinds.count('waiting'))
        for kind in ('merged', 'failed', 'held', 'work', 'waiting', 'ended', 'other'):
            self.assertEqual(c[kind], kinds.count(kind), kind)

    def test_folds_start_with_merged_and_ended_folded_and_then_keep_the_persons_choice(self):
        o = self.out['open']
        self.assertEqual(o['first'], [True, True, True, False, False, True])
        self.assertEqual(o['stored'], [True, False, True])
        self.assertEqual(o['filtering'], [True, True])
        self.assertEqual(o['revealed'], [False, True])
        self.assertFalse(o['junk'])
        self.assertTrue(o['noStore'])
        self.assertEqual(self.out['toggled'], [{'turn': True, 'merged': False}, {'turn': False}, {'running': True}, {'turn': True}])

    def test_the_filter_shows_matches_and_n_of_m_and_leaves_out_groups_with_none(self):
        unfiltered, d, none = self.out['filtered']
        self.assertTrue(all(shown == total for _, shown, total in unfiltered))
        self.assertEqual(d, [['asks', ['w3'], 3], ['running', ['w1'], 2], ['other', ['w2', 'z1'], 2]])
        self.assertEqual(none, [])

    def test_tasks_are_grouped_by_what_they_need(self):
        self.assertEqual(self.out['groups'], [['asks', ['A']], ['work', ['G']], ['turn', ['B', 'C', 'D', 'H']], ['stopped', ['F', 'I']],
                                              ['end', ['E']]])

    def test_chains_of_waits_follow_blocks_to_their_ends(self):
        self.assertEqual(self.out['waitsOn'], {'A': [], 'B': ['A'], 'C': ['A'], 'D': ['B', 'H'], 'E': [], 'F': [], 'G': [], 'H': ['G'], 'I': []})
        self.assertEqual(sorted(self.out['behind']['A']), ['B', 'C', 'D'])
        self.assertEqual(sorted(self.out['behind']['G']), ['D', 'H'])
        self.assertEqual(self.out['behind']['D'], [])
        self.assertEqual(self.out['ends']['D'], ['A', 'G'])
        self.assertEqual(self.out['ends']['C'], ['A'])
        self.assertEqual(self.out['ends']['A'], [])
        self.assertEqual(self.out['chain'], {'total': 4, 'ends': [{'id': 'A', 'count': 3}, {'id': 'G', 'count': 2}]})

    def test_a_loop_of_waits_ends_nowhere_and_nothing_waits_in_an_empty_queue(self):
        self.assertEqual(self.out['loop'], {'total': 2, 'ends': []})
        self.assertEqual(self.out['empty'], {'total': 0, 'ends': []})

    def test_the_tasks_a_reason_names(self):
        self.assertEqual(self.out['waits'], {'names': ['T-7', 'T-3'], 'plain': ['all 2 places are taken']})

    def test_costs_sum_only_what_is_known(self):
        self.assertEqual(self.out['costs'], [None, 'at least $0.40 (no price for a model)', '$1.50', '$1.25',
                                             'at least $2.50 (2 of 3 runs not wholly priced)', 'not known (2 of 2 runs not wholly priced)'])

    def test_the_commands_of_an_ask(self):
        self.assertEqual(self.out['commands'], [['pangoloop queue answer task-T-1-r1:a-1 --by person --text "..."'],
                                                ['pangoloop queue answer task-T-1-r1:a-2 --text "..."'],
                                                ['pangoloop queue rule T-1 --retry', 'pangoloop resume r1']])
        self.assertEqual(self.out['titles'], ['Asks you', 'Asks the coordinator', 'Failed: needs a judgement', 'Asks: something-new'])

    def test_the_last_hour_has_state_changes_and_notes_of_people_newest_first(self):
        self.assertEqual(self.out['feed'], ['2026-03-10T14:50:00Z', '2026-03-10T14:20:00Z'])

    def test_stages_to_come(self):
        self.assertEqual(self.out['upcoming'], [['seal', 'run', 'merge'], ['merge'], [], []])

    def test_places_on_one_axis(self):
        self.assertEqual(self.out['lanes'], [['read 1', ['10:00', '10:06'], 0], ['read 2', ['10:02'], 0], ['run slot 0', ['r-a'], 0],
                                             ['run slot 2', ['r-b'], 1], ['run (no slot) 1', ['r-c'], 0], ['merge', ['m'], 0]])


class TheServer(unittest.TestCase):
    def serve(self, queue=None):
        from pangoloop import view
        home = support.temp_dir(self)
        support.make_run(home, 'older-run')
        support.make_run(home, 'named-run')
        project = support.temp_dir(self)
        saved = (view.RUNS, view.NOTIFY, view.Server.default)
        view.RUNS, view.NOTIFY, view.Server.default = home, False, None
        self.addCleanup(lambda: (setattr(view, 'RUNS', saved[0]), setattr(view, 'NOTIFY', saved[1]), setattr(view.Server, 'default', saved[2])))
        patches = [mock.patch.dict(os.environ, {'PANGOLOOP_PROJECT': project})]
        if queue is not None:
            patches.append(mock.patch.object(view, 'has_queue', lambda: queue))
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        server = view.Server(('127.0.0.1', 0), view.Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f'http://127.0.0.1:{server.server_address[1]}'

    @staticmethod
    def get(url):
        with urllib.request.urlopen(url) as answer:
            return answer.read().decode()

    @staticmethod
    def start_of(page):
        run = json.loads(re.search(r'let RUN = (.*?);', page).group(1))
        start = json.loads(re.search(r'const START = (.*?);', page).group(1))
        return run, start

    def test_without_a_queue_the_page_is_todays_run_view(self):
        from pangoloop import view
        base = self.serve()
        self.assertFalse(view.has_queue())
        run, start = self.start_of(self.get(base + '/'))
        self.assertEqual(start, {'named': False, 'queue': False})
        self.assertEqual(run, view.default_run())
        self.assertIn(run, ('older-run', 'named-run'))
        self.assertEqual(json.loads(self.get(base + '/api/queue')), {'queue': None})

    def test_the_old_address_names_a_run(self):
        base = self.serve()
        run, start = self.start_of(self.get(base + '/?run=named-run'))
        self.assertEqual((run, start), ('named-run', {'named': True, 'queue': False}))

    def test_with_a_queue_the_page_starts_on_the_queue_and_still_honours_a_named_run(self):
        base = self.serve(queue=True)
        run, start = self.start_of(self.get(base + '/'))
        self.assertEqual((run, start), ('', {'named': False, 'queue': True}))
        run, start = self.start_of(self.get(base + '/?run=named-run'))
        self.assertEqual((run, start), ('named-run', {'named': True, 'queue': True}))

    def test_a_removed_runs_folder_answers_404(self):
        base = self.serve(queue=True)
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self.get(base + '/api/run/task-gone-r1')
        caught.exception.close()
        self.assertEqual(caught.exception.code, 404)


@unittest.skipUnless(NODE, 'node is not installed')
class HeldWord(unittest.TestCase):
    def test_the_word_of_a_held_task_is_short_and_has_no_reason(self):
        """The page's own function qStateWord, cut out of the script and run under node (no browser): December 5, 2026. The reason of a hold is not in
        the word (it is a line of the rail row, below)."""
        line = '\n'.join(next(l for l in page_script().splitlines() if l.startswith(f'function {name}(')) for name in ('qRechecked', 'qStateWord'))
        code = line + """
console.log(JSON.stringify([qStateWord({state: 'held', held_from: 'running', held_reason: 'waits for the new key <b>'}),
  qStateWord({state: 'held', held_from: 'running'}), qStateWord({state: 'running', held_reason: 'stale'}),
  qStateWord({state: 'verified', outcome: 'missed'}), qStateWord({state: 'verified', outcome: 'met'}), qStateWord({state: 'verified'}),
  qStateWord({state: 'done', outcome: 'missed'})]));"""
        done = subprocess.run([NODE, '-e', code], capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        words = json.loads(done.stdout)
        print('HELD WORDS:', words)
        self.assertEqual(words, ['held (was running)', 'held (was running)', 'running', 'verified (missed)', 'verified', 'verified', 'done'])   # a short word: the reason is a line of its own in the rail row

    def test_an_accepted_missed_experiment_keeps_the_amber_mark_and_has_a_word_and_a_line(self):
        """`queue rule --accept-missed` (December 5, 2026): the outcome stays missed, so the mark stays the held task's; the word and one line say the owner accepted it."""
        line = '\n'.join(next(l for l in page_script().splitlines() if l.startswith(f'function {name}(')) for name in ('qRechecked', 'qStateWord', 'qWordKind', 'qAcceptedMissed'))
        code = line + """
const a = {state: 'verified', outcome: 'missed', accepted_missed: {by: 'owner', reason: 'it is faster <b>'}};
console.log(JSON.stringify([qStateWord(a), qWordKind(a), qAcceptedMissed(a), qAcceptedMissed({state: 'verified', outcome: 'missed'}), qStateWord({state: 'verified', outcome: 'missed'})]));"""
        done = subprocess.run([NODE, '-e', code], capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        found = json.loads(done.stdout)
        print('ACCEPTED MISSED PAGE:', found)
        self.assertEqual(found, ['verified (missed, accepted)', 'held', 'outcome missed; the whole result accepted by owner: it is faster <b>', '', 'verified (missed)'])


@unittest.skipUnless(NODE, 'node is not installed')
class MissedAndRechecked(unittest.TestCase):
    def test_a_missed_experiment_has_the_mark_and_colour_of_a_held_task_and_a_rechecked_one_stays_green_with_its_word(self):
        """qWordKind, qMarkKind and qStateWord, cut out of the script and run under node: the class and the mark of the task are those of `held`
        (the amber one the page already has for a state that needs a person's look) for `verified (missed)`, and `verified (rechecked)` keeps
        `verified`. December 5, 2026."""
        text = page_script()
        lines = [next(l for l in text.splitlines() if l.startswith(f'function {name}(')) for name in ('qWordKind', 'qRechecked', 'qStateWord', 'qMarkKind')]
        code = 'const qHasRequest = () => false;\n' + '\n'.join(lines) + """
const tasks = [{state: 'verified', outcome: 'missed'}, {state: 'verified', outcome: 'met'}, {state: 'verified'},
  {state: 'verified', rechecked: [{result: 'passed'}]}, {state: 'verified', rechecked: [{result: 'failed'}]}, {state: 'failed', rechecked: [{result: 'failed'}]},
  {state: 'held', held_from: 'running'}];
console.log(JSON.stringify(tasks.map(t => [qWordKind(t), qMarkKind(t), qStateWord(t)])));"""
        done = subprocess.run([NODE, '-e', code], capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        found = json.loads(done.stdout)
        print('WORDS:', found)
        self.assertEqual(found, [['held', 'held', 'verified (missed)'], ['verified', 'verified', 'verified'], ['verified', 'verified', 'verified'],
                                 ['verified', 'verified', 'verified (rechecked)'], ['verified', 'verified', 'verified'], ['failed', 'failed', 'failed'],
                                 ['held', 'held', 'held (was running)']])
        for place in ("<span class=\"qw-${slug(qWordKind(t))}\">${qEsc(qStateWord(t))}</span>",):
            self.assertGreaterEqual(text.count(place), 3, 'the rail row, the list row and the header all use the class of the word')
        self.assertNotIn('qw-${slug(t.state)}">${qEsc(qStateWord(t))}', text)


@unittest.skipUnless(NODE, 'node is not installed')
class VerifiedBy(unittest.TestCase):
    def test_the_task_detail_names_the_run_that_verified_the_result_and_the_first_run_as_it_ended(self):
        """qVerifiedBy, cut out of the script and run under node: a line of the existing result card, no component. December 5, 2026."""
        text = page_script()
        line = next(l for l in text.splitlines() if l.startswith('function qVerifiedBy('))
        code = line + """
console.log(JSON.stringify([qVerifiedBy({verified_by: 'final-a-r1-1', first_run: 'task-a-r1'}), qVerifiedBy({verified_by: 'task-a-r1', first_run: 'task-a-r1'}),
  qVerifiedBy({}), qVerifiedBy({verified_by: null, first_run: null})]));"""
        done = subprocess.run([NODE, '-e', code], capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        found = json.loads(done.stdout)
        print('VERIFIED BY:', found[0])
        self.assertEqual(found, ['verified by final-a-r1-1; the first run task-a-r1 ended not verified', '', '', ''])
        self.assertIn('${qVerifiedBy(t) ? `<div class="qdd">${qEsc(qVerifiedBy(t))}</div>` : \'\'}', text, 'the result card shows it, escaped')


@unittest.skipUnless(NODE, 'node is not installed')
class HeldTypeWord(unittest.TestCase):
    def test_the_queue_state_word_names_the_held_types_and_nothing_else_changes(self):
        """qQueueState, cut out of the script and run under node: a held type (`queue hold --type`) is the one place of the page that shows queue-wide state
        besides pause and drain; it adds a word to the state line and no component. December 5, 2026."""
        text = page_script()
        start = text.index('function qQueueState(')
        code = text[start:text.index('\n}\n', start) + 3] + """
const run = {dispatcher: {running: true}};
console.log(JSON.stringify([qQueueState(run), qQueueState(Object.assign({held_types: []}, run)),
  qQueueState(Object.assign({held_types: [{type: 'experiment'}]}, run)), qQueueState(Object.assign({held_types: [{type: 'code'}, {type: 'experiment'}]}, run)),
  qQueueState(Object.assign({paused: true, held_types: [{type: 'code'}]}, run)), qQueueState({dispatcher: {running: false}, held_types: [{type: 'code'}]})]));"""
        done = subprocess.run([NODE, '-e', code], capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        words = json.loads(done.stdout)
        print('QUEUE WORDS:', [w[2] for w in words])
        self.assertEqual([w[2] for w in words], ['working', 'working', 'working, experiment held', 'working, code, experiment held', 'paused', 'not running'])
        self.assertEqual(words[2][0], 'warn')
        self.assertEqual(words[0][0], 'ok')


RAIL_CASES = r"""
const out = {};
const task = (extra) => Object.assign({id: 'a-long-task-id', title: 'Title', state: 'held', held_from: 'ready', since: '2026-03-10T14:00:00Z', stages: {}, waits_for: []}, extra);
const rows = {
  reason: qRailRow(task({held_reason: 'wait for <b> & co'})),
  plain: qRailRow(task({})),
  both: qRailRow(task({held_reason: 'the key is late', waits_for: ['it waits for T-7 (blocked), which it depends on']})),
  running: qRailRow(task({state: 'running', held_from: null, held_reason: 'only marked', hold_at_end: true})),
};
out.rows = rows;
console.log(JSON.stringify(out));
"""


@unittest.skipUnless(NODE, 'node is not installed')
class RailRow(unittest.TestCase):
    """The rail row of a held task: its reason is a line of its own, escaped, before the waits-for line; nothing else shows it (December 5, 2026)."""
    @classmethod
    def setUpClass(cls):
        import tempfile
        script = page_script()
        part = script[script.index('// ---- marks and words'):script.index('// the folds of the rail')]
        stubs = ("const slug = s => String(s == null ? '' : s).replace(/[^A-Za-z0-9]+/g, '-');\n"
                 "const QDOC = {as_of: '2026-03-10T15:00:00Z', asks: []}, qRoute = {view: 'overview'};\n"
                 "function qAsOf(){ return epochOf(QDOC.as_of); }\nfunction qAsksOf(t){ return []; }\nfunction qLink(r){ return routeHash(r); }\n")
        with tempfile.TemporaryDirectory(prefix='pangoloop-test-') as folder:
            path = os.path.join(folder, 'rail.js')
            with open(path, 'w') as handle:
                handle.write(pure_block() + stubs + part + RAIL_CASES)
            done = subprocess.run([NODE, path], capture_output=True, text=True, env=dict(support.clean_environment(), TZ='UTC'))
        if done.returncode:
            raise AssertionError(done.stderr)
        cls.rows = json.loads(done.stdout)['rows']

    def test_the_reason_is_a_line_of_its_own_escaped_and_cut_by_css(self):
        row = self.rows['reason']
        print('\nREASON ROW:', re.search(r'<span class="qwhy qcut".*?</span>', row).group(0))
        self.assertIn('<span class="qwhy qcut" title="held: wait for &lt;b&gt; &amp; co">held: wait for &lt;b&gt; &amp; co</span>', row)
        self.assertNotIn('<b>', row)
        self.assertIn('<span class="qtime"><span class="qw-held">held (was ready)</span>', row, 'the time span holds the short word')
        self.assertNotIn('held (was ready): ', row)
        self.assertIn('<span class="qid" title="a-long-task-id">a-long-task-id</span>', row)

    def test_a_held_task_without_a_reason_has_no_cut_line(self):
        self.assertNotIn('qcut', self.rows['plain'])

    def test_the_reason_comes_before_the_waits_for_line(self):
        row = self.rows['both']
        self.assertIn('qwhy qcut', row)
        self.assertIn('<span class="qwhy">', row, 'the waits-for line is there too')
        print('WAITS LINE:', re.search(r'<span class="qwhy">.*?</span>', row).group(0))
        self.assertLess(row.index('held: the key is late'), row.index('<span class="qwhy">'))

    def test_a_running_task_that_only_carries_the_mark_shows_no_reason(self):
        row = self.rows['running']
        self.assertNotIn('qcut', row)
        self.assertNotIn('only marked', row)

    def test_the_css_rules_of_the_row(self):
        from pangoloop import view
        page = view.PAGE
        for rule in ('.qrow{display:grid;grid-template-columns:20px minmax(10ch,1fr) minmax(0,max-content);',
                     '.qrow .qid{grid-area:id;font:700 13px var(--mono);min-width:0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}',
                     'min-width:0;max-width:100%;overflow:hidden;text-overflow:ellipsis}',
                     '.qwhy.qcut{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}'):
            self.assertIn(rule, page, rule)
        qid = re.search(r'\.qrow \.qid\{[^}]*\}', page).group(0)
        self.assertNotIn('overflow-wrap:anywhere', qid)
        qtime = re.search(r'\.qrow \.qtime\{[^}]*\}', page).group(0)
        self.assertIn('min-width:0;max-width:100%;overflow:hidden;text-overflow:ellipsis', qtime)


if __name__ == '__main__':
    unittest.main()
