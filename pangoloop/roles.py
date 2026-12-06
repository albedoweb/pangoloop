"""Roles: who a worker is. A role is a prompt in a file, `<roles folder>/<name>.md`; the list is open.

A node of a plan has a `kind` and, when its kind has a model worker, a `role`:

  kind   what the ENGINE does with the node: a closed list (`KINDS`), six words.
  role   who the WORKER is: a name the plan chooses, defined by a file in the roles folder.

The kinds with a worker are `build` (a session in its own git worktree, then an integration), `review` (a session that reads the
whole change, with repair rounds) and `baseline` (a session that looks and changes nothing). `script`, `acceptance` and `human`
have no model worker, so they have no role.

A role file is a small header and then the prompt:

    ---
    kind: build            # which kinds of node it may be used with: build, review, or both (build, review)
    category: ui           # optional: the route's category, which selects the model; a node's own `category` wins
    description: one line, shown in lists
    ---
    The text the engine puts into the worker's prompt, before the node's task.

Where the prompt goes (the same place for every role, `Run.prompt` in pangoloop/graph.py): after the line that names the node
and before the node's contract lines (TASK, DELIVERABLE, SCOPE, VERIFY, STOP WHEN), as

    Your role: <name> (<description>).
    <the prompt, with {{REPO}} and {{BRANCH}} filled as in the plan: the folder the node works in and its branch>

and, for a node of kind `review`, after it the engine's own paragraph (`REVIEW_CONTRACT`): the closing line `VERDICT: PASS` or
`VERDICT: CHANGES REQUESTED` and the `FINDING <n>:` lines, which is what the engine reads a verdict from (the last `VERDICT:` line counts; a
PASS that has a FINDING line is refused). For a node with `answer_check: card-table`, the review of a task card, a second paragraph asks for
a table of `CARD:` lines before the verdict. Those paragraphs are not in
any role file, so a role cannot break it. Nothing else is in a role: no tools, no limits; those stay the node's and the
configuration's.

Plans written before kinds existed have `role: build` (and so on) and no `kind`: a node whose `role` is one of the six words and
that has no `kind` is read as that kind with the built-in role of the same name, whose prompt is empty, so its worker gets what it
always got (`pangoloop/plan.py`).
"""
import os
import re
import sys

KINDS = ('baseline', 'build', 'script', 'acceptance', 'acceptor', 'review', 'human')
NO_WORKER_KINDS = ('script', 'acceptance', 'acceptor', 'human')   # no role file: an `acceptor` node has workers, but the engine writes their prompts
WORKER_KINDS = ('baseline', 'build', 'review')           # the kinds that have a model worker, and so may have a role
ROLE_KINDS = ('build', 'review')                         # what a role file may say in `kind:` (a baseline uses a build role)
HEADER_KEYS = ('kind', 'category', 'description')
NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]*')
ADD_SUFFIX = '.add.md'                                   # `<role>.add.md`: a project's addition to a role, appended after the role's text
SKIPPED = ('readme.md',)                                 # the folder's own README is not a role

# What the engine adds for a node of kind `review`, whatever the role says (the engine reads the verdict from the answer with
# plan.VERDICT and counts the findings with plan.FINDING_LINE).
REVIEW_CONTRACT = ('How to close your review (the engine reads it, so keep to it): list every finding on a line of its own that '
                   'starts with `FINDING 1:`, `FINDING 2:` and so on, each naming where the problem is and what is wrong. A finding is '
                   'something that must be fixed; a remark that need not be fixed goes on a line that starts `NOTE:`. Then '
                   'end your answer with one line, `VERDICT: PASS` when there is no finding, or '
                   '`VERDICT: CHANGES REQUESTED` when there is one. The last `VERDICT:` line is the verdict, and a `VERDICT: PASS` that comes '
                   'with a `FINDING` line is refused. An answer without a VERDICT line is not read as a review.')
# Added for a review node of a task card (`answer_check: card-table`): the table the engine looks for before it reads a PASS.
CARD_CONTRACT = ('This review is of a task card, so write a table before the verdict: one line that starts with `CARD:` for each criterion of the '
                 'card (met, partly or not met, with file and line), one for each "must not change" sentence (untouched or changed) and one for '
                 'each test or assertion the card says is updated (updated or not). A row that says partly, not met, changed or not updated '
                 'is a finding, so the verdict is then CHANGES REQUESTED; the engine refuses a `VERDICT: PASS` with no `CARD:` line at all.')


