from merge_coordinator.scan import owner_of, owners_of_range, scan_source

SOURCE = """import os

@decorator
def top(x):
    return x

class Thing:
    attr = 1

    def method(self):
        def inner():
            pass
        return inner

CONST = 2
"""


def test_scan_finds_nested_symbols_with_decorators() -> None:
    names = {s.qualname: s for s in scan_source(SOURCE)}
    assert set(names) == {"top", "Thing", "Thing.method", "Thing.method.inner"}
    assert names["top"].start == 3  # decorator line
    assert names["Thing"].kind == "class"


def test_owner_is_innermost() -> None:
    symbols = scan_source(SOURCE)
    assert owner_of(symbols, 11).qualname == "Thing.method.inner"
    assert owner_of(symbols, 8).qualname == "Thing"
    assert owner_of(symbols, 1) is None
    assert owners_of_range(symbols, 4, 10) == {"top", "Thing", "Thing.method"}


def test_broken_source_scans_to_nothing() -> None:
    assert scan_source("def (:\n") == []
