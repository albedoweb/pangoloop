"""Time, tokens and waiting of a run and of a task, read from what the engine already records (December 6, 2026).

Nothing here writes a file or keeps a second ledger. The functions read a run's report (`pangoloop/report.py`), the time a task stayed in
a queue state, and the reader folders the queue keeps under `runs/.task-reads/`; a number that the record does not state is `None`,
never a guess.

WAITING. `[limits] run_seconds` counts the engine's working seconds. Three kinds of waiting are measured and left out of it: waiting for
an `exclusive` lock of another node (`lock_wait_seconds` of each segment in state.json), waiting for a free place under
`max_parallel` (`place_wait_seconds`), and what `graph.Run.add_waited` adds, such as the wait for a machine-wide container slot
(`added_wait_seconds`). A node's own part is `exclusive_wait_seconds` and `place_wait_seconds` in its record; the report has their sum
as the node's `waited_seconds`.
"""
import json
import os
import re

SEGMENT_FIELDS = ('lock_wait_seconds', 'place_wait_seconds', 'added_wait_seconds')   # what the report shows: waits for locks, places, added
LEFT_OUT_FIELDS = ('blocked_seconds', 'added_wait_seconds')   # what `run_seconds` leaves out (nodes that wait while none works, and added)
TOKEN_KINDS = ('input', 'output', 'cache_read', 'cache_write')
GROUP_OF = {'build': 'work', 'baseline': 'work', 'acceptance': 'checks', 'script': 'checks', 'review': 'review'}
GROUPS = ('work', 'checks', 'review')


def number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def segment_waits(lock: float, place: float, added: float, blocked: float) -> dict:
    """The fields a segment of state.json gets: the seconds nodes waited for locks and for places (summed over nodes), the seconds added,
    and `blocked_seconds`, the part of the waiting in which no node worked, which `run_seconds` leaves out together with the added ones."""
    return dict(zip(SEGMENT_FIELDS + ('blocked_seconds',), (round(lock, 1), round(place, 1), round(added, 1), round(blocked, 1))))


def excluded_waits(segments) -> float:
    """The seconds of these segments that `run_seconds` leaves out: `blocked_seconds` and `added_wait_seconds` (absent = 0)."""
    return sum(float(item.get(name) or 0) for item in segments or [] if isinstance(item, dict) for name in LEFT_OUT_FIELDS)


def waits_of(segments) -> dict | None:
    """{locks, places, added, total} over the segments; None when no segment states any of the three fields (a run of an older engine)."""
    items = [item for item in segments or [] if isinstance(item, dict)]
    if not items or not any(name in item for item in items for name in SEGMENT_FIELDS):
        return None
    parts = [round(sum(float(item.get(name) or 0) for item in items), 1) for name in SEGMENT_FIELDS]
    return {'locks': parts[0], 'places': parts[1], 'added': parts[2], 'total': round(sum(parts), 1)}


# ---------------------------------------------------------------- numbers to words

def minutes(seconds) -> str:
    if seconds is None:
        return '?'
    seconds = float(seconds)
    if seconds < 60:
        return f'{seconds:.0f}s'
    whole = int(round(seconds / 60))
    return f'{whole // 60}h{whole % 60:02d}m' if whole >= 60 else f'{whole}m'


def count(value) -> str:
    if value is None:
        return '?'
    value = float(value)
    if value >= 1_000_000:
        return f'{value / 1_000_000:.1f}M'
    if value >= 1000:
        return f'{value / 1000:.0f}k'
    return f'{value:.0f}'


def waited_line(waits: dict | None) -> str | None:
    """`waited 4m (locks 3m, places 1m)`; the parts that are 0 are left out; None when nothing was waited or the run does not say."""
    if not waits or not waits.get('total'):
        return None
    names = (('locks', 'locks'), ('places', 'places'), ('added', 'slots'))
    return f"waited {minutes(waits['total'])} (" + ', '.join(f'{word} {minutes(waits[key])}' for key, word in names if waits.get(key)) + ')'


