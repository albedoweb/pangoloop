"""The stages of one task, each a command a person or a program runs by hand (December 3, 2026):

    pangoloop task check  <task file>
    pangoloop task plan   <task file> [--stage seal|run] [--base <commit>] [--attempt N]
    pangoloop task read   <task file>
    pangoloop task seal   <task file> [--base <commit>] [--from <folder>] [--replace] [--detach]
    pangoloop task run    <task file> [--base <commit>] [--attempt N] [--detach]
    pangoloop task finish <run name> [--replace]

A task is a file (pangoloop/tasks.py). The project says what its plans need in `[tasks]` of `pangoloop.toml` (the checks, how
the tests compile, where hidden tests are put, the command that runs them), and keeps plan templates in `.pangoloop/templates/`
(pangoloop/example_templates.py). Every stage here is a function that returns an `Outcome` (the exit status, the lines to say,
the facts) and prints nothing itself, so that a loop over many tasks can call the same functions; the command line is a thin layer
at the end. The engine's own output (the lines of a run) goes straight to the standard output of the process that started it.

What each stage leaves in the project, and takes away (nothing here writes to the project folder's files, index or HEAD):

  seal (code)        a run `seal-<id>-r<revision>` writes the hidden tests in a workspace of its own. When it is verified, the
                     files it added under the hidden folder go into the sealed store under the key `<id>-r<revision>` (with the
                     base commit beside them), and every trace that holds their text is taken out of the project: the workspace,
                     the result branch and the node branches and refs of the run, and the run folder, which moves into the store
                     (its transcripts hold the tests). The record of runs is synced first and says `sealed=moved`. A run that is not
                     verified seals nothing and leaves no trace in the project either (`sealed=discarded`; its run folder moves into the store
                     under `failed-seals/<id>-r<revision>-<UTC time>/`, the last 5 of each task, where workers cannot read it).
  seal --from        no run: the files of a folder are checked on a copy of the base (they compile, and the hidden command fails)
                     and sealed as if they were written into the hidden folder.
  seal (experiment)  no run: the work seeds and the held-out seeds are drawn; the held-out ones are sealed as one file, the work
                     seeds are printed and kept in the key's manifest, so that `run` puts them into the plan.
  run                an isolated run `task-<id>-r<revision>` (`-a<N>` for an attempt N above 1) whose result is ONE commit on the
                     branch `task/<id>-r<revision>` (same ending). The run folder stays (it is the record); the workspace of a
                     verified run is removed, that of a run that is not verified stays for a look.
"""
import copy
import dataclasses
import io
import json
import os
import random
import re
import shutil
import subprocess
import sys
import textwrap
import threading
import tempfile
import types

import pangoloop
from pangoloop import acceptor, config, costs, measure, killpoint, lifecycle, paths, project, projectenv, resume, sealed, sparse, status, store, tasks, timing

HELD_OUT_FILE = 'held-out-seeds.txt'     # the one file of an experiment's sealed set
READS_FOLDER = '.task-reads'             # under the runs folder: what `task read` kept (a name that starts with a dot is no run)
OUTCOME_LINE = re.compile(r'^PANGOLOOP-OUTCOME: (met|missed)[ \t]*$', re.M)
# the places of a template that need a setting of `[tasks]`: place -> setting
SETTING_OF = {'checks': 'checks', 'checks_script': 'checks', 'hidden_command': 'hidden_command', 'hidden_dir': 'hidden_tests'}
EXAMPLE_OF = {'checks': 'checks = ["python3 -m unittest"]', 'hidden_command': 'hidden_command = "python3 -m unittest discover -s tests/hidden"',
              'hidden_tests': 'hidden_tests = "tests/hidden"'}
EXCLUSIVE_FIELD = '- exclusive: {{task.exclusive_names}}'
NO_COMPILE = 'echo "tests_compile is not set in [tasks]: nothing is compiled; a test that does not compile fails the hidden command"'
TEMPLATE_OF = {('code', 'run'): 'code.md', ('code', 'seal'): 'code-seal.md', ('experiment', 'run'): 'experiment.md'}
SIMPLE_TEMPLATE = 'code-simple.md'   # the run template of a code task whose `seal` is `off` (no sealed tests, so no node for them)


class StageError(Exception):
    """A stage that cannot go on, with the sentences that say why and what to do; `code` is the exit status."""

    def __init__(self, lines, code: int = 2) -> None:
        self.lines = [lines] if isinstance(lines, str) else list(lines)
        self.code = code
        super().__init__('\n'.join(self.lines))


class NotProven(StageError):
    """The start was refused because `[isolation] mode = "required"` and a route has no fresh canary PASS. NOT a failure: nothing was started,
    no attempt counts, and the queue tries again at a later pass. Its exit status is `isolation.REFUSED_CODE` (75)."""

    def __init__(self, lines) -> None:
        from pangoloop import isolation
        super().__init__(lines, isolation.REFUSED_CODE)


def seal_mode(task: tasks.Task, settings: dict) -> str:
    """`full` or `off`: the card's `seal:` wins over the project's `[tasks] seal` (default `full`). An experiment is always `full`."""
    if task.type == 'experiment':
        return 'full'
    return getattr(task, 'seal', None) or settings.get('seal') or 'full'


def drop_node(plan: str, node_id: str) -> str:
    """The plan without the node `node_id`; the nodes that depended on it depend on what it depended on."""
    lines = plan.split('\n')
    start = next((index for index, line in enumerate(lines) if line.strip() == f'### {node_id}'), None)
    if start is None:
        return plan
    end = next((index for index in range(start + 1, len(lines)) if lines[index].startswith('## ') or lines[index].startswith('### ')), len(lines))
    own = next((line for line in lines[start:end] if line.startswith('- depends_on:')), '- depends_on: none')
    inherited = [item.strip() for item in own.split(':', 1)[1].split(',') if item.strip() and item.strip() != 'none']
    kept = lines[:start] + lines[end:]
    for index, line in enumerate(kept):
        if line.startswith('- depends_on:'):
            deps = [item.strip() for item in line.split(':', 1)[1].split(',') if item.strip() and item.strip() != 'none']
            if node_id in deps:
                merged: list = []
                for item in deps:
                    for name in (inherited if item == node_id else [item]):
                        if name not in merged:
                            merged.append(name)
                kept[index] = '- depends_on: ' + (', '.join(merged) if merged else 'none')
    return '\n'.join(kept)


def without_sealed_steps(plan: str) -> str:
    """The plan with the steps that run the sealed set taken out of every `- STEPS:` line (a task with no sealed tests has none to run)."""
    out = []
    for line in plan.split('\n'):
        if line.startswith('- STEPS:') and 'sealed run' in line:
            kept = [step for step in line.split(':', 1)[1].split(' ; ') if 'sealed run' not in step]
            line = '- STEPS:' + ' ' + ' ; '.join(step.strip() for step in kept)
        out.append(line)
    return '\n'.join(out)


def sealed_tests_of(ctx: 'Context') -> bool:
    """The task has sealed tests (a key exists, or the project names hidden tests and the task is no experiment): its stages are gated."""
    if seal_mode(ctx.task, ctx.cfg.tasks) == 'off':
        return False
    return key_exists(ctx.key) or (ctx.task.type != 'experiment' and bool(ctx.cfg.tasks.get('hidden_tests') or ctx.cfg.tasks.get('hidden_command')))


def isolation_code() -> int:
    from pangoloop import isolation
    return isolation.REFUSED_CODE


def stage_gate(ctx: 'Context', plan_text: str = '') -> None:
    """Raises NotProven under `required` when a route is not proven and the stage is a task's with sealed tests (or the plan has a sealed
    check); under `warn` the sentences go to the error output."""
    from pangoloop import isolation
    sentences, refused = isolation.start_gate(ctx.cfg, ctx.root, plan_text, force=sealed_tests_of(ctx))
    if refused:
        raise NotProven(sentences + ['nothing was started'])
    for sentence in sentences:
        print(sentence, file=sys.stderr, flush=True)


@dataclasses.dataclass
class Outcome:
    code: int
    lines: list
    facts: dict = dataclasses.field(default_factory=dict)


# ---------------------------------------------------------------- the project and the task

@dataclasses.dataclass
class Context:
    root: str
    task: tasks.Task
    cfg: config.Config
    key: str

    @property
    def runs(self) -> str:
        return paths.runs_folder()


def project_root() -> str:
    root = os.environ.get('PANGOLOOP_PROJECT', '').strip() or project.find()
    if not root:
        raise StageError('pangoloop: no project here: there is no pangoloop.toml in this folder or above it. Run `pangoloop init` '
                         'in the repository, or name the project with --project')
    return root


_TASKS: dict = {}   # path -> (modification time in ns, size, the parsed Task): a file is parsed once per state of the file
_TASKS_LOCK = threading.Lock()


def load_task(path: str) -> tasks.Task:
    """The task in the file. The parse is kept in this process by the file's path, modification time (ns) and size, so a long-lived
    process (the dispatcher, the page server) reads each task file once while it does not change; every caller gets a copy of its own.
    A file that is not a sound task is parsed again each time (it raises)."""
    try:
        info = os.stat(path)
        key = (info.st_mtime_ns, info.st_size)
        with _TASKS_LOCK:
            hit = _TASKS.get(path)
        if hit is not None and hit[0] == key:
            return copy.deepcopy(hit[1])
        with open(path) as handle:
            task = tasks.parse(handle.read(), path)
    except OSError as error:
        raise StageError(f'cannot read {error.filename}: {error.strerror}') from None
    with _TASKS_LOCK:
        if len(_TASKS) > 2000:
            _TASKS.clear()
        _TASKS[path] = (key, copy.deepcopy(task))
    return task


def no_place_for_new_tests(root: str, task: tasks.Task, cfg: config.Config) -> str | None:
    """The sentence when a code task leaves the node that writes the visible tests (new files only, its scope enforced) with no path
    where a new file may go: every `write_scope` entry is a file that exists at HEAD, and no `new_tests` place is given."""
    if task.type != 'code' or tasks.expand_new_tests(task, cfg.tasks):
        return None
    for entry in task.write_scope:
        probe = entry.strip().rstrip('/') if entry.strip().endswith('/') else entry.strip()
        if entry.strip().endswith('/') or re.search(r'[*?\[]', probe):
            return None
        done = git(root, 'cat-file', '-t', f'HEAD:{probe.lstrip("./")}')
        if done.returncode or done.stdout.decode().strip() != 'blob':
            return None   # a folder, or a path that does not exist yet: a new file may go there
    return (f'{task.path or "the task"}: `write_scope` names only files that exist ({", ".join(task.write_scope)}), so the node that writes '
            'the visible tests (new files only) has no path where a new file may go. Give the places for them: the header field '
            '`new_tests: ["tests/{id}_*.rs"]` for this task, or `new_tests = ["tests/{id}_*.rs"]` under `[tasks]` in pangoloop.toml for every '
            'task (`{id}` is the task\'s id), or add a folder for new tests to `write_scope`')


def no_acceptance_tools(task: tasks.Task, cfg: config.Config) -> str | None:
    """The sentence when a card has `[interface]` requirements and the project names no command the acceptor may run."""
    numbers = [str(item.number) for item in task.criteria if item.kind == 'interface']
    if not numbers or cfg.tasks.get('acceptance_tools'):
        return None
    return (f'{task.path or "the task"}: requirement{"s" if len(numbers) > 1 else ""} {", ".join(numbers)} {"are" if len(numbers) > 1 else "is"} '
            '`[interface]`, which an independent acceptor observes, but the project names no command it may run. Set `acceptance_tools = '
            '["<command prefix>", ...]` under `[tasks]` in pangoloop.toml (the prefixes of the commands that start the product and look at it), or '
            'write the requirement as a plain criterion')


def path_in_excluded(task: tasks.Task, cfg: config.Config) -> str | None:
    """The sentence when a header field of the task (`write_scope`, `new_tests`, `read_also`) names a path inside `[paths] trees_exclude`
    (all the offending paths of a field in one sentence; the fields one after another). None without the setting or without such a path."""
    excluded = list(getattr(cfg, 'trees_exclude', None) or [])
    if not excluded:
        return None
    sentences = []
    for field, entries in (('write_scope', task.write_scope), ('new_tests', tasks.expand_new_tests(task, {})), ('read_also', task.read_also)):
        sentences += sparse.scope_faults(f'task {task.id}', field, list(entries or []), excluded)
    if task.type == 'experiment':
        folder = f'{config.reports_folder(cfg.tasks)}/{task.id}/'
        inside = sparse.entry_inside(folder, excluded)
        if inside:
            sentences.append(f'task {task.id}: the report folder `{folder}` of this experiment lies in `{inside}`, which [paths] trees_exclude leaves out '
                             f'of every tree. The engine puts the report of an experiment task in `<reports>/<task id>/` and adds that folder to the '
                             f'work node\'s write scope, so the run could not start. Name another folder with `reports = "..."` under `[tasks]` in '
                             f'pangoloop.toml, or take `{inside}` out of `trees_exclude`')
    return ' '.join(sentences) or None


def widened(task: tasks.Task, extra_scope: list | None) -> tasks.Task:
    """The task with `extra_scope` (paths the coordinator allowed by `queue rule --allow-write`) added to its write scope; the card is not changed."""
    if extra_scope:
        task.write_scope = list(task.write_scope) + [path for path in extra_scope if path not in task.write_scope]
    return task


def widen_run_plan(folder: str, card_scope: list, paths: list) -> list[str]:
    """`queue rule --allow-write` on a task whose run is stopped on a request: the `write_scope` line of each node that starts with the card's scope, and
    that the run did not accept yet, gets `paths` added, in the run's `plan.source.md` (the file a resume reads; it makes `plan.md` from it again) and in
    `plan.md`. An accepted node is left as it is, so the resume's guard on accepted nodes does not trip. The ids of the nodes changed."""
    nodes = (resume.read_state(folder) or {}).get('nodes') or {}
    prefix = '- write_scope: ' + ', '.join(card_scope)
    found: list[str] = []
    for name in (resume.SOURCE_FILE, 'plan.md'):
        path = os.path.join(folder, name)
        if not os.path.isfile(path):
            continue
        with open(path) as handle:
            lines = handle.read().split('\n')
        current, changed = None, []
        for number, line in enumerate(lines):
            heading = re.match(r'^### (\S+)\s*$', line)
            if heading:
                current = heading.group(1)
            elif current and line.startswith(prefix) and (nodes.get(current) or {}).get('status') != 'accepted':
                have = [item.strip() for item in line[len('- write_scope: '):].split(',')]
                add = [item for item in paths if item not in have]
                if add:
                    lines[number] = line.rstrip() + ', ' + ', '.join(add)
                    changed.append(current)
        if changed:
            temp = path + '.tmp'
            with open(temp, 'w') as handle:
                handle.write('\n'.join(lines))
            os.replace(temp, path)
        found = found or changed
    return found


