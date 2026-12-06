"""The data of a queue for a browser page, as one JSON document (December 5, 2026).

`queue.page_data(queue)` returns what `queue status --json` returns (every key unchanged) and adds, for each task, its whole history,
its five stages, its runs, and, for the queue, the runs outside it, the totals and the lanes of places. `pangoloop queue status --json
--full` prints it, and the page server gives it as `GET /api/queue`. It reads files only (the events, the run folders, the report of
each run); it starts nothing and writes nothing.

Where the engine's facts cannot decide a value, the value is `null`; a number is never guessed. The rules, exactly:

THE TIME. Every number of seconds is rounded to a tenth. `as_of` is the time of the document; a state that is still going on lasts
until `as_of`. A task's events are those of its latest revision.

EVENTS (`events`). One object for each event of the task's latest revision, in order: `at`, `state` (null for a note), `who`, `why` (whole),
`seconds`, `open`. For an event that sets a state, `seconds` is the time up to the next event that sets a state, and for the last one the
time up to `as_of` with `open: true`; except that `done`, `cancelled` and `returned` as the last state end the task, so their `seconds`
is null and `open` is false (a finished task does not go on staying in a state). A note has `seconds: null`.

THE STAGES (`stages`: exactly `read`, `seal`, `run`, `hidden`, `merge`, in this order). A stage has `state`, `seconds` (worked in it),
`waited_seconds` (waited before or inside it) and `attempts` (the number of tries when more than one, else null). `hidden` also has
`failed_rounds`. The task's state decides where it stands now (a `held` task stands where it stood before it was held, a `cancelled`
or `returned` one where it was when it ended; both are found from the events). A stage BEFORE that place is `done` when its state was
entered (`read`: `reading`), else `not_reached`; a stage AFTER it is `not_reached`. The stage at the place has the state:

  submitted    read `waiting` (a reading place is free only after the dispatcher's next pass); with reading off, seal `waiting`
  reading      read `live`
  blocked      seal `waiting`
  sealing      seal `live`; `asks` when the dispatcher's own ask `baseline` is open
  ready        run `waiting`
  running      run `live`; `asks` when a request of the task's run is open
  waiting      run `asks` when a request of the task's run is open, else `waiting`
  failed       run `failed`
  verified     run `done`; merge `waiting`; merge `asks` when the experiment missed
  merging      merge `live`; `asks` when the merge failed or waits for the owner's checkout
  done         every stage up to merge is `done`
  held         the stage at the place is `waiting`; `asks` when the ask `read-faults` is open (a task a reader returned: `asks` while the ask `returned` is open) (the readers' faults stopped it, `[queue] read_gate`)
  cancelled, returned   the stage at the place is `failed`, except that after `verified` the run stays `done` and merge is `not_reached`

`seconds` of read, seal and merge are the time the task stayed in `reading`, `sealing`, `merging` (null when never entered). `seconds` of
run is the sum of the `working_seconds` of the task's runs of stage `run` (the report's own number: the run's whole time without the
time every unfinished node waited for an answer), null when the task has no such run or one of them lacks the number. `waited_seconds`
is a number when the stage was reached or is waited for, else null: read: time in `submitted` (when reading is on); seal: time in
`blocked` (and in `submitted` when reading is off); run: time in `ready` and `waiting` plus the `waited_seconds` of its runs (null if one
run lacks it); merge: time in `verified` when the queue merges (null when it does not: the owner merges by hand, and that wait is not
the queue's); hidden: the sum of the nodes' `exclusive_wait_seconds`, null when none states it. The time in `failed`, `held` and
`verified` (merge off) is counted in no stage.

THE HIDDEN CHECK. The engine marks it by what the node runs: a node of kind `acceptance` whose VERIFY contains `sealed run` (the test the
engine itself uses in graph.py to tell a repair worker about the hidden check, and the one `sealed.repair_nodes_of` uses). The
shipped code template has one, `hidden`; the final script step, which also runs `sealed run`, is not it. The `hidden` stage reads
those nodes in the task's runs of stage `run`: `seconds` the sum of the nodes' seconds in the report, `failed_rounds` the number of
acceptance rounds that did not pass, `attempts` the number of runs in which the node started (when more than one). Its state comes
from the node of the LAST such run: `accepted` is `done`, `failed` is `failed`, a node that has not started is `not_reached`, a node
that works is `live` while the run's engine is alive and `asks` when a request of that node (or of its repair worker) is open; a
node left working in a run that is not alive is `waiting` when the task is `waiting` or `held`, else `failed`. A task that has no
run, a plan with no such node (an experiment's plan, a template of the project's own) gives `state: not_reached` and null numbers.

THE RUNS (`runs`). Every run of the project that carries the task's label and the task's revision, in the order seal runs, task runs
(by attempt), merge runs. A run whose folder is gone (a seal run's folder is removed once the set is sealed) is read from the record of
runs, which keeps the report (`runs.report_json`); with the record turned off it is not listed. Every number is the one `pangoloop report <run> --json` gives (so `v_runs` agrees: they come from the same
function); `live` is `status.run_state`'s `running`. The `nodes` are the report's nodes (`id`, `kind`, `role`, `state`), with
`waiting for human` or `waiting for coordinator` for a working node that has an open request, as `status <run>` says; they are not the
finer states of the run page (`repairing`, `integrating`), which are read from the workers' files. For a run that is alive, `waited_seconds`
and `working_seconds` are as the engine last saved them (it saves at each event), so a request that has just opened is not counted
in them yet; the request's own span in `timeline` has the true start.

LIMIT, STOP, ASKS, BLOCKS. `limit` is `{run, run_seconds, working_seconds, max_cost_usd}` of the task's last run of stage `run`: the limits
the engine worked under and `run_seconds_used` (the working seconds the limit counts) as saved in the run's state, else the report's
`working_seconds`; null when the task has no such run. `stop` (only for a `failed` or `held` task, else null) is a list of the engine's
own sentences: the event that ended the run (a `held` task: what `failure_facts` says of its last run, when that run did not verify; a
task held before it ever ran has none), for a run a limit stopped the two
lines `task finish` prints (`pangoloop resume <run> --run-seconds N` and how many nodes are kept), and the judgement the dispatcher asks of
the main agent (`queue rule <id> --retry`, `--resume ...`, `queue return`). `ask_ids` are the ids of the open asks of `asks` whose `task`
is this one. `blocks` are the tasks whose `waits_for` names this one; it is found from the sentences of `Queue.blockers` and
`Queue.seal_blockers` that name a task (`it waits for X (`, `must see X, which`, `the earlier task X (`, `overlaps the task X (`), so a
reason that names no task names no blocker.

A TASK THAT WENT BACK (`[queue] overlap = "merge"`). After a merge that did not pass the dispatcher moves a task from `merging` to `ready` (a new
attempt from the tip) or to `sealing` (the set is sealed again on the tip). The rules above read it as they read any task: the state decides
the place, so `ready` gives run `waiting` and merge `not_reached`, `sealing` gives seal `live`. The `seconds` of merge are the time the task
stayed in `merging` in all its stays (a stage that is `not_reached` can still have them), `attempts` of run count the runs of stage `run`,
`attempts` of seal count the seal runs (the set sealed again has a run of its own, `seal-<id>-r<revision>-a2`), and `runs` lists every run
once. Plain `status --json` has, besides the keys it always had, `overlap`, `stale_retries`, for each task `works_beside` (the tasks in work whose
scope meets this one's: `{task, state, mine, theirs}`) and `stale_check` (`{tip, since}` while the dispatcher checks a failed merge's sealed
tests against the tip, else null). An ask of kind `knot` (id `<first task>:knot`, for `main-agent`) is a cycle of tasks that wait for each
other; it is in `asks` and in `ask_ids` of its first task, and it closes by itself.

TOTALS (`totals`). `working_seconds` is the sum of the stages' `seconds` of read, seal, run and merge over the tasks (`hidden` is part of
run and is not added again; a null counts for nothing). `waited_for_answers_seconds` is the sum over the tasks of the runs' waited
seconds plus the time in `waiting`. `waited_in_queue_seconds` is the time in `submitted`, `blocked`, `ready` and, when the queue merges,
`verified`. The three are kept apart. `cost_usd` is the sum of the runs' costs when every run's cost is known, else null; then
`cost_partial` is true when part of it is known and `cost_text` says `at least $X` or `not known`, with the number of runs.

THE LANES (`timeline`). `read`: the time in `reading`; `seal`, `run`, `merge`: the runs of that stage with their slot. A span is
`{lane, slot, task, run, stage, started, ended, state}`; a live span has `ended: null`. `state` is `live` while it goes on,
`waiting_for_answer` for the time a request waited (a request's own span lies on top of its run's span, in the run's lane), else the
run's final word (`verified`, `not verified`, `aborted`, `stopped`) or `done` for a read. A merge that needs no run (a fast-forward)
has no span.

COST OF MAKING IT. A finished run's facts (its report, the hidden nodes of its plan, its labels) are kept in this process by the
modification times of the files they were read from; a run with a lock file, or whose engine is alive, is read again each time.
"""
import json
import os
import re
import threading
import time
from datetime import datetime, timezone

