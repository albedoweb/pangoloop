"""A live, read-only view of one script_graph.py run, served on 127.0.0.1.

    python3 -m pangoloop view [<run name>] [--port 5420]

(Moved from run_view.py into the package on November 18, 2026. The runs folder is $RUN_VIEW_RUNS, else $PANGOLOOP_RUNS,
else <current folder>/.pangoloop/runs, the same default as the engine's (pangoloop/paths.py). The plan format, the
routes and the patterns are read from pangoloop/plan.py, shared with the engine.)

It READS <runs folder>/<run name>/ (and $RUN_VIEW_REPORTS/<TASK>/ for the grade, when set). It starts no session and runs no
command. The one thing it writes (added 2026-11-17, SG_HUMAN runs): a person's answer to an open request of a node,
as human/<node>-<k>.answer.txt, through POST /api/run/<name>/human/<node>-<k> (same-origin only, only for a request
that is open, at most 20,000 characters; the text is stored, never executed). When a request opens the server also
raises one desktop notification whose body ends with the page's address (terminal-notifier if installed, so a click
opens it; else macOS osascript, whose click does not). RUN_VIEW_NOTIFY=0 or SG_HUMAN_NOTIFY=0 turns it off.

When the project has a queue, the page opens on the queue view (added 2026-12-05): the overview and each task's page, drawn from
GET /api/queue (the document of `queue status --json --full`, pangoloop/queuedata.py), with today's run view inside a task's page.
Addresses: #/, #/details, #/task/<id>, #/task/<id>/run/<run>, #/run/<run>, and /node/<node> for an open node; /?run=<name> still
works. The page is light only: one palette of colour tokens on :root. Its
script is the queue part of PAGE; the functions between QUEUE-PURE-BEGIN and QUEUE-PURE-END touch no page and are tested under node
(tests/test_queue_page.py). It writes nothing of its own. Everything the run view shows comes from /api/run/<name>, built fresh from the files on each request:

  plan.md                      nodes: label, category, role, depends_on, TASK, VERIFY (the commands)
  started_at / finished_at     the run's clock (UTC); no finished_at = still running
  result.json                  written when the run ends: verdict, node statuses, worker records
  workers/<nn>-<node>/         one Hermes session: prompt.txt (its mtime = start), events.jsonl (the stream),
                               answer.md (written when it ended), stderr.log
      <nn>-<node>-fixN / -rebaseN   repair workers, attached to <node>
  acceptance-<node>-<n>.json   one round of the scripted acceptance node (commands with exit and seconds)
  wt/<node>/                   a build node's own copy; present until its work is integrated
  $RUN_VIEW_REPORTS/<TASK>/<run>/grade/grade.json and $RUN_VIEW_REPORTS/<TASK>/results.jsonl   after grading
  $RUN_VIEW_REPORTS/<TASK>/<run>/regrade-*/regrade.json (or only REGRADE.md)   a later regrade by hand
The page keeps three facts apart, each with its own label: `run` (the engine's verdict), `grade` (the grader's) and
`regrade`; /api/runs and /api/run/<name> carry them as `facts`.

The worker's tail comes from /api/run/<name>/worker/<tag> (only for the node whose panel is open).
human/<node>-<k>.json        (SG_HUMAN runs) a request a node made to the person; <node>-<k>.answer.txt is the answer
Large events.jsonl files are summarised incrementally (cached per file; only appended bytes are read again) and the
live tail reads only the end of the file.
"""
import calendar
import collections
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from pangoloop import config, paths, rulings
from pangoloop.plan import (ASK_LINE, DEFAULT_MAX_FIX_ROUNDS, FINDING_LINE, VERDICT, kind_of, last_verdict, parse_nodes, person_commands,
                            worker_kind)
from pangoloop.runners import LEGACY_RUNNER, get_runner

# The viewer's own routes (for a node that has no worker yet) come from the same configuration as the engine's; a run's
# stream is read by the runner that run recorded (`runner_of`), never by anything here.
ROUTES, DEFAULT_ROUTE = config.load().routes_table()

# The runs folder: the same default as the engine's. The grading reports are the using project's (not part of the
# package): a folder `<task>/<run>/grade/grade.json` and `<task>/results.jsonl`, named by $RUN_VIEW_REPORTS. With the
# variable unset REPORTS is empty and the page's facts about a grade are absent (no default folder is guessed).
RUNS = paths.runs_folder(viewer=True)
REPORTS = os.environ.get('RUN_VIEW_REPORTS', '')
ANSWER_LIMIT = 20000
NOTIFY = os.environ.get('RUN_VIEW_NOTIFY', '1') != '0' and os.environ.get('SG_HUMAN_NOTIFY', '1') != '0'
PORT = 5420   # set by main(); the notification names this address
LOCK = threading.Lock()


# ---------------------------------------------------------------- small helpers

def rd(path, limit=None):
    """Text of a file, or None when it is missing or cannot be read (locked folders count as 'not available yet')."""
    try:
        with open(path, errors='replace') as handle:
            return handle.read(limit) if limit else handle.read()
    except OSError:
        return None


def rd_json(path):
    text = rd(path)
    if text is None:
        return None
    try:
        return json.loads(text)
    except ValueError:
        return None


def mtime(path):
    try:
        return os.stat(path).st_mtime
    except OSError:
        return None


def iso_epoch(text):
    try:
        return calendar.timegm(time.strptime(text.strip(), '%Y-%m-%dT%H:%M:%SZ'))
    except (ValueError, AttributeError):
        return None


def listdir(path):
    try:
        return sorted(os.listdir(path))
    except OSError:
        return []


def short(value, limit):
    text = ' '.join(str(value if value is not None else '').split())
    return text if len(text) <= limit else text[:limit - 1] + '…'


def readable_dir(path):
    return os.path.isdir(path) and os.access(path, os.R_OK | os.X_OK)


# ---------------------------------------------------------------- events.jsonl summaries (incremental, cached)

class Summary:
    def __init__(self, inode, runner):
        self.inode = inode
        self.runner = runner
        self.offset = 0
        self.events = 0
        self.texts = 0
        self.tools = collections.Counter()
        self.tool_errors = 0
        self.model = None
        self.first_ts = None
        self.result = None   # the final result record: {'exit_code', 'tokens'}

    def feed(self, line):
        if not line.strip():
            return
        self.events += 1
        for record in self.runner.parse_events(line):   # the runner knows its stream; the page sees neutral records
            kind = record['kind']
            if kind == 'text':
                self.texts += 1
            elif kind == 'tool_result':
                if record.get('error'):
                    self.tool_errors += 1
            elif kind == 'tool':
                self.tools[str(record.get('tool'))] += 1
            elif kind == 'start' and record.get('init', True):
                self.model = record.get('model') or self.model
                ts = record.get('ts')
                self.first_ts = ts / 1000 if isinstance(ts, (int, float)) else self.first_ts
            elif kind == 'result':
                self.result = {'exit_code': record.get('exit_code'), 'tokens': record.get('tokens')}


CACHE: dict = {}


def summarize(path, runner):
    try:
        stat = os.stat(path)
    except OSError:
        return None
    with LOCK:
        summary = CACHE.get(path)
        if summary is None or summary.inode != stat.st_ino or stat.st_size < summary.offset:
            summary = Summary(stat.st_ino, runner)
        if stat.st_size > summary.offset:
            try:
                with open(path, 'rb') as handle:
                    handle.seek(summary.offset)
                    chunk = handle.read(stat.st_size - summary.offset)
            except OSError:
                return summary
            end = chunk.rfind(b'\n')
            if end >= 0:   # only whole lines; a half-written one is read next time
                for line in chunk[:end].split(b'\n'):
                    summary.feed(line)
                summary.offset += end + 1
        CACHE[path] = summary
        return summary


ITEM_KINDS = {'text': 'says', 'tool': 'call', 'tool_result': 'result', 'start': 'start', 'result': 'end'}


def tail_events(path, runner, count=40):
    """The last `count` events in plain words, reading only the end of the file; the runner turns each line into a
    neutral record and this only lays them out."""
    try:
        size = os.stat(path).st_size
        handle = open(path, 'rb')
    except OSError:
        return []
    window = 256 * 1024
    with handle:
        while True:
            start = max(0, size - window)
            handle.seek(start)
            data = handle.read(size - start)
            lines = data.split(b'\n')
            if not data.endswith(b'\n'):
                lines = lines[:-1]            # half-written last line
            if start > 0:
                lines = lines[1:]             # cut in the middle of a line
            items = []
            for line in lines:
                if not line.strip():
                    continue
                for record in runner.parse_events(line):
                    kind, ts = record['kind'], record.get('ts')
                    if kind == 'text':
                        if items and items[-1]['kind'] == 'says':
                            items[-1]['text'] += record['text']
                        else:
                            items.append({'kind': 'says', 'ts': ts, 'text': record['text']})
                    elif kind == 'tool':
                        items.append({'kind': 'call', 'ts': ts, 'name': record.get('tool'), 'text': record.get('input', '')})
                    elif kind == 'tool_result':
                        items.append({'kind': 'result', 'ts': ts, 'name': record.get('tool'),
                                      'error': bool(record.get('error')), 'ms': record.get('ms'),
                                      'text': record.get('text', '')})
                    elif kind in ('start', 'result'):
                        items.append({'kind': ITEM_KINDS[kind], 'ts': ts, 'text': record.get('text', '')})
            if len(items) > count or start == 0 or window >= 32 * 1024 * 1024:
                break
            window *= 4
    items = items[-count:]
    for item in items:
        if item['kind'] == 'says':
            item['text'] = short(item['text'], 400)
    return items


RUNNERS: dict = {}


def worker_runner(name, tag):
    """What reads a worker's events: the run's runner, except for a script node, whose engine-written stream is the
    `script` one."""
    folder = os.path.join(RUNS, name)
    _, nodes = load_plan(os.path.join(folder, 'plan.md'))
    node_id = re.sub(r'^\d+-', '', tag)
    if any(node['id'] == node_id and kind_of(node) == 'script' for node in nodes):
        return get_runner('script')
    return runner_of(folder)[1]


def runner_of(folder):
    """The runner a run folder says it used (the file `runner`, else `runner` of result.json), else LEGACY_RUNNER (the one every
    run before the Claude Code runner existed used). A name that is not a runner here also reads as that (the page then shows what it can)."""
    name = (rd(os.path.join(folder, 'runner')) or '').strip() or str((rd_json(os.path.join(folder, 'result.json')) or {}).get('runner') or '')
    name = name or LEGACY_RUNNER
    if name not in RUNNERS:
        try:
            RUNNERS[name] = get_runner(name)
        except SystemExit:
            RUNNERS[name] = get_runner(LEGACY_RUNNER)
    return name, RUNNERS[name]


# ---------------------------------------------------------------- plan

PLAN_CACHE: dict = {}


def load_plan(path):
    try:
        stat = os.stat(path)
    except OSError:
        return None, []
    key = (stat.st_mtime, stat.st_size)
    cached = PLAN_CACHE.get(path)
    if cached and cached[0] == key:
        return cached[1], cached[2]
    text = rd(path) or ''
    nodes = parse_nodes(text, strict=False)
    PLAN_CACHE[path] = (key, text, nodes)
    return text, nodes


# ---------------------------------------------------------------- results.jsonl index (name -> row)

INDEX_CACHE: dict = {}


def results_index():
    index = {}
    for task in (listdir(REPORTS) if REPORTS else []):
        path = os.path.join(REPORTS, task, 'results.jsonl')
        key = mtime(path)
        if key is None:
            continue
        cached = INDEX_CACHE.get(path)
        if not cached or cached[0] != key:
            rows = []
            for line in (rd(path) or '').splitlines():
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    pass
            INDEX_CACHE[path] = cached = (key, rows)
        for row in cached[1]:
            if isinstance(row, dict) and row.get('name'):
                index[row['name']] = row
    return index


# ---------------------------------------------------------------- three facts about a run: run, grade, regrade
# `run` is the engine's verdict (what the nodes' colours mean); `grade` is what the grader said afterwards (results.jsonl,
# the count from grade/grade.json); `regrade` is a later correction by hand (regrade-*/regrade.json, or only REGRADE.md).
# A missing or unreadable reports folder is "no grade", never an error.

GRADE_CACHE: dict = {}


def run_word(state):
    text = str(state or '').replace('finished: ', '').replace('stopped_by_human', 'stopped by the human')
    return text.replace('no_answer_from_human', 'no answer from the human').replace('_', ' ')


def hidden_count(task, name):
    """'83/86' from the 'hidden tests' check of the grade record, or None."""
    if not REPORTS:
        return None
    path = os.path.join(REPORTS, str(task), name, 'grade', 'grade.json')
    key = mtime(path)
    if key is None:
        return None
    cached = GRADE_CACHE.get(path)
    if not cached or cached[0] != key:
        count = None
        data = rd_json(path)
        for check in (data.get('checks') or []) if isinstance(data, dict) else []:
            if isinstance(check, dict) and check.get('check') == 'hidden tests':
                found = re.search(r'(\d+) passed \((\d+)\)', str(check.get('detail') or ''))
                count = f'{found.group(1)}/{found.group(2)}' if found else None
        GRADE_CACHE[path] = cached = (key, count)
    return cached[1]


def grader_commands(task, name):
    """The counts the grader's own run of the project's commands printed, from grade.json: [{'label','passed','total'}].
    A check `command <label>` whose detail ends in `N passed (M)` has one (the last such pair: the tests, not the files)."""
    data = rd_json(os.path.join(REPORTS, str(task), name, 'grade', 'grade.json')) if REPORTS else None
    out = []
    for check in (data.get('checks') or []) if isinstance(data, dict) else []:
        label = str(check.get('check') or '') if isinstance(check, dict) else ''
        if label.startswith('command '):
            pairs = re.findall(r'(\d+) passed \((\d+)\)', str(check.get('detail') or ''))
            if pairs:
                out.append({'label': label[8:], 'passed': int(pairs[-1][0]), 'total': int(pairs[-1][1])})
    return out


def find_regrade(task, name):
    """The newest `regrade-*` folder (by name) of the run's report folder that has a record, as a dict; or None."""
    if not REPORTS:
        return None
    base = os.path.join(REPORTS, str(task), name)
    for folder in sorted((d for d in listdir(base) if d.startswith('regrade-')), reverse=True):
        path = os.path.join(base, folder)
        jpath, mpath = os.path.join(path, 'regrade.json'), os.path.join(path, 'REGRADE.md')
        if os.path.exists(jpath):
            data = rd_json(jpath)
            if isinstance(data, dict) and isinstance(data.get('passed'), bool):
                return {'status': 'passed' if data['passed'] else 'failed', 'tests': data.get('hidden_tests'),
                        'original': data.get('original'), 'date': data.get('date'), 'summary': data.get('summary'),
                        'note': data.get('note'), 'folder': folder}
            return {'status': 'unreadable', 'folder': folder}
        if os.path.exists(mpath):
            lines = [x.strip() for x in (rd(mpath, 4000) or '').splitlines() if x.strip() and not x.lstrip().startswith('#')]
            return {'status': 'note', 'summary': lines[0] if lines else None, 'note': 'REGRADE.md', 'folder': folder}
    return None


# --- the line of what the run's own acceptance counted. One small function per output pattern.

def parse_vitest(text):
    """vitest's summary: `Tests  2 failed | 1204 passed (1206)`. The last such line wins."""
    found = re.findall(r'^\s*Tests\s+(?:(\d+) failed \| )?(?:(\d+) passed)?.*?\((\d+)\)', text or '', re.M)
    if not found:
        return None
    failed, passed, _ = found[-1]
    return {'passed': int(passed or 0), 'failed': int(failed or 0)}


def parse_playwright(text):
    """Playwright's summary lines at the start of a line: `1 failed`, `1 flaky`, `5 did not run`, `12 passed (1.3m)`."""
    counts = {}
    for number, word in re.findall(r'^\s*(\d+) (passed|failed|flaky|skipped|did not run)\b', text or '', re.M):
        counts[word] = int(number)
    if not ({'passed', 'failed', 'flaky'} & set(counts)):
        return None
    return {'passed': counts.get('passed', 0), 'failed': counts.get('failed', 0), 'flaky': counts.get('flaky', 0)}


def parse_generic(text):
    """Any `N passed` / `N failed` in the text (the last of each)."""
    passed, failed = re.findall(r'(\d+) passed', text or ''), re.findall(r'(\d+) failed', text or '')
    if not passed and not failed:
        return None
    return {'passed': int(passed[-1]) if passed else 0, 'failed': int(failed[-1]) if failed else 0}


def command_label(command):
    """(label, kind) derived from the command: kind is 'runner' for test runners (always named), else 'check' (grouped)."""
    words = str(command or '').split()
    if not words:
        return '?', 'check'
    if 'playwright' in words:
        for i, word in enumerate(words):
            if word in ('-c', '--config') and i + 1 < len(words):
                parts = [p for p in os.path.basename(words[i + 1]).split('.')[:-1] if p not in ('playwright', 'config')]
                return (parts[-1] if parts else 'browser'), 'runner'
        paths = [w for w in words[words.index('test') + 1:] if not w.startswith('-')] if 'test' in words else []
        return (os.path.basename(paths[-1].rstrip('/')) if paths else 'browser'), 'runner'
    if (words[:2] == ['npm', 'test'] or words[:3] == ['npm', 'run', 'test'] or any(w in ('vitest', 'jest', 'pytest') for w in words[:3])
            or (words[0].startswith('python') and words[1:3] == ['-m', 'unittest'])):
        return 'tests', 'runner'
    if words[:2] == ['npm', 'run'] and len(words) > 2:
        return words[2], 'check'
    return os.path.basename(words[1] if len(words) > 1 and words[0] in ('node', 'python', 'python3', 'sh', 'bash') else words[0]), 'check'


def command_counts(command, tail):
    if not tail:
        return None
    tail = re.sub(r'\x1b\[[0-9;]*m', '', str(tail))
    if 'playwright' in str(command):
        return parse_playwright(tail) or parse_generic(tail)
    return parse_vitest(tail) or parse_generic(tail)


def ordinal(n):
    return f"{n}{'th' if 10 <= n % 100 <= 20 else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')}"


def review_phrase(verdicts):
    verdicts = [str(v) for v in (verdicts or [])]
    if not verdicts:
        return None
    returns = sum(1 for v in verdicts if v != 'PASS')
    if not returns:
        return 'review: pass'
    noun = 'return' if returns == 1 else 'returns'
    last = verdicts[-1].lower().replace('_', ' ')
    return f'review: {returns} {noun}, then pass' if verdicts[-1] == 'PASS' else f'review: {returns} {noun}, last: {last}'


def acceptance_summary(folder, verdicts=None):
    """What the last acceptance round counted, from acceptance-<node>-<round>.json (the engine stores the output end only
    for failed commands, so a passing command has a name and a tick but, unless a record carries its output, no number).
    None when nothing is stored."""
    nodes: dict = {}
    for fname in listdir(folder):
        found = re.match(r'^acceptance-(.+)-(\d+)\.json$', fname)
        if found:
            nodes.setdefault(found.group(1), []).append((int(found.group(2)), fname))
    latest = None
    for node, items in nodes.items():
        stamp = max(mtime(os.path.join(folder, f)) or 0 for _, f in items)
        if latest is None or stamp >= latest[0]:
            latest = (stamp, node, sorted(items))
    segments, rounds = [], 0
    if latest:
        rounds = len(latest[2])
        data = rd_json(os.path.join(folder, latest[2][-1][1]))
        entry = data.get('entry') if isinstance(data, dict) else None
        commands = entry.get('commands') if isinstance(entry, dict) else None
        tails = {f[0]: f[2] for f in (data.get('failures') or []) if isinstance(f, (list, tuple)) and len(f) > 2} if isinstance(data, dict) else {}
        for c in commands or []:
            if isinstance(c, dict):
                label, kind = command_label(c.get('command'))
                counts = command_counts(c.get('command'), tails.get(c.get('command')) or c.get('output') or c.get('tail'))
                segments.append({'label': label, 'kind': kind, 'ok': c.get('exit') == 0, 'exit': c.get('exit'), 'counts': counts})
    parts, plain = [], 0
    for s in segments:   # the failed first
        if not s['ok']:
            c = s['counts']
            parts.append(f"{s['label']} ✗ {c['failed']} failed" + (f", {c['passed']} passed" if c.get('passed') else '') if c and c.get('failed')
                         else f"{s['label']} ✗ exit {s['exit']}")
    for s in segments:
        if not s['ok']:
            continue
        if s['kind'] == 'runner':
            c = s['counts']
            text = f"{s['label']} {c['passed']:,} ✓" if c and c.get('passed') else f"{s['label']} ✓"
            parts.append(text + (f", {c['flaky']} flaky" if c and c.get('flaky') else ''))
        else:
            plain += 1
    if plain:
        parts.append(f'{plain} checks ✓' if plain > 1 else '1 check ✓')
    if rounds > 1:
        parts.append(f'{ordinal(rounds)} round')
    review = review_phrase(verdicts)
    if review:
        parts.append(review)
    if not parts:
        return None
    return {'text': ' · '.join(parts), 'ok': all(s['ok'] for s in segments) if segments else None, 'rounds': rounds, 'review': review,
            'commands': [{'label': s['label'], 'ok': s['ok'], 'counts': s['counts']} for s in segments]}


def run_facts(name, task, row, state, folder=None, result=None):
    """The three facts, their one label and the overall tone ('ok', 'bad', 'run', 'warn'), and the tests line."""
    word = run_word(state)
    facts = {'run': word, 'grade': None, 'regrade': None, 'tests': None,
             'tone': 'ok' if word == 'verified' else 'run' if word.startswith(('running', 'waiting')) else 'bad'}
    parts = [f'run {word}']
    if row and 'code_grader_passed' in row:
        count = hidden_count(task, name) if task else None
        passed = bool(row['code_grader_passed'])
        failed_checks = [str(c) for c in row['failed_checks']] if isinstance(row.get('failed_checks'), list) else []
        own = grader_commands(task, name) if task else []
        facts['grade'] = {'result': 'passed' if passed else 'failed', 'tests': count, 'failed_checks': failed_checks, 'commands': own}
        parts.append(f"grader {facts['grade']['result']}" + (f' {count} hidden' if count else (f": {', '.join(failed_checks)}" if failed_checks else ''))
                     + (' (its own run: ' + ', '.join(f"{c['passed']:,} {c['label']}" for c in own) + ')' if own else ''))
        facts['tone'] = 'ok' if passed else 'bad'
    regrade = find_regrade(task, name) if task else None
    if regrade:
        facts['regrade'] = regrade
        if regrade['status'] in ('passed', 'failed'):
            parts.append('regraded ' + (f"{regrade['tests']} " if regrade.get('tests') else '') + regrade['status'])
            facts['tone'] = 'ok' if regrade['status'] == 'passed' else 'bad'
        else:
            parts.append('regrade record unreadable' if regrade['status'] == 'unreadable' else 'regraded: see REGRADE.md')
            facts['tone'] = 'warn'
    facts['label'] = ' · '.join(parts)
    facts['judged'] = bool(facts['grade'] or facts['regrade'])
    if folder:
        try:
            facts['tests'] = acceptance_summary(folder, result.get('review_verdicts') if isinstance(result, dict) else None)
        except Exception:   # a record in an odd shape never breaks the page
            facts['tests'] = None
    return facts


# ---------------------------------------------------------------- human requests (SG_HUMAN runs)

HUMAN_NAME = re.compile(r'^(.+)-(\d+)\.json$')


def human_requests(folder):
    """The requests nodes made to the person, oldest first: human/<node>-<k>.json, with the answer when its file exists.
    state: open (no answer file yet), answered, or what the script recorded ('no answer', 'retried')."""
    hdir = os.path.join(folder, 'human')
    out = []
    try:
        nodes = parse_nodes(rd(os.path.join(folder, 'plan.md')) or '', strict=False)
    except Exception:
        nodes = []
    for entry in listdir(hdir):
        found = HUMAN_NAME.match(entry)
        info = rd_json(os.path.join(hdir, entry)) if found else None
        if not isinstance(info, dict):
            continue
        stem = entry[:-5]
        answer = rd(os.path.join(hdir, stem + '.answer.txt'), ANSWER_LIMIT * 2)
        answered = answer is not None and answer.strip() != ''
        recorded = str(info.get('state') or 'open')
        worker = info.get('worker') if isinstance(info.get('worker'), str) and info.get('worker') else None
        out.append({'name': stem, 'node': str(info.get('node') or found.group(1)), 'k': int(found.group(2)),
                    'worker': worker, 'worker_kind': info.get('worker_kind') or worker_kind(worker, nodes),
                    'asked_at': iso_epoch(info.get('asked_at')),
                    'answered_at': iso_epoch(info.get('answered_at')), 'request': str(info.get('request') or ''),
                    'answer_tail': str(info.get('answer_tail') or ''),
                    'for': 'coordinator' if info.get('for') == 'coordinator' else 'person',   # no field: for the person
                    'answered_by': info.get('answered_by'), 'escalated_at': iso_epoch(info.get('escalated_at')),
                    'escalation_note': info.get('escalation_note'), 'retried_at': iso_epoch(info.get('retried_at')),
                    'retry_note': info.get('retry_note'), 'retry_by': info.get('retry_by'),
                    'state': 'answered' if answered else ('open' if recorded in ('open', 'answered') else recorded),
                    'answer': answer if answered else None})
    out.sort(key=lambda item: (item['asked_at'] or 0, item['k']))
    return out


def run_rulings(folder):
    """The rulings of a run for the page, newest first (rulings.md; a run recorded before rulings existed is read from its
    request files). Each: id (the id of the request it answers, or ruling-<n>), node, worker, by, at, question, answer."""
    found = rulings.load(folder) or rulings.from_requests(folder)
    return [dict(item, at=iso_epoch(item['at'])) for item in reversed(found)]


def run_is_over(folder):
    return os.path.exists(os.path.join(folder, 'finished_at')) or os.path.exists(os.path.join(folder, 'result.json'))


def run_waits_for(folder):
    """'person' when a request for the person is open in a run that has not ended, else 'coordinator' when one for the
    coordinator is, else None."""
    if run_is_over(folder):
        return None
    open_here = [r['for'] for r in human_requests(folder) if r['state'] == 'open']
    return 'person' if 'person' in open_here else ('coordinator' if open_here else None)


# ---------------------------------------------------------------- run list

def list_runs():
    index = results_index()
    runs = []
    for name in listdir(RUNS):
        folder = os.path.join(RUNS, name)
        if name.startswith('.') or not os.path.isdir(folder):   # `.slots` holds the runs' shared locks, it is no run
            continue
        try:
            folder_time = os.stat(folder).st_mtime
        except OSError:
            continue
        locked = not readable_dir(folder)
        result = None
        started = None if locked else iso_epoch(rd(os.path.join(folder, 'started_at')) or '')
        row = index.get(name)
        entry = {'name': name, 'started': started or folder_time, 'started_known': started is not None,
                 'locked': locked, 'task': (row or {}).get('task'), 'state': None}
        if locked:
            entry['state'] = 'locked'
        else:
            result = rd_json(os.path.join(folder, 'result.json'))
            if result:
                entry['state'] = str(result.get('verdict'))
            elif os.path.exists(os.path.join(folder, 'finished_at')):
                entry['state'] = 'finished'
            elif started is not None:
                waiting = run_waits_for(folder)
                entry['state'] = {'person': 'waiting for you', 'coordinator': 'waiting for the coordinator'}.get(waiting, 'running')
            else:
                entry['state'] = 'no data'
            first = (rd(os.path.join(folder, 'plan.md'), 400) or '').splitlines()[:1]
            found = re.search(r'task (\S+?)[,\s]', (first[0] + ' ') if first else '')
            entry['task'] = entry['task'] or (found.group(1) if found else None)
        if row and 'code_grader_passed' in row:
            entry['graded'] = 'passed' if row['code_grader_passed'] else 'failed'
        entry['facts'] = run_facts(name, entry['task'], row, entry['state'], None if locked else folder, result)
        runs.append(entry)
    runs.sort(key=lambda item: item['started'], reverse=True)
    return runs


def default_run():
    for entry in list_runs():
        if entry['started_known']:
            return entry['name']
    return None


# ---------------------------------------------------------------- one run

def route_role(category, kind=None):
    """The colour class of a worker: the part it played, from what the node is (its kind) and the route's category, never from
    its model. `script` and `reader` are what they say; a review (a node of kind review, or the route `review`) is the
    `reviewer`; the route `ui` is the `interface` model; every other worker (a build, a baseline, a repair, a category of the
    project's own) is the `coder`, so that an ordinary worker never reads as "other"."""
    if kind == 'script' or category in ('script', 'reader'):
        return 'script' if kind == 'script' or category == 'script' else 'reader'
    if kind == 'review' or category == 'review':
        return 'reviewer'
    return 'interface' if category == 'ui' else 'coder'


def route_model(category):
    return ROUTES.get(category, DEFAULT_ROUTE)[0]


def node_model(node):
    """The model a node is routed to; a script node is done by the engine and has none."""
    return 'script' if kind_of(node) == 'script' else route_model(node.get('route_category') or node['category'])


COMMAND_START = re.compile(r'^(?:[A-Z_]+=\S+\s+)*(npm|npx|node|pnpm|yarn|python3?|bash|sh|git|make|pytest|vitest|tsc|eslint|cargo|go|\./)\b')


