"""The configuration file `pangoloop.toml`: the runner, the routes, the runner's own settings and the numeric limits.

Written on November 18, 2026. Where it is read from: `--config <file>` (the command line sets
PANGOLOOP_CONFIG), else PANGOLOOP_CONFIG, else the `pangoloop.toml` of the project (pangoloop/project.py), else the one in the current folder, else no file. Every value has one
of three sources, and the first that has it wins: an environment variable, the file, the built-in default; `load()`
records which one, and `python3 -m pangoloop config` prints them. Without a file and without the variables everything is
what it was before this file existed. A mistake in the file (an unknown table or key, a bad route, a number that is not one) stops
the command with a message and exit status 2, before anything runs.

    [runner]
    name = "claude-code"        # or "hermes"; PANGOLOOP_RUNNER wins

    [routes]                    # category = "model@provider" ("model" alone for claude-code); `default` for the rest
    default = "model@provider"
    review = "other-model@provider"

    [readers]                   # the readers of `preflight`: a name you choose = "model@provider"
    quick = "model@provider"

    [runner.claude_code]        # binary, allow, deny, default_deny, flags, persist_sessions, strict_mcp
    [runner.hermes]             # profile, profiles (category = profile), toolsets ("file,terminal,<more>": the tool sets every worker is asked for)

    [paths]                     # runs, plans, roles, templates: folders; db: the record of runs (a file, or none); relative to the project

    [tasks]                     # what the task templates need of the project: checks (list), tests_compile, hidden_tests,
                                # hidden_command (see pangoloop/taskstages.py)
    [view]                      # port: the page's port (else the first free one from 5420)
    [queue]                     # the dispatcher of `pangoloop queue` (December 3, 2026): max_running, ask_wait_hours, default_budget_usd,
                                # default_limit_minutes, merge ("auto" or "off"), main_branch, tick_seconds, read, merge_retry_seconds,
                                # overlap ("order" or "merge"), stale_retries, read_gate ("off", "verdict", "contradiction" or "any")

    [limits]                    # max_parallel, max_fix_rounds, node_limit_seconds, max_turns, acceptance_seconds, ...,
                                # max_cost_usd (a run stops starting workers once its known cost is over it),
                                # run_seconds (the same for the engine's time, over all segments), max_workers_project (model
                                # sessions at once over every run that shares the runs folder); coordinator_wait_seconds (default 900;
                                # 0 means never): how long a request for the coordinator may stay open before it passes to the
                                # person. The queue sets 0 for the runs it starts

    [prices]                    # dollars per million tokens, per model id or prefix of one (pangoloop/costs.py)
    "model-id" = { input = 3, output = 15, cache_read = 0.3, cache_write = 3.75 }

    [engine]                    # minimum = "0.2.1": the oldest engine this project works with (a lower one stops with exit 2)

    [isolation]                 # December 5, 2026 (pangoloop/isolation.py): mode = "off" | "warn" | "required", deny_read, allow_write,
                                # writes = "open" | "confined", sealed_run

    [container]                 # December 6, 2026 (pangoloop/containers.py): the project's own commands in a container with limits: image (required),
                                # runtime, memory, cpus, pids, network, volumes (named), workdir, outputs, applies, max_containers, tree
    [hooks]                     # on_event: a shell command called with each queue event as JSON on stdin; timeout_seconds (1..600, default 60)

    [env]                       # variables added to every worker and command (December 3, 2026); the values may hold
    DATABASE_URL = "sqlite:///{run_dir}/db"   # {project} {run} {run_dir} {workspace} {slot}; no PANGOLOOP_ or SG_ names
"""
import os
import re
import tomllib

import pangoloop
from pangoloop import costs
from pangoloop.plan import DEFAULT_MAX_FIX_ROUNDS, DEFAULT_ROUTE, FIX_CATEGORIES, ROUTES, TOOLSETS

FILE_NAME = 'pangoloop.toml'


def lookup(name: str, environ: dict) -> tuple[str, str | None]:
    """(value, the variable it came from) for `name`; ('', None) when it is unset or empty."""
    value = environ.get(name, '')
    return (value, name) if value != '' else ('', None)
RUNNERS = ('hermes', 'claude-code')

# Built-in routes of the Claude Code runner: the same placeholders as the Hermes runner's (pangoloop/plan.py), with the
# provider `anthropic`. No model name is built in; the configuration file names them.
CLAUDE_ROUTES = {category: (model, 'anthropic') for category, (model, _) in ROUTES.items()}
CLAUDE_DEFAULT_ROUTE = (DEFAULT_ROUTE[0], 'anthropic')

MAX_REQUEST_RETRIES = 2   # `pangoloop requests retry`: how many times one node may be retried in one run; the one place of this number

# limit name -> (environment variable, default, type)
LIMITS = {
    'max_parallel': ('SG_MAX_PARALLEL', 3, int),
    'max_fix_rounds': ('SG_MAX_FIX_ROUNDS', DEFAULT_MAX_FIX_ROUNDS, int),
    'node_limit_seconds': ('SG_NODE_LIMIT_SECONDS', 3600, int),
    'reader_seconds': ('PANGOLOOP_READER_SECONDS', 1800, int),   # the longest one reader's session may run (pangoloop/preflight.py)
    'max_turns': ('SG_MAX_TURNS', 200, int),
    'acceptance_seconds': ('SG_ACCEPTANCE_SECONDS', 1800, int),
    'integration_check_seconds': ('SG_INTEGRATION_CHECK_SECONDS', 900, int),
    'human_wait_seconds': ('SG_HUMAN_WAIT_SECONDS', 86400, int),
    'coordinator_wait_seconds': ('PANGOLOOP_COORDINATOR_WAIT_SECONDS', 900, float),
    'rulings_chars': ('PANGOLOOP_RULINGS_CHARS', 12000, int),   # size up to which every ruling goes into a prompt in full
    'max_cost_usd': ('PANGOLOOP_MAX_COST_USD', None, float),    # dollars; None: no limit (see pangoloop/costs.py)
    'run_seconds': ('PANGOLOOP_RUN_SECONDS', None, float),      # seconds of engine time over all segments; None: no limit
    'start_gap_seconds': ('PANGOLOOP_START_GAP_SECONDS', 4, float),   # least seconds between two session starts of one engine process
    'human_poll_seconds': ('PANGOLOOP_HUMAN_POLL_SECONDS', 2, float),   # how often a run waiting for an answer looks for it
    'kill_grace_seconds': ('PANGOLOOP_KILL_GRACE_SECONDS', 2, float),   # time a stopped command's processes get to end before they are killed
    'request_retries': ('PANGOLOOP_REQUEST_RETRIES', MAX_REQUEST_RETRIES, int),   # times one node may be retried in a run (`requests retry`)
    'max_workers_project': ('PANGOLOOP_MAX_WORKERS_PROJECT', None, int),   # model sessions at once over all runs of a runs folder
}
TOP_LEVEL = ('runner', 'routes', 'readers', 'limits', 'prices', 'paths', 'view', 'env', 'tasks', 'queue', 'engine', 'isolation', 'hooks', 'container')
HOOKS_DEFAULTS = {'on_event': None, 'timeout_seconds': 60}   # `[hooks]`: a command the queue's dispatcher calls for each event it appends
# `[container]` (December 6, 2026, pangoloop/containers.py): the project's own commands run in a container with limits
CONTAINER_KEYS = ('runtime', 'image', 'memory', 'cpus', 'pids', 'network', 'volumes', 'workdir', 'outputs', 'applies', 'max_containers', 'tree')
CONTAINER_APPLIES = ('checks', 'tests_compile', 'measure', 'observe')   # the project commands that may run in the container
CONTAINER_NETWORKS = ('bridge', 'none')
ENGINE_CHECK = True   # False: `load` does not compare `[engine] minimum` with the running engine (`--help`, and `doctor`, which does it as a check of its own)
# `[queue]`: key -> default (read: None means "on when the project has readers")
QUEUE_DEFAULTS = {'max_running': 3, 'ask_wait_hours': 12.0, 'default_budget_usd': None, 'default_limit_minutes': None, 'merge': 'off',
                  'main_branch': 'main', 'tick_seconds': 5.0, 'read': None, 'merge_retry_seconds': 60.0, 'max_reading': 3, 'max_sealing': 2,
                  'overlap': 'order', 'stale_retries': 1, 'read_gate': 'off'}
