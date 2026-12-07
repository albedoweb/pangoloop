"""A stand-in for the container runtime (the Docker command line), for the tests of pangoloop/containers.py. A test copies this file into a
temporary folder, makes it executable and names it in `[container] runtime`; the state (containers, the log of every call) is kept in the
folder `state` beside the copy. No real runtime is ever called.

It understands `run` (only the question for the image's user), `cp -a -` (a tar stream, with the owners kept in `owners.json`), a bind mount `-v /host:/dest[:ro]` of `create` (a link to the host folder), `version`, `image inspect`, `inspect` (the task id label and the mounts), `create`, `cp`, `start -a`, `stats`, `kill`, `rm -f` and `ps -aq --filter label=...`. A container is a
folder `state/<id>/fs`; `start` runs the command (`sh -c`) on the host with that folder's copy of the working folder as its current directory,
so a test can look at what the command saw and made. Switches: a file `state/<name>` makes `version` (`no_daemon`), `image inspect` (`no_image`) or
`create` (`no_create`) fail; `state/memory` holds the text `stats` prints (default `12.5MiB / 6GiB`)."""
import json
import os
import shutil
import signal
import subprocess
import sys
import tarfile
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
STATE = os.path.join(HERE, 'state')
OPTIONS_WITH_VALUE = ('--memory', '--memory-swap', '--cpus', '--pids-limit', '--network', '-v', '-w', '--env-file', '--label')


def log() -> None:
    os.makedirs(STATE, exist_ok=True)
    with open(os.path.join(STATE, 'log.jsonl'), 'a') as handle:
        handle.write(json.dumps(sys.argv[1:]) + '\n')


def switch(name: str) -> bool:
    return os.path.exists(os.path.join(STATE, name))


def info_path(container: str) -> str:
    return os.path.join(STATE, container, 'info.json')


def read_info(container: str) -> dict:
    with open(info_path(container)) as handle:
        return json.load(handle)


def fs_path(container: str, path: str) -> str:
    return os.path.join(STATE, container, 'fs', path.lstrip('/'))


def split_container(argument: str) -> tuple[str | None, str]:
    head, colon, rest = argument.partition(':')
    if colon and os.path.isdir(os.path.join(STATE, head)):
        return head, rest
    return None, argument


def create(args: list[str]) -> int:
    if switch('no_create'):
        print('Error response from daemon: stub refuses to create', file=sys.stderr)
        return 1
    info = {'labels': [], 'volumes': [], 'argv': args}
    index = 0
    while index < len(args):
        item = args[index]
        if item in OPTIONS_WITH_VALUE:
            value = args[index + 1]
            if item == '--label':
                info['labels'].append(value)
            elif item == '-v':
                info['volumes'].append(value)
            else:
                info[item] = value
            index += 2
        else:
            break
    info['image'] = args[index]
    info['command'] = args[index + 3]   # image, sh, -c, <command>
    container = str(uuid.uuid4())[:12]
    os.makedirs(os.path.join(STATE, container, 'fs'))
    env_file = info.get('--env-file')
    if env_file:
        with open(env_file) as handle:
            info['env'] = handle.read()
        info['env_file_mode'] = oct(os.stat(env_file).st_mode & 0o777)
    for volume in info['volumes']:   # a bind mount (an absolute host path): the folder inside the container is the host folder itself
        source, _, rest = volume.partition(':')
        if source.startswith('/'):
            target = fs_path(container, rest.split(':')[0])
            os.makedirs(os.path.dirname(target), exist_ok=True)
            os.symlink(source, target)
    with open(info_path(container), 'w') as handle:
        json.dump(info, handle)
    print(container)
    return 0


def copy_archive(target: str) -> int:
    """`cp -a - container:path`: a tar stream on stdin is unpacked; the owner (uid:gid) of every entry is kept in `owners.json`."""
    container, path = split_container(target)
    folder = fs_path(container, path)
    os.makedirs(folder, exist_ok=True)
    owners = {}
    with tarfile.open(fileobj=sys.stdin.buffer, mode='r|') as archive:
        for member in archive:
            owners[member.name] = [member.uid, member.gid]
            archive.extract(member, folder)
    with open(os.path.join(STATE, container, 'owners.json'), 'w') as handle:
        json.dump(owners, handle)
    return 0


