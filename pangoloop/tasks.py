"""The task file and the plan made from a template (December 3, 2026).

A task is one Markdown file: a header between two lines `---`, then a body with the sections `## Goal`,
`## Acceptance criteria`, `## Constraints` and, optionally, `## Notes`. This module reads and checks it
(`parse`), says whether two write scopes can touch the same files (`scopes_overlap`), and fills a plan template
with a task's values (`render`, `plan_for`). It starts nothing and calls no model.

    python3 -m pangoloop.tasks check <task file>
    python3 -m pangoloop.tasks plan <task file> --template <file> [--set name=value]...

The header is a small fixed subset of YAML read by this code (no dependency): `key: value` lines; a value is a
string (bare, or in single or double quotes), an integer, a number, `true` or `false`, a list on one line
(`[a, b]`, `[]`) or a list as following lines that start with `- `. A `#` that follows a space, outside quotes,
starts a comment. A nested map, a multi-line string, an anchor, a tab in the indentation and a key given twice are
errors that name the line.
"""
import dataclasses
import functools
import os
import re
import sys
import tempfile

from pangoloop.preflight import LONG_LINE   # the static check's own limit; one limit for both

LAYOUT_LINE = re.compile(r'^(## Nodes[ \t]*$|## Task statement)')   # lines the plan parser splits a plan at
ID_PATTERN = re.compile(r'[a-z][a-z0-9-]{0,59}')
NAME_PATTERN = re.compile(r'[A-Za-z0-9-]+')
TYPES = ('code', 'experiment')
REQUIRED = ('id', 'type', 'title', 'write_scope')
OPTIONAL = ('revision', 'depends_on', 'read_also', 'budget_usd', 'limit_minutes', 'ui', 'exclusive', 'new_tests', 'tests_compile',
            'tests_may_change', 'measure_paths', 'measure_minutes', 'seal', 'keep_scenarios')
EXPERIMENT_ONLY = ('measure', 'seeds_work', 'seeds_held_out')
FIELDS = REQUIRED + OPTIONAL + EXPERIMENT_ONLY
SECTIONS = ('Goal', 'Acceptance criteria', 'Constraints')   # required; `Notes` is optional
MAX_LINE = LONG_LINE   # preflight.LONG_LINE: a worker's file tool cuts a longer line, and the static check of a plan warns on it
WHOLE_REPOSITORY = ('.', '/', '*', '**', './')
LIST_FIELDS = ('depends_on', 'write_scope', 'read_also', 'exclusive', 'new_tests', 'tests_may_change', 'measure_paths')
KINDS = ('measured', 'interface', 'judged')   # the tag an item of the requirements may start with
MEASURE_MINUTES = 30                          # the default running time limit of one measured command
BAND = re.compile(r'^(-?\d+(?:\.\d+)?)\s*\.\.\s*(-?\d+(?:\.\d+)?)$')


class TaskError(Exception):
    """A task (or a plan made from it) has faults; `faults` is the list of sentences, each naming the line when it has one."""

    def __init__(self, faults: list[str]):
        self.faults = list(faults)
        super().__init__('\n'.join(self.faults))


@dataclasses.dataclass
class Criterion:
    number: int
    text: str   # the item's text, continuation lines included, without the number
    kind: str | None = None        # `measured`, `interface` or `judged` (the tag at the start of the item), else None: a plain criterion
    command: str | None = None     # a measured item: the command between backticks
    n: int | None = None           # a measured item: how many runs or samples (passed to the command as PANGOLOOP_N)
    band: tuple | None = None      # a measured item: (low, high), the value must lie in it, ends included


@dataclasses.dataclass
class Task:
    id: str
    type: str
    title: str
    write_scope: list
    revision: int = 1
    depends_on: list = dataclasses.field(default_factory=list)
    read_also: list = dataclasses.field(default_factory=list)
    budget_usd: float | None = None
    limit_minutes: int | None = None
    ui: bool = False
    keep_scenarios: bool = False   # the passing scenarios of the `[interface]` requirements are kept as test files of the project
    exclusive: list = dataclasses.field(default_factory=list)
    measure: str | None = None
    seeds_work: int | None = None
    seeds_held_out: int | None = None
    body: str = ''
    sections: dict = dataclasses.field(default_factory=dict)
    criteria: list = dataclasses.field(default_factory=list)
    lines: dict = dataclasses.field(default_factory=dict)   # header field -> its line number in the file
    path: str | None = None
    new_tests: list | None = None      # header `new_tests:`: where new visible test files go (replaces `[tasks] new_tests`); None: not given
    tests_compile: str | None = None   # header `tests_compile:`: a command, or `none` (replaces `[tasks] tests_compile`); None: not given
    tests_may_change: list = dataclasses.field(default_factory=list)   # existing tests (paths or quoted globs) the task may change or delete
    measure_paths: list = dataclasses.field(default_factory=list)      # paths (folder prefixes or globs) the result's diff may not touch
    measure_minutes: int = MEASURE_MINUTES                             # the running time limit of one measured command
    seal: str | None = None            # header `seal: full | off`: whether the task has sealed tests (wins over `[tasks] seal`); None: not given


# ---------------------------------------------------------------- the header

