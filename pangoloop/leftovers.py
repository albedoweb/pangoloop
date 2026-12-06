"""What a worker left running in a run's trees (December 5, 2026).

`pangoloop/children.py` covers what the ENGINE starts. Under the Hermes runner a worker's commands are started by the shared gateway
process, so nothing ties them to the run: a long measurement, a dev server or a test watcher can go on in the run's tree after a stop, a
normal end or a node limit stop, and a slot's tree can then be given to the next task. This module finds such processes by their CURRENT
DIRECTORY and ends them on request.

  - `in_trees(paths)`: the processes of this user whose current directory is inside one of the folders. macOS: one `lsof -a -d cwd -Fpn`
    call for the user's processes; Linux: `/proc/<pid>/cwd`. Left out always: the engine's own process, its ancestors, and the children
    a run's `state.json` records (they are `children.py`'s business: pass them in `exclude`). A process with a controlling terminal (a
    person's shell or editor) is never a leftover: it is listed apart, in `.terminal`, and never ended. A process whose command matches one of
    the `helpers` (regular expressions: what the runner names as its own, `Runner.helper_patterns`, and `[limits] leftovers_helpers`) is a helper
    of the runner (a language server of its file tools): listed apart, in `.helpers`, never a leftover, never ended, never a reason to keep a
    slot back. When the listing tool is missing
    or fails, the result's `.error` says why and nothing is read as "none".
  - `end(items)`: ends the listed processes that are PROVABLY the same (pid and start time as listed, read again at the kill): SIGTERM to
    the process alone (its group may be the gateway's), a bounded wait, then SIGKILL.

A process is also a leftover when its COMMAND LINE names a path inside one of the trees or the run's own folder (`also`), whatever its
current directory is: a measurement started from another folder with the tree's path in its arguments is found. One `ps` listing serves
the whole look.

The limit, said in SETUP: a process that neither works in a tree nor names a path of the run in its command line (a daemon that changed
directory and was started with relative names) is not seen."""
import os
import re
import signal
import subprocess
import sys
import time

from pangoloop import children

MODES = ('report', 'end', 'wait')
DEFAULT_MODE = 'end'
COMMAND_CUT = 200       # what a fact keeps of a command
SENTENCE_CUT = 80       # what a sentence says of a command
NAMED_MAX = 8           # processes a sentence names; the rest is "and M more"
GROUPS_MAX = 5          # groups of helpers a sentence names
INTERPRETERS = ('node', 'python', 'python3', 'sh', 'bash', 'zsh', 'ruby', 'perl', 'java')
NO_TERMINAL = ('', '?', '??')   # what `ps -o tty=` says for a process without a controlling terminal
TERM_WAIT_SECONDS = 3.0


class Found(list):
    """The leftovers: a list of {pid, started, command, cwd}. `.error` is a sentence when the processes could not be listed (the list is
    then empty and means nothing); `.terminal` holds the processes that have a controlling terminal (left alone, never ended)."""
    error: str | None = None
    terminal: list
    helpers: list

    def __init__(self, items=()):
        super().__init__(items)
        self.terminal = []
        self.helpers = []
        self.error = None


def _real(path: str) -> str:
    return os.path.realpath(path)


def _inside(cwd: str, folders: list[str]) -> bool:
    return any(cwd == folder or cwd.startswith(folder + os.sep) for folder in folders)


def _cwds_lsof(user: int) -> dict[int, str]:
    """pid -> current directory of every process of the user, from ONE call. Output of `-Fpn`: a line `p<pid>`, then for each selected
    file the lines `f<fd>` and `n<name>`."""
    done = subprocess.run(['lsof', '-w', '-a', '-d', 'cwd', '-u', str(user), '-Fpn'], capture_output=True, text=True, errors='replace',
                          stdin=subprocess.DEVNULL, timeout=60)
    if done.returncode not in (0, 1):   # 1: nothing selected
        raise RuntimeError(f'lsof exited {done.returncode}: ' + ((done.stderr or done.stdout).strip().splitlines() or ['no message'])[0][:200])
    found: dict[int, str] = {}
    pid = None
    for line in done.stdout.splitlines():
        if line.startswith('p') and line[1:].isdigit():
            pid = int(line[1:])
        elif line.startswith('n') and pid is not None:
            found[pid] = line[1:]
    return found


def _cwds_proc(user: int) -> dict[int, str]:
    found: dict[int, str] = {}
    for name in os.listdir('/proc'):
        if not name.isdigit():
            continue
        try:
            if os.stat(f'/proc/{name}').st_uid != user:
                continue
            found[int(name)] = os.readlink(f'/proc/{name}/cwd')
        except OSError:
            continue
    return found


