# parallel-agent-merge-coordinator

Runs several coding agents on one repository at the same time and merges their work through a test gate. It answers one question: can their changes land together without breaking the repository, and if not, which two disagree?

![The merge board. A table lists seven agents with their state, a timeline, the files and functions they touched, and why three are held. Below are the conflicting pairs, the test runs and the events. The selected pair shows two changes side by side: one agent renames the function owner_of, the other adds a call to it.](docs/board.png)

*The optional board, showing the merge of seven branches that Claude agents wrote on this repository at the same time. This is a replay of the merge, recorded on a CI machine. Look at the last row: the agent on the left renames `owner_of`, and the one on the right starts to call it.*

```sh
uv run mergecoord board results/agents-run.jsonl --open
```

## Quickstart

Needs Python 3.12+, git 2.38+, [uv](https://docs.astral.sh/uv/) and any server that speaks the OpenAI chat completions API.

```sh
git clone https://github.com/Esoteriikos/parallel-agent-merge-coordinator
cd parallel-agent-merge-coordinator
uv sync
uv run mergecoord run ../your-repo --tasks tasks.json --base-url http://localhost:8000/v1 --model your-model
```

`tasks.json` names the base branch, the test command and the tasks. [examples/tasks.json](examples/tasks.json) shows the format. The API key is read from `OPENAI_API_KEY`; the base URL and model can also come from the environment, see [.env.example](.env.example).

Branches that already exist, from any agent or person, go through the same gate:

```sh
uv run mergecoord merge ../your-repo feature-a feature-b feature-c --base main --test "python -m pytest -q"
```

To watch, start the board in a second terminal. It follows the run as it happens, and opens finished ones too:

```sh
uv run mergecoord board ../your-repo --open
```

It shows each agent's state and timeline, the pairs that conflict with both changes side by side, every test run, and the command for each held task. It only reads, answers this machine only and needs no extra packages. The two commands it offers:

```sh
uv run mergecoord land ../your-repo task-id   # test it on the integration branch, and merge it if it passes
uv run mergecoord drop ../your-repo task-id   # delete its branch and worktree, and print how to bring it back
```

`run` does this:

1. It runs your tests on the base branch, and stops if they fail.
2. It gives each task a git worktree and a `task/<id>` branch.
3. It runs the agents side by side. An edit that does not apply, or that fails the tests, goes back to the model for another try.
4. It predicts conflicts from the code, picks the tasks that can land together, and tests them as one batch.
5. It moves the `integration` branch only to commits whose full test run passed.

Your base branch and working copy are not changed. An existing task or integration branch is kept unless you pass `--reset`. The test command executes what the agents wrote, so run it in a container when you do not trust the model or the tasks.

The report names each held task, its partner and the reason. This is from seven Claude agents that worked on this repository at the same time (symbol lists left out):

```text
merged  rename-owner-of        merge_coordinator/scan.py, tests/test_scan.py
HELD    symbols-in-range       merge_coordinator/scan.py, tests/test_describe_line.py
        reference conflict with rename-owner-of: one task uses what the other removed or changed the arguments of
          - rename-owner-of removed merge_coordinator.scan::owner_of, symbols-in-range uses it
```

## Results

All numbers are from GitHub-hosted 4-core Linux runners with Python 3.13, at commit `3ff3ea2`. Full tables, method and settings are in [docs/writeup.md](docs/writeup.md).

**Seven real agents at once.** Seven Claude Sonnet agents each did one task on this repository, without knowing of the others. Git merges all seven branches without a conflict, and the result fails the tests.

| Method | Landed | Result passes the tests | Test runs |
| --- | --- | --- | --- |
| Baseline: git merge | 7 | no | 0 |
| Baseline: git merge, tests after each | 6 | yes | 7 |
| This project, `--on-structural merge` | 6 | yes | 2 |

It finds the broken pair before running a test, and names it. By default it also holds two tasks for review because they edited the same function as another task. Command: `python scripts/measure_agents.py 6e3f53e`, data: [results/agents.json](results/agents.json).

**Conflicts stopped.** Fifteen pairs of changes that cannot land together, written for this comparison. Git or a test catches seven of them, and nothing but reading the code catches the rest.

| Method | Stopped, of 15 | Time per pair |
| --- | --- | --- |
| Baseline: git merge | 3 | 0.003 s |
| Baseline: git merge, then tests | 7 | 0.124 s |
| This project | 13 | 0.141 s |

Command: `python scripts/measure_detection.py --repeats 5`, workload: [tests/pairs.py](tests/pairs.py), data: [results/detection.json](results/detection.json).

**Real projects.** 1,508 pairs of nearby changes from eight open-source Python projects, replayed as if two agents had made them at once. All of them landed upstream, and the tool lets 98.5% through. Command: `python scripts/measure_history.py ../history/* --commits 100`, data: [results/history.json](results/history.json).

**Fewer test runs, nothing broken let in.** Generated repositories with sixteen task branches, some of which conflict or fail, 20 repositories per row. The baseline tests one batch and halves it on failure, as merge queues do.

| Troubles among 16 tasks | Test runs, halving | Test runs, this project | Broken landed, halving | Broken landed, this project |
| --- | --- | --- | --- | --- |
| 1 | 5.4 | 3.7 | 2 | 0 |
| 2 | 7.6 | 5.55 | 3 | 0 |
| 4 | 13.35 | 12.55 | 7 | 0 |

These runs include the ones that find and name the partner of each held task. Command: `python scripts/measure_queue.py --seeds 20`, data: [results/queue.json](results/queue.json).

**Large repository, many agents.** 64 agents at once on Django 5.2, 2,818 Python files. All 64 changes landed with 2 test runs, and comparing every pair took 1.2 s. Command: `python scripts/measure_load.py ../django`, data: [results/load.json](results/load.json).

**A small open model, end to end.** `qwen2.5-coder:7b` on the runner's CPU did seven tasks, four landed, and the integration branch passes the tests. Command: `python scripts/live_run.py --base-url http://localhost:11434/v1 --model qwen2.5-coder:7b`, data: [results/live-run.json](results/live-run.json).

## Design

The hard problem is the conflict git cannot see. Git compares lines, so a rename merges cleanly next to a new caller of the old name. So do two edits to different lines of one function.

- **Textual check:** `git merge-tree` merges two commits in memory, without a checkout.
- **Same-code check:** both versions of each changed file are parsed, and every function, class and module-level name is compared. Two tasks that changed the same one in different ways conflict. Comments, docstrings and formatting do not count.
- **Call-graph check:** what one task removed, or changed the arguments of, is compared with what the other newly uses. Imports, aliases, relative imports and shadowed names are followed.
- **Planner:** predicted conflicts form a graph over the tasks. The planner drops the fewest tasks that settle it and tests the rest as one batch.
- **When a batch fails:** the tasks whose files the failure names are set aside first, then those that depend on each other, then a binary search finds the task that turned the tests red.
- **Failures:** a failing run is repeated before a task is held for it, so a flaky test holds nobody. A crashed or hung agent costs only its own task. A run that was killed leaves `integration` at a tested commit, and the same command can be given again.

Choices rejected:

- **Asking the model for whole files.** A 7B model dropped functions it was not asked to touch, and one of seven tasks landed. With search-and-replace edits and retries, four do.
- **Testing after every merge.** It costs a run per task even when nothing is wrong. One batch costs one.
- **Holding tasks that merely depend on each other.** Most such pairs are fine. They are used to look in the right place first when tests fail.
- **Deciding by changed lines.** A new method would then conflict with every edit to its class.

## Licence

MIT, see [LICENSE](LICENSE).
