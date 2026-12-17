"""Inside Bubblewrap only. Fetch data online, build the project offline."""

import re
import subprocess
import sys
from pathlib import Path

import tomllib

PYTHON = "/work/env/bin/python"
CUTOFF = "2026-12-17T00:00:00Z"


def run(*args):
    subprocess.run(args, check=True, stdout=sys.stderr)


def fetch(project):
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
    deps = metadata["build-system"]["requires"] + project.get("deps", [])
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
    run(
        "uv",
        "pip",
        "install",
        "--offline",
        "--python",
        PYTHON,
        "--no-build-isolation",
        "--no-deps",
        ".",
    )
    run("uv", "pip", "check", "--python", PYTHON)
    if "prepare" in project:
        run(*project["prepare"])


if __name__ == "__main__":
    if Path.cwd() != Path("/work/project") or Path(__file__).parent != Path(
        "/input/corpus"
    ):
        sys.exit("Use local.py run to prepare inside Bubblewrap")
    phase, name = sys.argv[1:]
    manifest = tomllib.loads(Path(__file__).with_name("projects.toml").read_text())
    {"fetch": fetch, "build": build}[phase](manifest[name])