def prepare(task_path: str, extra_scope: list | None = None) -> Context:
    """The task, parsed and checked, and the project's settings. The project's folders are put into the environment (as the
    command line does), so that the checks of a plan find the roles. `extra_scope`: paths added to the write scope (`queue rule --allow-write`)."""
    task = widened(load_task(task_path), extra_scope)
    root = project_root()
    project.apply(root)
    ctx = Context(root, task, config.load(), f'{task.id}-r{task.revision}')
    fault = no_place_for_new_tests(root, task, ctx.cfg) or path_in_excluded(task, ctx.cfg) or no_acceptance_tools(task, ctx.cfg)
    if fault:
        raise tasks.TaskError([fault])
    return ctx


def git(cwd: str, *args: str, data: bytes | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(['git', '-c', 'core.quotepath=off', *args], cwd=cwd, capture_output=True, input=data)


def commit_of(root: str, rev: str | None) -> str:
    """The commit `rev` names in the project (default HEAD), or a refusal."""
    done = git(root, 'rev-parse', '--verify', '-q', f'{rev or "HEAD"}^{{commit}}')
    text = done.stdout.decode().strip()
    if done.returncode or not text:
        raise StageError(f'git does not know {rev or "HEAD"!r} as a commit in {root}; give a commit, a branch or a tag with --base')
    return text


def missing_branch(root: str, name: str, source: str = 'queue') -> str | None:
    """None when the branch `name` exists in the project; else the sentence that says what is true: the branch does not exist, the
    branches that do (five at most) and the setting to change. `source` is `queue` (it is `[queue] main_branch`) or `into`
    (`task merge --into`). One sentence for the queue's status, `submit`, `serve` and the merge stage."""
    if git(root, 'show-ref', '--verify', '-q', f'refs/heads/{name}').returncode == 0:
        return None
    listed = git(root, 'for-each-ref', '--sort=refname', '--format=%(refname:short)', 'refs/heads').stdout.decode().split()
    shown = ', '.join(listed[:5]) + (f' (and {len(listed) - 5} more)' if len(listed) > 5 else '') if listed else 'none: the repository has no branch yet'
    where = 'of `[queue] main_branch`' if source == 'queue' else 'named by `--into`'
    return (f'the branch `{name}` {where} does not exist in this repository; the branches that do: {shown}. Set `main_branch` under '
            '`[queue]` in pangoloop.toml to one of them (`task merge --into <branch>` names one for a single merge)')


def store_folder() -> str:
    """Where the store is, made or not: asking whether a key exists must not leave a store behind (`seal` makes it when it puts)."""
    return sealed.store_info(sealed.project_root())[0]


def key_exists(key: str) -> bool:
    return sealed.key_state(store_folder(), key) != 'gone'


def manifest_notes(key: str) -> dict:
    notes = sealed.read_manifest(store_folder(), key).get('notes')
    return notes if isinstance(notes, dict) else {}


# ---------------------------------------------------------------- the plan from a template

def effective_tests_compile(task: tasks.Task, settings: dict) -> str | None:
    """The compile command for this task: its header's `tests_compile:` (`none`: no command), else `[tasks] tests_compile`, else None."""
    if task.tests_compile is not None:
        return None if task.tests_compile.strip().lower() == 'none' else task.tests_compile.strip()
    return settings.get('tests_compile') or None


def extras(task: tasks.Task, cfg: config.Config, work_seeds: list | None = None) -> dict:
    """The places a template may use besides the task's own (see pangoloop/example_templates.py). A place that needs a setting
    the project has not made is simply absent here; `make_plan` refuses it with a sentence that names the setting."""
    settings = cfg.tasks
    found = {'sealed_key': f'{task.id}-r{task.revision}', 'work_category': 'ui' if task.ui else 'default',
             'tests_compile': effective_tests_compile(task, settings) or NO_COMPILE,
             'exclusive_names': ', '.join(task.exclusive)}
    command = effective_tests_compile(task, settings)
    may_fail = settings.get('tests_compile_on_base') == 'may-fail' and bool(command)
    shown = command or NO_COMPILE
    found['tests_compile_on_base'] = f'`~{shown}`' if may_fail else f'`{shown}`'
    found['tests_compile_verify'] = (f'run `{shown}` and read what it says. With the tests in place and the work not yet done it may fail, only '
                                     'for what the task statement says will be added' if may_fail else f'`{shown}`')
    found['tests_compile_stop'] = ('every error of the compile command on the base is about something the task statement says will be added'
                                   if may_fail else 'when the project says how, the tests compile')
    found['compile_note_writer'] = (
        ' In this project a test that uses a name the task statement says the task adds may fail to COMPILE on the base, and that compile '
        'failure is its proof: you need not reach the name in a way that compiles. The line of such a test in BASE-FAILURES.md states the '
        "compiler's own text that names the missing item, the name as the compiler prints it; never a file, a line number, or a count "
        'such as "and 24 others".' if may_fail else '')
    found['compile_note_reader'] = (
        ' A test that does not compile on the base only because it uses a name the task statement says the task adds is NOT a finding, '
        'and the tolerated compile result shown to you is expected for those tests. A compile failure for any other reason (a name the '
        'task does not add, a wrong path or import) still is a finding.' if may_fail else '')
    places = tasks.expand_new_tests(task, settings)
    found['base_failure_reason'] = settings.get('base_failure_reason', 'ask')
    found['new_tests'] = ', '.join(places) or 'nothing'
    found['visible_scope'] = ', '.join(list(task.write_scope) + places)
    if 'checks' in settings:
        found['checks'] = ' '.join(f'`{command}`' for command in settings['checks'])
        found['checks_script'] = ' ; '.join(f'run `{command}`' for command in settings['checks'])
    if 'hidden_command' in settings:
        found['hidden_command'] = settings['hidden_command']
    if 'hidden_tests' in settings:
        found['hidden_dir'] = settings['hidden_tests'] + '/'
    if seal_mode(task, settings) == 'off':   # the node that holds these places is cut from the plan (`make_plan`)
        found.setdefault('hidden_command', 'true')
        found.setdefault('hidden_dir', 'nothing')
    if task.type == 'experiment':
        line = task.lines.get('measure', 1)
        if '`' in task.measure or "'" in task.measure:
            raise tasks.TaskError([f'line {line}: `measure` has a backtick or a single quote, which cannot be put into a plan '
                                   'and a sealed check; name a script in the repository instead'])
        listed = ','.join(str(seed) for seed in work_seeds) if work_seeds else '<the work seeds: `pangoloop task seal` draws them>'
        reports = config.reports_folder(settings)
        found.update(report_dir=f'{reports}/{task.id}/', report_path=f'{reports}/{task.id}/REPORT.md', work_seeds=listed,
                     measure_work=task.measure.replace('{seeds}', listed),
                     measure_held_out=task.measure.replace('{seeds}', f'$(cat "$PANGOLOOP_SEALED_DIR/{HELD_OUT_FILE}")'))
        path = found['report_path']
        found['report_check'] = (f'test -f {path} && for s in Question Method Result "Not checked"; do grep -q "^## $s" {path} || '
                                 f'{{ echo "{path} lacks the section ## $s"; exit 1; }}; done')
    return found


def missing_settings(template: str, template_path: str, cfg: config.Config) -> list[str]:
    faults, said = [], set()
    for number, line in enumerate(template.split('\n'), 1):
        for found in tasks.PLACE.finditer(line):
            setting = SETTING_OF.get(found.group(1))
            if setting and setting not in cfg.tasks and setting not in said:
                said.add(setting)
                faults.append(f'{template_path}: line {number}: the place `{{{{task.{found.group(1)}}}}}` needs the setting `{setting}` '
                              f'in the [tasks] table of pangoloop.toml, and there is none; add a line such as `{EXAMPLE_OF[setting]}`')
    return faults


def template_path(root: str, name: str) -> str:
    return os.path.join(project.folder(root, 'templates'), name)


def without_exclusive(template: str) -> tuple[str, list[int]]:
    """The template without its `- exclusive:` line (a node field with no names is not written at all), and the line number in
    the template of each line that is left, so that a fault can name the line of the file the person edits."""
    kept = [(number, line) for number, line in enumerate(template.split('\n'), 1) if line.strip() != EXCLUSIVE_FIELD]
    return '\n'.join(line for _, line in kept), [number for number, _ in kept]


def original_lines(faults: list[str], numbers: list[int]) -> list[str]:
    """`line N` of each fault (a line of the template as it was rendered) as the line of the template file."""
    def replace(found):
        index = int(found.group(1))
        return f'line {numbers[index - 1] if 1 <= index <= len(numbers) else index}'
    return [re.sub(r'\bline (\d+)\b', replace, fault, count=1) for fault in faults]


LONG_FAULT = re.compile(r'^line (\d+): (\d+) characters, more than (\d+);')


def explain_long_lines(found: list[str], template: str, numbers: list[int] | None, task: tasks.Task, extra: dict, name: str) -> list[str]:
    """The faults of the static check of a plan, with each "line N: M characters, more than L" said further: which line of the template
    makes that plan line (the plan's lines are the template's, with a place that holds several lines making several), whether the line is as
    the package ships it or the project's own, and which place carries the most of the text when a filled place made it long."""
    from pangoloop import example_templates
    shipped_lines = set((example_templates.TEMPLATES.get(name) or '').split('\n'))
    lines = template.split('\n')
    spans, count = [], 0   # (first plan line, last plan line) of each template line
    for line in lines:
        try:
            produced = len(tasks._render(line, task, extra)[0].split('\n'))
        except tasks.TaskError:
            produced = 1
        spans.append((count + 1, count + produced))
        count += produced
    said = []
    for fault in found:
        match = LONG_FAULT.match(fault)
        if not match:
            said.append(fault)
            continue
        number = int(match.group(1))
        index = next((i for i, (first, last) in enumerate(spans) if first <= number <= last), None)
        if index is None:
            said.append(fault)
            continue
        line = lines[index]
        shown = numbers[index] if numbers and index < len(numbers) else index + 1
        places = [(len(tasks._values(task, extra).get(found_place.group(1), '')), found_place.group(1)) for found_place in tasks.PLACE.finditer(line)]
        places = [item for item in places if item[0] > 0]
        bare = len(tasks.PLACE.sub('', line))
        if name not in example_templates.TEMPLATES:
            origin = f'{name} is a template of your own'
        elif line in shipped_lines:
            origin = f'line {shown} of {name} is as the package ships it'
        else:
            origin = (f'line {shown} of {name} is not the shipped line (`pangoloop task templates --diff {name}` shows how the file differs; '
                      f'`--write-differing` takes the shipped file)')
        if places and max(places)[0] >= 0.4 * int(match.group(2)):
            origin += f'; the place `{{{{task.{max(places)[1]}}}}}` fills {max(places)[0]} of its characters'
        elif places:
            origin += f'; the line holds {bare} characters of its own and the places {", ".join("`{{task." + p + "}}`" for _, p in places)} add the rest'
        else:
            origin += f'; the line holds {bare} characters of its own and no place'
        said.append(f'{fault} [{origin}; split the line, with the text of a place on a line of its own]')
    return said


def missing_template_fault(name: str, path: str) -> str:
    return (f'there is no template {name} in {os.path.dirname(path)}; `pangoloop task templates --write-missing` writes the shipped '
            'ones that are missing and leaves yours as they are (or write your own)')


def require_template(ctx: 'Context', stage: str) -> None:
    """Refuses at once, before anything else is checked or started, when the template of the stage is not in the project."""
    if stage == 'seal' and ctx.task.type == 'experiment':
        return
    name = template_for(ctx.task, stage, ctx.cfg.tasks)
    path = template_path(ctx.root, name)
    if not os.path.isfile(path):
        raise tasks.TaskError([missing_template_fault(name, path)])


def role_path(root: str, name: str) -> str:
    return os.path.join(project.folder(root, 'roles'), f'{name}.md')


def shipped_roles() -> list[str]:
    """The roles the shipped templates name, in the order of first use."""
    from pangoloop import example_templates
    found: list[str] = []
    for body in example_templates.TEMPLATES.values():
        for line in body.split('\n'):
            if line.startswith('- role:') and line.split(':', 1)[1].strip() not in found and '{{' not in line:
                found.append(line.split(':', 1)[1].strip())
    return found + ['reader']   # the readers' text is a role too (`pangoloop/preflight.py`), though no template names it


CARRIES_THREE = '  (carries only three sections of a card)'


def narrow_templates(root: str) -> set[str]:
    """The names of the project's template files that cannot carry a card's other sections (Notes, any section of its own): a probe card
    with both is made into a plan through each, and its text is looked for."""
    from pangoloop import example_templates
    found = set()
    for name in example_templates.TEMPLATES:
        try:
            with open(template_path(root, name)) as handle:
                text = handle.read()
        except OSError:
            continue
        if not tasks.carries_every_section(text):
            found.add(name)
    return found


NO_REASON_FILE = '  (does not ask for BASE-FAILURES.md: the proof on the base cannot check its reason)'


def without_reason_file(root: str) -> set[str]:
    """The project's seal template, when it has one and its text does not mention the reason file or the `task base-reason` check."""
    found = set()
    try:
        with open(template_path(root, 'code-seal.md')) as handle:
            text = handle.read()
    except OSError:
        return found
    if REASON_FILE not in text or 'base-reason' not in text:
        found.add('code-seal.md')
    return found


def template_states(root: str) -> list[tuple[str, str, str, str]]:
    """(kind, name, state, path) for every shipped template and every role the templates use; state is `same`, `differs` or
    `missing`, from the text of the file against the text the package ships."""
    from pangoloop import example_roles, example_templates
    rows = []
    for kind, shipped, where in (('template', example_templates.TEMPLATES, template_path),
                                 ('role', {f'{name}.md': example_roles.ROLES[name] for name in shipped_roles() if name in example_roles.ROLES},
                                  lambda base, name: role_path(base, name[:-3]))):
        for name, body in shipped.items():
            path = where(root, name)
            try:
                with open(path) as handle:
                    state = 'same' if handle.read() == body else 'differs'
            except OSError:
                state = 'missing'
            rows.append((kind, name, state, path))
    return rows


def shipped_text(kind: str, name: str) -> str:
    from pangoloop import example_roles, example_templates
    return example_templates.TEMPLATES[name] if kind == 'template' else example_roles.ROLES[name[:-3]]


def replace_file(path: str, body: str) -> None:
    """The file whole or not at all: written beside it, then moved over it."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    temporary = path + '.writing'
    with open(temporary, 'w') as handle:
        handle.write(body)
    os.replace(temporary, path)


def templates(write_missing: bool = False, diff: str | None = None, write: list[str] | None = None, write_differing: bool = False) -> Outcome:
    """`task templates`: what the project's templates and roles are against the ones the package ships; `--write-missing` writes
    the missing ones only (a file that exists is never touched); `--diff <name>` shows how one differs; `--write <name> ...` replaces
    the named ones with the shipped text; `--write-differing` does so for every one that differs (the list is printed first).
    Nothing else writes a template, and no other command does it silently."""
    import difflib
    from pangoloop import example_roles, example_templates
    root = project_root()
    project.apply(root)
    rows = template_states(root)
    if diff:
        match = [row for row in rows if row[1] in (diff, diff + '.md')]
        if not match:
            raise StageError(f'there is no shipped template or role named {diff!r}; `pangoloop task templates` lists them')
        kind, name, state, path = match[0]
        shipped = example_templates.TEMPLATES[name] if kind == 'template' else example_roles.ROLES[name[:-3]]
        if state == 'missing':
            return Outcome(0, [f'{path} does not exist; `pangoloop task templates --write-missing` writes it'])
        with open(path) as handle:
            mine = handle.read()
        lines = list(difflib.unified_diff(shipped.splitlines(), mine.splitlines(), 'shipped', path, lineterm=''))
        return Outcome(0, lines or [f'{name} is the same as the shipped one'])
    lines = []
    if write or write_differing:
        if write_missing or (write and write_differing):
            raise StageError('use one of --write-missing, --write <name> ... and --write-differing, not several together')
        if write:
            chosen = []
            unknown = []
            for wanted in write:
                match = [row for row in rows if row[1] in (wanted, wanted + '.md')]
                if match:
                    if match[0] not in chosen:
                        chosen.append(match[0])
                else:
                    unknown.append(wanted)
            if unknown:
                raise StageError([f'there is no shipped template or role named {", ".join(repr(name) for name in unknown)}; nothing was written '
                                  '(`pangoloop task templates` lists the names)'])
        else:
            chosen = [row for row in rows if row[2] == 'differs']
            lines.append('differing from the shipped text: ' + (', '.join(row[1] for row in chosen) if chosen else 'none'))
        for kind, name, state, path in chosen:
            if state == 'same':
                lines.append(f'left as it is: the {kind} {name} is the shipped text already ({path})')
                continue
            replace_file(path, shipped_text(kind, name))
            lines.append(f'wrote the {kind} {name} ({path}); it was {state}')
        rows = template_states(root)
    if write_missing:
        for kind, name, state, path in rows:
            if state != 'missing':
                continue
            body = example_templates.TEMPLATES[name] if kind == 'template' else example_roles.ROLES[name[:-3]]
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, 'x') as handle:
                handle.write(body)
            lines.append(f'wrote the {kind} {name} ({path})')
        rows = template_states(root)
        lines.append('nothing was missing' if not lines else 'files that exist were left as they are')
    width = max(len(row[1]) for row in rows)
    narrow = narrow_templates(root)
    plain = without_reason_file(root)
    for kind, name, state, path in rows:
        lines.append(f'{kind:<9}{name:<{width}}  {state}' + (CARRIES_THREE if name in narrow else '') + (NO_REASON_FILE if name in plain and kind == 'template' else ''))
    if plain:
        lines.append(f'{", ".join(sorted(plain))}: {NO_REASON_FILE.strip()}; the seal still goes on and says the reason was not checked '
                     f'(`[tasks] base_failure_reason = "required"` would refuse it). `pangoloop task templates --diff code-seal.md` shows the shipped text')
    if narrow:
        lines.append(f'{", ".join(sorted(narrow))}: {CARRIES_THREE.strip()}; a card with Notes or another section is refused by `task check` and '
                     '`queue submit`. Put `{{task.body}}` or `{{task.other_sections}}` into the statement')
    if any(row[2] == 'differs' for row in rows):
        lines.append('`differs` is yours to keep or not: `pangoloop task templates --diff <name>` shows how; `--write <name>` replaces one with the '
                     'shipped text, `--write-differing` every one that differs')
    if any(row[2] == 'missing' for row in rows):
        lines.append('`pangoloop task templates --write-missing` writes the missing ones')
    return Outcome(0, lines)


def worker_sealed_faults(text: str, key: str, path: str) -> list[str]:
    """A node that a model session runs (a build or a review node: its VERIFY and its TASK are read and carried out by the worker)
    must not name the sealed command or the key; only acceptance and script nodes, which the engine runs itself, may. One fault
    for each such node, naming it."""
    faults, in_nodes, name, block = [], False, None, []
    nodes: list[tuple[str, list[str]]] = []
    for line in text.split('\n'):
        if line.startswith('## '):
            if name is not None:
                nodes.append((name, block))
            name, block, in_nodes = None, [], line.strip() == '## Nodes'
        elif in_nodes and line.startswith('### '):
            if name is not None:
                nodes.append((name, block))
            name, block = line[4:].strip(), []
        elif in_nodes and name is not None:
            block.append(line)
    if name is not None:
        nodes.append((name, block))
    for node, lines in nodes:
        kind = next((line.split(':', 1)[1].strip() for line in lines if line.startswith('- kind:')), '')
        if kind not in ('build', 'review'):
            continue
        body = '\n'.join(lines)
        named = [what for what, found in (('the command `pangoloop sealed`', 'pangoloop sealed' in body),
                                           (f'the sealed key `{key}`', bool(key) and key in body)) if found]
        if named:
            faults.append(f'{path}: the node `{node}` is a {kind} node, which a model session runs, and its text names '
                          f'{" and ".join(named)}; sealed checks are run by the engine, never by a worker. Put the command in an '
                          'acceptance or a script node, and leave the sealed set out of the worker\'s text')
    return faults


def make_plan(ctx: Context, name: str, work_seeds: list | None = None, base: str | None = None, template_text: str | None = None) -> str:
    """The plan text of the template `name` for the task, after the static check. TaskError with every fault. `template_text`: the engine's own
    template (the re-seal plan); `name` then only names it in a fault."""
    path = template_path(ctx.root, name)
    if template_text is not None:
        template = template_text
    else:
        try:
            with open(path) as handle:
                template = handle.read()
        except OSError:
            raise tasks.TaskError([missing_template_fault(name, path)]) from None
    off = seal_mode(ctx.task, ctx.cfg.tasks) == 'off' and name == TEMPLATE_OF.get((ctx.task.type, 'run'))
    faults = missing_settings(template, path, ctx.cfg)
    if off:   # no sealed tests: the places of the hidden node need no setting, the node is cut below
        faults = [fault for fault in faults if 'hidden_command' not in fault and 'hidden_tests' not in fault]
    if faults:
        raise tasks.TaskError(faults)
    numbers = None
    if not ctx.task.exclusive:   # a node field with no names is not written at all
        template, numbers = without_exclusive(template)
    extra = extras(ctx.task, ctx.cfg, work_seeds)
    try:
        text, checked = tasks._render(template, ctx.task, extra)
    except tasks.TaskError as error:
        raise tasks.TaskError(tasks._with_path(original_lines(error.faults, numbers) if numbers else error.faults, path)) from None
    if off:
        text = without_sealed_steps(drop_node(text, 'hidden'))
        checked = without_sealed_steps(drop_node(checked, 'hidden'))
    test_paths = ctx.cfg.tasks.get('test_paths') or []   # what the card adds (measured requirements, the diff guard): pangoloop/measure.py
    text, checked = (measure.shape_plan(each, ctx.task, base, test_paths) for each in (text, checked))
    found = tasks.check_plan(checked)
    if found:
        found = explain_long_lines(found, template, numbers, ctx.task, extra, name)
        raise tasks.TaskError([f'the plan made from {path}: {fault}' for fault in found])
    faults = worker_sealed_faults(text, ctx.key, path)
    if faults:
        raise tasks.TaskError(faults)
    return text


def section_faults(root: str, task: tasks.Task, cfg: config.Config, merging: bool) -> list[str]:
    """One fault for each section of the card (with text) that a plan made from one of the project's templates does not hold: the work and
    the seal templates of the task's type, and the merge templates when the queue merges. A template that is missing is not judged here."""
    names = []
    for stage in ('seal', 'run'):
        name = TEMPLATE_OF.get((task.type, stage))
        if name and stage == 'run':
            name = template_for(task, stage, cfg.tasks)
        if name and name not in names:
            names.append(name)
    if merging:
        names += ['merge-clean.md', 'merge-conflict.md']
    found = []
    for name in names:
        try:
            with open(template_path(root, name)) as handle:
                text = handle.read()
        except OSError:
            continue
        for title in tasks.sections_lost(text, task, extras(task, cfg)):
            found.append(f'the section `## {title}` of the card reaches no worker: the plan made from the template {name} does not hold its text. '
                         'Put `{{task.body}}` (the whole card) or `{{task.other_sections}}` (every section but Goal, Acceptance criteria and '
                         'Constraints) into the template\'s statement, or remove the section from the card')
    return found


def template_for(task: tasks.Task, stage: str, settings: dict | None = None) -> str:
    """The template of a stage of the task: for a code task's run it is `code-simple.md` when its seal is `off` (the card's `seal:`, else
    `[tasks] seal` in `settings`), `code.md` when it is `full`."""
    if stage == 'run' and task.type == 'code' and seal_mode(task, settings or {}) == 'off':
        return SIMPLE_TEMPLATE
    return TEMPLATE_OF[(task.type, stage)]


# ---------------------------------------------------------------- the engine, as a process

def run_names(task: tasks.Task, attempt: int, stage: str) -> tuple[str, str]:
    """(run name, result branch) of a stage of the task."""
    base = f'{task.id}-r{task.revision}'
    if stage == 'seal':   # a set sealed again inside one revision (`attempt` above 1) gets a run of its own: the record of runs keeps one row for a name
        suffix = f'-a{attempt}' if attempt > 1 else ''
        return f'seal-{base}{suffix}', f'seal/{base}{suffix}'
    suffix = f'-a{attempt}' if attempt > 1 else ''
    return f'task-{base}{suffix}', f'task/{base}{suffix}'


def branch_exists(root: str, branch: str) -> bool:
    return git(root, 'show-ref', '--verify', '-q', f'refs/heads/{branch}').returncode == 0


def stage_env(ctx: Context, env_extra: dict | None = None) -> dict:
    """The environment of a process that runs or resumes a run of the task: every command and worker of a task's seal, task and merge runs has it."""
    package_parent = os.path.dirname(os.path.dirname(os.path.abspath(pangoloop.__file__)))
    env = dict(os.environ, **(env_extra or {}))
    env.update(projectenv.task_variables(ctx.task))
    env.update(config.node_limit_env(ctx.cfg.limits_by_type, ctx.task.type))   # `[limits.by_type]`: the type's node time limit, for every run of the task
    if sealed_tests_of(ctx):
        env['PANGOLOOP_ISOLATION_FORCE'] = '1'
    env['PYTHONPATH'] = package_parent + (os.pathsep + env['PYTHONPATH'] if env.get('PYTHONPATH') else '')
    return env


def resume_run(ctx: Context, name: str) -> int:
    """`pangoloop resume <run>` for a run of the task, waited for: the nodes it accepted do not run again, the one that failed does (a script node
    leaves a new worker folder beside the old one, so both outputs stay). Its lines go to our standard output."""
    env = stage_env(ctx)
    sys.stdout.flush()
    done = subprocess.run([sys.executable, '-m', 'pangoloop', 'resume', name, '--project', ctx.root], cwd=ctx.root, env=env)
    if done.returncode == isolation_code():
        raise NotProven(['isolation is required and not proven (the run refused to start); nothing was started'])
    return done.returncode


def proof_run(folder: str) -> str | None:
    """The name of the final run (`final-<key>-<n>`, started by `queue rule --recheck` or `--drop-test`) that verified the result of the task run in
    `folder` when that run itself ended not verified; None otherwise. Read from the labels of the sibling run folders, so that a report needs no queue."""
    mine = run_labels(folder)
    result = resume.read_json(os.path.join(folder, 'result.json')) or {}
    if not mine.get('task') or mine.get('stage') != 'run' or mine.get('recheck') or result.get('verdict') in (None, 'verified'):
        return None
    found = None
    base = os.path.dirname(os.path.normpath(folder))
    for name in sorted(os.listdir(base)) if os.path.isdir(base) else []:
        other = os.path.join(base, name)
        labels = run_labels(other) if name.startswith('final-') else {}
        if (labels.get('recheck') and all(str(labels.get(key)) == str(mine.get(key)) for key in ('task', 'revision', 'attempt'))
                and (resume.read_json(os.path.join(other, 'result.json')) or {}).get('verdict') == 'verified'):
            found = name
    return found


def script_failure(folder: str, node: str = 'final') -> dict | None:
    """What a script node of a run said when it failed: {'step': the text of the step that failed, 'failure': what the step said of it, 'first_line':
    one line for a sentence, 'handoff': the node's whole answer} from the last `workers/<nn>-<node>/answer.md`; None when it cannot be read."""
    workers = os.path.join(folder, 'workers')
    try:
        mine = sorted(item for item in os.listdir(workers) if re.fullmatch(rf'\d+-{re.escape(node)}', item))
        with open(os.path.join(workers, mine[-1], 'answer.md'), errors='replace') as handle:
            handoff = handle.read()
    except (OSError, IndexError):
        return None
    found = re.search(r'^\d+\. (.*)\n    -> FAILED: (.*)$', handoff, re.M)
    if not found:
        return None
    step, failure = found.group(1).strip(), found.group(2).strip()
    line = ' '.join(f'{step}: {failure.split(";")[0]}'.split())
    return {'step': step, 'failure': failure, 'first_line': line if len(line) <= 160 else line[:157] + '...', 'handoff': handoff}


def launch(ctx: Context, plan_text: str, name: str, branch: str, base: str, labels: dict, flags: list, detach: bool,
           env_extra: dict | None = None, capture: list | None = None) -> int:
    """`pangoloop run` for the plan, as a process of its own, in the project. Its lines go to our standard output, or, when
    `capture` is a list (the queue's dispatcher passes one), are appended to it line by line and not printed. `env_extra` is
    added to the environment of the process."""
    stage_gate(ctx, plan_text)   # NotProven before anything is made; the child checks again (the record can go stale between the two looks)
    env = stage_env(ctx, env_extra)
    with tempfile.TemporaryDirectory(prefix='pangoloop-plan-') as folder:
        plan = os.path.join(folder, f'{name}.md')
        with open(plan, 'w') as handle:
            handle.write(plan_text)
        command = [sys.executable, '-m', 'pangoloop', 'run', plan, '--project', ctx.root, '--name', name, '--base', base,
                   '--branch', branch, '--no-land']
        command += flags
        for label, value in labels.items():
            command += ['--label', f'{label}={value}']
        if detach:
            command.append('--detach')
        sys.stdout.flush()
        if capture is None:
            with subprocess.Popen(command, cwd=ctx.root, env=env) as process:   # `subprocess.run` with a point between the start and the wait
                killpoint.point(f'{labels.get("stage")}:launched')
                try:
                    code = process.wait()
                except BaseException:
                    process.kill()
                    raise
            if code == isolation_code():
                raise NotProven(['isolation is required and not proven (the run refused to start); nothing was started'])
            return code
        done = subprocess.run(command, cwd=ctx.root, env=env, capture_output=True, text=True, errors='replace', stdin=subprocess.DEVNULL)
        capture.extend((done.stdout + done.stderr).strip().splitlines())
        if done.returncode == isolation_code():
            raise NotProven(capture[-3:] or ['isolation is required and not proven (the run refused to start); nothing was started'])
        return done.returncode


def refuse_taken_name(ctx: Context, name: str, branch: str, stage: str) -> None:
    folder = os.path.join(ctx.runs, name)
    if os.path.exists(folder):
        hint = ('; a run of this stage is left from an earlier try: end it with `pangoloop task finish ' + name + '`, or remove the '
                'folder' if stage == 'seal' else '; start another attempt of the same revision with --attempt N (N above 1), or '
                'raise the revision in the task file')
        raise StageError(f'the run {name} exists already ({folder}){hint}')
    if branch_exists(ctx.root, branch):
        hint = ('; delete the branch if it is a leftover' if stage == 'seal' else '; start another attempt of the same revision '
                'with --attempt N (N above 1), or raise the revision in the task file')
        raise StageError(f'the branch {branch} exists already{hint}')


# ---------------------------------------------------------------- labels and the record of runs

def run_labels(folder: str) -> dict:
    state = resume.read_state(folder) or {}
    labels = state.get('labels')
    return labels if isinstance(labels, dict) else {}


# ---------------------------------------------------------------- check, plan, read

def check(task_path: str) -> Outcome:
    task = load_task(task_path)
    found = project.find()
    if found:   # inside a project the task is also checked against its settings and its repository
        os.environ.setdefault('PANGOLOOP_PROJECT', found)
        project.apply(found)
        cfg = config.load()
        fault = no_place_for_new_tests(found, task, cfg) or path_in_excluded(task, cfg) or no_acceptance_tools(task, cfg)
        if fault:
            raise tasks.TaskError([fault])
        lost = section_faults(found, task, cfg, cfg.queue.get('merge') == 'auto')
        if lost:
            raise tasks.TaskError(lost)
    line = f'ok: task {task.id}, revision {task.revision}, type {task.type}, {len(task.criteria)} criteri' \
           + ('on' if len(task.criteria) == 1 else 'a')
    return Outcome(0, [line], {'id': task.id, 'revision': task.revision, 'type': task.type, 'criteria': len(task.criteria)})


def plan(task_path: str, stage: str = 'run', base: str | None = None, attempt: int = 1) -> Outcome:
    """The plan the stage would run, after the static check; starts nothing."""
    ctx = prepare(task_path)
    if stage not in ('seal', 'run'):
        raise StageError(f'--stage is seal or run, not {stage!r}')
    if stage == 'seal' and ctx.task.type == 'experiment':
        return Outcome(0, [f'the task {ctx.task.id} is an experiment: `task seal` runs no plan, it draws {ctx.task.seeds_work} work '
                           f'seeds and {ctx.task.seeds_held_out} held-out seeds and seals the held-out ones'])
    notes = manifest_notes(ctx.key) if key_exists(ctx.key) else {}
    text = make_plan(ctx, template_for(ctx.task, stage, ctx.cfg.tasks), notes.get('work_seeds') if stage == 'run' else None,
                     commit_of(ctx.root, base) if stage == 'run' else None)
    listed = node_routes(text, ctx.cfg)
    lines = [text, '', 'Nodes and the route each one resolves to:'] + [
        f"  {item['id']:<14} {item['kind']:<11} {item['role'] or '-':<12} {item['category']:<9} {item['route']}" for item in listed]
    return Outcome(0, lines, {'plan': text, 'template': template_for(ctx.task, stage, ctx.cfg.tasks), 'run': run_names(ctx.task, attempt, stage)[0],
                              'nodes': listed})


def node_routes(text: str, cfg: config.Config) -> list[dict]:
    """One entry for each node of a plan: id, kind, role, category and the route it resolves to (`model@provider` from `[routes]`; a
    script or an acceptance node, which the engine runs itself, says `engine`; a node nobody works on says `person`)."""
    from pangoloop import roles
    from pangoloop.plan import kind_of, parse_nodes, route_name
    try:
        nodes = parse_nodes(text, strict=False, roles=roles.load(paths.roles_folder()))
    except (SystemExit, Exception):   # a role file that cannot be read: the nodes are listed with what the plan itself says
        nodes = parse_nodes(text, strict=False)
    table, default = cfg.routes_table()
    found = []
    for node in nodes:
        kind = kind_of(node)
        category = node.get('route_category') or node.get('category') or 'default'
        if kind in ('script', 'acceptance'):
            route = 'engine'
        elif kind == 'human':
            route = 'person'
        else:
            model, provider = table.get(route_name(category, table), default)
            route = f'{model}@{provider}' if provider else model
        found.append({'id': node['id'], 'kind': kind, 'role': node.get('role') or '', 'category': category, 'route': route})
    return found


def read(task_path: str) -> Outcome:
    """The project's readers (`[readers]`) read the task file once each, as `preflight` reads a plan. Gates nothing."""
    from pangoloop import preflight
    ctx = prepare(task_path)
    if not ctx.cfg.readers:
        raise StageError(preflight.NO_READERS)
    stage_gate(ctx)   # a reader is a model session too: under `required` and a route that is not proven, it does not start
    out = os.path.join(ctx.runs, READS_FOLDER, ctx.key)
    number = 1
    while os.path.exists(out):
        number += 1
        out = os.path.join(ctx.runs, READS_FOLDER, f'{ctx.key}-{number}')
    try:
        done = preflight.preflight(os.path.abspath(task_path), [], out, table=ctx.cfg.readers)
    except (ValueError, OSError) as error:
        raise StageError(f'the readers could not be started: {error}') from None
    lines = [f'{item["label"]}: {item["model"]}, {item["seconds"]} s, {item["count"]}' for item in done['readers']]
    lines += [preflight.fault_line(item['label'], item['faults']) for item in done['readers']]   # by kind, one line a reader
    lines += [f'{item["label"]}: {item["stopped"]}' for item in done['readers'] if item.get('stopped')]
    lines += [f'the readers\' answers: {done["summary"]}', 'this gates nothing: read the findings, then change the task file or go on '
              '(`[queue] read_gate` can make the queue stop on them)']
    bad = [item['label'] for item in done['readers'] if item['exit'] != 0 or not item['answer'].strip()]
    return Outcome(1 if bad else 0, lines, {'summary': done['summary'], 'readers': [item['label'] for item in done['readers']],
                                            'answers': {item['label']: item['answer'] for item in done['readers']},
                                            'faults': {item['label']: item['faults'] for item in done['readers']}})


# ---------------------------------------------------------------- seal

def need_hidden_settings(ctx: Context) -> None:
    for setting in ('hidden_tests', 'hidden_command'):
        if setting not in ctx.cfg.tasks:
            raise StageError(f'`task seal` needs the setting `{setting}` in the [tasks] table of pangoloop.toml, and there is none; '
                             f'add a line such as `{EXAMPLE_OF[setting]}`')


def refuse_existing_key(ctx: Context, replace: bool) -> None:
    if key_exists(ctx.key) and not replace:
        raise StageError(f'the sealed set {ctx.key} exists already; `task seal --replace` puts a new one in its place (the old '
                         'files are lost), or `pangoloop sealed drop` removes it')


def draw_seeds(work: int, held_out: int) -> tuple[list[int], list[int]]:
    """Distinct integers, none shared between the two sets, from the system's random source."""
    drawn = random.SystemRandom().sample(range(1, 10 ** 9), work + held_out)
    return drawn[:work], drawn[work:]


def seal_experiment(ctx: Context, base: str, replace: bool) -> Outcome:
    work, held = draw_seeds(ctx.task.seeds_work, ctx.task.seeds_held_out)
    with tempfile.TemporaryDirectory(prefix='pangoloop-seeds-') as folder:
        with open(os.path.join(folder, HELD_OUT_FILE), 'w') as handle:
            handle.write(','.join(str(seed) for seed in held) + '\n')
        try:
            said = sealed.put(ctx.key, folder, replace=replace,
                              notes={'task': ctx.task.id, 'revision': ctx.task.revision, 'type': 'experiment', 'base': base,
                                     'work_seeds': work})
        except sealed.Refused as refusal:
            raise StageError(f'pangoloop sealed: {refusal}') from None
    lines = [said, f'the work seeds ({len(work)}): ' + ','.join(str(seed) for seed in work),
             f'the {len(held)} held-out seeds are sealed and printed nowhere; `task run` puts the work seeds into the plan']
    return Outcome(0, lines, {'key': ctx.key, 'work_seeds': work, 'base': base})


def stage_files(files: dict, into: str) -> None:
    """Writes {path: bytes} under `into`."""
    for name, content in files.items():
        target = os.path.join(into, name)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, 'wb') as handle:
            handle.write(content)