def tokens_text(tokens: dict | None) -> str | None:
    """`1.2M in (0.9M cached), 40k out`; None when no kind is known."""
    if not tokens or all(tokens.get(kind) is None for kind in TOKEN_KINDS):
        return None
    known = [tokens.get(kind) or 0 for kind in ('input', 'cache_read', 'cache_write')]
    cached = tokens.get('cache_read')
    return (f'{count(sum(known))} in' + (f' ({count(cached)} cached)' if cached else '')
            + (f", {count(tokens['output'])} out" if tokens.get('output') is not None else ''))


# ---------------------------------------------------------------- one run

def add_tokens(parts: list[dict]) -> dict:
    found = {}
    for kind in TOKEN_KINDS:
        known = [part[kind] for part in parts if part and number(part.get(kind))]
        found[kind] = sum(known) if known else None
    return found


def stage_entry(stage: str, seconds, worker_seconds, tokens, cost, workers, **more) -> dict:
    """One stage of the comparison: wall seconds, the workers' seconds, tokens (cached apart), cost when known, the number of workers."""
    return {'stage': stage, 'seconds': None if seconds is None else round(seconds, 1),
            'worker_seconds': None if worker_seconds is None else round(worker_seconds, 1),
            'tokens': tokens, 'cost_usd': cost, 'workers': workers, **more}


def node_entry(node: dict) -> dict:
    seconds = [worker['seconds'] for worker in node.get('workers') or [] if number(worker.get('seconds'))]
    cost = node.get('cost') or {}
    return stage_entry('node', node.get('seconds'), sum(seconds) if seconds else (0.0 if not node.get('workers') else None),
                       node.get('tokens') or add_tokens([]), cost.get('usd'), len(node.get('workers') or []),
                       id=node['id'], kind=node.get('kind'), group=GROUP_OF.get(node.get('kind') or ''),
                       waited_seconds=node.get('waited_seconds'))


def group_entries(entries: list[dict]) -> dict:
    """work / checks / review: the sum of the nodes' wall seconds (None when no node of the group states any)."""
    out = {}
    for group in GROUPS:
        mine = [item for item in entries if item['group'] == group]
        known = [item['seconds'] for item in mine if item['seconds'] is not None]
        out[group] = round(sum(known), 1) if known else None
    return out


def judged_items(acceptance) -> list[dict]:
    """The `[judged]` items of a run's `acceptance` field with what the acceptor saw: [{item, saw, observations}] for every entry whose
    verdict is `seen` (or whose kind is `judged`). Entries that are no per-item verdicts (the rounds of an acceptance node) are skipped."""
    out = []
    for entry in items_of(acceptance):
        if str(entry.get('verdict')).lower() == 'seen' or str(entry.get('kind')).lower() == 'judged':
            out.append({'item': first_of(entry, ('text', 'item', 'requirement', 'title', 'n', 'number')),   # the acceptor's record has the card's words as `text`
                        'saw': first_of(entry, ('saw', 'seen', 'sentence', 'note', 'what', 'reason')),
                        'observations': observation_ids(entry)})
    return out


def items_of(acceptance) -> list[dict]:
    if isinstance(acceptance, dict):
        acceptance = acceptance.get('items')
    return [entry for entry in acceptance or [] if isinstance(entry, dict) and entry.get('verdict') is not None]


def first_of(entry: dict, names: tuple):
    for name in names:
        if entry.get(name) not in (None, ''):
            return entry[name]
    return None


def observation_ids(entry: dict) -> list:
    found = entry.get('observations') or entry.get('observation_ids') or []
    return [item.get('id') if isinstance(item, dict) else item for item in found] if isinstance(found, list) else []


def ruling_word(entry: dict) -> str | None:
    ruling = entry.get('ruling')
    if isinstance(ruling, dict):
        ruling = ruling.get('ruling') or ruling.get('verdict')
    return str(ruling).strip().lower() if ruling else None