class RoleFault(Exception):
    """A role file that cannot be used; the message names the file."""


class Role:
    def __init__(self, name: str, kinds: tuple[str, ...], category: str | None, description: str, prompt: str, path: str) -> None:
        self.name, self.kinds, self.category, self.description, self.prompt, self.path = \
            name, kinds, category, description, prompt, path

    def allows(self, kind: str) -> bool:
        """A role of kind `build` also serves a `baseline` node (a session that looks and changes nothing)."""
        return ('build' if kind == 'baseline' else kind) in self.kinds


class RoleSet(dict):
    """name -> Role for the roles of a folder that parsed; `problems` maps the name of a file that did not to its message."""

    def __init__(self, folder: str) -> None:
        super().__init__()
        self.folder = folder
        self.problems: dict[str, str] = {}
        self.additions: dict[str, str] = {}   # role name -> the text of `<role>.add.md`

    def unknown(self, name: str, node_id: str) -> str:
        found = ', '.join(sorted(self)) or 'none'
        text = (f'node {node_id}: unknown role {name!r}. The roles are the files <name>.md in {self.folder}; '
                f'it has: {found}.')
        if name in self.problems:
            text += f' ({name}.md exists but cannot be used: {self.problems[name]})'
        return text + ' Add a file there (`pangoloop roles` lists them), or use a role that exists.'


def parse_role(name: str, text: str, path: str) -> Role:
    """The role in a file's text, or RoleFault."""
    lines = text.replace('\r\n', '\n').split('\n')
    if not lines or lines[0].strip() != '---':
        raise RoleFault('the file must begin with a header: a line `---`, lines `key: value` (kind, category, description) and a '
                        'closing `---`')
    try:
        end = next(index for index in range(1, len(lines)) if lines[index].strip() == '---')
    except StopIteration:
        raise RoleFault('the header is not closed: there is no second `---` line') from None
    header: dict[str, str] = {}
    for number, line in enumerate(lines[1:end], 2):
        if not line.strip() or line.lstrip().startswith('#'):
            continue
        key, colon, value = line.partition(':')
        key = key.strip()
        if not colon or key not in HEADER_KEYS:
            raise RoleFault(f'header line {number} ({line.strip()!r}): write `key: value` with a key from {", ".join(HEADER_KEYS)}')
        if key in header:
            raise RoleFault(f'header line {number}: {key} is given twice')
        header[key] = value.strip()
    if 'kind' not in header:
        raise RoleFault('the header has no `kind:` (build, review, or both: `kind: build, review`)')
    kinds = tuple(dict.fromkeys(part for part in re.split(r'[\s,]+', header['kind']) if part))
    wrong = [kind for kind in kinds if kind not in ROLE_KINDS]
    if not kinds or wrong:
        raise RoleFault(f'kind {header["kind"]!r}: a role is used with the kinds {", ".join(ROLE_KINDS)} (one or both)')
    category = header.get('category') or None
    if category is not None and not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]*', category):
        raise RoleFault(f'category {category!r}: letters, digits, dots, dashes and underscores')
    prompt = '\n'.join(lines[end + 1:]).strip()
    if not prompt:
        raise RoleFault('the file has a header but no prompt after it')
    return Role(name, kinds, category, header.get('description', ''), prompt, path)


def load(folder: str) -> RoleSet:
    """Every role of the folder (a missing folder has none). A file that cannot be used is in `problems`, and stops only a
    plan that names it."""
    found = RoleSet(folder)
    try:
        entries = sorted(os.listdir(folder))
    except OSError:
        return found
    for entry in entries:
        path = os.path.join(folder, entry)
        if entry.endswith(ADD_SUFFIX) and len(entry) > len(ADD_SUFFIX) and os.path.isfile(path):
            try:
                with open(path, encoding='utf-8') as handle:
                    text = handle.read().strip()
            except (OSError, UnicodeDecodeError) as error:
                found.problems[entry[:-3]] = f'cannot be read: {error}'
                continue
            if text:
                found.additions[entry[:-len(ADD_SUFFIX)]] = text
            continue
        if not entry.endswith('.md') or entry.lower() in SKIPPED or not os.path.isfile(path):
            continue
        name = entry[:-3]
        try:
            if not NAME.fullmatch(name):
                raise RoleFault('the name of a role is letters, digits, dots, dashes and underscores')
            with open(path, encoding='utf-8') as handle:
                found[name] = parse_role(name, handle.read(), path)
        except RoleFault as fault:
            found.problems[name] = str(fault)
        except (OSError, UnicodeDecodeError) as error:
            found.problems[name] = f'cannot be read: {error}'
    for name, text in found.additions.items():   # the addition goes after the role's own text, in every prompt that uses the role
        if name in found:
            found[name].prompt = found[name].prompt + '\n\n' + text
    return found


