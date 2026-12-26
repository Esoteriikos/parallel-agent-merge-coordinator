"""A small repository with planted conflicts of all three kinds,."""

from __future__ import annotations

import subprocess
from pathlib import Path

from merge_coordinator import gitutil
from merge_coordinator.tasks import Task, TaskSet

CALC = '''"""A tiny shop ledger used as the fixture repository."""


def add(a, b):
    return a + b


def subtract(a, b):
    return a - b


def apply_discount(price, percent):
    if percent < 0 or percent > 100:
        raise ValueError("percent out of range")
    discount = price * percent / 100
    return price - discount


def total(prices):
    result = 0
    for price in prices:
        result = add(result, price)
    return result


class Cart:
    def __init__(self):
        self.items = []

    def add_item(self, price):
        self.items.append(price)

    def sum(self):
        return total(self.items)
'''

REPORT = '''"""Formatting for the fixture repository."""

from calc import Cart


def describe(cart: Cart) -> str:
    return f"{len(cart.items)} items"
'''

TESTS = """import unittest

import calc
import report


class CalcTest(unittest.TestCase):
    def test_add(self):
        self.assertEqual(calc.add(2, 3), 5)

    def test_subtract(self):
        self.assertEqual(calc.subtract(5, 3), 2)

    def test_discount(self):
        self.assertEqual(calc.apply_discount(200, 10), 180)

    def test_total(self):
        self.assertEqual(calc.total([1, 2, 3]), 6)

    def test_cart(self):
        cart = calc.Cart()
        cart.add_item(4)
        cart.add_item(6)
        self.assertEqual(cart.sum(), 10)
        self.assertEqual(report.describe(cart), "2 items")


if __name__ == "__main__":
    unittest.main()
"""

TEST_COMMAND = "python -m unittest discover -q -s tests -t ."


BASE_FILES = {
    "calc.py": CALC,
    "report.py": REPORT,
    "tests/__init__.py": "",
    "tests/test_calc.py": TESTS,
}


def make_fixture_repo(
    path: Path,
    branches: dict[str, dict[str, str | None]] | None = None,
    files: dict[str, str] | None = None,
) -> Path:
    """Write the fixture repository on ``main``, plus one ``task/<id>`` branch per entry.

    Everything goes through one ``git fast-import``: starting git is slow on Windows and
    a commit per branch would dominate the time of the tests that only read history.
    """
    gitutil.init_repo(path)
    stream: list[str] = []

    def data(text: str) -> str:
        return f"data {len(text.encode())}\n{text}\n"

    def commit(ref: str, message: str, files: dict[str, str | None], parent: str = "") -> None:
        stream.append(f"commit refs/heads/{ref}\n")
        stream.append("committer fixture <fixture@example.invalid> 1700000000 +0000\n")
        stream.append(data(message))
        if parent:
            stream.append(f"from {parent}\n")
        for name, content in files.items():
            if content is None:
                stream.append(f"D {name}\n")
            else:
                stream.append(f"M 100644 inline {name}\n{data(content)}")

    commit("main", "Initial fixture", dict(files or BASE_FILES))
    for task_id, edits in (branches or {}).items():
        commit(f"task/{task_id}", task_id, edits, parent="refs/heads/main")
    subprocess.run(
        ["git", "-C", str(path), "fast-import", "--quiet"],
        input="".join(stream).encode(),
        check=True,
    )
    gitutil.git(path, "reset", "-q", "--hard")
    return path


def _replace(text: str, old: str, new: str) -> str:
    if old not in text:
        raise ValueError(f"fixture text does not contain {old!r}")
    return text.replace(old, new, 1)


def _planted() -> list[dict]:
    """Seven tasks for the fixture repository. Expected queue outcome, in order:

    discount-validate  merged
    discount-round     HELD, structural with discount-validate (same function, other lines)
    rename-total       merged
    report-total       HELD, behavioural with rename-total (new caller of the old name)
    subtract-comment   merged
    subtract-abs       HELD, textual with subtract-comment (same line)
    multiply           merged (clean)
    """
    discount_validate = _replace(
        CALC,
        """def apply_discount(price, percent):
    if percent < 0 or percent > 100:
        raise ValueError("percent out of range")""",
        '''def apply_discount(price, percent):
    """Return price reduced by percent, which must be between 0 and 100."""
    if not 0 <= percent <= 100:
        raise ValueError(f"percent out of range: {percent}")''',
    )
    discount_round = _replace(
        CALC, "    return price - discount\n", "    return round(price - discount, 2)\n"
    )
    rename_total = _replace(CALC, "def total(prices):", "def grand_total(prices):")
    rename_total = _replace(
        rename_total, "        return total(self.items)", "        return grand_total(self.items)"
    )
    rename_total_tests = _replace(TESTS, "calc.total([1, 2, 3])", "calc.grand_total([1, 2, 3])")
    report_total = _replace(REPORT, "from calc import Cart", "from calc import Cart, total")
    report_total = _replace(
        report_total,
        '    return f"{len(cart.items)} items"',
        '    return f"{len(cart.items)} items, total {total(cart.items)}"',
    )
    report_total_tests = _replace(TESTS, '"2 items")', '"2 items, total 10")')
    subtract_comment = _replace(CALC, "    return a - b\n", "    return a - b  # may be negative\n")
    subtract_abs = _replace(CALC, "    return a - b\n", "    return abs(a - b)\n")
    multiply = _replace(
        CALC,
        "def subtract(a, b):",
        "def multiply(a, b):\n    return a * b\n\n\ndef subtract(a, b):",
    )
    multiply_tests = (
        "import unittest\n\nimport calc\n\n\nclass MultiplyTest(unittest.TestCase):\n"
        "    def test_multiply(self):\n        self.assertEqual(calc.multiply(3, 4), 12)\n"
    )
    return [
        {
            "id": "discount-validate",
            "description": "Give apply_discount in calc.py a docstring and a range check",
            "edits": {"calc.py": discount_validate},
        },
        {
            "id": "discount-round",
            "description": "Round the result of apply_discount in calc.py to two decimals",
            "edits": {"calc.py": discount_round},
        },
        {
            "id": "rename-total",
            "description": "Rename total to grand_total in calc.py and update its callers",
            "edits": {"calc.py": rename_total, "tests/test_calc.py": rename_total_tests},
        },
        {
            "id": "report-total",
            "description": "Make describe in report.py include the cart total",
            "edits": {"report.py": report_total, "tests/test_calc.py": report_total_tests},
        },
        {
            "id": "subtract-comment",
            "description": "Comment in subtract that the result may be negative",
            "edits": {"calc.py": subtract_comment},
        },
        {
            "id": "subtract-abs",
            "description": "Make subtract return the absolute difference",
            "edits": {"calc.py": subtract_abs},
        },
        {
            "id": "multiply",
            "description": "Add a multiply function to calc.py with its own test file",
            "edits": {"calc.py": multiply, "tests/test_multiply.py": multiply_tests},
        },
    ]


PLANTED = _planted()
PLANTED_EDITS = {task["id"]: task["edits"] for task in PLANTED}


def planted_taskset(*ids: str) -> TaskSet:
    """The planted tasks, or only the named ones, in queue order."""
    tasks = [Task(t["id"], t["description"]) for t in PLANTED if not ids or t["id"] in ids]
    return TaskSet(tasks, test_command=TEST_COMMAND)
