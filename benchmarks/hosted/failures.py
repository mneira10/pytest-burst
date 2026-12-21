"""Keep bounded pytest failure identifiers from a private, untrusted log."""

import json
import re
import sys
from pathlib import Path

# Only module basenames, class and test identifiers. No parameter values,
# paths, captured output, exception messages or runner commands.
FAILED = re.compile(
    rb"^(?:FAILED|ERROR) (?:[a-zA-Z0-9_.-]+/)*"
    rb"([a-zA-Z0-9_]+\.py(?:::[a-zA-Z0-9_]+)+)(?=\[| |\r?$)",
    re.MULTILINE,
)


def identifiers(log):
    with log.open("rb") as stream:
        stream.seek(max(log.stat().st_size - 8000, 0))
        names = FAILED.findall(stream.read())
    return [name.decode("ascii") for name in dict.fromkeys(names) if len(name) < 240][
        :12
    ]


if __name__ == "__main__":
    log = Path(sys.argv[1])
    if log.is_file() and (names := identifiers(log)):
        log.with_name("failures.json").write_text(json.dumps(names) + "\n")
