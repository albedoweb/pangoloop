"""The queue of tasks and its dispatcher (December 3, 2026).

    pangoloop queue submit <task file>        pangoloop queue status [--json [--full]]   pangoloop queue asks [--json]
    pangoloop queue answer <ask> --text ...   pangoloop queue retry <ask>   pangoloop queue hold|release|cancel <id>   pangoloop queue asks --wait
    pangoloop queue return <id> --reason ...  pangoloop queue rule <id> --drop-test <file> --reason ... | --amend-test --reason ... | --retry [--reason ...] | --resume
    pangoloop queue pause|unpause|drain       pangoloop queue done <id>              pangoloop queue plan <task file>
    pangoloop queue serve [--once]            pangoloop queue ledger [--json]

Many tasks, each taken through the stages of pangoloop/taskstages.py (read, seal, run, and, when the merge stage exists, merge) by a
loop that calls no model (`serve`), with up to `[queue] max_running` isolated runs side by side. A model session (the "main agent")
talks to the person and drives the queue with the other commands.

What is kept (all under `.pangoloop/queue/`, `[paths] queue`):

    tasks/<id>/r<revision>.md     the task file as submitted, one for each revision
    tasks/<id>/events.jsonl       an append-only log, one JSON object a line, each written under a file lock and synced:
                                  {seq, at, t, id, revision, state, who, why, facts}. A task's state is what its events say and
                                  nothing else is stored: a restarted dispatcher reads the folder and the runs and goes on.
    dispatcher.lock               the dispatcher's lock (flock: it goes away when the process dies, however it dies)
    pause.json                    present while the queue is paused (`drain`: also asks `serve` to exit when nothing runs)
    holds.json                    the task types held by `queue hold --type` (type -> who, why, when); no task of a held type is started

The states of a task: submitted, reading, sealing, ready, running, verified, merging, done, and beside them returned, failed,
waiting (a run stopped for a request nobody answered in time), held, cancelled. The record of runs (pangoloop/store.py) gets two
tables, `tasks` and `task_events`, written on every event.

Every stage a tick starts is idempotent: a dispatcher that dies at any point leaves facts (an event, a run folder, a sealed key)
from which the next one goes on, and before a run is started the runs folder is searched for a live run with the task's labels.
"""
import argparse
import collections
import contextlib
import dataclasses
import fcntl
import importlib
import io
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone

import pangoloop
from pangoloop import acceptor, children, config, costs, detach, isolation, killpoint, lifecycle, paths, preflight, readgate, requests, resume, sealed, slots, status, store, taskstages, tasks

STATUS_VERSION = 2   # 2: the state `blocked` (a task that only waits), `reading` and `sealing` mean a live reader or seal run; `baseline` has the source
ASKS_VERSION = 1
LEDGER_VERSION = 1
TERMINAL = ('done', 'returned', 'failed', 'cancelled')   # the states a task can end in (failed and returned can start again)
OPEN_ENDS = ('returned', 'failed', 'cancelled')          # the states a higher revision of the same id may follow
OCCUPY = ('running', 'waiting', 'verified', 'merging')   # states that keep their write scope: the work exists and is not merged
HOLDABLE = ('submitted', 'blocked', 'sealing', 'ready', 'waiting', 'verified')
ASK_KINDS = ('failed', 'missed', 'merge-waiting', 'merge-failed')
WORK = ('sealing', 'running', 'waiting', 'verified', 'merging')   # states in which a task holds work of its own (for `works_beside`)
RESET_RESULT = {'result_commit': None, 'result_branch': None, 'outcome': None, 'hidden_seen': None, 'merge': None, 'merge_failed': False,
                'merge_error': None, 'merge_waiting': None, 'retry_at': 0, 'recheck': None, 'run_intent': None, 'stale_check': None,
                'reason_kind': None, 'hidden_seen_nodes': None, 'hidden_seen_text': None, 'seen_accepted': None,
                'hold_at_end': None, 'hold_reason': None, 'accepted_missed': None, 'measured': None, 'acceptance': None}
MERGE_NAMES = ('merge_task',)   # the function of pangoloop.taskmerge the queue calls (see merge_function)
SEAL_TRIES = 2
READ_ROUNDS = 2
ENGINE_START_SECONDS = detach.START_SECONDS + 15   # an engine that started and made no folder in this time is lost
READER_START_SECONDS = 15   # a reader's process writes its pid in the first moments
READ_SNIPPET = (
    "import json, os, sys\n"
    "from pangoloop import taskstages\n"
    "path, result = sys.argv[1], sys.argv[2]\n"
    "with open(result + '.pid', 'w') as h:\n"
    "    h.write(str(os.getpid()))\n"
    "try:\n"
    "    o = taskstages.read(path)\n"
    "    data = {'code': o.code, 'lines': o.lines, 'facts': o.facts}\n"
    "except Exception as e:\n"
    "    data = {'error': str(e), 'lines': [str(x) for x in (getattr(e, 'lines', None) or [])], 'not_proven': isinstance(e, taskstages.NotProven)}\n"
    "with open(result + '.tmp', 'w') as h:\n"
    "    json.dump(data, h)\n"
    "os.replace(result + '.tmp', result)\n")   # one reading of a task file in a process of its own: the answer is a file the next tick picks up
RETURN_LINE = re.compile(r'^\W*VERDICT:\s*RETURN\b', re.I)
FINAL_TEMPLATE = '''# Plan: final checks of {{task.title}}

Task `{{task.id}}`, revision {{task.revision}}, type {{task.type}}. Repository: `{{REPO}}`, branch `{{BRANCH}}`.

This plan runs the final checks of a task again on a result that exists already. Nothing is repaired here.

All nodes work in the same folder, the repository folder.

## Nodes

### final
- label: Final checks, nothing repaired
- kind: script
- exclusive: {{task.exclusive_names}}
- depends_on: none
- write_scope: nothing
- STEPS: {{task.checks_script}} ; run `pangoloop sealed run {{task.sealed_key}} -- '{{task.hidden_command}}'`

## Task statement

{{task.goal}}
'''


class QueueError(Exception):
    """A command that cannot be done, with the sentence that says why (exit status 1; 2 when `code` says so)."""

    def __init__(self, message: str, code: int = 1) -> None:
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------- the files

