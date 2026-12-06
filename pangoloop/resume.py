"""Resuming a run that ended before it was verified (added 2026-11-19).

Three things live here, apart from the engine's loop (pangoloop/graph.py):

  - the state file `<run>/state.json`, which the engine rewrites atomically at every transition (a node starts, a worker
    starts or ends, a node is integrated, a review or acceptance round ends, a request opens or is answered), and the
    lock `<run>/lock.json` (process id and start time) that says a process is running the folder;
  - the checkpoints: after a node's work is accepted (and after every fix round of a review or an acceptance) the
    work as it stands is recorded as a commit in a chain of its own, `refs/pangoloop/<run>/tip`, made with a temporary
    index so that neither the branch, nor the real index, nor the working files are touched. A node's `commit` in the
    state is such a commit; git, not the state file, says whether it still stands (it must be an ancestor of the tip);
  - `begin`: what a resume checks, what it trusts, what it sets aside and what it hands to the engine.

Per-node state is a dictionary that may gain fields; the folders and branches a node used are lists (`worktrees`).
"""
import contextlib
import contextvars
import datetime
import fcntl
import json
import os
import random
import re
import shutil
import subprocess
import time

from pangoloop import children
from pangoloop.plan import kind_of

STATE_FILE = 'state.json'
LOCK_FILE = 'lock.json'
SOURCE_FILE = 'plan.source.md'    # the plan file as given, before the placeholders were replaced (`pangoloop resume` reads it)
STATE_VERSION = 1
NODE_STATUSES = ('pending', 'running', 'integrating', 'accepted', 'failed')
CHECK_EXCLUDED_ROLES = ('build', 'script', 'human')   # every other role only checks (or repairs) the accepted work
GUARDED_FIELDS = ('TASK', 'SCOPE', 'VERIFY', 'write_scope', 'STEPS', 'steps_file', 'steps_file_format', 'answer_check')


def stamp() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def refuse(message: str):
    """A refusal of a resume: the message goes to standard error and the exit status is 2 (cli.main)."""
    raise SystemExit(f'pangoloop: cannot resume: {message}')


def read_json(path: str):
    try:
        with open(path) as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return None


def write_json(path: str, data) -> None:
    temp = f'{path}.tmp'
    with open(temp, 'w') as handle:
        json.dump(data, handle, indent=1)
    os.replace(temp, path)   # never a half-written file, even when the process is killed in the middle


def read_state(folder: str) -> dict | None:
    data = read_json(os.path.join(folder, STATE_FILE))
    return data if isinstance(data, dict) and data.get('version') == STATE_VERSION else None


def write_state(folder: str, state: dict) -> None:
    write_json(os.path.join(folder, STATE_FILE), state)


# ---------------------------------------------------------------- the lock

def _ps(pid: int, field: str) -> str:
    try:
        return subprocess.run(['ps', '-o', f'{field}=', '-p', str(pid)], capture_output=True, text=True).stdout.strip()
    except OSError:
        return ''


_LIVENESS = contextvars.ContextVar('pangoloop_liveness', default=None)
TABLE = 'table'   # the key under which a memo keeps the table of processes (a string: no process id is one)


@contextlib.contextmanager
def liveness_memo():
    """Inside this block `process_alive` asks about each (process id, start time) once, and the machine's processes are listed by one
    `ps` for the whole block: the answer of the first question is the answer of the later ones. For the making of one document that asks
    about the same engines in many places (`queue status`, the page's document); it ends with the block, and nothing outside it is
    given an answer from before. Code that waits for a process to die by asking again must not run inside it. Nested blocks share the
    outer one. It belongs to the thread (context) that opened it."""
    if _LIVENESS.get() is not None:
        yield
        return
    token = _LIVENESS.set({})
    try:
        yield
    finally:
        _LIVENESS.reset(token)


def _process_table() -> dict:
    """{process id: (stat, start time)} of every process, from one `ps` (empty when `ps` cannot be run: each process is then asked
    for by itself)."""
    try:
        text = subprocess.run(['ps', '-axo', 'pid=,stat=,lstart='], capture_output=True, text=True).stdout
    except OSError:
        return {}
    table = {}
    for line in text.splitlines():
        parts = line.split(None, 2)
        if len(parts) == 3 and parts[0].isdigit():
            table[int(parts[0])] = (parts[1], parts[2].strip())
    return table


def process_alive(pid, started: str | None = None) -> bool:
    """True when `pid` is a live process (not a zombie) and, if its start time was recorded, the same one (asked once per block of
    `liveness_memo`, when inside one)."""
    memo = _LIVENESS.get()
    if memo is None:
        return _alive(pid, started)
    key = (pid, started)
    if key not in memo:
        memo[key] = _alive(pid, started, memo)
    return memo[key]


def _alive(pid, started: str | None, memo: dict | None = None) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    if memo is not None:
        if TABLE not in memo:
            memo[TABLE] = _process_table()
        found = memo[TABLE].get(pid)
        if found:   # the listing is of the moment of the first question of the block; a process it does not hold is asked for itself
            return not found[0].startswith('Z') and not (started and found[1] not in ('', started))
    status = _ps(pid, 'stat')
    if not status or status.startswith('Z'):
        return False
    return not (started and _ps(pid, 'lstart') not in ('', started))   # a reused process id is another process


