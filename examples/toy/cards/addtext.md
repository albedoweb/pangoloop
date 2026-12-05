---
id: addtext
revision: 1
type: code
title: add refuses a value that is not a number
depends_on: []
write_scope: [calc.py]
new_tests: ["test_{id}.py"]
read_also: [test_calc.py]
budget_usd: 1.0
limit_minutes: 30
---

## Goal
After this task `calc.add(a, b)` raises `TypeError` with a fixed message when `a` or `b` is not an `int` or a `float`, and
returns what it returns now for numbers. Today a text argument is joined instead of refused.

## Today
`calc.py` holds one function, `add(a, b)`, whose body is `return a + b`. Printed on the base commit:

```
add('2', '3')    returns '23'
add(None, 1)     TypeError: unsupported operand type(s) for +: 'NoneType' and 'int'
add('x', None)   TypeError: can only concatenate str (not "NoneType") to str
add(True, 1)     returns 2
add(2.5, 1)      returns 3.5
```

`test_calc.py` has one test, `test_add`, which asserts `add(2, 3) == 5`.

Must not change: the result of `add` for any two `int` or `float` values, a `bool` counting as an `int` (`add(True, 1)`
stays `2`), and `test_calc.py`.

## Acceptance criteria
1. `add('2', '3')` raises `TypeError` whose message is exactly `add needs numbers, got str`. Fails today: it returns `'23'`.
2. `add(None, 1)` raises `TypeError` whose message is exactly `add needs numbers, got NoneType`. Fails today: the message
   is Python's own, `unsupported operand type(s) for +: 'NoneType' and 'int'`.
3. The message names the first argument, in the order `a`, `b`, that is not an `int` or a `float`: `add('x', None)` raises
   with `add needs numbers, got str`, not `got NoneType`. Fails today: the message is Python's own.

The tests of all three go in `test_addtext.py`, which is new, and call `calc.add` directly.

## Constraints
The project's checks stay green. No existing test is deleted or weakened. `add` keeps its name and its two parameters.

## Notes
Reading fixed in revision 1: the type test is `isinstance(value, (int, float))`, so a `bool` is a number; the error is
raised for the first bad argument only, never for both. The file is named `test_addtext.py` and the id has no dash because
the test runner collects only file names that are valid module names.
