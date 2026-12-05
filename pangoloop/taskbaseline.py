"""The baseline check of a project's task commands (`pangoloop task baseline`, and the first step of `task seal`).

Before any work is sealed or started, the commands the plans lean on must behave on the unchanged base: in a throwaway copy of the
base commit, `tests_compile` and each command of `[tasks] checks` must exit 0, and afterwards the copy must be clean, that is
`git status --porcelain --untracked-files=all` says nothing: no tracked file changed, no untracked file that git does not ignore.
A check that rewrites a tracked file (compiled output kept in the repository) or leaves a new file behind makes every reviewer and
every scope check later in a run see changes nobody asked for.

A task merge that ended with the checks run on the merged tree (or on the verified tree of a branch that had not moved) records
the baseline for the new tip with the source `merge`: the commands passed, but whether the copy is left clean was not checked there
(`task baseline --force` checks it). All times are UTC, with a `Z`.

The result is kept for a base commit and the exact commands, in `<runs folder>/.task-baseline/`, so that several tasks sealed on
one base run it once. Only a pass is kept. The seconds of each command are printed and kept: they are what the checks cost."""
import hashlib
import json
import os
import signal
import subprocess
import time

from pangoloop import paths, projectenv, sparse, taskstages
from pangoloop.taskstages import Outcome, StageError, git, tail

FOLDER = '.task-baseline'
IDENTITY = ('-c', 'user.name=pangoloop', '-c', 'user.email=pangoloop@localhost', '-c', 'commit.gpgsign=false')
SHOWN = 12   # files named in a fault


def commands_of(cfg) -> list[tuple[str, str]]:
    """[(label, command)]: `tests_compile` when it is set, then each of `checks`."""
    settings = cfg.tasks
    found = []
    if settings.get('tests_compile'):
        found.append(('tests_compile', settings['tests_compile']))
    found += [('checks', command) for command in settings.get('checks') or []]
    return found


def cache_file(base: str, commands: list[tuple[str, str]]) -> str:
    digest = hashlib.sha256(json.dumps(commands).encode()).hexdigest()[:16]
    return os.path.join(paths.runs_folder(), FOLDER, f'{base}-{digest}.json')


def utc_now() -> str:
    """The time as every stage prints it: UTC, ISO 8601, a `Z` at the end."""
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())


def read_cache(path: str) -> dict | None:
    try:
        with open(path) as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get('passed') else None


def write_cache(path: str, data: dict) -> None:
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        temp = path + '.tmp'
        with open(temp, 'w') as handle:
            json.dump(data, handle, indent=1)
        os.replace(temp, path)
    except OSError:
        pass   # the cache is a help; without it the check runs again next time


def make_copy(root: str, base: str, into: str, excluded: list[str] | None = None) -> None:
    """The files of the base in `into`, as a git repository with one commit holding all of them (also those a .gitignore line
    covers: the archive has tracked files only, so a tracked file that is also ignored stays tracked here, as it is in the project)."""
    archive = git(root, 'archive', '--format=tar', base, *sparse.archive_pathspecs(excluded or []))
    if archive.returncode:
        raise StageError(f'git could not make a copy of {base[:10]}: {archive.stderr.decode().strip()[-300:]}')
    unpacked = subprocess.run(['tar', '-x', '-C', into], input=archive.stdout, capture_output=True)
    if unpacked.returncode:
        raise StageError(f'the copy of the base could not be unpacked: {unpacked.stderr.decode().strip()[-300:]}')
    for args in (('init', '-q'), ('add', '-f', '-A'), (*IDENTITY, 'commit', '-q', '--allow-empty', '-m', 'the base')):
        done = git(into, *args)
        if done.returncode:
            raise StageError(f'git could not record the copy of the base: {done.stderr.decode().strip()[-300:]}')


def leftovers(copy: str) -> list[str]:
    done = git(copy, 'status', '--porcelain', '--untracked-files=all')
    return [line for line in done.stdout.decode().splitlines() if line.strip()]


OUTPUT_EDGE = 3        # lines of a command's output shown from each end
OUTPUT_WIDTH = 200     # a shown line is cut here


def output_edges(text: str) -> list[str]:
    """The first three and the last three lines of an output (all of it when it is that short), each cut at 200 characters;
    nothing for an output with no line. A person sees which tier a check script chose, also when the command passes."""
    lines = [line.rstrip() for line in text.splitlines() if line.strip()]
    kept = lines if len(lines) <= 2 * OUTPUT_EDGE else lines[:OUTPUT_EDGE] + lines[-OUTPUT_EDGE:]
    return [line if len(line) <= OUTPUT_WIDTH else line[:OUTPUT_WIDTH - 3] + '...' for line in kept]


