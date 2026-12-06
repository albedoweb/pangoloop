"""The Hermes Agent runner: builds the `hermes ... chat --oneshot` command line and reads its stream-json events.

Extracted unchanged from pangoloop/graph.py (the command list in Run.worker, the event reading at the end of
Run.launch) and from the shell preflight (the same command, with `-t file --max-turns 40`). Since November 18, 2026 it also owns what the
viewer used to know about this stream (`parse_events`, formerly `Summary.feed` and `tail_events` of pangoloop/view.py)
and the refusal `active session limit` with its wait (formerly `LIMIT_REFUSAL` in the engine). The profile
is `[runner.hermes] profile` of the configuration file. With no profile named, no `-p` is passed and Hermes uses its own
default (the profile set with `hermes profile use`, else its `default` one).

The stream: one JSON object per line, `type` being `text` (`text`), `tool_use` (`name`, `input`), `tool_result`
(`name`, `is_error`, `duration_ms`, `output`), `system` with `subtype: init` (`model`, `timestamp`) and `result`
(`text`, `exit_code`, `tokens`: input, output, cache_read, cache_write). Observed in November 2026;
not re-recorded then (no Hermes call was made); the viewer tests are its fixtures.
"""
import dataclasses
import json
import os
import re
import shutil
import subprocess
import time

from pangoloop.runners import Runner, RunResult, arg_summary, short

IDENTITY_SECONDS = 30
IDENTITY_CACHE: dict = {}   # HERMES_HOME -> (when, identity): kept inside this process

LIMIT_REFUSAL = 'active session limit'   # Hermes's answer when it does not admit a session


def result_summary(event: dict) -> str:
    out = event.get('output')
    if isinstance(out, str):
        try:
            data = json.loads(out)
        except ValueError:
            data = None
        if isinstance(data, dict):
            if isinstance(data.get('output'), str):
                code = data.get('exit_code')
                return (f'exit {code}: ' if code is not None else '') + short(data['output'], 200)
            for key in ('content', 'matches_text', 'analysis', 'diff', 'error', 'message'):
                if isinstance(data.get(key), str):
                    return short(data[key], 200)
            return short(out, 200)
    return short(out, 200)