from pangoloop import costs, report, resume, status, store, taskstages, timing
from pangoloop import queue as qmod
from pangoloop.plan import kind_of, parse_nodes

STAGES = ('read', 'seal', 'run', 'hidden', 'merge')
STAGE_RANK = {'seal': 0, 'run': 1, 'merge': 2}
LANE_OF = {'seal': 'seal', 'run': 'run', 'merge': 'merge'}
ENDING = ('done', 'cancelled', 'returned')
NAMES_A_TASK = (re.compile(r'it waits for (\S+) \('), re.compile(r'must see (\S+), which'), re.compile(r'the earlier task (\S+) \('),
                re.compile(r'overlaps the task (\S+) \('))   # the sentences of Queue.blockers and Queue.seal_blockers that name a task
FILES = ('state.json', 'result.json', 'finished_at', 'started_at', 'plan.md', 'runner')

CACHE: dict = {}
LOCK = threading.Lock()


def iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def tenth(value):
    return None if value is None else round(value, 1)


# ---------------------------------------------------------------- one run

def signature(folder: str):
    """What identifies the files of a finished run: the size and modification time of each, and of the run's folders. None when the run
    has a lock file (an engine holds it, or left it) or has no result and no end: its facts can still change."""
    if os.path.exists(os.path.join(folder, resume.LOCK_FILE)):
        return None
    parts = []
    for name in FILES + ('human', ''):
        try:
            found = os.stat(os.path.join(folder, name))
        except OSError:
            parts.append(None)
            continue
        parts.append((found.st_mtime_ns, found.st_size if name else 0))
    if parts[FILES.index('result.json')] is None and parts[FILES.index('finished_at')] is None:
        return None
    return tuple(parts)


