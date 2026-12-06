"""The plan templates `pangoloop init` writes into `.pangoloop/templates/` (an existing file is never replaced), and the places a
template may use. `pangoloop task` fills a template with the values of a task file (pangoloop/tasks.py) and of the project's
`[tasks]` table (pangoloop/taskstages.py) and runs the plan it makes.

The templates are generic: the checks, the hidden tests' command and the measurement are the project's, named in `pangoloop.toml`
and in the task file, not here. Edit them freely; `pangoloop task plan <task file>` shows the plan a template makes.

Places, besides the engine's `{{REPO}}` and `{{BRANCH}}`, written `{{task.<name>}}` (an unknown name is a fault that names the
line; a place that needs a setting the project has not made is refused with a sentence that names the setting):

  from the task file    id, revision, title, type, goal, criteria, constraints, notes, body, write_scope, read_also
                        and for an experiment: measure, seeds_work, seeds_held_out
  other_sections        every section of the card that is not Goal, Acceptance criteria or Constraints (Notes included), each with its `## `
                        heading, in the card's order. `body` is the whole card, headings included. A template must carry every section of a
                        card to every worker: the shipped ones end the statement with `{{task.other_sections}}` (the three single places keep the
                        labels `Criteria:` and `Constraints:` that the answer check reads); `task check` and `queue submit` refuse a card with a
                        section that no plan made from the project's templates holds
  sealed_key            `<id>-r<revision>`, the key of the task's sealed set
  work_category         `ui` when the task says `ui: true`, else `default`: the category that picks the work node's route
  checks                [tasks] checks, each in backticks, for a VERIFY line
  checks_script         the same as `run` steps, for a STEPS line
  exclusive_names       the task's `exclusive` names, comma separated; a line `- exclusive: {{task.exclusive_names}}` is left out of
                        the plan when the task names none
  tests_compile         the task's `tests_compile:` (`none` for no command), else [tasks] tests_compile, or an `echo` that says it is not
                        set (a test that does not compile fails anyway)
  tests_compile_verify  the VERIFY text for the node that writes tests: the command in backticks, or, with [tasks]
                        tests_compile_on_base = "may-fail", the command and what a failure on the base may be
  tests_compile_stop    the STOP WHEN text for it: the tests compile, or may fail to compile on the base for what the task adds
  compile_note_writer   empty, except with tests_compile_on_base = "may-fail" (and a compile command): a sentence for the writer of the tests that
                        a test using a name the task adds may fail to compile on the base and that this is its proof
  compile_note_reader   the same for the reader: such a compile failure is not a finding
  tests_compile_on_base the command in backticks for an acceptance node that runs it on the base with the tests in place; with
                        "may-fail" it is `~cmd`: its exit code and the last 40 lines are kept and shown to the review node after it
  base_failure_reason   [tasks] base_failure_reason, `ask` (the default) or `required`: how `pangoloop task base-reason` treats a seal with no
                        BASE-FAILURES.md beside the hidden tests
  new_tests             the places for the task's new visible test files: the header's `new_tests`, else `[tasks] new_tests`, each with `{id}`
                        replaced by the task's id, comma separated (`nothing` when there are none)
  visible_scope         `write_scope` and `new_tests` together: the write scope of the node that writes the visible tests
  hidden_command        [tasks] hidden_command
  hidden_dir            [tasks] hidden_tests, with a closing `/`
  report_dir            `reports/<id>/` (the folder is `[tasks] reports`), report_path `reports/<id>/REPORT.md`, report_check a command that fails when the report
                        lacks one of its sections                                                  (experiment)
  measure_work          `measure` with `{seeds}` replaced by the work seeds (comma separated)           (experiment)
  measure_held_out      `measure` with `{seeds}` replaced by the held-out seeds, read from the sealed set; put it
                        in single quotes after `pangoloop sealed run <key> --`                          (experiment)
  work_seeds            the work seeds, comma separated                                                (experiment)

The two merge templates (`pangoloop task merge`, pangoloop/taskmerge.py) have three places more:

  merge_commit          the commit of the verified task (`replay: <commit>` of the node that starts from it)
  merge_checks          `[tasks] checks`, each in backticks: what the VERIFY line of a node a worker runs may name
  merge_verify          the commands of a VERIFY line (of an acceptance node only): the hidden command through the sealed set (a code task), then `[tasks] checks`
  merge_steps           the same as the steps of a script node
"""

