# Writing a task card

For whoever writes a card for `pangoloop task` and `pangoloop queue`: a person, or a coordinator session and the subagents it gives the work to. Read it whole before you open the code. The file format and the commands are in `docs/SETUP.md` ("One task from a file"); this page is about what makes a card that goes through the stages without a return.

## What a card is for, and who reads it

A card is the complete order for one change. After you, nobody adds to it by word of mouth. Each of these reads the card alone, and none of them can ask you:

1. The readers (`task read`, `[readers]`). They do not do the task. They look for CONTRADICTION (one place forbids what another requires), TWO READINGS (two careful readers would do different work) and CANNOT BE MET (a rule that cannot be satisfied, or that rests on something the card never defines). A reader that ends with `VERDICT: RETURN` sends the card back; what else stops a card depends on `[queue] read_gate`.
2. The hidden-test writer. It writes a test for every numbered criterion before the code exists, from the card and the code as it is. It never sees your scratch files or the coder's later choices. Its tests are sealed, so the coder cannot read them.
3. The visible-test writer and the coder. They follow the card literally. The coder writes only inside `write_scope`.
4. The reviewer. It reads the diff against the card and answers with one `CARD:` line for each criterion, each "must not change" sentence and each test the card says is updated. A sentence the reviewer cannot judge is a finding.

**The readers check that the card agrees with itself. They do not check that it is true of the code.** Whether a function has the signature you wrote, whether today's output is what you printed, whether a test can build the data you describe: only you can check that, before you submit. A card that is merely plausible is the most expensive thing in the queue, because it costs a whole run before anybody learns it was wrong. Every instruction below comes back to this.

## Before you write

Do these first, in order. Most bad cards were written first and checked afterwards.

1. Read the code the change touches, on the branch the task will start from. Find the real functions, signatures and files, and how today's behaviour comes about. Find the tests of the same area and read one whole: it shows how a test there builds its data and which helpers exist.
2. Run the project's own checks (`[tasks] checks`) and see them pass. Then see today's behaviour yourself: a scratch script or scratch test in a copy, with the output kept for the card. Delete the scratch files afterwards. "The author believed" is not evidence; "printed on the base commit" is. What you could not see, say in your report to whoever asked, never in the card as a fact.
3. Decide the smallest change that reaches the goal, and what a test can observe of it: a named function with exact inputs and exact outputs. If the behaviour lives somewhere a test cannot reach (a page, a screen, a service), split it: the decision goes into a plain function a test can call, and the joining to the rest is described apart (see Criteria).
4. Follow the path end to end once. For "the button starts X with Y", read from the click to the function that makes X and confirm that Y arrives there. A sentence that agrees with itself can still order something the code cannot do, and the readers will not notice.
5. Compute every number, position and expected output the criteria state (see Data).
6. Search the existing tests for everything the change adds to, reorders, renames or enlarges (see Scope).
7. Write the card. Then read it as a hostile reader, run `pangoloop task check <file>` and use the list at the end.

If the task cannot be written without a decision that is not yours (what a user sees, a limit, the scope of a feature), do not decide it. Write what is settled and put the exact question, with the two or three possible answers, to whoever owns the decision. A card with an open point ("to be confirmed") is not a card: a reader returns it, or a coder settles it by guessing. A choice the code or an earlier decision already settles is yours; record it in Notes as "Reading fixed in revision N: ..." so the next reader sees it closed. Record a decision of the owner there too, with its date and his words.

## The fields

The header is a small subset of YAML (`task check` names the line of every fault). Unknown fields, a key given twice, a tab, and a bare value that contains a colon followed by a space are refused: put such a value in quotes.

