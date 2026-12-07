# Pangoloop

Pangoloop runs a plan as a graph of coding-agent sessions: a script with no model in it starts each node in its own git worktree, runs the checks, and sends the whole change to an independent reviewer.

![The page of a run of the demonstration plan: five nodes accepted, a graph, a timeline with the coder, test-writer, script and reviewer in their colours](docs/img/view.png)

![The overview of the queue page: five of twelve tasks merged, two running, one writing hidden tests, one being read, one open question for the person with the command that answers it](docs/img/queue-page.png)

## What you need

- A git repository with at least one commit. That is the project; `pangoloop init` adds a `pangoloop.toml` to it.
- Python 3.11 or newer, and `git`. The package has no other dependency.
- For a real run, one agent program that is installed and logged in: Claude Code (the `claude` command) or Hermes. The first run below needs neither.

## Install

The engine is one command on a machine, installed once and upgraded on purpose:

```
uv tool install git+https://github.com/albedoweb/pangoloop@v0.3.21
pipx install git+https://github.com/albedoweb/pangoloop@v0.3.21
```

From a local checkout: `uv tool install <path to a checkout>`. `pangoloop version` should answer, and `pangoloop version --json` says where the running package was loaded from. `pangoloop doctor` checks a project's set-up before work. `docs/SETUP.md` says why a project should not be run through `PYTHONPATH` from a tree someone is changing.

## Your first run

A stand-in for the model plays the workers, so this run costs nothing and writes no real code. It shows that the wiring works on your machine. The files of the toy project come from a clone of this repository (`$CLONE`):

```
git clone --branch v0.3.21 https://github.com/albedoweb/pangoloop && CLONE=$PWD/pangoloop
mkdir demo && cd demo && git init -b main
cp $CLONE/examples/toy/files/*.py . && echo '__pycache__/' > .gitignore
git add -A && git commit -m "toy calculator"
pangoloop init --preset claude-code-only
cp $CLONE/examples/toy/plan.md .pangoloop/plans/toy.md && git add -A && git commit -m "pangoloop project"
export PANGOLOOP_CLAUDE_COMMAND=$CLONE/examples/toy/stub-claude STUB_LOG=$PWD/.pangoloop/runs/stub.log
pangoloop run toy --detach --view
pangoloop status
```

`status` says `running`, then `verified` after a few seconds, and the printed address opens the page. The verified work is one commit on the branch `pangoloop/<run>/result`; `pangoloop land <run>` puts it into your folder as an uncommitted change. For a real run, leave out the two `export` lines (the second one names the stand-in) and name your models: `pangoloop init --preset claude-code-only --route default=<model> --route review=<another-model>`. `docs/SETUP.md` goes on from here: your own plans, tasks from files, the queue and every setting.

## What it gives