def acquire_lock(folder: str) -> str | None:
    """Takes the folder's lock. Refuses (exit 2) when a live process holds it; a lock whose process is gone is stale and
    is taken over, and the returned sentence says so (None when there was none). A lock of this very process is a
    leftover of an earlier engine object in it and is taken over too."""
    path = os.path.join(folder, LOCK_FILE)
    info = {'pid': os.getpid(), 'started_at': stamp(), 'process_started': _ps(os.getpid(), 'lstart')}
    note = None
    for _ in range(3):
        try:
            handle = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError:
            held = read_json(path)
            held = held if isinstance(held, dict) else {}
            pid = held.get('pid')
            if pid != os.getpid() and process_alive(pid, held.get('process_started')):
                refuse(f"the run is being run by process {pid} (started {held.get('started_at')}); "
                       'stop it first, or wait until it ends')
            note = (f"the lock of process {pid} (started {held.get('started_at')}) is stale, that process is gone; "
                    'taken over')
            try:
                os.remove(path)
            except FileNotFoundError:
                pass
            continue
        with os.fdopen(handle, 'w') as out:
            json.dump(info, out)
        return note
    refuse('the run folder is locked by a process that keeps appearing; try again')


def release_lock(folder: str) -> None:
    path = os.path.join(folder, LOCK_FILE)
    held = read_json(path)
    if isinstance(held, dict) and held.get('pid') == os.getpid():
        try:
            os.remove(path)
        except OSError:
            pass


# ---------------------------------------------------------------- git

GIT_TRIES = 5   # a command that failed only because another git process holds a lock is tried this many times


def lock_contention(message: str) -> bool:
    """True when git's complaint is only a lock another git process holds: it could not create a `.lock` file, could not lock
    a ref, or could not lock the configuration file. Anything else is a real failure."""
    return (('Unable to create' in message and '.lock' in message) or 'cannot lock ref' in message
            or 'could not lock config file' in message or half_made_entry(message))


def half_made_entry(message: str) -> bool:
    """True when git's complaint is that it met a worktree entry of the repository that another git is making or removing at this
    moment: `failed to read .git/worktrees/b/commondir` (or gitdir, HEAD) and `Invalid path '.../worktrees/b...'`. Git has no
    lock for entries, and every command that lists the worktrees (`worktree add` and `remove`, `branch`, ...) reads all of them
    (it shows with several runs at once on a loaded machine)."""
    return bool(re.search(r'failed to read \S*worktrees/[^/\s]+/(commondir|gitdir|HEAD)', message)
                or re.search(r"Invalid path '[^']*worktrees/", message))


# ---------------------------------------------------------------- the lock of the worktree entries

ENTRY_LOCK_FILE = 'pangoloop-worktrees.lock'   # in the repository's COMMON git folder, so that runs with other runs folders share it
ENTRY_LOCK_SECONDS = 120.0
ENTRY_LOCK_ENABLED = True    # a test-only switch: the stress test turns it off to show that it is the lock that keeps the entries whole
_COMMON_DIRS: dict = {}
# git subcommands that make, remove, move or repair a worktree entry (or a branch, which checks the entries), and those that only
# read every entry: the first take the lock alone, the second together
ENTRY_WRITERS = {('worktree', 'add'), ('worktree', 'remove'), ('worktree', 'move'), ('worktree', 'repair'), ('worktree', 'prune'),
                 ('worktree', 'lock'), ('worktree', 'unlock')}
ENTRY_READERS = {'branch', 'checkout', 'switch', 'rebase', 'gc', 'prune', 'repack', 'worktree'}


def git_words(command: list[str]) -> list[str]:
    """The subcommand and its arguments of a git command line, without `git` and the options before the subcommand."""
    words = list(command[1:]) if command and os.path.basename(str(command[0])) == 'git' else list(command)
    while words and words[0].startswith('-'):
        words = words[2:] if words[0] in ('-c', '-C') else words[1:]
    return words


def entry_access(command: list[str]) -> str | None:
    """`exclusive` for a command that changes the worktree entries (and `branch` with -d, -D, -m, -M, -c, -C), `shared` for one
    that reads all of them, else None."""
    words = git_words(command)
    if not words:
        return None
    if (words[0], words[1] if len(words) > 1 else '') in ENTRY_WRITERS:
        return 'exclusive'
    if words[0] == 'branch' and any(word in ('-d', '-D', '-m', '-M', '-c', '-C', '--delete', '--move', '--copy') for word in words[1:]):
        return 'exclusive'
    return 'shared' if words[0] in ENTRY_READERS else None


def common_dir(cwd) -> str | None:
    """The repository's common git folder (where `worktrees/` is), or None when `cwd` is in no repository. Cached by folder."""
    try:
        key = os.path.realpath(cwd or os.getcwd())
    except OSError:
        return None
    if key not in _COMMON_DIRS:
        done = subprocess.run(['git', 'rev-parse', '--git-common-dir'], cwd=key, capture_output=True, text=True) \
            if os.path.isdir(key) else None
        found = done.stdout.strip() if done and done.returncode == 0 else ''
        if not found:
            return None
        _COMMON_DIRS[key] = found if os.path.isabs(found) else os.path.normpath(os.path.join(key, found))
    return _COMMON_DIRS[key]


class EntryLockTimeout(RuntimeError):
    pass


