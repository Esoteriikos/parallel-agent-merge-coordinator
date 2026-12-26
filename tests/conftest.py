from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from merge_coordinator import gitutil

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


def make_fixture_repo(path: Path) -> Path:
    """A repository with two modules and a passing unittest suite on branch main."""
    gitutil.init_repo(path)
    (path / "calc.py").write_text(CALC, encoding="utf-8")
    (path / "report.py").write_text(REPORT, encoding="utf-8")
    (path / "tests").mkdir()
    (path / "tests" / "__init__.py").write_text("", encoding="utf-8")
    (path / "tests" / "test_calc.py").write_text(TESTS, encoding="utf-8")
    gitutil.commit_all(path, "Initial fixture")
    return path


@pytest.fixture(scope="session")
def fixture_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return make_fixture_repo(tmp_path_factory.mktemp("template") / "repo")


@pytest.fixture
def fixture_repo(fixture_template: Path, tmp_path: Path) -> Path:
    """A fresh copy of the fixture repository; git is slow enough on Windows to matter."""
    target = tmp_path / "repo"
    shutil.copytree(fixture_template, target)
    return target


def write_taskset(path: Path, data: dict) -> Path:
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return path
