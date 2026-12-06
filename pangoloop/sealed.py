"""Sealed checks: a check whose files the workers of a run must not see (added December 3, 2026).

Why: a plan sometimes needs tests written before the work from the task text alone, or the seeds of a second
measurement. Any file in the repository or in a run folder can be read by a worker, so such files would be read, or
fitted to. A sealed check keeps them in a store outside the project, and `sealed run` runs a command against a
throwaway copy of the work with the files added; the files never enter a folder a worker works in.

The honest limit: a worker has the user's rights. It can read the store if it changes the permissions. The store stops
what a worker meets by listing or searching the project (a key's folder has no permissions while no command of ours
reads it), and `sealed seen` finds a worker that named the store.

The store is one folder for a project (see `store_info`):

    <store>/<key>/        the files, mode 000 whenever no command of ours reads it (700 while one does)
    <store>/<key>.json    a manifest: when, how many files, what was dropped and why (never a name or a text)
    <store>/.work/<id>/   one `sealed run`: `work/` (the throwaway worktree), `sealed-files/`, `owner.json`, `output.log`
    <store>/.work/slot-<N>/   with `[paths] trees = "slot"` (pangoloop/slottrees.py): one tree for each slot, kept between calls so that a
                          compiled project builds warm; `work/` stays, the rest of the folder (and every sealed file in the tree) goes
                          before the tree's lock `<store>/.work/slot-<N>.lock` is let go; `placed.json` names the sealed files in the tree
    <store>/.lock/        one lock file per key; a lock dies with its process, so a key left open by a killed command
                          shows as open and unlocked, and the next command closes it

Python standard library only. Nothing here calls a model.
"""
import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import time

KEY_PATTERN = re.compile(r'[A-Za-z0-9][A-Za-z0-9.-]*')
RUNS_IN_KEY = 'runs'            # a key's folder for moved run folders; never copied into the work
REPLACED_IN_KEY = 'replaced'    # a key's folder for the files a `put --replace` took out, one folder for each time; never copied into the work
KEPT_IN_KEY = (RUNS_IN_KEY, REPLACED_IN_KEY)
FAILED_FOLDER = 'failed-seals'  # the store's folder for the run folders of seals that did not seal: `<task>-r<revision>-<UTC time>/`, mode 000 when idle
KEEP_FAILED = 5                 # how many of them are kept for each task
DEFAULT_TAIL = 200
COMMAND_PID_FILE = 'command.pid'   # written by the child itself before it executes anything
YOUNG_SECONDS = 60              # a work folder without an owner file this young may be one that is being made
from pangoloop import guard   # noqa: E402 (the helper that says who calls, and the words of the refusal)

WORKER_REFUSAL = guard.WORKER_REFUSAL   # what `pangoloop sealed` says to a model session
SEEN_WORDS = ('sealed put', 'sealed list', 'sealed drop', 'sealed seen', WORKER_REFUSAL)
SEEN_FILES = ('events.jsonl', 'answer.md', 'stderr.log')
OS_REFUSAL = re.compile(r'operation not permitted', re.I)   # what the operating system answers a sandboxed process that reaches into a denied folder


class Refused(Exception):
    """Our own refusal: a sentence that says what to do next; the command exits with 2."""


class Stopped(BaseException):
    """SIGTERM or SIGINT reached `sealed run`; carries the signal number. Not an Exception: only our own cleanup catches it."""

    def __init__(self, signum: int) -> None:
        super().__init__(signum)
        self.signum = signum


# ---------------------------------------------------------------- the store

def project_root(environ: dict | None = None) -> str:
    """The project the store belongs to: PANGOLOOP_PROJECT (the command line sets it), else PANGOLOOP_REPO (the engine sets it
    for what it starts: in an isolated run the current folder is the run's workspace, not the project), else the current
    folder."""
    environ = os.environ if environ is None else environ
    return os.path.realpath(environ.get('PANGOLOOP_PROJECT', '').strip() or environ.get('PANGOLOOP_REPO', '').strip()
                            or os.getcwd())


def store_info(root: str, environ: dict | None = None, home: str | None = None, configured=..., base: str | None = None
               ) -> tuple[str, str]:
    """(the store's folder, where the choice came from). The variable PANGOLOOP_SEALED, else `[paths] sealed` of the
    project's pangoloop.toml (relative to the project, or absolute, `~` expanded; `configured` and `base` let the
    configuration loader pass the value it already read), else `~/.pangoloop/sealed/<project folder's name>-<first 8 hex
    digits of the sha256 of its real path>`, outside the project so that no search of the project reaches it."""
    environ = os.environ if environ is None else environ
    home = home or os.path.expanduser('~')
    given = environ.get('PANGOLOOP_SEALED', '').strip()
    if given:
        return os.path.abspath(os.path.expanduser(given)), 'env PANGOLOOP_SEALED'
    if configured is ...:
        from pangoloop import project
        configured, base = project.read_table(root, 'paths').get('sealed'), root
    if isinstance(configured, str) and configured.strip():
        folder = os.path.abspath(os.path.join(base or root, os.path.expanduser(configured.strip())))
        return folder, 'file'
    real = os.path.realpath(root)
    digest = hashlib.sha256(real.encode()).hexdigest()[:8]
    name = re.sub(r'[^A-Za-z0-9._-]+', '-', os.path.basename(real)) or 'project'
    return os.path.join(home, '.pangoloop', 'sealed', f'{name}-{digest}'), 'default'


def existing_store(root: str | None = None) -> str | None:
    """The store's folder when it exists, else None; nothing is made. The read-only paths (`list`, `seen`, `run` or `drop` of a key
    that is absent) use this, so that asking about a key never leaves an empty store behind."""
    folder = store_info(root or project_root())[0]
    return folder if os.path.isdir(folder) else None


def store_folder(root: str | None = None) -> str:
    """The store's folder, made (mode 700) with its `.work` and `.lock` folders."""
    folder = store_info(root or project_root())[0]
    for path in (folder, os.path.join(folder, '.work'), os.path.join(folder, '.lock')):
        os.makedirs(path, exist_ok=True)
        os.chmod(path, 0o700)
    return folder


def check_key(key: str) -> str:
    if key == FAILED_FOLDER:
        raise Refused(f'{FAILED_FOLDER!r} is the store\'s folder for the run folders of seals that did not seal; choose another key')
    if not KEY_PATTERN.fullmatch(key) or key.endswith('.json'):
        raise Refused(f'a key is one word of letters, digits, dots and dashes, starting with a letter or digit, '
                      f'and not ending in .json; {key!r} is not one')
    return key


def relative_path(text: str) -> str:
    """A path inside a key: relative, no `..`, no empty part."""
    parts = text.replace('\\', '/').split('/')
    if text.startswith('/') or os.path.isabs(text) or not text or any(part in ('', '.', '..') for part in parts):
        raise Refused(f'{text!r} is not a path inside the key; give a relative path without .. in it')
    return '/'.join(parts)


def now() -> str:
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())


def _write_json(path: str, data) -> None:
    temp = f'{path}.{os.getpid()}.tmp'
    with open(temp, 'w') as handle:
        json.dump(data, handle, indent=1)
    os.chmod(temp, 0o600)
    os.replace(temp, path)


def _read_json(path: str):
    try:
        with open(path) as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return None


def manifest_path(store: str, key: str) -> str:
    return os.path.join(store, f'{key}.json')


def read_manifest(store: str, key: str) -> dict:
    data = _read_json(manifest_path(store, key))
    return data if isinstance(data, dict) else {'key': key}


def key_state(store: str, key: str) -> str:
    """`closed`, `open` or `gone`, from the folder's mode alone (it never opens the key)."""
    try:
        mode = os.stat(os.path.join(store, key)).st_mode & 0o777
    except OSError:
        return 'gone'
    return 'closed' if mode == 0 else 'open'