CODE = '''# Plan: {{task.title}}

Task `{{task.id}}`, revision {{task.revision}}, type {{task.type}}. Repository: `{{REPO}}`, branch `{{BRANCH}}`.

This plan was made from a task file. The task statement is at the end; read it first.

All nodes work in the same folder, the repository folder.

## Nodes

### visible-tests
- label: Write the visible tests
- kind: build
- role: test-writer
- depends_on: none
- write_scope: {{task.visible_scope}}
- freeze: yes
- TASK: Write the visible tests for the acceptance criteria of the task statement at the end of this plan: one test for each criterion and none for behaviour the criteria do not state (when a criterion is silent on a case, do not pin it), through the commands the criteria name, each named for its criterion.
  Also read:
  {{task.read_also}}
  Write the tests in NEW files only; never add to or change a file that exists, because the files you write are frozen for the next node and a test added to a source file would stop the coder from changing it.
  Change no production code.
- DELIVERABLE: the new tests, in new files in the write scope (the task's write scope and the places for new tests).
- SCOPE: only the write scope.
- VERIFY: {{task.tests_compile_verify}}
- STOP WHEN: every criterion has a test and {{task.tests_compile_stop}}.

### tests-on-base
- label: The tests, compiled on the base
- kind: acceptance
- exclusive: {{task.exclusive_names}}
- depends_on: visible-tests
- write_scope: nothing
- TASK: the script runs the commands in VERIFY.
- DELIVERABLE: the command runs with the new tests in place.
- SCOPE: the whole repository.
- VERIFY: {{task.tests_compile_on_base}}
- STOP WHEN: the command exits 0, or (with `may-fail`) has run and its result is kept for the review.

### work
- label: {{task.title}}
- kind: build
- role: coder
- category: {{task.work_category}}
- depends_on: tests-on-base
- write_scope: {{task.write_scope}}
- TASK: Do the goal of the task statement at the end of this plan, so that every criterion holds. The visible tests are frozen: do not change them.
  Also read:
  {{task.read_also}}
- DELIVERABLE: the change, in the write scope.
- SCOPE: only the write scope.
- VERIFY: {{task.checks}}
- STOP WHEN: the checks pass.

### checks
- label: The project's checks
- kind: acceptance
- exclusive: {{task.exclusive_names}}
- depends_on: work
- write_scope: nothing
- TASK: the script runs the commands in VERIFY.
- DELIVERABLE: every command exits 0.
- SCOPE: the whole repository.
- VERIFY: {{task.checks}}
- STOP WHEN: every command exits 0.

### hidden
- label: The hidden tests, then the checks again
- kind: acceptance
- exclusive: {{task.exclusive_names}}
- depends_on: checks
- write_scope: nothing
- TASK: the script runs the commands in VERIFY. A worker that repairs this node cannot run the sealed check: the engine runs it when the worker finishes, and the whole output of a failing run is in a file named in the worker's prompt.
- DELIVERABLE: every command exits 0.
- SCOPE: the whole repository.
- VERIFY: `pangoloop sealed run {{task.sealed_key}} -- '{{task.hidden_command}}'` {{task.checks}}
- STOP WHEN: every command exits 0.

### review
- label: Review
- kind: review
- role: reviewer
- answer_check: card-table
- depends_on: hidden
- write_scope: nothing
- TASK: Read the task statement at the end of this plan, then the whole change, and give a verdict: does the change do what each criterion says, within the constraints?
  The engine ran the checks named in the earlier nodes before it called you, and every one exited 0, or you would not have been called; you do not need their output and must not ask for it.
  You cannot run commands here and must not ask for a way to: judge by reading the change and the task statement.
  The verdict covers the stated criteria and constraints only; anything else worth saying goes on a line that starts `NOTE:` and does not change the verdict.
  Ask the coordinator (`NEEDS COORDINATOR:`) only when the task statement contradicts itself.
- DELIVERABLE: the findings and the verdict.
- SCOPE: read only.
- VERIFY: none
- STOP WHEN: you have given the verdict.

### final
- label: Final checks, nothing repaired
- kind: script
- exclusive: {{task.exclusive_names}}
- depends_on: review
- write_scope: nothing
- STEPS: {{task.checks_script}} ; run `pangoloop sealed run {{task.sealed_key}} -- '{{task.hidden_command}}'`

## Task statement

{{task.goal}}

Criteria:

{{task.criteria}}

Constraints:

{{task.constraints}}

{{task.other_sections}}
'''

