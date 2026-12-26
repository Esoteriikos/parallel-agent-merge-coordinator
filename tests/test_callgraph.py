from __future__ import annotations

from pathlib import Path

import pytest

from merge_coordinator.callgraph import (
    Effect,
    _compare,
    changed_by_both,
    clashes,
    effect,
    parse_module,
)
from merge_coordinator.conflicts import read_change
from tests.fixture import make_fixture_repo

BASE = {
    "core.py": (
        "import os\n\nLIMIT = 3\n\n\ndef load(path, mode='r'):\n    return path, mode\n\n\n"
        "class Box:\n    def __init__(self, size):\n        self.size = size\n\n"
        "    def area(self):\n        return self.size\n"
    ),
    "app.py": "import core\n\n\ndef main():\n    return core.load('x')\n",
}


def changes(**files: str) -> Effect:
    """The effect of replacing files of BASE; ``app`` and ``core`` name app.py and core.py."""
    result = Effect()
    for stem, source in files.items():
        old = parse_module(f"{stem}.py", BASE.get(f"{stem}.py"))
        new = parse_module(f"{stem}.py", source)
        assert old and new
        _compare(result, old, new)
    return result


def certain(core: str, app: str) -> list[str]:
    a, b = changes(core=core), changes(app=app)
    forward = [c.ref for c in clashes("a", a, "b", b) if c.certain]
    assert forward == [c.ref for c in clashes("b", b, "a", a) if c.certain]  # order is no matter
    return forward


CORE, APP = BASE["core.py"], BASE["app.py"]
RENAMED = CORE.replace("def load(", "def read(")


@pytest.mark.parametrize(
    "new_code",
    [
        "\n\ndef more():\n    return core.load('y', 'w')\n",
        "\n\nfrom core import load\n",
        "\n\ndef more():\n    from core import load as fetch\n    return fetch('y', 'w')\n",
        "\n\nhandlers = {'load': core.load}\n",
    ],
)
def test_new_use_of_a_removed_function(new_code: str) -> None:
    assert certain(RENAMED, APP + new_code) == ["core::load"]


def test_uses_that_do_not_clash() -> None:
    # The old name still exists as an alias.
    assert certain(RENAMED + "\n\nload = read\n", APP + "\n\nx = core.load('y', 'w')\n") == []
    # A local variable that happens to have the same name.
    code = "\n\ndef more(load):\n    core = {}\n    return load(core.load)\n"
    assert certain(RENAMED, APP + code) == []
    # The use was there before, so the task that renamed it had to deal with it.
    assert certain(RENAMED, APP + "\n\nVERSION = 2\n") == []


@pytest.mark.parametrize(
    ("signature", "call", "breaks"),
    [
        ("path, mode", "core.load('y')", True),  # mode is now required
        ("path, mode", "core.load(path='y')", True),
        ("path", "core.load('y', 'w')", True),
        ("path, *, mode='r'", "core.load('y', 'w')", True),
        ("path, *, mode='r'", "core.load('y', mode='w')", False),
        ("path, flag, mode='r'", "core.load(*args)", False),
        ("path, mode='r', extra=None", "core.load('y', 'w')", False),
        ("file, mode='r'", "core.load(path='y')", True),
        ("*args, **kwargs", "core.load(path='y', mode='w')", False),
    ],
)
def test_changed_arguments(signature: str, call: str, breaks: bool) -> None:
    core = CORE.replace("path, mode='r'", signature, 1)
    result = certain(core, APP + f"\n\ndef more(args):\n    return {call}\n")
    assert result == (["core::load"] if breaks else [])


def test_constructor_arguments_and_methods() -> None:
    core = CORE.replace("self, size", "self, width, height")
    assert certain(core, APP + "\n\nbox = core.Box(3)\n") == ["core::Box.__init__"]
    # A method called on an unknown object is a suspicion, not a certainty.
    core = CORE.replace("return self.size\n", "return self.size**2\n")
    found = clashes(
        "a", changes(core=core), "b", changes(app=APP + "\n\ndef f(b):\n    b.area()\n")
    )
    assert [(c.certain, c.ref) for c in found] == [(False, "core::Box.area")]


def test_removed_import_still_needed_by_new_code() -> None:
    """One task tidies an unused import; the other starts using it. Git merges both."""
    tidy = changes(core=CORE.replace("import os\n", ""))
    user = changes(core=CORE + "\n\ndef exists(p):\n    return os.path.exists(p)\n")
    assert [c.ref for c in clashes("a", tidy, "b", user) if c.certain] == ["core::os"]


def test_docstrings_are_not_changes_and_dynamic_modules_are_not_judged() -> None:
    documented = CORE.replace("mode='r'):\n", "mode='r'):\n    '''Load it.'''\n")
    assert changes(core=documented).changed == set()
    assert (
        certain(RENAMED + "\n\ndef __getattr__(name):\n    return 1\n", APP + "\nx = core.load\n")
        == []
    )


def test_effect_reads_packages_and_relative_imports_from_git(tmp_path: Path) -> None:
    files = {
        "src/pkg/__init__.py": "from .core import load\n",
        "src/pkg/core.py": "def load(path):\n    return path\n",
        "src/pkg/cli.py": "",
    }
    renamed = {
        "src/pkg/__init__.py": "from .core import read\n",
        "src/pkg/core.py": "def read(path):\n    return path\n",
    }
    branches = {
        "rename": renamed,
        "relative": {"src/pkg/cli.py": "from .core import load\n\nload('x')\n"},
        "package": {"src/pkg/cli.py": "import pkg\n\npkg.load('x')\n"},
        "broken": {"src/pkg/cli.py": "def (:\n"},
    }
    repo = make_fixture_repo(tmp_path / "repo", branches, files)
    rename = effect(read_change(repo, "main", "task/rename"))
    found = {}
    for name in ("relative", "package", "broken"):
        other = effect(read_change(repo, "main", f"task/{name}"))
        found[name] = [c.ref for c in clashes("a", rename, "b", other) if c.certain]
    assert found == {"relative": ["pkg.core::load"], "package": ["pkg::load"], "broken": []}


def test_changed_by_both(tmp_path: Path) -> None:
    source = (
        "import os\n\n\nclass Box:\n    def a(self):\n        return 1\n\n"
        "    def b(self):\n        return 2\n"
    )
    new_method = source + "\n    def c(self):\n        return 3\n"
    branches = {
        "method": {"m.py": new_method},
        "edit-a": {"m.py": source.replace("return 1", "return 10")},
        "edit-a-too": {"m.py": source.replace("return 1", "return 11")},
        "same-edit": {"m.py": source.replace("return 1", "return 10")},
        "comment-a": {"m.py": source.replace("return 1", "return 1  # one")},
        "no-class": {"m.py": "import os\n"},
        "broken": {"m.py": "def (:\n"},
    }
    repo = make_fixture_repo(tmp_path / "repo", branches, {"m.py": source})
    effects = {n: effect(read_change(repo, "main", f"task/{n}")) for n in branches}

    def both(a: str, b: str) -> list[str] | None:
        return changed_by_both(effects[a], effects[b], "m.py")

    assert both("edit-a", "edit-a-too") == ["Box.a"]
    assert both("edit-a", "method") == []
    assert both("edit-a", "same-edit") == []
    assert both("edit-a", "comment-a") == []
    assert both("edit-a", "no-class") == ["Box.a"]
    assert both("edit-a", "broken") is None
