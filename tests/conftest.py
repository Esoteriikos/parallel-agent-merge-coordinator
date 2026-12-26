from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from tests.fixture import make_fixture_repo


@pytest.fixture(scope="session")
def fixture_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return make_fixture_repo(tmp_path_factory.mktemp("template") / "repo")


@pytest.fixture
def fixture_repo(fixture_template: Path, tmp_path: Path) -> Path:
    """A fresh copy of the fixture repository; git is slow enough on Windows to matter."""
    target = tmp_path / "repo"
    shutil.copytree(fixture_template, target)
    return target
