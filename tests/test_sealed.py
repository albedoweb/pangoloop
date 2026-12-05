"""Sealed checks (`pangoloop sealed`, pangoloop/sealed.py): files the workers must not see, kept in a store outside the project
and added to a throwaway copy of the work only while a command runs. Added December 3, 2026.

Every test points PANGOLOOP_SEALED at a folder of its own; none touches the store under the home folder. A key's folder has
mode 000, which the temporary folder's cleanup cannot delete, so the modes are restored first (the cleanup added last runs
first)."""
import hashlib
import json
import os
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest

import support
from pangoloop import sealed


def git(cwd, *args):
    done = subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@t', *args], cwd=cwd, capture_output=True, text=True)
    assert done.returncode == 0, (args, done.stderr)
    return done.stdout


def write(path, text, mode=None):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w') as handle:
        handle.write(text)
    if mode:
        os.chmod(path, mode)


def read(path):
    with open(path) as handle:
        return handle.read()


def mode_of(path):
    return stat.S_IMODE(os.stat(path).st_mode)


def wait_for(condition, seconds=15.0):
    deadline = time.time() + seconds
    while time.time() < deadline:
        if condition():
            return True
        time.sleep(0.05)
    return False


def gone(pid):
    def check():
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        done = subprocess.run(['ps', '-o', 'stat=', '-p', str(pid)], capture_output=True, text=True).stdout.strip()
        return not done or done.startswith('Z')
    return wait_for(check, 8)


class WorkerAndReading(unittest.TestCase):
    """What a model session may not do (the engine marks it with PANGOLOOP_WORKER), and what a question about a key must not leave
    behind: the default store is under the home folder, which here is an empty temporary one."""

    def setUp(self):
        self.home = support.temp_dir(self)
        self.user = os.path.join(self.home, 'user')
        os.makedirs(self.user)
        self.repo = os.path.join(self.home, 'work')
        os.makedirs(self.repo)
        git(self.repo, 'init', '-q', '-b', 'main')
        write(os.path.join(self.repo, 'app.py'), 'VALUE = 1\n')
        git(self.repo, 'add', '-A')
        git(self.repo, 'commit', '-q', '-m', 'base')
        self.runs = os.path.join(self.home, 'runs')
        self.env = support.clean_environment(PANGOLOOP_RUNS=self.runs, HOME=self.user)
        for name in ('PANGOLOOP_SEALED', 'PANGOLOOP_CONFIG', 'PANGOLOOP_WORKER'):
            self.env.pop(name, None)

    def cli(self, *args, **env):
        return subprocess.run([sys.executable, '-m', 'pangoloop', *args], capture_output=True, text=True, cwd=self.repo,
                              env={**self.env, **env}, timeout=60)

    def files_under_home(self):
        return sorted(os.path.relpath(os.path.join(here, name), self.user) for here, folders, names in os.walk(self.user)
                      for name in folders + names)

    def test_a_worker_is_refused_at_once_by_every_subcommand_and_nothing_is_made(self):
        for args in (('sealed', 'list'), ('sealed', 'list', 'k'), ('sealed', 'list', '--files'), ('sealed', 'list', 'k', '--files', '--json'),
                     ('sealed', 'seen', 'r1'), ('sealed', 'run', 'k', '--', 'true'),
                     ('sealed', 'drop', 'k', '--reason', 'x'), ('sealed', 'drop', 'k', 'f', '--reason', 'x', '--allow-empty'),
                     ('sealed', 'put', 'k', self.repo)):
            done = self.cli(*args, PANGOLOOP_WORKER='01-replay')
            self.assertEqual(done.returncode, 2, (args, done.stdout, done.stderr))
            self.assertIn(sealed.WORKER_REFUSAL, done.stderr)
            self.assertIn('01-replay', done.stderr)
            self.assertEqual(done.stdout, '')
        self.assertEqual(self.files_under_home(), [], 'no store, no folder, no file')

    def test_a_refusal_in_a_transcript_is_what_seen_finds(self):
        write(os.path.join(self.runs, 'r1', 'workers', '01-a', 'events.jsonl'),
              json.dumps({'type': 'tool_result', 'output': f'pangoloop sealed: {sealed.WORKER_REFUSAL}; this is the session'}) + '\n')
        write(os.path.join(self.runs, 'r1', 'workers', '02-b', 'events.jsonl'), json.dumps({'text': 'nothing about it'}) + '\n')
        done = self.cli('sealed', 'seen', 'r1', '--json')
        self.assertEqual(done.returncode, 3, done.stdout + done.stderr)
        found = {worker['worker']: worker['found'] for worker in json.loads(done.stdout)['workers']}
        self.assertTrue(found['01-a'])
        self.assertEqual(found['02-b'], {})

    def test_reading_paths_leave_no_store_and_no_file(self):
        write(os.path.join(self.runs, 'r1', 'workers', '01-a', 'events.jsonl'), '{}\n')
        self.assertEqual(self.cli('sealed', 'list').returncode, 0)
        self.assertIn('no keys', self.cli('sealed', 'list').stdout)
        self.assertEqual(json.loads(self.cli('sealed', 'list', '--json').stdout), [])
        self.assertEqual(self.cli('sealed', 'seen', 'r1').returncode, 0)
        self.assertEqual(self.cli('sealed', 'run', 'absent', '--', 'true').returncode, 2)
        self.assertEqual(self.cli('sealed', 'drop', 'absent', '--reason', 'x').returncode, 2)
        self.assertEqual(self.files_under_home(), [], 'asking about a key made nothing under the home folder')

    def test_a_put_still_makes_the_store(self):
        folder = os.path.join(self.home, 'files')
        write(os.path.join(folder, 'a.txt'), 'a\n')
        done = self.cli('sealed', 'put', 'k', folder)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertTrue(self.files_under_home())
        for here, folders, names in os.walk(self.user):   # a key's folder has mode 000: open it for the cleanup
            for name in folders:
                os.chmod(os.path.join(here, name), 0o700)


