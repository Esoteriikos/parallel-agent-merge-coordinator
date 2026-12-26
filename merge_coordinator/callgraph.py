"""Predict semantic conflicts from code: who removed or changed what the other now uses.

Every name bound at module level (functions, classes, methods, constants, imports) has a
reference ``module::name``. A task's *effect* lists the references it removed, the call
signatures and bodies it changed, and the references its new code uses. Two effects clash
when one task takes away something the other started to use.
"""

from __future__ import annotations

import ast
from collections import Counter
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from merge_coordinator.conflicts import Change, ChangedSymbols
from merge_coordinator.scan import is_python

FUNCTION = (ast.FunctionDef, ast.AsyncFunctionDef)
# Decorators known to leave the way a function is called unchanged.
TRANSPARENT = frozenset({"staticmethod", "classmethod", "abstractmethod", "override"})


# --- signatures --------------------------------------------------------------


@dataclass(frozen=True)
class Call:
    """How a reference is called. ``open`` calls use * or ** and are never judged."""

    positional: int = 0
    keywords: frozenset[str] = frozenset()
    open: bool = False


@dataclass(frozen=True)
class Signature:
    positional: tuple[str, ...]  # names, in order
    positional_only: int
    required: frozenset[str]
    keyword_only: frozenset[str]
    varargs: bool
    varkw: bool

    @classmethod
    def of(cls, node: ast.FunctionDef | ast.AsyncFunctionDef, *, bound: bool) -> Signature:
        args = node.args
        named = [a.arg for a in [*args.posonlyargs, *args.args]]
        without_default = named[: len(named) - len(args.defaults)]
        posonly = len(args.posonlyargs)
        if bound and named:  # self or cls is passed by Python, not by the caller
            without_default = [a for a in without_default if a != named[0]]
            named, posonly = named[1:], max(0, posonly - 1)
        needed = [
            a.arg for a, d in zip(args.kwonlyargs, args.kw_defaults, strict=True) if d is None
        ]
        return cls(
            tuple(named),
            posonly,
            frozenset(without_default) | frozenset(needed),
            frozenset(a.arg for a in args.kwonlyargs),
            args.vararg is not None,
            args.kwarg is not None,
        )

    def accepts(self, call: Call) -> bool:
        if call.open:
            return True
        if call.positional > len(self.positional) and not self.varargs:
            return False
        filled = set(self.positional[: call.positional])
        by_name = set(self.positional[self.positional_only :]) | self.keyword_only
        if call.keywords & filled or (call.keywords - by_name and not self.varkw):
            return False
        return self.required <= filled | call.keywords


# --- one module --------------------------------------------------------------


@dataclass(frozen=True)
class Use:
    """One mention of a reference, by the function or class that contains it."""

    ref: str  # "module::name", or "?.name" for an attribute of an unknown object
    call: Call | None
    owner: str


@dataclass
class Module:
    """What a source file binds at module level and what it refers to."""

    name: str
    bodies: dict[str, str] = field(default_factory=dict)  # name -> normalised source
    signatures: dict[str, Signature] = field(default_factory=dict)
    imports: dict[str, str] = field(default_factory=dict)  # local name -> reference
    uses: list[Use] = field(default_factory=list)
    dynamic: bool = False  # star imports or a module __getattr__: absence proves nothing


def module_name(path: str) -> str:
    parts = list(PurePosixPath(path).with_suffix("").parts)
    if parts and parts[0] in ("src", "lib"):
        parts = parts[1:]
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def parse_module(path: str, source: str | None) -> Module | None:
    """Analyse a file. None if it does not parse; an absent file is an empty module."""
    module = Module(module_name(path))
    if source is None:
        return module
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return None
    _bind(module, tree.body, path)
    _UseCollector(module, path).run(tree)
    return module