def commands_of(verify, everything):
    """The backticked pieces of a VERIFY line. The script runs all of them in an acceptance node; in other nodes
    only the pieces that look like a command are shown (the line also quotes options, anchors and words)."""
    pieces = re.findall(r'`([^`]+)`', verify)
    return pieces if everything else [p for p in pieces if COMMAND_START.match(p)]


def build_run(name):
    folder = os.path.join(RUNS, name)
    if '/' in name or name.startswith('.') or not os.path.isdir(folder):
        return None
    now = time.time()
    index = results_index()
    row = index.get(name)
    out = {'name': name, 'now': now, 'results': row, 'task': (row or {}).get('task')}
    if not readable_dir(folder):
        out.update(readable=False, message='The run folder is locked (no read permission): not available.')
        return out
    out['readable'] = True
    started = iso_epoch(rd(os.path.join(folder, 'started_at')) or '')
    finished = iso_epoch(rd(os.path.join(folder, 'finished_at')) or '')
    result = rd_json(os.path.join(folder, 'result.json'))
    # a resumed run (pangoloop/resume.py): the segments of its state file, and the nodes carried over from an earlier one
    run_state = rd_json(os.path.join(folder, 'state.json'))
    segments = [s for s in ((run_state or {}).get('segments') or []) if isinstance(s, dict)]
    state_nodes = (run_state or {}).get('nodes') or {}
    resumed = len(segments) > 1
    plan_text, nodes = load_plan(os.path.join(folder, 'plan.md'))
    if not nodes:
        out.update(readable=False, message='No plan with nodes in this folder (not a script_graph run).')
        return out
    found = re.match(r'# Plan: task (\S+?)[,\s]', plan_text or '')
    out['task'] = out['task'] or (found.group(1) if found else None)
    over = bool(finished or result)
    records = {rec.get('worker'): rec for rec in (result or {}).get('workers', []) if isinstance(rec, dict)}
    cost_records = {rec.get('worker'): rec for rec in ((run_state or {}).get('records') or []) if isinstance(rec, dict)}
    cost_records.update(records)   # the cost of a worker, stored by the engine: from state.json while it runs
    node_ids = [node['id'] for node in nodes]
    by_id = {node['id']: node for node in nodes}
    requests = human_requests(folder)
    human_run = os.path.isdir(os.path.join(folder, 'human'))
    open_requests = [r for r in requests if r['state'] == 'open'] if not over else []

    runner_name, runner = runner_of(folder)
    out['runner'] = runner_name

    # ---- workers
    workers = []
    has_wt_dir = os.path.isdir(os.path.join(folder, 'wt'))
    for tag in listdir(os.path.join(folder, 'workers')):
        match = re.match(r'^(\d+)-(.+)$', tag)
        if not match:
            continue
        rest = match.group(2)
        kind, node_id = 'main', rest
        if rest not in by_id:
            sub = re.match(r'^(.*)-(fix|rebase)(\d+)$', rest)
            if sub and sub.group(1) in by_id:
                node_id, kind = sub.group(1), f'{sub.group(2)}{sub.group(3)}'
            else:
                continue
        wfolder = os.path.join(folder, 'workers', tag)
        events = os.path.join(wfolder, 'events.jsonl')
        summary = summarize(events, get_runner('script') if kind_of(by_id[node_id]) == 'script' else runner)
        record = records.get(tag) or {}
        start = record.get('started') or mtime(os.path.join(wfolder, 'prompt.txt')) or (summary.first_ts if summary else None)
        answer_time = mtime(os.path.join(wfolder, 'answer.md'))
        try:
            answer_size = os.stat(os.path.join(wfolder, 'answer.md')).st_size
        except OSError:
            answer_size = None
        last_event = mtime(events)
        end = None
        if record.get('seconds') is not None and start:
            end = start + record['seconds']
        elif answer_time:
            end = answer_time
        exit_code = record.get('exit')
        if exit_code is None and summary and summary.result:
            exit_code = summary.result.get('exit_code')
        if end is not None:
            ok = record['ok'] if 'ok' in record else (bool(answer_size) and str(exit_code) in ('0', 'None'))
            status = 'ok' if ok else 'failed'
        elif over or (resumed and int(match.group(1)) < (segments[-1].get('first_worker') or 0)):
            status = 'stopped'   # the engine of an earlier segment was killed or stopped while it ran
        else:
            status = 'running'
        model = (summary.model if summary and summary.model else None) or record.get('reported_model') or \
            record.get('model') or node_model(by_id[node_id])
        tokens = (summary.result or {}).get('tokens') if summary else None
        workers.append({
            'tag': tag, 'seq': int(match.group(1)), 'node': node_id, 'kind': kind, 'model': model,
            'role': route_role(record.get('category') or by_id[node_id].get('route_category') or by_id[node_id]['category'],
                               kind_of(by_id[node_id]) if kind == 'main' else None),
            'role_name': '' if (by_id[node_id].get('legacy') or kind != 'main') else (by_id[node_id].get('role') or ''),
            # what the legend and the timeline call the worker: the node's role, else its kind; a repair or rebase worker says so
            'role_label': (((by_id[node_id].get('role') or '') if not by_id[node_id].get('legacy') else '') or kind_of(by_id[node_id]))
                          if kind == 'main' else ('rebase' if kind.startswith('rebase') else 'repair'),
            'status': status, 'start': start, 'end': end, 'last_event': last_event,
            'idle': (now - last_event) if (status == 'running' and last_event) else None,
            'events': summary.events if summary else 0, 'tool_calls': sum(summary.tools.values()) if summary else 0,
            'tools': dict(summary.tools) if summary else {}, 'tool_errors': summary.tool_errors if summary else 0,
            'tokens': tokens, 'exit': exit_code, 'has_answer': answer_size is not None,
            'cost_usd': (cost_records.get(tag) or {}).get('cost_usd'),
        })
    workers.sort(key=lambda item: item['seq'])

    # ---- acceptance rounds
    rounds: dict = collections.defaultdict(list)
    for fname in listdir(folder):
        found = re.match(r'^acceptance-(.+)-(\d+)\.json$', fname)
        if not found or found.group(1) not in by_id:
            continue
        data = rd_json(os.path.join(folder, fname))
        if not data or 'entry' not in data:
            continue
        entry = data['entry']
        end = mtime(os.path.join(folder, fname))
        spent = sum(c.get('seconds') or 0 for c in entry.get('commands', []))
        rounds[found.group(1)].append({
            'round': entry.get('round', int(found.group(2))), 'commands': entry.get('commands', []),
            'end': end, 'start': (end - spent) if end else None,
            'ok': all(c.get('exit') == 0 for c in entry.get('commands', [])) and bool(entry.get('commands')),
        })
    for lst in rounds.values():
        lst.sort(key=lambda item: item['round'])

    # ---- reviews
    def review_info(node_id):
        verdicts = []
        for w in workers:
            if w['node'] != node_id or w['kind'] != 'main' or not w['has_answer']:
                continue
            text = rd(os.path.join(folder, 'workers', w['tag'], 'answer.md')) or ''
            if re.search(ASK_LINE, text):
                continue   # a reviewer that asked the person instead of giving a verdict
            found = last_verdict(text)
            verdicts.append({'tag': w['tag'], 'verdict': found or 'unreadable',
                             'findings': len(re.findall(FINDING_LINE, text)) if found else None})
        return verdicts

    max_fix = (result or {}).get('max_fix_rounds') or DEFAULT_MAX_FIX_ROUNDS
    status_by_id: dict = {}
    end_by_id: dict = {}
    # statuses need the dependencies' statuses: resolve in dependency order
    ordered, seen, pending = [], set(), list(nodes)
    while pending:
        progressed = False
        for node in list(pending):
            if all(dep in seen or dep not in by_id for dep in node['deps']):
                ordered.append(node)
                seen.add(node['id'])
                pending.remove(node)
                progressed = True
        if not progressed:
            ordered.extend(pending)
            break
    depth: dict = {}
    for node in ordered:
        depth[node['id']] = 1 + max([depth.get(dep, 0) for dep in node['deps']] or [-1])
    res_nodes = (result or {}).get('nodes') or {}
    built = {}
    for node in ordered:
        nid = node['id']
        mine = [w for w in workers if w['node'] == nid]
        mains = [w for w in mine if w['kind'] == 'main']
        fixes = [w for w in mine if w['kind'] != 'main']
        unmet = [dep for dep in node['deps'] if status_by_id.get(dep) != 'accepted']
        role = kind_of(node)
        state, text = 'waiting', ''
        extra = {}
        ends = [w['end'] for w in mine if w['end']]
        starts = [w['start'] for w in mine if w['start']]
        running_main = [w for w in mains if w['status'] == 'running']
        running_fix = [w for w in fixes if w['status'] == 'running']
        if role == 'acceptance':
            lst = rounds.get(nid, [])
            extra['rounds'] = lst
            starts += [r['start'] for r in lst if r['start']]
            ends += [r['end'] for r in lst if r['end']]
            if lst and lst[-1]['ok']:
                state = 'accepted'
            elif lst:
                if running_fix:
                    state, text = 'repairing', f'being repaired ({running_fix[-1]["kind"]})'
                elif fixes and (fixes[-1]['end'] or 0) >= (lst[-1]['end'] or 0) and not over:
                    state, text = 'running', 'commands running again after the repair'
                elif len(lst) > max_fix or over:
                    state, text = 'failed', 'a command still fails'
                else:
                    state, text = 'repairing', 'a command failed; repair worker starting'
            elif unmet:
                state = 'waiting'
            else:
                state, text = 'running', 'commands running'
                if not starts:
                    prior = [end_by_id.get(dep) for dep in node['deps'] if end_by_id.get(dep)]
                    if prior:
                        starts.append(max(prior))
        elif role == 'review':
            verdicts = review_info(nid)
            extra['verdicts'] = verdicts
            if unmet and not mine:
                state = 'waiting'
            elif running_main:
                state, text = 'running', 'reviewing' + (f' (review {len(mains)})' if len(mains) > 1 else '')
            elif running_fix:
                state, text = 'repairing', f'being repaired ({running_fix[-1]["kind"]})'
            elif verdicts and verdicts[-1]['verdict'] == 'PASS':
                state = 'accepted'
            elif verdicts and verdicts[-1]['verdict'] == 'CHANGES REQUESTED':
                if over or len(fixes) >= max_fix:
                    state, text = 'failed', 'changes still requested'
                else:
                    state, text = 'repairing', 'changes requested; fix, then new review'
            elif mine and over:
                state, text = 'failed', 'no readable verdict'
            elif mine:
                state, text = 'retrying', 'verdict unreadable; retrying'
            else:
                state = 'ready'
        else:
            if not mine:
                state = 'waiting' if unmet else 'ready'
            elif running_main:
                state = 'running'
            elif running_fix:
                state, text = 'repairing', f'fitting onto accepted work ({running_fix[-1]["kind"]})'
            elif mains and mains[-1]['status'] == 'ok':
                if role in ('build', 'script') and has_wt_dir and not result and os.path.isdir(os.path.join(folder, 'wt', nid)):
                    state, text = 'integrating', 'finished; being integrated'
                else:
                    state = 'accepted'
            elif mains and mains[-1]['status'] == 'stopped':
                state, text = 'failed', 'stopped'
            elif role == 'script':
                state, text = 'failed', 'a step failed'   # the engine does not retry a script node
            elif over or len(mains) > 2:
                state, text = 'failed', 'worker failed'
            else:
                state, text = 'retrying', 'worker failed; retrying'
        mine_requests = [r for r in requests if r['node'] == nid]
        if human_run and not over:
            if role == 'human' and mine_requests and mine_requests[-1]['state'] == 'answered':
                state, text = 'accepted', ''   # a gate has no worker: the answer accepts it
            open_here = [r['for'] for r in mine_requests if r['state'] == 'open']
            if open_here:
                state, text = ('waiting for human' if 'person' in open_here else 'waiting for coordinator'), ''
            elif role != 'human' and mine and mine[-1]['status'] == 'ok' and mine[-1]['has_answer'] and \
                    re.search(ASK_LINE, rd(os.path.join(folder, 'workers', mine[-1]['tag'], 'answer.md')) or ''):
                state, text = 'running', ('retried by the coordinator; continuing' if mine_requests and mine_requests[-1]['state'] == 'retried'
                                          else 'asked the person; continuing')   # answered or retried, the next worker not started yet
        reason = (state_nodes.get(nid) or {}).get('reason')   # why the engine failed the node (e.g. no change)
        if reason and (state_nodes.get(nid) or {}).get('status') == 'failed':
            state, text = 'failed', reason
        if result and nid in res_nodes:   # the run's own record is authoritative
            recorded = res_nodes[nid]
            if recorded == 'accepted':
                state, text = 'accepted', ''
            elif recorded == 'failed':
                state, text = 'failed', ((result.get('node_reasons') or {}).get(nid) or (text if state == 'failed' else ''))
            elif recorded == 'waiting':
                state, text = 'waiting', 'never started'
        earlier = resumed and (state_nodes.get(nid) or {}).get('status') == 'accepted' and \
            0 < ((state_nodes.get(nid) or {}).get('segment') or 0) < len(segments)
        if earlier:
            state, text = 'accepted', f"accepted earlier (segment {state_nodes[nid]['segment']})"
        if state == 'waiting' and unmet:
            text = 'waiting for ' + ', '.join(unmet)
        status_by_id[nid] = state
        start = min(starts) if starts else None
        end = max(ends) if (ends and state in ('accepted', 'failed')) else None
        if end:
            end_by_id[nid] = end
        running = state in ('running', 'repairing', 'retrying', 'integrating')
        live = [w for w in mine if w['status'] == 'running']
        idles = [w['idle'] for w in live if w['idle'] is not None]
        built[nid] = {
            'id': nid, 'label': node['label'], 'category': node['category'], 'role': node.get('role') or role, 'kind': role,
            'role_file': node.get('role_file') or None, 'deps': node['deps'],
            'depth': depth.get(nid, 0), 'state': state, 'state_text': text,
            'model': (mains[-1]['model'] if mains else node_model(node)),
            'color_role': (mains[-1]['role'] if mains else route_role(node.get('route_category') or node['category'], role)),
            'task': node['TASK'] or node['STEPS'] or (f"steps_file: {node['steps_file']}" if node.get('steps_file') else ''), 'verify': node['VERIFY'], 'commands': commands_of(node['VERIFY'], role == 'acceptance'),
            'start': start, 'end': end, 'seconds': (end - start) if (start and end) else None,
            'running_for': (now - start) if (start and running and not over) else None,
            'idle': min(idles) if idles else None,
            'workers': [w['tag'] for w in mine], 'human': mine_requests, 'accepted_earlier': bool(earlier), **extra,
        }
    out['nodes'] = [built[node_id] for node_id in node_ids]
    out['workers'] = workers

    # ---- run level
    all_starts = [w['start'] for w in workers if w['start']] + ([started] if started else [])
    t0 = started or (min(all_starts) if all_starts else None)
    last_activity = max([w['last_event'] or 0 for w in workers] + [0]) or None
    end_time = finished or (last_activity if over else None)
    states = [built[i]['state'] for i in node_ids]
    out.update(started=t0, finished=finished, duration=((end_time or now) - t0) if t0 else None, over=over,
               verdict=(result or {}).get('verdict'), review_verdicts=(result or {}).get('review_verdicts'),
               counts={s: states.count(s) for s in sorted(set(states))}, last_activity=last_activity)
    if not over:
        state = 'running'
    elif (result or {}).get('verdict') == 'verified':
        state = 'finished: verified'
    elif (result or {}).get('verdict') in (None, 'not_verified'):
        state = 'finished: not verified' + (f" ({result['reason']})" if (result or {}).get('reason') else '')
    else:
        state = f"finished: {result['verdict']}"
    if not over and any(r['for'] == 'person' for r in open_requests):
        state = 'waiting for you'
    elif not over and open_requests:
        state = 'waiting for the coordinator'
    out['run_state'] = state.replace('stopped_by_human', 'stopped by the human').replace('no_answer_from_human', 'no answer from the human')
    out['segments'] = segments
    if resumed:
        out['resume_line'] = (f"resumed {len(segments) - 1} time{'' if len(segments) == 2 else 's'}; segment "
                              f"{len(segments)} started {str(segments[-1].get('started_at') or '?').replace('T', ' ')}")
    out['human'] = requests
    out['human_open'] = open_requests
    out['rulings'] = run_rulings(folder)
    out['person_commands'] = person_commands(plan_text or '')

    # ---- tokens by model (workers that have ended)
    by_model: dict = {}
    for w in workers:
        slot = by_model.setdefault(w['model'], {'role': w['role'], 'workers': 0, 'tool_calls': 0, 'input': 0, 'output': 0, 'cache_read': 0,
                                                'cache_write': 0, 'tokens_known': 0, 'cost': 0.0, 'cost_unknown': 0})
        if w['status'] != 'running':
            if w['cost_usd'] is None:
                slot['cost_unknown'] += 1   # no price, or the engine has not recorded the worker yet
            else:
                slot['cost'] = round(slot['cost'] + w['cost_usd'], 6)
        if slot['role'] != w['role']:
            slot['role'] = 'other'   # one model in several roles has no single colour
        slot['workers'] += 1
        slot['tool_calls'] += w['tool_calls']
        if w['tokens']:
            slot['tokens_known'] += 1
            for key in ('input', 'output', 'cache_read', 'cache_write'):
                slot[key] += int(w['tokens'].get(key) or 0)
    out['by_model'] = by_model
    out['cost'] = (result or {}).get('cost') or (run_state or {}).get('cost')   # {usd, partial, models_without_price, limit_usd, ...}
    out['reason'] = (result or {}).get('reason')
    out['reports'] = bool(REPORTS)   # the grading facts (grader, regrade, "until graded") belong to a project that sets RUN_VIEW_REPORTS
    try:
        out['has_prices'] = bool(config.load().prices)
    except SystemExit:
        out['has_prices'] = False

    # ---- grade
    out['grade'] = None
    task = out['task']
    if task and REPORTS:
        gfolder = os.path.join(REPORTS, task, name, 'grade')
        data = rd_json(os.path.join(gfolder, 'grade.json'))
        if data:
            out['grade'] = {'checks': data.get('checks', []), 'task': data.get('task')}
        elif os.path.isdir(gfolder) and not readable_dir(gfolder):
            out['grade_note'] = 'grade folder is locked'
        elif os.path.isdir(os.path.join(REPORTS, task, name)):
            out['grade_note'] = 'not graded yet'
    out['facts'] = run_facts(name, task, row, out['run_state'], folder, result)
    return out


def build_worker(name, tag):
    if '/' in name or '/' in tag or name.startswith('.') or tag.startswith('.'):
        return None
    wfolder = os.path.join(RUNS, name, 'workers', tag)
    if not readable_dir(wfolder):
        return None
    events = os.path.join(wfolder, 'events.jsonl')
    return {'tag': tag, 'now': time.time(), 'tail': tail_events(events, worker_runner(name, tag)),
            'answer': rd(os.path.join(wfolder, 'answer.md')),
            'stderr': short(rd(os.path.join(wfolder, 'stderr.log'), 4000) or '', 400),
            'events_mtime': mtime(events)}


# ---------------------------------------------------------------- server

def queue_document():
    """GET /api/queue: the queue's data as `pangoloop queue status --json --full` prints it (pangoloop/queuedata.py), or {"queue": null}
    when the project has no queue folder or no task was ever submitted. A fault of the configuration is an error answer, not a stop."""
    from pangoloop import queue as queue_module
    try:
        return queue_module.document(RUNS)
    except SystemExit as error:   # config.load ends the process on a bad file; the page server must not
        return {'error': str(error)}


def has_queue():
    """Whether GET /api/queue would answer a document rather than {"queue": null}, found without building it: the same two checks
    as `queue.document`. The page uses it only to choose its first layout; from then on the document decides."""
    from pangoloop import queue as queue_module, taskstages
    try:
        taskstages.project_root()
        return bool(queue_module.task_ids())
    except Exception:   # noqa: BLE001 (no project, or a folder that cannot be read: the page of one run, as before)
        return False


class Handler(BaseHTTPRequestHandler):
    server_version = 'run_view'

    def log_message(self, *args):
        pass

    def send(self, code, body, ctype):
        data = body if isinstance(body, bytes) else body.encode()
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(data)

    def json(self, data, code=200):
        self.send(code, json.dumps(data, ensure_ascii=False), 'application/json; charset=utf-8')

    def do_GET(self):
        try:
            self.route()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as error:   # never take the viewer down because of one odd file
            try:
                self.json({'error': repr(error)}, 500)
            except OSError:
                pass

    def do_POST(self):
        try:
            self.post()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as error:
            try:
                self.json({'error': repr(error)}, 500)
            except OSError:
                pass

    def post(self):
        """POST /api/run/<name>/human/<node>-<k> with {"answer": "..."}: the person's answer to an open request."""
        path = urllib.parse.unquote(urllib.parse.urlsplit(self.path).path)
        parts = path.strip('/').split('/')
        if not (parts[:2] == ['api', 'run'] and len(parts) == 5 and parts[3] == 'human'):
            return self.json({'error': 'not found'}, 404)
        port = self.server.server_address[1]
        host = self.headers.get('Host', '')
        origin = self.headers.get('Origin')
        # only this page, on this machine: the Host must be the loopback address and an Origin, if sent, the same
        if host not in (f'127.0.0.1:{port}', f'localhost:{port}') or \
                (origin is not None and origin not in (f'http://127.0.0.1:{port}', f'http://localhost:{port}')):
            return self.json({'error': 'cross-origin request refused'}, 403)
        if not (self.headers.get('Content-Type') or '').startswith('application/json'):
            return self.json({'error': 'send application/json'}, 415)
        try:
            length = int(self.headers.get('Content-Length') or '')
        except ValueError:
            return self.json({'error': 'no Content-Length'}, 411)
        if length < 0 or length > 4 * ANSWER_LIMIT + 1000:
            return self.json({'error': f'the answer is longer than {ANSWER_LIMIT} characters'}, 413)
        try:
            body = json.loads(self.rfile.read(length).decode('utf-8'))
        except ValueError:
            return self.json({'error': 'not valid JSON'}, 400)
        text = body.get('answer') if isinstance(body, dict) else None
        code, message = save_answer(parts[2], parts[4], text)
        self.json({'ok': True, 'message': message} if code == 200 else {'error': message}, code)

    def route(self):
        url = urllib.parse.urlsplit(self.path)
        path = urllib.parse.unquote(url.path)
        query = urllib.parse.parse_qs(url.query)
        if path == '/':
            named = (query.get('run') or [None])[0] or self.server.default
            queued = has_queue()
            # with a queue the page opens on its overview unless a run was named (an old address `/?run=<name>`, or `view <run>`)
            run = named or ('' if queued else default_run()) or ''
            start = {'named': bool(named), 'queue': queued}
            page = PAGE.replace('__RUN__', json.dumps(run).replace('<', '\\u003c')).replace('__START__', json.dumps(start))
            return self.send(200, page, 'text/html; charset=utf-8')
        if path == '/api/runs':
            return self.json({'runs': list_runs(), 'now': time.time()})
        if path == '/api/queue':
            data = queue_document()
            return self.json(data, 500 if 'error' in data else 200)
        parts = path.strip('/').split('/')
        if parts[:2] == ['api', 'run'] and len(parts) == 3:
            data = build_run(parts[2])
            return self.json(data, 200) if data is not None else self.json({'error': 'no such run'}, 404)
        if parts[:2] == ['api', 'run'] and len(parts) == 5 and parts[3] == 'worker':
            data = build_worker(parts[2], parts[4])
            return self.json(data, 200) if data is not None else self.json({'error': 'not available'}, 404)
        self.send(404, 'not found', 'text/plain')


def write_json(path, data):
    """Rewrites a request file whole (temporary file, os.replace), as the engine and `pangoloop requests` do."""
    temp = f'{path}.{os.getpid()}.{threading.get_ident()}.tmp'
    with open(temp, 'w') as handle:
        json.dump(data, handle, indent=1)
    os.replace(temp, path)


def save_answer(name, stem, text):
    """Writes human/<stem>.answer.txt of a run for an open request. Returns (HTTP status, message)."""
    folder = os.path.join(RUNS, name)
    if '/' in name or name.startswith('.') or not re.match(r'^[^/\x00]+-\d+$', stem) or stem.startswith('.'):
        return 404, 'no such request'
    hdir = os.path.join(folder, 'human')
    info = rd_json(os.path.join(hdir, stem + '.json'))
    if not isinstance(info, dict):
        return 404, 'no such request'
    if run_is_over(folder) or info.get('state') != 'open':
        return 409, 'this request is not open (answered, retried, expired, or the run is over)'
    if not isinstance(text, str) or not text.strip():
        return 400, 'the answer is empty'
    if len(text) > ANSWER_LIMIT:
        return 413, f'the answer is longer than {ANSWER_LIMIT} characters'
    final = os.path.join(hdir, stem + '.answer.txt')
    temp = os.path.join(hdir, f'.{stem}.{os.getpid()}.{threading.get_ident()}.tmp')
    request_path = os.path.join(hdir, stem + '.json')
    previous = info.get('answered_by')
    write_json(request_path, dict(info, answered_by='person'))   # answered from the page: by the person
    try:
        with open(temp, 'w') as handle:
            handle.write(text)
        os.link(temp, final)   # fails if an answer is already there: the first answer stands, nothing is overwritten
    except OSError as error:
        restored = rd_json(request_path)
        if isinstance(restored, dict):
            if previous is None:
                restored.pop('answered_by', None)
            else:
                restored['answered_by'] = previous
            write_json(request_path, restored)
        if isinstance(error, FileExistsError):
            return 409, 'this request was already answered'
        return 500, f'cannot write the answer: {error}'
    finally:
        try:
            os.unlink(temp)
        except OSError:
            pass
    return 200, 'sent'


def notify(title, body, url):
    """One desktop notification (macOS). The body ends with the page's address, because a click on an osascript
    notification opens Script Editor, not the page; with terminal-notifier installed it is used instead and its click
    opens the page (`-open`). The texts travel as separate arguments, never inside a shell string or the AppleScript
    text; a failure is ignored."""
    if not NOTIFY:
        return
    body = f'{body} Answer at {url}'
    try:
        tool = shutil.which('terminal-notifier')
        if tool:
            subprocess.run([tool, '-title', title, '-message', body, '-open', url],
                           timeout=10, capture_output=True, stdin=subprocess.DEVNULL)
        else:
            subprocess.run(['osascript', '-e', 'on run argv', '-e', 'display notification (item 1 of argv) with title (item 2 of argv)',
                            '-e', 'end run', '--', body, title], timeout=10, capture_output=True, stdin=subprocess.DEVNULL)
    except Exception:
        pass


NOTIFIED: set = set()


def notify_new_requests():
    """Raises a notification once for every request for the person that is open in a run that has not ended. A request
    for the coordinator is silent; when it is escalated it becomes one for the person and is notified then."""
    for name in listdir(RUNS):
        folder = os.path.join(RUNS, name)
        if name.startswith('.') or not os.path.isdir(os.path.join(folder, 'human')) or not readable_dir(folder) \
                or run_is_over(folder):
            continue
        for item in human_requests(folder):
            key = (name, item['name'], item['asked_at'])
            if item['state'] == 'open' and item['for'] == 'person' and key not in NOTIFIED:
                NOTIFIED.add(key)
                url = f'http://127.0.0.1:{PORT}/?run={urllib.parse.quote(name)}'
                notify(f"{name}: {item['node']} needs you", ' '.join(item['request'].split())[:120], url)


def notifier_loop():
    while True:
        try:
            notify_new_requests()
        except Exception:
            pass
        time.sleep(2)


class Server(ThreadingHTTPServer):
    daemon_threads = True
    default = None


FIRST_PORT = 5420
PORT_TRIES = 200


def bind(port):
    """The server on 127.0.0.1: on `port` when it was given (an error if it is taken), else on the configuration's port, else
    on the first free port from 5420 upward."""
    if port is not None:
        return Server(('127.0.0.1', port), Handler)
    configured = config.load().view_port
    if configured is not None:
        return Server(('127.0.0.1', configured), Handler)
    for candidate in range(FIRST_PORT, FIRST_PORT + PORT_TRIES):
        try:
            return Server(('127.0.0.1', candidate), Handler)
        except OSError:
            continue
    raise SystemExit(f'pangoloop: no free port from {FIRST_PORT} to {FIRST_PORT + PORT_TRIES - 1}; give one with --port')


def main(argv=None):
    """Serves the page. Prints `http://127.0.0.1:<port>/` as the first line; in a project, records the process in
    <project>/.pangoloop/view.json and does not start a second page for it (`already serving at <address>`, exit 0)."""
    import signal
    from pangoloop import viewfile
    args = list(sys.argv[1:] if argv is None else argv)
    port, run = None, None
    while args:
        arg = args.pop(0)
        if arg == '--port':
            port = int(args.pop(0))
        elif arg.startswith('--port='):
            port = int(arg.split('=', 1)[1])
        elif not arg.startswith('-'):
            run = arg
    root = os.environ.get('PANGOLOOP_PROJECT') or None
    existing = viewfile.read(root) if root else None
    if existing:
        print(f"already serving at {existing['url']}  (process {existing['pid']}; stop it to start another)", flush=True)
        return 0
    try:
        server = bind(port)
    except OSError as error:
        raise SystemExit(f'pangoloop: cannot listen on port {port}: {error.strerror or error}') from None
    port = server.server_address[1]
    server.default = run
    globals()['PORT'] = port

    def stop(*_):
        raise KeyboardInterrupt   # SIGTERM ends like Ctrl-C, so that view.json is removed
    signal.signal(signal.SIGTERM, stop)   # before the record is written: a signal at any later moment finds the handler and the `finally`
    try:
        if root:
            viewfile.write(root, port)
        if NOTIFY:
            threading.Thread(target=notifier_loop, daemon=True).start()
        print(viewfile.url_for(port), flush=True)
        print(f'(run: {run or "newest started"}; reads the run folders in {RUNS}, writes only answers to open requests; '
              'listens on 127.0.0.1 only and has no login: do not expose it)', flush=True)
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if root:
            viewfile.clear(root)
    return 0


