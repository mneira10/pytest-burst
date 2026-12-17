"""Generate standalone full suites for the time-to-first-work benchmark."""

from pathlib import Path

SHAPES = ("wide", "tree", "params", "sparse")


def _write(path: Path, source: str) -> None:
    path.write_text(source, encoding="utf-8", newline="\n")


def generate(root: Path, shape: str, large: bool) -> set[str]:
    """Create a fresh project and return all expected root-relative pytest IDs."""
    if shape not in SHAPES:
        raise ValueError(f"unknown suite shape: {shape}")
    root.mkdir()
    _write(root / "pytest.ini", "[pytest]\n")
    expected = set()

    if shape == "params":
        count = 5_000 if large else 64
        for i in range(20):
            name = f"test_orders_{i:04d}.py"
            cases = range(i * count, (i + 1) * count)
            _write(
                root / name,
                "import pytest\n\n\n"
                f'@pytest.mark.parametrize("order_id", {cases})\n'
                "def test_roundtrip(order_id):\n"
                "    assert int(str(order_id)) == order_id\n",
            )
            expected.update(f"{name}::test_roundtrip[{case}]" for case in cases)
        return expected

    # The optional sparse case keeps a large tree but runs only one test per
    # service. Every other Python file is a normal application module.
    modules = 2_048 if large else 192
    if shape == "sparse":
        modules = 8_192 if large else 2_048
    for i in range(modules):
        directory = root
        if shape in ("tree", "sparse"):
            # Four features per service, four modules per feature.
            directory = root / f"service_{i // 16:03d}" / f"feature_{i // 4 % 4}"
            data = directory / "data"
            data.mkdir(parents=True, exist_ok=True)
            _write(directory / f"order_{i:04d}.md", f"# Order {i}\n")
            _write(data / f"order_{i:04d}.json", f'{{"id": {i}}}\n')

        if shape == "sparse":
            if i % 16:
                _write(
                    directory / f"order_{i:04d}.py", "def amount():\n    return 125\n"
                )
            else:
                path = directory / f"test_order_{i:04d}.py"
                _write(
                    path,
                    f"def test_roundtrip():\n    assert int(str({i})) == {i}\n",
                )
                expected.add(f"{path.relative_to(root).as_posix()}::test_roundtrip")
            continue

        # Keep wide and tree test modules identical.
        path = directory / f"test_orders_{i:04d}.py"
        _write(
            path,
            f"""import json


def test_parse_id():
    assert int("ORD-{i:06d}".removeprefix("ORD-")) == {i}


def test_format_id():
    assert str({i}).zfill(6) == "{i:06d}"


def test_json_roundtrip():
    order = dict(id={i}, quantity=2)
    assert json.loads(json.dumps(order)) == order
""",
        )
        name = path.relative_to(root).as_posix()
        expected.update(
            f"{name}::{test}"
            for test in ("test_parse_id", "test_format_id", "test_json_roundtrip")
        )
    return expected
