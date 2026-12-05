"""The requests a node of a run makes, to the coordinator or to the person: list them, wait for one, answer one, pass
one on.

    python3 -m pangoloop requests list <run>
    python3 -m pangoloop requests list --all [--json]
    python3 -m pangoloop requests wait <run> [--for coordinator|person|any]
    python3 -m pangoloop requests answer <run> <request id> --text "..." [--by person] [--unfreeze <path> ...]
    python3 -m pangoloop requests escalate <run> <request id> [--note TEXT]
    python3 -m pangoloop requests retry <run> <request id> [--note TEXT]
    python3 -m pangoloop requests rulings <run>
    python3 -m pangoloop requests rule <run> --text TEXT | --file FILE [--by person] [--unfreeze <path> ...]

A node asks with a last line `NEEDS COORDINATOR: ...` (a fact, a clarification, an ordinary operation its session may not
do: the coordinator, the model that wrote the plan, answers) or `NEEDS HUMAN: ...` (a command the plan marks as the
person's, anything on a live system, anything that cannot be undone: only the person answers). The request file says
which in its field `for`.

Files, as the engine writes and reads them: <run>/human/<node>-<k>.json is a
request, <run>/human/<node>-<k>.answer.txt its answer. A request is open while it has no non-blank answer file and
its state is not a final one the engine recorded; the run is over when <run>/finished_at or <run>/result.json exists.
`<run>` is a run name (looked up in $PANGOLOOP_RUNS, else ./.pangoloop/runs) or the path of a run folder.
"""
import argparse
import datetime
import glob
import json
import os
import re
import subprocess
import sys
import threading
import time

from pangoloop import config, paths, resume, rulings, scopecheck
from pangoloop.plan import parse_nodes, worker_kind

ANSWER_LIMIT = 20000   # as the viewer
FOR_CHOICES = ('coordinator', 'person', 'any')
BY_CHOICES = ('coordinator', 'person')
ID = re.compile(r'^[^/\x00]+-\d+$')


def runs_folder() -> str:
    return paths.runs_folder()   # the default shared with the engine and the viewer


def run_folder(run: str, runs: str | None = None) -> str:
    """The folder of a run named `run`, or `run` itself when it is a folder path."""
    if os.sep in run or run in ('.', '..'):
        return os.path.abspath(run)
    return os.path.join(runs or runs_folder(), run)


def run_is_over(folder: str) -> bool:
    return os.path.exists(f'{folder}/finished_at') or os.path.exists(f'{folder}/result.json')


def _read_json(path: str):
    text = _read(path)
    try:
        return json.loads(text) if text else None
    except ValueError:
        return None


def engine_live(folder: str) -> bool:
    """Whether the engine process named in the run's lock.json is alive (and is the process that wrote it)."""
    held = resume.read_json(os.path.join(folder, resume.LOCK_FILE))
    return isinstance(held, dict) and bool(held.get('pid')) and resume.process_alive(held.get('pid'), held.get('process_started'))


def _read(path: str, limit: int | None = None) -> str | None:
    try:
        with open(path, errors='replace') as handle:
            return handle.read(limit) if limit else handle.read()
    except OSError:
        return None


def stamp() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def request_for(info: dict) -> str:
    """Whom a request is for. A file with no (or an odd) `for`, written before the field existed, is for the person."""
    return 'coordinator' if info.get('for') == 'coordinator' else 'person'


def load_requests(folder: str) -> list[dict]:
    """Every request of the run, oldest first: id, node, k, worker, worker_kind (node, repair, rebase-repair, review,
    acceptance-repair; None for a gate), asked_at, answered_at, request, answer_tail, for
    ('person' or 'coordinator'), answered_by, escalated_at, escalation_note, retry_asked_at, retry_by, retry_note, retried_at, state
    (open, answered, or what the engine recorded, e.g. 'no answer' or 'retried') and the answer text when there is one."""
    found = []
    try:
        nodes = parse_nodes(_read(f'{folder}/plan.md') or '', strict=False)
    except Exception:   # a plan the parser cannot read only costs the worker kind of an old request file
        nodes = []
    for path in sorted(glob.glob(f'{folder}/human/*.json')):
        match = re.match(r'^(.+)-(\d+)\.json$', os.path.basename(path))
        text = _read(path)
        if not match or text is None:
            continue
        try:
            info = json.loads(text)
        except ValueError:
            continue
        if not isinstance(info, dict):
            continue
        stem = os.path.basename(path)[:-5]
        answer = _read(f'{folder}/human/{stem}.answer.txt', ANSWER_LIMIT * 2)
        answered = answer is not None and answer.strip() != ''
        recorded = str(info.get('state') or 'open')
        worker = info.get('worker') if isinstance(info.get('worker'), str) and info.get('worker') else None
        found.append({'id': stem, 'node': str(info.get('node') or match.group(1)), 'k': int(match.group(2)),
                      'worker': worker, 'worker_kind': info.get('worker_kind') or worker_kind(worker, nodes),
                      'asked_at': str(info.get('asked_at') or ''),
                      'answered_at': info.get('answered_at'), 'request': str(info.get('request') or ''),
                      'answer_tail': str(info.get('answer_tail') or ''), 'for': request_for(info),
                      'answered_by': info.get('answered_by'), 'escalated_at': info.get('escalated_at'),
                      'escalation_note': info.get('escalation_note'), 'no_answer_at': info.get('no_answer_at'),
                      'retry_asked_at': info.get('retry_asked_at'), 'retry_by': info.get('retry_by'),
                      'retry_note': info.get('retry_note'), 'retried_at': info.get('retried_at'),
                      'state': 'answered' if answered else ('open' if recorded in ('open', 'answered') else recorded),
                      'answer': answer if answered else None})
    found.sort(key=lambda item: (item['asked_at'], item['k']))
    return found