@contextlib.contextmanager
def entry_lock(cwd, access: str = 'exclusive', seconds: float | None = None):
    """Holds the cross-process lock of the worktree entries of the repository `cwd` is in, for the `with` block only (one git
    command, never a worker or a check). An `fcntl.flock` on `<common git folder>/pangoloop-worktrees.lock`; `shared` holders
    exclude only `exclusive` ones. Waits up to `seconds` (ENTRY_LOCK_SECONDS), then raises EntryLockTimeout naming the file.
    Does nothing outside a repository or when the test-only switch ENTRY_LOCK_ENABLED is off."""
    common = common_dir(cwd) if ENTRY_LOCK_ENABLED else None
    if not common or not os.path.isdir(common):
        yield
        return
    path = os.path.join(common, ENTRY_LOCK_FILE)
    handle = os.open(path, os.O_CREAT | os.O_RDWR, 0o644)
    try:
        wanted = fcntl.LOCK_EX if access == 'exclusive' else fcntl.LOCK_SH
        limit = ENTRY_LOCK_SECONDS if seconds is None else seconds
        deadline = time.time() + limit
        while True:
            try:
                fcntl.flock(handle, wanted | fcntl.LOCK_NB)
                break
            except OSError:
                if time.time() > deadline:
                    raise EntryLockTimeout(f'the lock {path} of the worktree entries was not free in {limit:g} seconds; '
                                           'another run or git holds it (the system frees it when that process ends)') from None
                time.sleep(0.01 + random.uniform(0, 0.02))
        yield
    finally:
        os.close(handle)   # closing the file releases the flock


def run_git(command: list[str], **kwargs) -> subprocess.CompletedProcess:
    """`subprocess.run` for a git command, tried again (up to GIT_TRIES times, with a short growing wait) when it failed only
    because of a lock held by another git process. Several engines work in one repository since December 3, 2026 (isolated
    runs), and they meet `index.lock` of the common folder, ref locks and `config.lock`. Any other failure is returned at
    once, as it always was."""
    access = entry_access(command)
    for attempt in range(GIT_TRIES):
        try:
            with entry_lock(kwargs.get('cwd'), access) if access else contextlib.nullcontext():
                done = subprocess.run(command, **kwargs)
        except EntryLockTimeout as error:
            text = f'pangoloop: {error}\n'
            return subprocess.CompletedProcess(command, 1, '' if kwargs.get('text') else b'',
                                               text if kwargs.get('text') else text.encode())
        message = done.stderr.decode(errors='replace') if isinstance(done.stderr, bytes) else (done.stderr or '')
        if done.returncode == 0 or not lock_contention(message):
            return done
        if attempt == GIT_TRIES - 1:
            return explain_lock(done, message)
        time.sleep(0.1 * 2 ** attempt + random.uniform(0, 0.05))
    return done


def lock_file_of(message: str) -> str | None:
    """The path of the lock file git's complaint names (`Unable to create '<path>.lock'`, or the configuration file whose
    `.lock` could not be made), or None."""
    found = re.search(r"Unable to create '([^']+\.lock)'", message) or re.search(r'could not lock config file (\S+?):', message)
    if not found:
        return None
    path = found.group(1)
    return path if path.endswith('.lock') else path + '.lock'


def explain_lock(done: subprocess.CompletedProcess, message: str) -> subprocess.CompletedProcess:
    """The tries are used up and the failure is still a lock: adds to the error which file it is, how old, and what a leftover
    is. The engine never deletes it: it may belong to another run, or to the person (a `.lock` in a run's own worktree entry
    is removed by `resume` and `cleanup`, which know the run is not alive)."""
    path = lock_file_of(message)
    if not path:
        return done
    try:
        age = max(0, int(time.time() - os.stat(path).st_mtime))
        old = f'{age} seconds old' if age < 120 else f'{age // 60} minutes old'
    except OSError:
        old = 'gone by now, so a git process held it a moment ago; try again'
    note = (f'\npangoloop: the lock file {path} is {old}. A lock that is older than a few minutes, with no git process running, '
            'is a leftover of a git that was killed, and may be deleted by hand. The engine does not delete it: it may belong '
            'to another run or to a person.\n')
    stderr = done.stderr + (note.encode() if isinstance(done.stderr, bytes) else note)
    return subprocess.CompletedProcess(done.args, done.returncode, done.stdout, stderr)


def git(cwd: str, *args: str, env: dict | None = None) -> subprocess.CompletedProcess:
    return run_git(['git', '-c', 'user.name=sg', '-c', 'user.email=sg@localhost', '-c', 'core.editor=true', *args],
                   cwd=cwd, capture_output=True, text=True, env=env)


def out(cwd: str, *args: str) -> str:
    return git(cwd, *args).stdout.strip()


def ref_part(run: str) -> str:
    """A run's name as one part of a ref name (every character git might refuse becomes `_`)."""
    return re.sub(r'[^A-Za-z0-9._-]', '_', run)


def ref_name(run: str, repo: str | None = None) -> str:
    """The run's own chain `refs/pangoloop/<run>/tip`. (`repo` is accepted for the callers' sake and not used.)"""
    return 'refs/pangoloop/' + ref_part(run) + '/tip'