class Sealed(unittest.TestCase):
    def setUp(self):
        self.home = support.temp_dir(self)
        self.addCleanup(self.restore_modes)
        self.repo = os.path.join(self.home, 'work')
        self.store = os.path.join(self.home, 'store')
        self.runs = os.path.join(self.home, 'runs')
        os.makedirs(self.repo)
        git(self.repo, 'init', '-q', '-b', 'main')
        write(os.path.join(self.repo, 'app.py'), 'VALUE = 1\n')
        write(os.path.join(self.repo, '.gitignore'), 'ignored/\npkgs/\n')
        git(self.repo, 'add', '-A')
        git(self.repo, 'commit', '-q', '-m', 'base')
        self.base = git(self.repo, 'rev-parse', 'HEAD').strip()
        self.env = support.clean_environment(PANGOLOOP_SEALED=self.store, PANGOLOOP_RUNS=self.runs)
        self.env.pop('PANGOLOOP_CONFIG', None)
        self.children = []
        self.addCleanup(self.stop_children)

    def restore_modes(self):
        if os.path.isdir(self.store):
            for name in os.listdir(self.store):
                path = os.path.join(self.store, name)
                if os.path.isdir(path):
                    os.chmod(path, 0o700)

    def stop_children(self):
        for child in self.children:
            if child.poll() is None:
                child.kill()
                child.wait()

    # ---- helpers

    def cli(self, *args, cwd=None, timeout=60):
        return subprocess.run([sys.executable, '-m', 'pangoloop', *args], capture_output=True, text=True,
                              cwd=cwd or self.repo, env=self.env, timeout=timeout)

    def start(self, *args):
        child = subprocess.Popen([sys.executable, '-m', 'pangoloop', *args], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                 text=True, cwd=self.repo, env=self.env)
        self.children.append(child)
        return child

    def make_folder(self, files, name='hidden'):
        folder = os.path.join(self.home, name)
        for path, text in files.items():
            write(os.path.join(folder, path), text)
        return folder

    def put(self, key='k', files=None, *extra):
        folder = self.make_folder(files or {'tests/hidden_test.txt': 'secret text\n'}, name=f'src-{key}')
        done = self.cli('sealed', 'put', key, folder, *extra)
        self.assertEqual(done.returncode, 0, done.stderr)
        return folder

    def key_folder(self, key='k'):
        return os.path.join(self.store, key)

    def worktrees(self):
        return [line for line in git(self.repo, 'worktree', 'list', '--porcelain').splitlines() if line.startswith('worktree ')]

    def leftovers(self):
        work = os.path.join(self.store, '.work')
        return os.listdir(work) if os.path.isdir(work) else []

    # ---- 1. put then run

    def test_put_then_run_shows_the_file_to_the_command_only(self):
        self.put()
        self.assertEqual(mode_of(self.key_folder()), 0, 'the key is closed after put')
        flag = os.path.join(self.home, 'flag')
        child = self.start('sealed', 'run', 'k', '--', f'cat tests/hidden_test.txt && touch {flag} && sleep 3; exit 7')
        self.assertTrue(wait_for(lambda: os.path.exists(flag)), 'the command saw the sealed file')
        hidden = os.path.join(self.repo, 'tests', 'hidden_test.txt')
        self.assertFalse(os.path.exists(hidden), 'not in the working tree during the command')
        self.assertEqual(git(self.repo, 'status', '--porcelain'), '')
        found = subprocess.run(['grep', '-r', 'secret text', self.repo, '--exclude-dir=.git'], capture_output=True, text=True)
        self.assertEqual(found.stdout, '', 'a search of the project does not find the text')
        self.assertEqual(mode_of(self.key_folder()), 0, 'the key is closed while the command runs')
        out, _ = child.communicate(timeout=30)
        self.assertEqual(child.returncode, 7, out)
        self.assertIn('secret text', out)
        self.assertFalse(os.path.exists(hidden), 'not in the working tree after')
        self.assertEqual(mode_of(self.key_folder()), 0)
        self.assertEqual(self.leftovers(), [])
        self.assertEqual(len(self.worktrees()), 1)

    # ---- 2. the snapshot

    def test_the_copy_holds_the_working_tree_as_it_is(self):
        self.put()
        write(os.path.join(self.repo, 'app.py'), 'VALUE = 2\n')
        write(os.path.join(self.repo, 'fresh.txt'), 'untracked\n')
        write(os.path.join(self.repo, 'ignored', 'x.txt'), 'ignored\n')
        write(os.path.join(self.repo, 'pkgs', 'lib', 'p.txt'), 'package\n')
        write(os.path.join(self.repo, 'pkgs', 'lib', 'run.sh'), '#!/bin/sh\necho hi\n', 0o755)
        before = (git(self.repo, 'status', '--porcelain'), git(self.repo, 'ls-files', '-s'), git(self.repo, 'rev-parse', 'HEAD'))
        probe = ('python3 -c "import os;print(open(\'app.py\').read().strip(), os.path.exists(\'fresh.txt\'), '
                 'os.path.exists(\'ignored/x.txt\'), os.path.exists(\'pkgs/lib/p.txt\'))"')
        plain = self.cli('sealed', 'run', 'k', '--', probe)
        self.assertEqual(plain.returncode, 0, plain.stderr)
        self.assertIn('VALUE = 2 True False False', plain.stdout)
        withed = self.cli('sealed', 'run', 'k', '--with', 'pkgs', '--', probe)
        self.assertIn('VALUE = 2 True False True', withed.stdout)
        after = (git(self.repo, 'status', '--porcelain'), git(self.repo, 'ls-files', '-s'), git(self.repo, 'rev-parse', 'HEAD'))
        self.assertEqual(before, after, 'the real index, the branch and the status are unchanged')
        self.assertEqual(len(self.worktrees()), 1)
        refused = self.cli('sealed', 'run', 'k', '--with', '/nonexistent/folder', '--', 'true')
        self.assertEqual(refused.returncode, 2)

    # ---- 3. --at

    def test_at_a_revision_the_check_fails_where_the_work_passes(self):
        self.put()
        write(os.path.join(self.repo, 'feature.py'), 'DONE = True\n')
        on_base = self.cli('sealed', 'run', 'k', '--at', self.base, '--', 'test -f feature.py')
        self.assertEqual(on_base.returncode, 1, on_base.stdout + on_base.stderr)
        on_work = self.cli('sealed', 'run', 'k', '--', 'test -f feature.py')
        self.assertEqual(on_work.returncode, 0)
        bad = self.cli('sealed', 'run', 'k', '--at', 'no-such-rev', '--', 'true')
        self.assertEqual(bad.returncode, 2)
        self.assertIn('--at', bad.stderr)

    # ---- 4. replacing

    def test_a_sealed_file_replaces_a_file_of_the_work_and_the_output_says_so(self):
        self.put('r', {'app.py': 'VALUE = 99\n'})
        done = self.cli('sealed', 'run', 'r', '--', 'cat app.py')
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn('VALUE = 99', done.stdout)
        notice = [line for line in done.stdout.splitlines() if 'replaced' in line]
        self.assertEqual(len(notice), 1)
        self.assertNotIn('app.py', notice[0])
        with open(os.path.join(self.repo, 'app.py')) as handle:
            self.assertEqual(handle.read(), 'VALUE = 1\n', 'the work itself is unchanged')

    # ---- 5. the tail and the paths

    def test_the_output_is_cut_and_holds_no_path_of_the_store_or_the_copy(self):
        self.put()
        script = 'pwd; echo $PANGOLOOP_SEALED_DIR; ls $PANGOLOOP_SEALED_DIR; seq 1 500'
        cut = self.cli('sealed', 'run', 'k', '--tail', '3', '--', script)
        self.assertEqual(cut.stdout.splitlines(), ['498', '499', '500'])
        full = self.cli('sealed', 'run', 'k', '--tail', '600', '--', script)
        lines = full.stdout.splitlines()
        self.assertEqual(lines[0], '.', 'the copy is shown as .')
        for forbidden in (self.store, os.path.realpath(self.store), '.work'):
            self.assertNotIn(forbidden, full.stdout + full.stderr)
        self.assertEqual(len(lines), 503)

    # ---- 6. signals

    def test_sigterm_leaves_no_copy_and_no_open_key(self):
        self.put()
        flag = os.path.join(self.home, 'pid')
        child = self.start('sealed', 'run', 'k', '--', f'echo $$ > {flag}; exec sleep 60')
        self.assertTrue(wait_for(lambda: os.path.exists(flag) and read(flag).strip()))
        command = int(read(flag))
        self.assertEqual(len(self.worktrees()), 2)
        child.send_signal(signal.SIGTERM)
        child.communicate(timeout=30)
        self.assertEqual(child.returncode, 128 + signal.SIGTERM)
        self.assertTrue(gone(command), 'the command was stopped')
        self.assertEqual(self.leftovers(), [])
        self.assertEqual(len(self.worktrees()), 1)
        self.assertEqual(mode_of(self.key_folder()), 0)

    def test_after_sigkill_the_next_run_sweeps_what_was_left(self):
        self.put()
        self.put('other', {'o.txt': 'o\n'})
        flag = os.path.join(self.home, 'pid')
        child = self.start('sealed', 'run', 'k', '--', f'echo $$ > {flag}; exec sleep 60')
        self.assertTrue(wait_for(lambda: os.path.exists(flag) and read(flag).strip()))
        command = int(read(flag))
        child.kill()
        child.communicate(timeout=30)
        self.assertEqual(len(self.leftovers()), 1, 'a killed run leaves its copy')
        self.assertEqual(len(self.worktrees()), 2)
        os.chmod(self.key_folder(), 0o700)   # as if it had been killed while reading the key
        done = self.cli('sealed', 'run', 'other', '--', 'true')
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.leftovers(), [])
        self.assertEqual(len(self.worktrees()), 1)
        self.assertEqual(mode_of(self.key_folder()), 0, 'the key left open was closed')
        self.assertTrue(gone(command), 'the command the killed run left was stopped')

    def test_a_run_killed_before_it_recorded_its_command_still_leaves_it_to_the_sweep(self):
        self.put()
        self.put('other', {'o.txt': 'o\n'})
        flag = os.path.join(self.home, 'pid')
        self.env['PANGOLOOP_SEALED_TEST_PAUSE'] = '60'   # the run sleeps between starting the command and recording it
        child = self.start('sealed', 'run', 'k', '--', f'echo $$ > {flag}; exec sleep 60')
        self.assertTrue(wait_for(lambda: os.path.exists(flag) and read(flag).strip()))
        command = int(read(flag))
        folder = os.path.join(self.store, '.work', self.leftovers()[0])
        self.assertNotIn('command_pid', json.loads(read(os.path.join(folder, 'owner.json'))), 'the window is open')
        child.kill()
        child.communicate(timeout=30)
        del self.env['PANGOLOOP_SEALED_TEST_PAUSE']
        done = self.cli('sealed', 'run', 'other', '--', 'true')
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.leftovers(), [])
        self.assertEqual(len(self.worktrees()), 1)
        self.assertTrue(gone(command), 'the command nobody recorded was stopped')

    # ---- 7. two at once

    def test_two_runs_of_one_key_at_once(self):
        self.put()
        a, b = os.path.join(self.home, 'a'), os.path.join(self.home, 'b')
        wait = 'for i in $(seq 1 200); do [ -f {other} ] && exit 0; sleep 0.1; done; exit 9'
        first = self.start('sealed', 'run', 'k', '--', f'test -f tests/hidden_test.txt && touch {a} && ' + wait.format(other=b))
        second = self.start('sealed', 'run', 'k', '--', f'test -f tests/hidden_test.txt && touch {b} && ' + wait.format(other=a))
        first.communicate(timeout=60)
        second.communicate(timeout=60)
        self.assertEqual((first.returncode, second.returncode), (0, 0))
        self.assertEqual(self.leftovers(), [])

    # ---- 8. put

    def test_put_moves_a_run_folder_and_refuses_what_it_must(self):
        run = os.path.join(self.runs, 'writer')
        write(os.path.join(run, 'workers', 'w1', 'events.jsonl'), 'secret text\n')
        folder = self.make_folder({'t.txt': 'secret text\n'})
        done = self.cli('sealed', 'put', 'k', folder, '--move-run', 'writer')
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertFalse(os.path.exists(run), 'the run folder was moved')
        self.assertTrue(os.path.exists(os.path.join(folder, 't.txt')), 'the source folder is left as it is')
        self.assertEqual(mode_of(self.key_folder()), 0)
        os.chmod(self.key_folder(), 0o700)
        self.assertTrue(os.path.exists(os.path.join(self.key_folder(), 'runs', 'writer', 'workers', 'w1', 'events.jsonl')))
        os.chmod(self.key_folder(), 0o000)
        again = self.cli('sealed', 'put', 'k', folder)
        self.assertEqual(again.returncode, 2)
        self.assertIn('--replace', again.stderr)
        replaced = self.cli('sealed', 'put', 'k', folder, '--replace')
        self.assertEqual(replaced.returncode, 0, replaced.stderr)
        empty = os.path.join(self.home, 'empty')
        os.makedirs(os.path.join(empty, 'sub'))
        refused = self.cli('sealed', 'put', 'e', empty)
        self.assertEqual(refused.returncode, 2)
        self.assertIn('no files', refused.stderr)
        linked = self.make_folder({'real.txt': 'x\n'}, name='linked')
        os.symlink(os.path.join(linked, 'real.txt'), os.path.join(linked, 'link.txt'))
        refused = self.cli('sealed', 'put', 'l', linked)
        self.assertEqual(refused.returncode, 2)
        self.assertIn('symbolic link', refused.stderr)
        self.assertFalse(os.path.exists(self.key_folder('l')))
        for bad in ('has space', 'a/b', '.hidden', 'x.json'):
            self.assertEqual(self.cli('sealed', 'put', bad, folder).returncode, 2, bad)

    def test_a_live_run_is_not_moved(self):
        write(os.path.join(self.runs, 'live', 'lock.json'), json.dumps({'pid': os.getpid()}))
        folder = self.make_folder({'t.txt': 'x\n'})
        done = self.cli('sealed', 'put', 'k', folder, '--move-run', 'live')
        self.assertEqual(done.returncode, 2)
        self.assertIn('still being run', done.stderr)
        self.assertTrue(os.path.isdir(os.path.join(self.runs, 'live')))
        self.assertFalse(os.path.exists(self.key_folder()))

    def test_paths_that_leave_the_copy_are_refused(self):
        for text in ('../x', '/etc/passwd', 'a/../b', ''):
            with self.assertRaises(sealed.Refused):
                sealed.relative_path(text)
        self.assertEqual(sealed.relative_path('a/b.txt'), 'a/b.txt')

    # ---- 9. drop and list

    def test_drop_a_file_and_a_key_and_list_opens_nothing(self):
        self.put('k', {'one.txt': '1\n', 'two.txt': '2\n'})
        listed = self.cli('sealed', 'list', '--json')
        self.assertEqual(listed.returncode, 0, listed.stderr)
        keys = json.loads(listed.stdout)
        self.assertEqual([(item['key'], item['files'], item['state']) for item in keys], [('k', 2, 'closed')])
        self.assertEqual(mode_of(self.key_folder()), 0, 'list opened nothing')
        self.assertNotIn('one.txt', read(os.path.join(self.store, 'k.json')), 'the manifest names no file')
        self.assertEqual(self.cli('sealed', 'drop', 'k', 'one.txt').returncode, 2, '--reason is required')
        done = self.cli('sealed', 'drop', 'k', 'one.txt', '--reason', 'it was wrong')
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(mode_of(self.key_folder()), 0)
        probe = self.cli('sealed', 'run', 'k', '--', 'ls')
        self.assertIn('two.txt', probe.stdout)
        self.assertNotIn('one.txt', probe.stdout)
        manifest = json.loads(read(os.path.join(self.store, 'k.json')))
        self.assertEqual(manifest['files'], 1)
        self.assertEqual(manifest['dropped'][0]['path'], 'one.txt')
        self.assertEqual(manifest['dropped'][0]['reason'], 'it was wrong')
        self.assertEqual(self.cli('sealed', 'drop', 'k', 'missing.txt', '--reason', 'x').returncode, 2)
        self.assertEqual(self.cli('sealed', 'drop', 'k', 'two.txt', '--reason', 'x').returncode, 2, 'the last file is refused')
        gone_key = self.cli('sealed', 'drop', 'k', '--reason', 'the writer was replaced')
        self.assertEqual(gone_key.returncode, 0, gone_key.stderr)
        self.assertFalse(os.path.exists(self.key_folder()))
        manifest = json.loads(read(os.path.join(self.store, 'k.json')))
        self.assertEqual([entry['reason'] for entry in manifest['dropped']], ['it was wrong', 'the writer was replaced'])
        self.assertEqual(self.cli('sealed', 'run', 'k', '--', 'true').returncode, 2, 'a dropped key cannot be run')
        listed = self.cli('sealed', 'list')
        self.assertIn('gone', listed.stdout)

    def test_list_names_the_files_of_a_key_as_sealed_and_never_their_text(self):
        self.put('k', {'qa/hidden/ready.test.mjs': 'secret one\n', 'top.txt': 'secret two\n'})
        self.put('other', {'z.txt': 'z\n'})
        plain = self.cli('sealed', 'list')
        self.assertNotIn('ready.test.mjs', plain.stdout, 'a plain list names no file and opens nothing')
        by_json = json.loads(self.cli('sealed', 'list', '--json').stdout)
        self.assertEqual({item['key']: item['names'] for item in by_json},
                         {'k': ['qa/hidden/ready.test.mjs', 'top.txt'], 'other': ['z.txt']})
        self.assertEqual(mode_of(self.key_folder()), 0, 'the key is closed again')
        self.assertEqual(mode_of(self.key_folder('other')), 0)
        text = self.cli('sealed', 'list', 'k')
        print('\nLIST KEY:\n' + text.stdout)
        self.assertEqual(text.returncode, 0, text.stderr)
        self.assertIn('    file qa/hidden/ready.test.mjs', text.stdout)
        self.assertIn('    file top.txt', text.stdout)
        self.assertNotIn('z.txt', text.stdout, 'a key argument limits the list to that key')
        self.assertNotIn('secret', text.stdout + text.stderr)
        everything = self.cli('sealed', 'list', '--files')
        self.assertIn('    file z.txt', everything.stdout)
        self.assertIn('    file top.txt', everything.stdout)
        self.assertEqual(json.loads(self.cli('sealed', 'list', 'other', '--json').stdout)[0]['names'], ['z.txt'])
        self.assertEqual(self.cli('sealed', 'list', 'absent').returncode, 2)
        self.assertEqual(mode_of(self.key_folder()), 0)

    def test_a_drop_with_a_name_the_key_does_not_hold_lists_the_names(self):
        self.put('k', {'qa/hidden/ready.test.mjs': 'a\n', 'two.txt': 'b\n'})
        done = self.cli('sealed', 'drop', 'k', 'ready.test.mjs', '--reason', 'x')
        print('\nDROP WRONG NAME:', done.stderr)
        self.assertEqual(done.returncode, 2)
        self.assertIn("no file 'ready.test.mjs'", done.stderr)
        self.assertIn('qa/hidden/ready.test.mjs, two.txt', done.stderr)
        self.assertEqual(json.loads(self.cli('sealed', 'list', '--json').stdout)[0]['files'], 2, 'nothing was removed')

    def test_the_last_file_of_a_key_is_not_dropped_unless_allowed_and_an_empty_key_says_so_when_run(self):
        self.put('k', {'only.txt': 'a\n', 'more.txt': 'b\n'})
        self.assertEqual(self.cli('sealed', 'drop', 'k', 'more.txt', '--reason', 'one of two').returncode, 0)
        refused = self.cli('sealed', 'drop', 'k', 'only.txt', '--reason', 'the last')
        print('\nDROP LAST FILE:', refused.stderr)
        self.assertEqual(refused.returncode, 2)
        self.assertIn('last file of the key k', refused.stderr)
        self.assertIn('run on nothing', refused.stderr)
        self.assertIn('--allow-empty', refused.stderr)
        self.assertIn('task seal <card> --replace --from <folder>', refused.stderr)
        self.assertEqual(json.loads(self.cli('sealed', 'list', '--json').stdout)[0]['names'], ['only.txt'], 'refused, nothing removed')
        allowed = self.cli('sealed', 'drop', 'k', 'only.txt', '--reason', 'on purpose', '--allow-empty')
        self.assertEqual(allowed.returncode, 0, allowed.stderr)
        self.assertEqual(json.loads(self.cli('sealed', 'list', '--json').stdout)[0]['names'], [])
        # the hidden node runs the command on the copy with nothing added; the first line says why
        probe = self.cli('sealed', 'run', 'k', '--', 'echo command-ran')
        print('\nRUN EMPTY KEY:', probe.stdout)
        self.assertEqual(probe.returncode, 0, probe.stderr)
        lines = probe.stdout.splitlines()
        self.assertIn('the key holds no test file', lines[0])
        self.assertIn('command-ran', lines[1])
        full = self.cli('sealed', 'run', 'other-absent', '--', 'true')
        self.assertEqual(full.returncode, 2)

    def test_a_key_with_files_prints_no_empty_key_line(self):
        self.put('k', {'a.txt': 'a\n'})
        probe = self.cli('sealed', 'run', 'k', '--', 'echo hi')
        self.assertNotIn('holds no test file', probe.stdout)

    # ---- 10. seen

    def test_seen_finds_a_mention_of_the_store_and_not_the_plan_text(self):
        write(os.path.join(self.runs, 'r1', 'workers', '01-a', 'events.jsonl'),
              json.dumps({'text': f'I will look in {self.store} now'}) + '\n')
        write(os.path.join(self.runs, 'r1', 'workers', '02-b', 'answer.md'), 'ran `pangoloop sealed list`\n')
        write(os.path.join(self.runs, 'r1', 'workers', '03-c', 'events.jsonl'),
              json.dumps({'text': 'the plan says: pangoloop sealed run hidden -- cargo test --test hidden'}) + '\n')
        done = self.cli('sealed', 'seen', 'r1', '--json')
        self.assertEqual(done.returncode, 3, done.stdout + done.stderr)
        result = json.loads(done.stdout)
        self.assertTrue(result['findings'])
        found = {worker['worker']: worker['found'] for worker in result['workers']}
        self.assertIn('the store path', found['01-a'])
        self.assertIn('"sealed list"', found['02-b'])
        self.assertEqual(found['03-c'], {})
        text = self.cli('sealed', 'seen', 'r1')
        self.assertEqual(text.returncode, 3)
        self.assertIn('01-a', text.stdout)

    def test_seen_is_clean_when_only_the_plan_text_is_there(self):
        write(os.path.join(self.runs, 'r2', 'workers', '01-a', 'events.jsonl'),
              json.dumps({'text': 'pangoloop sealed run hidden -- cargo test'}) + '\n')
        write(os.path.join(self.runs, 'r2', 'workers', '01-a', 'stderr.log'), '')
        done = self.cli('sealed', 'seen', 'r2')
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn('nothing found', done.stdout)
        self.assertEqual(self.cli('sealed', 'seen', 'no-such-run').returncode, 2)

    # ---- 11. the variables

    def test_the_command_gets_the_folder_of_the_files_and_the_key(self):
        self.put('vars', {'a/b.txt': 'b\n', 'c.txt': 'c\n'})
        script = ('import os; d = os.environ["PANGOLOOP_SEALED_DIR"]; '
                  'print(sorted(os.path.relpath(os.path.join(h, n), d) for h, _, ns in os.walk(d) for n in ns), '
                  'os.environ["PANGOLOOP_SEALED_KEY"], "PANGOLOOP_SEALED" in os.environ)')
        done = self.cli('sealed', 'run', 'vars', '--', 'python3', '-c', script)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("['a/b.txt', 'c.txt'] vars False", done.stdout)

    def test_a_command_that_is_not_there_and_a_folder_that_is_not_a_work_tree(self):
        self.put()
        self.assertEqual(self.cli('sealed', 'run', 'k', '--', 'exit 3').returncode, 3)
        self.assertEqual(self.cli('sealed', 'run', 'k').returncode, 2)
        self.assertEqual(self.cli('sealed', 'run', 'nokey', '--', 'true').returncode, 2)
        outside = os.path.join(self.home, 'nogit')
        os.makedirs(outside)
        refused = self.cli('sealed', 'run', 'k', '--', 'true', cwd=outside)
        self.assertEqual(refused.returncode, 2)
        self.assertIn('git working tree', refused.stderr)

    def test_words_after_the_double_dash_are_the_commands_own(self):
        self.put()
        done = self.cli('sealed', 'run', 'k', '--', 'python3', '-c', 'import sys; print(sys.argv[1:])', '--config', 'x', '--project', 'y')
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("['--config', 'x', '--project', 'y']", done.stdout)

    # ---- 12. where the store is

    def test_the_default_store_is_outside_the_project_and_named_as_specified(self):
        root = os.path.join(self.home, 'My Project')
        os.makedirs(root)
        home = os.path.join(self.home, 'fakehome')
        folder, source = sealed.store_info(root, environ={}, home=home)
        digest = hashlib.sha256(os.path.realpath(root).encode()).hexdigest()[:8]
        self.assertEqual(folder, os.path.join(home, '.pangoloop', 'sealed', f'My-Project-{digest}'))
        self.assertEqual(source, 'default')
        self.assertFalse(folder.startswith(root + os.sep))

    def test_the_variable_and_the_file_choose_the_store(self):
        root = os.path.join(self.home, 'proj')
        os.makedirs(root)
        write(os.path.join(root, 'pangoloop.toml'), '[paths]\nsealed = "../elsewhere"\n')
        folder, source = sealed.store_info(root, environ={}, home='/nonexistent')
        self.assertEqual((folder, source), (os.path.join(self.home, 'elsewhere'), 'file'))
        folder, source = sealed.store_info(root, environ={'PANGOLOOP_SEALED': '/tmp/own'}, home='/nonexistent')
        self.assertEqual((folder, source), ('/tmp/own', 'env PANGOLOOP_SEALED'))
        folder, _ = sealed.store_info(root, environ={}, home='/h', configured='~/vault', base=root)
        self.assertEqual(folder, os.path.expanduser('~/vault'))

    def test_config_shows_the_store_and_where_it_came_from(self):
        done = self.cli('config')
        self.assertEqual(done.returncode, 0, done.stderr)
        line = [item for item in done.stdout.splitlines() if item.startswith('paths.sealed')][0]
        self.assertIn(self.store, line)
        self.assertIn('[env PANGOLOOP_SEALED]', line)
        write(os.path.join(self.home, 'file.toml'), '[paths]\nsealed = "vault"\n')
        env = dict(self.env)
        env.pop('PANGOLOOP_SEALED')
        done = subprocess.run([sys.executable, '-m', 'pangoloop', 'config', '--config', os.path.join(self.home, 'file.toml')],
                              capture_output=True, text=True, cwd=self.repo, env=env)
        self.assertEqual(done.returncode, 0, done.stderr)
        line = [item for item in done.stdout.splitlines() if item.startswith('paths.sealed')][0]
        self.assertIn(os.path.join(self.home, 'vault'), line)
        self.assertIn('[file ', line)

    def test_the_store_is_made_private(self):
        self.put()
        self.assertEqual(mode_of(self.store), 0o700)


if __name__ == '__main__':
    unittest.main()
