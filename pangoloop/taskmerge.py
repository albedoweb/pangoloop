"""The merge stage of a task: `pangoloop task merge <task file> [--attempt N] [--into <branch>] [--report-only] [--detach]`.

A verified task is ONE commit R on its branch `task/<id>-r<revision>` (`-a<N>` for an attempt), on top of the base B it started from.
This stage puts it into the project's main branch (`--into`, default `main`) so that the branch stays linear, one task being one
commit, and so that nothing of the owner's checkout is ever overwritten. It is a command for one task; a loop over many tasks calls
the function `merge_task` below, which returns an `Outcome` (pangoloop/taskstages.py) and prints only what must be said while it
works (a wait for another merge; the lines of the engine's own run).

  1. The task's run must have ended verified, its branch must hold one commit on its base, and (an experiment) its outcome must
     be `met`, or `--report-only` merges the files under the report folder (`reports/<id>/`, see `[tasks] reports`) alone.
  2. One merge at a time for a branch of a repository: a file lock in the repository's common git folder, held for the whole stage.
  3. M, the tip of the branch now. M equals B: the result is R's tree and nothing runs again. Else git is asked whether R's change
     applies to M (`git merge-tree --write-tree`; an older git gets a cruder answer, said in the facts), and an isolated run
     `merge-<id>-r<revision>` from the base M does the rest: the template merge-clean.md (replay R, then the final checks) or
     merge-conflict.md (replay R with the `merger` role, checks with repair rounds, review, final checks).
  4. The new commit: the result tree, parent M, the project's own git identity, the task's title and `Task: <id> r<revision>`.
  5. The branch moves forward only. A checkout that has the branch gets `git merge --ff-only` run THERE, so that git itself refuses
     when a file the move touches is changed and not committed; then nothing moves, the stage ends with exit status 3, and the
     same command later finishes the same commit without running anything again while the branch has not moved. A branch no
     checkout holds is moved with `git update-ref <ref> <new> <M>`. Nothing is stashed, reset, checked out or cleaned. Nothing is pushed.
  6. A branch that moved while the stage worked starts the stage again, at most three starts.

Exit status: 0 merged, 1 not merged (the reason is said; the branch did not move), 2 refused before anything was started, 3 the
owner's checkout is in the way (try again later).
"""
import contextlib
import dataclasses
import fcntl
import json
import os
import re
import subprocess
import sys
import tempfile
import time

from pangoloop import config, killpoint, lifecycle, paths, project, resume, status, tasks, taskstages
from pangoloop import detach as engine_start
from pangoloop.taskstages import Outcome, StageError

MAX_STARTS = 3
CLEAN_TEMPLATE, CONFLICT_TEMPLATE = 'merge-clean.md', 'merge-conflict.md'
FACTS_FILE = 'merge.json'
PENDING_FILE = 'merge-pending.json'
RUN_INTENT_FILE = 'merge-run.json'   # the merge run that is about to start, written before it starts (in the task's run folder)
LOCK_POLL = 0.2
FALLBACK = False   # a test-only switch: answer as an old git would, without `git merge-tree --write-tree`


def git(cwd: str, *args: str, data: bytes | None = None, env: dict | None = None) -> subprocess.CompletedProcess:
    """One git command (through the engine's retry on a lock); the output is bytes."""
    return resume.run_git(['git', '-c', 'core.quotepath=off', *args], cwd=cwd, capture_output=True, input=data,
                          env=dict(os.environ, **env) if env else None)


def said(done: subprocess.CompletedProcess) -> str:
    return done.stdout.decode(errors='replace').strip()


def failure_of(done: subprocess.CompletedProcess) -> str:
    return (done.stderr.decode(errors='replace').strip() or said(done))[-400:]


@dataclasses.dataclass
class Job:
    ctx: taskstages.Context
    task_path: str
    attempt: int
    branch: str
    report_only: bool
    say: object
    facts: dict
    run: str = ''            # the task's run name
    folder: str = ''         # its folder
    base: str = ''           # B
    commit: str = ''         # R
    task_branch: str = ''
    identity: tuple = ()
    began: float = 0.0
    accept_missed: str | None = None   # `--accept-missed --reason`: the reason the owner gave for merging the whole result of an experiment that missed
    verified: dict | None = None   # the run that proved the result when it is not the task's own run: {'run', 'commit'} (a ruling's final run)

    @property
    def key(self) -> str:
        return self.ctx.key + (f'-a{self.attempt}' if self.attempt > 1 else '')

    @property
    def pending_ref(self) -> str:
        return f'refs/pangoloop/merge/{self.key}'

    @property
    def pending_path(self) -> str:
        return os.path.join(self.folder, PENDING_FILE)

    def clock(self, part: str, since: float) -> None:
        seconds = self.facts['seconds']
        seconds[part] = round(seconds.get(part, 0) + time.monotonic() - since, 1)


# ---------------------------------------------------------------- what is merged

