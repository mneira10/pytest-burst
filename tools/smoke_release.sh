#!/usr/bin/env bash
# Run from the project root or the unpacked sdist.
set -euo pipefail
if [[ $# != 3 ]]; then
  echo "Usage: bash tools/smoke_release.sh ARTIFACT PYTHON PYTEST_VERSION" >&2
  exit 2
fi
artifact=$1
python=$2
pytest_version=$3
xdist='pytest-xdist>=3.6,<4'
if [[ ! -f "$artifact" ]]; then
  echo "Expected a local artifact: $artifact" >&2
  exit 2
fi

mkdir -p build
tmp=$(mktemp -d build/smoke.XXXXXXXX)
trap 'rm -rf "$tmp"' EXIT

# Use the interpreter's own scripts directory, including on Windows.
check_install() {
  local venv=$1 plugins=$2
  shift 2
  uv pip check --python "$venv"
  PYTEST_ADDOPTS= PYTEST_PLUGINS= BURST_SMOKE_PLUGINS="$plugins" \
    uv run --no-project --python "$venv" \
    python -I -m pytest -v tests/packaging/test_wheel.py "$@"
}

case "$artifact" in
  *.whl)
    # Start with the same pytest command users run before switching. Don't
    # leave xdist installed (or disable it via addopts) in the clean trial.
    uv venv --python "$python" "$tmp/xdist"
    uv pip install --only-binary :all: --python "$tmp/xdist" "pytest==$pytest_version" "$xdist"
    check_install "$tmp/xdist" xdist
    install_flags=(--only-binary :all:)
    ;;
  *.tar.gz) install_flags=() ;;  # The separate source check builds with Rust.
  *) echo "Expected a .whl or .tar.gz artifact" >&2; exit 2 ;;
esac

uv venv --python "$python" "$tmp/burst"
uv pip install "${install_flags[@]}" --python "$tmp/burst" "$artifact" "pytest==$pytest_version"
check_install "$tmp/burst" burst tests/acceptance/test_behavior.py::test_outcomes

if [[ "$artifact" == *.whl ]]; then
  uv pip install --only-binary :all: --python "$tmp/burst" "pytest==$pytest_version" "$xdist"
  # Include the real xdist outcome comparisons, unavailable in the clean venv.
  check_install "$tmp/burst" both tests/acceptance/test_behavior.py::test_outcomes
fi
