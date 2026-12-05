"""Trees that do not check out everything: `[paths] trees_exclude` (added December 5, 2026).

A project may name paths of its repository that the engine's trees do not check out (`trees_exclude = ["reports/", "data/raw/"]`):
report pictures or raw data that no worker and no check needs, which would otherwise be copied into every workspace, every node's
worktree, every check tree and every sealed tree. Git shares only the object store between worktrees, not the files.

What git does (established with git 2.56.1 in scratch repositories; the specification and the tests keep it true):

  - `git sparse-checkout set` in a linked worktree turns on `extensions.worktreeConfig` in the repository's SHARED configuration
    the first time. The engine does not use it, so the owner's configuration is never changed. Each tree gets patterns in its OWN
    git folder, `<git dir>/worktrees/<name>/info/sparse-checkout` (non-cone patterns: `/*` and `!/<path>` per excluded path), and
    git is told to read them by the setting `core.sparseCheckout=true` with `core.sparseCheckoutCone=false`, given to every git
    process the engine starts through the environment (`GIT_CONFIG_COUNT`, `GIT_CONFIG_KEY_n`, `GIT_CONFIG_VALUE_n`; git 2.31 or
    newer), and added with `-c` to the commands that work on one tree. A repository whose own `info/sparse-checkout` does not exist
    (the owner's checkout, another repository) is not changed by that setting: git finds no patterns and treats everything as
    included. The owner's checkout and any other worktree stay full and `git status` there stays clean.
  - A tree is made with `worktree add --no-checkout`, its patterns are written, then it is checked out: the excluded paths never
    exist in it. Entries of excluded paths are marked skip-worktree in the index, and git keeps them in every tree it writes
    (`add -A`, `commit -a`, `stash`, `reset --hard`, a temporary index made with `read-tree HEAD`): a commit made in a sparse tree
    has the excluded paths exactly as its parent has them, with no "deleted" entries. WITHOUT the setting that is not so: a
    temporary index of `read-tree HEAD` followed by `add -A` records the excluded paths as deleted, and a plain `merge`,
    `cherry-pick`, `rebase` or `checkout` that changes an excluded path writes that file into the tree. That is why the setting
    reaches every git process of the engine and of its workers.
  - A change of the list is applied by the next `checkout -f -B` in the tree (a path newly excluded disappears, one no longer
    excluded appears). A modified file in a newly excluded path is left, with a warning, until `-f` takes it.
  - A change on the other side inside an excluded path (rebase, cherry-pick, merge): git does the work in the index and writes
    nothing to the tree; the result is right. A conflict inside an excluded path is reported, and the file is not written, so the
    engine's existing way for a failed rebase (abort) applies.

Nothing of this is used when the list is empty: no git setting is touched and no file is written."""
import os
import re
import subprocess
import sys

from pangoloop import resume

MIN_GIT = (2, 31)   # GIT_CONFIG_COUNT in the environment; sparse patterns of one worktree are older
SETTING = ('core.sparseCheckout', 'true'), ('core.sparseCheckoutCone', 'false')
MARK = 'PANGOLOOP_TREES_EXCLUDE'   # set in the engine's environment when the setting reaches its git processes


class SparseError(RuntimeError):
    pass


def refuse(sentence: str):
    """A fault of the setting: one sentence on stderr and exit 2, as the other faults of a configuration before anything is made."""
    print(sentence, file=sys.stderr, flush=True)
    raise SystemExit(2)


# ---------------------------------------------------------------- the list

def normalize(item) -> tuple[str | None, str | None]:
    """(path, None) or (None, why) for one entry of `trees_exclude`: a path relative to the repository's root, a folder (a closing `/`
    is dropped) or one file; no pattern, no `..`, no absolute path, not the whole repository, nothing of git's."""
    if not isinstance(item, str) or not item.strip():
        return None, 'is empty or not a string'
    text = item.strip()
    if '\\' in text or re.search(r'[*?\[\]!{}]', text) or text.startswith('#'):
        return None, 'is a pattern or has a character no path of a repository is written with here; write a plain path'
    if text.startswith(('/', '~')) or re.match(r'^[A-Za-z]:', text):
        return None, 'is not relative to the repository\'s root'
    parts = [part for part in text.split('/') if part not in ('', '.')]
    if not parts:
        return None, 'names the whole repository'
    if '..' in parts:
        return None, 'has `..`'
    if '.git' in parts:
        return None, 'names git\'s own folder'
    return '/'.join(parts), None