def check_task_run(job: Job) -> None:
    """The task's run and branch, or a refusal that says why."""
    ctx, task = job.ctx, job.ctx.task
    job.run, job.task_branch = taskstages.run_names(task, job.attempt, 'run')
    job.folder = os.path.join(ctx.runs, job.run)
    state = resume.read_state(job.folder)
    if state is None:
        raise StageError(f'there is no run {job.run} in this project ({job.folder}); `pangoloop task run {job.task_path}`'
                         + (f' --attempt {job.attempt}' if job.attempt > 1 else '') + ' makes it')
    # the verdict is read from the run that proved the result: the task's own run, or the final run of a ruling (`--recheck`, `--drop-test`) that
    # checked the same commit again; the task's run keeps the record of how it ended
    if job.verified is None:   # `pangoloop task merge` by hand: the labels of the final runs say whether a ruling's final run verified this task run's result
        other = taskstages.proof_run(job.folder)
        if other:   # (that run started from the checked commit: its base is the commit)
            job.verified = {'run': other, 'commit': (resume.read_state(os.path.join(ctx.runs, other)) or {}).get('base')}
    proof = (job.verified or {}).get('run') or job.run
    result = resume.read_json(os.path.join(ctx.runs, proof, 'result.json')) or {}
    if result.get('verdict') != 'verified':
        raise StageError(f'the run {proof} is not verified (verdict {result.get("verdict") or "none: it has not ended"}); only a '
                         'verified task is merged')
    if taskstages.run_labels(job.folder).get('task') not in (None, task.id):
        raise StageError(f'the run {job.run} belongs to another task ({taskstages.run_labels(job.folder).get("task")})')
    wanted = (job.verified or {}).get('commit') or state.get('result_commit')
    if not wanted:
        raise StageError(f'the run {proof} is verified but made no commit, so there is nothing to merge')
    job.base = state['base']
    root = ctx.root
    tip = git(root, 'rev-parse', '--verify', '-q', f'refs/heads/{job.task_branch}^{{commit}}')
    if tip.returncode:
        raise StageError(f'the branch {job.task_branch} does not exist in {root}; the verified commit of the run is '
                         f'{wanted[:10]}')
    job.commit = said(tip)
    count = int(said(git(root, 'rev-list', '--count', f'{job.base}..{job.commit}')) or 0)
    if count != 1:
        raise StageError(f'the branch {job.task_branch} holds {count} commits on its base {job.base[:10]}; a task is one commit, so '
                         'nothing was merged')
    if said(git(root, 'rev-parse', f'{job.commit}^')) != job.base:
        raise StageError(f'the commit of {job.task_branch} is not on its base {job.base[:10]}; nothing was merged')
    if job.commit != wanted:
        raise StageError(f'the branch {job.task_branch} is at {job.commit[:10]}, but the verified commit of the run is '
                         f'{wanted[:10]}: the branch was changed after the run; nothing was merged')


def check_experiment(job: Job) -> None:
    task = job.ctx.task
    if job.accept_missed is not None and job.report_only:
        raise StageError('--accept-missed merges the whole result and --report-only only the report: one of them')
    if job.accept_missed is not None and task.type != 'experiment':
        raise StageError(f'the task {task.id} is a {task.type} task: --accept-missed is for an experiment whose outcome is missed')
    if job.report_only and task.type != 'experiment':
        raise StageError('--report-only is for an experiment: it merges the files under the report folder (reports/<id>/, see `[tasks] reports`) '
                         'of the task, and a code task has none')
    if task.type != 'experiment':
        return
    outcome = taskstages.outcome_of(job.folder)
    job.facts['outcome'] = outcome
    if job.report_only:
        return
    if job.accept_missed is not None and outcome != 'missed':
        raise StageError(f'the experiment {task.id} has the outcome {outcome}: --accept-missed is for an outcome that is missed' if outcome
                         else f'the run {job.run} printed no `PANGOLOOP-OUTCOME: met|missed` line, so nobody can say the experiment missed; nothing was merged')
    if outcome == 'missed' and job.accept_missed is not None:
        job.facts['accepted_missed'] = {'reason': job.accept_missed}   # the whole result goes in: the ordinary merge from here on
        return
    if outcome == 'missed':
        raise StageError([f'the experiment {task.id} missed its target (outcome: missed), so its change is not merged by itself',
                          f'`pangoloop task merge {job.task_path} --report-only` merges only the files under {config.reports_folder(job.ctx.cfg.tasks)}/{task.id}/; '
                          f'`pangoloop task merge {job.task_path} --accept-missed --reason "..."` merges the whole result',
                          'whether the change goes in, or the task goes back, is for the owner or the main agent to decide'])
    if outcome is None:
        raise StageError(f'the run {job.run} printed no `PANGOLOOP-OUTCOME: met|missed` line, so nobody can say the experiment '
                         'met its target; nothing was merged')


def project_identity(root: str) -> tuple[str, str]:
    """The project folder's own git identity (never the engine's working one), or a refusal that names the missing setting."""
    name = said(git(root, 'config', '--get', 'user.name'))
    mail = said(git(root, 'config', '--get', 'user.email'))
    missing = [key for key, value in (('user.name', name), ('user.email', mail)) if not value]
    if missing:
        raise StageError(f'the project has no git identity: {" and ".join(missing)} {"is" if len(missing) == 1 else "are"} not set in '
                         f'{root}. The merge commit is made in the owner\'s name, so say who that is: '
                         + ' ; '.join(f'git config {key} "..."' for key in missing))
    return name, mail


