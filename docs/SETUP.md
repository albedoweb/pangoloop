# Setting it up

This guide takes one project from nothing to a plan run, then to a task taken from a file, then to many tasks run through a queue. The sections after that are reference: every setting, the limits, several runs at once, the record of runs, the JSON forms, the sealed store, the deny list and troubleshooting. The choices it recommends are advice, not measurements: each comes with a reason, and you should check it against your own work.

You need Python 3.11 or newer, `git`, and either Claude Code (`claude` on the PATH and logged in) or the Hermes Agent CLI. `pangoloop --help` and `pangoloop <command> --help` list the commands, their arguments and the exit codes. To try everything without a model, see "Try it with no model" in the README.

## Install the engine once, and upgrade it on purpose

The engine is one command on a machine, not a folder inside each project. Install it from a tagged release with either tool:

```
uv tool install git+https://github.com/albedoweb/pangoloop@v0.3.21
pipx install git+https://github.com/albedoweb/pangoloop@v0.3.21
```

From a local checkout: `uv tool install <path to a checkout>`. To move to a newer release, upgrade on purpose: `uv tool upgrade pangoloop` (or `pipx upgrade pangoloop`); if you pinned a tag as above, name the newer tag in a new `install --force` instead. `pangoloop version` prints the version, and `pangoloop version --json` prints one object with the `version`, the `package` (the folder the running package was loaded from) and the `python` that runs it, which is what to look at when two copies may be installed.

A project says the oldest engine it works with in its own file (`[engine] minimum`, see "Configuration"), and `pangoloop doctor` checks the set-up before work. A project that a newer engine made names that engine's version there: an older engine stops on it with exit status 2 and says which version the project needs, and the remedy is to upgrade the installed command as above (an engine older than 0.2.1 does not know the table at all and says `unknown tables ['engine']`).

Do not run a project through `PYTHONPATH=<a tree someone develops in> python3 -m pangoloop ...`. A queue starts a new process for every stage (a run, a resume, a merge), so each stage reads the package again from wherever `PYTHONPATH` points at that moment: a change, or a half-made change, in that tree reaches a running queue stage by stage, and the tree cannot be worked in freely. An installed copy changes only when you upgrade it.

Changing how `pangoloop` is called moves nothing it keeps. The record of runs is a file in the project's runs folder (`pangoloop.db`), and the sealed store is a folder under your home folder (`~/.pangoloop/sealed/`) named from the project's name and a hash of its path, unless `[paths] sealed` says otherwise. Both stay where they were.

## With your agent

The package comes with a skill, `skills/pangoloop/`, that lets the coding agent you already use drive the tool. You say what you want done. The agent asks which models to use for which roles (once per project), writes a plan from your request and the repository, has it read by the readers you chose, shows you a summary, starts the run, gives you the page's address, answers the nodes' questions that are the coordinator's, brings you the ones that are yours, and reports the result. The skill is a text of instructions with six reference pages (`plan-format.md`, `cutting-work.md`, `roles.md`, `requests-and-rulings.md`, `queue.md`, `commands.md`), and it uses only the commands described here.

- Claude Code, as a plugin (the repository is the marketplace): `claude plugin marketplace add albedoweb/pangoloop`, then `claude plugin install pangoloop@pangoloop`.
- Claude Code, in one project: copy the folder `skills/pangoloop/` into the project's `.claude/skills/`.
- Hermes: not verified in use. Its documentation says a skill folder goes under `~/.hermes/skills/`, or into a project's `.hermes/skills/` (or `.agents/skills/`) after `hermes skills trust` in that repository.

The rules for cutting work into nodes are written once at length in `prompts/STAGE_AUTHOR.md` and once in short in the skill's `references/cutting-work.md`, under the same headings. The skill never pushes, merges or deletes a branch, and it tells you what this guide says about the page (no login) and the deny list (a seat belt, not a sandbox).

## A project

Everything the package keeps for one piece of work lies in that work's own repository. A project is a git repository with at least one commit and a `pangoloop.toml` at its root. `pangoloop init` makes the file and the folders:

```
my-project/
  pangoloop.toml          the configuration: runner, routes, readers, limits, prices
  .gitignore              gets .pangoloop/runs/, .pangoloop/queue/, the page's two files (view.json, view.log) and the canary's files (see Isolation)
  .pangoloop/
    runs/                 one folder per run (Git-ignored)
    plans/                plans, one Markdown file each (kept in git if you want)
    roles/                roles, one Markdown file each (kept in git if you want)
    templates/            the plan templates of `pangoloop task` (kept in git if you want)
    queue/                the queue of tasks, made by the first `queue submit` (Git-ignored)
    view.json             which process serves the page, and where (while one does)
```

`init` asks nothing, so a program can run it with what a person answered. It takes `--preset claude-code-only|hermes-mixed|one-model` (default `one-model`), `--runner hermes|claude-code`, `--route <category>=<model@provider>` and `--reader <name>=<model@provider>` (both repeatable), and `--json`. It refuses to overwrite a `pangoloop.toml` without `--force`, writes nothing outside the folder, and does not run `git init` or commit. It never replaces a role or template file that exists. The example roles it copies are listed under "Kinds and roles".

Every command finds the project the same way: `--project <path>`, else `$PANGOLOOP_PROJECT`, else the first folder with a `pangoloop.toml` on the way up from the current folder. The search stops at the filesystem root and at your home folder, and your home folder is never itself a project. A tree the engine made for the project (a run's workspace, a node's tree or a check tree, in either mode of `[paths] trees`) holds the project's own `pangoloop.toml`; a command started inside one works for the project that owns the tree, so `status`, `requests`, `report`, `queue`, `task`, `cleanup` and `sealed` see the same runs, queue and sealed keys as from the project's folder. A worktree you made by hand is not such a tree and stays a project of its own; `--project` and `$PANGOLOOP_PROJECT` win over all of this. A model session stays refused for `sealed` wherever it stands. Each folder can be moved with `[paths]` in the configuration file or by an environment variable (see "Configuration").

A run writes only under the project: its folder in `.pangoloop/runs/`, the node worktrees and the run's workspace inside that folder, the node branches `pangoloop/<run>/n/<node>`, the result branch `pangoloop/<run>/result` and the references `refs/pangoloop/<run>/tip` in the project's own git, and the workers' temporary files in the run folder. Two things reach beyond it, and both belong to the model tool: Claude Code keeps no session file unless you set `persist_sessions`; Hermes keeps its sessions in its own place, and the engine names each one with the run's name and start time.

Commit `.gitignore` before the first run, and `pangoloop.toml` and the plans and roles you want to keep in git. A run starts from the last commit (HEAD) of your folder: uncommitted and untracked files are not in its workspace, and they are left as they are. A file that git does not ignore and that a check writes in the workspace counts as a change (see "Troubleshooting").

Projects share nothing. Each has its own folders, its own `view.json`, its own page on its own port and its own locks, and each run's lock names the engine's process and start time. Two projects can run at the same time, each with a detached run and a page. A page for a project shows only that project's runs.

## Choosing models

The configuration names a model for each category; no model is built into the code, so write down what you have. A run has a few places where a model is chosen.

- The coder is the `default` route and does most nodes. Choose it for price and speed, and for following a literal instruction to the end: the nodes of a good plan are small and exact, so the cheapest model that can finish one reliably is the right one. Look for steady tool use (it edits, runs the commands, reads the output) more than for cleverness.
- The reviewer is the `review` route. It should be another model than the coder, ideally from another vendor: a model tends to approve what it would have written. Here, spend more. Look for a model that reads a whole change and a statement and says what is wrong in the words of the rules, without inventing faults.
- The interface model is the `ui` route, for nodes that must look at a screen. It has to accept images; the other routes need not. If you have no such nodes, leave it as the coder.
- Readers are the models `pangoloop preflight` uses to read a plan before a run, named in `[readers]`. Use two that differ, a quick one for every draft and a careful one before a long run; they find different faults. They only read.
- The coordinator answers the requests a node makes (`NEEDS COORDINATOR:`) with `pangoloop requests`. It can be a model in a session of your own, a script, or you. It must know the plan and the goal. It needs no route in the configuration. Questions for a person (`NEEDS HUMAN:`) are yours.

You may define more categories of your own, such as a cheaper one for mechanical nodes, by adding a key to `[routes]` and writing the category in the node or in a role. A run whose plan needs a route that is still a placeholder stops before it starts, with exit 2, and names it. The presets in `examples/presets/` (`pangoloop init --preset ...` writes the same ones) are starting files, and the comments in them say what each setting does.

## One plan run

A plan is one Markdown file: a background every node reads, then `## Nodes`, then `## Task statement` with what must be true at the end. The format is shown field by field in `skills/pangoloop/references/plan-format.md` and in the comment at the top of `examples/toy/plan.md`, and the rules for cutting work into nodes are in `prompts/STAGE_AUTHOR.md`. Put the plan in `.pangoloop/plans/`, check it, and run it:

```
pangoloop preflight my-plan --strict --reader careful --out /tmp/preflight
pangoloop run my-plan [--detach] [--view] [--name <run name>]
```

`preflight` has the readers you name check a plan before it runs. With `--strict`, a node field the parser rejects, a placeholder left unfilled and a line over 1,200 characters end with exit 2 before any reader runs. `--out` is where the answers and `summary.md` go; give a folder outside the repository.

The plan is a file, or a bare name looked for as `<name>` and `<name>.md` in `.pangoloop/plans/`. The run is named `<plan file name>-<YYYYMMDD-HHMMSS>`, or what `--name` says. A name is never reused. The short form sets `SG_NODE_WORKTREES=1`, `SG_HUMAN=1`, `SG_NODE_SCRATCH=1` and `PANGOLOOP_ISOLATED=1` unless you set them: each build node works in its own git worktree, nodes may ask for help, temporary files stay in the run folder, and the run works in a workspace of its own. The full form, `pangoloop run <plan> <repo> <name>`, runs with the variables you give it (`PANGOLOOP_ISOLATED` is `0` unless you set it), so that its nodes share the repository folder and the accepted work ends as one uncommitted change in it.

### The workspace and landing

An isolated run works in a git worktree, `<run folder>/root`, made from a base commit on a result branch. The base is `--base <rev>`, default the HEAD commit of your project folder. The branch is `--branch <name>`, default `pangoloop/<run>/result`. A rev that is no commit, or a branch that exists, stops the run with exit 2 before anything is made. The run never writes to your project folder: no commit, no reset, no checkout, no change of files or index. Several runs of one plan can work in one project at once.

A verified run ends with its work as one commit on the result branch, on top of the base. The short `run` then lands it by itself with `pangoloop land <run>` (an uncommitted change in your folder, the index untouched, new files untracked) and says so in one line. `--no-land` leaves the result on its branch and prints the command. A detached run never lands, and `pangoloop status <run>` names the command. `land` refuses, changing nothing, when the run is not verified, when your folder's HEAD is not the run's base, when a file it would touch is changed or untracked in your folder, or when the run was landed already. After a landing it removes the workspace. A run that is not verified leaves its work as an uncommitted change in the workspace.

