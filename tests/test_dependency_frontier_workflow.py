"""Contracts for the scheduled dependency frontier and update policy."""

import json
import shutil
import subprocess
from importlib.metadata import requires
from pathlib import Path

import pytest
import yaml
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
from packaging.version import Version

WORKFLOW_PATH = Path(".github/workflows/dependency-frontier.yml")
DEPENDABOT_PATH = Path(".github/dependabot.yml")


def _workflow() -> str:
    return WORKFLOW_PATH.read_text(encoding="utf-8")


def _dependabot() -> dict[str, dict]:
    config = yaml.safe_load(DEPENDABOT_PATH.read_text(encoding="utf-8"))
    return {entry["package-ecosystem"]: entry for entry in config["updates"]}


def test_frontier_workflow_runs_every_monday_and_on_manual_dispatch() -> None:
    workflow = yaml.load(_workflow(), Loader=yaml.BaseLoader)
    assert workflow["on"] == {"schedule": [{"cron": "23 5 * * 1"}], "workflow_dispatch": ""}
    audit = workflow["jobs"]["audit"]
    assert "schedule-due" not in _workflow()
    assert not any(
        "if" in step for step in audit["steps"] if "python scripts/dependency_frontier.py audit" in step.get("run", "")
    )


def test_frontier_discovery_is_read_only_pinned_and_secret_free() -> None:
    workflow = _workflow()
    audit_job = workflow.split("  audit:", 1)[1].split("  track-frontier:", 1)[0]

    assert "permissions:\n  contents: read" in workflow
    assert 'python -m pip install "uv==0.13.5"' in audit_job
    assert "uv sync --locked" in audit_job
    assert "scripts/dependency_frontier.py audit" in audit_job
    assert "secrets." not in audit_job
    assert "continue-on-error" not in audit_job
    assert "validated-candidate" not in workflow


def test_frontier_workflow_publishes_reports_and_tracks_one_durable_issue() -> None:
    workflow = yaml.load(_workflow(), Loader=yaml.BaseLoader)
    audit, tracker = (workflow["jobs"][name] for name in ("audit", "track-frontier"))
    upload = next(step for step in audit["steps"] if step.get("uses", "").startswith("actions/upload-artifact@"))
    download = next(step for step in tracker["steps"] if step.get("uses", "").startswith("actions/download-artifact@"))

    assert "github.run_attempt" in upload["with"]["name"]
    assert "artifact-id" in audit["outputs"]["artifact_id"]
    assert download["with"]["artifact-ids"] == "${{ needs.audit.outputs.artifact_id }}"
    assert "needs.audit.result == 'success'" in tracker["if"]
    assert "github.event.repository.default_branch" in tracker["if"]
    assert tracker["permissions"]["issues"] == "write"
    assert "dependency-frontier.json" in _workflow()
    assert "dependency-frontier.md" in _workflow()
    assert "GITHUB_STEP_SUMMARY" in _workflow()


NODE_ISSUE_HARNESS = r"""
const fs = require("node:fs");
const { script, report, issues, branchSha } = JSON.parse(fs.readFileSync(0, "utf8"));
const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;
const context = {
  repo: { owner: "owner", repo: "repository" },
  ref: "refs/heads/main",
  sha: "a".repeat(40),
  payload: { repository: { default_branch: "main" } },
  runId: 42,
  serverUrl: "https://github.com",
};
const calls = [];
const github = {
  paginate: async (_, args) => {
    calls.push({ operation: "list", ...args });
    return issues;
  },
  rest: {
    repos: { getBranch: async (args) => {
      calls.push({ operation: "getBranch", ...args });
      return { data: { commit: { sha: branchSha } } };
    } },
    issues: {
      listForRepo() {},
      create: async (args) => {
        calls.push({ operation: "create", ...args });
        return { data: { number: 987, id: 123987 } };
      },
      update: async (args) => { calls.push({ operation: "update", ...args }); },
    },
  },
};
const core = { info() {}, notice() {}, warning() {} };
const load = (name) => name === "fs" ? { readFileSync: () => JSON.stringify(report) } : require(name);
new AsyncFunction("github", "context", "core", "require", script)(github, context, core, load)
  .then(() => console.log(JSON.stringify(calls)))
  .catch((error) => { console.error(error); process.exitCode = 1; });
"""


