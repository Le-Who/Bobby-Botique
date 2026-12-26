#!/usr/bin/env python3
"""Read-only UTF-8/control-character guard for repository Markdown.

With filenames, check exactly those files (pre-commit passes staged filenames).
Without filenames, discover tracked and non-ignored new Markdown via Git.
Install through pre-commit install; do not copy this script into .git/hooks.
"""

import argparse
import re
import subprocess
import sys
from pathlib import Path

UNEXPECTED_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
BROKEN_PATTERNS = (
    bytes([0xC3, 0xA2, 0x20]),
    bytes([0xC3, 0xA2, 0xC2, 0x8C]),
    bytes([0xC3, 0xA2, 0xC2, 0x9C]),
    bytes([0xC3, 0xA2, 0xC2, 0x86]),
    bytes([0xC3, 0xB0, 0xC2, 0x9F]),
)


def check_file(path: Path) -> list[str]:
    try:
        data = path.read_bytes()
    except OSError as exc:
        return [f"{path}: cannot read file ({exc.strerror})"]
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        return [f"{path}: invalid UTF-8 at byte {exc.start}"]

    errors = []
    for pattern in BROKEN_PATTERNS:
        if pattern in data:
            errors.append(f"{path}: known mojibake pattern {pattern.hex()}")
    for line_number, line in enumerate(text.split("\n"), 1):
        controls = {ord(match[0]) for match in UNEXPECTED_CONTROL.finditer(line)}
        if controls:
            codes = ", ".join(f"U+{code:04X}" for code in sorted(controls))
            errors.append(f"{path}:{line_number}: unexpected control characters {codes}")
    return errors


def discover_documents(root: Path) -> list[Path]:
    result = subprocess.run(
        ["git", "-C", str(root), "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
        check=True,
        capture_output=True,
        timeout=30,
    )
    paths = {root / name for name in result.stdout.decode("utf-8").split("\0") if name}
    return sorted(path for path in paths if path.suffix.lower() == ".md" and path.exists())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("files", nargs="*", type=Path)
    args = parser.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="backslashreplace")
    try:
        paths = args.files or discover_documents(Path(__file__).resolve().parents[1])
    except (OSError, UnicodeError, subprocess.SubprocessError) as exc:
        print(f"FAIL: cannot discover Markdown files ({type(exc).__name__})")
        return 2
    errors = [error for path in paths for error in check_file(path)]
    if errors:
        print("FAIL: documentation encoding integrity")
        for error in errors:
            print(error)
        print("Restore the affected text from a verified source; no files were modified.")
        return 1
    print(f"PASS: encoding integrity ({len(paths)} Markdown files)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
