"""Checks shared by controller preflight and worker collection."""

from __future__ import annotations

import os
import stat
from pathlib import Path

from _pytest.config import default_plugins

# Use the default plugins of the running pytest (e.g. subtests in pytest 9).
# Registration names can be chosen by any plugin, so check the implementation.
_TRUSTED_MODULES = {
    "pytest_burst.plugin",
    "_pytest.config",
    # Pytest's terminal reporter loads this on Windows outside default_plugins.
    "_pytest.terminalprogress",
    *(f"_pytest.{name}" for name in default_plugins),
}


def _is_link(path: Path | os.DirEntry[str]) -> bool:
    # Directory junctions can also create cycles on Windows.
    return path.is_symlink() or (
        os.name == "nt"
        and bool(
            path.stat(follow_symlinks=False).st_file_attributes
            & stat.FILE_ATTRIBUTE_REPARSE_POINT
        )
    )
