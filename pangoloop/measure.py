"""Measured requirements and the guard on the diff (December 6, 2026).

    pangoloop task measure    <task file> <item number> [--out <file>]
    pangoloop task diff-guard <task file> --base <commit>

`measure` runs the command of one `[measured]` item of a card in the current folder (the run's tree), with the environment
variables `PANGOLOOP_SEED_BASE` (a fresh whole number below 2**31, drawn at each call) and `PANGOLOOP_N` (the item's `n`), under the
card's `measure_minutes`. The LAST non-empty line the command prints on its standard output must be `VALUE <number>`. The number is
compared with the item's band; one line says where it lies and a JSON record is written. Exit 0 inside the band, 1 outside it or on
any fault (a timeout, a last line that is not a VALUE line, a command that failed without printing one).

`diff-guard` looks at the change of the working tree against a base commit (committed and uncommitted, deleted files included) and
faults a path that matches the card's `measure_paths`, and an existing test (on the base, matching `[tasks] test_paths`) that is
deleted, lost assertions or gained a skip, unless it matches the card's `tests_may_change`. Exit 0 with no fault, else 1.
"""
import json
import os
import re
import secrets
import signal
import subprocess
import sys
import time

from pangoloop import config, containers, tasks

VALUE_LINE = re.compile(r'^VALUE[ \t]+([-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?)[ \t]*$')

# What counts as an assertion and as a skip, per file type: simple patterns, applied to the whole text of the file.
PATTERNS = {
    'rust': (r'\bassert(?:_eq|_ne)?!', r'#\[ignore\b'),
    'js': (r'\bexpect\(|\bassert\b', r'\.skip\(|\bxit\(|\bxdescribe\(|\btest\.todo\b'),
    'python': (r'\bassert\b|\bself\.assert', r'@unittest\.skip|\bpytest\.mark\.skip'),
}
KIND_OF = {'.rs': 'rust', '.js': 'js', '.mjs': 'js', '.cjs': 'js', '.jsx': 'js', '.ts': 'js', '.tsx': 'js', '.mts': 'js', '.py': 'python'}


def number_text(value: float) -> str:
    return repr(round(value, 6))


def band_text(band) -> str:
    return f'{band[0]:g}..{band[1]:g}'


def run_command(command: str, env: dict, minutes: int, cwd: str | None = None) -> tuple[int | None, str, str, float]:
    """(exit code or None after the time limit, standard output, standard error, seconds). The whole process group is stopped at the limit."""
    began = time.time()
    process = subprocess.Popen(command, shell=True, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                               start_new_session=True)
    try:
        out, err = process.communicate(timeout=minutes * 60)
        return process.returncode, out or '', err or '', time.time() - began
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except OSError:
            process.kill()
        out, err = process.communicate()
        return None, out or '', err or '', time.time() - began


def last_line(text: str) -> str:
    lines = [line for line in text.splitlines() if line.strip()]
    return lines[-1].strip() if lines else ''


