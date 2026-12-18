"""Inside Bubblewrap only. Fetch data online, build the project offline."""

import hashlib
import re
import shutil
import ssl
import subprocess
import sys
import urllib.request
from pathlib import Path

import tomllib

PYTHON = "/work/env/bin/python"
CUTOFF = "2026-12-17T00:00:00Z"
WHEELHOUSE = Path("/work/wheelhouse")


def run(*args):
    subprocess.run(args, check=True, stdout=sys.stderr)


def fetch_wheels(wheels):
    """Download only pinned wheel bytes. Never invoke an installed package here."""
    WHEELHOUSE.mkdir()
    context = ssl.create_default_context(cafile="/ca.pem")
    for path in wheels:
        if not re.fullmatch(r"[0-9a-f]{2}/[0-9a-f]{2}/[0-9a-f]{60}/[\w.-]+\.whl", path):
            raise ValueError(f"invalid PyPI wheel path: {path}")
        url = f"https://files.pythonhosted.org/packages/{path}"
        with (
            urllib.request.urlopen(url, context=context, timeout=30) as response,
            (WHEELHOUSE / Path(path).name).open("xb") as stream,
        ):
            shutil.copyfileobj(response, stream)
    verify_wheels(wheels)


def verify_wheels(wheels):
    expected = {Path(path).name: digest for path, digest in wheels.items()}
    if WHEELHOUSE.is_symlink() or set(expected) != {
        p.name for p in WHEELHOUSE.iterdir()
    }:
        raise ValueError("unexpected wheelhouse contents")
    for name, digest in expected.items():
        path = WHEELHOUSE / name
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"expected a regular wheel: {name}")
        with path.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                raise ValueError(f"wheel checksum mismatch: {name}")


def fetch(project):
    if wheels := project.get("wheelhouse"):
        fetch_wheels(wheels)
    repo = f"https://github.com/{project['repo']}.git"
    revision = project["revision"]
    run("git", "init", "-q", ".")
    history = ["--tags"] if project.get("history") else ["--depth=1", "--no-tags"]
    run("git", "fetch", "-q", *history, repo, revision)
    run("git", "checkout", "-q", "--detach", "FETCH_HEAD")
    if (
        subprocess.check_output(["git", "rev-parse", "HEAD"]).decode().strip()
        != revision
    ):
        raise ValueError("wrong source revision")
    path, span = project["evidence"].split("#L")
    first, last = map(int, span.split("-L"))
    lines = Path(path).read_text().splitlines()[first - 1 : last]
    if not any(
        re.search(r'--numprocesses|(?<!\w)-n(?=auto|\d|\s|")', line) for line in lines
    ):
        raise ValueError("missing upstream worker option")

    run("uv", "venv", "--no-project", "--python", sys.executable, "/work/env")
    run(
        "uv",
        "pip",
        "install",
        "--python",
        PYTHON,
        "--only-binary",
        ":all:",
        "--exclude-newer",
        CUTOFF,
        "--no-sources",
        next(Path("/input").glob("*.whl")),
        *dependencies(project),
    )


def dependencies(project):
    # Only read static metadata. No project builds or further venv commands
    # in the networked namespace, even if a dependency lacks a wheel.
    metadata = tomllib.loads(Path("pyproject.toml").read_text())
    # Build's own tests require the build backend to be absent from the
    # test venv. With a wheelhouse, let uv install it in isolation instead.
    deps = [] if project.get("wheelhouse") else metadata["build-system"]["requires"]
    deps = deps + project.get("deps", [])
    if "project" in metadata:
        deps += ["-r", "pyproject.toml"]
    for extra in project.get("extras", []):
        deps += ["--extra", extra]
    if "group" in project:
        deps += ["--group", project["group"]]
    if "requirements" in project:
        deps += ["-r", project["requirements"]]
    else:
        deps += ["pytest==9.2.0", "pytest-xdist==3.9.0"]
    return deps


def build(project):
    wheels = project.get("wheelhouse")
    isolation = (
        ["--no-index", "--find-links", WHEELHOUSE]
        if wheels
        else ["--no-build-isolation"]
    )
    run(
        "uv",
        "pip",
        "install",
        "--offline",
        "--python",
        PYTHON,
        *isolation,
        "--no-deps",
        ".",
    )
    run("uv", "pip", "check", "--python", PYTHON)
    if "prepare" in project:
        run(*project["prepare"])
    # The build namespace can write /work. Verify the complete directory
    # before it becomes the read-only source for nested installers.
    if wheels:
        verify_wheels(wheels)


if __name__ == "__main__":
    if Path.cwd() != Path("/work/project") or Path(__file__).parent != Path(
        "/input/corpus"
    ):
        sys.exit("Use local.py run to prepare inside Bubblewrap")
    phase, name = sys.argv[1:]
    manifest = tomllib.loads(Path(__file__).with_name("projects.toml").read_text())
    {"fetch": fetch, "build": build}[phase](manifest[name])
