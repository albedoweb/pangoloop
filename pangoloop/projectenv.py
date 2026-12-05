"""The environment of the project's own commands: one function for every command the engine runs, in a run or outside one.

A check that reads `$PANGOLOOP_BASE`, or a build folder that `[env]` sets per slot, must see the same thing when the engine runs it
on a copy of the base (`task baseline`, the on-base check of `task seal`, `sealed run` by hand) as inside a run. So the variables
come from `environment()` and nowhere else:

  - the `[env]` table of the configuration, its placeholders expanded;
  - `PANGOLOOP_RUN`, `PANGOLOOP_RUN_DIR`, `PANGOLOOP_BASE` (the commit being checked, or the base of the work),
    `PANGOLOOP_SLOT`, `PANGOLOOP_REPO` (the project folder) and, where there is a workspace, `PANGOLOOP_WORKSPACE`;
  - for the commands of a task's runs `PANGOLOOP_TASK`, `PANGOLOOP_TASK_REVISION`, `PANGOLOOP_TASK_TYPE` and `PANGOLOOP_TASK_FILE`;
    where there is no task (the baseline) none of them is set, whatever the caller's own environment holds;
  - never `PANGOLOOP_WORKER`, which only a model session has.

Outside a run `outside()` makes the pieces a run has: a name for the stage (`{run}`), a folder the command runs in (`{workspace}`),
a folder for `{run_dir}`, and a slot taken from the pool for as long as the commands need it and given back after."""
import contextlib
import dataclasses
import os
import shutil
import tempfile

from pangoloop import config, slots

TASK_VARIABLES = ('PANGOLOOP_TASK', 'PANGOLOOP_TASK_REVISION', 'PANGOLOOP_TASK_TYPE', 'PANGOLOOP_TASK_FILE')


def task_variables(task) -> dict[str, str]:
    """The four variables of a task's runs; `PANGOLOOP_TASK_FILE` is the path of the task file as the stage read it."""
    path = getattr(task, 'path', None)
    return {'PANGOLOOP_TASK': task.id, 'PANGOLOOP_TASK_REVISION': str(task.revision), 'PANGOLOOP_TASK_TYPE': task.type,
            'PANGOLOOP_TASK_FILE': os.path.realpath(path) if path else ''}


def environment(parent: dict, expanded: dict, *, run: str, run_dir: str, base: str, project: str, slot: int,
                workspace: str | None = None, task=None, keep_task: bool = False, added: dict | None = None) -> dict:
    """The environment of one command of the project. `parent` is the engine's own; `expanded` the `[env]` table with its places
    replaced (config.expand_env). `task` (a tasks.Task) sets the task variables; without it they are dropped from the
    parent's, unless `keep_task` (a run's own children keep what the stage that started the run gave the engine)."""
    env = dict(parent)
    env.update(expanded)
    env.update(PANGOLOOP_RUN=run, PANGOLOOP_RUN_DIR=run_dir, PANGOLOOP_BASE=base, PANGOLOOP_REPO=project, PANGOLOOP_SLOT=str(slot))
    if workspace:
        env['PANGOLOOP_WORKSPACE'] = workspace
    else:
        env.pop('PANGOLOOP_WORKSPACE', None)
    env.pop('PANGOLOOP_WORKER', None)   # only a model session has it (graph.Run.worker adds it)
    env.pop('PANGOLOOP_WORKER_VIA', None)
    if task is not None:
        env.update(task_variables(task))
    elif not keep_task:
        for name in TASK_VARIABLES:
            env.pop(name, None)
    env.update(added or {})
    return env


def tree_label(cwd: str | None, workspace: str | None) -> str:
    """The `{tree}` of a folder a command or worker starts in: `root` for the workspace (or the project folder) and anything under it,
    else the name of the node's tree (`tree_name` of the node id) that the folder is, or is inside of (`.../n/<name>` in a slot,
    `<run folder>/wt/<node id>` in a run's own folder)."""
    from pangoloop import slottrees
    if not cwd:
        return 'root'
    real, base = os.path.realpath(cwd), os.path.realpath(workspace) if workspace else ''
    if base and (real == base or real.startswith(base + os.sep)):
        return 'root'
    parts = real.split(os.sep)
    for index in range(len(parts) - 1, 0, -1):
        if parts[index - 1] in ('n', 'wt'):
            return slottrees.tree_name(parts[index])
    return 'root'


