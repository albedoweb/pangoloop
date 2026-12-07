"""The project's own commands in a container with limits (December 6, 2026). Python standard library only.

On macOS there are no cgroups: a build or a headless browser started by a check can take the machine's memory and load. With a
`[container]` table in `pangoloop.toml` the engine runs the commands the project names there (its `[tasks] checks`, its
`tests_compile`, the command of a measured requirement, and the command `pangoloop task observe` runs) in a container of the project's
image, with a memory, cpu and process limit. Without the table nothing here is called and every command runs on the host as before.

One command, `run`:

  1. takes a machine-wide slot (`max_containers` lock files under `~/.pangoloop/containers/`; waiting is measured and is not part of
     the command's time);
  2. `create`s a container with the limits, the named volumes, the working folder, the environment in an env file (never in the
     command line) and the labels `pangoloop.run` and `pangoloop.project`;
  3. puts the tree in: by default (`tree = "mount"`) the run's own tree is bind-mounted read-write at the working folder, so what the
     command writes is on the host at once and nothing is copied (a linked worktree's main `.git` folder is mounted at its own path,
     read-only, so that git works inside); with `tree = "copy"` the tree is copied in as a tar stream owned by the image's user,
     without `.git`, the `[paths] trees_exclude` paths and what git ignores. Then `start -a`s it under the time limit, and polls its memory;
  4. with `copy`, copies the `outputs` paths back to the tree (with a mount they are on the host already);
  5. always removes the container and gives the slot back.

Only the environment the engine adds goes into the container: the names of `[env]` and those that begin with `PANGOLOOP_` or `SG_`;
the host's own PATH, HOME and secrets stay outside. A runtime that is missing or refuses to create a container is a failed command
with a sentence that names it (exit 125), never a quiet run on the host.

The runtime is called as `<runtime> create|cp|start|stats|kill|rm|ps|version|image ...`, the Docker command line."""
import fcntl
import json
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import threading
import time


SLOT_FOLDER = os.path.join('~', '.pangoloop', 'containers')
SLOT_POLL_SECONDS = 0.5      # how often a waiting command looks for a free slot
STATS_SECONDS = 2.0          # how often the memory of a running container is read
CALL_SECONDS = 600           # a runtime call other than the command itself (a copy of a big tree) may take this long
FAILED = 125                 # the exit of a command the runtime could not start (Docker's own code for it)
TIMEOUT_EXIT = 124           # the same exit the engine gives a command that ran past its limit
ENV_PREFIXES = ('PANGOLOOP_', 'SG_')
UNITS = {'b': 1, 'kb': 1000, 'kib': 1024, 'mb': 1000 ** 2, 'mib': 1024 ** 2, 'gb': 1000 ** 3, 'gib': 1024 ** 3, 'tb': 1000 ** 4, 'tib': 1024 ** 4}


class ContainerError(Exception):
    """The runtime could not do what a command needs; the text is the sentence for the command's output."""


def settings_of(source) -> dict:
    """The `[container]` settings of a Config (or the dict itself); {} when the project has none."""
    if isinstance(source, dict):
        return source
    return getattr(source, 'container', None) or {}


def engine_command(command: str) -> bool:
    """True for a command of the engine itself (`pangoloop ...`, `python3 -m pangoloop ...`): it never goes into a container."""
    words = command.split()
    if not words:
        return False
    if os.path.basename(words[0]) == 'pangoloop':
        return True
    return len(words) > 2 and os.path.basename(words[0]).startswith('python') and words[1] == '-m' and words[2] == 'pangoloop'


def kind_of(cfg, command: str) -> str | None:
    """`checks` or `tests_compile` when `command` is, word for word, one of the project's `[tasks] checks` or its `tests_compile` and the
    table `[container]` applies to that kind; else None (also for every command of the engine)."""
    settings = settings_of(cfg)
    if not settings or engine_command(command):
        return None
    tasks = getattr(cfg, 'tasks', None) or {}
    text = command.strip()
    if 'checks' in settings['applies'] and text in [str(item).strip() for item in tasks.get('checks') or []]:
        return 'checks'
    if 'tests_compile' in settings['applies'] and text == str(tasks.get('tests_compile') or '').strip():
        return 'tests_compile'
    return None


