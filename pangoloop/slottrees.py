"""Trees that keep their place: warm builds for a compiled project (`[paths] trees = "slot"`, added December 4, 2026).

A build tool that compares file times decides what to rebuild by those times, not by where the sources stand: files newer than the
build outputs (what a fresh worktree gives) are rebuilt, at a new path and at the same path alike. With `trees = "slot"` the
engine keeps one set of trees for each slot of the runs folder and re-points them in place for each run (`checkout -f -B <branch>
<start>` and `clean -fd`: IGNORED files, which are the build output and installed packages, stay; files that did not change keep
their times). A build folder belongs to ONE tree (`{tree}` and `{cwd}` of `[env]`). With the default, `trees = "run"`, nothing here
is used and the runs behave as they always did.

    <runs>/.slots/<N>/trees/root          the workspace of the run that holds slot N
    <runs>/.slots/<N>/trees/n/<node>      a node's worktree
    <runs>/.slots/<N>/trees/check         the copy of the baseline and of the seal's on-base check (they take a slot while they run)
    <runs>/.slots/<N>/claim.json          the run whose trees these are (pangoloop/slots.py)

A run that ends verified detaches its trees in place (no branch stays checked out; the files stay) and drops its claim: the result is
on the result branch. A run that does not end verified keeps its claim and its trees: the slot is PARKED, no other run is given it,
`resume` of that run takes it again, `cleanup <run> --workspace` detaches and cleans the trees in place (they are not deleted) and drops
the claim. Every command that changes worktree entries goes through resume.run_git, which holds the lock of the entries."""
import hashlib
import os
import re
import shutil
import time

from pangoloop import project, resume, slots, sparse

MODES = ('run', 'slot')


class TreeError(RuntimeError):
    pass


def mode(root: str | None, environ: dict | None = None) -> str:
    """`run` or `slot`: PANGOLOOP_TREES, else `[paths] trees` of the project's pangoloop.toml, else `run`. ValueError for another word."""
    environ = os.environ if environ is None else environ
    value = environ.get('PANGOLOOP_TREES', '').strip()
    where = 'PANGOLOOP_TREES'
    if not value and root:
        found = project.read_table(root, 'paths').get('trees')
        value, where = (found.strip() if isinstance(found, str) else ''), 'paths.trees'
    if not value:
        return 'run'
    if value not in MODES:
        raise ValueError(f'{where} must be "run" or "slot", got {value!r}')
    return value


# ---------------------------------------------------------------- the places

def trees_folder(runs: str, number: int) -> str:
    return os.path.join(slots.folder_of(os.path.abspath(runs)), str(number), 'trees')


def workspace_path(runs: str, number: int) -> str:
    return os.path.join(trees_folder(runs, number), 'root')


def tree_name(node_id: str) -> str:
    """A node id as one part of a path: the id itself when it is made of letters, digits, dots, dashes and underscores (and is no
    `.`, `..` or `*.lock`), else its characters mapped to `_` with a short hash of the id after them, so that two ids never meet."""
    if re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9._-]*', node_id) and not node_id.endswith(('.lock', '.')):
        return node_id
    return re.sub(r'[^A-Za-z0-9._-]', '_', node_id).strip('.') + '-' + hashlib.sha1(node_id.encode()).hexdigest()[:6]


def node_path(runs: str, number: int, node_id: str) -> str:
    return os.path.join(trees_folder(runs, number), 'n', tree_name(node_id))


def check_path(runs: str, number: int) -> str:
    return os.path.join(trees_folder(runs, number), 'check')


# ---------------------------------------------------------------- the hidden folder

def hidden_folder(root: str | None) -> str | None:
    """`[tasks] hidden_tests` of the project at `root` (a folder relative to the repository), or None when it names none. A task
    cannot choose another one: the header has no such field."""
    value = project.read_table(root, 'tasks').get('hidden_tests') if root else None
    if not isinstance(value, str):
        return None
    parts = [part for part in value.strip().replace('\\', '/').split('/') if part not in ('', '.')]
    return '/'.join(parts) if parts and '..' not in parts and not value.strip().startswith('/') else None


def remove_hidden(tree: str, hidden: str | None, tracked: bool = True) -> None:
    """The rule of the slots: hidden tests never outlive a call in a tree that is kept. The folder `[tasks] hidden_tests` names is
    taken out of the tree, whatever git thinks of it (an ignored folder is no exception). `tracked=False` (a tree that is being
    made ready for a run: what git tracks there came from the base, and a deletion would end up in the result) takes out only what
    git does not track. So the folder is no place for anything a project wants to keep."""
    if not hidden or not os.path.isdir(tree):
        return
    if tracked:
        shutil.rmtree(os.path.join(tree, hidden), ignore_errors=True)
    else:
        resume.git(tree, 'clean', '-q', '-fdx', '--', hidden)


def all_trees(runs: str, number: int) -> list[str]:
    """Every tree that stands in slot `number`: root, check and each node's."""
    base = trees_folder(runs, number)
    found = [os.path.join(base, 'root'), os.path.join(base, 'check')]
    nodes = os.path.join(base, 'n')
    found += [os.path.join(nodes, name) for name in sorted(os.listdir(nodes))] if os.path.isdir(nodes) else []
    return [path for path in found if os.path.isdir(path)]


def scrub_slot(runs: str, number: int, hidden: str | None) -> None:
    """A slot is taken by a run: no tree of it, used or not, keeps a hidden folder (the caller holds the slot's lock)."""
    for tree in all_trees(runs, number):
        remove_hidden(tree, hidden, tracked=False)


