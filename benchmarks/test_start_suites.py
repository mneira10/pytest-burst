from collections import Counter
from types import SimpleNamespace

import bench
import pytest
from start_suites import SHAPES, generate


@pytest.mark.parametrize(
    ("shape", "large", "modules", "items_per_module"),
    [
        ("wide", False, 192, 3),
        ("tree", False, 192, 3),
        ("params", False, 20, 64),
        ("wide", True, 2_048, 3),
        ("tree", True, 2_048, 3),
        ("params", True, 20, 5_000),
    ],
)
def test_layout(tmp_path, shape, large, modules, items_per_module):
    root = tmp_path / shape
    ids = generate(root, shape, large)
    assert (root / "pytest.ini").read_bytes() == b"[pytest]\n"
    paths = list(root.rglob("*.py"))
    assert len(paths) == len({path.name for path in paths}) == modules
    assert Counter(node.partition("::")[0] for node in ids) == {
        path.relative_to(root).as_posix(): items_per_module for path in paths
    }
    if shape == "tree":
        assert len({path.parent for path in paths}) == modules // 4
        assert all(len(path.relative_to(root).parts) == 3 for path in paths)
        assert len(list(root.rglob("*.md"))) == modules
        assert len(list(root.rglob("*.json"))) == modules
    else:
        assert all(path.parent == root for path in paths)


def files(root):
    return {
        path.relative_to(root): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file()
    }


@pytest.mark.parametrize(("large", "services"), [(False, 128), (True, 512)])
def test_sparse_keeps_one_test_in_each_service(tmp_path, large, services):
    root = tmp_path / "suite"
    ids = generate(root, "sparse", large)
    assert len(list(root.rglob("*.py"))) == services * 16
    assert len(list(root.rglob("*.md"))) == services * 16
    assert len(list(root.rglob("*.json"))) == services * 16
    assert ids == {
        f"service_{i:03d}/feature_0/test_order_{16 * i:04d}.py::test_roundtrip"
        for i in range(services)
    }


@pytest.mark.parametrize("shape", SHAPES)
def test_reproducible_full_run(tmp_path, shape):
    root = tmp_path / "suite"
    other = tmp_path / "copy"
    ids = generate(root, shape, large=False)
    assert generate(other, shape, large=False) == ids
    assert files(root) == files(other)

    # The serial reference checks every execution and report against the IDs.
    options = SimpleNamespace(state="cold", workers=4, timeout=60, output=tmp_path)
    (row,) = bench.series(options, root, ids, "reference", focused=False)
    assert row["passed"] == len(ids)


def test_requires_valid_shape_and_fresh_root(tmp_path):
    root = tmp_path / "suite"
    with pytest.raises(ValueError, match="shape"):
        generate(root, "unknown", large=False)
    assert not root.exists()
    with pytest.raises(FileExistsError):
        generate(tmp_path, "wide", large=False)