def tail(text: str, lines: int = 12) -> str:
    return '\n'.join(text.strip().splitlines()[-lines:])


TESTS_COMPILE_LINES = 40   # the lines of the compile command's output kept when it may fail on the base

REASON_FILE = 'BASE-FAILURES.md'   # beside the hidden tests, sealed with them: one line `<test or criterion>: <text the failure on the base must hold>`
REASON_MIN = 8
NOT_CHECKED = f"the hidden tests' failure on the base was not checked for its reason (no {REASON_FILE} file)"
PATH_OR_LINE = re.compile(r'\S+:\d+(:\d+)?')
SEPARATOR = re.compile(r'(?<!:):\s+')


def squash(text: str) -> str:
    return ' '.join(text.split())


def first_lines(output: str, limit: int = 200) -> str:
    """The first lines of an output as one line of at most `limit` characters; a line made only of `=`, `-` or spaces is not one."""
    lines = [squash(line) for line in output.splitlines() if line.strip(' =-_*\t')]
    return ' | '.join(lines)[:limit]


def stated_reasons(text: str) -> tuple[list[tuple[str, str]], list[str]]:
    """(the (name, text) pairs of a reason file, the faults in it). A line is `<test name or criterion number>: <text>` (a leading `- ` or
    `* ` is allowed); empty lines and lines that start with `#` are not lines. A text that is empty, shorter than 8 characters, or only a
    path or a line number (`file:12`, `file:12:3`) is refused with its own sentence."""
    pairs, faults = [], []
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith('#'):
            continue
        line = re.sub(r'^[-*]\s+', '', line)
        parts = SEPARATOR.split(line, maxsplit=1) if SEPARATOR.search(line) else [line.rstrip(':'), '']
        name, stated = parts[0].strip(), (parts[1] if len(parts) > 1 else '').strip()
        if not stated:
            faults.append(f'{REASON_FILE} line {number} ({name}): the stated text is empty; write the text of the assertion\'s own message '
                          'about the behaviour that is missing, for example the value the test expected')
        elif PATH_OR_LINE.fullmatch(stated):
            faults.append(f'{REASON_FILE} line {number} ({name}): `{stated}` is only a path or a line number, which every failure of that file holds; '
                          'write the text of the assertion\'s own message about the behaviour that is missing')
        elif len(stated) < REASON_MIN:
            faults.append(f'{REASON_FILE} line {number} ({name}): `{stated}` is shorter than {REASON_MIN} characters, so it can occur by chance; '
                          'write the text of the assertion\'s own message about the behaviour that is missing')
        else:
            pairs.append((name, stated))
    if not pairs and not faults:
        faults.append(f'{REASON_FILE} holds no line; write one line `<test name or criterion number>: <text>` for each hidden test')
    return pairs, faults


