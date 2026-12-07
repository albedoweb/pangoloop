"""Runs one accepted plan as a graph of nodes with a script in the lead's place. No model leads the run.

    python3 -m pangoloop run <plan source file> <repository folder> <run name>

(Moved from script_graph.py into the package on November 18, 2026; the logic is unchanged. The runs folder is
$PANGOLOOP_RUNS when set, else <current folder>/.pangoloop/runs (pangoloop/paths.py). The model's command line and the
reading of its events live in pangoloop/runners/, chosen by PANGOLOOP_RUNNER, default `hermes`. The plan format (the
nodes' fields, the routes, the patterns) lives in pangoloop/plan.py, shared with the viewer.)

The plan is the same file a lead-session run gets: the same nodes, dependencies, categories and
contract lines. The difference is who hands nodes out and accepts them. In such a run that is a lead session
on a model; here it is this script, with the rules the lead was given in GRAPH_MESSAGE.txt written as code:

  - a node becomes ready when every node it depends on is accepted; all ready nodes start together,
    at most MAX_PARALLEL at a time;
  - every node is done by one worker: a separate one-shot Hermes session on the model its category names
    (the models the dag-ulw children ran on), with the file and terminal tools and no delegation;
  - a node's prompt is the pointer to the plan file plus the node's five contract lines, word for word;
  - a worker that exits with an error or says nothing is retried, at most MAX_REPAIRS times per node;
  - a review node is accepted only with the verdict PASS. On CHANGES REQUESTED a fix worker gets the
    findings word for word, then the review runs again; at most MAX_REPAIRS fix rounds;
  - the verify node starts only after a review with PASS; otherwise the run ends "not_verified".

Everything is kept under <runs folder>/<run name>/: the plan as run, one folder of events per worker, result.json.

A node with the role `acceptance` (added 2026-11-16: nodes check themselves cheaply, the
full acceptance runs once at the end, and a failure goes back to one node that may change anything) is done by the
script itself, with no model: it runs the backticked commands of the node's VERIFY line in the repository folder,
each with a limit of SG_ACCEPTANCE_SECONDS (default 1800; a command past the limit is stopped with everything under
it and counts as failed). When a command fails, one fix worker gets the failing commands with the end of their
output and may change any file the task allows; then every command runs again, at most MAX_FIX_ROUNDS times. A
plan can have the node twice: after the build nodes, and after the review instead of a model that reruns commands.

With SG_NODE_WORKTREES=1 (added 2026-11-15: nodes must not disturb each other, and on a
conflict the node that is rebased resolves it) every build node works in its own git worktree:

  - accepted work lives as commits on the repository's branch. A build node gets the branch `pangoloop/<run>/n/<node>`
    (`sg/<node>` until December 3, 2026) and the
    folder <runs folder>/<run name>/wt/<node>, made from everything accepted when it starts, with its own copy of
    node_modules and its own copy of the plan;
  - when its worker ends, the script commits the node's work, rebases it onto the work accepted meanwhile and moves
    the branch forward. One node is integrated at a time;
  - if the rebase conflicts, a new session of the same node gets the conflicted files, removes the markers and runs
    its VERIFY again; the script, not the worker, continues the rebase;
  - if the accepted work moved and SG_INTEGRATION_CHECK names a shell command, the script runs it in the node's
    copy after the rebase; when it fails, the same node gets its output and repairs;
  - nodes that are not build nodes (baseline, review and its fixes, verify) run in the repository folder itself,
    where the accepted work is shown as one uncommitted change, as the plans say. The run ends in that state, so
    the evaluator and the grader see what they saw before.

With PANGOLOOP_ISOLATED=1 (added December 3, 2026, isolated runs) the repository folder of all this is the run's
own workspace: a git worktree at <run folder>/root, made from a base commit on a result branch of its own. The project folder
is never written to. A verified run ends with the accepted work as ONE commit on the result branch (`pangoloop land` puts it
into the project folder); any other ending leaves it as an uncommitted change in the workspace, as above. `Run.project` is the
folder the run was given, `Run.repo` the folder the run works in (the same folder when the run is not isolated).
"""
import concurrent.futures
import contextlib
import copy
import datetime
import json
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.parse

from pangoloop import children as procs, config, costs, guard, isolation, paths, project, projectenv, resume, roles as role_files, rulings, scopecheck, slots, slottrees, sparse, steps
from pangoloop import acceptor, answercheck, containers, leftovers, tasks, timing
from pangoloop.plan import (category_toolsets, placeholder_refusal, must_change, CONTRACT, DEFAULT_MAX_FIX_ROUNDS, DEFAULT_ROUTE, FIELDS, FINDING_LINE,
                           FOR_COORDINATOR, FOR_PERSON, MAX_REPAIRS, ASK_LINE, fix_limit, exclusive_names, ROUTES, VERDICT, Scope, find_request,
                           NO_CARD_TABLE, last_verdict, verdict_refusal,
                           ignored_request, kind_of, parse_nodes, person_commands, placeholder_routes, scope_of, worker_kind)
from pangoloop.runners import end_session, get_runner

# Three workers at a time, as the delegated children of a dag-ulw lead ran (delegation.max_concurrent_children).
# The workers are top-level Hermes sessions, which Hermes counts against max_concurrent_sessions of the user's
# general settings; raise that limit at least to the width of a run.
# SG_MAX_PARALLEL overrides the width for a control run (one worker at a time separates the number of nodes from the
# width); without it the width is three.
# The settings: the configuration file (pangoloop.toml) and the environment, read once here; the runner, the
# routes and the numeric limits come from it (pangoloop/config.py), each as it was when there is neither.
CONFIG = config.load()
LIMITS = CONFIG.limits
ROUTES, DEFAULT_ROUTE = CONFIG.routes_table()   # the very objects of pangoloop.plan when nothing changed them
TOOLSETS = CONFIG.toolsets               # the tool sets every worker gets: the built-in ones plus `[runner.hermes] toolsets`
CATEGORY_TOOLSETS = category_toolsets(TOOLSETS)   # 'ui' adds vision
MAX_PARALLEL = LIMITS['max_parallel']
PRICES = CONFIG.prices                   # dollars per million tokens per model (pangoloop/costs.py)
MAX_COST_USD = LIMITS['max_cost_usd']    # None: no limit
RUN_SECONDS = LIMITS['run_seconds']      # None: no limit; the engine's time over all segments of a run (December 3, 2026)
MAX_WORKERS_PROJECT = LIMITS['max_workers_project']   # None: no limit; model sessions at once over every run of the runs folder
# Where the runs are kept: PANGOLOOP_RUNS, or <current folder>/.pangoloop/runs (the same default as the viewer's).
RUNS = paths.runs_folder()
# The runner builds the model's command line and reads its event stream (added with the package, 2026-11-18).
RUNNER = get_runner(CONFIG.runner, CONFIG.settings())   # the refusal and its wait loop belong to the runner
START_GAP_SECONDS = LIMITS['start_gap_seconds']   # sessions that start in the same instant refuse each other; tests set it to 0
# Switches for a larger task. Each defaults to the value every earlier run had, so a run that sets none of them
# behaves as before.
#   SG_MAX_FIX_ROUNDS      fix rounds after a review that requests changes
#   SG_NODE_LIMIT_SECONDS  the longest one worker session may run
#   SG_MAX_TURNS           the turn cap of one worker session
MAX_FIX_ROUNDS = LIMITS['max_fix_rounds']
NODE_LIMIT_SECONDS = LIMITS['node_limit_seconds']
# Where that number came from, named in the stop sentence: the queue sets PANGOLOOP_NODE_LIMIT_SOURCE with the limit of a task type
# (`[limits.by_type] <type>`); for any other run it is the one setting.
NODE_LIMIT_SOURCE = os.environ.get('PANGOLOOP_NODE_LIMIT_SOURCE', '').strip() or '[limits] node_limit_seconds'
MAX_TURNS = str(LIMITS['max_turns'])   # the same cap for every worker, so a coarse node is not cut short
# The routes, the tool sets, the node fields and the patterns are in pangoloop/plan.py (imported above).


NODE_WORKTREES = os.environ.get('SG_NODE_WORKTREES', '0') == '1'
# With PANGOLOOP_ISOLATED=1 (added December 3, 2026) a run works in a workspace of its own (see the module's text); the short
# `pangoloop run <plan>` sets it unless you did. A resume takes the mode from the run's state.json, not from here.
ISOLATED = os.environ.get('PANGOLOOP_ISOLATED', '0') == '1'
# `[paths] trees` / PANGOLOOP_TREES (added December 4, 2026): `run` (the default) makes every run's trees under its own folder; `slot` keeps
# one set of trees per slot and re-points them in place for each run, so that a compiled project's builds stay warm
# (pangoloop/slottrees.py). A resume takes the mode from the run's state.json, not from here.
TREES = CONFIG.paths.get('trees', 'run')
# `[paths] trees_exclude` (added December 5, 2026): paths of the repository that no tree of the engine checks out (pangoloop/sparse.py); empty: nothing changes.
TREES_EXCLUDE = CONFIG.trees_exclude
# PANGOLOOP_ENFORCE_SCOPE (added December 3, 2026): with node worktrees, the engine compares what every worker changed with the
# write scope of its node (see Run.checked_ask). `0` turns the check into a warning that is recorded and fails nothing.
ENFORCE_SCOPE = os.environ.get('PANGOLOOP_ENFORCE_SCOPE', '1') != '0'
MAX_FILES_LISTED = 30   # files named in a prompt or a reason; the rest is "and N more"
INTEGRATION_CHECK = os.environ.get('SG_INTEGRATION_CHECK', '').strip()   # a shell command, or nothing
INTEGRATION_CHECK_SECONDS = LIMITS['integration_check_seconds']
MEASURE_COMMAND = 'pangoloop task measure '   # a plan's command that measures a requirement of the card (pangoloop/measure.py)
MEASURE_OUTER_SECONDS = 600 * 60 + 120             # the command ends itself at the card's `measure_minutes` (at most 600); this is only the outer net
ACCEPTANCE_SECONDS = LIMITS['acceptance_seconds']   # limit of one command of an acceptance node
TOLERATED_LINES = 40   # the lines of a tolerated command's output (`~cmd` in an acceptance node) kept and shown to a later review node
RULINGS_CHARS = LIMITS['rulings_chars']   # up to this many characters every ruling goes into a prompt in full
# With SG_NODE_SCRATCH=1 (added 2026-11-17) every prompt names an own, empty scratch folder of the node, made under
# <runs folder>/<run name>/scratch/<node>; a second prompt for the same node gets a fresh folder with a suffix.
NODE_SCRATCH = os.environ.get('SG_NODE_SCRATCH', '0') == '1'
# With SG_HUMAN=1 (added 2026-11-17) a person can step into the run. A worker whose final answer has a line
# `NEEDS HUMAN: <request>` does not finish its node: the request is written to runs/<run name>/human/<node>-<k>.json and
# the node waits until runs/<run name>/human/<node>-<k>.answer.txt appears (the viewer's buttons write it); the node is
# then continued by a new worker that is given the request and the answer. A first answer line `ABORT` ends the run. A
# plan node with `role: human` has no worker: its TASK is the request, any answer but ABORT accepts it. Without the
# switch none of this exists: prompts, statuses and result.json are what they were.
#   SG_HUMAN_WAIT_SECONDS  an open request older than this ends the run as "no answer from the human" (default 86400)
HUMAN = os.environ.get('SG_HUMAN', '0') == '1'
HUMAN_WAIT_SECONDS = LIMITS['human_wait_seconds']
HUMAN_POLL_SECONDS = LIMITS['human_poll_seconds']   # how often a run that waits for an answer looks for it
KILL_GRACE_SECONDS = LIMITS['kill_grace_seconds']   # between the polite stop and the kill of a command's processes
WAITING_STATES = ('waiting for human', 'waiting for coordinator')   # a node's status while its request has no answer


class StatusBoard(dict):
    """The statuses of the nodes of one run. Every assignment tells the run (`Run.tally`), which measures the seconds in which
    nothing works and a request waits, so that they do not count toward `run_seconds`."""

    def __init__(self, run, items):
        super().__init__(items)
        self.run = run

    def __setitem__(self, key, value):
        super().__setitem__(key, value)
        self.run.tally()
# A request for the coordinator (`NEEDS COORDINATOR:`) that nobody answers within this many seconds becomes a request
# for the person, with the note "no coordinator answered in N minutes" (added November 18, 2026).
COORDINATOR_WAIT_SECONDS = float(LIMITS['coordinator_wait_seconds'])
# SG_HUMAN_OPEN=1 (opt-in): when a request opens, open the run's page of the viewer in the default browser, once per
# request; with `terminal-notifier` installed, raise a notification whose click opens it instead. SG_VIEW_PORT is the
# viewer's port (default 5420); if nothing listens there, nothing happens.
HUMAN_OPEN = os.environ.get('SG_HUMAN_OPEN', '0') == '1'
VIEW_PORT = int(os.environ.get('SG_VIEW_PORT', '5420'))
HUMAN_PARAGRAPH = (
    'If something stops you, stop and ask; never look for a way around a refusal. A command that the tool refuses '
    '(it says BLOCKED, or that permission was denied) is such a stop: do not look for another way to the same result. '
    'When you are blocked, and only then, finish your answer with one last line of the form below, and you will be '
    'called again with the answer. A node that is not blocked writes no such line at all: not "NEEDS COORDINATOR: '
    'none", not a line that says nothing is needed. There are two kinds of question, and you choose by what is '
    'needed.\n'
    '- `NEEDS COORDINATOR: <what and why>`: ask the coordinator, the one who wrote the plan, when you need a fact you '
    'cannot find, a measurement you cannot take, a clarification of the plan, or an ordinary operation the plan requires '
    'that your session is not allowed to do (for example deleting folders when the tool refuses recursive deletes). No '
    'person is called.\n'
    '- `NEEDS HUMAN: <what and why>`: ask the person, and only the person, when a command that the plan marks as the '
    "person's has to be run, when something outside this repository or on a live system is involved, or when something "
    'cannot be undone. If you are not sure which of the two it is, ask the person.\n'
    'In both cases do not work around it and do not guess.'
)
PERSON_COMMANDS_INTRO = ("The plan marks these as the person's commands; do not run them yourself, ask the person for "
                         'them with `NEEDS HUMAN:`:')


# What the repair worker of a node that runs tests the workers do not see is told, in plain words (added December 2026): it says what the
# worker has, what it may not do and what to do when a failing test seems wrong; it names no store and no `sealed` command.
HIDDEN_CHECK_NOTE = (
    '\nThe failing check includes tests that are kept apart from the work, so you cannot see their files. What you have is the failure '
    'output above, which may quote lines of those tests. You may not read or change the tests themselves, and you must not look for them. '
    'If you conclude that a failing test is wrong, because it asserts something the task statement does not ask for, contradicts '
    'a test you can see, or fails for a reason that is not the missing work, do not work around it: finish with a `NEEDS HUMAN:` line '
    'that gives the evidence: the name of the test, the line of the output, and the criterion of the task statement or the visible '
    'test it contradicts.\n')
HIDDEN_OUTPUT_NOTE = (
    '\nThe whole output of the failing sealed check is in the file {path} (the end of it is quoted above). You cannot run that check yourself: '
    'the engine runs it again when you finish. Read the file, repair the work, and do not look for the files of the check.\n')
COST_LIMIT = 'cost limit'   # the reason of a run (and of a node) that no new worker was started for, over max_cost_usd
TIME_LIMIT = 'time limit'   # the same for the engine's time over limits.run_seconds (December 3, 2026)


def node_limit_sentence(node_id: str) -> str:
    return f'the session was stopped at the node time limit of {NODE_LIMIT_SECONDS} s ({NODE_LIMIT_SOURCE})'


class CostLimit(Exception):
    """A worker was about to start, and the run's known cost is over max_cost_usd: no new worker starts."""
    reason = COST_LIMIT


class TimeLimit(CostLimit):
    """A worker or a command was about to start, and the run's time (all segments) is over run_seconds: nothing new starts."""
    reason = TIME_LIMIT


class ScopeViolation(Exception):
    """A worker (or a script step) changed files it may not change, did not put them back, and the node fails."""


class RequestRetried(Exception):
    """`wait_for_answer` ends this way when the coordinator ran `pangoloop requests retry`: the request is closed as `retried`,
    nothing was answered and no ruling was made. `ask` catches it and starts a fresh worker of the node without the exchange."""


class HumanStop(Exception):
    """The run ends here: the human aborted it, or an open request got no answer in time."""


INTEGRATION_LOCK = threading.Lock()   # one node at a time takes a copy of, or adds to, the accepted work
SHARED_FOLDER_LINE = r'(?m)^All nodes work in the same folder.*$'
OWN_COPY_LINES = (
    'Every build node works in its own copy of the repository, made from all the work accepted before it started. '
    'No other node edits your copy: a check that fails there fails because of your work or of accepted work, never '
    'because a neighbour is in the middle of an edit. You leave your changes uncommitted, as the rules above say; '
    'when you finish, the coordinator itself records them and puts them on top of the work accepted meanwhile. If '
    'they conflict, your node is called once more to resolve the conflict. Never edit a file outside your write '
    'scope.',
    'Build nodes worked each in its own copy of the repository. Their accepted work is gathered in this folder as '
    'one uncommitted change.',
)
LIVE: set = set()  # workers running now; each is the leader of its own process group
START_LOCK = threading.Lock()
LAST_START = [None]            # the time (CLOCK) of the latest session start of this process; guarded by START_LOCK
CLOCK = time.monotonic         # the tests of the gap replace the clock and the sleep
SLEEP = time.sleep


def wait_for_start_gap() -> float:
    """Called with START_LOCK held, before a session starts: waits only for what is left of START_GAP_SECONDS since the
    previous start of this process (nothing for a lone start). Returns the seconds waited."""
    if LAST_START[0] is None:
        return 0.0
    left = START_GAP_SECONDS - (CLOCK() - LAST_START[0])
    if left <= 0:
        return 0.0
    SLEEP(left)
    return left
CURRENT = None     # the Run in progress, set by main, so that stop_workers can leave its facts


NO_CHANGE = 'no change'   # the reason of a build node that finished with an empty change (see plan.must_change)


def conflict_task(files: list[str], replayed: str | None = None) -> str:
    """The task of the worker that resolves conflict markers: the one text a rebase that stopped (`integrate`) and a replayed
    commit that stopped (`replay_conflicts`, a node with `replay: <commit>`) both use. The files carry markers; above the
    `=======` line is the work as it stands, below it the work that is being joined to it."""
    listed = ', '.join(f'`{path}`' for path in files)
    if replayed:
        opening = (f'Your node is to bring the change of the commit {replayed[:10]} onto the work as it stands, and the coordinator '
                   f'has applied it. It stopped on conflicts in: {listed}')
        above, below = 'the work as it stands', 'the replayed change'
        holds = 'the work as it stands keeps working, the replayed change still does what it did, and the rules of your node are still met'
        after = 'the coordinator takes your files as they are after you'
    else:
        opening = ('Your node is finished. While you worked, other nodes were accepted, and the coordinator is rebasing your work '
                   f'onto theirs. The rebase stopped on conflicts in: {listed}')
        above, below = 'the accepted work of the other nodes', 'yours'
        holds = 'the accepted work keeps working, and the rules of your node are still met'
        after = 'the coordinator continues the rebase after you'
    return (f'{opening}. These files now contain conflict markers (<<<<<<<, =======, >>>>>>>): above the ======= line is '
            f'{above}, below it is {below}. Resolve every conflict so that both hold: {holds}. You may edit these files inside '
            'the conflicting regions even where they are outside your write scope. Leave no marker behind. Do not run any '
            f'git command that changes state (no add, commit, rebase, checkout, reset, stash): {after}. Then run the VERIFY '
            'of your node again.')


SPAWN_LOCK = threading.Lock()   # a child starts, or the stop sweep runs, never both at once
STOPPING = False                # set by stop_workers: from then on no child may start (a node's thread that was still
                                # going when the sweep ran started a repair worker and left it behind, found by a test)


def start_process(*args, live: bool = False, **kwargs) -> subprocess.Popen:
    """Starts a child unless the run is being stopped, and registers it at once (LIVE for a worker, COMMANDS for a command)
    so that the stop sweep, which takes the same lock, cannot miss it."""
    with SPAWN_LOCK:
        if STOPPING:
            raise RuntimeError('the run is being stopped: nothing new is started')
        process = subprocess.Popen(*args, **kwargs)
        if live:
            LIVE.add(process)
        else:
            COMMANDS.add(process.pid)
        return process


COMMANDS: set = set()  # process ids of acceptance commands the script itself is running now


def kill_tree(root: int) -> None:
    """Stops a process and everything under it, children first found by walking the process table."""
    for sign in (signal.SIGTERM, signal.SIGKILL):
        listing = subprocess.run(['ps', '-axo', 'pid=,ppid='], capture_output=True, text=True).stdout
        children: dict[int, list[int]] = {}
        for line in listing.splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
                children.setdefault(int(parts[1]), []).append(int(parts[0]))
        tree, queue = [], [root]
        while queue:
            pid = queue.pop()
            tree.append(pid)
            queue.extend(children.get(pid, []))
        alive = False
        for pid in reversed(tree):
            try:
                os.kill(pid, sign)
                alive = True
            except (ProcessLookupError, PermissionError):
                pass
        if not alive:
            return
        time.sleep(KILL_GRACE_SECONDS)


def copy_packages(source: str, target: str) -> None:
    """Copies a folder of installed packages into a node's copy, as cheaply as the system allows: on macOS a clone
    (`cp -Rc`: no data is copied until a file changes); elsewhere `cp -R --reflink=auto`, which clones where the file
    system can and copies where it cannot, and a plain `cp -R` for a `cp` that does not know that option. Fails with
    CalledProcessError only when the plain copy fails too. (Until November 24, 2026 it was `cp -Rc` everywhere,
    which GNU cp refuses: on Linux every node of a project with node_modules failed.)"""
    if sys.platform == 'darwin':
        subprocess.run(['cp', '-Rc', source, target], check=True)
        return
    if subprocess.run(['cp', '-R', '--reflink=auto', source, target], capture_output=True).returncode == 0:
        return
    shutil.rmtree(target, ignore_errors=True)   # whatever the refused command left
    subprocess.run(['cp', '-R', source, target], check=True)