def node_branch(run: str, node_id: str) -> str:
    """A build node's branch: `pangoloop/<run>/n/<node id>` (since December 3, 2026; before, `sg/<node id>`, which two runs of
    one plan in one repository shared). A run's name is never reused, so no other run has this name."""
    return f'pangoloop/{ref_part(run)}/n/{node_id}'


def result_branch(run: str) -> str:
    """The default branch that holds an isolated run's result."""
    return f'pangoloop/{ref_part(run)}/result'


def exists(repo: str, sha: str | None) -> bool:
    return bool(sha) and git(repo, 'cat-file', '-e', f'{sha}^{{commit}}').returncode == 0


def is_ancestor(repo: str, older: str | None, newer: str | None) -> bool:
    return bool(older and newer) and git(repo, 'merge-base', '--is-ancestor', older, newer).returncode == 0


def tree_of(repo: str, sha: str) -> str:
    return out(repo, 'rev-parse', f'{sha}^{{tree}}')


def work_tree(repo: str, folder: str, exclude: str | None) -> str:
    """The id of a tree of everything in the repository folder that git does not ignore, made through a temporary
    index (kept in the run folder, so that unchanged files are not hashed again). The real index is not touched."""
    index = os.path.join(folder, 'snapshot.index')
    env = dict(os.environ, GIT_INDEX_FILE=index)
    if not os.path.exists(index):
        git(repo, 'read-tree', 'HEAD', env=env)
    spec = ['--', '.'] + ([f':(exclude){exclude}'] if exclude else [])
    git(repo, 'add', '-A', *spec, env=env)
    return git(repo, 'write-tree', env=env).stdout.strip()


def tree_fingerprint(repo: str, folder: str) -> str | None:
    """The id of the tree of the working files (tracked and untracked ones that git does not ignore; the run folder left out), made
    through an index file of its own in the run folder. None when git could not make it: a caller then takes the trees as different."""
    index = os.path.join(folder, 'fingerprint.index')
    env = dict(os.environ, GIT_INDEX_FILE=index)
    exclude = exclusion(repo, folder)
    try:
        if os.path.exists(index):
            os.remove(index)   # a fresh index each time: a file deleted since the last one must not stay in it
        added = run_git(['git', 'add', '-A', '--', '.'] + ([f':(exclude){exclude}'] if exclude else []), cwd=repo, env=env,
                        capture_output=True, text=True)
        if added.returncode:
            return None
        done = run_git(['git', 'write-tree'], cwd=repo, env=env, capture_output=True, text=True)
    except OSError:
        return None
    return done.stdout.strip() or None if not done.returncode else None


def exclusion(repo: str, folder: str) -> str | None:
    """The run folder as a path relative to the repository, when it lies inside it (it is never part of a checkpoint)."""
    relative = os.path.relpath(os.path.realpath(folder), repo)
    return None if relative.startswith('..') else relative


def checkpoint(repo: str, folder: str, run: str, parent: str, message: str) -> str:
    """Records the work as it stands as a commit after `parent` and moves the run's tip to it. When nothing changed since
    `parent` that is `parent` itself. Never touches the branch, the real index or the files."""
    tree = work_tree(repo, folder, exclusion(repo, folder))
    if parent and tree_of(repo, parent) == tree:
        return parent
    done = git(repo, 'commit-tree', tree, '-p', parent, '-m', message)
    sha = done.stdout.strip()
    if done.returncode or not sha:
        raise RuntimeError(f'git commit-tree: {done.stderr.strip()[-300:]}')
    git(repo, 'update-ref', ref_name(run, repo), sha)
    return sha


def abort_in_progress(repo: str) -> list[str]:
    """Aborts a rebase, a merge or a cherry-pick left in progress in the repository; what was aborted."""
    found: list[str] = []
    for name, command in (('rebase-merge', ['rebase', '--abort']), ('rebase-apply', ['rebase', '--abort']),
                          ('MERGE_HEAD', ['merge', '--abort']), ('CHERRY_PICK_HEAD', ['cherry-pick', '--abort'])):
        path = out(repo, 'rev-parse', '--git-path', name)
        path = path if os.path.isabs(path) else os.path.join(repo, path)
        if os.path.exists(path) and command[0] not in found:
            git(repo, *command)
            found.append(command[0])
    return [f'a {item} left in progress in the repository was aborted' for item in found]


# ---------------------------------------------------------------- reading a run folder

def segment_end(verdict: str | None) -> str:
    """Why a segment ended, from the verdict the engine wrote."""
    return {'verified': 'verified', 'stopped_by_human': 'aborted', 'stopped': 'interrupted'}.get(verdict or '', 'not_verified')


def fresh_node() -> dict:
    return {'status': 'pending', 'commit': None, 'segment': None, 'workers': [], 'worktrees': [], 'review_rounds': 0,
            'fix_rounds': 0, 'fix_base': 0, 'acceptance_rounds': 0, 'changed': False, 'checkpoint': None}


def highest_worker(folder: str) -> int:
    top = 0
    path = os.path.join(folder, 'workers')
    for entry in os.listdir(path) if os.path.isdir(path) else []:
        found = re.match(r'^(\d+)-', entry)
        if found:
            top = max(top, int(found.group(1)))
    return top


def read_text(path: str) -> str | None:
    try:
        with open(path) as handle:
            return handle.read().strip()
    except OSError:
        return None