@contextlib.contextmanager
def locked(store: str, key: str, opened: bool = True):
    """Holds the key's lock; with `opened` the key's folder is readable inside and closed again on the way out, whatever
    happens (an exception, a signal that raises Stopped). The lock itself is released by the system when the process dies."""
    fd = os.open(os.path.join(store, '.lock', key + '.lock'), os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    folder = os.path.join(store, key)
    try:
        if opened and os.path.isdir(folder):
            os.chmod(folder, 0o700)
        yield folder
    finally:
        if os.path.isdir(folder):
            os.chmod(folder, 0o000)
        os.close(fd)


def close_idle_keys(store: str) -> int:
    """Closes every key that is open while no command holds its lock (a command that was killed left it so)."""
    closed = 0
    try:
        names = os.listdir(store)
    except OSError:
        return 0
    for name in names:
        folder = os.path.join(store, name)
        if name.startswith('.') or name == FAILED_FOLDER or not os.path.isdir(folder) or key_state(store, name) != 'open':
            continue
        fd = os.open(os.path.join(store, '.lock', name + '.lock'), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            continue   # a live command is reading it
        try:
            os.chmod(folder, 0o000)
            closed += 1
        finally:
            os.close(fd)
    return closed


def rmtree_force(path: str) -> None:
    """Removes a folder whatever modes its content was left with."""
    def retry(function, target, _error):
        with contextlib.suppress(OSError):
            os.chmod(os.path.dirname(target), 0o700)
            os.chmod(target, 0o700)
            function(target)
    if os.path.lexists(path) and not os.path.islink(path):
        with contextlib.suppress(OSError):
            os.chmod(path, 0o700)
        shutil.rmtree(path, onerror=retry)
    elif os.path.lexists(path):
        os.remove(path)


# ---------------------------------------------------------------- processes

def _ps(pid: int, field: str) -> str:
    try:
        return subprocess.run(['ps', '-o', f'{field}=', '-p', str(pid)], capture_output=True, text=True).stdout.strip()
    except OSError:
        return ''


def alive(pid, started: str | None = None) -> bool:
    """True when `pid` is a live process (not a zombie) and, when its start time was recorded, the same one (a reused
    process id is another process)."""
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    status = _ps(pid, 'stat')
    if not status or status.startswith('Z'):
        return False
    return not (started and _ps(pid, 'lstart') not in ('', started))


def stop_group(pid: int) -> None:
    """Stops a command we started (the leader of a group of its own) and everything in its group."""
    for signum, wait in ((signal.SIGTERM, 3.0), (signal.SIGKILL, 0.0)):
        try:
            os.killpg(pid, signum)
        except (ProcessLookupError, PermissionError):
            return
        deadline = time.time() + wait
        while time.time() < deadline:
            try:
                os.killpg(pid, 0)
            except (ProcessLookupError, PermissionError):
                return
            time.sleep(0.05)


# ---------------------------------------------------------------- git

def git(cwd: str, *args: str, env: dict | None = None) -> subprocess.CompletedProcess:
    """Through the engine's own helper: a throwaway worktree is an entry of the project's repository, which other runs make and
    remove at the same moment (the lock of the entries, and tries again at a half-made one; pangoloop/resume.py)."""
    from pangoloop import resume
    return resume.run_git(['git', '-c', 'user.name=sealed', '-c', 'user.email=sealed@localhost', '-c', 'core.editor=true',
                           *args], cwd=cwd, capture_output=True, text=True, env=env)


def toplevel(cwd: str) -> str:
    done = git(cwd, 'rev-parse', '--show-toplevel')
    if done.returncode or not done.stdout.strip():
        raise Refused('this folder is not inside a git working tree; run `pangoloop sealed run` from the folder of the '
                      'work to check')
    return os.path.realpath(done.stdout.strip())


def snapshot(repo: str, scratch: str, exclude: list[str]) -> str:
    """A commit of everything in the working tree that git does not ignore, untracked files included, made through a
    temporary index: the real index, the branch and the files are not touched. Its parent is HEAD when there is one."""
    index = os.path.join(scratch, 'snapshot.index')
    env = dict(os.environ, GIT_INDEX_FILE=index)
    head = git(repo, 'rev-parse', '--verify', '-q', 'HEAD^{commit}').stdout.strip()
    if head:
        git(repo, 'read-tree', head, env=env)
    # a folder that is ignored is left out already, and the version tool refuses an exclude that names one (`sealed run` by hand in a
    # project whose runs folder `.gitignore` names)
    exclude = [item for item in exclude if git(repo, 'check-ignore', '-q', '--', item).returncode != 0]
    added = git(repo, 'add', '-A', '--', '.', *[f':(exclude){item}' for item in exclude], env=env)
    if added.returncode:
        raise Refused(f'git could not read the working tree: {added.stderr.strip()[-300:]}')
    tree = git(repo, 'write-tree', env=env).stdout.strip()
    done = git(repo, 'commit-tree', tree, *(['-p', head] if head else []), '-m', 'sealed run: snapshot of the work')
    if done.returncode or not done.stdout.strip():
        raise Refused(f'git could not make the snapshot: {done.stderr.strip()[-300:]}')
    return done.stdout.strip()


def resolve_rev(repo: str, rev: str) -> str:
    done = git(repo, 'rev-parse', '--verify', '-q', f'{rev}^{{commit}}')
    if done.returncode or not done.stdout.strip():
        raise Refused(f'git does not know {rev!r} as a commit in this repository; give a commit, a branch or a tag with --at')
    return done.stdout.strip()


def copy_packages(source: str, target: str) -> None:
    """Copies a folder of installed packages into the copy, as cheaply as the system allows: on macOS a clone (`cp -Rc`),
    elsewhere `cp -R --reflink=auto`, and a plain `cp -R` for a `cp` that does not know that option. (A copy of
    `graph.copy_packages`: importing `graph` reads the whole configuration.)"""
    if sys.platform == 'darwin':
        subprocess.run(['cp', '-Rc', source, target], check=True)
        return
    if subprocess.run(['cp', '-R', '--reflink=auto', source, target], capture_output=True).returncode == 0:
        return
    shutil.rmtree(target, ignore_errors=True)
    subprocess.run(['cp', '-R', source, target], check=True)


def remove_worktree(repo: str, path: str) -> None:
    """Takes a throwaway worktree away: `git worktree remove --force`, else the folder is deleted and that one entry of
    the repository's administrative folder (the one whose `gitdir` file names the path) is deleted too."""
    if repo and os.path.isdir(repo) and git(repo, 'worktree', 'remove', '--force', path).returncode == 0:
        return
    rmtree_force(path)
    common = git(repo, 'rev-parse', '--git-common-dir').stdout.strip() if repo and os.path.isdir(repo) else ''
    if not common:
        return
    admin = os.path.join(repo, common, 'worktrees')
    try:
        entries = os.listdir(admin)
    except OSError:
        return
    wanted = os.path.realpath(os.path.join(path, '.git'))
    from pangoloop import resume
    with resume.entry_lock(repo):
        for entry in entries:
            try:
                with open(os.path.join(admin, entry, 'gitdir')) as handle:
                    recorded = handle.read().strip()
            except OSError:
                continue
            if os.path.realpath(recorded) == wanted or recorded == os.path.join(path, '.git'):
                rmtree_force(os.path.join(admin, entry))


# ---------------------------------------------------------------- put, list, drop

def _walk_files(folder: str) -> list[str]:
    """The relative paths of every file under `folder`; refuses a symlink, a special file and a path that would leave the copy."""
    found = []
    for here, dirs, names in os.walk(folder, followlinks=False):
        for name in sorted(dirs + names):
            full = os.path.join(here, name)
            if os.path.islink(full):
                raise Refused(f'{full} is a symbolic link; a sealed folder holds plain files only, copy the file itself')
        for name in names:
            full = os.path.join(here, name)
            if not os.path.isfile(full):
                raise Refused(f'{full} is not a plain file; a sealed folder holds plain files only')
            found.append(relative_path(os.path.relpath(full, folder)))
    return sorted(found)


def put(key: str, folder: str, move_run: str | None = None, replace: bool = False, notes: dict | None = None) -> str:
    """Copies the files under `folder` into the key; with `move_run` also moves that run's folder into it (its transcripts
    hold the files' text). Ends with the key closed. `notes` (a JSON object with nothing secret in it: a base commit, the
    seeds a worker may see) is kept in the key's manifest under `notes`. Returns the sentence to print."""
    check_key(key)
    if not os.path.isdir(folder):
        raise Refused(f'{folder} is not a folder; give the folder whose files are to be sealed')
    names = _walk_files(folder)
    if not names:
        raise Refused(f'{folder} holds no files; there is nothing to seal')
    if any(name.split('/')[0] in KEPT_IN_KEY for name in names):
        raise Refused(f'a sealed file may not lie under a top-level folder named {RUNS_IN_KEY!r} or {REPLACED_IN_KEY!r}, which the key keeps '
                      'for run folders and for replaced files; rename that folder')
    source_run = None
    if move_run:
        from pangoloop import paths
        if not KEY_PATTERN.fullmatch(move_run):
            raise Refused(f'{move_run!r} is not a run name')
        source_run = os.path.join(paths.runs_folder(), move_run)
        if not os.path.isdir(source_run):
            raise Refused(f'there is no run folder {source_run}; give the name of a run of this project')
        lock = _read_json(os.path.join(source_run, 'lock.json'))
        if isinstance(lock, dict) and alive(lock.get('pid'), lock.get('process_started')):
            raise Refused(f"the run {move_run} is still being run by process {lock.get('pid')}; wait until it ends, or stop "
                          'it, and move its folder then')
    store = store_folder()
    close_idle_keys(store)
    target = os.path.join(store, key)
    existed = os.path.lexists(target)
    if existed and not replace:
        raise Refused(f'the key {key} already exists; use --replace to put new files in its place, or `sealed drop` to remove it')
    with locked(store, key, opened=False):
        old = read_manifest(store, key) if existed else {}
        kept: list[str] = []   # the top-level entries a replace moved under replaced/<time>/, to be put back when the put fails
        stamp = time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())
        if existed:
            os.chmod(target, 0o700)
            if os.path.isdir(target) and not os.path.islink(target):
                stamp = _free_stamp(target, stamp)
                kept = [entry for entry in sorted(os.listdir(target)) if entry not in KEPT_IN_KEY]
                if kept:
                    os.makedirs(os.path.join(target, REPLACED_IN_KEY, stamp), exist_ok=True)
                    for entry in kept:
                        os.rename(os.path.join(target, entry), os.path.join(target, REPLACED_IN_KEY, stamp, entry))
            else:
                rmtree_force(target)
                os.mkdir(target, 0o700)
        else:
            os.mkdir(target, 0o700)
        replaced_files = len(_key_names(os.path.join(target, REPLACED_IN_KEY, stamp))) if kept else 0
        try:
            for name in names:
                destination = os.path.join(target, name)
                os.makedirs(os.path.dirname(destination), exist_ok=True)
                shutil.copyfile(os.path.join(folder, name), destination)
                mode = os.stat(os.path.join(folder, name)).st_mode
                os.chmod(destination, 0o600 | (mode & 0o111))
            if source_run:
                os.makedirs(os.path.join(target, RUNS_IN_KEY), exist_ok=True)
                landing, number = os.path.join(target, RUNS_IN_KEY, move_run), 1
                while os.path.lexists(landing):   # a replace keeps the earlier run folders: a run of the same name lands beside them
                    number += 1
                    landing = os.path.join(target, RUNS_IN_KEY, f'{move_run}-{number}')
                shutil.move(source_run, landing)
        except BaseException:
            if kept:   # the earlier files go back where they were; what this call put in is taken out
                for name in names:
                    with contextlib.suppress(OSError):
                        os.remove(os.path.join(target, name))
                for entry in kept:
                    with contextlib.suppress(OSError):
                        os.rename(os.path.join(target, REPLACED_IN_KEY, stamp, entry), os.path.join(target, entry))
                with contextlib.suppress(OSError):
                    os.rmdir(os.path.join(target, REPLACED_IN_KEY, stamp))
            else:
                rmtree_force(target)
            raise
        finally:
            if os.path.isdir(target):
                os.chmod(target, 0o000)
        manifest = {'key': key, 'created': now(), 'files': len(names), 'run_folder_moved': bool(source_run),
                    'dropped': old.get('dropped', [])}
        if notes:
            manifest['notes'] = notes
        if existed:
            manifest['replaced'] = (old.get('replaced') or []) + [{'at': now(), 'files': replaced_files, 'folder': f'{REPLACED_IN_KEY}/{stamp}'}]
        _write_json(manifest_path(store, key), manifest)
    said = f'sealed {len(names)} file{"s" if len(names) != 1 else ""} under the key {key}' \
           + (f' and moved the run folder {move_run} into it' if source_run else '')
    if existed:
        said += f'; the {replaced_files} replaced file{"s" if replaced_files != 1 else ""} {"are" if replaced_files != 1 else "is"} kept in the key under ' \
                f'{REPLACED_IN_KEY}/{stamp}, and its earlier run folders stay'
    return said + '; the key is closed'


def _free_stamp(target: str, stamp: str) -> str:
    """The folder name for this replace under replaced/: the time, with -2, -3 ... when a replace of the same second took it."""
    chosen, number = stamp, 1
    while os.path.exists(os.path.join(target, REPLACED_IN_KEY, chosen)):
        number += 1
        chosen = f'{stamp}-{number}'
    return chosen


def keep_failed_seal(run_folder: str, task: str, revision) -> str:
    """Moves the run folder of a seal that did not seal into the store, under `failed-seals/<task>-r<revision>-<UTC time>/`, where a worker
    cannot read it (the folder is closed, mode 000, whenever no command of ours holds it), and keeps the last KEEP_FAILED of the task. Returns the
    path relative to the store."""
    store = store_folder()
    close_idle_keys(store)
    target = os.path.join(store, FAILED_FOLDER)
    os.makedirs(target, exist_ok=True)
    prefix = f'{task}-r{revision}-'
    stamp = time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())
    with locked(store, FAILED_FOLDER):
        taken = [entry for entry in os.listdir(target) if entry == prefix + stamp or entry.startswith(f'{prefix}{stamp}-')]
        number = 1 + max([int(entry.rsplit('-', 1)[1]) if entry != prefix + stamp else 1 for entry in taken] or [0])   # later than any of the second
        name = prefix + stamp if number == 1 else f'{prefix}{stamp}-{number}'
        shutil.move(run_folder, os.path.join(target, name))
        mine = re.compile(re.escape(task) + r'-r(\d+)-(\d{8}T\d{6}Z)(?:-(\d+))?')
        found = []
        for entry in os.listdir(target):
            match = mine.fullmatch(entry)
            if match:
                found.append((match.group(2), int(match.group(3) or 1), entry))
        for _, _, entry in sorted(found)[:-KEEP_FAILED]:
            rmtree_force(os.path.join(target, entry))
    return f'{FAILED_FOLDER}/{name}'


