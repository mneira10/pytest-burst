"""Reproduce pytest-randomly's controller/worker seed handoff."""

from __future__ import annotations

import sys
from importlib.metadata import distributions

import pytest

_HOOKS = {
    "pytest_addoption",
    "pytest_configure",
    "pytest_report_header",
    "pytest_collection_modifyitems",
    "pytest_runtest_setup",
    "pytest_runtest_call",
    "pytest_runtest_teardown",
}
_OPTIONS = {"randomly_seed", "randomly_reset_seed", "randomly_reorganize"}


def hooks_for(version: str) -> set[str] | None:
    # 5.1 moved initial seeding out of the terminal header and started
    # reading workerinput even for an explicit --randomly-seed.
    if version == "5.1.0":
        return _HOOKS | {"pytest_sessionstart"}
    if version in {"3.16.0", "4.0.0", "4.0.1", "4.1.0", "5.0.0"}:
        return _HOOKS
    return None


def unsupported(config: pytest.Config) -> str | None:
    options = {
        key: value
        for key, value in vars(config.option).items()
        if key.startswith("randomly_")
    }
    if (
        options.keys() != _OPTIONS
        or type(options["randomly_seed"]) is not int
        or type(options["randomly_reorganize"]) is not bool
    ):
        return "unsupported pytest-randomly options"
    if options["randomly_reset_seed"] is not True:
        return "--randomly-dont-reset-seed requires a single random stream"
    # Third-party seeders can change the state after the plugin reseeds.
    # A python -m worker also searches cwd, even with --noconftest. Inspect
    # metadata only, without importing a seeder the controller hasn't seen.
    paths = [str(config.invocation_params.dir), *sys.path]
    try:
        if any(
            ep.group == "pytest_randomly.random_seeder"
            for dist in distributions(path=paths)
            for ep in dist.entry_points
        ):
            return "custom pytest-randomly seeders require regular pytest"
    except (OSError, ValueError) as error:
        return f"cannot inspect pytest-randomly seeders ({error})"
    return None


def worker_args(config: pytest.Config) -> list[str]:
    # pytest_configure has already resolved default/last and updated the cache.
    # Never ask a worker to generate or look up a seed independently.
    args = [f"--randomly-seed={config.option.randomly_seed}"]
    if not config.option.randomly_reorganize:
        args.append("--randomly-dont-reorganize")
    return args


def configure_worker(config: pytest.Config) -> None:
    """Supply xdist's workerinput key before pytest-randomly configures itself."""
    if not config.pluginmanager.hasplugin("randomly"):
        return
    seed = config.option.randomly_seed
    if type(seed) is not int:
        raise pytest.UsageError("Burst worker requires a resolved --randomly-seed")
    config.workerinput["randomly_seed"] = seed
