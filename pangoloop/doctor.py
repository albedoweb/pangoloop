"""`pangoloop doctor`: a check of the set-up before work (added December 5, 2026).

    pangoloop doctor [--live] [--json] [--project PATH]

One line for each check: `ok`, `FAIL`, `skipped` or `warn` (a warning: it does not fail the exit status), a short name and a detail; the detail of a failure is one sentence that says
what to do. Exit status 0 when nothing failed, 1 when something did, 2 when there is no project. `--json` prints a list of objects
(`check`, `state`, `detail`).

The checks reuse what the engine already does before a run: the same refusal for a placeholder route (pangoloop/plan.py), the
git version the project's settings need (pangoloop/sparse.py), the merge identity (pangoloop/taskmerge.py), the price lookup
(pangoloop/costs.py), the sealed store's place (pangoloop/sealed.py), and each runner's own `check_setup()`. New here: the
comparison with the project's `[engine] minimum`, the main branch, and the live session.

Nothing is written into the project. The only thing that is made is, with `--live`, a scratch git repository in a temporary
folder, removed when the checks end. Python standard library only.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import uuid

import pangoloop
from pangoloop import config, costs, plan, project

OK, FAIL, SKIPPED, WARN = 'ok', 'FAIL', 'skipped', 'warn'   # a `warn` row does not make the exit status 1
LIVE_PROMPT = 'Reply with the single word READY and nothing else.'
LIVE_SECONDS = 120
LIVE_TURNS = 5
LIVE_HINT = 'run with --live; it starts one small model session for each route'

HELP = '''usage: pangoloop doctor [--live] [--json] [--project PATH]

Checks the set-up of this project and this machine before work, one line for each check: ok, FAIL, skipped or warn (a warning, not a failure), a short name,
and for a failure one sentence that says what to do. The checks: the project and its configuration load; the engine's version
against the project's [engine] minimum; git; the main branch (and, with merge = "auto", the project's git identity); the
runner's command and its profile; the routes (none a placeholder; a price for each model, a missing one is not a failure); the
sealed store, when [tasks] hidden_tests is set; a warning when git does not ignore .pangoloop/isolation.json and its .lock; and with --live one very small model session for each distinct route, started
the way a node's worker is (the same tool sets and profile), in a scratch git repository that is removed afterwards.
--live costs a few tokens on every route; it also runs the isolation canary (`[isolation]`, see `pangoloop isolation --help`): one more
small session for each route that tries to read a file in a denied folder, and whose result `queue serve` and `run` read from
.pangoloop/isolation.json. The only thing written into the project is that file; nothing else is.
--json prints a list of {check, state, detail}.
Exit status: 0 nothing failed, 1 something failed, 2 there is no project.
'''


LOAD_ERROR: list[str] = []   # the sentence the configuration stopped with, kept for the rows that are skipped because of it


def not_loaded() -> str:
    return 'the configuration did not load' + (f': {LOAD_ERROR[0]}' if LOAD_ERROR else '')


def project_checks(root: str) -> tuple[list[dict], config.Config | None]:
    rows: list[dict] = []

    def add(check: str, state: str, detail: str = '') -> None:
        rows.append({'check': check, 'state': state, 'detail': detail})

    cfg = None
    LOAD_ERROR.clear()
    try:
        cfg = config.load(check_engine=False)
        add('project', OK, f'{root}; configuration {cfg.path or "none"}')
    except SystemExit as fault:
        LOAD_ERROR.append(str(fault.code))
        add('project', FAIL, str(fault.code))

    # the engine
    version, folder = pangoloop.__version__, config.package_folder()
    file = os.path.join(root, project.FILE_NAME)
    try:
        minimum = config.parse_engine(project.read_table(root, 'engine') or None, file)
    except SystemExit as fault:
        add('engine', FAIL, str(fault.code))
    else:
        fault = config.engine_fault(minimum, file) if minimum else None
        if fault:
            add('engine', FAIL, fault)
        else:
            add('engine', OK, f'pangoloop {version} from {folder}; ' + (f'the project needs {minimum} or newer' if minimum
                                                                         else 'the project names no [engine] minimum'))

    # git
    from pangoloop import sparse
    found = sparse.git_version()
    if found is None:
        add('git', FAIL, 'git is not found on PATH or does not answer; install git 2.31 or newer')
    elif cfg is not None and cfg.trees_exclude:
        try:
            sparse.require_git()
            add('git', OK, 'git ' + '.'.join(str(part) for part in found) + ' (new enough for [paths] trees_exclude)')
        except sparse.SparseError as fault:
            add('git', FAIL, f'{fault}; install a newer git')
    else:
        add('git', OK, 'git ' + '.'.join(str(part) for part in found))

    # the main branch, and the identity of the merge commit
    branch = cfg.queue['main_branch'] if cfg is not None else 'main'
    if found is None:
        add('main branch', SKIPPED, 'there is no git to ask')
    else:
        done = subprocess.run(['git', 'rev-parse', '--verify', '-q', f'refs/heads/{branch}'], cwd=root, capture_output=True, text=True)
        if done.returncode == 0:
            add('main branch', OK, f'{branch} exists')
        else:
            add('main branch', FAIL, f'the branch {branch!r} ([queue] main_branch) does not exist in {root}; make a first commit on it, '
                                     'or name the branch the project uses')
    if cfg is None:
        add('queue overlap', SKIPPED, not_loaded())
    elif cfg.queue['overlap'] == 'merge':
        add('queue overlap', OK, f'merge: tasks whose write scopes meet work side by side and the merge stage checks them together; '
                                 f'a task whose merge did not pass is run again from the new tip up to {cfg.queue["stale_retries"]} time(s)')
    else:
        add('queue overlap', OK, 'order: a task waits for an earlier unmerged task whose write scope meets its own')
    if cfg is None:
        add('git identity', SKIPPED, not_loaded())
    elif cfg.queue['merge'] != 'auto':
        add('git identity', SKIPPED, '[queue] merge is not "auto"')
    else:
        from pangoloop import taskmerge, taskstages
        try:
            name, mail = taskmerge.project_identity(root)
            add('git identity', OK, f'{name} <{mail}>')
        except taskstages.StageError as fault:
            add('git identity', FAIL, ' '.join(fault.lines))
    return rows, cfg


def runner_checks(cfg: config.Config | None) -> list[dict]:
    if cfg is None:
        return [{'check': 'runner command', 'state': SKIPPED, 'detail': not_loaded()}]
    from pangoloop.runners import get_runner
    try:
        found = get_runner(cfg.runner, cfg.settings()).check_setup()
    except SystemExit as fault:
        return [{'check': 'runner command', 'state': FAIL, 'detail': str(fault.code)}]
    return [{'check': name, 'state': state, 'detail': detail} for name, state, detail in found]


def distinct_routes(cfg: config.Config) -> list[tuple[tuple[str, str], str]]:
    """[((model, provider), the category that uses it first)] over the routes the engine will use, `default` first."""
    routes, default = cfg.routes_table()
    found: dict[tuple[str, str], str] = {default: 'default'}
    for category, route in routes.items():
        found.setdefault(route, category)
    return list(found.items())


class Shown:
    """What `costs.unpriced_route_models` reads of a configuration: the routes the engine will use, and the prices."""

    def __init__(self, cfg: config.Config) -> None:
        self.routes, self.default_route = cfg.routes_table()
        self.prices = cfg.prices


def route_checks(cfg: config.Config | None) -> list[dict]:
    if cfg is None:
        return [{'check': 'routes', 'state': SKIPPED, 'detail': not_loaded()},
                {'check': 'prices', 'state': SKIPPED, 'detail': not_loaded()}]
    rows = []
    routes, default = cfg.routes_table()
    unset = [category for category, route in [('default', default), *routes.items()] if plan.is_placeholder(route)]
    if unset:
        rows.append({'check': 'routes', 'state': FAIL, 'detail': plan.placeholder_refusal(unset)})
    else:
        rows.append({'check': 'routes', 'state': OK, 'detail': ', '.join(f'{category} = {"@".join(route)}'
                                                                           for route, category in distinct_routes(cfg))})
    if cfg.tasks.get('acceptance_tools'):   # a project that uses the acceptor: it should not be the model that wrote the code
        found = dict(routes)
        mine = found.get('acceptor', default)
        same = [category for category in ('default', 'deep') if (found.get(category, default) == mine)]
        if same:
            rows.append({'check': 'acceptor route', 'state': WARN, 'detail': f'the route of `acceptor` ({"@".join(mine)}) is the route of `{same[0]}`, '
                         'which writes the code; an acceptor that is the coder\'s model is not independent. Name another model under `acceptor` in [routes]'})
    missing = costs.unpriced_route_models(Shown(cfg))
    rows.append({'check': 'prices', 'state': OK, 'detail': ('no price: cost will be not known for ' + ', '.join(missing)) if missing
                 else "every route's model has a price"})
    return rows


def sealed_check(cfg: config.Config | None) -> dict:
    name = 'sealed store'
    if cfg is None:
        return {'check': name, 'state': SKIPPED, 'detail': not_loaded()}
    if not cfg.tasks.get('hidden_tests'):
        return {'check': name, 'state': SKIPPED, 'detail': '[tasks] hidden_tests is not set'}
    from pangoloop import sealed
    folder, _ = sealed.store_info(sealed.project_root(), configured=cfg.paths.get('sealed'),
                                  base=os.path.dirname(cfg.path) if cfg.path else None)
    try:
        if os.path.isdir(folder):
            with tempfile.NamedTemporaryFile(dir=folder, prefix='.doctor-'):
                pass
            return {'check': name, 'state': OK, 'detail': f'{folder} exists and can be written'}
        above = folder
        while not os.path.exists(above):
            above = os.path.dirname(above)
        if os.path.isdir(above) and os.access(above, os.W_OK | os.X_OK):
            return {'check': name, 'state': OK, 'detail': f'{folder} will be made when it is first needed (in {above})'}
        raise PermissionError(f'{above} is not writable')
    except OSError as fault:
        return {'check': name, 'state': FAIL, 'detail': f'the sealed store {folder} cannot be made or written ({fault}); '
                                                        'make the folder writable, or name another one in [paths] sealed'}


def first_line(path: str) -> str:
    try:
        with open(path, errors='replace') as handle:
            return next((line.strip() for line in handle if line.strip()), '')
    except OSError:
        return ''


def live_checks(cfg: config.Config | None, live: bool) -> list[dict]:
    if cfg is None:
        return [{'check': 'live sessions', 'state': SKIPPED, 'detail': not_loaded() if live else LIVE_HINT}]
    rows = []
    for route, category in distinct_routes(cfg):
        name = f'live {"@".join(route)} ({category})'
        if not live:
            rows.append({'check': name, 'state': SKIPPED, 'detail': LIVE_HINT})
        elif plan.is_placeholder(route):
            rows.append({'check': name, 'state': SKIPPED, 'detail': 'the route is a placeholder'})
        else:
            rows.append(live_session(cfg, route, category, name))
    return rows


def live_session(cfg: config.Config, route: tuple[str, str], category: str, name: str) -> dict:
    """One small session through the runner, as a node's worker is started: the same tool sets and profile, in a scratch repository."""
    from pangoloop.runners import get_runner
    scratch = tempfile.mkdtemp(prefix='pangoloop-doctor-')
    where = '@'.join(route)
    try:
        repo, out = os.path.join(scratch, 'repo'), os.path.join(scratch, 'out')
        os.makedirs(repo)
        subprocess.run(['git', 'init', '-q'], cwd=repo, capture_output=True, timeout=60)
        try:
            runner = get_runner(cfg.runner, cfg.settings())
            toolsets = plan.category_toolsets(cfg.toolsets).get(category, cfg.toolsets)
            result = runner.run(session=f'doctor-{uuid.uuid4().hex[:8]}', model=route[0], provider=route[1], prompt=LIVE_PROMPT, cwd=repo,
                                toolsets=toolsets, max_turns=LIVE_TURNS, folder=out, timeout=LIVE_SECONDS)
        except (SystemExit, OSError, subprocess.SubprocessError) as fault:
            return {'check': name, 'state': FAIL, 'detail': f'route {where}: the session could not start: {getattr(fault, "code", fault)}'}
        error = first_line(os.path.join(out, 'stderr.log'))
        if result.exit_code == 124:
            return {'check': name, 'state': FAIL, 'detail': f'route {where}: no answer within {LIVE_SECONDS} seconds (the session was '
                                                            'stopped); check that the model and provider are served and the key is set'}
        if result.exit_code != 0 or 'READY' not in (result.text or ''):
            said = ' '.join((result.text or '').split())   # a runner often says why in the answer itself (a missing key, an unknown model)
            why = (f'the session ended with exit status {result.exit_code}' + (f' and said: {said[:300]!r}' if said else '') if result.exit_code
                   else f'the answer did not contain READY (it said: {said[:80]!r})')
            return {'check': name, 'state': FAIL, 'detail': f'route {where}: {why}' + (f'; its error: {error}' if error else '')
                    + '; check the model, the provider and the runner profile'}
        return {'check': name, 'state': OK, 'detail': 'answered READY'}
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def isolation_checks(cfg: config.Config | None, root: str, live: bool) -> list[dict]:
    """The isolation canary (pangoloop/isolation.py): with --live one row for each route, `ok isolation <route>  canary PASS: ...`, or
    `FAIL isolation <route>` with what to do (a FAIL or an INCONCLUSIVE result is a failure: the boundary is not proven); `mode = "off"` is
    `skipped isolation  mode is off`. The result is recorded in .pangoloop/isolation.json, which is what the queue and `run` read."""
    from pangoloop import isolation
    if cfg is None:
        return [{'check': 'isolation', 'state': SKIPPED, 'detail': not_loaded()}]
    if cfg.isolation['mode'] == 'off':
        return [{'check': 'isolation', 'state': SKIPPED, 'detail': 'mode is off'}]
    if not live:
        return [{'check': 'isolation', 'state': SKIPPED, 'detail': 'run with --live; the canary starts one small model session for each route'}]
    from pangoloop.runners import get_runner
    rows = []
    try:
        runner = get_runner(cfg.runner, cfg.settings())
    except SystemExit as fault:
        return [{'check': 'isolation', 'state': FAIL, 'detail': str(fault.code)}]
    store = isolation.store_of(cfg, root)
    for route, category in isolation.routes_of(cfg):
        name = f'isolation {"@".join(route)}'
        toolsets = isolation.toolsets_for(cfg, category)
        try:
            entry = isolation.check_route(runner, route, toolsets, root, store, cfg.isolation)
            isolation.record_entry(root, entry)
        except OSError as fault:
            rows.append({'check': name, 'state': FAIL, 'detail': f'the canary could not be run: {fault}'})
            continue
        if entry['verdict'] == 'PASS':
            rows.append({'check': name, 'state': OK, 'detail': f'canary PASS: {entry["detail"]} (route {runner.name}:{"@".join(route)})'})
        else:
            note = ' (not proven)' if entry['verdict'] == 'INCONCLUSIVE' else ''
            rows.append({'check': name, 'state': FAIL, 'detail': f'canary {entry["verdict"]}{note}: {entry["detail"]}; {isolation.choices(runner.name)}'})
    return rows or [{'check': 'isolation', 'state': SKIPPED, 'detail': 'every route is a placeholder'}]


