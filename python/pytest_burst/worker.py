"""Persistent pytest subprocess. Run with ``python -m pytest_burst.worker``."""

from __future__ import annotations

import glob
import json
import os
import stat
import sys
import traceback
from collections import deque
from importlib.util import find_spec
from pathlib import Path
from time import monotonic
from typing import Any, Literal, TextIO

import pytest
from _pytest._io import TerminalWriter
from _pytest.doctest import DoctestModule
from _pytest.main import wrap_session
from _pytest.pathlib import scandir
from pytest import ExitCode

from ._collection_checks import _TRUSTED_MODULES, _is_link

_BUILTIN_COLLECT = {
    pytest.Dir: pytest.Dir.collect,
    pytest.Package: pytest.Package.collect,
}
_SESSION_COLLECT = pytest.Session.collect
_NAMES = pytest.StashKey[set[str]]()
_ChildKind = Literal["file", "directory"]
_Children = dict[Path, _ChildKind]


def _flat_anchor(root: Path, ini: Path) -> bool:
    try:
        # Older pytest imports the root conftest before looking for subdirs.
        if not ini.is_file() or (root / "conftest.py").is_file():
            return False
        with os.scandir(root) as entries:
            return not any(e.name.startswith("test") and e.is_dir() for e in entries)
    except OSError:
        return False


def _placement_reports(session: pytest.Session) -> dict[Path, deque[_Children]]:
    """Plan the children needed by each of pytest's directory reports."""
    if type(session).collect is not _SESSION_COLLECT or "collect" in vars(session):
        return {}
    args = getattr(session, "_initial_parts", None)
    if not isinstance(args, list) or len(args) < 2:
        return {}
    # Only parents of explicit files need a plan. A directory selected
    # for recursive collection must still enumerate its contents normally.
    reports: dict[Path, deque[_Children]] = {}
    files: set[Path] = set()
    planned = []
    selectors: set[str] = set()
    for arg in args:
        path = getattr(arg, "path", None)
        if not isinstance(path, Path) or not isinstance(
            getattr(arg, "parts", None), (list, tuple)
        ):
            return {}
        # Between bare arguments, every selector for the same path adds
        # exactly the same children to the same reports. Compare spellings
        # even on Windows. Never change the arguments pytest will match.
        if not arg.parts:
            selectors.clear()
        elif str(path) in selectors:
            continue
        else:
            selectors.add(str(path))
        planned.append(arg)
        if path.suffix == ".py" and path.is_file():
            files.add(path)
            reports.setdefault(path.parent, deque())
        elif not path.is_dir():
            return {}

    if not files:
        return {}

    # Session.collect refreshes the parent report for a bare file. Node IDs
    # and descents reuse the latest report, even across unrelated arguments.
    # For example, a.py b.py::test_x sub/c.py d.py needs two reports here:
    # [a.py, b.py, sub] and [d.py]. Pytest still matches in argument order.
    for arg in planned:
        child = arg.path
        for parent in arg.path.parents:
            pending = reports.get(parent)
            if pending is not None:
                is_file = child in files
                if not pending or (is_file and not arg.parts):
                    pending.append({})
                pending[-1][child] = "file" if is_file else "directory"
            child = parent
    return reports


def _assigned_child(directory: pytest.Directory, target: Path) -> _Children:
    """Find the one child pytest's Session would keep for a streaming task."""
    if target.suffix != ".py" or not directory.session.isinitpath(target):
        return {}
    child = target
    for parent in target.parents:
        if parent == directory.path:
            return {child: "file" if child is target else "directory"}
        child = parent
    return {}


def _valid_child(directory: pytest.Directory, child: Path, kind: _ChildKind) -> bool:
    # Only initial paths and their parents bypass pytest_ignore_collect.
    if not directory.session.isinitpath(child, with_parents=kind == "directory"):
        return False
    # Windows paths with different spellings can share one cached parent.
    if os.name == "nt" and str(child.parent) != str(directory.path):
        return False
    try:
        if _is_link(directory.path) or (os.name == "nt" and _is_link(child)):
            return False
        # lstat rejects symlinks in the same check as the required file type.
        info = child.lstat()
        if kind == "file":
            if not stat.S_ISREG(info.st_mode):
                return False
            # On Windows pytest also matches siblings by file identity.
            if os.name == "nt" and info.st_nlink != 1:
                return False
        elif not stat.S_ISDIR(info.st_mode):
            return False
        # Check the actual spelling, including on case-insensitive filesystems.
        # Cache only names. Never reuse file collectors or file metadata.
        if _NAMES not in directory.stash:
            # Preserve pytest's handling of unreadable or looping entries.
            # A constant key keeps the listing in filesystem order in linear time.
            entries = scandir(directory.path, sort_key=lambda _: 0)
            directory.stash[_NAMES] = {entry.name for entry in entries}
        return child.name in directory.stash[_NAMES]
    except OSError:
        return False


