---
id: evaluate
revision: 1
type: code
title: calc.evaluate reads a sum or a difference from text
depends_on: [addtext]
write_scope: [calc.py]
new_tests: ["test_{id}.py"]
read_also: [test_calc.py]
budget_usd: 2.0
limit_minutes: 45
---

## Goal
After this task `calc.evaluate(text)` returns the value of a text such as `2 + 3` or `7 - 10`, and refuses any other text
with a `ValueError` that has a fixed message. `calc.subtract(a, b)` is added and returns `a - b`.

## Today
This card is not worked before `addtext` has merged; the state described is the tip at that time. `calc.py` then holds
`add(a, b)`, which raises `TypeError` with the message `add needs numbers, got <type name>` for a value that is not an
`int` or a `float` (ordered by the card `addtext`; no line numbers are stated because that task's coder chooses them).
There is no `subtract` and no `evaluate`. `test_calc.py` holds `test_add`.

Must not change: `add` and its message from `addtext`, `test_calc.py`, and `test_addtext.py`.

## The rule
`evaluate(text)` follows this list in order; the first step that applies decides:
1. Split `text` at every single space character. If the result does not have exactly three parts, or the middle part is
   not `+` or `-`, raise `ValueError('cannot read: ' + text)`.
2. A part is a number when it matches `-?[0-9]+(\.[0-9]+)?`. If the first part is not a number, raise
   `ValueError('not a number: ' + that part)`. Then the same for the third part.
3. A part with a `.` becomes a `float`, any other part an `int`. For `+` return `add(first, second)`, for `-` return
   `subtract(first, second)`.

## Acceptance criteria
1. `evaluate('2 + 3')` is `5`, `evaluate('2.5 + 1')` is `3.5`, `evaluate('-2 + 3')` is `1` and `evaluate('7 - 10')` is `-3`.
   Fails today: `evaluate` does not exist (the test reaches it as `calc.evaluate`, so the base fails at the assertion).
2. `calc.subtract(7, 10)` is `-3`. Fails today: `subtract` does not exist.
3. `evaluate('2 + x')` raises `ValueError` with the message `not a number: x`, and `evaluate('a + b')` raises with
   `not a number: a`, the first part, not the third. Neither raises `TypeError`. Fails today: `evaluate` does not exist.
4. `evaluate('2 +')` raises `ValueError` with `cannot read: 2 +`; `evaluate('2 * 3')` with `cannot read: 2 * 3`;
   `evaluate('2 * x')` with `cannot read: 2 * x` (step 1 decides before step 2); `evaluate('2  + 3')`, with two spaces,
   with `cannot read: 2  + 3`. Fails today: `evaluate` does not exist.

The tests go in `test_evaluate.py`, which is new, and call `calc.evaluate` and `calc.subtract` directly.

## Constraints
The project's checks stay green. No existing test is deleted or weakened.

## Notes
The expected values above were computed by running a scratch version of the rule on the base plus the change of
`addtext`; the code the task adds was not run by the card's author in the project itself. Reading fixed in revision 1:
a trailing space (`'2 + 3 '`) is a split into four parts and so `cannot read`; the result of `1.5 - 0.5` is the float `1.0`.