def measure(task_path: str, number: int, out: str | None = None, environ: dict | None = None) -> tuple[int, list[str]]:
    """(exit status, lines to print). Writes the record."""
    environ = os.environ if environ is None else environ
    try:
        with open(task_path) as handle:
            task = tasks.parse(handle.read(), task_path)
    except OSError as error:
        return 1, [f'cannot read {error.filename}: {error.strerror}']
    except tasks.TaskError as error:
        return 1, error.faults
    item = next((found for found in task.criteria if found.number == number), None)
    if item is None:
        return 1, [f'{task_path} has no requirement {number}; it has {len(task.criteria)}']
    if item.kind != 'measured':
        return 1, [f'requirement {number} is not a `[measured]` one, so there is nothing to measure']
    seed_base = secrets.randbelow(2 ** 31)
    env = dict(environ, PANGOLOOP_SEED_BASE=str(seed_base), PANGOLOOP_N=str(item.n))
    try:
        cfg = config.load(environ, check_engine=False)
    except SystemExit as stop:
        return 1, [str(stop.code)]
    boxed = containers.maybe_run(cfg, 'measure', item.command, os.getcwd(), env, task.measure_minutes * 60, environ.get('PANGOLOOP_RUN') or 'measure')
    if boxed is None:
        code, stdout, stderr, seconds = run_command(item.command, env, task.measure_minutes)
        box = None
    else:   # `[container] applies` has `measure`: the command ran in the project's container (pangoloop/containers.py), its output is one stream
        code, stdout, seconds, box = boxed
        stderr = ''
        code = None if code == containers.TIMEOUT_EXIT else code
    seconds = round(seconds)
    shown = re.sub(r'^\[\w+\][ \t]*', '', item.text.split('\n')[0])
    record = {'item': number, 'text': shown, 'value': None, 'n': item.n, 'seed_base': seed_base, 'band': list(item.band), 'seconds': seconds,
              'inside': None, 'outside_by': None, 'command': item.command, 'exit': code}
    if box is not None:
        record['container'] = box
    lines: list[str] = []
    value = None
    found = VALUE_LINE.match(last_line(stdout)) if code is not None else None
    if found:
        value = float(found.group(1))
        if value != value or value in (float('inf'), float('-inf')):
            value = None
    where = f'n {item.n}, seed base {seed_base}'
    if code is None:
        lines.append(f'requirement {number}: the command did not end in {task.measure_minutes} minutes (measure_minutes) and was stopped ({where})')
    elif value is None:
        came = last_line(stdout)
        tail = last_line(stderr)
        what = f'its last line of output is {came[:200]!r}' if came else 'it printed nothing on its standard output'
        lines.append(f'requirement {number}: the last non-empty line of the output must be `VALUE <number>`, but {what} '
                     f'(the command exited {code}; {where})' + (f'; the last line it wrote to its error output: {tail[:200]!r}' if code and tail else ''))
    else:
        low, high = item.band
        record['value'] = value
        record['inside'] = low <= value <= high
        if record['inside']:
            lines.append(f'requirement {number}: {number_text(value)} in {band_text(item.band)} ({where}, {seconds} s)')
        else:
            by = low - value if value < low else value - high
            record['outside_by'] = round(by, 6)
            lines.append(f'requirement {number}: {number_text(value)} outside {band_text(item.band)} by {number_text(by)} ({where}, {seconds} s)')
    target = out or os.path.join(environ.get('PANGOLOOP_RUN_DIR') or os.getcwd(), f'measured-{number}.json')
    try:
        with open(target, 'w') as handle:
            json.dump(record, handle, indent=1)
    except OSError as error:
        lines.append(f'the record {target} could not be written: {error.strerror}')
        return 1, lines
    return (0 if record['inside'] else 1), lines


# ---------------------------------------------------------------- the diff guard

def git_out(cwd: str, *args: str) -> tuple[int, bytes]:
    done = subprocess.run(['git', '-c', 'core.quotepath=off', *args], cwd=cwd, capture_output=True)
    return done.returncode, done.stdout


def changes(cwd: str, base: str) -> tuple[dict, str | None]:
    """({path: status letter} of the working tree against `base`, with untracked files as `A`; None or the sentence of a git failure)."""
    code, out = git_out(cwd, 'diff', '--name-status', '--no-renames', '-z', base)
    if code:
        return {}, f'git could not compare the working tree with {base!r}'
    found: dict = {}
    parts = out.decode(errors='replace').split('\0')
    for index in range(0, len(parts) - 1, 2):
        found[parts[index + 1]] = parts[index][:1]
    code, out = git_out(cwd, 'ls-files', '--others', '--exclude-standard', '-z')
    for path in out.decode(errors='replace').split('\0') if not code else []:
        if path and path not in found:
            found[path] = 'A'
    return found, None


def counts(path: str, text: str) -> tuple[int, int] | None:
    """(assertions, skips) in the text of a test file, or None for a type of file that is not counted."""
    kind = KIND_OF.get(os.path.splitext(path)[1].lower())
    if not kind:
        return None
    asserting, skipping = PATTERNS[kind]
    return len(re.findall(asserting, text)), len(re.findall(skipping, text))