CODE_SIMPLE = '''# Plan: {{task.title}}

Task `{{task.id}}`, revision {{task.revision}}, type {{task.type}}. Repository: `{{REPO}}`, branch `{{BRANCH}}`.

This plan was made from a task file, for a task with no sealed tests. The task statement is at the end; read it first.

All nodes work in the same folder, the repository folder.

## Nodes

### work
- label: {{task.title}}
- kind: build
- role: coder
- category: {{task.work_category}}
- depends_on: none
- write_scope: {{task.visible_scope}}
- TASK: Do the goal of the task statement at the end of this plan, so that every criterion holds, and write the tests for it.
  Also read:
  {{task.read_also}}
  Every criterion that a test can pin gets one test, through the commands the criteria name and each named for its criterion; write none for behaviour the criteria do not state. Write the tests in NEW files only, in the places for new tests: {{task.new_tests}}. A criterion marked `[measured]` gets no test (the engine measures it), and a criterion marked `[judged]` gets none. Change an existing test only as the lines below allow; with none, keep every existing test as it is.
- DELIVERABLE: the change and its new tests, in the write scope.
- SCOPE: only the write scope.
- VERIFY: {{task.checks}}
- STOP WHEN: the checks pass.

### checks
- label: The project's checks
- kind: acceptance
- exclusive: {{task.exclusive_names}}
- depends_on: work
- write_scope: nothing
- TASK: the script runs the commands in VERIFY.
- DELIVERABLE: every command exits 0.
- SCOPE: the whole repository.
- VERIFY: {{task.checks}}
- STOP WHEN: every command exits 0.

### review
- label: Review
- kind: review
- role: reviewer
- answer_check: card-table
- depends_on: checks
- write_scope: nothing
- TASK: Read the task statement at the end of this plan, then the whole change, and give a verdict: does the change do what each criterion says, within the constraints?
  The engine ran the checks named in the earlier nodes before it called you, and every one exited 0, or you would not have been called; you do not need their output and must not ask for it.
  You cannot run commands here and must not ask for a way to: judge by reading the change and the task statement.
  The verdict covers the stated criteria and constraints only; anything else worth saying goes on a line that starts `NOTE:` and does not change the verdict.
  Ask the coordinator (`NEEDS COORDINATOR:`) only when the task statement contradicts itself.
- DELIVERABLE: the findings and the verdict.
- SCOPE: read only.
- VERIFY: none
- STOP WHEN: you have given the verdict.

### final
- label: Final checks, nothing repaired
- kind: script
- exclusive: {{task.exclusive_names}}
- depends_on: review
- skip_if_same_tree: checks
- write_scope: nothing
- STEPS: {{task.checks_script}}

## Task statement

{{task.goal}}

Criteria:

{{task.criteria}}

Constraints:

{{task.constraints}}

{{task.other_sections}}
'''

