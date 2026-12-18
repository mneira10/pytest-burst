from collections import Counter
from copy import deepcopy

import pytest
from checks import Session, collection, read_sessions, validate

PASSED = [("setup", "passed"), ("call", "passed"), ("teardown", "passed")]
CALLED = [PASSED[0], ("execute", ""), *PASSED[1:]]
EXPECTED = Counter(["a", "b"])
REFERENCE = {"a": PASSED.copy(), "b": PASSED.copy()}


@pytest.fixture
def sessions():
    return {
        "main": Session(0, 2, False, [], None, deepcopy(REFERENCE)),
        "gw0": Session(2, 1, True, ["a"], 40, {"a": CALLED.copy()}),
        "gw1": Session(2, 1, True, ["b"], 30, {"b": CALLED.copy()}),
    }


def check(sessions, engine="burst", fallback=False, reference=REFERENCE, grouped=False):
    return validate(sessions, engine, 2, EXPECTED, reference, fallback, grouped=grouped)


def test_collect_only_preserves_multiplicity():
    main = Session(0, 2, False, ["b", "a"], None, {})
    assert collection({"main": main}) == EXPECTED
    main.selected.append("a")
    main.collected += 1
    with pytest.raises(ValueError, match="duplicate"):
        collection({"main": main})


def test_collect_only_rejects_empty_and_incomplete():
    for nodes in ([], ["a"]):
        with pytest.raises(ValueError):
            collection({"main": Session(0, 2, False, nodes, None, {})})


def test_time_is_earliest_setup_and_both_entry_points_need_a_controller(sessions):
    for engine in ("burst", "burst-pytest"):
        assert check(sessions, engine) == (REFERENCE, 30, 2, 2)
        with pytest.raises(ValueError, match="workers"):
            check({k: s for k, s in sessions.items() if k != "main"}, engine)


def test_each_xdist_worker_collects_the_whole_selection_even_when_idle(sessions):
    for worker in ("gw0", "gw1"):
        sessions[worker].selected = ["b", "a"]
        sessions[worker].collected = 2
        sessions[worker].burst_worker = False
    sessions["gw0"].events["b"] = sessions["gw1"].events.pop("b")
    sessions["gw1"].first = None
    assert check(sessions, "xdist") == (REFERENCE, 40, 1, 2)
    sessions["gw1"].selected = ["a", "a"]
    with pytest.raises(ValueError, match="selection"):
        check(sessions, "xdist")


def test_grouped_burst_requires_the_entire_selection_on_idle_workers(sessions):
    for worker in ("gw0", "gw1"):
        sessions[worker].selected = ["a", "b"]
        sessions[worker].collected = 2
    sessions["gw0"].events["b"] = sessions["gw1"].events.pop("b")
    sessions["gw1"].first = None
    assert check(sessions, grouped=True) == (REFERENCE, 40, 1, 2)
    # The same trace cannot pass as a streaming run.
    with pytest.raises(ValueError, match="selection"):
        check(sessions)
    for wrong in ([], ["a"], ["a", "a"]):
        sessions["gw1"].selected = wrong
        sessions["gw1"].collected = len(wrong)
        with pytest.raises(ValueError, match="selection"):
            check(sessions, grouped=True)


def test_grouped_burst_rejects_split_files_even_with_complete_reports(sessions):
    nodes = ["test_a.py::test_one[a::b]", "test_a.py::test_two"]
    for worker, node in zip(("gw0", "gw1"), nodes):
        sessions[worker].selected = nodes
        sessions[worker].collected = len(nodes)
        sessions[worker].events = {node: CALLED}
    sessions["main"].events = dict.fromkeys(nodes, PASSED)
    # Loadgroup and loadscope collect everywhere but may split a file.
    validate(
        sessions,
        "burst",
        2,
        Counter(nodes),
        sessions["main"].events,
        False,
        full_collection=True,
    )
    with pytest.raises(ValueError, match="grouped file"):
        validate(
            sessions,
            "burst",
            2,
            Counter(nodes),
            sessions["main"].events,
            False,
            grouped=True,
        )


def test_reject_duplicate_and_wrong_selection_even_with_complete_reports(sessions):
    sessions["gw1"].selected = ["a"]
    with pytest.raises(ValueError, match="selection"):
        check(sessions)
    sessions["gw1"].events = {"a": CALLED}
    with pytest.raises(ValueError, match="duplicate"):
        check(sessions)


@pytest.mark.parametrize(
    "bad",
    [
        PASSED,
        CALLED * 2,
        CALLED[:-1],
        CALLED[:2] + CALLED[1:],
        [*CALLED[:2], ("call", "failed"), PASSED[-1]],
        [*CALLED[:-1], ("teardown", "failed")],
        [("setup", "skipped"), *CALLED[1:]],
    ],
)
def test_reject_bad_local_execution(sessions, bad):
    sessions["gw0"].events["a"] = bad
    with pytest.raises(ValueError):
        check(sessions)