def timing_lines(seconds: list[dict], cached: bool = False) -> list[str]:
    """One line for each command with its seconds and, under it, the edges of its output (indented); `cached`: the lines were read
    from the earlier pass, which the first of them says."""
    lines = []
    for item in seconds:
        lines.append(f'  {item["seconds"]:>7.1f}s  {item["label"]}: {item["command"]}')
        shown = item.get('output') or []
        if shown:
            lines.append('           output' + (' (from the earlier pass):' if cached else ':'))
            lines += ['             | ' + line for line in shown]
    lines.append(f'  {sum(item["seconds"] for item in seconds):>7.1f}s  in all')
    return lines


class Cancelled(Exception):
    """The caller set the event that cancels the check (the queue's dispatcher is stopping): the command that ran was ended, the copy and the
    slot are given back, and no record is written."""


def stop_group(process: subprocess.Popen) -> None:
    """Ends the command and everything it started: SIGTERM to its process group (the command runs in a session of its own), a short wait,
    then SIGKILL to the group, so that no child of a script is left behind."""
    for sent in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(process.pid, sent)
        except (ProcessLookupError, PermissionError):
            pass
        if sent == signal.SIGTERM:
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass   # the second signal follows; a child that ignored SIGTERM gets it as well
    try:
        process.communicate(timeout=5)
    except (subprocess.TimeoutExpired, ValueError, OSError):
        pass


def run_command(command: str, cwd: str, env: dict, limit: float, cancel=None) -> tuple[int, str]:
    """The command in a shell of a session of its own; (exit status, stdout and stderr). Raises `subprocess.TimeoutExpired` after `limit`
    seconds and `Cancelled` when the event `cancel` is set (looked at every fifth of a second); in both cases the whole process group is ended."""
    process = subprocess.Popen(command, shell=True, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               text=True, errors='replace', start_new_session=True)
    end = time.time() + limit
    try:
        while True:
            try:
                out, err = process.communicate(timeout=0.2)
                return process.returncode, out + err
            except subprocess.TimeoutExpired:
                pass
            if cancel is not None and cancel.is_set():
                stop_group(process)
                raise Cancelled()
            if time.time() >= end:
                stop_group(process)
                raise subprocess.TimeoutExpired(command, limit)
    except BaseException:
        if process.poll() is None:
            stop_group(process)
        raise


def run_baseline(root: str, cfg, base: str | None = None, force: bool = False, cancel=None) -> Outcome:
    """The check; an Outcome with the lines to print, or StageError (exit 2) naming the command or the files. When `[paths] trees_exclude`
    is set and a tree is made, the first line says so (`sparse.notice`, the sentence of a run), before the commands' output. `cancel`: an event
    (`threading.Event`) the caller may set to end the check at once (`Cancelled`)."""
    said: list[str] = []
    try:
        outcome = baseline_lines(root, cfg, base, force, said.append, cancel)
    except StageError as fault:
        if said:
            raise StageError([*said, *fault.lines], fault.code) from None
        raise
    if said:
        return Outcome(outcome.code, [*said, *outcome.lines], dict(outcome.facts, trees_exclude=list(getattr(cfg, 'trees_exclude', None) or [])))
    return outcome