def hidden_nodes(folder: str) -> list[str]:
    try:
        with open(os.path.join(folder, 'plan.md'), errors='replace') as handle:
            nodes = parse_nodes(handle.read(), strict=False)
    except (OSError, SystemExit, Exception):   # noqa: BLE001 (a plan that cannot be read marks no node)
        return []
    return [node['id'] for node in nodes if kind_of(node) == 'acceptance' and 'sealed run' in (node.get('VERIFY') or '')]


def load_run(folder: str) -> dict | None:
    """The facts of one run folder: {labels, word, verdict, live, data (the report, or None), hidden, started, ended}. None when the
    folder is no run."""
    key = signature(folder)
    if key is not None:
        with LOCK:
            hit = CACHE.get(folder)
        if hit is not None and hit[0] == key:
            return hit[1]
    facts = status.run_state(folder)
    saved = facts['saved'] or {}
    if not saved and not facts['result']:
        return None
    try:
        data = report.build(folder)
    except Exception:   # noqa: BLE001 (a run that cannot be reported is listed with no numbers)
        data = None
    labels = saved.get('labels') if isinstance(saved.get('labels'), dict) else {}
    entry = {'labels': {str(name): str(value) for name, value in labels.items()}, 'word': facts['state'], 'verdict': facts['verdict'],
             'live': facts['state'] == 'running', 'data': data, 'hidden': hidden_nodes(folder), 'started': facts['started'],
             'ended': facts['ended'], 'limits': saved.get('limits') if isinstance(saved.get('limits'), dict) else {}}
    if key is not None and not entry['live']:
        with LOCK:
            CACHE[folder] = (key, entry)
    return entry


def all_runs(runs: str) -> dict:
    """{run name: facts} for every run folder of the project."""
    found = {}
    for name in status.run_names(runs):
        entry = load_run(os.path.join(runs, name))
        if entry is not None:
            found[name] = entry
    return found


def recorded_runs(queue, have: dict) -> dict:
    """{run name: facts} of the task runs the record of runs holds and whose folder is gone (a seal run's folder is removed once the
    set is sealed, and a person may remove any run's). The report is the one the record kept (`runs.report_json`), so every number is
    the same as in `v_runs`. Nothing when the record is turned off or unreadable: it is a help."""
    file = store.db_path(queue.runs)
    if file is None or not os.path.isfile(file):
        return {}
    where = 'r.project IN (' + ', '.join(qmod.sql_text(name) for name in {queue.root, os.path.realpath(queue.root)}) + ')'
    try:
        _, rows, _ = store.query(file, 'SELECT r.run, r.synced_epoch FROM runs r JOIN run_labels l ON l.run_key = r.run_key '
                                      f"AND l.name = 'task' WHERE {where}", 100000)
        found = {}
        want = []
        for name, synced in [(name, synced) for name, synced in rows if name not in have]:
            with LOCK:
                hit = CACHE.get('record:' + name)
            if hit is not None and hit[0] == synced:
                found[name] = hit[1]
            else:
                want.append(name)
        for start in range(0, len(want), 200):
            names = ', '.join(qmod.sql_text(name) for name in want[start:start + 200])
            _, details, _ = store.query(
                file, 'SELECT r.run, r.state, r.verdict, r.started, r.ended, r.synced_epoch, r.report_json, '
                      '(SELECT json_group_object(name, value) FROM run_labels WHERE run_key = r.run_key) AS labels '
                      f'FROM runs r WHERE {where} AND r.run IN ({names})', 100000)
            for name, word, verdict, started, ended, synced, text, labels in details:
                try:
                    data, labels = json.loads(text), json.loads(labels or '{}')
                except (TypeError, ValueError):
                    continue
                entry = {'labels': {str(key): str(value) for key, value in labels.items()}, 'word': 'stopped' if word == 'running' else word,
                         'verdict': verdict, 'live': False, 'data': data, 'hidden': [], 'started': started, 'ended': ended, 'limits': {}}
                with LOCK:
                    CACHE['record:' + name] = (synced, entry)
                found[name] = entry
        return found
    except (store.StoreError, OSError):
        return {}


