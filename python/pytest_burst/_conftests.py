"""Recognize nested conftests that only define fixtures, without importing them."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

# Hook names, pytest_plugins and other attributes pytest reads from a module.
_RESERVED = ("pytest_", "collect_ignore", "__")
_MAX_SIZE = 1024 * 1024


def _inert(*nodes: ast.AST | None) -> bool:
    """Allow data and annotations, but no calls apart from pytest.param."""
    for root in nodes:
        for node in ast.walk(root) if root is not None else ():
            match node:
                case ast.Call(ast.Attribute(ast.Name("pytest"), "param")):
                    continue
                case (
                    ast.Call()
                    | ast.NamedExpr()
                    | ast.Await()
                    | ast.Yield()
                    | ast.YieldFrom()
                ):
                    return False
    return True


def _fixture(decorator: ast.expr) -> bool:
    match decorator:
        case ast.Call(function, args, keywords):
            if not _inert(*args, *(k.value for k in keywords)):
                return False
            decorator = function
    match decorator:
        case ast.Attribute(ast.Name("pytest"), "fixture") | ast.Name("fixture"):
            return True
    return False


def fixture_imports(source: bytes) -> set[str] | None:
    """Return top-level absolute imports, or None if the module may do more.

    Pytest only registers hooks from names starting with pytest_, even if a
    marker or specname says otherwise. So the bound names rule out hooks,
    including imported ones. Imports can have side effects, like those in
    test modules, which are outside the preflight's guarantee.
    """
    try:
        module = ast.parse(source)
    except (ValueError, SyntaxError, RecursionError):
        return None
    imports = set()
    for node in module.body:
        match node:
            case ast.Import(aliases):
                imports.update(a.name.partition(".")[0] for a in aliases)
                bound = {a.asname or a.name.partition(".")[0] for a in aliases}
                if any(a.asname == "pytest" != a.name for a in aliases):
                    return None
                bound.discard("pytest")
            case ast.ImportFrom(name, aliases, level):
                if not level and name:
                    imports.add(name.partition(".")[0])
                bound = {a.asname or a.name for a in aliases}
                if name == "pytest" and not level:
                    if any(a.asname == "fixture" != a.name for a in aliases):
                        return None
                    bound.discard("fixture")
            case ast.FunctionDef(
                name, args, _, decorators, returns
            ) | ast.AsyncFunctionDef(name, args, _, decorators, returns):
                # Defaults and annotations run at import. The body does not.
                if not all(map(_fixture, decorators)) or not _inert(args, returns):
                    return None
                bound = {name}
            case ast.Assign([ast.Name(name)], value) if _inert(value):
                bound = {name}
            case ast.AnnAssign(ast.Name(name), hint, value) if _inert(hint, value):
                bound = {name}
            case ast.Expr(ast.Constant()) | ast.Pass():
                continue
            case _:
                return None
        # Rebinding either name could turn a decorator into arbitrary code.
        if bound & {"*", "pytest", "fixture"} or any(
            name.startswith(_RESERVED) for name in bound
        ):
            return None
    return imports


def _import_root(directory: Path) -> tuple[Path, str | None]:
    """The directory pytest puts on sys.path, and the top package if any."""
    package = None
    while (directory / "__init__.py").is_file():
        package = directory.name
        directory = directory.parent
    return directory, package


class NestedConftests:
    """Approve conftests that pytest will first load while collecting."""

    def __init__(self, config: pytest.Config) -> None:
        manager = config.pluginmanager
        # These need every conftest at startup or have their own rules for
        # fixtures and imports. Leave their existing serial fallback alone.
        self.enabled = not (
            config.option.pyargs
            or config.getoption("doctestmodules", default=False)
            or config.getini("consider_namespace_packages")
            or any(map(manager.hasplugin, ("hypothesispytest", "anyio", "asyncio")))
        )
        self.roots: dict[str, Path] = {}
        for plugin in manager._conftest_plugins:
            root, package = _import_root(Path(plugin.__file__).parent)
            if package:
                self.roots.setdefault(package, root)

    def supports(self, path: Path) -> bool:
        if not self.enabled or path.name != "conftest.py" or path.is_symlink():
            return False
        with path.open("rb") as stream:
            source = stream.read(_MAX_SIZE + 1)
        if len(source) > _MAX_SIZE:
            return False
        imports = fixture_imports(source)
        if imports is None:
            return False
        # One process keeps the first of two modules with the same name, or
        # reports a mismatch. Separate workers could each load their own.
        root, package = _import_root(path.parent)
        local = {
            name
            for name in imports
            if (root / f"{name}.py").is_file() or (root / name).is_dir()
        }
        if package:
            local.add(package)
        return all(self.roots.setdefault(name, root) == root for name in local)