TASKS_KEYS = ('checks', 'tests_compile', 'tests_compile_on_base', 'base_failure_reason', 'new_tests', 'hidden_tests', 'hidden_command', 'reports', 'merge_recheck', 'check_retries', 'test_paths', 'seal', 'acceptance_tools', 'acceptor_minutes')   # `[tasks]`: what the task templates need of the project
REPORTS_DEFAULT = 'reports'   # `[tasks] reports`: the folder under which an experiment task's report goes, `<folder>/<task id>/`


def reports_folder(tasks: dict) -> str:
    """The folder of the experiment reports: `[tasks] reports`, else `reports`."""
    return (tasks or {}).get('reports') or REPORTS_DEFAULT
ENV_PLACEHOLDERS = ('project', 'run', 'run_dir', 'workspace', 'slot', 'purpose', 'cwd', 'tree')   # what a value of `[env]` may name in braces
PATH_KEYS = ('runs', 'plans', 'roles', 'templates', 'sealed', 'db', 'queue', 'trees')
TREES_EXCLUDE_KEY = 'trees_exclude'   # `[paths] trees_exclude`: a list of paths no tree of the engine checks out (pangoloop/sparse.py)
TREES_MODES = ('run', 'slot')   # `[paths] trees`: where a run's trees stand (see pangoloop/slottrees.py); `run` is the default


def parse_route(category: str, value, runner: str, table: str = 'routes') -> tuple[str, str]:
    """`model@provider` -> (model, provider). For claude-code the provider may be left out or must be `anthropic`."""
    if not isinstance(value, str) or not value.strip():
        raise SystemExit(f'[{table}] {category}: expected "model@provider", got {value!r}')
    model, at, provider = value.strip().rpartition('@')
    if not at:
        model, provider = provider, ''
    if not model:
        raise SystemExit(f'[{table}] {category}: {value!r} has no model')
    if runner == 'claude-code':
        if provider not in ('', 'anthropic'):
            raise SystemExit(f'[{table}] {category}: the claude-code runner takes models of the provider "anthropic" '
                             f'only, not {provider!r}; write "{model}" or "{model}@anthropic"')
        provider = 'anthropic'
    elif not provider:
        raise SystemExit(f'[{table}] {category}: the hermes runner needs "model@provider", got {value!r}')
    return model, provider


LEFTOVERS_MODES = ('report', 'end', 'wait')   # `[limits] leftovers` (pangoloop/leftovers.py)
BY_TYPE_KEY = 'by_type'   # `[limits.by_type]`: the node time limit of a task type


def swallow_hint(parent: str, known, child: str, keys) -> str:
    """The sentence to add to a refusal of an unknown key (or table) `child` of `[parent]` when some of `keys`, the keys that landed under the
    header `[parent.child]`, are known keys of `[parent]`: in TOML every line after a header belongs to that table, so a header put in the middle
    of `[parent]` takes the keys that follow it. '' when none is. The one place of this sentence (limits, isolation, tasks, queue, runner)."""
    found = [key for key in keys if key in known]
    if not found:
        return ''
    names = ', '.join(f'`{key}`' for key in found)
    return (f'; {names} {"is a key" if len(found) == 1 else "are keys"} of [{parent}]: in TOML every line after the header `[{parent}.{child}]` belongs '
            f'to that table, so move the header below the last key of [{parent}]')


def nested_hints(parent: str, known, table) -> str:
    """`swallow_hint` for every unknown sub-table of the table `[parent]` (a dict `table`)."""
    return ''.join(swallow_hint(parent, known, key, value) for key, value in table.items() if key not in known and isinstance(value, dict))
NODE_LIMIT_SOURCE_VARIABLE = 'PANGOLOOP_NODE_LIMIT_SOURCE'   # set with SG_NODE_LIMIT_SECONDS by the queue: where that number came from, for the stop sentence


def parse_limits_by_type(table, where: str) -> dict[str, int]:
    """`[limits.by_type]`: task type -> positive whole seconds. The keys are the types a task card may carry (`pangoloop task check`)."""
    from pangoloop import tasks
    if table is None:
        return {}
    if not isinstance(table, dict):
        raise SystemExit(f'{where}: [limits.by_type] must be a table of task type = seconds')
    found = {}
    for kind, value in table.items():
        if kind not in tasks.TYPES:
            raise SystemExit(f'{where}: [limits.by_type] {kind!r} is not a task type; the known types are {", ".join(tasks.TYPES)}'
                             + swallow_hint('limits', set(LIMITS) | {'leftovers', 'leftovers_helpers'}, BY_TYPE_KEY, table))
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise SystemExit(f'{where}: [limits.by_type] {kind}: {value!r} is not a positive whole number of seconds')
        found[kind] = value
    return found


def node_limit_env(by_type: dict, task_type: str | None) -> dict:
    """The environment that gives a run of a task of this type its node time limit; empty when the type has no key (then
    `[limits] node_limit_seconds` stands)."""
    if task_type not in by_type:
        return {}
    return {'SG_NODE_LIMIT_SECONDS': str(by_type[task_type]), NODE_LIMIT_SOURCE_VARIABLE: f'[limits.by_type] {task_type}'}