# ---------------------------------------------------------------- one merge at a time

def lock_path(root: str, branch: str) -> str:
    common = resume.common_dir(root)
    if not common or not os.path.isdir(common):
        raise StageError(f'{root} is not in a git repository')
    return os.path.join(common, 'pangoloop-merge-' + re.sub(r'[^A-Za-z0-9._-]', '_', branch) + '.lock')


def holder_text(path: str) -> str:
    try:
        with open(path) as handle:
            info = json.load(handle)
        return f'the merge of {info["task"]} (process {info["pid"]})'
    except (OSError, ValueError, KeyError):
        return 'another merge'


@contextlib.contextmanager
def merge_lock(job: Job):
    """Holds the lock of this branch for the whole stage; a second merge says that it waits, and for whom, then waits."""
    path = lock_path(job.ctx.root, job.branch)
    handle = os.open(path, os.O_CREAT | os.O_RDWR, 0o644)
    began, told = time.monotonic(), None
    try:
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                holder = holder_text(path)
                if holder != told:
                    job.say(f'waiting for {holder} to end: one merge at a time into {job.branch}')
                    told = holder
                time.sleep(LOCK_POLL)
        job.facts['seconds']['lock_wait'] = round(time.monotonic() - began, 1)
        os.ftruncate(handle, 0)
        os.write(handle, json.dumps({'task': f'{job.ctx.task.id} r{job.ctx.task.revision}', 'pid': os.getpid()}).encode())
        try:
            yield
        finally:
            os.ftruncate(handle, 0)
    finally:
        os.close(handle)   # closing the file releases the lock


# ---------------------------------------------------------------- what git says, and the plan of the merge run

def changed_files(root: str, old: str, new: str) -> list[str]:
    return [item for item in git(root, 'diff', '--name-only', '--no-renames', '-z', old, new).stdout.decode(errors='replace').split('\0') if item]


def ask_git(job: Job, tip: str) -> tuple[bool, list[str], str]:
    """(conflict, the files in conflict, how it was found): does R's change apply to the tip as it stands?"""
    root = job.ctx.root
    if not FALLBACK:
        done = git(root, 'merge-tree', '--write-tree', '-z', '--name-only', f'--merge-base={job.base}', tip, job.commit)
        if done.returncode in (0, 1):
            parts = done.stdout.decode(errors='replace').split('\0')[1:]
            files = []
            for item in parts:
                if not item:
                    break
                files.append(item)
            return done.returncode == 1, files, 'git merge-tree'
    both = sorted(set(changed_files(root, job.base, tip)) & set(changed_files(root, job.base, job.commit)))
    return bool(both), both, ('the fallback of an old git (no `merge-tree --write-tree`): a file changed on both sides counts as a '
                              'conflict') if not FALLBACK else 'the fallback (forced)'


def merge_plan(job: Job, template: str, commit: str) -> str:
    """The plan text of a merge template for the task: the places of a task template and, besides them, `merge_commit` (R),
    `merge_verify` (the commands of a VERIFY line: the hidden command of a code task, then the project's checks; for an acceptance node only),
    `merge_checks` (the project's checks alone: what a worker's VERIFY may name) and `merge_steps`
    (the same as the steps of a script node)."""
    ctx = job.ctx
    settings = ctx.cfg.tasks
    path = taskstages.template_path(ctx.root, template)
    try:
        with open(path) as handle:
            text = handle.read()
    except OSError:
        raise tasks.TaskError([taskstages.missing_template_fault(template, path)]) from None
    sealed = ctx.task.type == 'code' and taskstages.seal_mode(ctx.task, settings) == 'full'
    for setting in ('checks', 'hidden_command') if sealed else ('checks',):
        if setting not in settings:
            raise tasks.TaskError([f'the merge run needs the setting `{setting}` in the [tasks] table of pangoloop.toml, and there '
                                   f'is none; add a line such as `{taskstages.EXAMPLE_OF[setting]}`'])
    numbers = None
    if not ctx.task.exclusive:
        text, numbers = taskstages.without_exclusive(text)
    extra = taskstages.extras(ctx.task, ctx.cfg)
    verify = [f'`{command}`' for command in settings['checks']]
    steps = [f'run `{command}`' for command in settings['checks']]
    if sealed:
        hidden = f"pangoloop sealed run {extra['sealed_key']} -- '{settings['hidden_command']}'"
        verify.insert(0, f'`{hidden}`')
        steps.append(f'run `{hidden}`')
    extra.update(merge_commit=commit, merge_verify=' '.join(verify), merge_steps=' ; '.join(steps),
                 merge_checks=' '.join(f'`{command}`' for command in settings['checks']))
    rendered, checked = tasks._render(text, ctx.task, extra)
    found = tasks.check_plan(checked)
    if found:
        found = taskstages.explain_long_lines(found, text, numbers, ctx.task, extra, template)
        raise tasks.TaskError([f'the plan made from {path}: {fault}' for fault in found])
    faults = taskstages.worker_sealed_faults(rendered, extra['sealed_key'], path)
    if faults:
        raise tasks.TaskError(faults)
    return rendered


