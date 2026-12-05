"""What `sealed put --replace` keeps (December 5, 2026): the key's earlier run folders (`runs/`) and the replaced files, moved into the key under
`replaced/<time>/`, which no work run is given. Before, a replace removed the whole key folder, and the hidden-test writer's transcripts with it."""
import json
import os
import re
import subprocess
import sys
import unittest
from unittest import mock

import support
from pangoloop import sealed


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w') as handle:
        handle.write(text)


def read(path):
    with open(path) as handle:
        return handle.read()


class Replace(unittest.TestCase):
    def setUp(self):
        self.home = support.temp_dir(self)
        self.addCleanup(self.restore_modes)
        self.store = os.path.join(self.home, 'store')
        self.runs = os.path.join(self.home, 'runs')
        self.repo = os.path.join(self.home, 'work')
        os.makedirs(self.repo)
        subprocess.run(['git', 'init', '-q', '-b', 'main'], cwd=self.repo, check=True)
        write(os.path.join(self.repo, 'app.py'), 'VALUE = 1\n')
        subprocess.run(['git', 'add', '-A'], cwd=self.repo, check=True)
        subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-q', '-m', 'base'], cwd=self.repo, check=True)
        self.env = support.clean_environment(PANGOLOOP_SEALED=self.store, PANGOLOOP_RUNS=self.runs)
        self.env.pop('PANGOLOOP_CONFIG', None)

    def restore_modes(self):
        if os.path.isdir(self.store):
            for name in os.listdir(self.store):
                path = os.path.join(self.store, name)
                if os.path.isdir(path):
                    os.chmod(path, 0o700)

    def cli(self, *args):
        return subprocess.run([sys.executable, '-m', 'pangoloop', *args], capture_output=True, text=True, cwd=self.repo, env=self.env, timeout=60)

    def folder(self, name, files):
        base = os.path.join(self.home, name)
        for path, text in files.items():
            write(os.path.join(base, path), text)
        return base

    def opened(self, key='k'):
        """The key's files as {relative path: text}, all of them, run folders and replaced files too (a test only)."""
        folder = os.path.join(self.store, key)
        os.chmod(folder, 0o700)
        try:
            return {os.path.relpath(os.path.join(here, name), folder): read(os.path.join(here, name))
                    for here, _dirs, names in os.walk(folder) for name in names}
        finally:
            os.chmod(folder, 0o000)

    def two_files_then_two_others(self):
        write(os.path.join(self.runs, 'writer', 'workers', 'w1', 'events.jsonl'), 'the writer transcript\n')
        first = self.folder('first', {'tests/hidden/a.txt': 'old a\n', 'tests/hidden/b.txt': 'old b\n'})
        done = self.cli('sealed', 'put', 'k', first, '--move-run', 'writer')
        self.assertEqual(done.returncode, 0, done.stderr)
        second = self.folder('second', {'tests/hidden/c.txt': 'new c\n', 'tests/hidden/d.txt': 'new d\n'})
        return self.cli('sealed', 'put', 'k', second, '--replace')

    def test_a_replace_keeps_the_run_folder_and_the_old_files_and_says_so(self):
        done = self.two_files_then_two_others()
        self.assertEqual(done.returncode, 0, done.stderr)
        print('\nSENTENCE:', done.stdout.strip())
        match = re.search(r'the 2 replaced files are kept in the key under replaced/(\S+), and its earlier run folders stay', done.stdout)
        self.assertTrue(match, done.stdout)
        stamp = match.group(1)
        found = self.opened()
        self.assertEqual(found['runs/writer/workers/w1/events.jsonl'], 'the writer transcript\n')
        self.assertEqual(found[f'replaced/{stamp}/tests/hidden/a.txt'], 'old a\n')
        self.assertEqual(found[f'replaced/{stamp}/tests/hidden/b.txt'], 'old b\n')
        self.assertEqual(found['tests/hidden/c.txt'], 'new c\n')
        self.assertNotIn('tests/hidden/a.txt', found)
        manifest = sealed.read_manifest(self.store, 'k')
        self.assertEqual(len(manifest['replaced']), 1)
        entry = manifest['replaced'][0]
        self.assertEqual((entry['files'], entry['folder']), (2, f'replaced/{stamp}'))
        self.assertTrue(entry['at'].endswith('Z'))
        self.assertEqual(manifest['files'], 2)
        self.assertEqual(oct(os.stat(os.path.join(self.store, 'k')).st_mode & 0o777), '0o0', 'the key is closed again')

    def test_a_work_run_gets_the_new_files_only_and_the_names_of_the_key_are_the_new_ones(self):
        self.two_files_then_two_others()
        done = self.cli('sealed', 'run', 'k', '--', 'ls tests/hidden; find . -path ./.git -prune -o -type f -print | sort')
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn('c.txt', done.stdout)
        self.assertIn('d.txt', done.stdout)
        for old in ('a.txt', 'b.txt', 'replaced', 'events.jsonl', 'writer'):
            self.assertNotIn(old, done.stdout)
        with mock.patch.dict(os.environ, {'PANGOLOOP_SEALED': self.store}):
            self.assertEqual(sealed.key_files(self.store, 'k'), ['tests/hidden/c.txt', 'tests/hidden/d.txt'])

    def test_a_second_replace_adds_a_second_folder_and_a_file_under_replaced_cannot_be_dropped_alone(self):
        self.two_files_then_two_others()
        third = self.folder('third', {'tests/hidden/e.txt': 'newest e\n'})
        done = self.cli('sealed', 'put', 'k', third, '--replace')
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn('the 2 replaced files are kept', done.stdout)
        found = self.opened()
        stamps = sorted({name.split('/')[1] for name in found if name.startswith('replaced/')})
        self.assertEqual(len(stamps), 2, stamps)
        self.assertEqual(len(sealed.read_manifest(self.store, 'k')['replaced']), 2)
        refused = self.cli('sealed', 'drop', 'k', f'replaced/{stamps[0]}/tests/hidden/a.txt', '--reason', 'x')
        self.assertEqual(refused.returncode, 2)
        self.assertIn('drop the whole key instead', refused.stderr)
        both = self.folder('both', {'replaced/x.txt': 'a\n'})
        self.assertEqual(self.cli('sealed', 'put', 'z', both).returncode, 2)

    def test_dropping_the_whole_key_removes_everything_as_before(self):
        self.two_files_then_two_others()
        done = self.cli('sealed', 'drop', 'k', '--reason', 'finished with it')
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.store, 'k')))


if __name__ == '__main__':
    unittest.main()