def entries_naming(table: dict, *words: str) -> dict:
    """The entries of the `[env]` table (as written) whose value names one of `words` in braces: what must be expanded again for each
    folder a command starts in."""
    return {name: text for name, text in table.items() if isinstance(text, str) and any('{' + word + '}' in text for word in words)}


@dataclasses.dataclass
class Outside:
    """What a command run outside a run has: the folder it runs in, the folder for `{run_dir}`, its environment, its slot."""
    copy: str
    run_dir: str
    env: dict
    slot: int
    excluded: list = dataclasses.field(default_factory=list)   # `[paths] trees_exclude` (a caller that unpacks into `copy` leaves these out)
    staged: list = dataclasses.field(default_factory=list)   # names (relative to `copy`) of files the caller put there that must not stay in a tree
    tree: bool = False   # True: `copy` is the slot's own `check` tree (`[paths] trees = "slot"`), already showing the base: the caller must not unpack into it


@contextlib.contextmanager
def outside(root: str, cfg, run: str, base: str, runs: str, task=None, strip: tuple = ('PANGOLOOP_SEALED',), prefix: str = 'pangoloop-',
            tree: bool = False, announce=None):
    """For commands the engine runs on a throwaway copy, with no run: yields an `Outside` whose `copy` is an empty folder for the
    caller to fill. `run` is the stage's name; a slot is taken from the pool of `runs` for the duration and given back. The
    environment is the engine's without the names in `strip` (the sealed store's place, so that a check cannot read what a run
    keeps from its workers), then `environment()`. With `tree` and `[paths] trees = "slot"` the copy is the `check` tree of the slot taken
    (a slot that no run keeps parked), made to show `base` in place, so that its build output is still there for the next check;
    it is cleaned in place when the stage ends (`Outside.tree`). Otherwise an empty temporary folder, as always. With `announce` (a
    function of one line) and a `[paths] trees_exclude` list, the line of `sparse.notice` is given to it before the tree is made."""
    from pangoloop import slottrees, sparse   # a late import: slottrees needs project, which needs config
    excluded = list(getattr(cfg, 'trees_exclude', None) or [])   # `[paths] trees_exclude`: the check tree does not hold these
    if announce and excluded:
        announce(sparse.notice(excluded, 'the tree of this check'))
    keep_place = tree and slottrees.mode(root) == 'slot'
    number, handle = slots.take_slot(runs, avoid_claimed=True) if keep_place else slots.take_slot(runs)
    try:
        if keep_place:
            copy = slottrees.check_path(runs, number)
            run_dir = tempfile.mkdtemp(prefix=prefix)
            try:
                hidden = slottrees.hidden_folder(root)
                slottrees.scrub_slot(runs, number, hidden)
                slottrees.take_tree(root, copy, base, hidden=hidden, exclude=excluded)
                expanded = config.expand_env(cfg.env, root, run, run_dir, copy, number, cwd=copy, tree='check')
                parent = {name: value for name, value in os.environ.items() if name not in strip}
                sparse.add_to(parent, excluded)
                env = environment(parent, expanded, run=run, run_dir=run_dir, base=base, project=root, slot=number, workspace=copy,
                                  task=task)
                here = Outside(copy, run_dir, env, number, excluded=excluded, tree=True)
                try:
                    yield here
                finally:   # a staged file goes even when it is ignored by git (hidden tests never stay in a tree)
                    for name in here.staged:
                        try:
                            os.remove(os.path.join(copy, name))
                        except OSError:
                            pass
            finally:
                shutil.rmtree(run_dir, ignore_errors=True)
                if os.path.isdir(copy):   # nothing a command or a staged file made stays in the tree; ignored build output does
                    slottrees.repoint(copy, base, hidden=hidden, leaving=True)
            return
        with tempfile.TemporaryDirectory(prefix=prefix) as folder:
            copy, run_dir = os.path.join(folder, 'copy'), os.path.join(folder, 'run')
            os.makedirs(copy)
            os.makedirs(run_dir)
            expanded = config.expand_env(cfg.env, root, run, run_dir, copy, number, cwd=copy, tree='check')
            parent = {name: value for name, value in os.environ.items() if name not in strip}
            sparse.add_to(parent, excluded)
            env = environment(parent, expanded, run=run, run_dir=run_dir, base=base, project=root, slot=number, workspace=copy,
                              task=task)
            yield Outside(copy, run_dir, env, number, excluded=excluded)
    finally:
        slots.release([handle])
