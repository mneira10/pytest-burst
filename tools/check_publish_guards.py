"""Check GitHub release settings before tagging. See docs/releasing.md."""

import argparse
import json
import subprocess
import sys

REPO = "mneira10/pytest-burst"
OWNER = REPO.split("/")[0]


def require(condition, message):
    if not condition:
        raise ValueError(message)


def get(path, *, collection=False):
    command = [
        "gh",
        "api",
        "--hostname",
        "github.com",
        "--method",
        "GET",
        "-H",
        "X-GitHub-Api-Version: 2026-03-10",
    ]
    if collection:
        command.extend(["--paginate", "--slurp"])
    try:
        result = subprocess.run(
            [*command, f"repos/{REPO}/{path}"],
            capture_output=True,
            check=False,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ValueError(
            f"cannot run gh api for {path}, check gh and connectivity"
        ) from error
    require(
        result.returncode == 0, f"cannot read {path}, check existence and gh access"
    )
    try:
        data = json.loads(result.stdout)
    except ValueError as error:
        raise ValueError(f"invalid JSON from {path}") from error
    if collection:
        require(
            isinstance(data, list)
            and data
            and all(isinstance(page, list) for page in data),
            f"invalid pages from {path}",
        )
        return [item for page in data for item in page]
    require(isinstance(data, dict), f"expected an object from {path}")
    return data


def only(items, message):
    require(isinstance(items, list) and len(items) == 1, message)
    require(isinstance(items[0], dict), message)
    return items[0]


def valid_id(value):
    return type(value) is int and value > 0


def rules_by_type(items, expected, message):
    require(isinstance(items, list) and len(items) == len(expected), message)
    rules = {rule["type"]: rule for rule in items}
    require(rules.keys() == expected, message)
    return rules


def check_tags():
    summary = only(
        get("rulesets?targets=tag&includes_parents=true&per_page=100", collection=True),
        "expected exactly one active repository tag ruleset for v*",
    )
    require(valid_id(summary.get("id")), "missing tag ruleset ID")
    ruleset = get(f"rulesets/{summary['id']}")
    for item in (summary, ruleset):
        require(
            item.get("source_type") == "Repository"
            and item.get("source") == REPO
            and item.get("target") == "tag"
            and item.get("enforcement") == "active"
            and valid_id(item.get("id"))
            and item["id"] == summary["id"],
            f"verify the active tag ruleset belongs to {REPO} and matches its listing",
        )
    require(
        ruleset.get("conditions")
        == {"ref_name": {"include": ["refs/tags/v*"], "exclude": []}},
        "target refs/tags/v* with no exclusions or other conditions",
    )
    rules = rules_by_type(
        ruleset.get("rules"),
        {"creation", "update", "deletion"},
        "restrict tag creation, update and deletion in the same ruleset",
    )
    for name, rule in rules.items():
        if "parameters" in rule:
            params = rule["parameters"]
            require(
                name == "update"
                and len(params) == 1
                and params.get("update_allows_fetch_and_merge") is False,
                "unsupported tag rule parameters",
            )
    actor = only(
        ruleset.get("bypass_actors"),
        f"verify visible bypass list with only {OWNER} (requires ruleset write access)",
    )
    require(
        actor.get("actor_type") == "User"
        and actor.get("bypass_mode") == "always"
        and valid_id(actor.get("actor_id")),
        f"allow only user {OWNER} to bypass tag restrictions in always mode",
    )
    return actor["actor_id"]


def check_environment():
    env = get("environments/pypi")
    require(env.get("name") == "pypi", "verify environment name pypi")
    require(
        env.get("can_admins_bypass") is False, "verify administrator bypass is disabled"
    )
    policy = env.get("deployment_branch_policy")
    require(
        isinstance(policy, dict)
        and policy.get("protected_branches") is False
        and policy.get("custom_branch_policies") is True,
        "select custom deployment branches and tags",
    )
    rules = rules_by_type(
        env.get("protection_rules"),
        {"required_reviewers", "branch_policy"},
        "require reviewer and branch policy protection rules",
    )
    review = rules["required_reviewers"]
    require(review.get("prevent_self_review") is True, "enable prevent self-review")
    entry = only(review.get("reviewers"), "require exactly one independent reviewer")
    user = entry["reviewer"]
    require(
        entry.get("type") == user.get("type") == "User" and valid_id(user.get("id")),
        "use a named GitHub user as reviewer",
    )
    policies = get("environments/pypi/deployment-branch-policies")
    message = "allow only the tag pattern v* and no branches"
    policy = only(policies.get("branch_policies"), message)
    require(
        type(policies.get("total_count")) is int
        and policies["total_count"] == 1
        and policy.get("type") == "tag"
        and policy.get("name") == "v*",
        message,
    )
    return user


def check_people(reviewer, tagger_id, required_user):
    collaborators = get("collaborators?per_page=100", collection=True)

    def collaborator(login):
        user = only(
            [person for person in collaborators if person["login"] == login],
            f"verify {login} is an accepted repository collaborator",
        )
        require(
            user.get("type") == "User"
            and valid_id(user.get("id"))
            and user["permissions"].get("pull") is True,
            f"verify {login} has read access as a user",
        )
        return user

    owner = collaborator(OWNER)
    require(
        owner["permissions"].get("admin") is True
        and owner["permissions"].get("push") is True,
        f"verify {OWNER} has admin and push access",
    )
    if tagger_id is not None:
        require(tagger_id == owner["id"], f"only {OWNER} may bypass tag restrictions")
    require(
        len(collaborators) > 1,
        f"only {OWNER} listed, need a second collaborator for --reviewer",
    )
    require(
        reviewer and reviewer.lower() != OWNER,
        "choose an independent collaborator and pass --reviewer LOGIN",
    )
    user = collaborator(reviewer)
    require(user["id"] != owner["id"], "reviewer must differ from the release owner")
    if required_user is not None:
        require(
            required_user.get("login") == reviewer
            and required_user["id"] == user["id"],
            f"make {reviewer} the required pypi reviewer",
        )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--reviewer", help="expected independent GitHub login (needed to pass)"
    )
    args = parser.parse_args(argv)
    gaps = []

    def check(label, function, *args):
        try:
            return function(*args)
        except ValueError as error:
            gaps.append(f"{label}: {error}")
        except (KeyError, TypeError, AttributeError):
            gaps.append(f"{label}: incomplete or malformed GitHub response")

    tagger_id = check("v* tags", check_tags)
    required_user = check("pypi", check_environment)
    check("Collaborators", check_people, args.reviewer, tagger_id, required_user)
    if gaps:
        print("Do not tag.", *gaps, sep="\n", file=sys.stderr)
        return 1
    print(f"GitHub guards verified for {OWNER} and reviewer {args.reviewer}.")
    print("Manually verify PyPI and obtain release authorization before tagging.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