CODE_SEAL = '''# Plan: the hidden tests of {{task.title}}

Task `{{task.id}}`, revision {{task.revision}}, type {{task.type}}. Repository: `{{REPO}}`, branch `{{BRANCH}}`.

This plan writes the hidden tests of a task, before the work on it exists. The task statement is at the end; read it first.

All nodes work in the same folder, the repository folder.

## Nodes

### hidden-tests
- label: Write the hidden tests
- kind: build
- role: hidden-test-writer
- depends_on: none
- write_scope: {{task.hidden_dir}}
- TASK: Write the hidden tests for the acceptance criteria of the task statement at the end of this plan, in the folder named by the write_scope line only: one test for each criterion, through the commands the criteria name, each named for its criterion.
  The folder is:
  {{task.hidden_dir}}
  They run later with this command:
  `{{task.hidden_command}}`
  Write one test for each numbered criterion and none for behaviour the criteria do not state; when a criterion is silent on a case, do not pin it.
  Build each test's data from the words of its criterion, and read structured output with the language's parser, never by cutting strings.
  Before writing, read one existing test of the same area of the project and write the hidden test in the same way: the same test runner, helpers, fixtures and stand-ins (a project often tests against a small stand-in of its environment that has only some of the real one's functions); use nothing the existing tests do not use.
  A name that the task is to add (a function, an export, a file, a command) does not exist on the base. Reach it in a way that lets the test FAIL AT AN ASSERTION there, not stop when the file loads: import or look it up inside the test, or assert first that it exists. A file that cannot load on the base proves nothing and the proof will refuse it.{{task.compile_note_writer}}
  Test behaviour, never wording, layout or the spelling of identifiers. Write NEW files only. The code does not exist yet: rely on what exists now or what the task statement names exactly.
  Write one file for the task, unless the criteria fall into groups that need different set-up. Each file states at its top, in a comment, the numbers of the criteria it checks, in the form `criteria: 1, 2, 3`. No criterion is checked in two files.
  A criterion that the project's own checks already decide (for example that the whole suite passes), or that needs a comparison with the base or a tool the tests do not have, gets no hidden test. Do not ask whether to write one. List each such criterion at the end of your answer, one line each, in this form, with the reason:
  `NOT TESTED: <criterion number> | <reason>`
  Also add one file beside the tests, named BASE-FAILURES.md, in the same folder: one line for each test (or for each criterion), in the form
  `<test name or criterion number>: <a text that the failure output of that test on the code as it is now must contain>`.
  The text is the assertion's own message about the behaviour that is missing, for example the value the test expected. It is never a file
  name, a line number, a panic of the test's own set-up or parsing, or the name of the test. The engine runs the tests on the code as it is
  now and refuses the set when a stated text is not in the output: a test that fails because it cannot read its own input proves nothing.
  Also read:
  {{task.read_also}}
- DELIVERABLE: the new tests, in {{task.hidden_dir}}, and BASE-FAILURES.md beside them.
- SCOPE: only {{task.hidden_dir}}; read the rest of the repository, change none of it.
- VERIFY: {{task.tests_compile_verify}}
- STOP WHEN: every criterion has a test, {{task.tests_compile_stop}}, and at least one fails now.

### fail-on-base
- label: The tests compile and fail before the work exists
- kind: acceptance
- exclusive: {{task.exclusive_names}}
- depends_on: hidden-tests
- write_scope: nothing
- TASK: the script runs the commands in VERIFY.
- DELIVERABLE: the tests compile, and the hidden command fails.
- SCOPE: the whole repository.
- VERIFY: {{task.tests_compile_on_base}} `pangoloop task base-reason {{task.hidden_dir}} --mode {{task.base_failure_reason}} -- '{{task.hidden_command}}'`
- STOP WHEN: the tests compile (when the project says how; with `may-fail` the result is kept for the review) and the hidden command exits with an error, because at least one test fails, and the output holds the texts that BASE-FAILURES.md states.

### read-tests
- label: Read the tests against the task
- kind: review
- role: reviewer
- fix_category: review
- depends_on: fail-on-base
- write_scope: nothing
- answer_check: test-map {{task.hidden_dir}}
- TASK: Read the tests in the folder named by the write_scope of the node `hidden-tests` against the task statement at the end of this plan, one test at a time.
  The folder is:
  {{task.hidden_dir}}
  For each test function write one line, in this form, before your verdict:
  `TEST: <file> :: <test name> -> criterion <n>: "<the words of that criterion that demand this assertion>"`
  A test that no criterion demands gets the form `TEST: <file> :: <test name> -> no criterion: <what it asserts>`.
  Each of these is a finding: a test with an assertion that no criterion asks for; a test that contradicts a test that is already in the repository, in a file outside the task's write scope; a test that fails on the base for a reason other than the missing work (a wrong import, a wrong path, a wrong name); two files that check the same criterion; a criterion with no test that the writer has not listed as `NOT TESTED`; a test whose data contradicts its criterion; a test that reads the result in a way the task statement does not fix.
  One finding more, written as FAIL with the line: a test that uses something of the environment that no existing test of the project uses, or that reaches a name the task adds in a way that stops the file on the base.{{task.compile_note_reader}}
  Check two more things for each test, and write each failure as a finding that quotes the sentence of the criterion and the lines of the test. First: the data the test builds satisfies every condition the criterion names (counts, what is present and what is absent, order, the words "no", "only", "last", "of N"); a test whose data contradicts its criterion is a finding. Second: the test reads the result in a way that depends on nothing the task statement does not fix (a hand-made split of structured output, an assumed order of keys, an assumed whitespace); if it does, say which line, and what the task statement does fix.
  To find a contradiction, look in the tests the project's checks run, and in the test folders of the task's write scope, for a test of the same behaviour, and name the test you found. The checks are:
  {{task.checks}}
  The write scope is:
  {{task.write_scope}}
  Where the existing test is decides what the contradiction is. In a file outside the write scope the task cannot change it, so both tests can never pass: that is the finding.
  In a file inside the write scope the existing test asserts the old behaviour and the task is expected to change it with the code: that is not a finding and does not change the verdict. Write it on a line `NOTE: the existing test <file> :: <test name> asserts the old behaviour and must change with this task`.
  A criterion that the project's own checks already decide, or that needs a comparison with the base or a tool the tests do not have, may have no test, if the writer says so with a `NOT TESTED: <n> | <reason>` line; accept a reason only of that kind.
  A test that compares wording, layout or the spelling of an identifier the task did not name is a finding.
  The engine ran the checks named in the earlier nodes before it called you, and every one exited 0, or you would not have been called; you do not need their output and must not ask for it.
  You cannot run commands here and must not ask for a way to: judge by reading the change and the task statement.
  The verdict covers the stated criteria and constraints only; anything else worth saying goes on a line that starts `NOTE:` and does not change the verdict.
  Ask the coordinator (`NEEDS COORDINATOR:`) only when the task statement contradicts itself.
- DELIVERABLE: the findings and the verdict.
- SCOPE: read only.
- VERIFY: none
- STOP WHEN: you have given the verdict.

## Task statement

{{task.goal}}

Criteria:

{{task.criteria}}

Constraints:

{{task.constraints}}

{{task.other_sections}}
'''