- `id`: lowercase letters, digits and dashes, at most 60. The id often ends up in file names (see `new_tests`); if the project's test runner collects only names that are valid module names, choose an id without dashes.
- `seal`: `off` for a task with no sealed tests. Then the coder writes the tests itself, one for each criterion a test can pin, so write criteria a test can check; a `[measured]` or `[judged]` item gets no test. `pangoloop task plan <card>` shows the nodes and the route of each.
- `revision`: raise it by one on every change of the text, also a small one. The hidden tests are sealed for an id and a revision, and a returned or failed task takes a higher revision at once.
- `type`: `code` or `experiment`. `title`: one line that agrees with the Goal.
- `write_scope`: every file or folder the coder may change. Never the whole repository, never the hidden tests folder.
- `depends_on`: ids of cards that must be merged before this one is sealed. Never name a cancelled or returned card.
- `new_tests`: where the new visible test files go, with `{id}` for the id; replaces the project's `[tasks] new_tests`. The test writers write new files only, and the files they write are frozen for the coder.
- `tests_may_change`, `measure_paths`, `measure_minutes`: for a card with measured requirements. `measure_paths` are paths the result's diff may not touch (the measuring script and what it measures with); `tests_may_change` names existing tests the card may change or delete; `measure_minutes` limits one measured command (1 to 600, default 30). See `## Requirements` below and docs/REFERENCE.md.
- `keep_scenarios`: `true` keeps the acceptor's passing scenarios of the `[interface]` items as new test files (default `false`); needs `new_tests` places and `[tasks] checks`.
- `read_also`, `budget_usd`, `limit_minutes`, `ui`, `exclusive`, `tests_compile`: as in SETUP.md.

The body has `## Goal`, `## Acceptance criteria` and `## Constraints`, and may have `## Notes` and any other `## ` section; each reaches every worker and reader. A sound order: Goal, Today, a section named for what it holds when the task adds a rule or an API ("The rule", "API"), Acceptance criteria, Constraints, Notes. Do not use a heading that a plan splits at (`## Nodes`, `## Task statement`); `task check` refuses it. No line may be longer than the limit `task check` states (1200 characters; keep well under it, and break a long item into a lead line and indented continuation lines).

**Goal.** Say in the first sentence what will be true afterwards. The cause of the problem comes after it. A reader must be able to tell from the Goal alone whether a diff is the task or something else. State exceptions here if the criteria have any, and promise nothing the rule does not guarantee.

**Today.** How the code is now: file, function, what was printed, which tests pin the present state. Then one paragraph that starts "Must not change:" and says, concretely, what stays as it is. It binds the reviewer as hard as a criterion, so set each of its clauses against each criterion before you keep it. Write each thing that stays as its own sentence, because the reviewer answers one line for each.

**Requirements with numbers.** `## Requirements` may stand in place of `## Acceptance criteria`. An item may start with `[measured]`, `[interface]` or `[judged]`. A `[measured]` item has the continuation lines `command: `cmd``, `n: 200` and `band: 40..65`; the command's last output line must be `VALUE <number>`, and it gets `PANGOLOOP_SEED_BASE` and `PANGOLOOP_N`. The engine measures it (node `measured`), no test is written for it. An `[interface]` item is checked by an independent acceptor that has not seen the work: it writes a scenario from the item alone and observes the running product through the project's `acceptance_tools` (`pangoloop task observe`), so write the item as what a person sees or does, with the exact words and commands the product gives, not as a code detail; `task check` refuses it when the project names no tools. A `[judged]` item is only looked at and recorded for the owner; it never blocks the merge. `keep_scenarios: true` in the head keeps the passing scenarios as new test files in the `new_tests` places.

**Acceptance criteria.** Numbered `1.`, `2.`, `3.` in order (the numbering is checked); a continuation line belongs to its item. Two to five are usual. Each criterion:

- names the function it tests: file, name, full signature, and whether it exists today or the task adds it;
- gives the exact input and the exact output;
- says why it fails on today's code ("fails today because ..."). A criterion that passes today seals nothing: move it to "Must not change". (The engine itself needs only that at least one hidden test fails on the base, and checks the stated reason when the writer supplies `BASE-FAILURES.md`; a card whose every criterion fails for a stated reason is the one that gets a precise test for each.)
- is decided by a test a machine can run, from outside the code, through names the card gives.

