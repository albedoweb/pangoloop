"""What runs of one project share (added December 3, 2026): a slot number for each run, a limit of model sessions at once, and
named locks for commands that must not overlap.

All lock files live in `<runs folder>/.slots/`. A lock is `fcntl.flock` on a file the engine process holds open, so it goes
away when the engine dies, however it dies; a child process never inherits it (Python opens files non-inheritable). A wait is
a loop of non-blocking tries with a short sleep, so that the engine's stop signal, which ends the process, is never held up by
a blocked call.

    slot-<n>        the run's slot, the lowest free number, held while the engine lives (`PANGOLOOP_SLOT`, `{slot}` in `[env]`)
    <n>/claim.json  with `[paths] trees = "slot"` (pangoloop/slottrees.py): the run whose trees stand in the slot. Written when the
                    run takes its trees, removed when it ends verified and gives them back or when `cleanup --workspace` cleans them.
                    A slot with a claim and no live holder is PARKED: a run that did not end verified (or was stopped, or killed)
                    keeps its trees there for `resume`, and no other run is given the slot
    worker-<i>      one model session: limits.max_workers_project of them exist; a session holds one while it runs
    x-<name>        `exclusive: <name>` of a script or acceptance node, held while the node's commands run

The runs folder is ignored by git, and a folder whose name starts with a dot is no run: `status`, the page and the run-name
rules skip `.slots`.
"""
import fcntl
import json
import os
import time
from typing import Callable

FOLDER = '.slots'
POLL_SECONDS = 0.05


def folder_of(runs: str) -> str:
    return os.path.join(runs, FOLDER)


def try_lock(path: str):
    """The open file with an exclusive lock on it, or None when someone else holds it. The file is made if it is missing and is
    never truncated; closing the returned file (or the process ending) releases the lock."""
    handle = open(path, 'a+')
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    return handle


class SlotBusy(RuntimeError):
    """The slot a resume must take again is held by a live process, or the claim on it names another run."""


def claim_file(runs: str, number: int) -> str:
    return os.path.join(folder_of(runs), str(number), 'claim.json')


def read_claim(runs: str, number: int) -> dict | None:
    """The claim on slot `number` (a dict with `run` and `since`), or None."""
    try:
        with open(claim_file(runs, number)) as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and isinstance(data.get('run'), str) else None


def write_claim(runs: str, number: int, run: str) -> None:
    """Records that the trees of slot `number` are `run`'s (atomically)."""
    path = claim_file(runs, number)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    temporary = f'{path}.{os.getpid()}.tmp'
    with open(temporary, 'w') as handle:
        json.dump({'run': run, 'since': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}, handle)
    os.replace(temporary, path)


def drop_claim(runs: str, number: int, run: str | None = None) -> bool:
    """Removes the claim on slot `number` (only when it names `run`, if given). True when a claim was removed."""
    claim = read_claim(runs, number)
    if claim is None or (run is not None and claim['run'] != run):
        return False
    try:
        os.remove(claim_file(runs, number))
    except OSError:
        return False
    return True


def parked_slots(runs: str) -> list[dict]:
    """[{slot, run, since, held}] for every claim in the runs folder; `held` is True while a live process holds the slot's lock
    (a live run with its trees, as against a parked one)."""
    found = []
    base = folder_of(runs)
    for name in sorted(os.listdir(base) if os.path.isdir(base) else [], key=lambda item: (not item.isdigit(), int(item) if item.isdigit() else 0, item)):
        if not name.isdigit():
            continue
        lock = os.path.join(base, f'slot-{name}')
        handle = try_lock(lock) if os.path.exists(lock) else None   # the lock first: a run that ends (drops its claim, then lets go of the lock) is never seen as parked
        held = os.path.exists(lock) and handle is None
        try:
            claim = read_claim(runs, int(name))
        finally:
            if handle is not None:
                handle.close()
        if claim is None:
            continue
        found.append({'slot': int(name), 'run': claim['run'], 'since': claim.get('since'), 'held': held})
    return found


def take_slot(runs: str, *, avoid_claimed: bool = False, run: str | None = None, only: int | None = None,
              notes: list | None = None) -> tuple[int, object]:
    """(number, the held lock file) of the lowest free slot of the runs folder.

    `avoid_claimed` (the mode `[paths] trees = "slot"`): a slot whose claim names another run is PARKED and is skipped; a claim
    whose run folder no longer exists is dropped, and a sentence about that is added to `notes`. `only` takes that slot and no
    other (a resume takes its own again): SlotBusy when a live process holds it or when the claim names a run other than `run`."""
    os.makedirs(folder_of(runs), exist_ok=True)
    number = 0 if only is None else only
    while True:
        handle = try_lock(os.path.join(folder_of(runs), f'slot-{number}'))
        if handle is not None:
            claim = read_claim(runs, number) if (avoid_claimed or only is not None) else None
            if claim is not None and claim['run'] != run:
                if not os.path.isdir(os.path.join(runs, claim['run'])):
                    drop_claim(runs, number)
                    if notes is not None:
                        notes.append(f"slot {number}: the claim of the run {claim['run']} is dropped, its run folder is gone; "
                                     'the trees in the slot are free for this run')
                elif only is not None:
                    handle.close()
                    raise SlotBusy(f"slot {number} holds the trees of the run {claim['run']}, not of {run}")
                else:
                    handle.close()   # parked: its run keeps its trees there
                    number += 1
                    continue
            return number, handle
        if only is not None:
            raise SlotBusy(f'slot {only} is held by a live process (a run of this runs folder that is working now)')
        number += 1


def peek_free(runs: str) -> int:
    """The number of the slot a run that starts now would take with `[paths] trees = "slot"` (the lowest one that no live process holds and
    no other run's claim keeps), without taking it. A look only: the slot may be taken by another run a moment later."""
    os.makedirs(folder_of(runs), exist_ok=True)
    number = 0
    while True:
        handle = try_lock(os.path.join(folder_of(runs), f'slot-{number}'))
        if handle is not None:
            claim = read_claim(runs, number)
            handle.close()
            if claim is None or not os.path.isdir(os.path.join(runs, claim['run'])):
                return number
        number += 1


def acquire(runs: str, names: list[str], stop: Callable[[], None] | None = None) -> tuple[object, float, str]:
    """Waits for one of the locks `names` (file names in the slots folder; they are tried in order, every pass) and returns
    (the held lock file, seconds waited, the name taken). `stop` is called on every pass and raises to give up the wait."""
    os.makedirs(folder_of(runs), exist_ok=True)
    began = time.monotonic()
    while True:
        if stop is not None:
            stop()
        for name in names:
            handle = try_lock(os.path.join(folder_of(runs), name))
            if handle is not None:
                return handle, time.monotonic() - began, name
        time.sleep(POLL_SECONDS)


def acquire_all(runs: str, names: list[str], stop: Callable[[], None] | None = None) -> tuple[list, float]:
    """Waits for every lock in `names`, taking them in sorted order (so two runs that want the same names cannot wait for each
    other). Returns (the held lock files, seconds waited in all). A lock taken before the wait is given up is released."""
    held: list = []
    waited = 0.0
    try:
        for name in sorted(names):
            handle, seconds, _ = acquire(runs, [name], stop)
            held.append(handle)
            waited += seconds
    except BaseException:
        release(held)
        raise
    return held, waited


def release(held: list) -> None:
    for handle in held:
        try:
            handle.close()
        except OSError:
            pass
