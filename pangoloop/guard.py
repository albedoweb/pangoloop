"""Who is calling: a worker (a model session of a run), or not. One helper that every refusal uses.

A worker has a terminal with the user's rights. What the engine can do is refuse the ordinary case: a worker that types `pangoloop sealed ...`
(or another command that would let it rule on its own work). Three signs say that a caller is a worker, and any ONE of them is enough:

  variable   `PANGOLOOP_WORKER` is in the environment of the process. The engine sets it for a model session. A runner may drop it
             on the way to the worker's terminal (Hermes does: its terminal tool passes `PATH` and little else).
  launcher   the call went through the worker launcher, `<run folder>/bin-worker-<worker>/pangoloop`, which is the only `pangoloop` on the PATH of
             a model session. It sets the variable itself, and `PANGOLOOP_WORKER_VIA=launcher`. The commands of the engine's own nodes (script
             steps, acceptance commands, integration checks) have the plain launcher `<run folder>/bin/pangoloop`, which marks nothing.
  ancestry   a model session that an engine started is among the ancestors of the calling process. The engine writes one small file for
             each session, `<registry>/<pid>`, with the process's start time, while the session lives. A runner whose terminal commands
             are children of the session (the ordinary case) shows the file in the ancestry. Under Hermes the terminal runs under a
             daemon that is not a descendant of the session, so there only the launcher and the variable work.

What this does NOT stop: a worker with a terminal can call the engine's files by their full path with a cleaned environment (`env -i`),
from a process it detached from its ancestors, or read the store's folder with `cat`. The next layer is `sealed seen` and the label
`hidden_seen`: such a run does not merge by itself (see pangoloop/queue.py)."""
import contextlib
import io
import json
import os
import subprocess
import sys

WORKER_REFUSAL = 'sealed checks are run by the engine, never by a worker'   # what `pangoloop sealed` says to a model session
VARIABLE = 'PANGOLOOP_WORKER'
VIA = 'PANGOLOOP_WORKER_VIA'
# the commands that would let a worker rule on its own work: (command, subcommands that are refused; None = every one)
REFUSED = {'sealed': None,
           'queue': ('rule', 'answer', 'retry', 'return', 'cancel', 'hold', 'release', 'done'),
           'requests': ('answer', 'retry'),
           'task': ('seal', 'finish')}
HOW = {'variable': 'the variable PANGOLOOP_WORKER, which the engine sets for a model session',
       'launcher': "the worker's launcher, the only `pangoloop` on the PATH of a model session",
       'ancestry': 'its ancestry: a model session that an engine started is among the ancestors of this process'}


def registry_folder() -> str:
    """Where the engines write the sessions they run: one file for each, named by the session's pid. The same place for every project of
    this user, because a process that asks has no way to know which project's engine started the session above it."""
    return os.environ.get('PANGOLOOP_WORKER_REGISTRY') or f'/tmp/pangoloop-workers-{os.getuid()}'


def _proc_info(pid: int) -> tuple[int, str] | None:
    """(the parent's pid, the start time as `seconds.microseconds`) of a process, read from the kernel through libproc (macOS), or None.
    This works where `ps` does not: `ps` is a setuid program, and a process under `sandbox-exec` (pangoloop/isolation.py) may not run one, so
    the ancestry of a worker inside the sandbox could not be read with it (found December 5, 2026)."""
    if sys.platform != 'darwin':
        return None
    try:
        import ctypes
        import ctypes.util
        import struct
        library = ctypes.CDLL(ctypes.util.find_library('proc'), use_errno=True)
        size = 136   # struct proc_bsdinfo
        buffer = ctypes.create_string_buffer(size)
        if library.proc_pidinfo(int(pid), 3, ctypes.c_uint64(0), buffer, size) != size:   # PROC_PIDTBSDINFO
            return None
        parent = struct.unpack_from('I', buffer.raw, 16)[0]
        seconds, microseconds = struct.unpack_from('QQ', buffer.raw, 120)
        return parent, f'{seconds}.{microseconds:06d}'
    except Exception:   # noqa: BLE001 (no libproc: the caller falls back to ps)
        return None


def _start_time(pid: int) -> str:
    found = _proc_info(pid)
    if found:
        return found[1]
    try:
        return subprocess.run(['ps', '-o', 'lstart=', '-p', str(pid)], capture_output=True, text=True).stdout.strip()
    except OSError:
        return ''


def register(pid: int, worker: str, run: str) -> None:
    """The engine started a model session `pid` for the worker `worker` of the run `run`: written until `unregister`. Never fails the run."""
    try:
        folder = registry_folder()
        os.makedirs(folder, mode=0o700, exist_ok=True)
        temporary = os.path.join(folder, f'.{pid}.{os.getpid()}.tmp')
        with open(temporary, 'w') as handle:
            json.dump({'pid': pid, 'started': _start_time(pid), 'worker': worker, 'run': run}, handle)
        os.replace(temporary, os.path.join(folder, str(pid)))
    except OSError:
        pass


def unregister(pid: int) -> None:
    try:
        os.remove(os.path.join(registry_folder(), str(pid)))
    except OSError:
        pass


