"""Evaluate the unfiltered production pip-audit report against the locked graph."""

import argparse
import json
import sys
import tomllib
from datetime import UTC, date, datetime
from pathlib import Path

import PIL

from scripts.dependency_environment_check import verify_environment
from scripts.dependency_pillow import AFFECTED_VERSION, verify_image_support

IMAGEMATH_CVE = "CVE-2026-137940"
EXPIRES = date(2027, 1, 15)


def check_report(report: dict, status: int, today: date) -> int:
    dependencies = report["dependencies"]
    if any("skip_reason" in item for item in dependencies):
        print("pip-audit skipped a dependency")
        return 1
    versions = {item["name"]: item["version"] for item in dependencies}
    lock = tomllib.loads(Path("uv.lock").read_text(encoding="utf-8"))
    errors = verify_environment(lock, versions, sys.platform)
    if errors or len(versions) != len(dependencies):
        print("Incomplete or unexpected pip-audit graph", errors)
        return 1

    findings = []
    for item in dependencies:
        if not isinstance(item["vulns"], list):
            return 1
        for issue in item["vulns"]:
            print(item["name"], item["version"], issue["id"], "fixes", issue["fix_versions"])
            findings.append((item["name"], item["version"], issue["id"], issue["fix_versions"]))

    if status == 0 and not findings:
        return 0
    if (
        status == 1
        and findings == [("pillow", AFFECTED_VERSION, IMAGEMATH_CVE, [])]
        and PIL.__version__ == AFFECTED_VERSION
        and today < EXPIRES
    ):
        verify_image_support()
        print(f"::warning::{IMAGEMATH_CVE} mitigated by removing ImageMath. Upgrade Pillow before {EXPIRES}.")
        return 0
    return 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("status", type=int)
    parser.add_argument("report", type=Path)
    args = parser.parse_args()
    data = json.loads(args.report.read_text(encoding="utf-8"))
    raise SystemExit(check_report(data, args.status, datetime.now(UTC).date()))
