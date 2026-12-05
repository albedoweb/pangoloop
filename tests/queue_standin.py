"""Test helper, not a test: runs `pangoloop` with a stand-in for the module `pangoloop.taskmerge` (the merge stage of a task), for the
tests of the queue's dispatcher.

    queue_standin.py <the arguments of pangoloop>

The stand-in's function `merge_task(task_path, attempt, branch, root, report_only, say)` (the shape of the real merge stage) answers from the JSON file $STANDIN_MERGE,
{task id: [exit code, ...]}: the n-th call for a task takes the n-th code, the last one repeating (a task not listed is merged,
code 0). Every call is appended to $STANDIN_LOG as one JSON line (task, attempt, target, root, code, file, report_only).
"""
import json
import os
import sys
import types

import pangoloop


def merge_task(task_path, attempt=1, branch='main', root=None, report_only=False, say=None, accept_missed=None, verified=None):
    task_file, target_branch, project_folder = task_path, branch, root
    task = os.path.basename(os.path.dirname(task_file))
    log = os.environ['STANDIN_LOG']
    with open(os.environ['STANDIN_MERGE']) as handle:
        script = json.load(handle)
    counter = f'{log}.count.{task}'
    number = int(open(counter).read()) if os.path.exists(counter) else 0
    with open(counter, 'w') as handle:
        handle.write(str(number + 1))
    listed = script.get(task) or [0]
    code = listed[min(number, len(listed) - 1)]
    with open(log, 'a') as handle:
        handle.write(json.dumps({'task': task, 'attempt': attempt, 'target': target_branch, 'root': project_folder, 'code': code,
                                 'file': os.path.basename(task_file), 'report_only': report_only,
                                 **({'accept_missed': accept_missed} if accept_missed is not None else {})}) + '\n')
    lines = {0: [f'merged {task} into {target_branch}'], 3: [f'the checkout of {target_branch} has uncommitted changes in the way'],
             }.get(code, [f'the merge of {task} failed: the replay did not apply'])
    return types.SimpleNamespace(code=code, lines=lines, facts={'merged': code == 0, 'call': number + 1})


module = types.ModuleType('pangoloop.taskmerge')
module.merge_task = merge_task
sys.modules['pangoloop.taskmerge'] = module
pangoloop.taskmerge = module

if __name__ == '__main__':
    from pangoloop import cli
    sys.exit(cli.main(sys.argv[1:]))
