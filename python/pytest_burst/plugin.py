"""Pytest entry point for Burst. Pytest owns parsing, fixtures and reporting."""

from __future__ import annotations

import os
import sys
import uuid
from collections.abc import Generator

import pytest

from . import _randomly

_workers = pytest.StashKey[int]()


def _xdist(config: pytest.Config) -> bool:
    manager = config.pluginmanager
    return manager.hasplugin("xdist") or manager.hasplugin("xdist.plugin")


def _worker() -> bool:
    return os.environ.get("PYTEST_BURST_WORKER") == "1"


# Resolve imports before initial conftests can prepend test directories.
# Workers need the same stdlib modules for Hypothesis and --pyargs, but
# don't need the controller bridge or its plugin registry at startup.
if _worker():
    import base64  # noqa: F401
    import hashlib  # noqa: F401
else:
    from . import _controller  # noqa: F401


def _numprocesses(value: str) -> int | str:
    return value if value == "auto" else int(value)


@pytest.hookimpl(tryfirst=True)
def pytest_load_initial_conftests(
    early_config: pytest.Config, parser: pytest.Parser, args: list[str]
) -> None:
    # All pytest11 plugins have registered their options by now, regardless
    # of entry point order. Never register a second copy of xdist's flags.
    if _xdist(early_config):
        return

    group = parser.getgroup("burst", "Burst local test distribution")
    # pytest reserves lowercase short options for internal use.
    group._addoption(
        "-n",
        "--numprocesses",
        type=_numprocesses,
        metavar="N|auto",
        help="Number of local workers (auto detects CPUs, 0 runs serially)",
    )
    group.addoption("--maxprocesses", type=int, help="Cap the number of workers")
    group.addoption(
        "--burst-auto-files",
        action="store_true",
        help="Limit -n auto to explicit files with --dist=loadfile "
        "(requires worker-independent collection)",
    )
    group.addoption(
        "--dist",
        choices=(
            "worksteal",
            "load",
            "loadfile",
            "loadscope",
            "loadgroup",
            "each",
            "no",
        ),
        default="no",
        help="Distribute by worksteal (default with -n), loadfile, loadscope or loadgroup",
    )
    group.addoption("--testrunuid", help="Shared test run identifier")

    # A value like 'auto' is otherwise mistaken for an explicit test target
    # when pytest chooses which initial conftests to load from testpaths.
    early_config.known_args_namespace.file_or_dir = parser.parse_known_args(
        args
    ).file_or_dir


def pytest_configure(config: pytest.Config) -> None:
    if _worker() and os.environ.pop("_PYTEST_BURST_HYPOTHESIS", None):
        from ._hypothesis import start_worker

        start_worker(config)
    if _worker() and (expected := os.environ.pop("_PYTEST_BURST_ASYNC", None)):
        from . import _async

        _async.start_worker(config, expected)
    if not _xdist(config):
        config.addinivalue_line(
            "markers",
            "xdist_group(name): keep tests with the same combined group on one "
            "worker with --dist=loadgroup",
        )


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_cmdline_main(config: pytest.Config) -> Generator[None, int, int]:
    # This must happen before xdist's tryfirst hook configures its own nodes.
    if _worker():
        config.option.numprocesses = 0
        config.option.dist = "no"
        if _xdist(config) and not hasattr(config, "workerinput"):
            # xdist may own the fixtures if both entry points were autoloaded.
            config.workerinput = {
                "workerid": os.environ.get("PYTEST_XDIST_WORKER", "master"),
                "testrunuid": os.environ.get("PYTEST_XDIST_TESTRUNUID") or _uid(config),
            }
        if hasattr(config, "workerinput"):
            _randomly.configure_worker(config)
    elif _xdist(config) and config.option.numprocesses:
        raise pytest.UsageError(
            "Both pytest-burst and pytest-xdist are enabled. "
            "Use -p no:xdist for Burst or -p no:burst for xdist."
        )
    return (yield)


def _auto_workers() -> int:
    override = os.environ.get("PYTEST_XDIST_AUTO_NUM_WORKERS")
    if override is not None:
        try:
            count = int(override)
        except ValueError:
            count = 0
        if count < 1:
            raise pytest.UsageError("PYTEST_XDIST_AUTO_NUM_WORKERS must be positive")
        return count
    if hasattr(os, "sched_getaffinity"):
        try:
            return len(os.sched_getaffinity(0)) or 1
        except OSError:
            pass
    return os.cpu_count() or 1


def _limit_to_files(config: pytest.Config, count: int) -> int:
    """Bound loadfile units after preflight, without collecting in the controller."""
    import stat

    from ._plugins import WORKER_PLUGINS

    manager = config.pluginmanager
    if (
        config.args_source != pytest.Config.ArgsSource.ARGS
        or config.option.pyargs
        or config.getoption("doctestmodules", default=False)
        or any(manager.hasplugin(name) for name in WORKER_PLUGINS)
        or any(manager.get_hookcallers(p) for p in manager._conftest_plugins)
    ):
        return count

    # Only identical file spellings share a unit. Leave selectors (including
    # parameter IDs containing "::") and their order entirely to pytest.
    names = set()
    for arg in config.args:
        names.add(arg.partition("::")[0])
        if len(names) >= count:
            return count

    identities = set()
    try:
        # The working directory itself can have a short name on Windows.
        cwd = config.invocation_params.dir.resolve(strict=True)
        for name in names:
            path = cwd / name
            spelling = name.replace(os.altsep, os.sep) if os.altsep else name
            if (
                path.suffix != ".py"
                or path.name == "__init__.py"
                or str(path.resolve(strict=True)) != os.path.join(cwd, spelling)
            ):
                return count
            info = path.stat()
            if not stat.S_ISREG(info.st_mode):
                return count
            identities.add((info.st_dev, info.st_ino))
    except (OSError, RuntimeError):
        return count
    # Different spellings of the same file can yield different pytest paths.
    return len(names) if names and len(identities) == len(names) else count


