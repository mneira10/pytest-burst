"""Verify the installed async runners and reproduce their startup options."""

from __future__ import annotations

import json
from importlib.machinery import PathFinder
from types import FunctionType, ModuleType

import pytest

# Both plugins wrap fixture setup. Check the wrapper convention, priority
# and the one specname alias as well as the effective set of hook names.
HOOKS = {
    "anyio": {
        "pytest_addoption": set(),
        "pytest_collection_finish": set(),
        "pytest_configure": set(),
        "pytest_fixture_setup": {"hookwrapper"},
        "pytest_pycollect_makeitem": {"tryfirst"},
        "pytest_pyfunc_call": {"tryfirst"},
    },
    "asyncio": {
        "pytest_addoption": set(),
        "pytest_configure": set(),
        "pytest_fixture_setup": {"wrapper"},
        "pytest_generate_tests": {"tryfirst"},
        "pytest_pycollect_makeitem": {"hookwrapper"},
        "pytest_pyfunc_call": {"tryfirst", "hookwrapper"},
        "pytest_report_header": {"tryfirst"},
    },
}
_OPTIONS = {"anyio": ("anyio_mode",), "asyncio": ("asyncio_mode", "asyncio_debug")}
_SCOPES = ("asyncio_default_fixture_loop_scope", "asyncio_default_test_loop_scope")
_FLAGS = ("wrapper", "hookwrapper", "tryfirst", "trylast", "optionalhook")


def anyio_hooks(version: str) -> set[str] | None:
    return set(HOOKS["anyio"]) if version == "4.16.0" else None


def asyncio_hooks(version: str) -> set[str] | None:
    return set(HOOKS["asyncio"]) if version == "1.5.0" else None


def implementation_reason(
    config: pytest.Config, name: str, plugin: ModuleType, dist
) -> str | None:
    if [
        ep.value
        for ep in dist.entry_points
        if ep.group == "pytest11" and ep.name == name
    ] != [plugin.__name__]:
        return f"unsupported {name} entry point"
    for hook in config.pluginmanager.get_hookcallers(plugin) or ():
        impls = [impl for impl in hook.get_hookimpls() if impl.plugin is plugin]
        attr = hook.name
        if name == "asyncio" and attr == "pytest_pycollect_makeitem":
            attr += "_convert_async_functions_to_subclass"
        fn = vars(plugin).get(attr)
        if (
            len(impls) != 1
            or impls[0].function is not fn
            or not isinstance(fn, FunctionType)
            or fn.__module__ != plugin.__name__
            or fn.__globals__ is not vars(plugin)
            or fn.__code__.co_filename != plugin.__file__
            or fn.__name__ != attr
            or {key for key in _FLAGS if getattr(impls[0], key)}
            != HOOKS[name][hook.name]
        ):
            return f"unsupported {name} hook {hook.name}"
    # AnyIO probes optional backends at import time. Read the already
    # registered parameter list without importing a backend in preflight.
    if name == "anyio":
        marker = getattr(
            vars(plugin).get("anyio_backend"), "_fixture_function_marker", None
        )
        if getattr(marker, "params", None) != ("asyncio",):
            return "AnyIO requires only the asyncio backend"
    imports = ("asyncio", "trio", "sniffio") if name == "anyio" else ("asyncio",)
    for module in imports:
        if PathFinder.find_spec(module, [str(config.invocation_params.dir)]):
            return f"local module shadows worker import {module}"
    return None


def unsupported(config: pytest.Config, name: str) -> str | None:
    # The doctest path deliberately refuses custom pytest_pycollect_makeitem.
    if config.getoption("doctestmodules", default=False):
        return "--doctest-modules with async plugins requires regular pytest"
    keys = {k for k in vars(config.option) if k.startswith(name + "_")}
    if keys != set(_OPTIONS[name]):
        return f"unsupported {name} options"
    mode = name + "_mode"
    cli, ini = config.getoption(mode), config.getini(mode)
    if cli not in (None, "auto", "strict") or ini not in ("auto", "strict"):
        return f"unsupported {mode}"
    if name == "asyncio":
        for key in _SCOPES:
            if config.getini(key) != "function":
                return f"pytest-asyncio requires {key}=function"
        debug = config.option.asyncio_debug
        if debug is not None and debug is not True:
            return "unsupported --asyncio-debug"
    # AnyIO treats either source as enabling auto, even with --anyio-mode=strict.
    elif "auto" in (cli, ini) and config.pluginmanager.hasplugin("asyncio"):
        return "AnyIO auto mode with pytest-asyncio requires regular pytest"
    return None


def worker_args(config: pytest.Config) -> list[str]:
    args = []
    for name in HOOKS:
        if (
            config.pluginmanager.hasplugin(name)
            and (mode := config.getoption(name + "_mode")) is not None
        ):
            args.append(f"--{name}-mode={mode}")
    if config.pluginmanager.hasplugin("asyncio") and config.option.asyncio_debug:
        args.append("--asyncio-debug")
    return args


def settings(config: pytest.Config) -> str:
    # Registration order determines which wrapper sees an async fixture first.
    # Preserve both the raw options and the ini values (including -o).
    result = {}
    for name, plugin in config.pluginmanager.list_name_plugin():
        if name in HOOKS and plugin is not None:
            keys = _OPTIONS[name]
            ini = keys + _SCOPES if name == "asyncio" else keys
            result[name] = (
                plugin.__file__,
                [config.getoption(k) for k in keys],
                [config.getini(k) for k in ini],
            )
    return json.dumps(result)


def start_worker(config: pytest.Config, expected: str) -> None:
    from ._plugins import plugin_reason

    for name in HOOKS:
        plugin = config.pluginmanager.getplugin(name)
        if plugin is None:
            continue
        if not isinstance(plugin, ModuleType):
            raise pytest.UsageError(f"invalid {name} entry point on worker")
        if reason := plugin_reason(config, name, plugin):
            raise pytest.UsageError(reason)
    if settings(config) != expected:
        raise pytest.UsageError("async plugins or settings differ from controller")
