"""What the readers' result can stop in the queue (`[queue] read_gate`), and the ask it makes.

The readers (`pangoloop/preflight.py`) answer with a `COUNT:` line and numbered faults of three kinds. `preflight.fault_stats` counts them by
kind for each reader. With `read_gate = "off"` (the default) the queue only keeps and shows the counts. With `"verdict"` the readers are asked for `VERDICT: RETURN` and nothing is held on counts (`decide` gives None); with `"contradiction"` a task whose
reading ended with a CONTRADICTION item from any reader waits for a decision before it is sealed, and with `"any"` it waits when any reader
has any fault, no readable `COUNT:` line, or did not answer twice. The wait is the state `held` with the reason `read_faults`, and the
open ask `<task>:read-faults` says what was found, quotes the faults of the kind that stopped it and names the two ways out:
`queue return` (fix the card, submit a higher revision) and `queue rule --accept-reading --reason` (the card stands). A reader's own
`VERDICT: RETURN` returns the task whatever the setting.
"""
from pangoloop import preflight

GATES = ('off', 'verdict', 'contradiction', 'any')   # `verdict` asks the readers for `VERDICT: RETURN` and holds on no count (`decide` gives None for it)
QUOTE_LIMIT = 1500   # characters of a reader's faults put into the ask


def stats_of(answers: dict) -> dict:
    """{reader: preflight.fault_stats(its answer)} for the answers {reader: text}."""
    return {label: preflight.fault_stats(text or '') for label, text in answers.items()}


def stops(stats: dict, gate: str) -> bool:
    """Whether one reader's counts stop a task under the gate."""
    if gate == 'contradiction':
        return stats['contradiction'] > 0
    if gate == 'any':
        return stats['count'] > 0 or stats['declared'] is None
    return False


def cut(text: str) -> str:
    """The first QUOTE_LIMIT characters of a text, with ` ...` when it was cut (as `quote` cuts a reader's faults)."""
    return text if len(text) <= QUOTE_LIMIT else text[:QUOTE_LIMIT] + ' ...'


def returned_text(task_id: str, reader: str | None, answer: str, summary: str | None, gate: str | None) -> str:
    """The question of the ask `<task>:returned`: a reader ended its answer with `VERDICT: RETURN` and the dispatcher returned the task."""
    lines = [f'the reader {reader or "(not known)"} ended its answer with `VERDICT: RETURN` and the task was returned before sealing'
             + (f' (`[queue] read_gate = "{gate}"`)' if gate else '') + f". The reader's answer (the first {QUOTE_LIMIT} characters):",
             cut(answer or '').strip() or '(no answer kept)']
    if summary:
        lines.append(f'The whole answers: {summary}')
    lines.append(f'Fix the card and `queue submit` a higher revision (it is read again).')
    lines.append(f'Or the card stands as written: `queue rule {task_id} --accept-reading --reason ...` (who accepted it and why are recorded, and the '
                 'same revision goes on to sealing without another reading).')
    lines.append(f'Or give the task up: `queue cancel {task_id}`.')
    return '\n'.join(lines)


def quote(answer: str, gate: str) -> str:
    """The first QUOTE_LIMIT characters of the faults that stop the task in this reader's answer: the items of the kind (contradiction),
    or every item (any); when the answer has no readable item, the answer itself."""
    items = preflight.fault_items(answer or '')
    if gate == 'contradiction':
        items = [item for item in items if item[0] == 'contradiction']
    text = '\n\n'.join(body for _, body in items) if items else (answer or '').strip() or '(no answer)'
    return cut(text)


def decide(answers: dict, gate: str, summary: str | None, failed: str | None = None) -> dict | None:
    """The facts of a stop (`read_faults`), or None when the gate lets the task go on. `answers` is {reader: text}; `summary` the file
    that holds the whole answers; `failed` a sentence when the readers did not all answer in two rounds (it stops a task under `any`)."""
    if gate not in ('contradiction', 'any'):
        return None
    stats = stats_of(answers)
    hit = [label for label, found in stats.items() if stops(found, gate)]
    if not hit and not (failed and gate == 'any'):
        return None
    return {'gate': gate, 'hit': hit, 'readers': stats, 'quote': {label: quote(answers[label], gate) for label in hit},
            'file': summary, 'failed': failed}


def ask_text(task_id: str, facts: dict) -> str:
    """The question of the ask `<task>:read-faults`, from the facts `decide` made."""
    gate = facts.get('gate')
    why = {'contradiction': 'a reader found a contradiction in the card',
           'any': 'a reader found a fault, or gave no readable COUNT line, or the readers did not answer'}.get(gate, 'the readers stopped the task')
    lines = [f'{why}, and `[queue] read_gate = "{gate}"` stops the task before sealing. What the readers found:']
    for label, found in (facts.get('readers') or {}).items():
        lines.append('  ' + preflight.fault_line(label, found))
    if facts.get('failed'):
        lines.append(f'  the readers did not all answer: {facts["failed"]}')
    kind = 'the contradictions' if gate == 'contradiction' else 'the faults'
    for label in facts.get('hit') or []:
        lines.append(f'{label}, {kind} (the first {QUOTE_LIMIT} characters):')
        lines.append((facts.get('quote') or {}).get(label) or '(none)')
    if facts.get('file'):
        lines.append(f'The whole answers: {facts["file"]}')
    lines.append(f'Fix the card and submit a higher revision: `queue return {task_id} --reason ...`. Or the card stands as it is: read the '
                 f'faults, then `queue rule {task_id} --accept-reading --reason ...` (who accepted it and why are recorded, and the task goes on to sealing).')
    return '\n'.join(lines)