def reason_faults(reason_text: str | None, output: str, mode: str = 'ask', where: str = REASON_FILE) -> tuple[bool, list[str]]:
    """(whether the failure of the hidden tests on the base was checked for its reason, the faults). `reason_text` is the content of the
    reason file (None: there is none); `output` the output of the hidden command on the base. No file: the check is not done and, with
    `mode` "required", that is a fault. With the file every stated text must occur in the output (case kept, whitespace made single)."""
    if reason_text is None:
        if mode == 'required':
            return False, [f'the hidden tests have no {REASON_FILE} beside them and `[tasks] base_failure_reason = "required"` asks for one; '
                           f'the node `hidden-tests` of the template code-seal.md tells the writer to add it (one line `<test name or criterion '
                           f'number>: <text of the assertion\'s own message>`)']
        return False, []
    pairs, faults = stated_reasons(reason_text)
    if faults:
        return False, faults
    seen = squash(output)
    for name, stated in pairs:
        if squash(stated) not in seen:
            faults.append(f'the hidden test fails on the base, but not for the reason its writer stated: `{stated}` ({name}) is not in the failure '
                          'output; a test that fails in its own setup or parsing proves nothing. The first lines of the output: '
                          + first_lines(output))
    return not faults, faults


def base_reason(argv: list[str]) -> int:
    """`pangoloop task base-reason <hidden folder> [--mode ask|required] -- <hidden command>`: the acceptance command of the seal template. Runs
    the hidden command here (the run's tree, with the tests in it): exit 0 is a fault (the tests pass on the base), a failure is checked for the
    stated reasons of `<hidden folder>/BASE-FAILURES.md`. Prints the faults; exit 1 for any, else 0."""
    if '--' not in argv or len(argv) < 3:
        print('usage: pangoloop task base-reason <hidden folder> [--mode ask|required] -- <hidden command>', file=sys.stderr)
        return 2
    cut = argv.index('--')
    head, command = argv[:cut], ' '.join(argv[cut + 1:])
    mode = 'ask'
    if '--mode' in head:
        index = head.index('--mode')
        mode = head[index + 1] if index + 1 < len(head) else 'ask'
        head = head[:index] + head[index + 2:]
    if mode not in ('ask', 'required') or len(head) != 1 or not command.strip():
        print('usage: pangoloop task base-reason <hidden folder> [--mode ask|required] -- <hidden command>', file=sys.stderr)
        return 2
    done = subprocess.run(command, shell=True, capture_output=True, text=True, errors='replace', stdin=subprocess.DEVNULL)
    output = done.stdout + done.stderr
    if done.returncode == 0:
        print(f'the hidden tests pass on the base: `{command}` exited 0, so no test fails before the work exists and they would prove nothing')
        print(tail(output))
        return 1
    try:
        with open(os.path.join(head[0], REASON_FILE), errors='replace') as handle:
            text = handle.read()
    except OSError:
        text = None
    checked, faults = reason_faults(text, output, mode)
    if faults:
        print('\n'.join(faults))
        return 1
    print(f'the hidden command fails on the base ({done.returncode}) for the stated reasons' if checked else NOT_CHECKED)
    return 0


