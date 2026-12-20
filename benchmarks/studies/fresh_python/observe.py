"""Staged as sitecustomize only in the synthetic project environment."""

import atexit
import os
import sys
import time
from importlib import _bootstrap

original = _bootstrap._find_and_load
depth = 0
imports = {}


def observe(name, importer):
    global depth
    if name in sys.modules or not (name == "pytest" or name.startswith("pytest_burst.")):
        return original(name, importer)
    depth += 1
    start = time.process_time_ns()
    try:
        return original(name, importer)
    finally:
        elapsed = time.process_time_ns() - start
        depth -= 1
        if depth == 0:  # Include nested imports exactly once.
            imports[name] = imports.get(name, 0) + elapsed


def save():
    _bootstrap._find_and_load = original
    import json

    modules = sorted(n for n in sys.modules if n.startswith("pytest_burst."))
    path = os.path.join(os.environ["IMPORT_TRACE"], str(os.getpid()))
    with open(path, "x") as stream:
        json.dump({"modules": modules, "cpu_ns": imports}, stream)


if __name__ == "sitecustomize":
    atexit.register(save)
    _bootstrap._find_and_load = observe
