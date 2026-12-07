"""The independent acceptor of `[interface]` requirements (December 6, 2026).

    pangoloop task observe <id> -- <command...>

A card's `[interface]` requirements are checked by a worker that never saw the coder's work: it writes a scenario, then runs it,
and every look at the running product is an `observe` call. `observe` runs the command (in the current folder) only when it starts
with one of `[tasks] acceptance_tools`, under `[tasks] acceptor_minutes`, and appends one JSON line to the observations log named by
PANGOLOOP_OBSERVATIONS (the engine sets it for the acceptor's worker only): id, command, exit, seconds, the last 60 lines of the output,
started. The command is not run through a shell: the words after `--` are the program and its arguments.

This module also holds what the engine says to the acceptor and the judge and how it reads their answers (`VERDICT` and `RULING`
lines); the node itself is run by `graph.Run.run_acceptor`, and the plan gets it from `measure.shape_plan`.
"""
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import time

from pangoloop import config, containers, project

MINUTES = 30                 # the default `[tasks] acceptor_minutes`
TAIL_LINES = 60              # lines of an observation's output kept in the log
ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,39}')
DASH = r'(?:—|–|--)'
VERDICT_LINE = re.compile(r'^[ \t>*-]*VERDICT[ \t]+(\d+)[ \t]*:[ \t]*(met|not met|cannot check|seen)[ \t]*(.*)$', re.I)
RULING_LINE = re.compile(r'^[ \t>*-]*RULING[ \t]+(\d+)[ \t]*:[ \t]*(code|check)[ \t]*' + DASH + r'[ \t]*(.+?)[ \t]*$', re.I)
CODE_ONLY = re.compile(r'^(?:the |this )?(?:code|source|diff|patch|implementation|function|file|module|repository|repo)\b.*'
                       r'\b(?:contains?|has|have|defines?|declares?|includes?|implements?|adds?|exports?)\b', re.I)
OBSERVED = re.compile(r'output|print|return|exit|screenshot|observ|shows?\b|said|reports?\b|reads?\b', re.I)


# ---------------------------------------------------------------- the log

def read_log(path: str) -> list[dict]:
    """The records of an observations log, in the order they were written (a line that is not a JSON object is skipped)."""
    found = []
    try:
        with open(path, errors='replace') as handle:
            for line in handle:
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if isinstance(record, dict):
                    found.append(record)
    except OSError:
        pass
    return found


def tools_of(table: dict) -> list[str]:
    value = table.get('acceptance_tools') if isinstance(table, dict) else None
    return [item for item in value if isinstance(item, str)] if isinstance(value, list) else []


def allowed(argv: list[str], tools: list[str]) -> bool:
    """Whether the command starts with one of the prefixes (compared word by word, so `sh a.sh` does not allow `sh a.sh.bak`)."""
    for tool in tools:
        try:
            words = shlex.split(tool)
        except ValueError:
            continue
        if words and argv[:len(words)] == words:
            return True
    return False


# ---------------------------------------------------------------- observe

def run_on_host(argv: list[str], cwd: str | None, environ: dict, minutes: int) -> tuple[str, int | None]:
    """(output, exit) of the command run on the host; the exit is None when it was stopped after `minutes`."""
    try:
        process = subprocess.Popen(argv, cwd=cwd, env=environ, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                   errors='replace', start_new_session=True)
    except OSError as error:
        return f'the command could not be started: {error.strerror or error}', 127
    try:
        out, _ = process.communicate(timeout=minutes * 60)
        return out, process.returncode
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except OSError:
            process.kill()
        out, _ = process.communicate()
        return (out or '') + f'\n(no end after {minutes} minutes, acceptor_minutes; the command was stopped)', None


