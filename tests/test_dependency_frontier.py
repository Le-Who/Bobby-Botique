"""Tests for the read-only dependency frontier model and CLI helpers."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path

import pytest
from packaging.version import Version

from scripts import dependency_frontier
from scripts.dependency_frontier import (
    ChangeKind,
    DependencyEntry,
    FrontierPolicy,
    LiveOutcome,
    SolverConflict,
    TerminalStatus,
    audit_project,
    build_compile_command,
    classify_change,
    compile_candidate,
    determine_terminal_status,
    extract_locked_versions,
    load_project,
    normalize_compiled_requirements,
    render_requirements_input,
    unconstrain_requirement,
)

ROOT = Path(__file__).resolve().parents[1]


def test_load_project_reads_explicit_policy_and_dependency_scopes() -> None:
    policy, dependencies = load_project(ROOT / "pyproject.toml")

    assert policy == FrontierPolicy(
        python_version="3.14",
        production_platform="x86_64-manylinux_2_28",
        resolution_platforms=("x86_64-manylinux_2_28", "x86_64-pc-windows-msvc"),
        cooldown_days=7,
        allowed_source_builds=(),
        license_denylist=(),
        constraints=("pyasn1>=0.6.5",),
    )
    assert {item.scope for item in dependencies} == {"production", "development"}
    assert any(item.name == "python-telegram-bot" and item.scope == "production" for item in dependencies)
    assert any(item.name == "pytest" and item.scope == "development" for item in dependencies)


def test_load_project_requires_production_platform_to_be_resolved(tmp_path: Path) -> None:
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        """
        [project]
        dependencies = ["demo>=1"]

        [dependency-groups]
        dev = []

        [tool.dependency-frontier]
        python-version = "3.14"
        production-platform = "x86_64-manylinux_2_28"
        resolution-platforms = ["x86_64-pc-windows-msvc"]
        cooldown-days = 7
        allowed-source-builds = []
        license-denylist = []
        """,
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="production platform must be included"):
        load_project(pyproject)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("httpx>=0.25,<1", "httpx"),
        ("python-telegram-bot[job-queue]>=20.7,<23", "python-telegram-bot[job-queue]"),
        ("uvloop>=0.19,<1; sys_platform != 'win32'", 'uvloop; sys_platform != "win32"'),
        ("Pillow==12.0.0", "Pillow"),
    ],
)
def test_unconstrain_requirement_preserves_name_extras_and_marker(raw: str, expected: str) -> None:
    assert unconstrain_requirement(raw) == expected


def test_unconstrain_requirement_rejects_direct_urls() -> None:
    with pytest.raises(ValueError, match="direct URL"):
        unconstrain_requirement("demo @ https://example.invalid/demo.whl")


def test_render_requirements_input_is_stable_and_can_unconstrain() -> None:
    dependencies = (
        DependencyEntry.from_raw("production", "B>=2,<3"),
        DependencyEntry.from_raw("development", "a[fast]==1.2; python_version >= '3.14'"),
    )

    assert render_requirements_input(dependencies, unconstrained=False) == (
        'a[fast]==1.2; python_version >= "3.14"\nB<3,>=2\n'
    )
    assert render_requirements_input(dependencies, unconstrained=True) == ('a[fast]; python_version >= "3.14"\nB\n')


@pytest.mark.parametrize(
    ("current", "candidate", "expected"),
    [
        ("1.2.3", "1.2.4", ChangeKind.PATCH),
        ("1.2.3", "1.3.0", ChangeKind.MINOR),
        ("1.2.3", "2.0.0", ChangeKind.MAJOR),
        ("0.3.4", "0.4.0", ChangeKind.MAJOR_RISK),
        ("0.3.4", "0.3.5", ChangeKind.PATCH),
        ("1.0.0", "1.0.0", ChangeKind.NONE),
        ("2.0.0", "1.9.0", ChangeKind.DOWNGRADE),
    ],
)
def test_classify_change_is_conservative_for_pre_one_versions(
    current: str, candidate: str, expected: ChangeKind
) -> None:
    assert classify_change(current, candidate) is expected


def test_normalize_compiled_requirements_ignores_headers_comments_and_order() -> None:
    first = """
    # generated
    b==2.0 ; python_version >= '3.14'
        # via a
    a==1.0
    """
    second = """
    a==1.0
    b==2.0; python_version >= \"3.14\"
    """

    assert normalize_compiled_requirements(first) == normalize_compiled_requirements(second)
    assert normalize_compiled_requirements(first) == (
        "a==1.0",
        'b==2.0; python_version >= "3.14"',
    )


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        ({"baseline_ok": False}, TerminalStatus.BLOCKED_BASELINE),
        ({"resolution_ok": False}, TerminalStatus.REJECTED_RESOLUTION),
        ({"tests_ok": False}, TerminalStatus.REJECTED_TESTS),
        ({"security_ok": False}, TerminalStatus.REJECTED_SECURITY),
        ({"live": LiveOutcome.CANDIDATE_FAILED}, TerminalStatus.REJECTED_LIVE),
        ({"live": LiveOutcome.CONFIGURATION_BLOCKED}, TerminalStatus.BLOCKED_CANARY_CONFIGURATION),
        ({"live": LiveOutcome.EXTERNAL_INCONCLUSIVE}, TerminalStatus.INCONCLUSIVE_EXTERNAL),
        ({"live": LiveOutcome.PASSED}, TerminalStatus.VALIDATED_CANDIDATE),
    ],
)
def test_terminal_status_never_treats_missing_or_failed_gate_as_success(
    kwargs: dict[str, object], expected: TerminalStatus
) -> None:
    defaults: dict[str, object] = {
        "has_update": True,
        "baseline_ok": True,
        "resolution_ok": True,
        "tests_ok": True,
        "security_ok": True,
        "live": LiveOutcome.NOT_RUN,
        "cancelled": False,
    }
    defaults.update(kwargs)

    assert determine_terminal_status(**defaults) is expected


def test_terminal_status_requires_live_gate_and_handles_no_update_or_cancellation() -> None:
    passing = {
        "baseline_ok": True,
        "resolution_ok": True,
        "tests_ok": True,
        "security_ok": True,
        "live": LiveOutcome.PASSED,
    }

    assert determine_terminal_status(has_update=False, cancelled=False, **passing) is TerminalStatus.NO_UPDATE
    assert determine_terminal_status(has_update=True, cancelled=True, **passing) is TerminalStatus.CANCELLED
    assert (
        determine_terminal_status(has_update=True, cancelled=False, **{**passing, "live": LiveOutcome.NOT_RUN})
        is TerminalStatus.INCONCLUSIVE_EXTERNAL
    )


def test_compile_command_freezes_resolver_inputs_and_disallows_source_builds(tmp_path: Path) -> None:
    policy = FrontierPolicy(
        python_version="3.14",
        production_platform="x86_64-manylinux_2_28",
        resolution_platforms=("x86_64-manylinux_2_28",),
        cooldown_days=7,
        allowed_source_builds=(),
        license_denylist=(),
    )
    source = tmp_path / "frontier.in"
    output = tmp_path / "frontier.lock.txt"

    command = build_compile_command(
        policy,
        source,
        output,
        platform="x86_64-manylinux_2_28",
        cutoff="2026-08-22T10:30:00Z",
    )

    assert command == [
        "uv",
        "pip",
        "compile",
        str(source),
        "--upgrade",
        "--resolution",
        "highest",
        "--prerelease",
        "disallow",
        "--default-index",
        "https://pypi.org/simple",
        "--exclude-newer",
        "2026-08-22T10:30:00Z",
        "--python-version",
        "3.14",
        "--python-platform",
        "x86_64-manylinux_2_28",
        "--generate-hashes",
        "--no-header",
        "--no-annotate",
        "--only-binary",
        ":all:",
        "--output-file",
        str(output),
    ]


def test_compile_candidate_runs_twice_and_rejects_non_deterministic_resolution(tmp_path: Path) -> None:
    policy = FrontierPolicy("3.14", "linux", ("linux",), 7, (), ())
    source = tmp_path / "frontier.in"
    source.write_text("demo\n", encoding="utf-8")
    outputs = ["demo==2.0\n", "demo==2.1\n"]
    commands: list[list[str]] = []

    def runner(command: list[str], cwd: Path) -> None:
        commands.append(command)
        output = Path(command[command.index("--output-file") + 1])
        output.write_text(outputs.pop(0), encoding="utf-8")

    with pytest.raises(RuntimeError, match="non-deterministic"):
        compile_candidate(
            "frontier",
            source,
            tmp_path,
            policy,
            "2026-08-22T10:30:00Z",
            platform="linux",
            runner=runner,
        )

    assert len(commands) == 2


def test_compile_candidate_keeps_the_first_reproducible_lock(tmp_path: Path) -> None:
    policy = FrontierPolicy("3.14", "linux", ("linux",), 7, (), ())
    source = tmp_path / "policy.in"
    source.write_text("demo<2\n", encoding="utf-8")

    def runner(command: list[str], cwd: Path) -> None:
        output = Path(command[command.index("--output-file") + 1])
        output.write_text("demo==1.9\n", encoding="utf-8")

    result = compile_candidate(
        "policy",
        source,
        tmp_path,
        policy,
        "2026-08-22T10:30:00Z",
        platform="linux",
        runner=runner,
    )

    assert result.name == "policy.lock.txt"
    assert result.read_text(encoding="utf-8") == "demo==1.9\n"
    assert not (tmp_path / "policy.repeat.lock.txt").exists()


def test_extract_locked_versions_handles_markers_and_multiple_versions() -> None:
    content = """
    demo==1.9 ; python_version < '3.14'
    demo==2.1 ; python_version >= '3.14'
    transitive==4.0
    """

    assert extract_locked_versions(content, {"demo"}) == {"demo": ("1.9", "2.1")}


def test_release_index_evidence_uses_oldest_nonyanked_file_and_ignores_prereleases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    files = [
        ("demo-2.0-py3-none-any.whl", False, "2026-08-02T09:15:00Z"),
        ("demo-2.0.tar.gz", False, "2026-08-01T09:15:00Z"),
        ("demo-2.0-cp314-cp314-win_amd64.whl", "broken", "2026-07-30T09:15:00Z"),
        ("demo-2.1.tar.gz", "broken", "2026-08-03T09:15:00Z"),
        ("demo-2.2rc1.tar.gz", False, "2026-08-03T09:15:00Z"),
    ]
    payload = {"files": [{"filename": name, "yanked": yanked, "upload-time": date} for name, yanked, date in files]}
    monkeypatch.setattr(dependency_frontier, "urlopen", lambda request, timeout: BytesIO(json.dumps(payload).encode()))

    assert dependency_frontier.read_release_uploads("demo") == {Version("2.0"): datetime(2026, 8, 1, 9, 15, tzinfo=UTC)}


@pytest.mark.parametrize(
    ("failure", "manifest_status", "complete"),
    [
        (None, "resolvable", True),
        ("graph", "blocked-by-resolution", True),
        ("wheel", "blocked-by-compatibility", True),
        ("network", "inconclusive", False),
        ("release-index", "resolvable", False),
        ("latest-policy-wheel", "resolvable", True),
    ],
)
def test_audit_project_reports_independent_candidates_and_keeps_inputs_read_only(
    tmp_path: Path, failure: str | None, manifest_status: str, complete: bool
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    pyproject = project / "pyproject.toml"
    pyproject.write_text(
        """
        [project]
        name = "demo-app"
        version = "0.0.0"
        requires-python = ">=3.14,<3.15"
        dependencies = ["demo[fast]>=1,<2", "linux-demo>=1; sys_platform != 'win32'"]

        [dependency-groups]
        dev = ["pytest>=9,<10"]

        [tool.uv]
        package = false
        required-version = "==0.12.6"
        constraint-dependencies = ["peer>=1"]

        [tool.dependency-frontier]
        python-version = "3.14"
        production-platform = "x86_64-manylinux_2_28"
        resolution-platforms = ["x86_64-manylinux_2_28", "x86_64-pc-windows-msvc"]
        cooldown-days = 7
        allowed-source-builds = []
        license-denylist = []
        """,
        encoding="utf-8",
    )
    (project / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    original_pyproject = pyproject.read_bytes()
    original_lock = (project / "uv.lock").read_bytes()
    output_dir = tmp_path / "artifacts"
    compile_counts = {"policy": 0, "frontier": 0}
    resolved_platforms: set[str] = set()
    linux, windows = "x86_64-manylinux_2_28", "x86_64-pc-windows-msvc"

    def runner(command: list[str], cwd: Path) -> None:
        output = Path(command[command.index("--output-file") + 1])
        if command[1:3] == ["export", "--locked"]:
            output.write_text(
                "demo==1.5; sys_platform != 'win32'\ndemo==1.6; sys_platform == 'win32'\n"
                "linux-demo==2.1; sys_platform != 'win32'\npytest==9.0\n",
                encoding="utf-8",
            )
            return
        source = Path(command[3])
        platform = command[command.index("--python-platform") + 1]
        if "--no-deps" in command:
            assert "--constraints" not in command
            if failure in {"wheel", "latest-policy-wheel"}:
                raise SolverConflict("no wheel for target")
            assert source.read_text(encoding="utf-8") == "demo[fast]==2.1\n"
            output.write_text("demo==2.1\n", encoding="utf-8")
            return
        assert Path(command[command.index("--constraints") + 1]).read_text(encoding="utf-8") == "peer>=1\n"
        if source.stem in compile_counts:
            compile_counts[source.stem] += 1
            resolved_platforms.add(platform)
            linux_demo = "linux-demo==2.0\n" if platform == linux else ""
            output.write_text(f"demo==1.9\n{linux_demo}pytest==9.1\n", encoding="utf-8")
            return
        source_content = source.read_text(encoding="utf-8")
        if source_content.startswith("demo[fast]==1.9.1\n"):
            raise SolverConflict("exact in-policy candidate has no wheel")
        assert source_content.startswith("demo[fast]==2.1\nlinux-demo")
        if platform == windows:
            if failure in {"graph", "wheel"}:
                raise SolverConflict("exact candidate has no solution")
            if failure == "network":
                raise RuntimeError("dependency resolver timed out")
        output.write_text("demo==2.1\npytest==9.1\n", encoding="utf-8")

    def releases(name: str) -> dict[Version, datetime]:
        if failure == "release-index" and name == "pytest":
            raise OSError("release index unavailable")
        versions = {"demo": ("1.9", "2.1"), "linux-demo": ("2.0",), "pytest": ("9.1",)}
        results = {Version(version): datetime(2026, 8, 21, tzinfo=UTC) for version in versions[name]}
        if name in {"demo", "linux-demo"}:
            results[Version("2.2" if name == "demo" else "2.1")] = datetime(2026, 8, 24, tzinfo=UTC)
        if name == "demo" and failure == "latest-policy-wheel":
            results[Version("1.9.1")] = datetime(2026, 8, 21, tzinfo=UTC)
        return results

    report = audit_project(
        pyproject_path=pyproject,
        output_dir=output_dir,
        cutoff="2026-08-22T10:30:00Z",
        base_sha="abc123",
        uv_version="0.12.6",
        runner=runner,
        release_lookup=releases,
        audited_at=datetime(2026, 8, 29, tzinfo=UTC),
    )

    assert report == output_dir / "dependency-frontier.json"
    data = json.loads(report.read_text(encoding="utf-8"))
    assert data["complete"] is complete
    assert data["audited_at"] == "2026-08-29T00:00:00Z"
    rows = {row["name"]: row for row in data["dependencies"]}
    assert rows.keys() == {"demo", "linux-demo", "pytest"}
    assert rows["demo"]["platforms"][linux]["locked"] == ["1.5"]
    assert rows["demo"]["platforms"][windows]["locked"] == ["1.6"]
    assert rows["demo"]["latest_release"] == "2.2"
    assert rows["demo"]["latest_eligible"] == "2.1"
    assert rows["demo"]["classification"] == "update-within-policy"
    if failure == "latest-policy-wheel":
        unavailable, *candidates = rows["demo"]["candidates"]
        assert unavailable["version"] == "1.9.1"
        assert unavailable["status"] == "blocked-by-compatibility"
    else:
        candidates = rows["demo"]["candidates"]
    assert [(item["version"], item["kind"], item["status"]) for item in candidates] == [
        ("1.9", "within-policy", "resolvable"),
        ("2.1", "manifest-change", manifest_status),
    ]
    assert candidates[1]["platforms"] == {linux: "resolvable", windows: manifest_status}
    assert rows["linux-demo"]["platforms"][windows]["applicable"] is False
    assert rows["linux-demo"]["policy_change"] == "downgrade"
    assert rows["linux-demo"]["classification"] == "cooldown-hold"
    assert rows["linux-demo"]["actionable"] is False
    if failure == "release-index":
        assert rows["pytest"]["classification"] == "inconclusive"
    markdown = (output_dir / "dependency-frontier.md").read_text(encoding="utf-8")
    assert f"2.1 (manifest-change, {manifest_status})" in markdown
    if failure == "release-index":
        assert "PyPI release metadata could not be read" in markdown
    if failure == "network":
        assert "could not be verified on" in markdown
    assert compile_counts == {"policy": 4, "frontier": 4}
    assert resolved_platforms == {linux, windows}
    assert (output_dir / "policy.in").read_text(encoding="utf-8") == (
        'demo[fast]<2,>=1\nlinux-demo>=1; sys_platform != "win32"\npytest<10,>=9\n'
    )
    assert (output_dir / "frontier.in").read_text(encoding="utf-8") == (
        'demo[fast]\nlinux-demo; sys_platform != "win32"\npytest\n'
    )
    assert pyproject.read_bytes() == original_pyproject
    assert (project / "uv.lock").read_bytes() == original_lock


def test_audit_retains_common_upgrade_when_platform_locks_differ() -> None:
    targets = {
        "linux": {"applicable": True, "locked": ["1.5"], "policy": ["1.6"], "frontier": ["1.7"]},
        "windows": {"applicable": True, "locked": ["1.6"], "policy": ["1.6"], "frontier": ["1.7"]},
    }
    day = datetime(2026, 8, 1, tzinfo=UTC)

    def probe(version: Version) -> dict[str, dependency_frontier.CandidateStatus]:
        status = (
            dependency_frontier.CandidateStatus.COMPATIBILITY
            if version == Version("1.8")
            else dependency_frontier.CandidateStatus.RESOLVABLE
        )
        return dict.fromkeys(targets, status)

    row = dependency_frontier._discover_dependency(
        DependencyEntry.from_raw("production", "demo<1.7"),
        targets,
        dict.fromkeys(map(Version, ("1.6", "1.7", "1.8")), day),
        datetime(2026, 8, 20, tzinfo=UTC),
        datetime(2026, 8, 13, tzinfo=UTC),
        probe,
    )
    assert row["actionable"] is True
    assert [(item["version"], item["kind"], item["status"]) for item in row["candidates"]] == [
        ("1.6", "within-policy", "resolvable"),
        ("1.8", "manifest-change", "blocked-by-compatibility"),
        ("1.7", "manifest-change", "resolvable"),
    ]


@pytest.mark.parametrize(("complete", "exit_code"), [(True, 0), (False, 1)])
def test_audit_cli_reports_incomplete_evidence_as_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], complete: bool, exit_code: int
) -> None:
    report = tmp_path / "dependency-frontier.json"
    report.write_text(json.dumps({"complete": complete}), encoding="utf-8")
    monkeypatch.setattr(dependency_frontier, "audit_project", lambda **kwargs: report)

    assert (
        dependency_frontier.main(
            ["audit", "--project", str(ROOT / "pyproject.toml"), "--base-sha", "abc123", "--uv-version", "0.13.5"]
        )
        == exit_code
    )
    stdout, stderr = capsys.readouterr()
    assert str(report) in stdout
    if not complete:
        assert str(report.with_suffix(".md")) in stderr


@pytest.mark.parametrize("uv_version", ["0.11.0", "0.12.6", "0.12.18"])
def test_audit_project_rejects_a_mismatched_uv_version_before_resolution(tmp_path: Path, uv_version: str) -> None:
    pyproject = ROOT / "pyproject.toml"
    commands: list[list[str]] = []

    with pytest.raises(RuntimeError, match=r"requires uv (?:==|>=)0\.13\.5"):
        audit_project(
            pyproject_path=pyproject,
            output_dir=tmp_path,
            cutoff="2026-08-22T10:30:00Z",
            base_sha="abc123",
            uv_version=uv_version,
            runner=lambda command, cwd: commands.append(command),
        )

    assert commands == []
