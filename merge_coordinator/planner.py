"""Compare tasks without running anything, and choose which ones to land together."""

from __future__ import annotations

from collections.abc import Hashable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from itertools import combinations
from pathlib import Path

from merge_coordinator import gitutil
from merge_coordinator.callgraph import Effect, changed_by_both, clashes, effect
from merge_coordinator.conflicts import (
    Change,
    ChangedSymbols,
    changed_symbols,
    merge_tree,
    read_change,
    structural_overlap,
)
from merge_coordinator.report import Conflict

TEXTUAL_REASON = "git cannot merge these files without conflict markers"


@dataclass(frozen=True)
class Policy:
    """Which parts of the design are active. The defaults are the tool; the rest is for ablation.

    ``structural`` and ``reference`` hold a task on that finding alone. ``choose`` drops the
    fewest tasks to resolve predicted conflicts, otherwise the earlier task wins. ``batch``
    tests many tasks in one run. When a batch fails, ``output`` sets aside the tasks whose
    files the failure names, ``suspects`` those that depend on each other, and ``search``
    looks for the task that turns the tests red by binary search. With none of them the
    batch is halved. ``explain`` spends test runs on naming the partner of a held task.
    """

    structural: bool = True
    reference: bool = True
    choose: bool = True
    batch: bool = True
    output: bool = True
    suspects: bool = True
    search: bool = True
    explain: bool = True


@dataclass
class Candidate:
    """A finished task: a commit on top of the base."""

    task_id: str
    commit: str
    expected_files: list[str] = field(default_factory=list)
    expected_symbols: list[str] = field(default_factory=list)


@dataclass
class Facts:
    candidate: Candidate
    change: Change
    symbols: ChangedSymbols  # by line, cosmetic changes included
    effect: Effect

    @property
    def task_id(self) -> str:
        return self.candidate.task_id

    @property
    def commit(self) -> str:
        return self.candidate.commit


def gather(repo: Path, base: str, candidates: list[Candidate], jobs: int = 4) -> list[Facts]:
    """Read and analyse every task's change."""

    def one(candidate: Candidate) -> Facts:
        # A branch cut from an older commit must not count what the base gained since.
        fork = gitutil.merge_base(repo, base, candidate.commit)
        change = read_change(repo, fork, candidate.commit)
        return Facts(candidate, change, changed_symbols(change), effect(change))

    with ThreadPoolExecutor(max_workers=jobs) as pool:
        return list(pool.map(one, candidates))


@dataclass
class Comparison:
    """What is known about pairs of tasks before any test runs."""

    conflicts: dict[frozenset[str], list[Conflict]] = field(default_factory=dict)
    suspicions: dict[frozenset[str], list[str]] = field(default_factory=dict)

    def between(self, a: str, b: str) -> list[Conflict]:
        return self.conflicts.get(frozenset((a, b)), [])

    def suspected(self, a: str, b: str) -> bool:
        return frozenset((a, b)) in self.suspicions


def same_code(a: Facts, b: Facts) -> list[str]:
    """``path::name`` of everything both tasks changed in different ways."""
    shared: list[str] = []
    for path in sorted(a.change.hunks.keys() & b.change.hunks.keys()):
        names = changed_by_both(a.effect, b.effect, path)
        if names is None:  # one side does not parse: fall back to the lines
            sides = [ChangedSymbols({path: f.symbols.by_file.get(path, set())}) for f in (a, b)]
            shared += structural_overlap(*sides)
        else:
            shared += [f"{path}::{name}" for name in names]
    return shared


def compare(repo: Path, facts: list[Facts]) -> Comparison:
    """Check every pair. Only pairs that share a file can conflict textually."""
    result = Comparison()
    for a, b in combinations(facts, 2):
        pair = frozenset((a.task_id, b.task_id))
        found: list[Conflict] = []
        if a.change.hunks.keys() & b.change.hunks.keys():
            merged = merge_tree(repo, a.commit, b.commit)
            if not merged.clean:
                files = merged.conflicted_files
                result.conflicts[pair] = [
                    Conflict("textual", b.task_id, a.task_id, files, TEXTUAL_REASON)
                ]
                continue  # the pair cannot land; more reasons would add nothing
        overlap = same_code(a, b)
        if overlap:
            why = "both tasks changed the same function, class or name"
            found.append(Conflict("structural", b.task_id, a.task_id, overlap, why))
        related = clashes(a.task_id, a.effect, b.task_id, b.effect)
        certain = [str(c) for c in related if c.certain]
        if certain:
            why = "one task uses what the other removed or changed the arguments of"
            found.append(Conflict("reference", b.task_id, a.task_id, certain, why))
        if found:
            result.conflicts[pair] = found
        suspicions = [str(c) for c in related if not c.certain]
        if suspicions:
            result.suspicions[pair] = suspicions
    return result


def fewest_to_drop[T: Hashable](items: list[T], edges: Iterable[frozenset[T]]) -> list[T]:
    """Items to leave out so that no edge joins two of the rest.

    Repeatedly drops the item with the most edges, the later one on a tie, then takes back
    any whose neighbours all went. Finding the true minimum is NP-hard; this is close on
    the small, sparse graphs tasks form.
    """
    neighbours: dict[T, set[T]] = {item: set() for item in items}
    for edge in edges:
        a, b = edge
        if a in neighbours and b in neighbours:
            neighbours[a].add(b)
            neighbours[b].add(a)
    position = {item: i for i, item in enumerate(items)}
    dropped: set[T] = set()

    def degree(item: T) -> int:
        return len(neighbours[item] - dropped)

    while True:
        worst = max(
            (i for i in items if i not in dropped),
            key=lambda i: (degree(i), position[i]),
            default=None,
        )
        if worst is None or degree(worst) == 0:
            break
        dropped.add(worst)
    for item in items:
        if item in dropped and neighbours[item] <= dropped:
            dropped.discard(item)
    return [item for item in items if item in dropped]
