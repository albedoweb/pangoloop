"""What is done to a run from outside, after or while its engine lives: `land`, `stop` and `cleanup` (December 3, 2026, isolated
runs; `cleanup` moved here from pangoloop/cli.py, unchanged, with `--workspace` added).

Each function returns (exit status, lines to print, lines for standard error) and never prints, so that the command line and the
short `run` both use them.

  - `land`: an isolated run's result commit becomes an uncommitted change of the project folder (index untouched, new files
    untracked: what a run that is not isolated leaves). Everything is checked before anything is applied; nothing is applied
    partly. Afterwards the workspace is removed and state.json says the result was landed.
  - `stop`: ends a live run from outside: SIGTERM to the engine named in lock.json (after proving it is the same process by
    its start time), a wait, SIGKILL after a limit, then what `cleanup` does.
  - `cleanup`: stops what a killed engine left running; `workspace=True` also removes the run's workspace and node worktrees
    and the run's node branches (`pangoloop/<run>/n/<node>`), says each branch it removed, and names the result branch it left
    with the command that deletes it (the result is the run's product; it is never removed here). With `[paths] trees = "slot"` the
    trees of a run belong to a slot and are never deleted: `cleanup --workspace` detaches and cleans them in place and drops the claim
    on the slot (an unparked slot is free for the next run).
"""
import os
import shutil
import signal
import subprocess
import time

from pangoloop import children, config, containers, leftovers as left, resume, slots, slottrees

Report = tuple[int, list[str], list[str]]


def _live_engine(folder: str) -> dict | None:
    """The lock of the run when the process it names is alive and is provably the engine (same start time), else None."""
    held = resume.read_json(os.path.join(folder, resume.LOCK_FILE))
    if isinstance(held, dict) and resume.process_alive(held.get('pid'), held.get('process_started')):
        return held
    return None


def _project_of(state: dict) -> str:
    return state.get('project') or state['repo']


# ---------------------------------------------------------------- cleanup

def remove_worktrees(project: str, folder: str, state: dict) -> list[str]:
    """Removes the run's workspace and its node worktrees (the folders under `<run>/wt` and those the state lists), not the
    branches. `git worktree remove --force` first; a folder git no longer knows is deleted, and this run's entries that point
    at a missing folder are pruned (only this run's: see resume.prune_own)."""
    wanted: list[str] = []
    if state.get('workspace'):
        wanted.append(state['workspace'])
    for record in (state.get('nodes') or {}).values():
        wanted += [item.get('path') for item in record.get('worktrees', []) if item.get('path')]
    copies = os.path.join(folder, 'wt')
    if os.path.isdir(copies):
        wanted += [os.path.join(copies, name) for name in sorted(os.listdir(copies))]
    lines: list[str] = []
    for path in dict.fromkeys(wanted):
        if not os.path.isdir(path):
            continue
        error = resume.remove_worktree(project, path)
        if error:
            shutil.rmtree(path, ignore_errors=True)
        lines.append(f'removed the worktree {path}' + (f' (git could not remove it: {error}; the folder was deleted and the entry '
                                                       'is pruned below)' if error else ''))
    resume.prune_own(project, folder)
    return lines