def _uid(config: pytest.Config) -> str:
    return config.getoption("testrunuid", default=None) or uuid.uuid4().hex


@pytest.fixture(scope="session")
def worker_id() -> str:
    """The local worker name, or master during serial execution."""
    return os.environ.get("PYTEST_XDIST_WORKER", "master") if _worker() else "master"


@pytest.fixture(scope="session")
def testrun_uid(pytestconfig: pytest.Config) -> str:
    """A unique ID shared by all workers in this test run."""
    if _worker() and "PYTEST_XDIST_TESTRUNUID" in os.environ:
        return os.environ["PYTEST_XDIST_TESTRUNUID"]
    return _uid(pytestconfig)


def _fallback(config: pytest.Config, reason: str) -> None:
    config.option.numprocesses = 0
    config.option.dist = "no"
    print(f"pytest-burst: falling back to regular pytest: {reason}", file=sys.stderr)


def _unsupported(config: pytest.Config) -> str | None:
    options = config.option
    if options.dist not in ("worksteal", "loadfile", "loadscope", "loadgroup"):
        return f"--dist={options.dist} is unsupported"
    if options.collectonly:
        return "--collect-only requires full collection"
    if options.maxfail:
        return "-x/--maxfail requires stopping within a file"
    if hasattr(options, "log_file") and (options.log_file or config.getini("log_file")):
        return "a shared log file requires serial execution"
    if hasattr(options, "max_warnings") and (
        options.max_warnings is not None
        or config.getini("max_warnings") not in (None, "")
    ):
        return "--max-warnings needs a session-wide warning count"
    return None


@pytest.hookimpl(tryfirst=True)
def pytest_collection(session: pytest.Session) -> bool | None:
    config = session.config
    options = config.option
    if _worker() or _xdist(config) or not options.numprocesses:
        return None

    count = _auto_workers() if options.numprocesses == "auto" else options.numprocesses
    if count < 0:
        raise pytest.UsageError("-n must be auto or a non-negative integer")
    if options.maxprocesses is not None:
        if options.maxprocesses < 1:
            raise pytest.UsageError("--maxprocesses must be positive")
        count = min(count, options.maxprocesses)
    if options.dist == "no":
        options.dist = "worksteal"

    from .preflight import fallback_reason, full_collection_reason

    reason = fallback_reason(config) or _unsupported(config)
    if reason:
        _fallback(config, reason)
        return None

    if options.dist == "worksteal" and (reason := full_collection_reason(config)):
        options.dist = "loadfile"
        print(
            "pytest-burst: switching from --dist=worksteal to --dist=loadfile "
            f"for full collection ({reason})",
            file=sys.stderr,
        )
    elif (
        options.dist == "loadfile"
        and options.burst_auto_files
        and options.numprocesses == "auto"
        and "PYTEST_XDIST_AUTO_NUM_WORKERS" not in os.environ
        and count > 1
    ):
        # One worker cannot detect a manifest mismatch. Never do this
        # implicitly, even for a single file or an automatic mode switch.
        count = _limit_to_files(config, count)

    # Suppress collection only in the controller. Workers will report the
    # selected items incrementally during the runtest loop.
    config.stash[_workers] = count
    return True


@pytest.hookimpl(tryfirst=True)
def pytest_runtestloop(session: pytest.Session) -> bool | None:
    config = session.config
    if _workers not in config.stash:
        return None

    # A later pytest.main call can run as controller in a former worker.
    from ._controller import ControllerError, run

    try:
        status, fallback = run(session, config.stash[_workers], _uid(config))
    except ControllerError as exc:
        pytest.exit(f"pytest-burst: {exc}", returncode=pytest.ExitCode.INTERNAL_ERROR)

    if fallback:
        # The coordinator verified it had not dispatched any work. Re-enter
        # pytest's normal collection hooks before handing the loop back.
        del config.stash[_workers]
        _fallback(config, fallback)
        config.hook.pytest_collection(session=session)
        return None

    # Pytest derives the usual outcomes from session counts, including
    # failures observed by third-party report hooks.
    if status == pytest.ExitCode.INTERRUPTED:
        raise session.Interrupted("Burst run interrupted")
    if status == pytest.ExitCode.TESTS_FAILED and session.testsfailed:
        return True
    if status == pytest.ExitCode.NO_TESTS_COLLECTED and not session.testscollected:
        return True
    if status:
        pytest.exit(
            f"pytest-burst: coordinator returned exit status {status}",
            returncode=status,
        )
    return True