def parse_readers(table, runner: str, where: str) -> dict[str, tuple[str, str, str | None]]:
    """`[readers]`: a reader's name -> "model@provider", or { model = "model@provider", runner = "claude-code" }.
    Returns name -> (model, provider, runner or None); None means the configured runner."""
    if not isinstance(table, dict):
        raise SystemExit(f'{where}: [readers] must be a table')
    found = {}
    for name, value in table.items():
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]*', name):
            raise SystemExit(f"[readers] {name!r}: a reader's name is letters, digits, dots, dashes and underscores")
        own = None
        if isinstance(value, dict):
            extra = sorted(set(value) - {'model', 'runner'})
            if extra:
                raise SystemExit(f'[readers] {name}: unknown keys {extra}; known: model, runner')
            own = value.get('runner')
            if own is not None:
                own = str(own).replace('_', '-')
                if own not in RUNNERS:
                    raise SystemExit(f"[readers] {name}: runner {own!r}: the runners are {', '.join(RUNNERS)}")
            value = value.get('model')
        model, provider = parse_route(name, value, own or runner, 'readers')
        found[name] = (model, provider, own)
    return found


class Config:
    """The effective configuration. `sources` maps a dotted name (`runner.name`, `routes.review`, `limits.max_turns`,
    `runner.claude_code.deny`) to where its value came from."""

    def __init__(self) -> None:
        self.path: str | None = None
        self.runner = 'hermes'
        self.routes: dict[str, tuple[str, str]] = {}
        self.default_route: tuple[str, str] = DEFAULT_ROUTE
        self.limits: dict[str, int | float | None] = {}
        self.leftovers_helpers: list[str] = []     # `[limits] leftovers_helpers`: regular expressions of commands that are a runner's helpers, not leftovers
        self.leftovers = 'end'                     # `[limits] leftovers`: what is done with processes a worker left in a run's trees (pangoloop/leftovers.py)
        self.limits_by_type: dict[str, int] = {}   # `[limits.by_type]`: task type -> node time limit in seconds (December 5, 2026)
        self.readers: dict[str, tuple[str, str, str | None]] = {}   # name -> (model, provider, runner or None)
        self.prices: dict[str, dict[str, float]] = {}
        self.paths: dict[str, str] = {}          # `[paths]`: runs, plans, roles, as written
        self.trees_exclude: list[str] = []       # `[paths] trees_exclude`: checked, normalized (empty: nothing changes)
        self.view_port: int | None = None        # `[view] port`
        self.env: dict[str, str] = {}            # `[env]`: name -> value as written (see expand_env)
        self.tasks: dict = {}                    # `[tasks]`: the keys given (checks is a list)
        self.queue: dict = dict(QUEUE_DEFAULTS)  # `[queue]`: every key, the default where the file says nothing
        self.toolsets: str = TOOLSETS            # `[runner.hermes] toolsets`: the tool sets every worker is asked for (the built-in ones where the file says nothing)
        self.engine_minimum: str | None = None   # `[engine] minimum`: the oldest engine the project works with
        self.hooks: dict = dict(HOOKS_DEFAULTS)  # `[hooks]`: on_event (a shell command or None), timeout_seconds
        self.container: dict = {}                # `[container]`: every key filled, or {} when the table is absent (everything runs on the host)
        self.isolation: dict = {}                # `[isolation]`: every key (pangoloop/isolation.py), the default where the file says nothing
        self.runner_settings: dict[str, dict] = {'hermes': {}, 'claude_code': {}}
        self.sources: dict[str, str] = {}

    def routes_table(self) -> tuple[dict, tuple]:
        """(ROUTES, DEFAULT_ROUTE) for the engine; the very objects of pangoloop.plan when nothing changed them."""
        if self.runner == 'hermes' and not any(key.startswith('routes.') for key in self.sources
                                               if self.sources[key] != 'default'):
            return ROUTES, DEFAULT_ROUTE
        return self.routes, self.default_route

    def settings(self) -> dict:
        """The settings table of the chosen runner (what `get_runner(name, settings)` takes)."""
        return self.runner_settings[self.runner.replace('-', '_')]

    def describe(self) -> str:
        lines = [f"config file: {self.path or 'none (no ' + FILE_NAME + ' in the project or the current folder, no --config)'}"]
        def row(name: str, value) -> None:
            lines.append(f'{name} = {value!r}'.ljust(58) + f"  [{self.sources.get(name, 'default')}]")
        row('runner.name', self.runner)
        for category in sorted(self.routes):
            row(f'routes.{category}', '@'.join(self.routes[category]))
        row('routes.default', '@'.join(self.default_route))
        for name, (model, provider, own) in self.readers.items():
            row(f'readers.{name}', f'{model}@{provider}' + (f' ({own})' if own else ''))
        for name in LIMITS:
            row(f'limits.{name}', self.limits[name])
        row('limits.leftovers', self.leftovers)
        if self.leftovers_helpers:
            row('limits.leftovers_helpers', self.leftovers_helpers)
        for kind, seconds in sorted(self.limits_by_type.items()):
            row(f'limits.by_type.{kind}', seconds)
        for model in sorted(self.prices):
            row(f'prices.{model}', self.prices[model])
        for table in ('hermes', 'claude_code'):
            for key, value in sorted(self.runner_settings[table].items()):
                if (table, key) != ('hermes', 'toolsets'):
                    row(f'runner.{table}.{key}', value)
        row('runner.hermes.toolsets', self.toolsets)
        if self.engine_minimum is not None:
            row('engine.minimum', self.engine_minimum)
        for key, value in self.hooks.items():
            if self.sources.get(f'hooks.{key}', 'default') != 'default':
                row(f'hooks.{key}', value)
        for key, value in self.container.items():
            row(f'container.{key}', value)
        for key, value in self.isolation.items():
            if key == 'mode' or self.sources.get(f'isolation.{key}', 'default') != 'default':
                row(f'isolation.{key}', value)
        for key, value in sorted(self.paths.items()):
            if key != 'sealed':
                row(f'paths.{key}', value)
        if self.trees_exclude:
            row('paths.trees_exclude', self.trees_exclude)
        from pangoloop import sealed   # the sealed store's folder is shown whether or not the file names it
        folder, source = sealed.store_info(sealed.project_root(), configured=self.paths.get('sealed'),
                                           base=os.path.dirname(self.path) if self.path else None)
        lines.append(f'paths.sealed = {folder!r}'.ljust(58) + f"  [{self.sources['paths.sealed'] if source == 'file' else source}]")
        if self.view_port is not None:
            row('view.port', self.view_port)
        for key, value in sorted(self.env.items()):
            row(f'env.{key}', value)
        for key in TASKS_KEYS:
            if key in self.tasks:
                row(f'tasks.{key}', self.tasks[key])
        for key in QUEUE_DEFAULTS:
            if key == 'overlap' or self.sources.get(f'queue.{key}', 'default') != 'default':
                row(f'queue.{key}', self.queue[key])
        return '\n'.join(lines)


def find_file(environ: dict, cwd: str) -> tuple[str | None, str]:
    """(path or None, where the choice came from)."""
    value, variable = lookup('PANGOLOOP_CONFIG', environ)
    explicit = value.strip()
    if explicit:
        if explicit == 'none':
            return None, f'{variable}=none'
        path = os.path.abspath(explicit)
        if not os.path.isfile(path):
            raise SystemExit(f'pangoloop: no such configuration file: {explicit}')
        return path, variable
    root = environ.get('PANGOLOOP_PROJECT', '').strip()   # the project the command line chose (pangoloop/project.py)
    if root:
        path = os.path.join(root, FILE_NAME)
        if os.path.isfile(path):
            return path, 'project'
    path = os.path.join(cwd, FILE_NAME)
    if os.path.isfile(path):
        return path, 'current folder'
    return None, 'none'


