from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from tests.fixture import PLANTED_EDITS, make_fixture_repo


@pytest.fixture(scope="session")
def fixture_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return make_fixture_repo(tmp_path_factory.mktemp("template") / "repo")


@pytest.fixture
def fixture_repo(fixture_template: Path, tmp_path: Path) -> Path:
    """A fresh copy of the fixture repository; git is slow enough on Windows to matter."""
    target = tmp_path / "repo"
    shutil.copytree(fixture_template, target)
    return target


@pytest.fixture(scope="session")
def planted_repo(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The fixture with every planted task on its branch. Shared: tests must only read it."""
    return make_fixture_repo(tmp_path_factory.mktemp("planted") / "repo", PLANTED_EDITS)