def free_names(job: Job) -> tuple[str, str]:
    """(run name, result branch) of a merge run: `merge-<id>-r<revision>[-a<N>]`, with `-try<k>` when an earlier run took the name."""
    root, number = job.ctx.root, 1
    while True:
        suffix = f'-try{number}' if number > 1 else ''
        name, branch = f'merge-{job.key}{suffix}', f'merge/{job.key}{suffix}'
        if not os.path.exists(os.path.join(job.ctx.runs, name)) and not taskstages.branch_exists(root, branch):
            return name, branch
        number += 1


# ---------------------------------------------------------------- the merge run

def why_not_merged(folder: str) -> list[str]:
    """Why a merge run did not end verified: the nodes that did not get accepted, and for a script node the end of what its last
    session said (the failing command's output is in it)."""
    lines = taskstages.why_not_verified(folder)
    result = resume.read_json(os.path.join(folder, 'result.json')) or {}
    workers = os.path.join(folder, 'workers')
    for node, word in (result.get('nodes') or {}).items():
        if word != 'failed':
            continue
        mine = sorted(name for name in os.listdir(workers) if re.fullmatch(rf'\d+-{re.escape(node)}', name)) if os.path.isdir(workers) else []
        try:
            with open(os.path.join(workers, mine[-1], 'answer.md'), errors='replace') as handle:
                tail = taskstages.tail(handle.read(), 14)
        except (IndexError, OSError):
            continue
        if tail and tail not in '\n'.join(lines):
            lines.append(f'the end of what {node} said:')
            lines += ['    ' + line for line in tail.splitlines()]
    return lines


def adopt_run(job: Job, name: str) -> int:
    """A merge run an earlier call started and did not live to see the end of: waits until its engine is gone (or its folder, which the
    engine makes in its first moments, appears) and returns 0; 2 when no folder comes."""
    folder = os.path.join(job.ctx.runs, name)
    early = os.path.join(job.ctx.runs, f'.{name}.log')
    end = time.time() + engine_start.START_SECONDS + 15
    while True:
        if os.path.isdir(folder):
            if status.run_state(folder)['state'] != 'running':
                return 0
        elif not os.path.exists(early) or time.time() > end:
            return 2
        time.sleep(LOCK_POLL * 5)


def rerun_final_checks(job: Job, name: str, folder: str, result: dict) -> tuple[dict, dict] | None:
    """`[tasks] merge_recheck = 1`: a merge run of a clean replay whose only failed node is the script node `final`, failing at one of the project's
    own checks (not at the sealed tests, the last step of that node: a test that fails there is not a flake), runs that node once more on the same
    tree (`pangoloop resume`: the accepted nodes do not run again; the second output is a new worker folder beside the first). Returns the run's
    new (result, state), or None when the rule does not apply. The facts say what happened: `merge_checks_failed_once` (the first output) and
    `merge_recheck_result` (passed or failed)."""
    if job.ctx.cfg.tasks.get('merge_recheck', 0) < 1 or taskstages.limit_stop(folder):
        return None
    nodes = result.get('nodes') or {}
    if [node for node, word in nodes.items() if word != 'accepted'] != ['final']:
        return None
    found = taskstages.script_failure(folder)
    if not found or 'sealed run' in found['step']:
        return None
    job.facts['merge_checks_failed_once'] = [{'at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()), 'first_failure': found['handoff'][-300:],
                                              'first_line': found['first_line']}]
    job.say(f'the final checks failed on the replayed result ({found["first_line"]}): running them once more on the same tree ([tasks] merge_recheck = 1)')
    taskstages.resume_run(job.ctx, name)
    state = resume.read_state(folder) or {}
    after = resume.read_json(os.path.join(folder, 'result.json')) or {}
    job.facts['merge_recheck_result'] = 'passed' if after.get('verdict') == 'verified' else 'failed'
    return after, state


