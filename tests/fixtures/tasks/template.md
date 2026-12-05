# Plan: {{task.title}}

Task `{{task.id}}`, revision {{task.revision}}, type {{task.type}}. Repository: `{{REPO}}`, branch `{{BRANCH}}`.

All nodes work in the same folder, the repository folder.

## Nodes

### visible-tests
- label: Write the visible tests
- kind: build
- depends_on: none
- write_scope: {{task.write_scope}}
- TASK: Write tests for the criteria of the statement below. Also read: {{task.read_also}}.
- DELIVERABLE: the new tests, in the scope.
- SCOPE: only the write scope.
- VERIFY: the tests compile.
- STOP WHEN: every criterion has a test.

### work
- label: {{task.title}}
- kind: build
- depends_on: visible-tests
- write_scope: {{task.write_scope}}
- TASK: Do the goal of the statement below.
- DELIVERABLE: the change.
- SCOPE: only the write scope.
- VERIFY: the tests pass.
- STOP WHEN: the tests pass.

### checks
- label: Acceptance
- kind: acceptance
- depends_on: work
- write_scope: nothing
- TASK: the script runs the command in VERIFY.
- DELIVERABLE: exit 0.
- SCOPE: the whole repository.
- VERIFY: `true`
- STOP WHEN: the command exits 0.

### review
- label: Review
- kind: review
- depends_on: checks
- write_scope: nothing
- TASK: Read the change against the statement and give a verdict.
- DELIVERABLE: the findings and the verdict.
- SCOPE: read only.
- VERIFY: none
- STOP WHEN: you have given the verdict.

### final
- label: Final checks
- kind: script
- depends_on: review
- write_scope: nothing
- STEPS: run `true`

## Task statement

{{task.goal}}

Criteria:

{{task.criteria}}

Constraints:

{{task.constraints}}
