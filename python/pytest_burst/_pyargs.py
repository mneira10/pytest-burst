"""Check pytest's module targets without importing the selected code."""

from __future__ import annotations

import hashlib
import json
import os
import site
import sys
from importlib.machinery import PathFinder, SourceFileLoader
from importlib.util import find_spec
from pathlib import Path

import pytest
from _pytest.assertion.rewrite import AssertionRewritingHook

context = pytest.StashKey[str]()


def _target(name: str, roots: set[Path], cwd: Path) -> Path | None:
    # Like pytest's search_pypath, consult the actual spec (including modules
    # already loaded by initial conftests). A dotted lookup imports its parent.
    if not name.isascii() or not name.isidentifier():
        return None
    spec = find_spec(name)
    if (
        spec is None
        or spec.name != name
        or not spec.origin
        or type(spec.loader) not in (SourceFileLoader, AssertionRewritingHook)
    ):
        return None
    if name in sys.modules:
        loaded = vars(sys.modules[name])
        if (
            loaded.get("__file__") != spec.origin
            or loaded.get("__path__") != spec.submodule_search_locations
        ):
            return None
    origin = Path(spec.origin)
    if not origin.is_file() or origin.resolve(strict=True) != origin:
        return None
    if spec.submodule_search_locations is None:
        if origin.name != f"{name}.py":
            return None
        path = origin
    else:
        path = origin.parent
        if (
            origin.name != "__init__.py"
            or path.name != name
            or spec.submodule_search_locations != [str(path)]
            or path.with_suffix(".py").exists()
        ):
            return None

    # A console-script-only location or a path injected by a conftest may
    # not exist in a worker. Only accept roots shared by both launchers.
    if path.parent not in roots or str(path.parent) not in sys.path:
        return None
    # python -m starts with cwd on sys.path. Even if all workers agree,
    # they could select a checkout instead of the installed distribution.
    found = False
    for entry in {*sys.path, str(cwd)}:
        candidate = PathFinder.find_spec(name, [entry])
        if candidate is None:
            continue
        if (
            candidate.origin != spec.origin
            or type(candidate.loader) is not SourceFileLoader
        ):
            return None
        found = True
    return path if found else None


def resolve(config: pytest.Config) -> dict[str, Path] | None:
    """Use paths for preflight only. Pytest still collects the original names."""
    cwd = config.invocation_params.dir
    roots = {cwd, *config.getini("pythonpath"), *map(Path, site.getsitepackages())}
    manager = config.pluginmanager
    targets = {}
    try:
        for arg in config.args:
            name = arg.partition("::")[0]
            if name in targets:
                continue
            path = _target(name, roots, cwd)
            if path is None:
                return None
            # Pytest anchors startup at cwd/name, even for a module in src/
            # or site-packages. Check ancestors outside the selected tree.
            if not config.option.noconftest:
                for parent in path.parents:
                    conftest = parent / "conftest.py"
                    if (
                        manager._is_in_confcutdir(parent)
                        and not manager.hasplugin(str(conftest))
                        and conftest.is_file()
                    ):
                        return None
            targets[name] = path
    except (AttributeError, ImportError, RuntimeError, TypeError, ValueError):
        return None

    # A worker manifest only compares workers to each other. Also compare
    # the controller's resolution and actual startup conftests before collection.
    startup = [
        config.args_source.name,
        sorted(p.__file__ for p in manager._conftest_plugins),
        {name: str(path) for name, path in targets.items()},
    ]
    config.stash[context] = hashlib.sha256(json.dumps(startup).encode()).hexdigest()
    return targets


def check_worker(config: pytest.Config, args: list[str]) -> None:
    expected = os.environ.pop("_PYTEST_BURST_PYARGS", None)
    if (
        config.args != args
        or resolve(config) is None
        or config.stash[context] != expected
    ):
        raise pytest.UsageError(
            "pytest-burst: --pyargs resolution or startup conftests differ from controller"
        )
