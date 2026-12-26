"""Pairs of changes with a known answer: can both land, or not?

Each side passes the repository's tests on its own. ``check`` states what both tasks asked
for; it is run against the merged tree to establish the answer, and no detector sees it.
A pair is a conflict if git cannot merge it or if ``check`` fails on the merged tree.
"""

from __future__ import annotations

from dataclasses import dataclass, field

SHOP = '''"""Prices, stock and shipping."""

GRAMS_PER_UNIT = 500


def subtotal(items):
    amount = 0
    for price, quantity in items:
        amount += price * quantity
    return amount


def tax(amount):
    return amount * 0.2


def invoice(items):
    net = subtotal(items)
    return net + tax(net)


def shipping_cost(weight, express=False):
    cost = 4
    if weight > 5:
        cost += 3
    if express:
        cost *= 2
    return cost


def retry_delay(attempt):
    base = 1
    if attempt == 0:
        return 0
    delay = base * 2**attempt
    return delay


def top_sellers(sales, limit):
    ranked = sorted(sales.items(), key=lambda sale: -sale[1])
    names = []
    for name, _count in ranked[:limit]:
        names.append(name)
    return names


def shelf_code(aisle, shelf):
    return f"{aisle}-{shelf}"


class Stock:
    def __init__(self):
        self.counts = {}

    def add(self, name, count):
        self.counts[name] = self.counts.get(name, 0) + count

    def find(self, name):
        if name not in self.counts:
            raise KeyError(name)
        return self.counts[name]

    def weight(self):
        return sum(self.counts.values()) * GRAMS_PER_UNIT
'''

LABELS = '''"""Text shown to customers."""

import shop


def price_label(amount):
    return f"{amount:.2f} EUR"


def shipping_label(weight):
    return price_label(shop.shipping_cost(weight))
'''

TESTS = """import unittest

import labels
import shop


class ShopTest(unittest.TestCase):
    def test_invoice(self):
        self.assertEqual(shop.invoice([(10, 2)]), 24)

    def test_tax(self):
        self.assertEqual(shop.tax(100), 20)

    def test_shipping(self):
        self.assertEqual(shop.shipping_cost(1), 4)
        self.assertEqual(shop.shipping_cost(6, express=True), 14)

    def test_first_attempt_has_no_delay(self):
        self.assertEqual(shop.retry_delay(0), 0)

    def test_top_sellers(self):
        self.assertEqual(list(shop.top_sellers({"a": 1, "b": 2}, 1)), ["b"])

    def test_stock(self):
        stock = shop.Stock()
        stock.add("tea", 2)
        self.assertEqual(stock.find("tea"), 2)
        self.assertGreater(stock.weight(), 0)

    def test_labels(self):
        self.assertEqual(labels.shipping_label(1), "4.00 EUR")
"""

FILES = {"shop.py": SHOP, "labels.py": LABELS, "tests/__init__.py": "", "tests/test_shop.py": TESTS}

Edits = dict[str, str | None]


@dataclass(frozen=True)
class Pair:
    name: str
    group: str
    conflict: bool
    left: Edits
    right: Edits
    check: str = field(default="", repr=False)


def shop(*changes: tuple[str, str]) -> Edits:
    return {"shop.py": _apply(SHOP, changes)}


def labels(*changes: tuple[str, str]) -> Edits:
    return {"labels.py": _apply(LABELS, changes)}


def _apply(text: str, changes: tuple[tuple[str, str], ...]) -> str:
    for old, new in changes:
        if text.count(old) != 1:
            raise ValueError(f"{old!r} occurs {text.count(old)} times")
        text = text.replace(old, new)
    return text