def run_merge(job: Job, tip: str, conflict: bool) -> tuple[str | None, list[str], str]:
    """The isolated run from the base `tip`. (the tree of its result or None, the lines that say why not, the run's name)."""
    ctx = job.ctx
    if ctx.task.type == 'code' and taskstages.seal_mode(ctx.task, ctx.cfg.tasks) == 'full' and not taskstages.key_exists(ctx.key):
        raise StageError(f'the sealed set {ctx.key} does not exist, and the checks of a merge run on a moved branch need it; seal the '
                         f'task again (`pangoloop task seal {job.task_path}`)', 1)
    intent_path = os.path.join(job.folder, RUN_INTENT_FILE)
    asked = {'tip': tip, 'commit': job.commit, 'conflict': conflict, 'attempt': job.attempt}
    earlier = resume.read_json(intent_path)
    earlier = earlier if isinstance(earlier, dict) and earlier.get('run') else None
    same = bool(earlier) and all(earlier.get(key) == value for key, value in asked.items())
    if earlier and not same and os.path.isdir(os.path.join(ctx.runs, earlier['run'])):   # a run for another tip is not wanted: it stops
        lifecycle.stop(os.path.join(ctx.runs, earlier['run']), 30)
    if same:
        name, branch = earlier['run'], earlier['branch']
    else:
        name, branch = free_names(job)
        resume.write_json(intent_path, dict(asked, run=name, branch=branch))   # what is about to start, written before it starts
    adopted = same and (os.path.isdir(os.path.join(ctx.runs, name)) or os.path.exists(os.path.join(ctx.runs, f'.{name}.log')))
    plan_text = merge_plan(job, CONFLICT_TEMPLATE if conflict else CLEAN_TEMPLATE, job.commit)
    labels = {'task': ctx.task.id, 'revision': ctx.task.revision, 'type': ctx.task.type, 'stage': 'merge', 'attempt': job.attempt,
              'conflict': 'yes' if conflict else 'no'}
    job.facts['merge_run'] = name
    job.say(f'merge run {name}: replaying {job.commit[:10]} onto {tip[:10]} ({"conflicts in " + ", ".join(job.facts["conflict_files"]) if conflict else "no conflict"})')
    if adopted:
        job.say(f'the merge run {name} was started by an earlier call: waiting for it, not starting it again')
        code = adopt_run(job, name)
    else:
        killpoint.point('merge:after-record')
        code = taskstages.launch(ctx, plan_text, name, branch, tip, labels, [], False)
    folder = os.path.join(ctx.runs, name)
    job.facts['merge_run_folder'] = folder
    if code == 2:
        return None, [f'the merge run {name} was refused before it started (see above)'], name
    state = resume.read_state(folder) or {}
    result = resume.read_json(os.path.join(folder, 'result.json')) or {}
    with contextlib.suppress(OSError):
        os.remove(intent_path)   # the run's end is seen: a later call that needs a merge run starts its own
    if result.get('verdict') != 'verified' and not conflict:
        again = rerun_final_checks(job, name, folder, result)
        if again is not None:
            result, state = again
    if result.get('verdict') != 'verified':
        lines = [f'the merge run {name} is not verified: ' + ('a conflict was joined and then something failed' if conflict else
                                                             'the task did not conflict in the text, yet the checks fail on the merged '
                                                             'result, so the two tasks do not fit together')
                 + (' (the final checks failed twice on the same tree)' if job.facts.get('merge_recheck_result') == 'failed' else '')]
        lines += why_not_merged(folder)
        lines.append(f'the workspace of the run stays for a look: {state.get("workspace")}')
        return None, lines, name
    if not state.get('result_commit'):
        return None, [f'the merge run {name} is verified but its result does not differ from {tip[:10]}: the change of the task is '
                      f'already in {job.branch}, so there is nothing to merge'], name
    job.facts['checks_ran'] = True
    return said(git(ctx.root, 'rev-parse', f'{state["result_commit"]}^{{tree}}')), [], name


def remove_run_traces(job: Job, name: str) -> None:
    """The merge run's workspace, node worktrees, branches and refs go; its folder stays as the record."""
    folder = os.path.join(job.ctx.runs, name)
    if os.path.isdir(folder):
        taskstages.remove_traces(job.ctx.root, name, folder)


def tree_of_reports(job: Job, tip: str) -> str:
    """The tree of the branch with the files under the report folder (`reports/<id>/`, `[tasks] reports`) taken from R: nothing else of R goes in."""
    root, folder = job.ctx.root, f'{config.reports_folder(job.ctx.cfg.tasks)}/{job.ctx.task.id}'
    if not said(git(root, 'ls-tree', '-r', '--name-only', job.commit, '--', folder + '/')):
        raise StageError(f'the commit of {job.task_branch} has no files under {folder}/, so --report-only has nothing to merge')
    with tempfile.TemporaryDirectory(prefix='pangoloop-merge-') as temp:
        env = {'GIT_INDEX_FILE': os.path.join(temp, 'index')}
        for args in (('read-tree', tip), ('rm', '-r', '-q', '--cached', '--ignore-unmatch', '--', folder),
                     ('read-tree', f'--prefix={folder}/', f'{job.commit}:{folder}')):
            done = git(root, *args, env=env)
            if done.returncode:
                raise StageError(f'git {" ".join(args[:2])} failed: {failure_of(done)}', 1)
        made = git(root, 'write-tree', env=env)
        if made.returncode:
            raise StageError(f'git write-tree failed: {failure_of(made)}', 1)
        return said(made)


# ---------------------------------------------------------------- the commit and the move

def make_commit(job: Job, tree: str, tip: str) -> str:
    name, mail = job.identity
    task = job.ctx.task
    message = f'{task.title}\n\nTask: {task.id} r{task.revision}\n'
    if job.facts.get('accepted_missed'):   # the owner's reason, one line, as a trailer after `Task:`
        message += 'Accepted-missed: ' + ' '.join(str(job.facts['accepted_missed'].get('reason', '')).split()) + '\n'
    env = {'GIT_AUTHOR_NAME': name, 'GIT_AUTHOR_EMAIL': mail, 'GIT_COMMITTER_NAME': name, 'GIT_COMMITTER_EMAIL': mail}
    done = git(job.ctx.root, 'commit-tree', tree, '-p', tip, '-F', '-', data=message.encode(), env=env)
    if done.returncode:
        raise StageError(f'git commit-tree failed: {failure_of(done)}', 1)
    return said(done)