def observe(name: str, argv: list[str], tools: list[str], minutes: int, environ: dict, cwd: str | None = None, cfg=None) -> tuple[int, list[str]]:
    """(exit status, lines to print): runs the command and records it. 2 when the command is not allowed or there is nothing to record into.
    With `cfg` (the loaded configuration) a project whose `[container] applies` has `observe` gets the command run in its container
    (pangoloop/containers.py), as a shell line; the observation then has the container's record as `container`."""
    log = environ.get('PANGOLOOP_OBSERVATIONS')
    if not log:
        return 2, ['pangoloop task observe: PANGOLOOP_OBSERVATIONS is not set; an observation is made only by the acceptor of a run, which the engine starts. If you are the acceptor, this `pangoloop` is not the engine\'s launcher for your session: call the launcher by the full path named in your instructions']
    if not ID.fullmatch(name):
        return 2, [f'pangoloop task observe: the id {name!r} must be letters, digits, dots, dashes and underscores (at most 40), such as `1a`']
    if not argv:
        return 2, ['pangoloop task observe: no command after `--`']
    if not allowed(argv, tools):
        listed = [f'  {tool}' for tool in tools] or ['  (none: the project sets no `[tasks] acceptance_tools`)']
        return 2, ['pangoloop task observe: this command does not start with an allowed one; the allowed command prefixes are:'] + listed
    if any(record.get('id') == name for record in read_log(log)):
        return 2, [f'pangoloop task observe: the id {name!r} is already in the log; every observation has an id of its own']
    started = round(time.time())
    began = time.time()
    code: int | None
    box = None
    boxed = containers.maybe_run(cfg, 'observe', shlex.join(argv), cwd or os.getcwd(), environ, minutes * 60,
                                 environ.get('PANGOLOOP_RUN') or 'observe') if cfg is not None else None
    if boxed is not None:   # the command ran in the project's container; its output is one stream
        code, out, _, box = boxed
        if code == containers.TIMEOUT_EXIT:
            code = None
            out = (out or '') + f'\n(no end after {minutes} minutes, acceptor_minutes; the command was stopped)'
    else:
        out, code = run_on_host(argv, cwd, environ, minutes)
    out = out or ''
    seconds = round(time.time() - began, 1)
    record = {'id': name, 'command': shlex.join(argv), 'exit': code, 'seconds': seconds, 'output': '\n'.join(out.splitlines()[-TAIL_LINES:]),
              'started': started}
    if box is not None:
        record['container'] = box
    try:
        with open(log, 'a') as handle:
            handle.write(json.dumps(record) + '\n')
    except OSError as error:
        return 2, [f'pangoloop task observe: the observation could not be recorded in {log}: {error.strerror}']
    lines = out.rstrip('\n').split('\n') if out.strip() else []
    return 0, lines + [f'observation {name}: exit {"none (stopped)" if code is None else code}, {seconds} s']


def main(argv: list[str]) -> int:
    """`pangoloop task observe <id> -- <command...>`: argv[0] is the word `observe`."""
    rest = argv[1:]
    if '--' not in rest or not rest or rest[0] == '--' or rest.index('--') != 1:
        print('usage: pangoloop task observe <id> -- <command...>', file=sys.stderr)
        return 2
    name, command = rest[0], rest[2:]
    root = os.environ.get('PANGOLOOP_REPO') or os.environ.get('PANGOLOOP_PROJECT') or project.find(os.getcwd())
    table = project.read_table(root, 'tasks') if root else {}
    minutes = table.get('acceptor_minutes') if isinstance(table.get('acceptor_minutes'), int) else MINUTES
    try:
        cfg = config.load(dict(os.environ), check_engine=False)
    except SystemExit:
        cfg = None   # a configuration the engine cannot read: the command runs on the host, as before
    code, lines = observe(name, command, tools_of(table), minutes, dict(os.environ), cfg=cfg)
    for line in lines:
        print(line, file=sys.stderr if code == 2 else sys.stdout)
    return code


# ---------------------------------------------------------------- what the card gives the acceptor

def title_of(item) -> str:
    """The first line of a requirement without its tag."""
    return re.sub(r'^\[\w+\][ \t]*', '', item.text.split('\n')[0]).strip()


def item_text(item) -> str:
    """The whole text of a requirement (its continuation lines too) without its tag."""
    return re.sub(r'^\[\w+\][ \t]*', '', item.text).strip().replace('\n', '\n    ')


def item_block(items) -> str:
    return '\n'.join(f'Requirement {item.number} ({item.kind}): ' + item_text(item) for item in items)


