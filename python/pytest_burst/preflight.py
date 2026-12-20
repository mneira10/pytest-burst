"""Decide whether a configured pytest controller can dispatch individual files.

Only inspect plugins pytest already loaded and directory metadata. Never import
a test or try to predict what arbitrary Python in an unseen conftest will do.
Parametrization must be local to each test. Plugins first registered by a test
module and changes to the tree after this check are outside this guarantee.
"""

from __future__ import annotations

import glob
import os
import stat
from collections.abc import Iterable
from contextlib import AbstractContextManager, nullcontext
from fnmatch import fnmatch
from functools import lru_cache
from itertools import pairwise
from pathlib import Path
from types import ModuleType

import pytest
from _pytest.config import default_plugins
from _pytest.main import pytest_ignore_collect
from _pytest.python import path_matches_patterns
from pluggy import HookCaller, HookImpl

from ._plugins import WORKER_PLUGINS, plugin_reason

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
_VENV_MARKERS = ("pyvenv.cfg", os.path.join("conda-meta", "history"))
_VENV_NAMES = tuple(marker.partition(os.sep)[0] for marker in _VENV_MARKERS)

_FULL_RUN_OPTIONS = (
    "--collect-only",
    "--fixtures",
    "--fixtures-per-test",
    "--setup-only",
    "--setup-plan",
    "--collect-in-virtualenv",
    "--keep-duplicates",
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


def _project_hooks(config: pytest.Config, hook: HookCaller) -> list[HookImpl]:
    manager = config.pluginmanager
    return [
        impl
        for impl in hook.get_hookimpls()
        if isinstance(impl.plugin, ModuleType)
        and impl.plugin in manager._conftest_plugins
    ]


def _wraps(plugin: object, hook: HookCaller) -> bool:
    # Inspect the registered implementation, including specname aliases.
    return any(
        impl.plugin is plugin and (impl.wrapper or impl.hookwrapper)
        for impl in hook.get_hookimpls()
    )


def _project_ignores(config: pytest.Config) -> set[Path]:
    # Even an empty list can override an ancestor's exclusions.
    return {
        Path(vars(module)["__file__"])
        for module in config.pluginmanager._conftest_plugins
        if "collect_ignore" in vars(module)
    }


def _timeout_reason(config: pytest.Config, plugin: ModuleType) -> str | None:
    """Explain a known serial-only plugin. Leave other registrations unknown."""
    manager = config.pluginmanager
    dist = next((d for p, d in manager.list_plugin_distinfo() if p is plugin), None)
    file = vars(plugin).get("__file__")
    if (
        plugin.__name__ != "pytest_timeout"
        or dist is None
        or (dist.project_name or "").lower() != "pytest-timeout"
        or dist.version != "2.4.0"
        or type(file) is not str
        or Path(file) != Path(dist.locate_file("pytest_timeout.py")).absolute()
    ):
        return None
    if [
        ep.value
        for ep in dist.entry_points
        if ep.group == "pytest11" and ep.name == "timeout"
    ] != ["pytest_timeout"]:
        return None

    # Read the plugin's resolved settings, including ini and PYTEST_TIMEOUT.
    # An explicit session limit of zero sets a deadline, unlike an omitted one.
    key = vars(plugin).get("SESSION_EXPIRE_KEY")
    if not isinstance(key, pytest.StashKey) or key not in config.stash:
        return None
    if config.stash[key]:
        return "pytest-timeout session deadline can stop the whole run between tests"
    timeout = vars(config).get("_env_timeout")
    method = vars(config).get("_env_timeout_method")
    if timeout is not None and type(timeout) is not float:
        return None
    if method not in ("signal", "thread"):
        return None
    if timeout is not None and timeout > 0:
        if method == "thread":
            return (
                f"pytest-timeout thread timer ({timeout}s default) "
                "can exit before fixture teardown"
            )
        return (
            f"pytest-timeout signal timer ({timeout}s default) "
            "can be replaced by a thread timer via a marker"
        )
    return "pytest-timeout markers can arm thread timers even with --timeout=0"


def _plugin_reason(config: pytest.Config) -> str | None:
    manager = config.pluginmanager
    active_cov = None
    active_contexts = None
    hypothesis = False
    dist = config.getoption("dist", default=None)
    for name, plugin in manager.list_name_plugin():
        if plugin is None:  # Blocked with -p no:...
            continue
        if name == "_cov":
            # Only the exact instance checked with its installed entry point.
            if plugin is not active_cov:
                return "pytest-cov controller without a verified entry point"
            continue
        if name == "_cov_contexts":
            if plugin is not active_contexts:
                return "pytest-cov contexts without a verified controller"
            continue
        if isinstance(plugin, ModuleType) and plugin in manager._conftest_plugins:
            if "__getattr__" in vars(plugin):
                return f"{name} defines dynamic conftest attributes"
            if "collect_ignore_glob" in vars(plugin):
                return f"{name} sets collect_ignore_glob"
            if "collect_ignore" in vars(plugin):
                from ._collect_ignore import supports_collect_ignore

                if not supports_collect_ignore(name, plugin):
                    return f"{name} sets unsupported collect_ignore"
            # Ask pluggy for effective hook names, including specname aliases.
            for hook in manager.get_hookcallers(plugin) or ():
                if hook.name == "pytest_configure" and hypothesis:
                    from ._profiles import supports_profile

                    hooks = _project_hooks(config, hook)
                    if len(hooks) == 1 and supports_profile(hooks[0]):
                        continue
                # Placement workers see the entire selection and agree on
                # final node IDs and keys, including marks added by this hook.
                if hook.name == "pytest_collection_modifyitems":
                    if dist in ("loadfile", "loadscope", "loadgroup"):
                        continue
                    if dist == "worksteal":
                        from ._collection import supports_modifyitems

                        hooks = _project_hooks(config, hook)
                        if len(hooks) == 1 and supports_modifyitems(hooks[0]):
                            continue
                    return (
                        f"{name} implements {hook.name} outside the automatic subset "
                        "(use --dist=loadfile only if safe to repeat on each worker)"
                    )
                if hook.name not in _PER_TEST_HOOKS:
                    return f"{name} implements {hook.name}"
            continue

        if isinstance(plugin, ModuleType):
            module = plugin.__name__
            if name == "timeout" and (reason := _timeout_reason(config, plugin)):
                return reason
        elif isinstance(plugin, type):  # e.g. LegacyTmpdirPlugin on pytest 8
            module = plugin.__module__
        else:
            module = type(plugin).__module__
        if module in _TRUSTED_MODULES:
            continue
        if isinstance(plugin, ModuleType) and name in WORKER_PLUGINS:
            if reason := plugin_reason(config, name, plugin):
                return reason
            if name == "pytest_cov":
                active_cov = manager.getplugin("_cov")
                if active_cov is not None:
                    active_contexts = manager.getplugin("_cov_contexts")
            if name == "hypothesispytest":
                # Only a verified entry point loaded before project hooks.
                hypothesis = True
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
        reason = f"unknown pytest plugin {name} ({module})"
        if _wraps(plugin, config.hook.pytest_runtest_protocol) and _wraps(
            plugin, config.hook.pytest_fixture_setup
        ):
            return (
                f"{reason} wraps pytest_runtest_protocol and pytest_fixture_setup. "
                "Use -n 0 to keep fixture setup and cleanup in one process"
            )
        return reason
    return None


def _unsupported_path(value: str) -> bool:
    # Rust collapses leading // on POSIX. On Windows, drive-relative paths
    # depend on per-drive state and rooted paths changed meaning in Python 3.13.
    if os.name != "nt":
        return value.startswith("//")
    path = Path(value)
    return (
        bool(path.drive) != bool(path.root)
        or len(path.drive) > 2  # UNC and device prefixes
        or not value.isascii()  # normcase can use Windows-specific case mappings
    )


def _is_link(path: Path | os.DirEntry[str]) -> bool:
    # Directory junctions can also create cycles on Windows.
    return path.is_symlink() or (
        os.name == "nt"
        and bool(
            path.stat(follow_symlinks=False).st_file_attributes
            & stat.FILE_ATTRIBUTE_REPARSE_POINT
        )
    )


def _pattern_reason(config: pytest.Config) -> str | None:
    """Limit native matching to literal text, stars and question marks."""
    for option, values in (
        ("python_files", config.getini("python_files")),
        ("norecursedirs", config.getini("norecursedirs")),
        ("--ignore", config.option.ignore or ()),
        ("--ignore-glob", config.option.ignore_glob or ()),
    ):
        for value in values:
            if not isinstance(value, str) or _unsupported_path(value):
                return f"unsupported {option} path"
            value.encode("utf-8")
            # --ignore compares paths literally. Ignore globs, unlike the
            # two ini options, are made absolute before fnmatch.
            if option == "--ignore-glob":
                value = os.path.abspath(value)
            if option != "--ignore" and "[" in value:
                return f"unsupported {option} pattern {value}"
    return None


def _worker_conftest_reason(config: pytest.Config, paths: set[Path]) -> str | None:
    """Workers start without positional args, before receiving a file."""
    # --pyargs workers start with the same positional arguments as pytest.
    if (
        config.option.pyargs
        or config.option.noconftest
        or config.args_source != pytest.Config.ArgsSource.ARGS
    ):
        return None
    cwd = config.invocation_params.dir
    testpaths = config.getini("testpaths") if cwd == config.rootpath else []
    # Avoid expanding a potentially recursive glob just to check startup.
    if any(glob.has_magic(p) or "::" in p for p in testpaths):
        return "ambiguous worker conftests from testpaths"
    anchors = [Path(os.path.abspath(p)) for p in testpaths if Path(p).exists()]
    manager = config.pluginmanager
    # An explicitly selected directory can load a test*/conftest.py that
    # --ignore later prunes. All workers could agree while missing its hook.
    required = {
        Path(impl.plugin_name)
        for impl in _project_hooks(config, config.hook.pytest_collection_modifyitems)
    }
    # Even a hook-free conftest can register a Hypothesis profile. It must
    # run before pytest_configure, not when a worker collects the first file.
    hypothesis = manager.hasplugin("hypothesispytest")
    if hypothesis:
        required.update(Path(p.__file__) for p in manager._conftest_plugins)
    ignores = _project_ignores(config)
    required.update(ignores)
    for anchor in anchors or [cwd]:
        if anchor in paths and not required:
            continue
        # Pytest also loads conftests immediately below test* directories
        # before applying ignores. Never import an unseen one to check it.
        if anchor.is_dir():
            candidates = list(anchor.glob("test*/conftest.py"))
        else:
            anchor = anchor.parent
            candidates = []
        candidates.extend(
            parent / "conftest.py" for parent in (anchor, *anchor.parents)
        )
        for path in candidates:
            required.discard(path)
            if (
                manager._is_in_confcutdir(path.parent)
                and not manager.hasplugin(str(path))
                and path.is_file()
            ):
                return f"unloaded worker conftest {path}"
    if missing := required & ignores:
        return f"worker startup may omit collect_ignore in {min(missing)}"
    if required:
        if hypothesis:
            return (
                f"worker startup may omit Hypothesis configuration in {min(required)}"
            )
        return f"worker startup may omit collection hook in {min(required)}"
    return None


def _import_collision(
    config: pytest.Config, names: dict[str, str | None], parent: str, name: str
) -> bool:
    """Separate workers can hide pytest's import-file-mismatch error.

    Check both paths for a repeated basename. None means selection is
    certain, including explicit files.
    """

    def selected(directory: str) -> bool:
        path = Path(directory, name)
        return path_matches_patterns(path, config.getini("python_files")) and not (
            pytest_ignore_collect(collection_path=path, config=config)
        )

    if not selected(parent):
        return False
    first = names[name]
    names[name] = None
    return first is None or selected(first)


def _maybe_venv(directory: str) -> bool:
    """Rule out pytest 8.4 and 9's venv markers without building Paths."""
    for marker in _VENV_MARKERS:
        try:
            os.stat(os.path.join(directory, marker))
        except FileNotFoundError:
            continue
        except OSError:
            pass  # Leave errors and marker file types to pytest_ignore_collect.
        return True
    return False


def _directory_entries(
    config: pytest.Config, directory: str, check_venv: bool
) -> AbstractContextManager[Iterable[os.DirEntry[str]]]:
    if not check_venv:
        return os.scandir(directory)
    # Rule out both markers before processing even one conftest or duplicate.
    # Only trust a complete ASCII listing, accounting for case-insensitive
    # volumes. Bound the buffer and stream larger directories as before.
    if os.name == "posix":
        try:
            with os.scandir(directory) as entries:
                children = []
                for entry in entries:
                    name = entry.name
                    if (
                        len(children) == 128
                        or not name.isascii()
                        or name.lower() in _VENV_NAMES
                    ):
                        break
                    children.append(entry)
                else:
                    return nullcontext(children)
        except (OSError, UnicodeError):
            # A marker can be accessible even when the listing is not.
            if pytest_ignore_collect(collection_path=Path(directory), config=config):
                return nullcontext(())
            raise
    if _maybe_venv(directory) and pytest_ignore_collect(
        collection_path=Path(directory), config=config
    ):
        return nullcontext(())
    return os.scandir(directory)


def _directory_reason(
    config: pytest.Config, roots: list[str], names: dict[str, str | None]
) -> str | None:
    """Check selected trees once. Leave ordinary file matching to Rust."""
    manager = config.pluginmanager
    check_conftest = not config.option.noconftest
    check_imports = config.option.importmode != "importlib"
    python_files = config.getini("python_files")
    patterns = config.getini("norecursedirs")
    # Project exclusions depend on the nearest applicable conftest. Let
    # pytest check discovered directories before scanning their contents.
    project_ignores = bool(_project_ignores(config))
    ignored = {os.path.normcase(os.path.abspath(p)) for p in config.option.ignore or ()}
    globs = [os.path.abspath(p) for p in config.option.ignore_glob or ()]
    basename_only = all(
        "/" not in pattern and os.sep not in pattern for pattern in patterns
    )

    @lru_cache
    def excluded_name(name: str) -> bool:
        return name == "__pycache__" or any(fnmatch(name, p) for p in patterns)

    @lru_cache
    def possible_test(name: str) -> bool:
        # Rule out repeated helpers like __init__.py by basename alone.
        # Leave path patterns and per-file ignores to _import_collision.
        return any("/" in p or os.sep in p or fnmatch(name, p) for p in python_files)

    # Explicit roots bypass pytest_ignore_collect, including venv detection.
    pending = [(root, False) for root in roots]
    while pending:
        directory, check_venv = pending.pop()
        with _directory_entries(config, directory, check_venv) as entries:
            for entry in entries:
                name = entry.name
                if not name.isascii():
                    # Rust requires UTF-8 paths, including non-test entries.
                    name.encode("utf-8")
                    if os.name == "nt":
                        return f"unsupported Windows path {entry.path}"
                is_dir = entry.is_dir()
                # File ignores don't prevent loading a directory's conftest.
                if (
                    not is_dir
                    and check_conftest
                    and name.casefold() == "conftest.py"
                    and not manager.hasplugin(entry.path)
                ):
                    return f"unloaded conftest {entry.path}"
                python_file = not is_dir and name.endswith(".py")
                if python_file and check_imports:
                    if name not in names:
                        names[name] = directory
                    elif possible_test(name) and _import_collision(
                        config, names, directory, name
                    ):
                        return f"possible import collision for {name}"
                link = _is_link(entry) and (
                    is_dir or python_file or not entry.is_file()
                )
                # Path.suffix differs between Python versions for e.g. ..py.
                ambiguous = (is_dir or python_file) and (
                    "[" in name
                    or "::" in name
                    or (name.startswith("..") and name.lstrip(".") == "py")
                )
                if not (is_dir or link or ambiguous):
                    # fnmatch folds case on Windows, including the .txt suffix.
                    if python_file or (os.name != "nt" and not name.endswith(".txt")):
                        continue
                    if not fnmatch(name, "test*.txt"):
                        continue
                # DirEntry already identified directories. Ask pytest about
                # every potential exclusion or hazard, never invoke hooks.
                needs_check = (
                    not is_dir
                    or project_ignores
                    or link
                    or ambiguous
                    or not basename_only
                    or excluded_name(name)
                    or (ignored and os.path.normcase(entry.path) in ignored)
                    or (globs and any(fnmatch(entry.path, p) for p in globs))
                )
                if needs_check and pytest_ignore_collect(
                    collection_path=Path(entry.path), config=config
                ):
                    continue
                if link:
                    return f"symlink or junction at {entry.path}"
                if ambiguous:
                    return f"ambiguous pytest path {entry.path}"
                if is_dir:
                    pending.append((entry.path, not needs_check))
                else:
                    # Rust also rejects these with -p no:doctest.
                    return f"possible doctest {entry.path}"
    return None


def _selector_parts(selector: str) -> tuple[str, ...]:
    # A class contains its methods and a function contains its parameters.
    # Everything from the first '[' is opaque, even '::' or another '['.
    base, bracket, parameter = selector.partition("[")
    parts = tuple(base.split("::"))
    return (*parts, bracket + parameter) if bracket else parts


def _basetemp_reason(config: pytest.Config, paths: set[Path]) -> str | None:
    """Only initialize a dedicated base before workers collect the suite."""
    value = config.option.basetemp
    factory = getattr(config, "_tmp_path_factory", None)
    base = getattr(factory, "_given_basetemp", None)
    if base is None:
        return "--basetemp requires pytest's temporary directory factory"

    @lru_cache
    def identity(path: Path) -> tuple[int, int]:
        # Different spellings can refer to the same directory even on POSIX
        # (for example, case-insensitive macOS volumes).
        info = path.stat()
        return info.st_dev, info.st_ino

    try:
        # Pytest's factory uses abspath, which can disagree with resolve for
        # paths containing links and '..'. Never clean an ambiguous directory.
        str(base).encode("utf-8")
        if (
            _unsupported_path(value)
            or Path(value).resolve() != base
            or base.parent.resolve(strict=True) != base.parent
            or not base.parent.is_dir()
            or base.is_symlink()
            or (
                base.exists()
                and (not base.is_dir() or _is_link(base) or os.path.ismount(base))
            )
        ):
            return "unsupported --basetemp path"

        # Clearing a target before discovery can silently remove tests or
        # fixtures. Conversely, streaming discovery must not walk worker output.
        parents = {identity(parent) for parent in base.parents}
        existing = identity(base) if base.exists() else None
        protected = paths | {config.invocation_params.dir, config.rootpath}
        if config.inipath is not None:
            protected.add(config.inipath)
        protected.update(
            Path(p.__file__) for p in config.pluginmanager._conftest_plugins
        )
        for path in protected:
            if path.resolve(strict=True) != path:
                return f"ambiguous path {path} with --basetemp"
            if identity(path) in parents or (
                existing is not None
                and any(identity(p) == existing for p in (path, *path.parents))
            ):
                return f"--basetemp overlaps {path}"
    except (OSError, RuntimeError, UnicodeError) as error:
        return f"cannot inspect --basetemp ({error})"
    return None


def _target_reason(config: pytest.Config) -> str | None:
    modules = None
    if config.option.pyargs:
        from ._pyargs import resolve

        modules = resolve(config)
        if modules is None:
            return "unsupported or ambiguous --pyargs selection"

    paths: set[Path] = set()
    selectors: dict[Path, list[tuple[str, ...]]] = {}
    by_filename: dict[str, list[tuple[str, ...]]] = {}
    directories = []
    names: dict[str, str | None] = {}
    for arg in config.args:  # Includes pytest's expansion of testpaths.
        arg.encode("utf-8")
        filename, separator, selector = arg.partition("::")
        # Only an identical spelling with another nonempty selector can
        # reuse the checked target. Aliases still go through path validation.
        if selector and (group := by_filename.get(filename)) is not None:
            group.append(_selector_parts(selector))
            continue
        path = (
            modules[filename]
            if modules is not None
            else Path(os.path.abspath(config.invocation_params.dir / filename))
        )
        if (
            (separator and not selector)
            or "[" in str(path)
            or "::" in str(path)
            or _unsupported_path(filename)
            or _unsupported_path(str(path))
        ):
            return f"ambiguous collection target {arg}"
        if path in paths:
            if not separator or path not in selectors:
                return f"ambiguous collection target {arg}"
            selectors[path].append(_selector_parts(selector))
            continue
        if _is_link(path):
            return f"symlinked collection target {arg}"
        paths.add(path)
        if path.is_dir() and not separator:
            directories.append(str(path))
        elif path.suffix != ".py" or not path.is_file():
            return f"unsupported collection target {arg}"
        elif config.option.importmode != "importlib":
            if path.name in names:
                return f"possible import collision for {path.name}"
            names[path.name] = None
        if separator:
            selectors[path] = [_selector_parts(selector)]
            by_filename[filename] = selectors[path]

    if config.option.basetemp is not None and (
        reason := _basetemp_reason(config, paths)
    ):
        return reason

    # pytest 8 and 9 handle duplicate and overlapping arguments differently.
    for path, group in selectors.items():
        if len(group) > 1:
            group.sort()
            for parent, child in pairwise(group):
                if child[: len(parent)] == parent:
                    return f"duplicate or overlapping node IDs for {path}"
    for path in paths:
        if any(parent in paths for parent in path.parents):
            return f"overlapping collection target {path}"
    return _worker_conftest_reason(config, paths) or _directory_reason(
        config, directories, names
    )


def full_collection_reason(config: pytest.Config) -> str | None:
    """Explain why an approved worksteal run needs full worker collection."""
    if config.getoption("doctestmodules", default=False):
        # Pytest can collect examples outside python_files and can produce
        # two independent module collectors for the same Python file.
        return "--doctest-modules requires pytest's module collectors"
    if hooks := _project_hooks(config, config.hook.pytest_collection_modifyitems):
        return f"{hooks[0].plugin_name} implements pytest_collection_modifyitems"
    # Streaming turns discovered children into explicit file arguments,
    # which would bypass pytest's own scoped ignore checks.
    if ignores := _project_ignores(config):
        return f"{min(ignores)} sets collect_ignore"
    if config.option.pyargs:
        return "--pyargs needs pytest's module resolution"
    if config.pluginmanager.hasplugin("randomly") and config.option.randomly_reorganize:
        return "pytest-randomly reorders the full selection"
    if config.pluginmanager.hasplugin("hypothesispytest"):
        return "Hypothesis draws constants from all collected modules"
    return None


def fallback_reason(config: pytest.Config) -> str | None:
    """Return a reason for regular pytest collection, or None before dispatch."""
    if not (8, 4) <= pytest.version_tuple[:2] < (10, 0):
        return f"unsupported pytest version {pytest.__version__}"
    for option in _FULL_RUN_OPTIONS:
        if value := config.getoption(option, default=None):
            if option == "--maxfail":
                return (
                    f"--maxfail={value} requires stopping before the next test starts"
                )
            return f"{option} requires regular pytest"
    # Unset in pytest 9.1 is "", in 9.2 it is None. Zero is a real limit.
    if hasattr(config.option, "max_warnings") and (
        config.option.max_warnings is not None
        or config.getini("max_warnings") not in (None, "")
    ):
        return "--max-warnings requires suite-wide warning counts"

    reason = _plugin_reason(config)
    if reason:
        return reason
    if not config.pluginmanager.hasplugin("python"):
        return "pytest's Python collector is disabled"
    # Pytest normally validates unknown options at the end of collection.
    unknown = config._get_unknown_ini_keys()
    if unknown:
        return f"unknown pytest configuration option {min(unknown)}"
    try:
        if Path.cwd() != config.invocation_params.dir:
            return "working directory changed before collection"
        return _pattern_reason(config) or _target_reason(config)
    except (OSError, UnicodeError) as error:
        return f"cannot inspect collection paths ({error})"