def checkout_of(root: str, branch: str) -> str | None:
    """The folder of the checkout (the project folder or any worktree) that has the branch checked out, or None."""
    listed = said(git(root, 'worktree', 'list', '--porcelain'))
    for block in listed.split('\n\n'):
        folder, ref = None, None
        for line in block.splitlines():
            if line.startswith('worktree '):
                folder = line[len('worktree '):]
            elif line.startswith('branch '):
                ref = line[len('branch '):]
        if folder and ref == f'refs/heads/{branch}' and os.path.isdir(folder):
            return folder
    return None


def save_pending(job: Job, commit: str, tip: str, facts_path: str) -> None:
    git(job.ctx.root, 'update-ref', job.pending_ref, commit)
    resume.write_json(job.pending_path, {'commit': commit, 'tip': tip, 'facts_path': facts_path})


def drop_pending(job: Job) -> None:
    git(job.ctx.root, 'update-ref', '-d', job.pending_ref)
    try:
        os.remove(job.pending_path)
    except OSError:
        pass


def load_pending(job: Job, tip: str) -> dict | None:
    """The commit an earlier call prepared and could not move, when it still sits on the branch's tip; else it is dropped."""
    found = resume.read_json(job.pending_path)
    if not isinstance(found, dict) or not found.get('commit'):
        return None
    held = said(git(job.ctx.root, 'rev-parse', '--verify', '-q', job.pending_ref))
    parent = said(git(job.ctx.root, 'rev-parse', '--verify', '-q', f'{found["commit"]}^'))
    if held == found['commit'] and parent == tip:
        return found
    drop_pending(job)
    return None


def current_tip(job: Job) -> str:
    done = git(job.ctx.root, 'rev-parse', '--verify', '-q', f'refs/heads/{job.branch}^{{commit}}')
    if done.returncode:
        raise StageError(taskstages.missing_branch(job.ctx.root, job.branch, 'into') or f'the branch {job.branch} does not exist')
    return said(done)


def move_branch(job: Job, commit: str, tip: str) -> tuple[str, str, list[str]]:
    """Moves the branch from `tip` to `commit`, forward only. ('moved' | 'restart' | 'blocked' | 'failed', where, lines)."""
    root = job.ctx.root
    if current_tip(job) != tip:
        return 'restart', '', []
    folder = checkout_of(root, job.branch)
    if folder:
        done = git(folder, 'merge', '--ff-only', commit)
        if done.returncode == 0:
            return 'moved', f'{folder} (git merge --ff-only)', []
        if current_tip(job) != tip:
            return 'restart', '', []
        text = done.stderr.decode(errors='replace') + done.stdout.decode(errors='replace')
        files = re.findall(r'^\t(.+)$', text, re.M)
        if 'would be overwritten' in text or 'overwritten by merge' in text:
            return 'blocked', folder, [f'the branch {job.branch} is checked out in {folder}, and moving it to {commit[:10]} would '
                                       'overwrite a change there that is not committed'
                                       + (f': {", ".join(files)}' if files else '') + '. Nothing was moved, and nothing of yours was touched',
                                       'commit, stash or revert that change there, then run the same command again: the commit is '
                                       'kept, and nothing is checked again while the branch has not moved']
        return 'failed', folder, [f'git merge --ff-only in {folder} failed: {text.strip()[-400:]}']
    done = git(root, 'update-ref', '-m', f'pangoloop task merge: {job.ctx.task.id} r{job.ctx.task.revision}',
               f'refs/heads/{job.branch}', commit, tip)
    if done.returncode == 0:
        return 'moved', 'no checkout has the branch (git update-ref)', []
    if current_tip(job) != tip:
        return 'restart', '', []
    return 'failed', '', [f'git update-ref failed: {failure_of(done)}']


# ---------------------------------------------------------------- the stage

def write_facts(job: Job, path: str) -> None:
    job.facts['facts_file'] = path
    try:
        resume.write_json(path, job.facts)
    except OSError:
        pass


def facts_path(job: Job) -> str:
    folder = job.facts.get('merge_run_folder') or job.folder
    return os.path.join(folder, FACTS_FILE)


def finish(job: Job, code: int, lines: list[str]) -> Outcome:
    job.facts['code'] = code
    job.facts['seconds']['total'] = round(time.monotonic() - job.began, 1)
    write_facts(job, job.facts.get('pending_facts_path') or facts_path(job))
    return Outcome(code, lines, job.facts)


