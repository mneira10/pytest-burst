"""Installed pytest11 plugins whose worker behavior Burst can reproduce."""

from __future__ import annotations

import os
from importlib.machinery import PathFinder
from importlib.metadata import distributions
from pathlib import Path
from types import ModuleType

import pytest

from . import _accept, _async, _hypothesis, _randomly

# Entry point -> distribution, implementation, exact effective hooks (possibly
# version-dependent). An empty hook set alone isn't enough.
WORKER_PLUGINS = {
    "anyio": ("anyio", "anyio.pytest_plugin", _async.anyio_hooks),
    "asyncio": ("pytest-asyncio", "pytest_asyncio.plugin", _async.asyncio_hooks),
    "hypothesispytest": (
        "hypothesis",
        "_hypothesis_pytestplugin",
        _hypothesis.hooks_for,
    ),
    "randomly": ("pytest-randomly", "pytest_randomly", _randomly.hooks_for),
    "faker": ("faker", "faker.contrib.pytest.plugin", set()),
    # Only the opt-in, function-scoped platformdirs_isolated(tmp_path) fixture.
    "platformdirs": (
        "platformdirs",
        "platformdirs.pytest_plugin",
        lambda version: set() if version == "4.15.1" else None,
    ),
    "socket": (
        "pytest-socket",
        "pytest_socket",
        {
            "pytest_addoption",
            "pytest_configure",
            "pytest_runtest_setup",
            "pytest_runtest_teardown",
        },
    ),
    "pytest_mock": (
        "pytest-mock",
        "pytest_mock",
        {"pytest_addoption", "pytest_configure"},
    ),
    "pytest_cov": (
        "pytest-cov",
        "pytest_cov.plugin",
        {"pytest_addoption", "pytest_configure", "pytest_load_initial_conftests"},
    ),
    "accept": ("pytest-accept", "pytest_accept", _accept.hooks_for),
}

# Without the active _cov plugin only admit the idle option/fixture provider.
# --cov-fail-under=0 and --cov-precision=0 are explicit values.
_IDLE_COV = {
    "cov_source": [],
    "cov_report": {},
    "cov_config": ".coveragerc",
    "no_cov_on_fail": False,
    "no_cov": False,
    "cov_fail_under": None,
    "cov_append": False,
    "cov_branch": None,
    "cov_precision": None,
    "cov_context": None,
}


def worker_loading_reason(config: pytest.Config, name: str) -> str | None:
    """Check that workers can load the same pytest11 entry point at startup."""
    # Workers parse options before they know which files (and hence which
    # conftests) they will receive. A conftest alone cannot guarantee loading.
    disabled = config.option.disable_plugin_autoload or os.environ.get(
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD"
    )
    if (
        disabled
        and name not in config.option.plugins
        and name not in os.environ.get("PYTEST_PLUGINS", "").split(",")
    ):
        project = WORKER_PLUGINS[name][0]
        return f"{project} needs -p {name} with plugin autoload disabled"
    # The worker's extra search location can supply a competing registration
    # under the same name without shadowing the implementation module.
    try:
        if any(
            ep.group == "pytest11" and ep.name == name
            for dist in distributions(path=[str(config.invocation_params.dir)])
            for ep in dist.entry_points
        ):
            return f"local entry point shadows worker plugin {name}"
    except (OSError, ValueError) as error:
        return f"cannot inspect local entry points for {name} ({error})"
    return None


def identity_reason(config: pytest.Config, name: str, plugin: ModuleType) -> str | None:
    manager = config.pluginmanager
    project, module, hooks = WORKER_PLUGINS[name]
    # An arbitrary local module can shadow an installed entry point. Check
    # the loaded file against the distribution without importing anything.
    dist = next((d for p, d in manager.list_plugin_distinfo() if p is plugin), None)
    file = module.replace(".", "/") + (
        "/__init__.py" if "__path__" in vars(plugin) else ".py"
    )
    if (
        plugin.__name__ != module
        or dist is None
        or (dist.project_name or "").lower() != project
        or not vars(plugin).get("__file__")
        or Path(plugin.__file__) != Path(dist.locate_file(file)).absolute()
    ):
        return f"unsupported pytest plugin {name} ({plugin.__name__})"
    if callable(hooks):
        hooks = hooks(dist.version)
        if hooks is None:
            return f"unsupported {project} version {dist.version}"
    if {hook.name for hook in manager.get_hookcallers(plugin) or ()} != hooks:
        return f"unsupported pytest plugin {name} ({plugin.__name__})"
    if name == "hypothesispytest":
        return _hypothesis.implementation_reason(config, plugin, dist)
    # The pytest console script can import the installed plugin before it
    # adds the project to sys.path. A python -m worker starts with cwd first.
    # Check that extra search location without importing the local module.
    package = module.partition(".")[0]
    local = PathFinder.find_spec(package, [str(config.invocation_params.dir)])
    if (
        local
        and local.origin
        and Path(local.origin)
        != Path(dist.locate_file(f"{package}/__init__.py")).absolute()
    ):
        return f"local module shadows worker plugin {name}"
    if name in _async.HOOKS:
        return _async.implementation_reason(config, name, plugin, dist)
    if name == "socket":
        # A new policy option could be lost when rebuilding the worker
        # command even if the plugin still implements the same four hooks.
        if dist.version not in {"0.7.0", "0.8.0", "0.8.1"}:
            return f"unsupported pytest-socket version {dist.version}"
        return worker_loading_reason(config, name)
    if name == "accept":
        return _accept.implementation_reason(config, plugin, dist)
    return None


def plugin_reason(config: pytest.Config, name: str, plugin: ModuleType) -> str | None:
    if reason := identity_reason(config, name, plugin):
        return reason
    if name in _async.HOOKS:
        return worker_loading_reason(config, name) or _async.unsupported(config, name)
    if name == "hypothesispytest":
        return worker_loading_reason(config, name) or _hypothesis.unsupported(config)
    if name == "platformdirs":
        return worker_loading_reason(config, name)
    if name == "pytest_cov":
        options = {
            key: value
            for key, value in vars(config.option).items()
            if key.startswith(("cov_", "no_cov"))
        }
        if config.pluginmanager.hasplugin("_cov"):
            from ._coverage import active_reason

            return active_reason(config, plugin, options, _IDLE_COV)
        if options != _IDLE_COV:
            return "pytest-cov options require regular pytest"
    if name == "randomly":
        return worker_loading_reason(config, name) or _randomly.unsupported(config)
    if name == "accept":
        return worker_loading_reason(config, name) or _accept.unsupported(config)
    return None
