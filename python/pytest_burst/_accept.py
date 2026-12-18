"""Allow pytest-accept's read-only hooks for ordinary Python tests."""

from __future__ import annotations

from importlib.machinery import PathFinder
from pathlib import Path
from types import FunctionType, ModuleType

import pytest

# The entry point re-exports hooks from two other modules.
_OWNERS = {
    "pytest_addoption": "pytest_accept.doctest_plugin",
    "pytest_assertrepr_compare": "pytest_accept.assert_plugin",
    "pytest_collect_file": "pytest_accept.doctest_plugin",
    "pytest_configure": "pytest_accept",
    "pytest_runtest_makereport": "pytest_accept.doctest_plugin",
    "pytest_sessionfinish": "pytest_accept",
    "pytest_sessionstart": "pytest_accept.assert_plugin",
}


def hooks_for(version: str) -> set[str] | None:
    return set(_OWNERS) if version == "0.3.1" else None


def implementation_reason(
    config: pytest.Config, plugin: ModuleType, dist
) -> str | None:
    if [
        ep.value
        for ep in dist.entry_points
        if ep.group == "pytest11" and ep.name == "accept"
    ] != ["pytest_accept"] or vars(plugin).get("__version__") != dist.version:
        return "unsupported pytest-accept entry point"

    # A second specname alias for an existing hook leaves the hook set intact.
    for hook in config.pluginmanager.get_hookcallers(plugin) or ():
        impls = [impl for impl in hook.get_hookimpls() if impl.plugin is plugin]
        fn = vars(plugin).get(hook.name)
        owner = _OWNERS[hook.name]
        file = owner.replace(".", "/") + (
            "/__init__.py" if owner == "pytest_accept" else ".py"
        )
        wrapper = hook.name == "pytest_runtest_makereport"
        if (
            len(impls) != 1
            or impls[0].function is not fn
            or not isinstance(fn, FunctionType)
            or fn.__module__ != owner
            or fn.__name__ != hook.name
            or Path(fn.__code__.co_filename) != Path(dist.locate_file(file)).absolute()
            or impls[0].hookwrapper != wrapper
            or impls[0].tryfirst != wrapper
            or impls[0].wrapper
            or impls[0].trylast
        ):
            return f"unsupported pytest-accept hook {hook.name}"

    # Even without --accept, the entry point imports astor at startup.
    local = PathFinder.find_spec("astor", [str(config.invocation_params.dir)])
    if local and local.origin:
        return "local module shadows pytest-accept dependency astor"
    return None


def unsupported(config: pytest.Config) -> str | None:
    options = {k: v for k, v in vars(config.option).items() if k.startswith("accept")}
    if options.keys() != {"accept", "accept_copy"} or any(
        value is not False for value in options.values()
    ):
        return "pytest-accept updates require regular pytest"
    # Even idle it enables continuation and records doctest failures. Burst
    # also rejects third-party file collectors during module doctests.
    if config.getoption("doctestmodules", default=False) or (
        getattr(config.option, "doctest_continue_on_failure", None) is not True
    ):
        return "pytest-accept doctest handling requires regular pytest"
    return None