PAGE = r'''<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta name="color-scheme" content="light">
<title>Run view</title>
<style>
/* One light, minimal palette: every colour below is a token of it. */
:root{color-scheme:light;
--mono:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;--sans:-apple-system,BlinkMacSystemFont,"Segoe UI",Helvetica,Arial,sans-serif;
--bg:#f6f5f1;--bg2:#efeee8;--panel:#ffffff;--panel2:#f1f0ea;--line:#e2e0d8;--row-line:#ecebe5;--text:#1d1d1b;--text2:#35352f;--dim:#55544e;--faint:#6e6c65;
--run:#2456c0;--ok:#2b7a45;--bad:#c03a2b;--rep:#9a5b00;--wait:#66655f;--int:#0b7575;--link:#2456c0;
--on-c:#ffffff;--focus:#2456c0;--sel-bg:#e8edf9;--sel-line:#9fb3e3;--sel-tint:#2456c014;--hover:#0000000a;--hover-line:#b9b7ae;
--code-bg:#f3f2ec;--shadow:#00000024;--backdrop:#00000059;
--ask:#8a5a00;--ask-fill:#f2c230;--on-ask:#2a1d00;--ask-line:#c08a10;--ask-bg:#fff8e1;--ask-bg2:#fffcf0;--ask-tint:#f2c23026;--ask-stripe:#b07a00;
--coord-bg:#eef3fd;--coord-line:#9fb3e3;--coord-tint:#2456c012;--bad-bg:#fdf0ee;--bad-line:#e5a49c;--warn-bg:#fdf5e7;--live-line:#9fb3e3;
--st-line:#8f8d85;--cell-bg:#faf9f6;--bar-ok:#3b7d4f;--bar-done:#cfcdc5;--bar-done-ink:#2b2b28;--bar-other:#dcdad2;--edge:#a3a199;--edge-wait:#c9c7bf;
--says:#6b45b8;--says-v:#3d3550;--meter:#e4e2da;
--r-coder:#2a62c9;--r-reviewer:#a4560e;--r-interface:#23794d;--r-reader:#6f48b8;--r-script:#5d6780;--r-other:#676e7f}
*{box-sizing:border-box}
html,body{margin:0;background:var(--bg);color:var(--text);font:15px/1.45 var(--sans)}
a{color:var(--link)}
code,.mono{font-family:var(--mono);font-size:.92em}
main{padding:24px 32px 64px}
@media(min-width:1250px){body.open main{margin-right:600px}}
h1{font-size:22px;margin:0;letter-spacing:-.01em}
h2{font-size:17px;color:var(--text);margin:32px 0 12px;font-weight:700}
.dim{color:var(--dim)}.faint{color:var(--faint)}
header.top{display:flex;flex-wrap:wrap;gap:10px 24px;align-items:flex-start;justify-content:space-between}
.titlebar{display:flex;gap:14px;align-items:center;flex-wrap:wrap}
select{background:var(--panel2);color:var(--text);border:1px solid var(--line);border-radius:6px;padding:6px 8px;font:13px var(--mono);max-width:360px}
.cards{display:flex;flex-wrap:wrap;gap:10px;margin-top:12px}
.stat{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:10px 16px;min-width:130px}
.stat .k{font-size:12px;color:var(--dim)}.stat .v{font-size:19px;font-weight:600;margin-top:2px}
.stat.wide{min-width:260px;max-width:100%;overflow-x:auto}
.bigstate{font-size:22px;font-weight:700}
.badge{display:inline-block;border-radius:5px;padding:1px 8px;font-size:12.5px;font-weight:600;border:1px solid currentColor;max-width:100%}
.b-running{color:var(--run)}.b-accepted,.b-PASS{color:var(--ok)}.b-failed{color:var(--bad)}.b-repairing,.b-retrying{color:var(--rep)}
.b-waiting,.b-ready{color:var(--wait)}.b-integrating{color:var(--int)}
.b-waiting-for-human{color:var(--ask);background:var(--ask-tint)}.s-waiting-for-human{border-left-color:var(--ask-line);box-shadow:0 0 0 1px var(--ask-line)}
.ask{background:var(--ask-bg);border:1px solid var(--ask-line);border-radius:12px;padding:16px 20px;margin:16px 0 4px}
.ask h3{margin:0 0 6px;font-size:18px;color:var(--ask)}
.ask .when{font-size:13px;color:var(--dim);margin-bottom:8px}
.ask .l{font-size:12px;letter-spacing:.06em;text-transform:uppercase;color:var(--dim);margin:10px 0 3px}
.ask .req{white-space:pre-wrap;word-break:break-word;font-size:16px;line-height:1.45;background:var(--ask-bg2);border:1px solid var(--ask-line)66;border-radius:6px;padding:10px 12px;max-height:240px;overflow:auto}
.ask textarea{width:100%;min-height:90px;background:var(--code-bg);color:var(--text);border:1px solid var(--ask-line)88;border-radius:6px;padding:8px 10px;font:14px/1.4 var(--sans);resize:vertical}
.ask .btns{display:flex;gap:10px;align-items:center;margin-top:8px;flex-wrap:wrap}
.ask button{border-radius:6px;padding:7px 16px;font:600 14px var(--sans);cursor:pointer;border:1px solid var(--line);color:var(--text);background:var(--panel2)}
.ask button.send{background:var(--ask-fill);color:var(--on-ask);border-color:var(--ask-line)}
.ask button.abort{color:var(--bad);border-color:var(--bad)}
.ask button:disabled{opacity:.5;cursor:default}
.ask .msg2{font-size:13px}
.ask.coord{background:var(--coord-bg);border:1px solid var(--coord-line);padding:10px 14px;margin:8px 0}
.ask.coord h3{font-size:14px;color:var(--run)}
.ask.coord textarea{border-color:var(--coord-line)}
.ask.coord button.send{background:var(--panel2);color:var(--text);border-color:var(--run)}
.b-waiting-for-coordinator{color:var(--run);background:var(--coord-tint)}.s-waiting-for-coordinator{border-left-color:var(--run)}
.qwrap{position:relative}
.qwrap .req,.qwrap .pre{padding-right:40px}
button.copybtn,.ask button.copybtn{position:absolute;top:6px;right:8px;display:inline-flex;align-items:center;gap:5px;padding:3px 7px;min-height:26px;border-radius:6px;font:600 12px var(--sans);cursor:pointer;border:1px solid var(--line);color:var(--dim);background:var(--panel2)}
button.copybtn:hover{color:var(--text);border-color:var(--hover-line)}
button.copybtn:focus-visible{outline:2px solid var(--focus);outline-offset:2px}
button.copybtn svg{width:14px;height:14px;flex:none}
button.copybtn.done,.ask button.copybtn.done{color:var(--ok);border-color:var(--ok)}
button.copybtn.fail,.ask button.copybtn.fail{color:var(--bad);border-color:var(--bad)}
.ask button.copybtn:not(.done):not(.fail){color:var(--dim)}
.sr{position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0);white-space:nowrap}
.ruling{margin:6px 0;border:1px solid var(--line);border-radius:6px;padding:6px 8px}
.ruling>summary{cursor:pointer}.ruling:target{border-color:var(--accent,var(--focus))}
.hreq{margin:6px 0;border:1px solid var(--line);border-radius:6px;padding:6px 8px}
.tok{border-collapse:collapse;font-size:13px;margin-top:4px}
.tok td,.tok th{padding:2px 12px 2px 0;text-align:left;white-space:nowrap}
.tok td.n{text-align:right;font-family:var(--mono)}
#graphwrap{overflow:auto;border:1px solid var(--line);border-radius:12px;background:var(--panel);padding:16px;position:relative}
#graph{position:relative;display:inline-block;min-width:100%}
#edges{position:absolute;left:0;top:0;pointer-events:none;overflow:visible}
.cols{display:flex;gap:40px;align-items:flex-start;position:relative}
.col{display:flex;flex-direction:column;gap:14px;width:236px;flex:none}
.node{background:var(--panel2);border:1px solid var(--line);border-left:5px solid var(--wait);border-radius:8px;padding:8px 10px;cursor:pointer;position:relative}
.node:hover,.node:focus{border-color:var(--hover-line);outline:none}
.node.sel{box-shadow:0 0 0 2px var(--focus)}
.s-running{border-left-color:var(--run)}.s-accepted{border-left-color:var(--ok)}.s-failed{border-left-color:var(--bad)}
.s-repairing,.s-retrying{border-left-color:var(--rep)}.s-integrating{border-left-color:var(--int)}
.nhead{display:flex;justify-content:space-between;gap:6px;align-items:center;flex-wrap:wrap}
.nid{font-family:var(--mono);font-weight:700;font-size:14px;word-break:break-all}
.nlabel{margin:3px 0 5px;font-size:13.5px;color:var(--text2)}
.nmeta{font-size:12px;margin-bottom:3px}
.chip{display:inline-flex;align-items:center;gap:5px;font:12px var(--mono);color:var(--text)}
.chip:before{content:"";width:10px;height:10px;border-radius:3px;background:var(--c)}
.ntime{font-size:12.5px;color:var(--dim)}
.life{font-size:12px;color:var(--run)}.life.stale{color:var(--rep);font-weight:600}
.att{margin-top:6px;padding-top:5px;border-top:1px dashed var(--line);font-size:12px;color:var(--dim)}
.att div{display:flex;justify-content:space-between;gap:2px 8px;flex-wrap:wrap}
.cmds{margin-top:6px;font-size:12px}
.cmd{display:flex;gap:6px;align-items:baseline;padding:1px 0}
.cmd code{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;flex:1;min-width:0;color:var(--text2)}
.cmd .ex{font-family:var(--mono);white-space:nowrap}
.ok{color:var(--ok)}.bad{color:var(--bad)}.warn{color:var(--rep)}
.verd{margin-top:5px;font-size:12.5px}
.verd .badge{margin:0 4px 3px 0}
#timeline{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:12px 14px;overflow-x:auto}
.tl{min-width:640px}
.tlrow{display:flex;align-items:center;height:24px;cursor:pointer}
.tlrow:hover{background:var(--hover)}
.tlrow.sel{background:var(--sel-tint)}
.tllab{width:200px;flex:none;font:12px var(--mono);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;padding-right:8px;color:var(--text2)}
.tlbar{position:relative;flex:1;height:100%;border-left:1px solid var(--line)}
.bar{position:absolute;top:4px;height:16px;border-radius:4px;background:var(--c);font:11px/16px var(--mono);color:var(--on-c);padding:0 5px;white-space:nowrap;overflow:hidden;min-width:3px}
.bar.run{background-image:repeating-linear-gradient(135deg,#0004 0 6px,#0000 6px 12px)}
.bar.fail{outline:2px solid var(--bad)}
.axis{display:flex;margin-left:200px;position:relative;height:18px;border-bottom:1px solid var(--line);margin-bottom:2px}
.axis span{position:absolute;font:11px var(--mono);color:var(--dim);transform:translateX(-50%)}
.legend{display:flex;gap:16px;flex-wrap:wrap;margin-bottom:8px;font-size:12px}
#panel{position:fixed;top:0;right:0;width:580px;max-width:100vw;height:100vh;background:var(--panel);border-left:1px solid var(--line);
display:none;flex-direction:column;z-index:10;box-shadow:-10px 0 30px var(--shadow)}
body.open #panel{display:flex}
#panel .phead{padding:12px 16px;border-bottom:1px solid var(--line);display:flex;justify-content:space-between;gap:10px;align-items:flex-start}
#panel .pbody{overflow:auto;padding:12px 16px 40px;flex:1}
#panel button.x{background:none;border:1px solid var(--line);color:var(--text);border-radius:6px;font-size:18px;line-height:1;padding:4px 10px;cursor:pointer}
.pre{white-space:pre-wrap;word-break:break-word;background:var(--code-bg);border:1px solid var(--line);border-radius:6px;padding:8px 10px;font:12.5px/1.45 var(--mono);max-height:220px;overflow:auto;margin:4px 0}
.pre.big{max-height:520px}
.tabs{display:flex;gap:6px;flex-wrap:wrap;margin:8px 0}
.tab{border:1px solid var(--line);background:var(--panel2);color:var(--text);border-radius:6px;padding:3px 9px;font:12px var(--mono);cursor:pointer}
.tab.on{border-color:var(--focus);background:var(--sel-bg)}
.kv{display:flex;flex-wrap:wrap;gap:6px 18px;font-size:13px;margin:6px 0}
.kv b{font-family:var(--mono)}
#tail{max-height:360px;overflow:auto;background:var(--code-bg);border:1px solid var(--line);border-radius:6px;padding:4px 0}
.ev{display:flex;gap:8px;padding:2px 8px;font-size:12px;align-items:baseline}
.ev .t{font:11px var(--mono);color:var(--faint);flex:none}
.ev .k{font:600 10.5px var(--mono);flex:none;width:56px}
.ev .v{min-width:0;word-break:break-word;color:var(--text2)}
.ev-says .k{color:var(--says)}.ev-call .k{color:var(--run)}.ev-result .k{color:var(--ok)}.ev-result.err .k{color:var(--bad)}.ev-start .k,.ev-end .k{color:var(--dim)}
.ev-says .v{font-style:italic;color:var(--says-v)}
.checks{width:100%;border-collapse:collapse;font-size:13.5px}
.checks td{padding:5px 10px 5px 0;border-bottom:1px solid var(--line);vertical-align:top}
.msg{padding:30px;border:1px dashed var(--line);border-radius:10px;color:var(--dim)}
.sect{margin-top:12px}
.sect>.l{font-size:12px;letter-spacing:.06em;text-transform:uppercase;color:var(--dim);margin-bottom:3px}
.tools{display:flex;flex-wrap:wrap;gap:4px 12px;font:12px var(--mono)}
@media(max-width:900px){main{padding:12px}.col{width:220px}.cols{gap:40px}.stat{min-width:110px}.tllab{width:130px}.axis{margin-left:130px}#panel{width:100vw}}
/* ---- the queue view: only while the project has a queue (body.q); every class of it starts with q */
#qrail,#qbar,#qstale{display:none}
#rvgone[hidden],#rv[hidden],#runview[hidden]{display:none}
body.q .qshell{display:grid;grid-template-columns:340px minmax(0,1fr);align-items:start}
body.q main{min-width:0}
body.q #sel{display:none}
body.q #qrail{display:flex;flex-direction:column;position:sticky;top:0;height:100vh;height:100dvh;overflow:auto;overscroll-behavior:contain;background:var(--bg2);border-right:1px solid var(--line)}
body.q #qstale:not(:empty){display:block;margin:0 0 12px;padding:6px 10px;border:1px solid var(--rep);border-radius:6px;color:var(--rep);font-size:13.5px}
body.q.qold #qtop,body.q.qold #qrlist{opacity:.72}
.qrbody{display:flex;flex-direction:column;min-height:100%}
.qstripw{display:none}
body.q.open .qshell{grid-template-columns:52px minmax(0,1fr)}
body.q.open .qrbody{display:none}
body.q.open .qstripw{display:block}
.qrhead{padding:18px 18px 8px}
.qproj{font:700 16px var(--mono);overflow-wrap:anywhere}
.qline{font-size:13px;color:var(--dim);margin-top:3px;overflow-wrap:anywhere}
.qline b{font-weight:600}.qline b:not([class]){color:var(--text)}
.qfactl{display:grid;grid-template-columns:max-content minmax(0,1fr);gap:6px 16px;margin:16px 0 0;font-size:15px}
.qfactl dt{color:var(--dim)}.qfactl dd{margin:0;overflow-wrap:anywhere}
.qends{margin:0;padding-left:20px;font-size:15px;line-height:1.7}
.qends a{font-family:var(--mono);font-weight:600}
.qbehind{padding:0;font-size:15px}.qbehind summary{width:auto}
details.qheld summary{cursor:pointer;width:max-content;max-width:100%}
.qasklink{display:flex;align-items:center;gap:8px;margin-top:9px;padding:6px 10px;border-radius:7px;background:var(--ask-bg);border:1px solid var(--ask-line);color:var(--ask);font-weight:700;font-size:14px;text-decoration:none}
.qfilter{padding:6px 18px 4px}
.qfilter input{width:100%;background:var(--panel);border:1px solid var(--line);border-radius:6px;padding:6px 9px;color:var(--text);font:14px var(--sans)}
.qfilter input::placeholder{color:var(--faint)}
h2.qrsec{font-size:13px;font-weight:600;color:var(--dim);margin:14px 18px 4px}
h3.qgh{margin:6px 0 0;padding:0 8px;font-size:13px}
.qgb{display:flex;align-items:center;gap:7px;width:100%;background:none;border:0;border-radius:8px;padding:6px 10px;font:600 13px var(--sans);color:var(--dim);cursor:pointer;text-align:left}
.qgb:hover{background:var(--hover);color:var(--text)}
.qgb[aria-disabled="true"]{cursor:default}.qgb[aria-disabled="true"]:hover{background:none;color:var(--dim)}
.qgm{flex:none;width:12px;font-size:12px;line-height:1;color:var(--dim);text-align:center}
.qgn{font-weight:400;color:var(--faint)}
.qstripw .qsg{display:block;width:34px;margin-top:6px;padding:3px 0;background:none;border:0;border-top:1px solid var(--line);border-radius:0;font:600 11px var(--sans);color:var(--faint);cursor:pointer;text-align:center}
.qstripw .qsg:hover{color:var(--text)}.qstripw .qsg[aria-expanded="false"]{color:var(--dim)}
.qlist{list-style:none;margin:0;padding:0 8px}
.qlist li[hidden]{display:none}
.qrow{display:grid;grid-template-columns:20px minmax(10ch,1fr) minmax(0,max-content);grid-template-areas:"mk id time" ". strip strip" ". sub sub";gap:3px 8px;align-items:center;padding:8px 10px;border-radius:10px;text-decoration:none;color:inherit;border:1px solid transparent;position:relative}
.qrow:hover{background:var(--hover)}
.qrow[aria-current="page"]{background:var(--panel);border-color:var(--line)}
.qrow[aria-current="page"]::before{content:"";position:absolute;left:-8px;top:8px;bottom:8px;border-left:3px solid var(--focus);border-radius:2px}
.qrow>.qmk{grid-area:mk}
.qrow .qid{grid-area:id;font:700 13px var(--mono);min-width:0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.qrow .qstrip{grid-area:strip}
.qrow .qtime{grid-area:time;justify-self:end;font-size:12.5px;color:var(--dim);white-space:nowrap;text-align:right;min-width:0;max-width:100%;overflow:hidden;text-overflow:ellipsis}
.qrow .qsub{grid-area:sub;font-size:12.5px;color:var(--dim);min-width:0}
.qrow .qti{display:block}
.qrow.qov{grid-template-columns:20px 1fr;grid-template-areas:"mk id"}
.qrow.qov .qid{font:600 14px var(--sans)}
.qslot{font:11.5px var(--mono);color:var(--faint)}
.qwhy{display:block;color:var(--rep);font-size:12px;margin-top:2px;overflow-wrap:anywhere}
.qwhy.qcut{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.qaskl{display:flex;align-items:center;gap:6px;margin-top:3px;color:var(--ask);font-weight:700;font-size:12.5px}
.qaskl.qagent{color:var(--bad)}
.qnone{padding:4px 16px;color:var(--faint);font-size:13px;margin:0}
.qlegend{padding:14px 18px 18px;font-size:12px;color:var(--faint);display:flex;flex-wrap:wrap;gap:4px 10px;margin-top:auto}
.qlegend span{display:inline-flex;gap:4px;align-items:center}
.qstripw ul{list-style:none;margin:0;padding:8px 0;display:flex;flex-direction:column;align-items:center;gap:4px}
.qsm{display:grid;place-items:center;width:34px;height:30px;border-radius:6px;text-decoration:none;color:inherit;border:1px solid transparent}
.qsm:hover{background:var(--hover)}
.qsm[aria-current="page"]{background:var(--sel-bg);border-color:var(--focus)}
/* marks: the glyph and the shape carry the state, the colour helps */
.qmk{display:inline-grid;place-items:center;width:18px;height:18px;border-radius:50%;font:700 11px/1 var(--sans);flex:none;border:2px solid currentColor;color:var(--wait)}
.qmk-done{background:var(--ok);border-color:var(--ok);color:var(--on-c)}
.qmk-verified{color:var(--ok)}
.qmk-merging{color:var(--int)}
.qmk-running,.qmk-live{color:var(--on-c);background:var(--run);border-color:var(--run)}
.qmk-sealing,.qmk-reading{color:var(--run)}
.qmk-blocked,.qmk-held,.qmk-waiting{color:var(--rep);border-radius:4px}
.qmk-failed{color:var(--bad);border-radius:4px}
.qmk-cancelled,.qmk-returned,.qmk-ended{color:var(--faint)}
.qmk-asks{color:var(--on-ask);background:var(--ask-fill);border-color:var(--ask-line);border-radius:4px;font-weight:900}
.qmk-note{color:var(--faint);border-style:dotted}
.qmk-ov{border:0;border-radius:3px;color:var(--dim)}
.qw-running,.qw-sealing,.qw-reading,.qw-live{color:var(--run)}.qw-done,.qw-verified{color:var(--ok)}.qw-failed{color:var(--bad)}
.qw-blocked,.qw-waiting,.qw-held{color:var(--rep)}.qw-ready,.qw-submitted{color:var(--wait)}.qw-merging{color:var(--int)}.qw-asks{color:var(--ask)}
.qw-cancelled,.qw-returned{color:var(--faint)}
.qstrip{display:inline-flex;gap:3px;flex:none;vertical-align:middle}
.qst{flex:none;width:15px;height:15px;border-radius:3px;display:inline-grid;place-items:center;font:700 10px/1 var(--sans);border:1.5px solid var(--st-line);color:var(--on-c)}
.qst-done{background:var(--ok);border-color:var(--ok)}
.qst-failed{background:var(--bad);border-color:var(--bad)}
.qst-live{background:var(--run);border-color:var(--run)}
.qst-waiting{border:1.5px dashed var(--wait);color:var(--wait)}
.qst-asks{background:var(--ask-fill);border-color:var(--ask-line);color:var(--on-ask);font-weight:900}
/* the narrow screen: the rail is a drawer behind a button */
@media (max-width:1023px){
  body.q .qshell{display:block}
  body.q #qbar{display:flex;position:sticky;top:0;z-index:9;align-items:center;gap:10px;padding:8px 12px;background:var(--panel);border-bottom:1px solid var(--line)}
  body.q #qrail{position:fixed;inset:0 auto 0 0;width:min(340px,88vw);height:100dvh;margin:0;padding:0;border:0;border-right:1px solid var(--line);box-shadow:10px 0 30px var(--backdrop);color:var(--text);max-height:none}
  body.q #qrail:not(:popover-open){display:none}
  body.q #qrail::backdrop{background:var(--backdrop)}
  body.q.open .qrbody{display:flex}
  body.q.open .qstripw{display:none}
  .qrclose{display:flex!important}
}
@media (prefers-reduced-motion:no-preference) and (max-width:1023px){ body.q #qrail:popover-open{animation:qslide .18s ease-out} }
@keyframes qslide{from{transform:translateX(-100%)}}
.qrclose{display:none;justify-content:flex-end;padding:10px 12px 0}
.qrclose button,.qmenubtn{background:var(--panel2);border:1px solid var(--line);border-radius:7px;color:var(--text);font:600 14px var(--sans);cursor:pointer;min-height:36px;padding:4px 12px}
.qmenubtn{display:inline-flex;align-items:center;gap:8px;white-space:nowrap;flex:none}
.qbars{width:16px;height:12px;background:linear-gradient(var(--text) 0 2px,transparent 2px 5px,var(--text) 5px 7px,transparent 7px 10px,var(--text) 10px 12px)}
.qbaraskl{display:inline-flex;align-items:center;gap:6px;color:var(--ask);font-weight:700;font-size:14px;text-decoration:none;white-space:nowrap}
.qwhere{font:600 13px var(--mono);color:var(--dim);margin-left:auto;min-width:0;overflow-wrap:anywhere;text-align:right}
:where(.qshell) :where(a,button,input,summary,[tabindex]):focus-visible{outline:2px solid var(--focus);outline-offset:2px}
/* the right side */
#qtop,#qbottom{container-type:inline-size}
:where(#qtop,#qbottom,#rvgone) a{color:var(--link)}
.qfacts{display:flex;flex-wrap:wrap;gap:4px 16px;font-size:13.5px;color:var(--dim);margin-top:6px}
.qfacts b{color:var(--text);font-weight:600}
.qfault{margin-top:10px;padding:10px 14px;border:1px solid var(--bad-line);background:var(--bad-bg);border-radius:12px;font-size:14px;overflow-wrap:anywhere}
.qinfo{margin-top:8px;padding:2px 0 2px 12px;border-left:3px solid var(--line);font-size:14px;overflow-wrap:anywhere}
.qinfo.qwarn{border-left-color:var(--rep)}

.qasks{display:grid;gap:12px}
.qask{background:var(--ask-bg);border:1px solid var(--ask-line);border-radius:12px;padding:14px 18px;min-width:0}
.qask.qcoord{background:var(--coord-bg);border-color:var(--coord-line)}
.qask.qagent{background:var(--bad-bg);border-color:var(--bad)}
.qah{display:flex;flex-wrap:wrap;align-items:center;gap:4px 10px}
.qkind{font:700 14px var(--sans);color:var(--ask)}
.qask.qcoord .qkind{color:var(--run)}.qask.qagent .qkind{color:var(--bad)}
.qtid{font:700 13.5px var(--mono);color:var(--text)}
.qwaited{margin-left:auto;font-size:13px;color:var(--dim)}
.qwho{font-size:13.5px;color:var(--dim);margin-top:2px;overflow-wrap:anywhere}
.qq{margin:8px 0;font-size:15.5px;line-height:1.45;white-space:pre-wrap;overflow-wrap:anywhere}
.qcmd{display:flex;align-items:center;gap:8px;background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:5px 6px 5px 10px;min-width:0;margin-top:6px}
.qcmd code{flex:1;min-width:0;white-space:pre-wrap;overflow-wrap:anywhere;color:var(--text)}
.qcopy{flex:none;background:var(--panel2);border:1px solid var(--line);border-radius:6px;padding:3px 10px;font:600 12px var(--sans);color:var(--dim);cursor:pointer;min-height:28px}
.qcopy.qdone{color:var(--ok);border-color:var(--ok)}
.qgo{display:inline-block;margin-top:8px;font-size:13.5px;color:var(--ask)}
.qheld{font-size:13px;color:var(--dim);margin-top:8px;overflow-wrap:anywhere}
.qheld a{font-family:var(--mono);color:var(--text)}
.qquiet{color:var(--dim);margin:6px 0}
.qpair{display:grid;grid-template-columns:minmax(0,1.1fr) minmax(0,1fr);gap:18px;margin-top:18px}
@container (max-width:900px){.qpair{grid-template-columns:minmax(0,1fr)}}
.qbox{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:8px 0;min-width:0}
.qbox h2{margin:0;padding:8px 16px 6px;font-size:15px}
.qnow{display:grid;grid-template-columns:20px minmax(0,1fr) auto;gap:2px 10px;align-items:start;padding:7px 14px;text-decoration:none;color:inherit;border-top:1px solid var(--row-line)}
.qnow:hover{background:var(--hover)}
.qnow .qwhat{font-size:14px;min-width:0;overflow-wrap:anywhere}
.qnow .qwhat .qid{font:700 13.5px var(--mono);margin-right:6px}
.qnow .qd{display:block;font-size:12.5px;color:var(--dim)}
.qnow .qtm{font-size:13px;color:var(--dim);white-space:nowrap;text-align:right}
.qnow .qtm small{display:block;font:11.5px var(--mono);color:var(--faint)}
.qfeed{list-style:none;margin:0;padding:0}
.qfeed li{display:grid;grid-template-columns:48px 20px minmax(0,1fr);gap:8px;align-items:start;padding:6px 14px;border-top:1px solid var(--row-line);font-size:13.5px}
.qfeed .qt{font:12px var(--mono);color:var(--faint);padding-top:2px}
.qfeed .qwy{display:block;color:var(--dim);font-size:12.5px;overflow-wrap:anywhere}
.qfeed .qid{font:700 13px var(--mono);margin-right:6px}
.qmore{padding:4px 14px 6px;font-size:13px;color:var(--dim)}
.qmore summary{cursor:pointer;width:max-content;max-width:100%}
.qgroup{margin:0 0 14px}
.qgroup h3{font-size:14px;font-weight:700;margin:0;padding:12px 14px 6px;color:var(--text)}

.qtable{background:var(--panel);border:1px solid var(--line);border-radius:12px;overflow:hidden}
.qthead,.qtrow{display:grid;grid-template-columns:22px minmax(180px,1.6fr) minmax(104px,.75fr) repeat(5,minmax(66px,.55fr)) 52px minmax(76px,.6fr);gap:0 10px;align-items:center;padding:0 14px}
.qthead{font-size:12.5px;font-weight:600;color:var(--dim);padding-top:8px;padding-bottom:6px;border-bottom:1px solid var(--line)}
.qtrow{padding-top:7px;padding-bottom:7px;text-decoration:none;color:inherit;border-top:1px solid var(--row-line);min-height:44px}
.qtrow:hover{background:var(--hover)}
.qtt{min-width:0;overflow-wrap:anywhere}
.qtt .qid{font:700 13px var(--mono);margin-right:6px}
.qtt .qtitle{font-size:14px}
.qsw{font-size:13.5px}
.qsw .qsince{display:block;font-size:12px;color:var(--dim)}
.qcells{display:contents}
.qcell{display:flex;align-items:center;gap:6px;font-size:13px;min-width:0}
.qcell .qv{display:flex;flex-direction:column;line-height:1.2;min-width:0}
.qcell .qv small{font-size:11.5px;color:var(--faint)}
.qcell.qc-none .qv{color:var(--faint)}
.qcap{display:none}
.qtslot{font:12.5px var(--mono);color:var(--dim);text-align:center}
.qtcost{font-size:12.5px;color:var(--dim);text-align:right;overflow-wrap:anywhere}
@container (max-width:899px){
  .qthead{display:none}
  .qtrow{grid-template-columns:22px minmax(0,1fr) auto;grid-template-areas:"mk tt sw" "st st st" "ft ft ft";gap:4px 10px;padding:10px 12px}
  .qtrow>.qmk{grid-area:mk;align-self:start;margin-top:1px}
  .qtt{grid-area:tt}
  .qsw{grid-area:sw;text-align:right;align-self:start}
  .qcells{grid-area:st;display:grid;grid-template-columns:repeat(5,minmax(0,1fr));gap:4px;margin-top:2px}
  .qcell{flex-direction:column;align-items:flex-start;gap:2px;background:var(--cell-bg);border:1px solid var(--row-line);border-radius:6px;padding:4px 6px}
  .qcap{display:block;font-size:10.5px;letter-spacing:.05em;text-transform:uppercase;color:var(--faint)}
  .qfoot{grid-area:ft;display:flex;justify-content:space-between;gap:10px;font-size:12.5px;color:var(--dim)}
  .qtslot,.qtcost{text-align:left}
}
@container (min-width:900px){ .qfoot{display:contents} .qslotw{display:none} }
@container (max-width:520px){ .qcell .qv small{display:none} }
/* places on one time axis */
.qtl{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:10px 14px 12px;margin:0}
.qtlg{position:relative}
.qlane{display:grid;grid-template-columns:104px minmax(0,1fr);align-items:center;height:28px}
.qlane .qll{font:12px var(--mono);color:var(--dim);white-space:nowrap}
.qlane .qlt{position:relative;height:100%;border-left:1px solid var(--line)}
.qlane.qsep{border-top:1px solid var(--row-line)}
.qlane.qthin{height:16px}.qlane.qthin .qbar{top:3px;height:10px}
.qbar{position:absolute;top:5px;height:18px;border-radius:4px;font:600 11px/18px var(--mono);color:var(--on-c);padding:0 4px;white-space:nowrap;overflow:hidden;min-width:3px;text-decoration:none;display:block}
.qbar.qb-verified,.qbar.qb-done-run{background:var(--bar-ok)}
.qbar.qb-done{background:var(--bar-done);color:var(--bar-done-ink)}
.qbar.qb-live{background:var(--run);background-image:repeating-linear-gradient(135deg,#0003 0 6px,#0000 6px 12px)}
.qbar.qb-bad{background:var(--bad-bg);color:var(--bad);box-shadow:inset 0 0 0 1.5px var(--bad)}
.qbar.qb-other{background:var(--bar-other);color:var(--text)}
.qwait{position:absolute;bottom:2px;height:7px;border-radius:2px;background:repeating-linear-gradient(135deg,var(--ask-fill) 0 4px,var(--ask-stripe) 4px 8px);pointer-events:none}
.qaxis{display:grid;grid-template-columns:104px minmax(0,1fr);height:20px;margin-bottom:2px}
.qaxis .qax{position:relative;border-bottom:1px solid var(--line)}
.qaxis .qax span{position:absolute;font:11px var(--mono);color:var(--dim);transform:translateX(-50%);white-space:nowrap}
.qnowline{position:absolute;top:0;bottom:0;border-left:2px solid var(--text);pointer-events:none}
.qtlkey{display:flex;flex-wrap:wrap;gap:4px 16px;font-size:12.5px;color:var(--dim);margin-top:8px}
.qtlkey i{display:inline-block;width:22px;height:10px;border-radius:3px;vertical-align:-1px;margin-right:5px}
@container (max-width:599px){ .qlane,.qaxis{grid-template-columns:64px minmax(0,1fr)} .qlane .qll{font-size:10.5px} .qbar{font-size:10px} }
.qtotals,.qcards{display:flex;flex-wrap:wrap;gap:10px}
.qstat{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:12px 16px;flex:1 1 150px;min-width:0}
.qstat .qk{font-size:12px;color:var(--dim)}
.qstat .qvv{font-size:19px;font-weight:600;margin-top:2px;overflow-wrap:anywhere}
.qstat .qdd{font-size:12.5px;color:var(--dim);overflow-wrap:anywhere}
.qstat.qwide{flex:2 1 300px}
.qmeter{height:6px;background:var(--meter);border-radius:3px;margin-top:6px;overflow:hidden}
.qmeter i{display:block;height:100%;background:var(--run)}
.qmeter.qm-warn i{background:var(--rep)}.qmeter.qm-bad i{background:var(--bad)}
/* the overview: one fact, five numbers, the questions, the tasks in work as cards */
.qovtop{display:flex;flex-wrap:wrap;gap:10px 24px;align-items:center;justify-content:space-between}
.qovtop h1{font-size:30px;line-height:1.2}
.qswitch{display:inline-flex;gap:2px;padding:3px;border:1px solid var(--line);border-radius:10px;background:var(--panel)}
.qswitch a{padding:5px 14px;border-radius:7px;text-decoration:none;color:var(--dim);font-weight:600;font-size:14px}
.qswitch a[aria-current="page"]{background:var(--panel2);color:var(--text);box-shadow:inset 0 0 0 1px var(--line)}
.qquietl{margin:8px 0 0;color:var(--dim);font-size:15px;overflow-wrap:anywhere}
.qprog{display:flex;height:12px;border-radius:6px;background:var(--meter);overflow:hidden;margin:22px 0 14px}
.qprog i{display:block;height:100%}
.qp-merged{background:var(--bar-ok)}.qp-failed{background:var(--bad)}.qp-held{background:var(--rep)}.qp-work{background:var(--run)}
.qtiles{display:flex;gap:12px 40px;align-items:flex-start}
.qtiles>.qtset{display:flex;flex-wrap:wrap;gap:12px;min-width:0;flex:0 1 auto}
.qtile.qt-q{flex:none}
.qtile.qt-q{position:relative}
.qtile.qt-q::before{content:"";position:absolute;left:-21px;top:10px;bottom:10px;border-left:1px solid var(--st-line)}
.qtile{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:14px 22px 14px 18px;min-width:150px;flex:0 1 auto}
.qtile b{display:block;font-size:34px;line-height:1.15;font-weight:700}
.qtile span{display:block;color:var(--dim);font-size:15px;margin-top:4px}
.qtile.qt-bad b{color:var(--bad)}.qtile.qt-held b{color:var(--rep)}.qtile.qt-ask b{color:var(--ask)}
#qo-asks{margin-top:14px}
#qo-asks>.qquiet{font-size:15px}
.qcgroup{margin-top:28px}
.qcgroup h2{margin:0 0 12px}
.qcard{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:14px 20px;margin-bottom:10px;min-width:0}
.qct{display:flex;flex-wrap:wrap;align-items:center;gap:4px 10px}
.qcid{font:700 15px var(--mono);color:var(--text);text-decoration:none;overflow-wrap:anywhere}
.qcid:hover{text-decoration:underline}
.qrev{color:var(--dim);font-size:15px}
.qchip{display:inline-block;border:1px solid currentColor;border-radius:999px;padding:0 10px;font-size:13px;line-height:22px;white-space:nowrap}
.qage{margin-left:auto;color:var(--dim);font-size:14px;white-space:nowrap}
.qctitle{font-size:16px;margin-top:6px;overflow-wrap:anywhere}
.qcwhy{color:var(--dim);font-size:14px;margin-top:6px;overflow-wrap:anywhere}
@media (max-width:599px){ .qovtop h1{font-size:24px} .qtile{min-width:0;flex:1 1 calc(50% - 6px);padding:12px 14px} .qtiles{flex-wrap:wrap;row-gap:28px} .qtiles>.qtset{flex:1 1 100%} .qtile.qt-q{flex:0 1 calc(50% - 6px)} .qtile.qt-q::before{left:0;right:0;top:-15px;bottom:auto;border-left:0;border-top:1px solid var(--st-line)} .qtile b{font-size:28px} .qcard{padding:12px 14px} }
/* a task */
.qthd{display:flex;flex-wrap:wrap;gap:8px 18px;align-items:flex-start;justify-content:space-between}
.qidl{font:700 14px var(--mono);color:var(--dim);overflow-wrap:anywhere}
.qthd h1{margin-top:2px;overflow-wrap:anywhere}
.qbig{display:flex;align-items:center;gap:8px;font-size:19px;font-weight:700}
.qbig .qmk{width:22px;height:22px;font-size:13px}
.qstages{display:grid;grid-template-columns:repeat(5,minmax(0,1fr));gap:8px}
@container (max-width:599px){.qstages{grid-template-columns:repeat(2,minmax(0,1fr))}}
.qsb{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:10px 12px;min-width:0}
.qsb .qh{display:flex;align-items:center;gap:7px;font-size:13px;color:var(--dim);font-weight:600}
.qsb .qvv{font-size:16px;font-weight:600;margin-top:3px}
.qsb .qdd{font-size:12.5px;color:var(--dim)}
.qsb.qs-live{border-color:var(--live-line)}.qsb.qs-failed{border-color:var(--bad-line)}.qsb.qs-asks{border-color:var(--ask-line)}
.qstop{margin-top:4px;padding:12px 16px;border:1px solid var(--bad-line);border-radius:12px;background:var(--bad-bg)}
.qstop p{margin:4px 0;white-space:pre-wrap;overflow-wrap:anywhere}
.qwaits p{margin:6px 0;overflow-wrap:anywhere}
.qtabs{display:flex;overflow-x:auto;border-bottom:1px solid var(--line);margin-top:4px;scrollbar-width:thin}
.qtabs [role="tablist"]{display:flex;gap:2px}
.qtab{flex:none;position:relative;background:none;border:0;padding:8px 14px 10px;cursor:pointer;color:var(--dim);font:600 13.5px var(--sans);text-align:left}
.qtab .qrn{display:block;font:12px var(--mono);color:var(--faint);font-weight:400}
.qtab[aria-selected="true"]{color:var(--text)}
.qtab[aria-selected="true"]::after{content:"";position:absolute;inset:auto 6px 0;border-bottom:3px solid var(--text)}
.qtab:disabled{cursor:default;color:var(--faint);border-left:1px dashed var(--line)}
.qtab .qvd{font-weight:400;font-size:12.5px;margin-left:4px}
body.q #runview{margin-top:14px}
body.q #runview #rv>header.top{padding-top:4px}
.qhist{list-style:none;margin:0;padding:4px 0;background:var(--panel);border:1px solid var(--line);border-radius:12px}
.qhist li{display:grid;grid-template-columns:96px 20px 84px minmax(0,1fr) auto;gap:8px;align-items:start;padding:7px 14px;font-size:13.5px}
.qhist li:first-child{border-top:0}
.qhist .qt{font:12px var(--mono);color:var(--faint);padding-top:2px}
.qhist .qwy{overflow-wrap:anywhere}
.qhist .qlast{font-size:12px;color:var(--dim);white-space:nowrap;text-align:right}
.qhist details{grid-column:1/-1}
.qhist details>ol{list-style:none;margin:6px 0 0;padding:0}
@container (max-width:599px){
  .qhist li{grid-template-columns:20px minmax(0,1fr);gap:2px 8px}
  .qhist li>*{grid-column:2}
  .qhist li>.qmk{grid-row:1/span 4;grid-column:1}
  .qhist .qlast{text-align:left;white-space:normal}
}
.qfactsl{display:flex;flex-wrap:wrap;gap:4px 18px;font-size:13.5px;color:var(--dim);margin:8px 0}
.qfactsl b{color:var(--text)}
.qnodes{border-collapse:collapse;font-size:13px}
.qnodes td,.qnodes th{padding:3px 14px 3px 0;text-align:left}
@media (max-width:599px){ main{padding:16px 14px 60px} .qask{padding:10px 12px} .qwaited{margin-left:0} }
</style></head><body>
<div class="qshell" id="qshell">
<div id="qbar"><button type="button" class="qmenubtn" id="qmenu" aria-expanded="false" aria-controls="qrail"><span class="qbars" aria-hidden="true"></span><span id="qmenulabel">Tasks</span></button><span id="qbarasks"></span><span class="qwhere" id="qwhere"></span></div>
<nav id="qrail" aria-label="Queue and runs">
<div class="qrbody"><div class="qrclose"><button type="button" id="qclose">Close</button></div>
<div id="qrhead" class="qrhead"><div class="qline">Reading the queue...</div></div>
<div class="qfilter"><label class="sr" for="qfilter">Filter the tasks and runs</label><input id="qfilter" type="search" placeholder="Filter: id, title, state" autocomplete="off"></div>
<div id="qrlist"></div></div>
<div class="qstripw" id="qstrip"></div>
</nav>
<main>
<div id="qstale" role="status"></div>
<div id="qtop"></div>
<div id="runview"><div id="rv">
<header class="top"><div><div class="titlebar"><h1 id="title">Run</h1><select id="sel" aria-label="Choose a run"></select></div>
<div id="sub" class="dim" style="margin-top:4px"></div></div><div id="state"></div></header>
<div id="human"></div><div id="copylive" class="sr" aria-live="polite"></div>
<div id="cards" class="cards"></div>
<div id="rulings"></div>
<h2>Graph</h2><div id="graphwrap"><div id="graph"><svg id="edges"></svg><div class="cols" id="cols"></div></div></div>
<h2>Timeline</h2><div id="timeline"></div>
<div id="gradewrap"></div>
<div id="note" class="dim" style="margin-top:24px;font-size:12px"></div>
</div><div id="rvgone" hidden></div></div>
<div id="qbottom"></div>
</main>
</div>
<aside id="panel"><div class="phead" id="phead"></div><div class="pbody" id="pbody"></div></aside>
<script>
let RUN = __RUN__;   // the run the run view shows; the queue view changes it ('' for none)
const START = __START__;   // {named: a run was named in the address or on the command line, queue: the project has a queue}
// QUEUE-PURE-BEGIN: the queue view's functions that touch no page (tests/test_queue_page.py runs them under node)
const Q_STAGES = [['read', 'read'], ['seal', 'seal'], ['run', 'run'], ['hidden', 'hidden check'], ['merge', 'merge']];
const Q_WORK = ['reading', 'sealing', 'running', 'waiting', 'merging'];
const Q_TURN = ['submitted', 'blocked', 'ready', 'verified'];
const Q_END = ['done', 'cancelled', 'returned'];
const Q_GROUPS = [['asks', 'Needs an answer'], ['work', 'Working'], ['turn', 'Waiting its turn'], ['stopped', 'Held or stopped'], ['end', 'Finished']];
const Q_MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
// the sentences of the dispatcher's reasons that name a task (pangoloop/queuedata.py NAMES_A_TASK)
const Q_NAMES_A_TASK = [/it waits for (\S+) \(/g, /must see (\S+), which/g, /the earlier task (\S+) \(/g, /overlaps the task (\S+) \(/g];
function qEsc(s){ return String(s == null ? '' : s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])); }
// seconds in a person's units: 35 s, 4 min, 1 h 12 min, 2 d 3 h; null is "not known", never 0
function secondsText(s){
  if (s == null || typeof s !== 'number' || !isFinite(s)) return 'not known';
  s = Math.max(0, Math.round(s));
  if (s < 60) return s + ' s';
  const m = Math.floor(s / 60);
  if (m < 60) return m + ' min';
  const h = Math.floor(m / 60), mm = m % 60;
  if (h < 24) return mm ? `${h} h ${mm} min` : `${h} h`;
  const d = Math.floor(h / 24), hh = h % 24;
  return hh ? `${d} d ${hh} h` : `${d} d`;
}
function epochOf(iso){ if (!iso) return null; const t = Date.parse(iso); return isNaN(t) ? null : t / 1000; }
// a moment as a local clock time, with the date when it is not the day of `nowMs`
function momentText(iso, nowMs){
  const t = iso ? Date.parse(iso) : NaN;
  if (isNaN(t)) return 'not known';
  const d = new Date(t), n = new Date(nowMs);
  const hm = String(d.getHours()).padStart(2, '0') + ':' + String(d.getMinutes()).padStart(2, '0');
  if (d.getFullYear() === n.getFullYear() && d.getMonth() === n.getMonth() && d.getDate() === n.getDate()) return hm;
  return `${Q_MONTHS[d.getMonth()]} ${d.getDate()}${d.getFullYear() !== n.getFullYear() ? ' ' + d.getFullYear() : ''}, ${hm}`;
}
function qDec(s){ try { return decodeURIComponent(s); } catch (e) { return s; } }
// the address: #/ the overview, #/details the details of the queue, #/task/<id>, #/task/<id>/run/<run>, #/run/<run>; an open node adds /node/<id>.
// view is null for an address of the page of one run (#node=<id>, or nothing that starts with #/)
function parseRoute(hash){
  const h = String(hash || '').replace(/^#/, '');
  const out = {view: null, task: null, run: null, node: null};
  if (!h.startsWith('/')) { const m = h.match(/^node=(.+)$/); if (m) out.node = qDec(m[1]); return out; }
  const p = h.slice(1).split('/').filter(Boolean).map(qDec);
  out.view = 'overview';
  let i = 0;
  if (p[0] === 'task' && p[1]) { out.view = 'task'; out.task = p[1]; i = 2; if (p[2] === 'run' && p[3]) { out.run = p[3]; i = 4; } }
  else if (p[0] === 'run' && p[1]) { out.view = 'run'; out.run = p[1]; i = 2; }
  else if (p[0] === 'details') out.view = 'details';
  if (out.view !== 'overview' && out.view !== 'details' && p[i] === 'node' && p[i + 1]) out.node = p[i + 1];
  return out;
}
function routeHash(r){
  const e = encodeURIComponent;
  let h = '#/';
  if (r.view === 'task' && r.task) h += 'task/' + e(r.task) + (r.run ? '/run/' + e(r.run) : '');
  else if (r.view === 'run' && r.run) h += 'run/' + e(r.run);
  else if (r.view === 'details') return h + 'details';
  else return h;
  return h + (r.node ? '/node/' + e(r.node) : '');
}
function groupOf(t){
  if ((t.ask_ids || []).length) return 'asks';
  if (Q_WORK.includes(t.state)) return 'work';
  if (Q_TURN.includes(t.state)) return 'turn';
  if (Q_END.includes(t.state)) return 'end';
  return 'stopped';   // failed with no open ask (judged), held, a state this page does not know
}
// the tasks by what they need, in the queue's order inside each group; empty groups are left out
function groupTasks(tasks){
  return Q_GROUPS.map(([key, label]) => ({key, label, tasks: (tasks || []).filter(t => groupOf(t) === key)})).filter(g => g.tasks.length);
}
function namedTasks(reason){
  const out = [];
  for (const re of Q_NAMES_A_TASK) for (const m of String(reason || '').matchAll(new RegExp(re.source, 'g'))) if (!out.includes(m[1])) out.push(m[1]);
  return out;
}
// what a task waits for: the tasks its reasons name, and the reasons that name none (whole)
function waitSummary(reasons){
  const names = [], plain = [];
  for (const r of reasons || []) { const n = namedTasks(r); if (n.length) { for (const x of n) if (!names.includes(x)) names.push(x); } else plain.push(r); }
  return {names, plain};
}
// the chains of waits, from the document's `blocks` (X in Y.blocks: X waits for Y), followed to their ends
function waitChains(tasks){
  const ids = new Set((tasks || []).map(t => t.id)), waitsOn = {}, behind = {}, ends = {};
  for (const t of tasks || []) waitsOn[t.id] = [];
  for (const t of tasks || []) for (const b of t.blocks || []) if (ids.has(b) && b !== t.id && !waitsOn[b].includes(t.id)) waitsOn[b].push(t.id);
  for (const t of tasks || []) {
    const seen = new Set([t.id]), todo = [...(t.blocks || [])].filter(x => ids.has(x));
    while (todo.length) { const x = todo.shift(); if (seen.has(x)) continue; seen.add(x); for (const b of (tasks.find(y => y.id === x) || {}).blocks || []) if (ids.has(b)) todo.push(b); }
    seen.delete(t.id); behind[t.id] = [...seen];
  }
  for (const t of tasks || []) {
    if (!waitsOn[t.id].length) { ends[t.id] = []; continue; }
    const seen = new Set([t.id]), todo = [...waitsOn[t.id]], found = [];
    while (todo.length) { const x = todo.shift(); if (seen.has(x)) continue; seen.add(x); if (waitsOn[x].length) todo.push(...waitsOn[x]); else if (!found.includes(x)) found.push(x); }
    ends[t.id] = found;
  }
  return {waitsOn, behind, ends};
}
// the overview's one line: how many tasks wait, and the few tasks all their chains end at ({total, ends: [{id, count}]})
function chainSummary(tasks){
  const c = waitChains(tasks), waiting = (tasks || []).filter(t => c.waitsOn[t.id].length), count = {};
  for (const t of waiting) for (const e of c.ends[t.id]) count[e] = (count[e] || 0) + 1;
  const order = (tasks || []).map(t => t.id);
  const ends = Object.keys(count).map(id => ({id, count: count[id]})).sort((a, b) => b.count - a.count || order.indexOf(a.id) - order.indexOf(b.id));
  return {total: waiting.length, ends};
}
function money(v){ return '$' + (v > 0 && v < 0.01 ? v.toFixed(4) : v.toFixed(2)); }
// the cost of a task's runs: the engine's own words for one run; a sum only of what is known
function costOfRuns(runs){
  if (!runs || !runs.length) return null;
  if (runs.length === 1) return runs[0].cost_text || (runs[0].cost_usd != null ? money(runs[0].cost_usd) : 'not known');
  let sum = 0, known = 0, whole = 0;
  for (const r of runs) if (r.cost_usd != null) { sum += r.cost_usd; known++; if (!r.cost_partial) whole++; }
  if (whole === runs.length) return money(sum);
  const missing = runs.length - whole;
  return (known && sum > 0 ? 'at least ' + money(sum) : 'not known') + ` (${missing} of ${runs.length} runs not wholly priced)`;
}
function askTitle(a){
  if (a.kind === 'request') return a.for === 'person' ? 'Asks you' : 'Asks the coordinator';
  return {failed: 'Failed: needs a judgement', baseline: 'The baseline fails', templates: 'Templates are missing', missed: 'The experiment missed',
          'merge-failed': 'The merge failed', 'merge-waiting': 'The merge waits', returned: 'A reader returned the card'}[a.kind] || 'Asks: ' + a.kind;
}
function askedOf(a){ return {person: 'the person', coordinator: 'the coordinator', 'main-agent': 'the main agent'}[a.for] || String(a.for || 'not known'); }
// the commands that answer an ask: built for a request, else the engine's own from its sentence
function askCommands(a){
  if (a.kind === 'request') return [`pangoloop queue answer ${a.id}${a.for === 'person' ? ' --by person' : ''} --text "..."`];
  const out = [];
  for (const m of String(a.question || '').matchAll(/`([^`]+)`/g)) {
    let c = m[1].trim();
    if (/^(queue|task|requests|resume|cleanup) /.test(c)) c = 'pangoloop ' + c;
    if (/^pangoloop /.test(c) && !out.includes(c)) out.push(c);
  }
  return out;
}
// the events of the last hour before `asOf` that a person reads: state changes and the notes of people or agents, newest first
function feedItems(tasks, asOf){
  const cut = epochOf(asOf) - 3600, out = [];
  for (const t of tasks || []) for (const e of t.events || []) {
    const at = epochOf(e.at);
    if (at != null && at >= cut && (e.state || e.who !== 'dispatcher')) out.push({task: t.id, at, event: e});
  }
  return out.sort((a, b) => b.at - a.at);
}
// a history event a person needs to see unfolded: a state change, or a note not of the dispatcher (an answer, a ruling)
function eventShown(e){ return !!e.state || (e.who && e.who !== 'dispatcher'); }
// the stages still to come that will have a run (a disabled tab each); none for a task that has ended or failed
function upcomingStages(t){
  if (Q_END.includes(t.state) || t.state === 'failed') return [];
  const st = t.stages || {}, have = new Set((t.runs || []).map(r => r.stage)), out = [];
  for (const k of ['seal', 'run', 'merge']) if (!have.has(k) && ['not_reached', 'waiting'].includes((st[k] || {}).state || 'not_reached')) out.push(k);
  return out;
}
// the rows of the places on one time axis: run lanes by the slot the document gives, the others by overlap; a wait for an
// answer goes on the row of its run
function laneRows(spans){
  const rows = [], base = (spans || []).filter(s => s.state !== 'waiting_for_answer');
  const end = s => s.ended ? epochOf(s.ended) : Infinity;
  for (const lane of ['read', 'seal', 'run', 'merge']) {
    const mine = base.filter(s => s.lane === lane), lr = [];
    if (lane === 'run') for (const sl of [...new Set(mine.filter(s => s.slot != null).map(s => s.slot))].sort((a, b) => a - b))
      lr.push({lane, label: 'run slot ' + sl, items: mine.filter(s => s.slot === sl), waits: []});
    const free = [];
    for (const s of mine.filter(s => lane !== 'run' || s.slot == null)) {
      const a = epochOf(s.started), b = end(s);
      let row = free.find(r => r.items.every(o => end(o) <= a || b <= epochOf(o.started)));
      if (!row) { row = {lane, label: lane + (lane === 'run' ? ' (no slot)' : '') + ' ' + (free.length + 1), items: [], waits: []}; free.push(row); }
      row.items.push(s);
    }
    if (free.length === 1 && lane !== 'run') free[0].label = lane;
    rows.push(...lr, ...free);
  }
  for (const w of (spans || []).filter(s => s.state === 'waiting_for_answer')) {
    const row = rows.find(r => r.items.some(i => i.run && i.run === w.run));
    if (row) row.waits.push(w);
  }
  return rows;
}
// the kind of a task, shared by the tiles (queueCounts) and the rail (railGroups) so that the two never disagree about a task
const Q_NOW = ['reading', 'sealing', 'running', 'merging'];   // in work now, and `waiting` while its run is live
function countKind(t){   // 'merged', 'failed', 'held', 'work', 'waiting', 'ended', or 'other'; every task has exactly one
  const s = t.state;
  if (s === 'done') return 'merged';
  if (s === 'failed') return 'failed';
  if (s === 'held') return 'held';
  if (Q_NOW.includes(s) || (s === 'waiting' && (t.runs || []).some(r => r.live))) return 'work';
  if (Q_TURN.includes(s)) return 'waiting';
  if (s === 'returned' || s === 'cancelled') return 'ended';
  return 'other';
}
/* The numbers of the overview, the one source of its tiles, its bar and its headline. Every task is in exactly one kind (countKind):
   merged (done), failed, held, in work now (reading, sealing, running, merging, and waiting while its run is live), waiting their turn
   (submitted, blocked, ready, verified), returned or cancelled, other (waiting with no live run, a state this page does not know; their
   words in otherStates). tiles: the task tiles in the order of the rail's groups read as a whole, merged first as the headline is;
   merged, failed, in work now and waiting their turn always, the others only when not 0. The tiles add up to total. questions: the
   open asks; they are not tasks of their own (a task that asks is also in one of the kinds), so they are not a tile of the sum. */
function queueCounts(tasks, asks){
  const out = {total: (tasks || []).length, merged: 0, failed: 0, held: 0, work: 0, waiting: 0, ended: 0, other: 0, otherStates: [],
               questions: (asks || []).length, tiles: []};
  for (const t of tasks || []) {
    const k = countKind(t);
    out[k]++;
    if (k === 'other') { const w = t.state === 'waiting' ? 'waiting with no live run' : String(t.state); if (!out.otherStates.includes(w)) out.otherStates.push(w); }
  }
  out.tiles = [['merged', 'merged'], ['failed', 'failed'], ['held', 'held'], ['work', 'in work now'], ['waiting', 'waiting their turn'],
    ['ended', 'returned or cancelled'], ['other', 'other: ' + out.otherStates.join(', ')]]
    .filter(([k]) => ['merged', 'failed', 'work', 'waiting'].includes(k) || out[k] > 0).map(([k, label]) => [k, label, out[k]]);
  return out;
}
/* The rail's groups, most urgent first; every task is in exactly one. asks: a task with an open ask (`ask_ids`) that has not failed (a
   failed task stays under Failed; its row says it needs a judgement); failed; held; running (`running`, and `waiting` while its run is
   live); merging; sealing; reading; turn (submitted, blocked, ready, verified); merged (done, the newest by `since` first); ended
   (returned, cancelled); other (`waiting` with no live run and no ask, a state this page does not know). The four work groups are what
   queueCounts counts as in work, turn its waiting, and every other group is the kind of the same name (through countKind). The queue's order inside a
   group, except merged. Empty groups are left out. */
const Q_RAIL_GROUPS = [['asks', 'Asks you'], ['failed', 'Failed'], ['held', 'Held'], ['running', 'Running'], ['merging', 'Merging'],
  ['sealing', 'Hidden tests are being written'], ['reading', 'Being read'], ['turn', 'Waiting their turn'], ['merged', 'Merged'],
  ['ended', 'Returned or cancelled'], ['other', 'Other states']];
function railGroupOf(t){
  if (t.state !== 'failed' && (t.ask_ids || []).length) return 'asks';
  const k = countKind(t);
  if (k === 'waiting') return 'turn';
  if (k === 'work') return t.state === 'waiting' ? 'running' : t.state;
  return k;   // merged, failed, held, ended, other: the same key in both
}
function railGroups(tasks){
  const groups = Q_RAIL_GROUPS.map(([key, label]) => ({key, label, tasks: (tasks || []).filter(t => railGroupOf(t) === key)}));
  const merged = groups.find(g => g.key === 'merged'), at = t => { const e = epochOf(t.since); return e == null ? -Infinity : e; };
  merged.tasks = merged.tasks.map((t, i) => [t, i]).sort((a, b) => (at(b[0]) - at(a[0])) || a[1] - b[1]).map(x => x[0]);
  return groups.filter(g => g.tasks.length);
}
/* Whether a group of the rail is open. stored: the person's choices for this queue, {key: true when folded, false when open};
   filtering: the filter has text (a group with a match is open whatever was stored, and the stored choice stays); revealed: the groups
   opened for the view because the chosen task is in them. Nothing stored yet: Merged and Returned or cancelled are folded, the rest open. */
const Q_RAIL_FOLDED_FIRST = ['merged', 'ended'];
function railOpen(key, stored, filtering, revealed){
  if (filtering || (revealed || []).includes(key)) return true;
  const own = stored && Object.prototype.hasOwnProperty.call(stored, key) ? stored[key] : null;
  return typeof own === 'boolean' ? !own : !Q_RAIL_FOLDED_FIRST.includes(key);
}
// a click on the heading of a group that was open (openNow) or folded: the new stored choices; the other groups' choices stay
function railToggle(stored, key, openNow){ return Object.assign({}, stored || {}, {[key]: !!openNow}); }
// the groups as the filter shows them: `shown` the tasks whose text (hay) holds the filter; groups with no match are left out
function railFiltered(groups, filter, hay){
  const f = String(filter || '').trim().toLowerCase();
  return (groups || []).map(g => Object.assign({}, g, {shown: f ? g.tasks.filter(t => String(hay(t)).toLowerCase().includes(f)) : g.tasks}))
    .filter(g => !f || g.shown.length);
}
// the groups of task cards on the overview: failed and held first, then the work, the furthest stage first; tasks that only
// wait their turn, and finished ones, are not listed (the tiles count them, the rail lists them); empty groups are left out
const Q_CARD_GROUPS = [['failed', 'Failed', ['failed']], ['held', 'Held', ['held']], ['merging', 'Merging', ['merging']],
  ['running', 'Running', ['running', 'waiting']], ['sealing', 'Hidden tests are being written', ['sealing']], ['reading', 'Being read', ['reading']]];
function overviewGroups(tasks){
  return Q_CARD_GROUPS.map(([key, label, states]) => ({key, label, tasks: (tasks || []).filter(t => states.includes(t.state))})).filter(g => g.tasks.length);
}
/* A task's last task run against its limits, in words, so that the time is never read as a share of work done.
   L is the document's `limit` ({run, run_seconds, working_seconds, max_cost_usd}), runs the task's runs, stop its `stop` sentences.
   A live run: "12 min of its 30 min limit" with a bar (percent), warn from 80 percent, bad at 100, and "as the engine last saved it"
   (the document's seconds of a live run lag the engine's last save). A run that is over: "worked 12 min"
   and "limit 30 min", no bar; "stopped by its limit of 30 min" (bad) only when the engine's own sentence says the time limit stopped it
   ("stopped by the time limit"). No limit known: the worked time and "the limit of its run is not known". cost: the small line of the
   cost tile ("limit $2.00 per run", or "stopped by its limit of $2.00 per run" from "stopped by the cost limit"). null without L. */
function limitReading(L, runs, stop){
  if (!L) return null;
  const r = (runs || []).find(x => x.run === L.run) || {}, used = L.working_seconds, lim = L.run_seconds;
  const m = (stop || []).map(x => String(x).match(/^stopped by the (time|cost) limit\b/)).find(Boolean), by = m ? m[1] : null;
  const out = {value: '', small: '', bar: null, level: '', cost: null, costLevel: ''};
  if (L.max_cost_usd != null) { out.cost = by === 'cost' ? `stopped by its limit of ${money(L.max_cost_usd)} per run` : `limit ${money(L.max_cost_usd)} per run`; out.costLevel = by === 'cost' ? 'bad' : ''; }
  if (r.live) {
    if (lim && used != null) {
      const pct = used / lim * 100;
      out.value = `${secondsText(used)} of its ${secondsText(lim)} limit`; out.bar = Math.min(100, Math.round(pct * 10) / 10);
      out.level = pct >= 100 ? 'bad' : pct >= 80 ? 'warn' : '';
    } else { out.value = `${secondsText(used)} so far`; out.small = lim ? '' : 'the limit of its run is not known'; }
    out.small = [out.small, 'as the engine last saved it'].filter(Boolean).join('; ');
    return out;
  }
  out.value = `worked ${secondsText(used)}`;
  if (!lim) out.small = 'the limit of its run is not known';
  else if (by === 'time') { out.small = `stopped by its limit of ${secondsText(lim)}`; out.level = 'bad'; }
  else out.small = `limit ${secondsText(lim)}`;
  return out;
}
// QUEUE-PURE-END
const $ = s => document.querySelector(s);
const esc = s => String(s == null ? '' : s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const STATE = {running:['●','running'],accepted:['✓','accepted'],failed:['✗','failed'],repairing:['⟳','being repaired'],
  retrying:['⟳','retrying'],waiting:['…','waiting'],ready:['…','ready'],integrating:['⇄','integrating'],'waiting for human':['✋','waiting for human'],'waiting for coordinator':['…','waiting for the coordinator']};
const slug = s => String(s == null ? '' : s).replace(/[^A-Za-z0-9]+/g, '-');
let data = null, runsList = [], openNode = null, openWorker = {}, wdata = null, lastHTML = {};
const roleColor = {coder:'var(--r-coder)', reviewer:'var(--r-reviewer)', interface:'var(--r-interface)', reader:'var(--r-reader)', script:'var(--r-script)', other:'var(--r-other)'};   // tokens of the palette
const roleName = {coder:'coder', reviewer:'reviewer', interface:'interface model', reader:'reader', script:'script', other:'several roles'};
function color(role){ return roleColor[role] || roleColor.other; }   // a worker is coloured by the role it played, never by its model
function dur(s){ if (s==null||isNaN(s)) return '—'; s=Math.max(0,Math.round(s)); const h=Math.floor(s/3600), m=Math.floor(s%3600/60), x=s%60;
  return h? `${h}h ${String(m).padStart(2,'0')}m` : m? `${m}m ${String(x).padStart(2,'0')}s` : `${x}s`; }
function clock(t){ if (!t) return '—'; return new Date(t*1000).toLocaleTimeString([], {hour12:false}); }
function stamp(t){ if (!t) return '—'; const d=new Date(t*1000); return d.toLocaleDateString([], {month:'short',day:'numeric'})+' '+d.toLocaleTimeString([], {hour12:false}); }
function num(n){ if (n==null) return '—'; if (n>=1e6) return (n/1e6).toFixed(1)+'M'; if (n>=1e3) return (n/1e3).toFixed(0)+'k'; return String(n); }
function setHTML(el, html, key){ if (lastHTML[key] === html) return false; lastHTML[key] = html;
  const a = document.activeElement, fk = a && a.dataset && a.dataset.copy && el.contains(a) ? a.dataset.copy + '|' + (a.dataset.tail || '') : null;   // a re-render must not take focus off a copy button
  el.innerHTML = html;
  if (fk) { const b = [...el.querySelectorAll('button.copybtn')].find(x => x.dataset.copy + '|' + (x.dataset.tail || '') === fk); if (b) b.focus(); }
  return true; }
async function getJSON(url){ const r = await fetch(url, {cache:'no-store'}); if (!r.ok) { const e = new Error(url+' '+r.status); e.status = r.status; throw e; } return r.json(); }

function renderSelector(){
  const sel = $('#sel');
  const html = runsList.map(r => `<option value="${esc(r.name)}">${esc(r.facts&&r.facts.judged?({ok:'✓ ',bad:'✗ ',warn:'? '}[r.facts.tone]||''):'')}${esc(r.name)} — ${esc(r.facts?r.facts.label:(r.state||''))}${r.facts&&r.facts.tests?' · '+esc(r.facts.tests.text):''}</option>`).join('');
  if (setHTML(sel, html, 'sel')) sel.value = RUN;
}
$('#sel').addEventListener('change', e => { location.href = '/?run=' + encodeURIComponent(e.target.value); });

function renderHeader(){
  const d = data;
  document.title = d.name + ' — run view';
  $('#title').textContent = d.name;
  if (!d.readable) {
    $('#sub').textContent = d.task ? 'task ' + d.task : '';   // a run with no task name shows nothing
    setHTML($('#state'), `<div class="bigstate warn">not available</div>`, 'state');
    let h = `<div class="msg">${esc(d.message||'')}</div>`;
    const r = d.results;
    if (r) {
      h += `<div class="stat wide"><div class="k">from results.jsonl of its report folder</div><div class="v">${r.code_grader_passed?'grader passed':'grader failed'}${r.failed_checks&&r.failed_checks.length?' ('+esc(r.failed_checks.join(', '))+')':''}</div>
        <div class="dim">${esc(r.workers)} workers · reviews ${esc((r.reviews||[]).join(' → '))} · ${r.wall_seconds!=null?dur(r.wall_seconds)+' wall':''} · ${esc(r.model_calls)} model calls</div></div>`;
    }
    setHTML($('#human'), '', 'human'); setHTML($('#cards'), h, 'cards'); setHTML($('#timeline'), '', 'tl'); setHTML($('#gradewrap'), '', 'grade');
    let cols = '';
    if (r && r.node_status) cols = `<div class="col">${Object.entries(r.node_status).map(([k,v])=>`<div class="node s-${esc(v)}"><div class="nhead"><span class="nid">${esc(k)}</span><span class="badge b-${esc(v)}">${esc(v)}</span></div></div>`).join('')}</div>`;
    setHTML($('#cols'), cols, 'cols');
    $('#edges').innerHTML = '';
    return false;
  }
  const rs = d.run_state || '';
  const waitingYou = rs.startsWith('waiting for you'), calm = rs.startsWith('running') || rs.startsWith('waiting for the coordinator');
  const F = d.facts || {};
  const tone = F.judged ? ({ok:'ok', bad:'bad', warn:'rep'}[F.tone] || 'ok') : null;
  const cls = tone || (waitingYou ? 'rep' : /failed|not verified|stopped|no answer/.test(rs) ? 'bad' : (calm ? 'run' : 'ok'));
  const shown = F.judged ? F.label : rs;
  const tip = [F.label, F.grade && F.grade.failed_checks.length ? 'grader failed: '+F.grade.failed_checks.join(', ') : '', F.regrade && F.regrade.summary ? 'regrade: '+F.regrade.summary : ''].filter(Boolean).join('\n');
  setHTML($('#state'), `<div class="bigstate" style="color:var(--${cls})" title="${esc(tip)}">${waitingYou?'✋ ':calm?'● ':cls==='ok'?'✓ ':cls==='rep'?'? ':'✗ '}${esc(shown)}</div>` +
    (F.tests ? `<div class="dim" style="font-size:13px;margin-top:3px" title="the last acceptance round and the review verdicts, from the run's records; a count appears only where the command's output was stored">${esc(F.tests.text)}</div>` : ''), 'state');
  $('#sub').textContent = [d.task ? 'task ' + d.task : '', d.runner ? 'runner ' + d.runner : '', `started ${stamp(d.started)}`, `${d.over?'ran':'running for'} ${dur(d.duration)}`,
    d.resume_line || '', d.over ? '' : 'last activity '+dur(d.now-(d.last_activity||d.now))+' ago'].filter(Boolean).join(' · ');
  const c = d.counts||{};
  let h = '';
  if (F.grade || F.regrade) {
    const rg = F.regrade;
    h += `<div class="stat wide"><div class="k">three facts, kept apart</div><table class="tok">` +
      `<tr><td class="n">run</td><td>${esc(F.run)} <span class="dim">(the engine's verdict; the nodes' colours)</span></td></tr>` +
      (F.grade ? `<tr><td class="n">grade</td><td class="${F.grade.result==='passed'?'ok':'bad'}">grader ${esc(F.grade.result)}${F.grade.tests?' '+esc(F.grade.tests)+' hidden tests':''}${F.grade.failed_checks.length?' <span class="dim">('+esc(F.grade.failed_checks.join(', '))+')</span>':''}` +
        (F.grade.commands && F.grade.commands.length ? `<div class="dim" style="font-size:12px">the grader's own run of the commands: ${F.grade.commands.map(c=>esc(c.passed.toLocaleString('en-US'))+' of '+esc(c.total.toLocaleString('en-US'))+' '+esc(c.label)).join(' · ')}</div>` : '') + `</td></tr>` : '') +
      (rg ? `<tr><td class="n">regrade</td><td title="${esc(rg.summary||'')}">` + (rg.status==='unreadable' ? `<span class="warn">regrade record unreadable</span> <span class="dim">(${esc(rg.folder)}/regrade.json)</span>`
         : rg.status==='note' ? `<span class="warn">regraded: see REGRADE.md</span> <span class="dim">${esc(rg.summary||'')}</span>`
         : `<span class="${rg.status==='passed'?'ok':'bad'}">regraded ${esc(rg.tests||'')} ${esc(rg.status)}</span> <span class="dim">${esc(rg.date||'')}${rg.original?' · original '+esc(rg.original):''}</span><div class="dim" style="font-size:12px;white-space:normal;max-width:620px">${esc(rg.summary||'')}</div>`) + `</td></tr>` : '') +
      `</table></div>`;
  }
  h += `<div class="stat"><div class="k">nodes</div><div class="v">${d.nodes.length}</div><div class="dim" style="font-size:12px">${Object.entries(c).map(([k,v])=>v+' '+k).join(' · ')}</div></div>`;
  h += `<div class="stat"><div class="k">workers</div><div class="v">${d.workers.length}</div><div class="dim" style="font-size:12px">${d.workers.filter(w=>w.status==='running').length} running</div></div>`;
  const res = d.results;
  let rows = '';
  for (const [m, s] of Object.entries(d.by_model||{})) {
    const tk = res && res.tokens_by_model && res.tokens_by_model['worker:'+m];
    const calls = res && res.by_model && res.by_model['worker:'+m];
    rows += `<tr><td><span class="chip" style="--c:${color(s.role)}">${esc(m)}</span></td><td class="n">${esc(roleName[s.role]||'')}</td><td class="n">${s.workers} workers</td><td class="n">${s.tool_calls} tool calls</td>` +
      (calls ? `<td class="n">${esc(calls[0])} model calls</td>` : d.reports ? `<td class="n faint">model calls n/a</td>` : '') +
      (`<td class="n">${s.cost_unknown?(s.cost?'at least $'+esc(s.cost.toFixed(4)):'not known')+' ('+s.cost_unknown+' w/o price)':'$'+esc(s.cost.toFixed(4))}</td>`) +
      (tk ? `<td class="n">${num(tk.fresh)} fresh</td><td class="n">${num(tk.cached)} cached</td><td class="n">${num(tk.output)} out</td>`
          : `<td class="n">${s.tokens_known?num(s.input)+' in':'—'}</td><td class="n">${s.tokens_known?num(s.cache_read)+' cached':''}</td><td class="n">${s.tokens_known?num(s.output)+' out':''}</td>`) + `</tr>`;
  }
  const calls = res ? `${res.model_calls} model calls in total (graded)` : d.reports ? 'model calls are not recorded until graded; tokens are of finished workers' : 'tokens are of finished workers';
  h += `<div class="stat wide"><div class="k">by model · ${esc(calls)}</div><table class="tok">${rows||'<tr><td class="faint">no workers yet</td></tr>'}</table></div>`;
  if (res && res.cost_usd != null && !(res.cost_partial && !res.cost_usd)) h += `<div class="stat"><div class="k">cost${res.cost_partial?' (partial)':''}</div><div class="v">${res.cost_partial?'at least ':''}$${esc(res.cost_usd)}</div></div>`;
  else if (res && res.cost_partial) h += `<div class="stat"><div class="k">cost (partial)</div><div class="v">not known</div></div>`;
  const C = d.cost;
  if (C && (C.workers || C.reported_usd)) {
    const noTable = d.has_prices === false, none = C.usd == null;
    const value = none ? (noTable ? 'not known (no price table)' : 'not known') : (C.partial ? 'at least ' : '') + '$' + esc(C.usd.toFixed(4));
    const onlyReported = C.workers > 0 && !C.workers_with_cost && C.reported_usd > 0;
    const why = onlyReported ? 'only what commands reported; the cost of the workers is unknown' : noTable ? (none ? 'put prices under [prices] in pangoloop.toml to see a cost' : 'as the runner reported it; no price table' + (C.partial ? ', and some workers reported none' : ''))
      : C.partial ? 'no price for ' + (C.models_without_price.length ? esc(C.models_without_price.join(', ')) : 'some workers (no token counts)') : 'every worker priced';
    const reportedNote = C.reported_usd ? ' · $' + esc(C.reported_usd.toFixed(4)) + ' reported by a command' : '';
    h += `<div class="stat"><div class="k">cost of the run${C.partial?' (partial)':''}${C.limit_usd!=null?' · limit $'+esc(C.limit_usd):''}</div><div class="v">${value}</div>` +
      `<div class="dim" style="font-size:12px">${why}${reportedNote}${d.reason==='cost limit'?' · <b class="bad">stopped: cost limit</b>':''}</div></div>`;
  }
  setHTML($('#cards'), h, 'cards');
  return true;
}

function nodeCard(n){
  const st = STATE[n.state] || ['?', n.state];
  let h = `<div class="node s-${slug(n.state)}${openNode===n.id?' sel':''}" data-id="${esc(n.id)}" tabindex="0">`;
  h += `<div class="nhead"><span class="nid">${esc(n.id)}</span><span class="badge b-${slug(n.state)}">${st[0]} ${esc(n.state_text || st[1])}</span></div>`;
  h += `<div class="nlabel">${esc(n.label)}</div>`;
  h += `<div class="nmeta"><span class="chip" style="--c:${color(n.color_role)}">${esc(n.model)}</span> <span class="dim">${esc(n.role)} · ${esc(n.category)}</span></div>`;
  if (n.running_for != null) h += `<div class="ntime">running ${dur(n.running_for)}</div>`;
  else if (n.seconds != null) h += `<div class="ntime">${n.kind === 'acceptance'?'took':'ran'} ${dur(n.seconds)}</div>`;
  if (n.idle != null) h += `<div class="life${n.idle>120?' stale':''}">● last event ${dur(n.idle)} ago${n.idle>120?' — quiet':''}</div>`;
  if (n.kind === 'acceptance') {
    const rounds = n.rounds || [];
    const last = rounds[rounds.length-1];
    if (rounds.length > 1) h += `<div class="ntime">${rounds.length} rounds: ` + rounds.map(r=>r.ok?'pass':'fail').join(' → ') + `</div>`;
    h += `<div class="cmds">` + (last ? last.commands.map(c=>`<div class="cmd"><span class="${c.exit===0?'ok':'bad'}">${c.exit===0?'✓':'✗'}</span><code title="${esc(c.command)}">${esc(c.command)}</code><span class="ex ${c.exit===0?'dim':'bad'}">exit ${esc(c.exit)} · ${esc(c.seconds)}s</span></div>`).join('')
      : n.commands.map(c=>`<div class="cmd"><span class="faint">·</span><code title="${esc(c)}">${esc(c)}</code></div>`).join('')) + `</div>`;
  }
  if (n.kind === 'review' && (n.verdicts||[]).length) {
    h += `<div class="verd">` + n.verdicts.map(v=>`<span class="badge ${v.verdict==='PASS'?'b-accepted':v.verdict==='CHANGES REQUESTED'?'b-repairing':'b-failed'}">${esc(v.verdict)}${v.findings!=null?' · '+v.findings+' finding'+(v.findings===1?'':'s'):''}</span>`).join('→ ') + `</div>`;
  }
  const att = (data.workers||[]).filter(w => w.node === n.id && (w.kind !== 'main' || n.workers.length > 1));
  if (att.length) h += `<div class="att">` + att.map(w=>`<div><span class="mono">${esc(w.kind==='main'?'try '+(n.workers.indexOf(w.tag)+1):w.kind)}</span><span>${esc(w.model)}${w.role_name?' ('+esc(w.role_name)+')':''} · ${w.status==='running'?'running '+dur(data.now-(w.start||data.now)):dur((w.end||0)-(w.start||0))} · ${esc(w.status)}</span></div>`).join('') + `</div>`;
  return h + `</div>`;
}

function renderGraph(){
  const nodes = data.nodes, maxd = Math.max(0, ...nodes.map(n=>n.depth));
  let h = '';
  for (let d=0; d<=maxd; d++) h += `<div class="col">` + nodes.filter(n=>n.depth===d).map(nodeCard).join('') + `</div>`;
  setHTML($('#cols'), h, 'cols');
  drawEdges();
  const wrap = $('#graphwrap');
  if (!window.__scrolled && wrap.scrollWidth > wrap.clientWidth) {   // once: bring the first active node into view
    window.__scrolled = true;
    const act = wrap.querySelector('.s-running, .s-repairing, .s-retrying, .s-integrating');
    if (act) wrap.scrollLeft = Math.max(0, act.offsetLeft - 40);
  }
}
function drawEdges(){
  const g = $('#graph'), svg = $('#edges'), gb = g.getBoundingClientRect();
  svg.setAttribute('width', g.scrollWidth); svg.setAttribute('height', g.scrollHeight);
  const pos = {};
  g.querySelectorAll('.node').forEach(el => { const b = el.getBoundingClientRect(); pos[el.dataset.id] = {l:b.left-gb.left, r:b.right-gb.left, y:b.top-gb.top+b.height/2}; });
  let p = '';
  for (const n of data.nodes) for (const dep of n.deps) {
    const a = pos[dep], b = pos[n.id]; if (!a || !b) continue;
    const mid = (a.r + b.l)/2;
    const waiting = n.state==='waiting'||n.state==='ready';
    p += `<path d="M${a.r} ${a.y} C${mid} ${a.y} ${mid} ${b.y} ${b.l} ${b.y}" fill="none" style="stroke:var(${waiting?'--edge-wait':'--edge'})" stroke-width="1.6"${waiting?' stroke-dasharray="5 4"':''}/>`;
  }
  svg.innerHTML = p;
}

function renderTimeline(){
  const items = [];
  for (const w of data.workers) items.push({label:w.tag, node:w.node, start:w.start, end:w.end, model:w.model, role:w.role, rname:w.role_label, status:w.status, kind:'w'});
  for (const n of data.nodes) for (const r of (n.rounds||[])) items.push({label:`${n.id} round ${r.round}`, node:n.id, start:r.start, end:r.end, model:'script (no model)', role:'script', rname:'script', status:r.ok?'ok':'failed', kind:'script'});
  items.sort((a,b)=>(a.start||0)-(b.start||0));
  if (!items.length) { setHTML($('#timeline'), '<span class="dim">no worker has started yet</span>', 'tl'); return; }
  const t0 = Math.min(data.started || Infinity, ...items.map(i=>i.start||Infinity));
  const t1 = Math.max(data.over ? 0 : data.now, ...items.map(i=>i.end||0), data.started + (data.duration||0));
  const span = Math.max(60, t1 - t0);
  const pct = t => ((t - t0) / span * 100);
  const step = [30,60,120,300,600,900,1800,3600,7200].find(s => span/s <= 10) || 7200;
  let axis = ''; for (let t=0; t<=span; t+=step) axis += `<span style="left:${t/span*100}%">${dur(t)}</span>`;
  const roles = [...new Map(items.map(i=>[i.rname||roleName[i.role]||i.role, i.role])).entries()];
  let h = `<div class="legend">` + roles.map(([label, r])=>`<span class="chip" style="--c:${color(r)}">${esc(label)}</span>`).join('') + `<span class="dim">hatched = running now · red outline = failed · time counted from run start</span></div>`;
  h += `<div class="tl"><div class="axis">${axis}</div>`;
  for (const i of items) {
    if (!i.start) continue;
    const end = i.end || data.now, running = !i.end && i.status==='running';
    const w = Math.max(0.3, pct(end) - pct(i.start));
    const label = `${dur(end-i.start)}${running?' running':''}`;
    h += `<div class="tlrow${openNode===i.node?' sel':''}" data-id="${esc(i.node)}" title="${esc(i.label)}: ${esc(clock(i.start))} → ${running?'now':esc(clock(i.end))}"><div class="tllab">${esc(i.label)}</div><div class="tlbar"><div class="bar${running?' run':''}${i.status==='failed'||i.status==='stopped'?' fail':''}" style="left:${pct(i.start)}%;width:${w}%;--c:${color(i.role)}">${esc(label)}${i.status==='failed'?' FAILED':''}</div></div></div>`;
  }
  h += `</div>`;
  setHTML($('#timeline'), h, 'tl');
}

function renderGrade(){
  const d = data; let h = '';
  const g = d.grade, r = d.results;
  if (g || r || d.grade_note) {
    h += `<h2>Grade</h2><div style="display:flex;gap:18px;flex-wrap:wrap;align-items:flex-start">`;
    if (g) {
      h += `<div style="flex:1;min-width:340px"><table class="checks">` + g.checks.map(c=>`<tr><td class="${c.ok?'ok':'bad'}" style="white-space:nowrap">${c.ok?'✓ pass':'✗ fail'}</td><td>${esc(c.check)}<div class="dim mono" style="font-size:12px">${esc(c.detail)}</div></td></tr>`).join('') + `</table></div>`;
    } else h += `<div class="msg" style="flex:1">${esc(d.grade_note||'grade not available')}</div>`;
    if (r) {
      const keys = ['code_grader_passed','failed_checks','last_review','reviews','review_findings','way_says_done','graph_verdict','workers','total_seconds','wall_seconds','model_calls','patch_lines','cost_usd','hit_time_limit','refusals','leak_hits'];
      h += `<div style="flex:1;min-width:300px"><div class="dim" style="font-size:12px;margin-bottom:4px">results.jsonl line</div><div class="pre mono">` + keys.filter(k=>k in r).map(k=>esc(k)+': '+esc(JSON.stringify(r[k]))).join('\n') + `</div></div>`;
    }
    h += `</div>`;
  }
  setHTML($('#gradewrap'), h, 'grade');
}

// ---------------- requests to the person (SG_HUMAN runs)
const drafts = {};
// the copy button of a question: the state ("Copied" / "Could not copy") is part of the markup, so a re-render on polling keeps it
const copyState = {};
const COPY_SVG = '<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linejoin="round" aria-hidden="true"><rect x="5.5" y="5.5" width="8" height="8" rx="1.5"/><path d="M10.5 3.5v-.5a1.5 1.5 0 0 0-1.5-1.5H3.5A1.5 1.5 0 0 0 2 3v5.5A1.5 1.5 0 0 0 3.5 10H4"/></svg>';
const CHECK_SVG = '<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3 8.5l3.2 3.2L13 4.8"/></svg>';
function copyBtn(stem, tail){
  const st = copyState[stem + '|' + (tail ? 1 : '')], cls = st ? (st.ok ? ' done' : ' fail') : '';
  return `<button type="button" class="copybtn${cls}" data-copy="${esc(stem)}"${tail ? ' data-tail="1"' : ''} aria-label="Copy the question" title="Copy the question">${st && st.ok ? CHECK_SVG : COPY_SVG}${st ? '<span>' + (st.ok ? 'Copied' : 'Could not copy') + '</span>' : ''}</button>`;
}
function copyText(r, tail){
  return `${data.name} / ${r.node} (request ${r.k})\n\n${r.request}` + (tail && r.answer_tail ? `\n\n--- the end of the node's message ---\n${r.answer_tail}` : '');
}
async function writeClip(text){
  try { if (navigator.clipboard && navigator.clipboard.writeText) { await navigator.clipboard.writeText(text); return true; } } catch (e) {}
  const prev = document.activeElement, ta = document.createElement('textarea');
  ta.value = text; ta.setAttribute('readonly', ''); ta.style.cssText = 'position:fixed;left:-9999px;top:0;opacity:0';
  document.body.appendChild(ta); ta.select();
  let ok = false; try { ok = document.execCommand('copy'); } catch (e) {}
  ta.remove(); if (prev && prev.focus) prev.focus();
  return ok;
}
async function copyClick(btn){
  const stem = btn.dataset.copy, tail = !!btn.dataset.tail, key = stem + '|' + (tail ? 1 : '');
  const r = (data.human || []).find(x => x.name === stem); if (!r) return;
  const ok = await writeClip(copyText(r, tail));
  copyState[key] = {ok, t: setTimeout(() => { delete copyState[key]; renderHuman(); renderPanel(); }, ok ? 1500 : 4000)};
  renderHuman(); renderPanel();
  document.getElementById('copylive').textContent = ok ? 'Copied' : 'Could not copy';
  setTimeout(() => { const l = document.getElementById('copylive'); if (l.textContent) l.textContent = ''; }, 1600);
  if (!ok) {   // select the text, so that the person can press the copy keys
    const first = document.querySelector(`[data-q="${CSS.escape(stem)}"] .req`), last = document.querySelector(`[data-qtail="${CSS.escape(stem)}"]`) || first;
    if (first) { const g = document.createRange(); g.setStartBefore(first); g.setEndAfter(last); const sel = getSelection(); sel.removeAllRanges(); sel.addRange(g); }
  }
}
// one open request as a box to answer in: for the person in the big banner, for the coordinator (a person may step in) in the node's panel
function askBox(r){
  const coord = r.for === 'coordinator';
  const head = coord ? `<h3>${esc(r.node)} is waiting for the coordinator <span class="badge b-waiting-for-coordinator">for the coordinator</span></h3>`
                     : `<h3>✋ ${esc(r.node)} is waiting for you</h3>`;
  const passed = r.escalated_at ? `<div class="when">passed on to the person ${esc(stamp(r.escalated_at))}${r.escalation_note ? ': ' + esc(r.escalation_note) : ''}</div>` : '';
  const cmds = !coord && data.person_commands ? `<div class="l">The person's commands, from the plan</div><div class="pre">${esc(data.person_commands)}</div>` : '';
  return `<div class="ask${coord ? ' coord' : ''}" data-stem="${esc(r.name)}">
    ${head}
    <div class="when">asked ${esc(stamp(r.asked_at))} · <span class="ago" data-t="${esc(r.asked_at)}"></span> · request ${esc(r.k)}${r.worker ? ' · from worker ' + esc(r.worker) + (r.worker_kind ? ' (' + esc(r.worker_kind) + ')' : '') : ' · a gate in the plan (no model runs)'}</div>${passed}
    <div class="l">What it asks</div><div class="qwrap" data-q="${esc(r.name)}"><div class="req">${esc(r.request)}</div>${copyBtn(r.name, !!r.answer_tail)}</div>
    ${r.answer_tail ? `<div class="l">The end of its answer</div><div class="pre" data-qtail="${esc(r.name)}">${esc(r.answer_tail)}</div>` : ''}
    ${cmds}
    <div class="l">${coord ? 'Your answer, if you step in for the coordinator' : 'Your answer'}</div><textarea data-stem="${esc(r.name)}" placeholder="${coord ? 'The coordinator normally answers this from the command line. Your words go to the node as they are.' : 'Your words go to the node as they are. The node continues with them.'}"></textarea>
    <div class="btns"><button class="send" data-stem="${esc(r.name)}">Send answer</button>${coord ? '' : `<button class="abort" data-stem="${esc(r.name)}">Abort run</button>`}<span class="msg2" data-msg></span></div>
  </div>`;
}
function restoreDrafts(){ document.querySelectorAll('.ask textarea').forEach(t => { t.value = drafts[t.dataset.stem] || ''; }); }
function refreshAgo(){ document.querySelectorAll('.ask .ago').forEach(el => { el.textContent = dur(data.now - Number(el.dataset.t)) + ' ago'; }); }
// ---------------- rulings: every answered request of the run, and the rulings added by hand; newest first
const openRulings = new Set();
document.addEventListener('toggle', e => { const d = e.target; if (d && d.classList && d.classList.contains('ruling')) { d.open ? openRulings.add(d.id) : openRulings.delete(d.id); } }, true);
function renderRulings(){
  const list = data.rulings || [];
  const html = list.length ? `<h2>Rulings <span class="dim">(${list.length}: what was decided while the run went on; every later prompt carries them)</span></h2>` + list.map(r => {
    const id = 'ruling-' + r.id, who = r.by === 'person' ? 'the person' : 'the coordinator';
    const from = r.node ? ` · asked by ${esc(r.node)}${r.worker ? ' (worker ' + esc(r.worker) + ')' : ''}` : ' · added without a question';
    return `<details class="ruling" id="${esc(id)}"${openRulings.has(id) ? ' open' : ''}><summary><b>${esc(r.id)}</b> <span class="dim">answered by ${who} ${esc(stamp(r.at))}${from}</span></summary>`
      + (r.question ? `<div class="l">Question</div><div class="pre">${esc(r.question)}</div>` : '') + `<div class="l">Answer</div><div class="pre">${esc(r.answer)}</div></details>`;
  }).join('') : '';
  setHTML($('#rulings'), html, 'rulings');
}
function showRuling(id){ const d = document.getElementById('ruling-' + id); if (!d) return; d.open = true; openRulings.add(d.id); d.scrollIntoView({block: 'center'}); }
function renderHuman(){
  const open = (data.human_open || []).filter(r => r.for === 'person');   // the banner is for requests for the person only
  document.title = (open.length ? '✋ waiting for you — ' : '') + data.name + ' — run view';
  if (setHTML($('#human'), open.map(askBox).join(''), 'human')) restoreDrafts();
  refreshAgo();
}
document.addEventListener('input', e => { if (e.target.matches && e.target.matches('.ask textarea')) drafts[e.target.dataset.stem] = e.target.value; });
async function sendAnswer(box, stem, text){
  const msg = box.querySelector('[data-msg]'), buttons = box.querySelectorAll('button');
  buttons.forEach(b => b.disabled = true);
  try {
    const r = await fetch(`/api/run/${encodeURIComponent(RUN)}/human/${encodeURIComponent(stem)}`,
      {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({answer: text})});
    const j = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(j.error || ('HTTP ' + r.status));
    delete drafts[stem];
    msg.className = 'msg2 ok'; msg.textContent = 'sent; the script picks it up within a couple of seconds';
  } catch (e) { msg.className = 'msg2 bad'; msg.textContent = 'not sent: ' + e.message; buttons.forEach(b => b.disabled = false); }
}
function humanClick(t){
  const btn = t.closest('.ask button'); if (!btn) return false;
  const box = btn.closest('.ask'), stem = btn.dataset.stem, text = box.querySelector('textarea').value;
  if (btn.classList.contains('send')) {
    if (!text.trim()) { const m = box.querySelector('[data-msg]'); m.className = 'msg2 bad'; m.textContent = 'write an answer first'; return true; }
    sendAnswer(box, stem, text);
  } else if (confirm('Abort the whole run? The node, and everything that depends on it, will not be finished.')) {
    sendAnswer(box, stem, 'ABORT' + (text.trim() ? '\n' + text : ''));
  }
  return true;
}

// ---------------- panel
function nodeById(id){ return data && data.nodes && data.nodes.find(n=>n.id===id); }
function curWorker(n){ const ws = data.workers.filter(w=>w.node===n.id); return ws.find(w=>w.tag===openWorker[n.id]) || ws[ws.length-1]; }
function renderPanel(){
  const n = openNode && nodeById(openNode);
  document.body.classList.toggle('open', !!n);
  if (!n) return;
  const st = STATE[n.state] || ['?', n.state];
  setHTML($('#phead'), `<div><div class="nid" style="font-size:17px">${esc(n.id)} <span class="badge b-${slug(n.state)}">${st[0]} ${esc(n.state_text||st[1])}</span></div><div class="dim">${esc(n.label)}</div>
    <div class="nmeta" style="margin-top:4px"><span class="chip" style="--c:${color(n.color_role)}">${esc(n.model)}</span> <span class="dim">${esc(n.role)} · ${esc(n.category)} · needs ${n.deps.length?esc(n.deps.join(', ')):'nothing'}</span></div></div><button class="x" id="closep" aria-label="Close">×</button>`, 'phead');
  const ws = data.workers.filter(w=>w.node===n.id);
  const cur = curWorker(n);
  let h = `<div class="sect"><div class="l">${n.kind === 'script'?'Steps (from the plan)':'Task (from the plan)'}</div><div class="pre">${esc(n.task)}</div></div>`;
  if (n.commands.length) h += `<div class="sect"><div class="l">${n.kind === 'acceptance'?'Commands it runs':'Told to check with'}</div>` + n.commands.map(c=>`<div class="mono" style="margin:2px 0;word-break:break-all">${esc(c)}</div>`).join('') + `</div>`;
  if ((n.human||[]).length) {
    h += `<div class="sect"><div class="l">Requests</div>` + n.human.map(r => {
      if (r.state === 'open' && r.for === 'coordinator') return askBox(r);   // calm, and a person may step in
      const to = r.for === 'coordinator' ? '<span class="badge b-waiting-for-coordinator">for the coordinator</span>' : '<span class="dim">for the person</span>';
      const by = r.answered_by || (r.for === 'coordinator' ? 'coordinator' : 'person');
      const link = r.state === 'answered' && (data.rulings || []).some(x => x.id === r.name) ? ` <a href="#ruling-${esc(r.name)}" class="rulink" data-r="${esc(r.name)}">ruling</a>` : '';
      return `<div class="hreq"><div><b>request ${esc(r.k)}</b>${link} ${to}${r.worker ? ' <span class="dim">worker ' + esc(r.worker) + (r.worker_kind ? ' (' + esc(r.worker_kind) + ')' : '') + '</span>' : ''} <span class="${r.state==='answered'?'ok':'warn'}">${esc(r.state)}</span> <span class="dim">asked ${esc(clock(r.asked_at))}${r.answered_at?' · answered '+esc(clock(r.answered_at)):''}</span></div>`
        + (r.escalated_at ? `<div class="dim" style="font-size:12px">passed on to the person ${esc(clock(r.escalated_at))}${r.escalation_note ? ': ' + esc(r.escalation_note) : ''}</div>` : '')
        + (r.state === 'retried' ? `<div class="dim" style="font-size:12px">retried by the ${esc(r.retry_by || 'coordinator')}${r.retried_at ? ' ' + esc(clock(r.retried_at)) : ''}: nothing was answered, and the node got a fresh worker${r.retry_note ? ' (' + esc(r.retry_note) + ')' : ''}</div>` : '')
        + `<div class="qwrap"><div class="pre">${esc(r.request)}</div>${copyBtn(r.name, false)}</div>` + (r.answer != null ? `<div class="dim" style="font-size:12px">answered by the ${esc(by)}</div><div class="pre">${esc(r.answer)}</div>` : '') + `</div>`;
    }).join('') + `</div>`;
  }
  if (n.kind === 'acceptance') {
    h += `<div class="sect"><div class="l">Rounds</div>` + ((n.rounds||[]).map(r=>`<div style="margin:6px 0"><b>round ${r.round}</b> <span class="${r.ok?'ok':'bad'}">${r.ok?'✓ all passed':'✗ failed'}</span> <span class="dim">${esc(clock(r.start))} → ${esc(clock(r.end))}</span>` +
      r.commands.map(c=>`<div class="cmd"><span class="${c.exit===0?'ok':'bad'}">${c.exit===0?'✓':'✗'}</span><code>${esc(c.command)}</code><span class="ex">exit ${esc(c.exit)} · ${esc(c.seconds)}s</span></div>`).join('') + `</div>`).join('') || '<span class="dim">no round has ended yet (the script writes a round only when all its commands have run)</span>') + `</div>`;
  }
  if (n.kind === 'review' && (n.verdicts||[]).length) h += `<div class="sect"><div class="l">Verdicts</div>` + n.verdicts.map(v=>`<div><span class="mono">${esc(v.tag)}</span> → <b>${esc(v.verdict)}</b>${v.findings!=null?' · '+v.findings+' findings':''}</div>`).join('') + `</div>`;
  if (ws.length) {
    h += `<div class="tabs">` + ws.map(w=>`<button class="tab${w.tag===cur.tag?' on':''}" data-w="${esc(w.tag)}">${esc(w.tag)} · ${esc(w.status)}</button>`).join('') + `</div>`;
    const tools = Object.entries(cur.tools).sort((a,b)=>b[1]-a[1]);
    h += `<div class="kv"><span>model <b>${esc(cur.model)}</b></span><span>events <b>${cur.events}</b></span><span>tool calls <b>${cur.tool_calls}</b></span><span>tool errors <b>${cur.tool_errors}</b></span>` +
      `<span>${cur.status==='running'?'running '+dur(data.now-(cur.start||data.now)):'took '+dur((cur.end||0)-(cur.start||0))}</span>${cur.tokens?`<span>tokens in <b>${num(cur.tokens.input)}</b> cached <b>${num(cur.tokens.cache_read)}</b> out <b>${num(cur.tokens.output)}</b></span>`:''}${cur.cost_usd!=null?`<span>cost <b>$${esc(cur.cost_usd.toFixed(4))}</b></span>`:''}</div>`;
    h += `<div class="tools">${tools.map(([k,v])=>`<span>${esc(k)} ${v}</span>`).join('')||'<span class="dim">no tool calls yet</span>'}</div>`;
    h += `<div class="sect"><div class="l">What it is doing — last 40 events${cur.status==='running'?' (live)':''}</div><div id="tail"></div></div>`;
    h += `<div class="sect"><div class="l">answer.md</div><div id="answer"></div></div>`;
  } else {
    h += `<div class="msg" style="margin-top:12px">${n.kind === 'acceptance'||n.kind === 'script'?'Done by the script, no model.':n.kind === 'human'?'A gate for the person: no model runs here.':'No worker has started on this node yet.'}</div>`;
  }
  const body = $('#pbody'), st0 = body.scrollTop;
  if (setHTML(body, h, 'pbody')) { body.scrollTop = st0; delete $('#pbody').dataset.x; restoreDrafts(); }
  refreshAgo();
  renderWorker();
}
function renderWorker(){
  const n = openNode && nodeById(openNode); if (!n) return;
  const cur = curWorker(n);
  if (!cur || !wdata || wdata.tag !== cur.tag) return;
  const tail = $('#tail'); if (!tail) return;
  const kind = {says:'SAYS',call:'CALL',result:'RESULT',start:'START',end:'END'};
  const html = (wdata.tail||[]).map(e=>`<div class="ev ev-${esc(e.kind)}${e.error?' err':''}"><span class="t">${esc(e.ts?clock(e.ts/1000):'')}</span><span class="k">${e.error?'ERROR':esc(kind[e.kind]||e.kind)}</span><span class="v">${e.kind==='call'?`<b>${esc(e.name)}</b> <code>${esc(e.text)}</code>`:e.kind==='result'?`<span class="dim">${esc(e.name)}${e.ms!=null?' '+esc(e.ms)+'ms':''}</span> ${esc(e.text)}`:esc(e.text)}</span></div>`).join('') || '<div class="ev dim">no events yet</div>';
  if (tail.dataset.html !== html) {
    const atBottom = !tail.dataset.init || tail.scrollHeight - tail.scrollTop - tail.clientHeight < 30, prev = tail.scrollTop;
    tail.dataset.html = html; tail.innerHTML = html; tail.dataset.init = '1'; tail.scrollTop = atBottom ? tail.scrollHeight : prev;
  }
  const ans = $('#answer');
  if (ans) { const a = wdata.answer; const t = a==null ? '<div class="dim">not written yet: the worker has not finished</div>' : `<div class="pre big">${esc(a)}</div>`;
    if (ans.dataset.html !== t) { const s = ans.firstElementChild ? ans.firstElementChild.scrollTop : 0; ans.dataset.html = t; ans.innerHTML = t; if (ans.firstElementChild) ans.firstElementChild.scrollTop = s; } }
}
async function refreshWorker(){
  const n = openNode && nodeById(openNode); if (!n) { wdata = null; return; }
  const cur = curWorker(n); if (!cur) { wdata = null; return; }
  try { wdata = await getJSON(`/api/run/${encodeURIComponent(RUN)}/worker/${encodeURIComponent(cur.tag)}`); } catch (e) { wdata = null; }
  renderWorker();
}
function openIt(id){ openNode = id; wdata = null; delete lastHTML.pbody;
  try { history.replaceState(null, '', qOn ? qNodeAddress(id) : location.pathname + location.search + (id ? '#node=' + encodeURIComponent(id) : '')); } catch(e){}
  if (qOn) qRoute = parseRoute(location.hash);
  if (data && data.readable) { renderPanel(); renderGraph(); renderTimeline(); refreshWorker(); } }
document.addEventListener('click', e => {
  const t = e.target;
  const cb = t.closest && t.closest('button.copybtn'); if (cb) { e.preventDefault(); copyClick(cb); return; }
  const rl = t.closest && t.closest('a.rulink'); if (rl) { e.preventDefault(); showRuling(rl.dataset.r); return; }
  if (humanClick(t)) return;
  if (t.closest('#closep')) return openIt(null);
  const tab = t.closest('.tab'); if (tab) { openWorker[openNode] = tab.dataset.w; wdata = null; delete lastHTML.pbody; renderPanel(); refreshWorker(); return; }
  const el = t.closest('.node, .tlrow'); if (el && el.dataset.id) openIt(openNode === el.dataset.id && el.classList.contains('node') ? null : el.dataset.id);
});
document.addEventListener('keydown', e => { if (e.key === 'Escape' && openNode) openIt(null);
  if ((e.key==='Enter'||e.key===' ') && e.target.classList && e.target.classList.contains('node')) { e.preventDefault(); openIt(e.target.dataset.id); } });

let tickTimer = null, tickSeq = 0;
function scheduleTick(ms){ clearTimeout(tickTimer); tickTimer = setTimeout(tick, ms); }
async function tick(){
  const seq = ++tickSeq, want = RUN;
  if (document.hidden) return;   // not while the tab is hidden; it asks again once it is visible
  if (qOn && !want) return;   // the queue view shows no run here (its overview): nothing to ask
  try {
    // with a queue the rail lists the runs, so the drop-down's list is not asked for; a run whose folder is gone answers 404
    const [runs, d] = await Promise.all([qOn ? Promise.resolve(null) : getJSON('/api/runs'),
      want ? getJSON('/api/run/' + encodeURIComponent(want)).catch(e => { if (qOn && e.status === 404) return {gone: true}; throw e; }) : Promise.resolve(null)]);
    if (seq !== tickSeq) return;   // the run changed meanwhile; its own tick is under way
    if (runs) { runsList = runs.runs; renderSelector(); }
    if (!want && !qOn && runsList.length) { const first = runsList.find(r => r.started_known); if (first) { setRun(first.name); return; } }
    $('#note').textContent = '';
    showGone(want, !!(d && d.gone));
    data = d && d.gone ? null : d;
    if (d && d.gone) {}
    else if (!d) { $('#sub').textContent = 'no run to show'; }
    else if (d.error) { $('#sub').textContent = d.error; }
    else if (renderHeader()) { renderHuman(); renderRulings(); renderGraph(); renderTimeline(); renderGrade(); renderPanel(); await refreshWorker();
      $('#note').textContent = 'View of the run folder, refreshed every 3 s; it writes only your answers to open requests of the nodes. Not recorded in the files: ' + (data.reports ? 'model calls (until graded), ' : '') + 'tokens of unfinished workers, the progress inside an acceptance round before it ends, and the final status of a node before result.json exists (inferred from the files).'; }
  } catch (e) { if (seq !== tickSeq) return; $('#note').textContent = 'cannot reach the server: ' + e.message; }
  scheduleTick(3000);
}
window.addEventListener('resize', () => { if (data && data.nodes) drawEdges(); });
// ---------------- the queue view (only while GET /api/queue answers a document; the functions that touch no page are above)
let QDOC = null, qOn = false, qRoute = parseRoute(location.hash), qTimer = null, qViewKey = null, qLastOk = null, qKeepFocus = false;
const qCache = {}, qCopied = {};
const qNarrow = matchMedia('(max-width:1023px)');
function qAsOf(){ return QDOC ? epochOf(QDOC.as_of) : Date.now() / 1000; }
function qNowMs(){ return Date.now(); }
function qWhen(iso){ return momentText(iso, qNowMs()); }
function qTask(id){ return QDOC && (QDOC.tasks || []).find(t => t.id === id); }
function qTaskOfRun(name){ return QDOC && (QDOC.tasks || []).find(t => (t.runs || []).some(r => r.run === name)); }
function qAsksOf(t){ return ((QDOC && QDOC.asks) || []).filter(a => (t.ask_ids || []).includes(a.id)); }
function qLink(r){ return routeHash(r); }
function qCode(text){ return qEsc(text).replace(/`([^`]+)`/g, '<code>$1</code>'); }
// replaces a part of the page only when its HTML changed, keeping the focus (by data-fk) and the open folds (details[data-fk])
function qPatch(el, html, key){
  if (!el || qCache[key] === html) return;
  qCache[key] = html;
  const a = document.activeElement, holder = a && el.contains(a) ? a.closest('[data-fk]') : null, fk = holder ? holder.dataset.fk : null;
  const opened = [...el.querySelectorAll('details[data-fk]')].filter(d => d.open).map(d => d.dataset.fk);
  el.innerHTML = html;
  for (const k of opened) { const d = el.querySelector(`details[data-fk="${CSS.escape(k)}"]`); if (d) d.open = true; }
  if (fk) { let b = el.querySelector(`[data-fk="${CSS.escape(fk)}"]`); if (b && b.tagName === 'DETAILS') b = b.querySelector('summary'); if (b) b.focus({preventScroll: true}); }
}

// ---- marks and words
const Q_GLYPH = {done: '✓', verified: '✓', merging: '⇄', running: '●', live: '●', waiting: '‖', sealing: '◐', reading: '◐', ready: '…', submitted: '…',
  blocked: '‖', held: '‖', failed: '✗', cancelled: '–', returned: '–', ended: '–', asks: '!', note: '·', ov: '▦'};
function qMark(kind, label){ return `<span class="qmk qmk-${slug(kind)}" role="img" aria-label="${qEsc(label)}" title="${qEsc(label)}">${Q_GLYPH[kind] || '?'}</span>`; }
function qHasRequest(t){ return qAsksOf(t).some(a => a.kind === 'request'); }
function qWordKind(t){ return t.state === 'verified' && t.outcome === 'missed' ? 'held' : t.state; }   // a verified experiment that missed needs a person's look: the mark and colour of a held task, not the green of a success
function qMarkKind(t){ return qHasRequest(t) ? 'asks' : qWordKind(t); }
function qRechecked(t){ return t.state === 'verified' && !!(t.rechecked && t.rechecked.length) && t.rechecked[t.rechecked.length - 1].result === 'passed'; }   // the final checks failed once and passed on the same result, by a ruling
function qVerifiedBy(t){ return t.verified_by && t.first_run && t.verified_by !== t.first_run ? `verified by ${t.verified_by}; the first run ${t.first_run} ended not verified` : ''; }   // a result that a ruling's final run verified: both runs named, the first one as it ended
function qWidened(t){ return (t.allowed_write || []).map(a => `write scope widened by ${a.by}: ${(a.paths || []).join(', ')} (${a.reason})`); }   // the rulings that widened the write scope (`queue rule --allow-write`)
function qAcceptedMissed(t){ return t.accepted_missed ? `outcome missed; the whole result accepted by ${t.accepted_missed.by}: ${t.accepted_missed.reason}` : ''; }   // the owner's decision that the change goes in although the experiment missed
function qStateWord(t){ return t.state === 'held' && t.held_from ? `held (was ${t.held_from})` : t.state === 'verified' && t.outcome === 'missed' ? (t.accepted_missed ? 'verified (missed, accepted)' : 'verified (missed)') : qRechecked(t) ? 'verified (rechecked)' : t.state; }   // a short word: the reason of `queue hold --reason` is a line of its own in the rail row
function qMarkLabel(t){ return qHasRequest(t) ? t.state + ', a run asks' : qStateWord(t); }
const Q_STAGE_WORD = {not_reached: 'not reached', live: 'live', done: 'done', failed: 'failed', waiting: 'waiting', asks: 'asks'};
const Q_STAGE_GLYPH = {not_reached: '', live: '●', done: '✓', failed: '✗', waiting: '…', asks: '!'};
function qStageWord(s){ return Q_STAGE_WORD[s] || s; }
function qStrip(t){
  const st = t.stages || {}, parts = Q_STAGES.map(([k, label]) => ({label, state: (st[k] || {}).state || 'not_reached'}));
  return `<span class="qstrip" role="img" aria-label="${qEsc('stages: ' + parts.map(p => p.label + ' ' + qStageWord(p.state)).join(', '))}">` +
    parts.map(p => `<span class="qst qst-${slug(p.state)}" title="${qEsc(p.label + ': ' + qStageWord(p.state))}">${Q_STAGE_GLYPH[p.state] || ''}</span>`).join('') + `</span>`;
}
function qInState(t){ const s = epochOf(t.since); return s == null ? 'not known' : secondsText(qAsOf() - s); }
function qWaitLine(w){
  const parts = [];
  if (w.names.length) parts.push('waits for ' + (w.names.length > 3 ? w.names.slice(0, 3).join(', ') + ` and ${w.names.length - 3} more` : w.names.join(', ')));
  return parts.concat(w.plain).join('; ');
}
function qQueueState(d){   // one word for the dispatcher, in colour
  if (!(d.dispatcher && d.dispatcher.running)) return ['bad', '‖', 'not running'];
  if (d.draining) return ['warn', '‖', 'draining'];
  if (d.paused) return ['warn', '‖', 'paused'];
  const held = (d.held_types || []).map(h => h.type);
  if (held.length) return ['warn', '‖', 'working, ' + held.join(', ') + ' held'];
  return ['ok', '●', 'working'];
}
// the places in use against the places of each kind, as the document gives them (it can say more in use than places)
// the places in use against the places of each kind, as the document gives them (it can say more in use than places)
function qPlaces(d){
  const n = (x, one, many) => `${x} ${x === 1 ? one : many}`;
  return `${d.running} of ${n(d.max_running, 'run', 'runs')}, ${d.sealing} of ${n(d.max_sealing, 'seal', 'seals')}, ${d.reading} of ${n(d.max_reading, 'reading', 'readings')} in use`;
}
function qBaseline(d){
  const b = d.baseline, br = d.main_branch, tip = b && b.tip ? String(b.tip).slice(0, 7) : '';
  if (!b) return ['faint', 'not known: no commands are named, or it could not be read'];
  if (!b.passed) return ['warn', `not checked on the tip ${tip} of ${br}`];
  return ['ok', `passed on the tip ${tip} of ${br} at ${qWhen(b.at)}` + (b.source === 'merge' ? `, checked by the merge${b.task ? ' of ' + b.task : ''}` : ', a full check')];
}
function qFaults(d){ return [d.main_branch_fault, d.merge_fault].filter(Boolean); }
function qProject(d){ return String(d.project || 'queue').split('/').filter(Boolean).pop() || 'queue'; }

// ---- the rail
function qRailHeadHTML(){   // the queue's name, one state word, the open asks; nothing else
  const d = QDOC, [cls, glyph, word] = qQueueState(d), asks = d.asks || [];
  return `<div class="qproj">${qEsc(qProject(d))}</div>
    <div class="qline"><b class="${cls}">${glyph} ${qEsc(word)}</b></div>
    ${asks.length ? `<a class="qasklink" href="#/" data-fk="r:asks" data-asks>${qMark('asks', 'open asks')}${asks.length} open ask${asks.length > 1 ? 's' : ''}</a>` : ''}`;
}
function qRailRow(t){   // every task: its mark, id, state and time, the five stages, its title and what it waits for or asks
  const asks = qAsksOf(t), w = waitSummary(t.waits_for), cur = qRoute.view === 'task' && qRoute.task === t.id;
  let sub = `<span class="qti">${qEsc(t.title || '')}</span>`;
  for (const a of asks) sub += `<span class="qaskl${a.kind === 'request' ? '' : ' qagent'}">${qMark(a.kind === 'request' ? 'asks' : 'failed', '')}${qEsc(a.kind === 'request' ? askTitle(a).toLowerCase() : askTitle(a))} · ${secondsText(a.waited_seconds)}</span>`;
  if (t.state === 'held' && t.held_reason) sub += `<span class="qwhy qcut" title="${qEsc('held: ' + t.held_reason)}">${qEsc('held: ' + t.held_reason)}</span>`;   // one line, cut by CSS
  if (!asks.length && (w.names.length || w.plain.length)) sub += `<span class="qwhy">${qEsc(qWaitLine(w))}</span>`;
  return `<li data-s="${qEsc([t.id, t.title, t.state, asks.length ? 'asks' : ''].join(' ').toLowerCase())}"><a class="qrow" href="${qLink({view: 'task', task: t.id})}" data-fk="r:${qEsc(t.id)}"${cur ? ' aria-current="page"' : ''}>
    ${qMark(qMarkKind(t), qMarkLabel(t))}<span class="qid" title="${qEsc(t.id)}">${qEsc(t.id)}</span>
    <span class="qtime"><span class="qw-${slug(qWordKind(t))}">${qEsc(qStateWord(t))}</span> ${qInState(t)}${t.slot != null ? ` <span class="qslot">slot ${qEsc(t.slot)}</span>` : ''}</span>
    ${qStrip(t)}<span class="qsub">${sub}</span></a></li>`;
}
// the folds of the rail: the person's choices per queue, kept in the browser; without storage they last as long as the page
let qFolds = null, qFoldKey = null, qRevealed = [], qRevealTask = null, qRevealKey = null, qShowCur = false;
function qFoldsNow(){
  const k = 'pangoloop.rail.folds:' + String((QDOC && QDOC.project) || 'queue');
  if (qFoldKey === k && qFolds) return qFolds;
  qFoldKey = k; qFolds = {};
  try { const v = JSON.parse(localStorage.getItem(k) || '{}'); if (v && typeof v === 'object' && !Array.isArray(v)) qFolds = v; } catch (e) { /* no storage: the defaults */ }
  return qFolds;
}
function qFoldsKeep(){ try { localStorage.setItem(qFoldKey, JSON.stringify(qFolds)); } catch (e) { /* no storage: kept for this page only */ } }
function qFilterText(){ return ($('#qfilter').value || '').trim().toLowerCase(); }
function qHay(t){ return [t.id, t.title, t.state, qAsksOf(t).length ? 'asks' : ''].join(' '); }
// the chosen task's group is opened for the view (not stored) when the task is chosen, or when it moves to another group
function qRevealChosen(){
  if (qRoute.view !== 'task') return;
  const t = qTask(qRoute.task);
  if (!t) return;
  const k = railGroupOf(t);
  if (qRevealTask === t.id && qRevealKey === k) return;
  qRevealTask = t.id; qRevealKey = k; qShowCur = true;
  qRevealed = railOpen(k, qFoldsNow(), false, []) ? [] : [k];
}
function qGroupHead(g, open, filtering){
  const count = filtering ? `${g.shown.length} of ${g.tasks.length}` : String(g.tasks.length);
  return `<h3 class="qgh"><button type="button" class="qgb" id="qgb-${g.key}" aria-expanded="${open}" aria-controls="qg-${g.key}" data-g="${g.key}" data-fk="g:${g.key}"${filtering ? ' aria-disabled="true" title="While the filter has text, every group with a match is open"' : ''}>
    <span class="qgm" aria-hidden="true">${open ? '▾' : '▸'}</span>${qEsc(g.label)}<span class="qgn">${count}</span></button></h3>`;
}
function qRailHTML(){
  const d = QDOC, plain = d.plain_runs || [], f = qFilterText(), stored = qFoldsNow();
  const groups = railFiltered(railGroups(d.tasks || []), f, qHay);
  const tasks = groups.map(g => {
    const open = railOpen(g.key, stored, !!f, qRevealed);
    return qGroupHead(g, open, !!f) + `<ul class="qlist" id="qg-${g.key}" aria-labelledby="qgb-${g.key}"${open ? '' : ' hidden'}>${open ? g.shown.map(qRailRow).join('') : ''}</ul>`;
  }).join('');
  const prun = plain.filter(p => !f || (p.name + ' ' + (p.live ? 'live' : (p.state || p.verdict || 'ended'))).toLowerCase().includes(f));
  const prow = prun.map(p => {
    const cur = qRoute.view === 'run' && qRoute.run === p.name, word = p.live ? 'live' : (p.state || p.verdict || 'ended');
    return `<li><a class="qrow qplain" href="${qLink({view: 'run', run: p.name})}" data-fk="r:run:${qEsc(p.name)}"${cur ? ' aria-current="page"' : ''}>
      ${qMark(p.live ? 'live' : p.verdict === 'verified' ? 'verified' : 'ended', word)}<span class="qid" title="${qEsc(p.name)}">${qEsc(p.name)}</span>
      <span class="qtime"><span class="qw-${slug(word)}">${qEsc(word)}</span></span><span class="qsub">${p.started ? 'started ' + qEsc(qWhen(p.started)) : ''}</span></a></li>`;
  }).join('');
  const nothing = f && !groups.length && !prun.length;
  return `<ul class="qlist"><li><a class="qrow qov" href="#/" data-fk="r:ov"${qRoute.view === 'overview' ? ' aria-current="page"' : ''}>${qMark('ov', '')}<span class="qid">Overview</span></a></li>
      <li><a class="qrow qov" href="#/details" data-fk="r:det"${qRoute.view === 'details' ? ' aria-current="page"' : ''}>${qMark('ov', '')}<span class="qid">Details</span></a></li></ul>
    <h2 class="qrsec" id="qtasks-h">Tasks of the queue · ${(d.tasks || []).length}</h2>
    <div role="group" aria-labelledby="qtasks-h">${tasks}</div>
    ${!f || prun.length ? `<h2 class="qrsec" id="qplain-h">Runs of no task · ${f ? prun.length + ' of ' + plain.length : plain.length}</h2>
    ${plain.length ? `<ul class="qlist" aria-labelledby="qplain-h">${prow}</ul>` : '<p class="qnone">None.</p>'}` : ''}
    ${nothing ? '<p class="qnone" id="qnomatch">Nothing matches the filter.</p>' : ''}
    <div class="qlegend" aria-hidden="true"><span>stages: read, seal, run, hidden check, merge</span>
      <span><i class="qst qst-done">✓</i>done</span><span><i class="qst qst-live">●</i>live</span><span><i class="qst qst-asks">!</i>asks</span>
      <span><i class="qst qst-waiting">…</i>waiting</span><span><i class="qst qst-failed">✗</i>failed</span><span><i class="qst qst-not_reached"></i>not reached</span></div>`;
}
function qStripHTML(){   // beside an open node: per group its count (a button that folds it, as the rail's heading does), then its marks if open
  const stored = qFoldsNow(), mark = t => {
    const cur = qRoute.view === 'task' && qRoute.task === t.id, label = `${t.id}: ${qMarkLabel(t)}`;
    return `<li><a class="qsm" href="${qLink({view: 'task', task: t.id})}" aria-label="${qEsc(label)}" title="${qEsc(label)}" data-fk="s:${qEsc(t.id)}"${cur ? ' aria-current="page"' : ''}>${qMark(qMarkKind(t), qMarkLabel(t))}</a></li>`;
  };
  const items = railGroups(QDOC.tasks || []).map(g => {
    const open = railOpen(g.key, stored, false, qRevealed), label = `${g.label}: ${g.tasks.length} task${g.tasks.length > 1 ? 's' : ''}`;
    return `<li><button type="button" class="qsg" aria-expanded="${open}" aria-label="${qEsc(label)}" title="${qEsc(label)}" data-g="${g.key}" data-fk="sg:${g.key}">${g.tasks.length}</button></li>` +
      (open ? g.tasks.map(mark).join('') : '');
  }).join('');
  return `<ul aria-label="Tasks of the queue"><li><a class="qsm" href="#/" aria-label="Overview" title="Overview" data-fk="s:ov"${qRoute.view === 'overview' ? ' aria-current="page"' : ''}>${qMark('ov', 'Overview')}</a></li>${items}</ul>`;
}
// the rail and the strip drawn again (a refresh, the filter, a fold); the rail keeps where it was scrolled
function qRailPatch(){
  if (!QDOC) return;
  qRevealChosen();
  const rail = $('#qrail'), top = rail.scrollTop, strip = $('#qstrip'), stop = strip ? strip.scrollTop : 0;
  qPatch($('#qrlist'), qRailHTML(), 'rlist');
  qPatch($('#qstrip'), qStripHTML(), 'strip');
  rail.scrollTop = top; if (strip) strip.scrollTop = stop;
  if (qShowCur) { qShowCur = false; qRailShowCur(); }
}
function qRailShowCur(){   // the chosen item of the rail in sight, without moving the page
  if (qNarrow.matches) return;
  const cur = $('#qrlist [aria-current="page"]'), rail = $('#qrail');
  if (cur) { const a = cur.getBoundingClientRect(), b = rail.getBoundingClientRect(); if (a.top < b.top || a.bottom > b.bottom) rail.scrollTop += a.top - b.top - b.height / 3; }
}
function qApplyFilter(){ qRailPatch(); }
function qFoldClick(btn){
  if (btn.getAttribute('aria-disabled') === 'true') return;
  const key = btn.dataset.g, openNow = btn.getAttribute('aria-expanded') === 'true';
  qFolds = railToggle(qFoldsNow(), key, openNow); qRevealed = qRevealed.filter(k => k !== key);
  qFoldsKeep();
  qRailPatch();
}
// ---- pieces shared by the overview and a task
function qCmdHTML(c){
  const done = qCopied[c] && qCopied[c] > Date.now();
  return `<div class="qcmd"><code>${qEsc(c)}</code><button type="button" class="qcopy${done ? ' qdone' : ''}" data-cmd="${qEsc(c)}" data-fk="c:${qEsc(c)}">${done ? 'Copied' : 'Copy'}</button></div>`;
}
function qTaskLink(id){ return `<a href="${qLink({view: 'task', task: id})}" data-fk="l:${qEsc(id)}">${qEsc(id)}</a>`; }
function qAskHTML(a){
  const t = a.task ? qTask(a.task) : null, request = a.kind === 'request';
  const cls = request ? (a.for === 'person' ? 'qask' : 'qask qcoord') : 'qask qagent';
  const behind = t ? qChains().behind[t.id] : [];
  const by = [a.node ? `node <span class="mono">${qEsc(a.node)}</span>` : '', a.run ? `run <span class="mono">${qEsc(a.run)}</span>` : ''].filter(Boolean).join(' of ');
  const live = a.run_live === true ? ' The run is live and waits.' : a.run_live === false ? ' The run is not live.' : '';
  return `<article class="${cls}" aria-labelledby="qa-${slug(a.id)}">
    <div class="qah">${qMark(request ? 'asks' : 'failed', '')}<span class="qkind" id="qa-${slug(a.id)}">${qEsc(askTitle(a))}</span>
      ${t ? `<span>${qTaskLink(t.id).replace('<a ', '<a class="qtid" ')} ${qEsc(t.title || '')}</span>` : '<span>the whole queue</span>'}
      <span class="qwaited">waited <b>${secondsText(a.waited_seconds)}</b></span></div>
    <div class="qwho">Asked of ${qEsc(askedOf(a))}${by ? ' by ' + by : ''} at ${qEsc(qWhen(a.asked_at))}.${live}</div>
    <p class="qq">${qEsc(a.question)}</p>
    ${askCommands(a).map(qCmdHTML).join('')}
    ${request && t && a.run ? `<a class="qgo" href="${qLink({view: 'task', task: t.id, run: a.run})}" data-fk="g:${qEsc(a.id)}">Or answer it here, in the run view of ${qEsc(a.run)}</a>` : ''}
    ${t && t.slot != null && ['running', 'waiting'].includes(t.state) ? `<p class="qheld">Its run keeps slot ${qEsc(t.slot)}.</p>` : ''}
    ${behind.length ? `<details class="qheld" data-fk="h:${qEsc(a.id)}"><summary>It holds up ${behind.length} task${behind.length > 1 ? 's' : ''}</summary><p>${behind.map(qTaskLink).join(', ')}</p></details>` : ''}
  </article>`;
}
let qChainMemo = null;
function qChains(){ if (!qChainMemo || qChainMemo.doc !== QDOC) qChainMemo = {doc: QDOC, value: waitChains(QDOC.tasks || [])}; return qChainMemo.value; }
// the details' list of the tasks that chains of waits end at: one line each, the most waiting behind first
function qChainHTML(){
  const s = chainSummary(QDOC.tasks || []);
  if (!s.total) return '';
  const word = id => { const t = qTask(id); if (!t) return 'not known'; const asks = qAsksOf(t); return asks.length ? (qHasRequest(t) ? 'waits for an answer' : 'waits for a judgement') : qStateWord(t); };
  return `<h2>Where the waiting tasks wait</h2><ul class="qends">${s.ends.map(e => `<li>${qTaskLink(e.id)}: ${e.count} task${e.count > 1 ? 's wait' : ' waits'} behind it (${qEsc(word(e.id))})</li>`).join('')}</ul>`;
}
// ---- the overview: the one fact, five numbers, the questions, and the tasks in work as cards
function qClock(ms){ const d = new Date(ms); return [d.getHours(), d.getMinutes(), d.getSeconds()].map(x => String(x).padStart(2, '0')).join(':'); }
function qSwitchHTML(view){
  return `<nav class="qswitch" aria-label="Views of the queue"><a href="#/" data-fk="sw:ov"${view === 'overview' ? ' aria-current="page"' : ''}>Overview</a><a href="#/details" data-fk="sw:det"${view === 'details' ? ' aria-current="page"' : ''}>Details</a></nav>`;
}
function qQuietLine(d){   // the picture's quiet line: project, branch, the dispatcher's word, when it was read
  const [cls, , word] = qQueueState(d);
  return [`<span class="mono">${qEsc(qProject(d))}</span>`, `branch <span class="mono">${qEsc(d.main_branch || 'not known')}</span>`, `<span class="${cls}">${qEsc(word)}</span>`,
    qLastOk ? `refreshed ${qClock(qLastOk)}, every 5 s` : `as of ${qEsc(qWhen(d.as_of))}`].join(' · ');
}
function qOvHeadHTML(){
  const d = QDOC, c = queueCounts(d.tasks || [], d.asks || []), pct = x => c.total ? (x / c.total * 100).toFixed(2) : 0;
  const seg = ['merged', 'failed', 'held', 'work'].map(k => c[k] ? `<i class="qp-${k}" style="width:${pct(c[k])}%"></i>` : '').join('');
  const said = c.tiles.filter(([, , n]) => n).map(([, label, n]) => `${n} ${label}`).join(', ');
  const bar = `<div class="qprog" role="img" aria-label="${qEsc(`${c.total} tasks: ${said}`)}">${seg}</div>`;
  const tile = (n, label, cls) => `<div class="qtile${cls ? ' ' + cls : ''}"><b>${n}</b><span>${qEsc(label)}</span></div>`;
  const tcls = {failed: c.failed ? 'qt-bad' : '', held: 'qt-held'};
  const stopped = !(d.dispatcher && d.dispatcher.running);
  return `<div class="qovtop"><h1 tabindex="-1" id="qh1">Queue: merged ${c.merged} of ${c.total} tasks</h1>${qSwitchHTML('overview')}</div>
    <p class="qquietl">${qQuietLine(d)}</p>
    ${stopped ? `<p class="qquietl">Start the dispatcher with <code>pangoloop queue serve</code>.</p>` : ''}${bar}
    <div class="qtiles"><div class="qtset" role="group" aria-label="${qEsc(`The ${c.total} tasks`)}">${c.tiles.map(([k, label, n]) => tile(n, label, tcls[k] || '')).join('')}</div>${tile(c.questions, c.questions === 1 ? 'open question' : 'open questions', 'qt-q' + (c.questions ? ' qt-ask' : ''))}</div>`;
}
function qOvAsksHTML(){
  const asks = QDOC.asks || [];
  if (!asks.length) return `<p class="qquiet" id="qo-asks-h" tabindex="-1">No open questions.</p>`;
  return `<h2 id="qo-asks-h" tabindex="-1">Open questions (${asks.length})</h2><div class="qasks">${asks.map(qAskHTML).join('')}</div>`;
}
function qOvNotesHTML(){   // on the overview only the faults of the queue, whole
  return qFaults(QDOC).map(f => `<div class="qfault">${qCode(f)}</div>`).join('');
}
function qChipHTML(t){
  const asks = qAsksOf(t), live = (t.runs || []).some(r => r.live);
  const word = t.state === 'waiting' ? (live ? 'waits for an answer' : 'waiting') : t.state === 'sealing' ? 'writing hidden tests' : t.state === 'reading' ? 'being read' : qStateWord(t);
  let h = `<span class="qchip qw-${slug(t.state === 'waiting' && live ? 'asks' : qWordKind(t))}">${qEsc(word)}</span>`;
  for (const a of asks) h += `<span class="qchip qw-${a.kind === 'request' ? 'asks' : 'failed'}">${qEsc(a.kind === 'request' ? askTitle(a).toLowerCase() : 'needs a judgement')}</span>`;
  return h;
}
function qCardHTML(t){
  const last = (t.events || []).filter(e => e.state).slice(-1)[0] || t.last_event || {};
  const runs = t.runs || [], run = runs.find(r => r.live) || runs.find(r => r.run === t.run) || runs[runs.length - 1];
  const notLive = ['running', 'waiting', 'merging'].includes(t.state) && !runs.some(r => r.live);
  return `<article class="qcard" aria-labelledby="qc-${slug(t.id)}"><div class="qct"><a class="qcid" id="qc-${slug(t.id)}" href="${qLink({view: 'task', task: t.id})}" data-fk="k:${qEsc(t.id)}">${qEsc(t.id)}</a>
      <span class="qrev">r${qEsc(t.revision)}</span>${qChipHTML(t)}<span class="qage">${qInState(t)}</span></div>
    <div class="qctitle">${qEsc(t.title || '')}</div>
    <div class="qcwhy">${qCode(last.why || '')}${notLive ? ' · <span class="warn">its run is not live</span>' : ''}${run ? ` · <a href="${qLink({view: 'task', task: t.id, run: run.run})}" data-fk="kr:${qEsc(run.run)}">${qEsc(run.run)}</a>` : ''}</div></article>`;
}
function qOvGroupsHTML(){
  const groups = overviewGroups(QDOC.tasks || []);
  if (!groups.length) return `<p class="qquiet">Nothing is in work, and no task failed or is held.</p>`;
  return groups.map(g => `<section class="qcgroup" aria-labelledby="qcg-${g.key}"><h2 id="qcg-${g.key}">${qEsc(g.label)} (${g.tasks.length})</h2>${g.tasks.map(qCardHTML).join('')}</section>`).join('');
}
const Q_OVERVIEW = `<div id="qo-head"></div><div id="qo-asks"></div><div id="qo-notes"></div><div id="qo-groups"></div>`;
function qRenderOverview(){
  qPatch($('#qo-head'), qOvHeadHTML(), 'o-head');
  qPatch($('#qo-asks'), qOvAsksHTML(), 'o-asks');
  qPatch($('#qo-notes'), qOvNotesHTML(), 'o-notes');
  qPatch($('#qo-groups'), qOvGroupsHTML(), 'o-groups');
  document.title = 'Queue · ' + qProject(QDOC);
}

// ---- the details of the queue: every task by what it needs, what works now, the last hour, the places, the totals
function qMergeWord(m){ return m === 'auto' ? 'automatic' : m === 'off' ? 'off' : String(m || 'not known'); }
function qDetailsHeadHTML(){   // one labelled fact per line
  const d = QDOC, [bcls, btext] = qBaseline(d), [cls, , word] = qQueueState(d), run = d.dispatcher && d.dispatcher.running;
  const row = (k, v) => `<dt>${k}</dt><dd>${v}</dd>`;
  return `<div class="qovtop"><h1 tabindex="-1" id="qh1">Queue details</h1>${qSwitchHTML('details')}</div>
    <p class="qquietl">${qQuietLine(d)}</p>
    <dl class="qfactl">${row('Dispatcher', run ? `<span class="${cls}">${qEsc(word)}</span>, process ${qEsc(d.dispatcher.pid)}${d.dispatcher.started ? ', since ' + qEsc(qWhen(d.dispatcher.started)) : ''}` : `<span class="bad">not running</span>; start it with <code>pangoloop queue serve</code>`)}
      ${row('Places', qEsc(qPlaces(d)))}${row('Merge', qEsc(qMergeWord(d.merge)))}${row('Baseline', `<span class="${bcls}">${qEsc(btext)}</span>`)}
      ${(d.parked_slots || []).length ? row('Parked slots', `${d.parked_slots.length} slot${d.parked_slots.length > 1 ? 's keep' : ' keeps'} the trees of a run with no process in it: ${d.parked_slots.map(p => `<span class="mono">${qEsc(p.run || '')}</span>`).join(', ')}`) : ''}</dl>
    ${qChainHTML()}`;
}
function qNowHTML(){
  const rows = [];
  for (const t of (QDOC.tasks || []).filter(t => Q_WORK.includes(t.state))) {
    const live = (t.runs || []).find(r => r.live), asks = qAsksOf(t);
    let what = `<span class="qw-${slug(qWordKind(t))}">${qEsc(qStateWord(t))}</span>`, d = '';
    if (live) {
      const nodes = (live.nodes || []).filter(n => n.state === 'running' || /^waiting for /.test(n.state));
      const asking = live.open_requests > 0 || nodes.some(n => /^waiting for /.test(n.state));
      what += asking ? ' · <span class="qw-asks"><b>a node waits for an answer</b></span>' : '';
      d = `run ${qEsc(live.run)} is live` + (nodes.length ? ' · ' + nodes.map(n => `node ${qEsc(n.id)} ${qEsc(n.state)}`).join(', ') : '');
    } else if (['running', 'waiting', 'merging'].includes(t.state)) d = '<span class="warn">its run is not live</span>' + (t.run ? ` (${qEsc(t.run)})` : '');
    if (asks.length && !live) what += ' · <span class="qw-asks">' + qEsc(askTitle(asks[0]).toLowerCase()) + '</span>';
    rows.push(`<a class="qnow" href="${qLink({view: 'task', task: t.id})}" data-fk="n:${qEsc(t.id)}">${qMark(qMarkKind(t), qMarkLabel(t))}
      <span class="qwhat"><span class="qid">${qEsc(t.id)}</span>${what}<span class="qd">${d}</span></span>
      <span class="qtm">${qInState(t)}<small>${t.slot != null ? 'slot ' + qEsc(t.slot) : ''}</small></span></a>`);
  }
  for (const p of (QDOC.plain_runs || []).filter(p => p.live))
    rows.push(`<a class="qnow" href="${qLink({view: 'run', run: p.name})}" data-fk="n:run:${qEsc(p.name)}">${qMark('live', 'live')}
      <span class="qwhat"><span class="qid">${qEsc(p.name)}</span><span class="qw-live">live</span><span class="qd">a run of no task; it takes no place of the queue</span></span>
      <span class="qtm">${p.started ? 'since ' + qEsc(qWhen(p.started)) : ''}</span></a>`);
  return `<h2>Working now</h2>${rows.join('') || '<p class="qnone" style="padding:6px 14px">Nothing works now.</p>'}`;
}
function qFeedRow(x){
  const e = x.event, kind = e.state || 'note';
  return `<li><span class="qt">${qEsc(qWhen(e.at))}</span>${qMark(kind, kind)}<span><a class="qid" href="${qLink({view: 'task', task: x.task})}" data-fk="f:${qEsc(x.task)}:${qEsc(e.at)}">${qEsc(x.task)}</a>
    <span class="qw-${slug(kind)}">${qEsc(e.state || 'note by ' + (e.who || 'not known'))}</span><span class="qwy">${qCode(e.why || '')}</span></span></li>`;
}
function qFeedHTML(){
  const items = feedItems(QDOC.tasks || [], QDOC.as_of), first = items.slice(0, 8), rest = items.slice(8);
  const cut = epochOf(QDOC.as_of) - 3600;
  return `<h2>The last hour · since ${qEsc(qWhen(new Date(cut * 1000).toISOString()))}</h2>` +
    (items.length ? `<ol class="qfeed">${first.map(qFeedRow).join('')}</ol>` +
      (rest.length ? `<details class="qmore" data-fk="feedmore"><summary>Show all ${items.length}</summary><ol class="qfeed">${rest.map(qFeedRow).join('')}</ol></details>` : '')
      : '<p class="qnone" style="padding:6px 14px">Nothing changed in the last hour.</p>') +
    `<p class="qnone" style="padding:4px 14px 6px">The dispatcher's notes are in each task's history.</p>`;
}
function qCellHTML(key, label, s){
  s = s || {state: 'not_reached'};
  const bits = [];
  if (s.waited_seconds != null && s.waited_seconds >= 1) bits.push('waited ' + secondsText(s.waited_seconds));
  if (s.attempts) bits.push(s.attempts + ' tries');
  if (key === 'hidden' && s.failed_rounds) bits.push(s.failed_rounds + ' failed round' + (s.failed_rounds > 1 ? 's' : ''));
  const v = s.seconds != null ? secondsText(s.seconds) : qStageWord(s.state);
  const full = `${label}: ${qStageWord(s.state)}${s.seconds != null ? ', took ' + secondsText(s.seconds) : ''}${bits.length ? ', ' + bits.join(', ') : ''}`;
  return `<span class="qcell${s.state === 'not_reached' ? ' qc-none' : ''}"><span class="sr">${qEsc(full)}</span><span class="qcap" aria-hidden="true">${qEsc(label)}</span>
    <span class="qst qst-${slug(s.state)}" aria-hidden="true">${Q_STAGE_GLYPH[s.state] || ''}</span><span class="qv" aria-hidden="true">${qEsc(v)}${bits.length ? `<small>${qEsc(bits.join(' · '))}</small>` : ''}</span></span>`;
}
function qTableRow(t){
  const asks = qAsksOf(t), w = waitSummary(t.waits_for), cost = costOfRuns(t.runs);
  return `<li><a class="qtrow" href="${qLink({view: 'task', task: t.id})}" data-fk="t:${qEsc(t.id)}">${qMark(qMarkKind(t), qMarkLabel(t))}
    <span class="qtt"><span class="qid">${qEsc(t.id)}</span><span class="qtitle">${qEsc(t.title || '')}</span>
      ${asks.map(a => `<span class="qaskl${a.kind === 'request' ? '' : ' qagent'}">${qEsc(askTitle(a))}: above</span>`).join('')}
      ${!asks.length && (w.names.length || w.plain.length) ? `<span class="qwhy">${qEsc(qWaitLine(w))}</span>` : ''}</span>
    <span class="qsw"><span class="qw-${slug(qWordKind(t))}">${qEsc(qStateWord(t))}</span><span class="qsince">${qInState(t)}${t.attempt > 1 ? ' · attempt ' + qEsc(t.attempt) : ''}</span></span>
    <span class="qcells">${Q_STAGES.map(([k, label]) => qCellHTML(k, label, (t.stages || {})[k])).join('')}</span>
    <span class="qfoot"><span class="qtslot">${t.slot != null ? '<span class="qslotw">slot </span>' + qEsc(t.slot) : '<span class="faint">no slot</span>'}</span>
      <span class="qtcost">${cost == null ? '<span class="faint">no run</span>' : qEsc(cost)}</span></span></a></li>`;
}
function qTableHTML(){
  const head = `<div class="qthead" aria-hidden="true"><span></span><span>task</span><span>state · for</span>${Q_STAGES.map(s => `<span>${qEsc(s[1])}</span>`).join('')}<span style="text-align:center">slot</span><span style="text-align:right">cost</span></div>`;
  return `<div class="qtable">${head}${groupTasks(QDOC.tasks || []).map(g => `<section class="qgroup qg-${g.key}" aria-labelledby="qg-${g.key}">
    <h3 id="qg-${g.key}">${qEsc(g.label)} · ${g.tasks.length}</h3><ul class="qlist" style="padding:0">${g.tasks.map(qTableRow).join('')}</ul></section>`).join('')}</div>`;
}
function qBarClass(state){
  if (state === 'live') return 'qb-live';
  if (state === 'verified') return 'qb-verified';
  if (state === 'done') return 'qb-done';
  if (['not verified', 'aborted', 'stopped', 'failed'].includes(state)) return 'qb-bad';
  return 'qb-other';
}
function qPlacesHTML(){
  const spans = QDOC.timeline || [];
  if (!spans.length) return `<div class="qquiet">No place of the queue has been used yet.</div>`;
  const rows = laneRows(spans), now = qAsOf();
  const starts = spans.map(s => epochOf(s.started)).filter(x => x != null);
  const t0 = Math.min(...starts), span = Math.max(60, now - t0);
  const pos = t => Math.max(0, Math.min(100, (t - t0) / span * 100));
  const step = [300, 600, 900, 1800, 3600, 7200, 10800, 21600, 43200, 86400, 172800, 604800].find(x => span / x <= 7) || 604800;
  let ticks = '';
  for (let x = Math.ceil(t0 / step) * step; x <= now; x += step) ticks += `<span style="left:${pos(x).toFixed(3)}%">${qEsc(qWhen(new Date(x * 1000).toISOString()))}</span>`;
  let prev = null;
  const lanes = rows.map(r => {
    const sep = prev !== null && prev !== r.lane; prev = r.lane;
    const bars = r.items.map(s => {
      const a = epochOf(s.started), b = s.ended ? epochOf(s.ended) : now, w = Math.max(0.3, pos(b) - pos(a));
      const word = s.state === 'live' ? 'live' : s.state, failed = qBarClass(s.state) === 'qb-bad';
      const what = `${s.run ? 'run ' + s.run + ' of ' : 'reading of '}${s.task}: ${word}, ${qWhen(s.started)} to ${s.ended ? qWhen(s.ended) : 'now'}`;
      const href = qLink({view: 'task', task: s.task, run: s.run || null});
      return `<a class="qbar ${qBarClass(s.state)}" href="${href}" style="left:${pos(a).toFixed(3)}%;width:${w.toFixed(3)}%" title="${qEsc(what)}" aria-label="${qEsc(what)}" data-fk="p:${qEsc((s.run || s.task) + ':' + s.started)}">${r.lane === 'read' ? '' : (failed ? '✗ ' : '') + qEsc(s.task)}</a>`;
    }).join('');
    const waits = r.waits.map(s => { const a = epochOf(s.started), b = s.ended ? epochOf(s.ended) : now;
      return `<span class="qwait" style="left:${pos(a).toFixed(3)}%;width:${Math.max(0.3, pos(b) - pos(a)).toFixed(3)}%" title="${qEsc(`a request of ${s.run} waited for an answer, ${qWhen(s.started)} to ${s.ended ? qWhen(s.ended) : 'now'}`)}"></span>`; }).join('');
    return `<div class="qlane${sep ? ' qsep' : ''}${r.lane === 'read' ? ' qthin' : ''}"><span class="qll">${qEsc(r.label)}</span><span class="qlt">${bars}${waits}</span></div>`;
  }).join('');
  return `<figure class="qtl" aria-label="${qEsc(`The places of the queue on one time axis, ${qWhen(new Date(t0 * 1000).toISOString())} to now`)}">
    <div class="qaxis"><span></span><span class="qax">${ticks}</span></div>
    <div class="qtlg">${lanes}<div class="qlane" style="position:absolute;inset:0;height:auto;pointer-events:none;align-items:stretch"><span></span><span style="position:relative"><span class="qnowline" style="left:100%"></span></span></div></div>
    <figcaption class="qtlkey"><span><i class="qbar qb-verified" style="position:static"></i>verified</span><span><i class="qbar qb-live" style="position:static"></i>live</span>
      <span><i class="qwait" style="position:static;height:10px"></i>waits for an answer</span><span><i class="qbar qb-bad" style="position:static"></i>✗ not verified or stopped</span>
      <span><i class="qbar qb-done" style="position:static"></i>reading</span><span class="faint">The lanes are the places: ${QDOC.max_reading} reading, ${QDOC.max_sealing} sealing, ${QDOC.max_running} running, one merge at a time. Runs of no task take no place and are not drawn. The line at the right is now.</span></figcaption></figure>`;
}
function qTotalsHTML(){
  const T = QDOC.totals || {}, by = T.tasks_by_state || {};
  return `<div class="qtotals">
    <div class="qstat qwide"><div class="qk">tasks by state · ${(QDOC.tasks || []).length}</div><div class="qvv" style="font-size:15px;line-height:1.8">${Object.entries(by).map(([k, v]) => `<span style="white-space:nowrap;margin-right:12px">${qMark(k, k)} <b>${qEsc(v)}</b> <span class="qw-${slug(k)}">${qEsc(k)}</span></span>`).join('')}</div></div>
    <div class="qstat"><div class="qk">working time</div><div class="qvv">${secondsText(T.working_seconds)}</div><div class="qdd">read, seal, run and merge of every task</div></div>
    <div class="qstat"><div class="qk">waited for answers</div><div class="qvv">${secondsText(T.waited_for_answers_seconds)}</div><div class="qdd">inside runs; not counted toward their limits</div></div>
    <div class="qstat"><div class="qk">waited in the queue</div><div class="qvv">${secondsText(T.waited_in_queue_seconds)}</div><div class="qdd">submitted, blocked, ready${QDOC.merge === 'auto' ? ' and verified' : ''}, summed over the tasks</div></div>
    <div class="qstat"><div class="qk">cost of the tasks' runs</div><div class="qvv">${T.cost_usd != null ? money(T.cost_usd) : qEsc(T.cost_text || 'not known')}</div></div></div>`;
}
const Q_DETAILS = `<div id="qd-head"></div>
  <div class="qpair"><section class="qbox" id="qd-now"></section><section class="qbox" id="qd-feed"></section></div>
  <h2>Every task, by what it needs</h2><div id="qd-table"></div><h2>Places, who ran when</h2><div id="qd-places"></div><h2>Totals</h2><div id="qd-totals"></div>`;
function qRenderDetails(){
  qPatch($('#qd-head'), qDetailsHeadHTML(), 'd-head');
  qPatch($('#qd-now'), qNowHTML(), 'd-now');
  qPatch($('#qd-feed'), qFeedHTML(), 'd-feed');
  qPatch($('#qd-table'), qTableHTML(), 'd-table');
  qPatch($('#qd-places'), qPlacesHTML(), 'd-places');
  qPatch($('#qd-totals'), qTotalsHTML(), 'd-totals');
  document.title = 'Details · Queue · ' + qProject(QDOC);
}

// ---- a task
function qChosenRun(t){
  const runs = t.runs || [];
  if (qRoute.run && runs.some(r => r.run === qRoute.run)) return qRoute.run;
  if (RUN && runs.some(r => r.run === RUN)) return RUN;   // a refresh keeps the run on show
  const pick = runs.find(r => r.live) || [...runs].reverse().find(r => r.stage === 'run') || runs[runs.length - 1];
  return pick ? pick.run : '';
}
function qTaskHeadHTML(t){
  const last = (t.events || []).filter(e => e.state).slice(-1)[0] || t.last_event || {};
  return `<div class="qthd"><div><div class="qidl">${qEsc(t.id)} · revision ${qEsc(t.revision)}${t.type ? ' · ' + qEsc(t.type) : ''}</div><h1 tabindex="-1" id="qh1">${qEsc(t.title || t.id)}</h1></div>
    <div class="qbig">${qMark(qMarkKind(t), qMarkLabel(t))}<span class="qw-${slug(qWordKind(t))}">${qEsc(qStateWord(t))}</span><span class="dim" style="font-size:14px;font-weight:400">for ${qInState(t)}</span></div></div>
    <div class="qinfo"><span class="dim">Since ${qEsc(qWhen(t.since))}:</span> ${qCode(last.why || '')}</div>`;
}
function qTaskCardsHTML(t){
  const L = t.limit, cost = costOfRuns(t.runs), lr = limitReading(L, t.runs, t.stop);
  const split = cost ? /^(.*?) \((.*)\)$/.exec(cost) : null, costValue = split ? split[1] : cost, costNote = split ? split[2] : '';
  const meter = lr && lr.bar != null ? `<div class="qmeter${lr.level ? ' qm-' + lr.level : ''}" role="img" aria-label="${qEsc(lr.value)}"><i style="width:${lr.bar}%"></i></div>` : '';
  const answered = (t.runs || []).map(r => r.waited_seconds), waited = answered.reduce((a, b) => a + (b || 0), 0);
  const none = (t.runs || []).some(r => r.stage === 'run') ? 'the limit of its run is not known' : 'no task run yet';
  return `<div class="qcards">
    <div class="qstat qwide"><div class="qk">${L ? `time of its last task run, ${qEsc(L.run)}` : 'time'}</div>
      <div class="qvv${lr && lr.level === 'bad' && !meter ? ' bad' : ''}">${lr ? qEsc(lr.value) : `<span class="faint">${none}</span>`}</div>${meter}
      ${lr && lr.small ? `<div class="qdd${lr.level === 'bad' ? ' bad' : ''}">${qEsc(lr.small)}</div>` : ''}
      ${answered.some(x => x != null) && waited >= 1 ? `<div class="qdd">its runs also waited ${secondsText(waited)} for answers, which no limit counts</div>` : ''}</div>
    <div class="qstat"><div class="qk">cost of its runs</div><div class="qvv">${cost == null ? '<span class="faint">no run yet</span>' : qEsc(costValue)}</div>${costNote ? `<div class="qdd">${qEsc(costNote)}</div>` : ''}
      ${lr && lr.cost ? `<div class="qdd${lr.costLevel ? ' ' + lr.costLevel : ''}">${qEsc(lr.cost)}</div>` : ''}</div>
    <div class="qstat"><div class="qk">slot</div><div class="qvv">${t.slot != null ? 'slot ' + qEsc(t.slot) : '<span class="faint">no slot</span>'}</div>
      <div class="qdd">${t.attempt != null ? 'attempt ' + qEsc(t.attempt) : 'no attempt yet'}</div>
      ${t.result_branch ? `<div class="qdd">result ${qEsc(t.result_branch)}${t.result_commit ? ' at ' + qEsc(String(t.result_commit).slice(0, 10)) : ''}</div>` : ''}
      ${qVerifiedBy(t) ? `<div class="qdd">${qEsc(qVerifiedBy(t))}</div>` : ''}
      ${qAcceptedMissed(t) ? `<div class="qdd">${qEsc(qAcceptedMissed(t))}</div>` : ''}</div>
    <div class="qstat qwide"><div class="qk">write scope</div><div class="qdd mono" style="color:var(--text)">${(t.write_scope || []).map(qEsc).join(', ') || 'nothing'}</div>
      ${qWidened(t).map(line => `<div class="qdd">${qEsc(line)}</div>`).join('')}
      <div class="qdd">depends on ${(t.depends_on || []).length ? t.depends_on.map(qTaskLink).join(', ') : 'nothing'}</div></div></div>`;
}
function qTaskStagesHTML(t){
  return `<div class="qstages">${Q_STAGES.map(([k, label]) => { const s = (t.stages || {})[k] || {state: 'not_reached'};
    const bits = [s.seconds != null ? 'took ' + secondsText(s.seconds) : '', s.waited_seconds != null && s.waited_seconds >= 1 ? 'waited ' + secondsText(s.waited_seconds) : '',
      s.attempts ? s.attempts + ' tries' : '', k === 'hidden' && s.failed_rounds ? s.failed_rounds + ' failed round' + (s.failed_rounds > 1 ? 's' : '') : ''].filter(Boolean);
    return `<div class="qsb qs-${slug(s.state)}"><div class="qh"><span class="qst qst-${slug(s.state)}" aria-hidden="true">${Q_STAGE_GLYPH[s.state] || ''}</span>${qEsc(label)}</div>
      <div class="qvv${s.state === 'not_reached' ? ' faint' : ''}">${qEsc(qStageWord(s.state))}</div><div class="qdd">${qEsc(bits.join(' · ')) || '&nbsp;'}</div></div>`; }).join('')}</div>`;
}
function qTaskWaitsHTML(t){
  let h = '';
  if (t.seal_base) h += `<p class="dim">sealed on ${qEsc(String(t.seal_base).slice(0, 10))}</p>`;
  if (t.stop && t.stop.length) h += `<h2>Why it stopped</h2><div class="qstop">${t.stop.map(s => `<p>${qCode(s)}</p>`).join('')}</div>`;
  const reasons = t.waits_for || [], first = reasons.slice(0, 3), rest = reasons.slice(3);
  const behind = qChains().behind[t.id] || [];
  if (reasons.length || (t.blocks || []).length || behind.length) {
    h += `<h2>What it waits for, and what waits for it</h2><div class="qwaits">`;
    h += first.map(r => `<p class="qinfo qwarn">${qCode(r)}</p>`).join('');
    if (rest.length) h += `<details class="qmore" style="padding:0" data-fk="w:more"><summary>Show all ${reasons.length} reasons</summary>${rest.map(r => `<p class="qinfo qwarn">${qCode(r)}</p>`).join('')}</details>`;
    if (!reasons.length) h += `<p class="dim">It waits for nothing.</p>`;
    if (behind.length) h += `<details class="qmore qbehind" data-fk="w:behind"><summary><b>${behind.length} task${behind.length > 1 ? 's wait' : ' waits'} behind this one</b></summary><p>${behind.map(qTaskLink).join(', ')}</p></details>`;
    h += `</div>`;
  }
  return h;
}
// a run's word: live only when the document says so; with no verdict and no engine alive it is "not live, no verdict"
function qRunWord(r){ return r.live ? 'live' : r.verdict ? r.verdict.replace(/_/g, ' ') : 'not live, no verdict'; }
function qRunGlyph(r){ return r.live ? ['qw-live', '● '] : r.verdict === 'verified' ? ['ok', '✓ '] : r.verdict ? ['bad', '✗ '] : ['warn', '‖ ']; }
function qTabsHTML(t, chosen){
  const runs = t.runs || [], up = upcomingStages(t);
  if (!runs.length && !up.length) return `<h2>Runs</h2><div class="qquiet">It has no run.</div>`;
  const tabs = runs.map(r => {
    const sel = r.run === chosen, word = qRunWord(r), asking = r.live && (r.open_requests > 0 || (r.nodes || []).some(n => /^waiting for /.test(n.state)));
    const label = r.stage + (r.stage === 'run' && (r.attempt > 1 || runs.filter(x => x.stage === 'run').length > 1) ? ', attempt ' + r.attempt : '');
    const [cls, glyph] = qRunGlyph(r);
    return `<button type="button" role="tab" class="qtab" id="qtab-${slug(r.run)}" aria-selected="${sel}" tabindex="${sel ? 0 : -1}" data-run="${qEsc(r.run)}" data-fk="tab:${qEsc(r.run)}">${qEsc(label)}<span class="qvd ${cls}">${glyph}${qEsc(word)}${asking ? ', waits for an answer' : ''}</span><span class="qrn">${qEsc(r.run)}</span></button>`;
  }).join('') + up.map(k => `<button type="button" role="tab" class="qtab" aria-selected="false" disabled tabindex="-1">${qEsc(k)}<span class="qvd">not yet</span><span class="qrn">no run yet</span></button>`).join('');
  return `<h2>Runs · ${runs.length}</h2><div class="qtabs"><div role="tablist" aria-label="${qEsc('Runs of ' + t.id)}">${tabs}</div></div>` +
    (runs.length ? '' : `<div class="qquiet" style="margin-top:10px">No run yet. Nothing runs for it until what it waits for is done.</div>`);
}
function qHistRow(e){
  const kind = e.state || 'note', last = e.open ? `for ${secondsText(e.seconds)} now` : e.seconds != null ? secondsText(e.seconds) : '';
  return `<li><span class="qt">${qEsc(qWhen(e.at))}</span>${qMark(kind, kind)}<span class="qw-${slug(kind)}">${qEsc(e.state || 'note')}</span><span class="qwy">${qCode(e.why || '')}</span><span class="qlast">${qEsc(last)}${e.who ? ' · ' + qEsc(e.who) : ''}</span></li>`;
}
function qHistHTML(t){
  const ev = t.events || [], hidden = ev.filter(e => !eventShown(e)).length;
  // newest last: the order of the events; the dispatcher's notes are folded behind "show all"
  return `<h2>History · ${ev.length} events, newest last</h2>` +
    (hidden ? `<details class="qmore" style="padding:0 0 8px" data-fk="h:all"><summary>Show all ${ev.length}, with the dispatcher's ${hidden} notes</summary><ol class="qhist">${ev.map(qHistRow).join('')}</ol></details>` : '') +
    `<ol class="qhist" data-short>${ev.filter(eventShown).map(qHistRow).join('')}</ol>`;
}
const Q_TASK = `<div id="qt-head"></div><div id="qt-asks"></div><h2>Time and cost</h2><div id="qt-cards"></div><h2>Stages</h2><div id="qt-stages"></div>
  <div id="qt-waits"></div><div id="qt-tabs"></div>`;
function qRenderTask(t, chosen){
  qPatch($('#qt-head'), qTaskHeadHTML(t), 't-head');
  const asks = qAsksOf(t);
  qPatch($('#qt-asks'), asks.length ? `<h2>Open questions (${asks.length})</h2><div class="qasks">${asks.map(qAskHTML).join('')}</div>` : '', 't-asks');
  qPatch($('#qt-cards'), qTaskCardsHTML(t), 't-cards');
  qPatch($('#qt-stages'), qTaskStagesHTML(t), 't-stages');
  qPatch($('#qt-waits'), qTaskWaitsHTML(t), 't-waits');
  qPatch($('#qt-tabs'), qTabsHTML(t, chosen), 't-tabs');
  qPatch($('#qbottom'), qHistHTML(t), 't-hist');
  const hist = $('#qbottom details[data-fk="h:all"]'), short = $('#qbottom ol[data-short]');
  if (hist && short) short.hidden = hist.open;
  const rv = $('#runview'), tab = chosen && document.getElementById('qtab-' + slug(chosen));
  if (tab) { rv.setAttribute('role', 'tabpanel'); rv.setAttribute('aria-labelledby', tab.id); } else { rv.removeAttribute('role'); rv.removeAttribute('aria-labelledby'); }
  if (!data) document.title = t.id + ' · Queue · ' + qProject(QDOC);
}
function qPlainHeadHTML(name){
  const p = (QDOC.plain_runs || []).find(x => x.name === name);
  return `<div class="qidl">a run of no task</div>` + (p ? `<div class="qfacts"><span>${qEsc(p.live ? 'live' : (p.state || p.verdict || 'ended'))}</span>${p.started ? `<span>started ${qEsc(qWhen(p.started))}</span>` : ''}</div>` : '');
}

// ---- a run whose folder is gone: its facts from the document
function qRunFactsHTML(r){
  return `<div class="qfactsl"><span><b>${qEsc(r.stage)}</b> run, attempt ${qEsc(r.attempt)}</span><span>${qEsc(qRunWord(r))}</span>
    <span>started ${qEsc(qWhen(r.started))}${r.ended ? ', ended ' + qEsc(qWhen(r.ended)) : ''}</span>
    <span>wall <b>${secondsText(r.wall_seconds)}</b> = working <b>${secondsText(r.working_seconds)}</b> + waited for answers <b>${secondsText(r.waited_seconds)}</b></span>
    <span>slot ${r.slot != null ? qEsc(r.slot) : 'not known'}</span><span>cost <b>${qEsc(r.cost_text || 'not known')}</b></span>
    ${r.hidden_seen != null ? `<span class="mono">hidden_seen <b>${qEsc(r.hidden_seen)}</b></span>` : ''}${r.tests_compile_base != null ? `<span class="mono">tests_compile_base <b>${qEsc(r.tests_compile_base)}</b></span>` : ''}</div>
    ${(r.nodes || []).length ? `<table class="qnodes"><thead><tr><th>node</th><th>kind</th><th>role</th><th>state</th></tr></thead><tbody>${r.nodes.map(n => `<tr><td class="mono">${qEsc(n.id)}</td><td>${qEsc(n.kind)}</td><td>${qEsc(n.role || '')}</td><td class="${n.state === 'accepted' ? 'ok' : n.state === 'failed' ? 'bad' : 'dim'}">${qEsc(n.state)}</td></tr>`).join('')}</tbody></table>` : ''}`;
}
function showGone(name, on){
  $('#rv').hidden = on;
  const g = $('#rvgone');
  g.hidden = !on;
  if (!on) { if (g.innerHTML) g.innerHTML = ''; return; }
  const t = qTaskOfRun(name), r = t && t.runs.find(x => x.run === name);
  const html = `<h2>${qEsc(name)}</h2><div class="msg" style="padding:14px 16px">This run's folder was removed, so its graph, workers and requests cannot be shown.${r ? ' The facts below are from the queue’s record of runs.' : ''}</div>` + (r ? qRunFactsHTML(r) : '');
  if (g.innerHTML !== html) g.innerHTML = html;
}

// ---- which run the run view shows
function setRun(name, node){
  name = name || '';
  if (name === RUN) { if (node !== undefined && (node || null) !== openNode && data && data.readable) openIt(node || null); return; }
  RUN = name; data = null; wdata = null; openNode = node || null; openWorker = {}; window.__scrolled = false;
  for (const k of Object.keys(lastHTML)) delete lastHTML[k];
  $('#title').textContent = name || 'Run'; $('#sub').textContent = name ? 'reading the run...' : '';
  for (const s of ['#state', '#human', '#cards', '#rulings', '#cols', '#timeline', '#gradewrap', '#phead', '#pbody']) $(s).innerHTML = '';
  $('#edges').innerHTML = ''; $('#note').textContent = '';
  document.body.classList.remove('open');
  showGone(name, false);
  if (name) scheduleTick(0);
}
function qNodeAddress(id){
  const r = Object.assign({}, qRoute, {node: id || null});
  if (r.view === 'task' && !r.run && id) r.run = RUN;
  if (r.view === 'overview' || r.view === 'details') r.node = null;
  return location.pathname + routeHash(r);
}

// ---- drawing the whole queue view
function qRender(){
  if (!QDOC || !qOn) return;
  qPatch($('#qrhead'), qRailHeadHTML(), 'rhead');
  qRailPatch();
  const n = (QDOC.asks || []).length;
  qPatch($('#qbarasks'), n ? `<a class="qbaraskl" href="#/" data-fk="b:asks" data-asks>${qMark('asks', 'open asks')}${n} ask${n > 1 ? 's' : ''}</a>` : '', 'barasks');
  $('#qmenulabel').textContent = `Tasks · ${(QDOC.tasks || []).length}`;
  const r = qRoute, t = r.view === 'task' ? qTask(r.task) : null;
  $('#qwhere').textContent = r.view === 'task' ? r.task : r.view === 'run' ? r.run : r.view === 'details' ? 'Details' : 'Overview';
  const key = r.view === 'task' ? (t ? 'task:' + r.task : 'notask:' + r.task) : r.view === 'run' ? 'run:' + r.run : r.view === 'details' ? 'details' : 'overview';
  if (key !== qViewKey) {
    qViewKey = key;
    for (const k of Object.keys(qCache)) if (!['rhead', 'rlist', 'strip', 'barasks'].includes(k)) delete qCache[k];
    $('#qtop').innerHTML = key === 'overview' ? Q_OVERVIEW : key === 'details' ? Q_DETAILS : t ? Q_TASK : '';
    $('#qbottom').innerHTML = '';
  }
  if (r.view === 'overview') { $('#runview').hidden = true; setRun(''); qRenderOverview(); return; }
  if (r.view === 'details') { $('#runview').hidden = true; setRun(''); qRenderDetails(); return; }
  if (r.view === 'task') {
    if (!t) { qPatch($('#qtop'), `<h1 tabindex="-1" id="qh1">No task ${qEsc(r.task)}</h1><div class="qquiet" style="margin-top:12px">This queue has no task named so. <a href="#/">The overview</a> lists every task.</div>`, 'notask'); $('#runview').hidden = true; setRun(''); return; }
    const chosen = qChosenRun(t);
    $('#runview').hidden = !chosen;
    setRun(chosen, chosen === RUN ? undefined : r.node);
    qRenderTask(t, chosen);
    return;
  }
  qPatch($('#qtop'), qPlainHeadHTML(r.run), 'plain');
  $('#runview').hidden = false;
  setRun(r.run, r.run === RUN ? undefined : r.node);
}
// a new address: the run of a task opens inside its task; the focus goes to the new heading unless a tab was chosen
function qApplyRoute(focus){
  let r = parseRoute(location.hash);
  if (r.view === null) r = {view: 'overview', task: null, run: null, node: null};
  if (r.view === 'run' && r.run && QDOC) { const t = qTaskOfRun(r.run); if (t) { r = {view: 'task', task: t.id, run: r.run, node: r.node}; history.replaceState(null, '', location.pathname + routeHash(r)); } }
  const before = qRoute;
  qRoute = r;
  if (before.view !== r.view || before.task !== r.task || before.run !== r.run) { if (r.node) openNode = r.node; }
  qRender();
  if (qNarrow.matches) qDrawerClose(false);
  else qRailShowCur();
  if (focus && !qKeepFocus) { const h = $('#qh1') || $('#title'); if (h) { if (!h.hasAttribute('tabindex')) h.setAttribute('tabindex', '-1'); h.focus({preventScroll: true}); } window.scrollTo(0, 0); }
  qKeepFocus = false;
}
function qTurnOn(){
  if (qOn) return;
  qOn = true;
  document.body.classList.add('q');
  qDrawerApply();
}
function qTurnOff(){
  if (!qOn) return;
  qOn = false; qViewKey = null;
  document.body.classList.remove('q');
  qDrawerClose(false); qDrawerApply();
  $('#qtop').innerHTML = ''; $('#qbottom').innerHTML = ''; $('#runview').hidden = false;
  $('#runview').removeAttribute('role'); $('#runview').removeAttribute('aria-labelledby');
  for (const k of Object.keys(qCache)) delete qCache[k];
  scheduleTick(0);
}
function qStale(message){
  const el = $('#qstale');
  document.body.classList.toggle('qold', !!message && !!QDOC);
  const text = message ? `${message}. ${QDOC ? 'What you see is from ' + qWhen(QDOC.as_of) + ' and may be old.' : ''}` : '';
  if (el.textContent !== text) el.textContent = text;
}
async function qTick(){
  clearTimeout(qTimer);
  if (document.hidden) return;   // not while the tab is hidden; once more when it shows
  try {
    let r;
    try { r = await fetch('/api/queue', {cache: 'no-store'}); } catch (e) { throw new Error('The page server does not answer'); }
    const j = await r.json().catch(() => ({error: 'its answer is not JSON'}));
    if (!r.ok || j.error) throw new Error('The queue could not be read: ' + String(j.error || 'HTTP ' + r.status).replace(/[.\s]+$/, ''));
    if (j.queue === null) { qStale(null); QDOC = null; qTurnOff(); }
    else {
      const first = !QDOC;
      QDOC = j; qLastOk = Date.now(); qStale(null); qTurnOn();
      if (first) qFirstRoute(); else qRender();
    }
  } catch (e) { qStale(e.message || String(e)); }
  qTimer = setTimeout(qTick, 5000);
}
// the first document: the address decides; else a named run (an old address /?run=<name>, or `view <run>`); else the overview
function qFirstRoute(){
  let r = parseRoute(location.hash);
  if (r.view === null) {
    const named = START.named && RUN;
    r = named ? {view: 'run', task: null, run: RUN, node: r.node} : {view: 'overview', task: null, run: null, node: null};
    history.replaceState(null, '', '/' + routeHash(r));
  }
  qApplyRoute(false);
}

// ---- the drawer of the narrow screen (a popover that is also the rail: role dialog only while it is a drawer)
function qDrawerOpenNow(){ const rail = $('#qrail'); return rail.hasAttribute('popover') && rail.matches(':popover-open'); }
function qDrawerApply(){
  const rail = $('#qrail');
  if (qOn && qNarrow.matches) { rail.setAttribute('popover', 'manual'); rail.setAttribute('role', 'dialog'); rail.setAttribute('aria-label', 'Tasks and runs of the queue'); }
  else { if (qDrawerOpenNow()) qDrawerClose(false); rail.removeAttribute('popover'); rail.removeAttribute('role'); rail.removeAttribute('aria-modal'); rail.setAttribute('aria-label', 'Queue and runs'); }
}
function qDrawerOpen(){
  const rail = $('#qrail');
  if (!rail.hasAttribute('popover')) return;
  rail.showPopover(); rail.setAttribute('aria-modal', 'true');
  document.querySelector('main').inert = true; $('#qbar').inert = true;
  $('#qmenu').setAttribute('aria-expanded', 'true');
  const cur = rail.querySelector('.qrbody [aria-current="page"]') || $('#qclose'); cur.focus();
}
function qDrawerClose(back){
  if (!qDrawerOpenNow()) return;
  $('#qrail').hidePopover(); $('#qrail').removeAttribute('aria-modal');
  document.querySelector('main').inert = false; $('#qbar').inert = false;
  $('#qmenu').setAttribute('aria-expanded', 'false');
  if (back) $('#qmenu').focus();
}

// ---- events
function qStart(){
  if (START.queue) { qTurnOn(); $('#runview').hidden = !RUN; }
  qNarrow.addEventListener('change', qDrawerApply);
  $('#qmenu').addEventListener('click', qDrawerOpen);
  $('#qclose').addEventListener('click', () => qDrawerClose(true));
  $('#qfilter').addEventListener('input', qApplyFilter);
  addEventListener('hashchange', () => { if (qOn) qApplyRoute(true); });
  document.addEventListener('keydown', e => {
    if (e.key === 'Escape' && qDrawerOpenNow()) { e.stopImmediatePropagation(); qDrawerClose(true); }
  }, true);
  document.addEventListener('click', async e => {
    const t = e.target;
    const asks = t.closest && t.closest('[data-asks]');
    if (asks) { e.preventDefault(); qDrawerClose(false); if (qRoute.view !== 'overview') location.hash = '#/'; setTimeout(() => { const h = $('#qo-asks-h'); if (h) { h.scrollIntoView(); h.focus({preventScroll: true}); } }, 0); return; }
    const fold = t.closest && t.closest('button[data-g]');
    if (fold) { qFoldClick(fold); return; }
    const copy = t.closest && t.closest('button.qcopy');
    if (copy) { const ok = await writeClip(copy.dataset.cmd); qCopied[copy.dataset.cmd] = ok ? Date.now() + 1500 : 0;
      copy.textContent = ok ? 'Copied' : 'Select it'; copy.classList.toggle('qdone', ok); $('#copylive').textContent = ok ? 'Copied the command' : 'Could not copy; select the command';
      setTimeout(() => { delete qCopied[copy.dataset.cmd]; copy.textContent = 'Copy'; copy.classList.remove('qdone'); }, 1500); return; }
    const tab = t.closest && t.closest('.qtab[data-run]');
    if (tab) { if (tab.getAttribute('aria-selected') !== 'true') { qKeepFocus = true; location.hash = routeHash({view: 'task', task: qRoute.task, run: tab.dataset.run}); } return; }
    const link = t.closest && t.closest('#qrail a');
    if (link && qNarrow.matches) qDrawerClose(false);
  });
  document.addEventListener('toggle', e => {
    const d = e.target;
    if (d && d.matches && d.matches('#qbottom details[data-fk="h:all"]')) { const s = $('#qbottom ol[data-short]'); if (s) s.hidden = d.open; }
  }, true);
  document.addEventListener('keydown', e => {   // the run tabs: arrows move the focus, Enter or Space chooses (it changes the address)
    const tab = e.target.closest && e.target.closest('.qtab[data-run]');
    if (!tab) return;
    const tabs = [...tab.parentElement.querySelectorAll('.qtab[data-run]')], i = tabs.indexOf(tab);
    const k = {ArrowRight: i + 1, ArrowLeft: i - 1, Home: 0, End: tabs.length - 1}[e.key];
    if (k == null) return;
    e.preventDefault();
    const next = tabs[(k + tabs.length) % tabs.length];
    tabs.forEach(x => x.tabIndex = x === next ? 0 : -1);
    next.focus(); next.scrollIntoView({block: 'nearest', inline: 'nearest'});
  });
  document.addEventListener('visibilitychange', () => { if (!document.hidden) { qTick(); scheduleTick(0); } });
  qTick();
}
const m = location.hash.match(/^#node=([^&]+)/); if (m) openNode = decodeURIComponent(m[1]);
qStart();
tick();
</script></body></html>
'''

if __name__ == '__main__':
    main()
