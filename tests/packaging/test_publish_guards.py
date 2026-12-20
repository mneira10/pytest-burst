"""Exercise the read-only preflight with synthetic gh api responses."""

import json
import subprocess
from pathlib import Path

import pytest

TAGS = "rulesets?targets=tag&includes_parents=true&per_page=100"
DETAIL = "rulesets/17"
ENV = "environments/pypi"
POLICIES = f"{ENV}/deployment-branch-policies"
PEOPLE = "collaborators?per_page=100"
REPO = "mneira10/pytest-burst"
ARGS = ["--reviewer", "alice"]


@pytest.fixture
def github(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "tools"))
    import check_publish_guards as guards

    summary = {
        "id": 17,
        "target": "tag",
        "source": REPO,
        "source_type": "Repository",
        "enforcement": "active",
    }
    owner = {"type": "User", "login": "mneira10", "id": 1}
    reviewer = {"type": "User", "login": "alice", "id": 2}
    responses = {
        TAGS: [[summary]],
        DETAIL: {
            **summary,
            "conditions": {"ref_name": {"include": ["refs/tags/v*"], "exclude": []}},
            "rules": [{"type": "creation"}, {"type": "update"}, {"type": "deletion"}],
            "bypass_actors": [
                {"actor_type": "User", "actor_id": 1, "bypass_mode": "always"}
            ],
        },
        ENV: {
            "name": "pypi",
            "can_admins_bypass": False,
            "deployment_branch_policy": {
                "protected_branches": False,
                "custom_branch_policies": True,
            },
            "protection_rules": [
                {"type": "branch_policy"},
                {
                    "type": "required_reviewers",
                    "prevent_self_review": True,
                    "reviewers": [{"type": "User", "reviewer": reviewer}],
                },
            ],
        },
        POLICIES: {
            "total_count": 1,
            "branch_policies": [{"type": "tag", "name": "v*"}],
        },
        PEOPLE: [
            [{**owner, "permissions": {"admin": True, "pull": True, "push": True}}],
            [{**reviewer, "permissions": {"pull": True}}],
        ],
    }
    calls = []

    def run(command, **kwargs):
        path = command[-1].removeprefix(f"repos/{REPO}/")
        expected = [
            "gh",
            "api",
            "--hostname",
            "github.com",
            "--method",
            "GET",
            "-H",
            "X-GitHub-Api-Version: 2026-03-10",
        ]
        if path in (TAGS, PEOPLE):
            expected += ["--paginate", "--slurp"]
        assert command == [*expected, f"repos/{REPO}/{path}"]
        calls.append(path)
        response = responses[path]
        if isinstance(response, Exception):
            raise response
        if isinstance(response, subprocess.CompletedProcess):
            return response
        return subprocess.CompletedProcess(
            command, 0, stdout=json.dumps(response).encode()
        )

    monkeypatch.setattr(guards.subprocess, "run", run)
    return guards.main, responses, calls


def test_read_only_preflight_checks_all_pages_and_leaves_pypi_manual(github, capsys):
    main, responses, calls = github
    responses[DETAIL]["rules"][1]["parameters"] = {
        "update_allows_fetch_and_merge": False
    }
    assert main(ARGS) == 0
    assert sorted(calls) == sorted(responses)
    assert "Manually verify PyPI" in capsys.readouterr().out


def test_reports_independent_gaps_without_echoing_api_errors(github, capsys):
    main, responses, _ = github
    responses[TAGS] = [[]]
    responses[ENV] = subprocess.CompletedProcess([], 1, stdout=b"{}", stderr=b"private")
    responses[PEOPLE].pop()
    assert main([]) == 1
    error = capsys.readouterr().err
    assert "tag ruleset" in error
    assert "cannot read environments/pypi" in error
    assert "second collaborator" in error
    assert "private" not in error


@pytest.mark.parametrize(
    "response",
    [
        OSError(),
        subprocess.TimeoutExpired("gh", 30),
        subprocess.CompletedProcess([], 0, stdout=b"{"),
        None,
        {},
        [None],
    ],
)
def test_unavailable_or_invalid_api_fails_closed(github, response):
    main, responses, _ = github
    responses[TAGS] = response
    assert main(ARGS) == 1