def open_requests(folder: str, for_: str = 'any') -> list[dict]:
    """The requests that wait for an answer; with `for_` 'coordinator' or 'person' only those for that one."""
    return [item for item in load_requests(folder)
            if item['state'] == 'open' and for_ in ('any', item['for'])]


def write_request(path: str, info: dict) -> None:
    """Rewrites a request file whole (a temporary file and os.replace), as the engine does."""
    temp = f'{path}.{os.getpid()}.{threading.get_ident()}.tmp'
    with open(temp, 'w') as handle:
        json.dump(info, handle, indent=1)
    os.replace(temp, path)


def close_open(folder: str, by: str) -> list[str]:
    """Closes the open requests of a run that will never go on (its task was returned or cancelled, or the run was left behind for
    good) as `superseded`, in the form `pangoloop resume` uses: `state`, `superseded_at`, `superseded_by` (`by`, the command that
    closed it). A request that was answered (an answer text is there) is left alone. Returns the ids closed."""
    closed = []
    for item in open_requests(folder):
        path = os.path.join(folder, 'human', item['id'] + '.json')
        try:
            with open(path) as handle:
                info = json.load(handle)
        except (OSError, ValueError):
            continue
        if not isinstance(info, dict):
            continue
        info.update(state='superseded', superseded_at=stamp(), superseded_by=by)
        write_request(path, info)
        closed.append(item['id'])
    return closed


# ---------------------------------------------------------------- list

def request_json(item: dict) -> dict:
    """One request as the `--json` forms print it (a contract, written in docs/SETUP.md): id, node, for ('person' or
    'coordinator'), question (the node's words), asked_at (UTC time, '' when unknown), and state (open, answered, or what the
    engine recorded), worker, worker_kind, answered_at, answered_by."""
    return {'id': item['id'], 'node': item['node'], 'for': item['for'], 'question': item['request'],
            'asked_at': item['asked_at'], 'state': item['state'], 'worker': item['worker'],
            'worker_kind': item['worker_kind'], 'answered_at': item['answered_at'], 'answered_by': item['answered_by']}


def cmd_list(folder: str, out=None, as_json: bool = False) -> int:
    out = out or sys.stdout
    items = load_requests(folder)
    if as_json:   # one JSON object per line, oldest first; nothing at all when there are no requests
        for item in items:
            print(json.dumps(request_json(item), ensure_ascii=False), file=out)
        return 0
    if not items:
        print('(no requests)', file=out)
        return 0
    width = max(len(item['id']) for item in items)
    cut = False
    for item in items:
        lines = item['request'].strip().splitlines() or ['']
        first = lines[0]
        cut = cut or len(lines) > 1
        who = f"{item['worker'] or '-'}" + (f" ({item['worker_kind']})" if item['worker_kind'] else '')
        print(f"{item['id']:<{width}}  {item['node']:<16} {item['for']:<12} {item['state']:<10} "
              f"{item['asked_at']:<21} {who:<28} {first}", file=out)
    if cut:   # a request is usually a paragraph; the list shows the first line only. The hint goes to stderr: the
        #         list itself stays one line for a request, for whoever reads it with a script
        print(f'(a text was cut at its first line: `pangoloop requests show {os.path.basename(os.path.normpath(folder))} <id>` '
              'prints one request in full)', file=sys.stderr)
    return 0