def _escaped(line: str, index: int) -> bool:
    """True when the character at `index` follows an odd number of backslashes."""
    count = 0
    while index - 1 - count >= 0 and line[index - 1 - count] == '\\':
        count += 1
    return count % 2 == 1


def _strip_comment(line: str) -> str:
    """The line without its comment: a `#` that follows a space (or starts the line) outside quotes. A quote opens
    only at the start of a value or after a space, `[` or `,`, so an apostrophe inside a word is not one."""
    quote = None
    for index, char in enumerate(line):
        before = line[index - 1] if index else ' '
        if quote:
            if char == quote and not (quote == '"' and before == '\\' and _escaped(line, index)):
                quote = None
        elif char in '"\'' and before in ' \t[,':
            quote = char
        elif char == '#' and before in ' \t':
            return line[:index]
    return line


def _split_flow(inner: str) -> list[str]:
    """The items of the inside of `[...]`, split at commas that are outside quotes."""
    items, current, quote = [], '', None
    for index, char in enumerate(inner):
        before = inner[index - 1] if index else ' '
        if quote:
            if char == quote:
                quote = None
        elif char in '"\'' and before in ' \t[,':
            quote = char
        elif char == ',':
            items.append(current)
            current = ''
            continue
        current += char
    items.append(current)
    return items


def _scalar(text: str, inside_list: bool = False):
    """(value, None) for one scalar, or (None, why) when it is not one of the forms the header allows."""
    text = text.strip()
    if text[:1] in ('"', "'"):
        quote = text[0]
        value, index = '', 1
        while index < len(text):
            char = text[index]
            if quote == '"' and char == '\\' and index + 1 < len(text) and text[index + 1] in '"\\':
                value += text[index + 1]
                index += 2
                continue
            if quote == "'" and char == "'" and text[index + 1:index + 2] == "'":
                value += "'"
                index += 2
                continue
            if char == quote:
                if text[index + 1:].strip():
                    return None, f'text follows the closing {quote}; put the whole value inside the quotes'
                return value, None
            value += char
            index += 1
        return None, f'the quote {quote} is never closed; close it on the same line (a value is one line)'
    if text[:1] in ('|', '>'):
        return None, 'a multi-line string is not supported; write the value on one line (use quotes if it has a colon)'
    if text[:1] in ('&', '*', '!'):
        return None, 'an anchor, alias or tag is not supported; write the value itself'
    if text[:1] in ('{', '%', '@', '`') or (inside_list and text[:1] == '['):
        return None, 'a nested map or list is not supported; write a plain value'
    if re.search(r':( |$)', text):
        return None, 'a bare value cannot hold a colon followed by a space (it reads as a nested map); put the value in quotes'
    if text in ('true', 'false'):
        return text == 'true', None
    if re.fullmatch(r'-?\d+', text):
        return int(text), None
    if re.fullmatch(r'-?(\d+\.\d*|\.\d+)', text):
        return float(text), None
    if inside_list and not text:
        return None, 'a list has an empty item; remove the extra comma'
    return text, None


def _value(text: str):
    """(value, None) for the text after `key:`: a scalar or a one-line list; or (None, why)."""
    text = text.strip()
    if text.startswith('['):
        if not text.endswith(']'):
            return None, 'a list on one line must end with `]`; write `[a, b]`, or list the items on following lines that start with `- `'
        inner = text[1:-1]
        if not inner.strip():
            return [], None
        items = []
        for part in _split_flow(inner):
            value, why = _scalar(part, inside_list=True)
            if why:
                return None, why
            items.append(value)
        return items, None
    return _scalar(text)


def _parse_header(lines: list[str], first: int):
    """(values, line numbers, faults) of the header lines; `first` is the file's line number of lines[0]."""
    values: dict = {}
    where: dict = {}
    faults: list[str] = []
    broken: set = set()   # fields whose line was faulted: they are not also missing
    open_key = None        # the key whose list is being written as `- ` lines
    open_empty = False     # ... and has no item yet
    for offset, raw in enumerate(lines):
        number = first + offset
        raw = raw.rstrip('\r')
        indent = raw[:len(raw) - len(raw.lstrip(' \t'))]
        if '\t' in indent:
            faults.append(f'line {number}: a tab is used for indentation; the header allows no tabs (use spaces)')
            continue
        content = _strip_comment(raw)
        if not content.strip():
            continue
        stripped = content.strip()
        if stripped == '-' or stripped.startswith('- '):
            if open_key is None:
                faults.append(f'line {number}: a list item with no key above it; write `key:` first, then the items '
                              'under it, or write the list on one line as `key: [a, b]`')
                continue
            value, why = _scalar(stripped[1:], inside_list=True)
            if why:
                faults.append(f'line {number}: {why}')
            else:
                values[open_key].append(value)
                open_empty = False
            continue
        if open_key is not None and open_empty:
            faults.append(f'line {where[open_key]}: `{open_key}` has no value; write `{open_key}: [a, b]`, items on '
                          f'following lines that start with `- `, or `{open_key}: []` for none')
        open_key, open_empty = None, False
        if indent:
            faults.append(f'line {number}: this line is indented but is not a list item; the header holds only '
                          '`key: value` lines and `- item` lines (no nested map, no multi-line string)')
            continue
        found = re.match(r'^([A-Za-z_][A-Za-z0-9_]*):(?:[ \t]+(.*))?$', content.rstrip())
        if not found:
            faults.append(f'line {number}: `{stripped}` is not a `key: value` line; write the field name, a colon, a space '
                          'and the value (a value with a colon in it goes in quotes)')
            continue
        key, rest = found.group(1), (found.group(2) or '').strip()
        if key in values:
            faults.append(f'line {number}: the field `{key}` is given twice (first on line {where[key]}); remove one')
            continue
        where[key] = number
        if not rest:
            values[key] = []
            open_key, open_empty = key, True
            continue
        value, why = _value(rest)
        if why:
            if 'colon followed by a space' in why:
                if rest.startswith('['):
                    why = (f'an item of the list `{rest}` has a colon followed by a space, which YAML reads as a nested map; put that item '
                           f'in quotes inside the brackets, like `{key}: ["a: b", c]`')
                else:
                    why = (f'the value `{rest}` has a colon followed by a space, which YAML reads as a nested map; put the value in quotes: '
                           f'`{key}: "{rest.replace(chr(92), chr(92) * 2).replace(chr(34), chr(92) + chr(34))}"`')
            faults.append(f'line {number}: `{key}`: {why}')
            where.pop(key)
            broken.add(key)   # the field is there, its value is not usable: the header does not also "lack" it
            continue
        values[key] = value
    if open_key is not None and open_empty:
        faults.append(f'line {where[open_key]}: `{open_key}` has no value; write `{open_key}: [a, b]`, items on following '
                      f'lines that start with `- `, or `{open_key}: []` for none')
        values.pop(open_key)
    return values, where, faults, broken


