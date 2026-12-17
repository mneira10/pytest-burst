"""Installed pytest11 plugins whose worker behavior Burst can reproduce."""

from __future__ import annotations

from importlib.machinery import PathFinder
from pathlib import Path
from types import ModuleType

import pytest

# Entry point -> distribution, implementation, exact effective hooks. Fixture
# providers are reviewed individually. An empty hook set alone isn't enough.
WORKER_PLUGINS = {
    "faker": ("faker", "faker.contrib.pytest.plugin", set()),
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
}

# Coverage needs xdist's node lifecycle and aggregation. Only admit the idle
# option/fixture provider, including when options come from addopts. In
# particular, --cov-fail-under=0 and --cov-precision=0 are explicit values.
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


def plugin_reason(config: pytest.Config, name: str, plugin: ModuleType) -> str | None:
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
        or {hook.name for hook in manager.get_hookcallers(plugin) or ()} != hooks
    ):
        return f"unsupported pytest plugin {name} ({plugin.__name__})"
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
    if name == "pytest_cov":
        options = {
            key: value
            for key, value in vars(config.option).items()
            if key.startswith(("cov_", "no_cov"))
        }
        if manager.hasplugin("_cov") or options != _IDLE_COV:
            return "pytest-cov options require regular pytest"
    return None