EXPERIMENT = '''# Plan: {{task.title}}

Task `{{task.id}}`, revision {{task.revision}}, type {{task.type}}. Repository: `{{REPO}}`, branch `{{BRANCH}}`.

This plan makes a change, measures it, and reports. A negative result is a valid end. The task statement is at the end.

All nodes work in the same folder, the repository folder.

## Nodes

### work
- label: {{task.title}}
- kind: build
- role: researcher
- category: {{task.work_category}}
- depends_on: none
- write_scope: {{task.write_scope}}, {{task.report_dir}}
- TASK: Make the change the goal of the task statement describes, then run the measurement on the work seeds, and write the report with the sections `## Question`, `## Method`, `## Result` and `## Not checked`. State the numbers, the command, the seeds and what you did not check.
  The measurement command is:
  `{{task.measure_work}}`
  The work seeds are:
  {{task.work_seeds}}
  The report is:
  {{task.report_path}}
  Also read:
  {{task.read_also}}
- DELIVERABLE: the change and the report.
- SCOPE: only the write scope.
- VERIFY: `{{task.measure_work}}` `{{task.report_check}}`
- STOP WHEN: the measurement ran and the report has its sections.

### checks
- label: The measurement on the work seeds, and the report
- kind: acceptance
- exclusive: {{task.exclusive_names}}
- depends_on: work
- write_scope: nothing
- TASK: the script runs the commands in VERIFY.
- DELIVERABLE: every command exits 0.
- SCOPE: the whole repository.
- VERIFY: `{{task.measure_work}}` `{{task.report_check}}`
- STOP WHEN: every command exits 0.

### review
- label: Read the report against the data
- kind: review
- role: reviewer
- depends_on: checks
- write_scope: nothing
- TASK: Read the report against the data: whether the numbers in it are the numbers the measurement printed in the checks, and whether the method is what the task statement orders. Judge nothing else; whether the result is good is not yours to decide.
  The report is:
  {{task.report_path}}
  The measurement command is:
  `{{task.measure_work}}`
  The engine ran the checks named in the earlier nodes before it called you, and every one exited 0, or you would not have been called; you do not need their output and must not ask for it.
  You cannot run commands here and must not ask for a way to: judge by reading the change and the task statement.
  The verdict covers the stated criteria and constraints only; anything else worth saying goes on a line that starts `NOTE:` and does not change the verdict.
  Ask the coordinator (`NEEDS COORDINATOR:`) only when the task statement contradicts itself.
- DELIVERABLE: the findings and the verdict.
- SCOPE: read only.
- VERIFY: none
- STOP WHEN: you have given the verdict.

### final
- label: The measurement on the held-out seeds
- kind: script
- exclusive: {{task.exclusive_names}}
- depends_on: review
- write_scope: nothing
- STEPS: run `pangoloop sealed run {{task.sealed_key}} -- '{{task.measure_held_out}}' || true`

## Task statement

{{task.goal}}

Criteria:

{{task.criteria}}

Constraints:

{{task.constraints}}

{{task.other_sections}}
'''