def open_here(entry: dict) -> list[dict]:
    if not entry['live'] or not entry['data']:
        return []
    return [item for item in entry['data']['requests'] if item['state'] == 'open']


def node_word(node: dict, asked: dict) -> str:
    if node['id'] in asked and node['state'] == 'running':
        return f"waiting for {'human' if asked[node['id']] == 'person' else 'coordinator'}"
    return node['state']


def run_json(name: str, entry: dict) -> dict:
    data = entry['data']
    labels = entry['labels']
    try:
        attempt = int(labels.get('attempt', 1))
    except ValueError:
        attempt = 1
    out = {'run': name, 'stage': labels.get('stage') or 'run', 'attempt': attempt, 'live': entry['live'], 'verdict': entry['verdict'],
           'started': entry['started'], 'ended': entry['ended'], 'wall_seconds': None, 'waited_seconds': None, 'working_seconds': None,
           'slot': None, 'cost_usd': None, 'cost_partial': None, 'cost_unknown_reason': None, 'cost_text': None,
           'hidden_seen': labels.get('hidden_seen'), 'tests_compile_base': labels.get('tests_compile_base'), 'open_requests': 0, 'nodes': []}
    if data is None:
        return out
    cost = data['cost']
    asked = {}
    for item in open_here(entry):
        asked.setdefault(item['node'], item['for'])
    out.update(started=data['started'] or entry['started'], ended=data['ended'] or entry['ended'], wall_seconds=data['wall_seconds'],
               waited_seconds=data['waited_seconds'], working_seconds=data['working_seconds'], slot=data['slot'], cost_usd=cost['usd'],
               cost_partial=cost['partial'], cost_unknown_reason=cost.get('why_unknown'), cost_text=costs.cost_text(cost, data['sessions']),
               open_requests=len(open_here(entry)),
               nodes=[{'id': node['id'], 'kind': node['kind'], 'role': node['role'], 'state': node_word(node, asked)} for node in data['nodes']])
    return out


# ---------------------------------------------------------------- one task

def state_seconds(view, now: float) -> dict:
    """{state: seconds in it, over every stay}, up to `now` for the state that is not over; none for the last state when it ends the task."""
    seconds: dict = {}
    states = [item for item in view.events if item.get('state')]
    for number, item in enumerate(states):
        if number + 1 < len(states):
            seconds[item['state']] = seconds.get(item['state'], 0.0) + states[number + 1]['t'] - item['t']
        elif item['state'] not in ENDING:
            seconds[item['state']] = seconds.get(item['state'], 0.0) + max(0.0, now - item['t'])
    return seconds


def events_json(view, now: float) -> list[dict]:
    states = [number for number, item in enumerate(view.events) if item.get('state')]
    out = []
    for number, item in enumerate(view.events):
        entry = {'at': item.get('at'), 'state': item.get('state'), 'who': item.get('who'), 'why': item.get('why'), 'seconds': None, 'open': False}
        if item.get('state'):
            later = [index for index in states if index > number]
            if later:
                entry['seconds'] = tenth(view.events[later[0]]['t'] - item['t'])
            elif item['state'] not in ENDING:
                entry['seconds'] = tenth(max(0.0, now - item['t']))
                entry['open'] = True
        out.append(entry)
    return out


def place_of(view) -> tuple[str, bool, str | None]:
    """(the state that decides where the task stands, held, how it ended): a held task stands where it stood, a cancelled or
    returned one where it was when it ended."""
    states = [item['state'] for item in view.events if item.get('state')]
    state = view.state
    held, ended = state == 'held', state if state in ('cancelled', 'returned') else None
    if state in ('cancelled', 'returned', 'held'):
        before = states[:-1]
        while before and before[-1] == 'held':
            before.pop()
        state = before[-1] if before else 'submitted'
    return state, held, ended