def container_env(cfg, env: dict) -> dict:
    """What of a command's environment goes into the container: the names of `[env]`, `PANGOLOOP_*` and `SG_*`; no value with a line break."""
    named = set(getattr(cfg, 'env', None) or {})
    return {key: value for key, value in env.items() if (key in named or key.startswith(ENV_PREFIXES)) and '\n' not in str(value)}


def maybe_run(cfg, kind: str | None, command: str, tree: str, env: dict, timeout: float | None, label: str, give_up=None):
    """The call for every place that runs a project command: `kind` is one of `checks`, `tests_compile`, `measure`, `observe`; `cfg` is the
    loaded configuration (its `container`, `tasks` and `env`). Returns None when the command is to run on the host (no `[container]`, the
    kind is not in `applies`, or it is a command of the engine), else what `run` returns: (exit code, output, seconds, record).
    The whole environment of the command may be passed; only the part `container_env` lets through goes in."""
    settings = settings_of(cfg)
    if not settings or kind not in settings['applies'] or engine_command(command):
        return None
    return run(settings, command, tree, container_env(cfg, env), timeout, label, give_up=give_up, exclude=list(getattr(cfg, 'trees_exclude', None) or []))


# ---------------------------------------------------------------- the slots

def slot_folder() -> str:
    return os.path.expanduser(SLOT_FOLDER)


def acquire(count: int, give_up=None, say=None) -> tuple[int, float]:
    """(a file descriptor that holds one of the `count` slot locks, the seconds waited for it). Non-blocking tries in a loop; the lock of a
    process that dies is gone with it. `give_up()` true while waiting: ContainerError."""
    os.makedirs(slot_folder(), exist_ok=True)
    began = time.time()
    told = False
    while True:
        for number in range(count):
            descriptor = os.open(os.path.join(slot_folder(), f'slot-{number}.lock'), os.O_RDWR | os.O_CREAT, 0o600)
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return descriptor, round(time.time() - began, 3)
            except OSError:
                os.close(descriptor)
        if give_up is not None and give_up():
            raise ContainerError('the run was stopped while the command waited for a free container slot')
        if not told and say is not None:
            say(f'containers: waiting for a free slot (max_containers = {count}); the wait is not counted as the command\'s time')
            told = True
        time.sleep(SLOT_POLL_SECONDS)


def release(descriptor: int) -> None:
    try:
        os.close(descriptor)   # closing the file drops the lock
    except OSError:
        pass


# ---------------------------------------------------------------- the runtime

def call(runtime: str, *args: str, timeout: float = CALL_SECONDS) -> subprocess.CompletedProcess:
    """One call of the runtime, output captured. ContainerError when the runtime cannot be started or does not answer in time."""
    try:
        return subprocess.run([runtime, *args], capture_output=True, text=True, errors='replace', stdin=subprocess.DEVNULL, timeout=timeout)
    except FileNotFoundError:
        raise ContainerError(f'the container runtime `{runtime}` was not found; install it, or put the path of it in [container] runtime') from None
    except OSError as error:
        raise ContainerError(f'the container runtime `{runtime}` could not be started: {error.strerror or error}') from None
    except subprocess.TimeoutExpired:
        raise ContainerError(f'`{runtime} {args[0]}` did not end in {timeout:g} seconds') from None


def tail(text: str, limit: int = 300) -> str:
    return (text or '').strip()[-limit:]


def memory_bytes(text: str) -> int | None:
    """`123.4MiB / 6GiB` (the first part), `1.2GB`, `0B` -> bytes; None when it is not a size."""
    found = re.match(r'\s*([0-9]*\.?[0-9]+)\s*([A-Za-z]+)', text or '')
    scale = UNITS.get(found.group(2).lower()) if found else None
    return round(float(found.group(1)) * scale) if found and scale else None