def check_on_base(ctx: Context, base: str, files: dict, announce=None, reason: dict | None = None) -> dict:
    """The hidden files in a throwaway copy of the base: the tests compile (when the project says how), and the hidden command
    FAILS (at least one test fails before the work exists). StageError when not. With `[tasks] tests_compile_on_base = "may-fail"`
    the compile command still runs there, a non-zero exit does not stop the seal, and the result is returned: {'tests_compile_base':
    'pass'|'fail', 'tests_compile_exit': code, 'tests_compile_lines': the last 40 lines}; {} when nothing was recorded. With `reason` (a
    dict) the failure is also checked for the reasons the writer stated in `<hidden>/BASE-FAILURES.md` (`reason_faults`; `[tasks]
    base_failure_reason`), a fault is a StageError, and `reason['checked']` says whether the check was done."""
    settings = ctx.cfg.tasks
    compile_command = effective_tests_compile(ctx.task, settings)
    may_fail = settings.get('tests_compile_on_base') == 'may-fail'
    recorded: dict = {}
    limit = ctx.cfg.limits.get('acceptance_seconds') or 1800
    archive = git(ctx.root, 'archive', '--format=tar', base, *sparse.archive_pathspecs(list(getattr(ctx.cfg, 'trees_exclude', None) or [])))
    if archive.returncode:
        raise StageError(f'git could not make a copy of {base[:10]}: {archive.stderr.decode().strip()[-300:]}')
    # the environment of a run's commands (projectenv.environment), with the task's variables: the stage's name is `seal-check-<key>`
    with projectenv.outside(ctx.root, ctx.cfg, f'seal-check-{ctx.key}', base, ctx.runs, task=ctx.task, prefix='pangoloop-seal-check-',
                            tree=True, announce=announce) as outside:
        copy, env = outside.copy, outside.env
        if not outside.tree:   # with `[paths] trees = "slot"` the copy is the slot's `check` tree, showing the base already
            unpacked = subprocess.run(['tar', '-x', '-C', copy], input=archive.stdout, capture_output=True)
            if unpacked.returncode:
                raise StageError(f'the copy of the base could not be unpacked: {unpacked.stderr.decode().strip()[-300:]}')
        outside.staged += list(files)
        stage_files(files, copy)
        for label, command, wanted_zero in (('tests_compile', compile_command, True),
                                            ('hidden_command', settings['hidden_command'], False)):
            if not command:
                continue
            try:
                done = subprocess.run(command, shell=True, cwd=copy, env=env, capture_output=True, text=True, errors='replace',
                                      stdin=subprocess.DEVNULL, timeout=limit)
            except subprocess.TimeoutExpired:
                raise StageError(f'`{label}` ({command}) did not end in {limit} seconds on the copy of the base; nothing was sealed') from None
            if wanted_zero and may_fail:
                lines = (done.stdout + done.stderr).strip().splitlines()[-TESTS_COMPILE_LINES:]
                recorded = {'tests_compile_base': 'fail' if done.returncode else 'pass', 'tests_compile_exit': done.returncode,
                            'tests_compile_lines': lines}
            elif wanted_zero and done.returncode:
                raise StageError([f'the hidden tests do not compile: `{command}` exited {done.returncode} on a copy of the base with '
                                  'them in it; nothing was sealed', tail(done.stdout + done.stderr)], 1)
            if not wanted_zero and done.returncode == 0:
                raise StageError([f'the hidden tests pass on the base: `{command}` exited 0 on a copy of the base, so no test fails '
                                  'before the work exists and they would prove nothing; nothing was sealed',
                                  tail(done.stdout + done.stderr)], 1)
            if not wanted_zero and reason is not None:
                held = files.get(f"{settings.get('hidden_tests', '')}/{REASON_FILE}")
                checked, faults = reason_faults(None if held is None else held.decode('utf-8', errors='replace'), done.stdout + done.stderr,
                                                settings.get('base_failure_reason', 'ask'))
                reason['checked'] = checked
                if faults:
                    raise StageError(faults + ['nothing was sealed'], 1)
    return recorded


def check_set_on(ctx: Context, commit: str) -> tuple[bool, list[str]]:
    """Whether the task's sealed set still does what a seal needs on `commit` (the tip of the main branch now): the tests compile there and
    the hidden command fails there for want of the work. Same check as the seal's (`check_on_base`), on the files of the set as they are
    in the store. (True, []) or (False, the sentences that say what is wrong). A set that is not there is not good."""
    if not key_exists(ctx.key):
        return False, [f'the sealed set {ctx.key} does not exist']
    store = store_folder()
    files: dict = {}
    try:
        with sealed.locked(store, ctx.key) as folder:
            for name in sealed._key_names(folder):
                with open(os.path.join(folder, name), 'rb') as handle:
                    files[name] = handle.read()
    except OSError as error:
        return False, [f'the sealed set {ctx.key} could not be read: {error}']
    if not files:
        return False, [f'the sealed set {ctx.key} holds no files']
    try:
        check_on_base(ctx, commit, files)
    except StageError as fault:
        return False, [str(line) for line in fault.lines]
    return True, []


def seal_from(ctx: Context, folder: str, base: str, replace: bool) -> Outcome:
    need_hidden_settings(ctx)
    if not os.path.isdir(folder):
        raise StageError(f'--from {folder}: not a folder')
    hidden = ctx.cfg.tasks['hidden_tests']
    try:
        names = sealed._walk_files(folder)
    except sealed.Refused as refusal:
        raise StageError(f'pangoloop sealed: {refusal}') from None
    if not names:
        raise StageError(f'--from {folder} holds no files; there is nothing to seal')
    files = {}
    for name in names:
        with open(os.path.join(folder, name), 'rb') as handle:
            files[f'{hidden}/{name}'] = handle.read()
    heard: list[str] = []   # the line that says the tree lacks the excluded paths: first, before what the check says
    reason: dict = {}
    try:
        on_base = check_on_base(ctx, base, files, heard.append, reason)
    except StageError as fault:
        if heard:
            raise StageError([*heard, *fault.lines], fault.code) from None
        raise
    notes = {'task': ctx.task.id, 'revision': ctx.task.revision, 'type': 'code', 'base': base, 'source': 'folder',
             'base_reason_checked': bool(reason.get('checked'))}
    if on_base:
        notes.update(tests_compile_base=on_base['tests_compile_base'], tests_compile_exit=on_base['tests_compile_exit'])
    with tempfile.TemporaryDirectory(prefix='pangoloop-seal-') as staged:
        stage_files(files, staged)
        try:
            said = sealed.put(ctx.key, staged, replace=replace, notes=notes)
        except sealed.Refused as refusal:
            raise StageError(f'pangoloop sealed: {refusal}') from None
    if on_base and on_base['tests_compile_base'] == 'fail':
        checked = (f'checked on a copy of the base {base[:10]}: the compile command exited {on_base["tests_compile_exit"]} there (allowed by '
                   '`tests_compile_on_base = "may-fail"`; the last lines of its output follow, and no reviewer reads them with `--from`) and the hidden command fails there')
        lines = [said, checked] + ['    ' + line for line in on_base['tests_compile_lines']]
    else:
        lines = [said, f'checked on a copy of the base {base[:10]}: the tests compile and the hidden command fails there']
    lines.append(f'the hidden command fails on the base for the reasons stated in {REASON_FILE}' if reason.get('checked') else NOT_CHECKED)
    return Outcome(0, heard + lines, {'key': ctx.key, 'base': base, 'files': sorted(files), **on_base,
                                      'base_reason_checked': bool(reason.get('checked')),
                                      **({'trees_exclude': list(getattr(ctx.cfg, 'trees_exclude', None) or [])} if heard else {})})


def baseline(base: str | None = None, force: bool = False) -> Outcome:
    """`task baseline`: the commands of [tasks] on a clean copy of the base (pangoloop/taskbaseline.py)."""
    from pangoloop import taskbaseline
    root = project_root()
    project.apply(root)
    return taskbaseline.run_baseline(root, config.load(), base, force)


def warn_other_revision_in_queue(ctx: Context) -> str | None:
    """The sentence of the warning when the queue of this project holds the card's id at ANOTHER revision in a state that is not an end
    (anything before done, failed, returned, cancelled): that run reads the key of its own revision, not the one being sealed. The queue's
    events file is read without its lock (a line a writer is still adding is skipped). No queue, no events of the id, or the same revision:
    None."""
    from pangoloop import queue
    folder = os.environ.get('PANGOLOOP_QUEUE', '').strip() or os.path.join(ctx.root, '.pangoloop', 'queue')
    try:
        with open(os.path.join(folder, 'tasks', ctx.task.id, 'events.jsonl')) as handle:
            events = queue.parse_events(handle.read())
    except OSError:
        return None
    view = queue.fold(events)
    if view is None or view.state is None or view.state in queue.TERMINAL or view.revision == ctx.task.revision:
        return None
    return (f'warning: the queue holds {ctx.task.id} at revision {view.revision}, state {view.state}, and that run reads the key {view.key}, not '
            f'the key {ctx.key} sealed now for revision {ctx.task.revision}; it keeps reading the old key until it ends. To make the queue '
            f'use this revision, `pangoloop queue return {ctx.task.id} --reason <why>` (or `queue cancel {ctx.task.id}`) first and then submit the card')


def seal(task_path: str, base: str | None = None, from_folder: str | None = None, replace: bool = False, detach: bool = False,
         no_baseline: bool = False, env: dict | None = None, capture: list | None = None, seal_attempt: int = 1,
         baseline_known: bool = False, extra_scope: list | None = None) -> Outcome:
    """`baseline_known`: the caller has the baseline of the base checked already (the queue's dispatcher does it in a thread); the seal runs
    no baseline and refuses when the record is not there. `no_baseline` skips the check without looking."""
    ctx = prepare(task_path, extra_scope)
    require_template(ctx, 'seal')
    refuse_existing_key(ctx, replace)
    base_commit = commit_of(ctx.root, base)
    warning = warn_other_revision_in_queue(ctx)
    if warning:
        print(warning, file=sys.stderr, flush=True)
    if not no_baseline:
        from pangoloop import taskbaseline
        if baseline_known:
            taskbaseline.require_known(ctx.root, ctx.cfg, base_commit)
        else:
            taskbaseline.before_seal(ctx.root, ctx.cfg, base_commit, lambda line: print(line, flush=True))
    if ctx.task.type == 'experiment':
        if from_folder:
            raise StageError('--from is for a code task: an experiment task has no hidden tests, it has held-out seeds')
        return seal_experiment(ctx, base_commit, replace)
    if from_folder:
        return seal_from(ctx, from_folder, base_commit, replace)
    need_hidden_settings(ctx)
    text = make_plan(ctx, template_for(ctx.task, 'seal'))
    name, branch = run_names(ctx.task, seal_attempt, 'seal')
    refuse_taken_name(ctx, name, branch, 'seal')
    labels = {'task': ctx.task.id, 'revision': ctx.task.revision, 'type': ctx.task.type, 'stage': 'seal'}
    if seal_attempt > 1:
        labels['attempt'] = seal_attempt
    if replace:
        labels['replace'] = 'yes'
    code = launch(ctx, text, name, branch, base_commit, labels, [], detach, env, capture)
    if detach:
        if code:
            return Outcome(code, list(capture or []))
        return Outcome(0, [f'the seal run {name} is running; when it ends, `pangoloop task finish {name}` seals the tests or '
                           'discards the attempt, and takes the traces out of the project'], {'run': name})
    if code == 2:
        return Outcome(2, [])   # the engine said why before it started anything
    return finish_seal(ctx, name, replace)


def committed_hidden_files(root: str, base: str, commit: str, hidden: str) -> dict:
    """{path: content} of the files the result commit added or changed under the hidden folder."""
    listing = git(root, 'diff', '--name-only', '--no-renames', '--diff-filter=AM', '-z', base, commit, '--', hidden + '/')
    found = {}
    for name in [item for item in listing.stdout.decode().split('\0') if item]:
        shown = git(root, 'show', f'{commit}:{name}')
        if shown.returncode == 0:
            found[name] = shown.stdout
    return found


def remove_traces(root: str, name: str, folder: str, scrub: list[str] | None = None) -> list[str]:
    """Takes the run's workspace, its node worktrees, its branches (result and node) and its refs out of the project. The run
    folder itself is left to the caller."""
    lines = []
    lifecycle.cleanup(folder, workspace=True, scrub=scrub)   # `scrub`: the hidden files, taken out of trees that a slot keeps
    part = resume.ref_part(name)
    listed = git(root, 'for-each-ref', '--format=%(refname)', f'refs/heads/pangoloop/{part}/', f'refs/pangoloop/{part}/')
    refs = [ref for ref in listed.stdout.decode().split() if ref]
    state = resume.read_state(folder) or {}
    branch = state.get('result_branch')
    if branch and f'refs/heads/{branch}' not in refs and branch_exists(root, branch):
        refs.append(f'refs/heads/{branch}')
    for ref in refs:
        git(root, 'update-ref', '-d', ref)
    lines.append(f'removed the workspace, {len(refs)} branch{"" if len(refs) == 1 else "es"} and ref{"" if len(refs) == 1 else "s"} of the run')
    return lines


def why_not_verified(folder: str) -> list[str]:
    """Short facts about a run that did not end verified: the verdict, the nodes that did not get accepted, the end of the
    first failing command."""
    result = resume.read_json(os.path.join(folder, 'result.json')) or {}
    lines = [f'the run ended with the verdict {result.get("verdict") or "none (it did not finish)"}']
    reasons = result.get('node_reasons') or {}
    for node, word in (result.get('nodes') or {}).items():
        if word != 'accepted':
            lines.append(f'node {node}: {word}' + (f' ({reasons[node]})' if node in reasons else ''))
    for entry in result.get('acceptance') or []:
        for item in entry.get('commands') or []:
            if item.get('exit'):
                lines.append(f'node {entry.get("node")}: `{item.get("command", "")[:100]}` exited {item.get("exit")}')
                lines += ['    ' + line for line in tail(item.get('tail') or '', 6).splitlines()]
                return lines
    return lines


COMPILE_WORDS = re.compile(r'compile|build|\btsc\b|cargo (?:check|build)|go (?:build|vet)|\bmake\b|mypy|javac|py_compile', re.I)


def node_class(node: str, result: dict, kinds: dict) -> str:
    """One word for why a node of a run did not pass, without any output: `compile failure`, `tests failed`, `review verdict`,
    `timeout`, `worker error` or `stopped`. A tolerated command (`~cmd`, kept for a reviewer) never makes a node fail."""
    reason = str((result.get('node_reasons') or {}).get(node) or '') + ' ' + str(result.get('reason') or '')
    if result.get('verdict') == 'stopped':
        return 'stopped'
    if 'time limit' in reason or 'timed out' in reason or 'did not end in' in reason:
        return 'timeout'
    if kinds.get(node) == 'review':
        return 'review verdict'
    if kinds.get(node) == 'acceptor':
        for word in ('acceptor answer', 'cannot check', 'acceptance not met', 'kept scenarios fail'):
            if reason.startswith(word):
                return word
    command = None
    for entry in result.get('acceptance') or []:
        if entry.get('node') != node:
            continue
        failing = [item for item in entry.get('commands') or [] if item.get('exit') and not item.get('tolerated')]
        command = failing[0].get('command', '') if failing else None
    if command is not None:
        return 'compile failure' if COMPILE_WORDS.search(str(command)) else 'tests failed'
    return 'worker error'


def quiet_reasons(folder: str) -> list[str]:
    """Why a run did not end verified, with no command output, test line or compiler text: the verdict and the nodes that did not pass, as
    `node <id>: <state> (<class>)`. A node that was accepted, or never started, is not listed."""
    result = resume.read_json(os.path.join(folder, 'result.json')) or {}
    lines = [f'the run ended with the verdict {result.get("verdict") or "none (it did not finish)"}']
    kinds: dict = {}
    try:
        from pangoloop.plan import kind_of, parse_nodes
        with open(os.path.join(folder, 'plan.md'), errors='replace') as handle:
            kinds = {node['id']: kind_of(node) for node in parse_nodes(handle.read(), strict=False)}
    except Exception:   # noqa: BLE001 (a plan that cannot be read only loses the word for review nodes)
        kinds = {}
    nodes = result.get('nodes') or {}
    shown = [(node, word) for node, word in nodes.items() if word not in ('accepted', 'waiting')]
    for node, word in shown:
        lines.append(f'node {node}: {word} ({node_class(node, result, kinds)})' + (
            ': ' + str((result.get('node_reasons') or {}).get(node) or '')[:400] if kinds.get(node) == 'acceptor' else ''))
    lines.append('the output of the nodes is in the run folder ' + os.path.basename(folder.rstrip('/')))
    return lines