def stage_states(queue, view, asks: list[dict]) -> dict:
    """The state of read, seal, run and merge (the rules are in the module's docstring)."""
    state, held, ended = place_of(view)
    reading_on = queue.reading_on()
    kinds = {item['kind'] for item in asks}
    states = {'read': 'not_reached', 'seal': 'not_reached', 'run': 'not_reached', 'merge': 'not_reached'}
    where, now = None, None
    if state == 'submitted':
        where, now = ('read', 'waiting') if reading_on else ('seal', 'waiting')
    elif state == 'reading':
        where, now = 'read', 'live'
    elif state == 'blocked':
        where, now = 'seal', 'waiting'
    elif state == 'sealing':
        where, now = 'seal', 'asks' if 'baseline' in kinds else 'live'
    elif state == 'ready':
        where, now = 'run', 'waiting'
    elif state == 'running':
        where, now = 'run', 'asks' if 'request' in kinds else 'live'
    elif state == 'waiting':
        where, now = 'run', 'asks' if 'request' in kinds else 'waiting'
    elif state == 'failed':
        where, now = 'run', 'failed'
    elif state == 'verified':
        where, now = 'merge', 'asks' if 'missed' in kinds else 'waiting'
    elif state == 'merging':
        where, now = 'merge', 'asks' if kinds & {'merge-failed', 'merge-waiting'} else 'live'
    elif state == 'done':
        where, now = 'merge', 'done'
    if where is None:
        return states
    order = ('read', 'seal', 'run', 'merge')
    for stage in order[:order.index(where)]:
        states[stage] = 'done' if (stage != 'read' or 'reading' in view.entered) else 'not_reached'
    if state == 'verified':
        states['run'] = 'done'
    if held:
        now = 'asks' if 'read-faults' in kinds else 'waiting'
    if ended:
        now = 'not_reached' if state == 'verified' else 'asks' if 'returned' in kinds else 'failed'
    states[where] = now
    return states


def hidden_stage(view, runs: list[dict], entries: dict) -> dict:
    out = {'state': 'not_reached', 'seconds': None, 'waited_seconds': None, 'attempts': None, 'failed_rounds': None}
    seconds, rounds, waits, started = [], 0, [], 0
    last = None
    for run in runs:
        if run['stage'] != 'run':
            continue
        entry = entries[run['run']]
        data = entry['data']
        if not entry['hidden'] or data is None:
            continue
        nodes = [node for node in data['nodes'] if node['id'] in entry['hidden']]
        for node in nodes:
            if node['state'] not in ('waiting', None):
                started += 1
            if node['seconds'] is not None:
                seconds.append(node['seconds'])
            rounds += sum(1 for item in node['acceptance_rounds'] if not item['passed'])
            if node.get('exclusive_wait_seconds') is not None:
                waits.append(node['exclusive_wait_seconds'])
        if nodes:
            last = (entry, nodes)
    if last is None:
        return out
    entry, nodes = last
    word = 'not_reached'
    ids = set(entry['hidden'])
    asked = {report.base_node(item['node'], ids) for item in open_here(entry)}
    for node in nodes:
        found = node['state']
        if found == 'accepted':
            now = 'done'
        elif found == 'failed':
            now = 'failed'
        elif found in ('waiting', 'pending', None):
            now = 'not_reached'
        elif entry['live']:
            now = 'asks' if node['id'] in asked else 'live'
        else:
            now = 'waiting' if view.state in ('waiting', 'held') else 'failed'
        word = now
    out.update(state=word, seconds=tenth(float(sum(seconds))) if seconds else None, waited_seconds=tenth(float(sum(waits))) if waits else None,
               attempts=started if started > 1 else None, failed_rounds=rounds)
    return out


def limit_of(runs: list[dict], entries: dict) -> dict | None:
    task_runs = [run for run in runs if run['stage'] == 'run']
    if not task_runs:
        return None
    run = task_runs[-1]
    limits = entries[run['run']]['limits']
    used = limits.get('run_seconds_used')
    return {'run': run['run'], 'run_seconds': limits.get('run_seconds'),
            'working_seconds': tenth(used) if isinstance(used, (int, float)) and not isinstance(used, bool) else run['working_seconds'],
            'max_cost_usd': limits.get('max_cost_usd')}


def stop_sentences(queue, view, runs: list[dict]) -> list[str] | None:
    """For a failed or held task: why its last run stopped and the advice, in the engine's own sentences: the event that ended the run
    (`failure_facts`), the lines `task finish` prints for a run a limit stopped (`taskstages.limit_lines`), and the judgement the
    dispatcher asks of the main agent (`queue.judge_advice`). None for any other task."""
    if view.state not in ('failed', 'held'):
        return None
    lines = []
    task_runs = [run for run in runs if run['stage'] == 'run']
    last = task_runs[-1] if task_runs else None
    folder = os.path.join(queue.runs, last['run']) if last else None
    found_folder = bool(folder and os.path.isdir(folder))
    if view.state == 'failed':
        lines.append(str(view.last.get('why') or ''))
    elif found_folder and not last['live'] and last['verdict'] != 'verified':
        lines.append(qmod.failure_facts(folder)[0])
    if found_folder:
        found = taskstages.limit_stop(folder)
        if found:
            lines += [line.strip() for line in taskstages.limit_lines(last['run'], found)]
    if view.state == 'failed' and not view.facts.get('judged'):
        lines.append(qmod.judge_advice(view))
    return [line for line in lines if line] or None