The node branches are named with the run's name, a name is never reused, and no run touches another's branches. After a verified run they stay, landed or not, in both modes of `trees`, so that each node's own change can be read from its branch; `pangoloop cleanup <run> --workspace` removes them and leaves the result branch. They are yours to delete: `git branch -D 'pangoloop/<run>/*'`. Nothing is pushed, merged or deleted for you.

### Detached runs

`pangoloop run <plan> --detach` starts the engine as a process of its own, in a session of its own, so that it survives the command and its terminal. It returns (exit 0) as soon as the run's folder exists, which is after the plan and the configuration were read and checked. It prints the run's name, its folder, the engine's log (`engine.log` in the run folder) and the address of the page when one serves the project. A plan or configuration fault is printed by the command itself, with exit 2, and no run is left. With `--json` it prints one object: `run`, `folder`, `log`, `pid`, `page`, `page_run` (the last two are null when no page serves). `--view` makes sure a page serves the project first.

### Looking at a run, and ending it

`pangoloop status` lists the project's runs and `pangoloop status <run>` shows one, with `--json` for a program (see "Reading a run from a program"). `pangoloop report <run>` says what a run did and cost. `pangoloop requests list|show|wait|answer|escalate|rulings|rule` handles the questions the nodes ask; the next paragraphs and "Requests and rulings" below say how.

`pangoloop stop <run>` ends a live run from outside: SIGTERM, then SIGKILL after `--wait` seconds (default 30), then what `cleanup` does. It never signals a process that did not start at the recorded time. `pangoloop cleanup <run>` stops what a killed engine left running (workers, commands) and is for a run you will not resume. `cleanup <run> --workspace` also removes the workspace, the node worktrees and the node branches of a run you will not land; it prints each branch and leaves the result branch, with the command that deletes it. `pangoloop resume <run>` continues a run that stopped or ended not verified from what git confirms: accepted nodes are kept and the rest runs again, and it never continues a node's half-done work. `--reset-rounds` starts the review and repair counters at zero, and `--accept-plan-changes` lets the plan differ from the one the run started with under accepted nodes.

`pangoloop run` exits 0 when the run is verified (with `--detach`: when it started), 1 when it ended not verified, 2 on a plan or configuration error found before anything ran (also a wrong number of arguments, a name already used, an unknown role, a bad `--base` or `--branch`, or a refused resume), 3 when a person aborted it, 124 when SIGTERM stopped it and 130 for Ctrl-C.

### Requests and rulings

A node that is blocked ends its answer with `NEEDS COORDINATOR: <question>` or `NEEDS HUMAN: <question>`. The engine then waits, and a new worker of the same node continues with the answer. A request for the coordinator that nobody answers within `coordinator_wait_seconds` (900) becomes a request for the person. The coordinator sees every open question of every run with `pangoloop requests list --all`, reads one in full with `pangoloop requests show <run> <id>` (a list shows the first line of each text, and says so in its last line), answers one with `pangoloop requests answer <run> <id> --text "..."`, and may wait for the next with `pangoloop requests wait <run>`. A run that waits keeps its place; answering lets it go on. The time a run spends waiting for answers is not counted against its `run_seconds`: see "Limits, and how to choose first values". `requests answer` refuses a request that is for the person unless you give `--by person`, which is a guard against mistakes and not access control. The page has a box to answer too. When a worker refused to work or lost its way and its request is no decision for anyone, `pangoloop requests retry <run> <id> [--note "why"]` makes the node try again instead: it answers nothing and gives the worker nothing new, so the request and its text go into no prompt, and the node gets a fresh worker with its usual prompt and the exchanges of its earlier answered requests only. It works on an open request for the coordinator or for the person, needs a live run (for a run that is not live, `pangoloop resume <run>` already does this), and a node may be retried at most twice in one run (`request_retries`). `pangoloop queue retry <ask>` does the same for a request of a task's run. A retried request has the state `retried`.

Every answered request is a ruling. The engine appends each one to `<run>/rulings.md` and puts all of them into the prompt of every later node, repair worker and review round, so an answer is not a private reply to one node. `requests rule <run> --text "..."` adds a ruling that answers no question. `requests answer ... --unfreeze <path>` (also on `rule`) lifts the freeze that a `freeze: yes` node put on a file. A run that stopped with `no_answer_from_human` keeps its request open: answer it, then `pangoloop resume <run>`.

## Kinds and roles

A node of a plan says two different things, and the plan keeps them apart. Its `kind` is what the engine does with it. The list is closed:

| kind | what the engine does |
|---|---|
| `build` | a model session in its own git worktree, then an integration by rebase; it must change something unless the node says `may_be_empty: yes` |
| `review` | a model session that reads the whole change and ends with a verdict; on `CHANGES REQUESTED` a repair worker gets the findings and the review runs again, up to `max_fix_rounds` |
| `baseline` | a model session that looks and changes nothing (a first run of the tests, a survey) |
| `script` | no model; the steps of its `STEPS` line (delete, move, run a command) |
| `acceptance` | no model; the script runs the backticked commands of `VERIFY` and calls a repair worker when one fails |
| `human` | a stop for a person; its `TASK` is the question |

Its `role` says who the worker is: a name the plan chooses, defined by a file `<roles folder>/<name>.md`. A role belongs to the kinds that have a model worker (`build`, `review`, `baseline`). A node of kind `script`, `acceptance` or `human` has no role, and giving one is a plan error. The role does not choose the model: the model comes from the node's category through `[routes]`.

A role file is a small header and then the prompt:

```
---
kind: build            # which kinds of node may use it: build, review, or both ("build, review")
category: ui           # optional: the route's category, which selects the model (a node's own `category` wins)
description: one line, shown in lists
---
You are ... what you must do, what you must not do, what your handoff holds, and when to stop and ask.
```

The engine puts the prompt into the worker's prompt after the line that names the node and before the node's contract lines (TASK, DELIVERABLE, SCOPE, VERIFY, STOP WHEN), as `Your role: <name> (<description>).` and the text. The prompt may use `{{REPO}}` and `{{BRANCH}}`, filled as in the plan. A role contains nothing else: no tools, no limits; those stay with the node and the configuration. The engine adds one paragraph to every `review` node, whatever the role says: the worker lists each finding on a line starting `FINDING 1:`, `FINDING 2:`, ... and ends with `VERDICT: PASS` or `VERDICT: CHANGES REQUESTED`. That is how the engine reads a review, and it lives in the engine so that a role you write cannot break it. The last `VERDICT:` line of the answer is the verdict (a reviewer may write the word earlier while it reasons). A `VERDICT: PASS` that comes with a `FINDING <n>:` line is refused as unreadable, with the sentence "a finding that must be fixed means `VERDICT: CHANGES REQUESTED`; a remark that need not be fixed goes on a line that starts `NOTE:`", and the reviewer is asked again, within the limit that an unreadable answer has. A review node with `answer_check: card-table` (the review nodes of the shipped `code.md` and `merge-conflict.md`, which read a task card) gets a second paragraph: before the verdict, one line starting with `CARD:` for each criterion of the card (met, partly or not met, with file and line), for each "must not change" sentence (untouched or changed) and for each test or assertion the card says is updated; a row that says partly, not met, changed or not updated is a finding. The engine checks only that a `VERDICT: PASS` has at least one `CARD:` line; without any it refuses the answer once and asks again, and the second PASS is read as it stands.

A node that wants a role writes both lines:

```
### add-parser
- label: Add the parser
- kind: build
- role: coder
- depends_on: none
- write_scope: src/parser.py, tests/test_parser.py
- TASK: ...
```

`write_scope` is a list of paths separated by commas (a folder such as `tests/` means everything under it; `*`, `?` and `**` are patterns), or `nothing`. With node worktrees the engine checks it after every worker: a file changed outside it is sent back to the worker once, and when it is still outside the node fails. Files that git ignores (caches, build output) are not counted. A scope written as a sentence is not checked, and `pangoloop preflight` warns about it. `PANGOLOOP_ENFORCE_SCOPE=0` turns the check into a recorded warning. `freeze: yes` on a build node freezes the files it adds or changes once it is accepted, so that no later worker may change them. `category` may be left out of a node that has a `kind`: the role's is used, else `default` (`review` for a review node).

`pangoloop roles` lists the project's roles (name, kinds, category, description, file) and `pangoloop roles show <name>` prints one. A role named in a plan that has no file stops the run before it starts (exit 2), with a sentence that names the roles folder and lists the roles it found. So does a role used with a kind it does not allow, and a file that is broken.

`pangoloop init` copies ten example roles into `.pangoloop/roles/` (they are in `examples/roles/` too). They are examples in one author's voice, short and plain, not measured. Edit them or add your own.

| role | kind | what it is |
|---|---|---|
| `coder` | build | writes the code for one node, small and in the repository's style |
| `test-writer` | build | writes tests for behaviour that exists or is specified, changes no production code |
| `interface-builder` | build | builds or changes a screen and looks at it before saying it is done (category `ui`) |
| `researcher` | build | finds something out and writes it as a document at a path the task names, changes no code |
| `reviewer` | review | reads the whole change for correctness against the task statement (category `review`) |
| `security-reviewer` | review | reads the change as someone who wants to misuse it (category `review`) |
| `simplicity-reviewer` | review | reads the change for what can be left out (category `review`) |
| `hidden-test-writer` | build | writes the hidden tests of a task in a folder the coder never sees (category `review`); used by `task seal` |
| `merger` | build | joins two lines of work that conflict and adds nothing new; used by `task merge` |
| `reader` | review | the text of the readers (`task read`, `preflight`): contradictions, sentences with two readings and rules that cannot be met, and for a task card each criterion against the "must not change" sentences; the engine's contract is appended to it (see "What the readers find") |

Plans written before kinds have `role: build` (or `baseline`, `script`, `acceptance`, `review`, `human`) and no `kind`. Such a node is read as that kind with the built-in role of the same name, whose prompt is empty. A `role` word that is not a kind, has no `kind` beside it and has no role file is a plain model session (the kind `baseline`), and the engine prints a warning. A new plan should always write `kind:`.

What to put in a plan's background: it is read by every node, so it says how to work, not what must be true (that is the statement, at the end). Put there the repository's conventions in a few lines and the exact commands that check the work, with the usual time of each; what never to run (the package installer, anything that rewrites tracked files, anything on a port you use); how to delete and move files, and what a node should do when one rule seems to contradict another (stop and ask, with the rule's number); and a paragraph where the coordinator will append rulings. Give every node the exact commands it may use to check itself, and say that reading files and comparing them is not a check. Run `pangoloop preflight` on the finished plan, fix what the readers find, and run it again.

## The page

`pangoloop view` serves the project's runs. `run --view` starts it in the background. Its page is inside `pangoloop/view.py`; nothing else is installed. It shows one run's graph, each worker's model and role, a timeline, time and tokens, the handoffs, the acceptance and review rounds, the open requests with a box to answer, and the run's facts. With no arguments it serves the current project's runs, and with a run name it opens on that run.

When the project has a queue (a task was submitted), the page opens on the queue instead. It is drawn from `GET /api/queue`, the document of `queue status --json --full` (step 4), and adds no action of its own: the only thing you can do from it is what the run view already does, answer an open request.

- A rail on the left: the queue's name, one word for the dispatcher (working, paused, draining, not running) and the number of open asks, then every task, grouped by status in the order of urgency (Asks you, Failed, Held, Running, Merging, Hidden tests are being written, Being read, Waiting their turn, Merged with the newest first, Returned or cancelled), each with five stage marks (read, seal, run, hidden check, merge), its state, the time in that state, its slot, and what it waits for or what it asks; then the runs that belong to no task. Each group's heading is a button that folds or opens the group; the browser keeps the choice for this queue (at first Merged and Returned or cancelled are folded), and opening a task opens its group for the view without changing what is kept. A filter narrows the list by id, title or state: while it has text, every group with a match is open and says how many of its tasks match ("2 of 4"). Below 1024 pixels wide the rail is a drawer behind the `Tasks` button; while a node's panel is open it shrinks to a strip of marks.
- The overview (`#/`), what the page opens on: one headline ("Queue: merged 12 of 40 tasks"), one quiet line (the project, the branch, one word for the dispatcher in colour, when the page last read the queue), one bar over the whole width (merged, failed, held, in work, the rest), and tiles that count the tasks, each task in exactly one, so that they add up to the headline's total: merged (`done`); failed; held (only when there are held tasks); in work now (`reading`, `sealing`, `running`, `merging`, and `waiting` while its run is live); waiting their turn (`submitted`, `blocked`, `ready`, `verified`); returned or cancelled (only when there are such); other (only when a task is in none of these, such as `waiting` with no live run, and its label names the states). Set apart from them by a gap and a thin line, one more tile counts the open questions; they are not tasks of their own (a task that asks is also counted above), so it is not part of the sum. When the dispatcher is not running, its word is red and one line under it gives the command that starts it. Then every open ask in full, with the commands that answer it and, folded, the tasks it holds up (or one line, "No open questions"); the faults of the queue in full; and the tasks that are failed, held or in work, as cards grouped by stage (failed, held, merging, running, hidden tests being written, being read): the id, the revision, the stage, the time in it, the title, and the last sentence of its history with a link to its run. Tasks that only wait are not listed there: the numbers count them and the rail lists them.
- The details (`#/details`), one link away: one labelled line each for the dispatcher, the places ("2 of 3 runs, 0 of 2 seals, 1 of 2 readings in use"), the merge mode and the baseline; the tasks that chains of waits (`blocks`) end at, one line each ("T-4: 20 tasks wait behind it (running)"); what works now, the last hour, every task grouped by what it needs with its stage times and cost, the places on one time axis, and the totals.
- A task (`#/task/<id>`): its head, its ask, the time and cost of its last task run against their limits (a run that is over shows "worked 12 min" and "limit 30 min", with no bar; a live run "12 min of its 30 min limit" with a bar; "stopped by its limit" only when the engine says a limit stopped it), the five stages, why it stopped (the `stop` sentences), what it waits for and how many tasks wait behind it, its runs as tabs with the run view of the chosen run under them (a stage still to come is a tab you cannot choose), and its history, newest last; the dispatcher's notes are folded behind "Show all".
- A run of no task (`#/run/<run>`): the run view of that run.

Addresses: `#/`, `#/details`, `#/task/<id>`, `#/task/<id>/run/<run>`, `#/run/<run>`; an open node adds `/node/<node>` to the address of its run, so a link opens the same panel. Back and forward work. The old address `/?run=<name>` still opens that run (inside its task when it belongs to one). A run whose folder was removed answers 404 from `/api/run/<name>`; the page then says so and shows the run's facts from the queue's record. The queue part is read again every 5 seconds, and not while the tab is hidden; what you are typing and where the focus is stay. When the server does not answer, the page says so and marks what it shows as old. A run is shown as live only when the document says it is; a number the document does not know is "not known", never 0. A count against a maximum says what the maximum is ("2 of 3 runs in use", "12 min of its 30 min limit").

![A task's page: its stages, time and cost against the limit, what it waits for, and its live run](img/queue-task.png)

The whole page, with or without a queue, is light (`color-scheme: light`), whatever the system's appearance; it has one set of colours and no switch. Before, it was dark only.

It listens on `127.0.0.1` only, prints its address as its first line (`http://127.0.0.1:<port>/`) and records itself in `.pangoloop/view.json` (`pid`, `port`, `started`, `process_started`, `url`, `project`). The port is `--port`, else `[view] port`, else the first free port from 5420 upward. A second `view` for the same project prints `already serving at <address>` instead of starting another. A file left by a process that is gone (checked by pid and start time) is replaced, and the file is removed when the page stops. To stop the page, end the process named in `view.json`.

It has no login. Anyone who can reach the address can read every run of the project (prompts, answers, file contents the nodes read) and can answer a request. Keep it on the loopback address; do not forward the port, put it behind a tunnel or run it on a shared machine you do not trust.

## One task from a file

When a piece of work can be said in a few lines and checked by commands, write it as a task file and let the stages take it to a branch, instead of writing a plan by hand. The file is the contract; a template, which is a file of your project, makes the plan from it, so nobody writes the same six nodes again. A hand-written plan is still right for work that does not fit: several parts that depend on one another, a node that asks for something unusual, a plan you want to read line by line.

The stages are `pangoloop task check|plan|read|baseline|seal|run|finish|merge <task file>` and `task templates`. `task plan` prints the plan and, after it, one line for each node: id, kind, role, category and the route it resolves to (`model@provider` from `[routes]`; `engine` for a script or an acceptance node). The shipped templates are `code.md` (a code task with sealed tests), `code-simple.md` (a code task with `seal: off`), `code-seal.md`, `experiment.md` and the two merge templates. Each is a command, and none writes to your project folder's files, index or HEAD, except `merge`, which moves the branch you name.

### 1. Say what the project's checks are

Once, in `pangoloop.toml` (`init` wrote the table commented out):

```
[tasks]
checks = ["python3 -m unittest discover -s tests", "python3 -m compileall -q src"]
tests_compile = "python3 -m compileall -q tests"
hidden_tests = "tests/hidden"
hidden_command = "python3 -m unittest discover -s tests/hidden"
```

`checks` must exit 0 on a tree that is good. `hidden_tests` is a folder where hidden tests are put only while they run; nothing is committed there. `hidden_command` runs them. A code task needs `checks`, `hidden_tests` and `hidden_command`; `tests_compile` may be left out. The plan templates are in `.pangoloop/templates/` (`code.md`, `code-seal.md`, `experiment.md`, and `merge-clean.md` and `merge-conflict.md` for the last stage). They are short; read them and change them to fit the project.

For a compiled language, tests written before the work may name an interface that does not exist yet, so they cannot compile on the base. Two things help. `tests_compile: <command>` (or `none`) in a task's header replaces the project's command for that task. And `tests_compile_on_base = "may-fail"` in `[tasks]` still runs the command on the base with the tests in place, but a non-zero exit no longer stops the stage: the exit code and the last 40 lines are recorded (label `tests_compile_base=pass` or `fail`) and given to the node that reviews the tests, with the sentence that on the base these tests do not compile, which is expected when they name what the task adds, and that they pass only if every error is about something the statement says will be added. After the work the same command must exit 0, wherever it must today.

`new_tests` says where the new visible test files of a task go, for example `new_tests = ["tests/{id}_test.rs"]`; the header field `new_tests:` replaces it for one task. The shipped `code.md` gives these patterns to the node that writes the visible tests as its write scope (with what it has already), and the files count as the task's own in the final commit and freeze. `task check` refuses a code task for which that node would have no path for a new file, and names the setting and the header field. A template written before this setting keeps working; `task templates` shows `code.md` as differing. The queue counts these places as part of the task's write scope when it asks whether two tasks overlap. Two patterns in one folder overlap only when one file name can fit both, so `tests/vt_{id}*.py` of two tasks do not, unless the id of one starts the id of the other (`fix-menu` and `fix-menu-2`); a separator after the id in the pattern, `tests/vt_{id}_*.py`, keeps such ids apart too.

A branch that does not exist is said as it is. With `[tasks] checks` set, `queue submit`, `queue serve` (at start, with one request, like a missing template) and `task merge --into` check that the branch named by `[queue] main_branch` exists, and say which branch is missing, which branches there are (at most five) and the setting to change.

Build output is not source. A check that compiles, bundles or formats may write files (compiled bytecode, a `dist/` folder, a cache). Those files must be ignored by git and never tracked. If a tracked file is rewritten by a check, every run ends with a change nobody asked for, the reviewer sees it as part of the work, and the write-scope check keeps calling workers back to put it right. `pangoloop task baseline` catches this before any work is done: it runs `tests_compile` and each of `checks` in a clean copy of the starting commit. Each must exit 0, and afterwards the copy must be clean (`git status` finds no changed tracked file and no file that git does not ignore). On a fault it exits 2 and names the command with the end of its output, or names the files left behind and the cure: ignore them in `.gitignore`, and take them out of git if they are tracked (`git rm -r --cached <path>`). It prints the seconds each command took, which is the price of one run of your checks, and keeps a pass for that commit and those commands, so several tasks sealed on one base run it once. `--force` runs it again, and `task seal` runs it first (`--no-baseline` skips it).

Keep the hidden folder out of the visible suite. The hidden tests live in the folder `hidden_tests` names, and only while they run. The commands in `checks` must not collect that folder. A runner that collects it would run the hidden tests as part of the visible suite, and a worker could be shown their failures as the output of a check. Point each runner at the visible tests only. With pytest: `checks = ["python3 -m pytest tests --ignore=tests/hidden"]`. With Jest: `checks = ["npx jest --testPathIgnorePatterns tests/hidden"]` and `hidden_command = "npx jest tests/hidden"`.

### 2. Write the task

The card is read by the readers, the test writers, the coder and the reviewer, none of whom can ask you, and the readers check that it agrees with itself, not that it is true of the code. `skills/pangoloop/references/writing-a-card.md` says how to write one that goes through (and is a text to give a subagent that writes cards); two small cards are in `examples/toy/cards/`.

For example `tasks/tokenizer-fix.md`:

```
---
id: tokenizer-fix
type: code
title: The tokenizer drops punctuation around a word
write_scope: [src/index/text/, tests/index/]
budget_usd: 2.0
limit_minutes: 60
---

## Goal
A word is indexed without a trailing comma or a leading quote.

## Acceptance criteria
1. `tokenize('a, b')` gives `['a', 'b']`.
2. `tokenize('"a b')` gives `['a', 'b']`.

## Constraints
Do not change the public functions of the `index` package.
```

The body has three required sections, `## Goal`, `## Acceptance criteria` and `## Constraints`; `## Notes` is the usual optional one, and a card may hold any other `## ` section (data, a list of what must not change, history). Every section reaches every worker and the readers alike: the shipped templates end the task statement with the place `{{task.other_sections}}`, which holds each section that is not one of the three, with its heading, in the card's order. A template may use the places `{{task.goal}}`, `{{task.criteria}}`, `{{task.constraints}}`, `{{task.notes}}`, `{{task.other_sections}}` and `{{task.body}}` (the whole body of the card, headings included). Keep the labels `Criteria:` and `Constraints:` of the shipped statement: the check of the test writers' answers reads the criteria between them. A template that uses `{{task.body}}` should keep the `Criteria:`/`Constraints:` block or rely on the card's own `## Acceptance criteria` heading for the numbering of criteria (with both, the labelled block counts and the body's numbers are not added; a statement with neither has no numbered criteria). `task check` and `queue submit` refuse a card with a section that a plan made from one of the project's templates does not hold ("the section `## Notes` of the card reaches no worker ..."), so a template made before this change (three places only) must get `{{task.other_sections}}` after `{{task.constraints}}` (`pangoloop task templates` marks such a template, and so does a `templates` warning of `pangoloop doctor`) before a card with Notes can be submitted.

The header is a small fixed subset of YAML: `key: value` lines, with a list on one line or as following lines that start with `- `.

| field | meaning |
|---|---|
| `id`, `type`, `title`, `write_scope` | required. `type` is `code` or `experiment`. The id is lower-case letters, digits and dashes. `write_scope` is a list of paths |
| `revision` | default 1; a changed task is a new revision, which needs its own `task seal` |
| `depends_on` | task ids that must be merged before this one is sealed (used by the queue) |
| `read_also` | files outside the write scope that the workers are told to read |
| `budget_usd`, `limit_minutes` | become the run's cost and time limits |
| `ui` | `true` sends the work to the `ui` route |
| `exclusive` | names; the check nodes of this task and of any other run that names one take turns |
| `new_tests` | a list of path patterns (with `{id}`) for the new visible test files of this task; replaces `[tasks] new_tests` |
| `tests_compile` | a command, or `none`; replaces `[tasks] tests_compile` for this task |
| `seal` | `full` or `off`; `off`: no sealed tests for this task (no seal run, no hidden command in its merge checks); its plan is made from `code-simple.md`: the coder writes the tests, and the nodes are `work`, `checks`, `review` and `final` (the last runs only when the tree changed after `checks`); replaces `[tasks] seal` for this task |
| `measure`, `seeds_work`, `seeds_held_out` | experiments only (see below) |

Each criterion is checkable by a command or by reading one named output, with numbers for the smallest case. The tests are written before the work, so a criterion must be checkable through commands and interfaces that exist at the base, or the task must name exactly the new interface (command, function signature, file format) the tests may rely on. With a compiled language, a test against an interface that does not exist yet cannot compile at the base: leave `tests_compile` unset for such tasks (the check that the hidden command fails on the base still holds, since a test that does not compile fails). `pangoloop task check tasks/tokenizer-fix.md` lists the faults of the file. `task plan` prints the plan that would run and starts nothing. `task read` has the readers named in `[readers]` look for contradictions first; it gates nothing.

Tests go in new files. The test writer of `visible-tests` and the hidden-test writer write new files only. The files `visible-tests` writes are frozen for the coder, so a test appended to an existing source file (common where unit tests sit beside the code) would stop the coder from changing that file and the run would block. When it happens, `task run` ends with a line that names the file.

### 3. Seal the hidden tests

`pangoloop task seal tasks/tokenizer-fix.md`. A run of `code-seal.md` has a worker (another model than the coder's) write tests for each criterion. The run is accepted only if they compile and at least one fails before the work exists, and a reader checks them against the task. They go into the sealed store under the key `tokenizer-fix-r1`, and the run's workspace, branches and folder are taken out of the project, so that no search of the project finds the tests. If you wrote the tests yourself, put them in a folder and run `pangoloop task seal tasks/tokenizer-fix.md --from ./my-hidden-tests`; they get the same check on a copy of the starting commit. The sealed set of a task and revision exists once; `--replace` puts a new one in its place (the files it replaces and the run folders of the key's earlier seals are kept in the key: see "The store" below).

The proof that a test fails on the base can also check why. The hidden-test writer adds a file `BASE-FAILURES.md` in the hidden folder, beside the tests, with one line for each test or criterion: `<test name or criterion number>: <a text that the failure output of the test on the base must contain>`. The text is the assertion's own message about the behaviour that is missing (the value the test expected), never a file name, a line number, a panic of the test's own set-up or parsing, or the test's name. The acceptance node `fail-on-base` of `code-seal.md` runs `pangoloop task base-reason <hidden folder> --mode <ask|required> -- '<hidden command>'`, and `task seal --from` does the same check; each stated text must occur in the output of the hidden command on the base (case kept, white space made single). A text that does not occur fails the proof with "the hidden test fails on the base, but not for the reason its writer stated: `<text>` is not in the failure output; a test that fails in its own setup or parsing proves nothing", followed by the first 200 characters of the output; in a seal run that failure goes to the repair worker of the node like any other failing acceptance command. A text that is empty, shorter than 8 characters, or only a path or a line number (`file.py:12`) is refused with its own sentence. The file is sealed with the tests and is not shown to the coder: the output scrub that removes sealed lines from what a checked command prints covers it as it covers a test. **The limit:** this shows that a test fails for the stated reason, not that it passes on a right answer; a test that asserts the wrong thing for the stated reason still passes the proof. With no file the seal goes on and says "the hidden tests' failure on the base was not checked for its reason (no BASE-FAILURES.md file)"; the manifest note and the result carry `base_reason_checked` (`false`; `true` with the file). `[tasks] base_failure_reason = "required"` makes an absent file fail the seal (default `"ask"`). `pangoloop task templates` and `doctor` mark a `code-seal.md` of the project that does not mention the file. The experiment's seal has no hidden tests, so it has no such file.

The writer is told to write one file for the task, unless the criteria fall into groups that need different set-up, to state at the top of each file, in a comment, the criteria it checks (`criteria: 1, 2, 3`), and to check no criterion in two files. A criterion that the project's own checks already decide (that the whole suite passes), or that needs a comparison with the base or a tool the tests do not have, gets no hidden test: the writer lists it at the end of its answer as `NOT TESTED: <criterion number> | <reason>` and does not ask. The reader answers one line for each test function, `TEST: <file> :: <test name> -> criterion <n>: "<the words of that criterion that demand its assertion>"` (or `-> no criterion: <what it asserts>`), and reports as findings an assertion no criterion asks for, a test that contradicts a test already in the repository in a file outside the task's write scope (an existing test inside the write scope that asserts the old behaviour is expected to change with the task, and is only noted), a test that fails on the base for a reason other than the missing work, two files that check the same criterion, and a criterion that is neither tested nor listed. The engine does not know the language of your tests, so it checks files, not functions: it refuses a reading that leaves a file of the folder without a `TEST:` line, names a file or a criterion number that does not exist, or passes with a criterion that is neither tested nor listed by the writer. The reader is then asked again with the reason, like any answer it could not use. The reader is also given, by the engine, the files, the criteria numbered in the task, what each file states at its top and the writer's list.

The reader of the hidden tests (the node `read-tests` of `code-seal.md`) is also asked, for each test, whether the data the test builds satisfies every condition its criterion names (counts, what is present and absent, order, the words "no", "only", "last", "of N") and whether the test reads the result in a way the task statement does not fix (a hand-made split of structured output, an assumed order of keys, an assumed whitespace); each failure is a finding that quotes the criterion and the test's lines, and the writer is told to build data from the criterion's words and to use the language's parser, to read one existing test of the same area first and write in the same way (the project's own stand-ins, nothing the existing tests do not use), and to reach a name the task adds in a way that fails at an assertion on the base and not when the file loads (a file that cannot load proves nothing, and the proof refuses it); a test that does otherwise is one more finding of the reader. That is a model's reading of the tests, not a proof: it catches what a careful reader sees, and a test it passes can still be wrong. `task templates` does not mark a template that lacks these lines (they are advice in a prompt, not a mechanism).

### 4. Run the task

`pangoloop task run tasks/tokenizer-fix.md`. It is one isolated run: the visible tests (frozen once written), the work, the checks, the hidden tests (a failure goes to a repair worker as its output, the end in the prompt and the whole in a file, never the test files), a review, and a final check with no repair. It ends with the verdict, the branch `task/tokenizer-fix-r1` with its one commit, and `hidden_seen` (see below). When it does not verify, the ending says where the workspace is kept and the command that removes it (`pangoloop cleanup <run> --workspace`). After a stop by a limit (the run's time or cost) it names `pangoloop resume <run>` with the flag that raises the limit that stopped it (`--run-seconds` or `--max-cost-usd`, a larger value, the limit counting all segments of the run), says how many nodes are already accepted and will not run again, and gives `--attempt N` only as the way to start over from nothing; after any other failure it gives the command to try again with the next attempt number. In the queue the failed task's ask says the same, and `queue rule <id> --resume --run-seconds N` (or `--max-cost-usd N`) goes on with the same run. Add `--detach` to return at once, and `pangoloop task finish task-tokenizer-fix-r1` to get the same ending later (it exits 1 for a run that ended verified with `hidden_seen=yes`, unless you add `--accept-seen`). A second try of the same revision is `--attempt 2` (branch `task/tokenizer-fix-r1-a2`).

The route is chosen by a node's category (its own, else its role's), and `[routes]` names the model of each category; a category with no route of its own takes `default`.

| who | category | route |
|---|---|---|
| `test-writer` (visible tests), `coder`, `researcher`, `merger` | none | `default` |
| `hidden-test-writer` | `review` | the review route, so that it is not the coder's model |
| `reviewer` (and the readers of `task read`, from `[readers]`) | `review`, or their own | the review route; each reader its own model |
| the repair after a failed check or hidden test | `deep` | `default` (the coder's) |
| the repair after a review finding | `deep`, or the node's `fix_category` | `default`; `code-seal.md` sets `fix_category: review` on the node that reads the hidden tests, so the model that wrote them is not the one that repairs them |

A worker never runs `pangoloop sealed`: the engine marks every model session with `PANGOLOOP_WORKER`, and the command refuses there. A template whose build or review node names the sealed command or key in its own fields is refused when the plan is made, so keep the command in an acceptance or a script node. The text of a task file is not checked for it: a worker that a task tells to run the command is refused when it tries.

`hidden_seen` tells acts from words. The label is `yes` only when a transcript shows an act: a tool call that read or listed a path under the sealed store, ran a `sealed` command and was not refused, ran a command of the worker's own in the sealed copy, or was not refused and its result shows a path inside the store (the store's absolute path followed by `/`, which only a tool that looked there prints; the finding then reads `act: a call's result shows a path inside the store`). Words alone never make it, in any worker: a file a worker read or wrote (a project's own document that describes how the hidden tests are kept, say) may name the store or `pangoloop sealed put`, and that is not a leak. Such a finding is still listed with its kind, and the ending adds one note line: `named only in text (<workers>): a file the worker read or wrote names the store or a `sealed` command; no tool call read the store or ran a `sealed` command that was not refused`. The same holds for a call that was refused (an `attempt`), and for a result that names the store's folder without a path inside it, the `~` form of it, or the `sealed` commands (a document the worker read): those are `words`. A repair worker of the node that runs the sealed check sees the failing command and the plan, which name `sealed run`; if it only names the store or the commands in words, or in a call that was refused, the note says so in its own words. The ending and `pangoloop sealed seen <run>` list, for each worker, what was found and of which kind: `act`, `attempt` (a refused call) or `words`. The repair worker of such a node is told what it has (the failure output), that it may not read or change the tests, and, when it concludes that a test is wrong, to finish with a `NEEDS HUMAN:` line that gives the test's name, the line of the output and the criterion or visible test it contradicts.

### 5. Read the report and take the branch

`pangoloop report task-tokenizer-fix-r1` says what the run did and cost. Its labels (`task`, `revision`, `type`, `stage`, `attempt`, `hidden_seen`) are in the record of runs: `pangoloop db query "select run, verdict, cost_usd from v_runs where json_extract(labels, '$.task') = 'tokenizer-fix'"`. Review the branch as you would a colleague's. Then take it into `main` with `pangoloop task merge tasks/tokenizer-fix.md`, or with `git merge --ff-only task/tokenizer-fix-r1` when `main` has not moved.

### 6. Merge the verified task

`pangoloop task merge tasks/tokenizer-fix.md` (`--attempt N` for an attempt, `--into <branch>` for a branch other than `main`). The branch gets one new commit, the task's, with the task's title and `Task: tokenizer-fix r1`, made in the name your repository's `user.name` and `user.email` give (the stage refuses, naming the setting, when they are missing).

When `main` has not moved since the task started, the verified tree is the result and nothing runs again. When it has, git is asked whether the task's commit applies. A run `merge-tokenizer-fix-r1` replays it on the branch as it is now and runs the project's checks and the hidden tests again (`merge-clean.md`). A conflict goes to a worker with the role `merger`, then the checks with repair rounds and a review (`merge-conflict.md`). If the checks are red with no conflict in the text, the two tasks do not fit together: nothing is moved, and the end of the failing output is printed. Only one merge runs at a time into a branch; a second command says it waits and for whom.

Your checkout is never overwritten. The checkout that has the branch is moved with `git merge --ff-only` run in it, so git itself refuses when the move would touch a file you changed and did not commit. Then nothing is moved, the exit status is 3 and the command names the checkout and the files. Commit or revert them and run the same command again, which moves the same commit with no run and no check while the branch has not moved. A branch that no checkout has is moved with `git update-ref`. Nothing is stashed, reset, checked out, cleaned or pushed. If the branch moves while the stage works, the stage starts again (three starts at most). `merge.json` in the merge run's folder records what happened. The branch `task/tokenizer-fix-r1` stays.

### An experiment

An experiment is a task with `type: experiment`, a `measure` command that contains `{seeds}`, and `seeds_work` and `seeds_held_out`. `task seal` draws the seeds (the held-out ones are sealed and shown nowhere). `task run` has a researcher change the code, measure on the work seeds and write `reports/<id>/REPORT.md`, and the last step measures on the held-out seeds. The `measure` command prints, as its last line, `PANGOLOOP-OUTCOME: met` or `PANGOLOOP-OUTCOME: missed`, and must not print its seeds. A miss is a result: the run is verified and the exit status is 0, and `queue status` and the page show it as `verified (missed)`. `task merge` refuses an experiment that missed; `--report-only` takes only the files under `reports/<id>/`, and whether the change itself goes in is for you to decide: `task merge <file> --accept-missed --reason "..."` (in a queue, `queue rule <id> --accept-missed --reason "..."`) merges the whole result by the ordinary merge, with your reason in the merge's facts and the commit message, and the outcome stays `missed`. It is refused for a met experiment, a code task, one with no outcome line, and one whose report was already merged by an answer.

### Templates

`pangoloop task templates` lists each shipped template and each role the stages use as `same`, `differs` or `missing` in your project. `--write-missing` writes the missing ones and never touches yours, and `--diff <name>` shows how one differs. A stage with a missing template refuses and names that command. A package that ships a new version of a template leaves yours alone. To take the shipped text, run `pangoloop task templates --write <name> [<name> ...]`, which replaces the named templates or roles and prints each file it wrote, or `--write-differing`, which prints the list of the ones that differ and replaces all of them. Nothing else replaces a template.

## Many tasks through the queue

When you have several task files, a queue runs them side by side and keeps its state in files under `.pangoloop/queue/`, so that nothing is lost when a process dies. A small dispatcher calls no model. It starts the same stages as "One task from a file" (read, seal, run, and merge when you allow it) and checks what they left.

### 1. Choose the limits

In `pangoloop.toml`; the keys and their defaults are in the `[queue]` table under "Configuration":

```
[queue]
max_running = 3
default_budget_usd = 1.5
default_limit_minutes = 30
merge = "off"             # "auto": the dispatcher merges verified tasks, one at a time
```

Reading and sealing run beside the running tasks, up to `max_reading` and `max_sealing` at once. A tick of the dispatcher never waits for a model, and never waits for your own commands either: the baseline of a seal runs in a thread (see below).

### 2. Put tasks in

`pangoloop queue submit tasks/tokenizer-fix.md`. The file is checked as `task check` checks it. An id that is in use, or a `depends_on` that names no task, is refused (for an id that is in the queue the refusal says the queue's revision and state and the card's revision; a task that has not ended is replaced only after `queue return <id> --reason ...` or `queue cancel <id>`, a task that is returned, failed or cancelled takes a higher revision at once, and a task that is done is not started again under its id), and so is a task whose `write_scope` contains the hidden tests folder. A task waits when its write scope overlaps that of a running (or not yet merged) task, or when it depends on one that is not finished; `pangoloop queue status` says what it waits for.

A task is `submitted` until a reading place is free, `reading` while its reader process lives, and `sealing` while its seal run lives, or while it waits for the baseline it needs first. A read task that cannot be sealed yet is `blocked`, with the reason and the task or place it waits for in `status` (a dependency, an earlier task with an overlapping scope, no free sealing place, or a pause), and a sealed task that waits for a running place is `ready`. The `waiting` state is something else: a running task whose request has waited for an answer. The seconds the ledger counts as `reading` and `sealing` are therefore the seconds of live processes, and of a wait for the baseline. A task is sealed only after the tasks it `depends_on` are `done` (merged) and after any earlier task whose write scope overlaps its own is finished, so that its hidden tests are written on a main branch that has their code. Two scopes overlap when an entry of one and an entry of the other can allow the same file: a folder and anything under it, a pattern and a file it matches, two patterns that one name can fit; the reason in `status` names the two entries. With `merge = "off"`, a verified dependency lets the next one seal, but the main branch then lacks its code until you merge it, and the writer of the hidden tests does not see it.

**What the readers find, and what it can stop.** Each reader answers with a first line `COUNT: <n>` and numbered faults that begin with their kind: CONTRADICTION, TWO READINGS or CANNOT BE MET. The queue counts them by kind for every reader (a numbered item such as `1.` or `2)`, with or without `**`, `#` or `Kind:` before the kind) and keeps `{count, contradiction, two_readings, cannot_be_met}` in the task's facts, in the page's document (`readers` of each task) and in `queue status`, one short line for each reader: `quick: 3 faults (1 contradiction, 2 two readings)`. `pangoloop task read` prints the same lines; its exit code is as before. When the declared `COUNT:` and the numbered items disagree, the line says so and the larger number is used; a reader with no readable `COUNT:` line is said to have none. Readers report a fault on most cards and often differ from each other, so a stop on any fault stops almost every card, and a stop on a contradiction is noisy too. For that reason nothing is stopped by default: measure your own readers first, with the kinds in `status`, then decide. The readers are asked to end with `VERDICT: RETURN` for a card that cannot be worked as written only when `read_gate` is "verdict", "contradiction" or "any"; by default they are not asked, and `task read` by hand never asks. A reader that writes that line anyway (your own `reader.md` may ask for it) returns the task under every value of `read_gate`.

`[queue] read_gate` is that decision. `"off"` (the default) goes on whatever the readers say, and asks no verdict. `"verdict"` is the value to start with: every reader is asked to end with `VERDICT: RETURN` only when a worker would have to guess what the card wants or a test of one of its criteria cannot be written, or a criterion cannot be met inside what the card allows to be changed (two criteria cannot both hold, a criterion rests on a number, a name or a mapping that is wrong or missing, or the work needs a change the card forbids; a fault a competent worker would resolve in the one sensible way is a listed item, not a return; text the card marks as not a criterion is not judged as one), the queue holds nothing on counts, and a reader's own `VERDICT: RETURN` returns the task. A return by a reader is an ask for the main agent, `<task>:returned`, with the reader's answer and three ways out: fix the card and `queue submit` a higher revision (it is read again), `queue rule <id> --accept-reading --reason ...` (the card stands as written; the same revision goes on to sealing and is not read again), or `queue cancel <id>`. A return by hand (`queue return`) opens no ask. Counts hold far more than a verdict does (readers report a fault on most cards, so a pool of readers holds most of the queue); use `"contradiction"` or `"any"` only after measuring your own readers, and they ask for the verdict too. `"contradiction"`: when the reading ends and any reader has a CONTRADICTION item, the task does not go on to sealing. `"any"`: the same for any fault of any reader, for a reader with no readable `COUNT:` line, and for readers that did not answer in two rounds. The task is `held` (it stands in the stage `read` and takes no reading place), and the ask `<task>:read-faults` says per reader the counts, quotes the first 1500 characters of the faults of the kind that stopped it, names the file with the whole answers and gives the two ways out: `queue return <id> --reason ...` (fix the card, submit a higher revision), or `queue rule <id> --accept-reading --reason ...` (a person or the main agent has read the faults and the card stands; who accepted it and why are recorded in the task's events as `read_accepted`, and the task goes on to sealing). `queue release` does not end this hold, and `queue answer` takes no text for it. A reader whose last line is `VERDICT: RETURN` returns the task under every value of the setting.

When the card has `depends_on` tasks that are not merged yet, the queue tells the reader so in one short paragraph beside the engine's own contract (never inside the card): the card starts only after them, so what it says they add is not in the code now and is no fault of the card; a dependency that is already merged is not named, and one that was cancelled or returned is named apart as something to return the card for. `pangoloop preflight` by hand knows no queue and says nothing of the kind.

The readers' prompt is the role file `reader.md`, like the roles of the workers: `pangoloop init` copies the shipped text into `.pangoloop/roles/`, `pangoloop task templates` lists it with the other roles (`same`, `differs` or `missing`, and `--diff reader` shows how), and a project's own `reader.md` replaces its text; without a file the shipped text is used. The engine appends its own contract after the text, and a project cannot replace it: the first line is `COUNT: <number of faults>`, the faults are numbered and begin with their kind, and a card that cannot be worked as written ends with the line `VERDICT: RETURN`. A `reader.md` that cannot be used (no header, no prompt) stops the reading with its own sentence. The shipped text has a part for a task card (not a plan): every criterion against every "must not change" sentence and against the goal, every test or assertion the card says must change named with its file, everything the card's notes list covered by a criterion, and both sentences quoted for each fault.

Before a task is sealed, the commands of `[tasks]` (`tests_compile` and `checks`) must have passed on its base: the baseline (see "Build output is not source" below). On a real project they can take minutes, so the dispatcher never runs them in its own loop. It runs one check at a time in a thread, as a merge runs in a thread, and goes on meanwhile: other tasks are read, run and merged. A task in `sealing` that has no base yet gets one event, "sealing waits for the baseline of the tip ...", and `status` shows the same sentence under `waits for`. The task is sealed on the tip when the tip's baseline is already known (a merge of the queue records it). Otherwise it is sealed on the commit of a check that passed and started after the task entered `sealing`, if that commit is the tip or one of its ancestors; the events then name both commits ("on the commit X of main (its baseline is known; the tip is now Y)"). One check serves every task that waited when it started, so a tip that keeps moving (you commit by hand) starves nobody, and a task that entered `sealing` after the check started waits for the next one. If a check fails, the queue pauses itself with one ask, as before; `unpause` checks again. If the dispatcher ends during a check, the next one starts the check again and writes no second waiting event. `queue status --json` says in `baseline.checking` which commit the running dispatcher is checking, and the `baseline:` line of the text says it too. `pangoloop task seal` by hand still runs the baseline itself and prints it. An experiment needs no seal run: it holds no sealing place (`max_sealing` does not apply to it), and its seeds are sealed once the baseline of its base is known.

#### Two tasks whose write scopes meet: `[queue] overlap`

`overlap = "order"` (the default) is what is described above: a task whose write scope meets an earlier unmerged task's waits for it, so that its hidden tests are written on a main branch that has that code. On a long queue that works on one large shared file this makes a chain: one task that waits for a person holds every later task that touches the file.

`overlap = "merge"` drops that order. Tasks whose scopes meet seal and run side by side, each in its own trees, and the merge stage is the gate: the second task's result is replayed on the tip that has the first, the final checks and the sealed tests run on the replayed tree, and only then does the branch move. What two changes break together is for the project's acceptance tests to catch. It is allowed only with `merge = "auto"` (without the merge stage nothing checks the work of two tasks together), and the configuration is refused otherwise. `depends_on`, `exclusive` and the places (`max_reading`, `max_sealing`, `max_running`) hold as before. `queue status` prints the value (`overlap merge`; `overlap` in `--json`) and, for a task that works beside another whose scope meets its own, a line `beside: works beside <id> (<state>): <entry> and <entry> may touch the same files` (`works_beside` in `--json`). Choose `merge` when the tasks are small and the project has tests that fail when two changes do not fit; keep `order` when a later task must see the code of an earlier one in its hidden tests (then say so with `depends_on`).

Under `merge` the merge lane is not held by one task: a task whose merge failed, or waits for your checkout, steps aside, and the next verified task merges (still one merge at a time).

A task is stale when its result was right on the base it started from and is not right on the tip any more: the merge applied (or the conflict was worked) and the final checks or the sealed tests failed, or the conflict template itself failed. Under `merge` nobody is called for that before the limit of tries. The dispatcher checks the task's sealed tests against the present tip the way a seal checks them against its base. If they still compile and still fail there, the task goes back to `ready` and runs again from the tip with the same sealed set (a new attempt). If they do not hold (they do not compile, or already pass), the task goes back to `sealing`: a new seal run on the tip replaces the set, and then it runs. Each move is an event with one sentence that says what failed, on which tip, which tasks were merged since the task's base and what the dispatcher does next. `[queue] stale_retries` (default 1, an integer from 0) is how many times this is done for a task, counted apart from the attempts a failed run gets; after that the task is `failed` with the ordinary ask, whose sentence says it is stale against the tip and gives `queue rule <id> --retry` (a new attempt from the tip with the same set, which may not hold there; it gives the task a new automatic round) and `queue return <id> --reason ...` with a higher revision (seals again). While the check of the sealed tests goes on (it can take minutes) `queue status` says so for the task (`stale_check` in `--json`), and a failed merge of this kind is not an ask until the tries are used. An experiment goes straight to a new attempt: its held-out seeds do not depend on the code.

No silent knot. A task never waits by overlap for a task that depends on it, directly or through a chain of `depends_on` (the dependency already gives the order). Any cycle of waiting that remains (a task waits for a second, the second for a third, the third for the first, by any mix of reasons, and none of them is in work) is one ask of the dispatcher, kind `knot`, id `<first task>:knot`: it names the tasks, each one's reason and the commands that untie it (`queue return` or `queue cancel` of one of them; with `order`, also the setting above). `queue asks --wait` returns for it, it cannot be answered, and it closes by itself when the cycle is gone.

### 3. Run the dispatcher

`pangoloop queue serve` (one per project; a second is refused; `--once` does one tick and returns). `pangoloop queue drain` pauses the queue and makes `serve` exit once nothing runs; the queue stays paused until you run `pangoloop queue unpause`. `pause` and `unpause` do the same without the exit. If the dispatcher is killed, start it again: a task that has a run is picked up, not started twice.

### 4. Look and answer

From another terminal or from your agent: `pangoloop queue status --json` (`version` 2) and `pangoloop queue asks`. `pangoloop queue asks --wait [--timeout N] [--poll S] [--json]` blocks until at least one ask is open anywhere in the queue (a request of any task's run, for the coordinator or the person, or an ask of the dispatcher itself), then prints what `queue asks` prints and exits 0; it returns at once when asks are already open. With `--timeout` it ends after N seconds with exit 3 and the line `no ask appeared in N seconds` (with `--json`: `{"version", "asks": [], "timeout": true}`). It only reads, so it works with the dispatcher running or not, and it never answers. `status` ends with one `baseline:` line about the main branch's tip: that the commands of `[tasks]` passed there, with the time in UTC and whether the record is from a full check or from the merge of a task (a merge checks the merged tree but not that the checks leave the tree clean), or "not checked yet" for a tip nobody has checked, such as a commit you made by hand. A run that asks a person something shows there. `pangoloop queue answer <ask> --by person --text "..."` answers it. `--by` is a name recorded in the task's events (default `main-agent`); only `person` makes the answer count as a person's, and any other name counts as the coordinator's. A relative `--file` is read from the folder where you run the command. A task whose request has waited longer than `ask_wait_hours` gives its place to another task and goes on once answered.

`pangoloop queue status --json --full` prints the document the browser page of the queue is drawn from; the same document is served by `pangoloop view` at `GET /api/queue` (`{"queue": null}`, status 200, when the project has no queue or no task was ever submitted). Plain `--json` has, besides its old keys, three keys for each task that the full form has too: `timing`, `judged` and `retries` (below). `--full` without `--json` exits 2. Every key of plain `status --json` stays, with the same value; the full form adds:

| Where | Key | Meaning |
| --- | --- | --- |
| each task | `events` | every event of the task: `at`, `state`, `who`, `why`, `seconds` (the stay in that state; null for the last event of a finished task), `open` |
| each task | `stages` | `read`, `seal`, `run`, `hidden`, `merge`, each `{state, seconds, waited_seconds, attempts}`; `hidden` also has `failed_rounds`. State is `not_reached`, `live`, `done`, `failed`, `waiting` or `asks`. A number that cannot be known is null, never 0 |
| each task | `timing` | one comparison for each revision that has a run: `stages` (`reading`, `sealing`, `run`, `merge`, each with `seconds` (wall), `worker_seconds`, `tokens` (`input`, `output`, `cache_read`, `cache_write`), `cost_usd` when known and `workers`; `run` also has `nodes` (each node by id and kind with the same numbers and its `waited_seconds`), `groups` (wall seconds of work, checks and review) and `waited`), `tokens`, `cost_usd`, `who_was_wrong`, `judged`, `retries` and `line`, the text `time: read 4m, run 31m (work 18m, checks 6m, review 3m), merge 2m; tokens 1.2M in (0.9M cached), 40k out`. Reading and merging are the time the task stayed in those states (latest revision only); the readers' own seconds and tokens come from `runs/.task-reads/`. A number the records do not state is null |
| each task | `judged` | the `[judged]` items of the task's last run with what the acceptor saw (`item`, `saw`, `observations`), for the owner; they never change the verdict |
| each task | `retries` | `{count, passed_on_retry}` of the acceptance rounds of its last run (`check_retries`), for example `retries: 2 (passed on retry: cargo test)` in the text status; null for a task with no run |
| each task | `runs` | every run of the task (seal, run by attempt, merge) with the numbers of `report --json` and `v_runs` (`wall_seconds`, `waited_seconds`, `working_seconds`, `slot`, `cost_usd`, `cost_text`, nodes) |
| each task | `limit` | the limits and the time used by the task's last run; null with no run |
| each task | `stop` | for a failed or held task, the engine's own sentences about why its run stopped and what to do; else null |
| each task | `ask_ids` | ids of the open asks of this task |
| each task | `blocks` | the tasks that wait for this one |
| each task | `works_beside` | with `overlap = "merge"`: the other tasks in work whose scope meets this task's, each `{task, state, mine, theirs}`; else `[]` (also in plain `status --json`) |
| top | `plain_runs` | runs of the project that belong to no task |
| top | `totals` | task counts by state; working seconds, seconds waited for answers and seconds waited in the queue kept apart; cost (null with its words when any is not known) |
| top | `timeline` | spans `{lane, slot, task, run, stage, started, ended, state}`; an open span has `ended` null, and a wait for an answer is a span of state `waiting_for_answer` |
| top | `as_of` | the time the document was made |

A task that went back (the merge did not pass, `overlap = "merge"`) is read like any other: `merging` to `ready` shows `run` as `waiting` and `merge` as `not_reached` again, the `merge` seconds stay what the task spent in `merging` before, `attempts` of `run` counts the runs (2 after one new attempt), and `runs` lists every run once. `merging` to `sealing` shows `seal` as `live` with `attempts` 2 after the second seal run (named `seal-<id>-r<revision>-a2`); the run of the first set is still listed. The new key `knot` ask appears in `asks` and in the `ask_ids` of its first task.

The hidden stage is the acceptance node whose check runs the sealed tests. The seconds of a run that is alive are as the engine last saved them: a request that has just opened is in `timeline` before it is in the waited seconds.

`queue rule <id> --allow-write <path> [--allow-write <path> ...] --reason "..."` is the coordinator's ruling for a task whose work could not finish because a file outside its `write_scope` had to change (a merged test that pins an id list, a size limit): it widens the task's write scope without changing the card. A path is relative to the project root, a file (it may not exist yet) or a folder (the folder and all under it); it is refused in the sealed store, the hidden tests folder, `.pangoloop/` and `.git/`, outside the repository, or when the scope has it already. It applies to a task `waiting` on a request of its run (the stopped run's own plan is widened for the nodes not accepted yet, the open requests are answered by the ruling and the run is resumed, so the worker's work is kept) and to a task `failed` after a work run (the task goes to `ready` as `--retry` does and the next attempt starts with the wider scope); never to a task that runs or merges, or one that is returned. Rulings add up (`allowed_write` in the task's facts); `queue status`, the ledger and the page show "write scope widened by <who>: <paths> (<reason>)". `task run` by hand has no such flag.

`queue rule <id> --recheck --reason "..."` is the ruling for a failed task whose final checks failed on something that looks like a flake of the project (a test that passed minutes earlier in the same run). The final checks (the script node `final`: the project's `checks`, then the hidden tests) run again on the same result, the same commit, with no worker session and no other node; it is the run `final-<key>-<n>` that `--drop-test` also starts, with nothing dropped. It is accepted only when `final` is the one node that failed, every node before it was accepted and the failing step is one of the project's checks; a failure in a worker node, in the review, in `checks` or `hidden` (a repair worker may have changed the result), or in the hidden-test step of `final` (use `--drop-test` or `--retry`) is refused with a sentence that says why and names `--retry`. At most twice for one attempt of a task: a third ruling is refused ("the final checks failed three times on this result; that is not a flake: `--retry`, or fix the check"). The task is `running` while it goes and holds a slot as a run does; a pause, a drain and a held type leave it alone as they leave any run that goes. When it passes, the task goes on as a verified run, merge included: the run that failed first keeps its record as it ended (`not_verified`); the task's facts say which run verified the result (`verified_by_run`, with `result_commit`), the merge reads the verdict of that run, and `queue status` names both ("verified by final-<key>-<n>; the first run ... ended not verified"); the facts carry `rechecked` (`at`, `by`, `reason`, `node`, `first_failure` = the last 300 characters of the first output, `result`), the event says who ran it again and why, and `queue status` and the page say `verified (rechecked)`. When it fails again the ask says "the final checks failed again on the same result (run 2 of 3)" and both outputs stay in their run folders. `task run` by hand has no such ruling: the ruling belongs to the queue.

`queue rule <id> --amend-test --reason "<what the test must do instead>"` is the ruling for a hidden test that contradicts the card, which neither the coder nor you may read. It applies to a task `waiting` on a request of its run and to a task `failed` after a work run. The engine runs a re-seal run (`reseal-<key>-<n>`): a worker of the hidden-test writer's role amends the sealed tests as your text says (it finds them in its workspace; nobody else sees them), the checks of a seal on the base run again, and a reader sees your text, the card and both versions and gives PASS or FAIL. On PASS the sealed set is replaced (the old files stay in the key under `replaced/`), the open requests of a waiting task are answered by the ruling and its run goes on, a failed task goes on in the same run from its kept trees, and the hidden node runs again. On FAIL the set is as it was, the ask stays open and the command exits 1; try again with a clearer text, or use `--retry`. The command waits until the re-seal run ends. The ruling, the verdict and the replaced files are recorded in the task's events, the key's manifest and `queue status`. When `--drop-test` removes the only sealed test, the hidden check is `unsealed by ruling`: it passes with that word, the review still runs, and the run (kept trees) is verified and merged as usual; dropping one of several tests is as before.

`queue hold --type <type> [--reason "..."]` holds a whole task type: no task of it is started (no read, no seal run, no work run) until `queue release --type <type>`, and a task of the type submitted later is covered too. A run that goes, a merge of a verified task and the tasks of other types are not touched, no task's state changes, and its `waits_for` says "the type experiment is held by main-agent: the cluster is needed". It is a fact of the queue, kept in `holds.json` beside `pause.json` and shown by `queue status` and `queue status --json` (`held_types`). Example: `pangoloop queue hold --type experiment --reason "the cluster is needed"`. A drain waits for every run that goes, of a held type too; so hold a type before a drain, and no long run of it starts while the short ones finish. `queue hold <id> [--reason "..."]` keeps a task from starting or merging; the optional reason is recorded in the event (`reason`), said in the command's answer and shown by `queue status` (on the task's line, and as `held_reason` in `status --json` and the data of the page); `release` takes it back, and a hold by hand never sets the reading gate's `reason_kind`. Of a task that is running it marks it to be held when its run ends (the reason is kept with the mark and goes into the `held` event): it becomes `held` instead of `verified`, so `merge = "auto"` cannot merge it first, and `queue release <id>` before the end takes the mark back. A failed task is an ask too. A task whose run ended verified but used the hidden tests (`hidden_seen=yes`) is failed with the reason `hidden_seen`; `queue rule <id> --accept --reason "..."` accepts it and it merges. `queue rule <id> --drop-test <file> --reason "..."` removes a wrong hidden test and checks the same result again. `queue rule <id> --resume --run-seconds N` (or `--max-cost-usd N`; N is the whole new limit, not an addition, and a number not above what the run has used is refused) goes on with the same run of a task the engine stopped by a limit, keeping its accepted nodes; `queue rule <id> --resume` (no flag) does the same for a run a person stopped with `pangoloop stop`: the accepted nodes are kept, the node that was stopped runs again, the command prints both lists and the engine reads `pangoloop.toml` anew; `queue rule <id> --retry` runs the task again as the next attempt. `queue return <id> --reason "..."` ends it so that a higher `revision` can be submitted. `queue hold <id>` and `queue release <id>` keep a task from starting or merging, and `queue cancel <id>` stops its run.

Two pauses have a cause you can fix. If a template the stages need is missing (a project made before it existed), `queue submit` refuses and `queue serve` pauses the queue with one ask; both name `pangoloop task templates --write-missing`. Run it, then `pangoloop queue unpause`. If the commands of `[tasks]` fail on a clean copy of the main branch, the queue pauses itself and opens one ask that names the command; fix the project and run `pangoloop queue unpause`.

### 5. Take the branches

A merge whose final checks fail on the replayed result because of a flaky check is called stale and the task goes on to a new attempt. With `[tasks] merge_recheck = 1` the project's own checks run once more on the same tree first (`[tasks]` is the table the merge run's checks live in; the sealed tests are not run again: a test that fails there is not a flake); if they pass the merge goes on and the task's fact `merge_checks_failed_once` and an event say so, if they fail again the task is stale and the sentence says "(failed twice)". The failed merge run's slot (`trees = "slot"`) is freed when its task goes on to a new attempt. `pangoloop task merge` by hand also merges a result that a ruling's final run verified (`--recheck`, `--drop-test`).

With `merge = "off"`, merge `task/<id>-r<revision>` yourself and tell the queue with `pangoloop queue done <id>`; the tasks that depended on it or share its files then start. With `merge = "auto"` the dispatcher merges verified tasks one at a time, and a merge that waits for a clean checkout is tried again every `merge_retry_seconds`. `pangoloop queue ledger` totals what the tasks cost and how many needed repairs. A cost is shown only when every model session of the task has one. Without a price for a model that reports no cost the ledger prints "not known" (never $0), and a partly priced task as "at least $X". The same numbers are in the record of runs (`tasks`, `task_events`, `v_tasks`).

## Configuration

Each setting comes from the first of these that has it: an environment variable, the file, the built-in default. `pangoloop config` prints what is in effect and where each value came from. The file is `--config <file>`, else `$PANGOLOOP_CONFIG` (`none` for no file), else the project's `pangoloop.toml`, else `./pangoloop.toml`. A mistake in the file (an unknown table or key, a bad route, a number that is not one) stops the command with a message and exit status 2 before anything runs. The tables are `runner`, `routes`, `readers`, `limits`, `prices`, `paths`, `view`, `env`, `tasks` and `queue`.

### `[runner]`, `[routes]` and `[readers]`

| key | meaning | default |
|---|---|---|
| `[runner] name` | `claude-code` or `hermes`; `PANGOLOOP_RUNNER` wins | `hermes` |
| `[routes] <category>` | `"model@provider"` for the category; for Claude Code the model alone, or `model@anthropic` | placeholders for `default`, `review` and `ui` that stop a run needing them |
| `[routes] default` | the route of every category not listed | a placeholder |
| `[readers] <name>` | the readers of `preflight`: `"model@provider"`, or `{ model = "...", runner = "claude-code" }` to give one reader its own runner | none |

`[runner.claude_code]`:

| key | meaning | default |
|---|---|---|
| `binary` | the command to run; `PANGOLOOP_CLAUDE_COMMAND` wins | `claude` |
| `allow` | a list of extra allowed permission patterns, such as `"Bash(make deploy-staging)"` | none |
| `deny` | a list of extra denied patterns, added to the built-in list | none |
| `default_deny` | `false` switches the built-in deny list off, leaving only `deny` | `true` |
| `flags` | a list of extra command-line words, appended last | none |
| `persist_sessions` | `true` keeps Claude Code's session file; otherwise it runs with `--no-session-persistence` | `false` |
| `strict_mcp` | `true` loads no MCP server from your own Claude Code configuration | `true` |

`[runner.hermes]`:

| key | meaning | default |
|---|---|---|
| `profile` | the Hermes profile to pass with `-p`; left out, Hermes uses its own default profile | none |
| `toolsets` | the tool sets every worker is asked for, as names separated by commas, each of letters, digits, `-` and `_`; `ui` nodes get these plus `vision`. An empty value or a bad name stops the command with exit 2 | `file,terminal` |

Before 0.2.1 the built-in value also named a tool set that comes from a plug-in. A project that uses such a plug-in now says so here, for example `toolsets = "file,terminal,<name of the plug-in's tool set>"`. The Claude Code runner maps `file`, `terminal` and `vision` to its own tools and ignores names it has no tool for.

Use one profile for the engine's workers on a machine, shared by all projects, and name it in `[runner.hermes] profile`. Its own instructions say nothing about any project or folder, because the folder and the goal come from each run; a profile whose instructions send the worker to some other folder makes workers refuse to work in the project. `pangoloop doctor --live` checks that it answers on every route.

### `[engine]`

`[engine] minimum = "0.2.1"` is the oldest engine the project works with: a version of dotted whole numbers. A command that reads the project's configuration under a lower engine stops with exit status 2 and one message that names the file, the key, the version the project needs, the version that is running, the folder the running package was loaded from, and what to do (`uv tool upgrade pangoloop` or `pipx upgrade pangoloop`). `pangoloop version` and `--help` work whatever the file says, and a file with no `[engine]` table is not checked. `pangoloop init` writes the table with the version that made the project. An engine older than 0.2.1 refuses a file that has this table (`unknown tables ['engine']`, exit status 2), which is why a project that names a minimum needs 0.2.1 or newer.

### `pangoloop doctor`

`pangoloop doctor [--live] [--json] [--project PATH]` checks the set-up, one line for each check (`ok`, `FAIL` or `skipped`, a short name, and for a failure one sentence that says what to do): the configuration loads; the engine against `[engine] minimum`; git, and the version `[paths] trees_exclude` needs; the main branch of `[queue] main_branch` and, with `merge = "auto"`, the project's git identity; the runner's command on `PATH` and, for Hermes, that the named profile is in `hermes profile list`; that no route is a placeholder and which models have no price in `[prices]` (not a failure: the cost is then not known); the sealed store, when `[tasks] hidden_tests` is set. With `--live` it also starts one very small model session on each distinct route, the way a node's worker is started (the same tool sets and profile) in a scratch repository that is removed afterwards, and asks for the single word `READY`; it costs a few tokens on each route. Without `--live` those lines are `skipped`. Exit status 0 when nothing failed, 1 when something did, 2 when there is no project. `--json` prints a list of `{check, state, detail}`. It writes nothing into the project.

### `[limits]`

| key | environment variable | default | meaning |
|---|---|---|---|
| `max_parallel` | `SG_MAX_PARALLEL` | 3 | workers at once in one run |
| `max_fix_rounds` | `SG_MAX_FIX_ROUNDS` | 2 | repair rounds after a review asks for changes or an acceptance fails |
| `reader_seconds` | `PANGOLOOP_READER_SECONDS` | 1800 | time one reader's session may take (`pangoloop preflight` and the queue's reading stage); a positive whole number, 0 or less is a configuration error. A reader over it is stopped (exit 124) and the summary says "the reader <name> was stopped at the time limit of N s ([limits] reader_seconds)"; the queue treats it as a reader that did not answer (one more round, then reading gates nothing unless `read_gate` holds the task). A reader's session runs under the same isolation policy as a worker unless `[isolation] mode = "off"` |
| `node_limit_seconds` | `SG_NODE_LIMIT_SECONDS` | 3600 | time one worker may take; a session over it gets SIGTERM, up to 5 seconds to go, then SIGKILL for its group, and the worker's record has exit 124 (a session that is gone at once is not waited for). A task type can have a limit of its own: `[limits.by_type]` below |
| `max_turns` | `SG_MAX_TURNS` | 200 | model calls one worker may make |
| `acceptance_seconds` | `SG_ACCEPTANCE_SECONDS` | 1800 | time one acceptance command may take; it is stopped after that |
| `integration_check_seconds` | `SG_INTEGRATION_CHECK_SECONDS` | 900 | time the check after an integration may take |
| `human_wait_seconds` | `SG_HUMAN_WAIT_SECONDS` | 86400 | how long a request for a person may stay open; then the run ends not verified, `no_answer_from_human` |
| `coordinator_wait_seconds` | `PANGOLOOP_COORDINATOR_WAIT_SECONDS` | 900 | how long a request for the coordinator may stay open before it passes to the person; `0` means never |
| `rulings_chars` | `PANGOLOOP_RULINGS_CHARS` | 12000 | size up to which every ruling goes into a prompt in full |
| `max_cost_usd` | `PANGOLOOP_MAX_COST_USD` | no limit | dollars of known cost after which no new worker starts |
| `run_seconds` | `PANGOLOOP_RUN_SECONDS` | no limit | seconds of engine time, over all segments of a run, after which nothing new starts |
| `start_gap_seconds` | `PANGOLOOP_START_GAP_SECONDS` | 4 | least time between two session starts of one engine process (sessions that start in the same instant refuse each other); a start waits only for what is left of it, a lone start waits nothing; `0` turns it off |
| `human_poll_seconds` | `PANGOLOOP_HUMAN_POLL_SECONDS` | 2 | how often a run that waits for an answer looks for it |
| `kill_grace_seconds` | `PANGOLOOP_KILL_GRACE_SECONDS` | 2 | time the processes of a stopped command get to end before they are killed |
| `request_retries` | `PANGOLOOP_REQUEST_RETRIES` | 2 | how many times one node may be retried in one run with `requests retry`; `0` refuses every retry |
| `max_workers_project` | `PANGOLOOP_MAX_WORKERS_PROJECT` | no limit | model sessions at once over every run that shares the runs folder |

`[limits.by_type]` gives a task type a node time limit of its own, in whole seconds; the keys are the task types (`code`, `experiment`). The queue starts every run it makes for a task of that type (seal, work, merge, and a resumed run) with that limit; a type without a key keeps `node_limit_seconds`, and a run of a plain plan is not affected. The stop sentence names the source ("... node time limit of 10800 s ([limits.by_type] experiment)"), `pangoloop config` lists the table, and `queue status --json` gives each task its `node_limit_seconds`. An unknown type or a value that is not a positive whole number is a configuration error.

```toml
[limits.by_type]
experiment = 10800   # a measurement may run for three hours
code = 3600
```

`--max-cost-usd <n>` and `--run-seconds <n>` on `run` and `resume` replace `max_cost_usd` and `run_seconds` for that run. On a `resume` the number is the whole new limit over all segments, not an addition; one that is not above what the run has used is refused. A review or acceptance node may carry `fix_rounds: <n>` (0 to 20) to replace `max_fix_rounds` for itself; `0` fails at the first failure. The queue sets `human_wait_seconds` from `ask_wait_hours` and `coordinator_wait_seconds` to 0 for the runs it starts.

### `[paths]`, `[view]`, `[env]`, `[prices]`, `[tasks]` and `[queue]`

`[paths]` keys are relative to the project (or absolute):

| key | environment variable | default |
|---|---|---|
| `runs` | `PANGOLOOP_RUNS` | `.pangoloop/runs` |
| `plans` | `PANGOLOOP_PLANS` | `.pangoloop/plans` |
| `roles` | `PANGOLOOP_ROLES` | `.pangoloop/roles` |
| `templates` | `PANGOLOOP_TEMPLATES` | `.pangoloop/templates` |
| `queue` | `PANGOLOOP_QUEUE` | `.pangoloop/queue` |
| `sealed` | `PANGOLOOP_SEALED` | `~/.pangoloop/sealed/<project>-<hash>/` |
| `db` | `PANGOLOOP_DB` | `<runs folder>/pangoloop.db`; `none` turns the record off |
| `trees` | `PANGOLOOP_TREES` | `run`; `slot` keeps a run's trees in its slot between runs ("Trees that keep their place") |
| `trees_exclude` | none (a list) | empty; tracked paths no tree of the engine checks out ("Trees without some paths") |

`[view] port` is the page's port, 1 to 65535; left out, the first free port from 5420 upward. Without a project (the full form of `run`, called from any folder) the runs folder is `./.pangoloop/runs` in the folder you start from.

`[env]` adds variables to every worker and command. The values may hold `{project}`, `{run}`, `{run_dir}`, `{workspace}`, `{slot}`, `{purpose}`, `{cwd}` and `{tree}`, replaced when the run starts, or, for `{cwd}` and `{tree}`, where the command or worker starts (`{workspace}` is the project folder when the run is not isolated; `{purpose}` is `sealed` in a command of `pangoloop sealed run` and `work` everywhere else; `{cwd}` is the absolute folder the command or worker starts in; `{tree}` is a short stable name of its tree: `root`, the node's tree name, `check` for the baseline and the seal's check on the base, `sealed` for `sealed run`. In a run's own folder (the default `trees = "run"`) the names are the same and are unique only together with `{run}`). A name that is not a plain variable name, a name that starts with `PANGOLOOP_` or `SG_`, and an unknown `{...}` stop the run with exit 2 before anything is made.

```toml
[env]
CARGO_TARGET_DIR = "{project}/.cache/{run}/{tree}/target"
```

A build folder outside the trees must name `{tree}` (or `{cwd}`) and, in a run's own folder, `{run}`: A build folder belongs to ONE tree. A build tool that compares file times can judge a build in tree B fresh because tree A built the same folder earlier, and then run a binary that has A's path compiled in. The result can be a build in tree B judged fresh although its files are older, and a test binary that reads a file through tree A's path. A build folder that is shared by trees at different paths is unsafe. With `trees = "slot"` write `{slot}` instead of `{run}`, so that the folder lasts from run to run and is still one tree's.

`[prices]` maps a model id, or a prefix of one, to dollars per million tokens. All four numbers are required, so that no kind of token is silently free. The longest key that is a prefix of the model id wins, and an exact id beats any prefix. The key is the model id as the runner reports it, else the model of the route; for a route written `model@provider` that is `model`, without `@provider`. The numbers are yours to copy from the provider's price list; the presets show only the shape. A complete example, with invented names and numbers: the route `default = "acme-large@acme"` in `[routes]` is priced by the key `"acme-large"` (a key that is a prefix of the reported id, such as `"acme-large"` for `acme-large-20270101`, works too).

```toml
[routes]
default = "acme-large@acme"

[prices]
"acme-large" = { input = 3, output = 15, cache_read = 0.3, cache_write = 3.75 }
```

When a cost reads "not known", `pangoloop report <run>` and `pangoloop queue ledger` print the exact `[prices]` entry that is missing for each model without a price.

```toml
[prices]
"model-id" = { input = 3, output = 15, cache_read = 0.3, cache_write = 3.75 }
```

`[tasks]` has these keys: `checks` (a list of commands), `tests_compile`, `tests_compile_on_base`, `base_failure_reason` (`"ask"`, the default, or `"required"`: see "Seal the hidden tests"), `new_tests`, `hidden_tests` (a folder inside the repository, written relative to its root), `hidden_command`, `reports`, `acceptance_tools` and `acceptor_minutes`. `acceptance_tools` is a list of command prefixes the independent acceptor of a card's `[interface]` requirements may run (`task check` refuses such a card when it is not set); `acceptor_minutes` (1 to 600, default 30) limits one command it runs. The acceptor and its judge are routed by the categories `acceptor` and `judge` under `[routes]`; give the acceptor a model other than the coder's (`pangoloop doctor` warns when it is the same). The card field `keep_scenarios: true` keeps the passing scenarios as new test files under `[tasks] new_tests`, kept only when the project's checks pass with them. `reports` is the folder under which an experiment task's report goes, `<reports>/<task id>/` (default `reports`); it is a relative folder of the repository, with no `..`, and not inside `hidden_tests`. The engine puts that folder into the write scope of the experiment's work node, so when it lies in a `[paths] trees_exclude` path, `task check` and `queue submit` refuse the experiment task, with the two cures: another `reports` folder, or taking the path out of `trees_exclude`. A project with no experiment task is not stopped by it. `tests_compile_on_base` is `"must-pass"` (the default) or `"may-fail"`; `new_tests` is a list of path patterns that may hold `{id}` (the task's id). Both are explained in "One task from a file", part 1. A command is one line, and it may hold no backtick; `hidden_command` may hold no single quote either. Name a script in the repository instead.

`[queue]`:

| key | default | meaning |
|---|---|---|
| `max_running` | 3 | tasks running at once |
| `max_reading` | 3 | tasks read at once |
| `max_sealing` | 2 | tasks sealing at once (a task that waits for its baseline counts; an experiment does not) |
| `ask_wait_hours` | 12 | how long a request waits before the task gives its place to another |
| `default_budget_usd` | none | cost limit of a task that sets no `budget_usd` |
| `default_limit_minutes` | none | time limit of a task that sets no `limit_minutes` |
| `merge` | `"off"` | `"auto"`: the dispatcher merges verified tasks, one at a time |
| `main_branch` | `"main"` | the branch tasks are merged into; it must exist when `[tasks] checks` is set |
| `tick_seconds` | 5 | seconds between the dispatcher's passes |
| `read` | on when `[readers]` has readers | `false` skips the reading stage |
| `merge_retry_seconds` | 60 | how often a merge that waits for a clean checkout is tried again |
| `overlap` | `"order"` | `"order"`: a task waits for an earlier unmerged task whose write scope meets its own; `"merge"` (needs `merge = "auto"`): such tasks work side by side and the merge stage checks them together |
| `stale_retries` | 1 | with `overlap = "merge"`: how many times a task whose merge did not pass is run again from the new tip (or sealed again) by the dispatcher; 0 fails it at once |
| `read_gate` | `"off"` | what the readers' result can stop: `"off"` goes on whatever they say and asks no verdict; `"verdict"` asks for `VERDICT: RETURN` and holds nothing on counts (start with this one); `"contradiction"` holds a task in which a reader found a contradiction; `"any"` holds a task for any fault, no readable `COUNT:` line, or readers that did not answer (the ask `<task>:read-faults`; see "What the readers find") |

**The table `[hooks]`** of `pangoloop.toml` (only the dispatcher, `queue serve`, reads it):

| Key | Default | Meaning |
| --- | --- | --- |
| `on_event` | none | a shell command the dispatcher calls once for each queue event it appends (a state change, an ask opened), in order, one at a time, from a background thread, so a slow command never delays the dispatcher. The event is JSON on its stdin: `task`, `revision`, `state` (the new one, or null), `previous` (the state before), `who`, `why`, `at`, `asks` (the ids of the asks the event opens). The working folder is the project root |
| `timeout_seconds` | 60 | whole seconds from 1 to 600 the command may take; a command that runs longer is ended |

A command that exits non-zero or times out is printed in the dispatcher's output and appended to `.pangoloop/queue/hooks.log`; it never stops the dispatcher. When the dispatcher ends, the thread is given up to `timeout_seconds` to finish the events still waiting. Without the table nothing is called.

**The table `[container]`** of `pangoloop.toml` (December 6, 2026). On macOS there are no cgroups, so a build or a headless browser started by a check can take the memory and the load of the whole machine. With this table the engine runs the project's own commands in a container of the project's image, with limits. Without the table nothing here is called and every command runs on the host as before.

| Key | Default | Meaning |
| --- | --- | --- |
| `runtime` | `"docker"` | the command line to call: a name or a path. It must speak the Docker command line (`create`, `cp`, `start -a`, `stats`, `kill`, `rm -f`, `ps`, `image inspect`, `version`) |
| `image` | required | the image the commands run in; it holds the project's toolchain, the engine puts the tree in |
| `memory` | none | `--memory` and `--memory-swap` (the same size, so the container cannot swap): a whole number and `b`, `k`, `m` or `g`, such as `"6g"` |
| `cpus` | none | `--cpus`, a positive number |
| `pids` | none | `--pids-limit`, a positive whole number |
| `network` | `"bridge"` | `"bridge"` or `"none"` |
| `volumes` | none | a list of named volumes, `"name:/path/in/container"` (`:ro` after the path for read only), for caches that should outlive a command (a package registry, a build folder). A host path is refused |
| `workdir` | `"/work"` | where the tree is put in the container (mounted or copied), and the folder the command starts in |
| `tree` | `"mount"` | how the run's tree gets into the container. `"mount"`: the tree is bind-mounted read-write at `workdir`, so a command that writes build products (a `.wasm`, a `target/` folder) writes them into the same tree the worker writes, nothing is copied, and `outputs` are on the host already. When the tree is a linked worktree (its `.git` is a file), the main repository's git folder is also mounted, read-only, at its own absolute path, so `git status` and `git log` work inside (a command that must write to git, such as `git add`, cannot). `"copy"`: the tree is copied in as a tar stream whose every entry belongs to the image's user (asked of the image with `run --rm --entrypoint sh <image> -c id`), without `.git` (so git does not work inside a copy), the `[paths] trees_exclude` paths and what git ignores; the host tree is never changed except by `outputs`. A mount was checked with Docker Desktop on macOS, which lets the image's user (uid 1000 in that check) write a folder the host user owns; with Docker on Linux the owner of the folder is checked by number, so the image's user must have the host user's uid, or use `copy` |
| `outputs` | none | tree paths copied back to the host tree after the command, also when it failed: screenshots, reports. A path ending in `/` is a folder; a path the command did not make is skipped. Relative, no `..` |
| `applies` | all four | which commands go into the container (`[]` keeps the table and switches every stage off: no command runs in a container, `doctor` says so in one line, no runtime is asked): `checks` and `tests_compile` (the strings of `[tasks]`, in an acceptance node and in the seal's check on the base), `measure` (the command of a `[measured]` requirement, in `pangoloop task measure`) and `observe` (the command `pangoloop task observe` runs) |
| `max_containers` | 1 | most containers at once on the machine, over all projects of the user: that many lock files under `~/.pangoloop/containers/`. A command that finds none free waits; the wait is recorded and is not counted as the command's time or toward the run's `run_seconds` |

How a command runs: the engine creates a container with the limits, the named volumes, the labels `pangoloop.run=<run>` and `pangoloop.project=<project folder>`, and the command as `sh -c <command>`; puts the tree in (a bind mount of the run's tree at `workdir`, or with `tree = "copy"` a copy owned by the image's user); starts it, polling its memory every 2 seconds; with `tree = "copy"` copies the `outputs` back (with a mount they are already on the host); and always removes the container (a mounted tree stays). The command's environment goes in an env file of mode 0600 that is deleted after the create, never in the command line, and only the part the engine adds: the names of `[env]` and every `PANGOLOOP_*` and `SG_*` variable (the host's `PATH`, `HOME` and secrets stay outside). A command that runs past its time limit is killed (exit 124). A runtime that is missing, not running or unable to create the container fails the command with a sentence that names it (exit 125); the command is never run on the host instead. A command of the engine (`pangoloop ...`) never goes into a container, even when it stands in `[tasks] checks`.

A command counts as a check when it is, word for word, one of `[tasks] checks` or the `tests_compile`. `pangoloop stop <run>`, the end of every run and the dispatcher's leftover sweep remove every container labelled with the run (the sweep counts them in `alive`). `result.json`, `state.json` and `pangoloop report` carry `containers`: one record per command with the image, the limits, `wall_seconds`, `waited_seconds`, `peak_memory` (and `peak_memory_bytes`) and the exit; a measured requirement keeps its record in `measured-<n>.json`. `pangoloop doctor` has two rows when the table is set: the runtime answers `<runtime> version`, and the image exists (`<runtime> image inspect <image>`).

A sample image for checks of a Rust and Node project, as the lines of a Dockerfile (use your own toolchain):

```
FROM rust:1.80-slim
RUN apt-get update && apt-get install -y --no-install-recommends nodejs npm git ca-certificates && rm -rf /var/lib/apt/lists/*
RUN npm install -g pnpm
WORKDIR /work
```

and the table that uses it:

```
[container]
image = "my-checks:latest"        # docker build -t my-checks:latest .
memory = "6g"
cpus = 4
pids = 2048
volumes = ["cargo-registry:/usr/local/cargo/registry", "target-cache:/work/target"]
outputs = ["web/test-results/"]
max_containers = 1
```

**Workers in containers** (December 6, 2026). `[container]` puts the project's commands in a container; the workers themselves can run there too, through a Hermes profile whose terminal backend is Docker. The engine cannot set the container per run (Hermes does not read `TERMINAL_*` variables over a profile's own settings), so it does two things: it chooses the profile of a worker, and it cleans up after it.

`[runner.hermes] profiles = { <category> = "<profile>", ... }` names the profile a worker of that category runs under (`-p <profile>`); every other category uses `profile`, and without `profiles` nothing changes. The categories are `default`, `deep`, `review`, `ui` and those `[routes]` names; a profile name is letters, digits, `.`, `-` and `_`. `pangoloop doctor` checks that each named profile is in `hermes profile list`, a row for each (`runner profile (<category>)`).

Setting up a profile that runs the terminal in a container (the profile name `box` and the image are yours; the paths are the project folder and the repository's git common dir, which `git rev-parse --git-common-dir` prints):

```
hermes profile create box
hermes -p box config set terminal.backend docker
hermes -p box config set terminal.docker_image my-checks:latest
hermes -p box config set terminal.docker_image_pinned true
hermes -p box config set terminal.container_cpu 4
hermes -p box config set terminal.container_memory 6144
hermes -p box config set terminal.container_persistent true
hermes -p box config set terminal.docker_persist_across_processes false
hermes -p box config set terminal.docker_mount_cwd_to_workspace true
hermes -p box config set terminal.docker_volumes '["/path/to/project:/path/to/project", "/path/to/project/.git:/path/to/project/.git", "cargo-registry:/usr/local/cargo/registry"]'
hermes -p box config set terminal.docker_env '{"PATH": "/usr/local/cargo/bin:/usr/local/bin:/usr/bin:/bin", "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "safe.directory", "GIT_CONFIG_VALUE_0": "*"}'
```

Notes on those keys: the worker's working folder is bound at `/workspace`; the project folder and the git common dir are mounted at the same path as on the host so that a worktree's `.git` file still points to a folder that exists; named volumes keep caches between sessions; `container_persistent true` is wanted because `false` puts a tmpfs over `/home` and hides a toolchain installed there; `docker_persist_across_processes false` keeps one container to one session; `docker_env` must carry `PATH` because Hermes does not use the image's own, and the `GIT_CONFIG_*` triple lets git work in a folder another user owns. Then name it: `[runner.hermes] profiles = { default = "box", deep = "box" }`.

A worker in a container cannot run `pangoloop` commands or the host's `docker`, so the categories of a node that must (an acceptor, a judge, a node whose steps call `pangoloop task ...`) stay on a host profile, and the project's checks command must work inside the image directly.

Hermes does not remove the container when a `--oneshot` session ends. After every Hermes worker session the engine removes the containers it left, whatever the exit (also a timeout or a kill): it lists `hermes-agent=1` containers of the profile the worker used, reads each one's `hermes-task-id` label and mounts, and removes those whose task id holds the first 30 characters of the session id (the `session_id` of the stream's `result` event) or, when that is not known, whose `/workspace` mount source (a leading `/host_mnt` taken off) is the worker's working folder. The runtime is `[container] runtime` when set, else `docker` on `PATH`, else `~/.docker/bin/docker` or `/Applications/Docker.app/Contents/Resources/bin/docker`; without one, or with no such container, nothing is done and nothing is said. The worker's record in `state.json` and `result.json` has `containers_removed`. This runs only for a project that has `[container]` or `[runner.hermes] profiles`. `pangoloop stop`, the end of a run and the dispatcher's leftover sweep also remove `hermes-agent=1` containers whose `/workspace` mount lies inside the run's folder, for a run that is not live (the sweep counts them in `alive`).

### Environment variables

The settings above have their own variables. These are the others.

| variable | meaning |
|---|---|
| `PANGOLOOP_PROJECT` | the project folder, in place of the search from the current folder |
| `PANGOLOOP_CONFIG` | the configuration file, or `none` |
| `SG_NODE_WORKTREES` | `1`: each build node works in its own git worktree and is integrated by rebase. The short `run` sets it. Without it all nodes share one folder, which is safe only for a plan whose nodes never overlap in time and files |
| `SG_HUMAN` | `1`: nodes may ask (`NEEDS HUMAN:` and `NEEDS COORDINATOR:`) and `human` nodes work. The short `run` sets it |
| `SG_NODE_SCRATCH` | `1`: every node gets an empty scratch folder in the run folder. The short `run` sets it |
| `PANGOLOOP_ISOLATED` | `1`: the run works in a workspace of its own. The short `run` sets it |
| `PANGOLOOP_ENFORCE_SCOPE` | `0`: a change outside a node's `write_scope` is a recorded warning and fails nothing |
| `SG_HUMAN_OPEN` | `1`: open the page in the default browser when a request opens |
| `SG_HUMAN_NOTIFY`, `RUN_VIEW_NOTIFY` | `0`: no desktop notification |
| `SG_VIEW_PORT` | the page's port that `SG_HUMAN_OPEN` opens (default 5420) |
| `RUN_VIEW_RUNS` | the runs folder the page reads, in place of the project's |

Every project command the engine runs gets its environment from one place, in a run and outside one: your `[env]` with its placeholders, `PANGOLOOP_BASE` (the commit being checked, or the base of the work), `PANGOLOOP_SLOT` and `PANGOLOOP_REPO` (the project folder). In a run it also has `PANGOLOOP_RUN`, `PANGOLOOP_RUN_DIR` and, in an isolated run, `PANGOLOOP_WORKSPACE`. A model session also gets `PANGOLOOP_WORKER`, and no command does. Outside a run (the baseline, the seal's check on the base, `sealed run` by hand) `{run}` is the stage's name (`baseline-<commit>`, `seal-check-<key>`, `sealed-<key>`), `{workspace}` is the copy the command runs in, and a slot is taken from the pool for the duration and given back, so a per-slot cache folder in `[env]` works there too.

In every command and worker of a task's seal, task and merge runs the engine also sets `PANGOLOOP_TASK`, `PANGOLOOP_TASK_REVISION`, `PANGOLOOP_TASK_TYPE` and `PANGOLOOP_TASK_FILE`. The baseline sets none of them. A check script can use them to look at what changed, for example:

```sh
[ -n "$PANGOLOOP_TASK" ] || { echo "baseline: checking everything"; exec ./check-all.sh; }
changed=$(git diff --name-only "$PANGOLOOP_BASE")
case "$changed" in *.rs*) cargo test --workspace ;; *) echo "no Rust files in $PANGOLOOP_TASK" ;; esac
```

The script must be strict when the variables are absent, as in the baseline, and it must decide for itself what "everything" is; the engine passes no per-task list of checks. The engine puts a `pangoloop` launcher in the run's `bin` folder, first in `PATH`, so that a node's command can say `pangoloop sealed run ...` even where only `python3 -m pangoloop` is installed.

## Limits, and how to choose first values

- Per node: `max_turns` and `node_limit_seconds`. Begin generous, because a limit that cuts a worker in the middle wastes what it did. After a few runs set them to a bit more than a normal node needs, so that a worker that is lost is stopped soon. The first value is a guess; the run records what each worker used, so you can correct it.
- Per run: `max_fix_rounds` and `max_parallel`. Start with two or three workers at once. More nodes in parallel finish a plan sooner only if the nodes really are independent, and they use your model account's rate limits: if the provider refuses sessions, workers slow down or fail. Raise it when a run shows nodes waiting for a slot while the machine and the account are idle, and lower it when you see rate refusals or when rebases keep colliding.
- Cost: `max_cost_usd` stops new workers once the run's known cost is over it. It does not interrupt a worker that is running, and a worker whose cost is unknown is not counted, so it is a brake and not a guarantee. Set it from what you would be willing to lose on the first run, not from what you expect to spend. A command the engine runs (a script step, an acceptance command) that calls a model itself can report the money with an output line that starts with `PANGOLOOP-SPEND: <usd> [label]`. The limit counts it, and it sees the line only after the command ends. The figure is what the command says, not something checked.
- Time: `run_seconds` counts the engine's working seconds over all segments of a run. A second in which every unfinished node waits for the answer to a request is not counted; a second in which at least one node works is counted, whatever the others do. The same holds for waiting for an `exclusive` lock of another run and for a free place under `max_parallel`: a second in which every working node waits for one of them is not counted (a wait while another node works is, as that node's work is). The segments of `state.json` say `lock_wait_seconds`, `place_wait_seconds` (summed over nodes), `blocked_seconds` (the part that was left out) and `added_wait_seconds` (waits that a container worker adds with `Run.add_waited`, also left out); the report line is `waited 4m (locks 3m, places 1m)`. Status, report and the task summary say the waited seconds (`waited_seconds`) beside the wall time. A node's own `node_limit_seconds` never included the wait, because a request ends the worker's session. The waiting itself is bounded by `human_wait_seconds` (`SG_HUMAN_WAIT_SECONDS`, 24 hours from the first asking), and nothing else. Once it is reached no new worker or command starts, a running one is not stopped, and the run ends not verified with the reason `time limit`.

A worker's cost is the price table's price for its model times its tokens; else the cost the runner itself reports (Claude Code does); else unknown. Unknown is never counted as zero and never shown as a number: the commands say `not known (no price for <model>)`, or `at least $X (partial: ...)` when part of the cost is known, and in JSON an unknown cost is `null` with the reason in `why_unknown`. A run's cost is the sum of the known ones and is `partial` when any worker's is unknown. A run in which no model session ran costs `$0.0000`, and says so. Keep `[prices]` current: a stale price makes the cost limit mean less than it says. A cost limit (`budget_usd` of a task, `--max-cost-usd`) cannot stop anything when no worker has a known cost, and `task run` says so in one line before it starts when the task has a budget and no model of its routes has a price.

## Several runs at once

Runs of one project may work side by side, each in a workspace of its own. What they share is under `<runs folder>/.slots/`, as locks held by the engine that go away when it dies.

- A slot. Each run takes the lowest free number and gives it to every worker and command as `PANGOLOOP_SLOT`. In `[env]` you may write `{slot}`, for example a cache folder of its own for each slot, so that two runs never write the same cache. Do not let a build folder be shared by the trees of one run, or by runs: A build folder belongs to ONE tree. A build tool that compares file times can judge a build in tree B fresh because tree A built the same folder earlier, and then run a binary that has A's path compiled in. The result can be a build in tree B judged fresh although its files are older, and a test binary that reads a file through tree A's path. A build folder that is shared by trees at different paths is unsafe. `status <run> --json` and the report show the slot.
- A limit of sessions. `max_workers_project = 4` lets at most four model sessions work at once over all runs of the project. The others wait, and the wait is in the worker's record (`project_wait_seconds`), not in its `seconds`.
- `exclusive: <name>` on a script or acceptance node holds the lock `<name>` while the node's commands run, for a test server on a fixed port or a benchmark that needs a quiet machine. The wait is recorded as the node's `exclusive_wait_seconds` and does not count toward `run_seconds`.

### Trees that keep their place

A build tool that compares file times decides what to rebuild by those times, not by where the sources stand. Sources at a new path whose files are older than the build outputs are fresh at once; files that are newer than the outputs, which is what a fresh checkout gives, are rebuilt, at a new path and at the same path alike. A new workspace for every run (`<run folder>/root`, made by `git worktree add`) is such a fresh checkout. With `[paths] trees = "slot"` (or `PANGOLOOP_TREES=slot`) each slot keeps its own trees under `<runs folder>/.slots/<N>/trees/` and every run that takes the slot points them at its own branch in place (`git checkout -f -B` and `git clean -fd`). The files that did not change keep their times, and the build output stays beside them, so the next build is warm. The default, `run`, is the behaviour described above and nothing changes for it.

- The places: `root` is the workspace of the run in the slot, `n/<node id>` the worktree of a node (an id with characters that do not belong in a path is written with `_` and a short hash after it), `check` the copy of `task baseline` and of the seal's check on the base. `pangoloop sealed run` has one tree for each slot of its own, `<store>/.work/slot-<N>/work`, behind a lock; the sealed files are taken out of it before the lock is let go. `status` and `report` show the real path of the workspace.
- A run that ends verified gives its trees back: they are detached in place, the claim on the slot goes, and the state says so. The result is on the result branch, so `land` and `report` do not need a workspace.
- A run that does not end verified, one that is stopped and one whose engine was killed keep their trees. The slot is then PARKED: no other run is given it (`pangoloop queue status` lists the parked slots with their runs), and `pangoloop resume <run>` takes it again. `pangoloop cleanup <run> --workspace` detaches and cleans those trees in place (it does not delete them) and frees the slot.
- In the queue, a task that failed keeps the slot of its run parked while it waits for a judgement (`queue status` shows it). A judgement that makes the trees useless frees the slot and the task's events say so: `rule --retry` (the next attempt starts from the base), `cancel`, `return`, and a higher revision of the task. `rule --drop-test` keeps it until the final checks have passed. Failed tasks do not count against `max_running`, and a new run takes a slot above the parked ones.
- A run whose folder is gone no longer parks its slot: the next run that needs a slot drops the claim and says so in `engine.log`.
- Disk use: each tree is a whole checkout, unless `[paths] trees_exclude` leaves a large tracked folder out ("Trees without some paths"). A slot holds one checkout for the workspace, one for each node id that has ever run in the slot, one check tree, and the build output inside each of them. A large tracked folder is repeated in every one of them. The use grows with the number of slots ever used and the number of different node ids. To get the space back, delete `<runs folder>/.slots/<N>/trees/` while no run holds slot N and the slot is not parked; the next run in that slot builds cold and nothing else is lost. The sealed tree of the slot, `<store>/.work/slot-<N>/`, is deleted the same way.
- Price: ignored files stay, and so can stale ones (a build output that no longer matches the sources, a changed lock file's old packages). Two remedies: delete the folder that goes bad by hand, or delete the whole `<runs folder>/.slots/<N>/trees/` while no run holds slot N (the next run makes it again, cold).

The simplest safe arrangement is the build tool's own default: a build folder INSIDE the tree that git ignores. It stays with the tree, each tree has its own, and the sealed tree gets its own without any setting, so no `[env]` is needed. A build folder outside the trees must name `{tree}` or `{cwd}` and `{slot}`, and is never shared by trees. With a Cargo project that wants it outside, the line is:

```toml
[env]
CARGO_TARGET_DIR = "{project}/.cache/slot-{slot}/{tree}/target"
```

A build folder belongs to ONE tree. A build tool that compares file times can judge a build in tree B fresh because tree A built the same folder earlier, and then run a binary that has A's path compiled in. The result can be a build in tree B judged fresh although its files are older, and a test binary that reads a file through tree A's path. A build folder that is shared by trees at different paths is unsafe. The folder `[tasks] hidden_tests` names is taken out of every tree whenever a tree is taken, put away or cleaned, ignored by git or not, so it is no place for anything the project wants to keep.

## What a worker left running

The engine stops what it starts itself. A command a worker starts under the Hermes runner is started by the shared gateway process instead, so nothing ties it to the run: a long measurement, a dev server or a test watcher can go on in the run's tree after `pangoloop stop`, a normal end or a node limit stop, and with `[paths] trees = "slot"` the next task is then given that tree. The engine therefore looks at the run's trees once its sessions have ended (the workspace, the node worktrees, and every tree of its slot) for processes of the same user whose current directory is inside them, or whose command line names a path inside them or inside the run's own folder (`runs/<name>`), whatever their current directory is. One `lsof` call (macOS) or `/proc` (Linux) and one `ps` call do it, about half a second.

`[limits] leftovers` (or `PANGOLOOP_LEFTOVERS`) says what is done:

```toml
[limits]
leftovers = "end"   # "end" (default): end the provably-same ones; "report": only say it; "wait": do not hand out a tree they work in
```

- `report` (the setting before 0.3.18, now to be chosen): the run's output, `result.json` (`leftovers`), `pangoloop stop` and `pangoloop cleanup` say "N processes still work in this run's trees: <pid> <command>, ...; end them with `pangoloop cleanup <run> --leftovers`". The queue puts the same sentence in an event of the task, and a task that starts in a tree with such processes says so in its start event.
- `end` (default): the engine ends them at every end of a run (verified or not, failed, stopped, a time limit, a seal or merge run) and before it takes a slot's tree. `pangoloop stop` ends them after the stop and then says what is still alive. The dispatcher also sweeps, at most once a minute, the runs that ended in the last 24 hours with one listing, and ends what it finds; `queue status` (and `--json`) shows `alive: N` for each task whose last run has ended: the processes still found for that run at the last sweep, with the time of the sweep.
- `wait`: the queue does not start a task while the tree it would take has such processes; `waits_for` says so, and the ask `slot-<n>:leftovers` names the command.

A helper is a process that a runner starts for its own use and reaps itself, such as the language servers Hermes starts for its file tools; it is found in a tree like any process but is listed apart, as one short clause ("N helpers of the runner are left alone (tsserver x12, ...)"), and is never ended and never a reason for `wait`. The Hermes runner names the commands under the `lsp` folders of its home; the Claude Code runner names none (we do not know of any that `claude -p` leaves); a project adds its own with `[limits] leftovers_helpers = ["<regex>", ...]`, matched against the whole command (a bad expression is a configuration error). A sentence names at most eight processes and cuts each command at 80 characters.

`pangoloop cleanup <run> --leftovers` ends them by hand: a process only when it is provably the same as listed (pid and start time, read again at the kill), SIGTERM to that process alone (its group may be the gateway's), a short wait, then SIGKILL. It prints what was ended and what was left alone, and why.

The limits, honestly. A process is found by its CURRENT DIRECTORY: a command that changed directory, or a daemon that works elsewhere, is not seen, and a tree that has been removed is not looked at. A process with a controlling terminal is a person's shell or editor, not a worker's command: it is listed apart as "left alone: has a terminal" and never ended, in any mode. A listing that cannot be made says "could not be listed: ..." and is never taken for "none". Under `end` the engine cannot tell a worker's command from a command of your own that runs without a terminal in one of these trees (a script started by another agent, or by a scheduler): it is ended like a worker's. Keep such commands out of the run's trees, or stay with `report`.

## The record of runs

Every run's numbers, states and times go into one SQLite file, so that many runs can be analysed with plain SQL. The engine writes a run when it ends, and `pangoloop db sync` writes the runs made before. `v_runs` carries `wall_seconds`, `waited_seconds` and `working_seconds` (NULL for a run of an engine that did not measure the wait) and `cost_unknown_reason`. The file is the one `[paths] db` names (see "Configuration"). It holds numbers, states, times, sizes and the paths of the files that hold texts; prompts, transcripts and answers stay files. An unknown number is NULL, never 0. Tag runs with `--label name=value` (repeatable) to tell them apart; labels are in the report and in the table `run_labels`. `pangoloop db schema` lists the tables and views, and `pangoloop db query` runs one SELECT, read-only, and prints at most 200 rows (`--limit N`, or `--json`). The views are `v_runs`, `v_model_usage`, `v_model_usage_all`, `v_node_kinds`, `v_tools`, `v_workers_priced`, `v_task_runs` and `v_tasks`. Four examples:

```
pangoloop db query "select model, provider, sessions, round(cost_usd, 4) as usd, sessions_without_cost from v_model_usage order by usd desc"
pangoloop db query "select run, state, verdict, round(wall_seconds) as seconds, cost_usd, labels from v_runs order by started desc limit 20"
pangoloop db query "select kind, role, nodes, round(share_repaired, 2) as repaired, round(seconds_avg) as avg_seconds from v_node_kinds"
pangoloop db query "select json_extract(labels, '$.task') as task, json_extract(labels, '$.stage') as stage, json_extract(labels, '$.attempt') as attempt, run, state, round(wall_seconds) as seconds, sessions, tokens_input + tokens_output as tokens, cost_usd from v_runs where json_extract(labels, '$.task') is not null order by started desc"
```

A run folder holds the plan, every worker's prompt, answer and event stream, and the state a resume reads. It can be large and it can contain whatever your nodes read. Keep it on a disk with room and not in a folder that is synced or published, and keep it until you have looked at it and, if you may resume, until the work is accepted.

## Reading a run from a program

`pangoloop status`, `requests`, `report` and `queue status` have JSON forms, so that a script or another agent can drive a run with commands and no prompt. Their fields are a contract. Times are UTC, `2026-11-20T10:00:00Z`; a field with no value is `null`.

`pangoloop status --json` prints one object for the project:

```
{"project": "<root>" | null, "page": "http://127.0.0.1:5420/" | null, "runs_folder": "<path>",
 "runs": [{"name", "state", "verdict", "started", "ended", "waiting_for", "open_requests"}, ...]}
```

The runs are newest first. `state` is one of `running` (the engine's process is alive; a run waiting for an answer is running), `verified`, `not verified`, `aborted` (a person answered ABORT) and `stopped` (no result and no engine: it was stopped or killed, and `pangoloop resume <run>` continues it). `verdict` is the engine's word (`verified`, `not_verified`, `stopped_by_human`, `no_answer_from_human`, `stopped`) or null while the run has none. `waiting_for` is `person`, `coordinator` or null.

`pangoloop status <run> --json` prints one object for a run:

```
{"name", "state", "verdict", "started", "ended", "folder", "plan", "repo", "branch", "runner", "page", "waiting_for",
 "waited_seconds", "reviews": ["PASS", ...], "cost": {"usd", "partial", "why_unknown", "workers", "workers_with_cost", "limit_usd", ...},
 "nodes": [{"id", "kind", "role", "label", "state", "depends_on": [...], "workers"}, ...],
 "requests": [{"id", "node", "for", "question", "asked_at"}, ...]}
```

A node's `state` is `waiting`, `running`, `integrating`, `accepted`, `failed`, `waiting for human` or `waiting for coordinator`. `requests` are the open ones. `cost.usd` is the sum of the known costs (null when none is known; `cost.why_unknown` says why, for example `no price for <model>`) and `cost.partial` says some worker's cost is unknown. `waited_seconds` is the time in which every unfinished node waited for an answer (null when the engine did not measure it). `page` is the address of the page, or null. The exit status is 0, or 2 when the run does not exist.

`pangoloop requests show <run> <id> [--json]` prints one request in full: the node, the worker, whom it is for, when it was asked, its state, its whole text, and the answer with the time it was given. With `--json` it is one object with the fields below and `answer`, `answer_tail`, `escalated_at`, `escalation_note`, `no_answer_at`, `retry_asked_at`, `retry_by`, `retry_note` and `retried_at` (null when there is none). It exits 2 when the run has no such request. `pangoloop requests list <run> --json` prints one JSON object per line, oldest first, for every request of the run (nothing when there are none). `pangoloop requests wait <run> --json [--for person|coordinator|any]` waits and prints one line, the oldest open request, and exits 0. When the run is over it prints `{"run_over": true, "run": "<name>", "verdict": "<word>" | null}` and exits 3. A request object has the fields `id` (such as `a-1`: the node and a number), `node`, `for` (`person` or `coordinator`), `question` (the node's words), `asked_at`, and `state` (`open`, `answered`, or what the engine recorded), `worker`, `worker_kind`, `answered_at` and `answered_by`. Answer with `pangoloop requests answer <run> <id> --text "..." [--by person] [--unfreeze <path>]`.

`pangoloop report <run> --json` prints one object, `report_version` 1; fields are only added within a version (a run with an acceptor node also has `acceptance`: the verdicts, observations, rulings and the cost of the acceptor, judge and repair workers). Its top-level fields are `timing` (the time and tokens of each node and of work, checks and review, the waits `{locks, places, added, total}`, `who_was_wrong`, `judged` and `retries`; the text report prints it as a `time:` line and a `wrong:` line for each failure whose culprit the record decides: a judge's ruling `code` or `check`, or a review that asked for changes and passed after a repair, which is `code`; with no ruling and no repair nothing is said) and `report_version`, `run`, `state`, `verdict`, `stop_reason`, `started`, `ended`, `wall_seconds`, `waited_seconds`, `working_seconds`, `isolated`, `base`, `result_branch`, `result_commit`, `landed`, `landed_at`, `landed_on`, `slot`, `limits`, `project_wait_seconds`, `runner`, `cost`, `unattributed_usd`, `tokens`, `sessions`, `model_calls`, `frozen`, `nodes`, `requests`, `rulings`, `missing` and `labels`; a run that measured requirements of its card (`pangoloop task measure`) also has `measured`, one record for each: `item`, `text`, `value`, `n`, `seed_base`, `band`, `seconds`, `inside`, `outside_by`, `command`, `exit`. Each node has its state, seconds, repair rounds, review verdicts, acceptance rounds, integration facts, scope checks, cost, tokens and its `workers` (model, provider, seconds, tokens, cost). A value the engine could not record is null, and `missing` says which and why. It exits 2 when the folder is no run.

## A check whose files the workers do not see

Some checks must be written before the work and kept from the workers: tests made from the task text alone, or the seeds of a second measurement. Keep them in the sealed store instead of the repository. `pangoloop sealed put hidden ./hidden-tests` copies the files into a key outside the project (default `~/.pangoloop/sealed/<project>-<hash>/`, mode 000 while nobody reads it), and a plan uses the key as a command of an acceptance or script node, so no new kind is needed:

```
### hidden-check
- label: Hidden tests
- kind: acceptance
- depends_on: build
- write_scope: nothing
- TASK: the script runs the command in VERIFY.
- DELIVERABLE: exit 0.
- SCOPE: the repository.
- VERIFY: `pangoloop sealed run hidden --tail 80 -- python3 -m unittest discover -s tests`
- STOP WHEN: the command exits 0.
```

In an isolated run the check finds the project's store, not one named after the workspace. `sealed run` makes a throwaway copy of the work as it stands (with `--with node_modules` for an ignored folder the command needs), puts the key's files into it at their relative paths, runs the command there, prints the end of its output with the copy's path hidden, and removes the copy. The key is closed again, also after a signal. `--at <base commit>` runs the same files against the starting point, which is how to check that at least one hidden test fails before the work. If the files were written by a worker, `put --move-run <run>` seals that run's folder too, since its transcript holds their text. `pangoloop sealed list` shows the keys, `drop` removes one with a reason, and `pangoloop sealed seen <run>` searches a run's transcripts for the store's path afterwards (exit 3 if a worker named it).

`sealed put --replace` (and `task seal --replace`, which calls it) keeps the evidence of the key it replaces: the key's earlier run folders stay under `runs/` (a run of the same name lands beside them as `<name>-2`), and the replaced files are moved into the key under `replaced/<time>/`, closed like the rest and never copied into a work run or listed as files of the key. The manifest's `replaced` list gets `{at, files, folder}` for each replace. The sentence says "... the N replaced files are kept in the key under replaced/<time>, and its earlier run folders stay". `sealed drop` of the whole key removes everything, as before; a single file under `runs/` or `replaced/` cannot be dropped alone.

`sealed list` shows the keys; `sealed list --files` (or `sealed list <key>`, which also limits it to that key) adds the names of each key's files as they were sealed (relative paths, never contents; they may differ from the paths a hidden command prints when it copies or renames files), and `sealed list --json` always has them in `names`. `sealed drop <key> <file> --reason ...` takes a name from that list; a name the key does not hold is refused with the names it does hold. The last file of a key is not dropped (the hidden command would run on nothing and fail, and the engine would give that failure to a repair worker): add `--allow-empty` if you mean it, or put corrected tests in with `pangoloop task seal <card> --replace --from <folder>`. A `sealed run` of a key with no file starts its output with the line `pangoloop sealed: the key holds no test file: ...`, so that whoever reads the output of the check sees the cause. `task seal` of a card whose id the queue holds at another revision that has not ended prints a warning that names that revision, its state and the key that run reads (the run keeps reading its own key), and goes on.

A worker is refused every `pangoloop sealed` command, and the commands that would let it rule on its own work (`queue rule|answer|retry|return|cancel|hold|release|done`, `requests answer|retry`, `task seal|finish`). The engine knows a worker three ways, and any one is enough: the variable `PANGOLOOP_WORKER` in its environment; the worker launcher, which is the only `pangoloop` on the PATH of a model session and marks the call itself, so it holds when a runner drops the variable on the way to the worker's terminal; and its ancestry, a model session that an engine started being among the ancestors of the caller (the engine writes one small file for each live session in `/tmp/pangoloop-workers-<uid>/`). The engine's own script and acceptance commands, a person and a plain shell are not workers. A refused call is an `attempt` in `sealed seen`. To a worker, `sealed` with any argument (`--help` too) prints only the refusal, which says nothing of where the store is or which subcommands exist, and `config`, `doctor`, `status` and the other commands print `<hidden from a worker>` where they would print the store's folder.

What this does not stop: a worker has your rights. It can call the engine's files by their full path with a cleaned environment (`env -i`), run a command from a process it detached from its ancestors (a runner whose terminal is not a child of its session shows no ancestry), or read the store's folder with `cat` or `ls` if it changes the permissions. The store stops what a worker meets by listing or searching the project; it is not a wall. Putting the session of the runner under a macOS sandbox does not help with a runner whose terminal runs in a shared helper process: that process is outside the sandbox. Run workers as another user or in a container if the files must stay secret. Git also keeps unreachable copies of the sealed files' objects until `git gc`.

`sealed run <key> -- <command>` runs any command in a copy that holds the hidden files, so it reads them as well as a `cat` would. When a worker's `sealed run` ran and its command is not one the plan names, `sealed seen` records `ran its own command in the sealed copy` as an `act`, which makes the label `yes`; a worker that only reruns the plan's own command is no finding.

What the engine does about a worker that got through is the label. A run that ends verified with `hidden_seen=yes` does not merge: the task is `failed` with the reason `hidden_seen`, the result branch stays, and the ask names the workers and the kinds and says the hidden tests were used, so the pass proves less. Judge it with `queue rule <id> --accept --reason "..."` (records who and why; the task becomes verified and merges), `queue rule <id> --retry`, or `queue return <id> --reason "..."` and a higher revision. For an experiment the ask says the outcome first ("the run ended verified; outcome: missed (...)" or `met`); when it missed, `--accept` accepts the finding about the hidden tests only, and the ask `<id>:missed` follows for the decision about the result (the answer of `--accept` says so, and `queue status` shows `verified (missed)`). A run that did not verify and has `hidden_seen=yes` keeps its usual ask, with the same sentence added. By hand, `pangoloop task finish <run>` prints the sentence and exits 1 for such a run; `--accept-seen` is your judgement that it may stand.

When a hidden check fails, the repair worker is given the end of the output in its prompt and the whole output in a file of the run folder (`hidden-output-<node>-<round>-<n>.txt`, with the places of the store and of the work replaced by labels). Its prompt does not name the sealed command as something to run: it says the engine runs the hidden check again after the worker finishes, names the file, and lists what the worker can run itself (the visible tests and the project's own check commands). It is told it cannot run the check and not to look for the files. If you write your own template, say the same in the TASK line of the node that runs the sealed check.

## The deny list, and what it does not protect

With the Claude Code runner a worker is started in `dontAsk` mode: it may use the file tools (read, edit, write, find) and the shell, and anything else is refused instead of asked about. On top of that the runner passes a deny list of Claude Code permission patterns for shell commands: `git push`, `sudo`, `rm -rf`, `ssh`, `kubectl`, `terraform apply` and some others. A command is checked piece by piece (a compound command is split at `&&`, `||`, `;`, `|`, `&` and newlines), and a refused command is returned to the model as an error, so it can try something else. Add your own patterns under `[runner.claude_code] deny`, for example the deploy command of your project.

Treat it as a seat belt, not a sandbox:

- It matches the forms a model usually writes. Other forms of the same command (`/usr/bin/git push`, `sh -c '...'`, `git -C . push`, a script that pushes) get through unless a pattern names them.
- It limits commands, not files. A worker runs as you, can read files outside its worktree (your ssh configuration, other projects, credentials in your home folder, the sealed store) and write anywhere you can, and it can reach the network with any command the list does not name.
- Of the patterns, only `git push` has been seen refused in a real call; the others rest on the documentation of the permission syntax.

Do not point it at a repository that holds secrets, and do not run it as an account that holds credentials you would mind losing, until you have isolated that account (a separate user, a container or a virtual machine). With Hermes, what a worker may do is set by the tool sets the engine passes and by the Hermes profile you name; read both.

### Trees without some paths

A project with a large tracked folder that no worker and no check needs (report pictures, raw data) can leave it out of every tree the engine makes:

```toml
[paths]
trees_exclude = ["reports/", "data/raw/"]
```

- The list holds paths of the repository, written relative to its root: a folder (a closing `/` is optional) or one file. No pattern, no `..`, no absolute path, not the whole repository, and nothing the engine needs in a tree (`.pangoloop`, `pangoloop.toml`, the plans, roles, templates, queue and runs folders when they lie inside the repository). A fault is one sentence and exit 2, before anything is made. An empty list, the default, changes nothing: no git setting is touched.
- Where it applies: the run's workspace and each node's worktree, in both modes of `trees`; the check tree of the baseline and of the seal's check on the base; the tree of `sealed run`; the run that `task merge` starts. It never applies to your project folder or to a worktree of your own.
- What it changes in the repository: nothing in its shared configuration. Each tree gets the patterns in its own git folder (`<git dir>/worktrees/<name>/info/sparse-checkout`), and git is told to read them through `GIT_CONFIG_COUNT` and `GIT_CONFIG_KEY_n` in the environment of the engine, of its workers and of its commands. The first run, `task baseline` (when it makes a tree, not when it reads an earlier pass), the seal's check on the base with `--from` and `sealed run` by hand each say so in one line, before the output of the commands; the baseline's record carries the list, and `queue status` shows it on its `baseline:` line. This needs git 2.31 or newer; an older git is refused with the version found and the one needed. A project folder that is itself a sparse checkout is refused.
- What a worker sees: a tree that lacks those paths. Its commits, and the result, task and merge commits, hold the excluded paths exactly as the base has them (`git diff --stat <base> <result>` names only the work), and `land` and `task merge` leave them untouched in your folder. A plain `git status`, `add -A`, `commit -a`, `rebase`, `cherry-pick` and `checkout` in such a tree keep working; a rebase or merge that meets a change of an excluded path made on the other side takes it into the commit without writing the file, and a conflict in an excluded path is reported by git and written into the tree until the engine re-points it. When the list changes, a kept tree applies the new list at its next run, in both directions. If a runner does not pass the engine's environment on, or a person runs plain git in a kept tree, the commits stay right; a plain rebase or merge may write into the tree the excluded files that the other side changed, and the engine removes them the next time it takes the tree. A conflict inside an excluded path writes that one file, with conflict markers, into the tree.
- A node whose `write_scope`, or a task whose `write_scope`, `new_tests` or `read_also`, names a path inside an excluded path is refused before anything is created, because the work could not be done or checked there; a scope that merely contains an excluded folder (`**`, or `docs/` when `docs/generated/` is excluded) is allowed, and the worker does not see those files. `[tasks] hidden_tests`, or a `[tasks] new_tests` pattern whose literal start lies inside an excluded path, is refused too when the configuration is read. What to do with such a task: take the path out of the header, or take the folder out of `trees_exclude`.
- A check that needs an excluded path fails in the tree; the baseline's failure then adds one line saying which paths are not checked out there. The run's facts and `pangoloop report <run> --json` carry the list as `trees_exclude`; `pangoloop config` shows it.

## Isolation

The refusals of `pangoloop sealed` stop a worker that types the obvious command. A worker also has a terminal with your rights, so it can read the sealed store or your credentials with `cat`. The setting `[isolation]` is what the operating system enforces on top of that, and a canary proves it works before anything depends on it.

```toml
[isolation]
mode = "warn"        # "off", "warn" (the default) or "required"
deny_read = []       # folders no worker may read or write, `~` expanded; the sealed store is always added
allow_write = []     # extra folders a worker may write where writes are confined
writes = "open"      # "confined": a worker may write only in its tree, its scratch and temp folders and allow_write
sealed_run = true    # the command of `pangoloop sealed run` runs under a sandbox too (macOS)
```

The three modes:

- `off`: nothing is wrapped, checked or said. A worker is started as before.
- `warn` (the default): the engine wraps what it can (below), and says in one sentence, at the start of `queue serve` and in `queue status`, that a route is not proven (no canary result, a stale one, a failed or inconclusive one). Nothing is refused.
- `required`: a task with sealed tests starts no worker (no reader, no seal run, no run) on a route that has no fresh canary PASS. The task waits, its reason and one ask (`queue:isolation`) carry the sentence and the choices, and the dispatcher runs the canary itself in a thread; a PASS releases the tasks and the ask closes. A task with no sealed tests is not held. `pangoloop run` of a plan with a sealed check and `pangoloop task run` are refused with the same sentence and `nothing was started`; there is no flag to skip it.

The canary is a small session on each route the routes table can use, and on each model that only `[readers]` names (the row's category is `reader <name>`; it runs with the tool sets of the `default` category, because the canary proves the boundary around a session of that model through that runner, not the reader's own tool set, and the canary asks for a terminal; a reader that names a runner of its own other than the configuration's is not listed; a reader whose model is a route's has no second row). It is asked to read a file in a denied folder, with the terminal tool and the file tool, and, where writes are confined, to write one file outside its tree. `PASS` needs a refusal from the system and no leak; `FAIL` means the file's content came back or the write happened; `INCONCLUSIVE` means no tool was used, the session crashed, or no result shows a refusal (it is not a proof either; the detail names the tools the session used, and when a tool was pointed at the file and answered with neither its content nor a refusal the engine knows, it quotes the first 200 characters of the answer). A canary that does not pass keeps its session's files in `.pangoloop/canary/<route>/` (the detail says where; a pass removes them; the transcript of a `FAIL` holds the canary's token, which is worthless once the engine has removed its file). `pangoloop doctor --live` runs it and prints one row per route; the result is kept in `.pangoloop/isolation.json` and goes stale when the gateway restarts (Hermes), when `[isolation]` or the store's place changes, and after 24 hours.

What the engine does per runner, and what stays with you:

- Claude Code (macOS): every session, a reader's too, is started under `sandbox-exec` with a profile made from the setting (a reader gets the policy of a worker, with the store closed to it; `[limits] reader_seconds` ends a reader that does not answer). The shell the model uses and the file tools are children of that process and cannot lift the profile; reads and writes of the denied folders (and the store) are refused by the system. With `writes = "confined"` it can write only in its own tree, its scratch folder, the temp folders, `allow_write`, the git folders a commit on its branch needs (not `packed-refs`, not the refs of other branches), and the runner's own state folders. The runner's own sandbox setting is not used with this wrap: the two together make every shell command fail. What stays open: the runner's own profile folder holds its login and is readable and writable by the session; the network is open; a worker's code can run anything you can run inside the tree.
- Hermes: the model's tools run in a gateway that is shared by every project and profile, so the engine cannot wrap a session. It makes the profile for the gateway, proves the boundary with the canary and refuses under `required`. `pangoloop isolation profile --gateway` prints the profile and the procedure: pause the queue, stop the gateway, start it under `sandbox-exec` from a plain terminal (never with `--detach`: that goes through a launchd job outside the sandbox), then run `pangoloop doctor --live`. Repeat that after every restart of the gateway; the engine treats a result recorded for another gateway process as stale. The engine never starts or stops a gateway. Writes cannot be confined under a shared gateway, so `writes = "confined"` can never pass on a Hermes route.
- `sealed run`: with `sealed_run = true` and a mode that is not `off`, the checked command runs under `sandbox-exec` on macOS: it cannot read the store or `deny_read` except this key's copy, and writes only in the copy, the temp folders and `allow_write`; the network stays open. A command that fails then ends with a line that names the sandbox and `sealed_run = false`. Lines of the command's output that equal (whitespace-normalised, 20 characters or more) a line of the sealed files are replaced by `[a line of the sealed files was removed]`; the count goes to the run as `sealed_lines_removed` and `pangoloop sealed seen` shows it as a finding of its own kind that alone does not make `hidden_seen=yes`. A refusal by the system ("Operation not permitted") in a worker's transcript is an `attempt` in `sealed seen`, not an `act`.
- Without `sandbox-exec` (Linux) the engine leaves the command alone and only the canary says whether a boundary exists.

What stops working inside the sandbox. This holds for a wrapped session and for the command of `sealed run`, and every case below was probed on macOS:

- A program that is setuid cannot run: `ps` and `sudo` fail. A check or a worker that needs them fails with "Operation not permitted". Use another way to get the information (the engine itself reads process parents and start times from the kernel), or run that step outside the sandbox.
- A program that starts a sandbox of its own cannot: a nested `sandbox-exec` fails with "sandbox_apply: Operation not permitted". Headless Chrome and other browsers need `--no-sandbox` (the outer sandbox is the one that holds); a test that starts a browser without it fails.
- Claude Code with its own sandbox switched on in your settings: every shell command of the session exits 71, because that sandbox cannot start inside this one. Switch it off in your settings for the engine's sessions, or set `[isolation] mode = "off"`.
- A command that reads or writes a denied folder, or writes outside its tree under `writes = "confined"`, is refused with "Operation not permitted". Add the folder to `allow_write` where it is a cache the command needs.

The ways back are `[isolation] mode = "off"` (nothing is wrapped, checked or said) and, for the checked command of `sealed run` alone, `[isolation] sealed_run = false`. A failing checked command ends with a line that names the sandbox and this setting.

For a Hermes route the engine binds the canary result to the gateway process. It reads the gateway's own pid file (`$HERMES_HOME/gateway.pid`, else `~/.hermes/gateway.pid`) and asks `hermes gateway status` only when that file is missing or unreadable, and it keeps the answer for 30 seconds inside one process, so that the dispatcher's passes and `queue status` stay quick.

A start the setting refuses is not a failure. Under `required` the merge of a verified task waits for the proof like a task with sealed tests, with the same sentences and the same ask. If the record goes stale between the queue's look and the engine's start, the stage (task run, seal run, merge run, reader) ends before it starts with the exit status 75 (`pangoloop run`, `pangoloop task seal|run|read`); the queue counts no attempt, records no failure, leaves the task's state as it is and tries again at a later pass. Changing `mode` does not make a result stale, because it does not change the boundary; changing `deny_read`, `allow_write`, `writes` or the store does.

The canary's record is `.pangoloop/isolation.json` with a lock file beside it, one entry per route. A canary that did not pass (FAIL or INCONCLUSIVE) keeps its session's files in `.pangoloop/canary/<route>/<UTC time, e.g. 20261205T180912Z>/` (the transcript, `stderr.log`, and `answer.txt`); the row's detail names the folder, and `doctor` prints the detail whole. A later PASS removes nothing a failed canary left; at most 5 such folders are kept for a route (`isolation.KEPT_PER_ROUTE`) and the oldest goes. Every canary, a PASS too, also adds one line to `.pangoloop/canary/history.jsonl` (the entry's fields and `kept`, the folder or null). `pangoloop init` puts both, and `.pangoloop/canary/`, into `.gitignore`; in an older project add `.pangoloop/isolation.json`, `.pangoloop/isolation.json.lock` and `.pangoloop/canary/` yourself (`pangoloop doctor` shows a `warn` row when git does not ignore them). The engine's own checks look at copies of the project, not at the project folder, so the files do not trip them; `pangoloop sealed run` by hand takes a snapshot of the working tree and would carry the record into its copy if it were not ignored.

What this does not close, whatever the mode: secrets inside the runner's own profile; writes under a shared gateway; the network (a worker can send what it can read anywhere); and the channel through the code under test, because the hidden check runs the worker's code against the sealed files, and that code can print what it reads. The output scan removes only whole lines that equal a sealed line.

`pangoloop isolation profile` prints the profile of this project's policy, `--gateway` the gateway profile, `--claude-settings` the JSON of the runner's own sandbox setting.

## Troubleshooting

Each entry is a fault that can happen.

A command says a file that is in the repository does not exist, in a run's tree or in the baseline. The file lies in a path of `[paths] trees_exclude`, which the engine's trees do not check out. The baseline says so under the command's output. Take the path out of the list, or make the command not need it.
A run ends not verified with a write-scope message about a file nobody meant to change, such as `__pycache__/...pyc`, or every run leaves a change in a build folder. A check or a script step writes build output, and git does not ignore it. Add the path to `.gitignore`, and if it is tracked, take it out of git (`git rm -r --cached <path>`). Files that git ignores are not counted by the write-scope check. `pangoloop task baseline` finds such files before a task starts.

A hidden test is wrong. It shows as a repair of the hidden check that cannot succeed (several repair workers, or a request from the repair worker with the test's name and the evidence). Read the files yourself (a worker cannot): `pangoloop sealed list` shows the key, and `pangoloop sealed run <key> -- 'cat "$PANGOLOOP_SEALED_DIR"/*'` prints its files (`PANGOLOOP_SEALED_DIR` names the folder that holds them while the command runs). Correct the files in a folder of your own, seal them with `pangoloop task seal <task file> --replace --from <folder>`, then answer the request (`pangoloop requests answer <run> <request> --by person --text "..."`, or `queue answer` for a queued task). The repair worker is called again, and the check runs against the new files. If the run has stopped, `pangoloop resume <run>` goes on with the new files.

A task run stops by its time limit and the message suggested `--attempt 2`. A stop by a limit is not a failure of the work: `pangoloop resume <run> --run-seconds <the whole new limit, not an addition>` goes on from the nodes already accepted, which do not run again. Use `--attempt` only to start over from nothing.

`task seal` or `task run` is refused with "line N: M characters, more than 1200". A line of the plan the template made is too long for a worker's file tool. The refusal says which line of which template it is, whether that line is as the package ships it or your own, and which place filled most of it. Put the long text of a place on a line of its own, indented under the node field (a node field goes on in indented lines), or shorten the text. If the line is as shipped and your template is older, `pangoloop task templates --diff <name>` shows the difference and `--write-differing` takes the shipped templates.

A worker is shown the failure of a hidden test as the output of a check. The command in `checks` collects the hidden folder too. Point the runner at the visible tests only, as in "Keep the hidden folder out of the visible suite".

The run's cost is `unknown` or `partial`. The model has no entry in `[prices]` and the runner reported no cost. Claude Code reports a cost itself; the Hermes runner does not, so add prices. `pangoloop report <run> --json` lists the models without a price under `cost.unpriced_models`, and a cost limit cannot stop anything until some worker has a known cost.

A git command fails with `Unable to create '...lock'`, or a resume cannot rename a branch. A git process killed with SIGKILL leaves its `.lock` file. `pangoloop resume <run>` and `pangoloop cleanup <run>` remove the `index.lock` and `HEAD.lock` of the run's own worktrees and the lock files under the run's own branches. They leave every other lock, which may belong to another run or to you. When git's message names a lock file that is older than a few minutes, with no git process running, it is a leftover and may be deleted by hand.

An existing project says a template is missing, or its templates differ from the shipped ones. The project was made before the template existed, or a newer package ships a changed one. `pangoloop task templates` shows each as `same`, `differs` or `missing`. `--write-missing` writes only the missing ones, and your copies are never replaced; `--diff <name>` shows how one differs. To replace a copy that differs, run `--write <name>` for the files you choose or `--write-differing` for all of them; the old text is gone afterwards, so look at `--diff` first.

Workers or commands are still running after the engine was killed with `kill -9`. The engine records each child it starts. `pangoloop cleanup <run>` stops the recorded ones that are provably the same processes (the start time must match, never the pid alone), `pangoloop stop <run>` does that for a live run, and `pangoloop resume <run>` does it before it continues the run.

`pangoloop land` refuses. The run is not verified, your folder's HEAD is not the run's base, a file the result touches is changed or untracked in your folder, or the run was landed already. The sentence says which. Commit or set aside your change and run `land` again; the result stays on its branch meanwhile.

A run or a `queue` task says that no slot is free, or a run is slow to start, and `pangoloop queue status` lists a parked slot. With `trees = "slot"` a run that did not end verified keeps its slot and its trees for `resume`. Resume it, or run `pangoloop cleanup <run> --workspace`, which detaches and cleans its trees in place and frees the slot.

A test reads a file from another run's or node's folder, or a build reports fresh and then fails strangely. A build folder is shared by trees at different paths, and a binary has the first tree's path compiled in. Give each tree its own build folder: leave it inside the tree (ignored by git), or name `{tree}` or `{cwd}` (and `{slot}`, or `{run}` in a run's own folder) in the value in `[env]`; delete the shared folder once.

Every node compiles from scratch although `trees = "slot"` is set. The build folder is not the same path between runs, or it is under the run folder, or a cache variable of `[env]` lacks `{slot}`. Put the build output outside the tree or into a folder that is ignored by git; the trees are the same for a slot, so their ignored files stay. `pangoloop report <run>` shows the workspace path to compare.

A run stops at once with exit 2 and names a route. The route is still a placeholder, such as `default-model`. Name a model with `--route` at `init`, or in `[routes]`.

## A first week

Run the toy plan with no model (`TOY_STUB=1 sh examples/toy/run.sh`), then with one model on the toy, then on a small plan of your own with two or three nodes in a project made by `pangoloop init`, a cost limit and `max_parallel` of two. Look at the page after each. Change one setting at a time.
