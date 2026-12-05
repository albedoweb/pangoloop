#!/usr/bin/env python3
"""Runs the test suite one file at a time in parallel processes, with the standard library only.

    python3 scripts/test.py                      # every tests/test_*.py, half the cores at a time
    python3 scripts/test.py queue resume         # the files whose name holds `queue` or `resume` (a glob such as 'test_q*' works too)
    python3 scripts/test.py --jobs 8             # eight files at a time
    python3 scripts/test.py --serial             # one file after another (the same as --jobs 1)
    python3 scripts/test.py --durations 15       # the fifteen slowest tests of the whole run (Python 3.12 or newer)

A failing file gets one line with the names of the tests that failed, and its whole output is kept in a temporary folder
that the last lines name. The run ends with the count of tests, the wall time and the exit status: 0 when every file passed,
1 otherwise (also when a file could not be loaded or no file matched). `python3 -m unittest discover -s tests` works too and
runs the same tests in one process, which takes several times longer.

The engine's own environment variables (PANGOLOOP_*, SG_*, RUN_VIEW_*) are removed from what the tests inherit, so that a
setting of yours does not change what they check.
"""
import argparse
import concurrent.futures
import fnmatch
import glob
import os
import re
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TESTS = os.path.join(ROOT, 'tests')
OWN_PREFIXES = ('PANGOLOOP_', 'SG_', 'RUN_VIEW_')


def test_environment() -> dict:
    return {key: value for key, value in os.environ.items() if not key.startswith(OWN_PREFIXES)}


def chosen_files(patterns: list[str]) -> list[str]:
    names = sorted(os.path.basename(path) for path in glob.glob(os.path.join(TESTS, 'test_*.py')))
    if not patterns:
        chosen = names
    else:
        chosen = [name for name in names if any(
            fnmatch.fnmatch(name, pattern) if any(mark in pattern for mark in '*?[') else pattern in name for pattern in patterns)]
    # the biggest files first: they are the slowest, and starting them first keeps the last process from running alone
    return sorted(chosen, key=lambda name: -os.path.getsize(os.path.join(TESTS, name)))


def run_file(name: str, durations: int) -> dict:
    command = [sys.executable, '-m', 'unittest', 'discover', '-s', 'tests', '-p', name]
    if durations:
        command += ['--durations', str(durations)]
    began = time.time()
    done = subprocess.run(command, cwd=ROOT, env=test_environment(), capture_output=True, text=True)
    text = done.stdout + done.stderr
    ran = re.search(r'^Ran (\d+) tests? in ', text, re.M)
    failed = re.findall(r'^(?:FAIL|ERROR): (\S+)', text, re.M)
    slow = [(float(seconds), test) for seconds, test in re.findall(r'^\s*(\d+\.\d+)s\s+(test\S* \(.*\))$', text, re.M)]
    return {'file': name, 'code': done.returncode, 'count': int(ran.group(1)) if ran else 0, 'failed': failed,
            'seconds': time.time() - began, 'text': text, 'slow': slow}


def main() -> int:
    parser = argparse.ArgumentParser(description='Runs the test files in parallel processes.')
    parser.add_argument('patterns', nargs='*', help='file names to run: a part of a name, or a glob (default: every file)')
    parser.add_argument('--jobs', '-j', type=int, default=max(2, (os.cpu_count() or 4) // 2), help='files at a time (default: half the cores, at least 2)')
    parser.add_argument('--serial', action='store_true', help='one file after another')
    parser.add_argument('--durations', type=int, default=0, metavar='N', help='print the N slowest tests (needs Python 3.12 or newer)')
    args = parser.parse_args()
    jobs = 1 if args.serial else max(1, args.jobs)
    durations = args.durations
    if durations and sys.version_info < (3, 12):
        print('scripts/test.py: --durations needs Python 3.12 or newer; running without it')
        durations = 0
    files = chosen_files(args.patterns)
    if not files:
        print(f'scripts/test.py: no file of tests/ matches {args.patterns}')
        return 1
    began = time.time()
    results = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=jobs) as pool:
        for result in pool.map(lambda name: run_file(name, durations), files):
            results.append(result)
            if result['code'] != 0:
                names = ', '.join(result['failed']) or (result['text'].strip().splitlines() or ['no output'])[-1]
                print(f"FAILED {result['file']}: {names}", flush=True)
    wall = time.time() - began
    total = sum(result['count'] for result in results)
    broken = [result for result in results if result['code'] != 0]
    if durations:
        slowest = sorted((item for result in results for item in result['slow']), reverse=True)[:durations]
        print(f'\nthe {len(slowest)} slowest tests:')
        for seconds, test in slowest:
            print(f'  {seconds:6.1f}s  {test}')
    if broken:
        folder = tempfile.mkdtemp(prefix='pangoloop-tests-')
        for result in broken:
            with open(os.path.join(folder, result['file'] + '.txt'), 'w') as handle:
                handle.write(result['text'])
        print(f'\nthe whole output of each failing file is in {folder}')
    print(f"{total} tests in {len(results)} files, {wall:.0f} s with {jobs} at a time: " + (f'FAILED ({len(broken)} files)' if broken else 'OK'))
    return 1 if broken else 0


if __name__ == '__main__':
    sys.exit(main())