def _bind(module: Module, body: list[ast.stmt], path: str, prefix: str = "") -> None:
    """Record names bound by statements, including those inside if, try and with blocks."""
    for node in body:
        if isinstance(node, FUNCTION):
            _bind_function(module, node, prefix)
        elif isinstance(node, ast.ClassDef):
            header = [*node.bases, *node.keywords, *node.decorator_list]
            module.bodies[prefix + node.name] = " ".join(ast.dump(h) for h in header)
            _bind(module, node.body, path, f"{prefix}{node.name}.")
        elif isinstance(node, ast.Import | ast.ImportFrom):
            for local, target in _import_targets(node, path):
                if local == "*":
                    module.dynamic = True
                    continue
                module.bodies[prefix + local] = f"import {target}"
                if not prefix:
                    module.imports[local] = target
        elif isinstance(node, ast.Assign | ast.AnnAssign | ast.AugAssign):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if isinstance(node, ast.AnnAssign) and node.value is None and not prefix:
                continue
            for name in _stored(targets):
                module.bodies[prefix + name] = ast.dump(node)
        else:
            if isinstance(node, ast.For | ast.AsyncFor):
                for name in _stored([node.target]):
                    module.bodies[prefix + name] = ast.dump(node)
            for inner in ("body", "orelse", "finalbody"):
                _bind(module, getattr(node, inner, []), path, prefix)
            for handler in getattr(node, "handlers", []):
                _bind(module, handler.body, path, prefix)


def _bind_function(module: Module, node: ast.FunctionDef | ast.AsyncFunctionDef, prefix: str):
    name = prefix + node.name
    if name == "__getattr__":
        module.dynamic = True
    body = node.body
    if ast.get_docstring(node) is not None:
        body = body[1:]  # a docstring does not change behaviour
    parts = [node.args, *node.decorator_list, *body]
    module.bodies[name] = " ".join(ast.dump(part) for part in parts)
    module.signatures.pop(name, None)
    decorators = {ast.unparse(d).rsplit(".", 1)[-1] for d in node.decorator_list}
    if decorators <= TRANSPARENT:
        bound = bool(prefix) and "staticmethod" not in decorators
        module.signatures[name] = Signature.of(node, bound=bound)


def _stored(targets: list[ast.expr]) -> list[str]:
    return [
        n.id
        for target in targets
        for n in ast.walk(target)
        if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)
    ]


def _import_targets(node: ast.Import | ast.ImportFrom, path: str) -> list[tuple[str, str]]:
    """(local name, reference) pairs. A module reference has no ``::``."""
    if isinstance(node, ast.Import):
        return [
            (a.asname, a.name) if a.asname else (a.name.split(".")[0], a.name.split(".")[0])
            for a in node.names
        ]
    base = node.module or ""
    if node.level:
        package = module_name(path).split(".")
        if PurePosixPath(path).name != "__init__.py":
            package = package[:-1]
        package = package[: len(package) - (node.level - 1)]
        base = ".".join([*package, *([base] if base else [])])
    return [(a.asname or a.name, "*" if a.name == "*" else f"{base}::{a.name}") for a in node.names]


