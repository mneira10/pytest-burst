"""Generate standalone pytest suites and their expected node IDs."""

import argparse
import random
from pathlib import Path

SHAPES = ("light", "skew", "large-file")
SEED = 42
EXTRA = 100_000
FOCUS = "test_0000.py::test_roundtrip[0]"


def generate(root: Path, shape: str, extra: int, seed: int) -> set[str]:
    if shape not in SHAPES or extra < 0:
        raise ValueError("invalid shape or unrelated test count")
    root.mkdir()
    (root / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    expected = set()

    def module(name: str, count: int, slow: bool = False) -> None:
        cases = list(range(count))
        rng.shuffle(cases)
        source = (
            "import time\nimport pytest\n\n\n"
            f'@pytest.mark.parametrize("value", {cases})\n'
            "def test_roundtrip(value):\n"
            + ("    time.sleep(0.02)\n" if slow else "")
            + "    assert int(str(value)) == value\n"
        )
        (root / name).write_text(source, encoding="utf-8")
        expected.update(f"{name}::test_roundtrip[{i}]" for i in cases)

    rng = random.Random(seed)
    if shape == "large-file":
        module("test_0000.py", 10_000)
    else:
        # Concentrate the delay away from the focused node.
        slow_file = rng.randrange(1, 8)
        for i in range(8):
            module(f"test_{i:04}.py", 16, shape == "skew" and i == slow_file)

    # Keep the unrelated files identical across all three shapes.
    rng = random.Random(seed + 1)
    for i in range(0, extra, 100):
        module(f"test_extra_{i // 100:04}.py", min(100, extra - i))
    return expected


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--suite", choices=SHAPES, default="light")
    parser.add_argument("--extra-tests", type=int, default=0)
    parser.add_argument("--seed", type=int, default=SEED)
    args = parser.parse_args()
    ids = generate(args.directory, args.suite, args.extra_tests, args.seed)
    print(f"Generated {len(ids)} tests. Focus with pytest '{FOCUS}'")