@pytest.mark.parametrize(
    "path, value",
    [
        ((TAGS, 0, 0, "enforcement"), "disabled"),
        ((DETAIL, "id"), 18),
        ((DETAIL, "source"), "other/repo"),
        ((DETAIL, "source_type"), "Organization"),
        ((DETAIL, "enforcement"), "evaluate"),
        ((DETAIL, "target"), "branch"),
        ((DETAIL, "conditions", "ref_name", "include"), ["refs/tags/v1*"]),
        ((DETAIL, "conditions", "ref_name", "exclude"), ["refs/tags/v2*"]),
        ((DETAIL, "rules", 0, "type"), "non_fast_forward"),
        ((DETAIL, "rules", 1, "type"), "non_fast_forward"),
        ((DETAIL, "rules", 1, "parameters"), {"update_allows_fetch_and_merge": True}),
        ((DETAIL, "rules", 2, "type"), "update"),
        ((DETAIL, "bypass_actors"), []),
        ((DETAIL, "bypass_actors", 0, "actor_type"), "RepositoryRole"),
        ((DETAIL, "bypass_actors", 0, "actor_id"), 2),
        ((DETAIL, "bypass_actors", 0, "actor_id"), True),
        ((DETAIL, "bypass_actors", 0, "bypass_mode"), "exempt"),
        ((ENV, "name"), "staging"),
        ((ENV, "can_admins_bypass"), True),
        ((ENV, "can_admins_bypass"), 0),
        ((ENV, "deployment_branch_policy"), None),
        ((ENV, "deployment_branch_policy", "protected_branches"), True),
        ((ENV, "deployment_branch_policy", "custom_branch_policies"), False),
        ((ENV, "protection_rules", 0, "type"), "wait_timer"),
        ((ENV, "protection_rules", 1, "prevent_self_review"), False),
        ((ENV, "protection_rules", 1, "reviewers"), []),
        ((ENV, "protection_rules", 1, "reviewers", 0, "type"), "Team"),
        ((ENV, "protection_rules", 1, "reviewers", 0, "reviewer", "id"), 1),
        ((ENV, "protection_rules", 1, "reviewers", 0, "reviewer", "login"), "eve"),
        ((POLICIES, "total_count"), 2),
        ((POLICIES, "total_count"), True),
        ((POLICIES, "branch_policies", 0, "type"), "branch"),
        ((POLICIES, "branch_policies", 0, "name"), "*"),
        ((PEOPLE, 0, 0, "permissions", "admin"), False),
        ((PEOPLE, 0, 0, "permissions", "push"), False),
        ((PEOPLE, 1), []),
        ((PEOPLE, 1, 0, "permissions", "pull"), False),
        ((PEOPLE, 1, 0, "type"), "Bot"),
    ],
)
def test_unsafe_or_inconsistent_settings(github, path, value):
    main, item, _ = github
    for key in path[:-1]:
        item = item[key]
    item[path[-1]] = value
    assert main(ARGS) == 1


@pytest.mark.parametrize(
    "path, key",
    [
        (DETAIL, "bypass_actors"),
        (ENV, "can_admins_bypass"),
        (POLICIES, "total_count"),
    ],
)
def test_redacted_fields_are_not_safe_defaults(github, path, key):
    main, responses, _ = github
    del responses[path][key]
    assert main(ARGS) == 1


def test_deployment_pattern_must_explicitly_target_tags(github):
    main, responses, _ = github
    del responses[POLICIES]["branch_policies"][0]["type"]
    assert main(ARGS) == 1


@pytest.mark.parametrize(
    "args", [[], ["--reviewer", "mneira10"], ["--reviewer", "eve"]]
)
def test_requires_named_independent_collaborator(github, args):
    main, _, _ = github
    assert main(args) == 1


@pytest.mark.parametrize("path", [TAGS, DETAIL, ENV, POLICIES, PEOPLE])
def test_reject_extra_or_ambiguous_settings(github, path):
    main, responses, _ = github
    items = {
        TAGS: responses[TAGS],
        DETAIL: responses[DETAIL]["bypass_actors"],
        ENV: responses[ENV]["protection_rules"][1]["reviewers"],
        POLICIES: responses[POLICIES]["branch_policies"],
        PEOPLE: responses[PEOPLE],
    }[path]
    items.append(items[-1])
    assert main(ARGS) == 1
