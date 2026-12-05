#!/usr/bin/env python3
"""Times the document of the queue page (`queue status --json --full`, `GET /api/queue`) for a project.

    python3 scripts/time_queue_document.py <project folder> [--times N]

Makes the document N times in this one process (the first making fills the caches, so it is the slowest) and prints the milliseconds of
each making and the size of the document in bytes. It only reads the project: it writes nothing into it."""
import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('project', help='the project folder (the one with pangoloop.toml)')
    parser.add_argument('--times', type=int, default=5, help='how many times to make the document (default 5)')
    args = parser.parse_args(argv)
    root = os.path.abspath(args.project)
    if not os.path.isfile(os.path.join(root, 'pangoloop.toml')):
        print(f'{root} has no pangoloop.toml', file=sys.stderr)
        return 2
    os.environ['PANGOLOOP_PROJECT'] = root
    os.chdir(root)
    from pangoloop import queue
    milliseconds, size, count = [], 0, 0
    for _ in range(max(1, args.times)):
        began = time.perf_counter()
        document = queue.document()
        milliseconds.append((time.perf_counter() - began) * 1000)
        size = len(json.dumps(document))
        count = len(document.get('tasks') or [])
    print(f'tasks: {count}; document: {size} bytes')
    print('milliseconds per making: ' + ', '.join(f'{value:.0f}' for value in milliseconds))
    return 0


if __name__ == '__main__':
    sys.exit(main())