class _UseCollector(ast.NodeVisitor):
    """Collect uses, skipping names shadowed by arguments and local variables."""

    def __init__(self, module: Module, path: str) -> None:
        self.module = module
        self.path = path
        self.scopes: list[dict[str, str | None]] = []
        self.owner: list[str] = []
        self.classes: list[str] = []

    def run(self, tree: ast.Module) -> None:
        self.visit(tree)

    def _add(self, ref: str, call: Call | None) -> None:
        self.module.uses.append(Use(ref, call, ".".join(self.owner)))

    def _resolve(self, name: str) -> tuple[str | None, str | None]:
        """(binding in this module, reference it stands for); Nones when shadowed or unknown."""
        for scope in reversed(self.scopes):
            if name in scope:
                return None, scope[name]
        if name in self.module.imports:
            return f"{self.module.name}::{name}", self.module.imports[name]
        if name in self.module.bodies:
            ref = f"{self.module.name}::{name}"
            return ref, ref
        return None, None

    def _refer(self, node: ast.expr, call: Call | None) -> None:
        """Record what an expression like ``a.b.c`` refers to."""
        attributes: list[str] = []
        root = node
        while isinstance(root, ast.Attribute):
            attributes.insert(0, root.attr)
            root = root.value
        if not isinstance(root, ast.Name):
            self.visit(root)
            if attributes:
                self._add(f"?.{attributes[-1]}", call)
            return
        if root.id in ("self", "cls") and self.classes and len(attributes) == 1:
            self._add(f"{self.module.name}::{self.classes[-1]}.{attributes[0]}", call)
            return
        binding, target = self._resolve(root.id)
        if binding is not None and binding != target:
            self._add(binding, None)  # the import itself must still be there
        if target is None:
            if attributes:
                self._add(f"?.{attributes[-1]}", call)
            return
        if "::" in target:
            self._add(".".join([target, *attributes]), call)
            if attributes:  # Class.method also needs Class
                self._add(target, None)
        elif attributes:
            # A module path: every split point is a possible module::name.
            for i in range(len(attributes)):
                prefix = ".".join([target, *attributes[:i]])
                rest = ".".join(attributes[i:])
                self._add(f"{prefix}::{rest}", call)

    def visit_Name(self, node: ast.Name) -> None:
        if isinstance(node.ctx, ast.Load):
            self._refer(node, None)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        self._refer(node, None)

    def visit_Call(self, node: ast.Call) -> None:
        is_open = any(isinstance(a, ast.Starred) for a in node.args) or any(
            k.arg is None for k in node.keywords
        )
        keywords = frozenset(k.arg for k in node.keywords if k.arg)
        shape = Call(len(node.args), keywords, is_open)
        if isinstance(node.func, ast.Name | ast.Attribute):
            self._refer(node.func, shape)
        else:
            self.visit(node.func)
        for child in [*node.args, *node.keywords]:
            self.visit(child)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        for local, target in _import_targets(node, self.path):
            if local != "*":
                self._add(target, None)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        for child in [*node.decorator_list, *node.bases, *node.keywords]:
            self.visit(child)
        self.owner.append(node.name)
        self.classes.append(".".join([*self.classes[-1:], node.name]))
        for child in node.body:
            self.visit(child)
        self.classes.pop()
        self.owner.pop()

    def _function(self, node: ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda) -> None:
        for default in [*node.args.defaults, *(d for d in node.args.kw_defaults if d)]:
            self.visit(default)
        body = node.body if isinstance(node.body, list) else [node.body]
        scope: dict[str, str | None] = {
            n.arg: None for n in ast.walk(node.args) if isinstance(n, ast.arg)
        }
        self._locals(body, scope)
        self.scopes.append(scope)
        for child in body:
            self.visit(child)
        self.scopes.pop()

    def _locals(self, body: list, scope: dict[str, str | None]) -> None:
        stack = list(body)
        shared: set[str] = set()
        while stack:
            node = stack.pop()
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
                scope.setdefault(node.id, None)
            elif isinstance(node, ast.Global):
                shared.update(node.names)
            elif isinstance(node, ast.ExceptHandler) and node.name:
                scope.setdefault(node.name, None)
            elif isinstance(node, ast.Import | ast.ImportFrom):
                scope.update((k, v) for k, v in _import_targets(node, self.path) if k != "*")
                continue
            if isinstance(node, (*FUNCTION, ast.ClassDef)):
                scope[node.name] = None
                continue
            if not isinstance(node, ast.Lambda):
                stack.extend(ast.iter_child_nodes(node))
        for name in shared:
            scope.pop(name, None)

    def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        for decorator in node.decorator_list:
            self.visit(decorator)
        for annotated in ast.walk(node.args):
            if isinstance(annotated, ast.arg) and annotated.annotation:
                self.visit(annotated.annotation)
        if node.returns:
            self.visit(node.returns)
        self.owner.append(node.name)
        self._function(node)
        self.owner.pop()

    visit_AsyncFunctionDef = visit_FunctionDef  # noqa: N815 (ast API)

    def visit_Lambda(self, node: ast.Lambda) -> None:
        self._function(node)

    def _comprehension(self, node: ast.expr) -> None:
        scope: dict[str, str | None] = {}
        for generator in node.generators:
            scope.update(dict.fromkeys(_stored([generator.target])))
        self.scopes.append(scope)
        self.generic_visit(node)
        self.scopes.pop()

    visit_ListComp = visit_SetComp = visit_DictComp = visit_GeneratorExp = _comprehension


# --- one task ----------------------------------------------------------------


