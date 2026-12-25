from collections.abc import Iterator
from pathlib import Path

import pytest

from toolkit_core.mcp.workspace import close_workspace


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Root the tools at an empty directory for one test."""
    root = tmp_path / "workspace"
    root.mkdir()
    monkeypatch.setenv("TOOLKIT_WORKSPACE_ROOT", str(root))
    close_workspace()
    yield root
    close_workspace()