def with_test(edits: Edits, name: str, body: str) -> Edits:
    """The edits plus a new test file for what they add to ``labels``."""
    lines = ["import unittest", "", "import labels"]
    lines += ["import shop"] if "shop." in body else []
    lines += [
        "",
        "",
        f"class {name.title()}Test(unittest.TestCase):",
        f"    def test_{name}(self):",
    ]
    lines += [f"        {line}" for line in body.splitlines()]
    return {**edits, f"tests/test_{name}.py": "\n".join(lines) + "\n"}


END_OF_LABELS = "    return price_label(shop.shipping_cost(weight))\n"
TAX = "def tax(amount):\n    return amount * 0.2\n"

SAME_LINES = "same lines"
SAME_FUNCTION = "same function, no test covers it"
TESTED = "different functions, a test covers it"
UNTESTED = "different functions, no test covers it"
COMPATIBLE = "compatible"

PAIRS = [
    # Git reports these.
    Pair(
        "tax-rate-twice",
        SAME_LINES,
        True,
        shop(("amount * 0.2", "amount * 0.20  # standard rate")),
        shop(("amount * 0.2", "round(amount * 0.2, 2)")),
    ),
    Pair(
        "two-functions-one-place",
        SAME_LINES,
        True,
        shop((TAX, TAX + "\n\ndef reduced_tax(amount):\n    return amount * 0.05\n")),
        shop((TAX, TAX + "\n\ndef zero_tax(amount):\n    return 0\n")),
    ),
    Pair(
        "shipping-base",
        SAME_LINES,
        True,
        shop(("    cost = 4\n", "    cost = 4.0\n")),
        shop(("    cost = 4\n", "    cost = int(4)\n")),
    ),
    # Merge cleanly and pass the tests; the function they share is now wrong.
    Pair(
        "heavy-surcharge-added-twice",
        SAME_FUNCTION,
        True,
        shop(("    cost = 4\n", "    cost = 4\n    if weight > 20:\n        cost += 5\n")),
        shop(
            (
                "        cost *= 2\n    return cost\n",
                "        cost *= 2\n    if weight > 20:\n        cost += 5\n    return cost\n",
            )
        ),
        "assert shop.shipping_cost(25) == 12",
    ),
    Pair(
        "delay-in-ms-with-cap-in-s",
        SAME_FUNCTION,
        True,
        shop(("    base = 1\n", "    base = 1000  # milliseconds\n")),
        shop(("    return delay\n", "    return min(delay, 30)  # at most 30 seconds\n")),
        "assert shop.retry_delay(1) == 2000",
    ),
    Pair(
        "list-early-return-from-dict",
        SAME_FUNCTION,
        True,
        shop(
            ("    ranked = sorted(", "    if limit <= 0:\n        return []\n    ranked = sorted(")
        ),
        shop(("    return names\n", "    return {name: sales[name] for name in names}\n")),
        "assert isinstance(shop.top_sellers({}, 0), dict)",
    ),
    # Merge cleanly; a test that came with one side fails on the merged tree.
    Pair(
        "rename-and-new-caller",
        TESTED,
        True,
        shop(("def subtotal(", "def net_total("), ("net = subtotal(", "net = net_total(")),
        with_test(
            labels(
                (
                    END_OF_LABELS,
                    END_OF_LABELS + "\n\ndef net_label(items):\n"
                    "    return price_label(shop.subtotal(items))\n",
                )
            ),
            "net_label",
            'self.assertEqual(labels.net_label([(1, 2)]), "2.00 EUR")',
        ),
        "assert labels.net_label([(1, 2)]) == '2.00 EUR'",
    ),
    Pair(
        "new-argument-and-new-caller",
        TESTED,
        True,
        {
            **shop(
                (
                    "def tax(amount):\n    return amount * 0.2",
                    "def tax(amount, rate):\n    return amount * rate",
                ),
                ("tax(net)", "tax(net, 0.2)"),
            ),
            "tests/test_shop.py": TESTS.replace("shop.tax(100)", "shop.tax(100, 0.2)"),
        },
        with_test(
            labels(
                (
                    END_OF_LABELS,
                    END_OF_LABELS + "\n\ndef tax_label(amount):\n"
                    "    return price_label(shop.tax(amount))\n",
                )
            ),
            "tax_label",
            'self.assertEqual(labels.tax_label(10), "2.00 EUR")',
        ),
        "assert labels.tax_label(10) == '2.00 EUR'",
    ),
    Pair(
        "grams-to-kilograms",
        TESTED,
        True,
        shop(("GRAMS_PER_UNIT = 500", "KG_PER_UNIT = 0.5"), ("* GRAMS_PER_UNIT", "* KG_PER_UNIT")),
        with_test(
            labels(
                (
                    END_OF_LABELS,
                    END_OF_LABELS + "\n\ndef weight_label(stock):\n"
                    '    return f"{stock.weight() / 1000:.1f} kg"\n',
                )
            ),
            "weight_label",
            'stock = shop.Stock()\nstock.add("tea", 4)\n'
            'self.assertEqual(labels.weight_label(stock), "2.0 kg")',
        ),
        "s = shop.Stock(); s.add('tea', 4); assert labels.weight_label(s) == '2.0 kg'",
    ),
    Pair(
        "none-instead-of-keyerror",
        TESTED,
        True,
        shop(("            raise KeyError(name)\n", "            return None\n")),
        with_test(
            labels(
                (
                    END_OF_LABELS,
                    END_OF_LABELS + "\n\ndef stock_label(stock, name):\n    try:\n"
                    '        return f"{stock.find(name)} left"\n    except KeyError:\n'
                    '        return "sold out"\n',
                )
            ),
            "stock_label",
            'self.assertEqual(labels.stock_label(shop.Stock(), "tea"), "sold out")',
        ),
        "assert labels.stock_label(shop.Stock(), 'tea') == 'sold out'",
    ),
    # Merge cleanly, pass the tests and share no function.
    Pair(
        "separator-and-parser",
        UNTESTED,
        True,
        shop(('f"{aisle}-{shelf}"', 'f"{aisle}/{shelf}"')),
        labels(
            (
                END_OF_LABELS,
                END_OF_LABELS + "\n\ndef aisle_label(code):\n"
                '    return "Aisle " + code.split("-")[0]\n',
            )
        ),
        "assert labels.aisle_label(shop.shelf_code('B', 3)) == 'Aisle B'",
    ),
    Pair(
        "rename-and-untested-caller",
        UNTESTED,
        True,
        shop(("def subtotal(", "def net_total("), ("net = subtotal(", "net = net_total(")),
        labels(
            (
                END_OF_LABELS,
                END_OF_LABELS + "\n\ndef net_label(items):\n"
                "    return price_label(shop.subtotal(items))\n",
            )
        ),
        "assert labels.net_label([(1, 2)]) == '2.00 EUR'",
    ),
    Pair(
        "new-argument-and-untested-caller",
        UNTESTED,
        True,
        {
            **shop(
                (
                    "def shipping_cost(weight, express=False)",
                    "def shipping_cost(weight, *, express)",
                ),
            ),
            **labels(("shop.shipping_cost(weight)", "shop.shipping_cost(weight, express=False)")),
            "tests/test_shop.py": TESTS.replace(
                "shipping_cost(1)", "shipping_cost(1, express=False)"
            ),
        },
        shop(
            (
                "def retry_delay(attempt):",
                "def cheapest(weights):\n    return min(shipping_cost(w) for w in weights)\n\n\n"
                "def retry_delay(attempt):",
            )
        ),
        "assert shop.cheapest([1, 9]) == 4",
    ),
    Pair(
        "tidied-import-now-needed",
        UNTESTED,
        True,
        labels(
            ("import shop\n", "from shop import shipping_cost\n"),
            ("shop.shipping_cost", "shipping_cost"),
        ),
        labels(
            (
                '    return f"{amount:.2f} EUR"\n',
                '    return f"{amount:.2f} EUR"\n\n\ndef tax_label(amount):\n'
                "    return price_label(shop.tax(amount))\n",
            )
        ),
        "assert labels.tax_label(10) == '2.00 EUR'",
    ),
    Pair(
        "seconds-to-milliseconds",
        UNTESTED,
        True,
        shop(("    base = 1\n", "    base = 1000  # milliseconds\n")),
        labels(
            (
                END_OF_LABELS,
                END_OF_LABELS + "\n\ndef retry_label(attempt):\n"
                '    return f"retrying in {shop.retry_delay(attempt)} s"\n',
            )
        ),
        "assert labels.retry_label(1) == 'retrying in 2 s'",
    ),
    # Fine together.
    Pair(
        "different-files",
        COMPATIBLE,
        False,
        shop(("amount * 0.2", "round(amount * 0.2, 2)")),
        labels(("{amount:.2f} EUR", "{amount:,.2f} EUR")),
        "assert shop.tax(0.333) == 0.07 and labels.price_label(1000) == '1,000.00 EUR'",
    ),
    Pair(
        "different-functions",
        COMPATIBLE,
        False,
        shop(("    cost = 4\n", "    cost = 4\n    if weight > 20:\n        cost += 5\n")),
        shop(("    return delay\n", "    return min(delay, 30)\n")),
        "assert shop.shipping_cost(25) == 12 and shop.retry_delay(9) == 30",
    ),
    Pair(
        "different-methods",
        COMPATIBLE,
        False,
        shop(
            (
                "        self.counts[name] = self",
                "        if count < 0:\n            raise ValueError(count)\n"
                "        self.counts[name] = self",
            )
        ),
        shop(("return sum(self.counts.values()) *", "return float(sum(self.counts.values())) *")),
        "assert isinstance(shop.Stock().weight(), float)",
    ),
    Pair(
        "docstring-and-new-rule",
        COMPATIBLE,
        False,
        shop(
            (
                "express=False):\n",
                'express=False):\n    """Cost in euros for a weight in kilograms."""\n',
            )
        ),
        shop(
            (
                "        cost *= 2\n    return cost\n",
                "        cost *= 2\n    if weight > 20:\n        cost += 5\n    return cost\n",
            )
        ),
        "assert shop.shipping_cost(25) == 12 and shop.shipping_cost.__doc__",
    ),
    Pair(
        "negative-limit-and-tuple",
        COMPATIBLE,
        False,
        shop(("    ranked = sorted(", "    limit = max(limit, 0)\n    ranked = sorted(")),
        shop(("    return names\n", "    return tuple(names)\n")),
        "assert shop.top_sellers({'a': 1, 'b': 2}, -1) == ()",
    ),
    Pair(
        "rename-keeps-old-name",
        COMPATIBLE,
        False,
        shop(
            ("def subtotal(", "def net_total("),
            ("net = subtotal(", "net = net_total("),
            (
                "def tax(amount)",
                "subtotal = net_total  # the old name still works\n\n\ndef tax(amount)",
            ),
        ),
        labels(
            (
                END_OF_LABELS,
                END_OF_LABELS + "\n\ndef net_label(items):\n"
                "    return price_label(shop.subtotal(items))\n",
            )
        ),
        "assert labels.net_label([(1, 2)]) == '2.00 EUR'",
    ),
    Pair(
        "faster-body-and-new-caller",
        COMPATIBLE,
        False,
        shop(
            (
                "    amount = 0\n    for price, quantity in items:\n"
                "        amount += price * quantity\n"
                "    return amount\n",
                "    return sum(price * quantity for price, quantity in items)\n",
            )
        ),
        labels(
            (
                END_OF_LABELS,
                END_OF_LABELS + "\n\ndef net_label(items):\n"
                "    return price_label(shop.subtotal(items))\n",
            )
        ),
        "assert labels.net_label([(1, 2)]) == '2.00 EUR'",
    ),
]
