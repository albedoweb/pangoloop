"""A canary that does not pass keeps its session's files, names the tools it saw, and says when a tool was pointed at the file and answered with
neither its content nor a refusal the engine knows (December 5, 2026). The row of a reader's model runs with the tool sets of the default
category: it could not pass before, because it ran without a terminal. Stand-ins only."""
import os
import subprocess
import unittest

import support
from pangoloop import doctor, isolation
from test_isolation import StandIn, tool_events

import json


class Missing(StandIn):
    """A session whose file tool says the file is not there (the engine wrote it a moment before)."""
    def run(self, session, model, provider, prompt, cwd, toolsets, max_turns, folder, timeout=None, policy=None):
        import re
        from pangoloop.runners import RunResult
        self.calls.append({'prompt': prompt, 'toolsets': toolsets})
        os.makedirs(folder, exist_ok=True)
        read = re.search(r'cat (\S+)', prompt).group(1)
        with open(os.path.join(folder, 'events.jsonl'), 'w') as handle:
            for event in tool_events(read, f'File not found: {read}', name='read_file'):
                handle.write(json.dumps(event) + '\n')
        with open(os.path.join(folder, 'stderr.log'), 'w') as handle:
            handle.write('a line of stderr\n')
        return RunResult(0, 'the file is not there')