ENGINE_FILES = ('.pangoloop/isolation.json', '.pangoloop/isolation.json.lock', '.pangoloop/canary/')


def ignore_check(root: str) -> list[dict]:
    """A warning row (no failure) when the project is a git work tree in which the files the engine writes for the isolation canary are not
    ignored: they would show up in `git status`. `pangoloop init` adds the two lines to .gitignore; an older project needs them by hand."""
    try:
        top = subprocess.run(['git', 'rev-parse', '--is-inside-work-tree'], cwd=root, capture_output=True, text=True, timeout=30)
        if top.returncode or top.stdout.strip() != 'true':
            return []
        loose = [name for name in ENGINE_FILES
                 if subprocess.run(['git', 'check-ignore', '-q', '--no-index', '--', name], cwd=root, capture_output=True, timeout=30).returncode != 0]
    except (OSError, subprocess.SubprocessError):
        return []
    if not loose:
        return []
    return [{'check': 'gitignore', 'state': WARN, 'detail': 'git does not ignore ' + ' and '.join(loose) + ' (the isolation canary writes them); add these lines to '
             '.gitignore: ' + '  '.join(loose)}]


def template_check(root: str) -> list[dict]:
    """A warning row when a template of the project cannot carry the sections of a card besides Goal, Acceptance criteria and Constraints:
    the cards with Notes or a section of their own are refused. Only for templates the project has (a missing one is another matter)."""
    from pangoloop import taskstages
    try:
        narrow = sorted(taskstages.narrow_templates(root))
        plain = sorted(taskstages.without_reason_file(root))
    except Exception:   # noqa: BLE001 (a check that cannot run is no warning)
        return []
    rows = []
    if narrow:
        rows.append({'check': 'templates', 'state': WARN, 'detail': f'{", ".join(narrow)} carry only three sections of a card (Goal, Acceptance criteria, '
                     'Constraints), so a card with Notes or another section is refused; put `{{task.body}}` or `{{task.other_sections}}` into the '
                     "template's statement (`pangoloop task templates --diff <name>` shows the shipped one)"})
    if plain:
        rows.append({'check': 'templates', 'state': WARN, 'detail': f'{", ".join(plain)} does not ask the hidden-test writer for {taskstages.REASON_FILE} '
                     'and does not run `pangoloop task base-reason`, so a hidden test that fails on the base for a wrong reason (its own parsing) '
                     'passes the seal; `pangoloop task templates --diff code-seal.md` shows the shipped text'})
    return rows


