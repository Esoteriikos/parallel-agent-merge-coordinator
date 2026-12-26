"""Static scan of Python source: which function or class owns each line."""

from __future__ import annotations

import ast
from dataclasses import dataclass


@dataclass(frozen=True)
class Symbol:
    """A top-level or nested function or class, with the lines it spans (1-based, inclusive)."""

    qualname: str
    kind: str  # "function" or "class"
    start: int
    end: int

    def contains(self, line: int) -> bool:
        return self.start <= line <= self.end


def scan_source(source: str) -> list[Symbol]:
    """Return every function and class in ``source``, innermost listed after its parent.

    Unparsable source returns an empty list: the textual and behavioural checks still run.
    """
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    symbols: list[Symbol] = []

    def visit(node: ast.AST, prefix: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                qualname = f"{prefix}{child.name}"
                kind = "class" if isinstance(child, ast.ClassDef) else "function"
                start = child.lineno
                if child.decorator_list:
                    start = min(start, *(d.lineno for d in child.decorator_list))
                end = child.end_lineno or child.lineno
                symbols.append(Symbol(qualname, kind, start, end))
                visit(child, qualname + ".")
            else:
                visit(child, prefix)

    visit(tree, "")
    return symbols


def owner_of(symbols: list[Symbol], line: int) -> Symbol | None:
    """The innermost symbol containing ``line``, or None for module-level code."""
    best: Symbol | None = None
    for symbol in symbols:
        if not symbol.contains(line):
            continue
        if best is None or symbol.end - symbol.start < best.end - best.start:
            best = symbol
    return best


def owners_of_range(symbols: list[Symbol], start: int, end: int) -> set[str]:
    """Qualified names of the innermost symbols covering any line in [start, end]."""
    found: set[str] = set()
    for line in range(start, max(start, end) + 1):
        owner = owner_of(symbols, line)
        if owner is not None:
            found.add(owner.qualname)
    return found


def is_python(path: str) -> bool:
    return path.endswith(".py")
