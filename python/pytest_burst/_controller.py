"""The one-request JSON-lines bridge between pytest and the native scheduler."""

from __future__ import annotations

import hashlib
import json
import os
import signal
import subprocess
import sys
from contextlib import nullcontext, suppress
from typing import Any

import pytest

from . import _async, _hypothesis, _randomly
from ._plugins import WORKER_PLUGINS


class ControllerError(Exception):
    """An unsafe or incomplete run. Never retry these tests locally."""


def _history_env(config: pytest.Config, env: dict[str, str]) -> None:
    """Let pytest own cache location, disabling and --cache-clear."""
    env.pop("_PYTEST_BURST_HISTORY_DIR", None)
    env.pop("_PYTEST_BURST_HISTORY_SCOPE", None)
    cache = getattr(config, "cache", None)
    if cache is None or env.get("PYTEST_BURST_HISTORY") == "0":
        return
    try:
        # A shared cache_dir (or a link out of the project) is out of scope.
        directory = cache._cachedir / "d" / "pytest-burst"
        relative = directory.relative_to(config.rootpath)
        if directory.resolve() != config.rootpath.resolve() / relative:
            return
        # Hash effective selection settings, independently of the launcher,
        # invocation's target list, worker count and run ID.
        selection = [
            sys.version_info[:2],
            pytest.__version__,
            config.getoption("keyword", default=None),
            config.getoption("markexpr", default=None),
            config.getoption("deselect", default=None),
            config.option.noconftest,
            config.option.confcutdir,
            config.getini("python_files"),
            config.getini("python_classes"),
            config.getini("python_functions"),
        ]
        scope = hashlib.sha256(json.dumps(selection).encode()).hexdigest()
        env["_PYTEST_BURST_HISTORY_DIR"] = str(cache.mkdir("pytest-burst"))
        env["_PYTEST_BURST_HISTORY_SCOPE"] = scope
    except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
        # A read-only or unavailable cache must never prevent a run.
        return


def _worker_args(config: pytest.Config) -> list[str]:
    """Reconstruct worker options from pytest's effective configuration."""
    opt = config.option
    # The controller already expanded addopts. Reading it again would, among
    # other things, let every worker overwrite the controller's JUnit file.
    args = ["--rootdir", str(config.rootpath), "-o", "addopts="]
    if config.inipath is not None:
        args.extend(("-c", str(config.inipath)))
    for override in opt.override_ini or ():
        if override.partition("=")[0].strip() != "addopts":
            args.extend(("-o", override))

    # Some pytest versions expose an omitted limit as None. Parametrization
    # hooks can distinguish that from an effective --maxfail=0.
    if opt.maxfail == 0:
        args.append("--maxfail=0")

    if config.pluginmanager.hasplugin("randomly"):
        args.extend(_randomly.worker_args(config))
    if config.pluginmanager.hasplugin("hypothesispytest"):
        args.extend(_hypothesis.worker_args(config))
    args.extend(_async.worker_args(config))
    if config.getoption("doctestmodules", default=False):
        args.extend(("--doctest-modules", f"--doctest-report={opt.doctestreport}"))
        if opt.doctest_ignore_import_errors:
            args.append("--doctest-ignore-import-errors")
        if opt.doctest_continue_on_failure:
            args.append("--doctest-continue-on-failure")

    for name in ("no:xdist", "no:xdist.looponfail"):
        args.extend(("-p", name))
    for name in opt.plugins:
        if (
            name in WORKER_PLUGINS
            or name in ("burst", "pytest_burst.plugin")
            or (name.startswith("no:") and not name.startswith("no:xdist"))
        ):
            args.extend(("-p", name))

    # Let pytest-socket apply its own marker, fixture and option precedence.
    if config.pluginmanager.hasplugin("socket"):
        if opt.disable_socket:
            args.append("--disable-socket")
        if opt.force_enable_socket:
            args.append("--force-enable-socket")
        if opt.allow_unix_socket:
            args.append("--allow-unix-socket")
        if opt.allow_hosts is not None:
            args.append(f"--allow-hosts={opt.allow_hosts}")

    for dest, flag in (
        ("keyword", "-k"),
        ("markexpr", "-m"),
        ("confcutdir", "--confcutdir"),
        ("importmode", "--import-mode"),
        ("assertmode", "--assert"),
        ("capture", "--capture"),
        ("tbstyle", "--tb"),
        ("verbose", "--verbosity"),
        ("log_level", "--log-level"),
        ("log_format", "--log-format"),
        ("log_date_format", "--log-date-format"),
    ):
        if value := config.getoption(dest, default=None):
            args.append(f"{flag}={value}")
    for dest, flag in (
        ("pythonwarnings", "-W"),
        ("deselect", "--deselect"),
        ("ignore", "--ignore"),
        ("ignore_glob", "--ignore-glob"),
        ("logger_disable", "--log-disable"),
    ):
        for value in config.getoption(dest, default=None) or ():
            args.append(f"{flag}={value}")
    for dest, flag in (
        ("disable_plugin_autoload", "--disable-plugin-autoload"),
        ("noconftest", "--noconftest"),
        ("strict", "--strict"),
        ("strict_config", "--strict-config"),
        ("strict_markers", "--strict-markers"),
        ("showlocals", "--showlocals"),
        ("fulltrace", "--full-trace"),
        ("runxfail", "--runxfail"),
    ):
        if config.getoption(dest, default=False):
            args.append(flag)
    if opt.pyargs:
        # Pytest uses literal arguments as startup conftest anchors, before
        # resolving names. Leave testpaths to pytest when there were no args.
        args.extend(("--pyargs", *opt.file_or_dir))
    return args