def failed_seals() -> list[str]:
    """The names under `failed-seals/` (oldest first within a task name); none when the store or the folder is not there."""
    store = existing_store()
    if store is None or not os.path.isdir(os.path.join(store, FAILED_FOLDER)):
        return []
    with locked(store, FAILED_FOLDER) as folder:
        return sorted(os.listdir(folder))


def unsealed_by_ruling(store: str, key: str) -> dict | None:
    """The record of a ruling that dropped the last test of the key (`{when, reason, file}`) while the key still holds no test, else None."""
    if key_state(store, key) == 'gone':
        return None
    found = read_manifest(store, key).get('unsealed')
    return found if isinstance(found, dict) and not key_files(store, key) else None


def note_amended(key: str, entry: dict) -> None:
    """Adds one record of an amendment by a ruling (`queue rule --amend-test`: who, why, which run, which files changed) to the key's manifest."""
    check_key(key)
    store = existing_store()
    if store is None or key_state(store, key) == 'gone':
        raise Refused(f'there is no key {key} in the store')
    with locked(store, key):
        manifest = read_manifest(store, key)
        manifest.setdefault('amended', []).append(entry)
        _write_json(manifest_path(store, key), manifest)


def key_files(store: str, key: str) -> list[str]:
    """The names of a key's files as sealed (relative paths, sorted; the moved run folders are not files of the key). Opens the key
    under its lock for the moment it takes to list it; a key that is gone has none."""
    if key_state(store, key) == 'gone':
        return []
    with locked(store, key) as folder:
        return sorted(_key_names(folder)) if os.path.isdir(folder) else []


def listing(names: bool = False) -> list[dict]:
    """Every key with its manifest and its state, from stat and the manifests; no key is opened unless `names` asks for each key's file
    names (`names` in each item; then each key is opened for the moment it takes to list it). No store: no keys, and nothing made."""
    store = existing_store()
    if store is None:
        return []
    close_idle_keys(store)
    found = {name[:-5] for name in os.listdir(store) if name.endswith('.json') and not name.startswith('.')}
    found |= {name for name in os.listdir(store) if not name.startswith('.') and name != FAILED_FOLDER and os.path.isdir(os.path.join(store, name))}
    items = [dict(read_manifest(store, key), key=key, state=key_state(store, key)) for key in sorted(found)]
    if names:
        for item in items:
            item['names'] = key_files(store, item['key'])
    return items


def drop(key: str, path: str | None, reason: str, allow_empty: bool = False, unsealed: bool = False) -> str:
    """Removes the key, or one file of it, and records the reason and the time in the manifest (for one file also its path,
    which is then no secret). A file that is not in the key is refused with the names the key holds; the last file of a key is
    refused unless `allow_empty` (a key with no file makes the hidden command run on nothing). `unsealed` (a ruling of the queue that
    drops the last test) marks the emptied key in its manifest (`unsealed`), so that `sealed run` on it passes and says `unsealed by ruling`."""
    check_key(key)
    if not reason.strip():
        raise Refused('--reason needs a sentence: why is this being removed?')
    store = existing_store()
    if store is None or key_state(store, key) == 'gone':
        raise Refused(f'there is no key {key} in the store; `pangoloop sealed list` shows the keys')
    close_idle_keys(store)
    if key_state(store, key) == 'gone':
        raise Refused(f'there is no key {key} in the store; `pangoloop sealed list` shows the keys')
    relative = relative_path(path) if path else None
    with locked(store, key):
        folder = os.path.join(store, key)
        manifest = read_manifest(store, key)
        entry = {'when': now(), 'reason': reason.strip()}
        if relative:
            if relative.split('/')[0] in KEPT_IN_KEY:
                raise Refused(f'{relative!r} lies in the moved run folders or the replaced files of the key; drop the whole key instead')
            target = os.path.join(folder, relative)
            held = sorted(_key_names(folder))
            if not os.path.isfile(target) or os.path.islink(target):
                raise Refused(f'the key {key} has no file {relative!r}; nothing was removed. The names are those as sealed, not as the '
                              f'hidden command ran them. The key holds: ' + (', '.join(held) if held else 'no file'))
            if held == [relative] and not allow_empty:
                raise Refused(f'{relative!r} is the last file of the key {key}; with it gone the key holds no test, the project\'s hidden '
                              'command would then run on nothing and most likely fail, and the engine would hand that failure to a repair '
                              'worker. Nothing was removed. To empty the key on purpose add --allow-empty; to put corrected tests in its place '
                              'run `pangoloop task seal <card> --replace --from <folder>`; to remove the key altogether drop it without a file name')
            os.remove(target)
            entry['path'] = relative
            manifest['files'] = max(0, int(manifest.get('files', 1)) - 1)
            if unsealed and not held[1:]:
                manifest['unsealed'] = entry['unsealed'] = {'when': entry['when'], 'reason': entry['reason'], 'file': relative}
        else:
            entry['key'] = key
            rmtree_force(folder)
            manifest['files'] = 0
        manifest.setdefault('dropped', []).append(entry)
        _write_json(manifest_path(store, key), manifest)
    return f'removed {relative} from the key {key}' if relative else f'removed the key {key}'


