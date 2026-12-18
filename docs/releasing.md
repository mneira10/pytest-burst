# Releasing pytest-burst

[Release candidate](../.github/workflows/release.yml) runs only on manual
dispatch. A branch run with **Publish** unchecked is a rehearsal. Pushes,
PRs, tags and GitHub releases do not trigger it. The workflow never creates
tags or GitHub releases.

## Rehearse and review

1. Use a reviewed commit on `main` with passing CI. The root
   [Cargo manifest](../Cargo.toml) supplies the package version. Keep
   `Cargo.lock` in sync. Update the [release notes](release-notes.md) for
   the chosen commit. Check that the README, known limits and benchmark
   evidence describe what will ship.
2. In **Actions → Release candidate → Run workflow**, select the branch and
   leave **Publish** unchecked. A dispatch on a tag must use exactly
   `v<version>`, even for a rehearsal.
3. Download `candidate-<commit SHA>-<run attempt>` from the run. Unzip into
   an empty directory and run `sha256sum --check --strict SHA256SUMS` there.
   Compare the seven hashes with the stage log. Keep the candidate, commit
   SHA and run URL together. The individual `built-*` artifacts are inputs
   to validation.

The source job checks the locked workspace and installs the sdist through
the Python build backend on Linux x86-64. Each native runner unpacks that
same sdist and builds one `py3-none` platform wheel with the Rust executable
and Python plugin.

| Platform | Architectures | Build target |
| --- | --- | --- |
| Linux | x86-64, ARM64 | glibc 2.17+ with [Zig and Maturin's manylinux check](https://www.maturin.rs/distribution.html) |
| macOS | Intel, Apple silicon | macOS 11+ |
| Windows | x64, ARM64 | MSVC |

Each wheel runs the [installed smoke tests](../tests/packaging/test_wheel.py)
in fresh virtual environments with Python 3.10 / pytest 8.4 and Python 3.14 /
pytest 9. Windows ARM64 uses 3.11 for the older pair because uv has no native
3.10 build there. The [migration check](migration.md) uses binary-only
installs and runs `pytest -n auto --dist=worksteal` first with xdist, then
with Burst in a separate environment. Both that command and `burst` must
run the two test bodies exactly once on distinct workers. The check also
exercises explicit plugin selection with both installed. [Outcome checks](../tests/acceptance/test_behavior.py)
verify worker execution and exit codes for passing and failing runs.
The source check compares the smoke script and its tests with the checkout
because the wheel jobs execute them from the archive.
The stage job checks the complete file set, version, metadata, license,
package contents, plugin, executable, wheel tags and RECORD hashes before
generating SHA-256 checksums.

## Before enabling PyPI

- Restrict creation, changes and deletion of `v*` tags to release maintainers
  with an active GitHub tag ruleset. The workflow checks
  [ref protection](https://docs.github.com/en/actions/reference/workflows-and-actions/contexts#github-context).
- Pre-create the [GitHub environment](https://docs.github.com/en/actions/reference/workflows-and-actions/deployments-and-environments)
  `pypi`. Allow deployments only from selected tags matching `v*`. Require
  independent reviewers, prevent self-review and disable administrator
  bypass. These are repository settings. The YAML alone cannot require
  human review. Keep publishing disabled until they are in effect.
- Confirm ownership or availability of `pytest-burst`. Configure a GitHub
  Actions [pending publisher for the first upload](https://docs.pypi.org/trusted-publishers/creating-a-project-through-oidc/)
  or [add a publisher to the existing project](https://docs.pypi.org/trusted-publishers/adding-a-publisher/).
  Use owner `mneira10`, repository `pytest-burst`, workflow filename
  `release.yml` and environment `pypi`. Only the publish job has
  [OIDC token permission](https://docs.pypi.org/trusted-publishers/using-a-publisher/).
  No PyPI password or API token is needed.

## Publish only after release authorization

A maintainer creates the protected version tag on the reviewed commit and
manually dispatches the workflow on **that tag** with **Publish** checked.
This builds a fresh candidate. While the job waits at `pypi`, a second
maintainer must verify the tag, commit, CI, release notes and **this run's**
candidate and hashes. Reject the deployment on any discrepancy.

Approval allows the job to download the staged artifact by ID, verify its
checksums and upload only `dist/` to PyPI. It has no checkout or rebuild step.
Compare the published files and hashes against the candidate before
announcing the release. If uploading fails partway, stop and reconcile the
files already on PyPI before deciding how to recover. Never move the tag
or assume a rebuild will produce identical bytes.

## Local Linux x86-64 rehearsal

From a clean checkout with Bash, uv, Rust and Python 3.11+ available, use
an empty output directory. This exercises the Linux build without GitHub
or registry writes.

For a source archive check without compiling Rust, stop after `--source-only`.
To [smoke-test an existing wheel](../tests/packaging/README.md), run the
wheel checks separately. A local `linux_x86_64` wheel can exercise migration
but cannot stand in for a manylinux wheel built from the candidate sdist.

```bash
set -eo pipefail
mkdir -p build
out=$(mktemp -d build/candidate.XXXXXX)
uvx --python 3.14 maturin==1.16.0 sdist --out "$out/dist"
python3 tools/check_release.py "$out/dist" --ref refs/heads/local --source-only
bash tools/smoke_release.sh "$out"/dist/*.tar.gz 3.14 '9.*'
mkdir "$out/source"
tar -xzf "$out"/dist/*.tar.gz -C "$out/source" --strip-components=1
(cd "$out/source" && uvx --python 3.14 --with ziglang==0.17.1 maturin==1.16.0 build \
  --release --locked --zig --compatibility manylinux_2_17 --auditwheel check --out ../dist)
python3 tools/check_release.py "$out/dist" --ref refs/heads/local \
  --platform manylinux2014_x86_64.manylinux_2_17_x86_64
uvx --python 3.14 twine==7.0.0 check --strict "$out"/dist/*
uvx --python 3.14 wheel==0.48.0 unpack --dest "$out/unpacked" "$out"/dist/*.whl
bash tools/smoke_release.sh "$out"/dist/*.whl 3.10 '8.4.*'
bash tools/smoke_release.sh "$out"/dist/*.whl 3.14 '9.*'
(cd "$out" && sha256sum dist/* > SHA256SUMS && sha256sum --check --strict SHA256SUMS)
```