def guard(cwd: str, base: str, measure_paths: list, tests_may_change: list, test_paths: list) -> list[str]:
    """The faults of the change of the tree at `cwd` against `base`."""
    from pangoloop.plan import Scope
    found, problem = changes(cwd, base)
    if problem:
        return [problem]
    faults: list[str] = []
    forbidden, tests, allowed = Scope(measure_paths), Scope(test_paths), Scope(tests_may_change)
    for path in sorted(found):
        status = found[path]
        if forbidden and forbidden.allows(path):
            faults.append(f'{path} ({"added" if status == "A" else "deleted" if status == "D" else "changed"}) is in `measure_paths`, '
                          'which the result may not touch; restore it to its state on the base')
    for path in sorted(found):
        status = found[path]
        if status == 'A' or not (tests and tests.allows(path)) or (allowed and allowed.allows(path)):
            continue
        code, before = git_out(cwd, 'show', f'{base}:{path}')
        if code:   # not on the base: a new file, free
            continue
        if status == 'D':
            faults.append(f'{path}: an existing test is deleted; restore it, or the card must list it in `tests_may_change`')
            continue
        try:
            with open(os.path.join(cwd, path), errors='replace') as handle:
                now = handle.read()
        except OSError:
            faults.append(f'{path}: an existing test cannot be read; restore it')
            continue
        was, is_now = counts(path, before.decode(errors='replace')), counts(path, now)
        if was is None or is_now is None:
            continue
        if is_now[0] < was[0]:
            faults.append(f'{path}: an existing test lost assertions ({was[0]} on the base, {is_now[0]} now); restore them, or the card must '
                          'list it in `tests_may_change`')
        if is_now[1] > was[1]:
            faults.append(f'{path}: an existing test gained a skip ({was[1]} on the base, {is_now[1]} now); remove the skip, or the card must '
                          'list it in `tests_may_change`')
    return faults


def test_paths_of(cwd: str) -> list:
    """`[tasks] test_paths` of the project (from PANGOLOOP_REPO or PANGOLOOP_PROJECT, else the project the folder lies in)."""
    from pangoloop import project
    root = os.environ.get('PANGOLOOP_REPO') or os.environ.get('PANGOLOOP_PROJECT') or project.find(cwd)
    value = project.read_table(root, 'tasks').get('test_paths') if root else None
    return [item for item in value if isinstance(item, str)] if isinstance(value, list) else []


def diff_guard(task_path: str, base: str, cwd: str | None = None) -> tuple[int, list[str]]:
    cwd = cwd or os.getcwd()
    try:
        with open(task_path) as handle:
            task = tasks.parse(handle.read(), task_path)
    except OSError as error:
        return 1, [f'cannot read {error.filename}: {error.strerror}']
    except tasks.TaskError as error:
        return 1, error.faults
    faults = guard(cwd, base, task.measure_paths, task.tests_may_change, test_paths_of(cwd))
    if faults:
        return 1, ['diff guard: ' + str(len(faults)) + (' fault' if len(faults) == 1 else ' faults')] + faults
    return 0, ['diff guard: nothing touches a measuring path, no existing test lost anything']


def main(argv: list[str]) -> int:
    """`pangoloop task measure ...` and `pangoloop task diff-guard ...`: argv[0] is the word."""
    import argparse
    parser = argparse.ArgumentParser(prog=f'pangoloop task {argv[0]}', add_help=False)
    parser.add_argument('file')
    if argv[0] == 'measure':
        parser.add_argument('item', type=int)
        parser.add_argument('--out')
    else:
        parser.add_argument('--base', required=True)
    try:
        args = parser.parse_args(argv[1:])
    except SystemExit:
        print('usage: pangoloop task measure <task file> <item number> [--out <file>]\n'
              '       pangoloop task diff-guard <task file> --base <commit>', file=sys.stderr)
        return 2
    code, lines = measure(args.file, args.item, args.out) if argv[0] == 'measure' else diff_guard(args.file, args.base)
    for line in lines:
        print(line)
    return code


# ---------------------------------------------------------------- what the plan of a card gets

