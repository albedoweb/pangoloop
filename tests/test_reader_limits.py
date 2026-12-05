"""A reader's session has a time limit and runs inside the isolation a worker gets (December 5, 2026). `[limits] reader_seconds` (default 1800) is
passed to the runner as the session's timeout; a reader stopped at it says so in the words of the node limit and counts as a reader that did not
answer (exit 124, `bad`: the queue reads it again once and then goes on, as for a reader whose session failed). `[isolation] mode` other than `off`
gives a reader's session the policy of a worker of the default category (the sealed store is always closed to reading); `off` passes none."""
import os
import tempfile
import unittest
from unittest import mock

import support
from pangoloop import config, isolation, preflight
from pangoloop.runners import RunResult

CARD = '---\nid: x\n---\n\n## Goal\nA card.\n'


class Stub:
    name = 'stub'
    confines = True

    def __init__(self, stop=()):
        self.calls, self.stop = [], set(stop)

    def run(self, session, model, provider, prompt, cwd, toolsets, max_turns, folder, timeout=None, policy=None):
        self.calls.append(dict(model=model, timeout=timeout, policy=policy, folder=folder))
        os.makedirs(folder, exist_ok=True)
        if model in self.stop:
            result = RunResult(124, 'COUNT: 0\n', model)
            result.stopped_by = 'timeout'
            return result
        return RunResult(0, 'COUNT: 0\n', model)


class Limit(unittest.TestCase):
    def setUp(self):
        self.home = support.temp_dir(self)
        self.card = os.path.join(self.home, 'card.md')
        with open(self.card, 'w') as handle:
            handle.write(CARD)

    def project(self, toml):
        folder = os.path.join(self.home, 'proj')
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, 'pangoloop.toml'), 'w') as handle:
            handle.write(toml)
        return folder, config.load({}, folder)

    def run_readers(self, toml, stub):
        folder, cfg = self.project(toml)
        store = os.path.join(self.home, 'store')
        with mock.patch.object(preflight.config, 'load', return_value=cfg), mock.patch.dict(os.environ, {'PANGOLOOP_SEALED': store}), \
                mock.patch.object(preflight.project, 'find', return_value=folder):
            return preflight.preflight(self.card, [], os.path.join(self.home, 'out'), runner=stub, table={'quick': ('m1', 'p', None), 'slow': ('m2', 'p', None)}), store

    def test_the_default_is_1800_and_every_reader_gets_it_as_its_timeout(self):
        stub = Stub()
        self.run_readers('', stub)
        print('\nTIMEOUTS:', [call['timeout'] for call in stub.calls])
        self.assertEqual([call['timeout'] for call in stub.calls], [1800, 1800])

    def test_a_reader_stopped_at_the_limit_says_so_and_does_not_count_as_an_answer(self):
        stub = Stub(stop={'m2'})
        done, _ = self.run_readers('[limits]\nreader_seconds = 7\n', stub)
        by = {item['label']: item for item in done['readers']}
        print('STOPPED:', by['slow']['stopped'])
        self.assertEqual([call['timeout'] for call in stub.calls], [7, 7])
        self.assertEqual(by['slow']['stopped'], 'the reader slow was stopped at the time limit of 7 s ([limits] reader_seconds)')
        self.assertIsNone(by['quick']['stopped'])
        self.assertEqual(by['slow']['exit'], 124)
        with open(done['summary']) as handle:
            text = handle.read()
        self.assertIn('slow: model m2 (p)', text)
        self.assertIn('; the reader slow was stopped at the time limit of 7 s ([limits] reader_seconds)', text)

    def test_bad_values_are_configuration_errors_like_the_other_limits(self):
        for value in ('0', '-5', '"x"'):
            with self.assertRaises(SystemExit) as caught:
                self.project(f'[limits]\nreader_seconds = {value}\n')
            print('REFUSED:', str(caught.exception).split(': ', 1)[-1])
            self.assertIn('limits.reader_seconds (from file', str(caught.exception))
        with self.assertRaises(SystemExit) as caught:
            self.project('[limits]\nreader_seconds = 0\n')
        self.assertIn('0 is less than 1', str(caught.exception))
        with self.assertRaises(SystemExit) as caught:
            self.project('[limits]\nreader_seconds = "x"\n')
        self.assertIn("'x' is not a number", str(caught.exception))
        self.assertIn('limits.reader_seconds', config.load({}, self.project('')[0]).describe())


class Boundary(Limit):
    def test_a_reader_is_started_with_the_policy_of_a_worker_that_denies_the_store(self):
        for mode in ('warn', 'required'):
            stub = Stub()
            _, store = self.run_readers(f'[isolation]\nmode = "{mode}"\n', stub)
            policies = [call['policy'] for call in stub.calls]
            print(f'POLICY ({mode}):', policies[0].mode, policies[0].deny_read, policies[0].name)
            self.assertTrue(all(policy is not None for policy in policies))
            self.assertEqual(policies[0].mode, mode)
            self.assertEqual(policies[0].deny_read[0], os.path.realpath(store), 'the sealed store is always closed to reading')
            self.assertEqual({policy.name for policy in policies}, {'reader-quick', 'reader-slow'})

    def test_with_isolation_off_no_policy_is_passed(self):
        stub = Stub()
        self.run_readers('[isolation]\nmode = "off"\n', stub)
        self.assertEqual([call['policy'] for call in stub.calls], [None, None])


if __name__ == '__main__':
    unittest.main()
