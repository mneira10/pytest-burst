"""Check the release gate with small, deliberately corruptible distributions."""

import io
import tarfile
import zipfile
from pathlib import Path

import pytest


@pytest.fixture
def release(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "tools"))
    import check_release

    monkeypatch.setattr(check_release, "ROOT", tmp_path)
    (tmp_path / "Cargo.toml").write_text(
        '[package]\nname = "pytest-burst"\nversion = "1.2.3"'
    )
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nrequires-python = ">=3.10"\ndependencies = ["pytest>=8.4,<10"]\nlicense = "MIT"'
    )
    for name in (
        "Cargo.lock",
        "README.md",
        "LICENSE",
        "tools/smoke_release.sh",
        "tests/packaging/test_wheel.py",
        "tests/acceptance/__init__.py",
        "tests/acceptance/project.py",
        "tests/acceptance/test_behavior.py",
        "src/main.rs",
        "crates/burst-runtime/Cargo.toml",
        "crates/burst-runtime/src/lib.rs",
        "python/pytest_burst/plugin.py",
    ):
        file = tmp_path / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(b"example")
    return check_release


STEM = "pytest_burst-1.2.3"
METADATA = b"""Metadata-Version: 2.4
Name: pytest-burst
Version: 1.2.3
Requires-Python: >=3.10
Requires-Dist: pytest>=8.4,<10
License-Expression: MIT
License-File: LICENSE
"""


def make_sdist(release, omit=None):
    files = [file for file in release.ROOT.rglob("*") if file.is_file()]
    dist = release.ROOT / "dist"
    dist.mkdir()
    with tarfile.open(dist / f"{STEM}.tar.gz", "w:gz") as archive:
        info = tarfile.TarInfo(f"{STEM}/PKG-INFO")
        info.size = len(METADATA)
        archive.addfile(info, io.BytesIO(METADATA))
        for file in files:
            name = file.relative_to(release.ROOT).as_posix()
            if name != omit:
                archive.add(file, arcname=f"{STEM}/{name}")
    return dist


def make_wheel(dist, platform, *, plugin="pytest_burst.plugin", metadata=METADATA):
    with zipfile.ZipFile(dist / f"{STEM}-py3-none-{platform}.whl", "w") as wheel:
        info = f"{STEM}.dist-info"
        tags = "".join(f"Tag: py3-none-{tag}\n" for tag in platform.split("."))
        wheel.writestr(f"{info}/WHEEL", "Root-Is-Purelib: false\n" + tags)
        wheel.writestr(f"{info}/METADATA", metadata)
        wheel.writestr(f"{info}/entry_points.txt", f"[pytest11]\nburst={plugin}")
        wheel.writestr(f"{info}/licenses/LICENSE", b"example")
        wheel.writestr("pytest_burst/plugin.py", b"example")
        binary = "burst.exe" if platform.startswith("win_") else "burst"
        wheel.writestr(f"{STEM}.data/scripts/{binary}", b"binary")


def test_candidate_requires_the_whole_matrix_and_no_extra_files(release):
    dist = make_sdist(release)
    release.check_release(dist, "refs/heads/main", set())
    for platform in release.PLATFORMS - {"win_arm64"}:
        make_wheel(dist, platform)
    with pytest.raises(ValueError, match="win_arm64"):
        release.check_release(dist, "refs/tags/v1.2.3", release.PLATFORMS)
    make_wheel(dist, "win_arm64")
    release.check_release(dist, "refs/tags/v1.2.3", release.PLATFORMS)
    make_wheel(dist, "linux_x86_64")
    with pytest.raises(ValueError, match="unexpected.*linux_x86_64"):
        release.check_release(dist, "refs/heads/main", release.PLATFORMS)


@pytest.mark.parametrize("tag", ["1.2.3", "v1.2.30", "v1.2.3-rc1"])
def test_tag_must_match_cargo_exactly(release, tag):
    with pytest.raises(ValueError, match="expected tag v1.2.3"):
        release.check_release(make_sdist(release), f"refs/tags/{tag}", set())


@pytest.mark.parametrize("missing", ["Cargo.lock", "crates/burst-runtime/src/lib.rs"])
def test_sdist_needs_locked_workspace(release, missing):
    with pytest.raises(KeyError, match=missing):
        release.check_release(
            make_sdist(release, omit=missing), "refs/heads/main", set()
        )


@pytest.mark.parametrize(
    "file", ["src/main.rs", "tools/smoke_release.sh", "tests/packaging/test_wheel.py"]
)
def test_stale_source_fails_even_at_the_same_version(release, file):
    dist = make_sdist(release)
    (release.ROOT / file).write_bytes(b"newer")
    with pytest.raises(ValueError, match=f"{file} differs"):
        release.check_release(dist, "refs/heads/main", set())


def test_renaming_a_wheel_does_not_change_its_platform(release):
    dist = make_sdist(release)
    make_wheel(dist, "win_amd64")
    next(dist.glob("*.whl")).rename(dist / f"{STEM}-py3-none-win_arm64.whl")
    with pytest.raises(ValueError, match="wheel tags"):
        release.check_release(dist, "refs/heads/main", {"win_arm64"})


def test_mislabeled_wheel_or_wrong_entry_point_fails(release):
    dist = make_sdist(release)
    make_wheel(dist, "win_amd64", metadata=METADATA.replace(b"1.2.3", b"1.2.4"))
    with pytest.raises(ValueError, match="Version"):
        release.check_release(dist, "refs/heads/main", {"win_amd64"})
    make_wheel(dist, "win_amd64", plugin="elsewhere")
    with pytest.raises(ValueError, match="pytest11"):
        release.check_release(dist, "refs/heads/main", {"win_amd64"})
