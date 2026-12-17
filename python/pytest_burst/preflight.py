"""Decide whether a configured pytest controller can dispatch individual files.

Only inspect plugins pytest already loaded and directory metadata. Never import
a test or try to predict what arbitrary Python in an unseen conftest will do.
Parametrization must be local to each test. Plugins first registered by a test
module and changes to the tree after this check are outside this guarantee.
"""

from __future__ import annotations

import os
import stat
from fnmatch import fnmatch
from pathlib import Path
from types import ModuleType

import pytest
from _pytest.config import default_plugins
from _pytest.main import _in_venv

# Use the default plugins of the running pytest (e.g. subtests in pytest 9).
# Registration names can be chosen by any plugin, so check the implementation.
_TRUSTED_MODULES = {
    "pytest_burst.plugin",
    "_pytest.config",
    # Pytest's terminal reporter loads this on Windows outside default_plugins.
    "_pytest.terminalprogress",
    *(f"_pytest.{name}" for name in default_plugins),
}
_PER_TEST_HOOKS = {"pytest_generate_tests", "pytest_make_parametrize_id"}

# Keep the first milestone to the default Python discovery rules.
_PYTHON_FILES = ["test_*.py", "*_test.py"]
_NORECURSEDIRS = [
    "*.egg",
    ".*",
    "_darcs",
    "build",
    "CVS",
    "dist",
    "node_modules",
    "venv",
    "{arch}",
]
_FULL_RUN_OPTIONS = (
    "--collect-only",
    "--fixtures",
    "--fixtures-per-test",
    "--setup-only",
    "--setup-plan",
    "--pyargs",
    "--ignore",
    "--ignore-glob",
    "--collect-in-virtualenv",
    "--keep-duplicates",
    "--doctest-modules",
    "--doctest-glob",
    "--last-failed",
    "--failed-first",
    "--new-first",
    "--stepwise",
    "--stepwise-skip",
    "--stepwise-reset",
    "--maxfail",
    "--continue-on-collection-errors",
    "--pdb",
    "--trace",
    "--looponfail",
)


def _plugin_reason(manager: pytest.PytestPluginManager) -> str | None:
    for name, plugin in manager.list_name_plugin():
        if plugin is None:  # Blocked with -p no:...
            continue
        if isinstance(plugin, ModuleType) and plugin in manager._conftest_plugins:
            if "__getattr__" in vars(plugin):
                return f"{name} defines dynamic conftest attributes"
            for setting in ("collect_ignore", "collect_ignore_glob"):
                if setting in vars(plugin):
                    return f"{name} sets {setting}"
            # Ask pluggy for effective hook names, including specname aliases.
            for hook in manager.get_hookcallers(plugin) or ():
                if hook.name not in _PER_TEST_HOOKS:
                    return f"{name} implements {hook.name}"
            continue

        if isinstance(plugin, ModuleType):
            module = plugin.__name__
        elif isinstance(plugin, type):  # e.g. LegacyTmpdirPlugin on pytest 8
            module = plugin.__module__
        else:
            module = type(plugin).__module__
        if module in _TRUSTED_MODULES:
            continue
        # The benchmark harness loads its observer in both the controller
        # and workers. A changed hook set needs review before timing it.
        if (
            isinstance(plugin, ModuleType)
            and name == module == "burst_bench_probe"
            and os.environ.get("BURST_BENCH_TRACE")
            and module in os.environ.get("PYTEST_PLUGINS", "").split(",")
            and {hook.name for hook in manager.get_hookcallers(plugin) or ()}
            == {
                "pytest_sessionstart",
                "pytest_runtest_setup",
                "pytest_runtest_call",
                "pytest_runtest_logreport",
            }
        ):
            continue
        # -p no:xdist leaves this separate entry point installed. Without
        # --looponfail it only registers options and declines the command.
        if module == "xdist.looponfail" and {
            hook.name for hook in manager.get_hookcallers(plugin) or ()
        } == {"pytest_addoption", "pytest_cmdline_main"}:
            continue
        return f"unknown pytest plugin {name} ({module})"
    return None