def who_was_wrong(nodes: list[dict], acceptance) -> list[dict]:
    """For each acceptance failure the one who was wrong, only where the record says. A requirement the acceptor found not met and the
    judge ruled `code` is a code failure, ruled `check` a check failure; a review that asked for changes, followed by a repair after
    which the review passed, is a code failure. No ruling, no repair, no later pass: no entry (nothing is guessed)."""
    found = []
    for entry in items_of(acceptance):
        word = ruling_word(entry)
        if word in ('code', 'check'):
            found.append({'source': 'acceptance', 'item': first_of(entry, ('item', 'requirement', 'text', 'title', 'n', 'number')), 'who': word})
    for node in nodes:
        reviews = node.get('reviews')
        if node.get('kind') != 'review' or not isinstance(reviews, list) or not node.get('repair_rounds'):
            continue
        words = [str(item.get('verdict') or '').upper() for item in reviews if isinstance(item, dict)]
        for index, word in enumerate(words):
            if word.startswith('CHANGES') or word == 'FAIL':
                if any(later.startswith('PASS') for later in words[index + 1:]):
                    found.append({'source': 'review', 'node': node['id'], 'who': 'code'})
                    break
    return found


def retries_of(nodes: list[dict]) -> dict:
    """The check retries of the run (`retries` of the acceptance rounds): {count, passed_on_retry: [commands]}."""
    total, late = 0, []
    for node in nodes:
        for item in node.get('acceptance_rounds') or []:
            total += int(item.get('retries') or 0)
            late += [command for command in item.get('passed_on_retry') or [] if command not in late]
    return {'count': total, 'passed_on_retry': late}


def of_run(data: dict, segments=None, acceptance=None) -> dict:
    """The timing block of a run's report: {stages (one entry per node), groups (wall seconds of work / checks / review), worker_seconds,
    tokens, cost_usd, workers, waited, who_was_wrong, judged, retries}. `segments` are the run's segments of state.json."""
    nodes = [node for node in data.get('nodes') or [] if isinstance(node, dict)]
    if not items_of(acceptance):   # the field of the run's result holds no per-item verdicts: the report's own may
        acceptance = data.get('acceptance')
    entries = [node_entry(node) for node in nodes]
    worker_seconds = [item['worker_seconds'] for item in entries if item['worker_seconds'] is not None]
    return {'stages': entries, 'groups': group_entries(entries), 'worker_seconds': round(sum(worker_seconds), 1) if worker_seconds else None,
            'tokens': data.get('tokens') or add_tokens([]), 'cost_usd': (data.get('cost') or {}).get('usd'),
            'workers': sum(item['workers'] for item in entries), 'waited': waits_of(segments),
            'who_was_wrong': who_was_wrong(nodes, acceptance), 'judged': judged_items(acceptance), 'retries': retries_of(nodes)}


def run_line(data: dict, block: dict | None = None) -> str | None:
    """`time: run 31m (work 18m, checks 6m, review 3m); tokens 1.2M in (0.9M cached), 40k out; waited 4m (locks 3m, places 1m)` for one run."""
    block = block or data.get('timing') or of_run(data)
    parts = []
    if data.get('working_seconds') is not None or data.get('wall_seconds') is not None:
        total = data.get('working_seconds') if data.get('working_seconds') is not None else data.get('wall_seconds')
        shown = [f'{word} {minutes(block["groups"][word])}' for word in GROUPS if block['groups'].get(word) is not None]
        parts.append(f'run {minutes(total)}' + (f' ({", ".join(shown)})' if shown else ''))
    spent, waited = tokens_text(block.get('tokens')), waited_line(block.get('waited'))
    parts += ([f'tokens {spent}'] if spent else []) + ([waited] if waited else [])
    return 'time: ' + '; '.join(parts) if parts else None


# ---------------------------------------------------------------- readers

def reader_facts(runs: str, key: str) -> dict | None:
    """What the readers of a task kept under `runs/.task-reads/<key>` (and `<key>-2`, ...): {workers, worker_seconds, tokens}. The seconds
    are in each folder's `summary.md` (one line a reader), the tokens in the readers' `events.jsonl` when the runner wrote a usage there.
    None when no folder is there."""
    base = os.path.join(runs, '.task-reads')
    try:
        names = sorted(name for name in os.listdir(base) if name == key or re.fullmatch(re.escape(key) + r'-\d+', name))
    except OSError:
        return None
    if not names:
        return None
    seconds, workers, tokens = [], 0, []
    for name in names:
        folder = os.path.join(base, name)
        try:
            with open(os.path.join(folder, 'summary.md'), errors='replace') as handle:
                text = handle.read()
        except OSError:
            text = ''
        for found in re.finditer(r'^- \S+: model .*?, (\d+(?:\.\d+)?) s, ', text, re.M):
            seconds.append(float(found.group(1)))
            workers += 1
        try:
            readers = [entry for entry in os.listdir(folder) if os.path.isfile(os.path.join(folder, entry, 'events.jsonl'))]
        except OSError:
            readers = []
        for entry in readers:
            usage = last_usage(os.path.join(folder, entry, 'events.jsonl'))
            if usage:
                tokens.append(usage)
    return {'workers': workers, 'worker_seconds': round(sum(seconds), 1) if seconds else None, 'tokens': add_tokens(tokens)}


