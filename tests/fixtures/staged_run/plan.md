# Plan: task calc-1, cut a

An invented plan: one folder of a run holds this file and a `human/` folder of requests.

## Nodes

### parser
- label: Parser
- category: default
- role: build
- depends_on: none
- write_scope: src/parser
- TASK: split the parser module.
- DELIVERABLE: two files.
- SCOPE: src/parser only.
- VERIFY: python3 -m unittest
- STOP WHEN: the tests pass.

### fixture
- label: Fixture
- category: default
- role: build
- depends_on: parser
- write_scope: tests
- TASK: make the sample expressions a fixture.
- DELIVERABLE: one file.
- SCOPE: tests only.
- VERIFY: python3 -m unittest
- STOP WHEN: the tests pass.

### memory
- label: Memory
- category: default
- role: build
- depends_on: fixture
- write_scope: src/memory
- TASK: name the default memory slot.
- DELIVERABLE: a change.
- SCOPE: src/memory only.
- VERIFY: python3 -m unittest
- STOP WHEN: the tests pass.

### exports
- label: Exports
- category: default
- role: build
- depends_on: memory
- write_scope: src
- TASK: remove unused exports.
- DELIVERABLE: a change.
- SCOPE: src only.
- VERIFY: python3 -m pyflakes src
- STOP WHEN: lint passes.

### acceptance
- label: Acceptance
- category: default
- role: acceptance
- depends_on: exports
- write_scope: nothing
- TASK: run the commands.
- DELIVERABLE: exit codes.
- SCOPE: nothing.
- VERIFY: none
- STOP WHEN: all exit 0.

### review
- label: Review
- category: review
- role: review
- depends_on: acceptance
- write_scope: nothing
- TASK: read the diff.
- DELIVERABLE: a verdict.
- SCOPE: nothing.
- VERIFY: none
- STOP WHEN: a verdict is written.

### acceptance-final
- label: Final acceptance
- category: default
- role: acceptance
- depends_on: review
- write_scope: nothing
- TASK: run the commands again.
- DELIVERABLE: exit codes.
- SCOPE: nothing.
- VERIFY: none
- STOP WHEN: all exit 0.

## Task statement

An invented task: tidy a small calculator in four parts.
