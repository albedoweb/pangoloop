"""Named points where a test can end the process at an exact moment (a SIGKILL that falls where the test wants, not where the clock does).

`PANGOLOOP_KILL_AT=<point>[,<point>...]` in the environment: the process that reaches one of the named points ends at once with status 137,
as a kill would end it, without cleanup. Without the variable a point does nothing. The points are written where a process has done one
step of starting something and has not yet written down that it did, e.g. `run:after-record`, `run:after-start`, `seal:after-start`,
`read:after-start`, `merge:launched`, `detach:after-popen`.

`PANGOLOOP_HOLD_AT=<point>` with `PANGOLOOP_HOLD_FILE=<path>`: the process that reaches the point waits there until the file exists (a start
that is slow exactly where the test wants it to be).
"""
import os
import time


def point(name: str) -> None:
    wanted = os.environ.get('PANGOLOOP_KILL_AT')
    if wanted and name in [item.strip() for item in wanted.split(',')]:
        os._exit(137)
    if os.environ.get('PANGOLOOP_HOLD_AT') == name and os.environ.get('PANGOLOOP_HOLD_FILE'):
        end = time.time() + 600
        while not os.path.exists(os.environ['PANGOLOOP_HOLD_FILE']) and time.time() < end:
            time.sleep(0.05)