def slot_cleanup(folder: str, state: dict, scrub: list[str] | None = None) -> list[str]:
    """`cleanup --workspace` of a run whose trees stand in a slot (`[paths] trees = "slot"`): the trees are not deleted (their build
    output is what the next run starts from) but shown detached at the run's base and cleaned in place, and the claim on the slot
    goes, so that the slot is free (it was PARKED while the run kept its trees for a resume). Done under the slot's lock; a slot that a
    live process holds is left as it is, with a line that says so. `scrub` (the seal, whose workers wrote the hidden tests: a list of
    file names) does the same for a run that gave its trees back already, and removes those files from every tree, ignored or not."""
    number, name = state.get('slot'), os.path.basename(folder.rstrip(os.sep))
    runs = os.path.dirname(os.path.abspath(folder))
    if not isinstance(number, int):
        return ['no slot is recorded for this run; its trees were not touched']
    if state.get('trees_released') and scrub is None:
        return [f'the trees of this run were given back to slot {number} when it ended; there is nothing of it to remove there']
    handle = slottrees.hold(runs, number)
    if handle is None:
        return [f'slot {number} is held by a live process; its trees were not touched, and the claim stays (clean up again when that run is over)']
    try:
        claim = slots.read_claim(runs, number)
        if claim is not None and claim['run'] != name:
            return [f"slot {number} holds the trees of the run {claim['run']} now; nothing of {name} is there"]
        hidden = slottrees.hidden_folder(_project_of(state))
        trees = list(dict.fromkeys(slottrees.trees_of(state) + slottrees.all_trees(runs, number)))   # every tree of the slot
        errors = slottrees.reset(trees, state.get('base') or 'HEAD', hidden)
        for tree in trees:   # a hidden file goes whatever git thinks of it
            for name in scrub or []:
                try:
                    os.remove(os.path.join(tree, name))
                except OSError:
                    pass
        if errors:
            return [f'slot {number}: the trees could not be cleaned in place ({"; ".join(errors)}); the claim stays']
        slots.drop_claim(runs, number, name)
        state['trees_released'] = True
        state['trees_note'] = (f'the trees were detached and cleaned in place (kept for the next run in slot {number}, not deleted); '
                               'the claim on the slot is dropped')
        return [f'slot {number}: the trees of {name} were detached and cleaned in place, not deleted: they keep their build output for the '
                'next run; the slot is free']
    finally:
        slots.release([handle])


def git_lines(project: str, *args: str) -> tuple[int, str]:
    """(exit status, the text of standard output or else of standard error) of a git command in the project, through
    resume.run_git (it waits out a lock another git process holds)."""
    done = resume.run_git(['git', '-C', project, *args], capture_output=True, text=True)
    return done.returncode, (done.stdout if done.returncode == 0 else (done.stderr or done.stdout)).strip()


def remove_node_branches(project: str, name: str) -> list[str]:
    """Deletes the run's node branches, `pangoloop/<run>/n/<node>`, and says each one; a branch git will not delete (it is still
    checked out in a worktree that could not be removed) is said with git's words and left."""
    code, listed = git_lines(project, 'for-each-ref', '--format=%(refname:short)', f'refs/heads/pangoloop/{resume.ref_part(name)}/n/')
    lines = []
    for branch in listed.split() if code == 0 else []:
        code, text = git_lines(project, 'branch', '-D', branch)
        lines.append(f'removed the branch {branch}' if code == 0 else f'could not remove the branch {branch}: {text[-200:]}')
    return lines


def result_branch_left(project: str, state: dict) -> list[str]:
    """One line about the result branch that stays, with the command that deletes it; nothing when the run has none."""
    branch = state.get('result_branch')
    if not branch:
        return []
    code, _ = git_lines(project, 'show-ref', '--verify', '-q', f'refs/heads/{branch}')
    if code != 0:
        return []
    return [f'left the result branch {branch} (the run\'s product); `git branch -D {branch}` deletes it']


