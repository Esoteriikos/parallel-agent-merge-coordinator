# Merging the work of several coding agents

## Question

Several agents can edit one repository at once if each has its own branch. The trouble starts at the merge. Can we tell, before anything lands, which changes cannot live together?

## Method so far

Seventeen pairs of changes to a small shop module, in `tests/pairs.py`. Twelve cannot land together and five can. Every side passes the tests alone, which `tests/test_pairs.py` verifies. The answer for each pair comes from running a check of what both tasks asked for on the merged tree. No method sees that check.

## Results so far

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

The pairs were written for this comparison. They show which kinds of conflict each method reaches, not how often each kind occurs in real work.

## Where it loses

- Conflicts between different functions that no test covers get through.
- Harmless edits to the same function are held for a person to look at: two of the five compatible pairs.
- The same-function check reads Python only. Other languages get the textual and test checks.
- Two tasks that edit module-level code at different lines are left to the tests.
- Tasks are tried in file order, and a held task is not retried.
- Each agent makes one request and gets no test feedback. It sees the files its description points to, cut at 40,000 characters each.
- Every merge runs the whole test suite, so a slow suite makes a slow queue.
