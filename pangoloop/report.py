"""`pangoloop report <run> [--json]`: one documented form of what a run did and cost, for a caller that keeps statistics of
runs (a dispatcher, a script). Added December 3, 2026. The form is written in docs/SETUP.md (section
"Reading a run from a program"); `REPORT_VERSION` is its version: a field is only ever ADDED within one version, a change of the meaning of
a field raises it.

The report reads files only (state.json, result.json, plan.md, the request files, rulings.md, the `runner` file) and imports
nothing of the engine's `graph` module. It works for a run in any state, and for a folder of an older engine that lacks newer
files: what cannot be known is `null` and is named in `missing` (path and reason); a number is never guessed and never 0
for "not known". Money and tokens are the sums of what the workers' records state (pangoloop/costs.py's rules).

Words mapped from the engine's own: a worker's kind is `first` (the node's first worker), `again` (a later worker of the same
node, after a failure or an answered request), `repair` (`<node>-fix<k>`, after a review or an acceptance), `rebase` (the
repair at integration), `review`, `script` (a script node), `spend` (money a command reported). A node's `seconds` is the time
from its first worker's start to its last worker's end (plus the commands' seconds for an acceptance node, which runs them
between workers); `repair_rounds` counts the repair workers of the node.
"""
import argparse
import datetime
import json
import os
import re
import sys

from pangoloop import acceptor, costs, measure, paths, requests, resume, rulings, status, timing
from pangoloop.plan import exclusive_names, kind_of, parse_nodes

REPORT_VERSION = 1
UNSEALED_WORDS = 'unsealed by ruling'   # the line `sealed run` prints for a key whose last test a ruling dropped
TOKEN_KINDS = costs.TOKEN_KINDS
KIND_WORD = {'node': 'first', 'repair': 'repair', 'acceptance-repair': 'repair', 'rebase-repair': 'rebase', 'review': 'review'}
STATE_WORD = {'pending': 'waiting'}