# ---------------------------------------------------------------- run

def _elapsed_seconds(pid: int) -> float | None:
    """How long the process has run, from `ps -o etime=` (`[[dd-]hh:]mm:ss`, the same on macOS and Linux)."""
    text = _ps(pid, 'etime')
    match = re.fullmatch(r'(?:(\d+)-)?(?:(\d+):)?(\d+):(\d+)', text)
    if not match:
        return None
    days, hours, minutes, seconds = (int(part or 0) for part in match.groups())
    return ((days * 24 + hours) * 60 + minutes) * 60 + seconds


def left_command(folder: str, owner: dict) -> int | None:
    """The process group of a command a killed `sealed run` left running, or None. The pid is in `owner.json` with its start
    time once the run recorded it; the child itself writes `command.pid` before it executes anything, so that a run killed
    between starting the command and recording it still leaves a trace. A pid found only in that file is stopped only when
    it is plausibly ours: alive, the leader of a group of its own, and started after the work folder was made."""
    pid, started = owner.get('command_pid'), owner.get('command_started')
    if isinstance(pid, int) and started:
        return pid if alive(pid, started) else None
    if not isinstance(pid, int):
        try:
            with open(os.path.join(folder, COMMAND_PID_FILE)) as handle:
                pid = int(handle.read().strip())
        except (OSError, ValueError):
            return None
    if not alive(pid):
        return None
    try:
        if os.getpgid(pid) != pid:
            return None
        made = os.stat(os.path.join(folder, 'sealed-files')).st_mtime
    except OSError:
        return None
    running = _elapsed_seconds(pid)
    if running is None or running > time.time() - made + 5:
        return None   # it began before the folder existed: a reused process id, not ours
    return pid


def sweep(store: str) -> int:
    """Removes what an earlier `sealed run` that was killed left in `.work/` (its owner is gone) and closes keys left open
    with no live owner. Returns the number of copies removed."""
    removed = 0
    work = os.path.join(store, '.work')
    try:
        names = sorted(os.listdir(work))
    except OSError:
        names = []
    for name in names:
        folder = os.path.join(work, name)
        if not os.path.isdir(folder) or name.startswith('slot-'):
            continue   # a slot's tree is kept; the next call that takes its lock removes what a killed call left (slot_enter)
        owner = _read_json(os.path.join(folder, 'owner.json'))
        if isinstance(owner, dict):
            if alive(owner.get('pid'), owner.get('started')):
                continue
        else:
            try:
                if time.time() - os.stat(folder).st_mtime < YOUNG_SECONDS:
                    continue   # another command may be making it right now
            except OSError:
                continue
            owner = {}
        left = left_command(folder, owner)
        if left:
            stop_group(left)
        remove_worktree(owner.get('repo', ''), os.path.join(folder, 'work'))
        rmtree_force(folder)
        removed += 1
    close_idle_keys(store)
    return removed


def _replace_paths(text: str, pairs: list[tuple[str, str]]) -> str:
    for old, new in sorted(pairs, key=lambda pair: -len(pair[0])):
        if old:
            text = text.replace(old, new)
    return text


def _copy_key_files(source: str, *targets: str) -> int:
    """Copies the key's files (not its moved run folders) into each target; returns how many files of the first target
    already existed (a file of the work that was replaced)."""
    replaced = 0
    for here, dirs, names in os.walk(source):
        if here == source:
            dirs[:] = [entry for entry in dirs if entry not in KEPT_IN_KEY]
        for name in names:
            full = os.path.join(here, name)
            relative = os.path.relpath(full, source)
            mode = os.stat(full).st_mode
            for index, target in enumerate(targets):
                destination = os.path.join(target, relative)
                parent = os.path.dirname(destination)
                os.makedirs(parent, exist_ok=True)
                if os.path.realpath(parent) != os.path.realpath(target) and \
                        not os.path.realpath(parent).startswith(os.path.realpath(target) + os.sep):
                    raise Refused('a sealed file would land outside the copy of the work; the key is wrong, drop it and put again')
                if index == 0 and os.path.lexists(destination):
                    replaced += 1
                if os.path.lexists(destination):
                    os.remove(destination)
                shutil.copyfile(full, destination)
                os.chmod(destination, 0o600 | (mode & 0o111))
    return replaced


def by_hand_environment(env: dict, key: str, commit: str, work: str, folder: str, taken: tuple | None = None) -> tuple[dict, object]:
    """`sealed run` called by hand (no PANGOLOOP_RUN: not inside a run, whose commands inherit the run's environment): the
    environment a run's commands would have (pangoloop/projectenv.py): `[env]` with its places, PANGOLOOP_BASE (`--at`, else the
    commit HEAD the work stands on, so that `git diff --name-only "$PANGOLOOP_BASE"` lists the work), PANGOLOOP_SLOT (a slot taken from the pool until the command ends), PANGOLOOP_REPO; the stage's name is `sealed-<key>`.
    Returns (the environment, the held slot to give back). `{purpose}` of `[env]` is `sealed` here; `taken` is the slot a call with
    trees in slots took already."""
    from pangoloop import config, project, projectenv, slots
    root = project_root()
    number, handle = taken or slots.take_slot(project.folder(root, 'runs'))
    try:
        expanded = config.expand_env(project.read_table(root, 'env'), root, f'sealed-{key}', folder, work, number, purpose='sealed', cwd=work, tree='sealed')
    except SystemExit as fault:
        slots.release([handle])
        raise Refused(str(fault)) from None
    return projectenv.environment(env, expanded, run=f'sealed-{key}', run_dir=folder, base=commit, project=root, slot=number,
                                  workspace=work), handle


def _key_names(source: str) -> list[str]:
    """The relative names of the files `_copy_key_files` puts into a tree."""
    names = []
    for here, dirs, files in os.walk(source):
        if here == source:
            dirs[:] = [entry for entry in dirs if entry not in KEPT_IN_KEY]
        names += [os.path.relpath(os.path.join(here, name), source) for name in files]
    return names


def slot_remove_placed(folder: str) -> None:
    """Takes the sealed files a call placed in the slot's tree out of it (whatever git thinks of them), then the list."""
    names = _read_json(os.path.join(folder, 'placed.json'))
    for name in names if isinstance(names, list) else []:
        with contextlib.suppress(OSError):
            os.remove(os.path.join(folder, 'work', name))
    with contextlib.suppress(OSError):
        os.remove(os.path.join(folder, 'placed.json'))


def slot_enter(folder: str) -> None:
    """Under the tree's lock, before anything is made: what a killed call left (its command, its sealed files, its notes) is removed.
    The tree itself stays."""
    owner = _read_json(os.path.join(folder, 'owner.json'))
    left = left_command(folder, owner if isinstance(owner, dict) else {})
    if left:
        stop_group(left)
    slot_remove_placed(folder)
    for name in ('sealed-files', 'owner.json', 'output.log', 'snapshot.index', COMMAND_PID_FILE):
        path = os.path.join(folder, name)
        if os.path.isdir(path):
            rmtree_force(path)
        else:
            with contextlib.suppress(OSError):
                os.remove(path)


REMOVED_LINE = '[a line of the sealed files was removed]'
REMOVED_FILE = 'sealed_lines_removed.jsonl'   # in the run's folder: one JSON line for each call that removed lines from its output


def _normal(line: str) -> str:
    return ' '.join(line.split())