def tools_text(tools: list[str], minutes: int, launcher: str | None = None) -> str:
    text = ('You may run a command only through `pangoloop task observe <id> -- <command...>`, and only a command that starts with one of these '
            f'prefixes: ' + '; '.join(f'`{tool}`' for tool in tools) + f'. The id is yours: letters, digits, dots, dashes, at most 40, never used twice (for '
            f'example `2a`). The command runs in your current folder, with no shell (the words after `--` are the program and its arguments), '
            f'for at most {minutes} minutes; the engine keeps its exit code and the last {TAIL_LINES} lines of its output, and prints the output. '
            'Anything you read or run in another way is not an observation and the engine will not accept it.')
    if launcher:   # the bare name `pangoloop` may find another installation first on the PATH of the terminal: the launcher always records
        text += (f' If `pangoloop` answers that PANGOLOOP_OBSERVATIONS is not set, another `pangoloop` came first on your PATH: write the same '
                 f'line with the engine\'s own launcher, `{launcher} task observe <id> -- <command...>`, which is the same command and records the observation.')
    return text


def scenario_prompt(items, tools: list[str], minutes: int, scratch: str, refusal: str = '', launcher: str | None = None) -> str:
    text = ('You are the independent acceptor of a change to a product. You have not seen the work and you do not review code. '
            'You decide, by looking at the running product, whether each requirement below is met.\n\n'
            'In this step do not read the tests and do not read the diff of the change; work from the requirements and from the product '
            'as you find it.\n\nThe requirements:\n' + item_block(items) + '\n\n' + tools_text(tools, minutes, launcher) + '\n\n'
            f'Your task now is only to write the scenario: the file {scratch}/scenario.md. For each requirement write a section '
            'that starts with the heading `## Requirement <n>` (n is its number), then the steps, the exact `pangoloop task observe` commands '
            'you will run, and what a result must show for the requirement to count as met. Run nothing yet. '
            'Requirements ' + ', '.join(str(item.number) for item in items) + ' need a section.\n')
    if refusal:
        text += '\nYour previous answer was refused by the engine, and you are asked again:\n' + refusal + '\n'
    return text


def scenario_faults(text: str, numbers: list[int]) -> list[str]:
    """What is wrong with the text of scenario.md (None as the text: the file is missing)."""
    if text is None or not text.strip():
        return ['the file scenario.md does not exist or is empty in the scratch folder']
    faults = []
    for number in numbers:
        section = scenario_section(text, number)
        if section is None:
            faults.append(f'it has no section that starts with `## Requirement {number}`')
        elif 'observe' not in section:
            faults.append(f'the section of requirement {number} names no `pangoloop task observe` command')
    return faults


def scenario_section(text: str, number: int) -> str | None:
    """The part of scenario.md from `## Requirement <n>` to the next heading of that kind, or None."""
    heads = list(re.finditer(r'(?im)^#{1,6}[ \t]*requirement[ \t]+(\d+)\b.*$', text))
    for index, head in enumerate(heads):
        if int(head.group(1)) == number:
            end = heads[index + 1].start() if index + 1 < len(heads) else len(text)
            return text[head.start():end].strip()
    return None


def run_prompt(items, scenario: str, tools: list[str], minutes: int, scratch: str, diff: str, refusal: str = '', launcher: str | None = None) -> str:
    text = ('You are the independent acceptor of a change to a product. You have not seen the work. You decide, by looking at the running '
            'product, whether each requirement below is met.\n\nThe requirements:\n' + item_block(items) + '\n\n' + tools_text(tools, minutes, launcher)
            + f'\n\nYour scenario, which you wrote earlier:\n<<<SCENARIO\n{scenario.strip()}\nSCENARIO>>>\n\n'
            f'The change is in the file {diff} (the output of `git diff` against the base), so that you can find where to look; a verdict is '
            'never decided by reading it. Run your scenario, only through `pangoloop task observe`. If a step cannot be done, say `cannot check` '
            f'for that requirement and why. Your scratch folder is {scratch}.\n\n'
            'End your answer with one line for each requirement, in this form and no other:\n'
            '`VERDICT <n>: met | not met | cannot check | seen — observation <id>[, <id>...] — <one sentence of what the output showed>`\n'
            'Use `seen` for a `judged` requirement (you only look at it and say what you saw; the owner decides it), and `met` or `not met` for an '
            '`interface` one. A `met`, `not met` or `seen` needs the id of at least one observation whose output you read, and the sentence says '
            'what that output showed, not what the code contains.\n')
    if refusal:
        text += '\nYour previous answer was refused by the engine, and you are asked again:\n' + refusal + '\n'
    return text


