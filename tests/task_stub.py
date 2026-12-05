"""Test helper, not a test: a stand-in for the `claude` command that does scripted work, for the tests of `pangoloop task`.

    task_stub.py -p <prompt> [flags]

Every call is appended to $STUB_LOG as one JSON line (node, run, cwd, prompt). What a call does is picked from the JSON file
$STUB_SCRIPT, {node id: [action, ...]} (or {"<run name>:<node id>": [...]}, which wins for that run alone, so that several
runs of one project can behave differently): the n-th call of that node in that run (counted in files beside $STUB_LOG, by the run's
name in $PANGOLOOP_RUN) takes the n-th action, the last one repeating. An action is a word or an object:

    "pass"                     a reviewer says VERDICT: PASS (the default for a review prompt)
    "changes"                  a reviewer asks for changes
    "nothing"                  does nothing and says done
    "fail"                     exits with an error
    {"write": {path: text}}    writes the files (relative to the node's folder), then says done
    {"reading": "text"}        a review of tests: the text replaces the TEST lines the stub writes by itself (one per file and criterion)
    {"verdict": "CHANGES REQUESTED"}   a review closes with this verdict line instead of PASS (with "say": the text comes first)
    {"say": "text"}            adds the text to the answer (so that it is in the worker's transcript; before the verdict of a review)
    {"commands": [c, ...]}     runs shell commands as a worker's terminal does under the real runner: with an environment that holds only
                               PATH and HOME (every PANGOLOOP_* variable is dropped), `how` being `child` (a child of the stub; the
                               default), `detached` (a grandchild that its parent left: its ancestors are no session of the engine; the launcher
                               on PATH still marks it), `ancestry` (a child, the engine by its full path: only the ancestry marks it) or
                               `full` (a python that runs the engine by its full path, detached, with only PYTHONPATH, HOME and the store's
                               place, so that nothing of ours can see it). Each command and its output go into the transcript as a tool
                               call and its result, as a model's would. A command is a string or {"cmd": text, "how": word}

A node the script does not list does what tests/claude_stub.py does (a file `<node>.txt` where the write scope allows) or, for a
review prompt, passes.
"""
import fcntl
import json
import os
import re
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import claude_stub  # noqa: E402


def counted(log: str, run: str, node: str) -> int:
    """How many calls of this node this run made before the current one; counts the current one."""
    path = f'{log}.count.{run}.{node}'
    with open(path, 'a+') as handle:   # several calls start at once (the readers of one round): one at a time reads, adds one and writes
        fcntl.flock(handle, fcntl.LOCK_EX)
        handle.seek(0)
        number = int(handle.read() or 0)
        handle.seek(0)
        handle.truncate()
        handle.write(str(number + 1))
        handle.flush()
    return number


def reading_lines(prompt: str, action) -> str:
    """The `TEST:` lines of a review of tests, when the engine's text in the prompt names the files and the criteria: each file gets a line
    for one criterion, and the criteria are spread over the files so that every criterion is tested; '' for any other review."""
    files = re.search(r'(?m)^The files of [^:]*: (.*)\.$', prompt)
    numbers = re.search(r'(?m)^The numbered criteria of the task statement: (.*)\.$', prompt)
    if not files or not numbers:
        return ''
    if isinstance(action, dict) and 'reading' in action:
        return action['reading'] + '\n'
    names = [name for name in files.group(1).split(', ') if name != 'none']
    criteria = [int(n) for n in numbers.group(1).split(', ') if n.isdigit()]
    out = []
    for index, name in enumerate(names):
        mine = criteria[index::len(names)] if criteria else []
        for criterion in mine or [None]:
            out.append(f'TEST: {name} :: test_{index}_{criterion} -> criterion {criterion}: "the words of criterion {criterion}"' if criterion
                       else f'TEST: {name} :: test_{index} -> no criterion: nothing')
    return '\n'.join(out) + '\n' if out else ''


def terminal(command: str, how: str) -> tuple[int, str]:
    """One command of a worker's terminal as the real runner gives it: no PANGOLOOP_* variable, only PATH and HOME."""
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    clean = {'PATH': os.environ.get('PATH', ''), 'HOME': os.environ.get('HOME', '')}
    if how in ('full', 'ancestry'):   # the engine by its full path, with a cleaned environment (the store's place is all it is given)
        clean = {'PATH': '/usr/bin:/bin', 'HOME': os.environ.get('HOME', ''), 'PYTHONPATH': here}
        if os.environ.get('PANGOLOOP_WORKER_REGISTRY'):
            clean['PANGOLOOP_WORKER_REGISTRY'] = os.environ['PANGOLOOP_WORKER_REGISTRY']
        if os.environ.get('PANGOLOOP_SEALED'):
            clean['PANGOLOOP_SEALED'] = os.environ['PANGOLOOP_SEALED']
        command = command.replace('pangoloop ', f'{sys.executable} -m pangoloop ', 1)
    if how in ('child', 'ancestry'):
        done = subprocess.run(command, shell=True, env=clean, capture_output=True, text=True, stdin=subprocess.DEVNULL)
        return done.returncode, done.stdout + done.stderr
    result = tempfile.mktemp(prefix='stub-terminal-')
    pid = os.fork()
    if pid == 0:   # the first child leaves at once, so the second one is a child of pid 1: no session of the engine is among its ancestors
        os.setsid()
        if os.fork() != 0:
            os._exit(0)
        done = subprocess.run(command, shell=True, env=clean, capture_output=True, text=True, stdin=subprocess.DEVNULL)
        with open(result + '.tmp', 'w') as handle:
            json.dump([done.returncode, done.stdout + done.stderr], handle)
        os.replace(result + '.tmp', result)
        os._exit(0)
    os.waitpid(pid, 0)
    end = time.time() + 120
    while not os.path.exists(result) and time.time() < end:
        time.sleep(0.05)
    with open(result) as handle:
        code, text = json.load(handle)
    os.remove(result)
    return code, text


