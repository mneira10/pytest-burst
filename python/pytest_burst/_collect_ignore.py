"""Recognize repeatable conftest exclusions without running project code."""

from __future__ import annotations

import ast
import glob
import sys
from importlib.machinery import PathFinder
from pathlib import Path
from types import ModuleType


def _binding(source: ast.Module, name: str) -> ast.stmt | None:
    """Find a single definition, rejecting even inactive rebindings."""
    found = None
    for stmt in source.body:
        for node in ast.walk(stmt):
            match node:
                case (
                    ast.Name(target, ast.Store() | ast.Del())
                    | ast.FunctionDef(target)
                    | ast.AsyncFunctionDef(target)
                    | ast.ClassDef(target)
                    | ast.ExceptHandler(_, target)
                    | ast.MatchAs(_, target)
                    | ast.MatchStar(target)
                    | ast.MatchMapping(_, _, target)
                ):
                    pass
                case ast.alias(imported, alias):
                    target = alias or imported.partition(".")[0]
                case _:
                    continue
            if target == "*":
                return None
            if target == name:
                if found is not None:
                    return None
                found = stmt
    return found


def _comparison(test: ast.expr, source: ast.Module, module: ModuleType) -> bool | None:
    if vars(module).get("sys") is not sys or not isinstance(
        _binding(source, "sys"), ast.Import
    ):
        return None
    match test:
        case ast.Compare(
            left,
            [ast.Lt() | ast.GtE() as op],
            [ast.Tuple([ast.Constant(major), ast.Constant(minor)])],
        ) if type(major) is int and type(minor) is int:
            match left:
                case ast.Subscript(value, ast.Slice(None, ast.Constant(2), None)):
                    left = value
            match left:
                case ast.Attribute(ast.Name("sys"), "version_info"):
                    before = sys.version_info[:2] < (major, minor)
                    return before if isinstance(op, ast.Lt) else not before
    return None


def _version_test(
    test: ast.expr, source: ast.Module, module: ModuleType
) -> bool | None:
    """Check direct comparisons and constants imported from loaded Python modules."""
    if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        result = _version_test(test.operand, source, module)
        return None if result is None else not result
    if not isinstance(test, ast.Name):
        return _comparison(test, source, module)

    name = test.id
    value = vars(module).get(name)
    binding = _binding(source, name)
    if (
        type(value) is not bool
        or not isinstance(binding, ast.ImportFrom)
        or binding.level
        or not binding.module
        or not any(a.name == name and not a.asname for a in binding.names)
    ):
        return None
    # A python -m worker starts with cwd on its search path. All workers
    # could agree on a different flag if it shadows the controller's import.
    package = binding.module.partition(".")[0]
    root = sys.modules.get(package)
    local = PathFinder.find_spec(package, [str(Path.cwd())])
    if type(root) is not ModuleType or (
        local and (not local.origin or local.origin != vars(root).get("__file__"))
    ):
        return None
    origin = sys.modules.get(binding.module)
    if type(origin) is not ModuleType or vars(origin).get(name) is not value:
        return None
    filename = vars(origin).get("__file__")
    if (
        type(filename) is not str
        or not filename.endswith(".py")
        or not Path(filename).is_file()
    ):
        return None
    source = ast.parse(Path(filename).read_bytes())
    match _binding(source, name):
        case ast.Assign([ast.Name(target)], expression) if target == name:
            if _comparison(expression, source, origin) is value:
                return value
    return None


def _paths(nodes: list[ast.expr]) -> list[str] | None:
    paths = []
    for node in nodes:
        if not isinstance(node, ast.Constant) or type(node.value) is not str:
            return None
        path = Path(node.value)
        if (
            not path.parts
            or path.anchor
            or ".." in path.parts
            or glob.has_magic(node.value)
            or "::" in node.value
            or "\x00" in node.value
        ):
            return None
        paths.append(node.value)
    return paths


def _mentions_ignore(stmt: ast.stmt) -> bool:
    for node in ast.walk(stmt):
        match node:
            case ast.Name(name) | ast.Attribute(_, name) | ast.Constant(name):
                if name in ("collect_ignore", "collect_ignore_glob"):
                    return True
    return False


def _addition(call: ast.expr) -> list[str] | None:
    match call:
        case ast.Call(ast.Attribute(ast.Name("collect_ignore"), "append"), [entry], []):
            return _paths([entry])
        case ast.Call(
            ast.Attribute(ast.Name("collect_ignore"), "extend"), [ast.List(entries)], []
        ):
            return _paths(entries)
    return None


def supports_collect_ignore(name: str, module: ModuleType) -> bool:
    """Match a plain list and optional version guards against the loaded value."""
    actual = vars(module)["collect_ignore"]
    if (
        type(module) is not ModuleType
        or type(actual) is not list
        or any(type(path) is not str for path in actual)
        or type(vars(module).get("__file__")) is not str
        or vars(module).get("__file__") != name
    ):
        return False
    try:
        source = ast.parse(Path(name).read_bytes())
        match _binding(source, "collect_ignore"):
            case ast.Assign([ast.Name("collect_ignore")], ast.List(entries)) as initial:
                expected = _paths(entries)
            case _:
                return False
        if expected is None:
            return False
        for stmt in source.body:
            if stmt is initial or not _mentions_ignore(stmt):
                continue
            # Reject aliases, helper calls and other mutations, even inside
            # branches that did not run on the controller.
            match stmt:
                case ast.If(test, [ast.Expr(call)], []) if stmt.lineno > initial.lineno:
                    paths = _addition(call)
                    active = _version_test(test, source, module)
                    if active is None or paths is None:
                        return False
                    if active:
                        expected.extend(paths)
                case _:
                    return False
        return expected == actual
    except (ImportError, OSError, ValueError, SyntaxError, RecursionError):
        return False
