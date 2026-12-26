# Merging the work of several coding agents

## Question

Several agents can edit one repository at once if each has its own branch. The trouble starts at the merge. Can we tell, before anything lands, which changes cannot live together?

## Method

Seventeen pairs of changes to a small shop module, in `tests/pairs.py`. Twelve cannot land together and five can. Every side passes the tests alone, which `tests/test_pairs.py` verifies. The answer for each pair comes from running a check of what both tasks asked for on the merged tree. No method sees that check.

## Results

From `results/detection.json`, commit `9b6a028`, median of five runs on a 4-core GitHub-hosted Linux runner.

| Method | Conflicts missed, of 12 | Compatible pairs held, of 5 | Time per pair |
| --- | --- | --- | --- |
| git merge | 9 | 0 | 0.002 s |
| git merge, then tests | 5 | 0 | 0.122 s |
| This project | 2 | 2 | 0.133 s |

| Kind of conflict | Pairs | Missed by git | Missed by git and tests | Missed by this project |
| --- | --- | --- | --- | --- |
| Same lines | 3 | 0 | 0 | 0 |
| Different functions, a test covers it | 4 | 4 | 0 | 0 |
| Same function, no test covers it | 3 | 3 | 3 | 0 |
| Different functions, no test covers it | 2 | 2 | 2 | 2 |

The pairs were written for this comparison, a fixed number for each kind of conflict.