def reconstruct(run, folder: str, old_nodes: list[dict], notes: list[str]) -> dict:
    """The state of a run folder written before the state file existed, as far as the folder and git prove it. `run`
    gives the repository. Nothing provable: refuse."""
    repo = run.repo
    result = read_json(os.path.join(folder, 'result.json')) or {}
    head = out(repo, 'rev-parse', 'HEAD')
    dirty = work_tree(repo, folder, exclusion(repo, folder)) != tree_of(repo, head)
    in_copies = bool(result.get('node_worktrees')) or os.path.isdir(os.path.join(folder, 'wt')) or any(
        out(repo, 'branch', '--list', node_branch(run.name, node['id'])) for node in old_nodes)
    recorded = result.get('nodes') or {}
    state = {'version': STATE_VERSION, 'run': run.name, 'repo': repo, 'branch': run.branch, 'base': head,
             'node_worktrees': in_copies, 'sequence': highest_worker(folder), 'tip': None, 'segments': [], 'nodes': {},
             'records': [r for r in (result.get('workers') or []) if isinstance(r, dict)],
             'verdicts': list(result.get('review_verdicts') or []), 'findings': list(result.get('review_findings') or []),
             'acceptance': list(result.get('acceptance') or []), 'copies': list(result.get('own_copies') or []),
             'human_log': list(result.get('human') or []), 'human_asks': {}, 'plan_changes': [], 'reconstructed': True}
    if not state['records']:
        for entry in sorted(os.listdir(os.path.join(folder, 'workers'))):
            found = re.match(r'^(\d+)-(.+)$', entry)
            if found:
                state['records'].append({'worker': entry, 'node': found.group(2), 'seconds': 0, 'ok': True})
    proven = []
    for node in old_nodes:
        node_id = node['id']
        branch_tip = out(repo, 'rev-parse', '--verify', '-q', node_branch(run.name, node_id))
        if kind_of(node) in ('build', 'script') and in_copies:
            if recorded:
                ok = recorded.get(node_id) == 'accepted' and bool(branch_tip)
            else:   # no result.json: only a node whose branch is in the history, with no copy left behind
                ok = bool(branch_tip) and is_ancestor(repo, branch_tip, head) and not os.path.isdir(
                    os.path.join(folder, 'wt', node_id))
        else:
            ok = recorded.get(node_id) == 'accepted' and dirty
        if ok:
            proven.append(node_id)
    if not proven:
        refuse('this run folder has no state file (it was written before resume existed) and nothing in it can be '
               'proven from the folder and from git: no accepted node can be confirmed. Start a new run')
    tip = checkpoint(repo, folder, run.name, head, f'resume: work of {run.name} as found')
    state['tip'] = tip
    for node in old_nodes:
        record = fresh_node()
        if node['id'] in proven:
            record.update(status='accepted', commit=tip, segment=1)
        elif recorded.get(node['id']) == 'failed':
            record['status'] = 'failed'
        state['nodes'][node['id']] = record
    state['segments'] = [{'n': 1, 'started_at': read_text(os.path.join(folder, 'started_at')),
                          'ended_at': read_text(os.path.join(folder, 'finished_at')),
                          'ended': segment_end(result.get('verdict')) if result else 'killed',
                          'verdict': result.get('verdict'), 'nodes_run': [n['id'] for n in old_nodes],
                          'first_worker': 1, 'last_worker': state['sequence'], 'reconstructed': True}]
    notes.append(f"no state file: reconstructed from the folder and git; proven accepted: {', '.join(proven)}")
    return state


# ---------------------------------------------------------------- begin

def descendants(nodes: list[dict], node_id: str) -> set[str]:
    found: set[str] = set()
    changed = True
    while changed:
        changed = False
        for node in nodes:
            if node['id'] not in found and (node_id in node['deps'] or found & set(node['deps'])):
                found.add(node['id'])
                changed = True
    return found


def begin(run, options: dict) -> tuple[dict, set[str], list[str]]:
    """Checks that the folder can be resumed, decides what is carried over, sets aside what must be, and returns the
    state to continue from, the ids of the accepted nodes that are skipped, and the report lines.

    Every refusal comes before the first change, except that the lock is taken (and given back on a refusal)."""
    folder = run.out
    notes: list[str] = []
    if not (os.path.isdir(folder) and os.path.isfile(os.path.join(folder, 'plan.md'))
            and os.path.isdir(os.path.join(folder, 'workers'))):
        refuse(f'{folder} is not a run folder (no plan.md and workers/ in it)')
    taken = acquire_lock(folder)   # first: what is read after it is final, an engine that held the lock has ended and written all it will write
    try:
        result = read_json(os.path.join(folder, 'result.json')) or {}
        state = read_state(folder)
        if result.get('verdict') == 'verified' or (state and state['segments']
                                                   and state['segments'][-1].get('ended') == 'verified'):
            refuse(f'the run {run.name} is verified; there is nothing to resume')
        if taken:
            notes.append(taken)
        # before anything else: what the engine that died had started and left running (pangoloop/children.py)
        notes += ['orphan ' + line for line in children.stop_recorded((state or {}).get('children'))]
        return _begin(run, options, state, notes)
    except BaseException:
        release_lock(folder)
        raise