MERGE_CLEAN = '''# Plan: merge {{task.title}}

Task `{{task.id}}`, revision {{task.revision}}, type {{task.type}}. Repository: `{{REPO}}`, branch `{{BRANCH}}`.

This plan puts a task that was verified on an older base onto the branch as it stands now. Git found no conflict in the text. The
task statement is at the end.

All nodes work in the same folder, the repository folder.

## Nodes

### replay
- label: Replay the task's commit
- kind: build
- role: merger
- depends_on: none
- write_scope: {{task.write_scope}}
- replay: {{task.merge_commit}}
- TASK: The coordinator applies the change of the task's verified commit to the work as it stands. This node has no worker unless the replay stops on a conflict that git did not foresee; then you join the two sides, so that both hold.
- DELIVERABLE: the change of the commit, applied, with no conflict marker left.
- SCOPE: the conflicting regions, and the files of the replayed commit.
- VERIFY: {{task.merge_checks}}
- STOP WHEN: no conflict marker is left and the commands pass.

### final
- label: Final checks, nothing repaired
- kind: script
- exclusive: {{task.exclusive_names}}
- depends_on: replay
- write_scope: nothing
- STEPS: {{task.merge_steps}}

## Task statement

{{task.goal}}

Criteria:

{{task.criteria}}

Constraints:

{{task.constraints}}

{{task.other_sections}}
'''

