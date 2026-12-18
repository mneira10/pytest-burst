"""Run the installed Hypothesis plugin and return its worker-only report data."""

from __future__ import annotations

import base64
import json
import os
import sys
from fnmatch import fnmatch
from importlib.machinery import PathFinder
from importlib.metadata import distributions
from pathlib import Path
from types import ModuleType

import pytest

_VALUES = ("hypothesis_profile", "hypothesis_verbosity", "hypothesis_seed")
_FLAGS = ("hypothesis_show_statistics", "hypothesis_explain")
_WRAPPERS = {"pytest_runtest_call", "pytest_runtest_makereport"}


def hooks_for(version: str) -> set[str] | None:
    if version != "6.177.0":
        return None
    return _WRAPPERS | {
        "pytest_addoption",
        "pytest_collection_modifyitems",
        "pytest_configure",
        "pytest_ignore_collect",
        "pytest_report_header",
        "pytest_sessionstart",
        "pytest_terminal_summary",
    }


def implementation_reason(
    config: pytest.Config, plugin: ModuleType, dist
) -> str | None:
    if [
        ep.value
        for ep in dist.entry_points
        if ep.group == "pytest11" and ep.name == "hypothesispytest"
    ] != ["_hypothesis_pytestplugin"]:
        return "unsupported Hypothesis entry point"
    # A second implementation can target an existing hook via specname.
    for hook in config.pluginmanager.get_hookcallers(plugin) or ():
        impls = [impl for impl in hook.get_hookimpls() if impl.plugin is plugin]
        if (
            len(impls) != 1
            or impls[0].function is not vars(plugin).get(hook.name)
            or impls[0].function.__module__ != plugin.__name__
            or impls[0].hookwrapper != (hook.name in _WRAPPERS)
            or impls[0].wrapper
            or impls[0].tryfirst
            or impls[0].trylast
        ):
            return f"unsupported Hypothesis hook {hook.name}"

    # The entry point imports only _hypothesis_globals at startup. Check the
    # rest without importing hypothesis (which can run third-party plugins).
    paths = [str(config.invocation_params.dir), *sys.path]
    for name in (
        plugin.__name__,
        "_hypothesis_globals",
        "_hypothesis_ftz_detector",
        "hypothesis",
    ):
        file = name + ("/__init__.py" if name == "hypothesis" else ".py")
        expected = Path(dist.locate_file(file)).absolute()
        spec = PathFinder.find_spec(name, paths)
        loaded = getattr(sys.modules.get(name), "__file__", None)
        if (
            not spec
            or not spec.origin
            or Path(spec.origin) != expected
            or (name in sys.modules and (not loaded or Path(loaded) != expected))
        ):
            return f"expected installed Hypothesis module {name} on all workers"
    return None


def unsupported(config: pytest.Config) -> str | None:
    options = {
        k: v for k, v in vars(config.option).items() if k.startswith("hypothesis_")
    }
    if (
        options.keys() != {*_VALUES, *_FLAGS}
        or any(options[k] is not None and type(options[k]) is not str for k in _VALUES)
        or any(type(options[k]) is not bool for k in _FLAGS)
    ):
        return "unsupported Hypothesis options"
    # Otherwise pytest_ignore_collect adds a warning that belongs to the
    # controller (and can be an error under the project's warning filters).
    if not any(fnmatch(".hypothesis", pat) for pat in config.getini("norecursedirs")):
        return "Hypothesis needs .hypothesis excluded by norecursedirs"
    if any(k.startswith("HYPOTHESIS_EXPERIMENTAL_OBSERVABILITY") for k in os.environ):
        return "Hypothesis observability requires regular pytest"
    observations = sys.modules.get("hypothesis.internal.observability")
    if observations and observations.observability_enabled():
        return "Hypothesis observability requires regular pytest"
    if not os.environ.get("HYPOTHESIS_NO_PLUGINS"):
        try:
            if any(
                ep.group == "hypothesis"
                for dist in distributions(
                    path=[str(config.invocation_params.dir), *sys.path]
                )
                for ep in dist.entry_points
            ):
                return "custom Hypothesis entry points require regular pytest"
        except (OSError, ValueError) as error:
            return f"cannot inspect Hypothesis entry points ({error})"
    return None


def worker_args(config: pytest.Config) -> list[str]:
    # Preserve the raw seed (including zero and non-integer strings). The
    # real pytest_configure owns conversion, profile loading and overrides.
    args = []
    for key in _VALUES:
        if (value := getattr(config.option, key)) is not None:
            args.append(f"--{key.replace('_', '-')}={value}")
    for key in _FLAGS:
        if getattr(config.option, key):
            args.append(f"--{key.replace('_', '-')}")
    return args


def start_worker(config: pytest.Config) -> None:
    from ._plugins import identity_reason

    plugin = config.pluginmanager.getplugin("hypothesispytest")
    if not isinstance(plugin, ModuleType):
        raise pytest.UsageError("missing Hypothesis entry point on worker")
    if reason := identity_reason(config, "hypothesispytest", plugin):
        raise pytest.UsageError(reason)
    config.pluginmanager.register(WorkerReports(plugin))


class WorkerReports:
    def __init__(self, plugin: ModuleType) -> None:
        self.plugin = plugin
        self.sent: set[Path] = set()

    @pytest.hookimpl(wrapper=True)
    def pytest_runtest_makereport(self, item: pytest.Item):
        report = yield
        if report.when != "teardown":
            return report
        # Hypothesis only puts these on the teardown report if a terminal
        # reporter is present. Burst keeps that reporter on the controller.
        if hasattr(item, "hypothesis_statistics"):
            vars(report)[self.plugin.STATS_KEY] = item.hypothesis_statistics
        # Individual @settings decorators can turn on observation after preflight.
        # Only Hypothesis writes the files. Tell its terminal summary where.
        observations = sys.modules.get("hypothesis.internal.observability")
        if observations and (paths := observations._WROTE_TO - self.sent):
            report._burst_observations = list(map(str, paths))
            self.sent.update(paths)
        if examples := getattr(item, self.plugin.FAILING_EXAMPLES_KEY, None):
            try:
                from hypothesis.extra._patching import FAIL_MSG, get_patch_for
            except ImportError:  # Optional libcst dependency.
                return report
            patch = get_patch_for(
                item.obj, [(example, FAIL_MSG) for example in examples]
            )
            if patch is not None:
                vars(report)[self.plugin.FAILING_EXAMPLES_KEY] = json.dumps(patch)
        return report


def replay(config: pytest.Config, report: pytest.TestReport) -> None:
    if paths := getattr(report, "_burst_observations", None):
        from hypothesis.internal.observability import _WROTE_TO

        _WROTE_TO.update(map(Path, paths))
    # The real pytest_terminal_summary reads the serialized extras directly.
    # Only the controller owns JUnit XML, even without --hypothesis-show-statistics.
    plugin = config.pluginmanager.getplugin("hypothesispytest")
    xml = config.stash.get(plugin.xml_key, None)
    if xml is not None and (stats := getattr(report, plugin.STATS_KEY, None)):
        xml.add_global_property(
            "hypothesis-statistics-" + report.nodeid,
            base64.b64encode(stats.encode()).decode(),
        )