def now() -> tuple[str, float]:
    epoch = time.time()
    return datetime.fromtimestamp(epoch, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'), epoch


def holds_path() -> str:
    return os.path.join(queue_folder(), 'holds.json')


def hold_sentence(kind: str, info: dict) -> str:
    """What a task of a held type waits for: who held the type and why."""
    reason = (info or {}).get('reason')
    return f'the type {kind} is held by {(info or {}).get("by") or "someone"}' + (f': {reason}' if reason else '')


SWEEP_SECONDS = 60          # the dispatcher's look for what ended runs left running
SWEEP_WINDOW = 24 * 3600    # runs that ended within this many seconds are swept


def sweep_file() -> str:
    return os.path.join(queue_folder(), 'leftover-sweep.json')


def sweep_alive(queue: 'Queue', view: 'View') -> tuple[int | None, str | None]:
    """(processes still found for the last run of the task at the last sweep, the time of that sweep); (None, None) when the task's last
    run has not ended or the sweep has not seen it. `queue status` reads the small file and lists no process."""
    name = view.facts.get('run') or view.facts.get('failed_run')
    if not name or view.state in ('running', 'waiting') or not os.path.exists(os.path.join(queue.runs, name, 'result.json')):
        return None, None
    data = load_json(sweep_file())
    seen = ((data or {}).get('runs') or {}).get(name) if isinstance(data, dict) else None
    if not isinstance(seen, dict) or not isinstance(seen.get('alive'), int):
        return None, None
    return seen['alive'], data.get('at')


def queue_folder() -> str:
    explicit = os.environ.get('PANGOLOOP_QUEUE', '').strip()
    if explicit:
        return os.path.abspath(explicit)
    return os.path.join(os.environ.get('PANGOLOOP_PROJECT', '').strip() or os.getcwd(), '.pangoloop', 'queue')


def task_folder(task_id: str) -> str:
    return os.path.join(queue_folder(), 'tasks', task_id)


def events_path(task_id: str) -> str:
    return os.path.join(task_folder(task_id), 'events.jsonl')


def task_file(task_id: str, revision: int) -> str:
    return os.path.join(task_folder(task_id), f'r{revision}.md')


def task_ids() -> list[str]:
    try:
        names = os.listdir(os.path.join(queue_folder(), 'tasks'))
    except OSError:
        return []
    return sorted(name for name in names if os.path.isfile(events_path(name)))


def load_json(path: str):
    try:
        with open(path) as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return None


def parse_events(text: str) -> list[dict]:
    found = []
    for line in text.splitlines():
        try:
            item = json.loads(line)
        except ValueError:
            continue   # a half line left by a killed writer
        if isinstance(item, dict) and isinstance(item.get('t'), (int, float)):
            found.append(item)
    return found


def read_events(task_id: str) -> list[dict]:
    try:
        with open(events_path(task_id)) as handle:
            return parse_events(handle.read())
    except OSError:
        return []


def state_of(events: list[dict]) -> str | None:
    return next((item['state'] for item in reversed(events) if item.get('state')), None)


EVENT_SINK = None   # set by the dispatcher (`serve`) to the function that gets (event, previous state) for every event this process appends


def asks_opened_by(event: dict) -> list[str]:
    """The ids of the asks an event opens (the asks `asks_data` makes from the task's state), as far as the event itself says."""
    task, state, facts = event.get('id'), event.get('state'), event.get('facts') or {}
    found = []
    if state == 'failed':
        found.append(f'{task}:failed')
    if state == 'held' and facts.get('reason_kind') == 'read_faults':
        found.append(f'{task}:read-faults')
    if state == 'returned' and (facts.get('reader') or facts.get('card_fault_text')):
        found.append(f'{task}:returned')
    if facts.get('baseline_fault'):
        found.append(f'{task}:baseline')
    if state == 'verified' and facts.get('outcome') == 'missed':
        found.append(f'{task}:missed')
    if facts.get('merge_failed'):
        found.append(f'{task}:merge-failed')
    if facts.get('merge_waiting'):
        found.append(f'{task}:merge-waiting')
    return found


class EventHook:
    """`[hooks] on_event`: the command is called once for each event, in order, from one thread that is fed by a queue of its own, so a slow
    command never delays the dispatcher. The event is JSON on stdin. A failure or a timeout is printed and appended to `hooks.log`."""

    def __init__(self, root: str, command: str, timeout: int) -> None:
        self.root, self.command, self.timeout = root, command, timeout
        self.waiting: collections.deque = collections.deque()
        self.wake = threading.Condition()
        self.closed = False
        self.thread = threading.Thread(target=self.work, name='event-hook', daemon=True)
        self.thread.start()

    def push(self, event: dict, previous: str | None) -> None:
        item = {'task': event.get('id'), 'revision': event.get('revision'), 'state': event.get('state'), 'previous': previous, 'who': event.get('who'),
                'why': event.get('why'), 'at': event.get('at'), 'asks': asks_opened_by(event)}
        with self.wake:
            self.waiting.append(item)
            self.wake.notify()

    def work(self) -> None:
        while True:
            with self.wake:
                while not self.waiting and not self.closed:
                    self.wake.wait()
                if not self.waiting:
                    return
                item = self.waiting.popleft()
            self.call(item)

    def call(self, item: dict) -> None:
        what = None
        try:
            process = subprocess.Popen(self.command, shell=True, cwd=self.root, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                       start_new_session=True)
            try:
                process.communicate(json.dumps(item, ensure_ascii=False).encode(), timeout=self.timeout)
                if process.returncode:
                    what = f'exited {process.returncode}'
            except subprocess.TimeoutExpired:
                what = f'did not end in {self.timeout} seconds and was ended'
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except OSError:
                    pass
                process.communicate()
        except Exception as error:   # noqa: BLE001 (a hook that cannot be started is logged like one that fails)
            what = f'could not be started: {type(error).__name__}'
        if what:
            line = f'queue: the hook on_event {what} (task {item["task"]}, state {item["state"]})'
            print(line, flush=True)
            try:
                os.makedirs(queue_folder(), exist_ok=True)
                with open(os.path.join(queue_folder(), 'hooks.log'), 'a') as handle:
                    handle.write(f'{now()[0]} {line}\n')
            except OSError:
                pass

    def close(self) -> None:
        """Gives the thread up to the timeout to finish the events that wait; the thread is a daemon, so a hook that hangs does not hold the exit."""
        with self.wake:
            self.closed = True
            self.wake.notify()
        self.thread.join(self.timeout + 2)


def append_event(task_id: str, revision: int, state: str | None, who: str, why: str, facts: dict | None = None,
                 expect: tuple | list | None = None) -> dict | None:
    """Writes one event under the file's lock and syncs it. With `expect` (states) nothing is written, and None is returned, when
    the task is in another state now: two actors that act on the same task cannot both win."""
    os.makedirs(task_folder(task_id), exist_ok=True)
    with open(events_path(task_id), 'a+') as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        handle.seek(0)
        text = handle.read()
        events = parse_events(text)
        previous = state_of(events)
        if expect is not None and previous not in expect:
            return None
        at, epoch = now()
        event = {'seq': len(events) + 1, 'at': at, 't': round(epoch, 3), 'id': task_id, 'revision': revision, 'state': state,
                 'who': who, 'why': why, 'facts': facts or {}}
        handle.write(('\n' if text and not text.endswith('\n') else '') + json.dumps(event, ensure_ascii=False) + '\n')
        handle.flush()
        os.fsync(handle.fileno())
    if EVENT_SINK is not None:
        try:
            EVENT_SINK(event, previous)
        except Exception:   # noqa: BLE001 (a hook never stops the queue)
            pass
    return event


@dataclasses.dataclass
class View:
    """What the events of a task say about its latest revision."""
    id: str
    revision: int
    state: str | None
    facts: dict
    events: list
    entered: dict      # state -> time of its first entry
    seconds: dict      # state -> seconds spent in it, up to the last event
    last: dict         # the last event with a state

    @property
    def path(self) -> str:
        return task_file(self.id, self.revision)

    @property
    def task(self) -> tasks.Task:
        return taskstages.widened(taskstages.load_task(self.path), self.allowed_paths())   # the card's scope and what `rule --allow-write` added

    def allowed_paths(self) -> list:
        """The paths `queue rule --allow-write` added to the write scope of this task (in the order they were allowed)."""
        found: list = []
        for entry in self.facts.get('allowed_write') or []:
            found += [path for path in entry.get('paths') or [] if path not in found]
        return found

    @property
    def key(self) -> str:
        return f'{self.id}-r{self.revision}'

    @property
    def first_t(self) -> float:
        return self.events[0]['t'] if self.events else 0.0

    def state_since(self) -> float:
        return self.last['t'] if self.last else self.first_t


def fold(events: list[dict], revision: int | None = None) -> View | None:
    """The view of the task's events: of the given revision, or of the last one."""
    if not events:
        return None
    if revision is None:
        revision = events[-1].get('revision', 1)
    mine = [item for item in events if item.get('revision', 1) == revision]
    state, facts, entered, seconds = None, {}, {}, {}
    previous, previous_t = None, 0.0
    for item in mine:
        if item.get('state'):
            if previous is not None:
                seconds[previous] = seconds.get(previous, 0.0) + item['t'] - previous_t
            state, previous, previous_t = item['state'], item['state'], item['t']
            entered.setdefault(state, item['t'])
            facts.pop('judged', None)
        facts.update(item.get('facts') or {})
    last = next((item for item in reversed(mine) if item.get('state')), mine[-1])
    return View(mine[0]['id'], revision, state, facts, mine, entered, {key: round(value, 1) for key, value in seconds.items()}, last)


def load_view(task_id: str) -> View | None:
    return fold(read_events(task_id))


def facts_text(value, limit: int = 600) -> str:
    text = ' '.join(str(value).split())
    return text if len(text) <= limit else text[:limit - 3] + '...'


# ---------------------------------------------------------------- the record of runs

def task_rows(root: str, view: View) -> tuple:
    first, last = view.events[0], view.events[-1]
    entered = {key: datetime.fromtimestamp(value, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ') for key, value in view.entered.items()}
    facts = view.facts
    return (root, view.id, view.revision, facts.get('type'), facts.get('title'), view.state,
            view.state if view.state in TERMINAL else None, facts.get('base'), facts.get('result_branch'), facts.get('result_commit'),
            facts.get('sealed_key'), facts.get('attempt'), first['at'], last['at'], json.dumps(entered), json.dumps(view.seconds),
            json.dumps(facts['merge']) if facts.get('merge') else None)


def sync_tables(root: str, only: str | None = None, db: str | None = None) -> int:
    """Brings the `tasks` and `task_events` tables up to date from the events files (all tasks, or `only`); the number of task
    revisions written. 0 when the record of runs is turned off."""
    file = db or store.db_path(paths.runs_folder())
    if file is None:
        return 0
    count = 0
    conn = store.connect(file)
    try:
        for task_id in [only] if only else task_ids():
            events = read_events(task_id)
            for revision in sorted({item.get('revision', 1) for item in events}):
                view = fold(events, revision)
                store.retry(lambda: conn.execute('BEGIN IMMEDIATE'))
                try:
                    conn.execute('DELETE FROM task_events WHERE project = ? AND id = ? AND revision = ?', (root, task_id, revision))
                    conn.execute('DELETE FROM tasks WHERE project = ? AND id = ? AND revision = ?', (root, task_id, revision))
                    conn.execute('INSERT INTO tasks(project, id, revision, type, title, state, outcome, base, result_branch, result_commit, '
                                 'sealed_key, attempts, first_at, last_at, entered, seconds_in, merge_facts) '
                                 'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)', task_rows(root, view))
                    conn.executemany('INSERT INTO task_events(project, id, revision, seq, at, state, who, why, facts) '
                                     'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
                                     [(root, task_id, revision, item['seq'], item['at'], item.get('state'), item.get('who'), item.get('why'),
                                       json.dumps(item.get('facts') or {}, ensure_ascii=False)) for item in view.events])
                    conn.execute('COMMIT')
                except BaseException:
                    if conn.in_transaction:
                        conn.execute('ROLLBACK')
                    raise
                count += 1
    finally:
        conn.close()
    return count


def record(root: str, task_id: str) -> None:
    """The task's rows in the record of runs. A fault is one line: the record is a help and blocks nothing."""
    try:
        sync_tables(root, task_id)
    except Exception as error:   # noqa: BLE001
        print(f'queue: the record of tasks was not written: {facts_text(error, 200) or type(error).__name__}; '
              '`pangoloop db sync` writes it later', file=sys.stderr, flush=True)


# ---------------------------------------------------------------- merge stage, runs, git

def merge_function():
    """The function of `pangoloop.taskmerge` that merges one verified task, or None when the module does not exist yet. It is called as
    `merge_task(task_path, attempt, branch, root, report_only, say)` and returns an outcome with `code` (0 merged; 3 the owner's checkout
    is in the way, try later; 1 failed; 2 refused before anything started), `lines` (what to print) and `facts` (a dict)."""
    try:
        module = importlib.import_module('pangoloop.taskmerge')
    except ImportError:
        return None
    for name in MERGE_NAMES:
        function = getattr(module, name, None)
        if callable(function):
            return function
    return None


def tail_lines(text: str, count: int = 6) -> str:
    return '\n'.join(str(text).strip().splitlines()[-count:])


def run_cost(root: str, runs: str, name: str) -> float | None:
    data = status.run_json(runs, name, root) or {}
    usd = (data.get('cost') or {}).get('usd')
    return round(usd, 6) if isinstance(usd, (int, float)) else None


def failure_facts(folder: str) -> tuple[str, dict]:
    """(a sentence, facts) for a run that did not end verified: the verdict, the nodes that failed, the failing commands and the end
    of their output."""
    result = resume.read_json(os.path.join(folder, 'result.json')) or {}
    verdict = result.get('verdict')
    nodes = [node for node, word in (result.get('nodes') or {}).items() if word != 'accepted']
    commands = []
    for entry in result.get('acceptance') or []:
        for item in entry.get('commands') or []:
            if item.get('exit'):
                if not item.get('tolerated'):
                    commands.append({'node': entry.get('node'), 'command': str(item.get('command', ''))[:200], 'exit': item.get('exit')})
    text = f'the run ended {verdict or "with no verdict"}'
    if result.get('reason'):
        text += f' ({result["reason"]})'
    listed = [line for line in taskstages.quiet_reasons(folder)[1:-1]]   # `node <id>: <state> (<class>)`, no output of any command
    if listed:
        text += '; ' + '; '.join(listed)
    text += f'; the output is in the run folder {os.path.basename(folder.rstrip("/"))}'
    facts = {'verdict': verdict, 'reason': result.get('reason'), 'failed_nodes': nodes, 'failing_commands': commands}
    stopped = taskstages.limit_stop(folder)
    if stopped:
        text += (f'; {stopped["accepted"]} of {stopped["total"]} nodes were accepted before it stopped, and `queue rule <id> --resume` '
                 f'goes on from them ({stopped["flag"]} {stopped["raised"] if stopped["raised"] is not None else "<more>"})')
        facts['limit_stop'] = stopped
    elif taskstages.human_stop(folder):
        person = taskstages.human_stop(folder)
        text += (f'; a person stopped it, {person["accepted"]} of {person["total"]} nodes were accepted before, and `queue rule <id> --resume` '
                 'goes on from them (the stopped node runs again)')
        facts['human_stop'] = person
    return text, facts


REASON_PREFIXES = ('the run ended', 'node ', 'the run is verified')
SET_CLASSES = (('do not compile', 'compile failure'), ('pass on the base', 'the hidden command passes'))


def reason_lines(lines, name: str) -> list[str]:
    """The lines of a failed run's outcome that are safe to put in an event, an ask or the status: the verdict and `node <id>: <state> (<class>)`,
    never a command, a test line or compiler text. Anything else is left out, and the run folder is named."""
    kept = [str(line).strip() for line in lines or [] if str(line).strip().startswith(REASON_PREFIXES) and '`' not in str(line)]
    if not kept:
        kept = ['the run ended without a verdict of its own']
    return kept + [f'the output is in the run folder {name}']


def set_failure_class(lines) -> str:
    """The class of a sealed set that does not hold on a commit, from the sentences `check_set_on` returned: no output is quoted."""
    first = str((lines or [''])[0])
    for key, word in SET_CLASSES:
        if key in first:
            return word
    return 'other'


def git(cwd: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(['git', *args], cwd=cwd, capture_output=True, text=True, errors='replace')


RECHECK_LIMIT = 2   # `queue rule --recheck`: how many times the final checks may be run again on one result (one attempt of a task)
FINAL_NODE = 'final'   # the script node of the shipped templates that runs the project's checks and then the hidden tests, no model


def script_failure(folder: str, node: str = FINAL_NODE) -> dict | None:
    """What a script node of a run said when it failed (taskstages.script_failure): {'step', 'failure', 'first_line', 'handoff'}, or None."""
    return taskstages.script_failure(folder, node)


def make_task_branch(root: str, view: View, commit: str) -> str:
    """The branch `task/<id>-r<revision>[-a<N>]` at the commit a ruling (`rule --drop-test`, `rule --recheck`) checked again, made only when it is
    not there: the merge wants a branch, and the failed run made none. Nothing else moves: the failed run's result.json and state.json stay as the
    run ended. The task's facts (`verified_by_run`, `result_commit`, `result_branch`) say which run proved this commit."""
    attempt = view.facts.get('attempt', 1)
    branch = f'task/{view.id}-r{view.revision}' + (f'-a{attempt}' if attempt > 1 else '')
    if git(root, 'rev-parse', '--verify', '-q', f'refs/heads/{branch}^{{commit}}').returncode:
        git(root, 'branch', branch, commit)
    return branch


def recheck_refusal(view_id: str, name: str, folder: str) -> tuple[str | None, dict | None]:
    """(why `rule --recheck` is refused for the failed run in `folder`, None) or (None, what the final node said). The final checks may be run again
    on the same result only when the run failed in the script node `final` (the project's checks, then the hidden tests; no model session is
    in it), at or after the point where the work was accepted, every node before it accepted, and the failing step is one of the project's
    checks, not the hidden tests. Every refusal names `--retry`."""
    from pangoloop.plan import kind_of, parse_nodes
    result = resume.read_json(os.path.join(folder, 'result.json')) or {}
    nodes = result.get('nodes') or {}
    retry = f'`queue rule {view_id} --retry` starts a new run'
    if not nodes:
        return f'the run {name} has no node result to look at; {retry}', None
    if taskstages.limit_stop(folder):
        return f'the run {name} was stopped by a limit, so its nodes did not fail: `queue rule {view_id} --resume ...` goes on from it; {retry}', None
    failed = [node for node, word in nodes.items() if word != 'accepted']
    try:
        with open(os.path.join(folder, 'plan.md'), errors='replace') as handle:
            plan = {node['id']: node for node in parse_nodes(handle.read(), strict=False)}
    except (OSError, SystemExit, Exception):   # noqa: BLE001 (a plan that cannot be read says nothing about its nodes)
        plan = {}
    if failed != [FINAL_NODE] or kind_of(plan.get(FINAL_NODE) or {}) != 'script':
        first = failed[0] if failed else None
        node = plan.get(first or '') or {}
        kind = kind_of(node)
        if first is None:
            why = f'no node of the run {name} failed (it ended {result.get("verdict") or "with no verdict"})'
        elif kind == 'acceptance' and 'sealed run' in (node.get('VERIFY') or ''):
            why = (f'the hidden tests failed (node {first}): a hidden test that fails is the coder\'s or the test\'s fault, not a flake; '
                   f'`queue rule {view_id} --drop-test <file> --reason ...` removes a wrong test')
        elif kind == 'acceptance':
            why = (f'node {first} is an acceptance node: when it fails a repair worker (a model session) works on the result, so the result is not '
                   'the one that was checked first')
        elif kind == 'review':
            why = f'the review (node {first}) did not pass: that is a judgement of the result, not a flake'
        elif kind == 'build':
            why = f'node {first} is a worker node: a model session ran in it and its work is what failed'
        else:
            why = f'the run failed in {", ".join(failed) or "no node"}, not in the script node {FINAL_NODE} (the final checks)'
        return f'{why}; {retry}', None
    said = script_failure(folder)
    if said is None:
        return f'the final node of {name} did not say which of its checks failed (it may have been refused before any ran); {retry}', None
    if 'sealed run' in said['step']:
        return (f'the hidden tests failed in the final run (the output is in the run folder {name}): a hidden test that fails is the coder\'s or the test\'s fault, '
                f'not a flake; `queue rule {view_id} --drop-test <file> --reason ...` removes a wrong test; {retry}'), None
    return None, said


# ---------------------------------------------------------------- the queue

class Queue:
    """The queue of one project: what the commands and the dispatcher's tick work on."""

    def __init__(self, root: str) -> None:
        self.root = root
        self.cfg = config.load()
        self.settings = self.cfg.queue
        self.runs = paths.runs_folder()
        self.views: dict[str, View] = {}
        self.log: list[str] = []
        self.merges: dict[str, threading.Thread] = {}
        self.stale_checks: dict[str, threading.Thread] = {}
        self.baseline_job: dict | None = None        # the one check of the project's commands that runs now, in a thread of its own
        self.baselines_passed: list[dict] = []       # [{commit, started}] of the checks that passed in this dispatcher, in the order they started
        self.readers: dict[int, subprocess.Popen] = {}
        self.canary = isolation.check_route          # what runs the canary of a route (tests put a stand-in here)
        self.isolation_jobs: dict[str, threading.Thread] = {}   # route key -> the thread that runs its canary
        self.isolation_started: dict[str, float] = {}           # route key -> when its canary was last started by this dispatcher
        self.isolation_found: list[dict] = []        # the routes that are not proven now: {route, key, sentence, verdict, checking}
        self.load()

    # ---- the facts
    def load(self) -> None:
        self.views = {item: view for item in task_ids() if (view := load_view(item))}

    def ordered(self) -> list[View]:
        return sorted(self.views.values(), key=lambda view: (view.first_t, view.id))

    def reload(self, task_id: str) -> View:
        view = load_view(task_id)
        self.views[task_id] = view
        return view

    def say(self, line: str) -> None:
        self.log.append(line)

    def reading_on(self) -> bool:
        wanted = self.settings['read']
        return bool(self.cfg.readers) if wanted is None else bool(wanted and self.cfg.readers)

    def merging_on(self) -> bool:
        return self.settings['merge'] == 'auto' and merge_function() is not None

    def pause_info(self) -> dict | None:
        return load_json(os.path.join(queue_folder(), 'pause.json'))

    def paused(self) -> bool:
        return self.pause_info() is not None

    def slot_leftovers(self) -> tuple[int | None, object]:
        """(the slot the next run would take, the processes of an earlier run that work in its trees) with `[paths] trees = "slot"`; (None, [])
        otherwise. One listing is kept for five seconds (it takes about half a second, and `queue status` asks for every ready task)."""
        from pangoloop import leftovers, slottrees
        if time.time() - getattr(self, '_slot_look_at', 0) < 5 and hasattr(self, '_slot_look'):
            return self._slot_look
        look: tuple = (None, [])
        try:
            if slottrees.mode(self.root) == 'slot':
                number = slots.peek_free(self.runs)
                look = (number, leftovers.in_trees(slottrees.all_trees(self.runs, number), exclude=leftovers.recorded_pids(self.runs),
                                                   helpers=leftovers.helper_patterns(self.cfg)))
        except Exception:   # noqa: BLE001 (a look that fails changes nothing; the run's own look at the hand-out says it again)
            look = (None, [])
        self._slot_look, self._slot_look_at = look, time.time()
        return look

    def slot_leftover_reasons(self) -> list[str]:
        """`[limits] leftovers = "wait"`: the slot a run would take has processes of an earlier run in its trees, so no tree is given out."""
        if self.cfg.leftovers != 'wait':
            return []
        number, found = self.slot_leftovers()
        if number is None or not found:
            return []
        from pangoloop import leftovers
        return [f'the tree of slot {number} is not given out: ' + leftovers.sentence(found, f'the tree of slot {number}')
                + f'; end them (`{self.slot_cleanup_command(number)}`) or wait for them to end']

    def slot_cleanup_command(self, number: int) -> str:
        """The command that ends the processes in a slot's trees: `pangoloop cleanup <the run that last worked in it> --leftovers`."""
        best, newest = None, ''
        for name in sorted(os.listdir(self.runs)) if os.path.isdir(self.runs) else []:
            state = resume.read_state(os.path.join(self.runs, name))
            if state and state.get('trees') == 'slot' and state.get('slot') == number and (state.get('updated_at') or '') >= newest:
                best, newest = name, state.get('updated_at') or ''
        return f'pangoloop cleanup {best or "<run>"} --leftovers'

    def held_types(self) -> dict:
        """`queue hold --type`: task type -> {by, reason, at} (holds.json beside pause.json; a fact of the queue, not of any task)."""
        data = load_json(holds_path())
        return data if isinstance(data, dict) else {}

    def type_of(self, view: View) -> str | None:
        found = view.facts.get('type')
        if found:
            return found
        try:
            return view.task.type
        except (taskstages.StageError, tasks.TaskError, OSError):
            return None

    def type_hold(self, view: View) -> str | None:
        """The sentence that says the type of this task is held (None when it is not): no read, seal or work run is started for it."""
        holds = self.held_types()
        if not holds:
            return None
        kind = self.type_of(view)
        return hold_sentence(kind, holds[kind]) if kind in holds else None

    def event(self, view: View, state: str | None, why: str, facts: dict | None = None, who: str = 'dispatcher',
              expect: tuple | list | None = None) -> View | None:
        """One event of the task; the new view, or None when `expect` did not hold (someone else moved the task first)."""
        done = append_event(view.id, view.revision, state, who, why, facts, expect if expect is not None else
                            ([view.state] if state else None))
        if done is None:
            return None
        record(self.root, view.id)
        new = self.reload(view.id)
        if state in ('returned', 'cancelled'):   # the task's runs are left behind for good (a seal that did not work twice)
            close_requests(self, view, 'dispatcher')
        if state:
            self.say(f'{view.id}: {view.state} -> {state}: {facts_text(why, 160)}')
        return new

    # ---- why a task waits
    def satisfied(self, dep: View | None) -> bool:
        if dep is None:
            return False
        return dep.state == 'done' or (dep.state == 'verified' and not self.merging_on())

    def side_by_side(self) -> bool:
        """`[queue] overlap = "merge"` and a merge stage that works: tasks whose write scopes meet are not ordered by that."""
        return self.settings['overlap'] == 'merge' and self.merging_on()

    def depends_on_view(self, other: View, target: str) -> bool:
        """True when the task `other` depends on the task `target` directly or through a chain of `depends_on` (the dependency already gives
        the order, so the two must not also wait for each other by overlap)."""
        seen, todo = set(), [other]
        while todo:
            current = todo.pop()
            if current.id in seen:
                continue
            seen.add(current.id)
            try:
                deps = current.task.depends_on
            except (taskstages.StageError, tasks.TaskError, OSError):
                continue
            for dep in deps:
                if dep == target:
                    return True
                if dep in self.views:
                    todo.append(self.views[dep])
        return False

    def ready_edges(self, view: View) -> list[tuple[str | None, str]]:
        """The reasons (a task's id or None, the sentence) that name a task or a missing one and keep a ready task from starting."""
        found: list[tuple[str | None, str]] = []
        task = view.task
        for dep in task.depends_on:
            other = self.views.get(dep)
            if other is None:
                found.append((None, f'it depends on {dep}, which is not in the queue'))
            elif not self.satisfied(other):
                found.append((dep, f'it waits for {dep} ({other.state}); the wait ends when {dep} is {"done" if self.merging_on() else "done or verified"}, '
                                   f'or with a new revision of it without that dependency'))
        if self.side_by_side():
            return found
        for other in self.ordered():
            if other.id == view.id:
                continue
            was = other.facts.get('was')
            after_run = other.state == 'held' and was in OCCUPY
            met = tasks.scopes_meet(tasks.own_scope(task, self.cfg.tasks), tasks.own_scope(other.task, self.cfg.tasks))
            if (other.state in OCCUPY or after_run) and met and not self.depends_on_view(other, view.id):
                found.append((other.id, f'its write scope overlaps the task {other.id} ({was if after_run else other.state}'
                                        f'{", held" if after_run else ""}), which is not merged yet (`{met[0]}` and `{met[1]}` may touch the same files)'))
        return found

    def blockers(self, view: View, check_places: bool = True) -> list[str]:
        """The reasons a ready task does not start now (empty: it starts)."""
        found = []
        if self.paused():
            found.append('the queue is paused')
        found += [sentence for sentence in [self.type_hold(view)] if sentence]
        found += self.slot_leftover_reasons()
        found += self.isolation_reasons(view)
        found += [sentence for _, sentence in self.ready_edges(view)]
        if check_places:
            running = sum(1 for other in self.views.values() if other.state == 'running')
            if running >= self.settings['max_running']:
                found.append(f'all {self.settings["max_running"]} places are taken')
        return found

    def beside(self, view: View) -> list[dict]:
        """With `overlap = "merge"`: the other tasks that hold work (sealing, running, waiting, verified, merging) while this one does, whose
        write scopes meet its own; each with the two entries that meet."""
        if not self.side_by_side() or view.state not in WORK:
            return []
        found = []
        mine = tasks.own_scope(view.task, self.cfg.tasks)
        for other in self.ordered():
            if other.id == view.id or other.state not in WORK:
                continue
            met = tasks.scopes_meet(mine, tasks.own_scope(other.task, self.cfg.tasks))
            if met:
                found.append({'task': other.id, 'state': other.state, 'mine': met[0], 'theirs': met[1]})
        return found

    def live_runs(self, task_id: str) -> list[str]:
        """The runs in the runs folder with the task's label whose engine is alive."""
        found = []
        for name in status.run_names(self.runs):
            folder = os.path.join(self.runs, name)
            if taskstages.run_labels(folder).get('task') == task_id and status.engine_alive(folder):
                found.append(name)
        return found

    def starting_trace(self, name: str) -> str | None:
        """What is left of an engine that was started for the run `name` and has not made its folder yet: 'starting' while its early log is
        young (the engine may still make the folder), 'lost' when it is older than the engine's own limit (the folder will not come),
        None when there is no such log. The early log is the first thing the start writes, before the engine's process exists."""
        log = os.path.join(self.runs, f'.{name}.log')
        try:
            age = time.time() - os.stat(log).st_mtime
        except OSError:
            return None
        return 'starting' if age < ENGINE_START_SECONDS else 'lost'

    def lost_start(self, name: str) -> str:
        """The end of the early log of an engine that never made its run's folder; the log is removed, so that a new try starts clean."""
        log = os.path.join(self.runs, f'.{name}.log')
        try:
            with open(log, errors='replace') as handle:
                text = facts_text(tail_lines(handle.read(), 4), 400)
            os.remove(log)
        except OSError:
            text = ''
        return f'the engine of the run {name} did not make its folder: ' + (text or 'its log is empty')

    def run_env(self) -> dict:
        hours = self.settings['ask_wait_hours']
        return {'SG_HUMAN_WAIT_SECONDS': str(max(1, round(hours * 3600))), 'PANGOLOOP_COORDINATOR_WAIT_SECONDS': '0'}

    def tip(self) -> str:
        return taskstages.commit_of(self.root, self.settings['main_branch'])

    # ---- the dispatcher's tick
    # ---- isolation (pangoloop/isolation.py): the boundary around workers, proven by a canary
    def isolation_tick(self, check: bool = True) -> None:
        """Looks at the record of the canary for each route the routes table can use, once for this pass. `mode = "required"`: a route with no
        fresh result gets its canary run, in a thread (a model session takes a while), at most once a minute; the sentences of the routes that
        are not proven are kept in `isolation_found`. `warn`: the same sentences, no canary is run here (only `doctor --live` runs it). `off`: nothing.
        `check=False` (`queue status`, which must not start a session): only the sentences."""
        mode = self.cfg.isolation['mode']
        self.isolation_found = []
        if mode == 'off':
            return
        from pangoloop.runners import get_runner
        runner = get_runner(self.cfg.runner, self.cfg.settings())
        for state in isolation.route_states(self.cfg, self.root, runner):
            sentence = isolation.sentence_for(state, mode, runner.name)
            if sentence is None:
                continue
            checking = False
            if check and mode == 'required' and state['verdict'] is None:
                job = self.isolation_jobs.get(state['key'])
                if job is not None and job.is_alive():
                    checking = True
                elif time.time() - self.isolation_started.get(state['key'], 0) > 60:
                    self.start_canary(runner, state)
                    checking = True
            if checking:
                sentence = (f'isolation is required and not proven on route {state["route"]}: its canary is running now ({state["stale"]}); '
                            'tasks with sealed tests wait for it')
            self.isolation_found.append({'route': state['route'], 'key': state['key'], 'sentence': sentence, 'verdict': state['verdict'],
                                         'checking': checking})

    def start_canary(self, runner, state: dict) -> None:
        cfg, root = self.cfg, self.root
        from pangoloop import plan
        toolsets = isolation.toolsets_for(cfg, state['category'])
        store_folder = isolation.store_of(cfg, root)

        def work() -> None:
            try:
                entry = self.canary(runner, state['model'], toolsets, root, store_folder, cfg.isolation)
            except Exception as error:   # noqa: BLE001 (a canary that cannot run is not a proof; the record says so and the queue goes on)
                entry = {'verdict': 'INCONCLUSIVE', 'read': 'INCONCLUSIVE', 'write': 'INCONCLUSIVE', 'tools': [],
                         'detail': f'the canary could not be run: {type(error).__name__}: {facts_text(error, 200)}',
                         'at': time.time(), 'at_text': time.strftime('%Y-%m-%dT%H:%M:%S%z'), 'settings': isolation.settings_digest(cfg.isolation, store_folder),
                         'identity': isolation._identity_of(runner, fresh=True), 'route': state['key'], 'runner': runner.name}
            isolation.record_entry(root, entry)

        thread = threading.Thread(target=work, name=f'canary-{state["key"]}', daemon=True)
        self.isolation_started[state['key']] = time.time()
        self.isolation_jobs[state['key']] = thread
        thread.start()

    def wait_isolation(self) -> None:
        for job in list(self.isolation_jobs.values()):
            job.join()

    def seal_of(self, view: View) -> str:
        """`full` or `off`: the card's `seal:`, else `[tasks] seal`, else `full`."""
        try:
            return taskstages.seal_mode(view.task, self.cfg.tasks)
        except (taskstages.StageError, tasks.TaskError, OSError):
            return 'full'

    def has_sealed_tests(self, view: View) -> bool:
        """The task has sealed tests (or will: the project names hidden tests, the task is no experiment and its `seal` is not `off`)."""
        if self.seal_of(view) == 'off':
            return False
        found = sealed.existing_store(self.root)
        if found and sealed.key_state(found, view.key) != 'gone':
            return True
        return view.task.type != 'experiment' and bool(self.cfg.tasks.get('hidden_tests') or self.cfg.tasks.get('hidden_command'))

    def isolation_reasons(self, view: View) -> list[str]:
        """Under `mode = "required"` and a route that is not proven: the sentence, for a task with sealed tests (no worker of it starts); other
        tasks, and every mode but `required`, are not held."""
        if self.cfg.isolation['mode'] != 'required' or not self.isolation_found or not self.has_sealed_tests(view):
            return []
        return [item['sentence'] for item in self.isolation_found]

    def tick(self) -> list[str]:
        """One pass over every task, in submission order. Returns the lines to print."""
        self.log = []
        self.load()
        try:
            self.isolation_tick()
        except Exception as error:   # noqa: BLE001 (a fault of the check never stops the passes)
            self.isolation_found = []
            self.say(f'queue: isolation check: {type(error).__name__}: {facts_text(error, 300)}')
        passes = (('running', self.work_running), ('waiting', self.work_waiting), ('submitted', self.work_submitted),
                  ('reading', self.work_reading), ('gate', self.work_gate), ('sealing', self.work_sealing), ('parked', self.work_parked),
                  ('ready', self.work_ready), ('merge', self.work_merging))
        for name, handler in passes:
            try:
                handler()
            except Exception as error:   # noqa: BLE001 (one pass's fault never stops the others)
                line = f'queue: pass {name}: {type(error).__name__}: {facts_text(error, 300)}'
                self.say(line)
                print(line, file=sys.stderr, flush=True)
        self.sweep_leftovers()   # at most once in SWEEP_SECONDS; its fault is a line, never a stop
        return self.log

    def sweep_leftovers(self, force: bool = False) -> None:
        """The dispatcher's sweep for processes that runs which ended in the last day left behind (`[limits] leftovers`): at most once in
        SWEEP_SECONDS. A fault of the sweep is printed and never stops the dispatcher."""
        last = status.mtime_of(sweep_file())   # the file's time, so that a dispatcher that makes a new Queue each pass still looks once a minute
        if not force and last is not None and time.time() - last < SWEEP_SECONDS:
            return
        try:
            self.sweep_leftovers_now()
        except Exception as error:   # noqa: BLE001
            line = f'queue: leftover sweep: {type(error).__name__}: {facts_text(error, 300)}'
            self.say(line)
            print(line, file=sys.stderr, flush=True)
            try:   # the next try is in a minute, not at the next pass; what was known stays
                old = load_json(sweep_file()) or {}
                self.save_sweep(old.get('runs') or {}, old.get('at'))
            except Exception:   # noqa: BLE001
                pass

    def sweep_leftovers_now(self) -> None:
        """One `lsof` listing for all the runs that ended in the last SWEEP_WINDOW seconds (and none live): the processes found for each are ended
        in mode `end` and counted; `leftover-sweep.json` in the queue folder keeps the counts and the time for `queue status` (`alive`)."""
        from pangoloop import leftovers
        now = time.time()
        names = []
        for name in sorted(os.listdir(self.runs)) if os.path.isdir(self.runs) else []:
            folder = os.path.join(self.runs, name)
            if name.startswith('.') or not os.path.isdir(folder):
                continue
            made = status.mtime_of(os.path.join(folder, 'result.json'))
            if made is None or now - made > SWEEP_WINDOW or status.engine_alive(folder):
                continue
            names.append(name)
        if not names:
            self.save_sweep({})
            return
        listing = leftovers.snapshot()
        helpers = leftovers.helper_patterns(self.cfg)
        exclude = leftovers.recorded_pids(self.runs)
        found_runs: dict[str, dict] = {}
        for name in names:
            folder = os.path.join(self.runs, name)
            boxes = self.sweep_containers(name)
            state = resume.read_state(folder)
            if state is None:
                continue
            found = leftovers.in_trees(self.sweep_trees(folder, state, name), exclude=exclude, helpers=helpers, also=[folder], listing=listing)
            ended: list[str] = []
            if found and self.cfg.leftovers == 'end':
                ended, _alone = leftovers.end(list(found))
                for label in ended:
                    self.say(f'queue: leftover sweep ended {label} of the run {name}')
            alive = sum(1 for item in found if children.is_same_process(item)) + boxes
            found_runs[name] = {'alive': alive, 'ended': len(ended)}
        self.save_sweep(found_runs)

    def sweep_containers(self, name: str) -> int:
        """The containers (`[container]`) still labelled with an ended run are removed; how many there were, counted in the run's `alive`."""
        from pangoloop import containers
        found = containers.remove_run(self.cfg, name) if self.cfg.container else 0
        found += containers.remove_worker_boxes_of_run(self.cfg, self.runs, name)   # a worker's containers (`[runner.hermes] profiles`) on the trees of the run
        if found:
            self.say(f'queue: leftover sweep removed {found} container{"" if found == 1 else "s"} of the run {name}')
        return found

    def sweep_trees(self, folder: str, state: dict, name: str) -> list[str]:
        """The trees of an ended run for the sweep. A slot's trees belong to the run only while no other run claims the slot: the next run's own
        processes work there."""
        from pangoloop import leftovers
        number = state.get('slot') if state.get('trees') == 'slot' else None
        claim = slots.read_claim(self.runs, number) if isinstance(number, int) else None
        if claim and claim.get('run') != name:
            copies = os.path.join(folder, 'wt')
            found = [os.path.join(copies, item) for item in sorted(os.listdir(copies))] if os.path.isdir(copies) else []
            return [path for path in found + [os.path.join(folder, 'root')] if os.path.isdir(path)]
        return leftovers.trees_of_run(folder, state)

    def save_sweep(self, found_runs: dict[str, dict], at: str | None = None) -> None:
        os.makedirs(queue_folder(), exist_ok=True)
        resume.write_json(sweep_file(), {'at': at or iso(time.time()), 'runs': found_runs})

    def work_parked(self) -> None:
        """Frees the slots whose parked run no judgement needs any more (before a ready task looks for a slot)."""
        release_parked(self)
        self.load()

    def each(self, state: str):
        for view in self.ordered():
            current = self.views.get(view.id)
            if current is not None and current.state == state:
                yield current

    def guarded(self, view: View, action) -> None:
        try:
            action(view)
        except (taskstages.StageError, tasks.TaskError) as error:
            self.say(f'{view.id}: {facts_text(error, 300)}')

    # ---- reading (detached, several at once)
    def work_submitted(self) -> None:
        """A submitted task goes to `reading` only when a reading place is free, and then a reader process is started at once:
        the state `reading` means a reader that lives. A task that waits for a place stays `submitted`."""
        if self.paused() or not self.reading_on():
            return
        for view in self.each('submitted'):
            if self.reading_active() >= self.settings['max_reading']:
                break
            if self.isolation_reasons(view) or self.type_hold(view):   # a reader is a model session too; a held type starts nothing
                continue
            if self.predecessor_edges(view):   # a reader must never see a tip that lacks a predecessor
                continue
            if not self.card_passes(view):
                continue
            self.guarded(view, lambda current: self.start_read(current, first=True))

    def card_passes(self, view: View) -> bool:
        """The check `queue submit` makes of the sections of the card, made again against the templates as they are now, before the first
        run of a task (its read, or its seal when reading is off). A fault returns the task with the ask `<task>:returned`, the sentence of
        `submit` in it (the way a reader's return does). One look at the card and at most five small template files, once for each task."""
        try:
            lost = taskstages.section_faults(self.root, view.task, self.cfg, self.merging_on())
        except (taskstages.StageError, tasks.TaskError, OSError):
            return True   # a card or a template that cannot be read is another check's business
        if not lost:
            return True
        where = view.facts.get('source') or view.path
        text = '\n'.join(f'{where}: {fault}' for fault in lost)
        self.event(view, 'returned', 'the card is at fault and no run is started for it: ' + facts_text(text, 600),
                   {'returned_by': 'card', 'card_faults': lost, 'card_fault_text': text}, expect=(view.state,))
        return False

    def reading_active(self) -> int:
        """Tasks in the state `reading`: each has a reader process (or is between two rounds of it)."""
        return sum(1 for view in self.views.values() if view.state == 'reading')

    def work_reading(self) -> None:
        for pid, process in list(self.readers.items()):
            if process.poll() is not None:
                del self.readers[pid]   # reaped: no zombie is left behind
        for view in self.each('reading'):
            if not view.facts.get('read_done') and view.facts.get('read_result'):
                self.guarded(view, self.pick_up_read)
        if self.paused():
            return
        for view in self.each('reading'):   # the second round of a reader that did not answer: the task keeps its place
            if not view.facts.get('read_done') and not view.facts.get('read_result'):
                if self.isolation_reasons(view) or self.type_hold(view):   # the boundary is not proven now, or the type is held: no new reader; a later pass tries again
                    continue
                self.guarded(view, self.start_read)

    def start_read(self, view: View, first: bool = False) -> None:
        """The readers read the task file in a process of its own (a tick never waits for a model); a later tick picks the answer up.
        `first`: the task is `submitted` and this event makes it `reading`. What is about to start is written down BEFORE it starts
        (the answer's file is its name), and the process id after: a dispatcher that dies between the two leaves a record a later one
        finishes (`pick_up_read` looks for the process, or starts it when no trace of it exists)."""
        rounds = view.facts.get('read_rounds', 0)
        result = os.path.join(task_folder(view.id), f'read-r{view.revision}-{rounds + 1}.json')
        facts = {'read_result': result, 'read_pid': None, 'read_started': time.time()}
        why = f'the readers start reading (round {rounds + 1}; the answer comes to {os.path.basename(result)})'
        if first:
            view = self.event(view, 'reading', why, facts, expect=('submitted',))
            if view is None:
                return   # someone moved the task first: no reader is started for it
        else:
            view = self.event(view, None, why, facts)
        killpoint.point('read:after-record')
        self.launch_reader(view, result)

    def launch_reader(self, view: View, result: str) -> None:
        for leftover in (result, result + '.pid'):
            if os.path.exists(leftover):
                os.remove(leftover)
        package_parent = os.path.dirname(os.path.dirname(os.path.abspath(pangoloop.__file__)))
        env = dict(os.environ)
        env['PYTHONPATH'] = package_parent + (os.pathsep + env['PYTHONPATH'] if env.get('PYTHONPATH') else '')
        env.pop('PANGOLOOP_READ_NOTE', None)
        note = self.read_note(view)
        if note:
            env['PANGOLOOP_READ_NOTE'] = note   # the engine's own words to the reader about the card's dependencies, beside the contract, not in the card
        env['PANGOLOOP_READ_GATE'] = self.settings['read_gate']   # the readers' contract asks for `VERDICT: RETURN` only when the queue's gate is on (pangoloop/preflight.py)
        log = open(result + '.log', 'w')
        try:
            process = subprocess.Popen([sys.executable, '-c', READ_SNIPPET, view.path, result], cwd=self.root, env=env, stdin=subprocess.DEVNULL,
                                       stdout=log, stderr=subprocess.STDOUT, start_new_session=True, close_fds=True)
        finally:
            log.close()
        killpoint.point('read:after-start')
        self.readers[process.pid] = process
        self.event(view, None, f'the readers started reading in the process {process.pid}', {'read_pid': process.pid, 'read_started': time.time()})

    def read_note(self, view: View) -> str:
        """What the reader is told of the card's dependencies: the ones not merged yet (the card starts after them), and any that was cancelled or
        returned. Dependencies that are done are not named; a dependency the queue does not know is not named either."""
        unmerged, gone = [], []
        for name in view.facts.get('depends_on') or []:
            other = self.views.get(name)
            if other is None or other.state == 'done':
                continue
            if other.state in ('cancelled', 'returned'):
                gone.append((name, other.state))
            else:
                unmerged.append(name)
        return preflight.dependency_note(unmerged, gone)

    def reader_pid_written(self, result: str) -> int | None:
        """The process id a reader wrote beside its answer when it began (a dispatcher that died before it recorded the id did not see it)."""
        try:
            with open(result + '.pid') as handle:
                return int(handle.read().strip())
        except (OSError, ValueError):
            return None

    def reader_alive(self, pid) -> bool:
        process = self.readers.get(pid)
        if process is not None:
            return process.poll() is None
        try:
            os.kill(int(pid), 0)
        except (OSError, TypeError, ValueError):
            return False
        return True

    def pick_up_read(self, view: View) -> None:
        path = view.facts['read_result']
        data = load_json(path) if os.path.isfile(path) else None
        if data is None:
            pid = view.facts.get('read_pid') or self.reader_pid_written(path)
            if pid is None:   # recorded, and the process has not written its pid: it never started, or it is only starting
                try:
                    age = time.time() - os.stat(path + '.log').st_mtime
                except OSError:
                    self.say(f'{view.id}: the reading {os.path.basename(path)} was recorded and never started; starting it')
                    self.launch_reader(view, path)
                    return
                if age < READER_START_SECONDS:
                    return
            elif self.reader_alive(pid):
                if not view.facts.get('read_pid'):
                    self.event(view, None, f'the readers are reading in the process {pid} (started by an earlier dispatcher)', {'read_pid': pid})
                return
            if os.path.isfile(path):   # written between the two looks
                data = load_json(path)
            if data is None:
                data = {'error': 'the reading process ended without a result (its output: ' + os.path.basename(path) + '.log)'}
        self.finish_read(view, data)

    def finish_read(self, view: View, data: dict) -> None:
        rounds = view.facts.get('read_rounds', 0)
        outcome_facts = data.get('facts') or {}
        note = data.get('error')
        clear = {'read_result': None, 'read_pid': None}
        if data.get('not_proven'):   # the reader refused to start (the record went stale after the queue's look): not a round, not a failure
            self.event(view, None, 'the readers were not started: ' + facts_text(note or '', 300) + '; the queue tries again when the boundary is proven', clear)
            return
        for label, text in (outcome_facts.get('answers') or {}).items():
            lines = [line for line in text.strip().splitlines() if line.strip()]
            if lines and RETURN_LINE.match(lines[-1]):
                self.event(view, 'returned', 'a reader returned the task: ' + facts_text(text.strip(), 3000),
                           dict(clear, reader=label, returned_by='reader', reader_answer=readgate.cut(text.strip()),
                                read_summary=outcome_facts.get('summary')), expect=('reading',))
                return
        rounds += 1
        answers = outcome_facts.get('answers') or {}
        seen = dict(read_readers=readgate.stats_of(answers) or None, read_faults=None)   # by kind, kept whatever the gate says
        gate = self.settings['read_gate']
        if note is None and data.get('code') == 0:
            done = dict(clear, read_rounds=rounds, read_summary=outcome_facts.get('summary'), read_lines=(data.get('lines') or [])[:8],
                        read_done=True, **seen)
            stop = readgate.decide(answers, gate, outcome_facts.get('summary'))
            if stop:
                self.hold_for_faults(view, stop, done, 'the readers read the task')
                return
            self.event(view, None, 'the readers read the task: ' + facts_text(outcome_facts.get('summary', ''), 200), done)
        elif rounds < READ_ROUNDS:
            self.event(view, None, 'the readers did not all answer; one more round: ' + facts_text(note or '\n'.join(data.get('lines') or []), 300),
                       dict(clear, read_rounds=rounds))
        else:
            done = dict(clear, read_rounds=rounds, read_lines=(data.get('lines') or [note])[:8], read_done=True, **seen)
            failed = facts_text(note or '; '.join(data.get('lines') or []), 300) or 'a reader gave no answer'
            stop = readgate.decide(answers, gate, outcome_facts.get('summary'), failed=failed)
            if stop:
                self.hold_for_faults(view, stop, done, 'the readers did not answer in two rounds')
                return
            self.event(view, None, 'the readers did not answer in two rounds; reading gates nothing, on to sealing', done)

    def hold_for_faults(self, view: View, stop: dict, facts: dict, what: str) -> None:
        """`read_gate` stops the task: it is `held` with the reason `read_faults` (it stands in the stage `read`, takes no reading place) and
        the ask `<task>:read-faults` says what to do. `queue return` or `queue rule --accept-reading` ends the wait."""
        who = ', '.join(f'{label} {item["count"]}' for label, item in stop['readers'].items())
        self.event(view, 'held', f'{what}; `[queue] read_gate = "{stop["gate"]}"` holds the task for a decision (faults found: {who}); see the ask '
                                 f'{view.id}:read-faults', dict(facts, was='reading', reason_kind='read_faults', read_faults=stop), expect=('reading',))

    # ---- the order: a task is sealed only on a base that has what it builds on
    def finished_for_order(self, other: View) -> bool:
        """True when the other task no longer needs to be in the base of this one's hidden tests: merged (done), or ended without a
        result, or, when the queue does not merge, verified (its branch is the result; the base then lacks it)."""
        if other.state in ('done', 'cancelled', 'returned'):
            return True
        return other.state == 'verified' and not self.merging_on()

    def predecessor_edges(self, view: View) -> list[tuple[str | None, str]]:
        """The reasons a task whose `depends_on` names a task that is not done (or verified, while the queue does not merge) is not read yet."""
        found: list[tuple[str | None, str]] = []
        try:
            deps = view.task.depends_on
        except (taskstages.StageError, tasks.TaskError, OSError):
            return found
        for dep in deps:
            other = self.views.get(dep)
            if other is None:
                found.append((None, f'it depends on {dep}, which is not in the queue'))
            elif not self.satisfied(other):
                found.append((dep, f'it depends on {dep}, which is {other.state}; it is not read until {dep} is {"done" if self.merging_on() else "done or verified"}, '
                                   'or until a new revision of it without that dependency is submitted'))
        return found

    def seal_edges(self, view: View) -> list[tuple[str | None, str]]:
        found: list[tuple[str | None, str]] = []
        task = view.task
        for dep in task.depends_on:
            other = self.views.get(dep)
            if other is None:
                found.append((None, f'it depends on {dep}, which is not in the queue'))
            elif not self.satisfied(other):   # a dependency is met by a result in the base (or its branch), never by a task that ended without one
                found.append((dep, f'it depends on {dep}, which is {other.state}; its hidden tests are written on the tip of {self.settings["main_branch"]} '
                                   f'and must see {dep}, so it waits until {dep} is {"done" if self.merging_on() else "done or verified"}'
                                   + ('' if self.merging_on() else ' (the queue does not merge: `queue done` or the merge by hand first)')
                                   + f', or until a new revision of it without that dependency is submitted'))
        if self.side_by_side():
            return found
        for other in self.ordered():
            if other.id == view.id or other.first_t >= view.first_t:
                continue
            met = tasks.scopes_meet(tasks.own_scope(task, self.cfg.tasks), tasks.own_scope(other.task, self.cfg.tasks))
            if not self.finished_for_order(other) and met and not self.depends_on_view(other, view.id):
                found.append((other.id, f'the earlier task {other.id} ({other.state}) has a write scope that overlaps its own; its hidden tests wait until '
                                        f'{other.id} is {"merged" if self.merging_on() else "verified or merged"} (`{met[0]}` and `{met[1]}` may touch the same files)'))
        return found

    def seal_blockers(self, view: View) -> list[str]:
        """Why a task that is read does not go on to sealing yet (empty: it goes)."""
        return [sentence for _, sentence in self.seal_edges(view)]

    def waiting_knots(self) -> list[list[tuple[str, str]]]:
        """Cycles of waiting: each is a list of (task id, the sentences by which it waits for the others of the cycle). The nodes are the tasks
        that only wait (`blocked` or `ready`, not held, not in work); an edge is a reason that names another such task. A task waits for all
        its reasons, so any cycle among them can never be left. [] when there is none."""
        nodes = {view.id: view for view in self.ordered() if view.state in ('blocked', 'ready')}
        edges: dict[str, list[tuple[str, str]]] = {}
        for name, view in nodes.items():
            try:
                raw = self.ready_edges(view) if view.state == 'ready' else ([] if taskstages.key_exists(view.key) and self.seal_of(view) == 'full' else self.seal_edges(view))
            except (taskstages.StageError, tasks.TaskError, OSError):
                raw = []
            edges[name] = [(target, sentence) for target, sentence in raw if target in nodes and target != name]
        index, low, stack, on, counter, found = {}, {}, [], set(), [0], []

        def visit(name: str) -> None:
            index[name] = low[name] = counter[0]
            counter[0] += 1
            stack.append(name)
            on.add(name)
            for target, _ in edges[name]:
                if target not in index:
                    visit(target)
                    low[name] = min(low[name], low[target])
                elif target in on:
                    low[name] = min(low[name], index[target])
            if low[name] == index[name]:
                members = []
                while True:
                    top = stack.pop()
                    on.discard(top)
                    members.append(top)
                    if top == name:
                        break
                if len(members) > 1:
                    found.append(sorted(members))
        for name in nodes:
            if name not in index:
                visit(name)
        knots = []
        for members in sorted(found):
            knots.append([(name, [sentence for target, sentence in edges[name] if target in members]) for name in members])
        return knots

    def gated(self, view: View) -> bool:
        """A task that is read (or need not be) and is not sealing yet: it goes to `sealing` when nothing holds it, else it is `blocked`."""
        if view.state == 'submitted':
            return not self.reading_on()
        if view.state == 'blocked':
            return True
        return view.state == 'reading' and bool(view.facts.get('read_done'))

    def gate_reasons(self, view: View) -> list[str]:
        """Why a task that is read does not seal now: the order rule, no free sealing place, the pause (empty: it goes on to sealing).
        A set a person sealed by hand has its own base and an experiment's seeds need no seal run: they wait for nothing."""
        if self.paused():
            return ['the queue is paused']
        if self.type_hold(view):
            return [self.type_hold(view)]
        held = self.isolation_reasons(view)
        if held:
            return held
        if taskstages.key_exists(view.key) and self.seal_of(view) == 'full':
            return []
        found = self.seal_blockers(view)
        if not found and view.task.type != 'experiment' and self.seal_of(view) == 'full' and self.sealing_active() >= self.settings['max_sealing']:
            sealing = self.sealing_active()
            found.append(f'all {self.settings["max_sealing"]} sealing places are taken ({sealing} task{" is" if sealing == 1 else "s are"} sealing)')
        return found

    def work_gate(self) -> None:
        for view in self.ordered():
            current = self.views[view.id]
            if not self.gated(current) or (current.state == 'submitted' and (self.paused() or self.type_hold(current))):
                continue   # a paused queue, or a held type, leaves a task that was not touched where it is
            reasons = self.gate_reasons(current)
            if not reasons and current.state == 'submitted' and not self.card_passes(current):
                continue   # reading is off: this is the first start for the task, and its card was found at fault
            if not reasons and self.seal_of(current) == 'off':   # no sealed tests: no seal run, no sealing state
                self.event(current, 'ready', 'no sealed tests (`seal: off`): ' + ('on to the run' if current.state == 'blocked' else
                           ('read; on to the run' if current.state == 'reading' else 'reading is off: on to the run')),
                           {'type': current.task.type, 'title': current.task.title, 'seal': 'off'}, expect=(current.state,))
            elif not reasons:
                self.event(current, 'sealing', 'on to sealing' if current.state == 'blocked' else
                           ('read; on to sealing' if current.state == 'reading' else 'reading is off: on to sealing'), expect=(current.state,))
            elif current.state != 'blocked':
                self.event(current, 'blocked', ('read; it waits: ' if current.state == 'reading' else 'it waits: ') + facts_text(reasons[0], 300),
                           {'blocked_by': reasons}, expect=(current.state,))

    # ---- sealing (several seal runs at once)
    def seal_run_exists(self, view: View) -> bool:
        return os.path.isdir(os.path.join(self.runs, taskstages.run_names(view.task, view.facts.get('seal_attempt', 1), 'seal')[0]))

    def seal_running(self, view: View) -> bool:
        folder = os.path.join(self.runs, taskstages.run_names(view.task, view.facts.get('seal_attempt', 1), 'seal')[0])
        return os.path.isdir(folder) and status.run_state(folder)['state'] == 'running'

    def sealing_active(self) -> int:
        """Tasks in the state `sealing` that hold a sealing place: each has a seal run going, is starting one, or waits for the baseline it
        needs first. An experiment is not counted: it needs no seal run, and `max_sealing` does not apply to it. (A task sealed again after a
        stale merge enters `sealing` without the gate and is counted.)"""
        return sum(1 for view in self.views.values() if view.state == 'sealing' and view.facts.get('type') != 'experiment')

    def work_sealing(self) -> None:
        self.harvest_baseline()
        for view in self.each('sealing'):
            if self.views[view.id].state != 'sealing':
                continue
            if view.facts.get('baseline_fault') and not self.paused():
                view = self.event(view, None, 'the queue goes on; sealing is tried again (the baseline is checked again)',
                                  {'baseline_fault': None}) or view
            seal_folder = os.path.join(self.runs, taskstages.run_names(view.task, view.facts.get('seal_attempt', 1), 'seal')[0])
            if self.isolation_reasons(view) and not os.path.isdir(seal_folder):   # no new worker while the boundary is not proven
                continue
            if self.type_hold(view) and not os.path.isdir(seal_folder):   # a held type starts no seal run; a run that is there is finished as ever
                continue
            try:
                self.seal_task(view, False)
            except taskstages.NotProven as error:   # refused before anything started: nothing failed, nothing is counted
                self.say(f'{view.id}: sealing was not started: {facts_text(error, 300)}')
            except (taskstages.StageError, tasks.TaskError) as error:
                self.say(f'{view.id}: {facts_text(error, 300)}')
                failures = view.facts.get('seal_failures', 0) + 1
                if failures >= SEAL_TRIES:
                    self.event(view, 'returned', 'sealing did not work twice: ' + facts_text(error, 600), {'seal_failures': failures},
                               expect=('sealing',))
                else:
                    self.event(view, None, 'sealing could not start: ' + facts_text(error, 400), {'seal_failures': failures})

    def baseline_fault(self, view: View, lines: list[str]) -> None:
        """The commands of the project do not pass on the base: the fault is the project's, not the task's. The task keeps its state, the queue
        pauses itself (as `pause` does) and one ask carries the sentence; `unpause` tries again."""
        sentence = '\n'.join(lines)
        if not self.paused():
            os.makedirs(queue_folder(), exist_ok=True)
            at, _ = now()
            with open(os.path.join(queue_folder(), 'pause.json'), 'w') as handle:
                json.dump({'by': 'dispatcher', 'at': at, 'drain': False, 'why': 'baseline fault'}, handle)
        self.event(view, None, 'baseline fault: ' + facts_text(' | '.join(lines[:3]), 400) + '; the queue is paused',
                   {'baseline_fault': sentence})
        self.say(f'{view.id}: baseline fault; the queue is paused. ' + facts_text(lines[0], 300))

    def seal_task(self, view: View, at_limit: bool) -> bool:
        """One step of sealing one task; True when a seal run of this task is going on. `at_limit`: `max_sealing` runs go already."""
        task = view.task
        resealing = bool(view.facts.get('reseal'))   # a task whose merge did not pass: its set is sealed again on the tip (`work_stale`)
        seal_attempt = view.facts.get('seal_attempt', 1)
        name, _ = taskstages.run_names(task, seal_attempt, 'seal')
        folder = os.path.join(self.runs, name)
        facts = {'sealed_key': view.key, 'type': task.type, 'title': task.title}
        if resealing:
            facts['reseal'] = None
        if view.facts.get('baseline_wait'):
            facts['baseline_wait'] = None
        if taskstages.key_exists(view.key) and (not resealing or self.resealed(view, folder)):
            self.event(view, 'ready', 'the sealed set exists' if not resealing else 'the sealed set was made again on the tip', facts,
                       expect=('sealing',))
            return False
        if os.path.isdir(folder):
            if status.run_state(folder)['state'] == 'running':
                return True
            cost = run_cost(self.root, self.runs, name)
            try:
                outcome = taskstages.finish(name)
            except taskstages.StageError as error:
                outcome = taskstages.Outcome(1, error.lines)
            if outcome.code == 0:
                self.event(view, 'ready', 'sealed', dict(facts, seal_cost_usd=cost, seal_run=name), expect=('sealing',))
                return False
            failures = view.facts.get('seal_failures', 0) + 1
            why = 'the seal run ended without sealing: ' + facts_text(' | '.join(reason_lines(outcome.lines, name)), 500)
            if failures >= SEAL_TRIES:
                self.event(view, 'returned', why, {'seal_failures': failures, 'seal_cost_usd': cost}, expect=('sealing',))
                return False
            self.event(view, None, why + '; once more', {'seal_failures': failures, 'seal_cost_usd': cost})
            return False
        trace = self.starting_trace(name)   # an engine started by a dispatcher that died before it wrote the start down
        if trace == 'starting':
            return True
        if trace == 'lost':
            raise taskstages.StageError(self.lost_start(name))
        if self.paused():
            return False
        if task.type == 'experiment':
            base = self.seal_base(view)   # the seeds do not depend on the code, but the baseline of their base is still known first
            if base is None:
                self.wait_for_baseline(view)
                return False
            outcome = taskstages.seal(view.path, base=base, baseline_known=True, extra_scope=view.allowed_paths())
            if outcome.code:
                raise taskstages.StageError(outcome.lines or ['sealing the experiment failed'])
            self.event(view, 'ready', 'the seeds are sealed', facts, expect=('sealing',))
            return False
        if at_limit:
            return False
        captured: list = []
        base = None
        intent = view.facts.get('seal_intent')
        if isinstance(intent, dict) and intent.get('run') == name:
            if self.baseline_known(intent['base']):
                base = intent['base']   # written by a dispatcher that did not get to start it, or to write that it did
            else:   # its record of the baseline is gone (the commands changed, or the intent is from before the checks ran in a thread)
                view = self.event(view, None, f'sealing: the baseline of {intent["base"][:10]} is not recorded any more, so the intent to start the run '
                                              f'{name} on it is dropped and a base is chosen again', {'seal_intent': None}, expect=('sealing',))
                if view is None:
                    return False
        if base is None:
            base = self.seal_base(view)
            if base is None:
                self.wait_for_baseline(view)
                return False
            if self.event(view, None, f'sealing: the run {name} is about to start {self.base_phrase(base)}',
                          {'seal_intent': {'run': name, 'base': base}, 'baseline_wait': None}, expect=('sealing',)) is None:
                return False
            killpoint.point('seal:after-record')
        outcome = taskstages.seal(view.path, base=base, detach=True, env=self.run_env(), capture=captured, replace=resealing,
                                  seal_attempt=seal_attempt, baseline_known=True)
        if outcome.code and (os.path.isdir(folder) or self.starting_trace(name) == 'starting'):
            return True   # another start of the same run won, or the launcher died after it started the engine: the run is there
        if outcome.code:
            raise taskstages.StageError(outcome.lines or ['the seal run did not start'])
        killpoint.point('seal:after-start')
        self.event(view, None, f'sealing: the run {name} started {self.base_phrase(base)}',
                   {'seal_run': name, 'seal_base': base, 'baseline_wait': None})
        return True

    # ---- the baseline: checked in a thread, never in the loop
    def baseline_known(self, commit: str) -> bool:
        from pangoloop import taskbaseline
        return taskbaseline.known(self.root, self.cfg, commit)

    def base_phrase(self, base: str) -> str:
        """How an event names the base of a seal: the tip, or a commit whose baseline is known while the tip has moved on."""
        branch = self.settings['main_branch']
        tip = self.tip()
        if base == tip:
            return f'on the tip {base[:10]} of {branch}'
        return f'on the commit {base[:10]} of {branch} (its baseline is known; the tip is now {tip[:10]})'

    def baseline_wait_sentence(self, commit: str) -> str:
        return (f'sealing waits for the baseline of the tip {commit[:10]} of {self.settings["main_branch"]}: the project\'s commands run on a '
                'copy of it, which can take minutes; the dispatcher goes on with other work meanwhile')

    def sealing_entered(self, view: View) -> float:
        """When the task was last put into `sealing` (`View.entered` keeps the first time only, and a task sealed again enters it twice)."""
        for item in reversed(view.events):
            if item.get('state') == 'sealing':
                return item['t']
        return view.state_since()

    def is_ancestor(self, commit: str, tip: str) -> bool:
        return git(self.root, 'merge-base', '--is-ancestor', commit, tip).returncode == 0

    def seal_base(self, view: View) -> str | None:
        """The commit a task in `sealing` may be sealed on now, or None (it waits for a baseline). The tip when its baseline is known. Else the
        commit of a check that passed and STARTED at or after the task entered `sealing` (so it holds everything merged before that) and is
        an ancestor of the tip: one check serves every task that waited when it started, and a tip that keeps moving starves nobody."""
        tip = self.tip()
        if self.baseline_known(tip):
            return tip
        entered = self.sealing_entered(view)
        for item in reversed(self.baselines_passed):
            if item['started'] < entered:
                break   # the checks are in the order they started: the older ones are older still
            if self.is_ancestor(item['commit'], tip) and self.baseline_known(item['commit']):
                return item['commit']
        return None

    def wait_for_baseline(self, view: View) -> None:
        """The task has no base yet: ONE event says so (the fact `baseline_wait`; a dispatcher that is restarted finds it and writes nothing
        more), and a check of the tip starts in a thread when none is going."""
        tip = self.tip()
        if not view.facts.get('baseline_wait'):
            self.event(view, None, self.baseline_wait_sentence(tip), {'baseline_wait': {'commit': tip, 'at': iso(time.time())}}, expect=('sealing',))
        if self.baseline_job is None:
            self.start_baseline(tip)

    def baseline_busy(self) -> bool:
        return self.baseline_job is not None and self.baseline_job['thread'].is_alive()

    def baseline_job_file(self) -> str:
        return os.path.join(queue_folder(), 'baseline-job.json')

    def start_baseline(self, commit: str) -> None:
        """The check of the project's commands on a copy of `commit`, in a thread (as a merge is): the loop goes on. `queue status` reads the
        small file written here, trusting it only while its process is the running dispatcher."""
        job = {'commit': commit, 'started': time.time(), 'outcome': None, 'cancel': threading.Event()}
        thread = threading.Thread(target=self.baseline_check, args=(job, self.cfg), name='baseline-' + commit[:10], daemon=True)
        job['thread'] = thread
        self.baseline_job = job
        try:
            temp = self.baseline_job_file() + '.tmp'
            with open(temp, 'w') as handle:
                json.dump({'commit': commit, 'since': iso(job['started']), 'pid': os.getpid()}, handle)
            os.replace(temp, self.baseline_job_file())
        except OSError:
            pass   # the status then does not say that a check is going on; nothing else depends on the file
        thread.start()
        self.say(f'baseline: the commands of the project run on a copy of {commit[:10]} in a thread; the dispatcher goes on with other work')

    def baseline_check(self, job: dict, cfg) -> None:
        """The thread: the check, and what came of it in `job['outcome']` (True and no lines, or False and the sentences of the fault)."""
        from pangoloop import taskbaseline
        try:
            taskbaseline.run_baseline(self.root, cfg, job['commit'], cancel=job['cancel'])
            job['outcome'] = (True, [])
        except taskbaseline.Cancelled:
            job['outcome'] = None   # the dispatcher is stopping: no answer, no record
        except taskstages.StageError as fault:
            lines = [str(line) for line in (getattr(fault, 'lines', None) or [str(fault)])]
            job['outcome'] = (False, lines if lines and lines[0].startswith('baseline fault') else ['baseline fault: the check could not be made: ' + lines[0]] + lines[1:])
        except Exception as error:   # noqa: BLE001 (a check that cannot be made is the project's fault to look at, not the task's)
            job['outcome'] = (False, [f'baseline fault: the check could not be made: {type(error).__name__}: {facts_text(error, 300)}'])

    def cancel_baseline(self) -> None:
        """The dispatcher is stopping: the check is of no use to a process that ends, so its command (the whole process group) is ended, its
        copy and slot are given back, no record is written and the small file is removed. The task keeps `baseline_wait`; the next dispatcher
        checks again."""
        job = self.baseline_job
        if job is None:
            return
        job['cancel'].set()
        job['thread'].join(30)
        self.baseline_job = None
        try:
            os.remove(self.baseline_job_file())
        except OSError:
            pass

    def harvest_baseline(self) -> None:
        """Takes the result of a check that has ended. A pass is remembered (a task may seal on its commit); a fault is handled as it always
        was: the queue pauses itself and one ask carries the sentence on the first task that waits; `unpause` tries again."""
        job = self.baseline_job
        if job is None or job['thread'].is_alive():
            return
        self.baseline_job = None
        try:
            os.remove(self.baseline_job_file())
        except OSError:
            pass
        if job['cancel'].is_set():
            return
        passed, lines = job['outcome'] or (False, ['baseline fault: the check ended without an answer'])
        if passed:
            self.baselines_passed.append({'commit': job['commit'], 'started': job['started']})
            del self.baselines_passed[:-20]
            self.say(f'baseline: the commands passed on {job["commit"][:10]}')
            return
        waiting = [view for view in self.each('sealing') if view.facts.get('baseline_wait') and not view.facts.get('baseline_fault')]
        if waiting:
            self.baseline_fault(waiting[0], lines)
        else:
            self.say(f'baseline: the check of {job["commit"][:10]} failed, and no task waits for it now: ' + facts_text(lines[0], 300))

    def resealed(self, view: View, folder: str) -> bool:
        """True when the set in the store is the one the seal run of this sealing again made (a dispatcher that died after the set was put and
        before the event was written): no seal run folder is left and the set's base is the base this sealing started on."""
        intent = view.facts.get('seal_intent')
        base = view.facts.get('seal_base') or (intent.get('base') if isinstance(intent, dict) else None)
        if os.path.isdir(folder) or not base:
            return False
        return taskstages.manifest_notes(view.key).get('base') == base

    # ---- starting a run
    def work_ready(self) -> None:
        for view in self.each('ready'):
            if self.views[view.id].state == 'ready':
                self.guarded(view, self.try_start)

    def try_start(self, view: View) -> None:
        task = view.task
        attempt = view.facts.get('attempt', 0) + 1
        name, branch = taskstages.run_names(task, attempt, 'run')
        folder = os.path.join(self.runs, name)
        if os.path.isdir(folder):   # a run the last dispatcher started and did not write down
            labels = taskstages.run_labels(folder)
            if labels.get('task') == task.id and str(labels.get('revision')) == str(task.revision):
                intent = view.facts.get('run_intent')
                intent = intent if isinstance(intent, dict) and intent.get('run') == name else {}
                self.event(view, 'running', f'the run {name} was started before; the dispatcher picks it up',
                           {'run': name, 'attempt': attempt, 'resumes': 0, 'recheck': None, 'branch': branch, 'base': intent.get('base'),
                            'max_cost_usd': intent.get('max_cost_usd'), 'run_seconds': intent.get('run_seconds'), 'type': task.type,
                            'title': task.title}, expect=('ready',))
                return
            raise taskstages.StageError(f'the run folder {folder} exists and is not a run of this task')
        trace = self.starting_trace(name)   # an engine a dispatcher started and died before the engine made its folder
        if trace == 'starting':
            self.say(f'{view.id}: the engine of the run {name} is starting (an earlier dispatcher started it); waiting for its folder')
            return
        if trace == 'lost':
            self.event(view, 'failed', 'the run did not start: ' + self.lost_start(name), {'verdict': 'not started'}, expect=('ready',))
            return
        if self.blockers(view):
            return
        live = self.live_runs(task.id)
        if live:
            self.say(f'{view.id}: a live run of this task exists ({", ".join(live)}); not starting another')
            return
        intent = view.facts.get('run_intent')
        intent = intent if isinstance(intent, dict) and intent.get('run') == name else None   # an earlier dispatcher decided; it did not start it
        base = intent['base'] if intent else self.tip()
        budget = task.budget_usd if task.budget_usd is not None else self.settings['default_budget_usd']
        spent = view.facts.get('seal_cost_usd')
        if budget is not None and spent:
            left = round(budget - spent, 6)
            if left <= 0:
                self.event(view, 'failed', f'the budget of {budget} dollars was used up by sealing ({spent}); raise `budget_usd` and '
                           'submit a higher revision', {'verdict': 'budget'}, expect=('ready',))
                return
            budget = left
        minutes = task.limit_minutes if task.limit_minutes is not None else self.settings['default_limit_minutes']
        seconds = minutes * 60 if minutes is not None else None
        if intent:
            budget, seconds = intent.get('max_cost_usd'), intent.get('run_seconds')
        else:   # what the run will be is written down before it is started, under the name it will have
            killpoint.point('run:before-record')
            if self.event(view, None, f'the run {name} is about to start on the base {base[:10]}',
                          {'run_intent': {'run': name, 'attempt': attempt, 'base': base, 'branch': branch, 'max_cost_usd': budget,
                                          'run_seconds': seconds}}, expect=('ready',)) is None:
                return
            killpoint.point('run:after-record')
        captured: list = []
        number, earlier = self.slot_leftovers() if self.cfg.leftovers == 'report' else (None, [])
        outcome = taskstages.run_task(view.path, base, attempt, True, budget, seconds, self.run_env(), captured, extra_scope=view.allowed_paths())
        killpoint.point('run:after-start')
        if outcome.code and (os.path.isdir(folder) or self.starting_trace(name) == 'starting'):
            self.say(f'{view.id}: the start of the run {name} reported "{facts_text(" | ".join(outcome.lines), 200)}", and an engine for it is there: '
                     'the dispatcher picks it up')   # another start of the same run won, or the launcher died after it started the engine
            return
        if outcome.code:
            self.event(view, 'failed', 'the run did not start: ' + facts_text(' | '.join(outcome.lines) or f'exit {outcome.code}', 600),
                       {'verdict': 'not started'}, expect=('ready',))
            return
        about = ''
        if earlier:
            from pangoloop import leftovers
            about = f'; {len(earlier)} process{"es" if len(earlier) != 1 else ""} of an earlier run still work in this tree: ' + ', '.join(
                f'{item["pid"]} {item["command"]}' for item in earlier) + f' (`[limits] leftovers = "report"` starts the task anyway; `{self.slot_cleanup_command(number)}` ends them)'
        self.event(view, 'running', f'the run {name} started on the base {base[:10]}' + about,
                   {'run': name, 'attempt': attempt, 'base': base, 'branch': branch, 'resumes': 0, 'max_cost_usd': budget,
                    'run_seconds': seconds, 'recheck': None, 'type': task.type, 'title': task.title}, expect=('ready',))
        killpoint.point('run:after-running')

    # ---- watching runs
    def work_running(self) -> None:
        for view in self.each('running'):
            self.guarded(view, self.watch)

    def work_waiting(self) -> None:
        for view in self.each('waiting'):
            folder = os.path.join(self.runs, view.facts.get('run') or '')
            if os.path.isdir(folder) and not status.engine_alive(folder) and not requests.open_requests(folder):
                self.guarded(view, lambda item: self.resume_task(item, 'the request was answered; the run goes on', ('waiting',)))

    def watch(self, view: View) -> None:
        name = view.facts.get('run')
        folder = os.path.join(self.runs, name or '')
        if not name or not os.path.isdir(folder):
            if time.time() - view.state_since() > 120 and view.facts.get('recheck'):
                self.event(view, 'failed', f'the final-check run {name} never appeared after `rule --drop-test` (the test is dropped already); '
                                           'judge it again: `rule --retry`, or `rule --drop-test` for another file',
                           {'recheck': None, 'failed_run': view.facts.get('recheck_of')}, expect=('running',))
            elif time.time() - view.state_since() > 120:
                self.event(view, 'ready', f'the run folder {name} is not there; the task goes back to ready', {'recheck': None},
                           expect=('running',))
            return
        facts = status.run_state(folder)
        if facts['state'] == 'running':
            return
        result = facts['result']
        if result is None:
            if view.facts.get('resumes', 0) < 1:
                self.resume_task(view, f'the run {name} is gone without a result; resumed once', ('running',), gone=True)
            else:
                self.event(view, 'failed', f'the run {name} is gone without a result, and resuming it once did not help',
                           {'verdict': 'gone'}, expect=('running',))
            return
        self.say_leftovers(view, name, result)
        verdict = result.get('verdict')
        if verdict == 'verified':
            self.run_verified(view, name)
        elif verdict == 'no_answer_from_human' and requests.open_requests(folder):
            asked = requests.open_requests(folder)[0]
            self.event(view, 'waiting', f'the run {name} stopped: nobody answered its request {asked["id"]} in time',
                       {'request': asked['id']}, expect=('running',))
        else:
            self.run_failed(view, name, folder)

    def say_leftovers(self, view: View, name: str, result: dict) -> None:
        """The processes a worker left in the run's trees (the engine put them in the result, `leftovers`): one event with the sentence and the
        fact `leftovers`, once for each run. A run that has none, or has no such key (an older engine), writes nothing."""
        found = result.get('leftovers') or []
        if not found or view.facts.get('leftovers_run') == name:
            return
        from pangoloop import leftovers
        self.event(view, None, leftovers.sentence(found) + f'; end them with `pangoloop cleanup {name} --leftovers`',
                   {'leftovers': found, 'leftovers_run': name})

    def run_verified(self, view: View, name: str) -> None:
        cost = run_cost(self.root, self.runs, name)
        try:
            outcome = taskstages.finish(name)
        except taskstages.StageError as error:
            outcome = taskstages.Outcome(1, error.lines)
        facts = {'run_cost_usd': cost}
        if view.facts.get('recheck'):
            original = os.path.join(self.runs, view.facts.get('recheck_of') or '')
            if os.path.isdir(original):
                facts['result_branch'] = make_task_branch(self.root, view, view.facts.get('result_commit')) if view.facts.get('result_commit') else None
                lifecycle.cleanup(original, workspace=True)
            log = list(view.facts.get('rechecked') or [])
            mine = next((entry for entry in log if entry.get('run') == name), None)
            if mine is not None:   # `rule --recheck`: no test was dropped, the same result passed the same checks
                log = [dict(entry, result='passed') if entry is mine else entry for entry in log]
                self.event(view, *self.verified_or_held(view, f'the final checks were run again on the same result by {mine["by"]}: {mine["reason"]}; '
                                                              f'they passed (the first run had failed: {mine.get("first_failure_line")})',
                                                       dict(facts, recheck=None, rechecked=log, verified_by_run=name)), expect=('running',))
                return
            self.event(view, *self.verified_or_held(view, f'the final checks passed again on the same result ({name}), without the dropped test; the first run {view.facts.get("recheck_of")} ended not verified',
                                                   dict(facts, recheck=None, verified_by_run=name)), expect=('running',))
            return
        found = outcome.facts or {}
        if view.facts.get('type') == 'experiment' and not found.get('outcome'):
            self.event(view, 'failed', 'the run is verified but the final measurement printed no `PANGOLOOP-OUTCOME: met|missed` line',
                       dict(facts, verdict='no outcome'), expect=('running',))
            return
        facts.update(result_commit=found.get('commit'), result_branch=found.get('branch'), outcome=found.get('outcome'),
                     hidden_seen=found.get('hidden_seen'), measured=found.get('measured'), acceptance=found.get('acceptance'), verified_by_run=name)
        if found.get('hidden_seen') == 'yes' and not view.facts.get('seen_accepted'):
            # a worker used the hidden tests: the pass proves less, and a person judges it before the result merges (the branch stays)
            sentence = taskstages.hidden_seen_sentence(name, found.get('hidden_seen_text', ''), found.get('outcome') if view.facts.get('type') == 'experiment' else None)
            self.event(view, 'failed', sentence, dict(facts, reason_kind='hidden_seen', hidden_seen_nodes=found.get('hidden_seen_nodes'),
                                                      hidden_seen_text=found.get('hidden_seen_text'), failed_run=name), expect=('running',))
            return
        word = f'verified: branch {found.get("branch")}' if found.get('commit') else 'verified: the run changed nothing, so it made no commit'
        if found.get('outcome'):
            word += f'; outcome {found["outcome"]}'
        self.event(view, *self.verified_or_held(view, word, facts), expect=('running',))

    def verified_or_held(self, view: View, why: str, facts: dict) -> tuple:
        """(state, why, facts) of the event that ends a verified run: `held` instead of `verified` when the person said `hold` while it ran."""
        if view.facts.get('hold_at_end'):
            reason = view.facts.get('hold_reason')
            return ('held', why + '; held as asked while it ran' + (f': {reason}' if reason else ''),
                    dict(facts, was='verified', hold_at_end=None, **({'reason': reason} if reason else {})))
        return 'verified', why, facts

    def run_failed(self, view: View, name: str, folder: str) -> None:
        cost = run_cost(self.root, self.runs, name)
        text, facts = failure_facts(folder)
        said = None
        try:
            said = taskstages.finish(name)
        except taskstages.StageError:
            pass
        facts.update(run_cost_usd=cost, failed_run=name)
        log = list(view.facts.get('rechecked') or [])
        mine = next((entry for entry in log if entry.get('run') == name), None) if view.facts.get('recheck') else None
        found = script_failure(folder) if mine is not None else None
        if mine is not None:   # a `rule --recheck` run that failed again: the same ask, with the number of the run; both outputs stay in the folders
            number = 1 + len([entry for entry in log if entry.get('attempt') == mine.get('attempt')])
            text = (f'the final checks failed again on the same result (run {number} of {RECHECK_LIMIT + 1}): '
                    + ('the output is in the run folder ' + name if found else 'the final node did not say which check failed'))
            log = [dict(entry, result='failed', last_failure=(found or {}).get('handoff', '')[-300:]) if entry is mine else entry for entry in log]
            facts['rechecked'] = log
            self.event(view, 'failed', text, dict(facts, recheckable=self.recheckable(view, name, folder, log)), expect=('running',))
            return
        seen = said is not None and (said.facts or {}).get('hidden_seen') == 'yes'
        facts['recheckable'] = not seen and self.recheckable(view, name, folder, log)   # a run whose workers used the hidden tests has its own ask (`--accept`)
        if seen:   # the same sentence, and the ask offers the same choices
            facts.update(hidden_seen='yes', hidden_seen_nodes=said.facts.get('hidden_seen_nodes'), hidden_seen_text=said.facts.get('hidden_seen_text'))
            text += (f'; hidden_seen=yes ({said.facts.get("hidden_seen_text", "")}): a worker used the hidden tests, so a later pass proves '
                     'less than a pass without that use')
        self.event(view, 'failed', f'{name}: {text}', facts, expect=('running',))

    def recheckable(self, view: View, name: str, folder: str, log: list) -> bool:
        """Whether `rule --recheck` would be accepted for this failed run: it qualifies (`recheck_refusal`) and the attempt has a recheck left."""
        used = len([entry for entry in log if entry.get('attempt') == view.facts.get('attempt', 1)])
        return used < RECHECK_LIMIT and view.facts.get('type') == 'code' and recheck_refusal(view.id, name, folder)[0] is None

    def resume_task(self, view: View, why: str, expect: tuple, gone: bool = False) -> None:
        name = view.facts.get('run')
        ok, text = self.resume_detached(name, task_type=view.facts.get('type'))
        if not ok:
            self.event(view, 'failed', f'the run {name} could not be resumed: {text}', {'verdict': 'resume failed'}, expect=expect)
            return
        self.event(view, 'running', why, {'resumes': view.facts.get('resumes', 0) + (1 if gone else 0)}, expect=expect)

    def node_limit_of(self, task_type: str | None) -> tuple[int, str]:
        """(seconds, the setting it came from) of the node time limit of a run made for a task of this type: `[limits.by_type]`, else `[limits]`."""
        if task_type in self.cfg.limits_by_type:
            return self.cfg.limits_by_type[task_type], f'[limits.by_type] {task_type}'
        return self.cfg.limits['node_limit_seconds'], self.cfg.sources.get('limits.node_limit_seconds', 'default')

    def resume_detached(self, name: str, flags: list | None = None, task_type: str | None = None) -> tuple[bool, str]:
        """`pangoloop resume <run>` as a process of its own (it outlives the dispatcher); True when the engine has taken the run.
        `task_type`: the type of the task the run is for, so that the resumed run keeps the node time limit of its type."""
        folder = os.path.join(self.runs, name)
        package_parent = os.path.dirname(os.path.dirname(os.path.abspath(pangoloop.__file__)))
        env = dict(os.environ, **self.run_env(), **config.node_limit_env(getattr(getattr(self, 'cfg', None), 'limits_by_type', {}), task_type))
        env['PYTHONPATH'] = package_parent + (os.pathsep + env['PYTHONPATH'] if env.get('PYTHONPATH') else '')
        log = open(os.path.join(folder, 'engine.log'), 'a')
        began = time.time()
        try:
            process = subprocess.Popen([sys.executable, '-m', 'pangoloop', 'resume', name, '--project', self.root, *(flags or [])], cwd=self.root, env=env,
                                       stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, start_new_session=True, close_fds=True)
        finally:
            log.close()
        end = time.time() + 90
        while time.time() < end:
            if status.engine_alive(folder) and not os.path.exists(os.path.join(folder, 'result.json')):
                return True, ''
            if process.poll() is not None and not status.engine_alive(folder):
                if self.result_since(folder, began):
                    return True, ''   # the engine took the run and it ended before this look: its result is there, the next tick judges it
                with open(os.path.join(folder, 'engine.log'), errors='replace') as handle:
                    return False, facts_text(tail_lines(handle.read(), 4), 400)
            time.sleep(0.2)
        return False, 'the engine did not take the run in 90 seconds'

    def result_since(self, folder: str, since: float) -> bool:
        """True when the run's result.json was written after `since` (a resume sets the old one aside first, so a refused resume leaves the old one)."""
        try:
            return os.stat(os.path.join(folder, 'result.json')).st_mtime >= since - 1
        except OSError:
            return False

    # ---- merging
    def work_merging(self) -> None:
        if not self.merging_on():
            return
        if self.side_by_side():
            self.work_merge_lane()
            return
        merging = [view for view in self.ordered() if view.state == 'merging']
        if merging:
            view = merging[0]
            thread = self.merges.get(view.id)
            if thread is not None and thread.is_alive():
                return
            self.merges.pop(view.id, None)
            if (not view.facts.get('merge_failed') and time.time() >= view.facts.get('retry_at', 0) and not self.paused()
                    and not self.isolation_reasons(view)):
                self.start_merge(view)
            return
        if self.paused():
            return
        ready = [view for view in self.ordered() if view.state == 'verified' and self.mergeable(view) and not self.isolation_reasons(view)]
        ready.sort(key=lambda view: view.entered.get('verified', 0))
        if ready:
            view = self.event(ready[0], 'merging', 'merging into ' + self.settings['main_branch'], {'merge_failed': False, 'retry_at': 0})
            if view:
                self.start_merge(view)

    def work_merge_lane(self) -> None:
        """`overlap = "merge"`: one merge at a time, but a task whose merge failed (or waits for the owner's checkout) steps aside and the
        next verified task merges. A merge that did not pass because the task is stale against the tip is handled by `work_stale`."""
        merging = [view for view in self.ordered() if view.state == 'merging']
        for view in merging:
            thread = self.merges.get(view.id)
            if thread is not None and not thread.is_alive():
                self.merges.pop(view.id, None)
        if not self.paused():
            for view in merging:
                if view.facts.get('merge_failed'):
                    self.guarded(view, self.work_stale)
        if any(thread.is_alive() for thread in self.merges.values()) or self.paused():
            return
        merging = [view for view in self.ordered() if view.state == 'merging']
        due = [view for view in merging if not view.facts.get('merge_failed') and time.time() >= view.facts.get('retry_at', 0)
               and not self.isolation_reasons(view)]
        if due:
            self.start_merge(due[0])
            return
        ready = [view for view in self.ordered() if view.state == 'verified' and self.mergeable(view) and not self.isolation_reasons(view)]
        ready.sort(key=lambda view: view.entered.get('verified', 0))
        if ready:
            view = self.event(ready[0], 'merging', 'merging into ' + self.settings['main_branch'], {'merge_failed': False, 'retry_at': 0})
            if view:
                self.start_merge(view)

    # ---- a task whose merge did not pass (`overlap = "merge"`)
    def stale_kind(self, view: View) -> tuple[str, str] | None:
        """(what failed, a short phrase) when the merge did not pass because the result, right on its own base, is not right on the tip: the
        merge run replayed it (or worked a conflict) and the final checks or the sealed tests failed, or the conflict template failed. None for
        any other failure (a refusal, a branch that moved three times, a merge run that verified), which keeps today's ask."""
        found = view.facts.get('merge')
        if not isinstance(found, dict) or not found.get('merge_run_failed') or (view.facts.get('outcome') == 'missed' and not view.facts.get('accepted_missed')):
            return None
        folder = found.get('merge_run_folder') or ''
        result = resume.read_json(os.path.join(folder, 'result.json')) if folder else None
        if isinstance(result, dict) and result.get('verdict') == 'verified':
            return None   # the change is in the main branch already: nothing is stale
        if found.get('conflict'):
            files = ', '.join(found.get('conflict_files') or [])
            return 'the conflict template failed', 'the conflict' + (f' in {files}' if files else '') + ' was worked by the merger and the merge run still did not pass'
        if self.ran_sealed_tests(folder):
            return 'the sealed tests failed', 'the sealed tests fail on the replayed result'
        return 'the final checks failed', 'the final checks fail on the replayed result' + (' (failed twice)' if found.get('merge_recheck_result') == 'failed' else '')

    def ran_sealed_tests(self, folder: str) -> bool:
        """True when a command of the merge run that did not verify ran the sealed tests (`pangoloop sealed run`): the final node runs the
        project's checks first and the sealed tests last, and stops at the first command that fails, so a run that reached them failed there.
        Read from the commands the run's workers (the final script node) ran, and from the failing commands of an acceptance node."""
        if not folder or not os.path.isdir(folder):
            return False
        if any('sealed run' in item.get('command', '') for item in failure_facts(folder)[1]['failing_commands']):
            return True
        workers = os.path.join(folder, 'workers')
        try:
            names = sorted(os.listdir(workers))
        except OSError:
            return False
        for name in names:
            try:
                with open(os.path.join(workers, name, 'events.jsonl'), errors='replace') as handle:
                    for line in handle:
                        if 'sealed run' not in line:
                            continue
                        try:
                            event = json.loads(line)
                        except ValueError:
                            continue
                        command = (event.get('input') or {}).get('command') if event.get('type') == 'tool_use' else None
                        if isinstance(command, str) and 'sealed run' in command:
                            return True
            except OSError:
                continue
        return False

    def stale_pending(self, view: View) -> bool:
        """True while a failed merge of this task is the dispatcher's to handle (no ask yet): `overlap = "merge"`, a stale kind of failure,
        and tries left."""
        return (self.side_by_side() and view.state == 'merging' and bool(view.facts.get('merge_failed')) and self.stale_kind(view) is not None
                and view.facts.get('stale_tries', 0) < self.settings['stale_retries'])

    def merged_since(self, base: str | None, tip: str, skip: str) -> list[str]:
        if not base:
            return []
        done = git(self.root, 'log', '--format=%B', f'{base}..{tip}')
        found = []
        for task_id, revision in re.findall(r'^Task: (\S+) r(\d+)$', done.stdout, re.M):
            if task_id != skip and f'{task_id} r{revision}' not in found:
                found.append(f'{task_id} r{revision}')
        return found

    def stale_sentence(self, view: View, what: str, detail: str, tip: str) -> str:
        base = view.facts.get('base') or (view.facts.get('merge') or {}).get('base')
        merged = self.merged_since(base, tip, view.id)
        since = (', '.join(merged) + (' was' if len(merged) == 1 else ' were') + ' merged') if merged else 'nothing else was merged (the tip moved by other means)'
        return (f'the merge of {view.id} did not pass: {what} ({detail}); its result was right on its base {(base or "?")[:10]} but not on the tip '
                f'{tip[:10]} of {self.settings["main_branch"]}, and since its base {since}')

    def work_stale(self, view: View) -> None:
        kind = self.stale_kind(view)
        if kind is None:
            return
        thread = self.stale_checks.get(view.id)
        if thread is not None and thread.is_alive():
            return
        self.stale_checks.pop(view.id, None)
        what, detail = kind
        tip = self.tip()
        tries, limit = view.facts.get('stale_tries', 0), self.settings['stale_retries']
        sentence = self.stale_sentence(view, what, detail, tip)
        if tries >= limit:
            merged = self.merged_since(view.facts.get('base') or (view.facts.get('merge') or {}).get('base'), tip, view.id)
            new = self.event(view, 'failed',
                             f'{sentence}. The task is stale against the tip: the dispatcher already ran it again from the tip {tries} of {limit} '
                             f'time{"s" if limit != 1 else ""} allowed by `[queue] stale_retries`' + (f' (tasks merged since its base: {", ".join(merged)})' if merged else '')
                             + f'. `queue rule {view.id} --retry` starts a new attempt from the tip with the same sealed set (which may not hold there; it gives '
                             f'the task a new automatic round); `queue return {view.id} --reason ...` and a higher revision seals the tests again on the tip',
                             dict(RESET_RESULT, verdict='stale', stale_tries=tries), expect=('merging',))
            if new is not None:
                close_requests(self, view, 'dispatcher')
            return
        if view.facts.get('type') == 'experiment':
            self.go_back(view, 'ready', f'{sentence}. The dispatcher starts a new attempt of the run (attempt {view.facts.get("attempt", 1) + 1}) from the tip '
                                        f'{tip[:10]}; the held-out seeds of an experiment do not depend on the code (try {tries + 1} of {limit})', {})
            return
        marker = view.facts.get('stale_check')
        if not marker:
            self.event(view, None, f'{sentence}. The dispatcher checks whether its sealed tests still compile and still fail on the tip {tip[:10]}, '
                                   'as a seal checks them on its base; this can take minutes', {'stale_check': {'tip': tip, 'since': time.time()}})
        thread = threading.Thread(target=self.stale_check, args=(view, sentence, (marker or {}).get('tip') or tip), name='stale-' + view.id, daemon=True)
        self.stale_checks[view.id] = thread
        thread.start()

    def go_back(self, view: View, state: str, why: str, facts: dict) -> None:
        tries = view.facts.get('stale_tries', 0) + 1
        new = self.event(view, state, why, dict(RESET_RESULT, stale_tries=tries, **facts), expect=('merging',))
        if new is not None:
            close_requests(self, view, 'dispatcher')

    def stale_check(self, view: View, sentence: str, tip: str) -> None:
        """The thread of the check of 4a: the sealed set against the tip. Writes the move that follows (the task goes to `ready` for a new
        attempt, or to `sealing` to be sealed again), as `merge_task` writes its end."""
        try:
            ok, lines = taskstages.check_set_on(taskstages.prepare(view.path), tip)
        except Exception as error:   # noqa: BLE001 (a check that cannot be made does not hold: the set is made again)
            ok, lines = False, [f'the check could not be made: {type(error).__name__}: {facts_text(error, 200)}']
        tries = view.facts.get('stale_tries', 0) + 1
        limit = self.settings['stale_retries']
        if ok:
            why = (f'{sentence}. Its sealed tests still compile and still fail on the tip {tip[:10]}, so the dispatcher starts a new attempt of the run '
                   f'(attempt {view.facts.get("attempt", 1) + 1}) from the tip with the same sealed set (try {tries} of {limit})')
            state, facts = 'ready', {}
        else:
            why = (f'{sentence}. Its sealed tests do not hold on the tip {tip[:10]} ({set_failure_class(lines)}), so the dispatcher seals them '
                   f'again on the tip (a new seal run replaces the set) and then runs the task again (try {tries} of {limit})')
            state = 'sealing'
            facts = {'reseal': True, 'seal_attempt': view.facts.get('seal_attempt', 1) + 1, 'seal_run': None, 'seal_intent': None, 'seal_base': None,
                     'seal_failures': 0}
        done = append_event(view.id, view.revision, state, 'dispatcher', why, dict(RESET_RESULT, stale_tries=tries, **facts), ['merging'])
        if done is not None:
            record(self.root, view.id)
            self.say(f'{view.id}: merging -> {state}: {facts_text(why, 160)}')

    def mergeable(self, view: View) -> bool:
        if view.facts.get('outcome') == 'missed' and not view.facts.get('judged') and not view.facts.get('accepted_missed'):
            return False
        return bool(view.facts.get('result_commit'))

    def start_merge(self, view: View) -> None:
        """Starts the merge of one task in a thread: a tick never waits for it (the stage can take minutes). The thread writes the events."""
        thread = threading.Thread(target=self.merge_task, args=(view,), name='merge-' + view.id, daemon=True)
        self.merges[view.id] = thread
        thread.start()

    def merge_task(self, view: View) -> None:
        function = merge_function()
        attempt = view.facts.get('attempt', 1)
        accepted = view.facts.get('accepted_missed')   # `rule --accept-missed`: the whole result goes in, by the ordinary merge
        report_only = view.facts.get('outcome') == 'missed' and not accepted
        said: list[str] = []
        try:
            outcome = function(view.path, attempt, self.settings['main_branch'], self.root, report_only=report_only, say=said.append,
                               **({'accept_missed': accepted.get('reason') or 'accepted'} if accepted else {}),
                               **({'verified': {'run': view.facts['verified_by_run'], 'commit': view.facts.get('result_commit')}} if view.facts.get('verified_by_run') else {}))
            code, lines, facts = int(outcome.code), list(getattr(outcome, 'lines', []) or []), dict(getattr(outcome, 'facts', {}) or {})
        except taskstages.NotProven as error:   # the merge run's start was refused by the isolation setting: not a failed check
            code, lines, facts = 75, [str(error)], {}
        except Exception as error:   # noqa: BLE001
            code, lines, facts = 1, [f'the merge stage raised {type(error).__name__}: {error}'], {}
        sentence = facts_text(' | '.join(str(line) for line in (said + lines)[-6:]), 500) or f'exit {code}'
        who, rev = view.id, view.revision
        once = facts.get('merge_checks_failed_once')
        if once and facts.get('merge_recheck_result') == 'passed' and view.facts.get('merge_checks_failed_once') != once:   # `[tasks] merge_recheck = 1`
            append_event(who, rev, None, 'dispatcher', 'the final checks failed once on the replayed result and passed when run again: ' + once[0].get('first_line', ''),
                         {'merge_checks_failed_once': once})
        if code == 75:   # nothing failed and nothing counts: the merge waits and starts again at a later pass
            append_event(who, rev, None, 'dispatcher', 'the merge waits for the isolation proof: ' + sentence,
                         {'merge_waiting': sentence, 'merge_failed': False, 'retry_at': time.time() + self.settings['merge_retry_seconds']})
        elif code == 0:
            append_event(who, rev, 'done', 'dispatcher', 'merged into ' + self.settings['main_branch'],
                         {'merge': facts, 'merge_failed': False, 'merge_waiting': None}, ['merging'])
        elif code == 3:
            append_event(who, rev, None, 'dispatcher', 'the merge waits: ' + sentence,
                         {'merge_waiting': sentence, 'merge_failed': False, 'retry_at': time.time() + self.settings['merge_retry_seconds']})
        elif code == 2:
            append_event(who, rev, None, 'dispatcher', 'the merge was refused: ' + sentence,
                         {'merge_failed': True, 'merge_error': "refused before anything started (the queue's own bookkeeping is wrong): " + sentence,
                          'merge_waiting': None, 'merge': facts})
        else:
            append_event(who, rev, None, 'dispatcher', 'the merge failed: ' + sentence,
                         {'merge_failed': True, 'merge_error': sentence, 'merge_waiting': None, 'merge': facts})
        record(self.root, who)

    def wait_merges(self) -> None:
        job = self.baseline_job
        for thread in list(self.merges.values()) + list(self.stale_checks.values()) + ([job['thread']] if job else []):
            thread.join()
        self.load()
        self.harvest_baseline()


# ---------------------------------------------------------------- the commands

def need(queue: Queue, task_id: str) -> View:
    queue.load()
    view = queue.views.get(task_id)
    if view is None:
        known = ', '.join(sorted(queue.views)) or 'none'
        raise QueueError(f'no task {task_id!r} in the queue (the tasks are: {known})')
    return view


def missing_templates(queue: Queue, task_types) -> list[str]:
    """The sentences (one for each template the stages need and the project lacks) for tasks of these types: the seal and run templates,
    and the merge templates when the queue merges. A project made before a template existed is told so instead of failing a task."""
    names = []
    for kind in sorted(set(task_types)):
        for stage in ('seal', 'run'):
            name = taskstages.TEMPLATE_OF.get((kind, stage))
            if name and name not in names:
                names.append(name)
        if kind == 'code' and queue.cfg.tasks.get('seal') == 'off' and taskstages.SIMPLE_TEMPLATE not in names:
            names.append(taskstages.SIMPLE_TEMPLATE)   # a project that turned the seal off runs its code tasks through this one
    if queue.merging_on() and task_types:
        for name in ('merge-clean.md', 'merge-conflict.md'):   # the names pangoloop/taskmerge.py uses
            if name not in names:
                names.append(name)
    found = []
    for name in names:
        path = taskstages.template_path(queue.root, name)
        if not os.path.isfile(path):
            found.append(taskstages.missing_template_fault(name, path))
    return found


def check_templates_at_start(queue: Queue) -> list[str]:
    """At `serve` start: when a template the unfinished tasks need is missing, or the main branch does not exist, pause the queue and
    leave one ask that says so (the ask `queue:templates`, or `queue:main-branch` when only the branch is missing)."""
    queue.load()
    kinds = [view.facts.get('type') for view in queue.views.values() if view.state not in TERMINAL and view.facts.get('type')]
    sentences = missing_templates(queue, kinds)
    branch = taskstages.missing_branch(queue.root, queue.settings['main_branch'])
    kind = 'templates' if sentences else 'main-branch'
    if branch:
        sentences = sentences + [branch]
    if not sentences or queue.paused():
        return sentences
    os.makedirs(queue_folder(), exist_ok=True)
    at, _ = now()
    why = 'template missing' if kind == 'templates' else 'main branch missing'
    with open(os.path.join(queue_folder(), 'pause.json'), 'w') as handle:
        json.dump({'by': 'dispatcher', 'at': at, 'drain': False, 'why': why, 'kind': kind, 'ask': '\n'.join(sentences)}, handle)
    return sentences


def id_in_use_sentence(path: str, task, existing: View) -> str:
    """The refusal for a card whose id the queue holds in a state that is not an end of the task (`OPEN_ENDS` are the ends a higher
    revision follows; nothing else is replaced by a submit): the revision and state in the queue, the card's revision, the way on. Only
    `return` and `cancel` end a task from outside; both take any state but done, cancelled and returned."""
    where = (f'{path}: the id {task.id!r} is already used in the queue: it holds revision {existing.revision} in the state {existing.state}, '
             f'and the card is revision {task.revision}. ')
    if existing.state == 'done':
        return where + (f'A task that is done (merged) is not started again under its id, whatever the revision; choose another id for '
                        'this card')
    ending = (f'`pangoloop queue return {task.id} --reason <why>` (or `pangoloop queue cancel {task.id}`) ends the task in the queue')
    if task.revision > existing.revision:
        return where + (f'A task that has not ended is not replaced by a higher revision: {ending}; then submit this card again, '
                        f'revision {task.revision} is high enough')
    return where + (f'{ending}; then write `revision: {existing.revision + 1}` (or more) in the card and submit it again. '
                    'Or choose another id for a different task')


def submit(queue: Queue, path: str, by: str) -> list[str]:
    try:
        task = taskstages.load_task(path)
    except tasks.TaskError as error:
        raise QueueError('\n'.join(error.faults), 2) from None
    except taskstages.StageError as error:
        raise QueueError(str(error), 2) from None
    queue.load()
    existing = queue.views.get(task.id)
    if existing is not None:
        if existing.state in OPEN_ENDS and task.revision > existing.revision:
            pass
        elif existing.state in OPEN_ENDS:
            raise QueueError(f'{path}: the task {task.id} is {existing.state} at revision {existing.revision} and the card is revision '
                             f'{task.revision}; to start it again write `revision: {existing.revision + 1}` (or more) in the file and '
                             'submit it again', 2)
        else:
            raise QueueError(id_in_use_sentence(path, task, existing), 2)
    sentences = missing_templates(queue, [task.type])
    if sentences:
        raise QueueError('\n'.join(sentences), 1)
    fault = taskstages.missing_branch(queue.root, queue.settings['main_branch'])
    if fault:
        raise QueueError(fault, 1)
    place = (taskstages.no_place_for_new_tests(queue.root, task, queue.cfg) or taskstages.path_in_excluded(task, queue.cfg)
             or taskstages.no_acceptance_tools(task, queue.cfg))
    if place:
        raise QueueError(place, 2)
    lost = taskstages.section_faults(queue.root, task, queue.cfg, queue.merging_on())
    if lost:
        raise QueueError('\n'.join(f'{path}: {fault}' for fault in lost), 2)
    faults = tasks.check_against(task, set(queue.views), set())
    hidden = (queue.cfg.tasks.get('hidden_tests') or '').strip().rstrip('/')
    if hidden and tasks.scopes_overlap(tasks.own_scope(task, queue.cfg.tasks), [hidden + '/']):
        faults.append(f'{path}: `write_scope` contains the hidden tests folder `{hidden}/` ([tasks] hidden_tests); a worker must never own that '
                      'folder. Narrow the scope')
    if faults:
        raise QueueError('\n'.join(faults), 2)
    target = task_file(task.id, task.revision)
    if os.path.exists(target):
        raise QueueError(f'{target} exists already; the revision {task.revision} of {task.id} was submitted before', 2)
    os.makedirs(task_folder(task.id), exist_ok=True)
    with open(path, 'rb') as source, open(target, 'wb') as copy:
        copy.write(source.read())
    facts = {'type': task.type, 'title': task.title, 'write_scope': task.write_scope, 'depends_on': task.depends_on, 'source': os.path.abspath(path)}
    append_event(task.id, task.revision, 'submitted', by, f'submitted revision {task.revision}', facts)
    record(queue.root, task.id)
    closed = close_requests(queue, existing, 'queue submit') if existing is not None and existing.state == 'failed' else []
    return [f'submitted {task.id}, revision {task.revision} ({task.type}): {task.title}'] + (
        [closed_line(closed) + f' (revision {existing.revision} is left behind)'] if closed else [])


def stop_runs(queue: Queue, view: View) -> list[str]:
    """Stops every live run of the task (a seal run is then finished, which takes its traces out of the project)."""
    lines = []
    names = {view.facts.get(key) for key in ('run', 'seal_run')} - {None}
    for key in ('run_intent', 'seal_intent'):
        if isinstance(view.facts.get(key), dict):
            names.add(view.facts[key].get('run'))
    names.discard(None)
    names |= set(queue.live_runs(view.id))
    for name in sorted(names):
        folder = os.path.join(queue.runs, name)
        if not os.path.isdir(folder) or not status.engine_alive(folder):
            continue
        code, said, errors = lifecycle.stop(folder, 30)
        lines += said + errors
        if name.startswith('seal-') and not status.engine_alive(folder):
            try:
                taskstages.finish(name)
            except taskstages.StageError:
                pass
        lines.append(f'stopped the run {name}')
    return lines


def close_requests(queue: Queue, view: View, by: str) -> list[str]:
    """The open requests of every run of this revision of the task (the task run and its attempts, the seal run, the merge run, live or
    not) are closed as `superseded` (`requests.close_open`). Only for runs that will never be resumed: call it after they are stopped.
    Returns the ids as `<run>:<request>`."""
    names = {view.facts.get(key) for key in ('run', 'seal_run', 'failed_run')}
    for key in ('run_intent', 'seal_intent'):
        if isinstance(view.facts.get(key), dict):
            names.add(view.facts[key].get('run'))
    for name in status.run_names(queue.runs):
        labels = taskstages.run_labels(os.path.join(queue.runs, name))
        if labels.get('task') == view.id and str(labels.get('revision')) == str(view.revision):
            names.add(name)
    closed = []
    for name in sorted(item for item in names if item):
        folder = os.path.join(queue.runs, name)
        if os.path.isdir(folder):
            closed += [f'{name}:{request}' for request in requests.close_open(folder, by)]
    return closed


def closed_line(closed: list[str]) -> str:
    return (f'closed {len(closed)} open request{"" if len(closed) == 1 else "s"} of its runs as superseded'
            + (f' ({", ".join(closed)})' if closed else ''))


def end_task(queue: Queue, task_id: str, state: str, why: str, by: str, facts: dict | None = None, allowed: tuple | None = None) -> list[str]:
    view = need(queue, task_id)
    gives_up = state == 'cancelled' and (reader_returned(view) or card_returned(view))   # the way out of the ask `<task>:returned` that gives the card up
    ended = ('done', 'cancelled') if state == 'cancelled' else ('done', 'cancelled', 'returned')   # a returned card can still be cancelled
    if (view.state in ended and not gives_up) or (allowed is not None and view.state not in allowed):
        raise QueueError(f'the task {task_id} is {view.state}; it cannot be {state}')
    if append_event(task_id, view.revision, state, by, why, facts, expect=[view.state]) is None:
        raise QueueError(f'the task {task_id} changed state meanwhile; look at `pangoloop queue status` and try again')
    lines = stop_runs(queue, view)
    lines.append(closed_line(close_requests(queue, view, {'returned': 'queue return', 'cancelled': 'queue cancel'}.get(state, f'queue {state}'))))
    record(queue.root, task_id)
    return [f'{task_id}: {view.state} -> {state}'] + lines + release_parked(queue)


def hold(queue: Queue, task_id: str, by: str, reason: str | None = None) -> list[str]:
    """`reason` (optional, `--reason`): kept in the event's facts as `reason` (and as `hold_reason`, which `release` takes back), in the event's
    sentence, and shown by `queue status` (`held_reason`). A hold by hand never sets `reason_kind`: that is the engine's own kind of hold."""
    view = need(queue, task_id)
    reason = (reason or '').strip() or None
    because = {'reason': reason, 'hold_reason': reason} if reason else {}
    said = f': {reason}' if reason else ''
    if view.state in ('running', 'waiting'):   # its run goes on; when the run ends verified the task is held, not verified, so nothing merges it
        if view.facts.get('hold_at_end'):
            return [f'{task_id}: already marked to be held when its run ends' + (f' (the reason given now is not recorded: {view.facts["hold_reason"]})'
                                                                            if reason and view.facts.get('hold_reason') else '')]
        if append_event(task_id, view.revision, None, by, 'hold when the run ends' + said, dict({'hold_at_end': True}, **because), expect=[view.state]) is None:
            raise QueueError(f'the task {task_id} changed state meanwhile; try again')
        record(queue.root, task_id)
        return [f'{task_id}: it is {view.state}; it will be held when its run ends (`release {task_id}` takes the mark back)' + said]
    if view.state not in HOLDABLE:
        raise QueueError(f'the task {task_id} is {view.state}; a task can be held while it is {", ".join(HOLDABLE)} (a running task: '
                         '`return` or `cancel` it)')
    if append_event(task_id, view.revision, 'held', by, 'held' + said, dict({'was': view.state}, **because), expect=[view.state]) is None:
        raise QueueError(f'the task {task_id} changed state meanwhile; try again')
    record(queue.root, task_id)
    return [f'{task_id}: held (it was {view.state})' + said]


def release(queue: Queue, task_id: str, by: str) -> list[str]:
    view = need(queue, task_id)
    if view.state in ('running', 'waiting') and view.facts.get('hold_at_end'):
        if append_event(task_id, view.revision, None, by, 'the mark to hold when the run ends is taken back', {'hold_at_end': None, 'hold_reason': None}, expect=[view.state]) is None:
            raise QueueError(f'the task {task_id} changed state meanwhile; try again')
        record(queue.root, task_id)
        return [f'{task_id}: the mark to hold it when its run ends is taken back']
    if view.state != 'held':
        raise QueueError(f'the task {task_id} is {view.state}, not held')
    if view.facts.get('reason_kind') == 'read_faults':
        raise QueueError(f'the task {task_id} is held because the readers found faults ([queue] read_gate); `release` would skip the decision. '
                         f'`queue return {task_id} --reason ...` (fix the card, submit a higher revision) or '
                         f'`queue rule {task_id} --accept-reading --reason ...` (the card stands)')
    back = view.facts.get('was') or 'ready'
    if append_event(task_id, view.revision, back, by, 'released', {}, expect=['held']) is None:
        raise QueueError(f'the task {task_id} changed state meanwhile; try again')
    record(queue.root, task_id)
    return [f'{task_id}: released, back to {back}']


def hold_type(queue: Queue, kind: str, by: str, reason: str | None = None) -> list[str]:
    """`queue hold --type <type> [--reason ...]`: no task of the type is started (no read, seal or work run) until `release --type`. A run that goes,
    a merge of a verified task and the tasks of other types are not touched; no task's state changes."""
    if kind not in tasks.TYPES:
        raise QueueError(f'{kind!r} is not a task type; the known types are {", ".join(tasks.TYPES)}', 2)
    reason = (reason or '').strip() or None
    holds = queue.held_types()
    if kind in holds:
        old = holds[kind]
        return [f'the type {kind} is held already, by {old.get("by")} since {old.get("at")}' + (f': {old["reason"]}' if old.get('reason') else '')
                + ('' if not reason else f' (the reason given now is not recorded: {reason})')]
    holds[kind] = {'by': by, 'reason': reason, 'at': now()[0]}
    write_holds(holds)
    return [f'the type {kind} is held' + (f': {reason}' if reason else '')
            + '; no task of it is started until `queue release --type ' + kind + '` (a run that goes, and a merge, are not touched)']


def release_type(queue: Queue, kind: str, by: str) -> list[str]:
    holds = queue.held_types()
    if kind not in holds:
        return [f'the type {kind} is not held; nothing to release']
    del holds[kind]
    write_holds(holds)
    return [f'the type {kind} is released; its tasks start as the queue allows']


def write_holds(holds: dict) -> None:
    os.makedirs(queue_folder(), exist_ok=True)
    if not holds:
        try:
            os.remove(holds_path())
        except OSError:
            pass
        return
    temporary = holds_path() + '.tmp'
    with open(temporary, 'w') as handle:
        json.dump(holds, handle)
    os.replace(temporary, holds_path())


def mark_done(queue: Queue, task_id: str, by: str) -> list[str]:
    view = need(queue, task_id)
    if view.state not in ('verified', 'merging'):
        raise QueueError(f'the task {task_id} is {view.state}; `done` records a merge by hand of a verified task')
    append_event(task_id, view.revision, 'done', by, 'merged by hand', {'merged_by_hand': True}, expect=[view.state])
    record(queue.root, task_id)
    return [f'{task_id}: done (merged by hand)']


def pause(queue: Queue, by: str, drain: bool = False) -> list[str]:
    os.makedirs(queue_folder(), exist_ok=True)
    at, _ = now()
    with open(os.path.join(queue_folder(), 'pause.json'), 'w') as handle:
        json.dump({'by': by, 'at': at, 'drain': drain}, handle)
    return ['the queue is paused: no new stage starts' + ('; `serve` exits when nothing runs' if drain else '')]


def unpause(queue: Queue, by: str) -> list[str]:
    try:
        os.remove(os.path.join(queue_folder(), 'pause.json'))
    except OSError:
        return ['the queue was not paused']
    return ['the queue goes on']


def commit_work(state: dict, name: str) -> str | None:
    """The result of a run that did not end verified, as one commit on its result branch: the accepted work the engine left as an
    uncommitted change in the workspace (as `make_result` makes it), or the result commit the run has. None when there is no work."""
    if state.get('result_commit'):
        return state['result_commit']
    workspace = state.get('workspace')
    if not workspace or not os.path.isdir(workspace):
        return None
    git(workspace, 'reset', '-q', '--mixed', state['base'])
    git(workspace, 'add', '-A')
    if git(workspace, 'diff', '--cached', '--quiet', state['base']).returncode == 0:
        return None
    done = git(workspace, '-c', 'user.name=pangoloop', '-c', 'user.email=pangoloop@localhost', 'commit', '-q', '-m', f'{name}: result')
    if done.returncode:
        raise QueueError(f'the work of {name} could not be committed: {facts_text(done.stderr, 300)}')
    return git(workspace, 'rev-parse', 'HEAD').stdout.strip()


def final_plan(ctx: taskstages.Context) -> str:
    for setting in ('checks', 'hidden_command'):
        if setting not in ctx.cfg.tasks:
            raise taskstages.StageError(f'the final checks need the setting `{setting}` in the [tasks] table of pangoloop.toml')
    template = FINAL_TEMPLATE
    if not ctx.task.exclusive:
        template = '\n'.join(line for line in template.split('\n') if line.strip() != taskstages.EXCLUSIVE_FIELD)
    text, checked = tasks._render(template, ctx.task, taskstages.extras(ctx.task, ctx.cfg))
    faults = tasks.check_plan(checked)
    if faults:
        raise tasks.TaskError([f'the final plan: {fault}' for fault in faults])
    return text


def rule_resume(queue: Queue, task_id: str, run_seconds: str | None, max_cost_usd: str | None, reason: str | None, by: str) -> list[str]:
    """`queue rule <id> --resume`: the run of a failed task that the engine stopped by a limit goes on (`pangoloop resume`, with the new
    limit when one is given), or the run that a person stopped (`pangoloop stop`): the nodes it accepted are not run again, the one that was
    stopped runs again, and the engine starts anew so that the project's configuration is read as it is now. Refused for any other
    failure: then `--retry` starts over."""
    view = need(queue, task_id)
    if view.state != 'failed':
        raise QueueError(f'the task {task_id} is {view.state}; a ruling is for a failed task')
    name = view.facts.get('failed_run') or view.facts.get('run')
    stopped = taskstages.limit_stop(os.path.join(queue.runs, name or ''))
    if not stopped:
        person = taskstages.human_stop(os.path.join(queue.runs, name or ''))
        if not person:
            raise QueueError(f'the run {name} was not stopped by a limit or by a person, so there is nothing to go on from; use `rule --retry`')
        return resume_stopped_by_person(queue, view, name, person, run_seconds, max_cost_usd, reason, by)
    wanted = {'--run-seconds': run_seconds, '--max-cost-usd': max_cost_usd}
    for flag, value in wanted.items():
        if value is not None and flag != stopped['flag']:
            raise QueueError(f'the run stopped by its {stopped["reason"]}; raise that one with {stopped["flag"]}, not {flag}')
    value = wanted[stopped['flag']]
    if value is None:
        raise QueueError(f'the run stopped by its {stopped["reason"]}; give the new limit, for example `{stopped["flag"]} '
                         f'{stopped["raised"] if stopped["raised"] is not None else "<more>"}`')
    try:
        float(value)
    except ValueError:
        raise QueueError(f'{stopped["flag"]} takes a number, not {value!r}') from None
    refusal = taskstages.limit_refusal(os.path.join(queue.runs, name), name, run_seconds, max_cost_usd, run_cost(queue.root, queue.runs, name))
    if refusal:
        raise QueueError(refusal)
    ok, text = queue.resume_detached(name, [f'{stopped["flag"]}={value}'], task_type=view.facts.get('type'))
    if not ok:
        raise QueueError(f'the run {name} could not be resumed: {text}')
    if append_event(task_id, view.revision, 'running', by, f'rule --resume: the run {name} goes on with {stopped["flag"]} {value} '
                    f'({stopped["accepted"]} of {stopped["total"]} nodes are kept)' + (f' ({reason.strip()})' if reason else ''),
                    {'run': name, 'resumes': view.facts.get('resumes', 0), 'recheck': None, stopped['flag'].lstrip('-').replace('-', '_'): value},
                    expect=['failed']) is None:
        raise QueueError(f'the task {task_id} changed state meanwhile; the run {name} was resumed and is not watched')
    record(queue.root, task_id)
    return [f'{task_id}: failed -> running; the run {name} goes on with {stopped["flag"]} {value}; '
            f'{stopped["accepted"]} of {stopped["total"]} nodes are accepted and do not run again']


def resume_stopped_by_person(queue: Queue, view: View, name: str, person: dict, run_seconds: str | None, max_cost_usd: str | None,
                             reason: str | None, by: str) -> list[str]:
    """`queue rule <id> --resume` for a run that a person stopped: the same run goes on with the limits it had (a limit flag may raise them), its
    accepted nodes are kept, the others run again."""
    flags = []
    for flag, value in (('--run-seconds', run_seconds), ('--max-cost-usd', max_cost_usd)):
        if value is None:
            continue
        try:
            float(value)
        except ValueError:
            raise QueueError(f'{flag} takes a number, not {value!r}') from None
        flags.append(f'{flag}={value}')
    refusal = taskstages.limit_refusal(os.path.join(queue.runs, name), name, run_seconds, max_cost_usd, run_cost(queue.root, queue.runs, name))
    if refusal:
        raise QueueError(refusal)
    ok, text = queue.resume_detached(name, flags, task_type=view.facts.get('type'))
    if not ok:
        raise QueueError(f'the run {name} could not be resumed: {text}')
    kept = f'{person["accepted"]} of {person["total"]} nodes are kept' + (f' ({", ".join(person["kept"])})' if person['kept'] else '')
    again = ', '.join(person['again']) or 'none'
    if append_event(view.id, view.revision, 'running', by, f'rule --resume: the run {name}, stopped by a person, goes on; {kept}; runs again: {again}'
                    + (f' ({reason.strip()})' if reason else ''), {'run': name, 'resumes': view.facts.get('resumes', 0), 'recheck': None},
                    expect=['failed']) is None:
        raise QueueError(f'the task {view.id} changed state meanwhile; the run {name} was resumed and is not watched')
    record(queue.root, view.id)
    return [f'{view.id}: failed -> running; the run {name}, which a person stopped, goes on',
            f'  kept (accepted, not run again): {", ".join(person["kept"]) or "nothing"} ({person["accepted"]} of {person["total"]} nodes)',
            f'  runs again: {again}',
            "  the project's configuration (pangoloop.toml) was read again for this run"]


def rule_accept(queue: Queue, view: View, reason: str | None, by: str) -> list[str]:
    """`rule --accept --reason ...`: a run that ended verified while a worker used the hidden tests is accepted by a person; the task becomes
    verified (and merges as any verified task). Who accepted it and why are in the event."""
    if view.facts.get('reason_kind') != 'hidden_seen':
        raise QueueError(f'--accept is for a task whose verified run was held back for hidden_seen=yes; {view.id} failed for another reason')
    if not reason or not reason.strip():
        raise QueueError('--accept needs --reason: why may the result stand although a worker used the hidden tests?')
    if not view.facts.get('result_commit') and not view.facts.get('result_branch'):
        raise QueueError(f'the task {view.id} has no result to accept; use `rule --retry`')
    outcome = view.facts.get('outcome') if view.facts.get('type') == 'experiment' else None
    if append_event(view.id, view.revision, 'verified', by, f'accepted by {by} although hidden_seen=yes: {reason.strip()}'
                    + (f'; outcome: {outcome}' if outcome else ''),
                    {'reason_kind': None, 'seen_accepted': {'by': by, 'reason': reason.strip(), 'at': iso(time.time())}},
                    expect=['failed']) is None:
        raise QueueError(f'the task {view.id} changed state meanwhile; try again')
    record(queue.root, view.id)
    if outcome == 'missed':
        return [f'{view.id}: failed -> verified; accepted by {by}: {reason.strip()}; the outcome of this experiment is missed: see the ask '
                f'`{view.id}:missed`']
    return [f'{view.id}: failed -> verified; accepted by {by}: {reason}; it merges as any verified task']


def reader_returned(view: View) -> bool:
    """True for a task a reader returned (the dispatcher, on `VERDICT: RETURN`; the fact `returned_by`, or `reader` of an event written before it
    existed). A return by hand (`queue return`) or by a failed seal is not."""
    return view.state == 'returned' and (view.facts.get('returned_by') == 'reader'
                                         or ('returned_by' not in view.facts and bool(view.facts.get('reader'))))


def card_returned(view: View) -> bool:
    """True for a task the dispatcher returned because a section of its card reaches no worker (`Queue.card_passes`)."""
    return view.state == 'returned' and view.facts.get('returned_by') == 'card'


def reader_answer_of(view: View) -> str:
    """What the reader answered: the fact kept for the ask, else the event's own sentence."""
    if view.facts.get('reader_answer'):
        return view.facts['reader_answer']
    why = view.last.get('why') or ''
    return readgate.cut(why.split('a reader returned the task: ', 1)[-1])


def rule_accept_reading(queue: Queue, view: View, reason: str | None, by: str) -> list[str]:
    """`rule --accept-reading --reason ...`: the task was held because the readers found faults (`[queue] read_gate`); a person or the main agent
    has read them and the card stands. Who and why are in the event; the task goes back to `reading` with its reading done and so on to sealing."""
    if view.state == 'returned':
        if not reader_returned(view):
            raise QueueError(f'--accept-reading is for a task a reader returned or the readers held; {view.id} was returned by '
                             f'{view.last.get("who") or "not known"}: fix the card and `queue submit` a higher revision')
        if not reason or not reason.strip():
            raise QueueError('--accept-reading needs --reason: why does the card stand although a reader returned it?')
        note = {'by': by, 'reason': reason.strip(), 'at': iso(time.time()), 'gate': 'verdict', 'returned_by_reader': view.facts.get('reader')}
        if append_event(view.id, view.revision, 'reading', by, f"the reader's return accepted by {by}: {reason.strip()}",
                        {'returned_by': None, 'reader_answer': None, 'read_done': True, 'read_accepted': note}, expect=['returned']) is None:
            raise QueueError(f'the task {view.id} changed state meanwhile; try again')
        record(queue.root, view.id)
        return [f'{view.id}: returned -> reading; the card stands, accepted by {by}: {reason.strip()}; it goes on to sealing without another reading']
    if view.state != 'held' or view.facts.get('reason_kind') != 'read_faults':
        raise QueueError(f'--accept-reading is for a task held because the readers found faults ([queue] read_gate); {view.id} is {view.state}')
    if not reason or not reason.strip():
        raise QueueError('--accept-reading needs --reason: why does the card stand although the readers found faults?')
    note = {'by': by, 'reason': reason.strip(), 'at': iso(time.time()), 'gate': (view.facts.get('read_faults') or {}).get('gate')}
    if append_event(view.id, view.revision, 'reading', by, f'the readers\' faults accepted by {by}: {reason.strip()}',
                    {'reason_kind': None, 'read_faults': None, 'was': None, 'read_accepted': note}, expect=['held']) is None:
        raise QueueError(f'the task {view.id} changed state meanwhile; try again')
    record(queue.root, view.id)
    return [f'{view.id}: held -> reading; the card stands, accepted by {by}: {reason.strip()}; it goes on to sealing']


def rule_recheck(queue: Queue, view: View, reason: str | None, by: str) -> list[str]:
    """`queue rule <id> --recheck --reason ...`: the final checks of a failed task run again on the SAME result (the same commit; no worker session,
    no other node), by the ruling of the main agent. The run is the one `--drop-test` starts (`final-<key>-<n>`, the one script node `final` on a
    branch made of the result's commit), with no test dropped; see `recheck_refusal` for what qualifies. At most `RECHECK_LIMIT` times for one
    attempt; the first output and each later one stay in their run folders."""
    if not reason or not reason.strip():
        raise QueueError('--recheck needs --reason: why is the failure not the result\'s?')
    task_id, facts = view.id, view.facts
    attempt = facts.get('attempt', 1)
    log = list(facts.get('rechecked') or [])
    used = [entry for entry in log if entry.get('attempt') == attempt]
    if len(used) >= RECHECK_LIMIT:
        raise QueueError('the final checks failed three times on this result; that is not a flake: `--retry`, or fix the check')
    if facts.get('reason_kind') == 'hidden_seen':
        raise QueueError(f'a worker used the hidden tests in this run, so a pass again would prove less: judge it with `queue rule {task_id} --accept --reason ...` '
                         f'or `queue rule {task_id} --retry`')
    if facts.get('type') != 'code':
        raise QueueError(f'--recheck is for a code task (its final checks are the project\'s checks and the hidden tests); `queue rule {task_id} --retry` runs the task again')
    name = facts.get('failed_run') or facts.get('run')
    folder = os.path.join(queue.runs, name or '')
    if not name or not os.path.isdir(folder):
        raise QueueError(f'the run {name} is not in the runs folder; there is no result to check again; `queue rule {task_id} --retry`')
    why, said = recheck_refusal(task_id, name, folder)
    if why:
        raise QueueError(why)
    ctx = taskstages.prepare(view.path)
    if used and facts.get('result_commit'):   # the second ruling: the commit the first one proved is the result, the run that failed holds none
        original, commit, branch = facts.get('recheck_of') or name, facts['result_commit'], facts.get('result_branch')
    else:
        original, state = name, resume.read_state(folder)
        if state is None:
            raise QueueError(f'the run {name} is not in the runs folder; there is no result to check again; `queue rule {task_id} --retry`')
        commit, branch = commit_work(state, name), state.get('result_branch')
        if commit is None:
            raise QueueError(f'the run {name} left no work (no result commit and an empty workspace): there is nothing to check again; '
                             f'`queue rule {task_id} --retry`')
    plan = final_plan(ctx)
    number = facts.get('rechecks', 0) + 1
    rname, rbranch = f'final-{view.key}-{number}', f'final/{view.key}-{number}'
    taskstages.refuse_taken_name(ctx, rname, rbranch, 'seal')
    labels = {'task': task_id, 'revision': view.revision, 'type': 'code', 'stage': 'run', 'attempt': attempt, 'recheck': 'yes'}
    first = used[0] if used else None
    entry = {'at': iso(time.time()), 'by': by, 'reason': reason.strip(), 'node': FINAL_NODE, 'attempt': attempt, 'run': rname, 'result': 'running',
             'first_failure': first['first_failure'] if first else said['handoff'][-300:],
             'first_failure_line': first['first_failure_line'] if first else said['first_line']}
    captured: list = []
    try:
        code = taskstages.launch(ctx, plan, rname, rbranch, commit, labels, [], True, queue.run_env(), captured)
    except Exception as error:   # noqa: BLE001 (a git error, a lock, the slot: the reason is written whatever it is)
        append_event(task_id, view.revision, None, by, f'rule --recheck: failed with {type(error).__name__}: {facts_text(error, 500)}', {'refused': True})
        record(queue.root, task_id)
        raise QueueError(f'rule --recheck failed with {type(error).__name__}: {facts_text(error, 300)} (written to the task\'s events)') from None
    if code:
        raise QueueError('the final checks did not start: ' + facts_text(' | '.join(captured), 400))
    if append_event(task_id, view.revision, 'running', by, f'rule --recheck: the final checks run again on the same result ({rname}) by {by}: {reason.strip()}',
                    {'run': rname, 'recheck': True, 'recheck_of': original, 'rechecks': number, 'resumes': 0, 'result_commit': commit,
                     'result_branch': branch, 'rechecked': log + [entry]}, expect=['failed']) is None:
        raise QueueError(f'the task {task_id} changed state meanwhile; the final run {rname} started and is not watched')
    record(queue.root, task_id)
    return [f'{task_id}: failed -> running; the final checks run again on the commit {commit[:10]} ({rname}); run {len(used) + 2} of {RECHECK_LIMIT + 1}']


def rule_accept_missed(queue: Queue, view: View, reason: str | None, by: str) -> list[str]:
    """`queue rule <id> --accept-missed --reason ...`: an experiment that ended verified with the outcome missed and is not judged yet: the owner
    accepts the WHOLE result, so its merge is the ordinary one (replay on the tip, final checks), never report-only. The outcome stays `missed`."""
    facts, task_id = view.facts, view.id
    if not reason or not reason.strip():
        raise QueueError('--accept-missed needs --reason: why does the change go in although the experiment missed its target?')
    if facts.get('type') != 'experiment':
        raise QueueError(f'the task {task_id} is a {facts.get("type")} task: --accept-missed is for an experiment whose outcome is missed')
    if facts.get('accepted_missed'):
        done = facts['accepted_missed']
        raise QueueError(f'the whole result of {task_id} was accepted already, by {done.get("by")}: {done.get("reason")}')
    answered = next((event for event in reversed(view.events) if (event.get('facts') or {}).get('judged') == 'missed'), None)
    if answered is not None:   # `judged` is dropped at the next state, so the events say it
        who = answered.get('who') or 'a person'
        raise QueueError(f'the report of {task_id} was already merged by the answer of {who}; its change is on the branch {facts.get("result_branch")}: '
                         'submit it as a task of its own')
    if view.state != 'verified':
        raise QueueError(f'the task {task_id} is {view.state}; --accept-missed is for a verified experiment whose outcome is missed')
    if facts.get('outcome') != 'missed':
        raise QueueError(f'the experiment {task_id} ' + (f'has the outcome {facts.get("outcome")}: it needs no acceptance and merges as any verified task'
                                                          if facts.get('outcome') else 'has no outcome: nobody can say it missed or met its target'))
    reason = ' '.join(reason.split())
    entry = {'by': by, 'at': iso(time.time()), 'reason': reason}
    if append_event(task_id, view.revision, None, by, f'the outcome is missed; the whole result is accepted by {by}: {reason}',
                    {'judged': 'accepted-missed', 'accepted_missed': entry}, expect=('verified',)) is None:
        raise QueueError(f'the task {task_id} changed state meanwhile; try again')
    record(queue.root, task_id)
    return [f'{task_id}: the outcome is missed; the whole result is accepted by {by}: {reason}; it merges as any verified task (not report-only)']


def allow_write_path(queue: Queue, raw: str) -> tuple[str, str]:
    """One `--allow-write` path: (the path as it is kept: relative to the project root, normalized, a folder with a trailing `/`, the words for
    the sentence). A refusal names the reason. The path may be a file that does not exist yet."""
    text = (raw or '').strip()
    if not text:
        raise QueueError('--allow-write has an empty path; give a file or a folder relative to the project root')
    if text.startswith('/') or re.match(r'^[A-Za-z]:[\\/]', text):
        raise QueueError(f'--allow-write {raw!r} is an absolute path; write it relative to the project root, for example `tests/ids.py`')
    parts = [part for part in re.split(r'[\\/]+', text) if part not in ('', '.')]
    if '..' in parts:
        raise QueueError(f'--allow-write {raw!r} goes outside the repository (`..`); write a path inside the project that goes down only')
    if not parts:
        raise QueueError(f'--allow-write {raw!r} is the whole repository, which is not a scope; name a file or a folder')
    if parts[0] == '.git' or '.git' in parts:
        raise QueueError(f'--allow-write {raw!r} is in `.git`, the repository\'s own data: refused')
    if parts[0] == '.pangoloop':
        raise QueueError(f'--allow-write {raw!r} is under `.pangoloop/`, where the engine keeps its own files: refused')
    root = os.path.realpath(queue.root)
    target = os.path.join(root, *parts)
    probe = target
    while not os.path.lexists(probe) and probe != root:
        probe = os.path.dirname(probe)
    real = os.path.realpath(probe)
    if real != root and not real.startswith(root + os.sep):
        raise QueueError(f'--allow-write {raw!r} leaves the repository (a symbolic link on its way points to {real}): refused')
    store = os.path.realpath(isolation.store_of(queue.cfg, queue.root))
    place = os.path.realpath(target)
    if place == store or place.startswith(store + os.sep) or store.startswith(place + os.sep):
        raise QueueError(f'--allow-write {raw!r} is the sealed store or holds it (`{store}`): a worker must never own it; refused')
    hidden = (queue.cfg.tasks.get('hidden_tests') or '').strip().strip('/')
    if hidden and tasks.scopes_overlap([('/'.join(parts) + ('/' if text.endswith('/') or os.path.isdir(target) else ''))], [hidden + '/']):
        raise QueueError(f'--allow-write {raw!r} is in or holds the hidden tests folder `{hidden}/` ([tasks] hidden_tests): a worker must never own it; refused')
    folder = text.endswith(('/', '\\')) or os.path.isdir(target)
    kept = '/'.join(parts) + ('/' if folder else '')
    return kept, (f'the folder {kept} and all under it' if folder else f'the file {kept}')


def in_scope(entry: str, scope: list) -> str | None:
    """The scope entry that already covers `entry` (the same path, or a folder of the scope that holds it), else None."""
    for item in scope:
        if item.rstrip('/') == entry.rstrip('/') or (item.endswith('/') and entry.startswith(item)):
            return item
    return None


def rule_allow_write(queue: Queue, view: View, raw: list, reason: str | None, by: str) -> list[str]:
    """`queue rule <id> --allow-write <path>... --reason ...`: the coordinator widens the write scope of one task. The card is not changed: the paths are
    a fact of the task (`allowed_write`, a list that rulings add to), put into its write scope for every later run of the task. A task `waiting` (its
    run stopped on a request that nobody answered): the stopped run's own plan is widened, the open requests are answered with the paths, and the run is
    resumed, so the worker's work is kept. A task `failed` after a run: the paths are recorded and the task goes to `ready` as `--retry` does, so the
    next attempt starts with the wider scope. Never for a task that runs or merges: its run keeps the plan it was started with."""
    task_id = view.id
    if not raw:
        raise QueueError('--allow-write needs a path: a file or a folder relative to the project root')
    if not reason or not reason.strip():
        raise QueueError('--allow-write needs --reason: why must the task change these files?')
    facts = view.facts
    if view.state in ('running', 'merging'):
        raise QueueError(f'the task {task_id} is {view.state}; --allow-write never applies to a task that runs or merges: its run keeps the plan it was started with. '
                         'Wait for its end (a failed task, or a request nobody answers, can be ruled)')
    if view.state == 'returned':
        raise QueueError(f'the task {task_id} is returned: a returned task does not run again as it is; widen `write_scope` in the card and submit a higher revision')
    if view.state not in ('waiting', 'failed'):
        raise QueueError(f'the task {task_id} is {view.state}; --allow-write is for a task that waits on a request of its run or failed after a run')
    if view.state == 'failed' and (not facts.get('failed_run') or facts.get('reason_kind') == 'hidden_seen' or facts.get('merge')):
        raise QueueError(f'the task {task_id} failed, but not in a work run (the run is `{facts.get("failed_run") or "none"}`; a held-back result, a merge or a seal '
                         'is not what a wider scope changes): use `rule --retry` or the ruling that fits that failure')
    paths, words = [], []
    for item in raw:
        kept, said = allow_write_path(queue, item)
        if kept not in paths:
            paths.append(kept)
            words.append(said)
    scope = list(view.task.write_scope)
    for kept in paths:
        covered = in_scope(kept, scope)
        if covered:
            raise QueueError(f'{kept} is in the write scope of {task_id} already (by `{covered}`); nothing was changed')
    entry = {'paths': paths, 'by': by, 'at': iso(time.time()), 'reason': ' '.join(reason.split())}
    allowed = list(facts.get('allowed_write') or []) + [entry]
    sentence = f'rule --allow-write: the write scope is widened by {by}: {"; ".join(words)} ({entry["reason"]})'
    if view.state == 'failed':
        if append_event(task_id, view.revision, 'ready', by, sentence + '; the next attempt starts with it', dict({'retry': True, 'recheck': None, 'allowed_write': allowed},
                        **({'stale_tries': 0} if facts.get('stale_tries') else {})), expect=['failed']) is None:
            raise QueueError(f'the task {task_id} changed state meanwhile; try again')
        record(queue.root, task_id)
        closed = close_requests(queue, view, 'queue rule --allow-write')
        return [f'{task_id}: the write scope is widened: {"; ".join(words)}', f'{task_id}: failed -> ready; the next attempt is {facts.get("attempt", 1) + 1}',
                closed_line(closed)] + release_parked(queue)
    name = facts.get('run') or ''
    folder = os.path.join(queue.runs, name)
    if not os.path.isdir(folder):
        raise QueueError(f'the run {name} of the waiting task {task_id} is not in the runs folder; nothing to widen')
    if status.engine_alive(folder):
        raise QueueError(f'the engine of the run {name} is still alive and keeps its plan in memory; widen after it stops')
    changed = taskstages.widen_run_plan(folder, taskstages.load_task(view.path).write_scope, paths)
    if not changed:
        raise QueueError(f'no node of the run {name} that is not accepted yet has the task\'s write scope: the plan of the run cannot be widened; '
                         'use `rule --retry` after the run fails, or `queue return`')
    append_event(task_id, view.revision, None, by, sentence + f'; the plan of the run {name} is widened (nodes {", ".join(changed)}), its work is kept',
                 {'allowed_write': allowed})
    record(queue.root, task_id)
    note = f'The write scope is widened by {by}: {"; ".join(words)}. {entry["reason"]}. You may change these files now.'
    lines = [f'{task_id}: the write scope is widened: {"; ".join(words)}; the plan of the run {name} is widened (nodes {", ".join(changed)})']
    for request in requests.open_requests(folder):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out):
            code = requests.cmd_answer(folder, request['id'], note, abort=False, by=by if by in requests.BY_CHOICES else 'coordinator', err=err, unfreeze=None)
        if code:
            lines.append(f'the request {name}:{request["id"]} was not answered ({err.getvalue().strip() or code}): `queue answer {name}:{request["id"]} --text ...`')
        else:
            append_event(task_id, view.revision, None, by, f'answered the request {request["id"]} of {name} by the ruling', {'answered_request': request['id'], 'answered_run': name})
            lines.append(f'the request {name}:{request["id"]} is answered by the ruling')
    queue.load()
    fresh = queue.views[task_id]
    if fresh.state == 'waiting' and not requests.open_requests(folder):
        queue.resume_task(fresh, f'{by} widened the write scope; the run goes on', ('waiting',))
        lines.append(f'{task_id}: waiting -> running (the run {name} was resumed)')
    return lines


def run_resumable(folder: str) -> bool:
    """Whether the run of a failed task can go on from where it stopped (`pangoloop resume`): its trees are still there."""
    state = resume.read_state(folder)
    workspace = (state or {}).get('workspace')
    return bool(state) and bool(workspace) and os.path.isdir(workspace) and not state.get('trees_released')


def resume_failed_run(queue: Queue, view: View, name: str, by: str, sentence: str, facts: dict) -> None:
    """The run of a failed task goes on (`pangoloop resume`, the nodes it accepted are kept) and the task is `running` again; the sentence and the
    facts are the event's. The caller has checked `run_resumable`."""
    ok, text = queue.resume_detached(name, task_type=view.facts.get('type'))
    if not ok:
        raise QueueError(f'the run {name} could not be resumed: {text}')
    if append_event(view.id, view.revision, 'running', by, sentence, dict({'run': name, 'resumes': view.facts.get('resumes', 0), 'recheck': None}, **facts),
                    expect=['failed']) is None:
        raise QueueError(f'the task {view.id} changed state meanwhile; the run {name} was resumed and is not watched')
    record(queue.root, view.id)


def rule_amend_test(queue: Queue, view: View, reason: str | None, by: str) -> list[str]:
    """`queue rule <id> --amend-test --reason ...`: a hidden test contradicts the card and nobody who may read it can say what to change. The
    ruling says what the test must do instead; the engine runs the re-seal step (`taskstages.reseal`: a writer of the hidden-test role amends
    the sealed set, a reader gives PASS or FAIL on the change) and, on PASS, replaces the sealed set; the coder and the manager never see the text.
    A task `waiting` on a request of its run: the open requests are answered with the ruling and the run goes on, so its hidden node runs again.
    A task `failed` after a run: the same run goes on from its kept trees, with the same result. On FAIL the set is as it was and the ask stays open."""
    task_id, facts = view.id, view.facts
    if not reason or not reason.strip():
        raise QueueError('--amend-test needs --reason: what must the test do instead?')
    reason = ' '.join(reason.split())
    if facts.get('type') != 'code':
        raise QueueError(f'--amend-test is for a code task: an experiment has no hidden test file; `queue rule {task_id} --retry` runs the task again')
    if view.state not in ('waiting', 'failed'):
        raise QueueError(f'the task {task_id} is {view.state}; --amend-test is for a task that waits on a request of its run or failed after a run')
    name = facts.get('run') if view.state == 'waiting' else facts.get('failed_run')
    if view.state == 'failed' and (not name or facts.get('reason_kind') == 'hidden_seen' or facts.get('merge')):
        raise QueueError(f'the task {task_id} failed, but not in a work run (the run is `{name or "none"}`; a held-back result or a merge is not what an '
                         'amended test changes): use `rule --retry` or the ruling that fits that failure')
    folder = os.path.join(queue.runs, name or '')
    if not name or not os.path.isdir(folder):
        raise QueueError(f'the run {name} of the task {task_id} is not in the runs folder; nothing to go on with: `queue rule {task_id} --retry`')
    if view.state == 'waiting' and status.engine_alive(folder):
        raise QueueError(f'the engine of the run {name} is still alive; amend the test after it stops')
    if view.state == 'failed' and not run_resumable(folder):
        raise QueueError(f'the trees of the run {name} are gone, so the same run cannot go on with an amended test; nothing was changed: `queue rule {task_id} --retry`')
    number = facts.get('amend_runs', 0) + 1
    append_event(task_id, view.revision, None, by, f'rule --amend-test: the re-seal run reseal-{view.key}-{number} starts, by {by}: {reason}', {'amend_runs': number})
    record(queue.root, task_id)
    captured: list = []
    try:
        outcome = taskstages.reseal(view.path, reason, number, queue.run_env(), captured)
    except Exception as error:   # noqa: BLE001 (a refusal, a git error, a lock: the reason is written whatever it is)
        sentence = ' | '.join(error.lines) if isinstance(error, taskstages.StageError) else f'{type(error).__name__}: {facts_text(error, 400)}'
        append_event(task_id, view.revision, None, by, f'rule --amend-test: refused or failed: {facts_text(sentence, 500)}; the sealed set is as it was', {'refused': True})
        record(queue.root, task_id)
        raise QueueError(f'rule --amend-test: {facts_text(sentence, 400)} (written to the task\'s events); the sealed set is as it was') from None
    entry = {'at': iso(time.time()), 'by': by, 'reason': reason, 'run': outcome.facts.get('run'), 'verdict': outcome.facts.get('verdict'),
             'files': outcome.facts.get('changed') or [], 'attempt': number}
    log = list(facts.get('amended_tests') or []) + [entry]
    if outcome.code:
        append_event(task_id, view.revision, None, by, f'rule --amend-test: the reader said FAIL; the sealed set is as it was and the ask stays open ({reason})',
                     {'amended_tests': log})
        record(queue.root, task_id)
        raise QueueError(f'the amendment of {task_id} did not pass its reader (run {entry["run"]}); the sealed set is as it was and the ask stays open; '
                         'say it differently with another `--amend-test`, or judge it otherwise (`--retry`, `--drop-test`)\n' + '\n'.join(outcome.lines))
    changed = ', '.join(entry['files']) or 'the set'
    try:   # the ruling, the verdict and the replacement, kept in the key's own manifest too (the file names are no secret)
        sealed.note_amended(view.key, {'at': entry['at'], 'by': by, 'reason': reason, 'run': entry['run'], 'verdict': 'PASS', 'files': entry['files']})
    except sealed.Refused:
        pass
    sentence = (f'rule --amend-test: the sealed set was amended by the ruling of {by} ({reason}); the reader said PASS; replaced: {changed} '
                f'(run {entry["run"]})')
    if view.state == 'failed':
        resume_failed_run(queue, view, name, by, sentence + f'; the run {name} goes on and its hidden node runs again', {'amended_tests': log})
        return [f'{task_id}: the sealed set is amended ({changed}); the reader said PASS', f'{task_id}: failed -> running; the run {name} goes on, '
                'its accepted nodes are kept and the hidden node runs again']
    append_event(task_id, view.revision, None, by, sentence, {'amended_tests': log})
    record(queue.root, task_id)
    note = (f'The coordinator ruled that a hidden test was wrong ({reason}). The engine amended the sealed tests as the ruling says and a reader passed the '
            'change; you cannot see them. Do not look for them. Run the project\'s own checks, finish your work, and the engine runs the hidden check again.')
    lines = [f'{task_id}: the sealed set is amended ({changed}); the reader said PASS']
    for request in requests.open_requests(folder):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out):
            code = requests.cmd_answer(folder, request['id'], note, abort=False, by=by if by in requests.BY_CHOICES else 'coordinator', err=err, unfreeze=None)
        if code:
            lines.append(f'the request {name}:{request["id"]} was not answered ({err.getvalue().strip() or code}): `queue answer {name}:{request["id"]} --text ...`')
        else:
            append_event(task_id, view.revision, None, by, f'answered the request {request["id"]} of {name} by the ruling', {'answered_request': request['id'], 'answered_run': name})
            lines.append(f'the request {name}:{request["id"]} is answered by the ruling')
    queue.load()
    fresh = queue.views[task_id]
    if fresh.state == 'waiting' and not requests.open_requests(folder):
        queue.resume_task(fresh, f'{by} amended the hidden test; the run goes on and its hidden node runs again', ('waiting',))
        lines.append(f'{task_id}: waiting -> running (the run {name} was resumed)')
    return lines


def rule(queue: Queue, task_id: str, drop_test: str | None, retry: bool, reason: str | None, by: str, accept: bool = False,
         accept_reading: bool = False, recheck: bool = False, accept_missed: bool = False, allow_write: list | None = None,
         amend_test: bool = False) -> list[str]:
    view = need(queue, task_id)
    if amend_test:
        return rule_amend_test(queue, view, reason, by)
    if allow_write is not None:
        return rule_allow_write(queue, view, allow_write, reason, by)
    if accept_missed:
        return rule_accept_missed(queue, view, reason, by)
    if accept_reading:
        return rule_accept_reading(queue, view, reason, by)
    if view.state != 'failed':
        raise QueueError(f'the task {task_id} is {view.state}; a ruling is for a failed task')
    if recheck:
        return rule_recheck(queue, view, reason, by)
    if accept:
        return rule_accept(queue, view, reason, by)
    if retry:
        if append_event(task_id, view.revision, 'ready', by, 'retry: ' + (reason or 'the next attempt'), dict({'retry': True, 'recheck': None}, **({'stale_tries': 0} if view.facts.get('stale_tries') else {})),
                        expect=['failed']) is None:
            raise QueueError(f'the task {task_id} changed state meanwhile; try again')
        record(queue.root, task_id)
        closed = close_requests(queue, view, 'queue rule --retry')
        return [f'{task_id}: failed -> ready; the next attempt is {view.facts.get("attempt", 1) + 1}', closed_line(closed)] + release_parked(queue)
    if not reason or not reason.strip():
        raise QueueError('--drop-test needs --reason: why is the test wrong?')
    started = {'dropped_test': drop_test, 'drop_reason': reason.strip()}
    tried = {'drop_attempt': drop_test, 'drop_reason': reason.strip()}

    def note(text: str, **more) -> None:
        append_event(task_id, view.revision, None, by, f'rule --drop-test {drop_test}: {text}', dict(tried, **more))
        record(queue.root, task_id)

    dropped = False
    try:
        ctx = taskstages.prepare(view.path)
        if ctx.task.type != 'code':
            raise QueueError('--drop-test is for a code task: an experiment has no hidden test file')
        name = view.facts.get('failed_run') or view.facts.get('run')
        folder = os.path.join(queue.runs, name or '')
        state = resume.read_state(folder)
        if state is None:
            raise QueueError(f'the run {name} is not in the runs folder; there is no result to check again')
        store_path = sealed.existing_store()
        try:
            held = sealed.key_files(store_path, view.key) if store_path else []
            last = bool(drop_test) and held == [sealed.relative_path(drop_test)]
        except sealed.Refused:
            last = False
        goes_on = last and run_resumable(folder)   # the last test: the same run goes on and its hidden node is accepted as unsealed by the ruling
        commit = None if goes_on else commit_work(state, name)
        if commit is None and not goes_on:
            raise QueueError(f'the run {name} left no work (no result commit and an empty workspace): there is nothing to check again; '
                             'use `rule --retry`')
        plan = final_plan(ctx)
        try:
            said = sealed.drop(view.key, drop_test, reason, allow_empty=last, unsealed=last)
        except sealed.Refused as refusal:
            raise QueueError(f'pangoloop sealed: {refusal}') from None
        dropped = True
        if last:
            started['unsealed_by_ruling'] = {'at': iso(time.time()), 'by': by, 'reason': reason.strip(), 'file': drop_test, 'run': name}
            said += '; it was the last test: the hidden check is unsealed by ruling'
        if goes_on:
            ok, text = queue.resume_detached(name, task_type=view.facts.get('type'))
            if not ok:
                raise QueueError(f'{said}; the run could not be resumed: {text}')
            if append_event(task_id, view.revision, 'running', by, f'rule: {drop_test} dropped, the last sealed test ({reason.strip()}); the hidden node is accepted '
                            f'as unsealed by ruling and the run {name} goes on (its review runs)',
                            dict({'run': name, 'resumes': view.facts.get('resumes', 0), 'recheck': None}, **started), expect=['failed']) is None:
                raise QueueError(f'the task {task_id} changed state meanwhile; the run {name} was resumed and is not watched')
            record(queue.root, task_id)
            return [said, f'{task_id}: failed -> running; the run {name} goes on from its kept trees, the hidden node is unsealed by ruling and the review runs']
        number = view.facts.get('rechecks', 0) + 1
        rname, rbranch = f'final-{view.key}-{number}', f'final/{view.key}-{number}'
        taskstages.refuse_taken_name(ctx, rname, rbranch, 'seal')
        labels = {'task': task_id, 'revision': view.revision, 'type': 'code', 'stage': 'run', 'attempt': view.facts.get('attempt', 1),
                  'recheck': 'yes'}
        captured: list = []
        code = taskstages.launch(ctx, plan, rname, rbranch, commit, labels, [], True, queue.run_env(), captured)
        if code:
            raise QueueError(f'{said}; the final checks did not start: ' + facts_text(' | '.join(captured), 400))
    except QueueError as error:
        note(('the test is dropped, but ' if dropped else 'refused: ') + facts_text(error, 500)
             + ('; the task is still failed: judge it again (`rule --retry`, or `rule --drop-test` for another file)' if dropped else ''),
             refused=True, dropped=dropped)
        raise
    except Exception as error:   # noqa: BLE001 (a git error, a lock, the slot: the reason is written whatever it is)
        note(f'{"the test is dropped, but " if dropped else ""}failed with {type(error).__name__}: {facts_text(error, 500)}',
             refused=True, dropped=dropped)
        raise QueueError(f'rule --drop-test failed with {type(error).__name__}: {facts_text(error, 300)} (written to the task\'s events)') from None
    if append_event(task_id, view.revision, 'running', by, f'rule: {drop_test} dropped ({reason.strip()}); the final checks run again on the '
                    f'same result ({rname})', {'run': rname, 'recheck': True, 'recheck_of': name, 'rechecks': number, 'resumes': 0,
                                               'result_commit': commit, 'result_branch': state.get('result_branch'),
                                               **started}, expect=['failed']) is None:
        note(f'the task changed state meanwhile; the final run {rname} started and is not watched', run=rname)
        raise QueueError(f'the task {task_id} changed state meanwhile; the final run {rname} started and is not watched')
    record(queue.root, task_id)
    return [said, f'{task_id}: failed -> running; the final checks run again on the commit {commit[:10]} ({rname})']


# ---------------------------------------------------------------- status, asks

def dispatcher_info() -> dict:
    path = os.path.join(queue_folder(), 'dispatcher.lock')
    info = load_json(path) if os.path.isfile(path) else None
    running = False
    if os.path.isfile(path):
        with open(path, 'a+') as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(handle, fcntl.LOCK_UN)
            except OSError:
                running = True
    return {'running': running, 'pid': (info or {}).get('pid') if running else None, 'started': (info or {}).get('started') if running else None}


def sealed_ruling_lines(item: dict) -> list[str]:
    """The words of the rulings that changed a task's sealed set: the hidden check unsealed because the last test was dropped, and the amendments."""
    found = []
    ruled = item.get('unsealed_by_ruling')
    if ruled:
        found.append(f'hidden tests: unsealed by ruling ({ruled.get("file")} was the last test; dropped by {ruled.get("by")}: {ruled.get("reason")})')
    for entry in item.get('amended_tests') or []:
        found.append(f'hidden tests: amended by ruling of {entry.get("by")} ({entry.get("verdict")}; {", ".join(entry.get("files") or []) or "no change"}): {entry.get("reason")}')
    return found


def widened_line(entry: dict) -> str:
    """The words of a ruling that widened a write scope, as status, the ledger and the page say them."""
    return f'write scope widened by {entry.get("by")}: {", ".join(entry.get("paths") or [])} ({entry.get("reason")})'


def iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def judge_advice(view: View) -> str:
    """The sentence of the `failed` ask that says how the main agent can judge a failed task."""
    facts = view.facts
    if facts.get('reason_kind') == 'hidden_seen' and facts.get('type') == 'experiment' and facts.get('outcome') == 'missed':
        return (f'Judge it: `queue rule {view.id} --accept --reason ...` accepts the finding about the hidden tests only; the outcome is missed, '
                f'and the ask `{view.id}:missed` follows for the decision about the result. `queue rule {view.id} --retry` runs the task again, '
                f'or `queue return {view.id} --reason ...` stops it (then submit a higher revision)')
    if facts.get('reason_kind') == 'hidden_seen':
        return (f'Judge it: `queue rule {view.id} --accept --reason ...` records that you accept the result and lets it merge, '
                f'`queue rule {view.id} --retry` runs the task again, or `queue return {view.id} --reason ...` stops it (then submit a higher revision)')
    return (f'Judge it: `queue rule {view.id} --drop-test <file> --reason ...`, `queue rule {view.id} --amend-test --reason ...` (the hidden test is wrong and '
            f'must do something else: the engine amends it, nobody reads it), `queue rule {view.id} --retry`'
            + (f', `queue rule {view.id} --recheck --reason ...` (the failed final checks again on the same result, no worker; at most {RECHECK_LIMIT} times)'
               if facts.get('recheckable') else '')
            + (f', `queue rule {view.id} --resume {facts["limit_stop"]["flag"]} N` (the same run goes on; its accepted nodes are kept)'
               if facts.get('limit_stop') else '')
            + (f', `queue rule {view.id} --resume` (the run a person stopped goes on; its accepted nodes are kept, the stopped node runs again)'
               if facts.get('human_stop') else '') + f', or `queue return {view.id} --reason ...`')


def asks_data(queue: Queue) -> list[dict]:
    """The open asks: requests of the runs of tasks that are not over, and the dispatcher's own."""
    if not queue.isolation_found:   # a command of its own (`queue asks`) reads the record; only the dispatcher runs a canary
        queue.isolation_tick(check=False)
    found = []
    clock = time.time()
    for item in requests.all_open_requests(queue.runs):
        folder = os.path.join(queue.runs, item['run'])
        task_id = taskstages.run_labels(folder).get('task')
        view = queue.views.get(task_id) if task_id else None
        if view is None or view.state in ('done', 'cancelled', 'returned'):
            continue
        asked_in = taskstages.run_labels(folder).get('revision')   # a run of an older revision is left behind: its request is no ask
        if asked_in is not None and str(asked_in) != str(view.revision):
            continue
        found.append({'id': f'{item["run"]}:{item["id"]}', 'kind': 'request', 'task': task_id, 'revision': view.revision, 'run': item['run'],
                      'request': item['id'], 'node': item['node'], 'for': item['for'], 'question': item['question'],
                      'asked_at': item['asked_at'], 'waited_seconds': item['waited_seconds'], 'run_live': item['run_live']})
    if queue.cfg.leftovers == 'wait' and any(view.state == 'ready' for view in queue.views.values()):
        reasons = queue.slot_leftover_reasons()
        number = queue.slot_leftovers()[0]
        if reasons:
            found.append({'id': f'slot-{number}:leftovers', 'kind': 'leftovers', 'task': None, 'revision': None, 'run': None, 'request': None, 'node': None,
                          'for': 'main-agent', 'asked_at': iso(time.time()), 'waited_seconds': None, 'run_live': None,
                          'question': reasons[0] + '. The ask closes by itself when nothing works in the tree any more'})
    held = [view for view in queue.ordered() if view.state not in ('done', 'cancelled', 'returned') and queue.isolation_reasons(view)]
    if held:   # one ask for the person, whatever the number of tasks it holds; it closes by itself when the boundary is proven
        found.append({'id': 'queue:isolation', 'kind': 'isolation', 'task': None, 'revision': None, 'run': None, 'request': None, 'node': None,
                      'for': 'person', 'asked_at': iso(time.time()), 'waited_seconds': None, 'run_live': None,
                      'question': '\n'.join(item['sentence'] for item in queue.isolation_found) + f'\nHeld by it: {", ".join(view.id for view in held)}. '
                                  'The ask closes by itself when every route is proven.'})
    pause = queue.pause_info()
    if pause and pause.get('ask'):
        began = load_json(os.path.join(queue_folder(), 'pause.json')) and pause.get('at')
        kind = pause.get('kind') or 'templates'
        found.append({'id': f'queue:{kind}', 'kind': kind, 'task': None, 'revision': None, 'run': None, 'request': None, 'node': None,
                      'for': 'main-agent', 'question': pause['ask'] + '\nThe queue is paused. Fix the project, then `pangoloop queue unpause`',
                      'asked_at': began, 'waited_seconds': None, 'run_live': None})
    for view in queue.ordered():
        facts = view.facts
        kind, question = None, None
        if view.state == 'failed' and not facts.get('judged'):
            kind, question = 'failed', f'{view.last.get("why")}. {judge_advice(view)}'
        elif view.state == 'held' and facts.get('reason_kind') == 'read_faults' and facts.get('read_faults'):
            kind, question = 'read-faults', readgate.ask_text(view.id, facts['read_faults'])
        elif reader_returned(view):
            kind, question = 'returned', readgate.returned_text(view.id, facts.get('reader'), reader_answer_of(view), facts.get('read_summary'),
                                                               queue.settings['read_gate'])
        elif card_returned(view):
            kind, question = 'returned', (facts.get('card_fault_text') or view.last.get('why') or '') + (
                f'\nThe queue started nothing for {view.id}. Fix the card or the template, then `queue submit` a higher revision of the card, '
                f'or `queue cancel {view.id}`')
        elif view.state == 'sealing' and facts.get('baseline_fault'):
            kind, question = 'baseline', (f'{facts["baseline_fault"]}\nThis is the project\'s fault, not the task\'s: the queue is paused and {view.id} is '
                                          'still waiting to be sealed. Fix the cause, then `pangoloop queue unpause`')
        elif view.state == 'verified' and facts.get('outcome') == 'missed' and not facts.get('judged') and not facts.get('accepted_missed'):
            kind, question = 'missed', f'the experiment ended with the outcome missed: merge the report only (`queue answer {view.id}:missed --text ...`), accept the whole result (`queue rule {view.id} --accept-missed --reason ...`), `queue return {view.id} --reason ...` or `queue cancel {view.id}`'
        elif view.state == 'merging' and facts.get('merge_failed') and not queue.stale_pending(view):
            kind, question = 'merge-failed', f'the merge failed: {facts.get("merge_error")}. Fix the cause, then `queue answer {view.id}:merge-failed --text ...` tries it again'
        elif view.state == 'merging' and facts.get('merge_waiting'):
            kind, question = 'merge-waiting', f'the merge waits: {facts.get("merge_waiting")} (tried again every {queue.settings["merge_retry_seconds"]:g} s)'
        if kind:
            began = view.state_since()
            found.append({'id': f'{view.id}:{kind}', 'kind': kind, 'task': view.id, 'revision': view.revision, 'run': facts.get('run'), 'request': None,
                          'node': None, 'for': 'main-agent', 'question': question, 'asked_at': iso(began),
                          'waited_seconds': round(clock - began, 1), 'run_live': None})
    for knot in queue.waiting_knots():
        members = [name for name, _ in knot]
        began = max(queue.views[name].state_since() for name in members)
        lines = [f'{name} waits: {" | ".join(reasons)}' for name, reasons in knot]
        advice = (f'Untie it: `queue return {members[0]} --reason ...` or `queue cancel {members[0]}` (or the same for another of them) takes one task out '
                  'of the wait, and the others go on')
        if any('write scope' in reason for _, reasons in knot for reason in reasons):
            advice += ('; or set `[queue] overlap = "merge"` (it needs `merge = "auto"`) so that tasks whose write scopes meet work side by side '
                       'and the merge stage checks them together')
        found.append({'id': f'{members[0]}:knot', 'kind': 'knot', 'task': members[0], 'revision': queue.views[members[0]].revision, 'run': None,
                      'request': None, 'node': None, 'for': 'main-agent',
                      'question': f'the tasks {", ".join(members)} wait for each other and none of them is in work, so none can ever start:\n'
                                  + '\n'.join(lines) + '\n' + advice + '. The ask closes by itself when the cycle is gone',
                      'asked_at': iso(began), 'waited_seconds': round(clock - began, 1), 'run_live': None})
    found.sort(key=lambda item: (item['asked_at'] or '9', item['id']))
    return found


def waits_for(queue: Queue, view: View) -> list[str]:
    if view.state in ('running', 'waiting') and view.facts.get('run') and not os.path.isdir(os.path.join(queue.runs, view.facts['run'])):
        return [f"the run's folder is not found: {view.facts['run']}"]
    if view.state == 'ready':
        return queue.blockers(view)
    if queue.gated(view):
        return queue.gate_reasons(view)
    if view.state == 'submitted':
        if queue.paused():
            return ['the queue is paused']
        if queue.isolation_reasons(view):
            return queue.isolation_reasons(view)
        if queue.reading_on() and queue.predecessor_edges(view):
            return [sentence for _, sentence in queue.predecessor_edges(view)]
        return [f'all {queue.settings["max_reading"]} reading places are taken'] if queue.reading_active() >= queue.settings['max_reading'] else []
    if reader_returned(view):
        return [f'a reader returned the card (`VERDICT: RETURN`): fix it and `queue submit` a higher revision, `queue rule {view.id} --accept-reading '
                '--reason ...` (the card stands) or `queue cancel` (see asks)']
    if card_returned(view):
        return [f'a section of the card reaches no worker, so nothing was started: fix the card or the template and `queue submit` a higher '
                f'revision, or `queue cancel {view.id}` (see asks)']
    if view.state == 'held' and view.facts.get('reason_kind') == 'read_faults':
        return [f'the readers found faults and `[queue] read_gate = "{(view.facts.get("read_faults") or {}).get("gate")}"` holds the task: '
                f'`queue return {view.id} --reason ...` or `queue rule {view.id} --accept-reading --reason ...` (see asks)']
    if view.state in ('verified', 'merging') and queue.merging_on() and queue.isolation_reasons(view):
        return queue.isolation_reasons(view)
    if view.state == 'verified' and not queue.merging_on():
        return [f'merge it by hand: `git merge --ff-only {view.facts.get("result_branch")}`, then `pangoloop queue done {view.id}`'
                if view.facts.get('result_commit') else f'nothing to merge (the run changed nothing); `pangoloop queue done {view.id}` closes it']
    if view.state == 'verified' and not queue.mergeable(view):
        return ['the experiment missed; it waits for a judgement (see asks)'] if view.facts.get('outcome') == 'missed' else []
    if view.state == 'sealing' and view.facts.get('baseline_wait'):
        return [queue.baseline_wait_sentence(view.facts['baseline_wait'].get('commit') or '?')]
    if view.state == 'sealing' and not queue.seal_run_exists(view):   # no run of its own now: it starts at the next pass that may start one
        stopped = view.facts.get('seal_failures')
        why = ('the queue is draining' if (queue.pause_info() or {}).get('drain') else 'the queue is paused') if queue.paused() else queue.type_hold(view)
        if why:
            return [f'its seal run {"ended without sealing and " if stopped else ""}is not going: {why}; it starts again when that is over']
    if view.state == 'merging' and view.facts.get('stale_check'):
        return [f'the merge did not pass on the tip; the dispatcher is checking whether its sealed tests still compile and still fail on the tip '
                f'{view.facts["stale_check"].get("tip", "?")[:10]} (since {iso(view.facts["stale_check"].get("since") or time.time())}); this can take minutes']
    if view.state == 'merging' and queue.stale_pending(view):
        return ['the merge did not pass on the tip; the dispatcher decides on its next pass whether to run the task again from the tip']
    if view.state == 'merging':
        return [view.facts.get('merge_waiting') or view.facts.get('merge_error') or 'merging'] if (
            view.facts.get('merge_waiting') or view.facts.get('merge_error')) else []
    return []


def checking_facts() -> dict | None:
    """The check of the project's commands that the running dispatcher has going now ({commit, since}), or None. The dispatcher is another
    process than the one that answers, so it leaves a small file; a file of a process that is not the running dispatcher is stale."""
    try:
        job = load_json(os.path.join(queue_folder(), 'baseline-job.json'))
        who = dispatcher_info()
        if isinstance(job, dict) and who['running'] and job.get('pid') == who['pid']:
            return {'commit': job.get('commit'), 'since': job.get('since')}
    except Exception:   # noqa: BLE001 (a status that cannot tell says nothing)
        pass
    return None


def baseline_facts(queue: Queue) -> dict | None:
    """Whether the project's commands passed on the current tip of the main branch (the cache of `task baseline`), or None when [tasks] names none."""
    from pangoloop import taskbaseline
    try:
        commands = taskbaseline.commands_of(queue.cfg)
        if not commands:
            return None
        tip = queue.tip()
        record = taskbaseline.read_cache(taskbaseline.cache_file(tip, commands))
        found = {'tip': tip, 'passed': record is not None, 'commands': len(commands), 'source': None, 'at': None, 'task': None, 'clean_checked': None,
                 'trees_exclude': [], 'checking': checking_facts()}
        if record is not None:
            found.update(source=record.get('source'), at=record.get('at'), task=record.get('task'),
                         clean_checked=record.get('clean_checked', record.get('source') != 'merge'), trees_exclude=list(record.get('trees_exclude') or []))
        return found
    except Exception:   # noqa: BLE001 (a status that cannot tell says nothing)
        return None


def merge_fault(queue: Queue) -> str | None:
    """With `merge = "auto"`: the sentence that says why every merge would be refused now (the project folder has no git identity for the
    merge commit), else None. Asked by `status` and at `serve` start, so that it is known before the first task is verified."""
    if not queue.merging_on():
        return None
    asked = getattr(importlib.import_module('pangoloop.taskmerge'), 'project_identity', None)
    if asked is None:   # a merge module of another make (the tests put a stand-in there): it says its own refusals
        return None
    try:
        asked(queue.root)
    except taskstages.StageError as fault:
        return ' '.join(fault.lines)
    return None


def status_data(queue: Queue) -> dict:
    """The answer of `queue status --json`. Each engine is asked about once for the whole answer (`resume.liveness_memo`)."""
    with resume.liveness_memo():
        return _status_data(queue)


def _status_data(queue: Queue) -> dict:
    queue.load()
    if not queue.isolation_found:   # a dispatcher in this process has looked already; `queue status` only reads the record
        queue.isolation_tick(check=False)
    listing = []
    for view in queue.ordered():
        last = view.events[-1]
        item = {'id': view.id, 'revision': view.revision, 'type': view.facts.get('type'), 'title': view.facts.get('title'),
                'state': view.state, 'since': iso(view.state_since()), 'attempt': view.facts.get('attempt'), 'run': view.facts.get('run'),
                'slot': None, 'depends_on': view.facts.get('depends_on') or [], 'write_scope': view.facts.get('write_scope') or [],
                'result_branch': view.facts.get('result_branch'), 'result_commit': view.facts.get('result_commit'),
                'held_from': view.facts.get('was') if view.state == 'held' else None,
                'outcome': view.facts.get('outcome') if view.facts.get('type') == 'experiment' else None,
                'rechecked': [entry for entry in view.facts.get('rechecked') or [] if entry.get('attempt') == view.facts.get('attempt', 1)] or None,
                'merge_checks_failed_once': view.facts.get('merge_checks_failed_once'),
                'accepted_missed': view.facts.get('accepted_missed'), 'acceptance': view.facts.get('acceptance'),
                'allowed_write': view.facts.get('allowed_write') or [],
                'unsealed_by_ruling': view.facts.get('unsealed_by_ruling'), 'amended_tests': view.facts.get('amended_tests') or [],
                'verified_by': view.facts.get('verified_by_run') if view.state in ('verified', 'merging', 'done') and view.facts.get('recheck_of') else None,
                'first_run': view.facts.get('recheck_of') if view.state in ('verified', 'merging', 'done') and view.facts.get('verified_by_run') else None,
                'held_reason': view.facts.get('hold_reason') if view.state == 'held' or view.facts.get('hold_at_end') else None,
                'waits_for': waits_for(queue, view),
                'readers': view.facts.get('read_readers') or None,
                'works_beside': queue.beside(view), 'stale_check': view.facts.get('stale_check') if view.state == 'merging' else None,
                'seal_base': view.facts.get('seal_base'), 'seal': queue.seal_of(view),
                'last_event': {'at': last['at'], 'state': last.get('state'), 'who': last.get('who'), 'why': last.get('why')}}
        item['node_limit_seconds'], item['node_limit_from'] = queue.node_limit_of(view.facts.get('type'))
        item['alive'], item['alive_at'] = sweep_alive(queue, view)   # processes the last run left, at the last sweep
        if view.state in ('running', 'waiting') and view.facts.get('run'):
            found = status.run_state(os.path.join(queue.runs, view.facts['run']))
            item['slot'] = (found['saved'] or {}).get('slot')   # a run whose folder is not there has none; `waits_for` says so
        listing.append(item)
    pause_info = queue.pause_info()
    return {'version': STATUS_VERSION, 'baseline': baseline_facts(queue), 'project': queue.root, 'queue': queue_folder(), 'dispatcher': dispatcher_info(),
            'paused': pause_info is not None, 'draining': bool(pause_info and pause_info.get('drain')),
            'held_types': [{'type': kind, 'by': info.get('by'), 'reason': info.get('reason'), 'since': info.get('at')}
                           for kind, info in sorted(queue.held_types().items())],
            'main_branch': queue.settings['main_branch'], 'main_branch_fault': taskstages.missing_branch(queue.root, queue.settings['main_branch']), 'max_running': queue.settings['max_running'],
            'read_gate': queue.settings['read_gate'], 'reading': queue.reading_active(), 'max_reading': queue.settings['max_reading'], 'sealing': queue.sealing_active(),
            'max_sealing': queue.settings['max_sealing'], 'merge': 'auto' if queue.merging_on() else 'off', 'merge_fault': merge_fault(queue),
            'overlap': 'merge' if queue.side_by_side() else 'order', 'stale_retries': queue.settings['stale_retries'],
            **({'overlap_note': '[queue] overlap = "merge" is set, but the merge stage does not work here, so tasks whose write scopes meet are ordered '
                                'as with "order"'} if queue.settings['overlap'] == 'merge' and not queue.side_by_side() else {}),
            'running': sum(1 for item in listing if item['state'] == 'running'), 'asks': asks_data(queue), 'tasks': listing,
            'isolation': {'mode': queue.cfg.isolation['mode'], 'sentences': [item['sentence'] for item in queue.isolation_found]},
            **parked_data(queue)}


def add_owner_facts(queue: Queue, data: dict) -> dict:
    """`queue status` (text and --json): each task gets `timing`, `judged` and `retries` (pangoloop/queuedata.py `owner_facts`)."""
    from pangoloop import queuedata
    with resume.liveness_memo():
        return queuedata.add_owner_facts(queue, data)


def owner_lines(item: dict) -> list[str]:
    """The lines of the text status that belong to the owner's comparison: the time and tokens of the task's latest revision, the
    `[judged]` items with what the acceptor saw, and the check retries of its last run."""
    lines = []
    shown = (item.get('timing') or [{}])[-1].get('line')
    if shown:
        lines.append(shown)
    if item.get('judged'):
        lines.append('for the owner (judged, seen by the acceptor):')
        for found in item['judged']:
            lines.append(f"  {found.get('item') or '?'}: {facts_text(str(found.get('saw') or 'no sentence kept'), 200)}"
                         + (f" (observation {', '.join(str(one) for one in found['observations'])})" if found.get('observations') else ''))
    retries = item.get('retries')
    if retries and retries.get('count'):
        lines.append(f"retries: {retries['count']}" + (f" (passed on retry: {', '.join(retries['passed_on_retry'])})" if retries.get('passed_on_retry') else ''))
    for wrong in (item.get('timing') or [{}])[-1].get('who_was_wrong') or []:
        lines.append('wrong: ' + (f"requirement {wrong['item']}" if wrong['source'] == 'acceptance' else f"review of {wrong['node']}") + f": {wrong['who']}")
    return lines


def page_data(queue: Queue, now: float | None = None) -> dict:
    """`status_data` with what a browser page needs added (pangoloop/queuedata.py says every rule): for each task its `events`, `stages`,
    `runs`, `limit`, `stop`, `ask_ids` and `blocks`; and `plain_runs`, `totals`, `timeline` and `as_of`. `queue status --json --full` and
    `GET /api/queue` give it. `now` is for tests."""
    from pangoloop import queuedata
    with resume.liveness_memo():   # one question per engine for the whole document, the runs' part included
        return queuedata.build(queue, status_data(queue), now)


def document(runs: str | None = None) -> dict:
    """The page's document for the project of the environment: `{"queue": null}` when the project has no queue folder or no task was ever
    submitted (or there is no project), else `page_data`. `runs` is the runs folder the caller reads (the page's own, which a variable of
    its own may move)."""
    try:
        root = taskstages.project_root()
    except taskstages.StageError:
        return {'queue': None}
    if not task_ids():
        return {'queue': None}
    queue = Queue(root)
    if runs:
        queue.runs = runs
    return page_data(queue)


def release_parked(queue: Queue) -> list[str]:
    """`[paths] trees = "slot"`: a parked slot keeps the trees of a run that did not end verified, for a `resume` or a `rule --drop-test`.
    When the judgement makes them useless, the slot is freed the way `cleanup --workspace` frees it, and an event of the task says so. A
    parked run is wanted while its task is in the revision the run was made for and in a state that can still use it (running, waiting,
    failed, held, verified, merging, or a state this function does not know); it is not wanted when the task is ready again (the next
    attempt starts from the base), cancelled, returned or done, or when a higher revision was submitted. A run that is no task's (no
    task label) is never touched. Returns the sentences."""
    said = []
    queue.load()
    for item in slots.parked_slots(queue.runs):
        if item['held']:
            continue
        folder = os.path.join(queue.runs, item['run'])
        state = resume.read_state(folder)
        if not state or state.get('trees') != 'slot' or state.get('trees_released'):
            continue
        labels = taskstages.run_labels(folder)
        task_id = labels.get('task')
        if not task_id:
            continue
        view = queue.views.get(task_id)
        same = view is not None and str(view.revision) == str(labels.get('revision'))
        if same and view.state not in ('ready', 'cancelled', 'returned', 'done'):
            continue
        if (same and view.state == 'ready' and view.facts.get('run') != item['run'] and view.facts.get('failed_run') != item['run']
                and labels.get('stage') != 'merge'):
            continue   # a run that is not the one the judgement is about (a merge run is: the task went on from its failure, and nothing resumes it)
        code, lines, errors = lifecycle.cleanup(folder, workspace=True)
        if code:
            continue
        why = ('its task was returned for a new attempt' if same and view.state == 'ready' else
               f'its task is {view.state}' if same else 'a higher revision of its task was submitted')
        sentence = (f'the parked slot {item["slot"]} of the run {item["run"]} is freed: {why}, so its trees are cleaned in place '
                    '(kept for the next run in the slot, not deleted)')
        revision = view.revision if view is not None and same else (int(labels['revision']) if str(labels.get('revision', '')).isdigit() else None)
        if revision is not None:
            append_event(task_id, revision, None, 'dispatcher', sentence, {'slot_freed': item['slot'], 'run': item['run']})
            record(queue.root, task_id)
        queue.say(f'{task_id}: {sentence}')
        said.append(sentence)
    return said


def parked_data(queue: Queue) -> dict:
    """{'parked_slots': [...]} when a run keeps the trees of a slot with no process in it (`[paths] trees = "slot"`: a run that did not end
    verified, or was stopped or killed); {} otherwise, so that the default mode prints what it always did."""
    parked = [item for item in slots.parked_slots(queue.runs) if not item['held']]
    return {'parked_slots': parked} if parked else {}


def queue_branch(data: dict) -> str:
    return data.get('main_branch') or 'the main branch'


def show_status(data: dict) -> list[str]:
    lines = []
    who = data['dispatcher']
    lines.append(f'queue {data["queue"]}: dispatcher ' + (f'running (pid {who["pid"]})' if who['running'] else 'not running (`pangoloop queue serve`)')
                 + ('; PAUSED' if data['paused'] else '') + ('; draining' if data['draining'] else '')
                 + f'; {data["running"]} of {data["max_running"]} places used; reading {data["reading"]} of {data["max_reading"]}'
                 + f'; sealing {data["sealing"]} of {data["max_sealing"]}; merge {data["merge"]}; overlap {data.get("overlap", "order")}')
    for item in data.get('held_types') or []:
        lines.append(f'held type: {item["type"]}, by {item["by"]} since {item["since"]}' + (f': {item["reason"]}' if item.get('reason') else '')
                     + ' (no task of it is started; `queue release --type ' + item['type'] + '`)')
    if data.get('overlap_note'):
        lines.append('overlap: ' + data['overlap_note'])
    if data.get('merge_fault'):
        lines.append('merge: every merge will be refused until this is set: ' + data['merge_fault'])
    for sentence in (data.get('isolation') or {}).get('sentences', []):
        lines.append('isolation: ' + sentence)
    if data['asks']:
        lines.append(f'open asks ({len(data["asks"])}):')
        for ask in data['asks']:
            first = (ask['question'].strip().splitlines() or [''])[0]
            lines.append(f'  {ask["id"]}  [{ask["kind"]}, for {ask["for"]}, waited {ask["waited_seconds"] or 0:g}s]  {facts_text(first, 200)}')
    running = [item for item in data['tasks'] if item['state'] in ('running', 'waiting')]
    if running:
        lines.append('running:')
        for item in running:
            lines.append(f'  {item["id"]} r{item["revision"]}  {item["state"]}  run {item["run"]}  slot {item["slot"] if item["slot"] is not None else "-"}'
                         f'  attempt {item["attempt"]}  since {item["since"]}')
    if data.get('parked_slots'):
        lines.append('parked slots (a run keeps its trees there; `pangoloop resume <run>` takes the slot again, `pangoloop cleanup <run> --workspace` frees it):')
        for item in data['parked_slots']:
            lines.append(f'  slot {item["slot"]}  run {item["run"]}  since {item.get("since") or "?"}')
    lines.append('tasks:')
    if not data['tasks']:
        lines.append('  (none)')
    for state in ('submitted', 'reading', 'blocked', 'sealing', 'ready', 'running', 'waiting', 'verified', 'merging', 'held', 'failed', 'returned', 'cancelled', 'done'):
        for item in [item for item in data['tasks'] if item['state'] == state]:
            word = state + ((' (missed, accepted)' if item.get('accepted_missed') else ' (missed)') if state == 'verified' and item.get('outcome') == 'missed' else '')   # an experiment that missed is not read as a success
            if state == 'verified' and item.get('rechecked') and item['rechecked'][-1].get('result') == 'passed':
                word += ' (rechecked)'   # the final checks failed once and passed on the same result by a ruling
            lines.append(f'  {item["id"]} r{item["revision"]}  {word:<9} since {item["since"]}  {facts_text(item["last_event"]["why"] or "", 140)}')
            if item.get('seal_base'):
                lines.append(f'      sealed on {item["seal_base"][:10]}')
            lines += [f'      {text}' for text in owner_lines(item)]
            for allowed in item.get('allowed_write') or []:
                lines.append(f'      {widened_line(allowed)}')
            for line in sealed_ruling_lines(item):
                lines.append(f'      {line}')
            if item.get('accepted_missed') and state in ('verified', 'merging', 'done'):
                lines.append(f'      outcome missed; the whole result accepted by {item["accepted_missed"].get("by")}: {item["accepted_missed"].get("reason")}')
            if item.get('acceptance'):
                lines.append('      ' + acceptor.summary_line(item['acceptance']))
            if item.get('verified_by') and item.get('first_run') and item['verified_by'].startswith('final-'):   # the first run stays as it ended
                lines.append(f'      verified by {item["verified_by"]}; the first run {item["first_run"]} ended not verified')
            if item.get('alive') is not None:
                lines.append(f'      alive: {item["alive"]} (processes of the last run still found at the sweep of {item.get("alive_at")})')
            for reason in item['waits_for']:
                lines.append(f'      waits: {facts_text(reason, 200)}')
            if state != 'done':
                for label, found in (item.get('readers') or {}).items():
                    lines.append(f'      read: {preflight.fault_line(label, found)}')
            for other in item.get('works_beside') or []:
                lines.append(f'      beside: works beside {other["task"]} ({other["state"]}): `{other["mine"]}` and `{other["theirs"]}` may touch the same files')
            if item.get('stale_check'):
                lines.append(f'      stale check: going on for the tip {item["stale_check"].get("tip", "?")[:10]}')
    base = data.get('baseline')
    if data.get('main_branch_fault'):
        lines.append('baseline: not known: ' + data['main_branch_fault'])
    elif base is None:
        lines.append('baseline: [tasks] names no command, so nothing is checked on the main branch')
    elif not base['passed']:
        lines.append(f'baseline: not checked yet on {queue_branch(data)} {base["tip"][:10]}; the dispatcher checks it in a thread before a task is '
                     'sealed on it (`pangoloop task baseline` runs the commands now)')
    else:
        when = f' at {base["at"]}' if base.get('at') else ''
        if base.get('source') == 'merge':
            who = f' of {base["task"]}' if base.get('task') else ''
            lines.append(f'baseline: passed on {queue_branch(data)} {base["tip"][:10]}: the merge{who} checked the merged tree{when}; '
                         'whether the checks leave the tree clean was not checked')
        else:
            lines.append(f'baseline: passed on {queue_branch(data)} {base["tip"][:10]}: a full check (the commands ran on a copy and left it clean){when}')
        if base.get('trees_exclude'):
            lines[-1] += '; the trees did not hold ' + ', '.join(base['trees_exclude']) + ' ([paths] trees_exclude)'
    if base and base.get('checking'):
        lines[-1] += f'; a check of {(base["checking"].get("commit") or "?")[:10]} is going on in the dispatcher now (since {base["checking"].get("since")})'
    return lines


def wait_for_asks(queue: Queue, poll: float = 2.0, timeout: float | None = None) -> list[dict] | None:
    """`queue asks --wait`: the open asks as soon as there is at least one (at once when some are open), or None when `timeout` seconds
    pass first. The loop is `requests.poll_until`, the one `requests wait` uses; the queue is read afresh each time and nothing in it
    is written, so it works with or without a dispatcher."""
    def look():
        queue.load()
        return asks_data(queue) or None
    return requests.poll_until(look, poll, timeout)


def asks_lines(items: list[dict]) -> list[str]:
    if not items:
        return ['(no open asks)']
    lines = []
    for ask in items:
        lines.append(f'{ask["id"]}  task {ask["task"] or "-"}  {ask["kind"]}  for {ask["for"]}  waited {ask["waited_seconds"] or 0:g}s')
        lines += ['    ' + line for line in (ask['question'].strip().splitlines() or [''])[:6]]
    return lines


# ---------------------------------------------------------------- answer

def answer(queue: Queue, ask: str, text: str | None, abort: bool, reason: str | None, unfreeze: list[str], by: str) -> list[str]:
    queue.load()
    task_part, _, tail = ask.rpartition(':')
    if not task_part:
        raise QueueError(f'{ask!r} is not an ask id: ids look like `<run>:<request>` (a run\'s request) or `<task>:failed` (see `pangoloop queue asks`)', 2)
    if tail == 'knot':
        raise QueueError(f'{ask} is the dispatcher\'s own ask about tasks that wait for each other; there is nothing to answer. Take one of them out of '
                         'the wait (`queue return`, `queue cancel`, or a setting the ask names): it closes by itself when the cycle is gone')
    if tail == 'read-faults':
        raise QueueError(f'{ask} is the dispatcher\'s ask about faults the readers found in the card; it is not answered with text. '
                         f'`queue return {task_part} --reason ...` (fix the card, submit a higher revision) or '
                         f'`queue rule {task_part} --accept-reading --reason ...` (the card stands) ends it')
    if tail == 'returned':
        raise QueueError(f'{ask} is the dispatcher\'s ask about a task a reader returned; it is not answered with text. Fix the card and '
                         f'`queue submit` a higher revision, or `queue rule {task_part} --accept-reading --reason ...` (the card stands), or '
                         f'`queue cancel {task_part}` ends it')
    if tail in ASK_KINDS:
        view = queue.views.get(task_part)
        if view is None or ask not in [item['id'] for item in asks_data(queue)]:
            raise QueueError(f'no open ask {ask}; `pangoloop queue asks` lists them')
        if not text or not text.strip():
            raise QueueError('the judgement needs --text: say what you decided')
        facts = {'judged': tail, 'answer': text.strip()}
        if tail == 'merge-failed':
            facts.update(merge_failed=False, retry_at=0)
        append_event(view.id, view.revision, None, by, f'judged {tail}: {text.strip()}', facts)
        record(queue.root, view.id)
        return [f'recorded your judgement of {ask}']
    folder = os.path.join(queue.runs, task_part)
    task_id = taskstages.run_labels(folder).get('task') if os.path.isdir(folder) else None
    view = queue.views.get(task_id) if task_id else None
    if view is None:
        raise QueueError(f'no run {task_part} of a task in the queue; `pangoloop queue asks` lists the open asks')
    if abort and text is None:
        text = 'ABORT\n' + (reason + '\n' if reason else '')
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out):
        code = requests.cmd_answer(folder, tail, text, abort=abort, by=by if by in requests.BY_CHOICES else 'coordinator', err=err,
                                   unfreeze=unfreeze)
    if code:
        raise QueueError(err.getvalue().strip() or f'the answer was refused (status {code})')
    append_event(view.id, view.revision, None, by, f'answered the request {tail} of {task_part}', {'answered_request': tail, 'answered_run': task_part})
    lines = [line for line in out.getvalue().splitlines() if line.strip()]
    queue.load()
    view = queue.views[view.id]
    if view.state == 'waiting' and not status.engine_alive(folder):
        if requests.open_requests(folder):
            lines.append('the run waits for its other open requests')
        else:
            queue.resume_task(view, f'{by} answered the request {tail}; the run goes on', ('waiting',))
            lines.append(f'{view.id}: waiting -> running (the run {task_part} was resumed)')
    record(queue.root, view.id)
    return lines


def retry(queue: Queue, ask: str, note: str | None, by: str) -> list[str]:
    """`queue retry <ask>`: `requests retry` for the request of a task's run. The dispatcher's own asks are not a worker's request and
    are refused."""
    queue.load()
    task_part, _, tail = ask.rpartition(':')
    if not task_part:
        raise QueueError(f'{ask!r} is not an ask id: ids look like `<run>:<request>` (a run\'s request); see `pangoloop queue asks`', 2)
    if tail in ASK_KINDS or tail in ('knot', 'read-faults', 'returned') or task_part == 'queue':
        raise QueueError(f'{ask} is the dispatcher\'s own ask, not the request of a worker, so there is nothing to retry; '
                         'answer it with `pangoloop queue answer`', 1)
    folder = os.path.join(queue.runs, task_part)
    task_id = taskstages.run_labels(folder).get('task') if os.path.isdir(folder) else None
    view = queue.views.get(task_id) if task_id else None
    if view is None:
        raise QueueError(f'no run {task_part} of a task in the queue; `pangoloop queue asks` lists the open asks')
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out):
        code = requests.cmd_retry(folder, tail, note, err=err, out=out)
    if code:
        raise QueueError(err.getvalue().strip() or f'the retry was refused (status {code})', 2 if code == 2 else 1)
    append_event(view.id, view.revision, None, by, f'retried the request {tail} of {task_part}' + (f': {note}' if note else ''),
                 {'retried_request': tail, 'retried_run': task_part})
    record(queue.root, view.id)
    return [line for line in out.getvalue().splitlines() if line.strip()]