def _cwds(user: int) -> dict[int, str]:
    if sys.platform.startswith('linux') and os.path.isdir('/proc/self'):
        return _cwds_proc(user)
    return _cwds_lsof(user)


def _commands(user: int) -> dict[int, str]:
    """pid -> full command line of every process of the user, from ONE `ps` call (empty when the call fails: the directory look still stands)."""
    try:
        done = subprocess.run(['ps', '-ww', '-u', str(user), '-o', 'pid=,command='], capture_output=True, text=True, errors='replace',
                              stdin=subprocess.DEVNULL, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return {}
    found: dict[int, str] = {}
    for line in done.stdout.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) == 2 and parts[0].isdigit():
            found[int(parts[0])] = parts[1]
    return found


def names_path(command: str, folders: list[str]) -> bool:
    """True when the command line contains a path that is one of the folders or lies inside one (a longer name, `tree2` for `tree`, is not)."""
    if not folders:
        return False
    wanted = '|'.join(re.escape(folder) for folder in folders)
    return re.search(r'(?<![\w.\-/])(?:' + wanted + r')(?![\w.\-])', command) is not None


def _ancestors() -> set[int]:
    found, pid = set(), os.getpid()
    for _ in range(64):
        found.add(pid)
        parent = children._ps(pid, 'ppid')
        if not parent.isdigit() or int(parent) <= 1:
            break
        pid = int(parent)
    return found


def helper_patterns(cfg) -> list[str]:
    """The regular expressions of the helpers for a configuration: those of its runner, then `[limits] leftovers_helpers`."""
    from pangoloop.runners import get_runner
    found: list[str] = []
    try:
        found += list(get_runner(cfg.runner, cfg.settings()).helper_patterns())
    except Exception:   # noqa: BLE001 (a runner that cannot be built names no helpers; its own checks say why)
        pass
    return found + list(getattr(cfg, 'leftovers_helpers', []) or [])


def snapshot() -> tuple[dict[int, str], dict[int, str]]:
    """The one listing a look needs: (pid -> current directory, pid -> command line) of this user's processes. Raises like `_cwds`."""
    return _cwds(os.getuid()), _commands(os.getuid())


def in_trees(paths: list[str], exclude: set[int] | None = None, helpers: list[str] | None = None, also: list[str] | None = None,
             listing: tuple | None = None) -> Found:
    """The leftovers in the given folders (see the module's text): processes that work in one of them, or whose command line names a path in
    one of them or in a folder of `also` (the run's own folder). A folder that does not exist gives nothing. `listing` is the result of
    `snapshot()` when the caller looks at many runs with one listing."""
    result = Found()
    wanted = [re.compile(item) for item in helpers or []]
    folders = [_real(path) for path in paths if path and os.path.isdir(path)]
    named = list(dict.fromkeys(folders + [_real(path) for path in also or [] if path and os.path.isdir(path)]
                               + [os.path.abspath(path) for path in list(paths) + list(also or []) if path and os.path.isdir(path)]))
    if not named:
        return result
    try:
        cwds, argvs = listing if listing is not None else snapshot()
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        result.error = ('could not be listed: the listing tool (lsof) is missing' if isinstance(error, FileNotFoundError)
                        else f'could not be listed: {error}')
        return result
    skip = _ancestors() | set(exclude or ())
    for pid in sorted(set(cwds) | set(argvs)):
        cwd = cwds.get(pid, '')
        if pid in skip or not ((cwd and _inside(_real(cwd), folders)) or names_path(argvs.get(pid, ''), named)):
            continue
        started = children.start_time(pid)
        if not started:   # gone since the listing
            continue
        command = children._ps(pid, 'command')
        item = {'pid': pid, 'started': started, 'command': command[:COMMAND_CUT], 'cwd': cwd}
        if any(pattern.search(command) for pattern in wanted):
            result.helpers.append(item)
            continue
        (result if children._ps(pid, 'tty') in NO_TERMINAL else result.terminal).append(item)
    return result


def recorded_pids(runs: str) -> set[int]:
    """The pids that the runs of a runs folder record as their children (`children.py` covers them)."""
    from pangoloop import resume
    found: set[int] = set()
    try:
        names = os.listdir(runs)
    except OSError:
        return found
    for name in names:
        state = resume.read_state(os.path.join(runs, name)) if os.path.isdir(os.path.join(runs, name)) else None
        for item in ((state or {}).get('children') or {}).values():
            if isinstance(item, dict) and isinstance(item.get('pid'), int):
                found.add(item['pid'])
    return found