def _is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _is_integer(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _path_fault(entry: str, field: str, line: int, whole_repository: bool) -> str | None:
    """Why a `write_scope` or `read_also` entry is not allowed, or None."""
    where = f'line {line}: `{field}` entry {entry!r}'
    if not entry.strip():
        return f'line {line}: `{field}` has an empty entry; remove it or write a path relative to the repository'
    cleaned = entry.strip()
    if whole_repository and cleaned in WHOLE_REPOSITORY:
        return (f'{where} is the whole repository, which is not a scope; name the folders or files the task may '
                'change, for example `src/module/`')
    if cleaned.startswith('/') or re.match(r'^[A-Za-z]:[\\/]', cleaned):
        return f'{where} is an absolute path; write it relative to the repository root, for example `src/module/`'
    parts = re.split(r'[\\/]+', cleaned)
    if '..' in parts:
        return f'{where} contains `..`; write a path inside the repository that goes down only'
    if '.git' in parts:
        return f'{where} names `.git`; the repository\'s own data is never in a scope or a reading list'
    return None


def new_test_fault(entry: str) -> str | None:
    """Why a `new_tests` pattern (a task's header field or `[tasks] new_tests`) is not allowed, or None. A relative path or pattern
    inside the repository; `{id}` (the task's id) is the only place that may be in it."""
    if not entry.strip():
        return 'is empty; write a path pattern such as `tests/{id}_*.rs`'
    cleaned = entry.strip()
    unknown = sorted({word for word in re.findall(r'\{([^{}]*)\}', cleaned) if word != 'id'})
    if unknown or cleaned.count('{') != cleaned.count('{id}') or cleaned.count('}') != cleaned.count('{id}'):
        return 'has a brace that is not the place `{id}`; the only place a pattern may use is `{id}`, the task\'s id'
    probe = cleaned.replace('{id}', 'x')
    if cleaned in WHOLE_REPOSITORY or probe in WHOLE_REPOSITORY:
        return 'is the whole repository, which is not a place for new tests; name a folder or a pattern such as `tests/{id}_*.rs`'
    if probe.startswith('/') or re.match(r'^[A-Za-z]:[\\/]', probe):
        return 'is an absolute path; write it relative to the repository root'
    parts = re.split(r'[\\/]+', probe)
    if '..' in parts or '.git' in parts:
        return 'goes outside the repository or into `.git`; write a path inside the repository'
    from pangoloop.plan import scope_entry_fault
    return scope_entry_fault(probe)


def expand_new_tests(task: 'Task', settings: dict) -> list[str]:
    """The places where this task's new visible test files go: its header's `new_tests` when it has one (even an empty list), else
    `[tasks] new_tests`; each with `{id}` replaced by the task's id."""
    patterns = task.new_tests if task.new_tests is not None else (settings.get('new_tests') or [])
    return [pattern.strip().replace('{id}', task.id) for pattern in patterns]


def own_scope(task: 'Task', settings: dict) -> list[str]:
    """What the task owns: its `write_scope` and the places of its new tests (the queue compares these for overlap)."""
    return list(task.write_scope or []) + expand_new_tests(task, settings)


def _check_header(values: dict, where: dict, close_line: int, broken: set = frozenset()) -> list[str]:
    faults: list[str] = []
    for key in values:
        if key not in FIELDS:
            faults.append(f'line {where[key]}: unknown field `{key}`; the fields are {", ".join(FIELDS)}')
    for key in REQUIRED:
        if key not in values and key not in broken:
            example = {'id': 'id: my-task', 'type': 'type: code', 'title': 'title: One line that says what changes',
                       'write_scope': 'write_scope: [src/module/]'}[key]
            faults.append(f'the header (lines 1 to {close_line}) lacks the required field `{key}`; add a line such as `{example}`')

    def bad(key: str, wanted: str, example: str):
        faults.append(f'line {where[key]}: `{key}` is {values[key]!r}, which is not {wanted}; write it like `{key}: {example}`')

    if 'id' in values and not (isinstance(values['id'], str) and ID_PATTERN.fullmatch(values['id'])):
        bad('id', 'a task id (lowercase letters, digits and dashes, starting with a letter, at most 60 characters)', 'tokenizer-fix')
    if 'revision' in values and not (_is_integer(values['revision']) and values['revision'] >= 1):
        bad('revision', 'an integer of 1 or more', '1')
    if 'type' in values and values['type'] not in TYPES:
        bad('type', 'one of code or experiment', 'code')
    if 'title' in values and not (isinstance(values['title'], str) and values['title'].strip()):
        bad('title', 'a one-line text', 'Short title')
    if 'budget_usd' in values and not (_is_number(values['budget_usd']) and values['budget_usd'] > 0):
        bad('budget_usd', 'a number above 0', '2.0')
    if 'limit_minutes' in values and not (_is_integer(values['limit_minutes']) and values['limit_minutes'] > 0):
        bad('limit_minutes', 'an integer above 0', '90')
    if 'keep_scenarios' in values and not isinstance(values['keep_scenarios'], bool):
        bad('keep_scenarios', 'true or false', 'false')
    if 'ui' in values and not isinstance(values['ui'], bool):
        bad('ui', 'true or false', 'false')
    if 'seal' in values and values['seal'] not in ('full', 'off'):
        bad('seal', 'full (sealed hidden tests) or off (no sealed tests)', 'off')
    for key in LIST_FIELDS:
        if key in values and not (isinstance(values[key], list) and all(isinstance(item, str) for item in values[key])):
            bad(key, 'a list of text entries', '[a, b]')
    if isinstance(values.get('write_scope'), list) and not values['write_scope'] and 'write_scope' in where:
        faults.append(f'line {where["write_scope"]}: `write_scope` is empty; list at least one folder or file the task may change')
    for key in ('write_scope', 'read_also'):
        if isinstance(values.get(key), list):
            for entry in values[key]:
                if isinstance(entry, str):
                    why = _path_fault(entry, key, where[key], whole_repository=(key == 'write_scope'))
                    if why:
                        faults.append(why)
    if isinstance(values.get('depends_on'), list):
        for entry in values['depends_on']:
            if isinstance(entry, str) and not ID_PATTERN.fullmatch(entry):
                faults.append(f'line {where["depends_on"]}: `depends_on` entry {entry!r} is not a task id; write ids of other '
                              'tasks (lowercase letters, digits and dashes)')
            elif entry == values.get('id'):
                faults.append(f'line {where["depends_on"]}: the task depends on itself ({entry!r}); remove it from `depends_on`')
    if isinstance(values.get('exclusive'), list):
        for entry in values['exclusive']:
            if isinstance(entry, str) and not NAME_PATTERN.fullmatch(entry):
                faults.append(f'line {where["exclusive"]}: `exclusive` entry {entry!r} is not a name; use letters, digits and dashes')
    if isinstance(values.get('new_tests'), list):
        for entry in values['new_tests']:
            if isinstance(entry, str):
                why = new_test_fault(entry)
                if why:
                    faults.append(f'line {where["new_tests"]}: `new_tests` entry {entry!r} {why}')
    if 'measure_minutes' in values and not (_is_integer(values['measure_minutes']) and 1 <= values['measure_minutes'] <= 600):
        bad('measure_minutes', 'a whole number of minutes from 1 to 600', '40')
    for key in ('tests_may_change', 'measure_paths'):
        if isinstance(values.get(key), list):
            for entry in values[key]:
                if isinstance(entry, str):
                    why = _path_fault(entry, key, where[key], whole_repository=True)
                    if why:
                        faults.append(why)
    if 'tests_compile' in values and not (isinstance(values['tests_compile'], str) and values['tests_compile'].strip()
                                          and '\n' not in values['tests_compile'] and '`' not in values['tests_compile']):
        faults.append(f'line {where["tests_compile"]}: `tests_compile` is {values["tests_compile"]!r}, which is not a command on one line '
                      'without a backtick; write it like `tests_compile: "cargo test --no-run"`, or `tests_compile: none` for no command')
    kind = values.get('type')
    if kind == 'code':
        for key in EXPERIMENT_ONLY:
            if key in values:
                faults.append(f'line {where[key]}: `{key}` belongs to an experiment task, and this task is `type: code`; '
                              'remove the line or write `type: experiment`')
    elif kind == 'experiment':
        examples = {'measure': 'measure: "run-benchmark --seeds {seeds}"', 'seeds_work': 'seeds_work: 30',
                    'seeds_held_out': 'seeds_held_out: 30'}
        for key in EXPERIMENT_ONLY:
            if key not in values:
                faults.append(f'the header (lines 1 to {close_line}) lacks `{key}`, which an experiment task needs; add a line such as `{examples[key]}`')
        if 'measure' in values and not (isinstance(values['measure'], str) and '{seeds}' in values['measure']):
            faults.append(f'line {where["measure"]}: `measure` must be a command that contains `{{seeds}}`, where the seeds go; '
                          'write it like `measure: "run-benchmark --seeds {seeds}"`')
        for key in ('seeds_work', 'seeds_held_out'):
            if key in values and not (_is_integer(values[key]) and values[key] > 0):
                bad(key, 'an integer above 0', '30')
    return faults


# ---------------------------------------------------------------- the body

def _sections(lines: list[str], first: int):
    """(sections name -> (text, heading line), faults) of the body lines; `first` is the file's number of lines[0].
    A line inside a fenced block is never a heading."""
    found: dict = {}
    faults: list[str] = []
    name, start, fence = None, None, False
    chunks: list = []   # (name, heading line, lines)

    for offset, line in enumerate(lines):
        number = first + offset
        if re.match(r'^\s*(```|~~~)', line):
            fence = not fence
        heading = None if fence else re.match(r'^##[ \t]+(.+?)[ \t]*$', line.rstrip('\r'))
        if heading:
            chunks.append([heading.group(1), number, []])
        elif chunks:
            chunks[-1][2].append(line.rstrip('\r'))
    for title, number, body in chunks:
        text = '\n'.join(body).strip()
        if title in found:
            faults.append(f'line {number}: the section `## {title}` appears twice (first on line {found[title][1]}); keep one')
            continue
        found[title] = (text, number)
    if 'Requirements' in found:   # `## Requirements` is accepted in place of `## Acceptance criteria` (one of the two)
        if 'Acceptance criteria' in found:
            faults.append(f'line {found["Requirements"][1]}: the card has both `## Acceptance criteria` (line {found["Acceptance criteria"][1]}) '
                          'and `## Requirements`; keep one of the two')
        else:
            found = {('Acceptance criteria' if title == 'Requirements' else title): value for title, value in found.items()}
    for title in SECTIONS:
        if title not in found:
            faults.append(f'the body lacks the section `## {title}`; add a line `## {title}` and its text')
    for title, (text, number) in found.items():
        if not text and (title in SECTIONS or title == 'Notes'):
            faults.append(f'line {number}: the section `## {title}` has no text; write it under the heading, or remove the section'
                          if title == 'Notes' else f'line {number}: the section `## {title}` has no text; write it under the heading')
    return found, faults


def _criteria(lines: list[str], first: int, heading_line: int):
    """(criteria, faults) from the lines of the section `## Acceptance criteria` (`first` is the file's line number
    of lines[0]): items start with `1.` at the start of a line, continuation lines belong to the item."""
    items: list[Criterion] = []
    faults: list[str] = []
    numbers_at: list[int] = []
    fence = None
    for offset, line in enumerate(lines):
        line = line.rstrip('\r')
        mark = re.match(r'^(```|~~~)', line)
        if mark and fence is None:
            fence = mark.group(1)
            if items:
                items[-1].text += '\n' + line
            continue
        if fence is not None:
            if mark and mark.group(1) == fence:
                fence = None
            if items:
                items[-1].text += '\n' + line
            continue
        found = re.match(r'^(\d+)\.(?:[ \t]+(.*)|$)', line)
        if found:
            items.append(Criterion(int(found.group(1)), (found.group(2) or '').strip()))
            numbers_at.append(first + offset)
        elif items:
            items[-1].text += '\n' + line
    for item in items:
        item.text = item.text.strip()
    for item, line in zip(items, numbers_at):
        faults += _kind_of(item, line)
    if not items:
        faults.append(f'line {heading_line}: `## Acceptance criteria` has no numbered item; write the criteria as '
                      'lines that start with `1.`, `2.`, `3.`')
    for index, (item, line) in enumerate(zip(items, numbers_at), 1):
        if item.number != index:
            faults.append(f'line {line}: the criterion is numbered {item.number} but should be {index}; the numbers run 1, 2, 3, ... in order')
            break
    return items, faults


def _kind_of(item: Criterion, line: int) -> list[str]:
    """Reads the kind tag at the start of the item and, for `[measured]`, its lines `command:`, `n:` and `band:`; the faults name the item."""
    tag = re.match(r'^\[(\w+)\][ \t]*', item.text)
    if not tag or tag.group(1) not in KINDS:
        return []
    item.kind = tag.group(1)
    if item.kind != 'measured':
        return []
    found: dict = {}
    for text in item.text.split('\n')[1:]:
        key = re.match(r'^[ \t]*(command|n|band):[ \t]*(.*?)[ \t]*$', text)
        if key and key.group(1) not in found:
            found[key.group(1)] = key.group(2)
    where = f'line {line}: requirement {item.number} is `[measured]` but'
    faults: list[str] = []
    command = re.fullmatch(r'`([^`]+)`', found.get('command', ''))
    if command:
        item.command = command.group(1).strip()
    else:
        faults.append(f'{where} has no line `command: `...`` (the command between backticks); write it like `   command: `sh measure.sh witch``')
    if re.fullmatch(r'\d+', found.get('n', '')) and int(found['n']) >= 1:
        item.n = int(found['n'])
    else:
        faults.append(f'{where} has no line `n: <whole number of 1 or more>` (got {found["n"]!r}); write it like `   n: 200`' if 'n' in found
                      else f'{where} has no line `n: <whole number of 1 or more>`; write it like `   n: 200`')
    band = BAND.match(found.get('band', ''))
    if band and float(band.group(1)) <= float(band.group(2)):
        item.band = (float(band.group(1)), float(band.group(2)))
    else:
        why = f' (got {found["band"]!r})' if 'band' in found else ''
        faults.append(f'{where} has no line `band: <low>..<high>` with numbers and low not above high{why}; write it like `   band: 40..65`')
    return faults


def parse(text: str, path: str | None = None) -> Task:
    """The task in `text`; TaskError (with every fault, not only the first) when the file is not a sound task."""
    lines = text.split('\n')
    faults: list[str] = []
    for number, line in enumerate(lines, 1):
        if LAYOUT_LINE.match(line.rstrip('\r')) and number > 1:
            faults.append(f'line {number}: the line `{line.rstrip(chr(13))[:40]}` would split a plan made from this task; '
                          'reword the heading (for example `### Nodes` or `## Plan nodes`)')
        if len(line.rstrip('\r')) > MAX_LINE:
            faults.append(f'line {number}: {len(line.rstrip(chr(13)))} characters, more than {MAX_LINE}; a worker\'s file tool '
                          'may cut such a line (split it into several lines)')
    if not lines or lines[0].rstrip('\r') != '---':
        faults.insert(0, 'line 1: the file must start with a line `---` that opens the header; write `---`, then the header fields, then `---`')
        raise TaskError(_with_path(faults, path))
    close = next((i for i in range(1, len(lines)) if lines[i].rstrip('\r') == '---'), None)
    if close is None:
        faults.insert(0, 'the header is never closed; add a line `---` after the last header field')
        raise TaskError(_with_path(faults, path))
    values, where, header_faults, broken = _parse_header(lines[1:close], 2)
    faults = header_faults + _check_header(values, where, close + 1, broken) + faults
    body_lines = lines[close + 1:]
    sections, section_faults = _sections(body_lines, close + 2)
    faults += section_faults
    criteria: list[Criterion] = []
    if 'Acceptance criteria' in sections:
        heading = sections['Acceptance criteria'][1]
        start = heading   # the line after the heading is body_lines[heading - (close + 2) + 1]
        index = heading - (close + 2) + 1
        end = next((i for i in range(index, len(body_lines)) if re.match(r'^##[ \t]+\S', body_lines[i])), len(body_lines))
        criteria, criteria_faults = _criteria(body_lines[index:end], start + 1, heading)
        if sections['Acceptance criteria'][0]:   # an empty section is already reported
            faults += criteria_faults
    if faults:
        raise TaskError(_with_path(faults, path))
    task = Task(id=values['id'], type=values['type'], title=values['title'].strip(), write_scope=values['write_scope'],
                revision=values.get('revision', 1), depends_on=values.get('depends_on', []),
                read_also=values.get('read_also', []), budget_usd=values.get('budget_usd'),
                limit_minutes=values.get('limit_minutes'), ui=values.get('ui', False), keep_scenarios=values.get('keep_scenarios', False),
                exclusive=values.get('exclusive', []), measure=values.get('measure'), seeds_work=values.get('seeds_work'),
                seeds_held_out=values.get('seeds_held_out'), body='\n'.join(body_lines),
                sections={name: found[0] for name, found in sections.items()}, criteria=criteria, lines=where, path=path,
                new_tests=values.get('new_tests'), tests_compile=values.get('tests_compile'),
                tests_may_change=values.get('tests_may_change', []), measure_paths=values.get('measure_paths', []),
                measure_minutes=values.get('measure_minutes', MEASURE_MINUTES),
                seal=values.get('seal'))
    return task


def _with_path(faults: list[str], path: str | None) -> list[str]:
    return [f'{path}: {fault}' for fault in faults] if path else faults


def check_against(task: Task, known_ids, used_ids) -> list[str]:
    """The faults that need the queue: an id already in use, a `depends_on` that names no task."""
    faults = []
    if task.id in used_ids:
        faults.append(f'line {task.lines.get("id", 1)}: the id {task.id!r} is already used by another task; choose another id '
                      f'(or, to change that task, write `revision: {task.revision + 1}` of the same id in the queue)')
    for entry in task.depends_on:
        if entry not in known_ids:
            faults.append(f'line {task.lines.get("depends_on", 1)}: `depends_on` names {entry!r}, which is no task in the queue; '
                          'submit that task first or remove the entry')
    return _with_path(faults, task.path)


# ---------------------------------------------------------------- scopes

WILD = re.compile(r'[*?\[]')


@functools.lru_cache(maxsize=4096)
def _parts(entry: str) -> tuple[str, ...]:
    """A scope entry as path components, cut before the first component that holds `**` (which goes across `/`): what is left
    is a folder that holds everything the entry can match, which can only make two scopes overlap more often, never less."""
    parts = []
    for part in entry.strip().replace('\\', '/').split('/'):
        if not part or part == '.':
            continue
        if '**' in part:
            break
        parts.append(part)
    return tuple(parts)


@functools.lru_cache(maxsize=4096)
def _glob(component: str):
    """One path component with `*` and `?` as the engine's write scope reads them (`plan.Scope`): neither goes across `/`."""
    return re.compile(''.join('[^/]*' if char == '*' else '[^/]' if char == '?' else re.escape(char) for char in component), re.S)


def _may_meet(one: str, two: str) -> bool:
    """True when two components (of two scope entries, at the same depth) can be the same name. Two plain names: when they are
    equal. A name and a pattern: when the pattern matches it. Two patterns: when the plain text before the first wildcard of
    one is the start of the other's, and the same for the plain text after the last wildcard; a name that fits both patterns
    starts with both starts and ends with both ends, so two patterns that fail this have no name in common. A `[` is taken
    for a wildcard that may be anything."""
    first, second = WILD.search(one), WILD.search(two)
    if not first and not second:
        return one == two
    if '[' in one or '[' in two:
        return True
    if not first:
        return _glob(two).fullmatch(one) is not None
    if not second:
        return _glob(one).fullmatch(two) is not None
    start_one, start_two = one[:first.start()], two[:second.start()]
    end_one, end_two = (text[max(text.rfind('*'), text.rfind('?')) + 1:] for text in (one, two))
    return (start_one.startswith(start_two) or start_two.startswith(start_one)) \
        and (end_one.endswith(end_two) or end_two.endswith(end_one))


def scopes_meet(a: list[str], b: list[str]) -> tuple[str, str] | None:
    """The first entry of `a` and entry of `b` that may touch the same files, or None. An entry allows what it matches and
    everything under it, so two entries meet when, component by component down to the end of the shorter one, each pair of
    components can be the same name (`src/index` and `src/indexer` do not meet; `tests/a_*.py` and `tests/b_*.py` do not;
    `tests/` and `tests/a_*.py` do). An entry that starts with `**` is cut to nothing and meets everything."""
    for first in a:
        one = _parts(first)
        for second in b:
            two = _parts(second)
            if all(_may_meet(x, y) for x, y in zip(one, two)):
                return first, second
    return None


def scopes_overlap(a: list[str], b: list[str]) -> bool:
    """True when some entry of `a` and some entry of `b` may touch the same files (`scopes_meet`)."""
    return scopes_meet(a, b) is not None


# ---------------------------------------------------------------- the plan from a template

PLACE = re.compile(r'\{\{task\.([^{}\s]*)\}\}')
ENGINE_HEADING = re.compile(r'^##[ \t]+\S')


THREE_SECTIONS = ('Goal', 'Acceptance criteria', 'Constraints')   # the sections with a place and a label of their own in the statement


def other_sections(task: Task) -> str:
    """Every section of the card that is not one of the three, each with its heading, in the card's order (empty when there is none):
    the place `{{task.other_sections}}`."""
    return '\n\n'.join(f'## {title}\n\n{text}' for title, text in task.sections.items() if title not in THREE_SECTIONS and text.strip())


def _same_text(text: str) -> str:
    return '\n'.join(line.rstrip() for line in text.replace('\r\n', '\n').split('\n')).strip()


def sections_lost(template_text: str, task: Task, extra: dict | None = None) -> list[str]:
    """The titles of the card's sections (with text) whose text is not in the task statement of the plan the template makes. The places
    the engine fills from the project's settings (not the card) are given a dummy value, so no setting is needed. A template that cannot
    be rendered at all is not judged here (the plan's own check says why)."""
    values = _values(task, extra)
    dummy = {found.group(1): 'x' for found in PLACE.finditer(template_text) if found.group(1) not in values}
    try:
        text = _render(template_text, task, dict(extra or {}, **dummy))[0]
    except TaskError:
        return []
    statement = _same_text(text.split('\n## Task statement', 1)[-1])
    return [title for title, body in task.sections.items() if body.strip() and _same_text(body) not in statement]


PROBE_CARD = ('---\nid: probe\nrevision: 1\ntype: code\ntitle: Probe\nwrite_scope: [src/probe/]\ndepends_on: []\n---\n\n'
              '## Goal\nProbe goal text.\n\n## Acceptance criteria\n1. Probe criterion text.\n\n## Constraints\nProbe constraint text.\n\n'
              '## Notes\nProbe notes text.\n\n## Probe own section\nProbe own section text.\n')


def carries_every_section(template_text: str) -> bool:
    """True when a plan made from the template holds the text of every section of a card that has Notes and a section of its own."""
    return not sections_lost(template_text, parse(PROBE_CARD))


def _values(task: Task, extra: dict | None) -> dict:
    values = {'id': task.id, 'revision': str(task.revision), 'title': task.title, 'type': task.type, 'body': task.body,
              'goal': task.sections.get('Goal', ''), 'criteria': task.sections.get('Acceptance criteria', ''),
              'constraints': task.sections.get('Constraints', ''), 'notes': task.sections.get('Notes', ''),
              'other_sections': other_sections(task), 'write_scope': ', '.join(task.write_scope),
              'read_also': ', '.join(f'`{item}`' for item in task.read_also) or 'nothing'}
    if task.type == 'experiment':
        values.update(measure=task.measure, seeds_work=str(task.seeds_work), seeds_held_out=str(task.seeds_held_out))
    values.update({name: str(value) for name, value in (extra or {}).items()})
    return values


def _neutral(value: str) -> str:
    """The value with what the static check reads as a place (`{{`, `}}`, `@@`) broken by a space; same line count."""
    return value.replace('{{', '{ {').replace('}}', '} }').replace('@@', '@ @')


def render(template_text: str, task: Task, extra: dict | None = None) -> str:
    return _render(template_text, task, extra)[0]


def _render(template_text: str, task: Task, extra: dict | None = None) -> tuple[str, str]:
    """The template with its `{{task.<name>}}` places filled. Every place is replaced once, and what arrives inside a
    value is not scanned again; the engine's `{{REPO}}` and `{{BRANCH}}` are left alone. TaskError for an unknown place
    (naming its line), for a multi-line value in a node's field line (a line that starts with `- ` under `## Nodes`) and
    for a value with a line that splits a plan (`## Nodes`, `## Task statement`). `render` is the plan; `_render` also
    gives the variant for the static check, where the `{{`, `}}` and `@@` that came inside values are neutralised."""
    faults_early: list[str] = []
    values = _values(task, extra)
    for name, value in values.items():
        for line in value.split('\n'):
            if LAYOUT_LINE.match(line.rstrip('\r')):
                bad_value = f'the value of `{{{{task.{name}}}}}` has the line `{line[:40]}`, which would split the plan; reword that heading'
                if bad_value not in faults_early:
                    faults_early.append(bad_value)
    if faults_early:
        raise TaskError(faults_early)
    faults: list[str] = []
    out: list[str] = []
    checked: list[str] = []
    in_nodes = False
    for number, line in enumerate(template_text.split('\n'), 1):
        if ENGINE_HEADING.match(line):
            in_nodes = line.strip() == '## Nodes'
        field_line = in_nodes and line.startswith('- ')

        def fill(found: re.Match) -> str:
            name = found.group(1)
            if name not in values:
                if name in EXPERIMENT_ONLY:
                    faults.append(f'line {number}: the place `{{{{task.{name}}}}}` is for an experiment task, and the task '
                                  f'{task.id!r} is `type: {task.type}`; use the place only in a template for experiments')
                else:
                    known = ', '.join(sorted(values))
                    faults.append(f'line {number}: the place `{{{{task.{name}}}}}` is not known; write one of {known}')
                return found.group(0)
            value = values[name]
            if field_line and '\n' in value:
                faults.append(f'line {number}: the place `{{{{task.{name}}}}}` is in a node field line but its value has several '
                              'lines; put the place alone on a line of its own (outside the field line), or give it a one-line value')
            return value

        out.append(PLACE.sub(fill, line))
        checked.append(PLACE.sub(lambda found: _neutral(values[found.group(1)]) if found.group(1) in values else found.group(0),
                                 line))
    if faults:
        raise TaskError(faults)
    return '\n'.join(out), '\n'.join(checked)


def check_plan(text: str) -> list[str]:
    """The faults of a plan as text: the static warnings of `preflight.check_file` (a line over 1,200 characters, a
    place left unfilled, a node field the plan parser rejects) and, for a text without `## Nodes`, the parser's refusal."""
    from pangoloop import preflight
    from pangoloop.plan import parse_nodes
    handle = tempfile.NamedTemporaryFile('w', suffix='.md', delete=False)
    try:
        with handle:
            handle.write(text)
        faults = preflight.check_file(handle.name)
    finally:
        os.unlink(handle.name)
    if '\n## Nodes\n' not in text:
        try:
            parse_nodes(text)
        except SystemExit as fault:
            faults.append(f'plan: {fault.code}')
    return faults


def plan_for(task_path: str, template_path: str, extra: dict | None = None) -> str:
    """Parse the task, fill the template, check the plan. TaskError with all faults, else the plan text."""
    with open(task_path) as handle:
        task = parse(handle.read(), task_path)
    with open(template_path) as handle:
        template = handle.read()
    try:
        text, checked = _render(template, task, extra)
    except TaskError as error:
        raise TaskError(_with_path(error.faults, template_path)) from None
    faults = check_plan(checked)
    if faults:
        raise TaskError([f'the plan made from {template_path}: {fault}' for fault in faults])
    return text


def main(argv: list[str]) -> int:
    import argparse
    parser = argparse.ArgumentParser(prog='python3 -m pangoloop.tasks', description='Check a task file, or print the plan made from it.')
    commands = parser.add_subparsers(dest='command', required=True)
    check = commands.add_parser('check', help='print ok, or the faults of the task file (exit 0 or 2)')
    check.add_argument('task')
    plan = commands.add_parser('plan', help='print the plan made from a template, or the faults (exit 0 or 2)')
    plan.add_argument('task')
    plan.add_argument('--template', required=True)
    plan.add_argument('--set', action='append', default=[], metavar='name=value', help='a value for {{task.name}}; repeat')
    args = parser.parse_args(argv)
    try:
        if args.command == 'check':
            with open(args.task) as handle:
                parse(handle.read(), args.task)
            print('ok')
            return 0
        extra = {}
        for item in args.set:
            name, found, value = item.partition('=')
            if not found or not name:
                print(f'--set {item!r}: write name=value')
                return 2
            extra[name] = value
        print(plan_for(args.task, args.template, extra))
        return 0
    except TaskError as error:
        print('\n'.join(error.faults))
        return 2
    except OSError as error:
        print(f'cannot read {error.filename}: {error.strerror}')
        return 2


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