# ---------------------------------------------------------------- the dispatcher

def start_hook(root: str, cfg) -> EventHook | None:
    """The thread of `[hooks] on_event` for this dispatcher (None without the table); every event this process appends is given to it."""
    global EVENT_SINK
    command = cfg.hooks.get('on_event')
    if not command:
        EVENT_SINK = None
        return None
    hook = EventHook(root, command, cfg.hooks['timeout_seconds'])
    EVENT_SINK = hook.push
    return hook


def stop_hook(hook: EventHook | None) -> None:
    global EVENT_SINK
    EVENT_SINK = None
    if hook is not None:
        hook.close()


def serve(queue: Queue, once: bool, tick: float | None = None) -> int:
    folder = queue_folder()
    os.makedirs(folder, exist_ok=True)
    handle = open(os.path.join(folder, 'dispatcher.lock'), 'a+')
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.seek(0)
        held = None
        try:
            held = json.loads(handle.read() or 'null')
        except ValueError:
            pass
        who = f'pid {held["pid"]}, started {held["started"]}' if isinstance(held, dict) and 'pid' in held else 'its details are unknown'
        print(f'pangoloop queue: a dispatcher is running for this project already ({who}); only one runs. Stop it, or use `pangoloop queue status`.',
              file=sys.stderr)
        handle.close()
        return 1
    handle.seek(0)
    handle.truncate()
    json.dump({'pid': os.getpid(), 'started': now()[0]}, handle)
    handle.flush()
    stopping = []
    signal.signal(signal.SIGTERM, lambda *_: stopping.append(1))
    seconds = tick if tick is not None else queue.settings['tick_seconds']
    hook = start_hook(queue.root, queue.cfg)
    try:
        for sentence in check_templates_at_start(queue):
            print('pangoloop queue: ' + sentence, flush=True)
        fault = merge_fault(queue)
        if fault:
            print('pangoloop queue: every merge will be refused until this is set: ' + fault, flush=True)
        try:   # the boundary around workers, at the start: the sentence for a route that is not proven, and (required) its canary
            queue.isolation_tick()
            for item in queue.isolation_found:
                print('pangoloop queue: ' + item['sentence'], flush=True)
        except Exception as error:   # noqa: BLE001
            print(f'pangoloop queue: isolation check: {type(error).__name__}: {facts_text(error, 300)}', file=sys.stderr, flush=True)
        while True:
            for line in queue.tick():
                print(line, flush=True)
            info = queue.pause_info()
            if info and info.get('drain') and not queue.baseline_busy() and not any(
                    (view.state in ('running', 'merging') or (view.state == 'reading' and view.facts.get('read_result')) or (view.state == 'sealing' and os.path.isdir(os.path.join(queue.runs, taskstages.run_names(view.task, view.facts.get('seal_attempt', 1), 'seal')[0]))))
                    for view in queue.views.values()):
                print('drained: nothing runs', flush=True)
                return 0
            if once or stopping:
                if stopping:   # a stop does not wait for a check of the baseline: it is of no use to a process that ends (`--once` waits, for tests)
                    queue.cancel_baseline()
                queue.wait_merges()
                queue.wait_isolation()
                return 0
            end = time.time() + seconds
            while time.time() < end and not stopping:   # a stop is seen within a fifth of a second, not after the tick
                time.sleep(min(0.2, max(0.0, end - time.time())))
            if stopping:
                queue.cancel_baseline()
                queue.wait_merges()
                return 0
            queue.cfg = config.load()
            queue.settings = queue.cfg.queue
            if (queue.cfg.hooks['on_event'], queue.cfg.hooks['timeout_seconds']) != (getattr(hook, 'command', None), getattr(hook, 'timeout', None)):
                stop_hook(hook)
                hook = start_hook(queue.root, queue.cfg)
    finally:
        stop_hook(hook)
        handle.close()


