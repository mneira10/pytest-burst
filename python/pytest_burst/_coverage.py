"""Collect once per Burst worker. Leave reporting to the real pytest-cov controller."""

from __future__ import annotations

import json
import os
from contextlib import AbstractContextManager, closing
from importlib.machinery import PathFinder
from importlib.metadata import PackageNotFoundError, distribution
from pathlib import Path
from tempfile import TemporaryDirectory
from types import ModuleType
from typing import TYPE_CHECKING, Any

import pytest

from . import _coverage_config
from ._controller import ControllerError
from ._coverage_context import WorkerContexts, context_reason
from ._plugins import identity_reason, worker_loading_reason

if TYPE_CHECKING:
    from coverage import Coverage

_ACTIVE_HOOKS = {
    "pytest_configure_node",
    "pytest_runtest_call",
    "pytest_runtestloop",
    "pytest_sessionstart",
    "pytest_terminal_summary",
    "pytest_testnodedown",
}
_SUPPORTED = {
    "cov_source",
    "cov_config",
    "cov_branch",
    "cov_report",
    "cov_context",
    "cov_precision",
    "cov_fail_under",
    "no_cov_on_fail",
}
_REPORTS = {"term", "term-missing", "xml", "json", "html"}


def active_reason(
    config: pytest.Config,
    module: ModuleType,
    options: dict[str, Any],
    defaults: dict[str, Any],
) -> str | None:
    """The entry point itself has already passed the distribution and hook checks."""
    manager = config.pluginmanager
    plugin = manager.getplugin("_cov")
    if (
        type(plugin) is not vars(module).get("CovPlugin")
        or {h.name for h in manager.get_hookcallers(plugin) or ()} != _ACTIVE_HOOKS
    ):
        return "pytest-cov controller or registered hooks are unsupported"
    if (
        options.keys() != defaults.keys()
        or any(options[k] != defaults[k] for k in defaults.keys() - _SUPPORTED)
        or options["cov_report"].keys() - _REPORTS
    ):
        return "pytest-cov options require regular pytest"

    import coverage
    import pytest_cov
    from pytest_cov.engine import Central

    if (
        not pytest_cov.__version__.startswith(("7.0.", "7.1."))
        or not (7, 10, 6) <= coverage.version_info[:3] < (8, 0, 0)
        or type(plugin.cov_controller) is not Central
    ):
        return "pytest-cov needs a supported local coverage controller"
    if reason := worker_loading_reason(config, "pytest_cov"):
        return reason
    if reason := context_reason(config, module, plugin, options["cov_context"]):
        return reason

    # A pytest console script can load coverage.py before adding cwd to the
    # import path. A local coverage.py would then run in workers alone.
    cwd = config.invocation_params.dir
    local = PathFinder.find_spec("coverage", [str(cwd)])
    try:
        dist = distribution("coverage")
    except PackageNotFoundError:
        return "pytest-cov requires an installed coverage.py distribution"
    installed = Path(dist.locate_file("coverage/__init__.py")).absolute()
    if Path(coverage.__file__) != installed or (
        local and local.origin and Path(local.origin) != installed
    ):
        return "pytest-cov requires the installed coverage.py on all workers"

    cov = plugin.cov_controller.cov
    if (
        type(cov) is not coverage.Coverage
        or coverage.Coverage.current() is not cov
        or any(key.startswith("COVERAGE_") for key in os.environ)
        or not _coverage_config.supported(config, plugin.cov_controller)
    ):
        return "pytest-cov configuration requires regular pytest"
    return None


class CoverageRun(AbstractContextManager):
    """Publish measurements only after the entire worker pool has exited cleanly."""

    def __init__(self, session: pytest.Session, workers: int, env: dict[str, str]):
        self.session = session
        self.workers = workers
        self.cov = session.config.pluginmanager.getplugin("_cov").cov_controller.cov
        if session.config.option.cov_context == "test":
            env["_PYTEST_BURST_COVERAGE_CONTEXT"] = "test"
        self.directory = TemporaryDirectory(prefix="pytest-burst-cov-")
        env["_PYTEST_BURST_COVERAGE"] = json.dumps(
            [
                self.directory.name,
                self.cov.config.source,
                self.cov.config.branch,
                session.config.stash[_coverage_config.project],
            ]
        )

    def finish(self, status: int) -> None:
        if status not in (
            pytest.ExitCode.OK,
            pytest.ExitCode.NO_TESTS_COLLECTED,
        ) and not (status == pytest.ExitCode.TESTS_FAILED and self.session.testsfailed):
            self.cov.stop()
            return
        root = Path(self.directory.name)
        # Discovery can finish without even starting a pool.
        if status == pytest.ExitCode.NO_TESTS_COLLECTED and not any(root.iterdir()):
            return
        _combine(self.cov, root, self.workers)

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        try:
            if exc_type is not None:
                # pytest-cov's runtestloop wrapper won't finish on an exception.
                self.cov.stop()
        finally:
            self.directory.cleanup()