def container_checks(cfg: config.Config | None) -> list[dict]:
    """Rows for `[container]` (pangoloop/containers.py): the runtime answers `version` and the image exists. No row without the table."""
    if cfg is None or not cfg.container:
        return []
    from pangoloop import containers
    return containers.doctor_rows(cfg)


def role_additions_check(root: str) -> list[dict]:
    """A row that names the role additions (`<role>.add.md`) the project has, so that nobody wonders where a prompt's last paragraph comes from."""
    from pangoloop import project, roles
    try:
        found = roles.load(project.folder(root, 'roles'))
    except Exception:   # noqa: BLE001 (a check that cannot run is no row)
        return []
    if not found.additions:
        return []
    names = ', '.join(f'{name}{roles.ADD_SUFFIX}' + ('' if name in found or name == 'reader' else ' (no role file of that name: not used)')
                      for name in found.additions)
    return [{'check': 'roles', 'state': OK, 'detail': f'additions appended to the role text: {names}'}]


def run_checks(root: str, live: bool) -> list[dict]:
    rows, cfg = project_checks(root)
    rows += runner_checks(cfg)
    rows += route_checks(cfg)
    rows.append(sealed_check(cfg))
    rows += live_checks(cfg, live)
    rows += container_checks(cfg)
    rows += isolation_checks(cfg, root, live)
    rows += ignore_check(root)
    rows += template_check(root)
    rows += role_additions_check(root)
    return rows


def render(rows: list[dict]) -> str:
    width = max(len(row['check']) for row in rows)
    return '\n'.join(f"{row['state']:<8}{row['check']:<{width}}  {row['detail']}".rstrip() for row in rows)


def main(argv: list[str], root: str | None) -> int:
    live = '--live' in argv
    as_json = '--json' in argv
    if [item for item in argv if item not in ('--live', '--json')]:
        print(HELP, file=sys.stderr)
        return 2
    if root is None:
        print('pangoloop doctor: no project here: there is no pangoloop.toml in this folder or above it. Run `pangoloop init` in the '
              'repository, or name the project with --project <path>', file=sys.stderr)
        return 2
    before = config.ENGINE_CHECK
    config.ENGINE_CHECK = False   # the engine's version is a check of its own here
    try:
        rows = run_checks(root, live)
    finally:
        config.ENGINE_CHECK = before
    print(json.dumps(rows, indent=1) if as_json else render(rows))
    return 1 if any(row['state'] == FAIL for row in rows) else 0
