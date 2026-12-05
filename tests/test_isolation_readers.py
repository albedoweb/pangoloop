"""The isolation canary's list of routes holds the readers' models too (December 5, 2026). A model named only in `[readers]` ran with no row of its
own in `doctor --live`, no entry in the record, and no part in the gate or in the queue's own canary. Now `isolation.routes_of` adds each reader
model that no route names (deduplicated by the stripped `model@provider` name), with the category `reader <name>` and the readers' own toolsets
(`preflight.TOOLSETS`). With no `[readers]` table the configuration has none (`{}`), so nothing is added. Stand-ins only: no model session."""
import os
import time
import unittest
from unittest import mock

import support
from pangoloop import config, doctor, isolation, preflight
from pangoloop.runners import get_runner
from test_isolation_gate import SENTENCE, required, write_results
from test_isolation_stages import inside
from test_queue import QScene

MODEL = 'reader-model@anthropic'   # the claude-code preset writes Claude Code aliases, whose provider is `anthropic`


class Cfg:
    def __init__(self, readers, runner='hermes'):
        self.readers, self.runner = readers, runner

    def routes_table(self):
        return {'review': ['b', 'p'], 'deep': ('c', 'p ')}, ('a', 'p')


class Listing(unittest.TestCase):
    def test_a_reader_model_outside_the_routes_is_listed_once_with_its_category_and_one_that_is_a_route_is_not(self):
        found = isolation.routes_of(Cfg({'quick': ('r', 'p', None), 'same-as-a-route': ('b', ' p', None), 'twice': ('r', 'p', None), 'other': ('s', 'p', None)}))
        self.assertEqual([('@'.join(route), category) for route, category in found],
                         [('a@p', 'default'), ('b@p', 'review'), ('c@p', 'deep'), ('r@p', 'reader quick'), ('s@p', 'reader other')])

    def test_no_readers_table_adds_nothing_and_a_runner_of_its_own_is_left_out(self):
        self.assertEqual(len(isolation.routes_of(Cfg({}))), 3)
        self.assertEqual(len(isolation.routes_of(Cfg(None))), 3)
        found = isolation.routes_of(Cfg({'own': ('r', 'p', 'claude-code'), 'same': ('s', 'p', 'hermes')}, runner='hermes'))
        self.assertEqual([category for _, category in found][3:], ['reader same'], 'a reader with another runner would be proven by the wrong one')

    def test_the_readers_get_the_readers_toolsets(self):
        class C:
            toolsets = 'file,terminal'
        self.assertEqual(isolation.toolsets_for(C, 'reader quick'), isolation.toolsets_for(C, 'default'))   # the tool sets of the default category (December 5, 2026)
        self.assertNotEqual(isolation.toolsets_for(C, 'reader quick'), preflight.TOOLSETS)
        self.assertEqual(isolation.toolsets_for(C, 'default'), 'file,terminal')

    def test_the_configuration_has_no_readers_when_the_table_is_absent(self):
        home = support.temp_dir(self)
        with open(os.path.join(home, 'pangoloop.toml'), 'w') as handle:
            handle.write('[runner]\nname = "hermes"\n')
        self.assertEqual(config.load({}, home).readers, {})


class InAProject(unittest.TestCase):
    def scene(self, mode='required'):
        s = QScene(self, toml=required(mode))
        path = os.path.join(s.folder, 'pangoloop.toml')   # the preset's readers are `quick = "haiku"` and `careful = "opus"`, both models of routes
        with open(path) as handle:
            text = handle.read()
        assert 'quick = "haiku"' in text
        with open(path, 'w') as handle:
            handle.write(text.replace('quick = "haiku"', 'quick = "reader-model"'))
        return s

    def test_the_gate_names_a_reader_model_that_has_no_proof_and_a_second_row_is_not_made_for_a_route_model(self):
        s = self.scene()
        with mock.patch.dict(os.environ, {'PANGOLOOP_SEALED': s.store}):
            cfg = config.load(dict(s.env), s.folder)
            runner = get_runner(cfg.runner, cfg.settings())
            states = isolation.route_states(cfg, s.folder, runner)
            names = [state['route'] for state in states]
            self.assertEqual(names.count(MODEL), 1, names)
            self.assertEqual(next(state['category'] for state in states if state['route'] == MODEL), 'reader quick')
            self.assertEqual(len(names), len(set(names)), 'no model twice')
            self.assertNotIn('reader careful', [state['category'] for state in states], 'opus is a route already: no second row')
            # every route proven, the reader's model not: the start is held and the sentence names it
            digest = isolation.settings_digest(cfg.isolation, isolation.store_of(cfg, s.folder))
            for state in states:
                if state['route'] != MODEL:
                    isolation.record_entry(s.folder, {'verdict': 'PASS', 'read': 'PASS', 'write': 'skipped', 'detail': 'refused', 'tools': ['Bash'],
                                                      'at': time.time(), 'settings': digest, 'identity': runner.identity(), 'route': state['key'],
                                                      'runner': runner.name})
            found, refused = isolation.start_gate(cfg, s.folder, 'sealed run k -- true')
            print('\nGATE SENTENCE:', found)
            self.assertTrue(refused)
            self.assertEqual(len(found), 1, found)
            self.assertIn(f'{SENTENCE} {MODEL}', found[0])
            # a proof for it opens the gate
            write_results(s, 'PASS', 'the read of a file in a denied folder was refused')
            self.assertEqual(isolation.start_gate(cfg, s.folder, 'sealed run k -- true'), ([], False))

    def test_doctor_live_has_a_row_and_an_entry_for_the_reader_model_and_runs_it_with_the_readers_toolsets(self):
        s = self.scene()
        calls = []

        def fake(runner, route, toolsets, root, store, settings, **kw):
            calls.append((route, toolsets))
            return {'verdict': 'PASS', 'read': 'PASS', 'write': 'skipped', 'detail': 'refused', 'tools': ['Bash'], 'at': time.time(),
                    'settings': isolation.settings_digest(settings, store), 'identity': runner.identity(), 'runner': runner.name,
                    'route': isolation.route_key(runner.name, route)}

        with mock.patch.dict(os.environ, {'PANGOLOOP_SEALED': s.store}), mock.patch.object(isolation, 'check_route', side_effect=fake):
            cfg = config.load(dict(s.env), s.folder)
            rows = [row['check'] for row in doctor.isolation_checks(cfg, s.folder, True)]
            print('DOCTOR ROWS:', rows)
            self.assertIn(f'isolation {MODEL}', rows)
            self.assertEqual(rows.count('isolation opus@anthropic'), 1, 'a reader that is a route gets no second row')
            self.assertEqual(len(rows), len(set(rows)))
            self.assertEqual(dict((route[0] + '@' + route[1], toolsets) for route, toolsets in calls)[MODEL], 'file,terminal')
            record = isolation.read_record(s.folder)['routes']
            self.assertTrue([key for key in record if MODEL in key], list(record))

    def test_the_queues_own_canary_runs_the_reader_model_under_required(self):
        s = self.scene()
        calls = []

        def fake(runner, route, toolsets, root, store, settings, **kw):
            calls.append((route, toolsets))
            raise RuntimeError('stop here')   # the queue records it as INCONCLUSIVE; only the call matters

        with inside(s) as queue:
            queue.canary = fake
            queue.isolation_tick(check=True)
            queue.wait_isolation()
        self.assertIn((('reader-model', 'anthropic'), 'file,terminal'), calls)


if __name__ == '__main__':
    unittest.main()