def baseline_lines(root: str, cfg, base: str | None, force: bool, announce, cancel=None) -> Outcome:
    commit = taskstages.commit_of(root, base)
    commands = commands_of(cfg)
    if not commands:
        return Outcome(0, ['baseline: [tasks] names no checks and no tests_compile, so there is nothing to run on the base'],
                       {'base': commit, 'commands': 0})
    file = cache_file(commit, commands)
    kept = None if force else read_cache(file)
    if kept and kept.get('source') == 'merge':
        return Outcome(0, [f'baseline on {commit[:10]}: passed by the merge that made this commit ({kept.get("at", "")}): the checks ran on the '
                           'merged tree and passed. Not checked there: that the checks leave the tree clean. No command ran now '
                           '(`task baseline --force` checks fully)'],
                       {'base': commit, 'cached': True, 'source': 'merge', 'seconds': []})
    if kept:
        return Outcome(0, [f'baseline on {commit[:10]}: passed earlier ({kept.get("at", "")}); the base and the commands are the same, so '
                           'it is not run again (`task baseline --force` runs it)'] + timing_lines(kept['seconds'], cached=True),
                       {'base': commit, 'cached': True, 'seconds': kept['seconds']})
    limit = cfg.limits.get('acceptance_seconds') or 1800
    seconds = []
    # the environment of a run's commands (projectenv.environment): `[env]`, PANGOLOOP_BASE (this commit), PANGOLOOP_SLOT (a slot taken for
    # the duration), PANGOLOOP_REPO; the stage's name is `baseline-<first 10 of the commit>`, the copy is `{workspace}`; no task
    with projectenv.outside(root, cfg, f'baseline-{commit[:10]}', commit, paths.runs_folder(), prefix='pangoloop-baseline-',
                            tree=True, announce=announce) as outside:
        copy, env = outside.copy, outside.env
        if not outside.tree:   # with `[paths] trees = "slot"` the copy is the slot's `check` tree, showing the base already
            make_copy(root, commit, copy, outside.excluded)
        for label, command in commands:
            if cancel is not None and cancel.is_set():
                raise Cancelled()
            began = time.time()
            try:
                code, text = run_command(command, copy, env, limit, cancel)
            except subprocess.TimeoutExpired:
                raise StageError(f'baseline fault: `{command}` ({label}) did not end in {limit} seconds on a copy of the base '
                                 f'{commit[:10]}') from None
            seconds.append({'label': label, 'command': command, 'seconds': round(time.time() - began, 2),
                            'output': output_edges(text)})
            if code:
                raise StageError([f'baseline fault: `{command}` ({label}) exited {code} on a copy of the base {commit[:10]}; '
                                  'a command the plans rely on must pass before any work starts. The end of its output:',
                                  tail(text),
                                  *([f'not checked out in this tree ([paths] trees_exclude): {", ".join(outside.excluded)}; a check that '
                                     'needs one of these paths cannot find it'] if outside.excluded else [])])
        left = leftovers(copy)
    if left:
        raise StageError([f'baseline fault: after the commands, a copy of the base {commit[:10]} is not clean; git sees {len(left)} '
                          f'change{"" if len(left) == 1 else "s"} the commands made:', *['  ' + line for line in left[:SHOWN]],
                          *(['  ...'] if len(left) > SHOWN else []),
                          'cure: put build output that is not source into .gitignore, and take it out of git if it is tracked '
                          '(`git rm -r --cached <path>`), so that the checks leave nothing behind; otherwise every reviewer and '
                          'every scope check sees changes nobody asked for'])
    when = utc_now()
    write_cache(file, {'passed': True, 'base': commit, 'at': when, 'source': 'run', 'commands': commands, 'seconds': seconds,
                       'trees_exclude': list(getattr(cfg, 'trees_exclude', None) or [])})
    return Outcome(0, [f'baseline on {commit[:10]}: every command passed and the copy of the base is clean afterwards'] + timing_lines(seconds),
                   {'base': commit, 'cached': False, 'seconds': seconds})


def record_merge(root: str, cfg, commit: str, task: str | None = None) -> bool:
    """After a merge: the checks of [tasks] passed on the merged tree of `commit`, now the tip. Records the baseline as passed for it,
    with the source `merge` (whether the checks leave the tree clean was not looked at) and the merged task, when it is known.
    False when there is nothing to record."""
    commands = commands_of(cfg)
    if not commands:
        return False
    full = taskstages.commit_of(root, commit)
    write_cache(cache_file(full, commands), {'passed': True, 'base': full, 'at': utc_now(), 'source': 'merge', 'commands': commands,
                                             'seconds': [], 'clean_checked': False, 'task': task,
                                             'trees_exclude': list(getattr(cfg, 'trees_exclude', None) or [])})
    return True


def known(root: str, cfg, commit: str) -> bool:
    """True when the baseline of `commit` needs no run: a pass is recorded for it and these commands, or no command is named. Only reads
    the record (no copy is made and no command runs), so the queue's dispatcher may ask it in its loop."""
    commands = commands_of(cfg)
    if not commands:
        return True
    return read_cache(cache_file(taskstages.commit_of(root, commit), commands)) is not None


def require_known(root: str, cfg, base: str) -> None:
    """A seal that must not run the baseline (the queue's dispatcher checks it in a thread of its own): refuses when the record is not there."""
    if not known(root, cfg, base):
        raise StageError(f'the baseline of {base[:10]} is not recorded, and this seal was asked not to run it (the dispatcher checks it in a '
                         'thread of its own before a seal starts); check it first, or seal with `task seal` by hand')


def before_seal(root: str, cfg, base: str, say) -> None:
    """The first step of `task seal`: the baseline, its lines said; a fault stops the seal (exit 2) and names `--no-baseline`."""
    try:
        outcome = run_baseline(root, cfg, base)
    except StageError as fault:
        raise StageError([*fault.lines, 'nothing was sealed. Fix the cause, or seal without this check with `task seal --no-baseline`.'],
                         fault.code) from None
    for line in outcome.lines:
        say(line)