# ---------------------------------------------------------------- the ledger

def sql_text(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def ledger(queue: Queue) -> dict:
    sync_tables(queue.root)
    file = store.db_path(queue.runs)
    if file is None:
        raise QueueError('the record of runs is turned off (PANGOLOOP_DB or [paths] db is "none"); the ledger reads it')
    where = f'project = {sql_text(queue.root)}'

    def rows(sql: str) -> list[dict]:
        columns, found, _ = store.query(file, sql, 100000)
        return [dict(zip(columns, item)) for item in found]

    per_task = []
    for item in rows(f'SELECT id, revision, state, outcome, attempts, seconds_in, runs, sessions, cost_usd, cost_partial, cost_known_usd, '
                     f'model_sessions, sessions_without_cost, cost_seal_usd, cost_run_usd, cost_merge_usd, '
                     f'cost_estimated_usd, repair_rounds, seconds_seal, seconds_run, seconds_merge FROM v_tasks WHERE {where} '
                     f'ORDER BY first_at, id, revision'):
        spent = json.loads(item.pop('seconds_in') or '{}')
        item['seconds_in'] = spent
        item['seconds'] = round(sum(spent.values()), 1)
        view = queue.views.get(item['id'])
        facts = view.facts if view is not None and view.revision == item['revision'] else {}
        verified = facts.get('verified_by_run') if str(facts.get('verified_by_run') or '').startswith('final-') else None   # a ruling's final run proved the result
        item['verified_by'], item['first_run'] = verified, facts.get('recheck_of') if verified else None
        item['accepted_missed'] = facts.get('accepted_missed')
        item['allowed_write'] = facts.get('allowed_write') or []
        item['unsealed_by_ruling'] = facts.get('unsealed_by_ruling')
        item['amended_tests'] = facts.get('amended_tests') or []
        item['experiment_outcome'] = facts.get('outcome') if facts.get('type') == 'experiment' else None   # `outcome` of the row is how the task ended
        per_task.append(item)
    by_outcome: dict = {}
    for item in per_task:
        key = item['outcome'] or item['state']
        by_outcome[key] = by_outcome.get(key, 0) + 1
    known = [item['cost_usd'] for item in per_task if item['cost_usd'] is not None]
    partial = [item for item in per_task if item['cost_usd'] is None and item['cost_partial']]
    unknown = [item for item in per_task if item['cost_usd'] is None and not item['cost_partial'] and (item['model_sessions'] or 0) > 0]
    dropped = rows(f"SELECT id, revision, at, COALESCE(json_extract(facts, '$.dropped_test'), json_extract(facts, '$.drop_attempt')) AS file, json_extract(facts, '$.drop_reason') AS reason "
                   f"FROM task_events WHERE {where} AND (json_extract(facts, '$.dropped_test') IS NOT NULL OR json_extract(facts, '$.dropped') = 1) ORDER BY at")
    by_stage: dict = {}
    for item in per_task:
        for state, seconds in item['seconds_in'].items():
            by_stage[state] = round(by_stage.get(state, 0) + seconds, 1)
    return {'version': LEDGER_VERSION, 'project': queue.root, 'tasks_by_outcome': by_outcome, 'tasks': per_task,
            'unpriced_route_models': costs.unpriced_route_models(queue.cfg),
            'totals': {'tasks': len(per_task), 'cost_usd': round(sum(known), 6) if known else None,
                       'tasks_with_known_cost': len(known), 'tasks_with_partial_cost': len(partial),
                       'tasks_with_unknown_cost': len(unknown), 'tasks_without_known_cost': len(partial) + len(unknown),
                       'cost_known_part_of_partial_usd': (round(sum(item['cost_known_usd'] or 0 for item in partial), 6) or None) if partial else None,
                       'sessions_without_cost': sum(item['sessions_without_cost'] or 0 for item in per_task),
                       'repair_rounds': sum(item['repair_rounds'] or 0 for item in per_task), 'seconds_by_state': by_stage,
                       'dropped_tests': len(dropped)},
            'dropped_tests': dropped}


def money(value) -> str:
    return '-' if value is None else f'${value:.4f}'


def cost_text(item: dict) -> str:
    """A task's cost as the rule says: a total only when every model session has a cost; a partial sum is said to be one."""
    if item['cost_usd'] is not None:
        return f'${item["cost_usd"]:.4f}'
    if item['cost_partial']:
        known = f'at least ${item["cost_known_usd"]:.4f}' if item['cost_known_usd'] else 'not known'   # a known part of 0 says nothing
        return f'{known} ({item["sessions_without_cost"]} of {item["model_sessions"]} model sessions without a cost)'
    return 'not known' if (item['model_sessions'] or 0) > 0 else '-'


def show_ledger(data: dict) -> list[str]:
    totals = data['totals']
    lines = [f'{totals["tasks"]} task revisions: ' + ', '.join(f'{count} {name}' for name, count in sorted(data['tasks_by_outcome'].items()))]
    lines.append('cost: ' + ('not known' if totals['cost_usd'] is None else f'${totals["cost_usd"]:.4f}')
                 + f' ({totals["tasks_with_known_cost"]} tasks with a known cost'
                 + (f'; {totals["tasks_with_partial_cost"]} partial: '
                    + (f'at least ${totals["cost_known_part_of_partial_usd"]:.4f}' if totals['cost_known_part_of_partial_usd'] else 'no part known')
                    + f', {totals["sessions_without_cost"]} model sessions without a cost' if totals['tasks_with_partial_cost'] else '')
                 + (f'; {totals["tasks_with_unknown_cost"]} not known' if totals['tasks_with_unknown_cost'] else '') + ')'
                 + f'; repair rounds {totals["repair_rounds"]}; dropped tests {totals["dropped_tests"]}')
    if totals['tasks_without_known_cost']:
        lines.append('a cost is known only when every model session has one: give dollars per million tokens by model id in [prices] of '
                     'pangoloop.toml (a run with no model session costs nothing and says nothing about the others)')
        missing = data.get('unpriced_route_models') or []
        if missing:
            lines.append('no price for the model' + ('s' if len(missing) > 1 else '') + ' of the routes: ' + costs.missing_key_text(missing))
    if totals['seconds_by_state']:
        lines.append('time by stage (s): ' + ', '.join(f'{name} {value:g}' for name, value in totals['seconds_by_state'].items()))
    for item in data['tasks']:
        lines.append(f'  {item["id"]} r{item["revision"]}  {item["outcome"] or item["state"]:<10} {item["seconds"]:g}s  cost {cost_text(item)} '
                     f'(seal {money(item["cost_seal_usd"])}, run {money(item["cost_run_usd"])}, merge {money(item["cost_merge_usd"])})'
                     f'  repairs {item["repair_rounds"] if item["repair_rounds"] is not None else "-"}  attempts {item["attempts"] or "-"}'
                     + (f'  verified by {item["verified_by"]}; the first run {item["first_run"]} ended not verified' if item.get('verified_by') else '')
                     + (f'  outcome missed; the whole result accepted by {item["accepted_missed"].get("by")}: {item["accepted_missed"].get("reason")}' if item.get('accepted_missed') else '')
                     + ''.join(f'  {widened_line(entry)}' for entry in item.get('allowed_write') or [])
                     + ''.join(f'  {line}' for line in sealed_ruling_lines(item)))
    for item in data['dropped_tests']:
        lines.append(f'  dropped test: {item["file"]} of {item["id"]} r{item["revision"]} ({item["at"]}): {item["reason"]}')
    return lines


# ---------------------------------------------------------------- the command line

HELP = '''usage: pangoloop queue <command> [options]

Many tasks at once: a queue kept in files under .pangoloop/queue/, a dispatcher that calls no model, and the commands of the main agent.
Every command that changes something takes --by <name> (default main-agent), which is recorded in the task's events.

  submit <task file>            check the file, put it into the queue (state submitted); a returned, failed or cancelled task is submitted
                                again with a higher `revision`
                                (an id in any other state is refused with its revision and state: `return` or `cancel` it first)
  status [--json [--full]]      open asks, running tasks with their run and slot, then every task by state with its last event;
                                --full (with --json) adds each task's history, stages and runs, and the totals and lanes (for a page)
  asks [--json]                 what waits for an answer: the requests of the runs, and the dispatcher's own asks (a failed task, an
                                experiment that missed, a merge that waits or failed, faults the readers found when `read_gate` stops a task)
  asks --wait [--timeout N] [--poll S] [--json]
                                the same, but blocks until at least one ask is open (returns at once when some are); with --timeout the
                                wait ends after N seconds with exit 3 and one line saying no ask appeared. It only reads
  answer <ask> --text TEXT | --file F | --abort [--reason R] [--unfreeze PATH]...
                                answer a run's request (as `requests answer`), or record a judgement of a dispatcher ask
  retry <ask> [--note TEXT]     make the node of a run's request try again with a fresh worker, instead of answering it (as `requests retry`;
                                the dispatcher's own asks cannot be retried)
  hold --type <type> [--reason TEXT] | release --type <type>
                                hold a task type: no task of it is started (no read, seal or work run) while it stands, a task of it submitted
                                later is covered too; a run that goes, a merge and the tasks of other types are not touched
  hold <id> [--reason TEXT] | release <id>   a held task does not start (the reason is recorded and shown by `status`); a verified held task does not merge; held while running, the task is held when its
                                run ends verified (`release` before that takes the mark back)
  return <id> --reason TEXT     stop its run; state returned; a higher revision starts afresh
  rule <id> --drop-test <file> --reason TEXT
                                a failed task whose hidden test was wrong: remove that file from the sealed set and run the final checks
                                again on the same result; when it was the last sealed test the hidden check is `unsealed by ruling` and
                                the same run goes on (its review runs)
  rule <id> --amend-test --reason TEXT
                                a task that waits on a request of its run, or failed, because a hidden test contradicts the card: REASON says what the
                                test must do instead; the engine has a writer amend the sealed set and a reader pass the change (nobody who
                                works on the task sees the tests), replaces the set on PASS, and the hidden node runs again; on FAIL the ask stays open
  rule <id> --recheck --reason TEXT
                                a failed task whose final checks (the script node `final`: the project's checks, then the hidden tests) failed and
                                every node before it passed: they run again on the same result (the same commit, no worker, no other node); at
                                most twice for one attempt. A failure in a worker node, the review, a repaired acceptance node or the hidden tests
                                is refused with a sentence that names --retry
  rule <id> --accept --reason TEXT
                                a task whose run ended verified but was held back because a worker used the hidden tests (hidden_seen=yes):
                                you accept the result; who and why are recorded, and the task becomes verified and merges
  rule <id> --allow-write PATH [--allow-write PATH ...] --reason TEXT
                                the coordinator widens the write scope of a task that waits on a request of its run or failed after a run; the card is
                                not changed. A path is relative to the project root, a file (it may not exist yet) or a folder; not the sealed store, the
                                hidden tests folder, `.pangoloop/` or `.git/`. Waiting: the stopped run's plan is widened, its requests are answered and it
                                is resumed. Failed: the task goes to ready as --retry does. Rulings add up
  rule <id> --accept-missed --reason TEXT
                                a verified experiment whose outcome is missed, not judged yet: you accept the whole result; its merge is the ordinary one
                                (replay on the tip, final checks), not report-only; the outcome stays missed in the facts, status and ledger
  rule <id> --accept-reading --reason TEXT
                                a task held because the readers found faults (`[queue] read_gate = "contradiction"` or "any"; "verdict" holds nothing on counts, only a reader's own `VERDICT: RETURN` returns the task; ask `<id>:read-faults`):
                                the card stands; who accepted it and why are recorded, and the task goes on to sealing. The other way out is
                                `return`: fix the card and submit a higher revision
                                also a task a reader returned (`VERDICT: RETURN`; ask `<id>:returned`): the same revision goes on to sealing, not read again;
                                a task returned by hand is refused (submit a higher revision)
  rule <id> --retry [--reason TEXT]
  rule <id> --resume [--run-seconds N | --max-cost-usd N]   a task whose run was stopped by a limit: the same run goes on, its accepted nodes are kept;
                                                            N is the whole new limit, not an addition, and must be above what the run has used.
                                                            Also a run a person stopped (`pangoloop stop`): no flag is needed; its accepted nodes
                                                            are kept, the node that was stopped runs again, and pangoloop.toml is read again
                                a failed task runs again as the next attempt of the same revision
  cancel <id>                   stop its run; state cancelled
  done <id>                     record that a verified task was merged by hand
  pause | unpause | drain       no new stage starts; unpause goes on; drain pauses, and `serve` exits when nothing runs
  serve [--once]                the dispatcher (one for a project); --once does one tick and returns
  plan <task file>              the plan a run of the task would use (`task plan`)
  ledger [--json]               totals from the record of runs and the queue's tables

Exit status: 0 done, 1 refused or failed (the sentence is printed), 2 a fault in the task file or in the arguments.
'''


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog='pangoloop queue', add_help=False)
    commands = parser.add_subparsers(dest='command')

    def add(name: str, by: bool = True):
        item = commands.add_parser(name, add_help=False)
        if by:
            item.add_argument('--by', default='main-agent')
        return item

    add('submit').add_argument('file')
    for name in ('status', 'asks', 'ledger'):
        item = add(name, by=False)
        item.add_argument('--json', action='store_true')
        if name == 'status':
            item.add_argument('--full', action='store_true')
        if name == 'asks':
            item.add_argument('--wait', action='store_true')
            item.add_argument('--timeout', type=float)
            item.add_argument('--poll', type=float, default=2.0)
    item = add('answer')
    item.add_argument('ask')
    group = item.add_mutually_exclusive_group(required=True)
    group.add_argument('--text')
    group.add_argument('--file', help='the answer from a file; a relative path is read from the current folder of the command')
    group.add_argument('--abort', action='store_true')
    item.add_argument('--reason')
    item.add_argument('--unfreeze', action='append', default=[])
    item = add('retry')
    item.add_argument('ask')
    item.add_argument('--note')
    for name in ('hold', 'release', 'cancel', 'done'):
        item = add(name)
        item.add_argument('id', nargs='?' if name in ('hold', 'release') else None)
        if name in ('hold', 'release'):
            item.add_argument('--type', dest='kind')
        if name == 'hold':
            item.add_argument('--reason')
    item = add('return')
    item.add_argument('id')
    item.add_argument('--reason', required=True)
    item = add('rule')
    item.add_argument('id')
    item.add_argument('--drop-test', dest='drop_test')
    item.add_argument('--retry', action='store_true')
    item.add_argument('--recheck', action='store_true')
    item.add_argument('--accept', action='store_true')
    item.add_argument('--accept-reading', dest='accept_reading', action='store_true')
    item.add_argument('--accept-missed', dest='accept_missed', action='store_true')
    item.add_argument('--amend-test', dest='amend_test', action='store_true')
    item.add_argument('--allow-write', dest='allow_write', action='append', metavar='PATH')
    item.add_argument('--resume', action='store_true')
    item.add_argument('--run-seconds', dest='run_seconds')
    item.add_argument('--max-cost-usd', dest='max_cost_usd')
    item.add_argument('--reason')
    for name in ('pause', 'unpause', 'drain'):
        add(name)
    item = add('serve', by=False)
    item.add_argument('--once', action='store_true')
    item.add_argument('--tick', type=float)
    add('plan', by=False).add_argument('file')
    return parser