def load(environ: dict | None = None, cwd: str | None = None, check_engine: bool = True) -> Config:
    environ = os.environ if environ is None else environ
    config = Config()
    path, _ = find_file(environ, cwd or os.getcwd())
    data: dict = {}
    if path:
        try:
            with open(path, 'rb') as handle:
                data = tomllib.load(handle)
        except (OSError, tomllib.TOMLDecodeError) as error:
            raise SystemExit(f'pangoloop: cannot read {path}: {error}') from None
        config.path = path
    unknown = sorted(set(data) - set(TOP_LEVEL))
    if unknown:
        raise SystemExit(f'{path}: unknown tables {unknown}; the tables are {list(TOP_LEVEL)}')
    config.engine_minimum = parse_engine(data.get('engine'), path)
    if config.engine_minimum is not None:
        config.sources['engine.minimum'] = f'file {path}'
        fault = engine_fault(config.engine_minimum, path)
        if fault and check_engine and ENGINE_CHECK:
            raise SystemExit(fault)
    where = f'file {path}'
    runner_table = data.get('runner', {})
    if not isinstance(runner_table, dict):
        raise SystemExit(f'{path}: [runner] must be a table')
    known = {'name', 'hermes', 'claude_code'}
    if sorted(set(runner_table) - known):
        raise SystemExit(f'{path}: unknown keys in [runner]: {sorted(set(runner_table) - known)}; known: {sorted(known)}'
                         + nested_hints('runner', known, runner_table))

    # the runner
    config.runner, config.sources['runner.name'] = 'hermes', 'default'
    if 'name' in runner_table:
        config.runner, config.sources['runner.name'] = runner_table['name'], where
    value, variable = lookup('PANGOLOOP_RUNNER', environ)
    if value:
        config.runner, config.sources['runner.name'] = value, f'env {variable}'
    config.runner = str(config.runner).replace('_', '-')
    if config.runner not in RUNNERS:
        raise SystemExit(f"runner {config.runner!r} (from {config.sources['runner.name']}): the runners are "
                         f"{', '.join(RUNNERS)}")

    # the routes
    base, default = (ROUTES, DEFAULT_ROUTE) if config.runner == 'hermes' else (CLAUDE_ROUTES, CLAUDE_DEFAULT_ROUTE)
    config.routes, config.default_route = dict(base), default
    for category, value in (data.get('routes') or {}).items():
        route = parse_route(category, value, config.runner)
        if category == 'default':
            config.default_route = route
        else:
            config.routes[category] = route
        config.sources[f'routes.{category}'] = where
    for category, route in config.routes.items():
        config.sources.setdefault(f'routes.{category}', 'default')
    config.sources.setdefault('routes.default', 'default')

    # the readers of `preflight`: a name -> model@provider (and perhaps a runner); no name is built in
    config.readers = parse_readers(data.get('readers') or {}, config.runner, path or '')
    for name in config.readers:
        config.sources[f'readers.{name}'] = where

    # the limits
    table = dict(data.get('limits') or {})
    by_type = table.pop(BY_TYPE_KEY, None)
    mode = table.pop('leftovers', None)
    helpers = table.pop('leftovers_helpers', None)
    if helpers is not None:
        if not isinstance(helpers, list) or any(not isinstance(item, str) or not item for item in helpers):
            raise SystemExit(f'{path}: [limits] leftovers_helpers must be a list of regular expressions (text), got {helpers!r}')
        for item in helpers:
            try:
                re.compile(item)
            except re.error as error:
                raise SystemExit(f'{path}: [limits] leftovers_helpers {item!r} is not a regular expression: {error}') from None
        config.leftovers_helpers = list(helpers)
        config.sources['limits.leftovers_helpers'] = where
    mode_source = where
    given_mode, used_mode = lookup('PANGOLOOP_LEFTOVERS', environ)
    if given_mode:
        mode, mode_source = given_mode, f'env {used_mode}'
    if mode is not None:
        if mode not in LEFTOVERS_MODES:
            raise SystemExit(f'{path}: [limits] leftovers = {mode!r} (from {mode_source}) is not a mode; the known modes are {", ".join(LEFTOVERS_MODES)}')
        config.leftovers = mode
        config.sources['limits.leftovers'] = mode_source
    if sorted(set(table) - set(LIMITS)):
        raise SystemExit(f'{path}: unknown keys in [limits]: {sorted(set(table) - set(LIMITS))}; known: {sorted(LIMITS)}'
                         + nested_hints('limits', set(LIMITS) | {'leftovers', 'leftovers_helpers'}, table))
    config.limits_by_type = parse_limits_by_type(by_type, where)
    for kind in config.limits_by_type:
        config.sources[f'limits.by_type.{kind}'] = where
    for name, (variable, default_value, kind) in LIMITS.items():
        value, source = default_value, 'default'
        if name in table:
            value, source = table[name], where
        given, used = lookup(variable, environ)
        if given != '':
            value, source = given, f'env {used}'
        try:
            if isinstance(value, bool):
                raise ValueError
            value = None if value is None else kind(value)
        except (TypeError, ValueError):
            raise SystemExit(f'limits.{name} (from {source}): {value!r} is not a number') from None
        if name in ('max_cost_usd', 'run_seconds', 'coordinator_wait_seconds', 'start_gap_seconds', 'human_poll_seconds', 'kill_grace_seconds') and value is not None and value < 0:
            raise SystemExit(f'limits.{name} (from {source}): {value!r} is negative')
        if name == 'request_retries' and value is not None and value < 0:
            raise SystemExit(f'limits.{name} (from {source}): {value!r} is negative')
        if name == 'reader_seconds' and value is not None and value < 1:
            raise SystemExit(f'limits.{name} (from {source}): {value!r} is less than 1 (a reader\'s session needs a limit; the default is 1800)')
        if name == 'max_workers_project' and value is not None and value < 1:
            raise SystemExit(f'limits.{name} (from {source}): {value!r} is less than 1 (leave it out for no limit)')
        config.limits[name] = value
        config.sources[f'limits.{name}'] = source

    # the prices
    config.prices = costs.parse_prices(data.get('prices'), f'{path}: [prices]' if path else '[prices]')
    for model in config.prices:
        config.sources[f'prices.{model}'] = where

    # the project's folders and the page's port
    table = data.get('paths') or {}
    if not isinstance(table, dict) or sorted(set(table) - set(PATH_KEYS) - {TREES_EXCLUDE_KEY}):
        raise SystemExit(f'{path}: [paths] must be a table with the keys {list(PATH_KEYS) + [TREES_EXCLUDE_KEY]}')
    for key, value in table.items():
        if key == TREES_EXCLUDE_KEY:
            continue
        if not isinstance(value, str) or not value.strip():
            raise SystemExit(f'{path}: paths.{key} must be a folder name, got {value!r}')
        config.paths[key] = value
        config.sources[f'paths.{key}'] = where
    value, variable = lookup('PANGOLOOP_TREES', environ)   # the environment wins over the file
    if value:
        config.paths['trees'], config.sources['paths.trees'] = value, f'env {variable}'
    if 'trees' in config.paths and config.paths['trees'].strip() not in TREES_MODES:
        raise SystemExit(f"{config.sources['paths.trees']}: paths.trees must be \"run\" or \"slot\", got {config.paths['trees']!r}")
    if 'trees' in config.paths:
        config.paths['trees'] = config.paths['trees'].strip()
    if TREES_EXCLUDE_KEY in table:
        from pangoloop import sparse
        engine = {f'paths.{key}': sparse.normalize(config.paths[key])[0] for key in ('plans', 'roles', 'templates', 'queue', 'runs')
                  if key in config.paths and not os.path.isabs(config.paths[key].strip())}
        config.trees_exclude = sparse.parse(table[TREES_EXCLUDE_KEY], f'{path}' if path else 'configuration', {k: v for k, v in engine.items() if v})
        config.sources['paths.trees_exclude'] = where
    table = data.get('view') or {}
    if not isinstance(table, dict) or sorted(set(table) - {'port'}):
        raise SystemExit(f'{path}: [view] must be a table with the key port')
    if 'port' in table:
        port = table['port']
        if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
            raise SystemExit(f'{path}: view.port must be a port number (1 to 65535), got {port!r}')
        config.view_port = port
        config.sources['view.port'] = where

    # the variables added to every worker and command
    table = data.get('env') or {}
    if not isinstance(table, dict) or any(not isinstance(value, str) for value in table.values()):
        raise SystemExit(f'{path}: [env] must be a table of names and text values')
    for key, value in table.items():
        config.env[key] = value
        config.sources[f'env.{key}'] = where

    # what the task templates need of the project
    config.tasks = parse_tasks(data.get('tasks'), path)
    hidden = config.tasks.get('hidden_tests')
    # a `reports` folder in an excluded path is not refused here: a project with no experiment task must not be stopped by it
    # (`task check` and `queue submit` refuse an experiment task, taskstages.path_in_excluded)
    if config.trees_exclude and config.tasks.get('new_tests'):
        from pangoloop import sparse
        for pattern in config.tasks['new_tests']:
            inside = sparse.entry_inside(pattern, config.trees_exclude)
            if inside:
                sparse.refuse(f"{path + ': ' if path else ''}[tasks] new_tests entry {pattern!r} lies in the excluded path {inside!r} of [paths] "
                              'trees_exclude, so a new test file could not be placed in a tree; take the folder out of trees_exclude, or '
                              'choose another place for new_tests')
    if hidden and config.trees_exclude:
        from pangoloop import sparse
        for item in config.trees_exclude:
            if sparse.covers(item, hidden):
                sparse.refuse(f"{path + ': ' if path else ''}[tasks] hidden_tests {hidden!r} lies in the excluded path {item!r} of [paths] "
                                 'trees_exclude, so the hidden tests could not be placed in a tree; take the folder out of trees_exclude, or '
                                 'choose another hidden_tests folder')
    for key in config.tasks:
        config.sources[f'tasks.{key}'] = where

    # the isolation of workers (December 5, 2026)
    from pangoloop import isolation
    config.isolation = isolation.parse(data.get('isolation'), path or '', os.path.dirname(path) if path else None)
    for key in isolation.KEYS:
        config.sources[f'isolation.{key}'] = where if key in (data.get('isolation') or {}) else 'default'

    config.hooks = parse_hooks(data.get('hooks'), path)
    for key in HOOKS_DEFAULTS:
        config.sources[f'hooks.{key}'] = where if key in (data.get('hooks') or {}) else 'default'

    config.container = parse_container(data.get('container'), path)
    for key in CONTAINER_KEYS:
        config.sources[f'container.{key}'] = where if key in (data.get('container') or {}) else 'default'

    # the queue of tasks
    config.queue = parse_queue(data.get('queue'), path)
    for key in QUEUE_DEFAULTS:
        config.sources[f'queue.{key}'] = where if key in (data.get('queue') or {}) else 'default'

    # the runners' own tables
    for table_name in ('hermes', 'claude_code'):
        settings = runner_table.get(table_name, {})
        if not isinstance(settings, dict):
            raise SystemExit(f'{path}: [runner.{table_name}] must be a table')
        if 'name' in settings:   # `name` is a key of [runner]; a header [runner.hermes] above it took it
            raise SystemExit(f'{path}: [runner.{table_name}] has the key `name`' + swallow_hint('runner', {'name'}, table_name, settings))
        config.runner_settings[table_name] = dict(settings)
        for key in settings:
            config.sources[f'runner.{table_name}.{key}'] = where
    if 'toolsets' in config.runner_settings['hermes']:
        config.toolsets = parse_toolsets(config.runner_settings['hermes']['toolsets'], path)
        config.runner_settings['hermes']['toolsets'] = config.toolsets
    config.sources.setdefault('runner.hermes.toolsets', 'default')
    if 'profiles' in config.runner_settings['hermes']:
        config.runner_settings['hermes']['profiles'] = parse_profiles(config.runner_settings['hermes']['profiles'], path, config.routes)
    command, variable = lookup('PANGOLOOP_CLAUDE_COMMAND', environ)
    if command and config.runner == 'claude-code':
        config.runner_settings['claude_code']['binary'] = command
        config.sources['runner.claude_code.binary'] = f'env {variable}'
    return config


