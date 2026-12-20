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

## Check GitHub before tagging

Keep publishing disabled until both the GitHub and PyPI checks pass. The
workflow checks [ref protection](https://docs.github.com/en/actions/reference/workflows-and-actions/contexts#github-context).
The repository settings determine who can create the tag and approve the job.
The [local check](../tools/check_publish_guards.py) supports this setup for
`mneira10/pytest-burst` with the owner tagging and dispatching the release.

1. Agree on a second maintainer who will review the candidate. Verify their
   exact GitHub login and [collaborator access](https://docs.github.com/en/rest/collaborators/collaborators#list-repository-collaborators).
   A pending invitation is insufficient. Get explicit authorization before
   granting access. On a [personal repository](https://docs.github.com/en/repositories/managing-your-repositorys-settings-and-features/repository-access-and-collaboration/permission-levels-for-a-personal-account-repository),
   collaborators also have write access.
2. In **Settings → Rules → Rulesets**, use one active repository tag
   [ruleset](https://docs.github.com/en/rest/repos/rules#create-a-repository-ruleset).
   Include only `v*` (`refs/tags/v*` in the API), with no exclusions.
   Restrict creations, updates and deletions. The sole bypass actor must be
   the individual user `mneira10` in `always` mode. Roles, apps, teams and
   exemptions are unsupported.
3. In **Settings → Environments**, pre-create
   [`pypi`](https://docs.github.com/en/actions/reference/workflows-and-actions/deployments-and-environments).
   Set the second maintainer as the sole **Required reviewer**, enable
   **Prevent self-review** and disable **Allow administrators to bypass
   configured protection rules**. Under **Selected branches and tags**, add
   exactly one [deployment policy](https://docs.github.com/en/rest/deployments/branch-policies#list-deployment-branch-policies)
   of type **Tag** with pattern `v*`. Allow no branches. GitHub needs only
   one approval from the reviewer list.

Immediately before tagging, use Python 3.10+ and an authenticated
[`gh`](https://cli.github.com/manual/gh_api) with `--paginate --slurp` support.
Replace `LOGIN` with the agreed reviewer's login.

```sh
python3 tools/check_publish_guards.py --reviewer LOGIN
```

The command only sends GET requests to GitHub. It compares user IDs as well
as logins. Omit `--reviewer` to diagnose gaps before choosing a reviewer.
That run always exits nonzero. On any failure, stop and resolve the reported
gaps. GitHub can [hide bypass actors](https://docs.github.com/en/rest/repos/rules#get-a-repository-ruleset)
without ruleset write access. Missing fields (including administrator bypass
or deployment policy type), inaccessible settings and other configurations
such as layered tag rulesets or extra protection rules block the check.
Review unsupported configurations before extending the check. Keep stronger
protections in place. Ordinary CI tests synthetic responses only.

## Verify PyPI manually

The check does not contact PyPI. In the intended account on **pypi.org**,
verify each of the following before authorizing a release.

- For a first upload, check that `pytest-burst` is still available and the
  account has a [pending publisher](https://docs.pypi.org/trusted-publishers/creating-a-project-through-oidc/)
  for that project. A pending publisher does not reserve the name. For an
  existing project, confirm ownership, check that the version is unused and
  inspect the project's [publishing settings](https://docs.pypi.org/trusted-publishers/adding-a-publisher/).
- Confirm the GitHub Actions Trusted Publisher specifies owner `mneira10`,
  repository `pytest-burst`, workflow filename `release.yml` and environment
  `pypi`. A blank environment would omit the review requirement from that
  trust relationship. [Review all publishers](https://docs.pypi.org/trusted-publishers/security-model/)
  for unintended access. Only the publish job has
  [OIDC token permission](https://docs.pypi.org/trusted-publishers/using-a-publisher/).
  No PyPI password or API token is needed.

## Publish only after release authorization

The repository owner creates the protected version tag on the reviewed commit and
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