# ---------------------------------------------------------------- the document

def sum_known(values: list):
    known = [value for value in values if value is not None]
    return round(sum(known), 1) if known else None


def waiting_spans(run: dict, entry: dict, task: str) -> list[dict]:
    out = []
    for item in ((entry['data'] or {}).get('requests') or []):
        asked = item.get('asked_at')
        if not asked:
            continue
        began = report.parse_time(asked)
        ended = item.get('answered_at') or item.get('no_answer_at')
        if not ended and item.get('waited_seconds') is not None and began is not None:
            ended = iso(began + item['waited_seconds'])
        if item['state'] == 'open':
            ended = None
        out.append({'lane': LANE_OF.get(run['stage'], 'run'), 'slot': run['slot'], 'task': task, 'run': run['run'], 'stage': run['stage'],
                    'started': asked, 'ended': ended, 'state': 'waiting_for_answer'})
    return out


def run_spans(run: dict, entry: dict, task: str) -> list[dict]:
    if not run['started']:
        return []
    ended = None
    if not run['live']:
        ended = run['ended']
        if ended is None and run['wall_seconds'] is not None:
            began = report.parse_time(run['started'])
            ended = iso(began + run['wall_seconds']) if began is not None else None
    word = 'live' if run['live'] else entry['word']
    return [{'lane': LANE_OF.get(run['stage'], 'run'), 'slot': run['slot'], 'task': task, 'run': run['run'], 'stage': run['stage'],
             'started': run['started'], 'ended': ended, 'state': word}] + waiting_spans(run, entry, task)


def blocks_of(listing: list[dict]) -> dict:
    """{task: [the tasks that wait for it]}: the reverse of `waits_for`, as far as its sentences name a task (a sentence that names none,
    such as `the queue is paused`, names no blocker)."""
    known = {item['id'] for item in listing}
    found: dict = {item['id']: [] for item in listing}
    for item in listing:
        for reason in item['waits_for']:
            for pattern in NAMES_A_TASK:
                for name in pattern.findall(reason):
                    if name in known and name != item['id'] and item['id'] not in found[name]:
                        found[name].append(item['id'])
    return found


def task_stages(queue, view, runs: list[dict], entries: dict, asks: list[dict], secs: dict) -> dict:
    merging_on, reading_on = queue.merging_on(), queue.reading_on()
    place = stage_states(queue, view, asks)
    entered = view.entered
    stages = {stage: {'state': 'not_reached', 'seconds': None, 'waited_seconds': None, 'attempts': None} for stage in STAGES}
    for stage in place:
        stages[stage]['state'] = place[stage]
    task_runs = [run for run in runs if run['stage'] == 'run']
    seal_runs = [run for run in runs if run['stage'] == 'seal']
    merge_runs = [run for run in runs if run['stage'] == 'merge']
    submitted = secs.get('submitted', 0.0)
    rounds = view.facts.get('read_rounds') or 0
    stages['read'].update(seconds=tenth(secs.get('reading', 0.0)) if 'reading' in entered else None,
                          waited_seconds=tenth(submitted) if place['read'] != 'not_reached' and reading_on else None,
                          attempts=rounds if rounds > 1 else None)
    stages['seal'].update(seconds=tenth(secs.get('sealing', 0.0)) if 'sealing' in entered else None,
                          waited_seconds=tenth(secs.get('blocked', 0.0) + (0.0 if reading_on else submitted)) if place['seal'] != 'not_reached' else None,
                          attempts=len(seal_runs) if len(seal_runs) > 1 else None)
    worked = [run['working_seconds'] for run in task_runs]
    answered = [run['waited_seconds'] for run in task_runs]
    stages['run'].update(seconds=sum_known(worked) if worked and None not in worked else None,
                         waited_seconds=tenth(secs.get('ready', 0.0) + secs.get('waiting', 0.0) + sum(answered))
                         if place['run'] != 'not_reached' and None not in answered else None,
                         attempts=len(task_runs) if len(task_runs) > 1 else None)
    stages['hidden'].update(hidden_stage(view, runs, entries))
    stages['merge'].update(seconds=tenth(secs.get('merging', 0.0)) if 'merging' in entered else None,
                           waited_seconds=tenth(secs.get('verified', 0.0)) if merging_on and place['merge'] != 'not_reached' else None,
                           attempts=len(merge_runs) if len(merge_runs) > 1 else None)
    return stages