class _Usage(Exception):
    pass


def parse(argv: list[str]):
    parser = build_parser()
    errors = io.StringIO()
    original, sys.stderr = sys.stderr, errors
    try:
        return parser.parse_args(argv)
    except SystemExit:
        text = errors.getvalue().strip().splitlines()
        raise _Usage(text[-1] if text else 'bad arguments') from None
    finally:
        sys.stderr = original


def main(argv: list[str]) -> int:
    """`pangoloop queue ...`; the project has been chosen by the command line already."""
    if not argv or argv[0] in ('-h', '--help', 'help'):
        print(HELP, file=sys.stdout if argv else sys.stderr)
        return 0 if argv else 2
    try:
        args = parse(argv)
    except _Usage as usage:
        print(f'pangoloop queue: {usage}\n', file=sys.stderr)
        print(HELP, file=sys.stderr)
        return 2
    if not args.command:
        print(HELP, file=sys.stderr)
        return 2
    try:
        root = taskstages.project_root()
        queue = Queue(root)
        command, by = args.command, getattr(args, 'by', 'main-agent')
        if command == 'serve':
            return serve(queue, args.once, args.tick)
        if command == 'plan':
            outcome = taskstages.plan(args.file)
            print('\n'.join(outcome.lines))
            return outcome.code
        if command in ('status', 'asks', 'ledger'):
            queue.load()
            if command == 'status':
                if args.full and not args.json:
                    raise QueueError('`status --full` goes with --json (the text form has no more to say)', 2)
                data = page_data(queue) if args.full else add_owner_facts(queue, status_data(queue))
                print(json.dumps(data, indent=1) if args.json else '\n'.join(show_status(data)))
            elif command == 'asks':
                if args.wait:
                    items = wait_for_asks(queue, args.poll, args.timeout)
                    if items is None:
                        print(json.dumps({'version': ASKS_VERSION, 'asks': [], 'timeout': True, 'waited_seconds': args.timeout})
                              if args.json else f'no ask appeared in {args.timeout:g} seconds')
                        return 3
                else:
                    items = asks_data(queue)
                print(json.dumps({'version': ASKS_VERSION, 'asks': items}, indent=1) if args.json else '\n'.join(asks_lines(items)))
            else:
                data = ledger(queue)
                print(json.dumps(data, indent=1) if args.json else '\n'.join(show_ledger(data)))
            return 0
        if command == 'submit':
            lines = submit(queue, args.file, by)
        elif command == 'answer':
            text = args.text
            if args.file:
                try:
                    with open(args.file) as handle:
                        text = handle.read()
                except OSError as error:
                    raise QueueError(f'cannot read {args.file}: {error.strerror}', 2) from None
            lines = answer(queue, args.ask, text, args.abort, args.reason, args.unfreeze, by)
        elif command == 'retry':
            lines = retry(queue, args.ask, args.note, by)
        elif command in ('hold', 'release'):
            if (args.id is None) == (args.kind is None):
                what = 'an id and --type together are refused: the hold of a type is the queue\'s, not a task\'s' if args.id else 'it needs a task id or --type <type>'
                print(f'pangoloop queue: {command}: {what}\n', file=sys.stderr)
                print(HELP, file=sys.stderr)
                return 2
            if args.kind:
                lines = hold_type(queue, args.kind, by, args.reason) if command == 'hold' else release_type(queue, args.kind, by)
            else:
                lines = hold(queue, args.id, by, args.reason) if command == 'hold' else release(queue, args.id, by)
        elif command == 'cancel':
            lines = end_task(queue, args.id, 'cancelled', 'cancelled', by)
        elif command == 'return':
            lines = end_task(queue, args.id, 'returned', 'returned: ' + args.reason, by, {'reason': args.reason})
        elif command == 'done':
            lines = mark_done(queue, args.id, by)
        elif command == 'rule':
            if bool(args.drop_test) + bool(args.retry) + bool(args.resume) + bool(args.accept) + bool(args.accept_reading) + bool(args.recheck) + bool(args.accept_missed) + bool(args.allow_write) + bool(args.amend_test) != 1:
                raise QueueError('`rule` takes --drop-test <file> (with --reason), --retry, --recheck (with --reason), --accept (with --reason), '
                                 '--accept-reading (with --reason), --accept-missed (with --reason), --allow-write PATH (with --reason), '
                                 '--amend-test (with --reason) or --resume, one of them', 2)
            if args.resume:
                lines = rule_resume(queue, args.id, args.run_seconds, args.max_cost_usd, args.reason, by)
            else:
                lines = rule(queue, args.id, args.drop_test, args.retry, args.reason, by, args.accept, args.accept_reading, args.recheck, args.accept_missed, args.allow_write, args.amend_test)
        elif command == 'pause':
            lines = pause(queue, by)
        elif command == 'drain':
            lines = pause(queue, by, drain=True)
        else:
            lines = unpause(queue, by)
    except QueueError as error:
        print(str(error), file=sys.stderr)
        return error.code
    except tasks.TaskError as error:
        print('\n'.join(error.faults), file=sys.stderr)
        return 2
    except taskstages.StageError as error:
        print('\n'.join(error.lines), file=sys.stderr)
        return error.code
    for line in lines:
        print(line)
    return 0