FRONTIER_ISSUE_TITLE = "[dependency-frontier] Actionable dependency frontier"
SHA = "a" * 40


def _run_tracking_script(report: dict, issues: list[dict], *, branch_sha: str = SHA) -> list[dict]:
    node = shutil.which("node")
    assert node is not None, "Node.js is required to execute the issue tracker."
    track_steps = yaml.safe_load(_workflow())["jobs"]["track-frontier"]["steps"]
    script = next(step["with"]["script"] for step in track_steps if "actions/github-script@" in step.get("uses", ""))
    outcome = subprocess.run(
        [node, "--eval", NODE_ISSUE_HARNESS],
        input=json.dumps({"script": script, "report": report, "issues": issues, "branchSha": branch_sha}),
        capture_output=True,
        encoding="utf-8",
        timeout=10,
        check=False,
    )
    assert outcome.returncode == 0, outcome.stderr
    calls = json.loads(outcome.stdout)
    assert all(call["headers"]["X-GitHub-Api-Version"] == "2026-03-10" for call in calls)
    return [call for call in calls if call["operation"] in {"create", "update"}]


@pytest.fixture
def report() -> dict:
    platform = "x86_64-manylinux_2_28"
    return {
        "schema_version": 2,
        "base_sha": SHA,
        "audited_at": "2026-11-30T17:03:13Z",
        "cutoff": "2026-11-23T17:03:13Z",
        "complete": True,
        "resolution_platforms": [platform],
        "dependencies": [
            {
                "name": "cachetools",
                "scope": "production",
                "constraint": "cachetools<8.0.0,>=5.3.0",
                "locked": ["7.1.7"],
                "policy": ["7.3.3"],
                "frontier": ["8.0.2"],
                "candidates": [
                    {
                        "version": "7.3.3",
                        "kind": "within-policy",
                        "status": "resolvable",
                        "change": "minor",
                        "platforms": {platform: "resolvable"},
                    },
                    {
                        "version": "8.0.2",
                        "kind": "manifest-change",
                        "status": "resolvable",
                        "change": "major",
                        "platforms": {platform: "resolvable"},
                    },
                    {
                        "version": "8.1.0",
                        "kind": "manifest-change",
                        "status": "blocked-by-compatibility",
                        "platforms": {platform: "blocked-by-compatibility"},
                    },
                ],
                "classification": "blocked-by-policy",
                "actionable": True,
            },
        ],
    }


def _issue(
    number: int, *, state: str = "open", body: str = "Previous audit findings", login: str = "github-actions[bot]"
) -> dict:
    return {
        "id": number + 10000,
        "number": number,
        "title": FRONTIER_ISSUE_TITLE,
        "state": state,
        "body": body,
        "user": {"login": login},
    }


def test_current_audit_replaces_stale_findings_and_explains_both_dates(report: dict) -> None:
    calls = _run_tracking_script(report, [_issue(653), _issue(652), _issue(651, login="maintainer")])
    update, duplicate = calls
    assert update["operation"] == "update"
    assert update["issue_number"] == 652
    assert "Audited on `2026-11-30T17:03:13Z`" in update["body"]
    assert "Release cutoff `2026-11-23T17:03:13Z`" in update["body"]
    assert "https://github.com/owner/repository/actions/runs/42" in update["body"]
    assert "`7.1.7`" in update["body"]
    assert "`7.3.3`" in update["body"].split("### Review manifest changes", 1)[0]
    assert "`8.0.2`" in update["body"].split("### Review manifest changes", 1)[1]
    assert "`8.0.2` | major |" in update["body"]
    assert "8.1.0" not in update["body"]
    assert "[Open Dependabot PRs](https://github.com/owner/repository/pulls?q=" in update["body"]
    assert "README.md#find-a-pull-request-for-an-audit-candidate" in update["body"]
    assert duplicate["issue_number"] == 653
    assert duplicate["state_reason"] == "duplicate"
    assert duplicate["duplicate_issue_id"] == 10652
    assert not _run_tracking_script(report, [_issue(652, body=update["body"])])