Some criteria cannot have a hidden test: one the project's own checks already decide (the whole suite passes), or one that needs a comparison with the base or a tool the tests do not have. The hidden-test writer lists such a criterion as `NOT TESTED: <n> | <reason>` and the reader of the tests accepts reasons of those two kinds only. So say in the criterion which kind it is and give the exact command a person or the final checks run. A criterion that fits neither kind, such as a look or a feel, is CANNOT BE MET; leave it out of the numbered list, or turn it into one that fits.

Everything a Constraint or a Note demands as an outcome ("saved files still load") must be a numbered criterion with a test, or a plain statement the review can read in the diff. A demand with no way to check it is CANNOT BE MET.

The joining of tested functions to the rest of the program, the documents to update and the places that need a new arm are real work but not criteria. Put them in a section of their own (for example `## Wiring`) and say there, in one sentence, that no test is written for it and the review reads the diff. Text the card marks as not a criterion is not judged as one.

**Constraints.** Short: checks stay green, no test deleted or weakened, the project's standing rules where they apply.

**Notes.** Test data, the exact names the task adds, existing assertions that change, readings fixed, decisions with dates. Notes are read as closely as criteria. When you change a criterion, reread the title, the Goal and every Note, and correct what no longer holds.

## Data

- The card holds the data. Write every input and every expected value so that a test can be built from the card alone. A pointer to a tool, a file or its output is evidence of how you computed it, never the definition: the test writer cannot open it.
- Compute, never count by hand. Run the real code (or a scratch version of the rule) and paste what it printed. Say in the card what was run on today's code and what could only be derived because it needs the code the task adds.
- Check that the setup you name can build the data. A helper must exist in the file you name, a fixture must be of the version the criterion speaks about, a value must be one the code can produce (a card whose test data needed a value the code never produces was unworkable), and a count must agree with every other number in the card.
- When a criterion separates two readings of a rule, compute both results and state both, and check that no tie-break makes the two land on the same answer: such a case separates nothing, and another input is needed.
- Copy how an existing test of the area builds its data and reads its results instead of guessing field names. A guessed fixture costs a wrong number in the card.
- Write lists out. "Each of the modes", "the others", "all predecessors" stop being true the day one more appears: name the items and say what is outside.
- Give every vague word a definition or remove it: "best", "about", "enough", "as needed", "near", "the caller". If a rule has cases, enumerate them.
- A rule with several conditions is written once, as one ordered list in one place ("1. if ... 2. else if ... 3. otherwise unchanged"), and every criterion is a consequence of that list. Two prose descriptions of one rule in two places will disagree.

## Scope

`write_scope` is checked: a worker's change outside it is called back, and a change to a test outside it that breaks ends in a failed final check. A scope cannot be widened during a run.

- List every file any sentence of the card tells the coder to touch: sources, each existing test whose assertion changes, documents. New visible tests are placed by `new_tests`. Then read the sentences against the list and the list against the sentences; a file in one and not the other is a fault.
- Search the existing tests for what the change touches: ids or items inside a container and their order, exact texts, counts, size limits, exhaustive matches and per-kind tables that a new variant or a new kind breaks, tests that draw or build the same thing with default values and compare it whole. For each hit name the test, say what its assertion becomes, and put the file in the scope. A test that pins something the card must not change goes in "Must not change" by name instead.
- Say what each group of files gets when the kinds of work differ: the files that get the real work, those that get documentation, those that get only the neutral arm a compiler demands. Restrict only the group that is restricted. A sentence such as "every other file gets X only" or "and nothing else" over the whole scope is wrong sooner or later, because some criterion needs more than X in one of those files.
- Keep it as narrow as the task. Cards whose scopes meet wait for each other (`[queue] overlap`); a folder is right only when the task ranges over it.

## Tests the engine writes from the card

- Hidden tests are written before the code and must fail on the base. If a test needs a name the task adds, it must reach it in a way that fails at an assertion on the base and does not stop when the file loads; for a compiled language say plainly that a test that names what the task adds does not compile on the base, and that this counts (`tests_compile` in SETUP.md).
- When a criterion needs a test harness that is small or unusual (a stand-in for a browser, a fake clock, a fixture folder), name the one to use and what it offers and lacks. Never describe a test in terms of something the project cannot run.
- When a criterion names a test helper, open its file first and name the real file and function.
- Chance: when the task depends on a generator, say how a test finds its seeds (a stated range, searched as an existing test does) and include the boundary values.