def scrub_lines(lines: list[str], files: str) -> tuple[list[str], int]:
    """The output lines with every line that equals (whitespace-normalised, at least 20 characters) a line of the sealed files replaced by
    REMOVED_LINE, and how many were. The command's own output may carry a hidden test's source (a traceback prints the failing line)."""
    secret = set()
    for here, _dirs, names in os.walk(files):
        for name in names:
            path = os.path.join(here, name)
            try:
                if os.path.getsize(path) > 8_000_000:
                    continue
                with open(path, 'rb') as handle:
                    data = handle.read()
            except OSError:
                continue
            if b'\0' in data[:4096]:
                continue
            secret.update(item for item in map(_normal, data.decode('utf-8', errors='replace').splitlines()) if len(item) >= 20)
    if not secret:
        return lines, 0
    out, count = [], 0
    for line in lines:
        if _normal(line) in secret:
            out.append(REMOVED_LINE)
            count += 1
        else:
            out.append(line)
    return out, count


def note_removed(key: str, count: int) -> None:
    """Writes the count where `sealed seen` reads it: the folder of the run this call belongs to (none by hand)."""
    folder = os.environ.get('PANGOLOOP_RUN_DIR', '')
    if not folder or not os.path.isdir(folder):
        return
    with contextlib.suppress(OSError):
        with open(os.path.join(folder, REMOVED_FILE), 'a') as handle:
            handle.write(json.dumps({'key': key, 'removed': count, 'at': now()}) + '\n')


def removed_in(folder: str) -> int:
    total = 0
    try:
        with open(os.path.join(folder, REMOVED_FILE), errors='replace') as handle:
            for line in handle:
                with contextlib.suppress(ValueError, TypeError, AttributeError):
                    total += int(json.loads(line).get('removed', 0))
    except OSError:
        pass
    return total


def sandbox_settings() -> dict | None:
    """`{deny_read, allow_write}` when the checked command runs under `sandbox-exec`: macOS, `[isolation] mode` is not off and `sealed_run` is
    true; otherwise None."""
    from pangoloop import isolation, project as project_module
    if not isolation.sandbox_available():
        return None
    try:
        table = isolation.parse(project_module.read_table(project_root(), 'isolation') or None, 'pangoloop.toml', project_root())
    except SystemExit:
        return None
    if table['mode'] == 'off' or not table['sealed_run']:
        return None
    return {'deny_read': table['deny_read'], 'allow_write': table['allow_write']}


def run(key: str, command: list[str], at: str | None, withs: list[str], tail: int) -> int:
    """The steps of `sealed run`, in order; returns the command's exit code. Raises Refused for our own refusals."""
    check_key(key)
    cwd = os.getcwd()
    repo = toplevel(cwd)
    store = existing_store()
    if store is None or key_state(store, key) == 'gone':
        raise Refused(f'there is no key {key} in the store; `pangoloop sealed list` shows the keys, `pangoloop sealed put` '
                      'makes one')
    ruled = unsealed_by_ruling(store, key)
    if ruled:   # the last test was dropped by a ruling: nothing is left to run, and the node that runs the set is accepted with this word
        print(f'pangoloop sealed: unsealed by ruling: the last test of the key was dropped ({ruled.get("file")}: {ruled.get("reason")}); '
              'there is no sealed test to run, so this check passes', flush=True)
        return 0
    sweep(store)
    from pangoloop import project as project_module, slots as slots_module, slottrees
    runs = project_module.folder(project_root(), 'runs')
    try:
        by_slot = slottrees.mode(project_root()) == 'slot'
    except ValueError as fault:
        raise Refused(str(fault)) from None
    taken, tree_lock = None, None
    from pangoloop import sparse
    try:   # `[paths] trees_exclude`: the tree of this call does not hold these (pangoloop/sparse.py); none: nothing changes
        excluded = sparse.parse(project_module.read_table(project_root(), 'paths').get('trees_exclude'), 'pangoloop.toml')
        if excluded:
            sparse.require_git()
    except sparse.SparseError as fault:   # a faulty list already said so on stderr and stops with exit 2
        raise Refused(str(fault)) from None
    if excluded and not os.environ.get('PANGOLOOP_RUN'):   # by hand: the one line that says what the tree lacks, before the command's output
        print(sparse.notice(excluded, 'the tree of this check'), file=sys.stderr, flush=True)
    sparse.enable_env(excluded)   # this call's own git (the snapshot's temporary index) keeps excluded paths too; the command inherits it
    hidden = slottrees.hidden_folder(project_root()) if by_slot else None
    if by_slot:   # one tree for each slot and store, kept between calls; a tree lock keeps two calls out of it
        if os.environ.get('PANGOLOOP_RUN') and os.environ.get('PANGOLOOP_SLOT', '').isdigit():
            taken = (int(os.environ['PANGOLOOP_SLOT']), None)   # the run's own slot: its engine holds the slot
        else:
            taken = slots_module.take_slot(runs, avoid_claimed=True)
        identity = f'slot-{taken[0]}'
        tree_lock = os.open(os.path.join(store, '.work', identity + '.lock'), os.O_CREAT | os.O_RDWR, 0o600)
        fcntl.flock(tree_lock, fcntl.LOCK_EX)   # waits for the call that has the tree
        by_hand_taken = taken if taken[1] is not None else None
    else:
        identity, by_hand_taken = secrets.token_hex(6), None
    folder = os.path.join(store, '.work', identity)
    work, files, log = os.path.join(folder, 'work'), os.path.join(folder, 'sealed-files'), os.path.join(folder, 'output.log')
    try:
        if by_slot:
            os.makedirs(folder, mode=0o700, exist_ok=True)
            slot_enter(folder)
        else:
            os.makedirs(folder, mode=0o700)
        os.makedirs(files, mode=0o700)
    except BaseException:
        if tree_lock is not None:
            os.close(tree_lock)
        if taken and taken[1] is not None:
            slots_module.release([taken[1]])
        raise
    owner = {'pid': os.getpid(), 'started': _ps(os.getpid(), 'lstart'), 'repo': repo, 'key': key, 'at': now()}
    _write_json(os.path.join(folder, 'owner.json'), owner)
    process = None
    previous = {}
    slot_handle = None
    commit = None

    def stopped(signum, _frame):
        raise Stopped(signum)

    for signum in (signal.SIGTERM, signal.SIGINT):
        previous[signum] = signal.signal(signum, stopped)
    try:
        try:
            for item in withs:
                source = os.path.realpath(item)
                if not os.path.exists(source) or os.path.islink(item) or not (source + os.sep).startswith(repo + os.sep) \
                        or source == repo:
                    raise Refused(f'--with {item} must be an existing folder inside this working tree (one that git ignores '
                                  'and the command needs, such as installed packages)')
            if at:
                commit = resolve_rev(repo, at)
            else:
                exclude = []
                for inside in (os.environ.get('PANGOLOOP_RUNS', ''), store):
                    relative = os.path.relpath(os.path.realpath(inside), repo) if inside else '..'
                    if not relative.startswith('..'):
                        exclude.append(relative)
                commit = snapshot(repo, folder, exclude)
            if by_slot:   # the slot's tree, shown at the commit in place (build output that git ignores stays)
                try:
                    slottrees.take_tree(repo, work, commit, hidden=hidden, exclude=excluded)
                except slottrees.TreeError as error:
                    raise Refused(f'git could not make the copy of the work: {str(error)[-300:]}') from None
            else:
                if excluded:
                    try:
                        sparse.add_tree(repo, work, commit, excluded)
                    except sparse.SparseError as error:
                        raise Refused(f'git could not make the copy of the work: {str(error)[-300:]}') from None
                else:
                    made = git(repo, 'worktree', 'add', '-q', '--detach', work, commit)
                    if made.returncode:
                        raise Refused(f'git could not make the copy of the work: {made.stderr.strip()[-300:]}')
            for item in withs:
                source = os.path.realpath(item)
                target = os.path.join(work, os.path.relpath(source, repo))
                os.makedirs(os.path.dirname(target), exist_ok=True)
                rmtree_force(target)
                copy_packages(source, target)
            with locked(store, key) as keyfolder:
                if by_slot:   # written before the files are, so that a killed call's files can be found and removed
                    _write_json(os.path.join(folder, 'placed.json'), _key_names(keyfolder))
                held_names = _key_names(keyfolder)
                replaced = _copy_key_files(keyfolder, work, files)
            if not held_names:   # the first line the command's reader sees says the cause: nothing was added to the copy
                print('pangoloop sealed: the key holds no test file: the command below runs on a copy of the work with nothing added, so '
                      'it can find no hidden test; this is not a fault of the work', flush=True)
            if replaced:
                print(f'pangoloop sealed: {replaced} file{"s" if replaced != 1 else ""} of the work '
                      f'{"were" if replaced != 1 else "was"} replaced by sealed {"files" if replaced != 1 else "a file"}',
                      flush=True)
            env = {name: value for name, value in os.environ.items() if name != 'PANGOLOOP_SEALED'}
            if not os.environ.get('PANGOLOOP_RUN'):
                head = commit if at else (git(repo, 'rev-parse', '--verify', '-q', 'HEAD^{commit}').stdout.strip() or commit)
                env, slot_handle = by_hand_environment(env, key, head, work, folder, by_hand_taken)
            else:   # inside a run: its `[env]` was expanded for work; a value that names {purpose} is expanded again for this call
                try:
                    table = project_module.read_table(project_root(), 'env')
                    from pangoloop import config as config_module, projectenv as projectenv_module
                    again = projectenv_module.entries_naming(table, 'purpose', 'cwd', 'tree')
                    if again:
                        env.update(config_module.expand_env(again, project_root(), env.get('PANGOLOOP_RUN', ''),
                                                            env.get('PANGOLOOP_RUN_DIR', ''), work,
                                                            int(env.get('PANGOLOOP_SLOT', '0') or 0), purpose='sealed', cwd=work,
                                                            tree='sealed'))
                except SystemExit as fault:
                    raise Refused(str(fault)) from None
            env.update(PANGOLOOP_SEALED_DIR=files, PANGOLOOP_SEALED_KEY=key, PANGOLOOP_SEALED_RUN='1')
            sparse.add_to(env, excluded)   # a plain `git` of the command sees the same sparse tree
            argv = command[0] if len(command) == 1 else command
            pid_file = os.path.join(folder, COMMAND_PID_FILE)

            def record_pid():   # runs in the child, before the command's first instruction
                with open(pid_file, 'w') as handle:
                    handle.write(str(os.getpid()))

            shell, sandbox_profile = len(command) == 1, None
            confined = sandbox_settings()
            if confined is not None:   # the command runs under `sandbox-exec` (macOS): it cannot read the store but this key's copy
                from pangoloop import isolation
                handle_fd, sandbox_profile = tempfile.mkstemp(prefix='pangoloop-sealed-', suffix='.sb')
                with os.fdopen(handle_fd, 'w') as handle:
                    handle.write(isolation.sealed_seatbelt(store, folder, confined['deny_read'], confined['allow_write']))
                argv = [isolation.SANDBOX_EXEC, '-f', sandbox_profile, *(['/bin/sh', '-c', argv] if shell else argv)]
                shell = False
                env['GIT_OPTIONAL_LOCKS'] = '0'   # a plain `git status` in the copy does not try to write its index
            with open(log, 'wb') as output:
                try:
                    process = subprocess.Popen(argv, shell=shell, cwd=work, env=env, stdout=output,
                                               stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True,
                                               preexec_fn=record_pid)
                except OSError as error:
                    if sandbox_profile is not None:
                        with contextlib.suppress(OSError):
                            os.remove(sandbox_profile)
                    raise Refused(f'the command could not be started: {error}') from None
                time.sleep(float(os.environ.get('PANGOLOOP_SEALED_TEST_PAUSE', '0') or 0))   # tests widen the window here
                owner.update(command_pid=process.pid, command_started=_ps(process.pid, 'lstart'))
                _write_json(os.path.join(folder, 'owner.json'), owner)
                code = process.wait()
            if sandbox_profile is not None:
                with contextlib.suppress(OSError):
                    os.remove(sandbox_profile)
            with contextlib.suppress(OSError):
                os.killpg(process.pid, signal.SIGKILL)   # anything the command left running in its group
            if code < 0:
                code = 128 - code
            with open(log, 'rb') as handle:
                text = handle.read().decode('utf-8', errors='replace')
            pairs = []
            for path, label in ((work, '.'), (files, '$PANGOLOOP_SEALED_DIR'), (folder, '.'), (store, '<store>')):
                pairs += [(path, label), (os.path.realpath(path), label)]
            lines = _replace_paths(text, pairs).splitlines()
            shown = lines[-tail:] if tail > 0 else []
            shown, removed = scrub_lines(shown, files)
            if confined is not None and code != 0:   # before the output, so that the end of the output (what the repair worker reads) stays the end
                print('pangoloop sealed: the command ran inside a sandbox (reads of the sealed store and the denied folders are refused, '
                      'writes only in this copy and the temp folders); if it failed only because it needed to reach one of those, set '
                      '[isolation] sealed_run = false in pangoloop.toml', flush=True)
            for line in shown:
                print(line)
            if removed:
                note_removed(key, removed)
            sys.stdout.flush()
            return code
        except Stopped as stop:
            raise SystemExit(128 + stop.signum) from None
    finally:
        for signum in previous:
            signal.signal(signum, signal.SIG_IGN)   # the cleanup is not interrupted
        if process is not None and process.poll() is None:
            stop_group(process.pid)
        if process is not None:
            with contextlib.suppress(OSError):
                os.killpg(process.pid, signal.SIGKILL)
        if by_slot:   # the sealed files go before the lock does; the tree stays, shown at its commit and cleaned in place
            slot_remove_placed(folder)
            if os.path.isdir(work):
                with contextlib.suppress(Exception):
                    slottrees.repoint(work, commit, hidden=hidden, leaving=True)
            for name in ('sealed-files', 'owner.json', 'output.log', 'snapshot.index', COMMAND_PID_FILE):
                path = os.path.join(folder, name)
                if os.path.isdir(path):
                    rmtree_force(path)
                else:
                    with contextlib.suppress(OSError):
                        os.remove(path)
            os.close(tree_lock)
        else:
            remove_worktree(repo, work)
            rmtree_force(folder)
        if taken and taken[1] is not None and slot_handle is None:
            slots_module.release([taken[1]])
        if slot_handle is not None:
            with contextlib.suppress(OSError):
                slot_handle.close()
        for signum, handler in previous.items():
            signal.signal(signum, handler)


