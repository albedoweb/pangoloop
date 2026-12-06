"""A consistency check of instructions before agents get them: reader models look for contradictions in a plan.

An independent reviewer model reads the instructions exactly as an agent will see them and lists contradictions,
sentences with two readings, and rules that cannot be met. With several readers they run in parallel, each through the
runner (pangoloop/runners/), and the answers are gathered in one summary.

    python3 -m pangoloop preflight <file> --reader quick --reader careful --out <folder>

The readers' prompt is the role file `reader.md` (the shipped text, or the project's own in `.pangoloop/roles/`) with the engine's contract
after it; `fault_stats` counts an answer's faults by kind (CONTRADICTION, TWO READINGS, CANNOT BE MET).

A reader is a name you choose in the `[readers]` table of the configuration file (`quick = "model@provider"`), or
`model@provider` written on the command line. No reader name is built in.

Writes into <folder>: <reader>.md (that reader's answer, as the model wrote it), <reader>/ (the raw prompt, event stream
and stderr of its session) and summary.md.

Before any model is called the file itself is checked for what a reader cannot read, and the warnings (never a refusal;
the exit code is the readers') are printed and put at the top of summary.md: a line longer than 1,200 characters (a
reader's file tool cut one of 2,600 and the reader could not finish), a placeholder left unfilled (`{{...}}`, `@@...@@`),
and, when the file has a `## Nodes` section, a field of a node that the plan parser would reject, and a node whose `write_scope`
is not a list of paths (the engine cannot check it; added December 3, 2026). `--strict` turns any
warning into exit code 2 before a reader runs.
"""
import concurrent.futures
import os
import re
import time

from pangoloop import config, example_roles, isolation, paths, project, roles

from pangoloop.plan import parse_nodes, scope_of
from pangoloop.runners import get_runner

LONG_LINE = 1200   # a reader's file tool cuts a line much longer than this
PLACEHOLDER = re.compile(r'\{\{[^{}\n]*\}\}|@@[^@\n]+@@')
ENGINE_PLACEHOLDERS = ('{{REPO}}', '{{BRANCH}}')   # the engine fills these in a plan before any node reads it

NO_READERS = ('pangoloop preflight: no reader is named. Write a [readers] table in the configuration file, one line for each '
              'reader, e.g. `quick = "model@provider"` (see examples/presets/), or give --reader model@provider.')
TOOLSETS = 'file'         # as the shell script: `-t file`
MAX_TURNS = 40            # as the shell script: `--max-turns 40`

# The readers' prompt is a role file like the others (`examples/roles/reader.md`; `pangoloop task templates` lists it). A project's own
# `.pangoloop/roles/reader.md` replaces its text. What the engine reads from the answer is not the role's: it is appended after it.
ENGINE_CONTRACT = ('Read the file $FILE in full. The engine reads your answer, so keep to this: your first line is exactly '
                   '"COUNT: <number of faults>". Then the faults, numbered 1., 2., ..., most damaging first, each beginning with its kind in '
                   'capitals (CONTRADICTION, TWO READINGS or CANNOT BE MET). If a kind has none, say so in one line at the end.')
# Asked of the readers only when the queue's `[queue] read_gate` is not "off" (the queue says so in PANGOLOOP_READ_GATE when it starts a reader);
# a reading by hand (`task read`, `preflight`) never asks for it. A reader that writes the line anyway (a project's own reader text may ask for it)
# still returns the task in the queue, under every value of the gate.
RETURN_SENTENCE = (' End your answer with the line "VERDICT: RETURN" only when the file is a task card and, as it is written, a worker '
                   'would have to guess what is wanted, or a test of one of its criteria cannot be written, or a criterion cannot be met inside '
                   'what the card allows to be changed: two criteria cannot both hold, a criterion rests on a number, a name or a mapping that is '
                   'wrong or missing, or the work needs a change the card forbids. A fault that a competent worker would resolve in '
                   'the one sensible way is an item of your list and no reason to return. Text that the card itself marks as not a criterion '
                   '(notes, history, hints) is not judged as a criterion.')


def dependency_note(unmerged: list[str], gone: list[tuple[str, str]]) -> str:
    """The engine's words to a reader about the dependencies of the card it reads (the queue passes them in PANGOLOOP_READ_NOTE; never part of the
    card's text): the ids not merged yet, and the ids that were cancelled or returned. '' when there is nothing to say."""
    parts = []
    if unmerged:
        parts.append(f'This card starts only after these tasks have merged: {", ".join(unmerged)}. They are not merged yet, so what the card says they add is '
                     'not in the code now. That is no fault of the card: do not return it for things that are absent today and that the card says its '
                     'dependencies bring. A criterion that could not be met even after them is still a fault.')
    for name, state in gone:
        parts.append(f'{name} was {state}: the card cannot start as written. That is something to return the card for.')
    return ' '.join(parts)