def ancestors(pid: int | None = None) -> list[int]:
    """The pids above `pid` (default: this process), nearest first, up to pid 1 (one `ps` for the whole table)."""
    pid = os.getpid() if pid is None else pid
    if _proc_info(pid):   # macOS: the kernel's own answer, one process at a time, with no `ps` to run
        found, seen = [], {pid}
        while (info := _proc_info(pid)) and info[0] > 0 and info[0] not in seen:
            pid = info[0]
            seen.add(pid)
            found.append(pid)
        return found
    try:
        table = subprocess.run(['ps', '-A', '-o', 'pid=,ppid='], capture_output=True, text=True).stdout
    except OSError:
        return []
    parent = {}
    for line in table.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            parent[int(parts[0])] = int(parts[1])
    found, seen = [], {pid}
    while pid in parent and parent[pid] > 0 and parent[pid] not in seen:
        pid = parent[pid]
        seen.add(pid)
        found.append(pid)
    return found


def by_ancestry(pid: int | None = None) -> dict | None:
    """The registered model session among the ancestors of the process, or None. A file counts only when the process of that pid has the start
    time written in it (a pid alone is reused)."""
    folder = registry_folder()
    try:
        if not os.listdir(folder):
            return None
    except OSError:
        return None
    for ancestor in ancestors(pid):
        try:
            with open(os.path.join(folder, str(ancestor))) as handle:
                data = json.load(handle)
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and data.get('started') and data['started'] == _start_time(ancestor):
            return {'worker': str(data.get('worker') or 'a worker'), 'run': data.get('run'), 'how': 'ancestry'}
    return None


def caller_worker(environ=None, pid: int | None = None) -> dict | None:
    """{'worker', 'how'} when the caller is a model session of a run (`how` is `variable`, `launcher` or `ancestry`), else None. A person, an
    agent in a terminal of its own and the engine's own script and acceptance commands are not workers."""
    environ = os.environ if environ is None else environ
    worker = (environ.get(VARIABLE) or '').strip()
    if worker:
        return {'worker': worker, 'run': environ.get('PANGOLOOP_RUN'), 'how': 'launcher' if environ.get(VIA) == 'launcher' else 'variable'}
    return by_ancestry(pid)


def refused_command(command: str, rest: list[str]) -> bool:
    """True when `pangoloop <command> <rest...>` is one of the commands a worker may not run."""
    if command not in REFUSED:
        return False
    only = REFUSED[command]
    if only is None:
        return True
    first, skip = None, False
    for item in rest:   # the first word that is not an option or an option's value (`--project <folder>`, `--config <file>`)
        if skip:
            skip = False
        elif item in ('--project', '--config'):
            skip = True
        elif not item.startswith('-'):
            first = item
            break
    return first in only


def sealed_sentence(who: dict) -> str:
    return (f'pangoloop sealed: {WORKER_REFUSAL}; this is the session of the worker {who["worker"]} (recognised by {HOW[who["how"]]}), so nothing '
            'was done and no store was touched. Finish your own work: the engine runs the sealed check again when you are done. If you need to '
            'ask something, write it in your answer as a request. Do not look for the store.')


def other_sentence(command: str, rest: list[str], who: dict) -> str:
    named = ' '.join([command, *[item for item in rest if not item.startswith('-')][:1]])
    return (f'pangoloop {named}: refused; this is the session of the worker {who["worker"]} (recognised by {HOW[who["how"]]}). A worker does not '
            'seal, answer, rule on, return or cancel work, its own or another\'s, so nothing was done. Finish your own work: the engine runs the '
            'checks when you are done. If you need to ask something, write it in your answer as a request.')


HIDDEN = '<hidden from a worker>'
NOT_HIDDEN = ('run', 'resume', 'view', 'stop', 'land', 'init')   # long-running or writing commands whose output is streamed as it is made


def store_places() -> list[str]:
    """Every spelling of the sealed store's folder that a command might print (what the configuration says, the variable, the default)."""
    places: list[str] = []
    try:
        from pangoloop import config, sealed
        root = sealed.project_root()
        cfg = None
        try:
            cfg = config.load()
        except BaseException:   # noqa: BLE001 (a broken configuration: the default and the variable still count)
            cfg = None
        folder = sealed.store_info(root, configured=cfg.paths.get('sealed') if cfg else ..., base=os.path.dirname(cfg.path) if cfg and cfg.path else None)[0]
        places += [folder, os.path.realpath(folder)]
    except BaseException:   # noqa: BLE001 (no project here: only the variable can name a store)
        pass
    given = (os.environ.get('PANGOLOOP_SEALED') or '').strip()
    if given:
        places += [os.path.abspath(os.path.expanduser(given)), os.path.realpath(os.path.expanduser(given))]
    return sorted({place for place in places if place and place != os.sep}, key=len, reverse=True)


def hide_store(text: str, places: list[str]) -> str:
    home = os.path.expanduser('~')
    for place in places:
        for variant in (place, json.dumps(place)[1:-1], ('~' + place[len(home):]) if place.startswith(home + os.sep) else None):
            if variant:
                text = text.replace(variant, HIDDEN)
    return text


def run_hiding(call) -> int:
    """`call()` with its output kept, then printed with the store's place replaced by `<hidden from a worker>`: what a worker may read of the
    configuration, the status or the doctor never says where the store is. For the commands that print only what they are asked to."""
    out, err = io.StringIO(), io.StringIO()
    code = 1
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = call()
    finally:
        places = store_places()
        sys.stdout.write(hide_store(out.getvalue(), places))
        sys.stderr.write(hide_store(err.getvalue(), places))
        sys.stdout.flush()
        sys.stderr.flush()
    return code


def refusal(command: str, rest: list[str], environ=None) -> str | None:
    """The sentence that refuses the command to a worker, or None (the caller is not a worker, or the command is a read-only one)."""
    if not refused_command(command, rest):
        return None
    who = caller_worker(environ)
    if who is None:
        return None
    return sealed_sentence(who) if command == 'sealed' else other_sentence(command, rest, who)
