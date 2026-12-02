"""Read-only dependency frontier discovery and reporting utilities."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tomllib
from collections import defaultdict
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Literal, TypedDict, cast
from urllib.request import Request, urlopen

from packaging.requirements import InvalidRequirement, Requirement
from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name, parse_sdist_filename, parse_wheel_filename
from packaging.version import Version

PYPI_INDEX = "https://pypi.org/simple"


class ChangeKind(StrEnum):
    NONE = "none"
    PATCH = "patch"
    MINOR = "minor"
    MAJOR = "major"
    MAJOR_RISK = "major-risk"
    DOWNGRADE = "downgrade"


class LiveOutcome(StrEnum):
    NOT_RUN = "not-run"
    PASSED = "passed"
    CANDIDATE_FAILED = "candidate-failed"
    CONFIGURATION_BLOCKED = "configuration-blocked"
    EXTERNAL_INCONCLUSIVE = "external-inconclusive"


class TerminalStatus(StrEnum):
    NO_UPDATE = "no-update"
    VALIDATED_CANDIDATE = "validated-candidate"
    REJECTED_RESOLUTION = "rejected-resolution"
    REJECTED_TESTS = "rejected-tests"
    REJECTED_SECURITY = "rejected-security"
    REJECTED_LIVE = "rejected-live"
    BLOCKED_BASELINE = "blocked-baseline"
    BLOCKED_CANARY_CONFIGURATION = "blocked-canary-configuration"
    INCONCLUSIVE_EXTERNAL = "inconclusive-external"
    CANCELLED = "cancelled"


class ResolutionStatus(StrEnum):
    RESOLVED = "resolved"
    UNSATISFIABLE = "unsatisfiable"
    INCONCLUSIVE = "inconclusive"


class CandidateStatus(StrEnum):
    RESOLVABLE = "resolvable"
    COMPATIBILITY = "blocked-by-compatibility"
    RESOLUTION = "blocked-by-resolution"
    INCONCLUSIVE = "inconclusive"


@dataclass(frozen=True)
class FrontierPolicy:
    python_version: str
    production_platform: str
    resolution_platforms: tuple[str, ...]
    cooldown_days: int
    allowed_source_builds: tuple[str, ...]
    license_denylist: tuple[str, ...]
    constraints: tuple[str, ...] = ()


@dataclass(frozen=True)
class DependencyEntry:
    scope: Literal["production", "development"]
    raw: str
    name: str

    @classmethod
    def from_raw(cls, scope: str, raw: str) -> DependencyEntry:
        if scope not in {"production", "development"}:
            raise ValueError(f"unsupported dependency scope: {scope}")
        try:
            requirement = Requirement(raw)
        except InvalidRequirement as exc:
            raise ValueError(f"invalid dependency requirement: {raw}") from exc
        return cls(
            scope=cast(Literal["production", "development"], scope),
            raw=str(requirement),
            name=canonicalize_name(requirement.name),
        )


class PlatformEvidence(TypedDict):
    applicable: bool
    locked: list[str]
    policy: list[str]
    frontier: list[str]


class AuditCandidate(TypedDict):
    version: str
    kind: Literal["within-policy", "manifest-change"]
    change: ChangeKind
    status: CandidateStatus
    platforms: dict[str, CandidateStatus]


class AuditRow(TypedDict):
    name: str
    scope: Literal["production", "development"]
    constraint: str
    locked: list[str]
    policy: list[str]
    frontier: list[str]
    policy_change: str
    frontier_change: str
    classification: str
    actionable: bool
    complete: bool
    release_index_checked: bool
    latest_release: str | None
    latest_eligible: str | None
    latest_within_policy: str | None
    candidates: list[AuditCandidate]
    platforms: dict[str, PlatformEvidence]


def load_project(path: Path) -> tuple[FrontierPolicy, tuple[DependencyEntry, ...]]:
    metadata = tomllib.loads(path.read_text(encoding="utf-8"))
    try:
        frontier = metadata["tool"]["dependency-frontier"]
        production = metadata["project"]["dependencies"]
        development = metadata["dependency-groups"]["dev"]
        policy = FrontierPolicy(
            python_version=str(frontier["python-version"]),
            production_platform=str(frontier["production-platform"]),
            resolution_platforms=tuple(str(item) for item in frontier["resolution-platforms"]),
            cooldown_days=int(frontier["cooldown-days"]),
            allowed_source_builds=tuple(canonicalize_name(item) for item in frontier["allowed-source-builds"]),
            license_denylist=tuple(str(item) for item in frontier["license-denylist"]),
            constraints=tuple(metadata["tool"].get("uv", {}).get("constraint-dependencies", ())),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("incomplete dependency frontier policy") from exc

    if not policy.python_version or not policy.production_platform or not policy.resolution_platforms:
        raise ValueError("dependency frontier platform policy must not be empty")
    if policy.production_platform not in policy.resolution_platforms:
        raise ValueError("production platform must be included in dependency frontier resolution platforms")
    if len(policy.resolution_platforms) != len(set(policy.resolution_platforms)):
        raise ValueError("dependency frontier resolution platforms must be unique")
    if policy.cooldown_days < 0:
        raise ValueError("dependency frontier cooldown must not be negative")

    dependencies = tuple(
        [DependencyEntry.from_raw("production", raw) for raw in production]
        + [DependencyEntry.from_raw("development", raw) for raw in development]
    )
    names = [item.name for item in dependencies]
    duplicates = sorted({name for name in names if names.count(name) > 1})
    if duplicates:
        raise ValueError(f"duplicate direct dependencies: {', '.join(duplicates)}")
    return policy, dependencies


def unconstrain_requirement(raw: str) -> str:
    requirement = Requirement(raw)
    if requirement.url is not None:
        raise ValueError(f"cannot unconstrain direct URL dependency: {requirement.name}")
    extras = f"[{','.join(sorted(requirement.extras))}]" if requirement.extras else ""
    marker = f"; {requirement.marker}" if requirement.marker is not None else ""
    return f"{requirement.name}{extras}{marker}"


def render_requirements_input(
    dependencies: tuple[DependencyEntry, ...] | list[DependencyEntry], *, unconstrained: bool
) -> str:
    rendered = [unconstrain_requirement(item.raw) if unconstrained else item.raw for item in dependencies]
    return "".join(f"{item}\n" for item in sorted(rendered, key=lambda item: canonicalize_name(Requirement(item).name)))


def classify_change(current: str, candidate: str) -> ChangeKind:
    old = Version(current)
    new = Version(candidate)
    if new == old:
        return ChangeKind.NONE
    if new < old:
        return ChangeKind.DOWNGRADE

    old_release = old.release + (0,) * (3 - len(old.release))
    new_release = new.release + (0,) * (3 - len(new.release))
    if new_release[0] != old_release[0]:
        return ChangeKind.MAJOR
    if new_release[1] != old_release[1]:
        return ChangeKind.MAJOR_RISK if old_release[0] == 0 else ChangeKind.MINOR
    return ChangeKind.PATCH


def normalize_compiled_requirements(content: str) -> tuple[str, ...]:
    requirements: list[str] = []
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith(("#", "--hash=")):
            continue
        line = line.removesuffix("\\").strip()
        if not line:
            continue
        requirements.append(str(Requirement(line)))
    return tuple(sorted(requirements, key=lambda item: (canonicalize_name(Requirement(item).name), item)))


def determine_terminal_status(
    *,
    has_update: bool,
    baseline_ok: bool,
    resolution_ok: bool,
    tests_ok: bool,
    security_ok: bool,
    live: LiveOutcome,
    cancelled: bool,
) -> TerminalStatus:
    if cancelled:
        return TerminalStatus.CANCELLED
    if not baseline_ok:
        return TerminalStatus.BLOCKED_BASELINE
    if not has_update:
        return TerminalStatus.NO_UPDATE
    if not resolution_ok:
        return TerminalStatus.REJECTED_RESOLUTION
    if not tests_ok:
        return TerminalStatus.REJECTED_TESTS
    if not security_ok:
        return TerminalStatus.REJECTED_SECURITY
    live_statuses = {
        LiveOutcome.PASSED: TerminalStatus.VALIDATED_CANDIDATE,
        LiveOutcome.CANDIDATE_FAILED: TerminalStatus.REJECTED_LIVE,
        LiveOutcome.CONFIGURATION_BLOCKED: TerminalStatus.BLOCKED_CANARY_CONFIGURATION,
        LiveOutcome.EXTERNAL_INCONCLUSIVE: TerminalStatus.INCONCLUSIVE_EXTERNAL,
        LiveOutcome.NOT_RUN: TerminalStatus.INCONCLUSIVE_EXTERNAL,
    }
    return live_statuses[live]


CommandRunner = Callable[[list[str], Path], None]
ReleaseLookup = Callable[[str], dict[Version, datetime]]


class SolverConflict(RuntimeError):
    pass


def build_compile_command(
    policy: FrontierPolicy,
    source: Path,
    output: Path,
    *,
    platform: str,
    cutoff: str,
    constraints: Path | None = None,
    no_deps: bool = False,
) -> list[str]:
    if policy.allowed_source_builds:
        raise ValueError("selective source-build allowlists are not supported by this uv invocation")
    if platform not in policy.resolution_platforms:
        raise ValueError(f"platform is not covered by dependency frontier policy: {platform}")
    return [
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
        PYPI_INDEX,
        "--exclude-newer",
        cutoff,
        "--python-version",
        policy.python_version,
        "--python-platform",
        platform,
        "--generate-hashes",
        "--no-header",
        "--no-annotate",
        "--only-binary",
        ":all:",
        "--output-file",
        str(output),
        *(["--constraints", str(constraints)] if constraints is not None else []),
        *(["--no-deps"] if no_deps else []),
    ]


def _subprocess_runner(command: list[str], cwd: Path) -> None:
    try:
        completed = subprocess.run(
            command, cwd=cwd, check=False, text=True, capture_output=True, encoding="utf-8", timeout=30
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("dependency resolver timed out") from exc
    if completed.returncode != 0:
        detail = completed.stderr.strip() or completed.stdout.strip() or "unknown resolver failure"
        if completed.returncode == 1 and "No solution found when resolving dependencies" in detail:
            raise SolverConflict(detail)
        raise RuntimeError(f"dependency resolver failed: {detail}")


def compile_candidate(
    name: str,
    source: Path,
    output_dir: Path,
    policy: FrontierPolicy,
    cutoff: str,
    *,
    platform: str,
    constraints: Path | None = None,
    runner: CommandRunner = _subprocess_runner,
) -> Path:
    output_dir.mkdir(parents=True, exist_ok=True)
    first = output_dir / f"{name}.lock.txt"
    repeat = output_dir / f"{name}.repeat.lock.txt"
    for output in (first, repeat):
        output.unlink(missing_ok=True)
        runner(
            build_compile_command(policy, source, output, platform=platform, cutoff=cutoff, constraints=constraints),
            source.parent,
        )
    first_normalized = normalize_compiled_requirements(first.read_text(encoding="utf-8"))
    repeat_normalized = normalize_compiled_requirements(repeat.read_text(encoding="utf-8"))
    repeat.unlink(missing_ok=True)
    if first_normalized != repeat_normalized:
        raise RuntimeError(f"non-deterministic dependency resolution for {name}")
    return first


def extract_locked_versions(
    content: str, direct_names: set[str], environment: Mapping[str, str] | None = None
) -> dict[str, tuple[str, ...]]:
    versions: defaultdict[str, set[str]] = defaultdict(set)
    for item in normalize_compiled_requirements(content):
        requirement = Requirement(item)
        name = canonicalize_name(requirement.name)
        if name not in direct_names:
            continue
        if environment is not None and requirement.marker and not requirement.marker.evaluate(environment):
            continue
        for specifier in requirement.specifier:
            if specifier.operator == "==" and "*" not in specifier.version:
                versions[name].add(specifier.version)
    return {name: tuple(sorted(found, key=Version)) for name, found in sorted(versions.items())}


def _package_count(content: str) -> int:
    return len({canonicalize_name(Requirement(item).name) for item in normalize_compiled_requirements(content)})


def _highest_change(current: tuple[str, ...], candidate: tuple[str, ...]) -> ChangeKind:
    if not current or not candidate:
        return ChangeKind.NONE
    return classify_change(max(current, key=Version), max(candidate, key=Version))


def read_release_uploads(name: str) -> dict[Version, datetime]:
    request = Request(f"{PYPI_INDEX}/{name}/", headers={"Accept": "application/vnd.pypi.simple.v1+json"})
    with urlopen(request, timeout=12) as response:
        files = json.load(response)["files"]

    versions: dict[Version, datetime] = {}
    for file in files:
        if file["yanked"] is not False:
            continue
        filename = file["filename"]
        try:
            parser = parse_wheel_filename if filename.endswith(".whl") else parse_sdist_filename
            file_name, version, *_ = parser(filename)
        except ValueError:
            continue
        if file_name != name or version.is_prerelease:
            continue
        uploaded = datetime.fromisoformat(file["upload-time"])
        if uploaded.tzinfo is None:
            raise ValueError(f"undated PyPI distribution: {filename}")
        versions[version] = min(uploaded, versions.get(version, uploaded))
    return versions


def _platform_environment(platform: str, python_version: str) -> dict[str, str]:
    if "windows" in platform:
        system, sys_platform, os_name = "Windows", "win32", "nt"
    elif "linux" in platform:
        system, sys_platform, os_name = "Linux", "linux", "posix"
    elif platform == "macos" or platform.endswith("darwin"):
        system, sys_platform, os_name = "Darwin", "darwin", "posix"
    else:
        raise ValueError(f"unsupported audit platform: {platform}")
    parts = python_version.split(".")
    full_version = ".".join((parts + ["0"])[:3])
    return {
        "implementation_name": "cpython",
        "implementation_version": full_version,
        "os_name": os_name,
        "platform_machine": platform.partition("-")[0] if "-" in platform else "x86_64",
        "platform_python_implementation": "CPython",
        "platform_release": "",
        "platform_system": system,
        "platform_version": "",
        "python_full_version": full_version,
        "python_version": ".".join(parts[:2]),
        "sys_platform": sys_platform,
    }


def _run_candidate_compile(
    command: list[str], source: Path, output: Path, name: str, version: Version, runner: CommandRunner
) -> ResolutionStatus:
    try:
        output.unlink(missing_ok=True)
        runner(command, source.parent)
        found = extract_locked_versions(output.read_text(encoding="utf-8"), {name})
        if version in map(Version, found.get(name, ())):
            return ResolutionStatus.RESOLVED
    except SolverConflict:
        return ResolutionStatus.UNSATISFIABLE
    except OSError, RuntimeError, ValueError:
        pass
    return ResolutionStatus.INCONCLUSIVE


def _probe_candidate(
    dependency: DependencyEntry,
    version: Version,
    dependencies: tuple[DependencyEntry, ...],
    targets: dict[str, PlatformEvidence],
    *,
    policy: FrontierPolicy,
    cutoff: str,
    output_dir: Path,
    constraints: Path | None,
    runner: CommandRunner,
) -> dict[str, CandidateStatus]:
    requirement = Requirement(dependency.raw)
    requirement.specifier = SpecifierSet(f"=={version}")
    source = output_dir / f"{dependency.name}-{version}.in"
    single_source = output_dir / f"{dependency.name}-{version}.standalone.in"
    source_written = False
    results: dict[str, CandidateStatus] = {}
    for platform, evidence in targets.items():
        if not evidence["applicable"]:
            continue
        if version in map(Version, evidence["policy"]):
            results[platform] = CandidateStatus.RESOLVABLE
            continue
        if not source_written:
            source.write_text(
                "\n".join(str(requirement) if item == dependency else item.raw for item in dependencies) + "\n",
                encoding="utf-8",
            )
            source_written = True
        output = output_dir / f"{source.stem}.{platform}.lock.txt"
        command = build_compile_command(
            policy, source, output, platform=platform, cutoff=cutoff, constraints=constraints
        )
        status = _run_candidate_compile(command, source, output, dependency.name, version, runner)
        if status == ResolutionStatus.RESOLVED:
            results[platform] = CandidateStatus.RESOLVABLE
        elif status == ResolutionStatus.UNSATISFIABLE:
            single_source.write_text(f"{requirement}\n", encoding="utf-8")
            single_output = output_dir / f"{single_source.stem}.{platform}.lock.txt"
            command = build_compile_command(
                policy, single_source, single_output, platform=platform, cutoff=cutoff, no_deps=True
            )
            status = _run_candidate_compile(command, single_source, single_output, dependency.name, version, runner)
            results[platform] = {
                ResolutionStatus.RESOLVED: CandidateStatus.RESOLUTION,
                ResolutionStatus.UNSATISFIABLE: CandidateStatus.COMPATIBILITY,
                ResolutionStatus.INCONCLUSIVE: CandidateStatus.INCONCLUSIVE,
            }[status]
        else:
            results[platform] = CandidateStatus.INCONCLUSIVE
    return results


def _discover_dependency(
    dependency: DependencyEntry,
    targets: dict[str, PlatformEvidence],
    releases: dict[Version, datetime] | None,
    audited_at: datetime,
    cutoff: datetime,
    probe: Callable[[Version], dict[str, CandidateStatus]],
) -> AuditRow:
    requirement = Requirement(dependency.raw)
    applicable = [evidence for evidence in targets.values() if evidence["applicable"]]
    locked, policy, frontier = (
        sorted({version for evidence in applicable for version in evidence[key]}, key=Version)
        for key in ("locked", "policy", "frontier")
    )
    latest = max((version for version, upload in (releases or {}).items() if upload <= audited_at), default=None)
    cooled = [version for version, upload in (releases or {}).items() if upload < cutoff and upload <= audited_at]
    latest_eligible = max(cooled, default=None)
    within_policy = max((version for version in cooled if version in requirement.specifier), default=None)
    outside_policy = (
        latest_eligible if latest_eligible is not None and latest_eligible not in requirement.specifier else None
    )
    baseline_known = all(evidence["locked"] for evidence in applicable)
    candidates: list[AuditCandidate] = []
    candidate_versions: tuple[
        tuple[Version | None, Literal["within-policy", "manifest-change"], Literal["policy", "frontier"]], ...
    ] = (
        (within_policy, "within-policy", "policy"),
        (outside_policy, "manifest-change", "frontier"),
    )
    if locked and baseline_known:
        oldest, newest = Version(locked[0]), Version(locked[-1])

        def check(version: Version, kind: Literal["within-policy", "manifest-change"]) -> AuditCandidate:
            platforms = probe(version)
            statuses = set(platforms.values())
            priority = (CandidateStatus.INCONCLUSIVE, CandidateStatus.COMPATIBILITY, CandidateStatus.RESOLUTION)
            status = next((item for item in priority if item in statuses), CandidateStatus.RESOLVABLE)
            return {
                "version": str(version),
                "kind": kind,
                "change": classify_change(locked[0], str(version)),
                "status": status,
                "platforms": platforms,
            }

        for version, kind, view in candidate_versions:
            if version is None or version < newest or version <= oldest:
                continue
            candidate = check(version, kind)
            candidates.append(candidate)
            if candidate["status"] == CandidateStatus.RESOLVABLE:
                continue
            common = set.intersection(*(set(map(Version, evidence[view])) for evidence in applicable))
            fallback = max(
                (
                    older
                    for older in common & set(cooled)
                    if older >= newest
                    and oldest < older < version
                    and (older in requirement.specifier) == (kind == "within-policy")
                ),
                default=None,
            )
            if fallback is not None:
                candidates.append(check(fallback, kind))

    complete = (
        baseline_known
        and releases is not None
        and all(candidate["status"] != CandidateStatus.INCONCLUSIVE for candidate in candidates)
    )
    actionable = [candidate for candidate in candidates if candidate["status"] == CandidateStatus.RESOLVABLE]
    if not applicable:
        classification = "outside-audit-platforms"
    elif actionable:
        classification = "update-within-policy" if actionable[0]["kind"] == "within-policy" else "blocked-by-policy"
    elif not complete:
        classification = "inconclusive"
    elif candidates:
        classification = candidates[0]["status"].value
    elif not latest:
        classification = "no-stable-release"
    elif latest != latest_eligible and latest >= Version(locked[0]):
        classification = "cooldown-hold"
    else:
        classification = "current"
    return {
        "name": dependency.name,
        "scope": dependency.scope,
        "constraint": dependency.raw,
        "locked": locked,
        "policy": policy,
        "frontier": frontier,
        "policy_change": _highest_change(tuple(locked), tuple(policy)).value,
        "frontier_change": _highest_change(tuple(locked), tuple(frontier)).value,
        "classification": classification,
        "actionable": bool(actionable),
        "complete": complete,
        "release_index_checked": releases is not None,
        "latest_release": str(latest) if latest is not None else None,
        "latest_eligible": str(latest_eligible) if latest_eligible is not None else None,
        "latest_within_policy": str(within_policy) if within_policy is not None else None,
        "candidates": candidates,
        "platforms": targets,
    }


def write_audit_report(
    *,
    output_dir: Path,
    base_sha: str,
    cutoff: str,
    audited_at: str,
    uv_version: str,
    python_version: str,
    platform: str,
    resolution_platforms: tuple[str, ...],
    input_hash: str,
    rows: list[AuditRow],
    resolution: dict[str, dict[str, ResolutionStatus]],
    baseline_content: str,
    policy_content: str,
    frontier_content: str,
) -> tuple[Path, Path]:
    output_dir.mkdir(parents=True, exist_ok=True)
    complete = all(row["complete"] for row in rows) and all(
        ResolutionStatus.INCONCLUSIVE not in statuses.values() for statuses in resolution.values()
    )
    report = {
        "schema_version": 2,
        "base_sha": base_sha,
        "cutoff": cutoff,
        "audited_at": audited_at,
        "uv_version": uv_version,
        "python_version": python_version,
        "platform": platform,
        "resolution_platforms": list(resolution_platforms),
        "complete": complete,
        "release_index": PYPI_INDEX,
        "resolution": resolution,
        "input_hash": input_hash,
        "dependencies": rows,
        "transitive": {
            "baseline_count": _package_count(baseline_content),
            "policy_count": _package_count(policy_content),
            "frontier_count": _package_count(frontier_content),
        },
    }
    json_path = output_dir / "dependency-frontier.json"
    markdown_path = output_dir / "dependency-frontier.md"
    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    markdown_lines = [
        "# Dependency Frontier Report",
        "",
        f"- Base SHA: `{base_sha}`",
        f"- Audited at: `{audited_at}`",
        f"- Cutoff: `{cutoff}`",
        f"- uv: `{uv_version}`",
        f"- Python/platform: `{python_version}` / `{platform}`",
        f"- Resolved platforms: `{', '.join(resolution_platforms)}`",
        f"- Input hash: `{input_hash}`",
        f"- Evidence: {'complete' if complete else 'incomplete'}",
        "",
        "| Package | Scope | Constraint | Locked | Policy solution | Unconstrained solution | PyPI stable | Cooled stable | Candidates | Classification |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for row in rows:
        locked_display = ", ".join(row["locked"]) or "—"
        policy_display = ", ".join(row["policy"]) or "—"
        frontier_display = ", ".join(row["frontier"]) or "—"
        candidates_display = (
            "<br>".join(
                f"{candidate['version']} ({candidate['kind']}, {candidate['status']})"
                for candidate in row["candidates"]
            )
            or "—"
        )
        markdown_lines.append(
            f"| {row['name']} | {row['scope']} | `{row['constraint']}` | {locked_display} | "
            f"{policy_display} | {frontier_display} | {row['latest_release'] or '—'} | "
            f"{row['latest_eligible'] or '—'} | {candidates_display} | {row['classification']} |"
        )
    for target, statuses in resolution.items():
        markdown_lines.extend(
            (
                "",
                f"- `{target}` policy resolution `{statuses['policy']}`, unconstrained resolution `{statuses['frontier']}`.",
            )
        )
    for row in rows:
        if not row["release_index_checked"]:
            markdown_lines.append(f"- `{row['name']}` PyPI release metadata could not be read.")
        for target, evidence in row["platforms"].items():
            if evidence["applicable"] and not evidence["locked"]:
                markdown_lines.append(f"- `{row['name']}` has no baseline version for `{target}`.")
        for candidate in row["candidates"]:
            for target, status in candidate["platforms"].items():
                if status == CandidateStatus.INCONCLUSIVE:
                    markdown_lines.append(
                        f"- `{row['name']}=={candidate['version']}` could not be verified on `{target}`."
                    )
    markdown_path.write_text("\n".join(markdown_lines) + "\n", encoding="utf-8")
    return json_path, markdown_path


def audit_project(
    *,
    pyproject_path: Path,
    output_dir: Path,
    cutoff: str,
    base_sha: str,
    uv_version: str,
    runner: CommandRunner = _subprocess_runner,
    release_lookup: ReleaseLookup = read_release_uploads,
    audited_at: datetime | None = None,
) -> Path:
    pyproject_path = pyproject_path.resolve()
    project_dir = pyproject_path.parent
    metadata_bytes = pyproject_path.read_bytes()
    metadata = tomllib.loads(metadata_bytes.decode("utf-8"))
    required_uv = str(metadata["tool"]["uv"]["required-version"])
    if not SpecifierSet(required_uv).contains(uv_version, prereleases=True):
        raise RuntimeError(f"project requires uv {required_uv}, got {uv_version}")

    policy, dependencies = load_project(pyproject_path)
    if policy.allowed_source_builds:
        raise ValueError("selective source-build allowlists are not supported by this uv invocation")
    audited_at = audited_at or datetime.now(UTC)
    cutoff_date = datetime.fromisoformat(cutoff)
    if cutoff_date.tzinfo is None:
        cutoff_date = cutoff_date.replace(tzinfo=UTC)
    lock_path = project_dir / "uv.lock"
    lock_bytes = lock_path.read_bytes()
    output_dir = output_dir.resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    baseline_path = output_dir / "baseline.lock.txt"
    policy_input = output_dir / "policy.in"
    frontier_input = output_dir / "frontier.in"
    policy_input.write_text(render_requirements_input(dependencies, unconstrained=False), encoding="utf-8")
    frontier_input.write_text(render_requirements_input(dependencies, unconstrained=True), encoding="utf-8")
    constraints = None
    if policy.constraints:
        constraints = output_dir / "constraints.in"
        constraints.write_text("\n".join(policy.constraints) + "\n", encoding="utf-8")

    runner(
        [
            "uv",
            "export",
            "--locked",
            "--all-groups",
            "--no-hashes",
            "--no-header",
            "--no-annotate",
            "--no-emit-project",
            "--output-file",
            str(baseline_path),
        ],
        project_dir,
    )
    names = {dependency.name for dependency in dependencies}
    baseline_content = baseline_path.read_text(encoding="utf-8")
    environments = {
        platform: _platform_environment(platform, policy.python_version) for platform in policy.resolution_platforms
    }
    baseline_versions = {
        platform: extract_locked_versions(baseline_content, names, env) for platform, env in environments.items()
    }
    contents: dict[str, list[str]] = {"policy": [], "frontier": []}
    resolution: dict[str, dict[str, ResolutionStatus]] = {}
    versions: dict[str, dict[str, dict[str, tuple[str, ...]]]] = {}
    for platform in policy.resolution_platforms:
        artifact_suffix = platform.replace("_", "-")
        resolution[platform] = {}
        versions[platform] = {}
        for name, source in (("policy", policy_input), ("frontier", frontier_input)):
            try:
                lock = compile_candidate(
                    f"{name}.{artifact_suffix}",
                    source,
                    output_dir,
                    policy,
                    cutoff,
                    platform=platform,
                    constraints=constraints,
                    runner=runner,
                )
                content = lock.read_text(encoding="utf-8")
                versions[platform][name] = extract_locked_versions(content, names, environments[platform])
                contents[name].append(content)
                resolution[platform][name] = ResolutionStatus.RESOLVED
            except SolverConflict:
                resolution[platform][name] = ResolutionStatus.UNSATISFIABLE
                versions[platform][name] = {}
            except OSError, RuntimeError, ValueError:
                resolution[platform][name] = ResolutionStatus.INCONCLUSIVE
                versions[platform][name] = {}

    probe_dir = output_dir / "candidate-probes"
    probe_dir.mkdir(exist_ok=True)

    def discover(dependency: DependencyEntry) -> AuditRow:
        requirement = Requirement(dependency.raw)
        targets: dict[str, PlatformEvidence] = {
            platform: {
                "applicable": requirement.marker is None or requirement.marker.evaluate(env),
                "locked": list(baseline_versions[platform].get(dependency.name, ())),
                "policy": list(versions[platform]["policy"].get(dependency.name, ())),
                "frontier": list(versions[platform]["frontier"].get(dependency.name, ())),
            }
            for platform, env in environments.items()
        }
        try:
            releases = release_lookup(dependency.name)
        except OSError, KeyError, TypeError, ValueError:
            releases = None

        def probe(version: Version) -> dict[str, CandidateStatus]:
            return _probe_candidate(
                dependency,
                version,
                dependencies,
                targets,
                policy=policy,
                cutoff=cutoff,
                output_dir=probe_dir,
                constraints=constraints,
                runner=runner,
            )

        return _discover_dependency(dependency, targets, releases, audited_at, cutoff_date, probe)

    with ThreadPoolExecutor(max_workers=8) as executor:
        rows = list(executor.map(discover, sorted(dependencies, key=lambda dependency: dependency.name)))

    if pyproject_path.read_bytes() != metadata_bytes or lock_path.read_bytes() != lock_bytes:
        raise RuntimeError("project dependency inputs changed during the audit")
    input_hash = hashlib.sha256(metadata_bytes + b"\0" + lock_bytes).hexdigest()
    json_path, _ = write_audit_report(
        output_dir=output_dir,
        base_sha=base_sha,
        cutoff=cutoff,
        audited_at=audited_at.isoformat().replace("+00:00", "Z"),
        uv_version=uv_version,
        python_version=policy.python_version,
        platform=policy.production_platform,
        resolution_platforms=policy.resolution_platforms,
        input_hash=input_hash,
        rows=rows,
        resolution=resolution,
        baseline_content=baseline_content,
        policy_content="\n".join(contents["policy"]),
        frontier_content="\n".join(contents["frontier"]),
    )
    return json_path


def _installed_uv_version() -> str:
    completed = subprocess.run(["uv", "--version"], check=True, capture_output=True, text=True, encoding="utf-8")
    parts = completed.stdout.strip().split()
    if len(parts) < 2 or parts[0] != "uv":
        raise RuntimeError(f"unexpected uv version output: {completed.stdout.strip()}")
    return parts[1]


def _git_sha(project_dir: Path) -> str:
    completed = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=project_dir, check=True, capture_output=True, text=True, encoding="utf-8"
    )
    return completed.stdout.strip()


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    audit = subparsers.add_parser("audit", help="Resolve policy and unconstrained dependency frontiers")
    audit.add_argument("--project", type=Path, default=Path("pyproject.toml"))
    audit.add_argument("--output-dir", type=Path, default=Path("artifacts/dependency-frontier"))
    audit.add_argument("--cutoff")
    audit.add_argument("--base-sha")
    audit.add_argument("--uv-version")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    policy, _ = load_project(args.project)
    audited_at = datetime.now(UTC).replace(microsecond=0)
    cutoff = args.cutoff or (audited_at - timedelta(days=policy.cooldown_days)).isoformat().replace("+00:00", "Z")
    report = audit_project(
        pyproject_path=args.project,
        output_dir=args.output_dir,
        cutoff=cutoff,
        base_sha=args.base_sha or os.environ.get("GITHUB_SHA") or _git_sha(args.project.resolve().parent),
        uv_version=args.uv_version or _installed_uv_version(),
        audited_at=audited_at,
    )
    print(report)
    if not json.loads(report.read_text(encoding="utf-8"))["complete"]:
        print(f"Dependency frontier evidence is incomplete. See {report.with_suffix('.md')}.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