def last_usage(path: str) -> dict | None:
    """The usage of the last `result` event of a stream (the Claude Code runner's own shape); None when there is none."""
    found = None
    try:
        with open(path, errors='replace') as handle:
            for line in handle:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if isinstance(event, dict) and event.get('type') == 'result' and isinstance(event.get('usage'), dict):
                    usage = event['usage']
                    found = {name: usage[key] for name, key in (('input', 'input_tokens'), ('output', 'output_tokens'),
                                                                ('cache_read', 'cache_read_input_tokens'),
                                                                ('cache_write', 'cache_creation_input_tokens')) if number(usage.get(key))}
    except OSError:
        return None
    return found or None


# ---------------------------------------------------------------- one task revision

def stage_of_runs(stage: str, runs: list[dict], seconds_key: str = 'working_seconds') -> dict | None:
    """One stage from the runs of that stage (`runs` are `{wall_seconds, working_seconds, block}`): sums; None when there is no run."""
    if not runs:
        return None
    walls = [run[seconds_key] if run.get(seconds_key) is not None else run.get('wall_seconds') for run in runs]
    blocks = [run['block'] for run in runs if run.get('block')]
    workers = [block['worker_seconds'] for block in blocks if block.get('worker_seconds') is not None]
    costs = [block['cost_usd'] for block in blocks if block.get('cost_usd') is not None]
    return stage_entry(stage, sum(walls) if all(item is not None for item in walls) else None, sum(workers) if workers else None,
                       add_tokens([block['tokens'] for block in blocks]), round(sum(costs), 6) if len(costs) == len(blocks) else None,
                       sum(block.get('workers') or 0 for block in blocks))


def for_revision(revision: int, reading: dict | None, seal: dict | None, runs: dict | None, merge: dict | None) -> dict:
    """The comparison of one revision of a task: its stages (reading, sealing, run with its nodes, merge), the totals of the run, who was
    wrong, the judged items and the retries of the last run, and the text line `time: ...`. Each argument is a stage entry (None when
    the stage did not happen), `runs` the stage entry of the task runs with `nodes`, `groups`, `waited`, ... from the last run."""
    stages = [item for item in (reading, seal, runs, merge) if item]
    tokens = add_tokens([item['tokens'] for item in stages])
    costs = [item['cost_usd'] for item in stages if item['cost_usd'] is not None]
    out = {'revision': revision, 'stages': stages, 'tokens': tokens, 'cost_usd': round(sum(costs), 6) if costs else None}
    out['line'] = revision_line(out)
    return out


def revision_line(item: dict) -> str | None:
    by = {entry['stage']: entry for entry in item['stages']}
    parts = []
    for stage, word in (('reading', 'read'), ('sealing', 'seal')):
        if stage in by and by[stage]['seconds']:
            parts.append(f"{word} {minutes(by[stage]['seconds'])}")
    if 'run' in by:
        shown = [f'{word} {minutes(by["run"]["groups"][word])}' for word in GROUPS if (by['run'].get('groups') or {}).get(word) is not None]
        parts.append(f"run {minutes(by['run']['seconds'])}" + (f' ({", ".join(shown)})' if shown else ''))
    if 'merge' in by and by['merge']['seconds']:
        parts.append(f"merge {minutes(by['merge']['seconds'])}")
    if not parts:
        return None
    text = tokens_text(item['tokens'])
    return 'time: ' + ', '.join(parts) + ('; tokens ' + text if text else '')