def fill(prompt: str, repo: str, branch: str) -> str:
    """The placeholders a role may use, as the engine fills them in a plan: {{REPO}} and {{BRANCH}}."""
    return prompt.replace('{{REPO}}', repo).replace('{{BRANCH}}', branch)


def section(node: dict, repo: str, branch: str) -> str:
    """The text a node's prompt gets at the role's place ('' for a node that gets none: a plan written before kinds, with the
    built-in role of its kind)."""
    parts = []
    if node.get('role_prompt'):
        head = f"Your role: {node['role']}" + (f" ({node['role_description']})" if node.get('role_description') else '') + '.'
        parts.append(head + '\n' + fill(node['role_prompt'], repo, branch))
    if node.get('kind') == 'review' and not node.get('legacy'):
        parts.append(REVIEW_CONTRACT)
        if node.get('answer_check') == 'card-table':
            parts.append(CARD_CONTRACT)
    return '\n\n'.join(parts)


def main(argv: list[str]) -> int:
    """`pangoloop roles` lists the project's roles; `pangoloop roles show <name>` prints one."""
    import argparse
    from pangoloop import paths
    parser = argparse.ArgumentParser(prog='pangoloop roles', formatter_class=argparse.RawDescriptionHelpFormatter,
                                     description='The roles of the project: who a worker is, one file <name>.md each in the roles '
                                                 'folder (.pangoloop/roles by default). `kind` says which kinds of node use it.',
                                     epilog='example:\n  pangoloop roles\n  pangoloop roles show reviewer\n  pangoloop roles --json')
    parser.add_argument('words', nargs='*', help='`show <name>` prints one role')
    parser.add_argument('--json', action='store_true', help='print the list as one JSON object: folder, roles, problems')
    args = parser.parse_args(argv)
    folder = paths.roles_folder()
    found = load(folder)
    if args.words[:1] == ['show']:
        if len(args.words) != 2:
            parser.error('usage: pangoloop roles show <name>')
        role = found.get(args.words[1])
        if role is None:
            print(found.unknown(args.words[1], '-').replace('node -: ', 'pangoloop: '), file=sys.stderr)
            return 2
        print(f'{role.path}\nname: {role.name}\nkind: {", ".join(role.kinds)}\ncategory: {role.category or "-"}\n'
              f'description: {role.description or "-"}\n\n{role.prompt}')
        return 0
    if args.words:
        parser.error('usage: pangoloop roles [show <name>] [--json]')
    if args.json:
        import json
        print(json.dumps({'folder': folder, 'roles': [{'name': r.name, 'kinds': list(r.kinds), 'category': r.category,
                                                       'description': r.description, 'file': r.path} for r in found.values()],
                          'problems': found.problems}, indent=1))
        return 0
    print(f'roles folder: {folder}')
    if not found and not found.problems:
        print('(no roles: `pangoloop init` copies the examples here, or write <name>.md files)')
    for role in found.values():
        print(f'  {role.name:<22} {", ".join(role.kinds):<13} {role.category or "-":<9} {role.description}  [{os.path.relpath(role.path, folder)}]')
    for name, problem in found.problems.items():
        print(f'  {name:<22} NOT USABLE: {problem}')
    for name in found.additions:
        print(f'  {name + ADD_SUFFIX:<22} addition to the role {name}' + ('' if name in found or name == 'reader' else ' (no such role file: not used)'))
    print('built-in (plans with `role: baseline|build|review` and no `kind`): the same name, no extra prompt')
    return 0
