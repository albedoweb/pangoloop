"""The engine's mechanical check of a reading of tests (a review node with `answer_check: test-map <folder>`).

The reader of hidden tests answers one line per test, in a fixed form, and the engine checks what it can without knowing the
language of the tests: that every FILE of the folder is named, that every criterion number is one the task has, that a file named is
there, and that a PASS leaves no criterion neither tested nor listed by the writer as getting no test. Listing the test functions of a
file would need the language, so the functions are left to the reader's text: the engine maps files to criteria and the reader maps
functions to criteria.

The forms (also written in the shipped `code-seal.md` and in the hidden-test-writer role):

    TEST: <file> :: <test name> -> criterion <n>: "<the words of the criterion that demand its assertion>"
    TEST: <file> :: <test name> -> no criterion: <what it asserts>
    NOT TESTED: <n> | <reason>          (the writer's handoff, one line per criterion that gets no hidden test)

and, in the first lines of each test file, a comment `criteria: 1, 2, 3` that states the numbers of the criteria the file checks.
"""
import os
import re

TEST_LINE = re.compile(r'(?m)^[ \t]*(?:[-*>][ \t]*)?(?:\*\*|__)?TEST:(?:\*\*|__)?[ \t]*(.+?)[ \t]*::[ \t]*(.+?)[ \t]*->[ \t]*'
                       r'(?:criterion[ \t]+(\d+)|no[ \t]+criterion)\b[ \t]*:?[ \t]*(.*)$')
NOT_TESTED_LINE = re.compile(r'(?m)^[ \t]*(?:[-*>][ \t]*)?(?:\*\*|__)?NOT TESTED:(?:\*\*|__)?[ \t]*(\d+)[ \t]*\|[ \t]*(.*?)[ \t]*$')
CRITERIA_COMMENT = re.compile(r'criteria[ \t]*:[ \t]*(\d+(?:[ \t]*(?:,|and|-)[ \t]*\d+)*)', re.IGNORECASE)
NUMBERED = re.compile(r'^(\d+)\.(?:[ \t]|$)')   # as `tasks._criteria` reads the card's own criteria: at the start of a line, `1.`, not in a fence
CRITERIA_LABEL = re.compile(r'(?m)^Criteria:[ \t]*$')
CONSTRAINTS_LABEL = re.compile(r'(?m)^Constraints:[ \t]*$')
CRITERIA_HEADING = re.compile(r'(?m)^##[ \t]+(?:Acceptance criteria|Requirements)[ \t]*$')
ANY_HEADING = re.compile(r'(?m)^##[ \t]')
HEAD_LINES = 12   # a test file states its criteria in a comment among its first lines
SKIPPED_FOLDERS = ('__pycache__', '.git', 'node_modules')


def numbered_lines(text: str) -> list[int]:
    """The numbers at the start of the lines of the text that begin a numbered item (`1.`), outside fenced blocks: how `tasks._criteria` reads
    a card's own criteria."""
    found, fence = [], None
    for line in text.split('\n'):
        mark = re.match(r'^(```|~~~)', line)
        if mark and fence is None:
            fence = mark.group(1)
        elif fence is not None:
            if mark and mark.group(1) == fence:
                fence = None
        else:
            item = NUMBERED.match(line.rstrip('\r'))
            if item:
                found.append(int(item.group(1)))
    return found


def criteria_numbers(plan_text: str) -> list[int]:
    """The numbers of the numbered criteria of the plan's task statement, in order. A statement with a line `Criteria:` (alone on it): the
    numbered lines from it up to the line `Constraints:` (a labelled block wins when the whole card follows it). Else a statement with the
    card's own heading `## Acceptance criteria` (what `{{task.body}}` brings): the numbered lines up to the next heading. Else none: a list of
    numbers somewhere in a statement is not a criterion."""
    statement = plan_text.split('\n## Task statement', 1)[-1]
    label = CRITERIA_LABEL.search(statement)
    if label:
        part = statement[label.end():]
        stop = CONSTRAINTS_LABEL.search(part)
        return numbered_lines(part[:stop.start()] if stop else part)
    heading = CRITERIA_HEADING.search(statement)
    if heading:
        part = statement[heading.end():]
        stop = ANY_HEADING.search(part)
        return numbered_lines(part[:stop.start()] if stop else part)
    return []