def parse_profiles(value, path: str | None, routes: dict) -> dict[str, str]:
    """`[runner.hermes] profiles`: category -> the Hermes profile a worker of that category runs under. The categories are the engine's (`default`, `deep`,
    `review`, `ui`) and those `[routes]` names; a profile name is letters, digits, `.`, `-` and `_`."""
    where = f'{path}: ' if path else ''
    known = sorted(set(FIX_CATEGORIES) | set(ROUTES) | set(routes))
    if not isinstance(value, dict):
        raise SystemExit(f'{where}[runner.hermes] profiles must be a table of category = "profile", such as profiles = {{ review = "checks-host" }}, got {value!r}')
    found = {}
    for category, name in value.items():
        if category not in known:
            raise SystemExit(f'{where}[runner.hermes] profiles: {category!r} is not a category; the categories are {", ".join(known)}')
        if not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', name.strip()):
            raise SystemExit(f'{where}[runner.hermes] profiles.{category} must be the name of a Hermes profile (letters, digits, `.`, `-`, `_`), got {name!r}')
        found[category] = name.strip()
    return found


def parse_toolsets(value, path: str | None) -> str:
    """`[runner.hermes] toolsets`: tool-set names separated by commas, each of letters, digits, `-` and `_`; returned as one
    string without spaces. An empty value or a bad name stops the command (exit 2) with a sentence that names the key."""
    where = f'{path}: ' if path else ''
    if not isinstance(value, str) or not value.strip():
        raise SystemExit(f'{where}[runner.hermes] toolsets {value!r} is empty or not text; write the names separated by commas, '
                         f'such as "{TOOLSETS},<another>"')
    names = [part.strip() for part in value.split(',')]
    bad = [name for name in names if not re.fullmatch(r'[A-Za-z0-9_-]+', name)]
    if bad:
        raise SystemExit(f'{where}[runner.hermes] toolsets {value!r}: {bad[0]!r} is not a tool-set name (letters, digits, `-` and '
                         f'`_`; names separated by commas, such as "{TOOLSETS},<another>")')
    return ','.join(names)


