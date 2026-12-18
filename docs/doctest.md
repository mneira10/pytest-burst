# Running module doctests

Use pytest's built-in `--doctest-modules` with either Burst command.

```sh
pytest -n 2 --doctest-modules src tests
burst --doctest-modules src tests
```

Burst switches the default `worksteal` mode to [full collection with
`loadfile`](placement.md). Pytest searches Python modules for examples even
when their names fall outside `python_files`. It also collects ordinary
tests in matching files. Each worker imports the selected modules, so use
`-n 0` if imports must run only once. Workers must agree on the ordered
selection and placement keys before any test runs.

Explicit placement modes keep their grouping. In `loadscope`, examples and
free functions from the same module stay together. In `loadgroup`, each
unmarked example item is independent. Pytest handles node IDs, `-k`, ignores,
`getfixture`, the `doctest_namespace` fixture and `+SKIP`.

Pytest reads `doctest_optionflags` and accepts the module options from the
command line or `addopts`. For example, to show a diff for each mismatch
in a docstring, use

```ini
[pytest]
addopts = --doctest-modules --doctest-continue-on-failure --doctest-report=ndiff
doctest_optionflags = ELLIPSIS NORMALIZE_WHITESPACE
```

Pytest can report two collection errors or skips for the same file, one
from each module collector. Burst forwards each once across workers.
`--doctest-ignore-import-errors` only affects the doctest collector. A
regular test module that fails to import still stops execution.

Custom `--doctest-glob` patterns, discovered `test*.txt` files and explicit
text file targets keep the run serial. The usual plugin, conftest and
selection checks still apply. A custom collector registered during module
imports can only be detected after workers start. Burst then stops before
dispatch and leaves the serial rerun to you.
