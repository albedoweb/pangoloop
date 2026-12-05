"""The check of a write scope, and frozen files (December 3, 2026).

Three small things live here, apart from the engine's loop (pangoloop/graph.py), which decides when to use them:

  - `snapshot` and `changed_files`: the content of a folder at one moment as a git tree (everything git does not ignore,
    untracked files included, made through a temporary index so that neither the real index nor the files are touched), and
    the files that differ between two such trees. The change of one worker is the difference between the tree before it
    started and the tree after it ended;
  - `restore`: puts named files back as a tree had them (a file that was not there is removed);
  - the unfreeze file `<run>/unfreeze.jsonl`: one JSON line for each `--unfreeze <path>` of `pangoloop requests answer` and
    `requests rule`. The engine reads it before every check, so a running engine notices a path that was unfrozen by hand.
    `frozen_now` is what a command line may test a path against: the frozen files in the state file less the lines the
    engine has not applied yet.
"""
import fcntl
import json
import os
import subprocess
import tempfile

from pangoloop import resume

UNFREEZE_FILE = 'unfreeze.jsonl'


def snapshot(repo: str, scratch: str, exclude: str | None = None) -> str:
    """The id of a tree of everything in `repo` that git does not ignore (untracked files too), through a temporary index kept
    in the folder `scratch`. `exclude` is a path (relative to `repo`) left out, e.g. the run folder when it lies inside."""
    os.makedirs(scratch, exist_ok=True)
    handle, index = tempfile.mkstemp(prefix='scope-', suffix='.index', dir=scratch)
    os.close(handle)
    os.remove(index)   # git makes the index file itself
    env = dict(os.environ, GIT_INDEX_FILE=index)
    try:
        spec = ['--', '.'] + ([f':(exclude){exclude}'] if exclude else [])
        done = resume.git(repo, 'add', '-A', *spec, env=env)
        if done.returncode:
            raise RuntimeError(f'git add -A in {repo}: {(done.stderr or done.stdout).strip()[-300:]}')
        done = resume.git(repo, 'write-tree', env=env)
        if done.returncode or not done.stdout.strip():
            raise RuntimeError(f'git write-tree in {repo}: {(done.stderr or done.stdout).strip()[-300:]}')
        return done.stdout.strip()
    finally:
        try:
            os.remove(index)
        except OSError:
            pass


def changed_files(repo: str, before: str, after: str) -> dict[str, str]:
    """{path: 'added' | 'changed' | 'deleted'} for every file that differs between two trees."""
    if before == after:
        return {}
    done = resume.run_git(['git', 'diff-tree', '-r', '--no-renames', '--name-status', '-z', before, after], cwd=repo,
                          capture_output=True)
    if done.returncode:
        raise RuntimeError(f'git diff-tree in {repo}: {done.stderr.decode(errors="replace").strip()[-300:]}')
    fields = done.stdout.decode(errors='surrogateescape').split('\0')
    found = {}
    index = 0
    while index + 1 < len(fields):
        letter, path = fields[index], fields[index + 1]
        index += 2
        found[path] = {'A': 'added', 'D': 'deleted'}.get(letter[:1], 'changed')
    return found


def restore(repo: str, tree: str, paths: list[str]) -> list[str]:
    """Puts each path back in `repo` as `tree` had it: its content and its executable bit, or removed when the tree did not
    have it. Returns the paths it could not put back (each with the reason)."""
    failed = []
    for path in paths:
        target = os.path.join(repo, path)
        try:
            listed = resume.run_git(['git', 'ls-tree', '-z', tree, '--', path], cwd=repo, capture_output=True)
            line = listed.stdout.decode(errors='surrogateescape').strip('\0')
            if not line:
                if os.path.islink(target) or os.path.isfile(target):
                    os.remove(target)
                parent = os.path.dirname(target)
                while parent != repo and os.path.isdir(parent) and not os.listdir(parent):
                    os.rmdir(parent)
                    parent = os.path.dirname(parent)
                continue
            head, _ = line.split('\t', 1)
            mode, kind, sha = head.split()
            if kind != 'blob':
                failed.append(f'{path}: not a file in the earlier state')
                continue
            content = resume.run_git(['git', 'cat-file', 'blob', sha], cwd=repo, capture_output=True).stdout
            os.makedirs(os.path.dirname(target), exist_ok=True)
            if os.path.islink(target) or os.path.isfile(target):
                os.remove(target)
            elif os.path.isdir(target):
                import shutil
                shutil.rmtree(target)
            if mode == '120000':
                os.symlink(content.decode(errors='surrogateescape'), target)
            else:
                with open(target, 'wb') as handle:
                    handle.write(content)
                os.chmod(target, 0o755 if mode == '100755' else 0o644)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            failed.append(f'{path}: {error}')
    return failed


def unfreeze_path(folder: str) -> str:
    return os.path.join(folder, UNFREEZE_FILE)


def append_unfreeze(folder: str, paths: list[str], by: str, at: str, source: str) -> None:
    """Appends one line for each path to <run>/unfreeze.jsonl (locked, as the rulings file is)."""
    with open(unfreeze_path(folder), 'a+', encoding='utf-8') as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            for path in paths:
                handle.write(json.dumps({'path': path, 'by': by, 'at': at, 'source': source}) + '\n')
            handle.flush()
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def read_unfreezes(folder: str) -> list[dict]:
    """Every line of the unfreeze file, oldest first; a damaged line is skipped."""
    try:
        with open(unfreeze_path(folder), encoding='utf-8') as handle:
            fcntl.flock(handle, fcntl.LOCK_SH)
            lines = handle.read().splitlines()
    except OSError:
        return []
    found = []
    for line in lines:
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict) and isinstance(item.get('path'), str):
            found.append(item)
    return found


def normalize(path: str) -> str:
    """A path as the frozen list spells it: relative, with `/`, no leading `./`."""
    path = path.strip().replace('\\', '/')
    while path.startswith('./'):
        path = path[2:]
    return path


def frozen_now(folder: str) -> dict[str, str]:
    """The files frozen in a run, {path: node that froze it}: those of the state file, less the unfreeze lines the engine has
    not applied yet (the state file records how many it has)."""
    state = resume.read_state(folder) or {}
    frozen = dict(state.get('frozen') or {})
    for item in read_unfreezes(folder)[int(state.get('unfrozen_applied') or 0):]:
        frozen.pop(normalize(item['path']), None)
    return frozen
