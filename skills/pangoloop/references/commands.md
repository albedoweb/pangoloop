# The commands

Every command finds the project (a folder with `pangoloop.toml`) from the current folder upward, or by `--project <path>`. All of
them work with no prompt, so a program can drive them. Times are UTC (`2026-11-20T10:00:00Z`); a field with no value is `null`.

| command | what it does |
|---|---|
| `pangoloop version` | prints `pangoloop <version>`; `--json` prints one object: `version`, `package` (the folder the package was loaded from) and `python` |
| `pangoloop doctor [--live] [--json]` | checks the set-up before work, one line each (`ok`, `FAIL`, `skipped`): the configuration, the engine against `[engine] minimum`, git, the main branch (and the git identity with `merge = "auto"`), the runner's command and profile, the routes (no placeholder; a missing price is `ok` with a note), the sealed store. `--live` starts one tiny model session on each distinct route. Exit 0 nothing failed, 1 a check failed, 2 no project |
| `pangoloop init [--preset claude-code-only\|hermes-mixed\|one-model] [--runner hermes\|claude-code] [--route <category>=<model@provider>]... [--reader <name>=<model@provider>]... [--force] [--json]` | makes the project: `pangoloop.toml`, `.pangoloop/{runs,plans,roles,templates}`, the ten example roles, the five plan templates, `.gitignore` lines. Refuses to overwrite `pangoloop.toml` without `--force`; runs no `git init` and no commit |
| `pangoloop config` | prints the configuration in effect and where each value came from (also `paths.trees_exclude`, the tracked paths no tree checks out; a `write_scope`, `new_tests` or `read_also` inside one is refused by `task check`, `task plan`, `queue submit` and `run`) |
| `pangoloop roles [--json]`, `pangoloop roles show <name>` | the project's roles |
| `pangoloop preflight <plan> [--reader <name>]... [--out <folder>] [--strict]` | reader models read the plan and list contradictions; writes `summary.md` under `--out` (default `./preflight-out`: pass a folder outside the repository, such as a temporary one). Exit 0 when every reader answered |
| `pangoloop run <plan> [--detach] [--view] [--json] [--name <run>] [--base <rev>] [--branch <name>] [--no-land]` | runs the plan in a workspace of its own (isolated); a bare name is looked up in `.pangoloop/plans/`; a verified run is landed by itself unless `--no-land` or `--detach` |
| `pangoloop status [<run>] [--json]` | the project's runs, or one run |
| `pangoloop report <run> [--json]` | what one run did and cost: verdict, time (`wall_seconds`, `waited_seconds` spent waiting for answers, which `run_seconds` does not count, `working_seconds`), cost (never a zero for an unknown cost: null with `why_unknown`; null and `missing` where the engine recorded nothing, `partial` where a model has no price), tokens, per node the workers with kind, model, seconds, tokens and cost, repair rounds, review verdicts, acceptance rounds, requests and who answered them. `report_version` 1; fields are only added within a version. Exit 2 when the folder is no run |
| `pangoloop db path` / `sync [--run <name>] [--all] [--no-events] [--force]` / `query "<SELECT>" [--json] [--limit N]` / `schema` | the record of runs: one SQLite file (`$PANGOLOOP_DB`, else `[paths] db`, else `<runs>/pangoloop.db`; `none` turns it off) with every run's telemetry, written by the engine at the end of a run and by `db sync` (the runs made before). `db query` is read-only and takes one SELECT; views `v_runs`, `v_model_usage`, `v_model_usage_all`, `v_node_kinds`, `v_tools`, `v_workers_priced`, `v_task_runs`, `v_tasks` (`db schema` lists every column). Unknown numbers are NULL. No prompt or tool text is stored |
| `pangoloop run <plan> --label name=value` | tags the run (repeatable); kept in state and result, shown by `report`, stored in `run_labels` |
| `pangoloop requests list\|show\|wait\|answer\|escalate\|retry\|rulings\|rule ...` | see `references/requests-and-rulings.md` |
| `pangoloop resume <run> [--plan <file>] [--reset-rounds] [--accept-plan-changes]` | continues a run that ended not verified |
| `pangoloop land <run>` | puts a verified isolated run's result commit into the project folder as an uncommitted change; refuses when the run is not verified, HEAD is not the run's base, or a touched file is changed there |
| `pangoloop stop <run> [--wait <s>]` | ends a live run from outside (SIGTERM, SIGKILL after the wait, then cleanup); exit 0 when the run is not live at the end |
| `pangoloop cleanup <run> [--workspace] [--leftovers]` | stops what a killed engine left running, for a run that will not be resumed; `--workspace` also removes its workspace, node worktrees and node branches (prints each, leaves the result branch; the node branches of a verified run stay until this command, so that each node's change can be read); with `[paths] trees = "slot"` it detaches and cleans the run's trees in place instead (they are kept) and frees a parked slot; it and `stop` also name the processes still working in the run's trees (`[limits] leftovers`, found by current directory), and `--leftovers` ends the provably-same ones (SIGTERM to the process alone, then SIGKILL; a process with a terminal is never ended) |
| `pangoloop view [--port N]` | serves the page of the project's runs, and of its queue when it has one (`run --view` does it for you) |
| `pangoloop steps check <repo> <steps file>` | shows what a steps file would do; changes nothing |
| `pangoloop task check\|plan\|read\|baseline\|seal\|run\|finish\|templates\|merge <task file>` | one task from its file to a verified branch (every `## ` section of the card reaches every worker through the template places `{{task.other_sections}}` / `{{task.body}}`; `check` and `queue submit` refuse a section no template carries; the task file is a header, `## Goal`, numbered `## Acceptance criteria`, `## Constraints`). The project's `[tasks]` table names its `checks`, `tests_compile`, `hidden_tests` and `hidden_command`; the plan templates are `.pangoloop/templates/code.md`, `code-seal.md`, `experiment.md`, `merge-clean.md`, `merge-conflict.md`. `check` lists the faults; `plan [--stage seal\|run] [--base C] [--attempt N]` prints the plan and starts nothing; `read` has the `[readers]` read the file once each; `baseline [--base C] [--force]` runs `tests_compile` and the `checks` on a clean copy of the base: each must exit 0 and leave the copy clean (build output must be ignored by git, never tracked; `task seal` runs it first, `--no-baseline` skips it; its commands get the same environment as in a run, without the `PANGOLOOP_TASK*` variables, which the seal, task and merge runs set); `seal [--base C] [--from <folder>] [--replace] [--detach]` makes the sealed hidden tests (a run of `code-seal.md`, or the files of `--from`) or, for an experiment, the seeds; `run [--base C] [--attempt N] [--detach]` makes an isolated run named `task-<id>-r<revision>` whose result is ONE commit on `task/<id>-r<revision>`; `finish <run>` ends a `--detach`ed one (a verified run's node branches are removed); `templates [--write-missing] [--diff <name>] [--write <name> ...] [--write-differing]` lists the shipped templates and roles as same, differs or missing (a stage with a missing template refuses and names `--write-missing`); `--write <name> ...` replaces the named ones with the shipped text and prints each file, `--write-differing` lists the ones that differ and replaces them all, and nothing else replaces a template; a worker never runs `pangoloop sealed` (the engine marks a model session with `PANGOLOOP_WORKER` and the command refuses); `merge [--attempt N] [--into <branch>] [--report-only] [--detach]` puts the verified task into the main branch as ONE commit in the repository's own git identity (when the branch has moved: a run `merge-<id>-r<revision>` replays it and runs the checks again, a conflict goes to a `merger` worker; the checkout that has the branch is moved with `git merge --ff-only` run there, so a file you changed and did not commit is never overwritten: exit 3 and the same command later; one merge at a time; nothing is pushed; an experiment that missed is refused, `--report-only` takes its reports alone). Exit 0 done, 1 not done (the reason is printed), 2 a fault before anything started. Tests are written before the work, in NEW files only (the visible tests are frozen for the coder): criteria must be checkable through commands and interfaces that exist at the base, or name exactly the new interface the tests may rely on; for a compiled language leave `tests_compile` unset for tasks whose tests name a new interface. Use a task file when the work is a goal with checkable criteria; write a plan by hand when it is several dependent parts or needs an unusual node |
| `pangoloop queue submit\|status\|asks\|answer\|retry\|hold\|release\|return\|rule\|cancel\|pause\|unpause\|drain\|done\|plan\|ledger\|serve` | many task files at once: a file-based queue and a dispatcher that calls no model; see `references/queue.md`. `queue asks --wait [--timeout N] [--poll S] [--json]` blocks until an ask is open anywhere in the queue (at once when some are) and prints what `asks` prints; exit 3 on the timeout; it only reads. Exit 0 done, 1 refused (the sentence is printed), 2 a fault in the file or the arguments |
| `pangoloop isolation profile [--gateway\|--claude-settings]` | prints the macOS `sandbox-exec` profile of the project's `[isolation]` policy, the static profile for a Hermes gateway (with the procedure to start it under the sandbox) or the JSON of the runner's own sandbox setting. `[isolation] mode` is `off`, `warn` (default: say that a route is not proven, refuse nothing) or `required` (tasks with sealed tests wait for a fresh canary PASS on every route; `run` and `task run` of a plan with a sealed check are refused); `pangoloop doctor --live` runs the canary and prints one row per route (`PASS`, `FAIL`, `INCONCLUSIVE`); the record `.pangoloop/isolation.json` goes stale on a gateway restart, a setting change or after 24 hours. The Claude Code runner is wrapped in `sandbox-exec`; a Hermes gateway is not (see `docs/SETUP.md`, "Isolation") |
| `pangoloop sealed put\|list\|drop\|run\|seen ...` | a check whose files the workers do not see: `put <key> <folder> [--move-run <run>] [--replace]` (a replace keeps the key's earlier run folders and moves the replaced files under `replaced/<time>/`; `pangoloop task base-reason <hidden folder> [--mode ask|required] -- <hidden command>` is the seal template's acceptance command: the hidden command must fail and its output must hold the texts of BASE-FAILURES.md) seals files in a store outside the project; `list [<key>] [--files] [--json]` shows the keys (with `--files`, a key argument or `--json` also the names of each key's files as sealed, never contents); `drop <key> [<file>] --reason T [--allow-empty]` removes a key or one file (a name not in the key is refused with the names it holds; the last file of a key only with `--allow-empty`, or put corrected tests in with `task seal <card> --replace --from <folder>`); `seen <run>` says for each worker what it found and of which kind (`act`, `attempt`, `words`) and prints `hidden_seen=yes|no` (`yes` only for an `act`; `words` alone, in any worker, and a refused `attempt` are `no`, with a note); `run <key> [--at <rev>] [--with <path>]... [--tail N] -- <command>` runs the command in a throwaway copy of the work with them added (exit code of the command; 2 for a refusal); `seen <run>` exits 3 when a worker named the store. To a worker `sealed` with any argument prints only the refusal and `config`, `doctor` and `status` hide the store's folder; a worker's `sealed run` of a command the plan does not name is an `act` in `seen`. A model session is refused every `sealed` command and `queue rule|answer|retry|return|cancel|hold|release|done`, `requests answer|retry`, `task seal|finish` (by the variable, the worker launcher or its ancestry); `task finish` exits 1 for a verified run with `hidden_seen=yes` unless `--accept-seen`. A worker with the user's rights can still read the store by changing permissions |

`init` takes the models as flags so that you can pass what the user answered. For the Claude Code runner a model is the name Claude
Code accepts for `--model`, with no provider; for Hermes it is `model@provider`. A route name is a category: `default` (the coder),
`review`, `ui`, or one of the project's own. Without `--route` the preset's values stay, and a route that still holds a placeholder
stops a run that needs it, with exit 2.

## Starting a run

`pangoloop run <plan> --detach --view --json` prints one object and exits 0 once the run's folder exists:
`{"run": "<name>", "folder": "<path>", "log": "<engine.log>", "pid": <n>, "page": "http://127.0.0.1:5420/", "page_run":
"http://127.0.0.1:5420/?run=<name>"}`. Give the user `page_run`. The run is named `<plan file name>-<YYYYMMDD-HHMMSS>`. A plan or
configuration fault is printed by the command (exit 2) and no run is left. The short form sets one worktree per build node, requests
on, and temporary files inside the run's folder.

## Reading a run

`pangoloop status --json`: `{"project", "page", "runs_folder", "runs": [{"name", "state", "verdict", "started", "ended",
"waiting_for", "open_requests"}]}`, newest first.

`pangoloop status <run> --json`: `{"name", "state", "verdict", "started", "ended", "folder", "plan", "repo", "branch", "runner",
"page", "waited_seconds", "waiting_for", "reviews": ["PASS"], "cost": {"usd", "partial", "why_unknown", "workers", "workers_with_cost", "limit_usd", ...},
"nodes": [{"id", "kind", "role", "label", "state", "depends_on", "workers"}], "requests": [{"id", "node", "for", "question",
"asked_at"}]}`. Exit 0; 2 when the run does not exist.

- `state`: `running` (a run waiting for an answer is running), `verified`, `not verified`, `aborted` (a person answered ABORT),
  `stopped` (no result and no engine: stopped or killed; `resume` continues it).
- `verdict`: the engine's word: `verified`, `not_verified`, `stopped_by_human`, `no_answer_from_human`, `stopped`; null while running.
- `waiting_for`: `person`, `coordinator` or null.
- A node's `state`: `waiting`, `running`, `integrating`, `accepted`, `failed`, `waiting for human`, `waiting for coordinator`.
- `cost.usd` is the sum of the known costs, null when none is known (say "unknown", never zero); `cost.partial` says some worker's
  cost is unknown. A cost comes from the `[prices]` table of `pangoloop.toml` (dollars per million tokens, by model id or prefix) or,
  when the table has no price, from what Claude Code itself reports. `limit_usd` is the run's limit.

The run's folder (`.pangoloop/runs/<run>/`) holds `plan.md`, `result.json`, `rulings.md`, `engine.log` and `workers/<nn>-<node>/`
with each worker's `prompt.txt`, `events.jsonl` and `answer.md` (its final text). Read a failed node's `answer.md` and the engine's
log to say why it failed.

## Exit codes of `pangoloop run` (in the foreground)

0 verified (with `--detach`: the run started); 1 ended not verified (a node failed, the review did not pass, the acceptance failed,
nobody answered in time, the cost limit was reached); 2 a plan or configuration error found before anything ran, a name already
used, an unknown role, or a refused resume; 3 a person aborted it; 124 and 130 stopped by a signal.

## Resuming

`pangoloop resume <run>` continues a run that ended not verified, was stopped or was killed: accepted nodes are kept, the rest runs
again, from what git confirms; it never continues a node's half-done work. `--reset-rounds` starts the review and repair counters
at zero (use it when a review kept asking and the user wants more rounds); `--accept-plan-changes` lets the plan differ from the
one the run started with under accepted nodes (edit the plan only for nodes that have not run). Refused with exit 2 when the run is
verified, a live engine holds it, or the repository or branch is not the run's.

## Limits and cost

`pangoloop.toml` `[limits]`: `max_cost_usd` (no new worker starts once the known cost is over it; it does not stop a worker that is
running and does not count a model with no price, so it is a brake, not a guarantee), `max_turns`, `node_limit_seconds` (a task type can have its own in `[limits.by_type]`, for example `experiment = 10800`),
`reader_seconds` (default 1800: the time one reader's session may take; a reader over it counts as one that did not answer),
`leftovers` ("end" (default), "report" or "wait": what is done about processes a worker left running in a run's trees),
`max_parallel` (default 3), `max_fix_rounds` (default 2), `run_seconds` (engine seconds over all segments; reached, no new worker or
command starts and the run ends not verified, reason `time limit`), `max_workers_project` (model sessions at once over all runs of the
project). `PANGOLOOP_MAX_COST_USD`, `PANGOLOOP_RUN_SECONDS` and `PANGOLOOP_MAX_WORKERS_PROJECT` override the file; the flags
`--max-cost-usd <n>` and `--run-seconds <n>` of `run` and `resume` override both for that run. On a `resume` the number is the whole new limit, not an addition, and must be above what the run has used.
Runs side by side: each takes a slot (`PANGOLOOP_SLOT`, `{slot}` in `[env]`), and a node with `exclusive: <name>` holds that name's lock
while its commands run.
A command the engine runs (a script step, an acceptance command) may report money it spent itself with a line that starts with
`PANGOLOOP-SPEND: <usd> [label]`; the cap counts it. It is self-reported and not verified, and it is seen only after the command
ends: the cap stops the next worker, it is not a hard ceiling.
