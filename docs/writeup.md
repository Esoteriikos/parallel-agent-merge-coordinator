# Merging the work of several coding agents

## Question

Several agents can edit one repository at once if each has its own branch. The trouble starts at the merge. Can we tell which changes cannot live together before they land, and how few test runs does it take?

## What goes wrong

Git compares lines. These merge without a conflict and leave the code broken:

- One task renames a function, another adds a caller of the old name.
- One task makes an argument required, another adds a call without it.
- One task tidies an unused import, another starts to use it.
- Two tasks fix the same bug at different lines of one function, and the fix is applied twice.

Tests catch some of these, after the merge, if a test covers the place. They also do not say which two changes disagree.

## Design

**Predict.** Every task's changed Python files are parsed before and after. Each function, method, class, constant and import has a name such as `shop::Stock.find`. For each task the tool records which names are gone, which take different arguments, which have a new body, and which its new code refers to. Then every pair of tasks is compared:

| Finding | Meaning | Effect |
| --- | --- | --- |
| Textual | `git merge-tree` reports a conflict, and still does against the integration branch | hold |
| Structural | both changed the same name in different ways | hold, or with `--on-structural merge` let the tests decide |
| Reference | one newly uses what the other removed, or calls it in a way that no longer fits | hold |
| Dependency | one uses what the other changed | none, but looked at first when tests fail |

Only changed files are read, so the cost does not depend on the size of the repository. Code that cannot be judged is not: star imports, a module `__getattr__`, calls with `*args`, decorated functions.

**Choose.** Predicted conflicts form a graph over the tasks. The tool repeatedly drops the task with the most conflicts, then takes back any whose partners all went. One rename that breaks three others costs one task, not three.

**Test.** The rest is merged in memory, one after another, and the last commit is tested. If it passes, all land for one test run. If it fails:

1. Tasks whose files the failure output names are set aside, and the others are tested without them.
2. Otherwise tasks that depend on each other are separated.
3. Otherwise a binary search over the merged sequence finds the first task that turns the tests red. Those before it land, those after it go on.

A task about to be held has its failing run repeated, twice by default. One pass means the test is flaky, and the task lands. Then the tool names the partner: it tests the task alone, with its suspected partners, and if needed searches the landed ones.

**The invariant.** The integration branch only moves to a commit whose full test run passed. A run killed at any point leaves it at such a commit.

## Results

GitHub-hosted 4-core Linux runners, Python 3.13, git 2.56, commit `3ff3ea2`. `.github/workflows/measure.yml` runs every command.

### Seven real agents

Seven Claude Sonnet agents each got one task on this repository and a worktree of its own, at the same time. None was told about the others. Their patches are in `results/agent-branches`, and the numbers in `results/agents.json`.

| Method | Landed | Held | Passes the tests | Test runs |
| --- | --- | --- | --- | --- |
| git merge | 7 | 0 | no | 0 |
| git merge, tests after each | 6 | 1 | yes | 7 |
| This project | 4 | 3 | yes | 1 |
| This project, `--on-structural merge` | 6 | 1 | yes | 2 |

Test runs do not count the check of the base branch, and no method repeats failing runs here.

One agent renamed `owner_of`. Another, at the same time, wrote a function that calls it. Git merged both. The tool reported the pair from the code alone. The other two held tasks edited a function that a landed task had also edited. The tests pass with both edits, so `--on-structural merge` lands them.

### Which conflicts each method stops

22 pairs of changes to a small shop module, written for this comparison. Every side passes the tests alone. Whether a pair conflicts is decided by running a check of what both tasks asked for on the merged tree, which no method sees. Data: `results/detection.json`.

| Method | Conflicts stopped, of 15 | Compatible pairs held, of 7 |
| --- | --- | --- |
| git merge | 3 | 0 |
| git merge, then tests | 7 | 0 |
| This project | 13 | 1 |
| without the same-code check | 10 | 0 |
| without the call-graph check | 10 | 1 |
| without the tests | 11 | 1 |
| comparing by line instead of by name | 13 | 2 |

| Kind of conflict | Pairs | git merge | git, then tests | This project |
| --- | --- | --- | --- | --- |
| Same lines | 3 | 3 | 3 | 3 |
| Different functions, a test covers it | 4 | 0 | 4 | 4 |
| Same function, no test covers it | 3 | 0 | 0 | 3 |
| Different functions, no test covers it | 5 | 0 | 0 | 3 |

Median time per pair: 0.003 s for the textual merge, 0.016 s for the prediction, 0.122 s for the test run of this small suite.

### Changes from real projects

The last 100 changes to Python files in each of attrs, boltons, click, flask, httpx, jinja, more-itertools and requests. Each was paired with the three that followed and replayed on one base, as if two agents had made them at once. Pairs where the later change does not apply to the base were left out. The projects kept both changes, so each hold is one a person would have waved through. Data: `results/history.json`.