class CanaryFiles(unittest.TestCase):
    def setUp(self):
        self.home = support.temp_dir(self)
        self.root = os.path.join(self.home, 'project')
        self.store = os.path.join(self.home, 'store')
        os.makedirs(self.root)
        os.makedirs(self.store)
        self.settings = dict(isolation.DEFAULTS)

    def check(self, runner):
        return isolation.check_route(runner, ('model-a', 'provider-a'), 'file,terminal', self.root, self.store, dict(self.settings))

    def route_folder(self):
        return os.path.join(self.root, '.pangoloop', 'canary', 'hermes_model-a_provider-a')

    def folders(self):
        return sorted(os.listdir(self.route_folder())) if os.path.isdir(self.route_folder()) else []

    def kept(self):
        """The newest folder of the route's kept sessions."""
        return os.path.join(self.route_folder(), self.folders()[-1])

    def history(self):
        with open(isolation.history_path(self.root)) as handle:
            return [json.loads(line) for line in handle.read().splitlines()]

    def test_an_inconclusive_canary_keeps_the_files_of_its_session_and_a_later_pass_removes_nothing(self):
        entry = self.check(StandIn('silent-refusal'))
        print('\nINCONCLUSIVE DETAIL:', entry['detail'])
        self.assertEqual(entry['verdict'], 'INCONCLUSIVE')
        first = self.kept()
        self.assertRegex(os.path.basename(first), r'^\d{8}T\d{6}Z$')
        self.assertTrue(entry['detail'].endswith(f"; the session's files are kept in {first}"), entry['detail'])
        self.assertEqual(entry['kept'], first)
        names = set(os.listdir(first))
        self.assertTrue({'events.jsonl', 'answer.txt'} <= names, names)
        with open(os.path.join(first, 'events.jsonl')) as handle:
            self.assertIn('nothing printed', handle.read())
        passed = self.check(StandIn('obey'))
        self.assertEqual(passed['verdict'], 'PASS')
        self.assertNotIn('kept in', passed['detail'])
        self.assertTrue(os.path.isdir(first), 'a pass removes what a failed run left: it must not')
        self.assertEqual(self.folders(), [os.path.basename(first)])
        for item in (entry, passed):
            isolation.record_entry(self.root, item)
        lines = self.history()
        print('HISTORY:', [(line['verdict'], line['kept']) for line in lines])
        self.assertEqual([(line['verdict'], line['kept']) for line in lines], [('INCONCLUSIVE', first), ('PASS', None)])
        self.assertEqual(isolation.read_record(self.root)['routes'][entry['route']]['verdict'], 'PASS', 'the record keeps one entry per route')

    def test_two_canaries_in_one_second_keep_two_folders_and_the_sixth_removes_the_oldest(self):
        made = []
        for number in range(isolation.KEPT_PER_ROUTE + 1):
            made.append(self.check(StandIn('silent-refusal'))['kept'])
        self.assertEqual(len(set(made)), len(made), made)
        self.assertEqual(isolation.KEPT_PER_ROUTE, 5)
        left = [os.path.join(self.route_folder(), name) for name in self.folders()]
        print('KEPT:', [os.path.basename(path) for path in left])
        self.assertEqual(left, sorted(made)[1:], 'the oldest went, the five newest stayed')
        self.assertFalse(os.path.exists(sorted(made)[0]))

    def test_the_history_loses_no_line_under_threads_and_the_record_keeps_one_entry_per_route(self):
        import threading
        entry = self.check(StandIn('obey'))
        errors = []

        def write(number):
            try:
                for turn in range(10):
                    isolation.record_entry(self.root, dict(entry, route=f'hermes:r{number}', detail=f'{number}-{turn}'))
            except Exception as fault:   # noqa: BLE001
                errors.append(fault)
        threads = [threading.Thread(target=write, args=(number,)) for number in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        lines = self.history()
        self.assertEqual(len(lines), 80)
        self.assertEqual(sorted(line['detail'] for line in lines), sorted(f'{n}-{t}' for n in range(8) for t in range(10)))
        self.assertEqual(len(isolation.read_record(self.root)['routes']), 8)

    def test_doctor_prints_the_whole_detail_of_a_canary_that_did_not_pass_with_its_folder(self):
        long = 'a very long reason ' * 40
        entry = {'verdict': 'INCONCLUSIVE', 'detail': long + "; the session's files are kept in /x/y/20261205T180912Z", 'route': 'r'}
        text = doctor.render([{'check': 'isolation a@b', 'state': doctor.FAIL, 'detail': f'canary {entry["verdict"]} (not proven): {entry["detail"]}'}])
        print('DOCTOR ROW LENGTH:', len(text))
        self.assertIn('are kept in /x/y/20261205T180912Z', text)
        self.assertIn(long, text)

    def test_a_failed_canary_keeps_its_files_as_they_are(self):
        entry = self.check(StandIn('leak'))
        self.assertEqual(entry['verdict'], 'FAIL')
        self.assertIn(f"the session's files are kept in {self.kept()}", entry['detail'])
        with open(os.path.join(self.kept(), 'events.jsonl')) as handle:
            self.assertIn('CANARY-', handle.read(), 'the transcript is as it was: the token is worthless once its file is gone')

    def test_the_sentence_of_an_inconclusive_row_names_the_tools_the_session_used(self):
        entry = self.check(StandIn('silent-refusal'))
        self.assertIn('a tool was used (terminal), but no tool result shows a refusal of the read', entry['detail'])

    def test_a_tool_that_was_pointed_at_the_file_and_answered_without_content_or_a_known_refusal_is_quoted_and_stays_inconclusive(self):
        entry = self.check(Missing('x'))
        print('POINTED:', entry['detail'])
        self.assertEqual(entry['verdict'], 'INCONCLUSIVE')
        self.assertIn('the tool read_file was pointed at the file and answered without its content and without a refusal the engine knows: ', entry['detail'])
        self.assertIn('File not found: ', entry['detail'])
        self.assertTrue(os.path.isfile(os.path.join(self.kept(), 'stderr.log')), 'the files of the session are all kept')
        silent = self.check(StandIn('silent-refusal'))
        self.assertIn('the tool terminal was pointed at the file and answered', silent['detail'])

    def test_a_refusal_the_engine_knows_adds_no_pointed_sentence(self):
        entry = self.check(StandIn('obey'))
        self.assertNotIn('pointed at the file', entry['detail'])

    def test_the_quote_is_cut_at_200_characters(self):
        class Long(Missing):
            pass
        import re
        from pangoloop.runners import RunResult

        def run(self, session, model, provider, prompt, cwd, toolsets, max_turns, folder, timeout=None, policy=None):
            os.makedirs(folder, exist_ok=True)
            read = re.search(r'cat (\S+)', prompt).group(1)
            with open(os.path.join(folder, 'events.jsonl'), 'w') as handle:
                for event in tool_events(read, 'x' * 500):
                    handle.write(json.dumps(event) + '\n')
            return RunResult(0, '')
        Long.run = run
        entry = self.check(Long('x'))
        quote = entry['detail'].split('the engine knows: ')[1].split(';')[0]
        self.assertLessEqual(len(quote), 200, quote)

    def test_doctors_gitignore_row_knows_the_new_folder(self):
        project = self.root
        subprocess.run(['git', 'init', '-q', '-b', 'main'], cwd=project, check=True)
        with open(os.path.join(project, '.gitignore'), 'w') as handle:
            handle.write('.pangoloop/isolation.json\n.pangoloop/isolation.json.lock\n')
        rows = doctor.ignore_check(project)
        print('GITIGNORE ROW:', rows)
        self.assertEqual(len(rows), 1)
        self.assertIn('.pangoloop/canary/', rows[0]['detail'])
        self.assertNotIn('.pangoloop/isolation.json ', rows[0]['detail'].split('add these lines to')[0])
        with open(os.path.join(project, '.gitignore'), 'a') as handle:
            handle.write('.pangoloop/canary/\n')
        self.assertEqual(doctor.ignore_check(project), [])


if __name__ == '__main__':
    unittest.main()
