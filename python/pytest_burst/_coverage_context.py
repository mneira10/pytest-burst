"""Run pytest-cov's test context hooks on the worker that executes the item."""

from __future__ import annotations

from types import FunctionType, ModuleType

import pytest

_HOOKS = {"pytest_runtest_setup", "pytest_runtest_call", "pytest_runtest_teardown"}


def context_reason(
    config: pytest.Config, module: ModuleType, plugin, mode: str | None
) -> str | None:
    manager = config.pluginmanager
    contexts = manager.getplugin("_cov_contexts")
    if mode is None and contexts is None and plugin.options.cov_context is None:
        return None
    controller = plugin.cov_controller
    if (
        mode != "test"
        or plugin.options.cov_context != mode
        or not controller.started
        or not _valid_hooks(manager, module, contexts, controller)
    ):
        return "pytest-cov --cov-context=test requires the installed test context hooks"
    return _tracer_reason(controller.cov)


def _valid_hooks(manager, module, contexts, controller) -> bool:
    if (
        type(contexts) is not vars(module).get("TestContextPlugin")
        or vars(contexts).keys() != {"cov_controller"}
        or contexts.cov_controller is not controller
        or {hook.name for hook in manager.get_hookcallers(contexts) or ()} != _HOOKS
    ):
        return False
    for name in _HOOKS | {"switch_context"}:
        method = vars(type(contexts)).get(name)
        if (
            not isinstance(method, FunctionType)
            or method.__globals__ is not vars(module)
            or method.__code__.co_filename != module.__file__
            or method.__name__ != name
        ):
            return False
    return True


def _tracer_reason(cov) -> str | None:
    # sysmon can disable a line after the first hit, losing subsequent tests.
    # Check the actual running core. Older coverage.py 7.x has no
    # supports_dynamic_contexts flag, but distinguishes both tracing cores.
    core = getattr(cov, "_core", None)
    if not getattr(core, "systrace", False) or not getattr(
        core, "supports_dynamic_contexts", True
    ):
        return "pytest-cov --cov-context=test needs ctrace or pytrace (sysmon is unsupported)"
    if cov.config.dynamic_context or cov.config.context:
        return "pytest-cov --cov-context=test requires no other coverage.py contexts"
    return None


class WorkerContexts:
    def __init__(self, controller):
        from pytest_cov.plugin import TestContextPlugin

        self.contexts = TestContextPlugin(controller)
        self.cov = controller.cov
        self.save = self.cov.save
        self.last_item = None

    def pytest_sessionstart(self, session):
        if reason := _tracer_reason(self.cov):
            raise RuntimeError(reason)
        if not session.config.pluginmanager.register(self.contexts, "_cov_contexts"):
            raise RuntimeError("pytest-cov worker context hooks are blocked")

    def pytest_runtest_teardown(self, item):
        self.last_item = item

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_collection(self):
        # Streaming interleaves collection and execution. Don't charge later
        # imports to the preceding test, even on a wholly deselected file.
        if self.last_item is None:
            return (yield)
        self.cov.switch_context("")
        try:
            return (yield)
        finally:
            # Session fixture finalizers can still run during shutdown.
            self.contexts.switch_context(self.last_item, "teardown")

    def verify(self, manager, module, controller):
        if manager.getplugin("_cov_contexts") is not self.contexts or not _valid_hooks(
            manager, module, self.contexts, controller
        ):
            raise RuntimeError("pytest-cov worker context hooks are no longer active")
        # Context switches flush incremental data. A readable file alone
        # doesn't guarantee the final teardown was saved.
        if self.cov.save != self.save:
            raise RuntimeError("pytest-cov worker save method was replaced")