def kill_command(pid: int) -> None:
    """Stops a command the engine runs (the leader of a group of its own) with everything under it: the tree found by the
    process table (a child that left the group is found that way) and then the group itself."""
    try:
        kill_tree(pid)
    except BaseException:
        pass
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def stop_workers(signum: int | None = None, frame: object = None) -> None:
    """When the run itself is stopped (SIGTERM, the attempt's time limit; or SIGINT, Ctrl-C), no worker may outlive it.

    Before exiting it leaves what the run knew (finished_at, result.json with the verdict 'stopped'), so that the
    evaluator keeps the attempt's cost, calls and verdicts (added 2026-11-14). It must never fail to exit."""
    global STOPPING
    if SPAWN_LOCK.acquire(timeout=5):   # a thread that is starting a child finishes first; nothing starts after this
        STOPPING = True
        SPAWN_LOCK.release()
    else:
        STOPPING = True
    for process in list(LIVE):
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):   # gone, or on macOS a group whose only member is an uncollected zombie
            pass
    for pid in list(COMMANDS):
        kill_command(pid)
    try:
        if CURRENT is not None:
            CURRENT.remove_containers()   # a container outlives the engine that started it: it goes with the run
    except BaseException:
        pass
    try:
        run = CURRENT
        if run is not None and not os.path.exists(f'{run.out}/result.json'):
            if not os.path.exists(f'{run.out}/finished_at'):
                with open(f'{run.out}/finished_at', 'w') as handle:
                    handle.write(stamp() + '\n')
            status = dict(getattr(run, 'status', None) or {node['id']: 'waiting' for node in run.nodes})
            if not run.stop_reason:
                run.stop_reason = 'stopped'   # the record of runs says why the run ended, whichever way it did
            run.end_segment('stopped')
            write_result(run, 'stopped', status)   # looks for leftovers in the run's trees too
    except BaseException:
        pass
    try:
        if CURRENT is not None:
            resume.release_lock(CURRENT.out)
    except BaseException:
        pass
    try:
        if CURRENT is not None:
            CURRENT.leave_as_uncommitted()   # the evaluator saves and grades what is in the repository folder
    except BaseException:
        pass
    try:
        if CURRENT is not None:   # the record of runs, as at any other end; bounded, because a busy file must not hold the stop
            from pangoloop import store   # here, as in main(): store reads the report, which must not import this module at load
            writer = threading.Thread(target=store.record_end, args=(CURRENT.out,), daemon=True)
            writer.start()
            writer.join(10)
    except BaseException:
        pass
    os._exit(130 if signum == signal.SIGINT else 124)


def write_result(run: 'Run', verdict: str, status: dict) -> None:
    result = {'run': run.name, 'lead': 'script', 'runner': RUNNER.name, 'verdict': verdict, **run.isolation_facts(),
              'review_verdicts': list(run.verdicts),
              'review_findings': list(run.findings), 'max_parallel': MAX_PARALLEL, 'max_fix_rounds': MAX_FIX_ROUNDS,
              'node_limit_seconds': NODE_LIMIT_SECONDS, 'max_turns': MAX_TURNS, 'nodes': status,
              'node_worktrees': NODE_WORKTREES, 'integration_check': INTEGRATION_CHECK,
              'own_copies': list(run.copies), 'acceptance': list(run.acceptance),
              'enforce_scope': ENFORCE_SCOPE and NODE_WORKTREES, 'scope_checks': list(run.scope_checks),
              'frozen': dict(run.frozen),
              'workers': [r if r.get('model') == 'script' or 'cost_usd' in r else dict(r, cost_usd=costs.cost_of(r, PRICES))
                          for r in run.records],
              'usage_totals': usage_totals(run.records), 'cost': costs.run_cost(run.records, PRICES, run.max_cost_usd),
              'segments': copy.deepcopy(run.segments), 'labels': dict(run.labels),
              'limits': run.limits_in_force(), 'slot': run.slot,
              'resumes': len(run.segments) - 1}
    kept = acceptor.record_of(run.out)   # the acceptor node's record (`acceptance` of result.json is the rounds of the script nodes)
    if kept:
        result['acceptor'] = kept
    if run.container_records:
        result['containers'] = list(run.container_records)   # wall, waited and peak memory of each command that ran in a container
    run.check_leftovers()   # idempotent: the processes a worker left in the run's trees, once the sessions have ended however the run ended
    result['leftovers'] = list(getattr(run, 'leftover_processes', []))
    if getattr(run, 'leftover_ended', None):
        result['leftovers_ended'] = list(run.leftover_ended)   # what the end of the run ended; `leftovers` is what still works
    if getattr(run, 'leftover_terminal', None):
        result['leftovers_left_alone'] = list(run.leftover_terminal)
    if getattr(run, 'leftover_helpers', 0):
        result['leftover_helpers'] = run.leftover_helpers
    if getattr(run, 'leftover_error', None):
        result['leftovers_error'] = run.leftover_error
    if getattr(run, 'leftovers_at_start', None):
        result['leftovers_at_start'] = list(run.leftovers_at_start)
    if run.stop_reason:
        result['reason'] = run.stop_reason
    reasons = {node_id: record['reason'] for node_id, record in list(run.progress.items())
               if record.get('reason') and status.get(node_id) == 'failed'}
    if reasons:
        result['node_reasons'] = reasons
    if not run.stop_reason:   # no stop of the engine's own: a node whose session was cut at the node limit says so, so that a failed run is not a mystery
        for node_id, record in list(run.progress.items()):
            if status.get(node_id) == 'failed' and record.get('node_limit_reason') and record.get('reason') == record['node_limit_reason']:
                result['reason'] = (f'node time limit: {node_id} ran {NODE_LIMIT_SECONDS} s ({NODE_LIMIT_SOURCE}); raise the limit or '
                                    "split the node's work")
                break
    if run.plan_changes:
        result['plan_changes_accepted'] = list(run.plan_changes)
    if HUMAN:
        result['human'] = list(run.human_log)
    with open(f'{run.out}/result.json.tmp', 'w') as handle:
        json.dump(result, handle, indent=1)
    os.replace(f'{run.out}/result.json.tmp', f'{run.out}/result.json')   # never a half-written file


def usage_totals(records: list[dict]) -> dict:
    """Sums of what the workers' records state, nothing computed from a price list: the seconds of every worker, and the
    tokens and `cost_usd` of those whose runner reported usage (`workers_with_usage`; `cost_usd` is None when no runner
    reported a cost). A worker without usage adds only its seconds."""
    tokens = {key: 0 for key in ('input', 'output', 'cache_read', 'cache_write')}
    cost, with_usage, with_cost = 0.0, 0, 0
    for record in records:
        usage = record.get('usage') or {}
        if usage:
            with_usage += 1
        for key in tokens:
            tokens[key] += int(usage.get(key) or 0)
        if isinstance(usage.get('cost_usd'), (int, float)):
            cost += usage['cost_usd']
            with_cost += 1
    return {'workers': len(records), 'workers_with_usage': with_usage, 'workers_with_cost': with_cost,
            'seconds': sum(int(record.get('seconds') or 0) for record in records), 'tokens': tokens,
            'cost_usd': round(cost, 6) if with_cost else None}


def escalation_note(seconds: float) -> str:
    return f'no coordinator answered in {seconds / 60:g} minutes'


def _indent(text: str) -> str:
    return '\n'.join('      ' + line for line in text.rstrip().splitlines())


def stamp() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