# ---------------------------------------------------------------- taking, re-pointing, leaving

def registered(repo: str, path: str) -> bool:
    """True when `path` is a worktree git has an entry for, in the repository `repo` is in."""
    done = resume.git(repo, 'worktree', 'list', '--porcelain')
    wanted = os.path.realpath(path)
    return done.returncode == 0 and any(line.startswith('worktree ') and os.path.realpath(line[len('worktree '):]) == wanted
                                        for line in done.stdout.splitlines())


def repoint(path: str, start: str, branch: str | None = None, hidden: str | None = None, leaving: bool = False,
            exclude: list | None = None) -> str | None:
    """Makes the worktree at `path` show `start` in place: `checkout -q -f -B <branch> <start>` (`--detach` without a branch), then
    `clean -q -fd`: files that did not change are not rewritten, so they keep their times; an untracked file that is not ignored goes,
    an ignored one stays, except the hidden folder (`remove_hidden`: `leaving` takes it out of a tree that is put away, whatever git
    tracks there; otherwise only what git does not track). `exclude` (`[paths] trees_exclude`, pangoloop/sparse.py): None keeps the tree's
    patterns as they are, a list sets them first, so that the checkout applies a changed list in place (an empty list brings
    everything back and drops the patterns). None when it worked, else git's complaint."""
    args = ('checkout', '-q', '-f', '-B', branch, start) if branch else ('checkout', '-q', '-f', '--detach', start)
    if exclude is not None:
        try:
            sparse.configure(path, exclude)
        except sparse.SparseError as error:
            return str(error)   # a damaged tree: the caller makes it again
    done = resume.git(path, *sparse.sparse_flags(path, exclude or None), *args)
    if done.returncode:
        return (done.stderr or done.stdout).strip()[-300:] or f'git checkout exited {done.returncode}'
    if exclude is not None:
        sparse.settle(path, exclude)
    done = resume.git(path, 'clean', '-q', '-fd')
    if done.returncode:
        return (done.stderr or done.stdout).strip()[-300:] or f'git clean exited {done.returncode}'
    remove_hidden(path, hidden, tracked=leaving)
    return None


def discard(repo: str, path: str, folder: str) -> None:
    """Removes a tree that is no valid worktree any more (its entry was pruned, its folder is damaged): through git when git knows
    it, else the folder; then this folder's entries that point at a missing place are pruned."""
    resume.remove_worktree(repo, path)
    if os.path.lexists(path):
        shutil.rmtree(path, ignore_errors=True)
    resume.prune_own(repo, folder)


def take_tree(repo: str, path: str, start: str, branch: str | None = None, hidden: str | None = None,
              exclude: list | None = None) -> str:
    """The tree at `path` showing `start` (on the new branch `branch`, or detached): `made` with `git worktree add` when its folder
    does not exist or was no valid worktree, `reused` when an earlier run's tree was re-pointed in place. TreeError when git refuses."""
    if os.path.lexists(path):
        if os.path.isdir(path) and registered(repo, path) and repoint(path, start, branch, hidden, exclude=exclude or []) is None:
            return 'reused'
        discard(repo, path, os.path.dirname(path))
    else:   # a folder deleted by hand leaves entries behind that make `worktree add` refuse; prune the ones under this place
        resume.prune_own(repo, os.path.dirname(path))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if exclude:   # never written first: no checkout, the patterns, then the checkout (pangoloop/sparse.py)
        try:
            sparse.add_tree(repo, path, start, exclude, branch)
        except sparse.SparseError as error:
            raise TreeError(str(error)) from None
        return 'made'
    args = ['worktree', 'add', '-q'] + (['-b', branch] if branch else ['--detach']) + [path, start]
    done = resume.git(repo, *args)
    if done.returncode:
        raise TreeError((done.stderr or done.stdout).strip()[-400:] or f'git worktree add exited {done.returncode}')
    return 'made'


def detach(paths: list[str], hidden: str | None = None) -> list[str]:
    """`git checkout -q --detach` in each tree that exists, so that no branch stays checked out there and the files stay. The
    complaints, one per tree that refused."""
    errors = []
    for path in dict.fromkeys(paths):
        if not os.path.isdir(path):
            continue
        done = resume.git(path, *sparse.sparse_flags(path), 'checkout', '-q', '--detach')
        if done.returncode:
            errors.append(f'{path}: {(done.stderr or done.stdout).strip()[-200:]}')
        else:
            remove_hidden(path, hidden)   # a tree that is put away holds no hidden test
    return errors


def reset(paths: list[str], base: str, hidden: str | None = None) -> list[str]:
    """Each tree that exists shows `base` detached, cleaned in place (`repoint`). The complaints."""
    errors = []
    for path in dict.fromkeys(paths):
        if os.path.isdir(path):
            problem = repoint(path, base, hidden=hidden, leaving=True)
            if problem:
                errors.append(f'{path}: {problem}')
    return errors


def hold(runs: str, number: int, seconds: float = 5.0):
    """The lock of slot `number`, waited for up to `seconds`; None when a live process holds it."""
    end = time.monotonic() + seconds
    while True:
        handle = slots.try_lock(os.path.join(slots.folder_of(runs), f'slot-{number}'))
        if handle is not None or time.monotonic() > end:
            return handle
        time.sleep(slots.POLL_SECONDS)


def trees_of(state: dict) -> list[str]:
    """The trees a run's state names: its workspace and its nodes' worktrees."""
    found = [state['workspace']] if state.get('workspace') else []
    for record in (state.get('nodes') or {}).values():
        found += [item['path'] for item in record.get('worktrees', []) if item.get('path')]
    return found