def show_json(item: dict) -> dict:
    """One request in full as `requests show --json` prints it: `request_json` and `answer` (the answer's text, null when there is
    none), `answer_tail` (the end of the message the node ended with) and `escalated_at`, `escalation_note`, `no_answer_at`, `retry_asked_at`,
    `retry_by`, `retry_note`, `retried_at` (null when the request never had them)."""
    return {**request_json(item), 'answer': item.get('answer'), 'answer_tail': item.get('answer_tail') or None,
            'escalated_at': item.get('escalated_at'), 'escalation_note': item.get('escalation_note'),
            'no_answer_at': item.get('no_answer_at'), 'retry_asked_at': item.get('retry_asked_at'),
            'retry_by': item.get('retry_by'), 'retry_note': item.get('retry_note'), 'retried_at': item.get('retried_at')}


def cmd_show(folder: str, request_id: str, out=None, err=None, as_json: bool = False) -> int:
    """`requests show <run> <id>`: one request in full: the node, the worker, whom it is for, when it was made, its whole text, its
    state, and the answer with the time it was given when there is one. 0; 2 (a sentence on `err`) when there is no such request."""
    out, err = out or sys.stdout, err or sys.stderr
    item = next((found for found in load_requests(folder) if found['id'] == request_id), None)
    if item is None:
        known = ', '.join(found['id'] for found in load_requests(folder)) or 'none'
        print(f'no request {request_id} in this run (requests: {known})', file=err)
        return 2
    if as_json:
        print(json.dumps(show_json(item), ensure_ascii=False, indent=1), file=out)
        return 0
    who = f"{item['worker'] or '-'}" + (f" ({item['worker_kind']})" if item['worker_kind'] else '')
    print(f"request {item['id']}: node {item['node']}, worker {who}, for the {item['for']}, asked {item['asked_at'] or '-'}, "
          f"state {item['state']}", file=out)
    if item.get('escalated_at'):
        print(f"passed to the person at {item['escalated_at']}" + (f": {item['escalation_note']}" if item.get('escalation_note') else ''), file=out)
    if item.get('retry_asked_at'):
        print(f"retry asked at {item['retry_asked_at']} by the {item.get('retry_by') or 'coordinator'}"
              + (f": {item['retry_note']}" if item.get('retry_note') else '')
              + (f"; retried at {item['retried_at']}: nothing was answered, and the node got a fresh worker" if item.get('retried_at')
                 else '; the engine has not closed it yet'), file=out)
    if item.get('no_answer_at'):
        print(f"no answer by {item['no_answer_at']}: the run stopped; it stays open and can still be answered", file=out)
    print('--- request ---', file=out)
    print(item['request'].rstrip('\n'), file=out)
    if item.get('answer'):
        by = f" by the {item['answered_by']}" if item.get('answered_by') else ''
        print(f"--- answer{by}, {item['answered_at'] or 'time not recorded'} ---", file=out)
        print(item['answer'].rstrip('\n'), file=out)
    else:
        print('--- no answer yet ---', file=out)
    return 0