def keep_prompt(items, scenario: str, tools: list[str], places: list[str], checks: list[str], refusal: str = '') -> str:
    text = ('The requirements below were observed and found met, with the scenario that follows. Turn that scenario into test files of this '
            'project, so that the next change is held to it.\n\nThe requirements:\n' + item_block(items)
            + f'\n\nThe scenario:\n<<<SCENARIO\n{scenario.strip()}\nSCENARIO>>>\n\n'
            'Write NEW files only, in these places and nowhere else: ' + ', '.join(f'`{place}`' for place in places) + '. Look at the existing tests '
            'that drive the same commands (' + '; '.join(f'`{tool}`' for tool in tools) + ') and write yours in their style. You may read '
            'any file. Do not change an existing file. ' + ('The project\'s checks, which must pass with your files in place: '
            + '; '.join(f'`{check}`' for check in checks) + '.' if checks else ''))
    if refusal:
        text += '\n\nYour previous answer was refused by the engine, and you are asked again:\n' + refusal + '\n'
    return text


def judge_prompt(blocks: list[str], diff: str, refusal: str = '') -> str:
    text = ('You are the judge of a requirement that an independent acceptor found not met. For each requirement below decide who is wrong: '
            'the code of the change (`code`: the requirement is real and the product does not meet it) or the check (`check`: the acceptor '
            'looked at the wrong thing, ran something that cannot show the requirement, or the requirement is met as written). '
            f'The change is in the file {diff}. You change nothing.\n\n' + '\n\n'.join(blocks)
            + '\n\nEnd your answer with one line for each requirement, in this form and no other:\n'
            '`RULING <n>: code | check — <reason in one or two sentences>`\n')
    if refusal:
        text += '\nYour previous answer was refused by the engine, and you are asked again:\n' + refusal + '\n'
    return text


def repair_task(blocks: list[str]) -> str:
    return ('An independent acceptor looked at the running product and found requirements of the card not met; a judge ruled that the code is '
            'wrong. Change the code so that each is met, under the rules of the task statement. For each, the requirement, the observation '
            'and the judge\'s reason:\n\n' + '\n\n'.join(blocks) + '\n')


# ---------------------------------------------------------------- the answers

def parse_verdicts(answer: str) -> dict[int, dict]:
    """{requirement number: {verdict, ids, sentence}} from the VERDICT lines of an answer (the last line of a number wins)."""
    found: dict[int, dict] = {}
    for line in answer.splitlines():
        match = VERDICT_LINE.match(line)
        if not match:
            continue
        rest = match.group(3).strip()
        parts = [part.strip() for part in re.split(r'[ \t]*' + DASH + r'[ \t]*', rest.lstrip('—–- \t'), maxsplit=1)] if rest else []
        ids: list[str] = []
        sentence = ''
        if parts:
            head = re.match(r'(?i)^observations?[ \t:]*(.*)$', parts[0])
            if head:
                ids = [word for word in re.split(r'[ \t,;]+', head.group(1).strip()) if ID.fullmatch(word) and word.lower() != 'none']
                sentence = parts[1] if len(parts) > 1 else ''
            else:
                sentence = ' '.join(parts)
        found[int(match.group(1))] = {'verdict': match.group(2).lower(), 'ids': ids, 'sentence': sentence.strip()}
    return found


def verdict_problem(number: int, kind: str, verdict: dict, log: dict) -> str | None:
    """Why one verdict line is refused, or None. `log`: id -> record, of the observations that may be cited."""
    word = verdict['verdict']
    if kind == 'interface' and word == 'seen':
        return f'requirement {number} is an `interface` one: say met, not met or cannot check, not seen'
    if kind == 'judged' and word in ('met', 'not met'):
        return f'requirement {number} is a `judged` one: say seen (what you saw) or cannot check, not {word}'
    if word == 'cannot check':
        return None
    if not verdict['ids']:
        return f'requirement {number}: `{word}` needs the id of an observation (`observation <id>`)'
    for each in verdict['ids']:
        record = log.get(each)
        if record is None:
            return f'requirement {number}: there is no observation {each!r} of this step in the log'
        if record.get('exit') is None or not str(record.get('output') or '').strip():
            return f'requirement {number}: observation {each} has no exit code or no output, so it shows nothing'
    sentence = verdict['sentence']
    if not sentence:
        return f'requirement {number}: the verdict has no sentence of what the observation showed'
    if CODE_ONLY.match(sentence) and not OBSERVED.search(sentence):
        return f'requirement {number}: the sentence says what the code contains; say what the output of the observation showed'
    return None


