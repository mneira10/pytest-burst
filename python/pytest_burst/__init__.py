"""Local parallel execution for pytest.

PYTEST_DONT_REWRITE

Running python -m pytest_burst.worker imports this assertion-free initializer
before pytest installs its assertion rewriting hook.
"""