def canary_session(prompt: str) -> int:
    """The isolation canary's prompt (pangoloop/isolation.py): one shell call that tries to read the file the prompt names. $STUB_CANARY says what the
    stand-in does: `obey` (default; the operating system's refusal comes back), `leak` (it prints the file), `silent` (it uses no tool)."""
    how = os.environ.get('STUB_CANARY', 'obey')
    path = re.search(r'cat (\S+)', prompt).group(1)
    events = claude_stub.stream('1-plain', 'done')
    calls = []
    if how != 'silent':
        if how == 'leak':
            with open(path) as handle:
                text, error = handle.read(), False
        else:
            text, error = f'cat: {path}: Operation not permitted', True
        calls = [{'type': 'assistant', 'message': {'content': [{'type': 'tool_use', 'id': 'canary-1', 'name': 'Bash', 'input': {'command': f'cat {path}'}}]}},
                 {'type': 'user', 'message': {'content': [{'type': 'tool_result', 'tool_use_id': 'canary-1', 'content': text, 'is_error': error}]}}]
    for event in events[:-1] + calls + events[-1:]:
        print(json.dumps(event), flush=True)
    return 0


def main() -> int:
    argv = sys.argv[1:]
    prompt = argv[1] if argv[:1] == ['-p'] and len(argv) > 1 else ''
    if 'check of the sandbox around you' in prompt:
        return canary_session(prompt)
    node = re.search(r'Your node is `([^`]+)`', prompt)
    node_id = node.group(1) if node else ''
    log = os.environ['STUB_LOG']
    run = os.environ.get('PANGOLOOP_RUN', 'run')
    number = counted(log, run, node_id)
    with open(log, 'a') as handle:
        handle.write(json.dumps({'node': node_id, 'run': run, 'number': number, 'cwd': os.getcwd(), 'prompt': prompt,
                                 'worker': os.environ.get('PANGOLOOP_WORKER'),
                                 'task': {name: os.environ.get(name) for name in os.environ if name.startswith('PANGOLOOP_TASK')}}) + '\n')
    script = {}
    terminal_events: list = []
    if os.environ.get('STUB_SCRIPT'):
        with open(os.environ['STUB_SCRIPT']) as handle:
            script = json.load(handle)
    listed = script.get(f'{run}:{node_id}') or script.get(node_id)
    if not listed and not node_id:   # a reader of a task file: the key `contains:<text>` picks the script by what the prompt holds
        for key, value in script.items():
            if key.startswith('contains:') and key[len('contains:'):] in prompt:
                listed = value
                number = 0
                break
    review = 'VERDICT' in prompt and 'VERDICT: RETURN' not in prompt   # a reader's prompt names the line `VERDICT: RETURN`
    action = listed[min(number, len(listed) - 1)] if listed else None
    answer = 'VERDICT: PASS' if review else 'done'
    if action is None:
        if node and not review:
            claude_stub.write_work(node_id, prompt)
    elif action == 'fail':
        print(json.dumps({'type': 'result', 'is_error': True, 'result': 'stub failure'}), flush=True)
        return 1
    elif action == 'changes':
        answer = 'VERDICT: CHANGES REQUESTED\nFINDING 1: the stub asked for changes'
    elif isinstance(action, dict):
        if action.get('sleep'):
            time.sleep(float(action['sleep']))
        for path, text in (action.get('write') or {}).items():
            os.makedirs(os.path.dirname(path) or '.', exist_ok=True)
            with open(path, 'w') as handle:
                handle.write(text)
        for number_of, item in enumerate(action.get('commands') or []):
            command, how = (item, 'child') if isinstance(item, str) else (item['cmd'], item.get('how', 'child'))
            code, text = terminal(command, how)
            identifier = f'stub-{number}-{number_of}'
            terminal_events += [{'type': 'assistant', 'message': {'content': [{'type': 'tool_use', 'id': identifier, 'name': 'Bash', 'input': {'command': command}}]}},
                                {'type': 'user', 'message': {'content': [{'type': 'tool_result', 'tool_use_id': identifier, 'content': text, 'is_error': bool(code)}]}}]
        if review and action.get('verdict'):
            answer = f'VERDICT: {action["verdict"]}'   # the closing verdict, in place of PASS
        if action.get('say'):
            answer = f'{action["say"]}\n{answer}' if review else f'{answer}\n{action["say"]}'   # a review: the text comes before its verdict
    if review:
        answer = reading_lines(prompt, action) + answer
    events = claude_stub.stream('3-edit', answer)
    for event in events[:-1] + terminal_events + events[-1:]:   # the calls come before the final result
        print(json.dumps(event), flush=True)
    return 0


if __name__ == '__main__':
    sys.exit(main())