def _combine(cov: Coverage, root: Path, workers: int) -> None:
    from coverage import CoverageData

    # Coverage.combine can warn and continue on a corrupt shard. Require a
    # readable database for every worker, including those that stayed idle.
    try:
        with closing(CoverageData(basename=str(root / "combined"))) as combined:
            for index in range(workers):
                path = root / f"gw{index}"
                if not path.is_file() or not path.stat().st_size:
                    raise ControllerError(f"missing pytest-cov data for {path.name}")
                with closing(CoverageData(basename=str(path))) as data:
                    data.read()
                    if data.has_arcs() != cov.config.branch:
                        raise ControllerError(f"wrong coverage mode for {path.name}")
                    combined.update(data)
            # The controller may have covered initial conftest imports only.
            if combined.measured_contexts():
                cov.set_option(
                    "run:disable_warnings", ["no-data-collected", "module-not-imported"]
                )
            cov.get_data().update(combined)
    except Exception as exc:
        raise ControllerError(
            f"could not combine pytest-cov worker data: {exc}"
        ) from exc


def start_worker(config: pytest.Config, settings: str) -> None:
    """Start before initial conftests and stop after the last fixture teardown."""
    manager = config.pluginmanager
    module = manager.getplugin("pytest_cov")
    if not isinstance(module, ModuleType) or manager.hasplugin("_cov"):
        raise RuntimeError("expected the idle pytest-cov entry point on the worker")
    if reason := identity_reason(config, "pytest_cov", module):
        raise RuntimeError(reason)

    from coverage import Coverage
    from pytest_cov.engine import CovController
    from pytest_cov.plugin import CovPlugin

    directory, source, branch, project = json.loads(settings)
    worker = config.workerinput["workerid"]
    controller = CovController(config.known_args_namespace, config, worker)
    data_file = str(Path(directory) / worker)
    cwd = config.invocation_params.dir
    if project:
        controller.cov = _coverage_config.worker_coverage(
            cwd, project, source, branch, data_file
        )
    else:
        controller.cov = Coverage(
            source=source, branch=branch, data_file=data_file, config_file=False
        )
    controller.cov.set_option(
        "run:disable_warnings", ["no-data-collected", "module-not-imported"]
    )
    check = (
        _coverage_config.check_after_start(cwd, project, controller.cov)
        if project
        else None
    )
    context = os.environ.pop("_PYTEST_BURST_COVERAGE_CONTEXT", None)
    contexts = None
    if context is not None:
        if context != "test":
            raise RuntimeError("unsupported pytest-cov worker context")
        contexts = WorkerContexts(controller)
        manager.register(contexts)

    class WorkerCoverage:
        # Keep the installed cov fixture and no_cover hook. The normal _cov
        # runtestloop wrapper would finalize once per file in streaming mode
        # and never run at all for indexed placement.
        cov_controller = controller
        pytest_runtest_call = CovPlugin.pytest_runtest_call

        def pytest_configure(self, config):
            if check:
                check()
                args = project["args"]
                config.option.cov_source = args["source"] or [True]
                config.option.cov_branch = args["branch"]
                config.option.cov_config = args["config_file"]
            else:
                config.option.cov_source = source
                config.option.cov_branch = branch or None
            config.option.cov_context = context

        @pytest.hookimpl(trylast=True)
        def pytest_sessionfinish(self):
            if Coverage.current() is not controller.cov:
                raise RuntimeError("pytest-cov worker collector is no longer active")
            if contexts is not None:
                contexts.verify(manager, module, controller)
            controller.pause()
            if check:
                check()
            controller.cov.save()

    manager.register(WorkerCoverage(), "_cov")
    controller.resume()
