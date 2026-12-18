"""Recognize a project Hypothesis profile without running the hook again."""

from __future__ import annotations

import ast
import sys
from datetime import timedelta
from pathlib import Path
from types import FunctionType, ModuleType

import pytest
from pluggy import HookImpl


def _setting(option: ast.keyword, health: type) -> bool:
    match option.arg, option.value:
        case "max_examples", ast.Constant(value):
            return type(value) is int
        case "derandomize", ast.Constant(value):
            return type(value) is bool
        case "database", ast.Constant(None):
            return True
        case "deadline", ast.Constant(value):
            return value is None or type(value) in (int, float)
        case "deadline", ast.Call(ast.Name("timedelta"), [], units):
            return all(
                unit.arg is not None
                and isinstance(unit.value, ast.Constant)
                and type(unit.value.value) in (int, float)
                for unit in units
            )
        case "suppress_health_check", ast.List(checks) | ast.Tuple(checks):
            return all(
                isinstance(check, ast.Attribute)
                and isinstance(check.value, ast.Name)
                and check.value.id == "HealthCheck"
                and type(vars(health).get(check.attr)) is health
                for check in checks
            )
    return False


def _profile(body: list[ast.stmt], health: type) -> bool:
    match body:
        case [
            ast.Expr(
                ast.Call(
                    ast.Attribute(ast.Name("settings"), "register_profile"),
                    [ast.Constant(str() as name), *args],
                    options,
                )
            ),
            ast.Expr(
                ast.Call(
                    ast.Attribute(ast.Name("settings"), "load_profile"),
                    [ast.Constant(str() as loaded)],
                    [],
                )
            ),
        ] if name == loaded:
            # Both register_profile(name, **options) and
            # register_profile(name, settings(**options)) are supported.
            if args:
                match args:
                    case [ast.Call(ast.Name("settings"), [], keywords)] if not options:
                        options = keywords
                    case _:
                        return False
            return all(_setting(option, health) for option in options)
    return False


def _literal(value: ast.expr) -> bool:
    return all(
        isinstance(node, (ast.Constant, ast.List, ast.Tuple, ast.Load))
        for node in ast.walk(value)
    )


def _definition(node: ast.FunctionDef, imported: set[str]) -> bool:
    # Default expressions, annotations and decorators can run at import.
    if (
        node.returns
        or getattr(node, "type_params", ())
        or any(not isinstance(n, (ast.arguments, ast.arg)) for n in ast.walk(node.args))
    ):
        return False
    if not node.decorator_list:
        return True
    if "pytest" not in imported or node.name == "pytest_configure":
        return False
    match node.decorator_list:
        case [ast.Attribute(ast.Name("pytest"), "fixture")]:
            return True
        case [ast.Call(ast.Attribute(ast.Name("pytest"), "fixture"), [], options)]:
            return all(option.arg and _literal(option.value) for option in options)
    return False


def _list_update(node: ast.If, namespace: dict, lists: set[str]) -> bool:
    # Unrelated module data may include conditional additions to a local
    # list. Keep imported objects and calls with computed arguments out.
    test = node.test
    if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        test = test.operand
    if not isinstance(test, ast.Name) or type(namespace.get(test.id)) is not bool:
        return False
    for statement in node.body + node.orelse:
        match statement:
            case ast.Expr(
                ast.Call(ast.Attribute(ast.Name(name), "extend"), [values], [])
            ) if name in lists and _literal(values):
                continue
            case _:
                return False
    return True


def _configuration(
    tree: ast.Module, fn: FunctionType, bindings: dict
) -> ast.FunctionDef | None:
    namespace = fn.__globals__
    imported = set()
    lists = set()
    function = None
    for node in tree.body:
        match node:
            case ast.Import() | ast.ImportFrom():
                for alias in node.names:
                    name = alias.asname or alias.name.partition(".")[0]
                    if name == "*" or name in lists:
                        return None
                    if name in bindings:
                        origin, expected = bindings[name]
                        if (
                            name != alias.name
                            or getattr(node, "module", None) != origin
                            or getattr(node, "level", 0)
                            or namespace.get(name) is not expected
                        ):
                            return None
                        imported.add(name)
            case ast.FunctionDef(name=name) if _definition(node, imported):
                if name in bindings or name in lists:
                    return None
                if name == "pytest_configure":
                    if function or node.lineno != fn.__code__.co_firstlineno:
                        return None
                    function = node
            case ast.Expr(ast.Constant()):
                continue
            case ast.Assign([ast.Name(name)], value) if _literal(value):
                if name in bindings or name in lists:
                    return None
                if isinstance(value, ast.List):
                    lists.add(name)
            case ast.If() if _list_update(node, namespace, lists):
                continue
            case _:
                return None
    if function is None or any(
        isinstance(node, ast.Name) and node.id not in imported
        for node in ast.walk(function)
    ):
        return None
    return function


def supports_profile(impl: HookImpl) -> bool:
    """Require one ordinary definition with unconditional, unshadowed imports."""
    fn = impl.function
    namespace = vars(impl.plugin)
    if (
        impl.wrapper
        or impl.hookwrapper
        or impl.tryfirst
        or impl.trylast
        or impl.argnames != ("config",)
        or not isinstance(fn, FunctionType)
        or fn is not namespace.get("pytest_configure")
        or fn.__globals__ is not namespace
        or fn.__code__.co_filename != impl.plugin_name
        or fn.__code__.co_varnames != ("config",)
        or fn.__closure__
    ):
        return False
    try:
        tree = ast.parse(Path(impl.plugin_name).read_bytes())
    except (OSError, ValueError, SyntaxError, RecursionError):
        return False

    # Check the already loaded implementation without importing Hypothesis
    # or resolving project attributes during preflight.
    loaded = sys.modules.get("hypothesis._settings")
    if not isinstance(loaded, ModuleType):
        return False
    health = vars(loaded).get("HealthCheck")
    settings = vars(loaded).get("settings")
    if not isinstance(health, type) or not isinstance(settings, type):
        return False
    bindings = {
        "settings": ("hypothesis", settings),
        "HealthCheck": ("hypothesis", health),
        "timedelta": ("datetime", timedelta),
        "pytest": (None, pytest),
    }
    function = _configuration(tree, fn, bindings)
    return function is not None and _profile(function.body, health)