def memory_text(size: int | None) -> str | None:
    if size is None:
        return None
    for suffix, divisor in (('GiB', 1024 ** 3), ('MiB', 1024 ** 2), ('KiB', 1024)):
        if size >= divisor:
            return f'{size / divisor:.1f}{suffix}'
    return f'{size}B'


class Peak(threading.Thread):
    """Reads `stats` of the running container every STATS_SECONDS and keeps the highest memory use."""

    def __init__(self, runtime: str, container: str) -> None:
        super().__init__(daemon=True)
        self.runtime, self.container = runtime, container
        self.stopped = threading.Event()
        self.peak: int | None = None

    def run(self) -> None:
        while True:
            try:
                done = call(self.runtime, 'stats', '--no-stream', '--format', '{{.MemUsage}}', self.container, timeout=30)
                size = memory_bytes(done.stdout) if done.returncode == 0 else None
            except ContainerError:
                size = None
            if size is not None and (self.peak is None or size > self.peak):
                self.peak = size
            if self.stopped.wait(STATS_SECONDS):
                return

    def stop(self) -> int | None:
        self.stopped.set()
        self.join(timeout=40)
        return self.peak


def git_folder_to_mount(tree: str) -> str | None:
    """The main repository's git folder when `tree` is a linked worktree (its `.git` is a file that points into it), else None: a plain
    checkout carries its `.git` inside the tree, which a mount already shows. Mounted at the same absolute path, so the pointer stays true."""
    if not os.path.isfile(os.path.join(tree, '.git')):
        return None
    try:
        done = subprocess.run(['git', '-C', tree, 'rev-parse', '--path-format=absolute', '--git-common-dir'], capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    folder = done.stdout.strip() if done.returncode == 0 else ''
    return folder if folder and os.path.isabs(folder) and os.path.isdir(folder) else None


def create_arguments(settings: dict, label: str, project: str, env_file: str, command: str, tree: str | None = None) -> list[str]:
    arguments = ['create']
    if settings.get('memory'):
        arguments += ['--memory', settings['memory'], '--memory-swap', settings['memory']]
    if settings.get('cpus') is not None:
        arguments += ['--cpus', f"{settings['cpus']:g}"]
    if settings.get('pids'):
        arguments += ['--pids-limit', str(settings['pids'])]
    arguments += ['--network', settings.get('network') or 'bridge']
    for volume in settings.get('volumes') or []:
        arguments += ['-v', volume]
    if tree is not None:   # `tree = "mount"`
        arguments += ['-v', f"{os.path.abspath(tree)}:{settings['workdir']}"]
        git_folder = git_folder_to_mount(tree)
        if git_folder:
            arguments += ['-v', f'{git_folder}:{git_folder}:ro']
    arguments += ['-w', settings['workdir'], '--env-file', env_file,
                  '--label', f'pangoloop.run={label}', '--label', f'pangoloop.project={project}',
                  settings['image'], 'sh', '-c', command]
    return arguments


def write_env_file(env: dict) -> str:
    """A file (mode 0600) of `NAME=value` lines for `--env-file`; removed by the caller. A name or value that cannot stand in one line is left out."""
    descriptor, path = tempfile.mkstemp(prefix='pangoloop-container-env-')
    with os.fdopen(descriptor, 'w') as handle:
        for key, value in env.items():
            if re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', str(key)) and '\n' not in str(value):
                handle.write(f'{key}={value}\n')
    return path


def run(settings: dict, command: str, tree: str, env: dict, timeout: float | None, label: str, give_up=None, say=print,
        exclude: list[str] | None = None) -> tuple[int, str, int, dict]:
    """(exit code, output, seconds, record). `settings` is `config.container`; `env` the variables to pass (all of them go in); `label` the
    name of the run (the container is labelled with it); `timeout` the seconds the command may run (None: no limit; on the limit the container is
    killed and the exit is 124); `exclude` the `[paths] trees_exclude` that a copy leaves out. `seconds` is the command's own time: the wait for a slot is not in it (`record['waited_seconds']`)."""
    runtime = settings['runtime']
    mount = settings.get('tree', 'mount') != 'copy'
    record = {'runtime': runtime, 'image': settings['image'], 'tree': 'mount' if mount else 'copy', 'memory': settings.get('memory'), 'cpus': settings.get('cpus'),
              'pids': settings.get('pids'), 'network': settings.get('network') or 'bridge', 'command': command[:200],
              'wall_seconds': 0.0, 'waited_seconds': 0.0, 'peak_memory': None, 'peak_memory_bytes': None, 'exit': None}
    project = os.environ.get('PANGOLOOP_PROJECT') or os.path.abspath(tree)
    try:
        slot, waited = acquire(settings.get('max_containers') or 1, give_up, say)
    except ContainerError as error:
        record.update(exit=FAILED, error=str(error))
        return FAILED, f'pangoloop: {error}\n', 0, record
    record['waited_seconds'] = waited
    began = time.time()
    container = None
    env_file = None
    peak = None
    output = ''
    code = FAILED
    try:
        env_file = write_env_file(env)
        made = call(runtime, *create_arguments(settings, label, project, env_file, command, tree if mount else None))
        if made.returncode:
            raise ContainerError(f'`{runtime} create` failed (exit {made.returncode}): {tail(made.stderr or made.stdout)}')
        lines = made.stdout.strip().splitlines()
        container = lines[-1].strip() if lines else ''
        if not container:
            raise ContainerError(f'`{runtime} create` printed no container id')
        os.unlink(env_file)   # read at create; the file is not left behind while the command runs
        env_file = None
        if not mount:
            copy_in(runtime, settings, container, tree, exclude or [])
        watcher = None
        try:
            process = subprocess.Popen([runtime, 'start', '-a', container], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                       errors='replace', stdin=subprocess.DEVNULL, start_new_session=True)
        except OSError as error:
            raise ContainerError(f'the container runtime `{runtime}` could not be started: {error.strerror or error}') from None
        watcher = Peak(runtime, container)
        watcher.start()
        try:
            try:
                output, _ = process.communicate(timeout=timeout)
                code = process.returncode
            except subprocess.TimeoutExpired:
                try:
                    call(runtime, 'kill', container, timeout=60)
                except ContainerError:
                    pass
                process.kill()
                output, _ = process.communicate()
                code = TIMEOUT_EXIT
                output = (output or '') + f'\n(no result after {timeout:g} seconds; the command was stopped)'
        finally:
            peak = watcher.stop()
        for path in [] if mount else settings.get('outputs') or []:   # with a mount they are on the host already
            copy_back(runtime, container, settings['workdir'], tree, path)
    except ContainerError as error:
        code = FAILED
        output = f'pangoloop: [container] {error}\n'
        record['error'] = str(error)
    finally:
        if env_file:
            try:
                os.unlink(env_file)
            except OSError:
                pass
        if container:
            try:
                call(runtime, 'rm', '-f', container, timeout=120)
            except ContainerError:
                pass
        release(slot)
    seconds = time.time() - began
    record.update(exit=code, wall_seconds=round(seconds, 1), peak_memory_bytes=peak, peak_memory=memory_text(peak))
    return code, output or '', round(seconds), record


def user_of(runtime: str, image: str) -> tuple[int, int]:
    """(uid, gid) of the image's user, asked of the image itself (a user named `node` has no number in the image's configuration)."""
    done = call(runtime, 'run', '--rm', '--entrypoint', 'sh', image, '-c', 'echo "$(id -u):$(id -g)"', timeout=120)
    lines = done.stdout.strip().splitlines() if done.returncode == 0 else []
    found = re.fullmatch(r'(\d+):(\d+)', lines[-1].strip()) if lines else None
    if not found:
        raise ContainerError(f'could not read the user of the image `{image}` (`{runtime} run` exit {done.returncode}): {tail(done.stderr or done.stdout)}')
    return int(found.group(1)), int(found.group(2))


def files_to_copy(tree: str, exclude: list[str]) -> list[str]:
    """Relative paths of the files and links of `tree` for `tree = "copy"`: what git tracks or does not ignore (a folder that is no git
    checkout: everything), never `.git`, never a `[paths] trees_exclude` path."""
    try:
        done = subprocess.run(['git', '-C', tree, 'ls-files', '-z', '--cached', '--others', '--exclude-standard'], capture_output=True, text=True,
                              errors='replace', stdin=subprocess.DEVNULL, timeout=120)
        listed = [item for item in done.stdout.split('\0') if item] if done.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        listed = None
    if listed is None:
        listed = []
        for folder, names, files in os.walk(tree):
            names[:] = [name for name in names if name != '.git']
            listed += [os.path.relpath(os.path.join(folder, name), tree) for name in files]
    skipped = [item.strip('/') for item in exclude]
    found = []
    for path in sorted(set(listed)):
        if path == '.git' or path.startswith('.git/') or any(path == item or path.startswith(item + '/') for item in skipped):
            continue
        full = os.path.join(tree, path)
        if os.path.islink(full) or os.path.isfile(full):
            found.append(path)
    return found


def tar_of(tree: str, paths: list[str], stream, uid: int, gid: int) -> None:
    """Writes `paths` of `tree` to `stream` as a tar archive whose every entry, folders included, belongs to uid:gid."""
    with tarfile.open(fileobj=stream, mode='w|') as archive:
        folders = {''}
        for path in paths:
            folder = os.path.dirname(path)
            while folder and folder not in folders:
                folders.add(folder)
                folder = os.path.dirname(folder)
        for folder in sorted(folders):
            info = archive.gettarinfo(os.path.join(tree, folder) if folder else tree, arcname=folder or '.')
            info.uid, info.gid, info.uname, info.gname = uid, gid, '', ''
            archive.addfile(info)
        for path in paths:
            info = archive.gettarinfo(os.path.join(tree, path), arcname=path)
            info.uid, info.gid, info.uname, info.gname = uid, gid, '', ''
            if info.isreg():
                with open(os.path.join(tree, path), 'rb') as handle:
                    archive.addfile(info, handle)
            else:
                archive.addfile(info)


def copy_in(runtime: str, settings: dict, container: str, tree: str, exclude: list[str]) -> None:
    """`tree = "copy"`: the tree goes into the container's working folder owned by the image's user (`cp -a` keeps the owner of the archive)."""
    uid, gid = user_of(runtime, settings['image'])
    paths = files_to_copy(tree, exclude)
    try:
        process = subprocess.Popen([runtime, 'cp', '-a', '-', f"{container}:{settings['workdir']}"], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.PIPE)
    except OSError as error:
        raise ContainerError(f'the container runtime `{runtime}` could not be started: {error.strerror or error}') from None
    try:
        tar_of(tree, paths, process.stdin, uid, gid)
    except (OSError, ValueError):
        pass   # the runtime closed the pipe: its answer below says why
    finally:
        try:
            process.stdin.close()
        except OSError:
            pass
    error = process.stderr.read()   # not `communicate()`: before Python 3.12 it flushes the stdin that was closed above and raises
    process.stderr.close()
    process.wait()
    if process.returncode:
        raise ContainerError(f'`{runtime} cp` of the tree into the container failed (exit {process.returncode}): {tail(error.decode(errors="replace"))}')


def copy_back(runtime: str, container: str, workdir: str, tree: str, path: str) -> bool:
    """One `outputs` path from the container to the tree; a path the command did not make is skipped (False)."""
    inside = f"{container}:{workdir.rstrip('/')}/{path.strip('/')}"
    target = os.path.join(tree, path.strip('/'))
    made = None   # the first folder this call makes: removed again when the container has no such path
    folder = target if path.endswith('/') else os.path.dirname(target)
    while folder and not os.path.exists(folder):
        made, folder = folder, os.path.dirname(folder)
    try:
        os.makedirs(target if path.endswith('/') else os.path.dirname(target), exist_ok=True)
        copied = call(runtime, 'cp', inside + '/.' if path.endswith('/') else inside, target).returncode == 0
    except (ContainerError, OSError):
        copied = False
    if not copied and made:
        shutil.rmtree(made, ignore_errors=True)
    return copied


# ---------------------------------------------------------------- the end of a run, the doctor

def remove_run(source, name: str) -> int:
    """Removes every container labelled with the run `name` (`pangoloop.run=<name>`); how many were found. 0 without `[container]`, and
    when the runtime cannot be asked (that is not a fault of the stop)."""
    settings = settings_of(source)
    if not settings or not name:
        return 0
    runtime = settings['runtime']
    try:
        found = call(runtime, 'ps', '-aq', '--filter', f'label=pangoloop.run={name}', timeout=60)
        if found.returncode:
            return 0
        names = found.stdout.split()
        for container in names:
            call(runtime, 'rm', '-f', container, timeout=120)
        return len(names)
    except ContainerError:
        return 0


def doctor_rows(cfg) -> list[dict]:
    """Rows for `pangoloop doctor`: the runtime answers `version`, and the image exists. Nothing when the project has no `[container]`."""
    settings = settings_of(cfg)
    if not settings:
        return []
    runtime, image = settings['runtime'], settings['image']
    if not settings['applies']:   # the table is kept but switched off: nothing to ask of the runtime
        return [{'check': 'container runtime', 'state': 'ok', 'detail': '[container] applies is empty: no stage runs in a container'}]
    rows = []
    try:
        done = call(runtime, 'version', timeout=60)
        if done.returncode:
            rows.append({'check': 'container runtime', 'state': 'FAIL',
                         'detail': f'`{runtime} version` exited {done.returncode}: {tail(done.stderr or done.stdout, 200)}. Start the runtime (for Docker, Docker Desktop)'})
            return rows + [{'check': 'container image', 'state': 'skipped', 'detail': 'the runtime does not answer'}]
        rows.append({'check': 'container runtime', 'state': 'ok', 'detail': f'`{runtime} version` answers'})
    except ContainerError as error:
        return [{'check': 'container runtime', 'state': 'FAIL', 'detail': str(error)},
                {'check': 'container image', 'state': 'skipped', 'detail': 'the runtime does not answer'}]
    try:
        done = call(runtime, 'image', 'inspect', image, timeout=60)
    except ContainerError as error:
        return rows + [{'check': 'container image', 'state': 'FAIL', 'detail': str(error)}]
    if done.returncode:
        rows.append({'check': 'container image', 'state': 'FAIL', 'detail': f'the image `{image}` is not there; build or pull it (`{runtime} build -t {image} .`)'})
    else:
        rows.append({'check': 'container image', 'state': 'ok', 'detail': f'the image `{image}` exists'})
    return rows


# ---------------------------------------------------------------- the containers of Hermes workers (`[runner.hermes] profiles`)

HERMES_LABEL = 'hermes-agent=1'
DOCKER_PLACES = ('~/.docker/bin/docker', '/Applications/Docker.app/Contents/Resources/bin/docker')
SESSION_PREFIX = 30   # the characters of a session id that the task id label of a container holds
INSPECT_FORMAT = '{{index .Config.Labels "hermes-task-id"}} {{range .Mounts}}{{.Source}}|{{.Destination}} {{end}}'


def hermes_wanted(cfg) -> bool:
    """True when the project can have Hermes workers in containers: it has `[container]` or `[runner.hermes] profiles`."""
    profiles = ((getattr(cfg, 'runner_settings', None) or {}).get('hermes') or {}).get('profiles')
    return bool(settings_of(cfg) or profiles)


def find_runtime(cfg) -> str | None:
    """The container runtime for the workers' containers: `[container] runtime`, else `docker` on PATH, else the two places Docker Desktop puts it."""
    named = settings_of(cfg).get('runtime')
    if named:
        return named
    found = shutil.which('docker')
    if found:
        return found
    for place in DOCKER_PLACES:
        path = os.path.expanduser(place)
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return None


def session_id_of(events_path: str) -> str:
    """The `session_id` of the last `result` event of a Hermes stream ('' when there is none or the file cannot be read)."""
    found = ''
    try:
        with open(events_path, errors='replace') as handle:
            for line in handle:
                if '"session_id"' not in line:
                    continue
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if isinstance(event, dict) and event.get('type') == 'result' and isinstance(event.get('session_id'), str):
                    found = event['session_id']
    except OSError:
        return ''
    return found


def host_path(path: str) -> str:
    """A mount source as the host knows it: Docker Desktop shows a host folder under `/host_mnt`."""
    path = os.path.normpath(path)
    return path[len('/host_mnt'):] if path.startswith('/host_mnt/') else path


def same_places(path: str) -> set[str]:
    return {os.path.normpath(path), os.path.realpath(path)}


def inside(path: str, folder: str) -> bool:
    return any(a == b or a.startswith(b.rstrip('/') + '/') for a in same_places(path) for b in same_places(folder))


def hermes_containers(runtime: str, profile: str | None = None) -> list[tuple[str, str, list[tuple[str, str]]]]:
    """[(container id, task id label, [(mount source, mount destination)])] for the containers labelled `hermes-agent=1` (and `hermes-profile=<profile>`)."""
    arguments = ['ps', '-aq', '--filter', f'label={HERMES_LABEL}']
    if profile:
        arguments += ['--filter', f'label=hermes-profile={profile}']
    listed = call(runtime, *arguments, timeout=60)
    found = []
    for container in listed.stdout.split() if listed.returncode == 0 else []:
        seen = call(runtime, 'inspect', '--format', INSPECT_FORMAT, container, timeout=60)
        if seen.returncode:
            continue
        words = seen.stdout.split()
        task = words[0] if words and '|' not in words[0] else ''
        mounts = [tuple(item.rsplit('|', 1)) for item in words[1 if task else 0:] if '|' in item]
        found.append((container, task, mounts))
    return found


def workspace_of(mounts: list[tuple[str, str]]) -> str | None:
    return next((host_path(source) for source, destination in mounts if destination == '/workspace'), None)


def remove_hermes(cfg, wanted, profile: str | None = None) -> int:
    """Removes the Hermes containers for which `wanted(task id, workspace source or None)` is true; how many. 0, silently, when there is no runtime or it
    cannot be asked."""
    runtime = find_runtime(cfg)
    if not runtime:
        return 0
    removed = 0
    try:
        for container, task, mounts in hermes_containers(runtime, profile):
            if wanted(task, workspace_of(mounts)):
                call(runtime, 'rm', '-f', container, timeout=120)
                removed += 1
    except ContainerError:
        return removed
    return removed


def remove_worker_boxes(cfg, profile: str, session: str, cwd: str) -> int:
    """After a worker's session: its containers go. Those whose task id holds the first 30 characters of the session id; when the session id is not
    known, those whose /workspace mount is the worker's working folder."""
    if not hermes_wanted(cfg):
        return 0
    if session:
        key = session[:SESSION_PREFIX]
        return remove_hermes(cfg, lambda task, workspace: key in task, profile or None)
    return remove_hermes(cfg, lambda task, workspace: workspace is not None and bool(same_places(workspace) & same_places(cwd)), profile or None)


def remove_worker_boxes_of_run(cfg, runs_folder: str, name: str) -> int:
    """The end of a run, `stop` and the sweep of an ended run: the Hermes containers whose /workspace mount lies inside the run's folder
    (`<runs folder>/<name>`) go. The caller knows the run is not live."""
    if not hermes_wanted(cfg) or not name:
        return 0
    folder = os.path.join(runs_folder, name)
    return remove_hermes(cfg, lambda task, workspace: workspace is not None and inside(workspace, folder))
