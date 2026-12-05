"""Test helper, not a test: a stand-in for the `claude` command that prints a stream in the format RECORDED from Claude
Code 2.1.327 (tests/fixtures/claude_code/3-edit, with the answer replaced). Used through PANGOLOOP_CLAUDE_COMMAND.

    claude_stub.py -p <prompt> [flags]

It appends one JSON line to $STUB_LOG (argv, cwd), writes `<node>.txt` into its working folder for a node whose prompt
says "Your node is `<node>`" (so that a build node has work to integrate), and answers `done`, or `VERDICT: PASS` to a
reviewer's prompt. STUB_CLAUDE=ask makes it end with `NEEDS HUMAN: which one?`; STUB_CLAUDE=fail makes it print the
recorded turn-limit stream and exit 1; STUB_CLAUDE=refuse prints an API overload error as the result, exit 1, and
succeeds from the third call on (counted in $STUB_COUNT). STUB_CLAUDE=hang-exits-on-term never answers and exits 143 at once on SIGTERM (a session over its time limit). STUB_CLAUDE=none ends with
`NEEDS COORDINATOR: none \u2014 part C is complete and verified.` (a closing line that is not a request). The log also has
the TMPDIR the stub was started with. STUB_DELAY=<seconds> makes each node take a few of them, STUB_TIMES=<file> appends the start and end time of every session to it, STUB_ECHO_MODEL=1 reports the model that
`--model` asked for, STUB_NO_COST=1 takes the cost out of the stream (the recording carries one, a stand-in has none).
"""
import fnmatch
import json
import os
import re
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
FIXTURES = os.path.join(HERE, 'fixtures', 'claude_code')


def drop_costs(value):
    """Removes every cost the recorded stream carries (`total_cost_usd`, `costUSD`), wherever it stands."""
    if isinstance(value, dict):
        for key in ('total_cost_usd', 'costUSD'):
            value.pop(key, None)
        for item in value.values():
            drop_costs(item)
    elif isinstance(value, list):
        for item in value:
            drop_costs(item)


def stream(case: str, answer: str | None = None) -> list:
    with open(os.path.join(FIXTURES, case, 'events.jsonl')) as handle:
        lines = [json.loads(line) for line in handle]
    if os.environ.get('STUB_NO_COST'):   # a stand-in has no price: leave out the cost the recorded stream carried
        for event in lines:
            drop_costs(event)
    if answer is not None:
        for event in lines:
            if event['type'] == 'result':
                event['result'] = answer
            if event['type'] == 'assistant':
                for block in event['message']['content']:
                    if block.get('type') == 'text':
                        block['text'] = answer
    return lines


def write_work(node: str, prompt: str) -> None:
    """The stub's work. With no word from the engine about a write scope: `<node>.txt`, as before. The engine's paragraph (since
    December 3, 2026) says what a worker may change, and the stub, like a model, keeps to it: nothing when the node may change no
    file; a file named `<node>.txt` in the first folder the scope names; else a comment line appended to the first plain file."""
    if 'you change no file here' in prompt:
        return
    scope = re.search(r'you may change (.+?) and nothing else', prompt)
    if not scope:
        with open(f'{node}.txt', 'w') as handle:
            handle.write('made by the stub\n')
        return
    entries = re.findall(r'`([^`]+)`', scope.group(1))
    for entry in entries:
        if re.search(r'[*?\[]', entry):
            if fnmatch.fnmatch(f'{node}.txt', entry):   # a pattern that takes `<node>.txt` (like `**`)
                with open(f'{node}.txt', 'w') as handle:
                    handle.write('made by the stub\n')
                return
            continue
        if entry.endswith('/'):
            os.makedirs(entry, exist_ok=True)
            with open(os.path.join(entry, f'{node}.txt'), 'w') as handle:
                handle.write('made by the stub\n')
        else:
            os.makedirs(os.path.dirname(entry) or '.', exist_ok=True)
            with open(entry, 'a') as handle:
                handle.write('\n# made by the stub\n')
        return


def main() -> int:
    argv = sys.argv[1:]
    prompt = argv[1] if argv[:1] == ['-p'] and len(argv) > 1 else ''
    with open(os.environ['STUB_LOG'], 'a') as log:
        log.write(json.dumps({'argv': argv, 'cwd': os.getcwd(), 'stdin_tty': sys.stdin.isatty(),
                              'tmpdir': os.environ.get('TMPDIR')}) + '\n')
    mode = os.environ.get('STUB_CLAUDE', '')
    if mode == 'hang-exits-on-term':   # a session that never answers and goes at once on SIGTERM: a zombie when the second signal comes
        import signal
        signal.signal(signal.SIGTERM, lambda *_: os._exit(143))
        time.sleep(600)
        return 1
    node = re.search(r'Your node is `([^`]+)`', prompt)
    if node and 'VERDICT' not in prompt:
        write_work(node.group(1), prompt)
    if mode == 'fail':
        out, code = stream('5-turn-limit'), 1
    elif mode == 'refuse':
        count = 1
        counter = os.environ['STUB_COUNT']
        if os.path.exists(counter):
            count = int(open(counter).read()) + 1
        open(counter, 'w').write(str(count))
        if count < 3:
            out = stream('1-plain', 'API Error: 529 {"type":"overloaded_error"}')
            out[-1]['is_error'] = True
            code = 1
        else:
            out, code = stream('3-edit', 'done'), 0
    else:
        answer = ('VERDICT: PASS' if 'VERDICT' in prompt and 'VERDICT: RETURN' not in prompt else 'NEEDS HUMAN: which one?' if mode == 'ask'
                  else 'Part C is complete.\n\nNEEDS COORDINATOR: none \u2014 part C is complete and verified.' if mode == 'none'
                  else 'done')
        out, code = stream('3-edit', answer), 0
    delay = float(os.environ.get('STUB_DELAY') or 0)
    began = time.time()
    if delay and node:   # each node a little different, so that a picture of the run has bars of several lengths
        time.sleep(delay * (1 + sum(map(ord, node.group(1))) % 3 / 2))
    if os.environ.get('STUB_TIMES'):   # when this session started and ended, for a test of sessions that must not overlap
        with open(os.environ['STUB_TIMES'], 'a') as times:
            times.write(json.dumps({'run': os.environ.get('PANGOLOOP_RUN'), 'node': node.group(1) if node else None,
                                    'start': began, 'end': time.time(), 'slot': os.environ.get('PANGOLOOP_SLOT')}) + '\n')
    asked = argv[argv.index('--model') + 1] if '--model' in argv and argv.index('--model') + 1 < len(argv) else None
    for event in out:
        text = json.dumps(event)
        if asked and os.environ.get('STUB_ECHO_MODEL'):   # report the model the engine asked for, as a real session does
            text = text.replace('small-model-5-5', asked)
        print(text, flush=True)
    return code


if __name__ == '__main__':
    sys.exit(main())