def compile_on_base(result: dict) -> dict:
    """What the compile command said on the base with the tests in place, from a run's result.json: the latest round of an acceptance
    node whose command was tolerated (`~cmd`, the `tests_compile_on_base = "may-fail"` form of the templates). {} when there is none."""
    found: dict = {}
    for entry in result.get('acceptance') or []:
        for item in entry.get('commands') or []:
            if item.get('tolerated'):
                found = {'tests_compile_base': 'fail' if item.get('exit') else 'pass', 'tests_compile_exit': item.get('exit'),
                         'tests_compile_lines': item.get('last_lines') or []}
    return found


def reason_check_passed(result: dict) -> bool:
    """Whether the seal run's last acceptance round ran the `task base-reason` command and it exited 0."""
    rounds = [entry for entry in (result.get('acceptance') or []) if isinstance(entry, dict)]
    if not rounds:
        return False
    found = [item for item in rounds[-1].get('commands') or [] if 'base-reason' in str(item.get('command'))]
    return bool(found) and all(item.get('exit') == 0 for item in found)


def finish_seal(ctx: Context, name: str, replace: bool = False) -> Outcome:
    """The end of a seal run: seal the tests and take every trace out of the project, or take the traces out and say why not."""
    folder = os.path.join(ctx.runs, name)
    state = resume.read_state(folder)
    if state is None:
        raise StageError(f'{folder} is not a run of this project')
    result = resume.read_json(os.path.join(folder, 'result.json')) or {}
    labels = run_labels(folder)
    replace = replace or labels.get('replace') == 'yes'
    hidden = ctx.cfg.tasks.get('hidden_tests', '')
    lines: list[str] = []
    files: dict = {}
    reasons: list[str] = []
    if result.get('verdict') != 'verified':
        reasons = quiet_reasons(folder)
    elif not state.get('result_commit'):
        reasons = ['the run is verified but made no commit: the writer added no file']
    else:
        files = committed_hidden_files(ctx.root, state['base'], state['result_commit'], hidden)
        if not files:
            reasons = [f'the run is verified but added no file under {hidden}/; there is nothing to seal']
    sealing = not reasons
    on_base = compile_on_base(result)
    proved = bool(files) and f'{hidden}/{REASON_FILE}' in files and reason_check_passed(result)
    note = store.add_labels(folder, {'sealed': 'moved' if sealing else 'discarded', **({'tests_compile_base': on_base['tests_compile_base']} if on_base else {})})   # before the folder moves: the worker folders it points to are gone afterwards
    if note:
        lines.append(note)
    staged = tempfile.mkdtemp(prefix='pangoloop-seal-')
    keep = False
    try:
        if sealing:
            stage_files(files, staged)
        lines += remove_traces(ctx.root, name, folder, scrub=list(files) if files else None)
        if sealing:
            try:
                said = sealed.put(ctx.key, staged, move_run=name, replace=replace,
                                  notes={'task': ctx.task.id, 'revision': ctx.task.revision, 'type': 'code', 'base': state['base'],
                                         'source': 'run', 'base_reason_checked': proved, **({'tests_compile_base': on_base['tests_compile_base']} if on_base else {})})
            except sealed.Refused as refusal:
                keep = True
                raise StageError([f'pangoloop sealed: {refusal}', f'the files stay in {staged}; the run folder is {folder}'], 1) from None
            lines = [said, f'base commit {state["base"][:10]} is kept beside the files'] + lines
            lines.append(f'the run folder {name} moved into the store; the record of runs has it with the label sealed=moved')
            lines.append(f'the hidden command fails on the base for the reasons stated in {REASON_FILE}' if proved else
                         NOT_CHECKED if f'{hidden}/{REASON_FILE}' not in files else
                         f"the hidden tests' failure on the base was not checked for its reason ({REASON_FILE} is there, but the plan of the run had "
                         'no `task base-reason` check; `pangoloop task templates` shows whether code-seal.md is the shipped text)')
            if on_base:
                lines.append(f'tests_compile_base={on_base["tests_compile_base"]}: the compile command exited {on_base["tests_compile_exit"]} on the base '
                             'with the tests in place; the reviewer of the tests was given its last lines')
            return Outcome(0, lines, {'key': ctx.key, 'files': sorted(files), 'base': state['base'], 'run': name,
                                      'base_reason_checked': proved, **on_base})
        lines = ['nothing was sealed:'] + ['  ' + line for line in reasons] + lines
        try:
            kept_at = sealed.keep_failed_seal(folder, ctx.task.id, ctx.task.revision)
        except (OSError, sealed.Refused) as error:
            shutil.rmtree(folder, ignore_errors=True)
            lines.append(f'the run folder {name} could not be kept ({error}) and was deleted (its transcripts hold the tests\' text); the record '
                         'of runs keeps the row with the label sealed=discarded')
            return Outcome(1, lines, {'run': name})
        lines.append(f'the run folder {name} moved into the store as {kept_at}, where workers cannot read it (its transcripts hold the tests\' text); '
                     '`pangoloop sealed failed` lists these folders; the last 5 of each task are kept; the record of runs keeps the row '
                     'with the label sealed=discarded')
        return Outcome(1, lines, {'run': name, 'failed_seal': kept_at})
    finally:
        if not keep:
            shutil.rmtree(staged, ignore_errors=True)


# ---------------------------------------------------------------- run, finish

# ---------------------------------------------------------------- the re-seal run (`queue rule --amend-test`)

RULING_PLACE = 'THE-RULING-GOES-HERE'
RESEAL_TEMPLATE = '''# Plan: amend the hidden tests of {{task.title}} as a ruling says

Task `{{task.id}}`, revision {{task.revision}}, type {{task.type}}. Repository: `{{REPO}}`, branch `{{BRANCH}}`.

This plan changes hidden tests that exist already: the coordinator ruled that a test is wrong. The tests are in the repository folder named below, as they were sealed. The task statement is at the end; read it first.

All nodes work in the same folder, the repository folder.

## Nodes

### amend-tests
- label: Amend the hidden tests as the ruling says
- kind: build
- role: hidden-test-writer
- depends_on: none
- write_scope: {{task.hidden_dir}}
- TASK: The coordinator ruled that a hidden test of this task is wrong. Change the tests in the folder named by the write_scope line only, so that they do what the ruling says, and change nothing the ruling does not call for.
  The folder is:
  {{task.hidden_dir}}
  They run later with this command:
  `{{task.hidden_command}}`
  The ruling, which holds where the tests or the task statement differ from it:
THE-RULING-GOES-HERE
  Read the tests first and find the ones the ruling means. Keep every other test as it is. A test you change must still fail on the code as it is now, at an assertion about the missing work, and must stay a test of its criterion in the task statement. If the ruling asks for a test to pass on the base, or to check nothing, say so in your answer and do not do it.
  Keep BASE-FAILURES.md beside the tests true when there is one: one line for each test, each a text that the failure output of that test on the code as it is now must contain. Change a line only where its test changed.{{task.compile_note_writer}}
  Test behaviour, never wording, layout or the spelling of identifiers.
  Also read:
  {{task.read_also}}
- DELIVERABLE: the amended tests, in {{task.hidden_dir}}.
- SCOPE: only {{task.hidden_dir}}; read the rest of the repository, change none of it.
- VERIFY: {{task.tests_compile_verify}}
- STOP WHEN: the tests the ruling names do what it says, {{task.tests_compile_stop}}, and at least one test fails now.

### fail-on-base
- label: The tests compile and fail before the work exists
- kind: acceptance
- exclusive: {{task.exclusive_names}}
- depends_on: amend-tests
- write_scope: nothing
- TASK: the script runs the commands in VERIFY.
- DELIVERABLE: the tests compile, and the hidden command fails.
- SCOPE: the whole repository.
- VERIFY: {{task.tests_compile_on_base}} `pangoloop task base-reason {{task.hidden_dir}} --mode {{task.base_failure_reason}} -- '{{task.hidden_command}}'`
- STOP WHEN: the tests compile (when the project says how) and the hidden command exits with an error, because at least one test fails, and the output holds the texts that BASE-FAILURES.md states.

### read-amended
- label: Read the amendment against the ruling
- kind: review
- role: reviewer
- fix_category: review
- depends_on: fail-on-base
- write_scope: nothing
- TASK: You see the ruling of the coordinator, the task statement at the end of this plan, and the change: the tests as they were sealed and as they are now. Give PASS only when all of these hold: the amended tests do what the ruling says; no test was changed that the ruling does not call for; every amended test still checks a criterion of the task statement, and nothing in it asserts what no criterion asks for; no test was weakened to pass without the work (an assertion removed, a condition made always true). Otherwise give FAIL and say which test and why.
  The ruling:
THE-RULING-GOES-HERE
  The engine ran the checks named in the earlier nodes before it called you, and every one exited 0, or you would not have been called; you do not need their output and must not ask for it.
  You cannot run commands here and must not ask for a way to: judge by reading the change and the task statement.
  Anything else worth saying goes on a line that starts `NOTE:` and does not change the verdict.
- DELIVERABLE: the findings and the verdict.
- SCOPE: read only.
- VERIFY: none
- STOP WHEN: you have given the verdict.

## Task statement

{{task.goal}}

Criteria:

{{task.criteria}}

Constraints:

{{task.constraints}}
'''


def ruling_block(text: str) -> str:
    """The ruling as indented lines of a node's TASK field (a node field has no blank line and no line that looks like a heading)."""
    lines = textwrap.wrap(' '.join(text.split()), width=110) or ['(no text)']
    return '\n'.join('    ' + line for line in lines)


def commit_with_files(root: str, base: str, files: dict) -> str:
    """A commit on `base` that has the files {path: (bytes, executable)} added (made with a temporary index: the project's own index, working
    tree and branches are not touched). The commit is held by no ref."""
    with tempfile.TemporaryDirectory(prefix='pangoloop-reseal-') as scratch:
        env = dict(os.environ, GIT_INDEX_FILE=os.path.join(scratch, 'index'))

        def run(*args, data=None):
            done = subprocess.run(['git', *args], cwd=root, env=env, capture_output=True, input=data)
            if done.returncode:
                raise StageError(f'git {args[-1] if args[0] == "-c" else args[0]} failed while the re-seal commit was made: '
                                 f'{done.stderr.decode(errors="replace").strip()[-300:]}')
            return done.stdout.decode().strip()

        run('read-tree', base)
        for name, (content, executable) in sorted(files.items()):
            blob = run('hash-object', '-w', '--stdin', data=content)
            run('update-index', '--add', '--cacheinfo', f'{"100755" if executable else "100644"},{blob},{name}')
        tree = run('write-tree')
        return run('-c', 'user.name=pangoloop', '-c', 'user.email=pangoloop@localhost', 'commit-tree', tree, '-p', base, '-m',
                   'the sealed tests, for a re-seal')


def read_sealed_files(ctx: Context, hidden: str) -> dict:
    """{path: (bytes, executable)} of the files of the task's sealed set, read through the engine; a key with a file outside the hidden folder is refused."""
    found: dict = {}
    with sealed.locked(store_folder(), ctx.key) as folder:
        for name in sealed._key_names(folder):
            if not name.startswith(hidden.rstrip('/') + '/'):
                raise StageError(f'the sealed set {ctx.key} holds a file outside {hidden}/, which a re-seal cannot place; nothing was changed')
            path = os.path.join(folder, name)
            with open(path, 'rb') as handle:
                found[name] = (handle.read(), bool(os.stat(path).st_mode & 0o111))
    return found


def reseal(task_path: str, ruling: str, number: int, env: dict | None = None, capture: list | None = None, extra_scope: list | None = None) -> Outcome:
    """The re-seal step of `queue rule --amend-test`: a writer of the hidden-test role amends the sealed tests as the ruling says, in a workspace the
    engine fills from the key (nobody else reads them), and a reader gives PASS or FAIL on the change. The run is `reseal-<key>-<number>`; it is waited for.
    On PASS the sealed set is replaced (the run folder moves into the key); on FAIL it is kept as it was and the run folder goes to the store's
    `failed-seals/`. The ruling's text is the only thing of the amendment that the caller sees."""
    ctx = prepare(task_path, extra_scope)
    if ctx.task.type != 'code':
        raise StageError('--amend-test is for a code task: an experiment has no hidden tests to amend')
    if seal_mode(ctx.task, ctx.cfg.tasks) == 'off' or not key_exists(ctx.key):
        raise StageError(f'the task has no sealed set {ctx.key}; there is nothing to amend')
    need_hidden_settings(ctx)
    hidden = ctx.cfg.tasks['hidden_tests']
    if sealed.unsealed_by_ruling(store_folder(), ctx.key):
        raise StageError(f'the sealed set {ctx.key} was emptied by a ruling (the last test was dropped); there is nothing to amend')
    recorded = manifest_notes(ctx.key).get('base')
    base = commit_of(ctx.root, recorded if recorded and git(ctx.root, 'cat-file', '-e', f'{recorded}^{{commit}}').returncode == 0 else None)
    before = read_sealed_files(ctx, hidden)
    if not before:
        raise StageError(f'the sealed set {ctx.key} holds no file; there is nothing to amend')
    name, branch = f'reseal-{ctx.key}-{number}', f'reseal/{ctx.key}-{number}'
    refuse_taken_name(ctx, name, branch, 'seal')
    text = make_plan(ctx, 'the re-seal plan', template_text=RESEAL_TEMPLATE).replace(RULING_PLACE, ruling_block(ruling))
    start = commit_with_files(ctx.root, base, before)
    labels = {'task': ctx.task.id, 'revision': ctx.task.revision, 'type': ctx.task.type, 'stage': 'seal', 'reseal': 'yes', 'attempt': number}
    code = launch(ctx, text, name, branch, start, labels, [], False, env, capture)
    if code == 2:
        raise StageError(['the re-seal run did not start: ' + ' | '.join((capture or [])[-3:])])
    return finish_reseal(ctx, name, hidden, before)