def one_start(job: Job) -> Outcome | None:
    """One start of the work (steps 3 to 5). None when the branch moved meanwhile and the stage must start again."""
    root, task = job.ctx.root, job.ctx.task
    tip = current_tip(job)
    facts = job.facts
    facts.update(old_tip=tip, base=job.base, moved_since_base=tip != job.base, commit_of_task=job.commit)
    if git(root, 'merge-base', '--is-ancestor', job.commit, tip).returncode == 0:
        raise StageError(f'the commit {job.commit[:10]} of {job.task_branch} is in {job.branch} already; nothing to merge')
    again = said(git(root, 'log', '-n', '1', '--format=%H', '-E', f'--grep=^Task: {task.id} r{task.revision}$',
                     f'{job.base}..{tip}'))
    if again:
        raise StageError(f'the task {task.id} r{task.revision} is in {job.branch} already, as the commit {again[:10]}; nothing to merge')
    pending = load_pending(job, tip)
    if pending:
        commit = pending['commit']
        earlier = resume.read_json(pending.get('facts_path') or '') or {}
        facts.update({key: value for key, value in earlier.items() if key not in ('starts', 'seconds', 'code', 'moved', 'blocked_in')})
        facts.update(finished_from_earlier=True, new_commit=commit, pending_facts_path=pending.get('facts_path'),
                     seconds_of_earlier_call=earlier.get('seconds'))
        job.say(f'the commit {commit[:10]} was made by an earlier call and waits for the branch to be movable: moving it now, '
                'nothing is run again')
    else:
        if job.report_only:
            began = time.monotonic()
            tree = tree_of_reports(job, tip)
            facts.update(checks_ran=False, conflict=False, conflict_files=[], merge_run=None, report_only=True)
            job.clock('tree', began)
        elif tip == job.base:
            tree = said(git(root, 'rev-parse', f'{job.commit}^{{tree}}'))
            facts.update(checks_ran=False, conflict=False, conflict_files=[], merge_run=None)
        else:
            began = time.monotonic()
            conflict, files, how = ask_git(job, tip)
            job.clock('merge_tree', began)
            facts.update(conflict=conflict, conflict_files=files, merge_tree=how, checks_ran=False)
            began = time.monotonic()
            tree, why, name = run_merge(job, tip, conflict)
            job.clock('merge_run', began)
            if tree is None:
                facts['merge_run_failed'] = True
                return finish(job, 1, why + [f'nothing was moved: {job.branch} is still at {tip[:10]}'])
            remove_run_traces(job, name)
        began = time.monotonic()
        commit = make_commit(job, tree, tip)
        job.clock('commit', began)
        facts['new_commit'] = commit
        save_pending(job, commit, tip, facts_path(job))
    began = time.monotonic()
    outcome, where, lines = move_branch(job, commit, tip)
    job.clock('move', began)
    if outcome == 'restart':
        drop_pending(job)
        return None
    if outcome == 'blocked':
        facts.update(moved=False, blocked_in=where)
        save_pending(job, commit, tip, facts_path(job))
        return finish(job, 3, lines)
    if outcome == 'failed':
        drop_pending(job)
        facts['moved'] = False
        return finish(job, 1, lines)
    drop_pending(job)
    facts.update(moved=True, new_tip=commit, moved_by=where)
    if not job.report_only and (facts.get('checks_ran') or tip == job.base):
        from pangoloop import taskbaseline
        try:
            facts['baseline_recorded'] = taskbaseline.record_merge(job.ctx.root, job.ctx.cfg, commit, f'{task.id} r{task.revision}')
        except StageError:
            facts['baseline_recorded'] = False
    lines = [f'merged: {task.id} r{task.revision} is {commit[:10]} on {job.branch} (it was {tip[:10]}); {where}',
             ('the branch had moved since the base ' + job.base[:10] + ('; the merge run ' + str(facts['merge_run']) + ' checked the merged result again'
                                                                        if facts.get('checks_ran') else '')
              if facts['moved_since_base'] else f'the branch had not moved since the base {job.base[:10]}: the verified tree is the result, nothing ran again')]
    if facts.get('conflict_files'):
        lines.append('files in conflict: ' + ', '.join(facts['conflict_files']))
    return finish(job, 0, lines)


def stage(job: Job) -> Outcome:
    check_task_run(job)
    check_experiment(job)
    job.identity = project_identity(job.ctx.root)
    with merge_lock(job):
        for start in range(1, MAX_STARTS + 1):
            job.facts['starts'] = start
            outcome = one_start(job)
            if outcome is not None:
                return outcome
            job.say(f'the branch {job.branch} moved while the merge was being made: starting again ({start} of {MAX_STARTS})')
        return finish(job, 1, [f'the branch {job.branch} moved during each of {MAX_STARTS} starts of the stage; nothing was merged. '
                               'Run the command again when the branch is quiet'])


def prepare(task_path: str, root: str | None) -> taskstages.Context:
    task = taskstages.load_task(task_path)
    root = os.path.realpath(root) if root else taskstages.project_root()
    project.apply(root)
    return taskstages.Context(root, task, config.load(), f'{task.id}-r{task.revision}')


def default_say(line: str) -> None:
    print(line, flush=True)