def parse(value, where: str, engine_paths: dict | None = None) -> list[str]:
    """The checked list. SystemExit (exit 2) with one sentence for a fault. `engine_paths` maps a name (`paths.plans`, `pangoloop.toml`)
    to a path of the repository that a run needs in its tree: an entry that is, lies in or holds one is refused."""
    if value is None:
        return []
    if not isinstance(value, list):
        refuse(f'{where}: paths.trees_exclude must be a list of paths of the repository, such as ["reports/", "data/raw/"], got {value!r}')
    found: list[str] = []
    for item in value:
        path, why = normalize(item)
        if why:
            refuse(f'{where}: paths.trees_exclude entry {item!r} {why}')
        for name, needed in {'.pangoloop': '.pangoloop', 'pangoloop.toml': 'pangoloop.toml', **(engine_paths or {})}.items():
            if covers(path, needed) or covers(needed, path):
                refuse(f'{where}: paths.trees_exclude entry {item!r} holds or lies in {needed!r}, which the engine needs in a tree '
                                 f'({name}); take it out of the list')
        if path not in found:
            found.append(path)
    return found


def covers(excluded: str, path: str) -> bool:
    """True when `path` is `excluded` or lies inside it."""
    return path == excluded or path.startswith(excluded + '/')


def entry_inside(entry: str, excluded: list[str]) -> str | None:
    """The excluded path that a scope entry (a path or a glob, as written) can only match inside, or None. `reports/**` can match
    nothing else; `**`, `rep*/x` and a folder that holds an excluded path can; so a scope that merely contains an excluded path is
    allowed (the worker then does not see those files)."""
    text = entry.strip().strip('`').rstrip('/')
    while text.startswith('./'):
        text = text[2:]
    literal = []
    for part in text.split('/'):
        if re.search(r'[*?\[{]', part):
            break
        literal.append(part)
    if not literal:
        return None
    prefix = '/'.join(literal)
    for path in excluded:
        if covers(path, prefix):
            return path
    return None


def scope_faults(owner: str, field: str, entries: list[str], excluded: list[str]) -> list[str]:
    """Sentences for the entries of one field that lie inside an excluded path, all of them (the owner is `task <id>` or `node <id>`)."""
    found = []
    for entry in entries:
        inside = entry_inside(entry, excluded) if excluded else None
        if inside:
            found.append((entry, inside))
    if not found:
        return []
    named = '; '.join(f'`{entry}` lies in `{inside}`' for entry, inside in found)
    return [f'{owner}: `{field}` names {"a path" if len(found) == 1 else "paths"} that [paths] trees_exclude leaves out of every tree: {named}. '
            f'The engine\'s trees do not check those paths out, so the work cannot be done or checked there. Take the path out of `{field}`, '
            'or take the folder out of `trees_exclude` in pangoloop.toml']


def patterns_text(excluded: list[str]) -> str:
    """The text of a tree's `info/sparse-checkout`: everything, minus each excluded path (a file or a folder)."""
    return '/*\n' + ''.join(f'!/{path}\n' for path in excluded)


# ---------------------------------------------------------------- git

def notice(excluded: list[str], where: str = 'the trees of this run') -> str:
    """The one line that says a tree lacks the excluded paths (the run's first line, and the line of the baseline, the seal's check on the
    base and `sealed run`, which make a tree outside a run); '' when the list is empty."""
    if not excluded:
        return ''
    return ('trees_exclude: ' + ', '.join(excluded) + f' are not checked out in {where} (git sparse checkout; the '
            'patterns are in each tree\'s own git folder, and git is told to read them through GIT_CONFIG_* in the environment of the '
            'engine and its workers); the repository\'s shared configuration is not changed')


def git_version() -> tuple[int, ...] | None:
    try:
        text = subprocess.run(['git', '--version'], capture_output=True, text=True, timeout=30).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    found = re.search(r'(\d+)\.(\d+)(?:\.(\d+))?', text)
    return tuple(int(part or 0) for part in found.groups()) if found else None


def require_git() -> None:
    """SparseError naming the version found and the one needed, when this git cannot do it."""
    version = git_version()
    if version is None or version < MIN_GIT:
        found = '.'.join(str(part) for part in version) if version else 'none that answers'
        raise SparseError(f'[paths] trees_exclude needs git {MIN_GIT[0]}.{MIN_GIT[1]} or newer (the setting reaches git through '
                          f'GIT_CONFIG_COUNT); found git {found}')


def add_to(env: dict, excluded: list[str]) -> bool:
    """Gives the setting to every git process started with `env`, so also to a worker's plain `git` in a tree: appended to the
    environment's own `GIT_CONFIG_COUNT` list. True when it was added now (once per environment); an empty list does nothing."""
    if not excluded or env.get(MARK):
        return False
    try:
        count = int(env.get('GIT_CONFIG_COUNT', '0') or 0)
    except ValueError:
        count = 0
    for offset, (key, value) in enumerate(SETTING):
        env[f'GIT_CONFIG_KEY_{count + offset}'] = key
        env[f'GIT_CONFIG_VALUE_{count + offset}'] = value
    env['GIT_CONFIG_COUNT'] = str(count + len(SETTING))
    env[MARK] = '1'
    return True


