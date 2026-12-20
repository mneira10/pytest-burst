"""Recognize simple selection hooks without executing project code."""

from __future__ import annotations

import ast
from pathlib import Path
from types import FunctionType

import pytest
from pluggy import HookImpl

_HOOK = "pytest_collection_modifyitems"
_BUILTINS = {"all", "any", "len", "list", "reversed", "sorted", "str"}
_METHODS = {
    "add_marker",
    "append",
    "clear",
    "endswith",
    "extend",
    "get_closest_marker",
    "pop",
    "remove",
    "reverse",
    "sort",
    "startswith",
}
_FIELDS = {"fixturenames", "keywords", "name", "nodeid", "originalname", "path"}


def _guarded_marker_args(body: list[ast.stmt]) -> set[ast.AST]:
    # Match the entire loop so neither the item nor the marker can be rebound.
    # Only these two reads may escape the normal attribute check below.
    match body:
        case [
            ast.For(
                ast.Name(item),
                ast.Name("items"),
                [
                    ast.Assign([ast.Name(marker)], lookup),
                    ast.If(
                        ast.BoolOp(ast.And(), [ast.Name(present), condition]),
                        [ast.Expr(action)],
                        [],
                    ),
                ],
                [],
            )
        ] if present == marker and len({"items", item, marker}) == 3:
            pass
        case _:
            return set()
    match lookup, action:
        case (
            ast.Call(
                ast.Attribute(ast.Name(source), "get_closest_marker"),
                [ast.Constant(str())],
                [],
            ),
            ast.Call(
                ast.Attribute(ast.Name(target), "add_marker"),
                [ast.Attribute(ast.Attribute(ast.Name("pytest"), "mark"), _)],
                [],
            ),
        ) if source == target == item:
            pass
        case _:
            return set()

    # marker and (not marker.args or marker.args[0])
    match condition:
        case ast.BoolOp(
            ast.Or(),
            [
                ast.UnaryOp(ast.Not(), ast.Attribute(ast.Name(empty), "args") as args),
                ast.Subscript(
                    ast.Attribute(ast.Name(first), "args") as values,
                    ast.Constant(index),
                ),
            ],
        ) if empty == first == marker and type(index) is int and index == 0:
            return {args, values}
    return set()


def _selection_only(function: ast.FunctionDef, impl: HookImpl) -> bool:
    # Follow syntax only. Never resolve project attributes or invoke helpers.
    # Even a read of config.option can differ between controller and worker.
    namespace = vars(impl.plugin)
    nodes = [n for stmt in function.body for n in ast.walk(stmt)]
    names = {
        n.id for n in nodes if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)
    }
    names.update(n.arg for n in nodes if isinstance(n, ast.arg))
    if names.intersection({"config", "session", "pytest"} | _BUILTINS):
        return False
    names.update({"items", *_BUILTINS})
    names.difference_update(namespace)  # Includes shadowed builtins.
    if namespace.get("pytest") is pytest:
        names.add("pytest")

    allowed = _guarded_marker_args(function.body)
    # ast.walk visits parents first. Allow config and its hook relay only
    # as part of the exact deselection call, never as arbitrary values.
    for node in nodes:
        if node in allowed:
            continue
        match node:
            case ast.Call(
                func=ast.Attribute(
                    ast.Attribute(ast.Name("config") as config, "hook") as relay,
                    "pytest_deselected",
                ) as hook
            ) if "config" in impl.argnames:
                allowed.update((config, relay, hook))
            case ast.Call(func=ast.Name(name)) if name in _BUILTINS:
                continue
            case ast.Call(func=ast.Attribute(attr=name)) if name in _METHODS:
                continue
            case ast.Call(func=ast.Attribute(ast.Name("pytest"), "UsageError")):
                continue
            case ast.Call(
                func=ast.Attribute(ast.Attribute(ast.Name("pytest"), "mark"), "skip")
            ):
                continue
            case ast.Call() | ast.NamedExpr() | ast.Yield() | ast.YieldFrom():
                return False
            case ast.Name(name) if name not in names:
                return False
            case ast.Attribute(ast.Name("pytest"), "mark" | "UsageError", ast.Load()):
                continue
            case ast.Attribute(
                ast.Attribute(ast.Name("pytest"), "mark"), name, ast.Load()
            ) if not name.startswith("_"):
                continue
            case ast.Attribute(attr=name, ctx=ast.Load()) if (
                name in _METHODS or name in _FIELDS
            ):
                continue
            case ast.Attribute():
                return False
            case ast.Subscript(ast.Name("items"), _, ast.Store()):
                continue
            case ast.Subscript(ctx=ast.Store()):
                return False
            case (
                ast.If()
                | ast.For()
                | ast.Assign()
                | ast.Expr()
                | ast.Return()
                | ast.Assert()
                | ast.Raise()
                | ast.Pass()
                | ast.Continue()
                | ast.Break()
            ):
                continue
            case ast.stmt():
                return False
    return True


def supports_modifyitems(impl: HookImpl) -> bool:
    """Only an ordinary, unconditional conftest definition can be promoted."""
    fn = impl.function
    namespace = vars(impl.plugin)
    if (
        impl.wrapper
        or impl.hookwrapper
        or "items" not in impl.argnames
        or not isinstance(fn, FunctionType)
        or fn is not namespace.get(_HOOK)
        or fn.__globals__ is not namespace
        or fn.__code__.co_filename != impl.plugin_name
        or fn.__defaults__
        or fn.__kwdefaults__
        or fn.__closure__
    ):
        return False
    try:
        module = ast.parse(Path(impl.plugin_name).read_bytes())
    except (OSError, ValueError, SyntaxError, RecursionError):
        return False

    # Reject conditional registration and top-level executable statements.
    function = None
    for node in module.body:
        match node:
            case ast.FunctionDef(name=name) if name == _HOOK:
                if function is not None:
                    return False
                function = node
            case ast.Import() | ast.ImportFrom() | ast.FunctionDef():
                continue
            case ast.Expr(ast.Constant()) | ast.Assign([ast.Name()], ast.Constant()):
                continue
            case _:
                return False
    if function is None or (
        function.decorator_list and namespace.get("pytest") is not pytest
    ):
        return False
    for decorator in function.decorator_list:
        match decorator:
            case ast.Call(ast.Attribute(ast.Name("pytest"), "hookimpl"), [], options):
                if any(
                    option.arg not in ("tryfirst", "trylast")
                    or not isinstance(option.value, ast.Constant)
                    for option in options
                ):
                    return False
            case _:
                return False
    first = (function.decorator_list or [function])[0]
    return first.lineno == fn.__code__.co_firstlineno and _selection_only(
        function, impl
    )
