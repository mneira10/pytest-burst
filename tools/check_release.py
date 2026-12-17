"""Inspect a Burst release candidate against the checkout that produced it."""

import argparse
import configparser
import tarfile
import zipfile
from email.parser import BytesParser
from pathlib import Path, PurePosixPath

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10 with pytest
    import tomli as tomllib

ROOT = Path(__file__).resolve().parents[1]
PLATFORMS = {
    "manylinux2014_x86_64.manylinux_2_17_x86_64",
    "manylinux2014_aarch64.manylinux_2_17_aarch64",
    "macosx_11_0_x86_64",
    "macosx_11_0_arm64",
    "win_amd64",
    "win_arm64",
}


def check_metadata(data, version):
    project = tomllib.loads((ROOT / "pyproject.toml").read_text("utf-8"))["project"]
    metadata = BytesParser().parsebytes(data, headersonly=True)
    expected = {
        "Name": ["pytest-burst"],
        "Version": [version],
        "Requires-Python": [project["requires-python"]],
        "Requires-Dist": project["dependencies"],
        "License-Expression": [project["license"]],
        "License-File": ["LICENSE"],
    }
    for key, values in expected.items():
        actual = metadata.get_all(key, [])
        if actual != values:
            raise ValueError(f"{key} expected {values}, got {actual}")


def check_paths(names):
    if len(set(names)) != len(names):
        raise ValueError("duplicate archive member")
    excluded = {"..", "__pycache__", ".venv", ".git", ".env", "build", "target", "dist"}
    for name in names:
        path = PurePosixPath(name)
        if (
            path.is_absolute()
            or "\\" in name
            or excluded.intersection(path.parts)
            or path.suffix in {".pyc", ".pyo"}
        ):
            raise ValueError(f"unexpected archive member {name!r}")


def check_sdist(path, version):
    prefix = f"pytest_burst-{version}/"
    with tarfile.open(path, "r:gz") as archive:
        check_paths(archive.getnames())
        for member in archive:
            if not member.name.startswith(prefix) or not member.isfile():
                raise ValueError(f"unexpected source member {member.name!r}")

        def read(name):
            return archive.extractfile(prefix + name).read()

        check_metadata(read("PKG-INFO"), version)
        package = tomllib.loads(read("Cargo.toml").decode())["package"]
        if package["version"] != version or package["name"] != "pytest-burst":
            raise ValueError("source Cargo.toml does not match the release")
        # Maturin rewrites Cargo manifests (e.g. adding a readme path).
        for manifest in ROOT.glob("crates/*/Cargo.toml"):
            archive.getmember(prefix + manifest.relative_to(ROOT).as_posix())
        for file in (
            ROOT / "Cargo.lock",
            ROOT / "pyproject.toml",
            ROOT / "README.md",
            ROOT / "LICENSE",
            # Wheel jobs have no checkout. They run these checks from the sdist.
            ROOT / "tools/smoke_release.sh",
            ROOT / "tests/packaging/test_wheel.py",
            ROOT / "tests/acceptance/__init__.py",
            ROOT / "tests/acceptance/project.py",
            ROOT / "tests/acceptance/test_behavior.py",
            *ROOT.glob("src/**/*.rs"),
            *ROOT.glob("crates/*/src/**/*.rs"),
            *ROOT.glob("python/pytest_burst/**/*.py"),
        ):
            name = file.relative_to(ROOT).as_posix()
            if read(name) != file.read_bytes():
                raise ValueError(f"source {name} differs from checkout")


def check_wheel(path, version, platform):
    stem = f"pytest_burst-{version}"
    info = f"{stem}.dist-info"
    with zipfile.ZipFile(path) as archive:
        check_paths(archive.namelist())
        check_metadata(archive.read(f"{info}/METADATA"), version)
        wheel = BytesParser().parsebytes(archive.read(f"{info}/WHEEL"))
        tags = {f"py3-none-{tag}" for tag in platform.split(".")}
        if set(wheel.get_all("Tag", [])) != tags or wheel["Root-Is-Purelib"] != "false":
            raise ValueError(f"incorrect wheel tags for {platform}")
        entries = configparser.ConfigParser()
        entries.read_string(archive.read(f"{info}/entry_points.txt").decode())
        if entries["pytest11"]["burst"] != "pytest_burst.plugin":
            raise ValueError("incorrect pytest11 entry point")
        binary = "burst.exe" if platform.startswith("win_") else "burst"
        if not archive.getinfo(f"{stem}.data/scripts/{binary}").file_size:
            raise ValueError("empty burst executable")
        if archive.read(f"{info}/licenses/LICENSE") != (ROOT / "LICENSE").read_bytes():
            raise ValueError("incorrect wheel license")
        for file in (ROOT / "python/pytest_burst").rglob("*.py"):
            name = file.relative_to(ROOT / "python").as_posix()
            if archive.read(name) != file.read_bytes():
                raise ValueError(f"wheel {name} differs from checkout")


def check_release(directory, ref, platforms):
    manifest = tomllib.loads((ROOT / "Cargo.toml").read_text("utf-8"))
    version = manifest["package"]["version"]
    if not ref.startswith("refs/heads/") and ref != f"refs/tags/v{version}":
        raise ValueError(f"expected tag v{version}, got {ref}")
    stem = f"pytest_burst-{version}"
    source = directory / f"{stem}.tar.gz"
    wheels = {directory / f"{stem}-py3-none-{tag}.whl": tag for tag in platforms}
    expected = {source, *wheels}
    actual = set(directory.iterdir())
    if actual != expected:
        raise ValueError(f"missing {expected - actual}, unexpected {actual - expected}")
    check_sdist(source, version)
    for path, platform in wheels.items():
        check_wheel(path, version, platform)
    print(f"Validated pytest-burst {version} source and {len(wheels)} wheels")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--ref", required=True, help="full Git ref of the checkout")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--source-only", action="store_true")
    group.add_argument(
        "--platform", choices=sorted(PLATFORMS), help="local single-wheel check"
    )
    args = parser.parse_args()
    platforms = {args.platform} if args.platform else PLATFORMS
    check_release(args.directory, args.ref, set() if args.source_only else platforms)
