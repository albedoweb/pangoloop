"""A table header in the middle of a table takes every key that follows it (TOML): the refusal of the unknown key says so (December 5, 2026). One helper,
`config.swallow_hint`, for `[limits.by_type]`, other sub-tables of `[limits]`, `[isolation]`, `[tasks]`, `[queue]` and `[runner.hermes]` or `[runner.claude_code]`."""
import os
import unittest

import support
from pangoloop import config


class Swallowed(unittest.TestCase):
    def setUp(self):
        self.home = support.temp_dir(self)

    def refused(self, text):
        with open(os.path.join(self.home, 'pangoloop.toml'), 'w') as handle:
            handle.write(text)
        with self.assertRaises(SystemExit) as caught:
            config.load({}, self.home)
        return str(caught.exception.code if caught.exception.code is not None else caught.exception)

    def test_limits_by_type_takes_the_keys_after_it_the_sentence_of_the_report(self):
        text = self.refused('[limits]\nnode_limit_seconds = 900\n[limits.by_type]\nmax_turns = 200\n')
        print('LIMITS:', text)
        self.assertIn("[limits.by_type] 'max_turns' is not a task type; the known types are code, experiment; `max_turns` is a key of [limits]: "
                      'in TOML every line after the header `[limits.by_type]` belongs to that table, so move the header below the last key of [limits]', text)

    def test_a_task_type_alone_gets_no_hint_and_several_keys_are_all_named(self):
        self.assertNotIn('is a key of', self.refused('[limits.by_type]\nexperimen = 100\n'))
        text = self.refused('[limits.by_type]\nexperimen = 100\nmax_turns = 200\nmax_parallel = 2\n')
        self.assertIn('`max_turns`, `max_parallel` are keys of [limits]', text)

    def test_another_sub_table_of_limits_isolation_tasks_queue_and_the_runners(self):
        for toml, parent, key in (('[limits.extra]\nmax_turns = 200\n', 'limits', 'max_turns'),
                                  ('[isolation.extra]\nmode = "off"\n', 'isolation', 'mode'),
                                  ('[tasks.extra]\nchecks = ["true"]\n', 'tasks', 'checks'),
                                  ('[queue.extra]\nmax_running = 2\n', 'queue', 'max_running')):
            text = self.refused(toml)
            print(parent.upper() + ':', text[-190:])
            self.assertIn(f'`{key}` is a key of [{parent}]: in TOML every line after the header `[{parent}.extra]` belongs to that table', text, parent)
        for table in ('hermes', 'claude_code'):
            text = self.refused(f'[runner.{table}]\nname = "hermes"\n')
            print('RUNNER:', text)
            self.assertIn(f'[runner.{table}] has the key `name`; `name` is a key of [runner]: in TOML every line after the header `[runner.{table}]`', text)

    def test_a_good_configuration_and_a_plain_unknown_key_are_unchanged(self):
        with open(os.path.join(self.home, 'pangoloop.toml'), 'w') as handle:
            handle.write('[limits]\nmax_turns = 50\n[limits.by_type]\ncode = 3600\n')
        self.assertEqual(config.load({}, self.home).limits_by_type, {'code': 3600})
        self.assertNotIn('is a key of', self.refused('[limits]\nmax_turn = 50\n'))