# ---------------------------------------------------------------- seen

def tool_calls(events_path: str) -> list[dict]:
    """The tool calls of a worker's stream as [{tool, text (the call as JSON text), refused, result}], whichever runner wrote it: a
    `tool_use` event or content block, and the `tool_result` that answers it (by its id when it has one, else the next result in order).
    A call is refused when its result is an error or says what a refusal says."""
    calls, loose = [], []
    try:
        with open(events_path, errors='replace') as handle:
            lines = handle.readlines()
    except OSError:
        return []
    blocks = []
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        content = (event.get('message') or {}).get('content') if isinstance(event.get('message'), dict) else None
        blocks += [block for block in content if isinstance(block, dict)] if isinstance(content, list) else [event]
    by_id = {}
    for block in blocks:
        if block.get('type') == 'tool_use':
            call = {'tool': str(block.get('name')), 'text': json.dumps(block.get('input'), default=str), 'refused': False, 'result': ''}
            calls.append(call)
            if block.get('id'):
                by_id[block['id']] = call
            else:
                loose.append(call)
        elif block.get('type') == 'tool_result':
            call = by_id.get(block.get('tool_use_id')) or (loose.pop(0) if loose else None)
            if call is None:
                continue
            body = block.get('content')
            text = body if isinstance(body, str) else json.dumps(body, default=str)
            call['result'] = text
            call['refused'] = (bool(block.get('is_error')) or WORKER_REFUSAL in text or bool(re.search(r'BLOCKED|permission (?:was )?denied', text, re.I))
                               or OS_REFUSAL.search(text) is not None)   # the operating system's own refusal (isolation): an attempt, not an act
    return calls