def seconds_since(text: str) -> float | None:
    try:
        then = datetime.datetime.strptime(text, '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=datetime.timezone.utc)
    except ValueError:
        return None
    return round(max(0.0, (datetime.datetime.now(datetime.timezone.utc) - then).total_seconds()), 1)


def all_open_requests(runs: str) -> list[dict]:
    """The open requests of every run in the runs folder (a folder whose name starts with a dot is no run), oldest first: run,
    id, node, worker, for, question, asked_at, waited_seconds (since it was asked, to now), and run_live (the run's engine is
    alive; false for a run that stopped with the request open)."""
    found = []
    try:
        names = sorted(name for name in os.listdir(runs) if not name.startswith('.') and os.path.isdir(os.path.join(runs, name)))
    except OSError:
        return []
    for name in names:
        folder = os.path.join(runs, name)
        live = engine_live(folder)
        for item in open_requests(folder):
            found.append({'run': name, 'id': item['id'], 'node': item['node'], 'worker': item['worker'], 'for': item['for'],
                          'question': item['request'], 'asked_at': item['asked_at'] or None,
                          'waited_seconds': seconds_since(item['asked_at']), 'run_live': live})
    found.sort(key=lambda item: (item['asked_at'] or '9', item['run'], item['id']))
    return found


def cmd_list_all(runs: str, out=None, as_json: bool = False) -> int:
    """`requests list --all`: the open requests of all the runs of the folder, oldest first (one JSON object per line with --json)."""
    out = out or sys.stdout
    items = all_open_requests(runs)
    if as_json:
        for item in items:
            print(json.dumps(item, ensure_ascii=False), file=out)
        return 0
    if not items:
        print('(no open requests)', file=out)
        return 0
    for item in items:
        first = (item['question'].strip().splitlines() or [''])[0]
        waited = '-' if item['waited_seconds'] is None else f"{item['waited_seconds']:g}s"
        print(f"{item['run']}  {item['id']:<10} {item['node']:<14} {item['for']:<12} {item['asked_at'] or '-':<21} "
              f"waited {waited:<8} {item['worker'] or '-':<20} {first}", file=out)
    return 0


# ---------------------------------------------------------------- wait

def format_request(item: dict) -> str:
    return (f"REQUEST {item['id']}.json node={item['node']} worker={item['worker']} asked_at={item['asked_at']} "
            f"for={item['for']} worker_kind={item['worker_kind']}\n"
            f"--- request ---\n{item['request']}\n--- end of the node's message ---\n{item['answer_tail']}")


def engine_alive(run: str, folder: str | None = None) -> bool:
    """Whether the run's engine is still a process. The run's own lock file (pid and start time, pangoloop/resume.py) says
    so when there is one, for this project's run and no other; only a run that has no lock is looked for by the command
    lines of processes (a worker of it, or its engine), which is a search over the whole machine."""
    held = resume.read_json(os.path.join(folder, resume.LOCK_FILE)) if folder else None
    if isinstance(held, dict) and held.get('pid'):
        return resume.process_alive(held.get('pid'), held.get('process_started'))
    name = re.escape(os.path.basename(os.path.normpath(run)))
    for pattern in (f'runs/{name}/', f'pangoloop run .* {name}( |$)', f'script_graph.py .* {name}( |$)'):
        if subprocess.run(['pgrep', '-f', pattern], capture_output=True, text=True).stdout.strip():
            return True
    return False


def poll_until(check, poll: float = 2.0, timeout: float | None = None):
    """The loop of every wait of the package: `check()` is called, then again after `poll` seconds, until it returns something that is
    not None (that is the result) or `timeout` seconds have passed since the first call (None, without a last look). `requests wait`
    and `queue asks --wait` are this loop with different checks."""
    began = time.monotonic()
    while True:
        found = check()
        if found is not None:
            return found
        if timeout is not None and time.monotonic() - began >= timeout:
            return None
        time.sleep(poll)


def cmd_wait(folder: str, run: str, poll: float = 2.0, quiet_seconds: float = 60.0, out=None, for_: str = 'any',
             as_json: bool = False) -> int:
    """0 and the request printed when one is open (and for `for_`: 'coordinator', 'person' or 'any'); 3 and `RUN OVER`
    when the run has ended.

    The end is told from the folder (finished_at or result.json, as the viewer does). Only a run that vanished without
    writing either (killed hard) cannot be told that way: then, after `quiet_seconds` with no process of the run,
    it counts as over too (0 turns the check off).

    With `as_json` the one line printed is a JSON object: the open request (request_json), or, when the run is over,
    {"run_over": true, "run": <name>, "verdict": <the engine's word or null>} (exit status 3 as before)."""
    out = out or sys.stdout
    quiet_since = None

    def look():
        nonlocal quiet_since
        items = open_requests(folder, for_)
        if items:
            print(json.dumps(request_json(items[0]), ensure_ascii=False) if as_json else format_request(items[0]),
                  file=out, flush=True)
            return 0
        if run_is_over(folder):
            result = _read(f'{folder}/result.json')
            try:
                verdict = json.loads(result).get('verdict') if result else None
            except ValueError:
                verdict = None
            if as_json:
                print(json.dumps({'run_over': True, 'run': run, 'verdict': verdict}), file=out, flush=True)
            else:
                print(f'RUN OVER {run}' + (f': {verdict}' if verdict else ''), file=out, flush=True)
            return 3
        if quiet_seconds and os.path.isdir(folder):
            if engine_alive(run, folder):
                quiet_since = None
            else:
                quiet_since = quiet_since or time.time()
                if time.time() - quiet_since >= quiet_seconds:
                    if as_json:
                        print(json.dumps({'run_over': True, 'run': run, 'verdict': None}), file=out, flush=True)
                    else:
                        print(f'RUN OVER {run}: no finished_at or result.json, and no process of the run for '
                              f'{int(quiet_seconds)} seconds', file=out, flush=True)
                    return 3
        return None

    return poll_until(look, poll)


# ---------------------------------------------------------------- answer

def unfreeze_check(folder: str, unfreeze: list[str] | None, err) -> list[str] | None:
    """The paths to unfreeze, as the frozen list spells them; None (and a sentence on `err`) when one of them is not frozen in
    this run now. `[]` when nothing was asked."""
    wanted = [scopecheck.normalize(path) for path in (unfreeze or [])]
    frozen = scopecheck.frozen_now(folder)
    missing = [path for path in wanted if path not in frozen]
    if missing:
        print(f"refused: {', '.join(missing)} {'is' if len(missing) == 1 else 'are'} not frozen in this run"
              + (f" (frozen: {', '.join(sorted(frozen)[:30])})" if frozen else ' (no file is frozen)'), file=err)
        return None
    return list(dict.fromkeys(wanted))


def unfreeze_line(paths: list[str]) -> str:
    return ('From now on '
            + ('this file is' if len(paths) == 1 else 'these files are') + ' no longer frozen, and a worker may change '
            + ('it' if len(paths) == 1 else 'them') + ' where its write scope allows: ' + ', '.join(f'`{path}`' for path in paths) + '.')


def cmd_answer(folder: str, request_id: str, text: str | None, abort: bool = False, by: str = 'coordinator',
               err=None, unfreeze: list[str] | None = None) -> int:
    """Writes human/<id>.answer.txt for an open request and records who answered (`answered_by`: `by`, 'coordinator'
    from the command line unless it says `--by person`) in the request file. 0 written; 1 refused (not open, answered,
    run over, bad text, or a request for the person answered by anyone but the person); 2 no such request. The file appears whole or not at all (a hard link of a finished temporary
    file), and an existing answer is never overwritten."""
    err = err or sys.stderr
    if not ID.match(request_id) or request_id.startswith('.'):
        print(f'no such request: {request_id!r}', file=err)
        return 2
    hdir = f'{folder}/human'
    raw = _read(f'{hdir}/{request_id}.json')
    try:
        info = json.loads(raw) if raw is not None else None
    except ValueError:
        info = None
    if not isinstance(info, dict):
        print(f'no such request: {request_id} in {folder}', file=err)
        return 2
    stopped = False
    if run_is_over(folder):
        # A run that ended with a request still open (nobody answered within human_wait_seconds) can take the answer: the next
        # `resume` carries it into the prompts of the node that asked. A run that is verified, or whose engine is alive, cannot.
        result = _read_json(f'{folder}/result.json') or {}
        if not result.get('verdict') or result.get('verdict') == 'verified' or engine_live(folder):
            print('refused: the run is over', file=err)
            return 1
        stopped = True
    if info.get('state') != 'open':
        print(f"refused: the request is not open (state: {info.get('state')})", file=err)
        return 1
    if os.path.exists(f'{hdir}/{request_id}.answer.txt'):
        print('refused: the request already has an answer file', file=err)
        return 1
    if request_for(info) == 'person' and by != 'person':
        # A convention against mistakes, not access control: anyone can type --by person (or use the page).
        print('refused: this request is for the person: a coordinator escalates or leaves it '
              '(only the person answers it; with --by person you say that you are the person)', file=err)
        return 1
    freed = unfreeze_check(folder, unfreeze, err) if unfreeze and not abort else []
    if freed is None:
        return 1
    if abort and text is None:
        text = 'ABORT\n'
    if abort and text.split('\n', 1)[0].rstrip('\r') != 'ABORT':
        text = 'ABORT\n' + text
    if not isinstance(text, str) or not text.strip():
        print('refused: the answer is empty', file=err)
        return 1
    if freed:
        text = text.rstrip('\n') + '\n\n' + unfreeze_line(freed) + '\n'
    if len(text) > ANSWER_LIMIT:
        print(f'refused: the answer is longer than {ANSWER_LIMIT} characters', file=err)
        return 1
    temp = f'{hdir}/.{request_id}.{os.getpid()}.{threading.get_ident()}.tmp'
    request_path = f'{hdir}/{request_id}.json'
    previous = info.get('answered_by')
    # Signed before the answer appears, so that the engine, which reads the file when it sees the answer, finds it.
    write_request(request_path, dict(info, answered_by=by))
    try:
        with open(temp, 'w') as handle:
            handle.write(text)
        os.link(temp, f'{hdir}/{request_id}.answer.txt')   # fails when an answer appeared meanwhile
    except OSError as error:
        _restore_signature(request_path, previous)
        if isinstance(error, FileExistsError):
            print('refused: the request was answered meanwhile', file=err)
        else:
            print(f'cannot write the answer: {error}', file=err)
        return 1
    finally:
        try:
            os.unlink(temp)
        except OSError:
            pass
    if freed:   # the engine reads this file before every check of a worker's change
        scopecheck.append_unfreeze(folder, freed, by, stamp(), request_id)
    print(f'answered {request_id}' + (' (abort)' if abort else ''))
    if stopped:
        print(f'the run is not live: `pangoloop resume {os.path.basename(os.path.normpath(folder))}` continues it, and the node '
              'that asked gets this answer')
    return 0


def _restore_signature(path: str, previous) -> None:
    """An answer that lost the race must not leave its signature on the request."""
    raw = _read(path)
    try:
        info = json.loads(raw) if raw else None
    except ValueError:
        return
    if isinstance(info, dict):
        if previous is None:
            info.pop('answered_by', None)
        else:
            info['answered_by'] = previous
        write_request(path, info)


# ---------------------------------------------------------------- escalate

def cmd_escalate(folder: str, request_id: str, note: str | None = None, err=None, out=None) -> int:
    """Turns an open request for the coordinator into one for the person: `for` becomes 'person', `escalated_at` and
    the note are recorded. The engine notices on its next look at the file and calls the person as if the node had asked
    the person. 0 done; 1 refused (the run is over, the request is not open, answered, or already for the person); 2 no
    such request."""
    err, out = err or sys.stderr, out or sys.stdout
    if not ID.match(request_id) or request_id.startswith('.'):
        print(f'no such request: {request_id!r}', file=err)
        return 2
    hdir = f'{folder}/human'
    path = f'{hdir}/{request_id}.json'
    raw = _read(path)
    try:
        info = json.loads(raw) if raw is not None else None
    except ValueError:
        info = None
    if not isinstance(info, dict):
        print(f'no such request: {request_id} in {folder}', file=err)
        return 2
    if run_is_over(folder):
        print('refused: the run is over', file=err)
        return 1
    if info.get('state') != 'open' or os.path.exists(f'{hdir}/{request_id}.answer.txt'):
        print(f"refused: the request is not open (state: {info.get('state')})", file=err)
        return 1
    if request_for(info) != 'coordinator':
        print('refused: the request is already for the person', file=err)
        return 1
    info.update({'for': 'person', 'escalated_at': stamp()})
    if note:
        info['escalation_note'] = note
    write_request(path, info)
    print(f'escalated {request_id} to the person', file=out)
    return 0


# ---------------------------------------------------------------- retry

def max_retries() -> int:
    """How many times one node may be retried in a run (`limits.request_retries`, environment PANGOLOOP_REQUEST_RETRIES)."""
    return int(config.load().limits['request_retries'])


def retries_of(folder: str, node: str) -> int:
    """The retries of `node` in this run: its requests closed as `retried`, and those the coordinator marked that the engine has
    not closed yet."""
    return sum(1 for item in load_requests(folder)
               if item['node'] == node and (item['state'] == 'retried' or (item['state'] == 'open' and item.get('retry_asked_at'))))


def cmd_retry(folder: str, request_id: str, note: str | None = None, err=None, out=None) -> int:
    """Makes the node of an open request try again instead of answering the request: the request file gets `retry_asked_at`,
    `retry_by` ('coordinator') and the optional `retry_note`; the live engine, on its next look at the file, closes the request
    as `retried` (no answer, no ruling) and gives the node a fresh worker with the usual prompt and the exchanges of the node's
    earlier answered requests only. 0 marked; 1 refused (not open, the run is over or not live, the retry limit of the node is
    used up, a node with no worker); 2 no such request."""
    err, out = err or sys.stderr, out or sys.stdout
    if not ID.match(request_id) or request_id.startswith('.'):
        print(f'no such request: {request_id!r}', file=err)
        return 2
    hdir = f'{folder}/human'
    path = f'{hdir}/{request_id}.json'
    raw = _read(path)
    try:
        info = json.loads(raw) if raw is not None else None
    except ValueError:
        info = None
    if not isinstance(info, dict):
        known = ', '.join(found['id'] for found in load_requests(folder)) or 'none'
        print(f'no such request: {request_id} in {folder} (requests: {known})', file=err)
        return 2
    run_name = os.path.basename(os.path.normpath(folder))
    if run_is_over(folder):
        print('refused: the run is over, so there is nothing to retry; the request stays as it is', file=err)
        return 1
    if info.get('state') != 'open' or os.path.exists(f'{hdir}/{request_id}.answer.txt'):
        print(f"refused: the request is not open (state: {info.get('state')}); only an open request can be retried", file=err)
        return 1
    if info.get('retry_asked_at'):
        print('refused: this request is already marked for a retry; the engine closes it at its next look', file=err)
        return 1
    if not info.get('worker'):
        print('refused: no worker asked this request (it is the question of a node for a person); answer it instead', file=err)
        return 1
    if not engine_live(folder):
        print(f'refused: the run is not live, so no engine would act on the mark. `pangoloop resume {run_name}` closes the open '
              'request as superseded and gives the node a fresh worker; the request is not answered and no ruling is made', file=err)
        return 1
    node = str(info.get('node') or re.sub(r'-\d+$', '', request_id))
    used, limit = retries_of(folder, node), max_retries()
    if used >= limit:
        print(f'refused: node {node} was retried {used} time{"" if used == 1 else "s"} in this run (the limit is {limit}); the '
              f'request stays open for the {request_for(info)}', file=err)
        return 1
    info.update({'retry_asked_at': stamp(), 'retry_by': 'coordinator'})
    if note:
        info['retry_note'] = note
    write_request(path, info)
    print(f'marked {request_id} for a retry: the node gets a fresh worker; nothing is answered', file=out)
    return 0


# ---------------------------------------------------------------- rulings

def cmd_rulings(folder: str, out=None) -> int:
    """Prints the run's rulings (rulings.md, oldest first): what the coordinator or the person decided while the run
    went on. A run recorded before rulings existed is read from its request files instead."""
    out = out or sys.stdout
    items = rulings.load(folder) or rulings.from_requests(folder)
    if not items:
        print('(no rulings)', file=out)
        return 0
    print(''.join(rulings.render(item) for item in items), end='', file=out)
    return 0


def cmd_rule(folder: str, text: str | None, by: str = 'coordinator', err=None, out=None,
             unfreeze: list[str] | None = None) -> int:
    """Appends a ruling that answers no question (id `ruling-<n>`) to <run>/rulings.md. Running nodes do not see it until
    their next prompt. 0 added; 1 refused (the run is over, an empty text, too long)."""
    err, out = err or sys.stderr, out or sys.stdout
    if run_is_over(folder):
        print('refused: the run is over', file=err)
        return 1
    if not isinstance(text, str) or not text.strip():
        print('refused: the ruling is empty', file=err)
        return 1
    if len(text) > ANSWER_LIMIT:
        print(f'refused: the ruling is longer than {ANSWER_LIMIT} characters', file=err)
        return 1
    freed = unfreeze_check(folder, unfreeze, err) if unfreeze else []
    if freed is None:
        return 1
    if freed:
        text = text.rstrip('\n') + '\n\n' + unfreeze_line(freed) + '\n'
    ident = rulings.next_manual_id(folder)
    rulings.append(folder, {'id': ident, 'node': None, 'worker': None, 'by': by, 'at': stamp(), 'question': '',
                            'answer': text})
    if freed:
        scopecheck.append_unfreeze(folder, freed, by, stamp(), ident)
    print(f'added {ident}', file=out)
    return 0


# ---------------------------------------------------------------- command line

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog='pangoloop requests', formatter_class=argparse.RawDescriptionHelpFormatter,
        description='The requests a node of a run makes, to the coordinator or to the person: list them, wait for one,\n'
                    'answer one, pass one on to the person, make the node try again.\n'
                    'A run is a name (looked up in $PANGOLOOP_RUNS, else the project\'s runs, else ./.pangoloop/runs) or a folder path.',
        epilog='example, the coordinator\'s loop:\n  python3 -m pangoloop requests wait my-run --for coordinator\n'
               '  python3 -m pangoloop requests show my-run a-1\n'
               '  python3 -m pangoloop requests answer my-run a-1 --text "use the work account"\n'
               '  python3 -m pangoloop requests escalate my-run a-1 --note "needs the person\'s credentials"\n'
               '  python3 -m pangoloop requests retry my-run a-1 --note "the worker refused to work"\n'
               '  python3 -m pangoloop requests rulings my-run\n'
               '  python3 -m pangoloop requests rule my-run --text "the config is /etc/app.conf, in every node"\n\n'
               'exit codes: wait 0 = a request is open and printed, 3 = RUN OVER; answer, escalate and retry 0 = done, 1 = refused, '
               '2 = no such request')
    sub = parser.add_subparsers(dest='action', required=True)
    for name, help_text in (('list', 'every request of the run: id, node, for (person or coordinator), state, asked at, first line'),
                            ('show', 'one request in full: node, when it was made, its whole text, its state, and the answer with its time'),
                            ('wait', 'wait until a request is open (print it, exit 0) or the run is over (RUN OVER, exit 3)'),
                            ('answer', 'answer an open request with --text, --file or --abort'),
                            ('escalate', 'turn an open request for the coordinator into one for the person'),
                            ('retry', 'make the node of an open request try again with a fresh worker, instead of answering it'),
                            ('rulings', 'print the rulings of the run: every answer to a request, and the rulings added '
                                        'with `rule`, oldest first (the file is <run>/rulings.md)'),
                            ('rule', 'add a ruling that answers no question, with --text or --file; the nodes that are '
                                     'running do not see it until their next prompt (every prompt the engine builds '
                                     'afterwards carries all rulings)')):
        item = sub.add_parser(name, help=help_text, description=help_text)
        item.add_argument('run', nargs='?' if name == 'list' else None, help='the run (for `list` it may be left out with --all)')
        if name == 'show':
            item.add_argument('request', help='the request id, e.g. a-1 (the file name without .json)')
            item.add_argument('--json', action='store_true', dest='as_json',
                              help='print one JSON object: the request as `list --json` prints it, and its `answer`, `answer_tail`, '
                                   '`escalated_at`, `escalation_note` and `no_answer_at`')
        item.add_argument('--runs', help='the folder of runs (default: $PANGOLOOP_RUNS, else ./.pangoloop/runs)')
        if name == 'list':
            item.add_argument('--all', action='store_true', dest='all_runs',
                              help='the open requests of every run in the runs folder, oldest first, each with the run, the node, '
                                   'the worker, whom it is for, the question, when it was asked and the seconds waited')
        if name in ('list', 'wait'):
            item.add_argument('--json', action='store_true', dest='as_json',
                              help='print JSON: one object per request (list: one per line; wait: the one open request, or '
                                   '{"run_over": true, ...}); the fields are in docs/SETUP.md')
        if name == 'wait':
            item.add_argument('--for', dest='for_', choices=FOR_CHOICES, default='any',
                              help='which requests to wait for: coordinator, person or any (default any)')
            item.add_argument('--poll', type=float, default=2.0, help='seconds between looks (default 2)')
            item.add_argument('--quiet-seconds', type=float, default=60.0,
                              help='for a run that left no finished_at or result.json: call it over after this many seconds '
                                   'without a process of it (default 60; 0 = never)')
        if name == 'escalate':
            item.add_argument('request', help='the request id, e.g. a-1 (the file name without .json)')
            item.add_argument('--note', help='why: recorded with the request and shown to the person')
        if name == 'retry':
            item.add_argument('request', help='the request id, e.g. a-1 (the file name without .json)')
            item.add_argument('--note', help='why: recorded with the request (a worker that refused to work or lost its way)')
        if name == 'rule':
            item.add_argument('--by', choices=BY_CHOICES, default='coordinator', help='who rules (default: coordinator)')
            group = item.add_mutually_exclusive_group(required=True)
            group.add_argument('--text', help='the ruling')
            group.add_argument('--file', help='read the ruling from this file')
            item.add_argument('--unfreeze', action='append', default=[], metavar='PATH',
                              help='a file that a node froze (`freeze: yes`): no longer frozen from now on; the ruling says so. '
                                   'Repeat for several; a path that is not frozen is refused')
        if name == 'answer':
            item.add_argument('request', help='the request id, e.g. a-1 (the file name without .json)')
            item.add_argument('--by', choices=BY_CHOICES, default=None,
                              help='who answers, recorded as answered_by. Default: coordinator, which is refused for a '
                                   'request that is for the person; --by person must be given explicitly')
            group = item.add_mutually_exclusive_group(required=True)
            group.add_argument('--text', help='the answer')
            group.add_argument('--file', help='read the answer from this file')
            group.add_argument('--abort', action='store_true', help='answer ABORT: ends the run')
            item.add_argument('--reason', help='with --abort: a line of explanation after ABORT')
            item.add_argument('--unfreeze', action='append', default=[], metavar='PATH',
                              help='a file that a node froze (`freeze: yes`): no longer frozen from now on; the answer, which '
                                   'is a ruling, says so. Repeat for several; a path that is not frozen is refused')
    return parser


