"""Regression coverage for the temporary production ImageMath mitigation."""

from datetime import date
from types import SimpleNamespace

import pytest

from scripts import dependency_audit as audit
from scripts import dependency_pillow as pillow

TODAY = date(2026, 12, 26)


@pytest.fixture
def report(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "uv.lock").write_text(
        """
[[package]]
name = "test-app"
source = { virtual = "." }
dependencies = [{ name = "pillow" }]
[[package]]
name = "pillow"
version = "13.0.0"
source = { registry = "https://pypi.org/simple" }
""",
        encoding="utf-8",
    )
    monkeypatch.setattr(pillow.PIL, "__version__", "13.0.0")
    monkeypatch.setattr(pillow, "find_spec", lambda name: None)
    issue = {"id": "CVE-2026-137940", "fix_versions": []}
    return {"dependencies": [{"name": "pillow", "version": "13.0.0", "vulns": [issue]}]}


def test_only_mitigated_unfixed_imagemath_warns_until_expiry(report, capsys):
    assert audit.check_report(report, 1, TODAY) == 0
    assert "::warning::CVE-2026-137940" in capsys.readouterr().out
    assert audit.check_report(report, 1, date(2027, 1, 15)) == 1
    assert audit.check_report(report, 2, TODAY) == 1
    assert audit.check_report(report, 0, TODAY) == 1


@pytest.mark.parametrize("remaining", ["PIL.ImageMath", "PIL._imagingmath"])
def test_mitigation_requires_both_modules_absent(report, monkeypatch, remaining):
    monkeypatch.setattr(pillow, "find_spec", lambda name: object() if name == remaining else None)
    with pytest.raises(RuntimeError, match="still exposes ImageMath"):
        audit.check_report(report, 1, TODAY)


def test_available_fix_or_another_finding_fails(report):
    issues = report["dependencies"][0]["vulns"]
    issues[0]["fix_versions"] = ["13.1.0"]
    assert audit.check_report(report, 1, TODAY) == 1
    issues[0]["fix_versions"] = []
    issues.append({"id": "CVE-OTHER", "fix_versions": []})
    assert audit.check_report(report, 1, TODAY) == 1
    issues.pop(0)
    assert audit.check_report(report, 1, TODAY) == 1


def test_clean_scan_requires_success_and_complete_locked_graph(report):
    package = report["dependencies"][0]
    package["vulns"] = []
    assert audit.check_report(report, 0, TODAY) == 0
    assert audit.check_report(report, 1, TODAY) == 1
    assert audit.check_report({"dependencies": []}, 0, TODAY) == 1
    assert audit.check_report({"dependencies": [package, package]}, 0, TODAY) == 1
    package["version"] = "12.0.0"
    assert audit.check_report(report, 0, TODAY) == 1
    report["dependencies"] = [{"name": "pillow", "skip_reason": "unavailable"}]
    assert audit.check_report(report, 1, TODAY) == 1


def test_prune_only_touches_both_resolved_modules_in_disposable_environment(report, tmp_path, monkeypatch):
    prefix = tmp_path / ".venv"
    package = prefix / "PIL"
    package.mkdir(parents=True)
    monkeypatch.setattr(pillow, "sys", SimpleNamespace(prefix=str(prefix), base_prefix="system"))
    monkeypatch.setattr(pillow.PIL, "__file__", str(package / "__init__.py"))
    paths = {"PIL.ImageMath": package / "ImageMath.py", "PIL._imagingmath": tmp_path / "outside.so"}
    for path in paths.values():
        path.touch()
    monkeypatch.setattr(pillow, "find_spec", lambda name: SimpleNamespace(origin=str(paths[name])))
    with pytest.raises(RuntimeError, match="Unexpected Pillow installation"):
        pillow.prune_imagemath()
    assert all(path.exists() for path in paths.values())
    paths["PIL._imagingmath"] = package / "_imagingmath.so"
    paths["PIL._imagingmath"].touch()
    pillow.prune_imagemath()
    assert not any(path.exists() for path in paths.values())
    assert (tmp_path / "outside.so").exists()
