"""Exercise built-in subtest reports through the installed coordinator and pytest."""

import pytest

from .project import BURST, run

UNITTEST = {
    "test_loop.py": """
        import unittest
        import pytest
        from probe import record

        class Loop(unittest.TestCase):
            @pytest.fixture(autouse=True)
            def observe(self, request):
                record(request)

            def test_ok(self):
                for i in range(2):
                    with self.subTest(i=i):
                        assert i < 2

            def test_bad(self):
                with self.subTest("limit", i=2):
                    self.fail("outside range")
                with self.subTest("later", i=3):
                    self.skipTest("not ready")
    """
}


@pytest.mark.parametrize("runner", BURST)
@pytest.mark.parametrize("mode", ["worksteal", "loadscope"])
@pytest.mark.parametrize("failing", [False, True])
def test_unittest_subtests(tmp_path, runner, mode, failing):
    node = "test_loop.py::Loop::" + ("test_bad" if failing else "test_ok")
    result = run(tmp_path, runner, UNITTEST, f"--dist={mode}", "-q", "-ra", node)
    result.check(1 if failing else 0, [node])
    assert result.events[0].worker
    if failing:
        assert "outside range" in result.output
        assert "1 failed" in result.output
    if pytest.version_tuple < (9,):
        # 8.4 runs these as ordinary unittest methods without subreports.
        assert "SUBFAILED" not in result.output
        assert "subtests passed" not in result.output
    elif failing:
        assert "SUBFAILED[limit] (i=2)" in result.output
        assert "SUBSKIPPED[later] (i=3)" in result.output
        assert "not ready" in result.output
        assert "1 failed, 1 passed, 1 skipped" in result.output
    else:
        assert "1 passed, 2 subtests passed" in result.output


@pytest.mark.skipif(pytest.version_tuple < (9,), reason="requires built-in subtests")
@pytest.mark.parametrize("runner", BURST)
@pytest.mark.parametrize("mode", ["worksteal", "loadfile"])
def test_subtests_fixture(tmp_path, runner, mode):
    files = {
        "test_cases.py": """
            import pytest
            from probe import record

            def test_cases(request, subtests):
                record(request)
                with subtests.test("bad", n=4, label="red"):
                    print("captured detail")
                    pytest.fail("bad case")
                with subtests.test():
                    pass

            def test_next(request):
                record(request)
        """
    }
    result = run(tmp_path, runner, files, f"--dist={mode}", "-v", "-ra", "--tb=short")
    result.check(1, ["test_cases.py::test_cases", "test_cases.py::test_next"])
    assert all(e.worker for e in result.events)
    for detail in (
        "SUBFAILED[bad] (n=4, label='red')",
        "bad case",
        "captured detail",
        "SUBPASSED(<subtest>)",
        "contains 1 failed subtest",
        "2 failed, 1 passed, 1 subtests passed",
    ):
        assert detail in result.output


@pytest.mark.skipif(pytest.version_tuple < (9,), reason="requires built-in subtests")
@pytest.mark.parametrize("mode", ["worksteal", "loadgroup"])
def test_subtest_skips_and_xfails_do_not_fail_parent(tmp_path, mode):
    files = {
        "test_optional.py": """
            import pytest
            from probe import record

            def test_optional(request, subtests):
                record(request)
                with subtests.test("missing", codes={7}):
                    pytest.skip("not installed")
                with subtests.test("known", pair=(1, 2)):
                    pytest.xfail("known bug")
        """
    }
    result = run(tmp_path, "plugin", files, f"--dist={mode}", "-v", "-ra")
    result.check(0, ["test_optional.py::test_optional"])
    assert result.events[0].worker
    assert "SUBSKIPPED[missing] (codes={7})" in result.output
    assert "not installed" in result.output
    assert "SUBXFAIL[known] (pair=(1, 2))" in result.output
    assert "known bug" in result.output
    assert "1 passed, 1 skipped, 1 xfailed" in result.output


@pytest.mark.skipif(pytest.version_tuple < (9,), reason="requires built-in subtests")
def test_unittest_without_subtests_plugin(tmp_path):
    node = "test_loop.py::Loop::test_ok"
    result = run(tmp_path, "native", UNITTEST, "-p", "no:subtests", "-q", node)
    result.check(0, [node])
    assert result.events[0].worker
    assert "3 passed" in result.output


@pytest.mark.parametrize("spoof", [False, True])
def test_duplicate_call_is_fatal_even_with_subtest_attributes(tmp_path, spoof):
    files = {
        "test_extra.py": f"""
            import pytest
            from probe import record

            def test_extra(request):
                record(request)
                item = request.node
                report = pytest.TestReport(
                    item.nodeid, item.location, {{}}, "passed", None, "call"
                )
                if {spoof}:
                    report._report_type = "SubTestReport"
                    setattr(report, "_subtest.context", dict(msg=None, kwargs={{}}))
                item.ihook.pytest_runtest_logreport(report=report)
        """
    }
    result = run(tmp_path, "native", files)
    result.check(3, ["test_extra.py::test_extra"])
    assert result.events[0].worker
    assert "falling back" not in result.output