@pytest.mark.parametrize(
    "middle",
    [
        [("subtest", "passed")],  # Missing parent report.
        [("subtest", "failed"), ("call", "passed")],
        [("call", "passed"), ("subtest", "passed")],
        [("call", "passed"), ("call", "passed")],
    ],
)
def test_only_subtests_can_precede_the_parent_call_report(sessions, middle):
    sessions["gw0"].events["a"][2:-1] = middle
    with pytest.raises(ValueError, match="invalid execution"):
        check(sessions, reference=None)


def test_subtests_preserve_order_and_multiplicity_without_extra_calls(sessions):
    subtests = [("subtest", "passed"), ("subtest", "xskipped")]
    sessions["gw0"].events["a"][2:2] = subtests
    with pytest.raises(ValueError, match="controller reports"):
        check(sessions)
    sessions["main"].events["a"][1:1] = subtests
    with pytest.raises(ValueError, match="outcomes"):
        check(sessions)
    reference = deepcopy(sessions["main"].events)
    actual, _, _, calls = check(sessions, reference=reference)
    assert calls == 2
    assert actual == reference
    reference["a"][1:3] = reversed(subtests)
    with pytest.raises(ValueError, match="outcomes"):
        check(sessions, reference=reference)


@pytest.mark.parametrize("outcome", ["skipped", "xskipped", "xpassed"])
def test_outcome_must_match_both_controller_and_reference(sessions, outcome):
    sessions["gw1"].events["b"][2] = ("call", outcome)
    with pytest.raises(ValueError, match="controller reports"):
        check(sessions)
    sessions["main"].events["b"][1] = ("call", outcome)
    with pytest.raises(ValueError, match="outcomes"):
        check(sessions)
    assert check(sessions, reference=sessions["main"].events)[-1] == 2


def test_setup_skip_has_no_call(sessions):
    skip = [("setup", "skipped"), ("teardown", "passed")]
    sessions["gw1"].events["b"] = sessions["main"].events["b"] = skip
    assert check(sessions, reference={"a": PASSED, "b": skip})[-1] == 1


def test_wrong_engine_count_or_missing_worker(sessions):
    sessions["gw0"].burst_worker = False
    with pytest.raises(ValueError, match="engine"):
        check(sessions)
    sessions["gw0"].burst_worker = True
    sessions["gw1"].workers = 3
    with pytest.raises(ValueError, match="count"):
        check(sessions)
    del sessions["gw1"]
    with pytest.raises(ValueError, match="workers"):
        check(sessions)


def test_fallback_requires_only_local_execution_and_explicit_evidence(sessions):
    with pytest.raises(ValueError):
        check(sessions, fallback=True)
    main = Session(0, 2, False, ["a", "b"], 40, {"a": CALLED, "b": CALLED})
    with pytest.raises(ValueError):
        check({"main": main})
    assert check({"main": main}, fallback=True) == (REFERENCE, 40, 1, 2)


@pytest.mark.parametrize(
    "invalid",
    [
        "first\t50\tb\nsetup\tpassed\ta\n",
        "first\t99\ta\n",
        "first\t20\ta\nfirst\t21\ta\n",
        "session\tmain\t0\n",
    ],
)
def test_invalid_trace(tmp_path, invalid):
    (tmp_path / "trace").write_text(
        f'session\tmain\t0\n{invalid}finish\t[1, false, ["a"]]\n'
    )
    with pytest.raises(ValueError):
        read_sessions(tmp_path, 10, 90)


@pytest.mark.parametrize(
    "prefix",
    [
        "execute\ta\ndeferred_setup\tpassed\ta\n",
        "execute\ta\nsetup\tpassed\ta\n",
        "execute\ta\ndeferred_setup\tskipped\ta\n",
        "execute\ta\ndeferred_setup\tpassed\tb\n",
        "deferred_setup\tpassed\ta\n",
        "execute\ta\nexecute\ta\ndeferred_setup\tpassed\ta\n",
        (
            "execute\ta\ndeferred_setup\tpassed\ta\ncall\trerun\ta\n"
            "execute\ta\nsetup\tpassed\ta\n"
        ),
    ],
)
def test_only_one_call_with_verified_deferred_setup(tmp_path, prefix):
    (tmp_path / "trace").write_text(
        "session\tmain\t0\nfirst\t50\ta\n"
        f"{prefix}call\tpassed\ta\nteardown\tpassed\ta\n"
        'finish\t[1, false, ["a"]]\n'
    )

    def check_trace():
        return validate(
            read_sessions(tmp_path, 10, 90),
            "serial",
            2,
            Counter(["a"]),
            {"a": PASSED},
            False,
        )

    if prefix == "execute\ta\ndeferred_setup\tpassed\ta\n":
        assert check_trace() == ({"a": PASSED}, 50, 1, 1)
    else:
        with pytest.raises(ValueError):
            check_trace()