def version_tuple(text) -> tuple[int, ...] | None:
    """A version of dotted whole numbers (`0.2.1`) as a tuple, or None when the text is not one."""
    if not isinstance(text, str) or not re.fullmatch(r'\d+(\.\d+)*', text.strip()):
        return None
    return tuple(int(part) for part in text.strip().split('.'))


def parse_engine(table, path: str | None) -> str | None:
    """`[engine]`: the one key `minimum`, a version of dotted whole numbers; None when there is no table."""
    where = f'{path}: ' if path else ''
    if table is None:
        return None
    if not isinstance(table, dict) or sorted(set(table) - {'minimum'}):
        raise SystemExit(f'{where}[engine] must be a table with the key minimum, such as minimum = "{pangoloop.__version__}"')
    if 'minimum' not in table:
        return None
    if version_tuple(table['minimum']) is None:
        raise SystemExit(f'{where}[engine] minimum {table["minimum"]!r} is not a version of dotted whole numbers, such as '
                         f'"{pangoloop.__version__}"')
    return table['minimum'].strip()


def package_folder() -> str:
    """The folder the running package was loaded from."""
    return os.path.dirname(os.path.abspath(pangoloop.__file__))


def engine_fault(minimum: str, path: str | None) -> str | None:
    """The sentence that says the running engine is older than the project's `[engine] minimum`, else None."""
    need, have = version_tuple(minimum), version_tuple(pangoloop.__version__)
    width = max(len(need), len(have))
    if tuple(need) + (0,) * (width - len(need)) <= tuple(have) + (0,) * (width - len(have)):
        return None
    return (f'{path or "the configuration"}: [engine] minimum = "{minimum}": this project needs pangoloop {minimum} or newer, but '
            f'pangoloop {pangoloop.__version__} is running (its package was loaded from {package_folder()}). Upgrade the installed '
            'command, for example `uv tool upgrade pangoloop` or `pipx upgrade pangoloop`; `pangoloop version` shows what runs.')


def parse_tasks(table, path: str | None) -> dict:
    """`[tasks]` as a dict of the keys given: `checks` (a list of commands), `tests_compile`, `hidden_command` (one command each)
    and `hidden_tests` (a folder inside the repository). A command is one line; the templates put it between backticks, and
    `hidden_command` also between single quotes, so neither character may be in it."""
    where = f'{path}: ' if path else ''
    if table is None:
        return {}
    if not isinstance(table, dict) or sorted(set(table) - set(TASKS_KEYS)):
        raise SystemExit(f'{where}[tasks] must be a table with the keys {list(TASKS_KEYS)}'
                         + (nested_hints('tasks', set(TASKS_KEYS), table) if isinstance(table, dict) else ''))
    found: dict = {}
    if 'seal' in table:
        if table['seal'] not in ('full', 'off'):
            raise SystemExit(f'{where}tasks.seal must be "full" (the default: a code task has sealed hidden tests) or "off" '
                             f'(a code task has none unless its card says `seal: full`), got {table["seal"]!r}')
        found['seal'] = table['seal']
    if 'merge_recheck' in table:
        value = table['merge_recheck']
        if isinstance(value, bool) or value not in (0, 1):
            raise SystemExit(f'{where}tasks.merge_recheck must be 0 (a merge whose final checks fail on the replayed result is stale at once, the default) '
                             f'or 1 (the final checks run once more on the same tree before it is called stale), got {value!r}')
        found['merge_recheck'] = value

    def command(name: str, value, quotes: bool = False) -> str:
        if not isinstance(value, str) or not value.strip() or '\n' in value:
            raise SystemExit(f'{where}tasks.{name} must be one command on one line, got {value!r}')
        if '`' in value:
            raise SystemExit(f'{where}tasks.{name}: a command with a backtick cannot be put into a plan; write it as a script in '
                             f'the repository and name the script ({value!r})')
        if quotes and "'" in value:
            raise SystemExit(f'{where}tasks.{name}: a command with a single quote cannot be quoted for the sealed check; use double '
                             f'quotes, or name a script ({value!r})')
        return value.strip()

    if 'checks' in table:
        value = table['checks']
        if not isinstance(value, list) or not value:
            raise SystemExit(f'{where}tasks.checks must be a list of commands, such as ["python3 -m unittest"], got {value!r}')
        found['checks'] = [command('checks', item) for item in value]
    if 'tests_compile' in table:
        found['tests_compile'] = command('tests_compile', table['tests_compile'])
    if 'check_retries' in table:
        value = table['check_retries']
        if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 3:
            raise SystemExit(f'{where}tasks.check_retries must be a whole number from 0 (the default: a failing check fails its node at once) '
                             f'to 3 (a failing check that is not tolerated and not a sealed check is run again that many times at most), got {value!r}')
        found['check_retries'] = value
    if 'test_paths' in table:
        value = table['test_paths']
        if not isinstance(value, list) or not value or not all(isinstance(item, str) and item.strip() for item in value):
            raise SystemExit(f'{where}tasks.test_paths must be a list of folders or globs that say which files are tests, such as '
                             f'["core/tests/", "page/tests/**/*.test.mjs"], got {value!r}')
        for item in value:
            parts = re.split(r'[\\/]+', item.strip())
            if item.strip().startswith('/') or '..' in parts or item.strip() in ('.', './', '*', '**'):
                raise SystemExit(f'{where}tasks.test_paths entry {item!r} must be written relative to the repository root and must not be '
                                 'the whole repository, such as "core/tests/"')
        found['test_paths'] = [item.strip() for item in value]
    if 'acceptance_tools' in table:
        value = table['acceptance_tools']
        if not isinstance(value, list) or not value or not all(isinstance(item, str) and item.strip() and '\n' not in item for item in value):
            raise SystemExit(f'{where}tasks.acceptance_tools must be a list of command prefixes, one line each, that the acceptor of a card may run, '
                             f'such as ["sh tools/run.sh node drive.mjs"], got {value!r}')
        found['acceptance_tools'] = [item.strip() for item in value]
    if 'acceptor_minutes' in table:
        value = table['acceptor_minutes']
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 600:
            raise SystemExit(f'{where}tasks.acceptor_minutes must be a whole number of minutes from 1 to 600 (the time limit of one command the acceptor '
                             f'observes; 30 when unset), got {value!r}')
        found['acceptor_minutes'] = value
    if 'tests_compile_on_base' in table:
        value = table['tests_compile_on_base']
        if value not in ('must-pass', 'may-fail'):
            raise SystemExit(f'{where}tasks.tests_compile_on_base must be "must-pass" (the default: the command has to exit 0 on the base with the '
                             f'new tests in place) or "may-fail" (a failure is recorded and shown to the reviewer of the tests), got {value!r}')
        found['tests_compile_on_base'] = value
    if 'base_failure_reason' in table:
        value = table['base_failure_reason']
        if value not in ('ask', 'required'):
            raise SystemExit(f'{where}tasks.base_failure_reason must be "ask" (the default: when the writer of the hidden tests left a '
                             'BASE-FAILURES.md beside them, the proof checks it; with none, the seal goes on and says so) or "required" '
                             f'(a seal with no such file fails), got {value!r}')
        found['base_failure_reason'] = value
    if 'new_tests' in table:
        from pangoloop import tasks as task_module
        value = table['new_tests']
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            raise SystemExit(f'{where}tasks.new_tests must be a list of path patterns, such as ["tests/{{id}}_*.rs"], got {value!r}')
        for item in value:
            why = task_module.new_test_fault(item)
            if why:
                raise SystemExit(f'{where}tasks.new_tests entry {item!r} {why}')
        found['new_tests'] = [item.strip() for item in value]
    if 'hidden_command' in table:
        found['hidden_command'] = command('hidden_command', table['hidden_command'], quotes=True)
    if 'hidden_tests' in table:
        value = table['hidden_tests']
        if not isinstance(value, str) or not value.strip():
            raise SystemExit(f'{where}tasks.hidden_tests must be a folder inside the repository, got {value!r}')
        parts = [part for part in re.split(r'[\\/]+', value.strip()) if part not in ('', '.')]
        if value.strip().startswith('/') or '..' in parts or '.git' in parts or not parts:
            raise SystemExit(f'{where}tasks.hidden_tests {value!r} must be a folder inside the repository, written relative to its '
                             'root, such as "tests/hidden"')
        found['hidden_tests'] = '/'.join(parts)
    if 'reports' in table:
        value = table['reports']
        if not isinstance(value, str) or not value.strip():
            raise SystemExit(f'{where}tasks.reports must be a folder inside the repository, got {value!r}')
        parts = [part for part in re.split(r'[\\/]+', value.strip()) if part not in ('', '.')]
        if value.strip().startswith('/') or '..' in parts or '.git' in parts or not parts:
            raise SystemExit(f'{where}tasks.reports {value!r} must be a folder inside the repository, written relative to its root, such as '
                             '"reports"')
        found['reports'] = '/'.join(parts)
        hidden = found.get('hidden_tests')
        if hidden and (found['reports'] == hidden or found['reports'].startswith(hidden + '/')):
            raise SystemExit(f'{where}tasks.reports {value!r} lies inside tasks.hidden_tests {hidden!r}; an experiment report must not be put '
                             'where the hidden tests are kept')
    return found