def _request(config: pytest.Config, workers: int, uid: str) -> dict[str, Any]:
    request = {
        "type": "run",
        "python": sys.executable,
        "workers": workers,
        "dist": config.option.dist,
        "testrun_uid": uid,
        "paths": config.args,
        "args": _worker_args(config),
        "maxfail": config.option.maxfail or 0,
        "python_files": config.getini("python_files"),
        "norecursedirs": config.getini("norecursedirs"),
        "ignore": config.option.ignore or [],
        "ignore_glob": config.option.ignore_glob or [],
    }
    if config.option.basetemp is not None:
        # Only pytest on the controller may clear the user-supplied directory.
        # Keep it out of the argv shared by all workers.
        try:
            request["basetemp"] = str(config._tmp_path_factory.getbasetemp())
        except OSError as exc:
            raise ControllerError(f"cannot initialize --basetemp: {exc}") from exc
    return request


class _SubtestRepr(str):
    """A pytest 9.0 parameter whose repr was computed on the worker."""

    def __repr__(self) -> str:
        return str(self)


def _subtest_report(
    config: pytest.Config, data: dict[str, Any]
) -> pytest.SubtestReport:
    if pytest.version_tuple < (9,) or data["when"] != "call":
        raise ControllerError("unexpected subtest report")
    kwargs = data["_subtest.context"]["kwargs"]
    order = data.pop("_burst_subtest_order", list(kwargs))
    rendered = data.pop("_burst_subtest_repr", [])
    if (
        not isinstance(order, list)
        or len(order) != len(kwargs)
        or set(order) != kwargs.keys()
        or not isinstance(rendered, list)
        or len(set(rendered)) != len(rendered)
        or any(not isinstance(kwargs.get(k), str) for k in rendered)
        or (rendered and pytest.version_tuple >= (9, 1))
    ):
        raise ControllerError("invalid subtest parameters")
    if config.pluginmanager.hasplugin("subtests"):
        report = config.hook.pytest_report_from_serializable(config=config, data=data)
    elif data.get("$report_type") == "SubtestReport":
        # With -p no:subtests, unittest still emits SubtestReport but the
        # generic pytest deserializer only understands ordinary reports.
        report = pytest.SubtestReport._from_json(data)
    else:
        raise ControllerError("unexpected subtest report without subtests plugin")
    if not isinstance(report, pytest.SubtestReport) or report.nodeid != data["nodeid"]:
        raise ControllerError("could not deserialize subtest report")
    # Since pytest 9.1 the worker has already applied saferepr to each
    # parameter. Reconstructing the context applies it a second time.
    values = {k: kwargs[k] for k in order}
    for k in rendered:
        values[k] = _SubtestRepr(values[k])
    report.context.kwargs.clear()
    report.context.kwargs.update(values)
    return report


def _replay(
    session: pytest.Session, event: dict[str, Any]
) -> pytest.TestReport | pytest.CollectReport:
    hook = session.config.hook
    data = event["data"]
    if event["type"] == "collect_report":
        data.pop("_burst_collector", None)
    if data.get("_report_type") == "SubTestReport":
        report = _subtest_report(session.config, data)
    else:
        report = hook.pytest_report_from_serializable(config=session.config, data=data)
    if report is None:
        raise ControllerError("could not deserialize worker report")
    report.worker_id = event["worker_id"]
    # JSON turns tuples into arrays. Pytest expects a tuple for skipped tests.
    if isinstance(report.longrepr, list):
        report.longrepr = tuple(report.longrepr)
    report.sections = [tuple(section) for section in report.sections]

    if event["type"] == "collect_report" and isinstance(report, pytest.CollectReport):
        hook.pytest_collectreport(report=report)
    elif event["type"] == "report" and isinstance(report, pytest.TestReport):
        report.location = tuple(report.location)
        report.user_properties = [tuple(pair) for pair in report.user_properties]
        if "item_index" in event:
            report.item_index = event["item_index"]
        if report.when == "setup":
            hook.pytest_runtest_logstart(nodeid=report.nodeid, location=report.location)
        hook.pytest_runtest_logreport(report=report)
        if report.when == "teardown":
            if session.config.pluginmanager.hasplugin("hypothesispytest"):
                _hypothesis.replay(session.config, report)
            hook.pytest_runtest_logfinish(
                nodeid=report.nodeid, location=report.location
            )
    else:
        raise ControllerError("unexpected worker report type")
    return report