## Chains

When cards run one after another (`depends_on`), the card is sealed and worked after its predecessors have merged. Describe the code as it will be then and say so in one sentence in Today ("This card is not worked before `<ids>` have merged; the state described is the tip at that time"). The queue tells the readers the same beside the card, so what a predecessor adds is not mistaken for a fault. Be definite where a predecessor's card orders a name, a signature or a table row; stay free of anything its coder chooses (line numbers, counts of rows). Name what the predecessors add and the card must keep in "Must not change". List the predecessors by id; do not depend on a card you expect to be cancelled. Cards that write the same files wait for each other anyway; `depends_on` states an order that the content needs, not one you merely prefer.

## Size

Split when a card needs more than about five criteria, when its criteria need unrelated data, when two parts could be accepted or returned separately, or when one part rests on a decision you do not yet have. Cut by what a test can observe, so that each card has its own criteria and its own scope, and make the second depend on the first only where it needs the first's code. A card that is small and exact costs less than a large card that is returned twice. `references/cutting-work.md` has the same rules for plans.

## Experiments

`type: experiment` adds `measure`, `seeds_work` and `seeds_held_out`. Write the measure command exactly and what it prints. Its last line must be `PANGOLOOP-OUTCOME: met` or `PANGOLOOP-OUTCOME: missed`, and it must not print its seeds. The command decides the outcome, so the target is a number or a formula the card states: when a variant is "in band", which setting is best when none is, the tie rules, what a missing result line means. Say where the report goes (`reports/<id>/REPORT.md`), what it must contain, and which defaults stay unchanged and how a run shows it. A target the owner has not given is marked as a proposal and reported to him as the open point. A miss is a result, not a failure; say what is wanted from one (the report only, or the change).

## Repairing a returned card

Read the readers' whole answers. Judge each item against the card and the code: right (the card is wrong, or ambiguous in a way that changes the work, or cannot be met) or not right (the reader misread, or both readings give the same code and tests). Repair each right item where the fault is, not with a remark in Notes; answer each other item in one Notes line and make its sentence plainer anyway. Then reread the whole card: a fix of one sentence often opens a contradiction beside it. Raise the revision. Leave a card that has passed its readers alone unless the fault would change what a coder does, since a new revision is read and sealed again.

## What makes a reader return a card

A "must not change" clause that a criterion changes; a rule stated twice in different words; a list hidden behind "each" or "the others"; a vague word, or a case the rule does not decide; a criterion that rests on a name, number or fixture that does not exist, or on a card not named in `depends_on`; a demand with no criterion and no way to check it; a file named in the text and missing from `write_scope`, or the reverse; a stale remark of an older revision; an open question.

## The last reading

Read the card once more from the title to the last Note, looking only for faults.

- Every criterion against every clause of "Must not change" and against the Goal: nothing forbids what a criterion does.
- Every criterion fails on today's code for the stated reason and can be written as a test from the card alone.
- Every name, signature, file, fixture, id and text exists as written today, or is defined in the card as new.
- Every number has a computed source; both readings of a separating case are stated.
- Every file a sentence tells the coder to touch is in `write_scope`; every existing test the change breaks is named.
- Every outcome a Constraint or Note demands has a criterion or can be read in the diff.
- No rule stated twice, no vague word, no open question, no stale remark; title, Goal, criteria and Notes tell one story.
- The revision is raised and `pangoloop task check <file>` prints `ok:`.

Two small cards in `examples/toy/cards/` (`addtext.md`, then `evaluate.md`, which depends on it) show the form on the toy calculator. Report to whoever asked, briefly: the id, revision and `ok:` line; the criteria; what you ran and what it printed; the existing tests added to the scope; each reading you fixed; each question left to the owner with its possible answers; and, plainly, what you did not verify.