def main(argv: list[str]) -> int:
    args = build_parser().parse_args(argv)
    if args.action == 'list' and args.all_runs:
        if args.run:
            print('pangoloop: `requests list --all` takes no run name', file=sys.stderr)
            return 2
        return cmd_list_all(args.runs or runs_folder(), as_json=args.as_json)
    if not args.run:
        print(f'pangoloop: `requests {args.action}` needs a run', file=sys.stderr)
        return 2
    folder = run_folder(args.run, args.runs)
    if not os.path.isdir(folder):
        print(f'no such run folder: {folder}', file=sys.stderr)
        return 2
    if args.action == 'list':
        return cmd_list(folder, as_json=args.as_json)
    if args.action == 'show':
        return cmd_show(folder, args.request, as_json=args.as_json)
    if args.action == 'rulings':
        return cmd_rulings(folder)
    if args.action == 'rule':
        text = args.text
        if args.file:
            try:
                text = open(args.file).read()
            except OSError as error:
                print(f'cannot read {args.file}: {error}', file=sys.stderr)
                return 2
        return cmd_rule(folder, text, args.by, unfreeze=args.unfreeze)
    if args.action == 'wait':
        return cmd_wait(folder, args.run, args.poll, args.quiet_seconds, for_=args.for_, as_json=args.as_json)
    if args.action == 'escalate':
        return cmd_escalate(folder, args.request, args.note)
    if args.action == 'retry':
        return cmd_retry(folder, args.request, args.note)
    text = args.text
    if args.file:
        try:
            text = open(args.file).read()
        except OSError as error:
            print(f'cannot read {args.file}: {error}', file=sys.stderr)
            return 2
    if args.abort:
        text = 'ABORT\n' + (args.reason + '\n' if args.reason else '')
    return cmd_answer(folder, args.request, text, abort=args.abort, by=args.by or 'coordinator', unfreeze=args.unfreeze)