def engine_contract(gate: str | None = None) -> str:
    """The contract appended to the role's text. `gate`: the queue's `read_gate` (default: the one the queue passes in the environment, else
    "off"); the sentence about `VERDICT: RETURN` is part of it only when the gate is not "off"."""
    gate = gate if gate is not None else os.environ.get('PANGOLOOP_READ_GATE', 'off')
    note = os.environ.get('PANGOLOOP_READ_NOTE', '').strip()   # the queue's words about the card's dependencies
    return ENGINE_CONTRACT + (RETURN_SENTENCE if gate in ('verdict', 'contradiction', 'any') else '') + (' ' + note if note else '')


BUILTIN_TEXT = roles.parse_role('reader', example_roles.ROLES['reader'], 'built-in').prompt
PROMPT = BUILTIN_TEXT + '\n\n' + ENGINE_CONTRACT + '\n'   # the prompt of a project that has no reader.md; $FILE stands for the file


def reader_text() -> str:
    """The role's text: the project's `reader.md` when there is one, else the built-in. A `reader.md` that cannot be used stops the
    reading with the file's own sentence (ValueError), not a silent fall back to the built-in text."""
    found = roles.load(paths.roles_folder())
    if 'reader' in found:
        return found['reader'].prompt
    if 'reader' in found.problems:
        raise ValueError(f'{found.folder}/reader.md cannot be used: {found.problems["reader"]} (`pangoloop task templates --write reader` '
                         'puts the shipped text back)')
    return BUILTIN_TEXT + ('\n\n' + found.additions['reader'] if 'reader' in found.additions else '')


def prompt_for(path: str, text: str | None = None, gate: str | None = None) -> str:
    """The readers' prompt for a file: the role's text (the project's, or the built-in; `text` when given), then the engine's contract (see
    `engine_contract` for `gate`)."""
    body = (reader_text() if text is None else text).strip() + '\n\n' + engine_contract(gate) + '\n'
    return body.replace('$FILE', path)


def parse_reader(spec: str, table: dict | None = None) -> tuple[str, str, str, str | None]:
    """A name of `[readers]` (`table`: name -> (model, provider, runner or None)) or `model@provider` ->
    (label, model, provider, runner or None)."""
    table = table or {}
    if spec in table:
        model, provider, own = table[spec]
        return spec, model, provider, own
    if '@' in spec:
        model, provider = spec.rsplit('@', 1)
        if model and provider:
            return re.sub(r'[^A-Za-z0-9._-]+', '_', model), model, provider, None
    known = ', '.join(sorted(table)) or 'none'
    raise ValueError(f'unknown reader {spec!r}: the readers of the configuration file are {known}; or write model@provider')


# What a reader's answer is made of: a `COUNT: <n>` line and numbered faults, each starting with its kind (the prompt asks for it).
KINDS = (('contradiction', 'CONTRADICTION'), ('two_readings', 'TWO READINGS'), ('cannot_be_met', 'CANNOT BE MET'))
FAULT_ITEM = re.compile(r'^[ \t>*_#-]*\d+[ \t]*[.)][ \t*_]*(?:kind[ \t*_]*:[ \t*_]*)?(CONTRADICTION|TWO READINGS|CANNOT BE MET)\b', re.I)
NUMBERED_ITEM = re.compile(r'^ {0,3}[>*_#-]*\d+[ \t]*[.)]\s')
COUNT_NUMBER = re.compile(r'^\W*COUNT:\s*(\d+)', re.I)


def fault_items(answer: str) -> list[tuple[str, str]]:
    """[(kind key, the item's text)] for each numbered item of the answer whose first words are a fault kind (`1.`, `2)`, with or
    without `**`, `#` or `Kind:` before the kind). An item's text runs to the next numbered item."""
    found: list[tuple[str, list[str]]] = []
    current = None
    for line in answer.splitlines():
        match = FAULT_ITEM.match(line)
        if match:
            key = next(key for key, word in KINDS if word == match.group(1).upper())
            current = (key, [line])
            found.append(current)
        elif NUMBERED_ITEM.match(line):
            current = None
        elif current is not None:
            current[1].append(line)
    return [(key, '\n'.join(lines).strip()) for key, lines in found]