def enable_env(excluded: list[str]) -> bool:
    """`add_to` for this process's own environment (the engine's: every git it starts and every worker and command inherit it)."""
    return add_to(os.environ, excluded)


def project_is_sparse(root: str) -> bool:
    """True when the project's own checkout is a sparse checkout: the setting would change what it shows."""
    done = resume.git(root, 'rev-parse', '--git-path', 'info/sparse-checkout')
    path = done.stdout.strip() if done.returncode == 0 else ''
    if path and not os.path.isabs(path):
        path = os.path.join(root, path)
    return bool(path) and os.path.exists(path)


def gitdir_of(tree: str) -> str | None:
    """The tree's own git folder (a linked worktree's `<common>/worktrees/<name>`), or None when `tree` is no worktree."""
    link = os.path.join(tree, '.git')
    if os.path.isfile(link):   # a linked worktree's `.git` file names its folder: no process needed
        try:
            with open(link) as handle:
                first = handle.readline().strip()
        except OSError:
            first = ''
        if first.startswith('gitdir: '):
            target = first[len('gitdir: '):]
            return target if os.path.isabs(target) else os.path.normpath(os.path.join(tree, target))
    done = resume.git(tree, 'rev-parse', '--absolute-git-dir')
    return done.stdout.strip() if done.returncode == 0 and done.stdout.strip() else None


def patterns_file(tree: str) -> str | None:
    folder = gitdir_of(tree)
    return os.path.join(folder, 'info', 'sparse-checkout') if folder else None


def configure(tree: str, excluded: list[str]) -> bool:
    """Writes the patterns of `excluded` in the tree's own git folder (only when they differ). An empty list leaves a tree that never
    had patterns alone, and makes the patterns of an earlier list `/*` (the next checkout then brings everything back). True when
    the file was written."""
    path = patterns_file(tree)
    if not path:
        if not excluded:
            return False   # a damaged tree: the checkout that follows says so, and the caller makes the tree again
        raise SparseError(f'{tree} is not a git worktree')
    if not excluded and not os.path.exists(path):
        return False
    text = patterns_text(excluded)
    try:
        with open(path) as handle:
            if handle.read() == text:
                return False
    except OSError:
        pass
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w') as handle:
        handle.write(text)
    return True


def sparse_flags(tree: str, excluded: list[str] | None = None) -> list[str]:
    """`-c` arguments for a git command that works on one tree: when the tree has patterns (or the list is not empty). A tree that never
    had patterns gets none, so that a project without the setting sees no difference."""
    if excluded:
        return [part for key, value in SETTING for part in ('-c', f'{key}={value}')]
    path = patterns_file(tree) if os.path.isdir(tree) else None
    return [part for key, value in SETTING for part in ('-c', f'{key}={value}')] if path and os.path.exists(path) else []


def settle(tree: str, excluded: list[str]) -> None:
    """After a checkout that was made with an empty list in a tree that had patterns: the patterns are `/*` and no longer needed."""
    if excluded:
        return
    path = patterns_file(tree)
    if path and os.path.exists(path):
        try:
            os.remove(path)
        except OSError:
            pass


def add_tree(repo: str, path: str, start: str, excluded: list[str], branch: str | None = None) -> None:
    """A new worktree of `repo` at `path` showing `start` (on the new `branch`, else detached) in which the excluded paths never
    exist: added without a checkout, the patterns written, then checked out. SparseError when git refuses."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    args = ['worktree', 'add', '-q', '--no-checkout'] + (['-b', branch] if branch else ['--detach']) + [path, start]
    done = resume.git(repo, *args)
    if done.returncode:
        raise SparseError((done.stderr or done.stdout).strip()[-400:] or f'git worktree add exited {done.returncode}')
    configure(path, excluded)
    done = resume.git(path, *sparse_flags(path, excluded), 'checkout', '-q', '-f', 'HEAD')
    if done.returncode:
        raise SparseError((done.stderr or done.stdout).strip()[-400:] or f'git checkout exited {done.returncode}')


def not_checked_out(tree: str, excluded: list[str]) -> list[str]:
    """The excluded paths that are tracked in the tree's commit and not present in it (what a failing check may be looking for)."""
    return [path for path in excluded if not os.path.exists(os.path.join(tree, path))]


def archive_pathspecs(excluded: list[str]) -> list[str]:
    """The pathspecs that leave the excluded paths out of `git archive <rev> -- . ':(exclude)<path>'` (the temporary copy of a stage in
    a run's own folder); none without the setting."""
    return ['--', '.', *[f':(exclude){path}' for path in excluded]] if excluded else []