def leftover_lines(folder: str, state: dict, end: bool) -> list[str]:
    """What works in the run's trees that no child record covers (pangoloop/leftovers.py): said, or with `end` ended (the provably-same
    ones, SIGTERM to the process alone). A listing that failed says so and is never read as none."""
    runs = os.path.dirname(os.path.abspath(folder))
    name = os.path.basename(os.path.abspath(folder))
    try:
        try:
            helpers = left.helper_patterns(config.load(check_engine=False))
        except SystemExit:
            helpers = []   # a configuration that does not load names no helpers
        trees = left.trees_of_run(folder, state)
        found = left.in_trees(trees, exclude=left.recorded_pids(runs), helpers=helpers, also=[folder])
    except Exception as error:   # noqa: BLE001
        return [f"the processes in this run's trees could not be listed: {type(error).__name__}: {error}"]
    lines: list[str] = []
    if found.error:
        return [f"the processes in this run's trees {found.error}"]
    if end and found:
        ended, alone = left.end(list(found))
        lines += [f'ended {label}' for label in ended] + [f'left alone {line}' for line in alone]
        try:   # what is still alive after the end, said at once (a process that ignored SIGKILL, or one a moment too young to list before)
            found = left.in_trees(trees, exclude=left.recorded_pids(runs), helpers=helpers, also=[folder])
        except Exception:   # noqa: BLE001
            found = left.Found()
        if found.error:
            return lines + [f"the processes in this run's trees {found.error}"]
        if found:
            lines.append('still alive: ' + left.sentence(found) + f'; `pangoloop cleanup {name} --leftovers` ends them again')
            found.terminal, found.helpers = [], []
    elif found:
        lines.append(left.sentence(found) + f'; end them with `pangoloop cleanup {name} --leftovers`')
        found.terminal, found.helpers = [], []   # said below
    if found.terminal:
        lines.append('left alone: has a terminal: ' + left._named(found.terminal))
    if found.helpers:   # one short clause, and no advice: nothing is left to end
        lines.append(left.helpers_clause(found.helpers))
    return lines


def cleanup(folder: str, workspace: bool = False, scrub: list[str] | None = None, leftovers: bool = False) -> Report:
    """Stops the children recorded in the run's state that are still the same processes; with `workspace`, then removes the
    run's workspace and node worktrees (the work in them that is not on a branch goes with them). Refused (2) for a live run
    and for a folder that is not a run."""
    held = _live_engine(folder)   # asked first: an engine that is gone has written all it will write, so the state read after is final
    state = resume.read_state(folder)
    if state is None:
        return 2, [], [f'pangoloop: cannot clean up: {folder} is not a run folder with a state file']
    if held:
        return 2, [], [f"pangoloop: the run is being run by process {held.get('pid')} (started {held.get('started_at')}); "
                       'nothing was stopped. Stop that engine first (`pangoloop stop <run>`)']
    recorded = state.get('children') or {}
    lines = children.stop_recorded(recorded)
    say_no_children = not lines   # said last, and only when nothing else was done
    if recorded:
        state['children'] = {}
        resume.write_state(folder, state)
    extra = leftover_lines(folder, state, leftovers)
    lines += extra
    say_no_children = say_no_children and not extra
    try:
        lines += resume.remove_own_locks(_project_of(state), folder)
    except OSError:
        pass
    if workspace:
        if state.get('trees') == 'slot':
            removed = slot_cleanup(folder, state, scrub)
        else:
            removed = remove_worktrees(_project_of(state), folder, state)
        lines += removed or ['no workspace or node worktree to remove']
        lines += remove_node_branches(_project_of(state), os.path.basename(folder.rstrip(os.sep)))
        lines += result_branch_left(_project_of(state), state)
        if state.get('isolated') or state.get('leftover_worktrees'):
            if state.get('isolated') and (state.get('trees') != 'slot' or state.get('trees_released')):
                state['workspace_removed'] = True
            state['leftover_worktrees'] = []   # removed just now (a failure above says so in the lines)
            resume.write_state(folder, state)
    if say_no_children and not workspace:
        lines.append('nothing recorded is still running' if recorded else 'no children recorded')
    return 0, lines, []


# ---------------------------------------------------------------- stop

