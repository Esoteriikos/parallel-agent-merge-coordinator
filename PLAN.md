# Plan: parallel-agent-merge-coordinator

From the roadmap in `Github_Updates/github-roadmap.md`. Standards in `Github_Updates/projects/STANDARDS.md`.

**Key features:** Task splitting, conflict detection before merge, test-gated merging

## Status

Level 2 numbers are recorded; one level 1 item is open. Updated 2026-12-26.

- Level 1: built and tested. The model agent is exercised against a local HTTP
  endpoint in the tests. Open: one run against a live model.
- Level 2: `results/detection.json` compares git merge, git merge plus tests,
  and this project on 17 labelled pairs. Open: the same comparison on changes
  taken from real repositories, since these pairs were written for the test.
- Next, level 3: choose tests by changed symbol, and follow callers of a
  changed function, which targets the conflicts every method now misses.

## The question

Can several coding agents work on one repository at the same time without
breaking it? Each agent gets its own task and its own git worktree. The
coordinator has to decide, before anything lands on the integration branch,
whether two agents' changes can live together.

## Baseline

Agents on separate branches, merged by hand with `git merge` in some order.
Git catches only textual overlap: two edits to the same lines. Everything
else merges cleanly, and the breakage shows up later when someone runs the
tests, if there are tests, or in production if there are not.

## The hard problem

Detecting the conflicts that git's textual merge misses, before merging:

- **Structural**: two tasks changed the same function or class, at different
  lines, so git merges them without complaint. Both edits may be correct on
  their own and wrong together.
- **Behavioural**: two tasks changed different code that depends on each
  other. One renames a function, the other adds a new caller of the old name.
  Every file merges cleanly and nothing is syntactically wrong; the tests
  fail only on the combined tree.

The coordinator checks all three kinds on every candidate merge, and when
one fails, names the pair of tasks that cannot coexist and why.

## Done means

- Level 1: one command takes a repository and a task list, runs a model agent
  per task in its own worktree, checks for all three kinds of conflict, merges
  the compatible tasks into an integration branch, and prints a report that
  names each conflicting pair and its kind. Tests use a fixture repository
  with planted conflicts and assert every one is caught. CI runs ruff and
  pytest.
- Level 2: on the fixture repo, count how many planted conflicts textual
  merge alone (the baseline) misses versus this coordinator, and the time
  each costs. Numbers in `results/` with the command that made them.
- Level 3: own design for the structural and behavioural checks, with tests
  showing each choice helps (for example, running only the tests that
  import a changed symbol instead of the whole suite).
- Level 4: failure and load tests (many tasks, flaky tests, agents that
  leave the tree broken), limits stated, write-up.

## Design (level 1)

- Package `merge_coordinator`, CLI `mergecoord`. Runtime dependencies: none
  outside the standard library and git. Python's `ast` does the structural
  scan; tree-sitter would add other languages and is deferred.
- **Splitter** (`splitter.py`): one worktree per task under
  `<repo>/.mergecoord/worktrees/<task-id>`, branch `task/<task-id>`, from the
  base branch. Expected files come from path-like tokens in the task
  description that match repository files; expected symbols from identifier
  tokens that match a static scan of top-level functions, classes and
  methods. The report compares expected with actually changed.
- **Agents** (`agents.py`): an agent posts the task and the expected files to
  `/chat/completions` on a configurable base URL and model, expects a JSON
  object of full-file contents back, writes them, and commits on the task
  branch. Edits outside the worktree or inside `.git` are refused before
  anything is written.
- **Conflict checks** (`conflicts.py`), pairwise over tasks:
  - textual: `git merge-tree --write-tree` of the two branches, no checkout;
  - structural: map each task's changed line ranges (`git diff -U0` against
    the base) to the enclosing function or class in both the old and new
    file, and intersect the two tasks' sets of (file, qualified name);
  - behavioural: run the repository's test command on the merged tree.
- **Merge queue** (`queue.py`): tasks enter in the given order. Each
  candidate is `integration + task`, built with `merge-tree` and
  `commit-tree` without touching the working copy, checked out into one
  integration worktree, and tested. Pass: the integration branch moves.
  Fail: the task is held, and the queue finds the partner by testing the
  task alone and then with each already-merged task.

## Decisions

- 2026-12-25: full-file contents instead of diffs as the agent output
  format. Models produce broken hunks often; full files always apply, and
  git computes the diff afterwards anyway.
- 2026-12-26: the only agent in the package is the OpenAI-compatible one. The
  agent that writes edits prepared in advance is test data and lives in
  `tests/prepared.py`.
- 2026-12-26: a task that changed the same function as a merged task is held
  even when the tests pass. The measurement supports this: all three such
  conflicts passed the tests. The cost is two harmless pairs held out of five.
- 2026-12-26: a pair that conflicts textually is not also reported as
  structural. The second line would tell the reader nothing new.
- 2026-12-26: existing task and integration branches stop the run unless
  `--reset` is given. They may hold work that exists nowhere else.
- 2026-12-26: the tests must pass on the base before any agent runs. A red
  suite cannot gate a merge, and agent calls cost money.
- 2026-12-26: published timings come from the CI runner, not the shared
  development machine. Under load there, the same `git worktree add` took
  between 5 and 17 seconds.
- 2026-12-26: a reply with no edits is an error, not an empty merge.
- 2026-12-25: behavioural check runs the whole test suite per candidate.
  Simple and correct; selecting tests by changed symbol is level 3 work.
- 2026-12-25: structural check uses `ast` and Python only. A repository in
  another language still gets the textual and behavioural checks.

Levels follow `STANDARDS.md`:

1. **Works**: one command runs the smallest honest version end to end.
2. **Measured**: compared with the obvious existing tool, numbers in README.
3. **Hard part**: own design for the difficult piece, with tests.
4. **Proven**: failure and load tests, limits, write-up.