def test_files(repo: str, folder: str) -> list[str]:
    """The files under `folder` of the repository, as paths relative to the repository, sorted. A folder that is not there gives []."""
    top = os.path.join(repo, folder)
    found = []
    for here, names, files in os.walk(top):
        names[:] = [name for name in names if name not in SKIPPED_FOLDERS]
        for name in files:
            found.append(os.path.relpath(os.path.join(here, name), repo))
    return sorted(found)


def states(path: str) -> list[int] | None:
    """The criteria a test file states in a comment among its first lines (`criteria: 1, 2, 3`), or None when it states none."""
    try:
        with open(path, errors='replace') as handle:
            head = ''.join(line for _, line in zip(range(HEAD_LINES), handle))
    except OSError:
        return None
    found = CRITERIA_COMMENT.search(head)
    if not found:
        return None
    return sorted({int(number) for number in re.findall(r'\d+', found.group(1))})


def overlaps(stated: dict[str, list[int] | None]) -> list[str]:
    """Sentences about the criteria stated in more than one file and the files that state none."""
    said = []
    owners: dict[int, list[str]] = {}
    for path, numbers in stated.items():
        for number in numbers or []:
            owners.setdefault(number, []).append(path)
    for number in sorted(owners):
        if len(owners[number]) > 1:
            said.append(f'criterion {number} is stated in more than one file: {", ".join(owners[number])}')
    for path, numbers in sorted(stated.items()):
        if numbers is None:
            said.append(f'{path} states no criteria in a comment at its top')
    return said


def writer_list(answers: list[str]) -> dict[int, str]:
    """The `NOT TESTED: <n> | <reason>` lines of the writer's answers (the last line for a number wins)."""
    found: dict[int, str] = {}
    for text in answers:
        for number, reason in NOT_TESTED_LINE.findall(text or ''):
            found[int(number)] = reason
    return found


def faults(answer: str, files: list[str], numbers: list[int], listed: dict[int, str], verdict: str | None) -> list[str]:
    """Why the engine refuses a reading of tests, as sentences; empty when it passes the mechanical check."""
    lines = TEST_LINE.findall(answer)
    found = []
    if not lines:
        found.append('there is no line in the form `TEST: <file> :: <test name> -> criterion <n>: "<words of the criterion>"` '
                     '(or `-> no criterion: <what it asserts>`); write one line for each test function of the files')
    named = {file.strip().strip('`') for file, _, _, _ in lines}
    for file in files:
        if not any(file == item or file.endswith('/' + item.lstrip('./')) or item.endswith('/' + file) for item in named):
            found.append(f'the file `{file}` has no `TEST:` line; give one line for each test function of it')
    for item in sorted(named):
        if files and not any(file == item or file.endswith('/' + item.lstrip('./')) or item.endswith('/' + file) for file in files):
            found.append(f'`TEST:` names the file `{item}`, which is not among the files of the folder ({", ".join(files)})')
    known = set(numbers)
    tested: set[int] = set()
    for _, name, number, _ in lines:
        if number:
            if int(number) not in known:
                found.append(f'the test `{name.strip()}` names criterion {number}, and the task has the criteria '
                             + (f'{min(known)} to {max(known)}' if known else 'none numbered'))
            else:
                tested.add(int(number))
    for number in sorted(listed):
        if number not in known:
            found.append(f'the writer lists criterion {number} as not tested, and the task has the criteria '
                         + (f'{min(known)} to {max(known)}' if known else 'none numbered'))
    missing = [number for number in numbers if number not in tested and number not in listed]
    if verdict == 'PASS' and missing:
        found.append('the verdict is PASS, and ' + ('criterion ' if len(missing) == 1 else 'criteria ') + ', '.join(str(n) for n in missing)
                     + ' ' + ('has' if len(missing) == 1 else 'have') + ' no test and no entry in the writer\'s list of criteria that get none; '
                     'that is a finding, so the verdict is CHANGES REQUESTED')
    return found
