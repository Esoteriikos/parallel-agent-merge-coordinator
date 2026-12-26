# parallel-agent-merge-coordinator

Runs several coding agents on one repository at the same time and merges their work through a test gate. It answers one question: can their changes land together without breaking the repository, and if not, which two disagree?

## Quickstart

Needs Python 3.12+, git 2.38+, [uv](https://docs.astral.sh/uv/) and any server that speaks the OpenAI chat completions API.

```sh
git clone https://github.com/Esoteriikos/parallel-agent-merge-coordinator
cd parallel-agent-merge-coordinator
uv sync
uv run mergecoord run ../your-repo --tasks tasks.json --base-url http://localhost:8000/v1 --model your-model
```

`tasks.json` names the base branch, the test command and the tasks. [examples/tasks.json](examples/tasks.json) shows the format. The API key is read from `OPENAI_API_KEY`; the base URL and model can also come from the environment, see [.env.example](.env.example).

The command:

1. runs your tests on the base branch, and stops if they fail;
2. gives each task a git worktree and a `task/<id>` branch;
3. runs the agents, four at a time by default (`--jobs`);
4. merges the results one by one into the `integration` branch, only when the merged tree passes.

Your base branch and working copy are not changed. If a task or integration branch already exists, the command stops unless you pass `--reset`, which replaces it.

It then prints a report. This one is from the repository the tests use, with prepared changes that contain one conflict of each kind (symbol and file lists shortened):

```text
merged  discount-validate      calc.py
HELD    discount-round         calc.py
        structural conflict with discount-validate: both tasks changed the same function or class
          - calc.py::apply_discount
merged  rename-total           calc.py, tests/test_calc.py
HELD    report-total           report.py, tests/test_calc.py
        behavioural conflict with rename-total: each task passes the tests alone; the merged tree of the two fails them
          - ImportError: cannot import name 'total' from 'calc'
merged  subtract-comment       calc.py
HELD    subtract-abs           calc.py
        textual conflict with subtract-comment: git cannot merge these files without conflict markers
          - calc.py
merged  multiply               calc.py, tests/test_multiply.py

merged 4 of 7 tasks into integration; 3 held; 10 test runs
```

`--json report.json` writes everything, including the files and functions each task was expected to touch and the ones it did.

## Results

Seventeen pairs of changes, 12 that cannot land together and 5 that can. Each side passes the tests alone. Lower is better in every column.

| Method | Conflicts missed (of 12) | Compatible pairs stopped (of 5) | Time per pair |
| --- | --- | --- | --- |
| Baseline: git merge | 9 | 0 | 0.002 s |
| Baseline: git merge, then tests | 5 | 0 | 0.122 s |
| This project | 2 | 2 | 0.133 s |

Conflicts missed, by kind:

| Kind | Pairs | git merge | git merge, then tests | This project |
| --- | --- | --- | --- | --- |
| Same lines | 3 | 0 | 0 | 0 |
| Different functions, a test covers it | 4 | 4 | 0 | 0 |
| Same function, no test covers it | 3 | 3 | 3 | 0 |
| Different functions, no test covers it | 2 | 2 | 2 | 2 |

```sh
uv run python scripts/measure_detection.py --repeats 5
```

- **Source:** [results/detection.json](results/detection.json), commit `9b6a028`, median of 5 runs, on a 4-core GitHub-hosted Linux runner with Python 3.13.5 and git 2.56.1.
- **Data:** the pairs are in [tests/pairs.py](tests/pairs.py) and were written for this comparison. They show which kinds of conflict each method reaches, not how often each kind occurs in real work.
- **Ground truth:** for each pair, a check of what both tasks asked for runs on the merged tree. No method sees it.
- **Time:** the test suite here takes about 0.1 s. In a real repository the tests dominate, and the same-function check adds about 0.01 s.

## Design

The hard problem is the conflict git cannot see. Git compares lines, so two edits to different lines of one function merge cleanly. So does a rename next to a new caller of the old name. Three checks run before the integration branch moves:

- **Textual:** `git merge-tree` merges the two commits in memory, without a checkout.
- **Structural:** changed lines are mapped to the function or class that contains them, using Python's `ast` on both the old and new file. Two tasks that changed the same one conflict.
- **Behavioural:** the test command runs on the merged tree. On failure, the task is tested alone and then with each merged task, to name the partner.

Choices rejected:

- **Merging everything, then testing once.** It costs fewer test runs, but a failure does not say which tasks disagree, and the branch is broken until someone finds out.
- **Asking the model for diffs.** Models often get hunk headers wrong. Full file contents always apply, and git computes the diff.
- **Merging when the same function changed but tests pass.** This is available as `--on-structural merge`. Holding is the default because the three same-function conflicts above all passed the tests.

## Limits

- Conflicts between different functions that no test covers get through. The gate is as good as the test suite.
- Harmless edits to the same function are held for a person to look at. Two of the five compatible pairs above were.
- The same-function check reads Python only. Other languages get the textual and behavioural checks.
- Only functions and classes count. Two tasks that edit module-level code at different lines are left to the tests.
- Order matters: tasks are tried in file order, and a held task is not retried.
- Each agent makes one request and gets no test feedback. It sees the files its description points to, cut at 40,000 characters each.
- The test command runs code written by a model, with your permissions. Use a container for models or tasks you do not trust.
- Every merge runs the whole test suite, so a slow suite makes a slow queue.