def stop(folder: str, wait: float = 30.0) -> Report:
    """Ends a live run. SIGTERM goes to the engine named in lock.json, and only when the process of that id has the start time
    the lock recorded (a process id alone is never enough: ids are reused). The engine's own handler stops its workers and
    commands and writes result.json; after `wait` seconds it is killed (SIGKILL), and then `cleanup` is done for the run.
    Exit 0 when the run is not live at the end (also when it was not live at the start), 1 when it could not be stopped."""
    state = resume.read_state(folder)
    if state is None:
        return 2, [], [f'pangoloop: cannot stop: {folder} is not a run folder with a state file']
    held = _live_engine(folder)   # one look: the process that is signalled is the one that was proven alive (a second look could find the lock of another engine)
    if not held:
        return 0, ['the run is not running; nothing to stop'] + remove_containers_of(state, folder), []
    pid, started = held.get('pid'), held.get('process_started')
    if not started:
        return 1, [], [f'pangoloop: the lock of the run names process {pid} but records no start time, so it cannot be proven '
                       'to be the engine; nothing was signalled. Stop it yourself if you know it is']
    lines = [f'stopping the engine, process {pid}']
    _signal(pid, signal.SIGTERM)
    if not _wait_gone(pid, started, wait):
        if resume.process_alive(pid, started):   # still the same process
            lines.append(f'the engine did not end in {wait:g} seconds; killed')
            _signal(pid, signal.SIGKILL)
            _wait_gone(pid, started, 10)
    if resume.process_alive(pid, started):
        return 1, lines, [f'pangoloop: process {pid} could not be stopped']
    code, more, errors = cleanup(folder, leftovers=_leftovers_end())   # `[limits] leftovers = "end"`: the processes the run left are ended now, and what is still alive is said
    more = more + remove_containers_of(state, folder)
    return (0 if code == 0 else code), lines + more + ['the run is stopped'], errors


def remove_containers_of(state: dict, folder: str) -> list[str]:
    """The containers labelled with the run (`[container]`, pangoloop/containers.py) are removed; a line says how many. [] without `[container]`."""
    try:
        cfg = config.load(check_engine=False)
    except SystemExit:
        return []
    name = str(state.get('run') or os.path.basename(folder.rstrip(os.sep)))
    found = containers.remove_run(cfg, name) + containers.remove_worker_boxes_of_run(cfg, os.path.dirname(os.path.abspath(folder.rstrip(os.sep))), name)
    return [f'removed {found} container{"" if found == 1 else "s"} of the run'] if found else []


def _leftovers_end() -> bool:
    """True when the configuration says `[limits] leftovers = "end"` (a configuration that does not load says "end" too: it is the default)."""
    try:
        return config.load(check_engine=False).leftovers == 'end'
    except SystemExit:
        return True


def _signal(pid: int, sign: int) -> None:
    """Signals the engine whose pid was proven alive a moment ago. It may have gone since (`ProcessLookupError`), or be a zombie that
    nobody collected, which macOS answers with `PermissionError`: both mean "already gone", and the wait that follows says so."""
    try:
        os.kill(pid, sign)
    except (ProcessLookupError, PermissionError):
        pass


def _wait_gone(pid: int, started: str, seconds: float) -> bool:
    end = time.time() + seconds
    while time.time() < end:
        if not resume.process_alive(pid, started):
            return True
        time.sleep(0.1)
    return not resume.process_alive(pid, started)


# ---------------------------------------------------------------- land

def _bytes(cwd: str, *args: str, data: bytes | None = None, env: dict | None = None) -> subprocess.CompletedProcess:
    return resume.run_git(['git', '-c', 'core.quotepath=off', *args], cwd=cwd, capture_output=True, input=data,
                          env=dict(os.environ, **(env or {})))


