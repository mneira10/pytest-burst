"""Validate coverage.py's effective settings before starting any worker tracer."""

from __future__ import annotations

import glob
import hashlib
import json
import os
import re
import site
import warnings
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from coverage import Coverage
    from coverage.config import CoverageConfig

project = pytest.StashKey[dict | None]()

# Compare to this installed coverage.py's defaults. New run options, plugin
# options, path aliases and changes to data collection need a separate review.
_ALLOWED = {
    "config_files_attempted",
    "config_files_read",
    "config_file",
    "_config_contents",
    "branch",
    "source",
    "run_omit",
    "exclude_list",
    "exclude_also",
    "partial_list",
    "partial_also",
    "partial_always_list",
    "fail_under",
    "precision",
    "include_namespace_packages",
    "report_include",
    "report_omit",
    "show_missing",
    "skip_covered",
    "skip_empty",
    "sort",
    "ignore_errors",
    "html_dir",
    "show_contexts",
    "xml_output",
    "xml_package_depth",
    "json_output",
    "json_pretty_print",
}


def _roots(cwd: Path, sources: list[str]) -> list[str]:
    # Preserve coverage.py's distinction between source trees and modules.
    # A src-layout project can be installed under a different distribution
    # name. Check the import itself, without importing the package.
    if len(sources) == 1 and not (cwd / sources[0]).is_dir():
        from ._pyargs import _target

        name = sources[0]
        src = cwd / "src"
        target = _target(name, {src, *map(Path, site.getsitepackages())}, cwd)
        init = src / name / "__init__.py"
        if (
            target is None
            or not target.is_dir()
            or not init.is_file()
            or init.resolve(strict=True) != init
        ):
            raise ValueError("ambiguous coverage package")
        return [str(target)]

    roots: list[Path] = []
    for name in sources:
        path = cwd / name
        if (
            glob.escape(name) != name
            or cwd not in path.parents
            or not path.is_dir()
            or path.resolve(strict=True) != path
            or any(path.is_relative_to(p) or p.is_relative_to(path) for p in roots)
        ):
            raise ValueError("unsafe coverage source tree")
        roots.append(path)
    return list(map(str, roots))


def _digest(cfg: CoverageConfig) -> str:
    # Compare both file bytes and interpreted values (including environment
    # substitutions). Never put a project's file contents in the environment.
    values = vars(cfg).copy()
    digest = hashlib.sha256(values.pop("_config_contents") or b"")
    digest.update(json.dumps(values, sort_keys=True).encode())
    return digest.hexdigest()


def _unchanged(cfg: CoverageConfig, cwd: Path) -> bool:
    path = Path(cfg.config_file)
    return (
        cwd in path.parents
        and path.is_file()
        and path.resolve(strict=True) == path
        and path.read_bytes() == cfg._config_contents
    )


def supported(config: pytest.Config, controller) -> bool:
    from coverage import Coverage
    from coverage.exceptions import CoverageException, CoverageWarning

    cwd = config.invocation_params.dir
    opt = config.option
    cfg = controller.cov.config
    # pytest retains [True] for bare --cov. The plugin passes None so that
    # coverage.py can apply the file's source and branch defaults.
    if not opt.cov_config or not opt.cov_source or len(opt.cov_source) != 1:
        return False
    source = None if opt.cov_source == [True] else opt.cov_source
    if (
        controller.cov_source != source
        or controller.cov_branch != opt.cov_branch
        or controller.cov_config != opt.cov_config
        or type(controller.combining_cov) is not Coverage
    ):
        return False

    try:
        if not cfg.source:
            return False
        if cfg.config_file is not None:
            # Workers have different environment variables. Do not expand
            # variables again in a different process and hope they agree.
            if not _unchanged(cfg, cwd) or re.search(rb"\$\{?\w", cfg._config_contents):
                return False
            if opt.cov_config != ".coveragerc" and cwd / opt.cov_config != Path(
                cfg.config_file
            ):
                return False
        elif opt.cov_config != ".coveragerc" or not (cwd / cfg.source[0]).is_dir():
            return False
        roots = _roots(cwd, cfg.source)
        # A conftest can create a directory after the controller has already
        # classified that same name as an import, or vice versa.
        directories = [cwd / s for s in cfg.source if (cwd / s).is_dir()]
        if list(map(Path, controller.cov._inorout.source_dirs)) != directories:
            return False

        # Use the original option, not the resolved path. Automatic discovery
        # in tox.ini and setup.cfg only reads coverage-prefixed sections.
        args = {
            "config_file": opt.cov_config,
            "source": source,
            "branch": opt.cov_branch,
        }
        with warnings.catch_warnings():
            warnings.simplefilter("error", CoverageWarning)
            parsed = Coverage(**args).config
        defaults = vars(Coverage(config_file=False).config)
        if any(
            vars(parsed)[key] != defaults[key] for key in defaults.keys() - _ALLOWED
        ):
            return False
        # pytest-cov constructs a second Coverage for reporting. Both must
        # still agree with the project file after initial conftests ran.
        expected = vars(parsed) | {"parallel": True}
        if vars(cfg) != expected or vars(controller.combining_cov.config) != (
            expected | {"data_file": str(cwd / ".coverage")}
        ):
            return False
        config.stash[project] = (
            {"args": args, "digest": _digest(parsed), "roots": roots}
            if cfg.config_file is not None
            else None
        )
        return True
    except (
        AttributeError,
        CoverageException,
        CoverageWarning,
        ImportError,
        OSError,
        RuntimeError,
        TypeError,
        ValueError,
    ):
        return False


def worker_coverage(
    cwd: Path, settings: dict, source: list[str], branch: bool, data_file: str
) -> Coverage:
    from coverage import Coverage

    cov = Coverage(**settings["args"])
    # No start(), plugin loading, patches or writes until agreement. Redirect
    # the database before coverage.py initializes the collector.
    if (
        _digest(cov.config) != settings["digest"]
        or cov.config.source != source
        or cov.config.branch != branch
        or _roots(cwd, source) != settings["roots"]
        or not _unchanged(cov.config, cwd)
        or any(key.startswith("COVERAGE_") for key in os.environ)
    ):
        raise RuntimeError("pytest-cov worker configuration differs from controller")
    cov.set_option("run:data_file", data_file)
    return cov


def check_after_start(cwd: Path, settings: dict, cov: Coverage) -> Callable[[], None]:
    # Initial conftests may have changed the import path or live settings.
    expected = _digest(cov.config)

    def check() -> None:
        if (
            expected != _digest(cov.config)
            or not _unchanged(cov.config, cwd)
            or _roots(cwd, cov.config.source) != settings["roots"]
        ):
            raise RuntimeError("pytest-cov worker configuration changed")

    return check
