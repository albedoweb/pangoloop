"""A sealed check inside an isolated run (December 3, 2026): an acceptance node whose command is `pangoloop sealed run <key> -- ...`.

The sealed file never lies in a folder of the run (the workspace, the node copies, the run folder, the project), neither before,
during nor after the check; the end of a failing check reaches the repair worker's prompt, the sealed text and the store's path do
not; and the store is the PROJECT's (the one `sealed put` used from the project folder), not one named after the workspace.
The home folder is a temporary one in every test, so the default store (derived from the project's path) is the one tested."""
import json
import os
import subprocess
import sys
import threading
import unittest

import helpers
import support
from test_isolated_runs import Scene

SECRET = 'SEALED_TEXT_7731_DO_NOT_LEAK'
CHECK = f"""# {SECRET}
echo "check begins"
sleep 1
test -f "$1" || {{ echo "MISSING $1: the check needs this file"; exit 1; }}
echo "check passes"
"""


def setUpModule():
    support.quiet_resource_warnings()


class Joined(unittest.TestCase):
    def scene(self, wanted):
        verify = f'`pangoloop sealed run joined -- sh checks/check.sh {wanted}`'
        s = Scene(self, helpers.node_text('a'),
                  helpers.node_text('acc', role='acceptance', deps='a', VERIFY=verify),
                  helpers.node_text('rev', role='review', category='review', deps='acc'))
        s.user_home = os.path.join(s.home, 'user-home')
        os.makedirs(s.user_home)
        s.env = {'HOME': s.user_home, 'PANGOLOOP_SEALED': ''}
        material = os.path.join(s.home, 'material')
        os.makedirs(os.path.join(material, 'checks'))
        with open(os.path.join(material, 'checks', 'check.sh'), 'w') as handle:
            handle.write(CHECK)
        put = subprocess.run([sys.executable, '-m', 'pangoloop', 'sealed', 'put', 'joined', material], cwd=s.repo,
                             env=s.environment('put', **s.env), capture_output=True, text=True, timeout=60)
        self.assertEqual(put.returncode, 0, put.stdout + put.stderr)
        s.store = os.path.join(s.user_home, '.pangoloop')
        return s

    def leaks(self, s):
        """Every file outside the store whose text holds the sealed text, and the commits that hold it."""
        found = []
        for here, folders, files in os.walk(s.home):
            skip = (s.store, os.path.join(s.home, 'material'))   # the store and the person's own copy of the sealed files
            folders[:] = [name for name in folders if name != '.git' and os.path.join(here, name) not in skip]
            for name in files:
                path = os.path.join(here, name)
                if os.path.islink(path):
                    continue
                try:
                    with open(path, errors='replace') as handle:
                        text = handle.read()
                except OSError:
                    continue
                if SECRET in text:
                    found.append(path)
        refs = helpers.vcs(s.repo, 'for-each-ref', '--format=%(refname)').split()
        for ref in refs:
            if subprocess.run(['git', 'grep', '-q', SECRET, ref], cwd=s.repo).returncode == 0:
                found.append(f'commit {ref}')
        return found

    def run_watched(self, s, name):
        """The run, while another thread looks for the sealed text in the folders of the run again and again."""
        seen, stop = [], threading.Event()

        def watch():
            while not stop.is_set():
                seen.extend(self.leaks(s))
                stop.wait(0.05)

        watcher = threading.Thread(target=watch)
        watcher.start()
        try:
            code, output = s.run(name, env=s.env)
        finally:
            stop.set()
            watcher.join()
        return code, output, seen

    def test_a_passing_sealed_check_accepts_the_node_and_the_file_is_in_no_folder_of_the_run(self):
        s = self.scene('a.txt')
        self.assertEqual(self.leaks(s), [])
        code, output, during = self.run_watched(s, 'j1')
        self.assertEqual(code, 0, output)
        self.assertEqual(s.result('j1')['verdict'], 'verified')
        self.assertEqual(during, [], 'the sealed text was seen in a folder of the run while the check ran')
        self.assertEqual(self.leaks(s), [])
        entry = s.state('j1')['acceptance'][-1]
        self.assertIn('check passes', entry['commands'][0]['tail'])
        self.assertEqual(entry['commands'][0]['exit'], 0)

    def test_a_failing_sealed_check_gives_the_repair_worker_its_output_and_nothing_sealed(self):
        s = self.scene('acc-fix1.txt')
        code, output, during = self.run_watched(s, 'j2')
        self.assertEqual(code, 0, output)
        self.assertEqual(s.result('j2')['verdict'], 'verified')
        calls = [json.loads(line) for line in open(os.path.join(s.stub('j2'), 'calls.jsonl'))]
        fix = [call for call in calls if call['node'] == 'acc-fix1']
        self.assertEqual(len(fix), 1, [call['node'] for call in calls])
        prompt = fix[0]['prompt']
        self.assertIn('MISSING acc-fix1.txt: the check needs this file', prompt)
        self.assertNotIn(SECRET, prompt)
        for word in (s.store, os.path.realpath(s.store)):
            self.assertNotIn(word, prompt)
        self.assertEqual(during, [])
        self.assertEqual(self.leaks(s), [])
        self.assertEqual([entry['commands'][0]['exit'] for entry in s.state('j2')['acceptance']], [1, 0])

    def test_the_store_inside_the_workspace_is_the_projects_store_not_one_named_after_the_workspace(self):
        s = self.scene('a.txt')
        stores = os.path.join(s.store, 'sealed')
        self.assertEqual(len(os.listdir(stores)), 1)
        code, output, _ = self.run_watched(s, 'j3')
        self.assertEqual(code, 0, output)
        self.assertEqual(len(os.listdir(stores)), 1, 'a second store was made for another folder: ' + str(os.listdir(stores)))
        self.assertNotIn('there is no key', output)


if __name__ == '__main__':
    unittest.main()