def _named(items: list[dict]) -> str:
    """At most NAMED_MAX processes as `pid command`, each command cut at SENTENCE_CUT characters, then `and M more`."""
    parts = [f'{item["pid"]} {item["command"][:SENTENCE_CUT]}' + ('...' if len(item['command']) > SENTENCE_CUT else '') for item in items[:NAMED_MAX]]
    if len(items) > NAMED_MAX:
        parts.append(f'and {len(items) - NAMED_MAX} more')
    return ', '.join(parts)


def base_name(command: str) -> str:
    """What a command is called in a group: the base name of its program, or, for an interpreter, of the script it runs."""
    words = command.split()
    for word in words:
        name = os.path.basename(word)
        if word.startswith('-') or name in INTERPRETERS:
            continue
        return name or word
    return words[0] if words else '?'


def helpers_clause(helpers: list[dict]) -> str:
    """`N helpers of the runner are left alone (tsserver x12, typingsInstaller.js x6)`: the commands' base names grouped, at most GROUPS_MAX groups."""
    counts: dict[str, int] = {}
    for item in helpers:
        name = base_name(item['command'])
        counts[name] = counts.get(name, 0) + 1
    groups = sorted(counts.items(), key=lambda pair: -pair[1])
    shown = [f'{name} \u00d7{count}' for name, count in groups[:GROUPS_MAX]]
    rest = sum(count for _, count in groups[GROUPS_MAX:])
    if rest:
        shown.append(f'and {rest} more')
    number = len(helpers)
    return f'{number} helper{"s" if number != 1 else ""} of the runner {"are" if number != 1 else "is"} left alone ({", ".join(shown)})'


def sentence(found, what: str = "this run's trees") -> str | None:
    """The one sentence that names what works in the trees (None when nothing does): the leftovers (at most NAMED_MAX named, each command cut at
    SENTENCE_CUT characters), the processes with a terminal, and the helpers of the runner as one short clause."""
    if getattr(found, 'error', None):
        return f'the processes in {what} {found.error}'
    text = ''
    if len(found):
        text = f'{len(found)} process{"es" if len(found) != 1 else ""} still work{"" if len(found) != 1 else "s"} in {what}: ' + _named(list(found))
    apart = list(getattr(found, 'terminal', []))
    if apart:
        text += ('; ' if text else '') + 'left alone: has a terminal: ' + _named(apart)
    helpers = list(getattr(found, 'helpers', []))
    if helpers:
        text += ('; ' if text else '') + helpers_clause(helpers)
    return text or None


def end(items: list[dict], wait: float = TERM_WAIT_SECONDS) -> tuple[list[str], list[str]]:
    """Ends the processes in `items` that are provably the same as listed. Returns (what was ended, what was left alone and why)."""
    ended: list[str] = []
    alone: list[str] = []
    victims: list[dict] = []
    for item in items:
        label = f'{item["pid"]} {item["command"]}'
        now = children.start_time(item['pid'])
        stat = children._ps(item['pid'], 'stat')
        if not now or not stat or stat.startswith('Z'):
            continue   # gone already (a zombie is gone): nothing to say
        if now != item.get('started'):
            alone.append(f'{label}: a process with this pid runs now, but it did not start at the listed time, so it is not the one listed')
            continue
        victims.append(item)
    for item in victims:
        try:
            os.kill(item['pid'], signal.SIGTERM)   # the process alone: its group may be the gateway's
        except (ProcessLookupError, PermissionError):
            pass
    deadline = time.time() + wait
    while time.time() < deadline and any(_same(item) for item in victims):
        time.sleep(0.05)
    for item in victims:
        label = f'{item["pid"]} {item["command"]}'
        if _same(item):   # still the same process, still alive: it did not end at SIGTERM
            try:
                os.kill(item['pid'], signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            time.sleep(0.1)
        if _same(item):
            alone.append(f'{label}: could not be ended')
        else:
            ended.append(label)
    return ended, alone


def _same(item: dict) -> bool:
    return children.is_same_process(item)


def trees_of_run(folder: str, state: dict) -> list[str]:
    """The trees of a run: its workspace and its nodes' worktrees from the state, the folders under `<run>/wt`, and, for a run whose trees
    stand in a slot, every tree of that slot (root, check and the nodes')."""
    from pangoloop import slottrees
    found = list(slottrees.trees_of(state))
    copies = os.path.join(folder, 'wt')
    if os.path.isdir(copies):
        found += [os.path.join(copies, name) for name in sorted(os.listdir(copies))]
    root = os.path.join(folder, 'root')
    if os.path.isdir(root):
        found.append(root)
    if state.get('trees') == 'slot' and isinstance(state.get('slot'), int):
        found += slottrees.all_trees(os.path.dirname(os.path.abspath(folder)), state['slot'])
    return [path for path in dict.fromkeys(found) if path and os.path.isdir(path)]