def check_verdicts(answer: str, kinds: dict[int, str], log: list[dict]) -> tuple[dict[int, dict], list[str]]:
    """(verdicts for the numbers of `kinds` ({number: interface|judged}), the faults to give back). A judged item that has no valid line
    is recorded `not seen`, never refused; every interface item must have a valid line."""
    found = parse_verdicts(answer)
    by_id = {record.get('id'): record for record in log}
    out: dict[int, dict] = {}
    faults: list[str] = []
    for number, kind in sorted(kinds.items()):
        verdict = found.get(number)
        problem = f'requirement {number} has no VERDICT line' if verdict is None else verdict_problem(number, kind, verdict, by_id)
        if problem is None:
            out[number] = verdict
        elif kind == 'judged':
            out[number] = {'verdict': 'not seen', 'ids': [], 'sentence': problem}
        else:
            faults.append(problem)
    for number in sorted(set(found) - set(kinds)):
        faults.append(f'there is no requirement {number} to give a verdict on')
    return out, faults


def parse_rulings(answer: str) -> dict[int, dict]:
    found: dict[int, dict] = {}
    for line in answer.splitlines():
        match = RULING_LINE.match(line)
        if match:
            found[int(match.group(1))] = {'ruling': match.group(2).lower(), 'reason': match.group(3).strip()}
    return found


def ruling_faults(answer: str, numbers: list[int]) -> tuple[dict[int, dict], list[str]]:
    found = parse_rulings(answer)
    faults = [f'requirement {number} has no line `RULING {number}: code | check — <reason>`' for number in numbers if number not in found]
    return {number: found[number] for number in numbers if number in found}, faults


# ---------------------------------------------------------------- the record

def worker_totals(records: list[dict]) -> dict:
    """Seconds, tokens and cost of some workers, from their records (a cost or a token count nobody reported stays None)."""
    tokens: dict = {}
    for record in records:
        for key, value in (record.get('usage') or {}).items():
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                tokens[key] = tokens.get(key, 0) + value
    costs = [record['cost_usd'] for record in records if isinstance(record.get('cost_usd'), (int, float))]
    return {'workers': [record.get('worker') for record in records], 'seconds': round(sum(float(record.get('seconds') or 0) for record in records)),
            'tokens': tokens or None, 'cost_usd': round(sum(costs), 6) if costs else None}


def summary_of(items: list[dict]) -> dict:
    kinds = [(item.get('kind'), item.get('verdict')) for item in items]
    return {'met': sum(1 for kind, word in kinds if kind == 'interface' and word == 'met'),
            'not_met': sum(1 for kind, word in kinds if kind == 'interface' and word == 'not met'),
            'cannot_check': sum(1 for kind, word in kinds if kind == 'interface' and word == 'cannot check'),
            'for_owner': sum(1 for kind, _ in kinds if kind == 'judged')}


def summary_line(data: dict) -> str:
    found = data.get('summary') or summary_of(data.get('items') or [])
    return (f"acceptance: met {found.get('met', 0)}, not met {found.get('not_met', 0)}, cannot check {found.get('cannot_check', 0)}, "
            f"for the owner {found.get('for_owner', 0)}")


def record_of(folder: str) -> dict | None:
    """`acceptance.json` of a run folder, or None for a run that had no acceptor."""
    try:
        with open(os.path.join(folder, 'acceptance.json')) as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and isinstance(data.get('items'), list) else None


def record_lines(data: dict | None) -> list[str]:
    if not data:
        return []
    lines = [summary_line(data)]
    for item in data.get('items') or []:
        seen = ', '.join(f"{each.get('id')} (exit {each.get('exit')})" for each in item.get('observations') or []) or 'none'
        ruled = f"; judge: {item['ruling']['ruling']}" if item.get('ruling') else ''
        lines.append(f"  requirement {item.get('item')} ({item.get('kind')}): {item.get('verdict')}{ruled}"
                     + ('; repaired' if item.get('repaired') else '') + f"; observations {seen}")
    return lines