def test_clean_audit_updates_and_closes_the_old_episode(report: dict) -> None:
    report["dependencies"][0].update(candidates=[], actionable=False)
    calls = _run_tracking_script(report, [_issue(652)])
    assert len(calls) == 1
    assert calls[0]["issue_number"] == 652
    assert calls[0]["state"] == "closed"
    assert calls[0]["state_reason"] == "completed"
    assert "No resolvable dependency candidates" in calls[0]["body"]
    assert "Audited on `2026-11-30T17:03:13Z`" in calls[0]["body"]
    assert not _run_tracking_script(report, [_issue(652, state="closed", body=calls[0]["body"])])


def test_findings_after_closed_episode_create_a_new_issue(report: dict) -> None:
    closed_body = "<!-- dependency-frontier-audit: 2026-11-23T17:03:13Z -->"
    calls = _run_tracking_script(report, [_issue(652, state="closed", body=closed_body)])
    assert len(calls) == 1
    assert calls[0]["operation"] == "create"
    assert calls[0]["title"] == FRONTIER_ISSUE_TITLE


@pytest.mark.parametrize("reason", ["incomplete", "old-commit", "old-audit"])
def test_incomplete_or_superseded_reports_cannot_change_issues(report: dict, reason: str) -> None:
    branch_sha = "b" * 40 if reason == "old-commit" else SHA
    body = "<!-- dependency-frontier-audit: 2026-12-07T17:03:13Z -->" if reason == "old-audit" else "Old issue body"
    if reason == "incomplete":
        report["complete"] = False
        report["dependencies"][0].update(candidates=[], actionable=False)
    assert not _run_tracking_script(report, [_issue(652, body=body)], branch_sha=branch_sha)


def test_dependabot_checks_uv_every_monday_with_cooldown_and_no_automerge() -> None:
    updates = _dependabot()["uv"]

    assert updates["directory"] == "/"
    assert updates["schedule"] == {"interval": "weekly", "day": "monday", "time": "08:00", "timezone": "UTC"}
    assert updates["cooldown"]["default-days"] == 7
    assert updates["versioning-strategy"] == "increase-if-necessary"
    assert "automerge" not in DEPENDABOT_PATH.read_text(encoding="utf-8").lower()


def test_dependabot_tracks_the_pinned_production_base_separately() -> None:
    updates = _dependabot()["docker"]

    assert updates["directory"] == "/"
    assert updates["schedule"] == {"interval": "cron", "cronjob": "0 8 * * mon%2", "timezone": "UTC"}
    assert updates["cooldown"]["default-days"] == 7


def test_dependabot_keeps_docker_python_updates_within_the_current_minor_line() -> None:
    updates = _dependabot()["docker"]
    [rule] = [rule for rule in updates["ignore"] if rule["dependency-name"] == "python"]
    assert rule.keys() == {"dependency-name", "update-types"}
    assert set(rule["update-types"]) == {"version-update:semver-major", "version-update:semver-minor"}


def test_dependabot_isolates_provider_sdks_and_pre_one_packages() -> None:
    group = _dependabot()["uv"]["groups"]["safe-minor-and-patch"]

    assert group["applies-to"] == "version-updates"
    assert set(group["update-types"]) == {"minor", "patch"}
    assert {"asyncpg", "google-genai", "httpx", "httpx2", "hypercorn", "openai", "quart", "ruff", "uvloop"} <= set(
        group["exclude-patterns"]
    )


def test_dependabot_skips_only_exact_tenacity_versions_rejected_by_google_sdk() -> None:
    for rule in _dependabot()["uv"].get("ignore", []):
        if canonicalize_name(rule["dependency-name"]) != "tenacity":
            continue
        assert rule.keys() == {"dependency-name", "versions"} and rule["versions"]
        sdk_requirements = [
            requirement.specifier
            for requirement in map(Requirement, requires("google-genai") or ())
            if canonicalize_name(requirement.name) == "tenacity"
            and (requirement.marker is None or requirement.marker.evaluate())
        ]
        for ignored in rule["versions"]:
            version = Version(ignored)
            assert any(version not in specifier for specifier in sdk_requirements), (
                f"The installed google-genai allows tenacity {version}. Remove that Dependabot exception."
            )