def read_spans(view) -> list[dict]:
    states = [event for event in view.events if event.get('state')]
    out = []
    for number, event in enumerate(states):
        if event['state'] == 'reading':
            later = states[number + 1]['t'] if number + 1 < len(states) else None
            out.append({'lane': 'read', 'slot': None, 'task': view.id, 'run': None, 'stage': 'read', 'started': iso(event['t']),
                        'ended': iso(later) if later is not None else None, 'state': 'live' if later is None else 'done'})
    return out


def all_of_task(by_task: dict, task: str) -> list[str]:
    """The names of the runs of a task over every revision (`build` keeps the runs of the latest revision in `runs`)."""
    return [name for (found, _), names in by_task.items() if found == task for name in names]


def build(queue, data: dict, now: float | None = None) -> dict:
    """The document: `data` (what `status_data` returned) with the added keys. `now` is for tests; it is the time of the document."""
    clock = time.time() if now is None else now
    entries = all_runs(queue.runs)
    entries.update(recorded_runs(queue, entries))
    merging_on = queue.merging_on()
    by_task: dict = {}
    plain = []
    for name, entry in entries.items():
        task = entry['labels'].get('task')
        if task:
            by_task.setdefault((task, entry['labels'].get('revision')), []).append(name)
        else:
            plain.append({'name': name, 'state': entry['word'], 'verdict': entry['verdict'], 'started': entry['started'], 'live': entry['live']})
    plain.sort(key=lambda item: (item['started'] or '', item['name']), reverse=True)
    asks_of: dict = {}
    for ask in data['asks']:
        if ask['task']:
            asks_of.setdefault(ask['task'], []).append(ask)
    blocks = blocks_of(data['tasks'])
    views = {view.id: view for view in queue.ordered()}
    parts = {'working': [], 'answers': [], 'queue': []}
    by_state: dict = {}
    every_run = []
    timeline = []
    for item in data['tasks']:
        view = views[item['id']]
        runs = sorted((run_json(name, entries[name]) for name in by_task.get((view.id, str(view.revision)), [])),
                      key=lambda run: (STAGE_RANK.get(run['stage'], 1), run['attempt'], run['started'] or '', run['run']))
        mine = asks_of.get(view.id, [])
        secs = state_seconds(view, clock)
        stages = task_stages(queue, view, runs, entries, mine, secs)
        item.update(events=events_json(view, clock), stages=stages, runs=runs, limit=limit_of(runs, entries),
                    stop=stop_sentences(queue, view, runs), ask_ids=[ask['id'] for ask in mine], blocks=blocks[view.id],
                    **owner_facts(queue, view, [run_json(name, entries[name]) for name in all_of_task(by_task, view.id)], entries, secs))
        by_state[view.state] = by_state.get(view.state, 0) + 1
        parts['working'] += [stages[stage]['seconds'] for stage in ('read', 'seal', 'run', 'merge')]
        answered = [run['waited_seconds'] for run in runs]
        parts['answers'] += [sum_known(answered), tenth(secs.get('waiting', 0.0))]
        parts['queue'] += [tenth(secs.get(word, 0.0)) for word in ('submitted', 'blocked', 'ready') + (('verified',) if merging_on else ())]
        every_run += runs
        timeline += read_spans(view)
        for run in runs:
            timeline += run_spans(run, entries[run['run']], view.id)
    timeline.sort(key=lambda span: (span['started'] or '', span['lane'], span['task']))
    known = [run['cost_usd'] for run in every_run if run['cost_usd'] is not None]
    unknown = [run for run in every_run if run['cost_usd'] is None or run['cost_partial']]
    spent = round(sum(known), 6)
    # a known part of 0 says nothing (a run that ran no model session costs 0 and proves nothing about the others), as in `queue ledger`
    total = {'usd': (spent or None) if unknown else spent if known else None, 'partial': bool(unknown) and spent > 0,
             'why_unknown': f'{len(unknown)} of {len(every_run)} runs have a cost that is not wholly known' if unknown else None}
    totals = {'tasks_by_state': {state: by_state[state] for state in sorted(by_state)},
              'working_seconds': sum_known(parts['working']) or 0.0,
              'waited_for_answers_seconds': sum_known(parts['answers']) or 0.0,
              'waited_in_queue_seconds': sum_known(parts['queue']) or 0.0,
              'cost_usd': None if unknown else total['usd'], 'cost_partial': total['partial'],
              'cost_text': costs.cost_text(total, 1) if every_run else '-'}
    out = dict(data)
    out.update(plain_runs=plain, totals=totals, timeline=timeline, as_of=iso(clock))
    return out