def parse_time(text) -> float | None:
    try:
        return datetime.datetime.strptime(str(text), '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=datetime.timezone.utc).timestamp()
    except ValueError:
        return None


def number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


class Gaps:
    """The `missing` list: where a number could not be filled, and why. One entry per path."""

    def __init__(self):
        self.items: dict[str, str] = {}

    def add(self, path: str, reason: str) -> None:
        self.items.setdefault(path, reason)

    def listing(self) -> list[str]:
        return [f'{path}: {reason}' for path, reason in self.items.items()]


def is_model(record: dict) -> bool:
    return record.get('model') != 'script'


def worker_tokens(record: dict) -> dict:
    usage = record.get('usage') if isinstance(record.get('usage'), dict) else {}
    return {kind: (usage[kind] if number(usage.get(kind)) else None) for kind in TOKEN_KINDS}


def sum_tokens(parts: list[dict]) -> dict:
    """Per kind the sum of the known numbers; None when no part states that kind."""
    found = {}
    for kind in TOKEN_KINDS:
        known = [part[kind] for part in parts if number(part.get(kind))]
        found[kind] = sum(known) if known else None
    return found


def cost_block(records: list[dict]) -> dict:
    """{usd, partial, unpriced_models, reported_usd} for some records (costs.py's rules; the record's own `cost_usd` first)."""
    total, known, unknown, reported, reports = 0.0, 0, 0, 0.0, 0
    unpriced: set[str] = set()
    counted = 0
    for record in records:
        if not is_model(record):
            if record.get('cost_source') == 'reported' and number(record.get('cost_usd')):
                reported += record['cost_usd']
                reports += 1
            continue
        counted += 1
        cost = costs.cost_of(record, {})
        if cost is None:
            unknown += 1
            if record.get('usage'):   # tokens were stated, so what is missing is the price
                unpriced.add(str(record.get('reported_model') or record.get('model') or '?'))
        else:
            total += cost
            known += 1
    total += reported
    nothing_known = bool(unknown) and not known and total <= 0   # all unpriced, commands reported 0 or nothing: 0 would read as free
    usd = round(total, 6) if (known or reports or not counted) and not nothing_known else None
    return {'usd': usd, 'partial': bool(unknown), 'unpriced_models': sorted(unpriced),
            'reported_usd': round(reported, 6) if reports else None,
            'why_unknown': costs.why_unknown(sorted(unpriced), 0, unknown) if unknown else None}


def worker_json(record: dict, kind: str, gaps: Gaps, where: str) -> dict:
    model = is_model(record)
    tokens = worker_tokens(record)
    usage = record.get('usage') if isinstance(record.get('usage'), dict) else {}
    cost = costs.cost_of(record, {}) if (model or record.get('cost_source') == 'reported') else None
    source = record.get('cost_source') or (costs.worker_cost(record, {})[1] if model else None)
    calls = usage.get('turns') if number(usage.get('turns')) else None
    if model:
        if not usage:
            gaps.add(f'{where}.tokens', 'the runner stated no usage for this worker')
        if cost is None:
            gaps.add(f'{where}.cost_usd', 'no price for the model' if usage else 'no token counts and no cost from the runner')
        if calls is None:
            gaps.add(f'{where}.model_calls', 'the runner did not state the number of model calls (turns)')
    return {'worker': record.get('worker'), 'kind': kind, 'model': record.get('reported_model') or record.get('model'),
            'provider': record.get('provider'), 'seconds': record.get('seconds') if number(record.get('seconds')) else None,
            'exit': record.get('exit'), 'ok': bool(record.get('ok')), 'limit_waits': record.get('limit_waits'),
            'project_wait_seconds': record.get('project_wait_seconds') if number(record.get('project_wait_seconds')) else None,
            'tokens': tokens, 'cost_usd': cost, 'cost_source': source, 'model_calls': calls}


def base_node(name: str, known: set[str]) -> str | None:
    """The plan node a record's `node` belongs to (`a-fix1`, `a-rebase2` belong to `a`); None when it belongs to no node."""
    if name in known:
        return name
    found = re.match(r'^(.*)-(?:fix|rebase)\d+$', name or '')
    return found.group(1) if found and found.group(1) in known else None


def worker_kinds(records: list[dict], nodes: dict[str, dict]) -> list[str]:
    """The report's kind word of each record, in order."""
    seen: set[str] = set()
    words = []
    for record in records:
        if not is_model(record):
            words.append('spend' if record.get('command_kind') else 'script')
            continue
        word = KIND_WORD.get(record.get('worker_kind') or '', None)
        if word is None:   # an older record without the engine's word: from the tag
            name = re.sub(r'^\d+-', '', str(record.get('worker') or ''))
            word = 'rebase' if re.search(r'-rebase\d+$', name) else 'repair' if re.search(r'-fix\d+$', name) else 'first'
        if word == 'first':
            key = str(record.get('node'))
            word = 'again' if key in seen else 'first'
            seen.add(key)
        words.append(word)
    return words


def wall_seconds(segments, alive: bool, gaps: Gaps) -> float | None:
    """The engine's time over all segments of the run (the gaps between a stop and a resume are not counted)."""
    now = datetime.datetime.now(datetime.timezone.utc).timestamp()
    total = 0.0
    for segment in segments or []:
        start = parse_time(segment.get('started_at'))
        end = parse_time(segment.get('ended_at')) if segment.get('ended_at') else (now if alive else None)
        if start is None or end is None:
            gaps.add('wall_seconds', 'a segment of the run has no recorded start or end')
            return None
        total += max(0.0, end - start)
    return round(total, 1) if segments else None


def waited_seconds(segments, wall, gaps: Gaps) -> float | None:
    """The seconds of the run in which nothing worked and a request waited for its answer (they do not count toward the run's
    time limit), summed over the segments. Null, and named, for a run of an engine that did not measure it."""
    if not segments or wall is None:
        return None
    values = [segment.get('waited_seconds') for segment in segments]
    if not all(number(value) for value in values):
        gaps.add('waited_seconds', 'the engine that ran this did not measure the time spent waiting for answers')
        return None
    return round(sum(values), 1)


def node_state(node_id: str, final: dict, progress: dict) -> str:
    return final.get(node_id) or STATE_WORD.get(progress.get('status'), progress.get('status')) or 'waiting'


def acceptance_rounds(entries: list[dict]) -> list[dict]:
    rounds = []
    for entry in entries:
        failed = [str(item.get('command')) for item in entry.get('commands') or [] if item.get('exit') != 0]
        late = [str(item.get('command')) for item in entry.get('commands') or [] if item.get('retries') and item.get('exit') == 0]
        rounds.append({'round': entry.get('round'), 'passed': not failed and bool(entry.get('commands')), 'failed_commands': failed,
                       'passed_on_retry': late, 'retries': sum(len(item.get('retries') or []) for item in entry.get('commands') or [])})
    return rounds


def node_waited(progress: dict) -> float | None:
    """What a node waited for a lock and for a place together; None when its record states neither."""
    parts = [progress[name] for name in ('exclusive_wait_seconds', 'place_wait_seconds') if number(progress.get(name))]
    return round(sum(parts), 1) if parts else None


def fix_rounds_of(plan_node: dict) -> int | None:
    """The node's own `fix_rounds` (the plan field), or null when it has none (the run's max_fix_rounds then holds)."""
    text = str(plan_node.get('fix_rounds') or '').strip()
    return int(text) if text.isdigit() else None


def command_entry(item: dict, kind: str | None = None, round_number=None) -> dict:
    """One command of the report: what ran, when it started (epoch seconds; null for a run of an engine that did not record it),
    how long it took and how it ended."""
    started = item.get('started')
    return {'what': item.get('command', item.get('what')), 'started': started if number(started) else None,
            'seconds': item.get('seconds'), 'exit': item.get('exit'), 'kind': kind or item.get('kind'), 'round': round_number}


def build(folder: str) -> dict:
    gaps = Gaps()
    facts = status.run_state(folder)
    saved, result = facts['saved'] or {}, facts['result'] or {}
    info = {**result, **saved}   # state.json is the more recent of the two
    state_word = facts['state']
    name = os.path.basename(folder.rstrip(os.sep))
    if not saved and not result:
        gaps.add('state', 'no readable state.json or result.json (a run of an older engine, or a run that has not written them yet)')
    try:
        plan = parse_nodes(status._text(os.path.join(folder, 'plan.md')) or '', strict=False)
    except Exception:
        plan = []
    if not plan:
        gaps.add('nodes', 'no readable plan.md')
    records = saved.get('records') if isinstance(saved.get('records'), list) else result.get('workers')
    records = [item for item in (records or []) if isinstance(item, dict)]
    if not records and not saved.get('records') and not result.get('workers'):
        gaps.add('workers', 'no worker records in state.json or result.json')
    progress = saved.get('nodes') if isinstance(saved.get('nodes'), dict) else {}
    final = result.get('nodes') if isinstance(result.get('nodes'), dict) else {}
    reasons = result.get('node_reasons') if isinstance(result.get('node_reasons'), dict) else {}
    order = [node['id'] for node in plan] or list(progress or final)
    by_id = {node['id']: node for node in plan}
    known = set(order)
    kinds = worker_kinds(records, by_id)
    per_node: dict[str, list[tuple[dict, str]]] = {node_id: [] for node_id in order}
    loose: list[dict] = []
    for record, kind in zip(records, kinds):
        owner = base_node(str(record.get('node')), known)
        (per_node[owner].append((record, kind)) if owner else loose.append(record))
    review_words = list(saved.get('verdicts') or result.get('review_verdicts') or [])
    review_log = saved.get('review_log') if isinstance(saved.get('review_log'), list) else None
    review_records = [record for record, kind in zip(records, kinds) if kind == 'review']
    verdicts: dict[str, list[str]] = {}
    if review_log is not None and len(review_log) == len(review_words):   # the engine kept each verdict with its node and worker
        for item in review_log:
            owner = base_node(str(item.get('node')), known)
            if owner:
                verdicts.setdefault(owner, []).append(item.get('verdict'))
    elif review_records and len(review_records) == len(review_words):
        for record, word in zip(review_records, review_words):
            owner = base_node(str(record.get('node')), known)
            if owner:
                verdicts.setdefault(owner, []).append(word)
    elif review_records or review_words:
        gaps.add('nodes[].review_verdicts', 'the verdicts could not be matched to review workers (counts differ)')
    logged = saved.get('commands') if isinstance(saved.get('commands'), list) else None   # script steps and integration checks
    entries = [item for item in (saved.get('acceptance') if saved.get('acceptance') is not None else result.get('acceptance')) or []
               if isinstance(item, dict)]
    copies = {item.get('node'): item for item in (saved.get('copies') if saved.get('copies') is not None else result.get('own_copies')) or []
              if isinstance(item, dict)}
    nodes = []
    for node_id in order:
        plan_node = by_id.get(node_id, {})
        info_n = progress.get(node_id) or {}
        kind = kind_of(plan_node) or None
        if not plan_node:
            gaps.add(f'nodes[{node_id}].kind', 'the plan is not readable')
        pairs = per_node[node_id]
        mine = [record for record, _ in pairs]
        workers = [worker_json(record, word, gaps, f'nodes[{node_id}].workers[{record.get("worker")}]') for record, word in pairs]
        tokens = sum_tokens([worker['tokens'] for worker in workers])
        sessions = [worker for worker, (record, _) in zip(workers, pairs) if is_model(record)]
        spans = [(record['started'], record['started'] + record.get('seconds', 0)) for record in mine
                 if number(record.get('started')) and record.get('started') and number(record.get('seconds'))]
        my_entries = [item for item in entries if item.get('node') == node_id]
        command_seconds = sum(c.get('seconds') or 0 for item in my_entries for c in item.get('commands') or [])
        seconds = None
        if spans:
            seconds = max(end for _, end in spans) - min(start for start, _ in spans) + command_seconds
        elif my_entries:
            seconds = command_seconds
        if seconds is None and (mine or my_entries or (info_n.get('status') not in (None, 'pending'))):
            gaps.add(f'nodes[{node_id}].seconds', 'no worker or command with a recorded start and duration')
        if kind == 'acceptance':
            commands = [command_entry(c, 'acceptance', item.get('round')) for item in my_entries for c in item.get('commands') or []]
            if any(c['started'] is None for c in commands):
                gaps.add(f'nodes[{node_id}].commands[].started', 'the engine that ran this recorded no start time of a command')
        elif kind in ('script', 'build') and logged is not None:
            commands = [command_entry(item) for item in logged if isinstance(item, dict) and item.get('node') == node_id]
        elif kind == 'review':
            commands = []   # a review node runs no commands: an empty list, and nothing about it in `missing`
        else:
            commands = 'missing'
            if kind in ('script', 'build'):
                gaps.add(f'nodes[{node_id}].commands', 'the engine that ran this recorded the commands of acceptance nodes only')
        if kind == 'review':
            if review_log is not None:
                reviews = [{'worker': item.get('worker'), 'verdict': item.get('verdict'), 'findings': item.get('findings')}
                           for item in review_log if isinstance(item, dict) and base_node(str(item.get('node')), known) == node_id]
            else:
                reviews = 'missing'
                gaps.add(f'nodes[{node_id}].reviews', 'the engine that ran this did not record a verdict with its worker')
        else:
            reviews = []
        fact = copies.get(node_id)
        node_cost = cost_block(mine)
        nodes.append({'id': node_id, 'kind': kind, 'role': plan_node.get('role') or None,
                      'state': node_state(node_id, final, info_n),
                      'reason': info_n.get('reason') or reasons.get(node_id) or None,
                      'seconds': seconds, 'repair_rounds': sum(1 for word in (w['kind'] for w in workers) if word in ('repair', 'rebase')),
                      'review_verdicts': verdicts.get(node_id, []) if kind == 'review' else [], 'reviews': reviews,
                      'acceptance_rounds': acceptance_rounds(my_entries) if kind == 'acceptance' else [],
                      'integration': {key: value for key, value in fact.items() if key != 'node'} if fact else None,
                      'scope_checks': list(info_n.get('scope_checks') or []),
                      'exclusive': exclusive_names(plan_node.get('exclusive') or ''), 'fix_rounds_limit': fix_rounds_of(plan_node),
                      'exclusive_wait_seconds': info_n.get('exclusive_wait_seconds')
                      if number(info_n.get('exclusive_wait_seconds')) else None,
                      'skipped': info_n.get('skipped') or None,
                      'place_wait_seconds': info_n.get('place_wait_seconds') if number(info_n.get('place_wait_seconds')) else None,
                      'waited_seconds': node_waited(info_n),
                      'cost': node_cost, 'tokens': tokens, 'sessions': len(sessions), 'workers': workers,
                      'commands': commands})
        if kind == 'acceptance' and UNSEALED_WORDS in ' '.join(str(c.get('tail')) for item in my_entries for c in item.get('commands') or []
                                                              if 'sealed run' in str(c.get('command'))):
            nodes[-1]['outcome'] = UNSEALED_WORDS   # the last test was dropped by a ruling: the check passed with nothing to run
    # The run: every record, including those of no node (a check of the whole run that reported money).
    cost = cost_block(records)
    run_tokens = sum_tokens([worker_tokens(record) for record in records if is_model(record)])
    models = [record for record in records if is_model(record)]
    calls = [record['usage']['turns'] for record in models
             if isinstance(record.get('usage'), dict) and number(record['usage'].get('turns'))]
    if cost['usd'] is None:
        gaps.add('cost.usd', 'no worker has a known cost')
    for kind in TOKEN_KINDS:
        if run_tokens[kind] is None and models:
            gaps.add(f'tokens.{kind}', 'no worker stated it')
    loose_cost = cost_block(loose)
    started = facts['started']
    ended = facts['ended'] or next((s.get('ended_at') for s in reversed(info.get('segments') or []) if s.get('ended_at')), None)
    if not started:
        gaps.add('started', 'no started_at file and no segment in state.json')
    if state_word != 'running' and not ended:
        gaps.add('ended', 'the run has no recorded end')
    alive = state_word == 'running'
    wall = wall_seconds(info.get('segments'), alive, gaps)
    if wall is None and 'wall_seconds' not in gaps.items and not info.get('segments'):
        gaps.add('wall_seconds', 'no segments recorded')
    reason = result.get('reason') or saved.get('stop_reason')   # state.json has it as soon as the engine knows it
    if state_word not in ('running',) and not result and not reason:
        gaps.add('stop_reason', 'the run left no result.json')
    isolated = bool(info.get('isolated'))
    if isolated and state_word == 'verified' and not info.get('result_commit'):
        gaps.add('result_commit', 'a verified isolated run states no result commit (an empty change makes none)')
    runner = status._text(os.path.join(folder, 'runner')) or info.get('runner')
    if not runner:
        gaps.add('runner', 'no runner file and none in state.json')
    items = requests.load_requests(folder)
    asks = []
    for item in items:
        closed = item['answered_at'] or (item.get('retried_at') if item['state'] == 'retried' else None)   # a retried request waited until the retry
        asked, answered = parse_time(item['asked_at']), parse_time(closed) if closed else None
        wait = round(answered - asked, 1) if asked is not None and answered is not None else None
        if item['state'] == 'answered' and wait is None:
            gaps.add(f"requests[{item['id']}].waited_seconds", 'the request file has no answered_at')
        asks.append({'id': item['id'], 'node': item['node'], 'worker': item['worker'], 'for': item['for'],
                     'state': item['state'], 'asked_at': item['asked_at'] or None, 'answered_at': item['answered_at'],
                     'answered_by': item['answered_by'], 'waited_seconds': wait, 'escalated': bool(item['escalated_at']), 'no_answer_at': item.get('no_answer_at')})
    waited_run = waited_seconds(info.get('segments'), wall, gaps)
    waits = [record['project_wait_seconds'] for record in models if number(record.get('project_wait_seconds'))]
    limits = info.get('limits') if isinstance(info.get('limits'), dict) else None
    rules = rulings.load(folder) or rulings.from_requests(folder)
    from pangoloop import taskstages
    report = {'report_version': REPORT_VERSION, 'run': name, 'state': state_word, 'verdict': facts['verdict'],
              'verified_by': taskstages.proof_run(folder),
            'stop_reason': reason, 'started': started, 'ended': ended, 'wall_seconds': wall,
            'waited_seconds': waited_run, 'working_seconds': round(max(0.0, wall - waited_run), 1) if waited_run is not None else None,
            'isolated': isolated, 'base': info.get('base'), 'result_branch': info.get('result_branch'),
            'result_commit': info.get('result_commit'), 'landed': bool(info.get('landed')),
            'landed_at': info.get('landed_at'), 'landed_on': info.get('landed_on'), 'slot': info.get('slot'),
            'limits': {key: limits.get(key) for key in ('max_cost_usd', 'run_seconds', 'max_workers_project')} if limits else None,
            'project_wait_seconds': round(sum(waits), 1) if waits else None, 'runner': runner,
            'cost': cost, 'unattributed_usd': loose_cost['usd'] if loose else None, 'tokens': run_tokens,
            'sessions': len(models), 'model_calls': sum(calls) if calls else None,
            'frozen': dict(info.get('frozen') or {}),
            'nodes': nodes, 'requests': asks, 'rulings': len(rules), 'missing': gaps.listing(),
            'labels': {str(k): str(v) for k, v in (info.get('labels') or {}).items()} if isinstance(info.get('labels'), dict) else {}}
    shown = acceptor.record_of(folder) or result.get('acceptor') or saved.get('acceptor')   # the acceptor's record: per-item verdicts (`acceptance` of result.json is the rounds of the script nodes)
    report['timing'] = timing.of_run(report, info.get('segments'), shown)   # per-stage time and tokens, waits, who was wrong (pangoloop/timing.py)
    if measure.records_of(folder):   # only a run that measured requirements has the field: one record for each
        report['measured'] = measure.records_of(folder)
    if acceptor.record_of(folder):   # only a run with an acceptor node has the field: the verdicts, the observations, the workers' cost
        report['acceptance'] = acceptor.record_of(folder)
    boxes = saved.get('containers') if saved.get('containers') is not None else result.get('containers')
    if boxes:   # only a run that put commands in a container (`[container]`) has the field: one record for each command
        report['containers'] = [item for item in boxes if isinstance(item, dict)]
    if info.get('trees_exclude'):   # only a run made with `[paths] trees_exclude` has the field: the paths no tree of it checked out
        report['trees_exclude'] = [str(item) for item in info['trees_exclude']]
    return report


def costs_column(node: dict) -> str:
    """A node's cost for the table: `?` when not known, `>=$X` for a lower bound, `-` for a node that ran no model session and spent
    nothing (a zero there would read as a free model), else `$X`."""
    usd = node['cost']['usd']
    if usd is None:
        return '?'
    if not node['sessions'] and not usd:
        return '-'
    return ('>=' if node['cost']['partial'] else '') + f'${usd:.4f}'


def tokens_column(node: dict) -> str:
    """A node's tokens in/out for the table: `-` for a node that ran no model session, `?` for a number no worker stated."""
    if not node['sessions']:
        return '-'
    return '/'.join('?' if node['tokens'][kind] is None else str(node['tokens'][kind]) for kind in ('input', 'output'))


def timing_lines(data: dict) -> list[str]:
    """The `time:` line of a run, and one line for each acceptance failure whose culprit the record decides."""
    block = data.get('timing')
    if not block:
        return []
    lines = [line for line in (timing.run_line(data, block),) if line]
    for item in block.get('who_was_wrong') or []:
        lines.append('wrong: ' + (f"requirement {item['item']}" if item['source'] == 'acceptance' else f"review of {item['node']}") + f": {item['who']}")
    return lines


def show(data: dict) -> None:
    print(f"run {data['run']}: {data['state']}" + (f" (verdict {data['verdict']})" if data['verdict'] else '')
          + (f", reason: {data['stop_reason']}" if data['stop_reason'] else '')
          + (f"; verified by {data['verified_by']}; the first run {data['run']} ended not verified" if data.get('verified_by') else ''))
    wall = data['wall_seconds']
    print(f"started {data['started'] or '-'}, ended {data['ended'] or '-'}; "
          + ('time unknown' if wall is None else f'{wall:g} s')
          + (f" ({data['waited_seconds']:g} s of it waiting for answers)" if data.get('waited_seconds') else '') + f"; runner {data['runner'] or '-'}")
    cost = data['cost']
    text = costs.cost_text(cost, data['sessions'])
    if cost['partial'] and cost['unpriced_models']:
        text += '; ' + costs.missing_key_text(cost['unpriced_models'])
    tokens = data['tokens']
    print(f"cost {text}; {data['sessions']} model sessions; tokens in/out "
          + '/'.join('?' if tokens[k] is None else str(tokens[k]) for k in ('input', 'output')))
    if data['isolated']:
        print(f"result: {(data['result_commit'] or 'no commit')[:10]} on {data['result_branch']}, base {(data['base'] or '-')[:10]}; "
              + ('landed' if data['landed'] else 'not landed'))
    for node in data['nodes']:
        extra = []
        if node['repair_rounds']:
            extra.append(f"{node['repair_rounds']} repairs")
        if node['review_verdicts']:
            extra.append('reviews ' + ', '.join(node['review_verdicts']))
        if node.get('outcome'):
            extra.append(f"outcome: {node['outcome']}")
        if node['acceptance_rounds']:
            extra.append('acceptance ' + ', '.join('pass' if r['passed'] else 'fail' for r in node['acceptance_rounds']))
            for late in sorted({command for r in node['acceptance_rounds'] for command in r.get('passed_on_retry') or []}):
                extra.append(f'passed only on a retry: {late}')
        if node.get('skipped'):
            extra.append(f"skipped: {node['skipped']}")
        secs = node['seconds']
        print(f"  {node['id']:<16} {node['state']:<10} {'-' if secs is None else f'{secs:g}s':>7} "
              f"{costs_column(node):>9} {tokens_column(node):>14}  " + '; '.join(extra))
    for line in timing_lines(data):
        print(line)
    for line in measure.record_lines(data.get('measured') or []):
        print('  ' + line)
    for line in acceptor.record_lines(data.get('acceptance')):
        print('  ' + line)
    for item in data.get('containers') or []:
        print(f"  container {item.get('node') or '-'} {item.get('kind') or ''} `{str(item.get('command'))[:44]}`: {item.get('wall_seconds')} s, "
              f"waited {item.get('waited_seconds')} s, peak memory {item.get('peak_memory') or 'unknown'}, exit {item.get('exit')}")
    waited = [r for r in data['requests']]
    if waited:
        print(f"requests: {len(waited)} ({sum(1 for r in waited if r['state'] == 'open')} open), rulings: {data['rulings']}")
    if data['missing']:
        print(f"missing: {len(data['missing'])} fields (use --json for the list)")


def is_run_folder(folder: str) -> bool:
    return os.path.isdir(folder) and any(os.path.exists(os.path.join(folder, name)) for name in
                                         ('plan.md', 'state.json', 'result.json', 'started_at', resume.LOCK_FILE, 'workers'))


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog='pangoloop report', description='What a run did and cost, in one documented form.',
                                     epilog='example:\n  pangoloop report plan-20261120-101500 --json',
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('run', help='a run name (or the path of a run folder)')
    parser.add_argument('--json', action='store_true', help='one JSON object; the fields are written in docs/SETUP.md')
    args = parser.parse_args(argv)
    folder = os.path.abspath(args.run).rstrip(os.sep) if os.sep in args.run else os.path.join(paths.runs_folder(), args.run)
    if not is_run_folder(folder):
        print(f'pangoloop: no run {os.path.basename(folder)} in {os.path.dirname(folder)} (no run folder with a plan, state or result)',
              file=sys.stderr)
        return 2
    data = build(folder)
    print(json.dumps(data, indent=1)) if args.json else show(data)
    return 0