@dataclasses.dataclass
class HermesRunner(Runner):
    name = 'hermes'
    profile: str = ''   # '' = no `-p`: Hermes's own default profile
    profiles: dict = dataclasses.field(default_factory=dict)   # `[runner.hermes] profiles`: category -> the profile of a worker of that category
    refusal_wait_seconds = 20
    refusal_max_waits = 45   # give up on a worker after 15 minutes of refusals

    def configured(self, settings):
        unknown = sorted(set(settings or {}) - {'profile', 'profiles', 'toolsets'})   # `toolsets` and `profiles` are read and checked by pangoloop/config.py
        if unknown:
            raise SystemExit(f'[runner.hermes]: unknown keys {unknown}; the keys are profile, profiles and toolsets')
        return dataclasses.replace(self, profile=str((settings or {}).get('profile') or self.profile),
                                   profiles={str(key): str(value) for key, value in ((settings or {}).get('profiles') or {}).items()})

    def profile_for(self, category: str | None) -> str:
        """The profile a worker of `category` runs under: the one `[runner.hermes] profiles` names for it, else `profile` ('' = Hermes's own default)."""
        return self.profiles.get(category or '') or self.profile

    def command(self, session: str, model: str, provider: str, prompt_file: str, toolsets: str,
                max_turns: str | int, extra_dirs=(), resume: bool = False, category: str | None = None) -> list[str]:
        profile = self.profile_for(category)
        return ['hermes', *(['-p', profile] if profile else []), 'chat', '--query-file', prompt_file, '--oneshot',
                '--format', 'stream-json', '-m', model, '--provider', provider, '-t', toolsets,
                '--max-turns', str(max_turns), '-c', session, '--create-if-missing']

    def read_events(self, events_path: str, exit_code: int) -> RunResult:
        """The final answer is the `text` of the last `result` event; a result whose exit_code is not 0 (or None) turns
        a zero exit status into 1; the reported model is the `model` of the last `system`/`init` event that has one;
        the usage is the `tokens` of the last result (the only fact of usage this stream states)."""
        answer, ran_on, code, usage = '', None, exit_code, None
        with open(events_path, errors='replace') as handle:
            for line in handle:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if event.get('type') == 'result':
                    answer = str(event.get('text') or '')
                    if str(event.get('exit_code')) not in ('0', 'None'):
                        code = code or 1
                    tokens = event.get('tokens')
                    if isinstance(tokens, dict):
                        usage = {key: tokens[key] for key in ('input', 'output', 'cache_read', 'cache_write')
                                 if isinstance(tokens.get(key), (int, float))}
                elif event.get('type') == 'system' and event.get('subtype') == 'init':
                    ran_on = event.get('model') or ran_on
        return RunResult(code, answer, ran_on, usage or None)

    def parse_events(self, line) -> list:
        try:
            event = json.loads(line)
        except (ValueError, TypeError):
            return []
        if not isinstance(event, dict):
            return []
        kind, ts = event.get('type'), event.get('timestamp')
        ts = ts if isinstance(ts, (int, float)) else None
        if kind == 'text':
            return [{'kind': 'text', 'text': str(event.get('text') or ''), 'ts': ts}]
        if kind == 'tool_use':
            args = event.get('input')
            command = args.get('command') if isinstance(args, dict) else None
            return [{'kind': 'tool', 'tool': str(event.get('name')), 'input': arg_summary(args), 'ts': ts,
                     'text': '', 'command': command if isinstance(command, str) and event.get('name') == 'terminal'
                     else None}]
        if kind == 'tool_result':
            return [{'kind': 'tool_result', 'tool': event.get('name'), 'error': bool(event.get('is_error')),
                     'ms': event.get('duration_ms'), 'text': result_summary(event), 'ts': ts}]
        if kind == 'system':
            if event.get('subtype') == 'init':
                return [{'kind': 'start', 'model': event.get('model'), 'ts': ts,
                         'text': f"session started on {event.get('model')}"}]
            return [{'kind': 'start', 'model': event.get('model'), 'ts': ts,
                     'text': f"session started on {event.get('model')}", 'init': False}]
        if kind == 'result':
            tokens = event.get('tokens')
            return [{'kind': 'result', 'ts': ts, 'exit_code': event.get('exit_code'),
                     'tokens': tokens if isinstance(tokens, dict) else None,
                     'text': f"finished, exit code {event.get('exit_code')}"}]
        return []

    @staticmethod
    def home() -> str:
        return os.environ.get('HERMES_HOME') or os.path.join(os.path.expanduser('~'), '.hermes')

    def helper_patterns(self) -> list[str]:
        """The language servers Hermes starts for its file tools: commands that live under the `lsp` folder of its home, of a profile
        (`<home>/profiles/<name>/lsp/`) or of the home itself (`<home>/lsp/`). Built from the home as this runner knows it (HERMES_HOME, else
        `~/.hermes`), escaped, and from its real path when that differs. Nothing else under the home matches."""
        home = self.home()
        found = []
        for place in dict.fromkeys([home.rstrip('/'), os.path.realpath(home).rstrip('/')]):
            found.append(re.escape(place) + r'/(?:profiles/[^/\s]+/)?lsp/')
        return found

    def identity(self, fresh: bool = False) -> dict | None:
        """The gateway a canary result is bound to: its process id and start time. A restarted gateway has another pair, so the result goes
        stale. Read from the gateway's own pid file (`<HERMES_HOME or ~/.hermes>/gateway.pid`, a JSON object with `pid`, `kind` and
        `start_time`; the format is not documented, so anything else is tolerated) when the process is alive; only when the file is missing or
        unreadable, `hermes gateway status` and `ps` are asked (about 6 seconds on the machine it was measured on). The answer is kept for
        `IDENTITY_SECONDS` in this process, so that the dispatcher's passes and `queue status` cost nothing; `fresh` asks again. None when
        the gateway cannot be found."""
        home = os.environ.get('HERMES_HOME') or os.path.join(os.path.expanduser('~'), '.hermes')
        kept = IDENTITY_CACHE.get(home)
        if kept and not fresh and time.time() - kept[0] < IDENTITY_SECONDS:
            return kept[1]
        found = self.identity_from_file(home)
        if found is None:
            found = self.identity_from_command()
        IDENTITY_CACHE[home] = (time.time(), found)
        return found

    @staticmethod
    def identity_from_file(home: str) -> dict | None:
        try:
            with open(os.path.join(home, 'gateway.pid')) as handle:
                data = json.load(handle)
            pid, start, kind = data['pid'], data['start_time'], data['kind']
        except (OSError, ValueError, KeyError, TypeError):
            return None
        if kind != 'hermes-gateway' or isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0 or isinstance(start, (dict, list)):
            return None
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return None
        except OSError:
            pass   # alive, but not ours to signal
        return {'gateway_pid': pid, 'gateway_started': str(start)}

    @staticmethod
    def identity_from_command() -> dict | None:
        if not shutil.which('hermes'):
            return None
        try:
            done = subprocess.run(['hermes', 'gateway', 'status'], capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL)
            found = re.search(r'PID:\s*(\d+)', done.stdout + '\n' + done.stderr)
            if done.returncode or not found:
                return None
            started = subprocess.run(['ps', '-o', 'lstart=', '-p', found.group(1)], capture_output=True, text=True, timeout=30).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            return None
        return {'gateway_pid': int(found.group(1)), 'gateway_started': started}

    def check_setup(self) -> list[tuple[str, str, str]]:
        """`hermes` is on PATH; a named profile is in the output of `hermes profile list` (its first column, as a whole word; no
        file of a profile is read). A listing that cannot be had is `skipped`, with the first line of what it said."""
        found = shutil.which('hermes')
        if not found:
            return [('runner command', 'FAIL', 'the command `hermes` is not on PATH; install Hermes Agent, or put its folder on PATH '
                                                 'for the engine and for the shell that starts it'),
                    ('runner profile', 'skipped', 'there is no `hermes` command to ask')]
        rows = [('runner command', 'ok', found)]
        if not self.profile and not self.profiles:
            return rows + [('runner profile', 'ok', "no profile is named in [runner.hermes]: Hermes's own default profile is used")]
        try:
            done = subprocess.run(['hermes', 'profile', 'list'], capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError) as error:
            return rows + [('runner profile', 'skipped', f'`hermes profile list` did not run: {error}')]
        if done.returncode:
            first = next((line.strip() for line in (done.stderr + '\n' + done.stdout).splitlines() if line.strip()), 'no output')
            return rows + [('runner profile', 'skipped', f'`hermes profile list` failed (exit {done.returncode}): {first}')]
        known = set()
        for line in done.stdout.splitlines():
            known.update(re.findall(r'[A-Za-z0-9_.-]+', re.split(r'\t|\s{2,}', line.strip(), maxsplit=1)[0]))
        wanted = ([('runner profile', self.profile)] if self.profile else []) + \
                 [(f'runner profile ({category})', name) for category, name in self.profiles.items()]
        for label, name in wanted:
            if name in known:
                rows.append((label, 'ok', f'the profile {name!r} exists'))
            else:
                rows.append((label, 'FAIL', f'the profile {name!r} named in [runner.hermes] is not in `hermes profile list`; '
                                          'make it with `hermes profile create`, or name another one'))
        return rows

    def retry_after_refusal(self, stderr_text: str, exit_code: int, answer: str = '') -> bool:
        """Hermes answers `active session limit ...` as the session's text when it does not admit one more session."""
        return LIMIT_REFUSAL in (answer or '')


RUNNER = HermesRunner()