class _NextFile(pytest.Item):
    """A nextitem sharing only the Session, never collected or executed."""

    def runtest(self) -> None:
        raise AssertionError("file boundary cannot be executed")


class Worker:
    def __init__(self, commands: TextIO, events: TextIO) -> None:
        self.commands = commands
        self.events = events
        self.config: pytest.Config
        self.task_id: int
        self.item_index: int
        self._failed_subtest = False
        self.collect_reports: list[dict[str, Any]] = []
        self.directories: dict[Path, pytest.Directory] = {}
        self._assigned_file: Path | None = None
        self._placement: dict[Path, deque[_Children]] = {}
        self.shutdown_status: int | None = None
        self.error: str | None = None
        self.adaptive = False
        self.cancelled = False

    def receive(self) -> dict[str, Any]:
        line = self.commands.readline()
        if not line:
            raise EOFError("controller disconnected before shutdown")
        if not line.endswith("\n"):
            raise EOFError("incomplete command")
        message = json.loads(line)
        if not isinstance(message, dict):
            raise TypeError("expected a JSON object")
        return message

    def send(self, kind: str, **fields: Any) -> None:
        line = json.dumps({"type": kind, **fields}, allow_nan=False)
        self.events.write(line + "\n")
        self.events.flush()

    def start(self) -> None:
        init = self.receive()
        args = init.get("args")
        if (
            init.get("type") != "init"
            or not isinstance(args, list)
            or not all(isinstance(arg, str) for arg in args)
        ):
            raise ValueError("expected init with a list of pytest arguments")

        # The controller already expanded PYTEST_ADDOPTS into the worker args.
        os.environ.pop("PYTEST_ADDOPTS", None)
        os.environ["PYTEST_BURST_WORKER"] = "1"
        for name in ("xdist", "xdist.plugin", "xdist.looponfail"):
            args.extend(["-p", f"no:{name}"])
        status = pytest.main(args, plugins=[self])
        # Test failures were already delivered in done. A premature exit, even
        # pytest.exit(returncode=0), or changed status during shutdown is fatal.
        if status != self.shutdown_status:
            raise RuntimeError(
                self.error or f"unexpected pytest exit (status {status})"
            )

    @pytest.hookimpl(tryfirst=True)
    def pytest_load_initial_conftests(self, early_config: pytest.Config) -> None:
        early_config.workerinput = {
            "workerid": os.environ.get("PYTEST_XDIST_WORKER", "gw0"),
            "workercount": int(os.environ.get("PYTEST_XDIST_WORKER_COUNT", "1")),
            "testrunuid": os.environ.get("PYTEST_XDIST_TESTRUNUID", ""),
        }
        early_config.workeroutput = {}
        pm = early_config.pluginmanager
        # Source checkouts and --disable-plugin-autoload may lack the pytest11
        # registration. Leave missing plugins optional, but propagate import errors.
        if (
            not pm.hasplugin("burst")
            and not pm.is_blocked("burst")
            and find_spec("pytest_burst.plugin") is not None
        ):
            pm.import_plugin("pytest_burst.plugin")
        if coverage := os.environ.pop("_PYTEST_BURST_COVERAGE", None):
            from ._coverage import start_worker

            start_worker(early_config, coverage)

    @pytest.hookimpl(
        wrapper=True, trylast=True, specname="pytest_load_initial_conftests"
    )
    def pytest_initial_anchor(self, early_config: pytest.Config):
        # Pytest looks for test* subdirectories before the first assignment.
        # A file in the same directory anchors the same conftests when there
        # are no such subdirectories, without glob + stat for every module.
        ini = early_config.inipath
        root = early_config.invocation_params.dir
        options = early_config.known_args_namespace
        if (
            os.name != "posix"
            or ini is None
            or ini.parent != root
            or early_config.rootpath != root
            or "::" in str(ini)
            or glob.has_magic(str(ini))
            or options.confcutdir != str(root)
            or options.file_or_dir
            or options.pyargs
            or self._custom_hooks(
                early_config.hook.pytest_load_initial_conftests,
                early_config.hook.pytest_plugin_registered,
            )
        ):
            return (yield)
        paths = early_config.getini("testpaths")
        if paths or not _flat_anchor(root, ini):
            return (yield)
        # Limit the default to this hook. Leave arguments and configured
        # testpaths untouched for final parsing and all subsequent hooks.
        paths.append(str(ini))
        try:
            return (yield)
        finally:
            paths.pop()

    @pytest.hookimpl(tryfirst=True)
    def pytest_cmdline_main(self, config: pytest.Config) -> int:
        self.config = config
        # Keep the terminal plugin's CLI options, but leave reporting to the
        # controller. wrap_session owns configuration, session hooks and cleanup.
        config.pluginmanager.set_blocked("terminalreporter")
        if pytest.version_tuple[:2] >= (9, 1):
            return wrap_session(config, self.serve)

        # Pytest 8.4 and 9.0 ask the reporter for a writer even for plain
        # comparison details. Give this worker's config a silent writer so
        # pytest can run its normal comparison hooks without a reporter.
        with (
            open(os.devnull, "w", encoding="utf-8") as sink,
            pytest.MonkeyPatch.context() as patch,
        ):
            writer = TerminalWriter(file=sink)
            writer.hasmarkup = False
            patch.setattr(config, "get_terminal_writer", lambda: writer)
            return wrap_session(config, self.serve)

    def pytest_internalerror(self, excinfo: pytest.ExceptionInfo) -> None:
        self.error = excinfo.exconly()

    def pytest_keyboard_interrupt(self, excinfo: pytest.ExceptionInfo) -> None:
        self.error = excinfo.exconly()

    def serve(self, config: pytest.Config, session: pytest.Session) -> int:
        seen: set[int] = set()
        status = ExitCode.OK
        self.send("ready")
        while True:
            command = self.receive()
            if not seen and command.get("type") == "collect_placement":
                from ._placement import serve_placement

                self.shutdown_status = serve_placement(self, session, command)
                return self.shutdown_status
            if command.get("type") == "shutdown":
                if not status and not session.testscollected:
                    status = ExitCode.NO_TESTS_COLLECTED
                self.shutdown_status = status
                return status
            task_id, path = command.get("task_id"), command.get("path")
            if (
                command.get("type") not in ("run", "run_adaptive", "prepare_batch")
                or type(task_id) is not int
                or not isinstance(path, str)
                or not path
                or Path(path.partition("::")[0]).is_dir()
            ):
                raise ValueError(
                    "expected shutdown or run with integer task_id and file path"
                )
            if task_id in seen:
                raise ValueError(f"duplicate task_id {task_id}")
            if session.shouldfail or session.shouldstop:
                raise RuntimeError(session.shouldfail or session.shouldstop)
            seen.add(task_id)
            self.task_id = task_id
            result = self.run_task(session, path, command)
            if result is None:  # Cancelled while waiting for a batch grant.
                self.shutdown_status = status
                return status
            fields = {}
            if command["type"] == "run_adaptive" or "take" in command:
                # Earlier files can leave shared fixture definitions registered.
                from ._batch import can_receive

                fields["can_receive"] = can_receive(session)
            self.send("done", task_id=task_id, exitstatus=result, **fields)
            if result != ExitCode.NO_TESTS_COLLECTED:
                status = max(status, result)

    def run_task(
        self, session: pytest.Session, path: str, command: dict[str, Any]
    ) -> ExitCode | None:
        config = session.config
        config.args = [path]
        config.option.file_or_dir = [path]
        self.collect_reports.clear()
        previous_count = session.testscollected
        previous_failures = session.testsfailed
        session.testscollected = 0
        session.items = []
        status = ExitCode.OK
        filename = config.invocation_params.dir / path.partition("::")[0]
        self._assigned_file = Path(os.path.abspath(filename))
        try:
            config.hook.pytest_collection(session=session)
        except pytest.UsageError as exc:
            if session.testsfailed > previous_failures:
                # A parent directory already reported why it cannot provide
                # this file, e.g. a nested conftest that fails to import.
                # The missing collector is our explicit path, not user input.
                status = ExitCode.INTERRUPTED
            else:
                for message in exc.args:
                    print(f"ERROR: {message}", file=sys.stderr, flush=True)
                status = ExitCode.USAGE_ERROR
        else:
            if (
                session.testsfailed > previous_failures
                and not config.option.continue_on_collection_errors
            ):
                status = ExitCode.INTERRUPTED
        finally:
            self._assigned_file = None

        selected = session.items if status == ExitCode.OK else []
        if command["type"] == "prepare_batch":
            from ._batch import prepare

            if not prepare(self, session, selected, command):
                return None
        nodeids = [item.nodeid for item in selected]
        # Each part of a split file can be split again.
        self.adaptive = (
            command["type"] != "run"
            and len(nodeids) >= 8
            and not self.collect_reports
            and len(set(nodeids)) == len(nodeids)
        )
        self.send("collected", task_id=self.task_id, nodeids=nodeids)
        for data in self.collect_reports:
            self.send("collect_report", task_id=self.task_id, data=data)
        if status == ExitCode.OK:
            config.hook.pytest_runtestloop(session=session)
            if self.cancelled:
                return None
            if session.testsfailed > previous_failures or session.shouldfail:
                status = ExitCode.TESTS_FAILED
            elif session.shouldstop:
                status = ExitCode.INTERRUPTED
            elif not selected:
                status = ExitCode.NO_TESTS_COLLECTED
        session.testscollected += previous_count
        return status

    @pytest.hookimpl(wrapper=True)
    def pytest_collect_directory(self, path: Path):
        # pytest >= 9.1 associates conftest fixtures with the Directory object.
        # Reuse it across collections while still letting pytest discover files.
        directory = yield
        if directory is not None:
            return self.directories.setdefault(path, directory)
        return None

    @pytest.hookimpl(wrapper=True, trylast=True)
    def pytest_make_collect_report(self, collector: pytest.Collector):
        target = self._assigned_file
        if target is None and self.config.getoption("doctestmodules", default=False):
            # Even an unselected sibling (e.g. setup.py) may be inspected by
            # pytest_collect_file. Leave the entire traversal to pytest.
            report = yield
            if not report.passed and type(collector) in (pytest.Module, DoctestModule):
                report._burst_collector = type(collector).__name__
            return report
        if target is None and isinstance(collector, pytest.Session):
            self._placement = _placement_reports(collector)
            try:
                return (yield)
            finally:
                self._placement.clear()
        if not isinstance(collector, pytest.Directory):
            return (yield)
        if target is not None:
            children = _assigned_child(collector, target)
        elif pending := self._placement.get(collector.path):
            children = pending.popleft()
        else:
            return (yield)
        builtin = _BUILTIN_COLLECT.get(type(collector))
        if (
            not children
            or builtin is None
            or type(collector).collect is not builtin
            or "collect" in vars(collector)
        ):
            return (yield)

        def collect():
            # The runner loads this directory's conftest inside the report
            # hook, just before calling collect(). Check for new hooks here.
            if self._custom_collection_hooks() or not all(
                _valid_child(collector, child, kind) for child, kind in children.items()
            ):
                yield from builtin(collector)
                return
            hook = collector.ihook
            for child, kind in children.items():
                if kind == "file":
                    yield from hook.pytest_collect_file(
                        file_path=child, parent=collector
                    )
                else:
                    node = hook.pytest_collect_directory(path=child, parent=collector)
                    if node is not None:
                        yield node

        # Keep the real Dir/Package, report wrappers and fixture registration.
        # Limit the override to this instance for this one collection.
        collector.collect = collect
        try:
            return (yield)
        finally:
            del collector.collect

    def _custom_collection_hooks(self) -> bool:
        # Even a hook returning None may observe siblings. Inspect pluggy's
        # effective hooks, including wrappers and specname aliases.
        hooks = self.config.pluginmanager.hook
        return self._custom_hooks(
            hooks.pytest_collection,
            hooks.pytest_make_collect_report,
            hooks.pytest_ignore_collect,
            hooks.pytest_collect_directory,
            hooks.pytest_collect_file,
            hooks.pytest_pycollect_makemodule,
        )

    def _custom_hooks(self, *hooks) -> bool:
        return any(
            impl.plugin is not self
            and getattr(impl.function, "__module__", None) not in _TRUSTED_MODULES
            for hook in hooks
            for impl in hook.get_hookimpls()
        )

    @pytest.hookimpl(wrapper=True)
    def pytest_collection_finish(self, session: pytest.Session):
        # Newer pytest clears unvisited initial conftests here. They may be
        # needed by later assignments, e.g. a second testpaths directory.
        manager = session.config.pluginmanager.get_plugin("funcmanage")
        pending = getattr(manager, "_pending_conftests", None)
        unvisited = pending.copy() if pending else {}
        result = yield
        if unvisited:
            pending.update(unvisited)
        return result

    @pytest.hookimpl(tryfirst=True)
    def pytest_runtestloop(self, session: pytest.Session) -> bool:
        if session.config.option.collectonly:
            return True
        # The next file isn't assigned until after done. Passing None would
        # finalize session fixtures on every file. pytest_sessionfinish tears
        # down the remaining session scope on shutdown.
        boundary = _NextFile.from_parent(session, name="<next file>")
        items = session.items
        # Avoid polling the controller per item. Delay the fixture walk until
        # there is a sample, then recheck eligibility on an actual release.
        eligible = None
        next_check = monotonic() + 0.015
        for index, item in enumerate(items):
            self.item_index = index
            nextitem = items[index + 1] if index + 1 < len(items) else boundary
            session.config.hook.pytest_runtest_protocol(item=item, nextitem=nextitem)
            if session.shouldfail or session.shouldstop:
                break
            completed = index + 1
            if (
                self.adaptive
                and completed % 4 == 0
                and len(items) - completed >= 4
                and monotonic() >= next_check
            ):
                from ._batch import checkpoint, independent

                if eligible is None:
                    eligible = independent(session, items)
                if not eligible:
                    self.adaptive = False
                elif not checkpoint(self, session, completed):
                    self.cancelled = True
                    break
                next_check = monotonic() + 0.05
        return True

    def serialize(
        self, report: pytest.TestReport | pytest.CollectReport
    ) -> dict[str, Any]:
        return self.config.hook.pytest_report_to_serializable(
            config=self.config, report=report
        )

    @pytest.hookimpl(trylast=True)
    def pytest_collectreport(self, report: pytest.CollectReport) -> None:
        if not report.passed:
            self.collect_reports.append(self.serialize(report))

    def _serialize_subtest(self, report: pytest.SubtestReport) -> dict[str, Any]:
        args = report.context.kwargs
        rendered = []
        if pytest.version_tuple < (9, 1):
            # 9.0 deep-copies arbitrary objects into the JSON payload.
            # Render values that cannot round-trip as JSON scalars first.
            from copy import copy
            from dataclasses import replace

            from _pytest._io.saferepr import saferepr

            values = dict(args)
            for key, value in args.items():
                if type(value) not in (str, bool, type(None)) and not (
                    type(value) is int and -(2**63) <= value < 2**64
                ):
                    values[key] = saferepr(value)
                    rendered.append(key)
            report = copy(report)
            report.context = replace(report.context, kwargs=values)

        data = self.serialize(report)
        if rendered:
            data["_burst_subtest_repr"] = rendered
        # The coordinator's JSON maps sort keys. Pytest displays them in
        # the order the user supplied them.
        if len(args) > 1:
            data["_burst_subtest_order"] = list(args)
        return data

    @pytest.hookimpl(trylast=True)
    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        if pytest.version_tuple >= (9,) and isinstance(report, pytest.SubtestReport):
            self._failed_subtest |= report.failed
            data = self._serialize_subtest(report)
        else:
            if self._failed_subtest and report.when == "call":
                # Only the worker has pytest's stash of failed fixture
                # subtests. Let pytest update the parent outcome as it
                # would when the terminal reporter invokes this hook.
                self._failed_subtest = False
                self.config.hook.pytest_report_teststatus(
                    report=report, config=self.config
                )
            data = self.serialize(report)

        self.send(
            "report",
            task_id=self.task_id,
            item_index=self.item_index,
            data=data,
        )


def main() -> int:
    # Keep private, non-inheritable descriptors for IPC. Pytest's fd capture,
    # -s, os.write(), native extensions and subprocesses all use the public fds.
    with (
        os.fdopen(os.dup(0), "r", encoding="utf-8") as commands,
        os.fdopen(os.dup(1), "w", encoding="utf-8", newline="\n") as events,
    ):
        with open(os.devnull, "rb") as devnull:
            os.dup2(devnull.fileno(), 0)
        os.dup2(2, 1)
        worker = Worker(commands, events)
        try:
            worker.start()
        # pytest outcomes and interrupts also need a fatal protocol event.
        except BaseException as exc:  # noqa: BLE001
            traceback.print_exc()
            worker.send("error", message=f"{type(exc).__name__}: {exc}")
            return 1
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
