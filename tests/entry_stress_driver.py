"""Test helper, not a test: one of several processes that make and remove worktrees named alike in ONE repository, through the
engine's own git functions (pangoloop/resume.py), many rounds. Prints a JSON object {error text: count} on its last line.

    python3 tests/entry_stress_driver.py <repository> <id> <rounds> <lock: 1|0>

With lock 0 the lock of the worktree entries and the tries again are switched off (the test-only switches), which shows what git does
without them. Every process works at `<repository>/../runs/<id>/wt/b`: the same last part of the path, so git names the entries
`b`, `b1`, `b2`, ... and all of them are read by each command of every other process."""
import collections
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from pangoloop import resume  # noqa: E402

repo, me, rounds, locked = sys.argv[1], sys.argv[2], int(sys.argv[3]), sys.argv[4] == '1'
if not locked:
    resume.ENTRY_LOCK_ENABLED = False
    resume.GIT_TRIES = 1
errors = collections.Counter()


def note(step, done):
    if done.returncode:
        first = (done.stderr or done.stdout).strip().splitlines()[0:1] or ['exit ' + str(done.returncode)]
        errors[f'{step}: {first[0].replace(repo, "<repo>")[:100]}'] += 1


for k in range(rounds):
    path = os.path.join(os.path.dirname(repo), 'runs', me, 'wt', 'b')
    branch = f'stress/{me}/{k}'
    os.makedirs(os.path.dirname(path), exist_ok=True)
    note('add', resume.git(repo, 'worktree', 'add', '-q', '-b', branch, path, 'HEAD'))
    note('list', resume.git(repo, 'branch', '--list', 'stress/*'))
    problem = resume.remove_worktree(repo, path, tries=1)
    if problem:
        errors['remove: ' + problem.splitlines()[0].replace(repo, '<repo>')[:100]] += 1
    note('delete', resume.git(repo, 'branch', '-D', branch))
print(json.dumps(errors))