def _block(lines: list[str], node: str) -> tuple[int, int] | None:
    """(first, end) line indexes of the block `### <node>` among the lines of a plan, or None."""
    start = next((i for i, line in enumerate(lines) if line.strip() == f'### {node}'), None)
    if start is None:
        return None
    end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith('### ') or lines[i].startswith('## ')), len(lines))
    return start, end


def _add_to_task(lines: list[str], node: str, sentences: list[str]) -> None:
    """Continuation lines of the node's TASK field, put before its DELIVERABLE line (nothing when the node or the line is not there)."""
    found = _block(lines, node)
    if not found or not sentences:
        return
    for index in range(found[0], found[1]):
        if lines[index].startswith('- DELIVERABLE:'):
            lines[index:index] = ['  ' + sentence for sentence in sentences]
            return


def shape_plan(text: str, task, base: str | None, test_paths: list) -> str:
    """The plan of a code task with what its card adds: the diff guard in `checks` and `final`, the node `measured` after `checks`, and
    sentences in the TASK of the nodes that write tests, change the code and review it. A card with no such item and a project with no
    `test_paths` get the plan back unchanged."""
    import shlex
    if task.type != 'code':
        return text
    measured = [item for item in task.criteria if item.kind == 'measured']
    judged = [item for item in task.criteria if item.kind == 'judged']
    observed = [item for item in task.criteria if item.kind in ('interface', 'judged')]   # what the acceptor looks at (pangoloop/acceptor.py)
    guarded = bool(task.measure_paths or test_paths) and bool(base)
    if not (measured or judged or observed or guarded or task.measure_paths or task.tests_may_change):
        return text
    lines = text.split('\n')
    card = shlex.quote(os.path.abspath(task.path)) if task.path else '<task file>'
    if guarded:
        command = f'pangoloop task diff-guard {card} --base {base}'
        found = _block(lines, 'checks')
        for index in range(found[0], found[1]) if found else []:
            if lines[index].startswith('- VERIFY: '):
                lines[index] = f'- VERIFY: `{command}` ' + lines[index][len('- VERIFY: '):]
        found = _block(lines, 'final')
        for index in range(found[0], found[1]) if found else []:
            if lines[index].startswith('- STEPS: '):
                lines[index] = f'- STEPS: run `{command}` ; ' + lines[index][len('- STEPS: '):]
    if measured:
        found = _block(lines, 'checks')
        if found:
            exclusive = next((line for line in lines[found[0]:found[1]] if line.startswith('- exclusive: ')), None)
            verify = ' '.join(f'`pangoloop task measure {card} {item.number}`' for item in measured)
            node = ['### measured', '- label: The measured requirements', '- kind: acceptance'] + ([exclusive] if exclusive else []) + [
                '- depends_on: checks', '- write_scope: nothing', '- fix_rounds: 1',
                '- TASK: the script runs the commands in VERIFY. Each measures one requirement of the card with fresh seeds and prints its number and the band; '
                'a worker that repairs this node sees those lines.',
                '- DELIVERABLE: every measured requirement is inside its band.', '- SCOPE: the whole repository.', f'- VERIFY: {verify}',
                '- STOP WHEN: every command exits 0.', '']
            for other in range(found[1], len(lines)):   # a node that waited for `checks` now waits for `measured`
                if lines[other].startswith('- depends_on: '):
                    names = [name.strip() for name in lines[other][len('- depends_on: '):].split(',')]
                    if 'checks' in names:
                        lines[other] = '- depends_on: ' + ', '.join('measured' if name == 'checks' else name for name in names)
            lines[found[1]:found[1]] = node
    if observed:
        tail = 'measured' if measured else 'checks'
        found = _block(lines, tail)
        if found:
            node = ['### acceptance', '- label: The requirements an independent acceptor observes', '- kind: acceptor', '- category: acceptor',
                f'- depends_on: {tail}', '- write_scope: nothing', f'- card: {os.path.abspath(task.path) if task.path else "<task file>"}',
                '- TASK: the engine runs an acceptor that has not seen the work: it writes a scenario for the `[interface]` requirements of the card, '
                'runs it with `pangoloop task observe`, and gives a verdict on each, with the observations behind it. A requirement it finds not '
                'met goes to a judge, and one the judge puts on the code is repaired once and observed again; a `[judged]` requirement is only '
                'seen and recorded for the owner.',
                '- DELIVERABLE: every `[interface]` requirement is met by observation.', '- SCOPE: the whole repository, read only.',
                '- VERIFY: the verdicts in acceptance.json of the run folder.', '- STOP WHEN: every `[interface]` requirement has a verdict met.', '']
            for other in range(found[1], len(lines)):   # a node that waited for `tail` now waits for `acceptance`
                if lines[other].startswith('- depends_on: '):
                    names = [name.strip() for name in lines[other][len('- depends_on: '):].split(',')]
                    if tail in names:
                        lines[other] = '- depends_on: ' + ', '.join('acceptance' if name == tail else name for name in names)
            lines[found[1]:found[1]] = node
    notes = []
    if measured or judged:
        kinds = ' and '.join(f'a `[{word}]` requirement' for word, items in (('measured', measured), ('judged', judged)) if items)
        notes = [f'Of the criteria in the task statement, {kinds} gets no test: the engine measures a measured requirement (node `measured`), '
                 'and a judged one is for the owner.']
    _add_to_task(lines, 'visible-tests', notes)
    _add_to_task(lines, 'hidden-tests', [note + ' List it among the criteria that get no hidden test, with that reason.' for note in notes])
    review = []
    if measured:
        review.append('The measured requirements are decided by the node `measured`, with numbers the engine measured; do not decide them by reading, '
                      'and do not ask for the numbers.')
    if any(item.kind == 'interface' for item in observed):
        review.append('The `[interface]` requirements are decided by the node `acceptance`, by an independent observation of the running product; '
                      'do not decide them by reading, and do not ask for the observations.')
    if judged:
        review.append('A `[judged]` requirement gets a verdict line marked `for the owner`; it does not change your verdict, and the owner decides it.')
    _add_to_task(lines, 'review', review)
    coder = []
    if task.measure_paths:
        coder.append('Read-only, the result may not touch them (the engine compares the change with the base and refuses it): '
                     + ', '.join(f'`{entry}`' for entry in task.measure_paths) + '.')
    if task.tests_may_change:
        coder.append('Existing tests this task may change or delete: ' + ', '.join(f'`{entry}`' for entry in task.tests_may_change)
                     + ('. Any other existing test must keep its assertions and gain no skip.' if test_paths else '.'))
    elif test_paths and guarded:
        coder.append('No existing test may be deleted, lose an assertion or gain a skip (the engine compares the change with the base).')
    _add_to_task(lines, 'work', coder)
    return '\n'.join(lines)