class Run:
    labels: dict = {}   # `--label name=value` of the run (set by main; a resume keeps the earlier ones)

    def __init__(self, plan_source: str, repo: str, name: str, resume_options: dict | None = None,
                 isolation: dict | None = None, limits: dict | None = None) -> None:
        """`resume_options` (None for a new run) continues the run <name> in its folder: {'reset_rounds': bool,
        'accept_plan_changes': bool}; see pangoloop/resume.py. A refusal is a SystemExit with a message.

        `isolation` is {'base': rev or None, 'branch': name or None} for a new isolated run (`--base`, `--branch`).
        Added December 3, 2026: an isolated run (PANGOLOOP_ISOLATED=1; a resume reads the mode from state.json) works in
        a workspace of its own. `self.project` is the folder it was given and is never written to; `self.repo` is the
        folder the run works in: the workspace, or the project itself when the run is not isolated. Everything that
        was a use of `self.repo` as the working tree stays so, and so moved to the workspace by this one assignment."""
        self.project, self.name = os.path.realpath(repo), name
        self.out = f'{RUNS}/{name}'
        saved = resume.read_state(self.out) if resume_options is not None else None
        # The limits `--max-cost-usd` and `--run-seconds` give win over the configuration for this run; they are kept in
        # state.json (`limit_flags`), so a resume without the flags keeps them, and a resume with them replaces them.
        self.limit_flags: dict = {key: value for key, value in {**((saved or {}).get('limit_flags') or {}),
                                                                **{k: v for k, v in (limits or {}).items() if v is not None}}.items()
                                  if value is not None}
        self.segment_began = time.monotonic()   # this segment's start, for `run_elapsed`
        self.prior_seconds = 0.0                # the working seconds of the earlier segments (set below on a resume)
        self.prior_waited = 0.0                 # the seconds the earlier segments spent waiting for answers (not counted in the above)
        self.idle_since: float | None = None    # when every unfinished node began to wait for an answer (monotonic), else None
        self.waited_total = 0.0                 # this segment's closed waiting seconds
        self.measured_total = 0.0               # this segment's seconds in commands that measure a requirement (not counted in `run_seconds`)
        self.prior_measured = 0.0               # the same of the earlier segments
        self.lock_waited = 0.0                  # this segment's seconds nodes waited for an `exclusive` lock (summed over nodes; for the record)
        self.place_waited = 0.0                 # ... for a free place under `max_parallel` (the same)
        self.added_waited = 0.0                 # ... added by `add_waited`, e.g. a wait for a machine-wide container slot (not counted in `run_seconds`)
        self.blocked_total = 0.0                # this segment's closed seconds in which every working node waited for a lock or a place (not counted)
        self.blocked_since: float | None = None # when that began (monotonic), else None
        self.blocked_nodes: dict[str, int] = {} # nodes that wait for a lock or a place now: node -> waits begun
        self.open_waits: dict[int, tuple] = {}  # waits that have begun and not ended: token -> (node, start)
        self.prior_unmetered = 0.0              # `blocked_seconds` and `added_wait_seconds` of the earlier segments
        self.idle_lock = threading.Lock()
        self.slot, self.slot_lock = 0, None     # the run's slot, taken below once the plan and the configuration are found sound
        self.isolated =bool(saved.get('isolated')) if saved else (ISOLATED and resume_options is None)
        isolation = isolation or {}
        if not self.isolated and (isolation.get('base') or isolation.get('branch')):
            raise SystemExit('pangoloop: --base and --branch belong to an isolated run (PANGOLOOP_ISOLATED=1, which the short '
                             'form `pangoloop run <plan>` sets); this run is not isolated. Nothing was started.')
        self.workspace: str | None = None
        self.result_commit: str | None = None
        self.landed = False
        # the trees of a run: `run` (under the run's folder) or `slot` (the slot's own, kept between runs); a resume keeps its run's
        self.trees = (saved.get('trees') or 'run') if saved else (TREES if self.isolated else 'run')
        self.trees_released = bool(saved.get('trees_released')) if saved else False
        self.hidden = slottrees.hidden_folder(self.project) if self.trees == 'slot' else None   # [tasks] hidden_tests: never kept in a slot's tree
        self.trees_note: str | None = saved.get('trees_note') if saved else None
        self.leftovers: list = []   # worktrees that could not be removed: {'path', 'branch', 'error', 'at'}
        if self.isolated and saved:
            self.workspace, self.branch, self.base = saved['workspace'], saved['branch'], saved['base']
            self.result_commit = saved.get('result_commit')
        elif self.isolated:
            # with trees in a slot the workspace is the slot's, which is not known before the slot is taken: the plan is checked with
            # the place of slot 0 and read again with the real one below
            self.workspace = (slottrees.workspace_path(RUNS, 0) if self.trees == 'slot' else f'{os.path.abspath(self.out)}/root')
            self.base, self.branch = self.choose_base_and_branch(isolation)
        else:
            self.branch = subprocess.run(['git', 'rev-parse', '--abbrev-ref', 'HEAD'], cwd=self.project, capture_output=True,
                                         text=True).stdout.strip()
            self.base = subprocess.run(['git', 'rev-parse', 'HEAD'], cwd=self.project, capture_output=True,
                                       text=True).stdout.strip()
        self.repo = self.workspace or self.project
        # [env] of the configuration: checked here, before anything is made (a fault is exit 2)
        self.extra_env = config.expand_env(CONFIG.env, self.project, name, os.path.abspath(self.out),
                                           self.workspace or self.project, self.slot)
        branch = self.branch
        self.plan_path = f'{self.out}/plan.md'
        self.plan_source = open(plan_source).read()
        self.person_commands = person_commands(self.plan_source)   # the optional section `## The person's commands`
        self.copies: list[dict] = []   # one fact line per build node that worked in its own copy
        self.acceptance: list[dict] = []   # one entry per round of a scripted acceptance node
        plan = self.plan_text(self.repo, branch, own_copy=False)
        self.roles = role_files.load(paths.roles_folder())
        self.nodes = parse_nodes(plan, roles=self.roles)   # a plan fault stops here, before the run's folder exists
        for node in self.nodes:
            if node.get('other_word'):
                print(f"warning: node {node['id']} says role {node['role']!r}, which is not a kind and has no file "
                      f"{node['role']}.md in {self.roles.folder}: it runs as a plain session, as plans written before kinds did. "
                      'Give it a `kind:` and a role file to have a checked role.', flush=True)
        for node in self.nodes:   # a `replay` that names no commit stops here, before anything is made (exit 2)
            if node.get('replay'):
                if not NODE_WORKTREES:
                    raise SystemExit(f"pangoloop: node {node['id']} has `replay`, which needs node worktrees "
                                     '(SG_NODE_WORKTREES=1, as `pangoloop run` sets them). Nothing was started.')
                if self.git(self.project, 'rev-parse', '--verify', '-q', f"{node['replay']}^{{commit}}", check=False).returncode:
                    raise SystemExit(f"pangoloop: node {node['id']}: replay {node['replay']!r} does not name a commit of the "
                                     f'repository {self.project}; give a commit id or a branch that exists. Nothing was started.')
        self.excluded = list(TREES_EXCLUDE)   # `[paths] trees_exclude`: no tree of this run checks these paths out
        if self.excluded:   # a faulty setting or a node that cannot work without an excluded path stops here too (exit 2)
            self.prepare_sparse()
        unset = placeholder_routes(self.nodes, ROUTES, DEFAULT_ROUTE)   # a placeholder route stops here too
        if unset:
            raise SystemExit(placeholder_refusal(unset))
        # Only now, with every fault that stops a run found, does the run take its slot (and make `<runs folder>/.slots`).
        slot_notes: list[str] = []
        if self.trees == 'slot':
            try:   # a parked slot is skipped; a resume takes its own again
                self.slot, self.slot_lock = slots.take_slot(RUNS, avoid_claimed=True, run=name, notes=slot_notes,
                                                            only=saved.get('slot') if saved else None)
            except slots.SlotBusy as busy:
                raise SystemExit(f'pangoloop: cannot resume {name}: {busy}. Its trees stay where they are; stop the run that holds the slot '
                                 f'(`pangoloop status`), or `pangoloop cleanup {name} --workspace` gives them up. Nothing was started.') from None
            for line in slot_notes:
                print(line, flush=True)
            self.look_at_slot()
            if not saved:
                self.workspace = slottrees.workspace_path(RUNS, self.slot)
                self.repo = self.workspace
                plan = self.plan_text(self.repo, branch, own_copy=False)   # the real place of the workspace is in the plan now
                self.nodes = parse_nodes(plan, roles=self.roles)
        else:
            self.slot, self.slot_lock = slots.take_slot(RUNS)   # the lowest free number; held while this process lives
        self.extra_env = config.expand_env(CONFIG.env, self.project, name, os.path.abspath(self.out),
                                           self.workspace or self.project, self.slot)
        # the state file's content, live (pangoloop/resume.py); `progress` is per node and may gain fields
        self.state_lock = threading.RLock()
        self.segments: list[dict] = []
        self.plan_changes: list[dict] = []
        self.progress: dict[str, dict] = {node['id']: resume.fresh_node() for node in self.nodes}
        self.tip: str | None = None
        self.carried: set[str] = set()
        self.frozen: dict[str, str] = {}   # file -> the node whose accepted work froze it (`freeze: yes`)
        self.unfrozen_applied = 0          # lines of <run>/unfreeze.jsonl the engine has applied to `frozen`
        self.scope_checks: list[dict] = []   # every check of a worker's change against its scope (result.json)
        self.records: list[dict] = []
        self.container_records: list[dict] = []   # one record for each command that ran in a container (`[container]`, pangoloop/containers.py)
        self.command_log: list[dict] = []   # every command of a script step and of the integration check (acceptance keeps its own)
        self.review_log: list[dict] = []    # every review verdict with its node and worker
        self.stop_reason: str | None = None   # why the run ended not verified, when the engine itself stopped it (`cost limit`)
        self.children: dict[str, dict] = {}   # what the engine started and is waiting for (pangoloop/children.py)
        self.verdicts: list[str] = []
        # findings in each review, in order; None for an unreadable review, so it is as long as the verdicts
        self.findings: list[int | None] = []
        self.sequence = 0
        self.resume_notes: list[str] = []
        seed = None
        if resume_options is None:
            os.makedirs(f'{self.out}/workers')   # a run name already used stops here (FileExistsError)
            resume.acquire_lock(self.out)
            if self.isolated:
                self.make_workspace()
            with open(self.plan_path, 'w') as handle:
                handle.write(plan)
            with open(f'{self.out}/{resume.SOURCE_FILE}', 'w') as handle:
                handle.write(self.plan_source)
            with open(f'{self.out}/runner', 'w') as handle:   # the live page reads this before result.json exists
                handle.write(RUNNER.name + '\n')
        else:
            seed, self.carried, self.resume_notes = resume.begin(self, resume_options)   # refuses before it changes anything
            if self.trees == 'slot':
                slots.write_claim(RUNS, self.slot, self.name)   # the slot is this run's again (also when the claim was lost)
            self.base = seed['base']
            with open(self.plan_path, 'w') as handle:
                handle.write(plan)
            with open(f'{self.out}/{resume.SOURCE_FILE}', 'w') as handle:
                handle.write(self.plan_source)
            with open(f'{self.out}/runner', 'w') as handle:
                handle.write(RUNNER.name + '\n')
            self.tip = seed['tip']
            self.progress = seed['nodes']
            self.segments = seed['segments']
            self.prior_waited = sum(float(item.get('waited_seconds') or 0) for item in self.segments)
            self.prior_measured = sum(float(item.get('measured_seconds') or 0) for item in self.segments)
            self.prior_unmetered = timing.excluded_waits(self.segments)
            self.prior_seconds = max(0.0, sum(float(item.get('seconds') or 0) for item in self.segments) - self.prior_waited - self.prior_measured
                                     - self.prior_unmetered)
            self.plan_changes = seed['plan_changes']
            self.records = seed['records']
            self.command_log = list(seed.get('commands') or [])
            self.container_records = list(seed.get('containers') or [])
            self.review_log = list(seed.get('review_log') or [])
            self.verdicts, self.findings = seed['verdicts'], seed['findings']
            self.sequence = seed['sequence']
            self.acceptance, self.copies = seed['acceptance'], seed['copies']
            self.frozen = {path: who for path, who in (seed.get('frozen') or {}).items() if who in self.carried}
            self.unfrozen_applied = int(seed.get('unfrozen_applied') or 0)
            self.scope_checks = list(seed.get('scope_checks') or [])
        self.tip = self.tip or self.base
        # Session names carry the run's start time: a run that reuses the name of a stopped one must never
        # continue that run's sessions (that has happened).
        self.born = format(int(time.time()), 'x')
        self.lock = threading.Lock()
        # SG_HUMAN state: requests made so far (for result.json), the number of the next request per node, the reason
        # the run was halted, the answers that accepted a `role: human` node, and the slot bookkeeping
        self.human_log: list[dict] = []
        self.human_asks: dict[str, int] = {}
        self.halt: str | None = None
        self.handoffs: dict[str, str] = {}
        self.slots = threading.BoundedSemaphore(MAX_PARALLEL)
        self.holder = threading.local()
        if seed is not None:
            self.human_log = seed['human_log']
            self.human_asks = dict(seed['human_asks'])
            human = f'{self.out}/human'
            for entry in sorted(os.listdir(human)) if os.path.isdir(human) else []:   # numbering of requests continues
                found = re.match(r'^(.+)-(\d+)\.json$', entry)
                if found:
                    self.human_asks[found.group(1)] = max(self.human_asks.get(found.group(1), 0), int(found.group(2)))
            self.segments.append({'n': len(self.segments) + 1, 'started_at': stamp(), 'ended_at': None, 'ended': None,
                                  'verdict': None, 'nodes_run': [], 'carried': sorted(self.carried),
                                  'first_worker': self.sequence + 1, 'last_worker': None, 'pid': os.getpid(),
                                  'notes': list(self.resume_notes)})
        else:
            self.segments.append({'n': 1, 'started_at': stamp(), 'ended_at': None, 'ended': None, 'verdict': None,
                                  'nodes_run': [], 'first_worker': 1, 'last_worker': None, 'pid': os.getpid()})
        for node_id, record in self.progress.items():
            record.setdefault('worktrees', [])
        if NODE_WORKTREES and ENFORCE_SCOPE:
            for node in self.nodes:
                if kind_of(node) != 'human' and scope_of(node) is None:
                    print(f"warning: the write scope of node {node['id']} is not a list of paths, so the engine cannot check it "
                          "(it is not enforced for that node)", flush=True)
        self.save_state()

    # ---- the workspace of an isolated run

    def choose_base_and_branch(self, isolation: dict) -> tuple[str, str]:
        """The commit an isolated run starts from (`--base`, default HEAD of the project folder) and the branch that will
        hold its result (`--branch`, default `pangoloop/<run>/result`). A fault stops the run, exit 2, before anything is
        made: a rev that is no commit, a name git cannot use as a branch, a branch that exists already."""
        wanted = isolation.get('base')
        done = self.git(self.project, 'rev-parse', '--verify', '-q', f"{wanted or 'HEAD'}^{{commit}}", check=False)
        if done.returncode or not done.stdout.strip():
            raise SystemExit((f'pangoloop: --base {wanted!r} does not name a commit of the repository {self.project}; give a '
                              'commit, a branch or a tag that exists' if wanted else
                              f'pangoloop: the repository {self.project} has no commit yet; make one first') + '. Nothing was started.')
        branch = isolation.get('branch') or resume.result_branch(self.name)
        if self.git(self.project, 'check-ref-format', '--branch', branch, check=False).returncode:
            raise SystemExit(f'pangoloop: {branch!r} is not a name git accepts for a branch; give another --branch. '
                             'Nothing was started.')
        if self.git(self.project, 'rev-parse', '--verify', '-q', f'refs/heads/{branch}', check=False).returncode == 0:
            raise SystemExit(f'pangoloop: the branch {branch} exists already, and a run does not write to a branch that is '
                             'not its own; give another --branch, or remove that branch yourself. Nothing was started.')
        return done.stdout.strip(), branch

    def make_workspace(self) -> None:
        """`git worktree add -b <result branch> <run folder>/root <base>`, run in the project folder: the only thing an
        isolated run does to the project's repository besides its refs. The project's installed packages are copied in
        once (the same cheap copy a node's own copy gets), since a worktree has only what git tracks."""
        try:
            if self.trees == 'slot':   # the slot's own tree, re-pointed in place when an earlier run left one (pangoloop/slottrees.py)
                slots.write_claim(RUNS, self.slot, self.name)
                slottrees.scrub_slot(RUNS, self.slot, self.hidden)   # no tree of a slot that was taken keeps a hidden folder
                try:
                    how = slottrees.take_tree(self.project, self.workspace, self.base, self.branch, self.hidden, exclude=self.excluded)
                except slottrees.TreeError as error:
                    raise RuntimeError(str(error)) from None
                print(f'workspace: {self.workspace} (slot {self.slot}, '
                      + ('re-pointed in place' if how == 'reused' else 'made') + ')', flush=True)
            elif self.excluded:   # the excluded paths never exist in the tree (pangoloop/sparse.py)
                try:
                    sparse.add_tree(self.project, self.workspace, self.base, self.excluded, self.branch)
                except sparse.SparseError as error:
                    raise RuntimeError(str(error)) from None
            else:
                self.git(self.project, 'worktree', 'add', '-q', '-b', self.branch, self.workspace, self.base)
        except RuntimeError as error:
            if self.trees == 'slot':
                slots.drop_claim(RUNS, self.slot, self.name)
            resume.release_lock(self.out)
            shutil.rmtree(self.out, ignore_errors=True)
            raise SystemExit(f'pangoloop: the run\'s workspace could not be made ({error}); nothing was started') from None
        modules = f'{self.project}/node_modules'
        if os.path.isdir(modules) and not os.path.exists(f'{self.workspace}/node_modules'):
            copy_packages(modules, f'{self.workspace}/node_modules')

    def isolation_facts(self) -> dict:
        """What state.json and result.json say about the workspace."""
        facts = {'isolated': self.isolated, 'project': self.project, 'workspace': self.workspace, 'base': self.base,
                 'result_branch': self.branch if self.isolated else None, 'result_commit': self.result_commit}
        if self.trees == 'slot':   # only in the mode: the files of a run in the default mode are what they were
            facts.update(trees='slot', trees_released=self.trees_released, trees_note=self.trees_note)
        if self.excluded:          # only with the setting: the paths no tree of this run checks out
            facts['trees_exclude'] = list(self.excluded)
        return facts

    def prepare_sparse(self) -> None:
        """`[paths] trees_exclude` is set: the git must be new enough, the project's own checkout must not be sparse, and no node may need
        an excluded path (each is a sentence and exit 2, before anything is made). Then the setting reaches every git process of this
        engine and of its workers, and one line of the log says what was and was not changed."""
        try:
            sparse.require_git()
        except sparse.SparseError as error:
            sparse.refuse(f'pangoloop: {error}. Nothing was started.')
        if sparse.project_is_sparse(self.project):
            sparse.refuse(f'pangoloop: [paths] trees_exclude is set, but the project folder {self.project} is a sparse checkout itself '
                             '(it has info/sparse-checkout); the setting would change what it shows. Take trees_exclude out, or make '
                             'the checkout full. Nothing was started.')
        faults = []
        for node in self.nodes:
            scope = scope_of(node)
            if scope:
                faults += sparse.scope_faults(f"node {node['id']}", 'write_scope', list(scope.entries), self.excluded)
        if faults:
            sparse.refuse('pangoloop: ' + ' '.join(faults) + ' Nothing was started.')
        sparse.enable_env(self.excluded)
        print(sparse.notice(self.excluded), flush=True)

    def check_leftovers(self) -> None:
        """Looks once at the run's trees for processes a worker left running there (pangoloop/leftovers.py). `[limits] leftovers`: `report`
        says them (and the result carries them); `end` ends the provably-same ones first. A fault of the look is a line and nothing else."""
        if getattr(self, 'leftover_checked', False):
            return
        self.leftover_checked = True
        self.remove_containers()
        self.leftover_processes, self.leftover_terminal, self.leftover_error, self.leftover_ended = [], [], None, []
        try:
            helpers = leftovers.helper_patterns(CONFIG)
            found = leftovers.in_trees(leftovers.trees_of_run(self.out, self.state_dict()), exclude=leftovers.recorded_pids(RUNS), helpers=helpers, also=[self.out])
            if CONFIG.leftovers == 'end' and found:
                ended, alone = leftovers.end(list(found))
                self.leftover_ended = list(ended)
                for label in ended:
                    print(f'leftovers: ended {label}', flush=True)
                for line in alone:
                    print(f'leftovers: left alone {line}', flush=True)
                found = leftovers.in_trees(leftovers.trees_of_run(self.out, self.state_dict()), exclude=leftovers.recorded_pids(RUNS), helpers=helpers, also=[self.out])
            self.leftover_processes, self.leftover_terminal, self.leftover_error = list(found), list(found.terminal), found.error
            self.leftover_helpers = len(found.helpers)   # the runner's own helpers: counted, never a leftover
            said = leftovers.sentence(found)
            if said:
                print('leftovers: ' + said + (f"; end them with `pangoloop cleanup {self.name} --leftovers`" if found else ''), flush=True)
        except Exception as error:   # noqa: BLE001 (a fault of the look never changes a run's end)
            self.leftover_error = f'could not be listed: {type(error).__name__}: {error}'
            print(f'leftovers: {self.leftover_error}', flush=True)

    def remove_containers(self) -> None:
        """The end of the run: every container labelled with the run is removed (a command's own container is removed when it ends; this is for one a
        killed engine left). Nothing is called without `[container]`."""
        if not CONFIG.container and not getattr(RUNNER, 'profiles', None):
            return
        try:
            found = containers.remove_run(CONFIG, self.name) + containers.remove_worker_boxes_of_run(CONFIG, RUNS, self.name)
            if found:
                print(f'containers: removed {found} left by the run', flush=True)
        except Exception as error:   # noqa: BLE001 (a fault of the look never changes a run's end)
            print(f'containers: could not be looked at: {type(error).__name__}: {error}', flush=True)

    def look_at_slot(self) -> None:
        """The slot's trees at the hand-out: processes of an earlier run that still work there. `report` and `wait` say them (under `wait` the
        dispatcher keeps a queue task from starting; a run started by hand goes on and says so); `end` ends the provably-same ones."""
        self.leftovers_at_start = []
        try:
            helpers = leftovers.helper_patterns(CONFIG)
            found = leftovers.in_trees(slottrees.all_trees(RUNS, self.slot), exclude=leftovers.recorded_pids(RUNS), helpers=helpers)
            if CONFIG.leftovers == 'end' and found:
                ended, alone = leftovers.end(list(found))
                for label in ended:
                    print(f'leftovers: ended {label} (an earlier run\'s process in the tree of slot {self.slot})', flush=True)
                for line in alone:
                    print(f'leftovers: left alone {line}', flush=True)
                found = leftovers.in_trees(slottrees.all_trees(RUNS, self.slot), exclude=leftovers.recorded_pids(RUNS), helpers=helpers)
            self.leftovers_at_start = list(found)
            if found or found.error:
                print('leftovers: ' + (found.error and f'the tree of slot {self.slot} {found.error}' or
                                       leftovers.sentence(found, f'the tree of slot {self.slot}').replace(' still work', ' of an earlier run still work', 1)), flush=True)
        except Exception as error:   # noqa: BLE001
            print(f'leftovers: the tree of slot {self.slot} could not be looked at: {type(error).__name__}: {error}', flush=True)

    def release_trees(self) -> None:
        """The end of a VERIFIED run with trees in a slot: every tree of the run is detached in place (no branch stays checked out
        there, the files stay, so the next run's build is warm), the claim on the slot is dropped, and the state says so. A tree that
        will not detach keeps the claim: the slot stays parked and the line says why."""
        if self.trees != 'slot' or self.trees_released:
            return
        errors = slottrees.detach(slottrees.trees_of(self.state_dict()), self.hidden)
        if errors:
            print('trees: not given back to slot ' + str(self.slot) + ' (the slot stays parked with this run; '
                  f'`pangoloop cleanup {self.name} --workspace` cleans it): ' + '; '.join(errors), flush=True)
            return
        slots.drop_claim(RUNS, self.slot, self.name)
        self.trees_released = True
        self.trees_note = (f'the result is on the branch {self.branch}; the trees of this run (workspace and node worktrees) were given '
                           f'back to slot {self.slot} and are kept there, detached, for the next run in that slot: there is no workspace to '
                           'look at or to remove')
        print('trees: ' + self.trees_note, flush=True)

    def make_result(self, verdict: str) -> str:
        """The end of a verified isolated run: the accepted work, which `leave_as_uncommitted` has shown as one change against
        the base, becomes ONE commit on the result branch, whose parent is the base (message `<run>: result`, the engine's own
        identity). Returns the verdict: `verified`, or `not_verified` when the commit could not be made. An accepted work that
        is the base itself makes no commit (`result_commit` stays None)."""
        try:
            self.git(self.repo, 'reset', '-q', '--mixed', self.base)
            self.git(self.repo, 'add', '-A')
            if self.git(self.repo, 'diff', '--cached', '--quiet', self.base, check=False).returncode == 0:
                print('result: the accepted work does not differ from the base, so there is no result commit', flush=True)
                return verdict
            self.git(self.repo, 'commit', '-q', '-m', f'{self.name}: result')
            self.result_commit = self.git(self.repo, 'rev-parse', 'HEAD').stdout.strip()
        except RuntimeError as error:
            self.stop_reason = f'result commit failed: {error}'
            print(f'result: {self.stop_reason}', flush=True)
            return 'not_verified'
        print(f'result: commit {self.result_commit[:10]} on branch {self.branch}', flush=True)
        return verdict

    def child_env(self, added: dict | None = None, cwd: str | None = None) -> dict:
        """The environment of every worker and command the engine starts: its own, the `[env]` table of the configuration,
        and `PANGOLOOP_RUN`, `PANGOLOOP_RUN_DIR`, `PANGOLOOP_BASE`, `PANGOLOOP_SLOT` (the run's slot number, see
        pangoloop/slots.py), `PANGOLOOP_REPO` (the project folder, which a command in
        an isolated run cannot find from its own folder; `sealed run` takes its store from it when PANGOLOOP_PROJECT is not
        set, as in the full form of `run`, which has no project) and, in an isolated run, `PANGOLOOP_WORKSPACE`; then what
        the runner adds for one worker (December 3, 2026). A model session also gets `PANGOLOOP_WORKER=<worker name>`, which
        `pangoloop sealed` refuses on; a command of the engine (script step, acceptance command, integration check) never has it."""
        expanded = self.extra_env
        again = projectenv.entries_naming(CONFIG.env, 'cwd', 'tree')
        if again and cwd:   # `{cwd}` and `{tree}` are known only now, where this command or worker starts
            expanded = dict(expanded, **config.expand_env(again, self.project, self.name, os.path.abspath(self.out), self.workspace or self.project,
                                                          self.slot, cwd=cwd, tree=projectenv.tree_label(cwd, self.workspace or self.project)))
        env = projectenv.environment(dict(os.environ), expanded, run=self.name, run_dir=os.path.abspath(self.out),
                                     base=self.base, project=self.project, slot=self.slot, workspace=self.workspace, keep_task=True)
        worker = (added or {}).get('PANGOLOOP_WORKER') or ''   # a model session: its `pangoloop` is the worker launcher, which marks the call
        extra = {k: v for k, v in (added or {}).items() if k.startswith('PANGOLOOP_') and k != 'PANGOLOOP_WORKER'}
        if 'PANGOLOOP_OBSERVATIONS' in extra:   # the acceptor's commands run from its terminal: they need the run's own variables and `[env]` too
            kept = {k: v for k, v in env.items() if k.startswith('PANGOLOOP_') and k not in ('PANGOLOOP_WORKER', 'PANGOLOOP_WORKER_VIA')}
            kept.update({k: v for k, v in self.extra_env.items() if re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', str(k)) and k != 'PATH'})
            extra = dict(kept, **extra)
        bin_dir = self.ensure_launcher(worker, extra)
        if bin_dir:
            env['PATH'] = bin_dir + os.pathsep + env.get('PATH', '')
        env.update(added or {})
        return env

    def ensure_launcher(self, worker: str = '', extra: dict | None = None) -> str | None:
        """Makes `<run folder>/bin/pangoloop` if it is missing (so at the first child of a run, and again after a resume that
        finds it gone): a small `sh` script that runs THIS Python interpreter with `-m pangoloop`, the folder that holds the
        running package first in PYTHONPATH. A plan's command can then say `pangoloop sealed run ...` on a machine where the
        package is only run as `python3 -m pangoloop` (December 3, 2026). Returns the folder `bin`, or None if it cannot be made."""
        if worker and extra and 'PANGOLOOP_OBSERVATIONS' in extra:
            worker = 'acceptor'   # one launcher for every session of the acceptor: its path is the same in every prompt (`acceptor_launcher`)
        bin_dir = os.path.join(os.path.abspath(self.out), f'bin-worker-{worker}' if worker else 'bin')
        path = os.path.join(bin_dir, 'pangoloop')
        package_parent = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        mark = ''
        if worker:   # the launcher of a model session: the call is marked as a worker's even where the runner dropped the variable
            mark = (f'PANGOLOOP_WORKER={shlex.quote(worker)}; PANGOLOOP_WORKER_VIA=launcher; '
                    'export PANGOLOOP_WORKER PANGOLOOP_WORKER_VIA\n')
            # what the node added for this worker (the acceptor's PANGOLOOP_OBSERVATIONS): a runner that drops the variable from the
            # session's terminal (Hermes does) made `pangoloop task observe` refuse every observation (December 6, 2026)
            for key in sorted(extra or {}):
                mark += f'{key}={shlex.quote(str(extra[key]))}; export {key}\n'
        text = ('#!/bin/sh\n' + mark +
                f'PYTHONPATH={shlex.quote(package_parent)}"${{PYTHONPATH:+:$PYTHONPATH}}" '
                f'exec {shlex.quote(sys.executable)} -m pangoloop "$@"\n')
        try:
            with open(path) as handle:
                if os.access(path, os.X_OK) and handle.read() == text:   # made already, and what it says is still true (a resume may change it)
                    return bin_dir
        except OSError:
            pass
        try:
            os.makedirs(bin_dir, exist_ok=True)
            temporary = f'{path}.{os.getpid()}.tmp'
            with open(temporary, 'w') as handle:
                handle.write(text)
            os.chmod(temporary, 0o755)
            os.replace(temporary, path)
        except OSError as error:
            print(f'the launcher {path} could not be made: {error}', flush=True)
            return None
        return bin_dir

    def acceptor_launcher(self, log: str) -> str | None:
        """The full path of the launcher that the acceptor's sessions use for `pangoloop` (made now, with the observations log in it), or None.
        The prompt names it: a runner that starts the terminal through a shell whose start-up files put another `pangoloop` first on the PATH
        (a `~/.local/bin` in front) would not find the launcher by the bare name, and the observation could not be recorded."""
        folder = self.ensure_launcher('acceptor', {'PANGOLOOP_OBSERVATIONS': log})
        return os.path.join(folder, 'pangoloop') if folder else None

    # ---- the state file and the checkpoints (pangoloop/resume.py)

    @property
    def max_cost_usd(self) -> float | None:
        """The cost limit of this run: the flag of the command line, else the configuration's (read when asked)."""
        return self.limit_flags['max_cost_usd'] if 'max_cost_usd' in self.limit_flags else MAX_COST_USD

    @property
    def run_seconds(self) -> float | None:
        """The time limit of this run: the flag of the command line, else the configuration's (read when asked)."""
        return self.limit_flags['run_seconds'] if 'run_seconds' in self.limit_flags else RUN_SECONDS

    def limits_in_force(self) -> dict:
        """The limits this run works under (a flag of the command line, else the configuration), for state.json and result.json."""
        return {'max_cost_usd': self.max_cost_usd, 'run_seconds': self.run_seconds,
                'max_workers_project': MAX_WORKERS_PROJECT, 'run_seconds_used': round(self.run_elapsed(), 1)}

    def state_dict(self) -> dict:
        with self.state_lock:
            if self.segments:   # the seconds of this segment so far: a resume adds them to the run's time (`run_elapsed`)
                self.segments[-1]['seconds'] = round(time.monotonic() - self.segment_began, 1)
                self.segments[-1]['waited_seconds'] = round(self.waited_now(), 1)
                self.segments[-1]['measured_seconds'] = round(self.measured_total, 1)
                self.segments[-1].update(timing.segment_waits(self.lock_waited, self.place_waited, self.added_waited, self.blocked_now()))
            for _ in range(5):
                try:
                    return copy.deepcopy({
                        'version': resume.STATE_VERSION, 'run': self.name, 'repo': self.project, 'branch': self.branch,
                        'base': self.base, 'runner': RUNNER.name, 'node_worktrees': NODE_WORKTREES,
                        **self.isolation_facts(), 'landed': self.landed, 'leftover_worktrees': self.leftovers,
                        'updated_at': stamp(), 'segment': len(self.segments), 'sequence': self.sequence,
                        'tip': self.tip, 'segments': self.segments, 'nodes': self.progress, 'records': self.records,
                        'verdicts': self.verdicts, 'findings': self.findings, 'acceptance': self.acceptance,
                        'copies': self.copies, 'human_log': self.human_log, 'human_asks': self.human_asks,
                        'plan_changes': self.plan_changes, 'children': self.children, 'frozen': self.frozen,
                        'unfrozen_applied': self.unfrozen_applied, 'scope_checks': self.scope_checks,
                        'labels': dict(self.labels),
                        'limit_flags': self.limit_flags, 'limits': self.limits_in_force(),
                        'slot': self.slot, 'stop_reason': self.stop_reason or self.halt,
                        'commands': self.command_log, 'review_log': self.review_log, 'containers': self.container_records,
                        'cost': costs.run_cost(self.records, PRICES, self.max_cost_usd)})
                except RuntimeError:   # another thread changed a dict while it was copied
                    time.sleep(0.01)
            raise RuntimeError('state changing too fast to save')

    def save_state(self) -> None:
        """Rewrites <run>/state.json whole and atomically. Never fails the run: a write error is printed."""
        try:
            with self.state_lock:
                resume.write_state(self.out, self.state_dict())
        except Exception as error:
            print(f'state file not written: {error!r}', flush=True)

    def child_started(self, pid: int, kind: str, what: str) -> str:
        """Records a child just started (its pid and start time, what it is) in the state, until child_ended."""
        key = str(pid)
        with self.state_lock:
            self.children[key] = procs.entry(pid, kind, what)
        if kind == 'worker':   # a call of `pangoloop` that has this session among its ancestors is a worker's (pangoloop/guard.py)
            guard.register(pid, what, self.name)
        self.save_state()
        return key

    def child_ended(self, key: str) -> None:
        with self.state_lock:
            entry = self.children.pop(key, None)
        if entry and entry.get('kind') == 'worker':
            guard.unregister(int(key))
        self.save_state()

    def node_progress(self, node_id: str) -> dict:
        with self.state_lock:
            return self.progress.setdefault(self.base_node(node_id), resume.fresh_node())

    def set_node_status(self, node_id: str, status: str) -> None:
        with self.state_lock:
            self.node_progress(node_id)['status'] = status
        self.save_state()

    def checkpoint(self, node_id: str, label: str) -> str | None:
        """Records the work as it stands (see resume.checkpoint) for the node; the commit is kept as its `checkpoint`."""
        with self.state_lock:
            try:
                sha = resume.checkpoint(self.repo, self.out, self.name, self.tip or self.base, f'{label}: {self.name}')
            except Exception as error:
                print(f'{node_id}: no checkpoint of the work: {error!r}', flush=True)
                return None
            progress = self.node_progress(node_id)
            if sha != self.tip:
                progress['changed'] = True
            self.tip = sha
            progress['checkpoint'] = sha
        self.save_state()
        return sha

    def end_segment(self, verdict: str) -> None:
        with self.state_lock:
            last = self.segments[-1]
            last.update(ended_at=stamp(), ended=resume.segment_end(verdict), verdict=verdict, last_worker=self.sequence)
        self.save_state()

    def next_tag(self, node_id: str, name: str | None = None) -> str:
        """The next worker's tag `<nn>-<node>`; the counter and the node's worker list are saved at once, so that a
        resumed run's first new worker has the next number even when the engine was killed during this one."""
        with self.lock:
            self.sequence += 1
            tag = f'{self.sequence:02d}-{name or node_id}'
        with self.state_lock:
            self.node_progress(node_id)['workers'].append(tag)
        self.save_state()
        return tag

    def plan_text(self, repo: str, branch: str, own_copy: bool) -> str:
        """The plan for one folder. With node worktrees, the line about the shared folder is replaced."""
        plan = self.plan_source.replace('{{REPO}}', repo).replace('{{BRANCH}}', branch)
        if NODE_WORKTREES:
            line = OWN_COPY_LINES[0 if own_copy else 1]
            if re.search(SHARED_FOLDER_LINE, plan):
                plan = re.sub(SHARED_FOLDER_LINE, lambda _: line, plan, count=1)
            elif line not in plan:   # (a plan file that is already a run's plan.md has it)
                plan = plan.replace('\n## Nodes\n', f'\n{line}\n\n## Nodes\n', 1)
        return plan

    def prompt(self, node: dict, task_line: str | None = None, plan_path: str | None = None, repo: str | None = None,
               branch: str | None = None) -> str:
        lines = [f'Before anything else read {plan_path or self.plan_path} in full: the repository rules, the '
                 f'background and your node.', '',
                 f'Your folder of work is {repo or self.repo}; all the work of this node happens there.', '',
                 f"Your node is `{node['id']}`: {node['label']}. Do only this node.", '']
        role_text = role_files.section(node, repo or self.repo, branch or self.branch)   # the role's place: pangoloop/roles.py
        if role_text:
            lines += [role_text, '']
        for field in CONTRACT:
            lines.append(f"{field}: {task_line if (field == 'TASK' and task_line) else node[field]}")
        if NODE_SCRATCH:
            scratch = self.scratch_folder(node['id'])
            self.holder.scratch = scratch   # read by `worker` (same thread) to point TMPDIR at it
            lines.append(f"Your scratch folder is {scratch}, empty and yours alone; apart from "
                         f'what the plan allows, do not read or write any other folder outside the repository. '
                         f'Temporary files go there (TMPDIR points at it), never into /tmp.')
        if HUMAN:
            lines += ['', HUMAN_PARAGRAPH]
            if self.person_commands:
                lines += ['', PERSON_COMMANDS_INTRO, self.person_commands]
        return '\n'.join(lines) + '\n'

    def scratch_folder(self, node_id: str) -> str:
        """Creates a fresh empty scratch folder for the node (a suffix when an earlier try of it left one)."""
        with self.lock:
            base = f'{self.out}/scratch/{node_id}'
            path, number = base, 1
            while os.path.exists(path):
                number += 1
                path = f'{base}-{number}'
            os.makedirs(path)
            return path

    # ---- node worktrees (SG_NODE_WORKTREES=1) ----

    def git(self, cwd: str, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        done = resume.run_git(['git', '-c', 'user.name=sg', '-c', 'user.email=sg@localhost', '-c', 'core.editor=true',
                               *args], cwd=cwd, capture_output=True, text=True)
        if check and done.returncode:
            raise RuntimeError(f"git {' '.join(args)} in {cwd}: {(done.stderr or done.stdout).strip()[-400:]}")
        return done

    def commit_all(self, folder: str, message: str) -> bool:
        """Commits everything in the folder that git does not ignore. False when there was nothing to commit."""
        self.git(folder, 'add', '-A')
        if self.git(folder, 'diff', '--cached', '--quiet', check=False).returncode == 0:
            return False
        self.git(folder, 'commit', '-q', '-m', message)
        return True

    def leave_as_uncommitted(self) -> None:
        """Shows the accepted work as one uncommitted change against the commit the run started from."""
        if NODE_WORKTREES or self.isolated:
            self.git(self.repo, 'reset', '-q', '--mixed', self.base, check=False)

    def run_in_repository(self, node: dict, job) -> bool:
        """A node that is not a build node: it runs alone in the repository folder, on the accepted work shown as
        the uncommitted change; what it leaves is committed as accepted work again."""
        with INTEGRATION_LOCK:
            self.leave_as_uncommitted()
            try:
                return job(node)
            finally:
                self.commit_all(self.repo, f"{node['id']}: as left")
                self.checkpoint(node['id'], f"{node['id']} as left")

    def in_shared_folder(self, node: dict, job) -> bool:
        """A node that runs in the repository folder with no node worktrees: when its job ends, the work as it stands is
        recorded (a checkpoint; the folder and the branch are not touched)."""
        try:
            return job(node)
        finally:
            self.checkpoint(node['id'], f"{node['id']} as left")

    def rebase_stopped(self, copy: str) -> bool:
        folder = self.git(copy, 'rev-parse', '--git-path', 'rebase-merge').stdout.strip()
        return os.path.isdir(folder if os.path.isabs(folder) else os.path.join(copy, folder))

    def files_with_markers(self, copy: str) -> list[str]:
        """Files of the stopped rebase that still carry conflict markers, whether git calls them unmerged or not."""
        unmerged = [path for path in self.git(copy, 'diff', '--name-only', '--diff-filter=U').stdout.splitlines() if path]
        staged = [path for path in self.git(copy, 'diff', '--cached', '--name-only').stdout.splitlines() if path]
        found = []
        for path in dict.fromkeys(unmerged + staged):
            try:
                text = open(os.path.join(copy, path), errors='replace').read()
            except OSError:
                continue
            if re.search(r'(?m)^<{7} ', text) and re.search(r'(?m)^>{7} ', text):
                found.append(path)
        return found

    # ---- the write scope and frozen files (December 3, 2026)

    def upstream_scope(self, node: dict) -> 'Scope | None':
        """The union of the write scopes of every node `node` depends on, directly or through other nodes: what the repair
        worker of a review or an acceptance node may change. None when one of them is not a readable list."""
        by_id = {found['id']: found for found in self.nodes}
        seen: set[str] = set()
        queue = list(node['deps'])
        union = Scope([])
        while queue:
            dep = queue.pop()
            if dep in seen or dep not in by_id:
                continue
            seen.add(dep)
            if scope_of(by_id[dep]) is None:
                return None
            queue += by_id[dep]['deps']
        for found in self.nodes:   # in the plan's order, so that the scope reads the same every time
            if found['id'] in seen:
                union = union.union(scope_of(found))
        return union

    def refresh_unfreezes(self) -> None:
        """Applies the lines of <run>/unfreeze.jsonl that the engine has not read yet (written by `pangoloop requests answer` and
        `rule` with --unfreeze): those files are no longer frozen."""
        items = scopecheck.read_unfreezes(self.out)
        with self.state_lock:
            if len(items) <= self.unfrozen_applied:
                return
            for item in items[self.unfrozen_applied:]:
                self.frozen.pop(scopecheck.normalize(item['path']), None)
            self.unfrozen_applied = len(items)
        self.save_state()

    def freeze(self, node_id: str, files: list[str]) -> None:
        with self.state_lock:
            for path in files:
                self.frozen[path] = node_id
        self.save_state()

    @staticmethod
    def listed(files: list[str], frozen: frozenset = frozenset()) -> str:
        shown = ', '.join(f'`{path}`' + (' (frozen)' if path in frozen else '') for path in files[:MAX_FILES_LISTED])
        return shown + (f' and {len(files) - MAX_FILES_LISTED} more' if len(files) > MAX_FILES_LISTED else '')

    def scope_paragraph(self, scope: Scope, who: str) -> str:
        """The few lines a worker reads about the check of its write scope; names the frozen files when there are any."""
        if who == 'reviewer' or not scope:
            lead = ('The engine checks the folder after you: you change no file here, and a file you change is sent back '
                    'to you once to put back, and then the node fails.')
        else:
            lead = (f'The engine checks your write scope when you finish: you may change {scope.text()} and nothing else. '
                    'A file outside it is sent back to you once to put back; if it is still changed, the node fails.')
        self.refresh_unfreezes()
        with self.state_lock:
            frozen = sorted(self.frozen)
        if frozen:
            lead += f' Frozen files, which no worker may change whatever its scope says: {self.listed(frozen)}.'
        return '\n' + lead + '\n'

    def note_scope_check(self, node_id: str, entry: dict) -> None:
        base = self.base_node(node_id)
        with self.state_lock:
            self.scope_checks.append(dict(entry, node=base))
            self.node_progress(base).setdefault('scope_checks', []).append(dict(entry))
        self.save_state()

    def files_outside(self, folder: str, before: str, scope: Scope, extra) -> dict[str, str]:
        """The files changed since the tree `before` that the scope does not allow (and every frozen file that changed),
        {path: added|changed|deleted}."""
        after = scopecheck.snapshot(folder, f'{self.out}/scope', resume.exclusion(folder, self.out))
        changed = scopecheck.changed_files(folder, before, after)
        self.refresh_unfreezes()
        with self.state_lock:
            frozen = set(self.frozen)
        return {path: how for path, how in sorted(changed.items())
                if path in frozen or not (scope.allows(path) or path in extra)}

    def scope_reason(self, files) -> str:
        with self.state_lock:
            frozen = set(self.frozen)
        return self.listed(list(files), frozenset(frozen))

    def checked_ask(self, node: dict, category: str, scope: 'Scope | None', who: str, cwd: str | None = None,
                    extra: tuple = (), text: str | None = None, **prompt_kwargs) -> dict:
        """`ask` for one worker of `node` (its prompt is `self.prompt(node, **prompt_kwargs)`), with the check of its change.

        With node worktrees and a readable scope (`scope` is None for one that is not: then this is exactly `ask`) the folder is
        recorded before the worker starts and again when it ends. A changed file that the scope does not allow, or a frozen
        one, is a violation: the worker is called ONCE more, in the same folder, with the list and the order to put each back;
        if the check still finds one, the engine puts the files back itself and the node fails (ScopeViolation). `extra` are
        files that are allowed besides the scope (the conflicting files of a rebase). With PANGOLOOP_ENFORCE_SCOPE=0 a violation
        is recorded and fails nothing. `who` is `node`, `repair` or `reviewer`."""
        prompt = text if text is not None else self.prompt(node, **prompt_kwargs)   # `text`: a prompt the node wrote itself (the acceptor's)
        if not NODE_WORKTREES or scope is None:
            return self.ask(node['id'], category, prompt, cwd=cwd)
        folder = cwd or self.repo
        try:
            before = scopecheck.snapshot(folder, f'{self.out}/scope', resume.exclusion(folder, self.out))
        except RuntimeError as error:
            print(f"{node['id']}: the write scope is not checked ({error})", flush=True)
            return self.ask(node['id'], category, prompt, cwd=cwd)
        record = self.ask(node['id'], category, prompt + (self.scope_paragraph(scope, who) if ENFORCE_SCOPE else ''), cwd=cwd)
        outside = self.files_outside(folder, before, scope, extra)
        entry = {'worker': record.get('worker'), 'who': who, 'scope': scope.text(), 'files_outside': list(outside),
                 'enforced': ENFORCE_SCOPE, 'second_call': False, 'fixed': None}
        if not outside:
            self.note_scope_check(node['id'], entry)
            return record
        if not ENFORCE_SCOPE:
            print(f"{node['id']}: warning: {record.get('worker')} changed files outside its write scope "
                  f"({self.scope_reason(outside)}); PANGOLOOP_ENFORCE_SCOPE=0, so nothing fails", flush=True)
            self.note_scope_check(node['id'], entry)
            return record
        print(f"{node['id']}: {record.get('worker')} changed files outside its write scope: {self.scope_reason(outside)}; "
              'the worker is called once more to put them back', flush=True)
        lines = [f"- `{path}`" + {'added': ' (new: delete it)', 'changed': '', 'deleted': ' (deleted: bring it back)'}[how]
                 for path, how in list(outside.items())[:MAX_FILES_LISTED]]
        if len(outside) > MAX_FILES_LISTED:
            lines.append(f'- and {len(outside) - MAX_FILES_LISTED} more')
        task = ('Your work is finished, but the coordinator found that you changed files that you may not change here '
                '(outside your write scope, or frozen by an accepted node):\n' + '\n'.join(lines)
                + f'\nPut each of them back exactly as it was before your work, and change nothing else. The folder as it was '
                f'before your work is recorded as the git tree `{before}`: for a file that existed then run '
                f'`git checkout {before} -- <path>`; a file marked new did not exist then, so delete it. Run no other git '
                'command that changes state. What you changed inside your write scope stays as it is.')
        again = dict(node, label='Put back the files outside your write scope', TASK=task,
                     DELIVERABLE='the listed files as they were before your work; in the handoff, what you did to each.',
                     SCOPE='only the listed files; nothing else.', VERIFY='each listed file is as it was before your work.')
        again['STOP WHEN'] = 'every listed file is back, or one cannot be put back (then say which and why).'
        second = self.ask(node['id'], category, self.prompt(again, **prompt_kwargs) + self.scope_paragraph(scope, who), cwd=cwd)
        entry.update(second_call=True, second_worker=second.get('worker'))
        left = self.files_outside(folder, before, scope, extra)
        entry['fixed'] = not left
        if left:
            failed = scopecheck.restore(folder, before, list(left))
            entry.update(still_outside=list(left), restored=sorted(set(left) - {item.split(':')[0] for item in failed}))
            reason = (f"write scope: {record.get('worker')} changed files it may not change and did not put them back after "
                      f"being asked: {self.scope_reason(left)}; the engine restored them")
            self.note_scope_check(node['id'], entry)
            self.fail_node(node['id'], reason)
            raise ScopeViolation(reason)
        self.note_scope_check(node['id'], entry)
        return record if record.get('ok') else second   # the first answer holds the verdict of a reviewer

    def check_script_scope(self, node: dict, copy: str, before: str | None, scope: 'Scope | None') -> bool:
        """After the steps of a script node in its copy: False (and the node fails, its files put back) when they changed a file
        outside the node's scope or a frozen file. There is no worker to call."""
        if before is None or scope is None:
            return True
        try:
            outside = self.files_outside(copy, before, scope, ())
        except RuntimeError as error:
            print(f"{node['id']}: the write scope is not checked ({error})", flush=True)
            return True
        entry = {'worker': None, 'who': 'script', 'scope': scope.text(), 'files_outside': list(outside),
                 'enforced': ENFORCE_SCOPE, 'second_call': False, 'fixed': None}
        if outside and ENFORCE_SCOPE:
            scopecheck.restore(copy, before, list(outside))
            entry['restored'] = list(outside)
        self.note_scope_check(node['id'], entry)
        if not outside:
            return True
        if not ENFORCE_SCOPE:
            print(f"{node['id']}: warning: its steps changed files outside its write scope ({self.scope_reason(outside)}); "
                  'PANGOLOOP_ENFORCE_SCOPE=0, so nothing fails', flush=True)
            return True
        self.fail_node(node['id'], f"write scope: its steps changed files it may not change: {self.scope_reason(outside)}; "
                                   'the engine restored them')
        return False

    def run_in_own_copy(self, node: dict) -> bool:
        copy = (slottrees.node_path(RUNS, self.slot, node['id']) if self.trees == 'slot' else f"{self.out}/wt/{node['id']}")
        branch = resume.node_branch(self.name, node['id'])
        fact = {'node': node['id'], 'base_moved': False, 'conflict_files': 0, 'check_failures': 0,
                'repair_sessions': 0, 'integrate_seconds': 0, 'integrated': False}
        self.copies.append(fact)
        with INTEGRATION_LOCK:
            started_from = self.git(self.repo, 'rev-parse', 'HEAD').stdout.strip()
            os.makedirs(os.path.dirname(copy), exist_ok=True)
            if self.git(self.repo, 'rev-parse', '--verify', '-q', f'refs/heads/{branch}', check=False).returncode == 0:
                # a run's name is never reused, so this branch is not this run's: it is left as it is (December 3, 2026)
                self.fail_node(node['id'], f'the branch {branch} exists already, and a run does not rename or delete a branch '
                                           'it did not make; remove or rename that branch yourself, then resume the run')
                return False
            if self.trees == 'slot':   # the node's tree of this slot, re-pointed in place to what is accepted now
                try:
                    slottrees.take_tree(self.project, copy, started_from, branch, self.hidden, exclude=self.excluded)
                except slottrees.TreeError as error:
                    raise RuntimeError(f'git worktree add -b {branch} {copy}: {error}') from None
            elif self.excluded:
                try:
                    sparse.add_tree(self.repo, copy, 'HEAD', self.excluded, branch)
                except sparse.SparseError as error:
                    raise RuntimeError(f'git worktree add -b {branch} {copy}: {error}') from None
            else:
                self.git(self.repo, 'worktree', 'add', '-q', '-b', branch, copy, 'HEAD')
        with self.state_lock:
            self.node_progress(node['id'])['worktrees'].append({'path': copy, 'branch': branch})
        self.save_state()
        # Outside the lock (2026-11-16): copying the packages touches nothing of git, and under the lock the nodes
        # of one layer would start one after another instead of together.
        began = time.time()
        if os.path.isdir(f'{self.project}/node_modules') and not (self.trees == 'slot' and os.path.exists(f'{copy}/node_modules')):
            # the packages are installed in the project folder; a tree of a slot keeps its own copy (it is ignored, so it stays)
            copy_packages(f'{self.project}/node_modules', f'{copy}/node_modules')
        fact['setup_seconds'] = round(time.time() - began, 1)
        os.makedirs(f'{self.out}/plans', exist_ok=True)
        plan_path = f"{self.out}/plans/{node['id']}.md"
        plan = self.plan_text(copy, branch, own_copy=True)
        with open(plan_path, 'w') as handle:
            handle.write(plan)
        own = next(found for found in parse_nodes(plan, roles=self.roles) if found['id'] == node['id'])
        if kind_of(node) == 'script':
            scope, before = scope_of(own), None
            if scope is not None:
                try:
                    before = scopecheck.snapshot(copy, f'{self.out}/scope', resume.exclusion(copy, self.out))
                except RuntimeError as error:
                    print(f"{node['id']}: the write scope is not checked ({error})", flush=True)
            if not self.run_script(own, cwd=copy):
                return False   # its copy stays on disk for a look; nothing of it is accepted
            if not self.check_script_scope(own, copy, before, scope):
                return False
        elif own.get('replay'):
            if not self.replay_commit(own, copy, branch, plan_path, fact):
                return False   # its copy stays on disk for a look; nothing of it is accepted
        else:
            for _ in range(1 + MAX_REPAIRS):
                if self.checked_ask(own, node['category'], scope_of(own), 'node', cwd=copy, plan_path=plan_path, repo=copy,
                                    branch=branch)['ok']:
                    break
            else:
                return False   # its copy stays on disk for a look; nothing of it is accepted
            if must_change(own) and self.empty_change(copy, started_from):
                self.fail_node(node['id'], NO_CHANGE)   # the worker said it was done, and the copy is as it began
                return False
        self.set_node_status(node['id'], 'integrating')
        with INTEGRATION_LOCK:
            began = time.time()
            try:
                fact['integrated'] = self.integrate(own, copy, branch, plan_path, started_from, fact)
            finally:
                fact['integrate_seconds'] = round(time.time() - began)
            if fact['integrated']:
                self.node_progress(node['id'])['branch_commit'] = self.git(self.repo, 'rev-parse', 'HEAD').stdout.strip()
                self.checkpoint(node['id'], f"{node['id']} integrated")
        return fact['integrated']

    def empty_change(self, copy: str, started_from: str) -> bool:
        """True when the node's copy holds no change against the commit it was made from (everything git does not
        ignore, untracked files included; a worker that committed anyway is looked at too)."""
        self.git(copy, 'add', '-A')
        return self.git(copy, 'diff', '--cached', '--quiet', started_from, check=False).returncode == 0

    def fail_node(self, node_id: str, reason: str) -> None:
        """Records why a node failed: in the state (the page and a resume read it) and, at the end, in result.json."""
        with self.state_lock:
            self.node_progress(node_id)['reason'] = reason
        print(f'{node_id}: failed: {reason}', flush=True)
        self.save_state()

    def integrate(self, node: dict, copy: str, branch: str, plan_path: str, started_from: str, fact: dict) -> bool:
        """Commit, rebase onto the accepted work, check, move the accepted work forward. Under INTEGRATION_LOCK."""
        self.commit_all(copy, node['id'])
        target = self.git(self.repo, 'rev-parse', 'HEAD').stdout.strip()
        fact['base_moved'] = target != started_from
        self.git(copy, 'rebase', target, check=False)
        while True:
            extra: tuple = ()
            if self.rebase_stopped(copy):
                files = self.files_with_markers(copy)
                if not files:
                    # every conflict is resolved in the files: the script, not the worker, continues the rebase
                    self.git(copy, 'add', '-A')
                    self.git(copy, 'rebase', '--continue', check=False)
                    if self.rebase_stopped(copy) and not self.files_with_markers(copy):
                        self.git(copy, 'rebase', '--abort', check=False)
                        print(f"{node['id']}: the rebase could not be continued", flush=True)
                        return False
                    continue
                fact['conflict_files'] = max(fact['conflict_files'], len(files))
                extra = tuple(files)
                task = conflict_task(files)
                deliverable = 'the files without conflict markers; in the handoff, each conflict and how you resolved it.'
            else:
                if self.git(copy, 'merge-base', '--is-ancestor', target, 'HEAD', check=False).returncode != 0:
                    print(f"{node['id']}: its work is not on top of the accepted work after the rebase", flush=True)
                    return False
                self.commit_all(copy, f"{node['id']}: after the rebase")
                failure = self.integration_check(copy, node['id']) if fact['base_moved'] else None
                if failure is None:
                    break
                fact['check_failures'] += 1
                task = ('Your node is finished, and the coordinator has rebased your work onto the work other nodes '
                        'had accepted meanwhile. There was no conflict in the text, but together the two do not pass '
                        f'the check `{INTEGRATION_CHECK}`. The end of its output:\n\n{failure}\n\nFind what in your '
                        'work and the accepted work does not fit together and repair it in your files; the accepted '
                        'work of the other nodes is not yours to change. Do not run any git command that changes '
                        'state. Then run that check and the VERIFY of your node again.')
                deliverable = 'the repair; in the handoff, what did not fit together and what you changed.'
            if fact['repair_sessions'] > MAX_REPAIRS:
                self.git(copy, 'rebase', '--abort', check=False)
                print(f"{node['id']}: not integrated after {fact['repair_sessions']} repair sessions", flush=True)
                return False
            fact['repair_sessions'] += 1
            try:
                self.fit_session(node, copy, branch, plan_path, task, deliverable, fact['repair_sessions'], scope_of(node), extra)
            except ScopeViolation:
                self.git(copy, 'rebase', '--abort', check=False)
                raise
        frozen_now = []
        if (node.get('freeze') or '').lower() == 'yes':   # the files this node adds or changes, once it is accepted
            listing = self.git(copy, 'diff', '--name-only', '-z', '--no-renames', '--diff-filter=ACMRT', target, 'HEAD').stdout
            frozen_now = [path for path in listing.split('\0') if path]
        self.git(self.repo, 'merge', '-q', '--ff-only', branch)
        if frozen_now:
            self.freeze(node['id'], frozen_now)
        if self.trees == 'slot':   # the tree stays where it is, with its build: it is detached when the run ends verified
            return True
        error = resume.remove_worktree(self.repo, copy)
        if error:
            self.leftover_worktree(node['id'], copy, branch, error)
        return True

    def fit_session(self, node: dict, copy: str, branch: str, plan_path: str, task: str, deliverable: str, number: int,
                    scope: 'Scope | None', extra: tuple) -> dict:
        """One worker session of `<node>-rebase<number>` in the node's copy, with the check of its change: the repair that fits
        a node's work to other work, for a stopped rebase, for a check that failed after one, and for a replayed commit."""
        repair = dict(node, id=f"{node['id']}-rebase{number}", label='Fit your work onto the accepted work')
        repair.update({'TASK': task, 'DELIVERABLE': deliverable,
                       'SCOPE': 'only what the fit needs: the conflicting regions, and your own files.',
                       'STOP WHEN': 'the check and the VERIFY commands pass, or the two cannot be fitted without '
                                    'breaking a rule (then report which and why).'})
        return self.checked_ask(repair, node['category'], scope, 'repair', cwd=copy, extra=extra,
                                plan_path=plan_path, repo=copy, branch=branch)

    def replay_conflicts(self, node: dict, copy: str, branch: str, plan_path: str, commit: str, files: list[str],
                         fact: dict) -> bool:
        """A node with `replay: <commit>` whose commit did not apply cleanly: the worker (the node's role) gets the files with
        markers and the conflict task of a stopped rebase (`conflict_task`), up to MAX_REPAIRS + 1 sessions, until no file
        carries a marker. Its write scope for the engine's check is the files of the replayed commit and the conflicting files.
        False (the node fails) when a marker is left."""
        scope = Scope(self.git(copy, 'diff-tree', '--no-commit-id', '--name-only', '-r', '-z', '--no-renames', '--root', commit)
                      .stdout.split('\0')[:-1])
        extra = tuple(files)
        for _ in range(1 + MAX_REPAIRS):
            fact['repair_sessions'] += 1
            self.fit_session(node, copy, branch, plan_path, conflict_task(files, commit),
                             'the files without conflict markers; in the handoff, each conflict and how you resolved it.',
                             fact['repair_sessions'], scope, extra)
            files = self.files_with_markers(copy)
            if not files:
                return True
        self.fail_node(node['id'], f"the replay of {commit[:10]} left conflict markers in {', '.join(files)} after "
                                   f"{fact['repair_sessions']} sessions")
        return False

    def replay_commit(self, node: dict, copy: str, branch: str, plan_path: str, fact: dict) -> bool:
        """The start of a node with `replay: <commit>`: the commit's change is applied to the node's copy without committing. Clean: that is the node's work, accepted with no worker (its record says `replayed`
        and has no session). A conflict goes to `replay_conflicts`. False when the node fails."""
        wanted = node['replay']
        found = self.git(self.project, 'rev-parse', '--verify', '-q', f'{wanted}^{{commit}}', check=False).stdout.strip()
        if not found:
            self.fail_node(node['id'], f'replay {wanted!r} does not name a commit of the repository')
            return False
        fact.update(replayed=found, sessions=0, conflict_paths=[])
        with self.state_lock:
            self.node_progress(node['id'])['replayed'] = {'commit': found, 'sessions': 0}
        if len(self.git(copy, 'rev-list', '--parents', '-n', '1', found).stdout.split()) > 2:
            self.fail_node(node['id'], f'replay {found[:10]} is a merge commit; name a commit with one parent')
            return False
        done = self.git(copy, 'cherry-pick', '-n', found, check=False)
        unmerged = [path for path in self.git(copy, 'diff', '--name-only', '--diff-filter=U').stdout.splitlines() if path]
        if done.returncode and not unmerged:
            self.fail_node(node['id'], f'the commit {found[:10]} could not be applied: {(done.stderr or done.stdout).strip()[-300:]}')
            return False
        if unmerged:
            files = list(dict.fromkeys(unmerged + self.files_with_markers(copy)))
            fact['conflict_files'] = len(files)
            fact['conflict_paths'] = files
            print(f"{node['id']}: replaying {found[:10]} stopped on conflicts in {', '.join(files)}", flush=True)
            if not self.replay_conflicts(node, copy, branch, plan_path, found, files, fact):
                return False
            fact['sessions'] = fact['repair_sessions']
            with self.state_lock:
                self.node_progress(node['id'])['replayed']['sessions'] = fact['repair_sessions']
        else:
            print(f"{node['id']}: replayed {found[:10]} cleanly; no worker", flush=True)
        self.save_state()
        return True

    def leftover_worktree(self, node_id: str, path: str, branch: str, error: str) -> None:
        """A node's worktree that git would not remove after tries: said in the run's log and kept in the state (`status` shows it,
        `cleanup --workspace` removes it), not ignored. The node itself is accepted: its work is on the branch already."""
        print(f"{node_id}: the worktree {path} could not be removed ({error}); it stays registered with branch {branch} checked out "
              'until `pangoloop cleanup <run> --workspace`', flush=True)
        with self.state_lock:
            self.leftovers.append({'node': node_id, 'path': path, 'branch': branch, 'error': error, 'at': stamp()})
        self.save_state()

    def integration_check(self, copy: str, node_id: str | None = None) -> str | None:
        """Runs SG_INTEGRATION_CHECK in the node's copy. None when it passes or none is set, else the output's end."""
        if not INTEGRATION_CHECK:
            return None
        self.check_time_limit(node_id)
        process = start_process(INTEGRATION_CHECK, shell=True, cwd=copy, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, start_new_session=True, env=self.child_env(cwd=copy))
        key = self.child_started(process.pid, 'integration check', INTEGRATION_CHECK)
        began = time.time()
        try:
            try:
                stdout, stderr = process.communicate(timeout=INTEGRATION_CHECK_SECONDS)
            except subprocess.TimeoutExpired:
                kill_command(process.pid)
                stdout, stderr = process.communicate()
                self.note_spend((stdout or '') + '\n' + (stderr or ''), node_id, 'integration check', INTEGRATION_CHECK, 124,
                                round(time.time() - began))
                self.note_command(node_id, 'integration check', INTEGRATION_CHECK, began, 124, round(time.time() - began))
                return f'(no result after {INTEGRATION_CHECK_SECONDS} seconds; the command was stopped)'
        finally:
            COMMANDS.discard(process.pid)
            self.child_ended(key)
        self.note_spend((stdout or '') + '\n' + (stderr or ''), node_id, 'integration check', INTEGRATION_CHECK,
                        process.returncode, round(time.time() - began))
        self.note_command(node_id, 'integration check', INTEGRATION_CHECK, began, process.returncode, round(time.time() - began))
        if process.returncode == 0:
            return None
        return ((stdout or '') + (stderr or ''))[-3000:]

    # ---- a human in the run (SG_HUMAN=1) ----

    def base_node(self, node_id: str) -> str:
        """The plan node a worker's name belongs to: `a-rebase1` and `review-fix2` belong to `a` and `review`."""
        known = {node['id'] for node in self.nodes}
        if node_id not in known:
            sub = re.match(r'^(.*)-(?:fix|rebase)\d+$', node_id)
            if sub and sub.group(1) in known:
                return sub.group(1)
        return node_id

    def check_cost_limit(self, node_id: str) -> None:
        """Before each worker starts: when the run's known cost (all segments: the records are carried over by a resume) is
        over max_cost_usd, no new worker starts. The run then ends not verified with the reason `cost limit`; workers that
        are running are not stopped, and nodes that are running fail as they ask for their next worker. The time limit
        (`check_time_limit`) is checked here too."""
        self.check_time_limit(node_id)
        if self.max_cost_usd is None:
            return
        known = costs.run_cost(list(self.records), PRICES)['usd'] or 0.0
        if known > self.max_cost_usd:
            with self.state_lock:
                self.stop_reason = COST_LIMIT
            self.save_state()
            raise CostLimit(f'cost limit: the known cost ${known:.4f} is over the limit ${self.max_cost_usd:g}; '
                            f'no new worker starts (node {node_id})')

    def tally(self) -> None:
        """Called whenever a node's status changes (`StatusBoard`): the run is idle, and the time is not the run's work, while
        at least one node waits for the answer to a request and no node works (`running`, which includes a node that is being
        integrated). A moment in which any node works counts, whatever the others do."""
        try:
            values = list(getattr(self, 'status', None).values())
        except (AttributeError, RuntimeError):
            return
        idle = any(value in WAITING_STATES for value in values) and not any(value == 'running' for value in values)
        now = time.monotonic()
        with self.idle_lock:
            if idle and self.idle_since is None:
                self.idle_since = now
            elif not idle and self.idle_since is not None:
                self.waited_total += now - self.idle_since
                self.idle_since = None
            # the same for waiting for a lock or a place: the time counts as the run's work while any node works
            working = [name for name, value in getattr(self, 'status', {}).items() if value == 'running' and name not in self.blocked_nodes]
            blocked = bool(self.blocked_nodes) and not working
            if blocked and self.blocked_since is None:
                self.blocked_since = now
            elif not blocked and self.blocked_since is not None:
                self.blocked_total += now - self.blocked_since
                self.blocked_since = None

    def waited_now(self) -> float:
        """This segment's seconds so far in which nothing worked and a request waited for its answer."""
        with self.idle_lock:
            return self.waited_total + (time.monotonic() - self.idle_since if self.idle_since is not None else 0.0)

    def run_elapsed(self) -> float:
        """The run's WORKING seconds over all segments: the earlier segments' (a resume carries them over; the time between a
        stop and a resume is not counted) and this one's so far, less the seconds in which every unfinished node waited for
        the answer to a request, and those in which every working node waited for an `exclusive` lock or a place under
        `max_parallel` (`blocked_now`), and the seconds `add_waited` added. The wall time is in the segments' `seconds`; the
        waited part in their `waited_seconds`, `blocked_seconds` and `added_wait_seconds`."""
        return (self.prior_seconds + (time.monotonic() - self.segment_began) - self.waited_now() - self.measured_total
                - self.blocked_now() - self.added_waited)

    def blocked_now(self) -> float:
        """This segment's seconds so far in which no node worked and some waited for a lock or a place."""
        with self.idle_lock:
            return self.blocked_total + (time.monotonic() - self.blocked_since if self.blocked_since is not None else 0.0)

    def begin_wait(self, node_id: str) -> int:
        """A node begins to wait for an `exclusive` lock or for a place under `max_parallel`; the token goes to `end_wait`. While no other
        node works, the wait is not the run's time (`run_elapsed`), and it is already left out before it ends."""
        with self.idle_lock:
            token = max(self.open_waits, default=0) + 1
            self.open_waits[token] = (node_id, time.monotonic())
            self.blocked_nodes[node_id] = self.blocked_nodes.get(node_id, 0) + 1
        self.tally()
        return token

    def end_wait(self, token: int, field: str) -> float:
        """The wait of `token` is over: returns its seconds, adds them to the run's total of locks (`exclusive_wait_seconds`) or places
        (`place_wait_seconds`; also on the node's record)."""
        with self.idle_lock:
            node_id, began = self.open_waits.pop(token, ('', time.monotonic()))
            seconds = time.monotonic() - began
            if self.blocked_nodes.get(node_id, 0) <= 1:
                self.blocked_nodes.pop(node_id, None)
            else:
                self.blocked_nodes[node_id] -= 1
            if field == 'place_wait_seconds':
                self.place_waited += seconds
            else:
                self.lock_waited += seconds
        self.tally()
        if field == 'place_wait_seconds' and node_id and seconds >= 0.05:
            with self.state_lock:
                progress = self.node_progress(node_id)
                progress[field] = round(progress.get(field, 0) + seconds, 1)
        return seconds

    def add_waited(self, seconds: float) -> None:
        """Seconds this run spent waiting for a place of a kind it cannot measure itself (a machine-wide container slot, once the wait is
        over): they do not count toward `run_seconds`, as the waiting for an `exclusive` lock or for a place under `max_parallel` does not.
        The record shows them as `added_wait_seconds` of the segment. Thread-safe."""
        if seconds and seconds > 0:
            with self.idle_lock:
                self.added_waited += float(seconds)

    def placed(self, token: int, job, *args):
        """Runs `job(*args)` (a node's job, first argument the node) in a pool thread that has just become free: the time since the
        node was submitted (the `begin_wait` token) was waiting for a place under `max_parallel`."""
        self.end_wait(token, 'place_wait_seconds')
        return job(*args)

    def check_time_limit(self, node_id: str | None) -> None:
        """Before a worker starts and before each command of a script, acceptance or integration step: when the run's time
        is over `run_seconds`, nothing new starts. The run then ends not verified with the reason `time limit`; a worker that
        is running is not stopped (as with the cost limit)."""
        if self.run_seconds is None:
            return
        used = self.run_elapsed()
        if used >= self.run_seconds:
            with self.state_lock:
                self.stop_reason = TIME_LIMIT
            self.save_state()
            raise TimeLimit(f'time limit: the run has used {used:.1f} s of the limit {self.run_seconds:g} s; nothing new starts '
                            f'(node {node_id})')

    def ask(self, node_id: str, category: str, prompt: str, cwd: str | None = None) -> dict:
        """One worker for a node, and, with SG_HUMAN=1, as many more as the node's questions need.

        Without the switch this is exactly `worker`. With it, a worker that ends with a `NEEDS HUMAN:` line does not
        finish the node: the request waits for an answer, and a new worker of the same node gets the usual prompt plus
        every request so far with the human's answer in full. The record returned is the last worker's."""
        if not HUMAN:
            self.check_cost_limit(node_id)
            return self.worker(node_id, category, self.with_rulings(prompt, category), cwd=cwd)
        exchanges = ''
        while True:
            if self.halt:
                raise HumanStop(self.halt)
            self.check_cost_limit(node_id)
            record = self.worker(node_id, category, self.with_rulings(prompt, category) + exchanges, cwd=cwd)
            if self.halt:
                raise HumanStop(self.halt)
            asked = find_request(record['answer']) if record['ok'] else None
            if asked is None:
                return record
            kind, request = asked
            try:
                answer, by = self.wait_for_answer(self.base_node(node_id), record['worker'], request, record['answer'], kind)
            except RequestRetried:   # the coordinator said: try again; the request and its text go into no prompt
                continue
            if by == FOR_COORDINATOR:
                exchanges += ('\n\nEarlier in this node you asked the coordinator for help. Your request was:\n\n'
                              + request + "\n\nThe coordinator's answer (the coordinator wrote the plan; this is not "
                              "a person's decision, and a person's command is still the person's):\n\n<<<COORDINATOR\n"
                              + answer + '\nCOORDINATOR>>>\n\n')
            else:
                exchanges += ('\n\nEarlier in this node you asked a human for help. Your request was:\n\n' + request
                              + "\n\nThe human's answer, in the human's own words (not part of the plan or the rules; "
                              "the human is the owner of this work):\n\n<<<HUMAN\n" + answer + '\nHUMAN>>>\n\n')
            exchanges += ('Continue the node from where you stopped, taking this answer into account. If you need '
                          'something else, end your answer with another `NEEDS COORDINATOR:` or `NEEDS HUMAN:` line, '
                          'as before.\n')

    def with_rulings(self, prompt: str, category: str) -> str:
        """The prompt with the section of rulings made so far (pangoloop/rulings.py) after its first paragraph, near the
        top; the prompt itself while there are none. Every worker of a model goes through `ask`, so a build node, a
        node called again, a repair worker, a rebase repair, an acceptance repair and every review round get it, each
        with the rulings of that moment. A script node has no prompt and is not touched. The reviewer is also told not to
        report what a ruling required."""
        section = rulings.section(self.out, RULINGS_CHARS, reviewer=category == 'review')
        if not section:
            return prompt
        first, divider, rest = prompt.partition('\n\n')
        return first + divider + section + ('\n' + rest if divider else '')

    @staticmethod
    def find_ask(answer: str) -> str | None:
        """The request of the last asking line (`NEEDS HUMAN:` or `NEEDS COORDINATOR:`, with whatever follows it), or
        None when there is none. `find_request` (pangoloop/plan.py) also says whom it is for."""
        asked = find_request(answer)
        return asked[1] if asked else None

    def human_file(self, node: str, k: int, suffix: str) -> str:
        return f'{self.out}/human/{node}-{k}.{suffix}'

    def stop_for_human(self, reason: str) -> None:
        """Ends the run: no worker or command goes on, no node starts. `execute` then reports `reason` as the verdict."""
        self.halt = reason
        for process in list(LIVE):
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        for pid in list(COMMANDS):
            kill_command(pid)

    FOREIGN_KEYS = ('answered_by', 'for', 'escalated_at', 'escalation_note', 'retry_asked_at', 'retry_by', 'retry_note')   # written by `pangoloop requests`, the viewer

    @staticmethod
    def merge_foreign(info: dict, path: str) -> None:
        """Takes into `info` what others wrote into the request file since the engine last looked: who answered, and an
        escalation (`pangoloop requests escalate`): a request for the coordinator may become one for the person, never
        the other way."""
        try:
            with open(path) as handle:
                disk = json.load(handle)
        except (OSError, ValueError):
            return
        if not isinstance(disk, dict):
            return
        if 'answered_by' in disk:
            info['answered_by'] = disk['answered_by']
        if disk.get('for') == FOR_PERSON and info.get('for') != FOR_PERSON:
            for key in ('for', 'escalated_at', 'escalation_note'):
                if key in disk:
                    info[key] = disk[key]
        if 'retry_asked_at' in disk:   # `pangoloop requests retry`
            for key in ('retry_asked_at', 'retry_by', 'retry_note'):
                if key in disk:
                    info[key] = disk[key]

    def wait_for_human(self, node: str, worker: str | None, request: str, answer_tail: str) -> str:
        """A request for the person; returns the answer's text (see wait_for_answer)."""
        return self.wait_for_answer(node, worker, request, answer_tail, FOR_PERSON)[0]

    def wait_for_answer(self, node: str, worker: str | None, request: str, answer_tail: str,
                        for_: str = FOR_PERSON) -> tuple[str, str]:
        """Opens a request (human/<node>-<k>.json), waits for human/<node>-<k>.answer.txt and returns (its text, who
        answered: 'person' or 'coordinator').

        `for_` says whom the request is for. Only a request for the person calls the person (SG_HUMAN_OPEN, and the
        viewer's desktop notification). A request for the coordinator becomes one for the person when somebody runs
        `pangoloop requests escalate` (the engine notices on its next look at the file, and then calls the person as if
        the node had asked the person), or by itself after PANGOLOOP_COORDINATOR_WAIT_SECONDS.

        The node shows as `waiting for human` or `waiting for coordinator`; its slot among the MAX_PARALLEL goes to
        another node meanwhile. The wait counts neither against a worker's time limit nor against the fix rounds. An
        answer that starts with the line ABORT, or no answer within SG_HUMAN_WAIT_SECONDS (counted from the first
        asking), ends the run (HumanStop). A request the coordinator marked with `pangoloop requests retry` is closed as
        `retried` (no answer, no ruling) and the call ends with RequestRetried, which only `ask` catches."""
        with self.lock:
            k = self.human_asks.get(node, 0) + 1
            self.human_asks[node] = k
        os.makedirs(f'{self.out}/human', exist_ok=True)
        asked_at = stamp()
        path = self.human_file(node, k, 'json')
        info = {'node': node, 'worker': worker, 'worker_kind': worker_kind(worker, self.nodes), 'asked_at': asked_at,
                'request': request, 'for': for_,
                'answer_tail': (answer_tail or '')[-2000:], 'state': 'open'}
        log = {'node': node, 'k': k, 'asked_at': asked_at, 'state': 'open', 'for': for_}
        self.human_log.append(log)
        self.save_state()

        def save() -> None:
            self.merge_foreign(info, path)   # keep what others wrote meanwhile
            with open(path + '.tmp', 'w') as handle:
                json.dump(info, handle, indent=1)
            os.replace(path + '.tmp', path)   # the viewer never reads half a file
        save()

        def waiting_status() -> str:
            return 'waiting for human' if info['for'] == FOR_PERSON else 'waiting for coordinator'

        def call_person() -> None:
            print(f'{node}: waits for a human (request {k})', flush=True)
            if HUMAN_OPEN:
                self.open_page(node, request)
        if for_ == FOR_PERSON:
            call_person()
        else:
            print(f'{node}: waits for the coordinator (request {k})', flush=True)
        status = getattr(self, 'status', None)
        if status is not None:
            status[node] = waiting_status()
        held = getattr(self.holder, 'held', False)
        if held:
            self.holder.held = False
            self.slots.release()
        began = last_saved = time.time()
        try:
            while True:
                try:
                    text = open(self.human_file(node, k, 'answer.txt'), errors='replace').read()
                except OSError:
                    text = ''
                before = info['for']
                self.merge_foreign(info, path)
                if info['for'] != before:   # escalated by the command
                    log.update({'for': info['for'], 'escalated_at': info.get('escalated_at')})
                    if status is not None and status.get(node) == 'waiting for coordinator':
                        status[node] = waiting_status()
                    call_person()
                if text.strip():
                    break
                if self.halt:
                    raise HumanStop(self.halt)
                if info.get('retry_asked_at') and worker is not None:   # a node with no worker (role human) has nothing to retry
                    info.update(state='retried', retried_at=stamp())
                    log.update(state='retried', retried_at=info['retried_at'])
                    save()
                    self.save_state()
                    raise RequestRetried(f'{node}-{k}')
                if time.time() - last_saved > 15:   # a person reading `status` sees the waited seconds as of a few seconds ago
                    last_saved = time.time()
                    self.save_state()
                if info['for'] == FOR_COORDINATOR and COORDINATOR_WAIT_SECONDS > 0 and time.time() - began > COORDINATOR_WAIT_SECONDS:
                    info.update({'for': FOR_PERSON, 'escalated_at': stamp(),
                                 'escalation_note': escalation_note(COORDINATOR_WAIT_SECONDS)})
                    log.update({'for': FOR_PERSON, 'escalated_at': info['escalated_at']})
                    save()
                    if status is not None and status.get(node) == 'waiting for coordinator':
                        status[node] = waiting_status()
                    call_person()
                if time.time() - began > HUMAN_WAIT_SECONDS:
                    # The run stops, and the request STAYS OPEN in its file (`no_answer_at` says when): `requests answer` still
                    # takes an answer for a run that is not live, and the next `resume` carries it into the node's prompts.
                    # (Until December 3, 2026 the state was `no answer` and nothing could answer it.)
                    info['no_answer_at'] = stamp()
                    log['state'] = 'no answer'
                    save()
                    self.stop_for_human('no_answer_from_human')
                    raise HumanStop(self.halt)
                time.sleep(HUMAN_POLL_SECONDS)
            self.merge_foreign(info, path)
            answered_by = info.get('answered_by') or info['for']   # an answer nobody signed counts for whom it was asked
            info.update(answered_at=stamp(), state='answered', answered_by=answered_by)
            log.update(answered_at=info['answered_at'], state='answered', answered_by=answered_by)
            save()
            self.save_state()
            if text.split('\n', 1)[0].rstrip('\r') == 'ABORT':
                self.stop_for_human('stopped_by_human')
                raise HumanStop(self.halt)
            try:   # every answered request is a ruling, kept for every later prompt
                rulings.append(self.out, {'id': f'{node}-{k}', 'node': node, 'worker': worker, 'by': answered_by,
                                          'at': info['answered_at'], 'question': request, 'answer': text.rstrip('\n')})
            except OSError as error:
                print(f'{node}: cannot record the ruling of request {k}: {error}', flush=True)
            return text.rstrip('\n'), answered_by
        finally:
            if held:
                self.slots.acquire()
                self.holder.held = True
            if status is not None and status.get(node) in ('waiting for human', 'waiting for coordinator'):
                status[node] = 'running'

    def open_page(self, node: str, request: str) -> None:
        """SG_HUMAN_OPEN: shows the person the run's page. Silent when nothing listens on the viewer's port; every
        failure is ignored. Arguments only, never a shell string made from the request's text."""
        try:
            with socket.create_connection(('127.0.0.1', VIEW_PORT), timeout=1):
                pass
        except OSError:
            return
        url = f'http://127.0.0.1:{VIEW_PORT}/?run={urllib.parse.quote(self.name)}'
        try:
            tool = shutil.which('terminal-notifier')
            if tool:   # a click on its notification opens the page (osascript notifications cannot do that)
                subprocess.run([tool, '-title', f'{self.name}: {node} needs you', '-message',
                                ' '.join(request.split())[:120] + f' Answer at {url}', '-open', url],
                               timeout=10, capture_output=True, stdin=subprocess.DEVNULL)
            else:
                subprocess.run(['open', url], timeout=10, capture_output=True, stdin=subprocess.DEVNULL)
        except Exception:
            pass

    def run_human(self, node: dict) -> bool:
        """A node with the role `human` has no worker: its TASK is the request, and any answer but ABORT accepts it."""
        answer = self.wait_for_human(node['id'], None, node['TASK'], '')
        self.handoffs[node['id']] = answer
        return True

    def guarded(self, job, *args):
        """Runs a node's job holding one of the MAX_PARALLEL slots (SG_HUMAN only: a node that waits for a human gives
        its slot back, which the plain pool could not do)."""
        token = self.begin_wait(args[0]['id']) if args and isinstance(args[0], dict) and 'id' in args[0] else None
        self.slots.acquire()
        self.holder.held = True
        if token is not None:
            self.end_wait(token, 'place_wait_seconds')
        try:
            return job(*args)
        finally:
            if getattr(self.holder, 'held', False):
                self.slots.release()
            self.holder.held = False

    def worker(self, node_id: str, category: str, prompt: str, cwd: str | None = None) -> dict:
        """One one-shot Hermes session. Returns its record, with the final answer."""
        tag = self.next_tag(node_id)
        folder = f'{self.out}/workers/{tag}'
        os.makedirs(folder)
        with open(f'{folder}/prompt.txt', 'w') as handle:
            handle.write(prompt)
        model, provider = ROUTES.get(category, DEFAULT_ROUTE)
        command = RUNNER.command(session=f'sg-{self.name}-{self.born}-{tag}', model=model, provider=provider,
                                 prompt_file=f'{folder}/prompt.txt',
                                 toolsets=CATEGORY_TOOLSETS.get(category, TOOLSETS), max_turns=MAX_TURNS,
                                 extra_dirs=[self.out],   # the run folder holds the plan, the scratch folders and the copies
                                 **({'category': category} if getattr(RUNNER, 'profiles', None) else {}))   # `[runner.hermes] profiles`: the profile of the category
        self.holder.env = dict(RUNNER.env(f'sg-{self.name}-{self.born}-{tag}', model, provider) or {}, PANGOLOOP_WORKER=tag,
                               **(getattr(self.holder, 'worker_env', None) or {}))   # what the node adds for this worker (the acceptor's log)
        scratch = getattr(self.holder, 'scratch', None) if NODE_SCRATCH else None
        if scratch:   # temporary files of the worker and of its tools go into the node's scratch folder, not /tmp
            self.holder.env = dict(self.holder.env or {}, TMPDIR=scratch)
        started = time.time()
        waits = 0
        removed_boxes = None   # containers a Hermes session left (pangoloop/containers.py); None: nothing looked for
        project_wait = 0.0   # seconds waited for a place among limits.max_workers_project: not part of `seconds`
        first_wait = None
        while True:
            held, waited = self.take_session()
            project_wait += waited
            if first_wait is None:
                first_wait = waited
                started = time.time()   # the session starts now; what was waited for is recorded apart
            try:
                result = self.launch(command, folder, cwd)
            finally:
                slots.release(held)
                removed_boxes = self.remove_worker_containers(category, folder, cwd or self.repo, removed_boxes)
            refused = RUNNER.retry_after_refusal(self.stderr_text(folder), result.exit_code, result.text)
            if not refused or waits >= RUNNER.refusal_max_waits:
                break
            waits += 1
            time.sleep(RUNNER.refusal_wait_seconds)
        code, answer, ran_on = result.exit_code, result.text, result.reported_model
        with open(f'{folder}/answer.md', 'w') as handle:
            handle.write(answer)
        record = {'worker': tag, 'node': node_id, 'category': category, 'model': model, 'reported_model': ran_on,
                  'started': round(started), 'seconds': round(time.time() - started - (project_wait - first_wait)), 'exit': code,
                  'limit_waits': waits, 'runner': RUNNER.name, 'provider': provider,
                  'worker_kind': worker_kind(tag, self.nodes),
                  'ok': code == 0 and bool(answer.strip()) and not refused, 'answer': answer}
        if removed_boxes is not None:
            record['containers_removed'] = removed_boxes
        if MAX_WORKERS_PROJECT is not None:
            record['project_wait_seconds'] = round(project_wait, 1)
        if result.stopped_by == 'node_limit':
            record['stopped_by'] = 'node_limit'
            said = node_limit_sentence(node_id)
            with self.state_lock:
                progress = self.node_progress(node_id)
                progress['reason'], progress['node_limit_reason'] = said, said
            print(f'{node_id}: {said}', flush=True)
        if record['ok'] and ignored_request(answer) is not None:
            # a closing `NEEDS ...: none` line is not a request (the node was not blocked): seen, ignored, recorded
            record['ignored_ask'] = ignored_request(answer)[:200]
        if result.usage:
            record['usage'] = result.usage
        record['cost_usd'], source = costs.worker_cost(record, PRICES)   # None when the model has no price (and no cost was reported)
        if source:
            record['cost_source'] = source
        if result.notes:
            record['notes'] = list(result.notes)
        self.records.append({key: value for key, value in record.items() if key != 'answer'})
        self.save_state()
        print(f"{tag:<28}{model:<16}exit={code:<4}{record['seconds']:>6}s" + (f'  waited {waits}x for a slot' if waits else ''),
              flush=True)
        return record

    def remove_worker_containers(self, category: str, folder: str, cwd: str, before: int | None) -> int | None:
        """After a Hermes session ended, however it ended: the containers it left (`hermes-agent=1`) are removed, those of its session id, or else those
        mounted on its working folder. Done only for a project with `[container]` or `[runner.hermes] profiles`; nothing is said when there is no runtime.
        Returns the running count of removed containers (None while nothing was looked for)."""
        if not hasattr(RUNNER, 'profile_for') or not (CONFIG.container or getattr(RUNNER, 'profiles', None)):
            return before
        try:
            count = containers.remove_worker_boxes(CONFIG, RUNNER.profile_for(category), containers.session_id_of(f'{folder}/events.jsonl'), cwd)
        except Exception as error:   # noqa: BLE001 (a fault of the look never changes a worker's result)
            print(f'containers: a worker\'s containers could not be looked at: {type(error).__name__}: {error}', flush=True)
            return before
        return (before or 0) + count

    def give_up_if_stopping(self) -> None:
        """Called on every pass of a wait for a shared lock: the wait ends when the run is being stopped."""
        if STOPPING or self.halt:
            raise RuntimeError('the run is being stopped: nothing new is started')

    def take_session(self) -> tuple[list, float]:
        """With limits.max_workers_project: waits for one of the project's session places (`worker-<i>` in the runs folder's
        `.slots`, shared by every run of that folder) and returns ([the lock], seconds waited). Without the limit ([], 0.0)."""
        if MAX_WORKERS_PROJECT is None:
            return [], 0.0
        handle, waited, _ = slots.acquire(RUNS, [f'worker-{i}' for i in range(MAX_WORKERS_PROJECT)], self.give_up_if_stopping)
        return [handle], waited

    @staticmethod
    def stderr_text(folder: str) -> str:
        try:
            with open(f'{folder}/stderr.log', errors='replace') as handle:
                return handle.read()[-4000:]
        except OSError:
            return ''

    def launch(self, command: list[str], folder: str, cwd: str | None = None):
        """Starts the session once and waits for it. Returns the runner's RunResult (exit code, final answer, reported
        model, usage and notes)."""
        command = self.isolate_session(command, folder, cwd)
        timed_out = False
        with open(f'{folder}/events.jsonl', 'w') as events, open(f'{folder}/stderr.log', 'w') as errors:
            with START_LOCK:
                wait_for_start_gap()
                process = self.spawn(command, events, errors, cwd)
                LAST_START[0] = CLOCK()
                key = self.child_started(process.pid, 'worker', os.path.basename(folder))
            try:
                code = process.wait(timeout=NODE_LIMIT_SECONDS)
            except subprocess.TimeoutExpired:
                end_session(process)   # never raises: a group that is gone, or a zombie's group (macOS), is the answer "gone"
                code = 124
                timed_out = True
            finally:
                LIVE.discard(process)
                self.child_ended(key)
        result = RUNNER.read_events(f'{folder}/events.jsonl', code)
        if timed_out:   # the 124 of this timeout, not any 124 of a check command
            result.stopped_by = 'node_limit'
        return result

    def isolate_session(self, command: list[str], folder: str, cwd: str | None = None) -> list[str]:
        """The command of one worker session under the isolation policy of `[isolation]` (pangoloop/isolation.py), through the runner's own
        `isolate`: the same function the canary starts its session with. What the policy adds to the environment goes into this worker's
        additions (`self.holder.env`). `mode = "off"`, and a runner that cannot confine a session (Hermes), change nothing."""
        settings = CONFIG.isolation
        if settings['mode'] == 'off' or not getattr(RUNNER, 'confines', False):
            return command
        where = cwd or self.repo
        policy = isolation.for_session(settings, isolation.store_of(CONFIG, self.project), where, scratch=getattr(self.holder, 'scratch', None),
                                       profile_dir=folder, name=os.path.basename(folder.rstrip('/')) or 'session')
        added = dict(getattr(self.holder, 'env', None) or {})
        before = self.child_env(added, where)
        command, after = isolation.apply(RUNNER, command, before, where, policy)
        self.holder.env = dict(added, **{key: value for key, value in after.items() if before.get(key) != value})
        return command

    def spawn(self, command: list[str], events, errors, cwd: str | None = None) -> subprocess.Popen:
        added = getattr(self.holder, 'env', None)   # the runner's environment additions for this worker's thread
        return start_process(command, live=True, cwd=cwd or self.repo, stdout=events, stderr=errors,
                             start_new_session=True, env=self.child_env(added, cwd or self.repo),
                             stdin=subprocess.DEVNULL if RUNNER.stdin_closed else None)

    def run_plain(self, node: dict) -> bool:
        for _ in range(1 + MAX_REPAIRS):
            if self.checked_ask(node, node['category'], scope_of(node), 'node')['ok']:
                return True
        return False

    def note_spend(self, output: str, node_id: str | None, kind: str, command: str, code: int, seconds: int) -> None:
        """Money a command reported itself (`PANGOLOOP-SPEND: <usd> [label]`, scanned in the whole output, also of a command
        that timed out): kept as a record with the model `script`, `cost_usd` and `cost_source` `reported`, so that the
        run's cost and the check before each worker count it. A bad line is ignored and kept as a warning in the record."""
        spend = costs.parse_spend(output)
        if spend['usd'] is None and not spend['warnings']:
            return
        for warning in spend['warnings'][:costs.MAX_STORED]:
            print(f"{node_id or '-'}: {kind} `{command[:44]}`: PANGOLOOP-SPEND {warning}", flush=True)
        record = {'worker': f"spend-{node_id or 'run'}-{len(self.records) + 1}", 'node': node_id, 'category': 'script',
                  'model': 'script', 'reported_model': None, 'started': round(time.time()) - seconds, 'seconds': seconds,
                  'exit': code, 'limit_waits': 0, 'ok': code == 0, 'command_kind': kind, 'command': command[:200]}
        if spend['usd'] is not None:
            record.update(cost_usd=spend['usd'], cost_source='reported', spend_lines=spend['lines'][:costs.MAX_STORED])
            if len(spend['lines']) > costs.MAX_STORED:
                record['lines_dropped'] = len(spend['lines']) - costs.MAX_STORED
        if spend['warnings']:
            record['warnings'] = spend['warnings'][:costs.MAX_STORED]
            if len(spend['warnings']) > costs.MAX_STORED:
                record['warnings_dropped'] = len(spend['warnings']) - costs.MAX_STORED
        self.records.append(record)
        self.save_state()

    def shell(self, command: str, cwd: str, kind: str = 'command', node_id: str | None = None, timeout: float | None = None) -> tuple[int, str, int]:
        """One shell command in `cwd`, with the limit SG_ACCEPTANCE_SECONDS and its output (stdout and stderr together)
        captured. Returns (exit code, output, seconds). A command past the limit is stopped with everything under it and
        exits 124. Used by the acceptance node and by the `run` step of a script node. Before it starts, the run's time limit is
        checked (TimeLimit). The start time stays in `self.holder.command_started` for the caller that keeps a record of it."""
        self.check_time_limit(node_id)
        self.holder.container_record = None
        began = time.time()
        self.holder.command_started = round(began)
        inside = containers.kind_of(CONFIG, command)
        if inside:
            return self.shell_in_container(inside, command, cwd, kind, node_id, timeout)
        process = start_process(command, shell=True, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, start_new_session=True, env=self.child_env(cwd=cwd))   # a group of its own: the leader of it is the shell;
        key = self.child_started(process.pid, kind, command)
        try:
            output, _ = process.communicate(timeout=timeout or ACCEPTANCE_SECONDS)
            code = process.returncode
        except subprocess.TimeoutExpired:
            kill_command(process.pid)   # the whole tree and group: a test runner has children
            output, _ = process.communicate()
            code = 124
            output = (output or '') + f'\n(no result after {ACCEPTANCE_SECONDS} seconds; the command was stopped)'
        finally:
            COMMANDS.discard(process.pid)
            self.child_ended(key)
        seconds = round(time.time() - began)
        if MEASURE_COMMAND in command:   # the seconds of a measured requirement's command do not count toward `run_seconds`
            with self.idle_lock:
                self.measured_total += seconds
        self.note_spend(output or '', node_id, kind, command, code, seconds)   # the whole output, not the stored tail
        if kind != 'acceptance command':   # an acceptance node keeps its commands in its rounds (`acceptance`)
            self.note_command(node_id, kind, command, began, code, seconds)
        return code, output or '', seconds

    def shell_in_container(self, inside: str, command: str, cwd: str, kind: str, node_id: str | None, timeout: float | None) -> tuple[int, str, int]:
        """`shell` for a command that `[container]` puts in a container (pangoloop/containers.py): the same results, the same records. The seconds it
        waited for a machine-wide slot are neither the command's time nor part of the run's time limit (`add_waited`)."""
        done = containers.maybe_run(CONFIG, inside, command, cwd, self.child_env(cwd=cwd), timeout or ACCEPTANCE_SECONDS, self.name,
                                    give_up=lambda: STOPPING)
        code, output, seconds, record = done
        began = time.time() - seconds
        self.holder.command_started = round(began)
        self.holder.container_record = record
        self.add_waited(record['waited_seconds'])   # the report shows it as waited time (`added_wait_seconds`), out of `run_seconds`
        with self.state_lock:
            self.container_records.append(dict(record, node=self.base_node(node_id) if node_id else None, kind=kind))
        print(f"{node_id or '-'}: {kind} `{command[:44]}` in a container ({record['image']}): exit {code}, {record['wall_seconds']:g} s, "
              f"waited {record['waited_seconds']:g} s, peak memory {record['peak_memory'] or 'unknown'}", flush=True)
        if MEASURE_COMMAND in command:
            with self.idle_lock:
                self.measured_total += seconds
        self.note_spend(output, node_id, kind, command, code, seconds)
        if kind != 'acceptance command':
            self.note_command(node_id, kind, command, began, code, seconds)
        else:
            self.save_state()
        return code, output, seconds

    def note_command(self, node_id: str | None, kind: str, command: str, began: float, code: int, seconds: float) -> None:
        """One entry of `commands` in state.json: what ran, when it started, how long it took and how it ended."""
        with self.state_lock:
            self.command_log.append({'node': self.base_node(node_id) if node_id else None, 'kind': kind, 'what': command[:300],
                                     'started': round(began), 'seconds': seconds, 'exit': code})
        self.save_state()

    @contextlib.contextmanager
    def exclusive_lock(self, node: dict):
        """Holds the lock `x-<name>` of each name of the node's `exclusive` field (taken in sorted order, in the runs folder's
        `.slots`, shared by every run of that folder) while the body runs. The seconds waited are added to the node's
        `exclusive_wait_seconds` in state.json; they lie outside the commands' time limits, which start with the command."""
        names = exclusive_names(node.get('exclusive') or '')
        if not names:
            yield
            return
        token = self.begin_wait(node['id'])
        try:
            held, waited = slots.acquire_all(RUNS, [f'x-{name}' for name in names], self.give_up_if_stopping)
        finally:
            self.end_wait(token, 'exclusive_wait_seconds')
        with self.state_lock:
            progress = self.node_progress(node['id'])
            progress['exclusive_wait_seconds'] = round(progress.get('exclusive_wait_seconds', 0) + waited, 1)
        self.save_state()
        try:
            yield
        finally:
            slots.release(held)

    def run_script(self, node: dict, cwd: str | None = None) -> bool:
        """A script node (see `perform_script`), under the locks of its `exclusive` names."""
        with self.exclusive_lock(node):
            return self.perform_script(node, cwd)

    def perform_script(self, node: dict, cwd: str | None = None) -> bool:
        """A node with `role: script`: no model. The steps of its STEPS field are performed in order in `cwd` (the node's
        own copy, or the repository folder when the node runs there); the first step that is refused or fails fails the
        node, and the later steps do not run. It is recorded like a worker (folder workers/<nn>-<node>, a row in
        result.json with the model `script`), so that the page shows it, and its handoff lists every step with what it
        did (kept as workers/<nn>-<node>/answer.md and in `handoffs`)."""
        cwd = cwd or self.repo
        tag = self.next_tag(node['id'])
        folder = f'{self.out}/workers/{tag}'
        os.makedirs(folder)
        with open(f'{folder}/prompt.txt', 'w') as handle:
            handle.write(f"STEPS: {node['STEPS']}\n")
            if node.get('steps_file'):
                handle.write(f"steps_file: {node['steps_file']}\n")
                if node.get('steps_file_format'):
                    handle.write(f"steps_file_format: {node['steps_file_format']}\n")
        started = time.time()
        events = open(f'{folder}/events.jsonl', 'w')

        def event(**fields: object) -> None:
            # the viewer finds an event's type in the first bytes of its line: `type` goes first
            kind = fields.pop('type')
            events.write(json.dumps({'type': kind, 'timestamp': int(time.time() * 1000), **fields}) + '\n')
            events.flush()
        event(type='system', subtype='init', model='script')
        lines: list[str] = []
        failure: str | None = None
        completed = 0
        step_list = list(node['steps'])   # the field's steps first, then the file's
        try:
            if node.get('steps_file'):
                step_list += steps.load_steps_file(cwd, node['steps_file'], node.get('steps_file_format', ''))
            # What is wrong without looking at the files is found first, so that a refused step changes nothing.
            for step in step_list:
                for raw in step.get('paths', []) + [step[key] for key in ('src', 'dst') if key in step]:
                    steps.normalize(raw)
        except steps.StepRefused as refusal:
            failure = f'refused before any step ran: {refusal}'
        if failure is None and any(step['word'] == 'move' for step in step_list):
            # A list with a move is also tried on a copy of the file tree in memory (steps.simulate): a plan with 300
            # moves starts clean or does not start. (Lists without a move keep the old checking: each delete is
            # checked at its own step.)
            wrong = [item for item in steps.simulate(cwd, step_list, stop_at_first=False) if item['status'] == 'refused']
            if wrong:
                failure = (f"refused before any step ran: {len(wrong)} step{'' if len(wrong) == 1 else 's'} would be refused:"
                           + ''.join(f"\n  step {item['number']} ({item['text']}): {item['note']}" for item in wrong[:10])
                           + (f'\n  ... and {len(wrong) - 10} more' if len(wrong) > 10 else ''))
        for number, step in enumerate(step_list if failure is None else [], 1):
            event(type='tool_use', name=step['word'], input={'command': step['text']})
            problem = None
            reported = False
            try:
                if step['word'] == 'run':
                    code, output, seconds = self.shell(step['command'], cwd, 'script step', node['id'])
                    print(f"{node['id'] + ' ' + step['command'][:44]:<60}exit={code:<4}{seconds:>6}s", flush=True)
                    summary = f'exit {code}, {seconds}s'
                    event(type='tool_result', name='run', output=output[-2000:], is_error=code != 0)
                    reported = True
                    if code != 0:
                        problem = f'exit {code}, {seconds}s; the end of its output:\n{_indent(output[-1500:] or "(no output)")}'
                elif step['word'] == 'move':
                    summary = steps.describe_move(steps.move_step(cwd, step['src'], step['dst']))
                    event(type='tool_result', name='move', output=summary, is_error=False)
                else:
                    done = steps.delete_step(cwd, step['paths'], optional=step['word'] == 'delete?')
                    parts = [f"{path} ({count} file{'' if count == 1 else 's'})" for path, count in done['deleted']]
                    parts += [f'{path}: nothing matched, skipped' for path in done['skipped']]
                    summary = ('deleted ' if done['deleted'] else 'deleted nothing; ') + ', '.join(parts)
                    event(type='tool_result', name=step['word'], output=summary, is_error=False)
            except steps.StepRefused as refusal:
                problem = f"REFUSED, nothing {'moved' if step['word'] == 'move' else 'deleted'} by this step: {refusal}"
            except CostLimit as stop:   # the run's time limit: no new command starts, and the node fails with that reason
                problem = f'{stop.reason}: {stop}'
                self.fail_node(node['id'], stop.reason)
            except Exception as error:   # a broken step fails its node, not the run's bookkeeping
                problem = f'ERROR: {error!r}'
            if problem is not None:
                failure = problem
                if not reported:
                    event(type='tool_result', name=step['word'], output=problem, is_error=True)
                lines.append(f"{number}. {step['text']}\n    -> FAILED: {problem}")
                break
            completed = number
            lines.append(f"{number}. {step['text']}\n    -> {summary}")
        total = len(step_list)
        head = f"Script node `{node['id']}`: {total} step{'' if total == 1 else 's'}, "
        if failure is None:
            head += 'all done.'
        elif lines:
            head += f'{completed} done, step {completed + 1} failed' + (f', {total - completed - 1} not run.' if total - completed - 1 else '.')
        else:
            head += f'none run: {failure}'
        handoff = head + ('\n' + '\n'.join(lines) if lines else '') + '\n'
        ok = failure is None
        event(type='result', text=handoff, exit_code=0 if ok else 1)
        events.close()
        with open(f'{folder}/answer.md', 'w') as handle:
            handle.write(handoff)
        self.handoffs[node['id']] = handoff
        seconds = round(time.time() - started)
        self.records.append({'worker': tag, 'node': node['id'], 'category': 'script', 'model': 'script',
                             'reported_model': None, 'started': round(started), 'seconds': seconds,
                             'exit': 0 if ok else 1, 'limit_waits': 0, 'ok': ok})
        self.save_state()
        print(f"{tag:<28}{'script':<16}exit={0 if ok else 1:<4}{seconds:>6}s", flush=True)
        if not ok:
            print(f"{node['id']}: script failed: {failure.splitlines()[0]}", flush=True)
        return ok

    def note_tree(self, node_id: str) -> None:
        """Keeps the fingerprint of the working tree as it stands now, accepted with the node (a node that names it in `skip_if_same_tree`
        is compared with it). Taken while no other node changes the folder."""
        with INTEGRATION_LOCK:
            tree = resume.tree_fingerprint(self.repo, self.out)
        with self.state_lock:
            self.node_progress(node_id)['tree'] = tree

    def skip_for_same_tree(self, node: dict) -> bool:
        """True, with the node accepted and its record written, when the working tree is the one the node `skip_if_same_tree` names was
        accepted with. A different tree, or none recorded, is False: the node runs as any other."""
        named = node['skip_if_same_tree'].strip()
        before = self.node_progress(named).get('tree')
        if not before:
            return False
        with INTEGRATION_LOCK:
            now = resume.tree_fingerprint(self.repo, self.out)
        if now != before:
            return False
        text = f'same tree as {named}'
        with self.state_lock:
            record = self.node_progress(node['id'])
            record.update(status='accepted', commit=record.get('checkpoint') or self.tip, checkpoint=record.get('checkpoint'), changed=False,
                          reason=None, segment=len(self.segments), skipped=text, tree=now)
            if node['id'] not in self.segments[-1]['nodes_run']:
                self.segments[-1]['nodes_run'].append(node['id'])
        print(f"{node['id']}: skipped: {text}", flush=True)
        self.save_state()
        return True

    def check_retries(self) -> int:
        """`[tasks] check_retries`: how often a failing acceptance command is run again before it counts as failed (0 when unset)."""
        value = project.read_table(self.project, 'tasks').get('check_retries') if self.project else 0
        return value if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= 3 else 0

    def run_acceptance(self, node: dict) -> bool:
        """A node with the role `acceptance` is done by the script, with no model (added 2026-11-16:
        nodes check themselves cheaply, the full acceptance runs once, at the end, and a failure goes
        back to one node that may change anything).

        The commands are the backticked pieces of the node's VERIFY line, in order, each run through the shell in
        the repository folder with a limit of SG_ACCEPTANCE_SECONDS. All exit 0: accepted. Otherwise a fix worker
        gets the failing commands with the end of their output, then every command runs again; at most
        MAX_FIX_ROUNDS fix rounds. Each round is kept in result.json (`acceptance`).

        A command that starts with `~` (a backticked `~cmd`) is tolerated: it runs, its exit code and the last
        TOLERATED_LINES lines of its output are kept in the round's entry (`tolerated: true`), and it never fails the node. A
        review node that comes after this one is given those results (see `tolerated_text`)."""
        commands = re.findall(r'`([^`]+)`', node['VERIFY'])
        if not commands:
            print(f"{node['id']}: no command in backticks in its VERIFY line", flush=True)
            return False
        progress = self.node_progress(node['id'])
        while True:
            fixes = progress['fix_rounds']   # the rounds done so far, over all segments (they number the files)
            entry = {'node': node['id'], 'round': fixes, 'commands': []}
            failures = []
            whole: dict[str, str] = {}   # a failing sealed check -> the file that holds its whole output
            with self.exclusive_lock(node):   # `exclusive:` names: held while the commands run, not while a repair worker works
                for command in commands:
                    tolerated = command.lstrip().startswith('~')
                    if tolerated:
                        command = command.lstrip()[1:].strip()
                    measuring = MEASURE_COMMAND in command
                    code, output, seconds = self.shell(command, self.repo, 'acceptance command', node['id'], MEASURE_OUTER_SECONDS if measuring else None)
                    retries = []
                    # a failing command that is not tolerated and not a sealed check is run again, `[tasks] check_retries` times at most
                    while code != 0 and not tolerated and 'sealed run' not in command and not measuring and len(retries) < self.check_retries():
                        retries.append({'exit': code, 'seconds': seconds})
                        code, output, seconds = self.shell(command, self.repo, 'acceptance command', node['id'])
                    # `tail` (the last 2,000 characters of the output) is a record for the viewer; no prompt reads it
                    entry['commands'].append({'command': command, 'started': getattr(self.holder, 'command_started', None),
                                              'exit': code, 'seconds': seconds, 'tail': output[-2000:]})
                    if getattr(self.holder, 'container_record', None):
                        entry['commands'][-1]['container'] = self.holder.container_record
                    if retries:
                        entry['commands'][-1]['retries'] = retries
                    if tolerated:
                        entry['commands'][-1].update(tolerated=True, last_lines=output.strip().splitlines()[-TOLERATED_LINES:])
                    print(f"{node['id'] + ' ' + command[:44]:<60}exit={code:<4}{seconds:>6}s" + ('  (tolerated)' if tolerated else '')
                          + (f"  (passed on retry {len(retries)})" if retries and code == 0 else f"  ({len(retries)} retries)" if retries else ''), flush=True)
                    if code != 0 and not tolerated:
                        failures.append((command, code, output[-3000:]))
                        if 'sealed run' in command:
                            whole[command] = self.keep_hidden_output(node['id'], fixes, len(whole) + 1, output)
            self.acceptance.append(entry)
            with open(f"{self.out}/acceptance-{node['id']}-{fixes}.json", 'w') as handle:
                json.dump({'entry': entry, 'failures': failures}, handle, indent=1)
            progress['acceptance_rounds'] += 1
            self.save_state()
            if not failures:
                return True
            if fixes - progress['fix_base'] >= fix_limit(node, MAX_FIX_ROUNDS):
                return False
            fixes += 1
            progress['fix_rounds'] = fixes
            # a failing sealed check is not named as a command: the worker cannot run it and must not try (the engine runs it again)
            report = '\n\n'.join((f'CHECK: the hidden tests of the task, which the engine runs again after you finish\nEXIT CODE: {code}\nEND OF OUTPUT:\n{output}'
                                  f'\nWHOLE OUTPUT: {whole[command]}') if command in whole else
                                 f'COMMAND: {command}\nEXIT CODE: {code}\nEND OF OUTPUT:\n{output}'
                                 for command, code, output in failures)
            own = [command for command, code, output in failures if command not in whole]
            runnable = [item.lstrip().lstrip('~').strip() for item in commands if 'sealed run' not in item]
            if whole:
                verify = ((f'the failing commands above exit 0 when you run them again, and ' if own else '')
                          + 'the engine runs the hidden check again after you finish. What you can run yourself: the visible tests and the '
                          "project's own check commands" + (': ' + '; '.join(f'`{item}`' for item in runnable) if runnable else '') + '.')
            else:
                verify = 'the failing commands above exit 0 when you run them again.'
            fix = {'id': f"{node['id']}-fix{fixes}", 'label': 'Repair what the full acceptance found',
                   'TASK': ('All build nodes are finished and their work is gathered in the repository as one '
                            'uncommitted change. The coordinator ran the full acceptance of the whole change and it '
                            'failed. Find the cause and repair it under the rules of the task statement: you may '
                            'change any file the task statement allows, whichever node wrote it. Do not weaken, '
                            'skip or delete a test to make it pass. What failed:\n\n' + report + '\n'
                            + (HIDDEN_CHECK_NOTE if 'sealed run' in node.get('VERIFY', '') else '')
                            + ''.join(HIDDEN_OUTPUT_NOTE.format(path=path) for path in whole.values())),
                   'DELIVERABLE': 'the repair; in the handoff, the cause of each failure and what was changed for it.',
                   'SCOPE': 'only files the task statement allows; change nothing the failures do not need.',
                   'VERIFY': verify,
                   'STOP WHEN': 'those commands pass, or a failure cannot be repaired without breaking a rule of '
                                'the task statement (then report which and why).'}
            self.checked_ask(fix, node.get('fix_category') or 'deep', self.upstream_scope(node), 'repair')
            self.checkpoint(node['id'], f"{fix['id']} done")

    def keep_hidden_output(self, node_id: str, round_number: int, number: int, output: str) -> str:
        """The whole output of a failing sealed check, as a file of the run folder (`hidden-output-<node>-<round>-<n>.txt`); the path of the
        file is returned. The places of the store and of the work are replaced by labels, so that the repair worker, who reads the file,
        learns neither."""
        from pangoloop import sealed
        text = output
        try:
            store = sealed.store_info(self.project)[0]
        except Exception:   # noqa: BLE001 (no store to hide: the text is kept as it is)
            store = None
        places = [(store, '<the sealed files>')] if store else []
        for folder in (self.repo, self.workspace, self.project):
            if folder:
                places.append((os.path.realpath(folder), '<work>'))
                places.append((os.path.abspath(folder), '<work>'))
        for place, label in sorted({(p, l) for p, l in places}, key=lambda item: -len(item[0])):
            for variant in {place, os.path.realpath(place), json.dumps(place)[1:-1]}:
                if variant and variant != os.sep:
                    text = text.replace(variant, label)
        path = os.path.join(os.path.abspath(self.out), f'hidden-output-{node_id}-{round_number}-{number}.txt')
        try:
            with open(path, 'w') as handle:
                handle.write(text)
        except OSError as error:
            print(f'{node_id}: the whole output of the sealed check was not kept: {error!r}', flush=True)
        return path

    def note_review(self, node_id: str, record: dict, verdict: str, findings: int | None) -> None:
        """One entry of `review_log` in state.json: the verdict with the node and the worker that gave it."""
        with self.state_lock:
            self.review_log.append({'node': node_id, 'worker': record.get('worker'), 'verdict': verdict, 'findings': findings})
        self.save_state()

    def ancestor_ids(self, node: dict) -> list[str]:
        by_id = {found['id']: found for found in self.nodes}
        seen: list[str] = []
        queue = list(node['deps'])
        while queue:
            dep = queue.pop()
            if dep not in seen and dep in by_id:
                seen.append(dep)
                queue += by_id[dep]['deps']
        return seen

    def reading_inputs(self, node: dict):
        """(folder, files, criteria numbers, the writer's list) of a review node with `answer_check: test-map <folder>`, else None."""
        check = (node.get('answer_check') or '').split(None, 1)
        if len(check) != 2:
            return None
        folder = check[1].strip().rstrip('/')
        builders = {found['id'] for found in self.nodes if found['id'] in set(self.ancestor_ids(node)) and kind_of(found) == 'build'}
        answers = []
        for record in self.records:   # the records keep no answer; the worker's folder does
            if record.get('node') in builders and record.get('worker'):
                try:
                    with open(f"{self.out}/workers/{record['worker']}/answer.md", errors='replace') as handle:
                        answers.append(handle.read())
                except OSError:
                    continue
        return (folder, answercheck.test_files(self.repo, folder), answercheck.criteria_numbers(self.plan_source),
                answercheck.writer_list(answers))

    def reading_text(self, node: dict) -> str:
        """What the engine tells the reader of tests before it starts: the files, the numbers of the criteria, what each file states at its
        top, the criteria two files state, and the writer's list of criteria that get no hidden test. Empty for a node with no check."""
        inputs = self.reading_inputs(node)
        if inputs is None:
            return ''
        folder, files, numbers, listed = inputs
        lines = [f'The files of {folder}/: ' + (', '.join(files) or 'none') + '.',
                 'The numbered criteria of the task statement: ' + (', '.join(str(n) for n in numbers) or 'none') + '.']
        stated = {file: answercheck.states(os.path.join(self.repo, file)) for file in files}
        lines += [f'The criteria each file states at its top, {file}: ' + ('none' if nums is None else ', '.join(str(n) for n in nums))
                  for file, nums in stated.items()]
        for sentence in answercheck.overlaps(stated):
            lines.append('Overlap: ' + sentence + '.')
        if listed:
            lines.append('The writer lists these criteria as getting no hidden test: '
                         + '; '.join(f'{number} ({reason})' for number, reason in sorted(listed.items())) + '.')
        else:
            lines.append('The writer lists no criterion as getting no hidden test.')
        lines.append('Your answer must carry one `TEST:` line for each test function of these files, in the form the task gives; the engine '
                     'refuses an answer that leaves a file without a line, or names a criterion the task does not have.')
        return '\n'.join(lines)

    def refused_reading(self, node: dict, answer: str, verdict: str | None) -> str:
        """The engine's refusal of a reading of tests, as text for the next ask; empty when there is no check or the reading passes it."""
        inputs = self.reading_inputs(node)
        if inputs is None:
            return ''
        _, files, numbers, listed = inputs
        found = answercheck.faults(answer, files, numbers, listed, verdict)
        if found:
            print(f"{node['id']}: the reading is refused: {found[0]}", flush=True)
        return '\n'.join(f'- {fault}' for fault in found)

    def tolerated_text(self, node: dict) -> str:
        """What the engine tells a review node about the commands that were allowed to fail before it (`~cmd` in the VERIFY line of
        an acceptance node it comes after, directly or through other nodes): the command, its exit code and the last TOLERATED_LINES
        lines of its output, from the latest round of that node. Empty when there is none."""
        by_id = {found['id']: found for found in self.nodes}
        seen: set[str] = set()
        queue = list(node['deps'])
        while queue:
            dep = queue.pop()
            if dep not in seen and dep in by_id:
                seen.add(dep)
                queue += by_id[dep]['deps']
        blocks = []
        for found in self.nodes:
            if found['id'] not in seen:
                continue
            latest = [entry for entry in self.acceptance if entry['node'] == found['id']][-1:]
            for entry in latest:
                for item in entry['commands']:
                    if not item.get('tolerated'):
                        continue
                    if item['exit'] == 0:
                        blocks.append(f"The engine ran `{item['command']}` ({found['id']}) on the base with these tests in place; it exited 0.")
                        continue
                    lines = item.get('last_lines') or []
                    blocks.append(f"The engine ran `{item['command']}` ({found['id']}) on the base with these tests in place; it exited "
                                  f"{item['exit']}. The last {len(lines)} line{'' if len(lines) == 1 else 's'} of its output:\n"
                                  + '\n'.join('    ' + line for line in lines) + '\n'
                                  'On the base these tests do not compile, which is expected when they name what the task adds; pass them only if '
                                  'every error is about something the task statement says will be added, and name any error that is not.')
        return '\n\n'.join(blocks)

    def run_review(self, node: dict) -> bool:
        """Review, and on CHANGES REQUESTED a fix and a second review, as the lead's rule says."""
        progress = self.node_progress(node['id'])
        engine_text = '\n\n'.join(part for part in (self.tolerated_text(node), self.reading_text(node)) if part)
        if engine_text:   # text the engine supplies, not the plan's: what a command that was allowed to fail said; what a reading starts from
            node = dict(node, TASK=node['TASK'] + '\n\nFrom the engine, not from the plan:\n' + engine_text)
        unreadable = 0
        refusal = ''
        table_asked = False   # a PASS without the card table is refused once
        while True:
            fixes = progress['fix_rounds']   # fix rounds done so far, over all segments (they number the fix workers)
            asked = dict(node, TASK=node['TASK'] + '\n\nYour previous answer was refused by the engine, and you are asked again:\n' + refusal) if refusal else node
            record = self.checked_ask(asked, node.get('route_category') or 'review', Scope([]), 'reviewer')
            progress['review_rounds'] += 1
            self.save_state()
            verdict = last_verdict(record['answer'])
            refusal = self.refused_reading(node, record['answer'], verdict) if record['ok'] else ''
            if not refusal and record['ok'] and verdict:
                refusal = verdict_refusal(record['answer'], verdict, node.get('answer_check') == 'card-table', table_asked)
                if refusal:
                    print(f"{node['id']}: the review is refused: {refusal}", flush=True)
                    table_asked = table_asked or refusal == NO_CARD_TABLE
            if refusal:
                verdict = None
            if not record['ok'] or not verdict:
                self.verdicts.append('unreadable')
                self.findings.append(None)
                self.note_review(node['id'], record, 'unreadable', None)
                unreadable += 1
                if unreadable > MAX_REPAIRS:
                    return False
                continue
            self.verdicts.append(verdict)
            self.findings.append(len(re.findall(FINDING_LINE, record['answer'])))
            self.note_review(node['id'], record, verdict, self.findings[-1])
            if verdict == 'PASS':
                return True
            if fixes - progress['fix_base'] >= fix_limit(node, MAX_FIX_ROUNDS):
                return False
            fixes += 1
            progress['fix_rounds'] = fixes
            self.save_state()
            fix = {'id': f"{node['id']}-fix{fixes}", 'label': 'Fix the review findings',
                   'TASK': ('An independent reviewer read the whole change and requested changes. Fix every finding '
                            'below, under the rules of the task statement. The review, word for word:\n\n'
                            + record['answer'].strip() + '\n'),
                   'DELIVERABLE': 'the fixes; in the handoff, each finding and what was changed for it.',
                   'SCOPE': 'only files the task statement allows; change nothing the findings do not need.',
                   'VERIFY': 'every command under "Done means" in the task statement exits 0.',
                   'STOP WHEN': 'those commands pass, or a finding cannot be fixed as written (then report which and why).'}
            self.checked_ask(fix, node.get('fix_category') or 'deep', self.upstream_scope(node), 'repair')
            self.checkpoint(node['id'], f"{fix['id']} done")

    # ---- the independent acceptor of `[interface]` requirements (pangoloop/acceptor.py)

    def acceptor_ask(self, node: dict, category: str, text: str, role: str, state: dict, log: str | None = None, scope: Scope | None = None) -> dict:
        """One worker of the acceptor node with a prompt the node wrote: no plan, no handoff, nothing writable. `role` is `acceptor` or
        `judge`; the acceptor's worker gets the observations log in its environment and nobody else does."""
        self.holder.worker_env = {'PANGOLOOP_OBSERVATIONS': log} if log else {}
        try:
            record = self.checked_ask(node, category, scope if scope is not None else Scope([]), 'reviewer' if scope is None else 'node', text=text)
        finally:
            self.holder.worker_env = {}
        state['records'][role].append(record)
        return record

    def run_acceptor(self, node: dict) -> bool:
        """A node of kind `acceptor`: an independent worker writes a scenario for the `[interface]` requirements of the card and runs it,
        every look at the product an `observe` call; a requirement not met goes to a judge, and one the judge puts on the code to one repair
        and a second run of the same scenario. The seconds of the node do not count toward `run_seconds`. The record is `acceptance.json`."""
        began = time.time()
        state = {'items': {}, 'records': {'acceptor': [], 'judge': [], 'repair': []}, 'failed': None}
        try:
            return self.acceptor_steps(node, state)
        finally:
            with self.idle_lock:
                self.measured_total += round(time.time() - began)
            self.write_acceptance(state)

    def fail_acceptor(self, node: dict, state: dict, word: str, text: str) -> bool:
        state['failed'] = word
        self.fail_node(node['id'], f'{word}: {text}')
        return False

    def write_acceptance(self, state: dict) -> None:
        items = [state['items'][number] for number in sorted(state['items'])]
        data = {'items': items, 'summary': acceptor.summary_of(items), 'failed': state.get('failed'), 'kept_files': state.get('kept') or [],
                'workers': {role: acceptor.worker_totals(records) for role, records in state['records'].items()}}
        with open(f'{self.out}/acceptance.json.tmp', 'w') as handle:
            json.dump(data, handle, indent=1)
        os.replace(f'{self.out}/acceptance.json.tmp', f'{self.out}/acceptance.json')

    def acceptor_observations(self, log: str, ids: list[str], first: int) -> list[dict]:
        found = {record.get('id'): record for record in acceptor.read_log(log)[first:]}
        return [{'id': each, 'command': found[each].get('command'), 'exit': found[each].get('exit')} for each in ids if each in found]

    def acceptor_answer(self, node: dict, state: dict, log: str, make_prompt, check) -> tuple:
        """Asks the acceptor (`make_prompt(refusal)` is the prompt) until `check(answer, entries)` finds no fault, at most twice.
        (what check returned, None, the log length before the ask) or (None, the faults of the last answer, that length). `entries`: the
        log lines written since this ask began."""
        first = len(acceptor.read_log(log))
        refusal = ''
        faults: list[str] = []
        for _ in range(2):
            record = self.acceptor_ask(node, 'acceptor', make_prompt(refusal), 'acceptor', state, log)
            if not record['ok']:
                faults = ['the session ended with no answer']
            else:
                found, faults = check(record['answer'], acceptor.read_log(log)[first:])
                if not faults:
                    return found, None, first
            refusal = '\n'.join(f'- {fault}' for fault in faults)
            print(f"{node['id']}: the acceptor's answer is refused: {faults[0]}", flush=True)
        return None, faults, first

    def acceptor_steps(self, node: dict, state: dict) -> bool:
        card_path = node.get('card') or ''
        try:
            with open(card_path) as handle:
                card = tasks.parse(handle.read(), card_path)
        except (OSError, tasks.TaskError) as error:
            return self.fail_acceptor(node, state, 'acceptor answer', f'the card {card_path} cannot be read ({getattr(error, "strerror", None) or error})')
        items = [item for item in card.criteria if item.kind in ('interface', 'judged')]
        kinds = {item.number: item.kind for item in items}
        interface = [number for number, kind in kinds.items() if kind == 'interface']
        table = project.read_table(self.project, 'tasks') if self.project else {}
        tools = acceptor.tools_of(table)
        minutes = table.get('acceptor_minutes') if isinstance(table.get('acceptor_minutes'), int) else acceptor.MINUTES
        folder = f'{self.out}/acceptance'
        os.makedirs(folder, exist_ok=True)
        log = f'{folder}/observations.jsonl'
        state['launcher'] = self.acceptor_launcher(log)
        scratch = self.scratch_folder('acceptance')
        for number, item in kinds.items():
            state['items'][number] = {'item': number, 'kind': item, 'verdict': None, 'sentence': '', 'observation_ids': [], 'observations': [],
                                      'ruling': None, 'repaired': False}
        for item in items:
            state['items'][item.number]['text'] = acceptor.title_of(item)
        if not tools:
            if interface:
                return self.fail_acceptor(node, state, 'acceptor answer', 'the project sets no `[tasks] acceptance_tools`, so the acceptor has no command to run')
            for entry in state['items'].values():   # only `[judged]` items, and nothing to look with: recorded as not seen, never a block
                entry.update(verdict='not seen', sentence='the project sets no `[tasks] acceptance_tools`')
            return True
        # 1. the scenario
        scenario_file = f'{scratch}/scenario.md'

        def read_scenario() -> str | None:
            try:
                with open(scenario_file, errors='replace') as handle:
                    return handle.read()
            except OSError:
                return None

        refusal = ''
        for _ in range(2):
            record = self.acceptor_ask(node, 'acceptor', acceptor.scenario_prompt(items, tools, minutes, scratch, refusal, launcher=state.get('launcher')), 'acceptor', state, log)
            faults = ['the session ended with no answer'] if not record['ok'] else acceptor.scenario_faults(read_scenario(), interface)
            if not faults:
                break
            refusal = '\n'.join(f'- {fault}' for fault in faults)
            print(f"{node['id']}: the scenario is refused: {faults[0]}", flush=True)
        else:
            return self.fail_acceptor(node, state, 'acceptor answer', 'no scenario that names every `[interface]` requirement: ' + faults[0])
        scenario = read_scenario() or ''
        # 2. the run
        diff = f'{folder}/change.diff'
        self.write_diff(diff)
        results = self.acceptor_run(node, state, log, scenario, items, kinds, scratch, diff, minutes, tools)
        if results is None:
            return False
        self.note_verdicts(state, results, log)
        stuck = [number for number in interface if state['items'][number]['verdict'] == 'cannot check']
        if stuck:
            return self.fail_acceptor(node, state, 'cannot check', 'the acceptor could not check requirement' + ('s ' if len(stuck) > 1 else ' ')
                                      + ', '.join(str(number) for number in stuck) + ': ' + '; '.join(state['items'][n]['sentence'] or '-' for n in stuck))
        missed = [number for number in interface if state['items'][number]['verdict'] == 'not met']
        if missed:
            # 4. the judge
            blocks = []
            for number in missed:
                entry = state['items'][number]
                seen = [record for record in acceptor.read_log(log) if record.get('id') in entry['observation_ids']]
                blocks.append(f"Requirement {number}: " + next(acceptor.item_text(item) for item in items if item.number == number)
                              + f"\nThe acceptor's scenario:\n{acceptor.scenario_section(scenario, number) or '(none)'}\n"
                              + "The acceptor's verdict: not met - " + entry['sentence'] + '\nThe observations:\n'
                              + '\n'.join(f"- {each.get('id')}: `{each.get('command')}`, exit {each.get('exit')}, the end of the output:\n"
                                          + '\n'.join('    ' + line for line in str(each.get('output') or '').splitlines()[-TOLERATED_LINES:])
                                          for each in seen))
            rulings, faults = {}, []
            refusal = ''
            for _ in range(2):
                record = self.acceptor_ask(node, 'judge', acceptor.judge_prompt(blocks, diff, refusal), 'judge', state)
                rulings, faults = acceptor.ruling_faults(record['answer'], missed) if record['ok'] else ({}, ['the session ended with no answer'])
                if not faults:
                    break
                refusal = '\n'.join(f'- {fault}' for fault in faults)
                print(f"{node['id']}: the judge's answer is refused: {faults[0]}", flush=True)
            else:
                return self.fail_acceptor(node, state, 'acceptor answer', "the judge's answer is not usable: " + faults[0])
            code = []
            for number in missed:
                entry = state['items'][number]
                entry['ruling'] = rulings[number]
                if rulings[number]['ruling'] == 'check':
                    entry.update(first_verdict='not met', verdict='met')   # the check was wrong: the requirement counts as met
                else:
                    code.append(number)
            if code:
                for number in code:
                    state['items'][number]['first_verdict'] = 'not met'
                self.acceptor_repair(node, state, code, items, rulings, diff)
                self.write_diff(diff)
                again = self.acceptor_run(node, state, log, scenario, [item for item in items if item.number in code],
                                          {number: kinds[number] for number in code}, scratch, diff, minutes, tools)
                if again is None:
                    return False
                self.note_verdicts(state, again, log)
                for number in code:
                    state['items'][number]['repaired'] = True
                stuck = [number for number in code if state['items'][number]['verdict'] == 'cannot check']
                if stuck:
                    return self.fail_acceptor(node, state, 'cannot check', 'after the repair the acceptor could not check requirement'
                                              + ('s ' if len(stuck) > 1 else ' ') + ', '.join(str(number) for number in stuck))
                still = [number for number in code if state['items'][number]['verdict'] == 'not met']
                if still:
                    return self.fail_acceptor(node, state, 'acceptance not met', 'requirement' + ('s ' if len(still) > 1 else ' ')
                                              + ', '.join(str(number) for number in still) + ' still not met after one repair: '
                                              + '; '.join(state['items'][n]['sentence'] for n in still))
        if card.keep_scenarios and interface and not self.keep_scenarios(node, state, card, table, scenario, items, tools, minutes, scratch):
            return False
        print(f"{node['id']}: {acceptor.summary_line({'items': list(state['items'].values())})}", flush=True)
        return True

    def untracked(self) -> set[str]:
        done = self.git(self.repo, 'status', '--porcelain', '--untracked-files=all', check=False)
        return {line[3:].strip().strip('"') for line in (done.stdout or '').splitlines() if line.startswith('??')}

    def keep_scenarios(self, node: dict, state: dict, card, table: dict, scenario: str, items, tools: list[str], minutes: int, scratch: str) -> bool:
        """`keep_scenarios: true`: with every `[interface]` requirement met, a worker turns the passing scenario into NEW test files in the
        places for new tests (nothing else is writable); `[tasks] checks` then run once and must pass, else the worker is asked once more.
        The files stay in the run's tree, so they are in its result. `[judged]` requirements are never kept."""
        places = tasks.expand_new_tests(card, table)
        if not places:
            return self.fail_acceptor(node, state, 'kept scenarios fail', 'the card says keep_scenarios, but neither it nor `[tasks]` names a place for new tests (`new_tests`)')
        kept_items = [item for item in items if item.kind == 'interface']
        before = self.untracked()
        problem = ''
        for _ in range(2):
            text = acceptor.keep_prompt(kept_items, scenario, tools, places, table.get('checks') or [], problem)
            record = self.acceptor_ask(node, 'acceptor', text, 'acceptor', state, scope=Scope(places))
            made = sorted(self.untracked() - before)
            outside = [path for path in made if not Scope(places).allows(path)]
            problems = []
            if not record['ok']:
                problems.append('the session ended with no answer')
            if outside:
                problems.append('files outside the places for new tests: ' + ', '.join(outside))
                for path in outside:
                    with contextlib.suppress(OSError):
                        os.remove(os.path.join(self.repo, path))
                made = [path for path in made if path not in outside]
            if not made:
                problems.append('no new test file was written')
            for command in (table.get('checks') or []) if not problems else []:
                code, output, _ = self.shell(command, self.repo, 'command', node['id'])
                if code != 0:
                    problems.append(f'the check `{command}` exited {code}; the end of its output:\n' + '\n'.join(output.splitlines()[-TOLERATED_LINES:]))
                    break
            if not problems:
                state['kept'] = made
                return True
            problem = '\n'.join(f'- {each}' for each in problems)
            print(f"{node['id']}: the kept scenarios are refused: {problems[0].splitlines()[0]}", flush=True)
        return self.fail_acceptor(node, state, 'kept scenarios fail', problem.replace('\n', ' ')[:600])

    def acceptor_run(self, node, state, log, scenario, items, kinds, scratch, diff, minutes, tools):
        """Step 2 for `items` (the whole card's, or those a repair touched): {number: verdict} or None (the node has failed)."""
        results, faults, first = self.acceptor_answer(
            node, state, log,
            lambda refusal: acceptor.run_prompt(items, scenario, tools, minutes, scratch, diff, refusal, launcher=state.get('launcher')),
            lambda answer, entries: acceptor.check_verdicts(answer, kinds, entries))
        if results is None:
            self.fail_acceptor(node, state, 'acceptor answer', 'the verdicts are not usable: ' + '; '.join(faults[:3]))
            return None
        state['first'] = first
        return results

    def note_verdicts(self, state: dict, results: dict, log: str) -> None:
        first = state.get('first', 0)
        for number, found in results.items():
            entry = state['items'][number]
            entry.update(verdict=found['verdict'], sentence=found['sentence'], observation_ids=found['ids'],
                         observations=self.acceptor_observations(log, found['ids'], first))

    def acceptor_repair(self, node: dict, state: dict, numbers: list[int], items, rulings: dict, diff: str) -> None:
        """The one repair of the requirements the judge put on the code: a worker of the coder's category with the upstream scope."""
        progress = self.node_progress(node['id'])
        fixes = progress['fix_rounds'] + 1
        progress['fix_rounds'] = fixes
        self.save_state()
        blocks = []
        for number in numbers:
            entry = state['items'][number]
            blocks.append(f"Requirement {number}: " + next(acceptor.item_text(item) for item in items if item.number == number)
                          + f"\nThe observation: {entry['sentence']} (observations {', '.join(entry['observation_ids'])}, in {self.out}/acceptance/observations.jsonl)"
                          + f"\nThe judge's reason: {rulings[number]['reason']}")
        fix = {'id': f"{node['id']}-fix{fixes}", 'label': 'Repair the requirements the acceptor found not met', 'TASK': acceptor.repair_task(blocks),
               'DELIVERABLE': 'the fixes; in the handoff, each requirement and what was changed for it.',
               'SCOPE': 'only files the task statement allows; change nothing the requirements do not need.',
               'VERIFY': 'every command under "Done means" in the task statement exits 0.',
               'STOP WHEN': 'those commands pass, or a requirement cannot be met as written (then report which and why).'}
        above = set(self.ancestor_ids(node))
        builders = [found for found in self.nodes if found['id'] in above and kind_of(found) == 'build']   # in the plan's order
        category = (builders[-1].get('category') if builders else None) or 'default'
        record = self.checked_ask(fix, category, self.upstream_scope(node), 'repair')
        state['records']['repair'].append(record)
        for number in numbers:
            state['items'][number]['repaired'] = True
        self.checkpoint(node['id'], f"{fix['id']} done")

    def write_diff(self, path: str) -> None:
        """`git diff <base>` of the run's tree, in a file of the run folder, for the acceptor to find where to look."""
        done = self.git(self.repo, 'diff', self.base or 'HEAD', check=False)
        with open(path, 'w') as handle:
            handle.write(done.stdout or '')

    def execute(self) -> str:
        # (a resumed run starts with the nodes that git confirmed as accepted; they are not run again)
        status: dict[str, str] = StatusBoard(self, {node['id']: 'accepted' if node['id'] in self.carried else 'waiting'
                                                    for node in self.nodes})
        self.status = status   # the same dict, so a stop can report the statuses reached so far
        self.compared_nodes = {node['skip_if_same_tree'].strip() for node in self.nodes if node.get('skip_if_same_tree')}   # their trees are kept
        # With SG_HUMAN a node that waits for a human gives its slot back (see `guarded`), so the pool has a thread for
        # every node and the slots are counted by the semaphore; without it the pool is the old MAX_PARALLEL.
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(self.nodes)) if HUMAN else MAX_PARALLEL) as pool:
            running: dict[concurrent.futures.Future, str] = {}
            submit = ((lambda fn, *args: pool.submit(self.guarded, fn, *args)) if HUMAN
                      else (lambda fn, *args: pool.submit(self.placed, self.begin_wait(args[0]['id']), fn, *args)))
            while True:
                skipped_now = False
                for node in self.nodes:
                    if self.halt or self.stop_reason:
                        break   # the human stopped the run (or did not answer), or the cost limit was reached: no node starts
                    if status[node['id']] == 'waiting' and all(status[dep] == 'accepted' for dep in node['deps']):
                        if node.get('skip_if_same_tree') and self.skip_for_same_tree(node):
                            status[node['id']] = 'accepted'   # nothing changed since the node it names: it is accepted without running
                            skipped_now = True
                            continue
                        status[node['id']] = 'running'
                        with self.state_lock:
                            record = self.node_progress(node['id'])
                            record.update(status='running', commit=None, checkpoint=None, changed=False, reason=None)
                            if node['id'] not in self.segments[-1]['nodes_run']:
                                self.segments[-1]['nodes_run'].append(node['id'])
                        self.save_state()
                        job = {'review': self.run_review, 'acceptance': self.run_acceptance, 'acceptor': self.run_acceptor,
                               'script': self.run_script}.get(kind_of(node), self.run_plain)
                        if HUMAN and kind_of(node) == 'human':
                            running[pool.submit(self.run_human, node)] = node['id']   # no worker: needs no slot and no lock
                        elif NODE_WORKTREES and kind_of(node) in ('build', 'script'):
                            running[submit(self.run_in_own_copy, node)] = node['id']
                        elif NODE_WORKTREES:
                            running[submit(self.run_in_repository, node, job)] = node['id']
                        else:
                            running[submit(self.in_shared_folder, node, job)] = node['id']
                if skipped_now:
                    continue   # a node was accepted with no run: what waited for it may start now
                if not running:
                    break
                done, _ = concurrent.futures.wait(running, return_when=concurrent.futures.FIRST_COMPLETED)
                for future in done:
                    node_id = running.pop(future)
                    try:
                        accepted = future.result()
                    except CostLimit as stop:   # the node asked for a worker or a command the limit does not allow
                        print(f'{node_id}: {stop}', flush=True)
                        self.fail_node(node_id, stop.reason)
                        accepted = False
                    except Exception as error:  # a broken worker fails its node, not the run's bookkeeping
                        print(f'{node_id}: {error!r}', flush=True)
                        accepted = False
                    status[node_id] = 'accepted' if accepted else 'failed'
                    with self.state_lock:
                        record = self.node_progress(node_id)
                        record['status'] = status[node_id]
                        if accepted:
                            record.update(commit=record.get('checkpoint') or self.tip,
                                          segment=len(self.segments))
                            if record.get('node_limit_reason') and record.get('reason') == record['node_limit_reason']:
                                record['reason'] = None   # a later worker of the node did the work: the stop is in the worker's record only
                            record.pop('node_limit_reason', None)
                    if accepted and node_id in self.compared_nodes:
                        self.note_tree(node_id)
                    self.save_state()
        if self.halt:
            return self.halt   # 'stopped_by_human' or 'no_answer_from_human'
        reviewed = [node['id'] for node in self.nodes if kind_of(node) == 'review']
        passed_review = not reviewed or (bool(self.verdicts) and self.verdicts[-1] == 'PASS')
        return 'verified' if all(value == 'accepted' for value in status.values()) and passed_review else 'not_verified'


# Exit codes of `pangoloop run` (also in `run --help`). SIGTERM stops a run with 124 as before.
EXIT_VERIFIED, EXIT_NOT_VERIFIED, EXIT_CONFIG, EXIT_ABORTED, EXIT_INTERRUPTED = 0, 1, 2, 3, 130


def exit_code(verdict: str) -> int:
    """0 verified; 3 a person's ABORT; 1 every other ending (a node failed, the review did not pass, the acceptance
    failed, nobody answered a request in time)."""
    return {'verified': EXIT_VERIFIED, 'stopped_by_human': EXIT_ABORTED}.get(verdict, EXIT_NOT_VERIFIED)


def main(argv: list[str] | None = None) -> int:
    """Runs the plan; returns the process's exit code (see exit_code). 2 when the plan or the setup is wrong, which is
    found before any node starts."""
    argv = sys.argv[1:] if argv is None else argv
    signal.signal(signal.SIGTERM, stop_workers)
    signal.signal(signal.SIGINT, stop_workers)   # Ctrl-C ends the run as cleanly as SIGTERM, with exit code 130
    global CURRENT
    options = {'reset_rounds': False, 'accept_plan_changes': False}
    resuming = False
    positional = []
    isolation: dict = {'base': None, 'branch': None}
    given_labels: list[str] = []
    limit_flags: dict = {'max_cost_usd': None, 'run_seconds': None}
    index = 0
    while index < len(argv):
        item = argv[index]
        index += 1
        if item == '--resume':
            resuming = True
        elif item == '--reset-rounds':
            options['reset_rounds'] = True
        elif item == '--accept-plan-changes':
            options['accept_plan_changes'] = True
        elif item == '--label' or item.startswith('--label='):
            if '=' in item and item.startswith('--label='):
                given_labels.append(item.split('=', 1)[1])
            elif index < len(argv):
                given_labels.append(argv[index])
                index += 1
            else:
                print('pangoloop: --label needs name=value', file=sys.stderr, flush=True)
                return EXIT_CONFIG
        elif item.split('=', 1)[0] in ('--base', '--branch', '--max-cost-usd', '--run-seconds'):
            key = item.split('=', 1)[0][2:]
            if '=' in item:
                value = item.split('=', 1)[1]
            elif index < len(argv):
                value = argv[index]
                index += 1
            else:
                print(f'pangoloop: --{key} needs a value', file=sys.stderr, flush=True)
                return EXIT_CONFIG
            if key in ('max-cost-usd', 'run-seconds'):
                try:
                    number = float(value)
                    if number < 0 or number != number or number == float('inf'):
                        raise ValueError
                except ValueError:
                    print(f'pangoloop: --{key} wants a number of at least 0, not {value!r}. Nothing was started.',
                          file=sys.stderr, flush=True)
                    return EXIT_CONFIG
                limit_flags[key.replace('-', '_')] = number
            else:
                isolation[key] = value
        else:
            positional.append(item)
    from pangoloop import store
    try:
        labels = store.parse_labels(given_labels)
    except ValueError as error:   # before anything is created
        print(f'pangoloop: {error}', file=sys.stderr, flush=True)
        return EXIT_CONFIG
    try:
        if len(positional) != 3 or any(item.startswith('--') for item in positional):
            raise SystemExit('pangoloop: usage: run <plan file> <repository folder> <run name> '
                             '[--base <rev>] [--branch <name>] [--max-cost-usd <n>] [--run-seconds <n>] '
                             '[--resume [--reset-rounds] [--accept-plan-changes]]')
        if resuming and (isolation['base'] or isolation['branch']):
            raise SystemExit('pangoloop: --base and --branch belong to a new run; a resume continues where the run was')
        if (options['reset_rounds'] or options['accept_plan_changes']) and not resuming:
            raise SystemExit('pangoloop: --reset-rounds and --accept-plan-changes belong to --resume')
        if not os.path.isfile(positional[0]):
            raise SystemExit(f'pangoloop: no such plan file: {positional[0]}')
        if not os.path.isdir(positional[1]):
            raise SystemExit(f'pangoloop: no such repository folder: {positional[1]}')
        if not resuming and os.path.exists(f'{RUNS}/{positional[2]}'):
            raise SystemExit(f'pangoloop: the run folder {RUNS}/{positional[2]} exists already; a run name is never '
                             'reused (give --resume to continue that run)')
        if resuming and not os.path.isdir(f'{RUNS}/{positional[2]}'):
            raise SystemExit(f'pangoloop: cannot resume: there is no run folder {RUNS}/{positional[2]}')
        earlier = (resume.read_state(f'{RUNS}/{positional[2]}') or {}).get('labels') if resuming else None
        run = Run(positional[0], positional[1], positional[2], options if resuming else None, isolation, limit_flags)
        run.labels = {**(earlier if isinstance(earlier, dict) else {}), **labels}
        if run.labels:
            run.save_state()
    except SystemExit as stop:
        if isinstance(stop.code, str):
            print(stop.code, file=sys.stderr, flush=True)
            return EXIT_CONFIG
        raise
    except OSError as error:   # a run name already used, an unreadable plan
        print(f'pangoloop: {error}', file=sys.stderr, flush=True)
        return EXIT_CONFIG
    CURRENT = run
    if resuming:
        print(f'resume: segment {len(run.segments)} of {run.name}', flush=True)
        for line in run.resume_notes:
            print(f'resume: {line}', flush=True)
    else:
        with open(f'{run.out}/started_at', 'w') as handle:
            handle.write(stamp() + '\n')
    try:
        verdict = run.execute()
    finally:
        run.leave_as_uncommitted()   # whatever happened, the repository folder shows the accepted work
        run.check_leftovers()   # also when the run raised: its sessions have ended whichever way
    run.check_leftovers()   # before the trees go back to their slot: whatever a worker left running in them is said (or ended)
    if run.isolated and verdict == 'verified':
        verdict = run.make_result(verdict)   # the accepted work becomes one commit on the result branch
        if verdict == 'verified':
            run.release_trees()   # trees in a slot: detached in place, the claim dropped (a no-op otherwise)
    with open(f'{run.out}/finished_at', 'w') as handle:
        handle.write(stamp() + '\n')
    run.end_segment(verdict)
    write_result(run, verdict, run.status)
    resume.release_lock(run.out)
    print(f'verdict={verdict} reviews={run.verdicts} nodes={run.status}', flush=True)
    store.record_end(run.out)   # the record of runs; a fault is one line and changes nothing
    return exit_code(verdict)


if __name__ == '__main__':
    sys.exit(main())