def merge_task(task_path: str, attempt: int = 1, branch: str = 'main', root: str | None = None, report_only: bool = False,
               say=None, verified: dict | None = None, accept_missed: str | None = None) -> Outcome:
    """The merge stage for one task: `merge_task(<task file>, <attempt>, <target branch>, <project folder>)` returns
    `Outcome(code, lines, facts)`, code 0 merged, 3 the owner's checkout is in the way (try later), 1 not merged, 2 refused.
    `say(line)` is called with the lines that must be said while it works (default: print); the engine's own output goes to the
    standard output of the process."""
    try:
        if attempt < 1:
            raise StageError('--attempt is 1 or more')
        ctx = prepare(task_path, root)
        fault = taskstages.missing_branch(ctx.root, branch, 'into')
        if fault:
            raise StageError(fault, 2)
        job = Job(ctx, task_path, attempt, branch, report_only, say or default_say,
                  {'task': ctx.task.id, 'revision': ctx.task.revision, 'attempt': attempt, 'branch': branch, 'seconds': {}},
                  began=time.monotonic(), verified=verified, accept_missed=accept_missed)
        return stage(job)
    except tasks.TaskError as error:
        return Outcome(2, list(error.faults))
    except StageError as error:
        return Outcome(error.code, error.lines)


# ---------------------------------------------------------------- the command line

HELP = '''usage: pangoloop task merge <task file> [--attempt N] [--into <branch>] [--report-only | --accept-missed --reason TEXT] [--detach]

Puts the verified task, one commit on its branch task/<id>-r<revision>, into the project's main branch (--into, default main) as one
commit on top of it, the project's own git identity as author. The branch moves forward only: when it has moved since the task's base,
a run `merge-<id>-r<revision>` from its tip replays the task's commit and runs the checks again (the template merge-clean.md, or
merge-conflict.md when git says the change conflicts: a worker of the role merger, the checks with repair rounds, a review). The
checkout that has the branch is moved with `git merge --ff-only` run there, so git refuses to touch a file you changed and did not
commit; nothing is stashed, reset or pushed. One merge at a time into a branch.

  --report-only   an experiment: merge only the files under its report folder (reports/<id>/, `[tasks] reports`)
  --accept-missed an experiment whose outcome is missed: merge the WHOLE result, the ordinary merge; --reason says why (it is in the merge's facts and the
                  commit message, as `Accepted-missed: <reason>`)
  --detach        run the stage in the background; its output goes to a log in the runs folder

Exit status: 0 merged, 1 not merged (the reason is printed), 2 refused before anything started, 3 your checkout is in the way:
change it and run the same command again.
'''


def build_parser():
    import argparse
    parser = argparse.ArgumentParser(prog='pangoloop task merge', add_help=False)
    parser.add_argument('file')
    parser.add_argument('--attempt', type=int, default=1)
    parser.add_argument('--into', default='main')
    parser.add_argument('--report-only', action='store_true')
    parser.add_argument('--accept-missed', dest='accept_missed', action='store_true')
    parser.add_argument('--reason')
    parser.add_argument('--detach', action='store_true')
    return parser


def detach(args, root: str) -> Outcome:
    """The stage as a process of its own that outlives this command; its output goes to a log beside the runs."""
    ctx_task = taskstages.load_task(args.file)
    runs = paths.runs_folder()
    os.makedirs(runs, exist_ok=True)
    log = os.path.join(runs, f'.merge-{ctx_task.id}-r{ctx_task.revision}.log')
    command = [sys.executable, '-m', 'pangoloop', 'task', 'merge', os.path.abspath(args.file), '--attempt', str(args.attempt),
               '--into', args.into] + (['--report-only'] if args.report_only else []) + (['--accept-missed', '--reason', args.reason] if args.accept_missed else [])
    env = engine_start.engine_environment(dict(os.environ, PANGOLOOP_PROJECT=root))
    with open(log, 'w') as handle:
        process = subprocess.Popen(command, cwd=root, env=env, stdin=subprocess.DEVNULL, stdout=handle, stderr=subprocess.STDOUT,
                                   start_new_session=True, close_fds=True)
    return Outcome(0, [f'the merge of {ctx_task.id} r{ctx_task.revision} into {args.into} is running as process {process.pid}; '
                       f'its output is in {log}'], {'pid': process.pid, 'log': log})


def main(argv: list[str]) -> int:
    """`pangoloop task merge ...`; the project has been chosen by the command line already."""
    if not argv or argv[0] in ('-h', '--help', 'help'):
        print(HELP, file=sys.stdout if argv else sys.stderr)
        return 0 if argv else 2
    try:
        args = build_parser().parse_args(argv)
    except SystemExit:
        print(HELP, file=sys.stderr)
        return 2
    try:
        if args.detach:
            root = taskstages.project_root()
            outcome = detach(args, root)
        else:
            if args.accept_missed and not (args.reason or '').strip():
                print('--accept-missed needs --reason: why does the change go in although the experiment missed its target?', file=sys.stderr)
                return 2
            outcome = merge_task(args.file, args.attempt, args.into, None, args.report_only, accept_missed=' '.join(args.reason.split()) if args.accept_missed else None)
    except tasks.TaskError as error:
        print('\n'.join(error.faults))
        return 2
    except StageError as error:
        print('\n'.join(error.lines), file=sys.stderr if error.code == 2 else sys.stdout)
        return error.code
    for line in outcome.lines:
        print(line, file=sys.stderr if outcome.code == 2 else sys.stdout)
    return outcome.code