def _directory_reason(config: pytest.Config, root: Path) -> str | None:
    """Check only the selected trees, without materializing a list of files."""
    manager = config.pluginmanager
    doctest = manager.hasplugin("doctest")
    pending = [root]
    while pending:
        directory = pending.pop()
        with os.scandir(directory) as entries:
            for entry in entries:
                if entry.is_dir():
                    if entry.name == "__pycache__" or any(
                        fnmatch(entry.name, pattern) for pattern in _NORECURSEDIRS
                    ):
                        continue
                    # Directory junctions can also create cycles on Windows.
                    if entry.is_symlink() or (
                        os.name == "nt"
                        and entry.stat(follow_symlinks=False).st_file_attributes
                        & stat.FILE_ATTRIBUTE_REPARSE_POINT
                    ):
                        return f"symlink or junction at {entry.path}"
                    child = Path(entry.path)
                    if not _in_venv(child):
                        pending.append(child)
                elif (
                    entry.name.casefold() == "conftest.py"
                    and not config.option.noconftest
                ):
                    # pytest registers initial conftests by absolute path.
                    if not manager.hasplugin(entry.path):
                        return f"unloaded conftest {entry.path}"
                elif doctest and fnmatch(entry.name, "test*.txt"):
                    return f"possible doctest {entry.path}"
                elif entry.is_symlink() and entry.name.endswith(".py"):
                    return f"symlinked Python file {entry.path}"
    return None


def _target_reason(config: pytest.Config) -> str | None:
    paths: set[Path] = set()
    directories = []
    for arg in config.args:  # Includes pytest's expansion of testpaths.
        filename, separator, _ = arg.partition("::")
        path = Path(os.path.abspath(config.invocation_params.dir / filename))
        if path in paths or "[" in filename:
            return f"ambiguous collection target {arg}"
        if path.is_symlink():
            return f"symlinked collection target {arg}"
        paths.add(path)
        if path.is_dir() and not separator:
            directories.append(path)
        elif path.suffix != ".py" or not path.is_file():
            return f"unsupported collection target {arg}"

    # pytest 8 and 9 handle duplicate and overlapping arguments differently.
    for path in paths:
        if any(parent in paths for parent in path.parents):
            return f"overlapping collection target {path}"
    for directory in directories:
        reason = _directory_reason(config, directory)
        if reason:
            return reason
    return None


def fallback_reason(config: pytest.Config) -> str | None:
    """Return a reason for regular pytest collection, or None before dispatch."""
    if not (8, 4) <= pytest.version_tuple[:2] < (10, 0):
        return f"unsupported pytest version {pytest.__version__}"
    for option in _FULL_RUN_OPTIONS:
        if config.getoption(option, default=None):
            return f"{option} requires regular pytest"
    # Unset in pytest 9.1 is "", in 9.2 it is None. Zero is a real limit.
    if hasattr(config.option, "max_warnings") and (
        config.option.max_warnings is not None
        or config.getini("max_warnings") not in (None, "")
    ):
        return "--max-warnings requires suite-wide warning counts"

    reason = _plugin_reason(config.pluginmanager)
    if reason:
        return reason
    if not config.pluginmanager.hasplugin("python"):
        return "pytest's Python collector is disabled"
    # Pytest normally validates unknown options at the end of collection.
    unknown = config._get_unknown_ini_keys()
    if unknown:
        return f"unknown pytest configuration option {min(unknown)}"
    if config.getini("python_files") != _PYTHON_FILES:
        return "custom python_files patterns"
    if config.getini("norecursedirs") != _NORECURSEDIRS:
        return "custom norecursedirs patterns"

    try:
        return _target_reason(config)
    except OSError as error:
        return f"cannot inspect collection paths ({error})"