def finish_reseal(ctx: Context, name: str, hidden: str, before: dict) -> Outcome:
    """The end of a re-seal run: replace the sealed set when the run is verified (the reader said PASS) and the tests changed, else keep the old set.
    Every trace of the run is taken out of the project either way; the run folder goes into the key (PASS) or into `failed-seals/` (FAIL)."""
    folder = os.path.join(ctx.runs, name)
    state = resume.read_state(folder)
    if state is None:
        raise StageError(f'{folder} is not a run of this project')
    result = resume.read_json(os.path.join(folder, 'result.json')) or {}
    reasons: list[str] = []
    after: dict = {}
    if result.get('verdict') != 'verified':
        reasons = quiet_reasons(folder)
    elif not state.get('result_commit'):
        reasons = ['the run is verified but made no commit: the writer changed nothing']
    else:
        listed = git(ctx.root, 'ls-tree', '-r', '-z', '--full-tree', state['result_commit'], '--', hidden + '/')
        for entry in [item for item in listed.stdout.decode().split('\0') if item]:
            meta, _, path = entry.partition('\t')
            shown = git(ctx.root, 'show', f'{state["result_commit"]}:{path}')
            if shown.returncode == 0:
                after[path] = (shown.stdout, meta.split()[0] == '100755')
        if not after:
            reasons = [f'the amended set holds no file under {hidden}/']
        elif after == before:
            reasons = ['the run is verified but the tests are as they were: the writer changed nothing']
    changed = sorted(path for path in after if path not in before or after[path] != before[path]) + sorted(path for path in before if path not in after)
    replacing = not reasons
    staged = tempfile.mkdtemp(prefix='pangoloop-reseal-files-')
    lines: list[str] = []
    try:
        if replacing:
            stage_files({path: content for path, (content, _mode) in after.items()}, staged)
            for path, (_content, executable) in after.items():
                if executable:
                    os.chmod(os.path.join(staged, path), 0o755)
        lines += remove_traces(ctx.root, name, folder, scrub=sorted(set(before) | set(after)))
        if replacing:
            try:
                said = sealed.put(ctx.key, staged, move_run=name, replace=True, notes=dict(manifest_notes(ctx.key), amended_by_run=name))
            except sealed.Refused as refusal:
                raise StageError([f'pangoloop sealed: {refusal}', f'the run folder is {folder}'], 1) from None
            return Outcome(0, [said] + lines, {'run': name, 'verdict': 'PASS', 'files': sorted(after), 'changed': changed})
        lines = ['the reader did not pass the amendment, and the sealed set is as it was:'] + ['  ' + line for line in reasons] + lines
        try:
            kept_at = sealed.keep_failed_seal(folder, ctx.task.id, ctx.task.revision)
            lines.append(f'the run folder {name} moved into the store as {kept_at}, where workers cannot read it')
        except (OSError, sealed.Refused) as error:
            shutil.rmtree(folder, ignore_errors=True)
            lines.append(f'the run folder {name} could not be kept ({error}) and was deleted (its transcripts hold the tests\' text)')
        return Outcome(1, lines, {'run': name, 'verdict': 'FAIL', 'reasons': reasons})
    finally:
        shutil.rmtree(staged, ignore_errors=True)



def unpriced_budget(ctx: Context) -> list[str]:
    """One line when the task has a `budget_usd` and no model of the routes its run will use has a price: the cost stays unknown, and
    a limit on cost cannot stop anything."""
    if ctx.task.budget_usd is None:
        return []
    cfg = ctx.cfg
    categories = ['default', 'review'] + (['ui'] if getattr(ctx.task, 'ui', False) else [])
    models = []
    for category in categories:
        route = cfg.routes.get(category) if category != 'default' else None
        model = (route or cfg.default_route)[0]
        if model and model not in models:
            models.append(model)
    if any(costs.find_price(cfg.prices, model) for model in models):
        return []
    return [f'note: the task has budget_usd {ctx.task.budget_usd} but none of the models this run will use ({", ".join(models)}) has a '
            'price in [prices] of pangoloop.toml, so the cost stays unknown and the budget cannot stop anything (the time limit still '
            'does). Set the dollars per million tokens, e.g. `[prices."<model id>"]` with input, output, cache_read and cache_write']


def run_task(task_path: str, base: str | None = None, attempt: int = 1, detach: bool = False, max_cost_usd: float | None = None,
             run_seconds: float | None = None, env: dict | None = None, capture: list | None = None, extra_scope: list | None = None) -> Outcome:
    """`max_cost_usd` and `run_seconds` replace the task's own limits (`budget_usd`, `limit_minutes`) when given; `env` is added to
    the engine's environment; `capture` (a list) takes the lines the engine prints instead of the standard output; `extra_scope` is added to the
    task's write scope for this run (the card is not changed)."""
    ctx = prepare(task_path, extra_scope)
    require_template(ctx, 'run')
    task = ctx.task
    if attempt < 1:
        raise StageError('--attempt is 1 or more')
    if seal_mode(task, ctx.cfg.tasks) == 'full' and not key_exists(ctx.key):
        raise StageError(f'the sealed set {ctx.key} does not exist; run `pangoloop task seal {task_path}` first, so that the tests '
                         'or the held-out seeds are made before the work starts')
    notes = manifest_notes(ctx.key) if key_exists(ctx.key) else {}
    base_commit = commit_of(ctx.root, base)
    lines = []
    if notes.get('base') and notes['base'] != base_commit:
        lines.append(f'note: the sealed set was made on the base {notes["base"][:10]}, and this run starts from {base_commit[:10]}')
    if task.type == 'experiment' and not notes.get('work_seeds'):
        raise StageError(f'the sealed set {ctx.key} records no work seeds; seal the task again with `task seal --replace`')
    text = make_plan(ctx, template_for(task, 'run', ctx.cfg.tasks), notes.get('work_seeds'), base_commit)
    name, branch = run_names(task, attempt, 'run')
    refuse_taken_name(ctx, name, branch, 'run')
    labels = {'task': task.id, 'revision': task.revision, 'type': task.type, 'stage': 'run', 'attempt': attempt}
    limits: list[str] = []
    budget = task.budget_usd if max_cost_usd is None else max_cost_usd
    seconds = task.limit_minutes * 60 if run_seconds is None and task.limit_minutes is not None else run_seconds
    if budget is not None:
        limits.append(f'--max-cost-usd={budget}')
    if seconds is not None:
        limits.append(f'--run-seconds={seconds}')
    lines += unpriced_budget(ctx)
    for line in lines:
        if capture is None:
            print(line, flush=True)
        else:
            capture.append(line)
    code = launch(ctx, text, name, branch, base_commit, labels, limits, detach, env, capture)
    if detach:
        if code:
            return Outcome(code, list(capture or []))
        return Outcome(0, [f'the run {name} is running; `pangoloop task finish {name}` gives its ending when it is over'], {'run': name})
    if code == 2:
        return Outcome(2, [])
    return finish_run(ctx, name, task_path)


def outcome_of(folder: str) -> str | None:
    """`met` or `missed`: the last `PANGOLOOP-OUTCOME:` line in the output of the node `final`, or None."""
    found = None
    root = os.path.join(folder, 'workers')
    for worker in sorted(os.listdir(root)) if os.path.isdir(root) else []:
        if not re.fullmatch(r'\d+-final', worker):
            continue
        try:
            with open(os.path.join(root, worker, 'events.jsonl')) as handle:
                for line in handle:
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    output = event.get('output') if event.get('type') == 'tool_result' else None
                    matches = OUTCOME_LINE.findall(output) if isinstance(output, str) else []
                    if matches:
                        found = matches[-1]
        except OSError:
            continue
    return found


def frozen_blocker(root: str, base: str, result: dict) -> list[str]:
    """One line when a scope check names a file that the visible tests froze and that already existed at the base: the work needed to
    change it and could not. Else nothing."""
    frozen = result.get('frozen') or {}
    named = []
    for check_ in result.get('scope_checks') or []:
        for path in list(check_.get('files_outside') or []) + list(check_.get('still_outside') or []):
            if path in frozen and path not in named and git(root, 'cat-file', '-e', f'{base}:{path}').returncode == 0:
                named.append(path)
    if not named:
        return []
    shown = ', '.join(f'`{path}`' for path in named)
    return [f'cause: the work had to change {shown}, which exists in the base and which the visible tests changed, so it is frozen; '
            'tests must go in NEW files only (a test added to a source file blocks the coder); put the tests in a new file, or unfreeze '
            'the file with `pangoloop requests answer ... --unfreeze`']


LIMIT_STOPS = {'time limit': ('--run-seconds', 'run_seconds', 'seconds'), 'cost limit': ('--max-cost-usd', 'max_cost_usd', 'dollars')}


def limit_stop(folder: str) -> dict | None:
    """What a run that the engine stopped by a limit (time, cost: the reasons the engine itself gives; the session limit only makes a
    worker wait) tells about how to go on: {reason, flag, limit, unit, raised (a larger limit to give), accepted, total}; None for any
    other end. `accepted` and `total` count the nodes of the run: those accepted are not run again by `pangoloop resume`."""
    state = resume.read_state(folder) or {}
    result = resume.read_json(os.path.join(folder, 'result.json')) or {}
    reason = result.get('reason') or state.get('stop_reason')
    if reason not in LIMIT_STOPS:
        return None
    flag, key, unit = LIMIT_STOPS[reason]
    limit = (result.get('limits') or state.get('limits') or {}).get(key)
    nodes = result.get('nodes') or {}
    raised = None
    if isinstance(limit, (int, float)) and limit > 0:
        raised = int(round(limit * 1.5)) if unit == 'seconds' else round(limit * 1.5, 2)
    return {'reason': reason, 'flag': flag, 'limit': limit, 'unit': unit, 'raised': raised,
            'accepted': sum(1 for word in nodes.values() if word == 'accepted'), 'total': len(nodes)}


HUMAN_STOPS = ('stopped', 'stopped_by_human')   # the verdicts of a run that a person ended (`pangoloop stop`, Ctrl-C, SIGTERM; a stop at a request)


def human_stop(folder: str) -> dict | None:
    """What a run that a person stopped tells about how to go on: {accepted, total, kept (the accepted nodes), again (the others: they run
    again)}; None for any other end. The run's own words are the verdict `stopped` (`pangoloop stop`, a signal) or `stopped_by_human`; its nodes
    that were accepted are kept by `pangoloop resume`, the one that was working starts again."""
    state = resume.read_state(folder) or {}
    result = resume.read_json(os.path.join(folder, 'result.json')) or {}
    if not {result.get('verdict'), result.get('reason') or state.get('stop_reason')} & set(HUMAN_STOPS):
        return None
    nodes = result.get('nodes') or {}
    kept = [node for node, word in nodes.items() if word == 'accepted']
    return {'reason': 'stopped by a person', 'accepted': len(kept), 'total': len(nodes), 'kept': kept,
            'again': [node for node in nodes if node not in kept]}


def used_seconds(folder: str) -> float | None:
    """The working seconds a run has used over all its segments, as the engine counts them against `--run-seconds` (the segments'
    seconds less the seconds spent waiting for answers); None when the run's state does not say."""
    segments = [item for item in ((resume.read_state(folder) or {}).get('segments') or []) if isinstance(item, dict)]
    if not segments or not all(isinstance(item.get('seconds'), (int, float)) for item in segments):
        return None
    return max(0.0, sum(float(item['seconds']) for item in segments) - sum(float(item.get('waited_seconds') or 0) + float(item.get('measured_seconds') or 0) for item in segments) - timing.excluded_waits(segments))


def limit_refusal(folder: str, name: str, run_seconds: str | None, max_cost_usd: str | None, spent: float | None = None) -> str | None:
    """The sentence that refuses a resume whose new limit is not above what the run has already used (it would stop again at once), or
    None. A limit is the whole limit of the run over all its segments, not an addition. `spent` is the known cost so far (None when it
    is not known: then the cost limit is not judged). Values that are no numbers are for the caller to refuse."""
    found = limit_stop(folder)
    for flag, value, used, unit in (('--run-seconds', run_seconds, used_seconds(folder), 'seconds'),
                                    ('--max-cost-usd', max_cost_usd, spent, 'dollars')):
        try:
            number = float(value) if value is not None else None
        except ValueError:
            continue
        if number is None or used is None or number > used:
            continue
        suggest = found['raised'] if found and found['flag'] == flag and found['raised'] is not None and found['raised'] > used else None
        if suggest is None:
            suggest = int(used * 1.5) + 1 if unit == 'seconds' else round(used * 1.5 + 0.01, 2)
        have = f'{used:.1f} s' if unit == 'seconds' else f'${used:.4f}'
        return (f'the run {name} has already used {have}, so {flag} {value} is too low: the number is the whole new limit of the run '
                f'over all its segments, not an addition. Give a number above {have}, for example {flag} {suggest:g}. Nothing was resumed.')
    return None


def limit_lines(name: str, found: dict, again: str | None = None) -> list[str]:
    """The lines after a stop by a limit: `pangoloop resume <run>` with the flag that raises the limit that stopped it, how many nodes are
    accepted and will not run again, and `--attempt N` (`again`, the command) only as the way to start over from nothing."""
    flag = f'{found["flag"]} {found["raised"]:g}' if found['raised'] is not None else f'{found["flag"]} <a larger value>'
    held = (f' ({found["limit"]:g} {found["unit"]})' if found['limit'] is not None else '')
    counted = (f'{found["accepted"]} of {found["total"]} nodes are already accepted and will not run again' if found['accepted']
               else 'no node was accepted before it stopped, so there is nothing to keep; a node that was working starts again')
    lines = [f'stopped by the {found["reason"]}{held}; the run goes on from where it stopped: pangoloop resume {name} {flag}',
             f'  {counted}. The limit counts all segments of the run, so give the new total']
    if again:
        lines.append(f'start over from nothing only if you want a fresh run: {again}')
    return lines


def kept_after_failure(ctx: Context, name: str, state: dict, labels: dict, task_path: str | None) -> list[str]:
    """What a run that did not verify leaves, how to remove it, and the command that tries again."""
    lines = []
    workspace = state.get('workspace')
    part = resume.ref_part(name)
    listed = git(ctx.root, 'for-each-ref', '--format=%(refname:short)', f'refs/heads/pangoloop/{part}/').stdout.decode().split()
    branch = state.get('result_branch')
    if branch and branch_exists(ctx.root, branch) and branch not in listed:
        listed.append(branch)
    if workspace and os.path.isdir(workspace):
        lines.append(f'kept for inspection: the workspace {workspace}')
    if listed:
        lines.append(f'kept: {len(listed)} branch{"" if len(listed) == 1 else "es"} ({", ".join(listed[:4])}{", ..." if len(listed) > 4 else ""})'
                     ' and the run folder')
    lines.append(f'remove the workspace, the node worktrees and the node branches: pangoloop cleanup {name} --workspace   (it prints each '
                 'branch it removes, and leaves the result branch and the run folder; the report is read from the folder)')
    try:
        attempt = int(labels.get('attempt', 1))
    except ValueError:
        attempt = 1
    again = f'pangoloop task run {task_path or "<task file>"} --attempt {attempt + 1}'
    stopped = limit_stop(os.path.join(ctx.runs, name))
    if stopped:
        lines += limit_lines(name, stopped, again)
    else:
        lines.append('retry: ' + again)
    return lines


def time_and_cost_lines(folder: str, facts: dict) -> list[str]:
    """The run's time (working, and the part spent waiting for answers, which the time limit does not count) and its cost by the
    rule that an unknown cost is not shown as a number. Two lines; `facts` gets `wall_seconds`, `waited_seconds`, `cost_usd`."""
    from pangoloop import report
    try:
        data = report.build(folder)
    except Exception:   # the summary never fails for want of a report
        return []
    wall, waited = data.get('wall_seconds'), data.get('waited_seconds')
    facts.update(wall_seconds=wall, waited_seconds=waited, cost_usd=data['cost']['usd'], cost_partial=data['cost']['partial'])
    limit = (data.get('limits') or {}).get('run_seconds')
    text = 'time unknown' if wall is None else f'time {wall:g} s'
    if waited:
        text += f', of which {waited:g} s waiting for answers (the time limit does not count it)'
    elif waited is None and wall is not None:
        text += ' (the waiting for answers was not measured)'
    if limit is not None:
        text += f'; limit {limit:g} s of working time'
    return [text, 'cost ' + costs.cost_text(data['cost'], data['sessions'])]


