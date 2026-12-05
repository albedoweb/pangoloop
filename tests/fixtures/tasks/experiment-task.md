---
id: search-speed
type: experiment
title: Faster search over the large sample corpus
write_scope: [src/index/search/]
measure: "python3 bench/search.py --seeds {seeds}"
seeds_work: 30
seeds_held_out: 30
---

## Goal
Lower the median time of the search benchmark.

## Acceptance criteria
1. The median time on the held-out seeds drops by 10 percent or more.

## Constraints
The results must stay identical for every seed.