def _begin(run, options: dict, state: dict | None, notes: list[str]) -> tuple[dict, set[str], list[str]]:
    folder, repo = run.out, run.repo
    if run.isolated and (state or {}).get('trees_released'):
        note = state.get('trees_note') or 'it ended, or its workspace was cleaned up'
        refuse(f"the trees of the run {run.name} were given back to slot {state.get('slot')} ({note}); its work cannot be restored "
               'from the folder. Start a new run')
    if run.isolated and not os.path.isdir(run.workspace):
        refuse(f'the run\'s workspace {run.workspace} is gone (`pangoloop cleanup --workspace` or a person removed it); '
               'its work cannot be restored from the folder. Start a new run')
    from pangoloop.plan import parse_nodes
    old_text = open(os.path.join(folder, 'plan.md')).read()
    old_nodes = parse_nodes(old_text, strict=False)
    if state is None:
        state = reconstruct(run, folder, old_nodes, notes)
    # ---- the repository and the branch are the run's
    if os.path.realpath(state['repo']) != run.project:
        refuse(f"the repository is {run.project}, the run's is {state['repo']}")
    if run.branch != state['branch']:
        refuse(f"the repository is on branch {run.branch}, the run's branch is {state['branch']}")
    head = out(repo, 'rev-parse', 'HEAD')
    base = state['base']
    if not exists(repo, base) or not is_ancestor(repo, base, head):
        refuse(f'the branch {run.branch} no longer contains the commit {base[:10]} the run started from')
    foreign = [name for name in git(repo, 'log', '--format=%an', f'{base}..{head}').stdout.split() if name != 'sg']
    if foreign:
        refuse(f"the branch {run.branch} has {len(foreign)} commit(s) since the run started that are not the run's")
    tip = state.get('tip') if exists(repo, state.get('tip')) else None
    if tip and not is_ancestor(repo, base, tip):
        tip = None
    # ---- what git confirms
    n = len(state['segments'])        # the number of this resume; the new segment is n + 1
    new_nodes = {node['id']: node for node in run.nodes}
    carried: set[str] = set()
    reasons: dict[str, str] = {}
    for node in run.nodes:
        record = state['nodes'].get(node['id'])
        status = record['status'] if record else 'pending'
        if status == 'accepted':
            if tip and is_ancestor(repo, record.get('commit'), tip):
                carried.add(node['id'])
            else:
                reasons[node['id']] = (f"recorded as accepted, but its integration commit {str(record.get('commit'))[:10]} "
                                       "is not an ancestor of the run's history now; it runs again")
        elif status in ('running', 'integrating'):
            reasons[node['id']] = f'was {status} when the run stopped; it runs again from the start'
        elif status == 'failed':
            reasons[node['id']] = 'failed before; it runs again'
    # a check that passed is not repeated unless work was integrated after it by a node that does not follow it
    for node in run.nodes:
        if node['id'] in carried and kind_of(node) not in CHECK_EXCLUDED_ROLES:
            record, after = state['nodes'][node['id']], descendants(run.nodes, node['id'])
            for other in sorted(carried):
                theirs = state['nodes'][other]
                if (other != node['id'] and other not in after and theirs.get('changed')
                        and record['commit'] != theirs['commit'] and is_ancestor(repo, record['commit'], theirs['commit'])):
                    reasons[node['id']] = f'work was integrated after it passed (node {other}); it runs again'
                    carried.discard(node['id'])
                    break
    changed = True
    while changed:   # a node cannot stay accepted when a node it depends on runs again
        changed = False
        for node in run.nodes:
            missing = [dep for dep in node['deps'] if dep not in carried]
            if node['id'] in carried and missing:
                reasons[node['id']] = f"its dependency {', '.join(missing)} runs again, so it does too"
                carried.discard(node['id'])
                changed = True
    # ---- the plan may change, but not under an accepted node
    old_by_id = {node['id']: node for node in old_nodes}
    problems = []
    for node_id in sorted(carried):
        before = old_by_id.get(node_id)
        for field in GUARDED_FIELDS if before else ():
            if (before.get(field) or '') != (new_nodes[node_id].get(field) or ''):
                problems.append({'node': node_id, 'field': field})
    for node_id, record in sorted(state['nodes'].items()):
        if record['status'] == 'accepted' and node_id not in new_nodes and tip \
                and is_ancestor(repo, record.get('commit'), tip):
            problems.append({'node': node_id, 'field': 'the node itself (removed from the plan)'})
    if problems and not options.get('accept_plan_changes'):
        text = '; '.join(f"node {p['node']}: {p['field']}" for p in problems)
        refuse(f'the plan changed under accepted nodes ({text}). Restore it, or give --accept-plan-changes to record '
               'the change and keep their work')
    # ---- from here on things change
    notes += remove_own_locks(repo, run.out)   # the lock of the run is held and its children are stopped
    notes += abort_in_progress(repo)
    if tip:
        _restore_work(run, state, tip, head, bool(state.get('node_worktrees')), n, notes)
    prune_own(repo, run.out)
    for node in run.nodes:
        if node['id'] not in carried:
            _set_aside(run, node['id'], n, notes)
    last = state['segments'][-1] if state['segments'] else None
    if last and not last.get('ended_at'):   # no finished_at, no result.json, no live process
        last.update(ended_at=state.get('updated_at') or stamp(), ended='killed', verdict=None,
                    note='no finished_at and no result.json: killed or lost, as far as can be told')
    shutil.copyfile(os.path.join(folder, 'plan.md'), os.path.join(folder, f'plan.before-resume-{n}.md'))
    if os.path.exists(os.path.join(folder, 'result.json')):
        os.replace(os.path.join(folder, 'result.json'), os.path.join(folder, f'result.segment-{n}.json'))
    if os.path.exists(os.path.join(folder, 'finished_at')):
        os.remove(os.path.join(folder, 'finished_at'))
    for item in problems:
        state['plan_changes'].append({'segment': n + 1, **item})
        notes.append(f"plan change under accepted node {item['node']} ({item['field']}) accepted and recorded")
    notes += _supersede_requests(run, state, n + 1)
    nodes: dict[str, dict] = {}
    for node in run.nodes:
        record = state['nodes'].get(node['id']) or fresh_node()
        if node['id'] in carried:
            record['status'] = 'accepted'
        else:
            record.update(status='pending', commit=None, segment=None, changed=False, checkpoint=None, reason=None, tree=None, skipped=None)
            if options.get('reset_rounds'):
                record.update(fix_base=record['fix_rounds'], review_rounds=0, acceptance_rounds=0)
        nodes[node['id']] = record
    state['nodes'] = nodes
    state['tip'] = tip
    for node in run.nodes:
        if node['id'] in carried:
            notes.append(f"{node['id']}: accepted in segment {nodes[node['id']]['segment']}, skipped")
        elif node['id'] in reasons:
            notes.append(f"{node['id']}: {reasons[node['id']]}")
    return state, carried, notes