def fault_stats(answer: str) -> dict:
    """What one reader found, by kind: {count, contradiction, two_readings, cannot_be_met, declared, parsed}. `declared` is the number
    after `COUNT:` (None when the answer has no readable line), `parsed` the numbered items of a known kind; `count` is the larger of
    the two, so that a reader whose items could not be read is still counted for what it said."""
    declared = None
    for line in answer.splitlines():
        match = COUNT_NUMBER.match(line)
        if match:
            declared = int(match.group(1))
            break
    items = fault_items(answer)
    stats = {key: sum(1 for kind, _ in items if kind == key) for key, _ in KINDS}
    return {'count': max(declared or 0, len(items)), **stats, 'declared': declared, 'parsed': len(items)}


def fault_line(label: str, stats: dict) -> str:
    """One short line for a reader: `quick: 3 faults (1 contradiction, 2 two readings)`; it says so when the declared COUNT and the
    parsed items disagree (the larger number is used) or when there is no readable COUNT line."""
    count, declared = stats['count'], stats.get('declared')
    if declared is None and not count:
        return f'{label}: no readable COUNT line, and no numbered fault in the answer'
    kinds = ', '.join(f'{stats[key]} {word.lower()}' for key, word in KINDS if stats.get(key))
    text = f'{label}: {count} fault{"" if count == 1 else "s"}' + (f' ({kinds})' if kinds else '')
    if declared is None:
        text += '; no readable COUNT line'
    elif declared != stats['parsed']:
        text += (f'; the answer declares COUNT: {declared} and has {stats["parsed"]} numbered fault{"" if stats["parsed"] == 1 else "s"} '
                 'of a known kind, the larger number is used')
    return text


def count_line(answer: str) -> str:
    for line in answer.splitlines():
        if re.match(r'^\W*COUNT:', line):
            return line.strip()
    return '(no COUNT line)'


def check_file(path: str) -> list[str]:
    """Warnings about what a reader cannot read in the file, before any model is called: a line over 1,200 characters
    (line number and length), a placeholder left unfilled (`{{...}}` or `@@...@@`; the engine's own `{{REPO}}` and
    `{{BRANCH}}` of a plan are not), and, when the file has a `## Nodes` section, the first field of a node that the plan
    parser rejects (the parser's own message). A file that cannot be read gives none (preflight reports that)."""
    try:
        with open(path, errors='replace') as handle:
            text = handle.read()
    except OSError:
        return []
    found = []
    is_plan = '\n## Nodes\n' in text
    for number, line in enumerate(text.split('\n'), 1):
        if len(line) > LONG_LINE:
            found.append(f'line {number}: {len(line)} characters, more than {LONG_LINE}; a reader\'s file tool may cut it '
                         'and the reader could not finish (split the line)')
        for match in PLACEHOLDER.finditer(line):
            if is_plan and match.group(0) in ENGINE_PLACEHOLDERS:
                continue
            found.append(f'line {number}: placeholder left unfilled: {match.group(0)}')
    if is_plan:
        try:
            nodes = parse_nodes(text, roles=roles.load(paths.roles_folder()))   # a role the plan names must exist, as the run checks it
            found += [f"the write scope of node {node['id']} is not a list of paths, so the engine cannot check it"
                      for node in nodes if scope_of(node) is None]
        except SystemExit as fault:
            found += [f'plan: {line}' for line in str(fault.code).split('\n')]
    return found


def policy_of(cfg, label: str, folder: str):
    """The isolation policy of a reader's session: the one a worker of the default category gets (pangoloop/isolation.py, `for_session`: the
    sealed store is always closed to reading), unless `[isolation] mode` is `off`. The runner applies it as it does for a worker."""
    if cfg.isolation['mode'] == 'off':
        return None
    root = project.find() or os.getcwd()
    return isolation.for_session(cfg.isolation, isolation.store_of(cfg, root), os.getcwd(), profile_dir=folder, name=f'reader-{label}')