# ---------------------------------------------------------------- what a run keeps of the measurements

def records_of(folder: str) -> list[dict]:
    """The records `measured-<item>.json` of a run folder, by item number (each the last measurement of that requirement)."""
    found = []
    for name in sorted(os.listdir(folder)) if os.path.isdir(folder) else []:
        match = re.fullmatch(r'measured-(\d+)\.json', name)
        if not match:
            continue
        try:
            with open(os.path.join(folder, name)) as handle:
                record = json.load(handle)
        except (OSError, ValueError):
            continue
        if isinstance(record, dict):
            found.append(record)
    return sorted(found, key=lambda record: record.get('item') or 0)


def record_lines(records: list[dict]) -> list[str]:
    """One line for each measured requirement: its number, n, seed base, band and how far outside it was (the words `measure` prints)."""
    lines = []
    for record in records:
        band = record.get('band') or ['?', '?']
        text = f'{band[0]:g}..{band[1]:g}' if all(isinstance(each, (int, float)) for each in band) else '?..?'
        if record.get('value') is None:
            what = 'no number (the measurement failed)'
        elif record.get('inside'):
            what = f"{number_text(record['value'])} in {text}"
        else:
            what = f"{number_text(record['value'])} outside {text} by {number_text(record.get('outside_by') or 0)}"
        lines.append(f"measured requirement {record.get('item')}: {what} (n {record.get('n')}, seed base {record.get('seed_base')})")
    return lines
