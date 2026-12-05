---
id: tokenizer-fix                 # required. lowercase letters, digits and dashes; starts with a letter; at most 60
revision: 1
type: code
title: Tokenizer and Stemmer must not break "index the word"
depends_on: []
write_scope:
  - src/index/text/
  - tests/index/
read_also: [docs/RULES.md]
budget_usd: 2.0
limit_minutes: 90
ui: false
exclusive: []
---

## Goal
The tokenizer and the stemmer keep indexing every word as before.

## Acceptance criteria
1. A word with a trailing comma is indexed without the comma.
2. A word with a leading quote does the same
   when it starts a line.
3. `python3 -m unittest` passes.

## Constraints
Do not change the public functions of the `index` package.

## Notes
The old behaviour is in `docs/RULES.md`.
