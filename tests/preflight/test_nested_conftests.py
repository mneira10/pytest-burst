"""Check nested conftests from their source. Never import them in preflight."""

from __future__ import annotations

import pytest
from test_preflight import decide, write

FIXTURE = "import pytest\n@pytest.fixture\ndef value(): return 1\n"


@pytest.mark.parametrize(
    "source",
    [
        "",
        FIXTURE,
        '"""Docs."""\nfrom __future__ import annotations\nfrom pytest import fixture\n'
        "LIMIT: int = 3\nNAMES = ['a', 'b']\ndef helper(n=LIMIT): return n\n"
        "@fixture\ndef value(): return helper()",
        "import pytest\n@pytest.fixture(scope='session', autouse=True, "
        "params=[1, pytest.param(2, id='two')])\ndef value(request): yield request.param",
        "import pytest\n@pytest.fixture\nasync def value() -> list[int]: return []",
    ],
    ids=["empty", "fixture", "helpers", "params", "async"],
)
@pytest.mark.parametrize("dist", ["worksteal", "loadfile"])
def test_plain_fixtures_stay_parallel_without_an_import(tmp_path, source, dist):
    # The missing module would fail if preflight imported the file.
    future = "from __future__ import annotations\n"
    marker = "import missing_module\n"
    source = (
        source.replace(future, future + marker) if future in source else marker + source
    )
    write(tmp_path / "pkg/tests/conftest.py", source)
    write(tmp_path / "pkg/tests/test_a.py", "def test_a(): pass")
    assert decide(tmp_path, f"--dist={dist}") is None


@pytest.mark.parametrize(
    "source",
    [
        "def pytest_collection_modifyitems(items): items.clear()",
        "def pytest_generate_tests(metafunc): pass",
        "from hooks import other as pytest_runtest_setup",
        "from hooks import *",
        "pytest_runtest_setup = other",
        "pytest_plugins = ['other']",
        "collect_ignore = ['test_a.py']",
        "collect_ignore_glob = ['*.py']",
        "def __getattr__(name): raise AttributeError(name)",
        "if True:\n    def pytest_runtest_setup(): pass",
        "globals()['pytest_runtest_setup'] = print",
        "import os\nos.environ['MODE'] = 'test'",
        "from pathlib import Path\nDATA = Path('data')",
        "class Base: pass",
        "def helper(value=print()): pass",
        "import pytest\n@pytest.hookimpl(specname='pytest_runtest_setup')\ndef hook(): pass",
        "import pytest\n@pytest.fixture(params=load())\ndef value(): pass",
        "import other as pytest\n@pytest.fixture\ndef value(): pass",
        "from other import fixture\n@fixture\ndef value(): pass",
        "import pytest\npytest = other\n@pytest.fixture\ndef value(): pass",
        "a = b = 1",
        "def broken(:",
    ],
)
def test_other_code_still_requires_serial_pytest(tmp_path, source):
    write(tmp_path / "pkg/conftest.py", source)
    write(tmp_path / "pkg/test_a.py", "def test_a(): pass")
    assert "unloaded conftest" in decide(tmp_path, "--dist=worksteal")


@pytest.mark.parametrize(
    ("files", "parallel"),
    [
        # Both conftests would be tests.conftest.
        ({"a/tests/__init__.py": "", "b/tests/__init__.py": ""}, False),
        # One tree can contain any number of conftests.
        ({"a/__init__.py": "", "a/tests/__init__.py": ""}, True),
        # sys.modules would keep the first helper for both directories.
        (
            {
                "a/tests/conftest.py": "import shared",
                "a/tests/shared.py": "",
                "b/tests/conftest.py": "import shared",
                "b/tests/shared.py": "",
            },
            False,
        ),
        (
            {"a/tests/conftest.py": "import shared", "a/tests/shared.py": ""},
            True,
        ),
    ],
    ids=["packages", "one-package", "helpers", "one-helper"],
)
def test_ambiguous_import_names_stay_serial(tmp_path, files, parallel):
    base = {"a/tests/conftest.py": FIXTURE, "b/tests/conftest.py": FIXTURE}
    for name, source in {**base, **files}.items():
        write(tmp_path / name, source)
    reason = decide(tmp_path, "--dist=worksteal")
    assert reason is None if parallel else "unloaded conftest" in reason


def test_loaded_conftest_reserves_its_package_name(tmp_path):
    for name in ("tests", "sub/tests"):
        write(tmp_path / name / "__init__.py", "")
        write(tmp_path / name / "conftest.py", FIXTURE)
    assert "unloaded conftest" in decide(tmp_path, "--dist=worksteal")


@pytest.mark.parametrize(
    "args", [("--doctest-modules",), ("-o", "consider_namespace_packages=true")]
)
def test_modes_with_other_import_rules_keep_the_fallback(tmp_path, args):
    write(tmp_path / "pkg/conftest.py", FIXTURE)
    assert "unloaded conftest" in decide(tmp_path, "--dist=loadfile", *args)


def test_symlinked_conftest_keeps_the_fallback(tmp_path):
    write(tmp_path / "fixtures.py", FIXTURE)
    (tmp_path / "pkg").mkdir()
    try:
        (tmp_path / "pkg/conftest.py").symlink_to(tmp_path / "fixtures.py")
    except OSError as error:
        pytest.skip(f"cannot create symlink: {error}")
    assert "unloaded conftest" in decide(tmp_path, "--dist=worksteal")