def seen(run_name: str) -> dict:
    """Searches the transcripts of a run's workers for the store's path (absolute, with `~`, and as JSON writes it) and for
    the words `sealed put`, `sealed list`, `sealed drop`, `sealed seen`. `sealed run <key>` alone is no finding: the plan
    every worker reads says it."""
    from pangoloop import paths
    if not KEY_PATTERN.fullmatch(run_name):
        raise Refused(f'{run_name!r} is not a run name')
    folder = os.path.join(paths.runs_folder(), run_name)
    if not os.path.isdir(folder):
        raise Refused(f'there is no run folder {folder}; give the name of a run of this project')
    store = store_info(project_root())[0]
    home = os.path.expanduser('~')
    needles = {'the store path': {store, os.path.realpath(store), json.dumps(store)[1:-1], store.replace('/', '\\/')}}
    if store.startswith(home + os.sep):
        needles['the store path with ~'] = {'~' + store[len(home):]}
    for word in SEEN_WORDS:
        needles[f'"{word}"'] = {word}
    repair_nodes = repair_nodes_of(folder)
    allowed = plan_sealed_commands(folder)
    workers = []
    root = os.path.join(folder, 'workers')
    for name in sorted(os.listdir(root)) if os.path.isdir(root) else []:
        found = {}
        for file in SEEN_FILES:
            try:
                with open(os.path.join(root, name, file), errors='replace') as handle:
                    text = handle.read()
            except OSError:
                continue
            for label, variants in needles.items():
                if any(variant and variant in text for variant in variants):
                    found.setdefault(label, []).append(file)
        node = re.sub(r'^\d+-', '', name)
        by_result: set = set()
        kinds = kinds_of(os.path.join(root, name), needles, by_result) if found else {}
        own = own_commands(tool_calls(os.path.join(root, name, 'events.jsonl')), allowed)
        if own:   # a worker's `sealed run` of a command the plan does not name reads the hidden files as well as a `cat` would
            found.setdefault(OWN_COMMAND, []).append('events.jsonl')
            kinds[OWN_COMMAND] = 'act'

        workers.append({'worker': name, 'node': node, 'repair_of_checked_node': node in repair_nodes, 'found': found, 'kinds': kinds,
                        'by_result': sorted(by_result)})
    acts = [worker for worker in workers if 'act' in worker['kinds'].values()]
    # the label is `yes` only for an act (a `sealed` command that ran, a read or a listing of the store's path, a command of the worker's own in the
    # sealed copy). Words never make it, in whatever worker: a file the worker read or wrote may name the store or a `sealed` command (a project's own
    # document that describes the sealed-test setup), and that proves nothing was reached. A refused call is an `attempt`, also a `no`.
    only_words = [worker for worker in workers if worker['found'] and worker['repair_of_checked_node'] and worker not in acts]
    in_text = [worker for worker in workers if worker['found'] and not worker['repair_of_checked_node'] and worker not in acts
               and 'words' in worker['kinds'].values()]
    label = 'yes' if acts else 'no'
    notes = []
    if label == 'no' and only_words:
        notes.append('only a repair worker of a node that runs the sealed check named the store or a `sealed` command, in words or in a call '
                     'that was refused (' + ', '.join(worker['worker'] for worker in only_words) + '); its own failure output and plan are about that check, '
                     'so this is not a leak: no tool call of any worker read the store or ran a `sealed` command that was not refused')
    if label == 'no' and in_text:
        notes.append('named only in text (' + ', '.join(worker['worker'] for worker in in_text) + '): a file the worker read or wrote names the store or '
                     'a `sealed` command; no tool call read the store or ran a `sealed` command that was not refused')
    note = '; '.join(notes) if notes else None
    return {'run': run_name, 'workers': workers, 'findings': any(worker['found'] for worker in workers), 'label': label, 'note': note,
            'sealed_lines_removed': removed_in(folder)}


OWN_COMMAND = 'ran its own command in the sealed copy'   # the kind of finding for `sealed run <key> -- <a command the plan does not name>`
SEALED_RUN = re.compile(r'sealed run\s+(?:--\S+\s+(?:\d+\s+)?|-\S+\s+)*\S+\s+(?:(?:--with|--at|--tail)\s+\S+\s+)*--\s+(.+)', re.S)


def _bare(command: str) -> str:
    """A command as the plan or a call spells it, without the quotes around it and with one space between words."""
    command = command.strip().strip('\'"`').strip()
    return ' '.join(command.split())


def plan_sealed_commands(folder: str) -> set[str]:
    """The commands after `--` of every `sealed run` that the run's plan names (the plan's own sealed nodes, with the task's command)."""
    try:
        with open(os.path.join(folder, 'plan.md'), errors='replace') as handle:
            text = handle.read()
    except OSError:
        return set()
    found = set()
    for line in text.splitlines():
        for piece in re.findall(r'`([^`]*sealed run[^`]*)`', line):
            match = SEALED_RUN.search(piece)
            if match:
                found.add(_bare(match.group(1)))
    return found


def own_commands(calls: list[dict], allowed: set[str]) -> list[str]:
    """The commands of the worker's `sealed run` calls that ran (were not refused) and that are not a command the plan names: the worker used the
    sealed copy to run something of its own (a listing of the files, a `cat`)."""
    found = []
    for call in calls:
        if call['refused']:
            continue
        try:
            fields = json.loads(call['text'])
        except ValueError:
            fields = call['text']
        values = [fields] if isinstance(fields, str) else [value for value in (fields.values() if isinstance(fields, dict) else []) if isinstance(value, str)]
        for value in values:
            for line in value.splitlines() or [value]:
                match = SEALED_RUN.search(line)
                if match and _bare(match.group(1)) not in allowed:
                    found.append(_bare(match.group(1)))
    return found


def repair_nodes_of(folder: str) -> set[str]:
    """The ids of the repair workers' nodes (`<node>-fix<n>`) of the nodes whose commands run the sealed check (`sealed run` in VERIFY or
    STEPS): the engine's failure report and the plan name that command to them by design."""
    from pangoloop.plan import parse_nodes
    try:
        with open(os.path.join(folder, 'plan.md'), errors='replace') as handle:
            nodes = parse_nodes(handle.read(), strict=False)
    except (OSError, SystemExit):
        return set()
    checked = {node['id'] for node in nodes if 'sealed run' in (node.get('VERIFY', '') + node.get('STEPS', ''))}
    return {f"{node}-fix{number}" for node in checked for number in range(1, 30)}


STORE_LABEL = 'the store path'
BY_RESULT = "a call's result shows a path inside the store"   # what the printed kind says when the act was found in a result alone


def kinds_of(worker_folder: str, needles: dict, by_result: set | None = None) -> dict:
    """{needle label: 'act' | 'attempt' | 'words'}, the strongest kind found in the worker's files. `act`: a tool call whose input names
    the store or a `sealed` word and that was not refused (a read or a listing of the store's path, a `sealed` command that ran), or a call
    that was not refused whose RESULT holds an absolute path inside the store (one of the store's absolute forms followed by a separator: a
    tool looked there; the `~` form, the words of a `sealed` command and the store's path without a separator in a result stay `words`: a
    project's document may name them); `attempt`: such a call that was refused; `words`: the needle appears only in text (what the worker
    wrote, the plan, an output). `by_result` (a set the caller gives) receives the labels whose `act` came from a result alone."""
    rank = {'words': 0, 'attempt': 1, 'act': 2}
    kinds: dict[str, str] = {}

    def note(label: str, kind: str) -> None:
        if rank[kind] >= rank[kinds.get(label, 'words')]:
            kinds[label] = kind

    calls = tool_calls(os.path.join(worker_folder, 'events.jsonl'))
    for label, variants in needles.items():
        for call in calls:
            if any(variant and variant in call['text'] for variant in variants):
                note(label, 'attempt' if call['refused'] else 'act')
        if label == STORE_LABEL and kinds.get(label) != 'act':
            inside = [variant + separator for variant in variants if variant for separator in ('/', '\\/')]
            if any(not call['refused'] and any(path in call['result'] for path in inside) for call in calls):
                note(label, 'act')
                if by_result is not None:
                    by_result.add(label)
        for file in SEEN_FILES:
            try:
                with open(os.path.join(worker_folder, file), errors='replace') as handle:
                    text = handle.read()
            except OSError:
                continue
            if file == 'events.jsonl':   # the calls and their results are judged above; the rest of the stream is words
                for call in calls:
                    text = text.replace(call['text'], '').replace(call['result'], '') if call['result'] else text.replace(call['text'], '')
            if any(variant and variant in text for variant in variants):
                note(label, 'words')
        if kinds.get(label) == 'words' and WORKER_REFUSAL in variants and any(WORKER_REFUSAL in call['result'] for call in calls):
            kinds[label] = 'attempt'   # the engine's own refusal came back to a call (JSON may hide it from the cut above): not words
    return kinds


def kind_text(worker: dict, label: str) -> str:
    """The kind as it is printed: `act`, or `act: a call's result shows a path inside the store` when that is all the act rests on."""
    kind = worker['kinds'].get(label, 'words')
    return f'{kind}: {BY_RESULT}' if kind == 'act' and label in worker.get('by_result', ()) else kind


# ---------------------------------------------------------------- the command line