def prune_own(repo: str, run_folder: str) -> list[str]:
    """Removes the repository's entries for worktrees of THIS run whose folder is gone (under the run's folder), and nothing
    else. A plain `git worktree prune` removes every missing entry of the repository, also those of another run that is alive
    in it (a folder moved for a moment, a checkout on a disk that is not mounted); since December 3, 2026 several runs share
    one repository. Returns the paths of the entries removed."""
    folder = os.path.realpath(run_folder)
    common = out(repo, 'rev-parse', '--git-common-dir')
    common = common if os.path.isabs(common) else os.path.join(repo, common)
    entries = os.path.join(common, 'worktrees')
    removed: list[str] = []
    with entry_lock(repo):   # the entries are listed and deleted: no other run makes or removes one meanwhile
        for name in sorted(os.listdir(entries)) if os.path.isdir(entries) else []:
            pointer = read_text(os.path.join(entries, name, 'gitdir'))
            if not pointer:
                continue
            where = os.path.dirname(pointer)
            if (os.path.realpath(where) + os.sep).startswith(folder + os.sep) and not os.path.exists(pointer):
                shutil.rmtree(os.path.join(entries, name), ignore_errors=True)
                removed.append(where)
    return removed


def remove_worktree(repo: str, path: str, tries: int = 3) -> str | None:
    """`git worktree remove --force <path>` in `repo`, tried again (a short wait between) when it fails. None when the worktree is
    gone (also when git no longer knew it and the folder is gone), else git's last error: the caller must not ignore it, a
    worktree that stays registered keeps its branch checked out (`+` in `git branch --list`) and the entry in the repository."""
    error = ''
    for attempt in range(tries):
        done = git(repo, 'worktree', 'remove', '--force', path)
        if done.returncode == 0 or not os.path.exists(path):
            return None
        error = (done.stderr or done.stdout or f'exit {done.returncode}').strip()[-300:]
        time.sleep(0.2 * (attempt + 1) + random.uniform(0, 0.1))
    return error


def remove_own_locks(repo: str, run_folder: str) -> list[str]:
    """Removes `index.lock` and `HEAD.lock` of the worktree entries of THIS run (the entries of the common git folder whose
    `gitdir` pointer lies under the run's folder, as in `prune_own`): a git killed with SIGKILL leaves them and every later git
    command on that worktree fails for good. Only for a run that is not alive: the caller holds the run's lock and has stopped
    the children the state recorded. One line per file removed. Entries of other runs and the other locks of the common folder
    (`packed-refs.lock`, `config.lock`, ref locks of other names) are left alone: they may be a person's or another run's."""
    folder = os.path.realpath(run_folder)
    try:
        common = out(repo, 'rev-parse', '--git-common-dir')
    except OSError:
        return []
    common = common if os.path.isabs(common) else os.path.join(repo, common)
    entries = os.path.join(common, 'worktrees')
    lines: list[str] = []
    for name in sorted(os.listdir(entries)) if os.path.isdir(entries) else []:
        pointer = read_text(os.path.join(entries, name, 'gitdir'))
        if not pointer or not (os.path.realpath(os.path.dirname(pointer)) + os.sep).startswith(folder + os.sep):
            continue
        for lock in ('index.lock', 'HEAD.lock'):
            path = os.path.join(entries, name, lock)
            try:
                age = max(0, int(time.time() - os.stat(path).st_mtime))
                os.remove(path)
            except OSError:
                continue
            lines.append(f'removed {path}, a lock left by a git that was killed ({age} seconds old)')
    # the ref locks inside the run's own names (its node branches and its chain): a run's name is never reused, so no other run
    # can hold a lock there; a killed git left `refs/heads/pangoloop/<run>/n/<node>.lock` and the next resume could not set the
    # branch aside
    part = ref_part(os.path.basename(os.path.normpath(run_folder)))
    for base in (os.path.join(common, 'refs', 'heads', 'pangoloop', part), os.path.join(common, 'refs', 'pangoloop', part)):
        for here, _, files in os.walk(base):
            for name in sorted(files):
                path = os.path.join(here, name)
                if name.endswith('.lock'):
                    try:
                        age = max(0, int(time.time() - os.stat(path).st_mtime))
                        os.remove(path)
                    except OSError:
                        continue
                    lines.append(f'removed {path}, a lock left by a git that was killed ({age} seconds old)')
    return lines