@dataclass
class Effect:
    """What a task did to the references of a repository, and which ones it now relies on."""

    removed: set[str] = field(default_factory=set)
    signatures: dict[str, tuple[Signature, Signature]] = field(default_factory=dict)
    changed: set[str] = field(default_factory=set)
    new_uses: set[Use] = field(default_factory=set)  # not there before
    touched_uses: set[Use] = field(default_factory=set)  # anywhere in code the task changed
    altered: dict[str, set[str]] = field(default_factory=dict)  # path -> names that now differ


def effect(change: Change) -> Effect:
    """What the changed Python files of a task did. Files that do not parse are skipped."""
    result = Effect()
    for path in filter(is_python, change.hunks):
        old = parse_module(path, change.old.get(path))
        new = parse_module(path, change.new.get(path))
        if old is None or new is None:
            continue
        _compare(result, old, new)
        names = {
            n for n in old.bodies.keys() | new.bodies if old.bodies.get(n) != new.bodies.get(n)
        }
        result.altered[path] = names
    return result


def without_cosmetic(symbols: ChangedSymbols, result: Effect) -> ChangedSymbols:
    """Drop functions where only comments, docstrings or formatting changed.

    Two tasks may both touch such a function: at most one of them changes what it does.
    """

    def related(a: str, b: str) -> bool:
        return a == b or a.startswith(b + ".") or b.startswith(a + ".")

    kept = {
        path: {n for n in names if any(related(n, m) for m in result.altered[path])}
        if path in result.altered
        else names
        for path, names in symbols.by_file.items()
    }
    return ChangedSymbols({p: n for p, n in kept.items() if n}, symbols.non_python_files)


def _compare(result: Effect, old: Module, new: Module) -> None:
    changed_here = {n for n in new.bodies if new.bodies[n] != old.bodies.get(n)}
    for name, body in old.bodies.items():
        ref = f"{old.name}::{name}"
        if name not in new.bodies:
            if not new.dynamic:
                result.removed.add(ref)
        elif new.bodies[name] != body:
            result.changed.add(ref)
            before, after = old.signatures.get(name), new.signatures.get(name)
            if before and after and before != after:
                result.signatures[ref] = (before, after)
    counts = Counter((u.ref, u.call) for u in old.uses)
    for use in new.uses:
        if counts[use.ref, use.call] > 0:
            counts[use.ref, use.call] -= 1
        else:
            result.new_uses.add(use)
        if use.owner in changed_here:
            result.touched_uses.add(use)
    result.touched_uses |= result.new_uses


# --- two tasks ---------------------------------------------------------------


@dataclass(frozen=True)
class Clash:
    """``user`` relies on ``ref``, which ``changer`` removed or altered."""

    certain: bool
    changer: str
    user: str
    ref: str
    reason: str

    def __str__(self) -> str:
        return f"{self.changer} {self.reason} {self.ref}, {self.user} uses it"


def clashes(name_a: str, a: Effect, name_b: str, b: Effect) -> list[Clash]:
    """Certain clashes first, then suspicions. Both directions are checked."""
    found: set[Clash] = set()
    for changer, one, user, other in ((name_a, a, name_b, b), (name_b, b, name_a, a)):
        for use in other.new_uses:
            if use.ref in one.removed and use.ref not in other.removed:
                found.add(Clash(True, changer, user, use.ref, "removed"))
                continue
            callee = use.ref
            if f"{callee}.__init__" in one.signatures:
                callee += ".__init__"
            if use.call and callee in one.signatures:
                before, after = one.signatures[callee]
                if before.accepts(use.call) and not after.accepts(use.call):
                    found.add(Clash(True, changer, user, callee, "changed the arguments of"))
        moved = one.changed | one.removed
        methods = {f"?.{ref.rsplit('.', 1)[-1]}": ref for ref in moved if "." in ref.split("::")[1]}
        for use in other.touched_uses:
            ref = use.ref if use.ref in moved else methods.get(use.ref)
            if ref:
                found.add(Clash(False, changer, user, ref, "changed"))
    certain = {(c.changer, c.user, c.ref) for c in found if c.certain}
    kept = [c for c in found if c.certain or (c.changer, c.user, c.ref) not in certain]
    return sorted(kept, key=lambda c: (not c.certain, c.ref, c.changer))