def copy(args: list[str]) -> int:
    if args[:2] == ['-a', '-']:
        return copy_archive(args[2])
    source, target = args
    source_container, source_path = split_container(source)
    target_container, target_path = split_container(target)
    if source_container:
        source_path = fs_path(source_container, source_path)
    if target_container:
        target_path = fs_path(target_container, target_path)
    contents = source_path.endswith('/.')
    if contents:
        source_path = source_path[:-2]
    if not os.path.exists(source_path):
        print(f'Error: no such file or directory: {source_path}', file=sys.stderr)
        return 1
    if os.path.isdir(source_path):
        shutil.copytree(source_path, target_path, dirs_exist_ok=True, symlinks=True)
    else:
        os.makedirs(os.path.dirname(target_path), exist_ok=True)
        shutil.copy2(source_path, target_path)
    return 0


def start(container: str) -> int:
    info = read_info(container)
    workdir = fs_path(container, info.get('-w', '/'))
    os.makedirs(workdir, exist_ok=True)
    env = dict(os.environ)
    for line in (info.get('env') or '').splitlines():
        key, _, value = line.partition('=')
        env[key] = value
    try:   # a session leader (the engine starts the runtime with a new session) may not change its group on Linux
        os.setpgrp()
    except OSError:
        pass
    with open(os.path.join(STATE, container, 'started'), 'w') as handle:
        handle.write(str(os.getpid()))
    done = subprocess.run(['sh', '-c', info['command']], cwd=workdir, env=env)
    return done.returncode


def kill(container: str) -> int:
    try:
        with open(os.path.join(STATE, container, 'started')) as handle:
            os.killpg(int(handle.read()), signal.SIGKILL)
    except (OSError, ValueError):
        pass
    return 0


def main(argv: list[str]) -> int:
    log()
    command, args = argv[0], argv[1:]
    if command == 'version':
        if switch('no_daemon'):
            print('Cannot connect to the daemon', file=sys.stderr)
            return 1
        print('stub runtime 1.0')
        return 0
    if command == 'image' and args[:1] == ['inspect']:
        return 1 if switch('no_image') else 0
    if command == 'create':
        return create(args)
    if command == 'run':   # `run --rm --entrypoint sh <image> -c 'echo "$(id -u):$(id -g)"'`: the image's user (state/user, default 1000:1000)
        path = os.path.join(STATE, 'user')
        print(open(path).read().strip() if os.path.exists(path) else '1000:1000')
        return 0
    if command == 'cp':
        return copy(args)
    if command == 'start':
        return start(args[-1])
    if command == 'stats':
        path = os.path.join(STATE, 'memory')
        print(open(path).read().strip() if os.path.exists(path) else '12.5MiB / 6GiB')
        return 0
    if command == 'inspect':
        info = read_info(args[-1])
        task = next((item.split('=', 1)[1] for item in info['labels'] if item.startswith('hermes-task-id=')), '')
        print(task + ' ' + ''.join(volume.split(':')[0] + '|' + volume.split(':')[1] + ' ' for volume in info['volumes']))
        return 0
    if command == 'kill':
        return kill(args[-1])
    if command == 'rm':
        shutil.rmtree(os.path.join(STATE, args[-1]), ignore_errors=True)
        return 0
    if command == 'ps':
        wanted = [item.split('=', 1)[1] for index, item in enumerate(args) if index and args[index - 1] == '--filter' and item.startswith('label=')]
        for name in sorted(os.listdir(STATE)) if os.path.isdir(STATE) else []:
            if os.path.exists(info_path(name)) and all(label in read_info(name)['labels'] for label in wanted):
                print(name)
        return 0
    print(f'stub: unknown command {command}', file=sys.stderr)
    return 2


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