def _restore_work(run, state: dict, tip: str, head: str, worktree_mode: bool, number: int, notes: list[str]) -> None:
    """Makes the repository folder show the work of the tip and, with node worktrees, makes the branch hold it (the
    nodes' copies are made from the branch). What was in the folder and is not in the tip (the half-done work of a node
    that was stopped) is saved as a patch in the run folder first."""
    repo, folder = run.repo, run.out
    wanted = tree_of(repo, tip)
    current = work_tree(repo, folder, exclusion(repo, folder))
    if current != wanted:
        os.makedirs(os.path.join(folder, 'interrupted'), exist_ok=True)
        patch = git(repo, 'diff', '--binary', wanted, current).stdout
        with open(os.path.join(folder, 'interrupted', f'resume-{number}-tree.patch'), 'w') as handle:
            handle.write(patch)
        added = git(repo, 'diff', '--name-only', '--diff-filter=A', wanted, current).stdout.split('\n')
        git(repo, 'read-tree', '--reset', '-u', wanted)
        for name in added:
            if name and os.path.isfile(os.path.join(repo, name)):
                os.remove(os.path.join(repo, name))
        notes.append(f'the folder held work that is not in the accepted work; saved as '
                     f'interrupted/resume-{number}-tree.patch and removed from the folder')
    if worktree_mode:
        if tree_of(repo, head) != wanted:
            made = git(repo, 'commit-tree', wanted, '-p', head, '-m', f'resume: accepted work of {run.name}').stdout.strip()
            git(repo, 'reset', '-q', '--hard', made)
        else:
            git(repo, 'reset', '-q', '--hard', head)
    else:
        git(repo, 'reset', '-q', '--mixed', head)


def _set_aside(run, node_id: str, number: int, notes: list[str]) -> None:
    """A node that runs again gets a fresh worktree and branch: the old ones are kept under a name that says so."""
    repo, folder = run.repo, run.out
    copy = os.path.join(folder, 'wt', node_id)
    branch = node_branch(run.name, node_id)
    if os.path.isdir(copy):
        target = os.path.join(folder, 'wt', f'{node_id}-interrupted-{number}')
        while os.path.exists(target):
            target += '+'
        if git(repo, 'worktree', 'move', copy, target).returncode:
            os.rename(copy, target)
            git(repo, 'worktree', 'repair', target)
        notes.append(f'{node_id}: its old copy is kept as wt/{os.path.basename(target)}')
    if git(repo, 'rev-parse', '--verify', '-q', branch).returncode == 0:
        name = f'{branch}-interrupted-{number}'
        while git(repo, 'rev-parse', '--verify', '-q', name).returncode == 0:
            name += '+'
        moved = git(repo, 'branch', '-m', branch, name)
        if moved.returncode:   # most often a ref lock a killed git left (run_git's message says which file); the node then stops on the branch
            notes.append(f'{node_id}: its old branch {branch} could not be set aside: {moved.stderr.strip()}')


def _supersede_requests(run, state: dict, segment: int) -> list[str]:
    """A request an interrupted worker left open is closed as `superseded`, not answered. An answer that was written but
    never read by the engine is made a ruling, so that the next prompts carry it."""
    from pangoloop import rulings
    folder = os.path.join(run.out, 'human')
    notes = []
    for name in sorted(os.listdir(folder)) if os.path.isdir(folder) else []:
        found = re.match(r'^(.+)-(\d+)\.json$', name)
        info = read_json(os.path.join(folder, name))
        if not found or not isinstance(info, dict) or info.get('state') != 'open':
            continue
        stem = name[:-5]
        try:
            answer = open(os.path.join(folder, stem + '.answer.txt'), errors='replace').read()
        except OSError:
            answer = ''
        if answer.strip():
            if answer.split('\n', 1)[0].rstrip('\r') != 'ABORT' and stem not in {r['id'] for r in rulings.load(run.out)}:
                rulings.append(run.out, {'id': stem, 'node': info.get('node'), 'worker': info.get('worker'),
                                         'by': info.get('answered_by') or info.get('for') or 'person', 'at': stamp(),
                                         'question': info.get('request') or '', 'answer': answer.rstrip('\n')})
            info['state'] = 'answered'
            write_json(os.path.join(folder, name), info)
            continue
        info.update(state='superseded', superseded_at=stamp(), superseded_by=f'resume, segment {segment}')
        write_json(os.path.join(folder, name), info)
        for entry in state.get('human_log', []):
            if entry.get('node') == info.get('node') and entry.get('k') == int(found.group(2)):
                entry['state'] = 'superseded'
        notes.append(f'request {stem} of an interrupted worker is closed as superseded')
    return notes
