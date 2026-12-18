"""Exercise the nested build recipe without fetching or installing anything."""

import hashlib
import io
import sys
import tempfile
from pathlib import Path

import pytest

if sys.version_info < (3, 11):
    pytest.skip("project preparation requires Python 3.11+", allow_module_level=True)

import local
import measure
import prepare


@pytest.fixture
def wheels(monkeypatch, tmp_path):
    monkeypatch.setattr(prepare, "WHEELHOUSE", tmp_path / "wheels")
    monkeypatch.setattr(prepare.ssl, "create_default_context", lambda **kw: object())
    paths = local.PROJECTS["build"]["wheelhouse"]
    assert {Path(p).name.split("-")[0] for p in paths} == {
        "flit_core",
        "setuptools",
        "tomli",
    }
    payloads = {p: p.encode() for p in paths}

    def download(url, **kwargs):
        assert url.startswith("https://files.pythonhosted.org/packages/")
        return io.BytesIO(
            payloads[url.removeprefix("https://files.pythonhosted.org/packages/")]
        )

    monkeypatch.setattr(prepare.urllib.request, "urlopen", download)
    return {p: hashlib.sha256(data).hexdigest() for p, data in payloads.items()}


def test_build_backend_is_isolated_only_with_staged_wheels(
    wheels, monkeypatch, tmp_path
):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["flit-core"]\n'
    )
    assert "flit-core" in prepare.dependencies({})
    project = {"wheelhouse": wheels, "group": "test"}
    assert "flit-core" not in prepare.dependencies(project)
    assert "test" in prepare.dependencies(project)
    prepare.fetch_wheels(wheels)
    calls = []
    monkeypatch.setattr(prepare, "run", lambda *args: calls.append(args))
    prepare.build(project)
    assert calls[0][3:] == (
        "--offline",
        "--python",
        prepare.PYTHON,
        "--no-index",
        "--find-links",
        prepare.WHEELHOUSE,
        "--no-deps",
        ".",
    )
    assert calls[1][:3] == ("uv", "pip", "check")
    calls.clear()
    prepare.build({})
    assert "--no-build-isolation" in calls[0]
    assert "--find-links" not in calls[0]


def test_rejects_unpinned_or_modified_files(wheels, monkeypatch):
    prepare.fetch_wheels(wheels)
    monkeypatch.setattr(prepare, "run", lambda *args: None)
    extra = prepare.WHEELHOUSE / "extra.whl"
    extra.touch()
    with pytest.raises(ValueError, match="unexpected wheelhouse"):
        prepare.build({"wheelhouse": wheels})
    extra.unlink()
    next(prepare.WHEELHOUSE.iterdir()).write_bytes(b"corrupt")
    with pytest.raises(ValueError, match="checksum mismatch"):
        prepare.build({"wheelhouse": wheels})


def test_bad_download_fails_during_fetch(wheels):
    wheels[next(iter(wheels))] = "0" * 64
    with pytest.raises(ValueError, match="checksum mismatch"):
        prepare.fetch_wheels(wheels)


def test_source_archive_is_rejected_before_download(wheels):
    with pytest.raises(ValueError, match="invalid PyPI wheel path"):
        prepare.fetch_wheels({next(iter(wheels)).replace(".whl", ".tar.gz"): "0" * 64})


@pytest.mark.parametrize("engine", measure.ENGINES)
@pytest.mark.parametrize("name", ["build", "click"])
def test_installer_settings_are_scoped_to_the_recipe(
    engine, name, tmp_path, monkeypatch
):
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    settings = {
        "PIP_NO_INDEX": "1",
        "PIP_FIND_LINKS": "/work/wheelhouse",
        "UV_NO_INDEX": "1",
        "UV_FIND_LINKS": "/work/wheelhouse",
        "UV_OFFLINE": "1",
    }
    for key in settings:
        monkeypatch.delenv(key, raising=False)

    def check(args, cwd, env, timeout):
        assert {key: env[key] for key in settings if key in env} == (
            settings if name == "build" else {}
        )
        raise StopIteration

    monkeypatch.setattr(measure.suite.bench, "launch", check)
    with pytest.raises(StopIteration):
        measure.invoke(local.PROJECTS[name], {"engine": engine}, 10, expected={})