# ---------------------------------------------------------------- time, tokens, judged items, retries (December 6, 2026)

def run_block(entry: dict) -> dict | None:
    """The timing block of a run: the one its report holds, else made from the report (a run of an engine before 0.3.20, or the record's
    report). None when the run has no report."""
    data = entry['data']
    if data is None:
        return None
    return data.get('timing') or timing.of_run(data)


def stage_of(stage: str, runs: list[dict], entries: dict) -> dict | None:
    """One stage (`seal`, `run`, `merge`) of a revision from its runs: the sums of `timing.stage_of_runs`, and for the task runs also the
    nodes of every run (each with its run's name), the wall seconds of work, checks and review, and the waits."""
    mine = [dict(run, block=run_block(entries[run['run']])) for run in runs if run['stage'] == stage]
    found = timing.stage_of_runs({'seal': 'sealing'}.get(stage, stage), mine)
    if found is None or stage != 'run':
        return found
    groups, waits = {}, []
    for run in mine:
        block = run['block'] or {}
        for word in timing.GROUPS:
            known = (block.get('groups') or {}).get(word)
            groups[word] = None if known is None and groups.get(word) is None else round((groups.get(word) or 0) + (known or 0), 1)
        if block.get('waited'):
            waits.append(block['waited'])
    found.update(nodes=[dict(node, run=run['run']) for run in mine for node in (run['block'] or {}).get('stages', [])], groups=groups,
                 waited={key: round(sum(item[key] for item in waits), 1) for key in ('locks', 'places', 'added', 'total')} if waits else None)
    return found


def timing_of_task(queue, view, runs: list[dict], entries: dict, secs: dict, revision: int) -> dict:
    """The comparison of one revision of a task (see `timing.for_revision`). Reading and merging are the time the task stayed in
    `reading` and `merging`, known for the latest revision only (the events are those of that revision)."""
    latest = revision == view.revision
    readers = timing.reader_facts(queue.runs, view.key) if latest else None
    reading = None
    if latest and (secs.get('reading') or readers):
        reading = timing.stage_entry('reading', secs.get('reading') and tenth(secs['reading']), readers and readers['worker_seconds'],
                                     readers['tokens'] if readers else timing.add_tokens([]), None, readers['workers'] if readers else 0)
    seal, work, merge = stage_of('seal', runs, entries), stage_of('run', runs, entries), stage_of('merge', runs, entries)
    if latest and secs.get('sealing') and seal:
        seal['seconds'] = tenth(secs['sealing'])
    if latest and secs.get('merging'):
        merge = merge or timing.stage_entry('merge', None, None, timing.add_tokens([]), None, 0)
        merge['seconds'] = tenth(secs['merging'])
    out = timing.for_revision(revision, reading, seal, work, merge)
    last = [run for run in runs if run['stage'] == 'run']
    block = run_block(entries[last[-1]['run']]) if last else None
    wrong = []
    for run in runs:
        found = run_block(entries[run['run']])
        wrong += (found or {}).get('who_was_wrong') or []
    out.update(who_was_wrong=wrong, judged=(block or {}).get('judged') or [], retries=(block or {}).get('retries'))
    return out


def owner_facts(queue, view, runs: list[dict], entries: dict, secs: dict) -> dict:
    """What a task gets for the owner: `timing` (one comparison for each revision that has a run, the latest always), and from its last
    run `judged` (the `[judged]` items with what the acceptor saw) and `retries` (`{count, passed_on_retry}`)."""
    def revision_of(run):
        text = str(entries[run['run']]['labels'].get('revision') or view.revision)
        return int(text) if text.isdigit() else view.revision
    revisions = sorted({revision_of(run) for run in runs} | {view.revision})
    each = [timing_of_task(queue, view, [run for run in runs if revision_of(run) == number], entries, secs, number) for number in revisions]
    return {'timing': each, 'judged': each[-1]['judged'], 'retries': each[-1]['retries']}


def add_owner_facts(queue, data: dict, now: float | None = None) -> dict:
    """`queue status --json` and the text status: the keys of `owner_facts` added to each task of `data` (the runs are read once)."""
    clock = time.time() if now is None else now
    entries = all_runs(queue.runs)
    entries.update(recorded_runs(queue, entries))
    by_task: dict = {}
    for name, entry in entries.items():
        if entry['labels'].get('task'):
            by_task.setdefault(entry['labels']['task'], []).append(name)
    views = {view.id: view for view in queue.ordered()}
    for item in data['tasks']:
        view = views[item['id']]
        runs = [run_json(name, entries[name]) for name in by_task.get(view.id, [])]
        item.update(owner_facts(queue, view, runs, entries, state_seconds(view, clock)))
    return data