def parse_hooks(table, path: str | None) -> dict:
    """`[hooks]` with every key filled: `on_event` (a shell command, or none) and `timeout_seconds` (a whole number from 1 to 600, default 60).
    A wrong key or value stops the command (exit 2)."""
    where = f'{path}: ' if path else ''
    found = dict(HOOKS_DEFAULTS)
    if table is None:
        return found
    if not isinstance(table, dict) or sorted(set(table) - set(HOOKS_DEFAULTS)):
        raise SystemExit(f'{where}[hooks] must be a table with the keys {list(HOOKS_DEFAULTS)}'
                         + (nested_hints('hooks', set(HOOKS_DEFAULTS), table) if isinstance(table, dict) else ''))
    if 'on_event' in table:
        command = table['on_event']
        if not isinstance(command, str) or not command.strip():
            raise SystemExit(f'{where}hooks.on_event must be a shell command (non-empty text), got {command!r}')
        found['on_event'] = command
    if 'timeout_seconds' in table:
        value = table['timeout_seconds']
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 600:
            raise SystemExit(f'{where}hooks.timeout_seconds must be a whole number of seconds from 1 to 600, got {value!r}')
        found['timeout_seconds'] = value
    return found


def parse_container(table, path: str | None) -> dict:
    """`[container]` with every key filled, or {} when the table is absent. Needs `image`. A wrong key or value stops the command (exit 2).
    Volumes are named volumes only (`name:/path[:ro]`), never a host path; `outputs` are paths inside the tree, relative."""
    where = f'{path}: ' if path else ''
    if table is None:
        return {}
    if not isinstance(table, dict) or sorted(set(table) - set(CONTAINER_KEYS)):
        raise SystemExit(f'{where}[container] must be a table with the keys {list(CONTAINER_KEYS)}'
                         + (nested_hints('container', set(CONTAINER_KEYS), table) if isinstance(table, dict) else ''))
    found = {'runtime': 'docker', 'image': None, 'memory': None, 'cpus': None, 'pids': None, 'network': 'bridge', 'volumes': [],
             'workdir': '/work', 'outputs': [], 'applies': list(CONTAINER_APPLIES), 'max_containers': 1, 'tree': 'mount'}

    def text(name: str) -> str:
        value = table[name]
        if not isinstance(value, str) or not value.strip():
            raise SystemExit(f'{where}container.{name} must be non-empty text, got {value!r}')
        return value.strip()

    def whole(name: str) -> int:
        value = table[name]
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise SystemExit(f'{where}container.{name} must be a positive whole number, got {value!r}')
        return value

    def texts(name: str) -> list[str]:
        value = table[name]
        if not isinstance(value, list) or not all(isinstance(item, str) and item.strip() for item in value):
            raise SystemExit(f'{where}container.{name} must be a list of non-empty texts, got {value!r}')
        return [item.strip() for item in value]

    if 'runtime' in table:
        found['runtime'] = text('runtime')
    if 'image' not in table:
        raise SystemExit(f'{where}[container] needs `image`, the image the commands run in, such as image = "my-checks:latest"')
    found['image'] = text('image')
    if 'memory' in table:
        value = table['memory']
        if not isinstance(value, str) or not re.fullmatch(r'[1-9][0-9]*([bkmgBKMG])?', value.strip()):
            raise SystemExit(f'{where}container.memory must be a size such as "6g" or "512m" (a positive whole number and one of b, k, m, g), got {value!r}')
        found['memory'] = value.strip()
    if 'cpus' in table:
        value = table['cpus']
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not value > 0:
            raise SystemExit(f'{where}container.cpus must be a positive number, got {value!r}')
        found['cpus'] = value
    if 'pids' in table:
        found['pids'] = whole('pids')
    if 'max_containers' in table:
        found['max_containers'] = whole('max_containers')
    if 'network' in table:
        if table['network'] not in CONTAINER_NETWORKS:
            raise SystemExit(f'{where}container.network must be "bridge" or "none", got {table["network"]!r}')
        found['network'] = table['network']
    if 'workdir' in table:
        value = text('workdir')
        if not value.startswith('/'):
            raise SystemExit(f'{where}container.workdir must be an absolute path inside the container, such as "/work", got {value!r}')
        found['workdir'] = value
    if 'volumes' in table:
        for item in texts('volumes'):
            name, _, rest = item.partition(':')
            target, _, mode = rest.partition(':')
            if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', name) or not target.startswith('/') or mode not in ('', 'ro', 'rw'):
                raise SystemExit(f'{where}container.volumes: {item!r} is not a named volume; write "name:/path/in/container" (a volume name, never a host '
                                 'path, then an absolute path in the container, then optionally :ro)')
            found['volumes'].append(item)
    if 'outputs' in table:
        for item in texts('outputs'):
            if item.startswith('/') or '..' in item.split('/') or item.strip('/') in ('', '.'):
                raise SystemExit(f'{where}container.outputs: {item!r} must be a path inside the project tree, relative and without "..", such as "web/test-results/"')
            found['outputs'].append(item)
    if 'applies' in table:
        value = texts('applies')
        bad = [item for item in value if item not in CONTAINER_APPLIES]
        if bad:
            raise SystemExit(f'{where}container.applies must be a list of {", ".join(CONTAINER_APPLIES)} (empty: no stage runs in a container); not known: {bad!r}')
        found['applies'] = value
    if 'tree' in table:
        if table['tree'] not in ('mount', 'copy'):
            raise SystemExit(f'{where}container.tree must be "mount" (the run\'s tree is bind-mounted) or "copy" (a copy owned by the image\'s user), got {table["tree"]!r}')
        found['tree'] = table['tree']
    return found