- A plan run as a graph. A node starts when the nodes it depends on are accepted, in its own git worktree inside a workspace of the run, so your working folder is not touched until you land the result. Scripts run the acceptance commands, and a reviewer that is another model than the coder reads the whole change. A node that is blocked stops and asks, and the answer becomes a ruling that every later node reads.
- Several runs at once in one repository, each in its own workspace, with locks for the resources they share.
- Tasks from files. A task is one Markdown file (goal, numbered criteria, constraints). Hidden tests are written from it and kept where the workers do not look, the work and the checks run in an isolated run, and one verified commit lands on a branch of its own.
- A queue that merges. `queue serve` is a dispatcher with no model: it reads, seals and runs many tasks side by side, never two with overlapping write scopes, and it merges the verified ones one at a time.
- A record of every run in one SQLite file, so that many runs can be compared with plain SQL: `pangoloop db query "select run, state, cost_usd from v_runs"`. `pangoloop db sync` writes the runs made before the record existed, and `--label name=value` on `run` tags a run.
- A small local web page that shows the runs and the queue live (a task's own page is in `docs/SETUP.md`, "The page"), and a skill, so that the coding agent you already use can drive all of it.

## Try it with no model

A stand-in for the model plays the workers, so the run costs nothing and shows the page with a whole run on it. From a clone of this repository:

```
sh examples/demo/run.sh
```

It prints the page's address, waits for the run, prints the verdict and stops the page (`DEMO_KEEP=1` leaves it up). The stand-in proves the wiring and writes no real code.

## With your agent

The quickest way to use it on real work is to let your coding agent drive it. Add the skill in `skills/pangoloop/` (a `SKILL.md` and six reference pages, in the Agent Skills form):

- Claude Code, as a plugin: `claude plugin marketplace add albedoweb/pangoloop`, then `claude plugin install pangoloop@pangoloop`.
- Claude Code, in one project: copy `skills/pangoloop/` into that project's `.claude/skills/`.
- Hermes: its documentation says a skill is a folder with a `SKILL.md`, found under `~/.hermes/skills/`, or under a repository's `.hermes/skills/` or `.agents/skills/` after `hermes skills trust` in that repository. Not tried with this skill yet.

Then say what you want, in the repository you want it done in: "Use the pangoloop skill. Add rate limiting to the API client, with tests." The first time in a project the agent asks, in one message, which runner you use and which model plays which role: the coder, the reviewer (another model than the coder's), the interface model if the work has a screen, optionally readers that check the plan, and whether to cap spending. It writes a plan, has it checked, shows you a summary and waits for your yes. Then it starts the run, gives you the page's address, answers the questions of the nodes that it can, brings you the ones that are yours, and reports the verdict.

A run costs model sessions: about one per model node, plus the repair and review rounds.

## Status and limits

Version 0.3.21 (the tag `v0.3.21` named above is made with the release). The suite has 1898 tests that use stand-ins in place of a model.

- It is for someone who already works with coding agents and has a piece of work that can be written down as a statement with checkable commands. It is not an agent, it does not decide what to build, it is not a hosted service, and it has no accounts.
- It is not a sandbox. A node runs shell commands as you. With Claude Code a deny list (`git push`, `sudo`, `rm -rf`, `ssh` and some others) reduces the risk and does not remove it: other spellings of the same command get through, and a worker can read any file you can read, the sealed store of hidden tests included, and reach the network. The setting `[isolation]` adds a boundary that the operating system enforces on macOS (the Claude Code runner under `sandbox-exec`, the sealed check under it too, a canary that proves it); `docs/SETUP.md` ("Isolation") says what it covers and what stays open. Do not point it at a repository that holds secrets. `docs/SETUP.md` has a section on the deny list and one on the sealed store.
- The Hermes runner has had real use by its author. The Claude Code runner has had a real run of a toy plan and one trial of the skill with the smallest model on the toy repository. The task stages, the sealed store and the queue have been exercised mostly with stand-ins for the model, and real-model trials of them were small. Nobody but the author has used it, and it has run on one machine (macOS) only.
- The page shows runs, shows the queue (tasks by state, open requests, history) and answers requests. It has no login: do not forward its port.
- Not built: a cost cap per node (a run has one, in dollars), stages with gates between them, a plan that can be patched during a run, rounds with a score, containers for workers, and any handling of secrets. `ROADMAP.md` says what is planned and why.

## Where to read more

- `docs/SETUP.md`: one path from an empty project to a plan run, a task from a file and a queue, then every setting, limit, JSON form and example query, and troubleshooting.
- `CHANGELOG.md`: what changed, version by version.
- `skills/pangoloop/SKILL.md` and its `references/`: what the agent is told, with a page each on the plan format, cutting work, roles, requests and rulings, the queue and the commands.
- `prompts/STAGE_AUTHOR.md`: the long form of the rules for preparing a stage of work for a run.
- `examples/`: `demo/` is the plan behind the picture, `toy/` a smaller plan with its repository and the stand-in for a model, `roles/` the ten example roles, `presets/` three configuration files to copy (Claude Code only, Hermes with mixed models, one model).
- `pangoloop --help` and `pangoloop <command> --help`: the commands, their arguments, the environment variables and the exit codes.
- `ROADMAP.md`: what is planned and why. `CONTRIBUTING.md`: how to change the repository and run the suite (`python3 scripts/test.py`, the files in parallel; or `python3 -m unittest discover -s tests`, one process, slower; no model call, no network).

## Licence

MIT; see `LICENSE`.