def _receive(
    session: pytest.Session, process: subprocess.Popen[str]
) -> tuple[int, str | None]:
    assert process.stdout is not None
    started = False
    fallback = None
    completed = 0
    usage_errors = []
    for line in process.stdout:
        event = json.loads(line)
        if not isinstance(event, dict):
            raise ControllerError("expected a coordinator event")
        kind = event["type"]
        if kind == "error":
            raise ControllerError(event["message"])
        if kind == "finished":
            status = event["exitstatus"]
            if type(status) is not int or not 0 <= status <= 255:
                raise ControllerError("invalid coordinator exit status")
            if process.wait(timeout=5) or process.stdout.read():
                raise ControllerError("coordinator did not exit cleanly after finished")
            if fallback and status:
                raise ControllerError("coordinator failed while requesting fallback")
            if usage_errors:
                if status != pytest.ExitCode.USAGE_ERROR or session.testscollected:
                    raise ControllerError("inconsistent placement usage error")
                raise pytest.UsageError(*usage_errors)
            # The runtime reconciles individual tasks. Also check that this
            # final hop delivered every item's reports before claiming success.
            if not status and completed != session.testscollected:
                raise ControllerError(
                    f"received {completed} final reports for "
                    f"{session.testscollected} selected tests"
                )
            return status, fallback
        if fallback:
            raise ControllerError("unexpected event after fallback")
        if kind == "fallback":
            if started:
                raise ControllerError("refusing to fall back after work started")
            fallback = event["message"]
            if not isinstance(fallback, str) or not fallback:
                raise ControllerError("invalid fallback message")
            continue
        started = True
        if kind == "usage_error":
            if not isinstance(event["message"], str):
                raise ControllerError("invalid usage error")
            usage_errors.append(event["message"])
        elif kind == "collected":
            nodeids = event["nodeids"]
            if not isinstance(nodeids, list):
                raise ControllerError("invalid collection result")
            session.testscollected += len(nodeids)
        elif kind in ("report", "collect_report"):
            if _replay(session, event).when == "teardown":
                completed += 1
        elif kind not in ("ready", "done"):
            raise ControllerError(f"unexpected coordinator event {kind!r}")
    raise ControllerError("coordinator exited without a finished event")


def _cancel(process: subprocess.Popen[str]) -> None:
    # The coordinator owns orderly worker shutdown. Bound the wait even on a
    # second Ctrl-C or a wedged worker.
    try:
        if process.poll() is None:
            process.send_signal(
                signal.SIGINT if os.name == "posix" else signal.CTRL_BREAK_EVENT
            )
            process.wait(timeout=5)
    except (KeyboardInterrupt, OSError, subprocess.TimeoutExpired):
        pass
    finally:
        with suppress(ProcessLookupError):
            if os.name == "posix":
                os.killpg(process.pid, signal.SIGKILL)
            else:
                process.kill()
        process.wait()


def run(session: pytest.Session, workers: int, uid: str) -> tuple[int, str | None]:
    """Run once. Only an explicit pre-dispatch fallback permits local pytest."""
    config = session.config
    executable = os.environ.get("PYTEST_BURST_EXECUTABLE") or "burst"
    env = os.environ.copy()
    env.pop("PYTEST_ADDOPTS", None)
    if config.option.pyargs:
        from ._pyargs import context

        env["_PYTEST_BURST_PYARGS"] = config.stash[context]
    env.pop("_PYTEST_BURST_COVERAGE", None)
    env.pop("_PYTEST_BURST_COVERAGE_CONTEXT", None)
    env.pop("_PYTEST_BURST_HYPOTHESIS", None)
    if config.pluginmanager.hasplugin("hypothesispytest"):
        env["_PYTEST_BURST_HYPOTHESIS"] = "1"
    env.pop("_PYTEST_BURST_ASYNC", None)
    if any(config.pluginmanager.hasplugin(name) for name in _async.HOOKS):
        env["_PYTEST_BURST_ASYNC"] = _async.settings(config)
    _history_env(config, env)
    request = _request(config, workers, uid)
    coverage = nullcontext()
    if config.pluginmanager.hasplugin("_cov"):
        from ._coverage import CoverageRun

        try:
            coverage = CoverageRun(session, workers, env)
        except OSError as exc:
            return 0, f"pytest-cov cannot prepare worker data: {exc}"
    try:
        with (
            coverage as measurement,
            subprocess.Popen(
                [executable, "--controller"],
                cwd=config.invocation_params.dir,
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                start_new_session=os.name == "posix",
                creationflags=subprocess.CREATE_NEW_PROCESS_GROUP
                if os.name == "nt"
                else 0,
            ) as process,
        ):
            try:
                assert process.stdin is not None
                with process.stdin:
                    process.stdin.write(json.dumps(request) + "\n")
                status, fallback = _receive(session, process)
            except BaseException:
                _cancel(process)
                raise
            if measurement is not None and not fallback:
                measurement.finish(status)
            return status, fallback
    except (OSError, subprocess.TimeoutExpired, ValueError, TypeError, KeyError) as exc:
        raise ControllerError(f"{executable} --controller failed: {exc}") from exc