def parse_queue(table, path: str | None) -> dict:
    """`[queue]` with every key filled (the default where the file is silent). A wrong key or value stops the command (exit 2)."""
    where = f'{path}: ' if path else ''
    found = dict(QUEUE_DEFAULTS)
    if table is None:
        return found
    if not isinstance(table, dict) or sorted(set(table) - set(QUEUE_DEFAULTS)):
        raise SystemExit(f'{where}[queue] must be a table with the keys {list(QUEUE_DEFAULTS)}'
                         + (nested_hints('queue', set(QUEUE_DEFAULTS), table) if isinstance(table, dict) else ''))

    def number(name: str, integer: bool = False, optional: bool = False):
        value = table[name]
        good = isinstance(value, int) if integer else isinstance(value, (int, float))
        if isinstance(value, bool) or not good or value <= 0:
            raise SystemExit(f'{where}queue.{name} must be {"an integer" if integer else "a number"} above 0, got {value!r}')
        return value if integer else float(value)

    for name in ('max_running', 'default_limit_minutes', 'max_reading', 'max_sealing'):
        if name in table:
            found[name] = number(name, integer=True)
    for name in ('ask_wait_hours', 'default_budget_usd', 'tick_seconds', 'merge_retry_seconds'):
        if name in table:
            found[name] = number(name)
    if 'merge' in table:
        if table['merge'] not in ('auto', 'off'):
            raise SystemExit(f'{where}queue.merge must be "auto" or "off", got {table["merge"]!r}')
        found['merge'] = table['merge']
    if 'overlap' in table:
        if table['overlap'] not in ('order', 'merge'):
            raise SystemExit(f'{where}queue.overlap must be "order" (a task waits for an earlier one whose write scope meets its own) or "merge" '
                             f'(such tasks work side by side and the merge stage checks them together), got {table["overlap"]!r}')
        found['overlap'] = table['overlap']
    if 'read_gate' in table:
        if table['read_gate'] not in ('off', 'verdict', 'contradiction', 'any'):
            raise SystemExit(f'{where}queue.read_gate must be "off" (the readers only report and are not asked for a verdict: today\'s behaviour), "verdict" (the readers are asked for `VERDICT: RETURN` when a card cannot be worked as written, and only that verdict returns a card; counts hold nothing), "contradiction" (a task waits for a '
                             f'decision when a reader found a contradiction in it, and a reader\'s own verdict returns it) or "any" (when a reader found any fault, with the same verdict), got {table["read_gate"]!r}')
        found['read_gate'] = table['read_gate']
    if 'stale_retries' in table:
        value = table['stale_retries']
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise SystemExit(f'{where}queue.stale_retries must be an integer from 0 (how many times a task whose merge did not pass is run '
                             f'again from the new tip by itself), got {value!r}')
        found['stale_retries'] = value
    if found['overlap'] == 'merge' and found['merge'] != 'auto':
        raise SystemExit(f'{where}queue.overlap = "merge" needs queue.merge = "auto": without the merge stage nothing checks the work of two '
                         'tasks together, so tasks whose write scopes meet must keep waiting for each other (overlap = "order")')
    if 'main_branch' in table:
        if not isinstance(table['main_branch'], str) or not table['main_branch'].strip():
            raise SystemExit(f'{where}queue.main_branch must be a branch name, got {table["main_branch"]!r}')
        found['main_branch'] = table['main_branch'].strip()
    if 'read' in table:
        if not isinstance(table['read'], bool):
            raise SystemExit(f'{where}queue.read must be true or false, got {table["read"]!r}')
        found['read'] = table['read']
    return found


def expand_env(table: dict[str, str], project: str, run: str, run_dir: str, workspace: str, slot: int = 0,
               purpose: str = 'work', cwd: str | None = None, tree: str = 'root') -> dict[str, str]:
    """The `[env]` table with `{project}`, `{run}`, `{run_dir}`, `{workspace}`, `{slot}` (the run's slot number) and `{purpose}`
    (`sealed` inside a sealed command, `work` everywhere else), `{cwd}` (the folder the command or worker starts in, absolute; the
    workspace when it is not known yet) and `{tree}` (a short stable name of the tree: `root`, a node's tree name, `check`, `sealed`) replaced (`workspace` is the project folder
    when the run is not isolated). A name that is not a plain variable name or that starts with `PANGOLOOP_` or `SG_` (the
    engine's own), or a value with another `{...}`, stops the run (SystemExit with the sentence; exit status 2)."""
    values = {'project': project, 'run': run, 'run_dir': run_dir, 'workspace': workspace, 'slot': str(slot), 'purpose': purpose,
              'cwd': os.path.abspath(cwd or workspace), 'tree': tree}
    found: dict[str, str] = {}
    for name, text in table.items():
        if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', name):
            raise SystemExit(f'pangoloop: [env] {name!r} is not a variable name (letters, digits and underscores, not starting '
                             'with a digit); fix the configuration file, then run again; nothing was started')
        if name.startswith(('PANGOLOOP_', 'SG_')):
            raise SystemExit(f'pangoloop: [env] {name}: names that start with PANGOLOOP_ or SG_ belong to the engine; choose '
                             'another name in the configuration file, then run again; nothing was started')
        unknown = sorted({word for word in re.findall(r'\{([^{}]*)\}', text) if word not in values})
        if unknown:
            raise SystemExit(f"pangoloop: [env] {name}: unknown {', '.join('{' + word + '}' for word in unknown)}; the names "
                             f"that can be replaced are {', '.join('{' + word + '}' for word in ENV_PLACEHOLDERS)}; fix the "
                             'configuration file, then run again; nothing was started')
        found[name] = re.sub(r'\{([^{}]*)\}', lambda match: values[match.group(1)], text)
    return found