MERGE_CONFLICT = '''# Plan: merge {{task.title}}, with a conflict

Task `{{task.id}}`, revision {{task.revision}}, type {{task.type}}. Repository: `{{REPO}}`, branch `{{BRANCH}}`.

This plan puts a task that was verified on an older base onto the branch as it stands now. Git says the change conflicts with what
the branch gained meanwhile. A worker joins the two sides, the checks run with repair rounds, a reviewer reads the join. The task
statement is at the end; read it first, it is what the replayed change was made for.

All nodes work in the same folder, the repository folder.

## Nodes

### replay
- label: Replay the task's commit and join the conflicts
- kind: build
- role: merger
- depends_on: none
- write_scope: {{task.write_scope}}
- replay: {{task.merge_commit}}
- TASK: The coordinator applies the change of the task's verified commit to the work as it stands, and some files conflict. Join the two sides in the files with conflict markers: what the task changed and what the branch gained must both hold.
- DELIVERABLE: the files without conflict markers; in the handoff, each conflict and how you joined it.
- SCOPE: the conflicting regions, and the files of the replayed commit.
- VERIFY: {{task.merge_checks}}
- STOP WHEN: no conflict marker is left and the commands pass.

### checks
- label: The hidden tests and the project's checks on the joined result
- kind: acceptance
- exclusive: {{task.exclusive_names}}
- depends_on: replay
- write_scope: nothing
- TASK: the script runs the commands in VERIFY.
- DELIVERABLE: every command exits 0.
- SCOPE: the whole repository.
- VERIFY: {{task.merge_verify}}
- STOP WHEN: every command exits 0.

### review
- label: Review the join
- kind: review
- role: reviewer
- answer_check: card-table
- depends_on: checks
- write_scope: nothing
- TASK: Read the task statement at the end of this plan, then the whole change, which is the task's commit joined with what the branch gained meanwhile. Did the join keep both sides, and does the change still do what each criterion says? A test deleted or weakened to make the join pass is a finding.
  The engine ran the checks named in the earlier nodes before it called you, and every one exited 0, or you would not have been called; you do not need their output and must not ask for it.
  You cannot run commands here and must not ask for a way to: judge by reading the change and the task statement.
  The verdict covers the stated criteria and constraints only; anything else worth saying goes on a line that starts `NOTE:` and does not change the verdict.
  Ask the coordinator (`NEEDS COORDINATOR:`) only when the task statement contradicts itself.
- DELIVERABLE: the findings and the verdict.
- SCOPE: read only.
- VERIFY: none
- STOP WHEN: you have given the verdict.

### final
- label: Final checks, nothing repaired
- kind: script
- exclusive: {{task.exclusive_names}}
- depends_on: review
- write_scope: nothing
- STEPS: {{task.merge_steps}}

## Task statement

{{task.goal}}

Criteria:

{{task.criteria}}

Constraints:

{{task.constraints}}

{{task.other_sections}}
'''

TEMPLATES = {'code.md': CODE, 'code-simple.md': CODE_SIMPLE, 'code-seal.md': CODE_SEAL, 'experiment.md': EXPERIMENT, 'merge-clean.md': MERGE_CLEAN,
             'merge-conflict.md': MERGE_CONFLICT}

FOLDER_README = ("# Templates\n\nPlan templates for `pangoloop task`: `code.md` (the work on a code task), `code-simple.md` (the same with no sealed tests: the coder writes the tests\n"
                 "and the engine checks them; used when the task's `seal` is `off`), `code-seal.md` (the hidden\n"
                 "tests of a code task, written before the work) and `experiment.md` (a change, a measurement and a report),\n"
                 "`merge-clean.md` and `merge-conflict.md` (`pangoloop task merge`: a verified task replayed onto a branch that has moved).\n"
                 "`pangoloop task plan <task file>` prints the plan a template makes from a task file, and starts nothing.\n"
                 "Tests are written before the work: a task's criteria must be checkable through commands and interfaces that exist at\n"
                 "the base, or name exactly the new interface the tests may rely on.\n"
                 "Build output must be ignored by git and never tracked; `pangoloop task baseline` runs the commands of `[tasks]` on a\n"
                 "clean copy of the base and says which file a check changes or leaves behind.\n\n"
                 "A place `{{task.<name>}}` is filled from the task file and from `[tasks]` in `pangoloop.toml`; the places are\n"
                 "listed at the top of `pangoloop/example_templates.py` in the package. `pangoloop init` never\n"
                 "replaces a template that is here: edit them.\n\n"
                 "Git does NOT ignore this folder: templates are worth committing.\n")