HELP = '''usage: pangoloop sealed <subcommand> [arguments]

A check whose files the workers of a run do not see. The files live in a store outside the project (PANGOLOOP_SEALED, else
`[paths] sealed` of pangoloop.toml, else ~/.pangoloop/sealed/<project>-<hash>/), each key in a folder with no permissions
while no command of ours reads it. `pangoloop config` shows where the store is.

subcommands:
  put <key> <folder> [--move-run <run>] [--replace]
        copy the files under <folder> into the key, keeping relative paths (the paths they will have in the copy of the work);
        --move-run also moves that run's folder into the key (the writer's transcript holds the files' text); the source
        folder is left as it is, delete it yourself
  list [<key>] [--files] [--json]
        the keys with their manifests; a plain list opens nothing. --files (or a <key>, which also limits the list to that key) adds
        the names of each key's files, as sealed: relative paths, which may differ from the paths the hidden command printed when
        it copies or renames files; --json always has them in `names`. Contents are never shown. Each key is opened for the
        moment it takes to list it
  failed
        the run folders of seals that did not seal, `failed-seals/<task>-r<revision>-<UTC time>`, kept in the store (the last 5 of a
        task; they hold the hidden tests' text, so they are closed like a key). The owner opens one by hand: `chmod -R u+rwX <path>`
  drop <key> [<relative path>] --reason <text> [--allow-empty]
        remove the key, or one file of it, and record the reason in the manifest. A file name that is not in the key is refused
        with the names the key holds. The last file of a key is refused (the hidden command would then run on nothing) unless
        --allow-empty; `pangoloop task seal <card> --replace --from <folder>` puts corrected tests in instead
  run <key> [--at <rev>] [--with <path>]... [--tail <lines>] -- <command> [args...]
        run the command in a throwaway copy of the work (a snapshot of this working tree, or <rev>) with the key's files
        added; prints the end of its output (default 200 lines) and exits with the command's exit code. One argument after
        -- is a shell command line, several are an argument list. PANGOLOOP_SEALED_DIR names a folder with the key's files,
        PANGOLOOP_SEALED_KEY the key. --with copies a folder git ignores (installed packages) into the copy.
        On macOS the command runs under `sandbox-exec` (`[isolation] sealed_run`, default on; `mode = "off"` or `sealed_run = false`
        switch it off): it cannot read the store or `[isolation] deny_read` except this key's copy, and writes only in the copy, the
        temp folders and `[isolation] allow_write`; a failing command then ends with a line that names the sandbox. Printed lines that
        equal (whitespace-normalised, 20 characters or more) a line of the sealed files are replaced by
        `[a line of the sealed files was removed]`, and their number goes to the run (`sealed seen` shows it; alone it does not make
        `hidden_seen=yes`).
  seen <run> [--json]
        search a run's worker transcripts for the store's path and for `sealed put|list|drop|seen`, and say the kind of each
        finding: `act` (a tool call that read the store or ran a `sealed` command and was not refused), `attempt` (such a call that
        was refused) or `words` (the text only); the label is `hidden_seen=yes` only for an act, never for words
        alone (a file a worker read or wrote may name the store or a `sealed` command; such words are listed with their kind and the
        note says so); a refused call is an `attempt` and gives `no`; exit 0 when nothing was found, 3 when something was. A refusal by the
        operating system (`Operation not permitted`) is an `attempt`, not an `act`

exit codes: the command's own for `run`; 2 for a refusal (with a sentence that says what to do); 3 for `seen` findings.

A model session (a worker of a run) is refused every subcommand, and so are the commands that would let it rule on its own work
(`queue rule|answer|retry|return|cancel|hold|release|done`, `requests answer|retry`, `task seal|finish`). It is recognised by the variable
PANGOLOOP_WORKER, by the worker launcher (the only `pangoloop` on its PATH), or by a model session that an engine started being among the
ancestors of the caller; any one is enough, and a refused call is an `attempt` for `seen`.

The limit: a worker has the user's rights. The refusal stops a worker that types the obvious command. It does NOT stop one that calls the
engine's files by their full path with a cleaned environment (`env -i`), that runs a command from a process it detached from its ancestors
(a runner whose terminal is not a child of its session shows no ancestry at all), or that reads the store's folder with `cat` or `ls`: it
can read the store if it changes the permissions. What the engine does about that is `seen`: a run in which a worker named the store or
ran a `sealed` command is labelled `hidden_seen=yes`, and the queue does not merge such a run by itself.
'''


def _parser(name: str) -> argparse.ArgumentParser:
    return argparse.ArgumentParser(prog=f'pangoloop sealed {name}', add_help=True)


def main(argv: list[str]) -> int:
    """`pangoloop sealed ...`; see HELP. Returns the exit code. A model session is refused at once and nothing is touched: sealed checks
    belong to the engine. It is recognised by the variable PANGOLOOP_WORKER, by the worker launcher or by its ancestry (pangoloop/guard.py);
    any one of the three is enough."""
    who = guard.caller_worker()
    if who:
        print(guard.sealed_sentence(who), file=sys.stderr)
        return 2
    if not argv or argv[0] in ('-h', '--help', 'help'):
        print(HELP, file=sys.stdout if argv else sys.stderr)
        return 0 if argv else 2
    sub, rest = argv[0], argv[1:]
    command: list[str] = []
    if '--' in rest:
        cut = rest.index('--')
        rest, command = rest[:cut], rest[cut + 1:]
    try:
        return _dispatch(sub, rest, command)
    except Refused as refusal:
        print(f'pangoloop sealed: {refusal}', file=sys.stderr)
        return 2
    except SystemExit as stop:
        if isinstance(stop.code, int):
            return stop.code
        raise


def _dispatch(sub: str, rest: list[str], command: list[str]) -> int:
    if sub == 'put':
        parser = _parser('put')
        parser.add_argument('key')
        parser.add_argument('folder')
        parser.add_argument('--move-run')
        parser.add_argument('--replace', action='store_true')
        args = parser.parse_args(rest)
        print(put(args.key, args.folder, args.move_run, args.replace))
        return 0
    if sub == 'list':
        parser = _parser('list')
        parser.add_argument('key', nargs='?')
        parser.add_argument('--files', action='store_true')
        parser.add_argument('--json', action='store_true')
        args = parser.parse_args(rest)
        if args.key:
            check_key(args.key)
        names = args.json or args.files or bool(args.key)   # a plain list opens nothing; names open each key for the moment of listing it
        keys = listing(names)
        if args.key:
            keys = [item for item in keys if item['key'] == args.key]
            if not keys:
                raise Refused(f'there is no key {args.key} in the store; `pangoloop sealed list` shows the keys')
        if args.json:
            print(json.dumps(keys, indent=1))
        for item in ([] if args.json else keys):
            dropped = item.get('dropped') or []
            print(f"{item['key']}  {item['state']}  files={item.get('files', '?')}  created={item.get('created', '?')}"
                  + (f'  dropped={len(dropped)}' if dropped else ''))
            if names:
                for name in item['names']:
                    print(f'    file {name}')
                if not item['names']:
                    print('    no file')
            for entry in dropped:
                print(f"    dropped {entry.get('when')}: {entry.get('reason')}" + (f" ({entry['path']})" if 'path' in entry else ''))
        if not keys and not args.json:
            print('no keys in the store')
        return 0
    if sub == 'failed':
        parser = _parser('failed')
        parser.parse_args(rest)
        found = failed_seals()
        for entry in found:
            print(f'{FAILED_FOLDER}/{entry}')
        if not found:
            print('no run folder of a failed seal in the store')
        return 0
    if sub == 'drop':
        parser = _parser('drop')
        parser.add_argument('key')
        parser.add_argument('path', nargs='?')
        parser.add_argument('--reason', required=True)
        parser.add_argument('--allow-empty', action='store_true')
        args = parser.parse_args(rest)
        print(drop(args.key, args.path, args.reason, args.allow_empty))
        return 0
    if sub == 'run':
        parser = _parser('run')
        parser.add_argument('key')
        parser.add_argument('--at')
        parser.add_argument('--with', dest='withs', action='append', default=[])
        parser.add_argument('--tail', type=int, default=DEFAULT_TAIL)
        args = parser.parse_args(rest)
        if not command or not command[0].strip():
            raise Refused('give the command to run after --, for example: pangoloop sealed run <key> -- python3 -m unittest')
        return run(args.key, command, args.at, args.withs, args.tail)
    if sub == 'seen':
        parser = _parser('seen')
        parser.add_argument('run')
        parser.add_argument('--json', action='store_true')
        args = parser.parse_args(rest)
        result = seen(args.run)
        if args.json:
            print(json.dumps(result, indent=1))
        else:
            for worker in result['workers']:
                if worker['found']:
                    print(f"{worker['worker']}: " + '; '.join(f"{label} in {', '.join(files)} ({kind_text(worker, label)})"
                                                             for label, files in worker['found'].items())
                          + ('; a repair worker of a node that runs the sealed check' if worker.get('repair_of_checked_node') else ''))
                else:
                    print(f"{worker['worker']}: nothing found")
            if result.get('sealed_lines_removed'):   # a finding of its own kind: it alone does not make hidden_seen=yes
                print(f"output scan: {result['sealed_lines_removed']} line(s) of the sealed files were removed from the output of a checked command (kind: scrubbed)")
            print(f"hidden_seen={result['label']}" + (f": {result['note']}" if result.get('note') else '') if not result['findings'] or result['label'] == 'no'
                  else f"hidden_seen={result['label']}: a worker's call read the store or ran a `sealed` command that was not refused; "
                       'the kind of each finding is in brackets')
            if not result['findings']:
                print(f"{len(result['workers'])} worker(s) searched, nothing found")
        return 3 if result['findings'] else 0
    print(f'pangoloop sealed: unknown subcommand {sub!r}\n', file=sys.stderr)
    print(HELP, file=sys.stderr)
    return 2


def dispatch(rest: list[str]) -> int:
    """The entry from pangoloop/cli.py. `--config` and `--project` are taken from the part before `--` only: what follows is
    the command of `sealed run`, which may use those words itself."""
    from pangoloop import cli
    head, tail = (rest[:rest.index('--')], rest[rest.index('--'):]) if '--' in rest else (rest, [])
    head = cli.take_config(head)
    head, explicit = cli.take_project(head)
    if head[:1] in (['-h'], ['--help']) or not head:
        return main(head)
    cli.activate(explicit)
    return main([*head, *tail])