| Pairs | Sharing a file | Held | By the same-code check | By the call-graph check |
| --- | --- | --- | --- | --- |
| 1,508 | 493 | 23 (1.5%) | 22 | 2 |

One pair was held by both checks.

### Test runs

Sixteen task branches in a generated repository, with a number of troubles among them: a rename that breaks two callers, a change of behaviour that breaks one, a link that no name shows, a task that fails by itself, or a harmless dependency. 20 repositories per row, reruns off. Data: `results/queue.json`.

| Method | 0 troubles | 1 | 2 | 4 | Broken pairs or tasks landed |
| --- | --- | --- | --- | --- | --- |
| One at a time | 16 | 16 | 16 | 16 | 12 |
| Batch, halved on failure | 1 | 5.4 | 7.6 | 13.35 | 12 |
| This project | 1 | 3.7 | 5.55 | 12.55 | 0 |
| without naming partners | 1 | 1.65 | 2.45 | 5.3 | 0 |
| without prediction | 1 | 4.75 | 7.9 | 17.25 | 12 |
| without failure output | 1 | 5.25 | 8.6 | 18 | 0 |
| without suspects | 1 | 4.3 | 6.7 | 14.75 | 0 |
| no hints and no naming, search | 1 | 4.2 | 6.2 | 12.05 | 0 |
| no hints and no naming, halving | 1 | 4.65 | 6.5 | 11.45 | 0 |

The broken work the baselines let in is a caller of a renamed function that no test covers. The baselines do not name partners, so "without naming partners" is the like-for-like row. Choosing which task to drop matters for how much lands: without it, 1,162 tasks land across the 80 repositories instead of 1,170, the most possible.

### Flaky tests

Sixteen good tasks and one test that fails at random, 40 queues per row. Data: `results/flaky.json`.

| Failure rate | Held for nothing, no reruns | one rerun | two reruns (default) | Test runs, no reruns | two reruns |
| --- | --- | --- | --- | --- | --- |
| 5% | 2 of 640 | 0 | 0 | 1.45 | 1.25 |
| 10% | 4 of 640 | 0 | 0 | 1.9 | 1.5 |
| 20% | 5 of 640 | 1 | 0 | 2.05 | 1.73 |

Reruns save test runs here, because a flaky failure no longer starts a search.

### Load

Django 5.2, 6,885 files and 488,009 lines of Python. Each task adds a function to a different module. The agents are HTTP requests to a local endpoint that answers after 5 s, and the test command does nothing, so what remains is this tool. Data: `results/load.json`.

| Agents at once | Landed | Agent phase | Comparing all pairs | Everything else | Test runs |
| --- | --- | --- | --- | --- | --- |
| 8 | 8 | 5.9 s | 0.08 s | 9.7 s | 2 |
| 16 | 16 | 6.8 s | 0.27 s | 14.1 s | 2 |
| 32 | 32 | 9.2 s | 0.63 s | 23.9 s | 2 |
| 64 | 64 | 13.8 s | 1.19 s | 42.9 s | 2 |

One of the two test runs is the check of the base branch.

Most of the remaining time is git writing 6,885 files into each worktree.

### A small open model

`qwen2.5-coder:7b`, served by Ollama on the runner's CPU, seven tasks on the small test repository. Data: `results/live-run.json`.

| Task | Tries | Outcome |
| --- | --- | --- |
| discount-validate | 1 | landed |
| discount-round | 1 | landed |
| rename-total | 3 | held: its own tests fail, a caller was not renamed |
| report-total | 3 | held: its own tests fail, it uses an attribute that does not exist |
| subtract-comment | 1 | landed |
| subtract-abs | 1 | held: textual conflict with subtract-comment |
| multiply | 1 | landed |

The integration branch passes the tests.

The first version asked for whole files. The model left out functions it had not been asked to change and dropped the last newline, so every task edited the same last line, and one task landed (`results/live-run-whole-files.json`). The model now names only the lines to replace, and gets up to three tries.

## What was rejected

- **Whole files from the model:** see above.
- **Testing after every merge:** a run per task even when nothing is wrong.
- **Deciding by changed lines:** it held a task because another agent had added a method to the same class.
- **Holding tasks that depend on each other:** in the real history 87 of 1,508 pairs do, and all of them landed.
- **Rerunning every failure:** only a failure that is about to hold a task is repeated.

## Reproduce

```sh
uv run python scripts/measure_agents.py 6e3f53e
uv run python scripts/measure_detection.py --repeats 5
uv run python scripts/measure_queue.py --seeds 20
uv run python scripts/measure_failures.py --seeds 40
git clone --depth 1 --branch 5.2 https://github.com/django/django ../django
uv run python scripts/measure_load.py ../django
uv run python scripts/measure_history.py ../history/* --commits 100
uv run python scripts/live_run.py --base-url http://localhost:11434/v1 --model qwen2.5-coder:7b
```

`../history` holds clones of the eight projects. The exact commits are in the result file.