def land(folder: str) -> Report:
    """Puts a verified isolated run's result commit into the project folder as an uncommitted change. Refuses (2), changing
    nothing, when: the run is live, is not isolated, was landed already, is not verified or has no result commit; the project
    folder's HEAD is not the run's base; applying would touch a file that is changed or untracked there; or the patch does not
    apply. Then removes the workspace and records `landed` in state.json."""
    state = resume.read_state(folder)
    name = os.path.basename(os.path.normpath(folder))
    if state is None:
        return 2, [], [f'pangoloop: cannot land: {folder} is not a run folder with a state file']
    if _live_engine(folder):
        return 2, [], [f'pangoloop: the run {name} is still running; land its result after it ends']
    if not state.get('isolated'):
        return 2, [], [f'pangoloop: the run {name} was not isolated, so there is nothing to land: its work was left in the '
                       'project folder as an uncommitted change']
    if state.get('landed'):
        return 2, [], [f"pangoloop: the result of {name} was landed already (at {state.get('landed_at')}); a result is landed "
                       'once. Its commit is still on the branch ' + str(state.get('result_branch'))]
    result = resume.read_json(os.path.join(folder, 'result.json')) or {}
    if result.get('verdict') != 'verified':
        return 2, [], [f"pangoloop: the run {name} is not verified (verdict {result.get('verdict') or 'none yet'}); only a "
                       'verified run is landed. `pangoloop resume ' + name + '` continues it']
    commit, base, branch = state.get('result_commit'), state['base'], state.get('result_branch')
    if not commit:
        return 2, [], [f'pangoloop: the run {name} has no result commit (its accepted work did not differ from the base), so '
                       'there is nothing to land']
    project = _project_of(state)
    top = resume.out(project, 'rev-parse', '--show-toplevel') or project
    head = resume.out(top, 'rev-parse', 'HEAD')
    if head != base:
        return 2, [], [f'pangoloop: the project folder is at {head[:10]}, but the base of the run {name} is {base[:10]}: the '
                       f'branch moved on since. Nothing was applied. The result is the commit {commit[:10]} on {branch}; '
                       'merge or cherry-pick it yourself']
    touched = _bytes(top, 'diff', '--name-only', '-z', '--no-renames', base, commit).stdout
    if not touched:
        return 2, [], [f'pangoloop: the result commit of {name} changes no file; nothing to land']
    status = _bytes(top, 'status', '--porcelain', '-z', '--no-renames', '--untracked-files=all')
    if status.returncode:
        return 2, [], ['pangoloop: `git status` failed in the project folder (' + status.stderr.decode(errors='replace').strip()[-300:]
                       + '). Nothing was applied']
    wanted = {item for item in touched.split(b'\0') if item}
    busy = sorted(entry[3:].decode(errors='replace') for entry in status.stdout.split(b'\0')
                  if len(entry) > 3 and entry[3:] in wanted)
    if busy:
        names = ', '.join(busy[:10]) + (f' and {len(busy) - 10} more' if len(busy) > 10 else '')
        return 2, [], [f'pangoloop: the result of {name} touches files that are changed or untracked in the project folder: '
                       f'{names}. Nothing was applied. Commit, stash or move your changes, then land again']
    patch = _bytes(top, 'diff', '--binary', '--no-renames', base, commit).stdout
    check = _bytes(top, 'apply', '--check', data=patch)
    if check.returncode:
        return 2, [], ['pangoloop: the result does not apply to the project folder as it is (' + check.stderr.decode(errors='replace').strip()[-400:]
                       + '). Nothing was applied']
    applied = _bytes(top, 'apply', data=patch)
    if applied.returncode:
        return 1, [], ['pangoloop: applying the result failed after the check passed (' + applied.stderr.decode(errors='replace').strip()[-400:]
                       + '). Look at `git status` in the project folder']
    count = len([item for item in touched.split(b'\0') if item])
    lines = [f'landed: {count} file{"" if count == 1 else "s"} of {name} (result commit {commit[:10]}) '
             f'{"is" if count == 1 else "are"} now an uncommitted change in {project}; the index is untouched']
    workspace = state.get('workspace')
    if state.get('trees') == 'slot':   # the trees belong to the slot; they stay for the next run (and are detached already)
        lines.append(f"the trees stay with slot {state.get('slot')} for the next run, so there is no workspace to remove; the branches stay")
    elif workspace and os.path.isdir(workspace):
        error = resume.remove_worktree(project, workspace)
        if error:
            shutil.rmtree(workspace, ignore_errors=True)
            resume.prune_own(project, folder)
        lines.append('the workspace was removed; the branches stay' + (f' (git could not remove it: {error}; the folder was deleted '
                                                                       'and the entry pruned)' if error else ''))
    state.update(landed=True, landed_at=resume.stamp(), landed_on=head, workspace_removed=True)
    resume.write_state(folder, state)
    return 0, lines, []