def preflight(path: str, readers: list[str], out: str, runner=None, warnings: list[str] | None = None,
              table: dict | None = None) -> dict:
    """Runs the readers in parallel, writes the files, returns {'readers': [...], 'summary': path, 'warnings': [...]}.
    `warnings` are those of check_file (computed here when not given); they head summary.md. `table` is the `[readers]`
    of the configuration (loaded when not given); with no `readers` every reader of the table runs, and with an empty
    table there is nothing to run (ValueError). `runner`, when given, runs every reader."""
    cfg = config.load()
    table = cfg.readers if table is None else table
    if not readers and not table:
        raise ValueError(NO_READERS)
    path = os.path.abspath(path)
    if not os.path.isfile(path):
        raise FileNotFoundError(path)
    warnings = check_file(path) if warnings is None else warnings
    parsed, seen = [], {}
    for spec in readers or list(table):
        label, model, provider, own = parse_reader(spec, table)
        seen[label] = seen.get(label, 0) + 1
        if seen[label] > 1:
            label = f'{label}-{seen[label]}'
        parsed.append((label, model, provider, own))
    os.makedirs(out, exist_ok=True)
    prompt = prompt_for(path)
    stem = re.sub(r'[^A-Za-z0-9]+', '-', os.path.basename(path)).strip('-')
    born = format(int(time.time()), 'x')

    def runner_for(own: str | None):
        if runner is not None:
            return runner
        name = own or cfg.runner
        return get_runner(name, cfg.runner_settings[name.replace('-', '_')])

    def one(item: tuple[str, str, str, str | None]) -> dict:
        label, model, provider, own = item
        started = time.time()
        folder = f'{out}/{label}'
        result = runner_for(own).run(session=f'preflight-{stem}-{label}-{born}', model=model, provider=provider, prompt=prompt,
                            cwd=os.getcwd(), toolsets=TOOLSETS, max_turns=MAX_TURNS, folder=folder,
                            timeout=cfg.limits['reader_seconds'], policy=policy_of(cfg, label, folder))
        seconds = round(time.time() - started)
        with open(f'{out}/{label}.md', 'w') as handle:
            handle.write(result.text)
        stopped = (f'the reader {label} was stopped at the time limit of {cfg.limits["reader_seconds"]} s ([limits] reader_seconds)'
                   if result.stopped_by == 'timeout' else None)
        return {'label': label, 'model': model, 'provider': provider, 'seconds': seconds,
                'exit': result.exit_code, 'answer': result.text, 'count': count_line(result.text), 'faults': fault_stats(result.text),
                'reported_model': result.reported_model, 'stopped': stopped}

    with concurrent.futures.ThreadPoolExecutor(max_workers=len(parsed)) as pool:
        results = list(pool.map(one, parsed))
    lines = [f'# Preflight: {path}', '']
    if warnings:
        lines += [f'## Warnings ({len(warnings)}), found in the file before any reader ran', ''] + [f'- {item}' for item in warnings] + ['']
    for item in results:
        lines.append(f"- {item['label']}: model {item['model']} ({item['provider']}), {item['seconds']} s, "
                     f"{item['count']}" + ('' if item['exit'] == 0 and item['answer'].strip()
                                           else f"  (exit {item['exit']}, " + ('no answer)' if not item['answer'].strip() else 'answer kept)'))
                     + (f"; {item['stopped']}" if item.get('stopped') else ''))
    for item in results:
        lines += ['', f"## {item['label']}", '', item['answer'].strip() or '(no answer)']
    summary = f'{out}/summary.md'
    with open(summary, 'w') as handle:
        handle.write('\n'.join(lines) + '\n')
    return {'readers': results, 'summary': summary, 'warnings': warnings}


def main(argv: list[str]) -> int:
    import argparse
    parser = argparse.ArgumentParser(prog='pangoloop preflight', description=__doc__.split('\n\n')[0],
                                     formatter_class=argparse.RawDescriptionHelpFormatter,
                                     epilog='example:\n  python3 -m pangoloop preflight plan.md --reader quick --reader careful --out pf/\n\n'
                                            'the readers are the names of [readers] in the configuration file, or model@provider; '
                                            'with no --reader, every reader of the table runs')
    parser.add_argument('file', help='the instructions as an agent will see them')
    parser.add_argument('--reader', action='append', default=[], help='a name from [readers] of the configuration file, or '
                        'model@provider; repeat for several (default: every reader of the table)')
    parser.add_argument('--out', default='preflight-out', help='folder for the answers and summary.md (default: ./preflight-out)')
    parser.add_argument('--strict', action='store_true',
                        help='warnings about the file (a line over 1,200 characters, a placeholder left unfilled, a node '
                             'field the plan parser rejects) end with exit code 2 before any reader runs')
    args = parser.parse_args(argv)
    warnings = check_file(os.path.abspath(args.file))
    for item in warnings:
        print(f'warning: {item}')
    if warnings and args.strict:
        print(f'{len(warnings)} warning{"" if len(warnings) == 1 else "s"} and --strict: no reader was run')
        return 2
    try:
        table = config.load().readers
        if not args.reader and not table:
            parser.error(NO_READERS)
        done = preflight(args.file, args.reader, args.out, warnings=warnings, table=table)
    except (ValueError, FileNotFoundError) as error:
        parser.error(str(error))
    for item in done['readers']:
        print(f"{item['label']:<12}{item['model']:<18}{item['seconds']:>5}s  {item['count']}")
    print(done['summary'])
    return 0 if all(item['exit'] == 0 and item['answer'].strip() for item in done['readers']) else 1
