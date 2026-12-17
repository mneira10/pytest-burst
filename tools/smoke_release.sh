#!/usr/bin/env bash
# Run from the project root or the unpacked sdist.
set -euo pipefail
if [[ $# != 3 ]]; then
  echo "Usage: bash tools/smoke_release.sh ARTIFACT PYTHON PYTEST_VERSION" >&2
  exit 2
fi

# Install into the interpreter's own scripts directory, including on Windows.
mkdir -p build
venv=$(mktemp -d build/smoke.XXXXXXXX)
trap 'rm -rf "$venv"' EXIT
uv venv --python "$2" "$venv"
uv pip install --python "$venv" "$1" "pytest==$3"
uv pip check --python "$venv"
uv run --no-project --python "$venv" python -I -m pytest \
  tests/packaging/test_wheel.py tests/acceptance/test_behavior.py::test_outcomes