OUTCOME_MEANING = {'met': 'the measurement reached what the card asks', 'missed': 'the measurement did not reach what the card asks'}


def hidden_seen_sentence(name: str, kinds: str, outcome: str | None = None) -> str:
    """The sentence of a run that ended verified while a worker used the hidden tests (`kinds`: who and how, from `sealed seen`). For an
    experiment `outcome` (met or missed) is said first: the finding about the hidden tests is not the result of the experiment."""
    if outcome:
        return (f'the run {name} ended verified; outcome: {outcome} ({OUTCOME_MEANING.get(outcome, "see the report")}); hidden_seen=yes ({kinds}): a '
                'worker used the hidden tests, so the pass proves less than a pass without that use. The result stays; it is not merged until a '
                'person has judged it')
    return (f'the run {name} ended verified, but hidden_seen=yes ({kinds}): a worker used the hidden tests, so the pass proves less than a pass '
            'without that use. The result stays; it is not merged until a person has judged it')


def finish_run(ctx: Context, name: str, task_path: str | None = None, gate_seen: bool = False) -> Outcome:
    """The ending of a `task run`: the verdict, the branch and its commit, the outcome of an experiment, whether a worker's
    transcript shows the sealed store, and the next commands."""
    folder = os.path.join(ctx.runs, name)
    state = resume.read_state(folder)
    if state is None:
        raise StageError(f'{folder} is not a run of this project')
    task = ctx.task
    result = resume.read_json(os.path.join(folder, 'result.json')) or {}
    verified = result.get('verdict') == 'verified'
    lines = [f'run {name}: ' + ('verified' if verified else f'not verified (verdict {result.get("verdict") or "none"}'
                                + (f', {result["reason"]}' if result.get('reason') else '') + ')')]
    facts: dict = {'run': name, 'verified': verified, 'verdict': result.get('verdict')}
    lines += time_and_cost_lines(folder, facts)
    records = measure.records_of(folder)
    if records:
        facts['measured'] = records
        lines += measure.record_lines(records)
    saying = acceptor.record_of(folder)
    if saying:
        facts['acceptance'] = saying
        lines += acceptor.record_lines(saying)
    branch, commit = state.get('result_branch'), state.get('result_commit')
    if verified and commit:
        listed = git(ctx.root, 'log', '--format=%h %s', f'{state["base"]}..{branch}').stdout.decode().strip().splitlines()
        lines.append(f'branch {branch}: {len(listed)} commit{"" if len(listed) == 1 else "s"} on the base {state["base"][:10]}'
                     + (f', {listed[0]}' if listed else ''))
        facts.update(branch=branch, commit=commit, commits=len(listed))
    elif verified:
        lines.append('the run is verified but changed nothing, so it made no commit')
    else:
        lines += ['  ' + line for line in quiet_reasons(folder)[1:]]
    lines += frozen_blocker(ctx.root, state['base'], result)
    outcome = None
    if task.type == 'experiment':
        outcome = outcome_of(folder)
        lines.append(f'outcome: {outcome}' if outcome else 'outcome: none; the final measurement printed no `PANGOLOOP-OUTCOME: met|missed` line')
        facts['outcome'] = outcome
    try:
        seen = sealed.seen(name)
        label = seen['label']
        facts['hidden_seen'] = label
        facts['sealed_lines_removed'] = seen.get('sealed_lines_removed', 0)
        if seen.get('sealed_lines_removed'):
            lines.append(f"sealed_lines_removed={seen['sealed_lines_removed']}: lines of the sealed files that a checked command printed were replaced in its output (kind: scrubbed; it alone does not make hidden_seen=yes)")
        facts['hidden_seen_nodes'] = {worker['node']: worker['kinds'] for worker in seen['workers'] if worker['found']}
        if label == 'yes':
            kinds = '; '.join(f"{worker['worker']}: " + ', '.join(f'{what} ({sealed.kind_text(worker, what)})' for what in worker['kinds'])
                              for worker in seen['workers'] if worker['found'] and (not worker['repair_of_checked_node'] or 'act' in worker['kinds'].values()))
            lines.append('hidden_seen=yes: ' + kinds + f'; read `pangoloop sealed seen {name}`')
            facts['hidden_seen_text'] = kinds
        else:
            lines.append('hidden_seen=no: no worker\'s call read the store or ran a `sealed` command that was not refused')
            if seen['note']:
                lines.append('  note: ' + seen['note'])
    except sealed.Refused as refusal:
        label = None
        lines.append(f'hidden_seen: not checked ({refusal})')
    on_base = compile_on_base(result)
    if on_base:
        facts.update(on_base)
        lines.append(f'tests_compile_base={on_base["tests_compile_base"]}: the compile command exited {on_base["tests_compile_exit"]} on the base '
                     'with the visible tests in place; the reviewer was given its last lines')
    labels = {'hidden_seen': label} if label else {}
    if on_base:
        labels['tests_compile_base'] = on_base['tests_compile_base']
    note = store.add_labels(folder, labels)
    if note:
        lines.append(note)
    if verified:
        lifecycle.cleanup(folder, workspace=True)
    else:
        lines += kept_after_failure(ctx, name, state, run_labels(folder), task_path)
    lines += ['next:', f'  pangoloop report {name}',
              f'  pangoloop db query "SELECT run, verdict, cost_usd, labels FROM v_runs WHERE json_extract(labels, \'$.task\') = \'{task.id}\'"']
    blocked = verified and gate_seen and facts.get('hidden_seen') == 'yes'
    if blocked:
        facts['hidden_seen_blocked'] = True
        lines += [hidden_seen_sentence(name, facts.get('hidden_seen_text', ''), outcome),
                  f'  `pangoloop task finish {name} --accept-seen` accepts it (you have read `pangoloop sealed seen {name}`); '
                  'a run in the queue is judged with `pangoloop queue rule <id> --accept --reason ...`, `--retry`, or `queue return`']
    elif verified and commit:
        try:
            attempt = int(run_labels(folder).get('attempt', 1))
        except ValueError:
            attempt = 1
        more = (f' --attempt {attempt}' if attempt > 1 else '') + (' --report-only' if task.type == 'experiment' else '')
        lines.append(f'  pangoloop task merge {task_path or "<task file>"}{more}      # puts the result into main; replays it first when main has moved')
        lines.append(f'  git merge --ff-only {branch}      # the plain git way, into the branch you are on, when it is the base')
    code = 0 if verified and not blocked and not (task.type == 'experiment' and outcome is None) else 1
    return Outcome(code, lines, facts)


def finish(run_name: str, replace: bool = False, accept_seen: bool = False) -> Outcome:
    """The ending of a run started with `--detach`, from the run's name; the task file is not needed (its id and revision are in the
    run's labels)."""
    root = project_root()
    project.apply(root)
    folder = os.path.join(paths.runs_folder(), run_name)
    state = resume.read_state(folder)
    if state is None:
        raise StageError(f'{folder} is not a run of this project (no state file)')
    facts = status.run_state(folder)
    if facts['state'] == 'running':
        raise StageError(f'the run {run_name} is still running; `pangoloop status {run_name}` shows how far it is. Finish it when it is over')
    labels = run_labels(folder)
    if not labels.get('task') or labels.get('stage') not in ('seal', 'run'):
        raise StageError(f'the run {run_name} was not started by `pangoloop task` (it has no task and stage labels)')
    standing = types.SimpleNamespace(id=labels['task'], revision=int(labels.get('revision', 1)), type=labels.get('type', 'code'))
    ctx = Context(root, standing, config.load(), f'{standing.id}-r{standing.revision}')
    if labels['stage'] == 'seal':
        return finish_seal(ctx, run_name, replace)
    return finish_run(ctx, run_name, None, gate_seen=not accept_seen)


# ---------------------------------------------------------------- the command line

HELP = '''usage: pangoloop task <stage> <task file> [options]

The stages of one task, from its file to a verified branch. Each is a command; nothing here writes to the project folder's files,
index or HEAD.

  check  <task file>                         the faults of the file, or one line that says it is good
  plan   <task file> [--stage seal|run] [--base <commit>] [--attempt N]
                                             print the plan that stage would run, after the static check; starts nothing
  read   <task file>                         the project's readers ([readers]) read the task file once each; gates nothing
  baseline [--base <commit>] [--force]       the commands of [tasks] (tests_compile, checks) on a clean copy of the base: each must exit 0
                                             and leave the copy clean (no tracked file changed, no file git does not ignore); kept
                                             for the base and the commands, so several tasks sealed on one base run it once
  seal   <task file> [--base <commit>] [--from <folder>] [--replace] [--detach] [--no-baseline]
                                             make the sealed set `<id>-r<revision>`: the hidden tests of a code task (a run of the
                                             template code-seal.md, or the files of --from), the seeds of an experiment (no run)
  run    <task file> [--base <commit>] [--attempt N] [--detach]
                                             an isolated run of the task's template (code.md or experiment.md); the result is one
                                             commit on the branch task/<id>-r<revision> (-a<N> from attempt 2)
  finish <run name> [--replace] [--accept-seen]
                                             the ending of a run started with --detach (a seal run or a task run). A run that ends
                                             verified with hidden_seen=yes (a worker used the hidden tests) exits 1 and says so, the
                                             sealed set and the result staying; --accept-seen is your judgement that it may stand
  measure <task file> <item number> [--out <file>]
                                             run the command of one `[measured]` requirement of the card here with a fresh seed base
                                             (PANGOLOOP_SEED_BASE, PANGOLOOP_N); its last output line must be `VALUE <number>`; exit 0
                                             when the number is inside the item's band, else 1; writes measured-<item>.json
  diff-guard <task file> --base <commit>     faults the change of this tree against the base that touches the card's `measure_paths`,
                                             or deletes, weakens or skips an existing test (`[tasks] test_paths`) the card does not
                                             list in `tests_may_change`; exit 0 with none, else 1
  observe <id> -- <command...>               for the acceptor of a run: runs the command (only one that starts with a prefix of [tasks]
                                             acceptance_tools, within acceptor_minutes) and records it in the observations log under <id>
  base-reason <hidden folder> [--mode ask|required] -- <hidden command>
                                             the acceptance command of code-seal.md: the hidden command must fail here, and the texts
                                             that <hidden folder>/BASE-FAILURES.md states must be in its output
  templates [--write-missing] [--diff <name>] [--write <name> ...] [--write-differing]
                                             each shipped template and each role the templates use: same, differs or missing in this
                                             project; --write-missing writes the missing ones only; --diff shows how one differs;
                                             --write replaces the named ones with the shipped text and --write-differing every
                                             one that differs (it lists them first); no other command writes a template
  merge  <task file> [--attempt N] [--into <branch>] [--report-only] [--detach]
                                             put the verified task into main (or --into), replaying it when main has moved (see
                                             `pangoloop task merge --help`)

The project says what the plans need in [tasks] of pangoloop.toml (checks, tests_compile, hidden_tests, hidden_command); the plan
templates are .pangoloop/templates/code.md, code-seal.md and experiment.md (`pangoloop init` writes them; edit them; a package
that ships a new one leaves yours alone, and `task templates` says which are missing).
Exit status: 0 done (a task run: verified; an experiment: with an outcome, met or missed), 1 not done (the reason is printed),
2 a fault found before anything started (the task file, a missing setting or sealed set, a name that exists).
'''


def build_parser():
    import argparse
    parser = argparse.ArgumentParser(prog='pangoloop task', add_help=False)
    commands = parser.add_subparsers(dest='command')
    for name in ('check', 'read'):
        commands.add_parser(name, add_help=False).add_argument('file')
    plan_parser = commands.add_parser('plan', add_help=False)
    plan_parser.add_argument('file')
    plan_parser.add_argument('--stage', default='run')
    plan_parser.add_argument('--base')
    plan_parser.add_argument('--attempt', type=int, default=1)
    seal_parser = commands.add_parser('seal', add_help=False)
    seal_parser.add_argument('file')
    seal_parser.add_argument('--base')
    seal_parser.add_argument('--from', dest='source')
    seal_parser.add_argument('--replace', action='store_true')
    seal_parser.add_argument('--detach', action='store_true')
    seal_parser.add_argument('--no-baseline', action='store_true')
    baseline_parser = commands.add_parser('baseline', add_help=False)
    baseline_parser.add_argument('--base')
    baseline_parser.add_argument('--force', action='store_true')
    run_parser = commands.add_parser('run', add_help=False)
    run_parser.add_argument('file')
    run_parser.add_argument('--base')
    run_parser.add_argument('--attempt', type=int, default=1)
    run_parser.add_argument('--detach', action='store_true')
    templates_parser = commands.add_parser('templates', add_help=False)
    templates_parser.add_argument('--write-missing', action='store_true')
    templates_parser.add_argument('--diff')
    templates_parser.add_argument('--write', nargs='+')
    templates_parser.add_argument('--write-differing', action='store_true')
    finish_parser = commands.add_parser('finish', add_help=False)
    finish_parser.add_argument('run')
    finish_parser.add_argument('--replace', action='store_true')
    finish_parser.add_argument('--accept-seen', action='store_true', dest='accept_seen')
    return parser


class _Usage(Exception):
    pass


def parse(argv: list[str]):
    """The arguments of a stage; a wrong one raises _Usage with the sentence (argparse would exit)."""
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
    """`pangoloop task ...`; the project has been chosen by the command line already."""
    if not argv or argv[0] in ('-h', '--help', 'help'):
        print(HELP, file=sys.stdout if argv else sys.stderr)
        return 0 if argv else 2
    if argv[0] == 'observe':   # the acceptor's only way to look at the product (pangoloop/acceptor.py); it needs no task file
        return acceptor.main(argv)
    if argv[0] in ('measure', 'diff-guard'):   # commands of a plan's acceptance nodes (pangoloop/measure.py); they need no project
        return measure.main(argv)
    if argv[0] == 'base-reason':   # the acceptance command of code-seal.md; it needs no project, only the tree it runs in
        return base_reason(argv[1:])
    try:
        args = parse(argv)
    except _Usage as usage:
        print(f'pangoloop task: {usage}\n', file=sys.stderr)
        print(HELP, file=sys.stderr)
        return 2
    if not args.command:
        print(HELP, file=sys.stderr)
        return 2
    try:
        if args.command == 'check':
            outcome = check(args.file)
        elif args.command == 'plan':
            outcome = plan(args.file, args.stage, args.base, args.attempt)
        elif args.command == 'read':
            outcome = read(args.file)
        elif args.command == 'seal':
            outcome = seal(args.file, args.base, args.source, args.replace, args.detach, args.no_baseline)
        elif args.command == 'baseline':
            outcome = baseline(args.base, args.force)
        elif args.command == 'run':
            outcome = run_task(args.file, args.base, args.attempt, args.detach)
        elif args.command == 'templates':
            outcome = templates(args.write_missing, args.diff, args.write, args.write_differing)
        else:
            outcome = finish(args.run, args.replace, args.accept_seen)
    except tasks.TaskError as error:
        print('\n'.join(error.faults))
        return 2
    except StageError as error:
        print('\n'.join(error.lines), file=sys.stderr if error.code == 2 else sys.stdout)
        return error.code
    for line in outcome.lines:
        print(line)
    return outcome.code
