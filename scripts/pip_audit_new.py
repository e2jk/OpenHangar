#!/usr/bin/env python3
"""Fail only on dependency vulnerabilities a change brings in.

pip-audit on its own fails whenever any pinned package has a known
vulnerability, including one published today against a package nobody
touched. Until upstream ships a fix, that blocks every unrelated change —
dependency updates included, even though they make nothing worse.

This audits the requirements files twice: as they are now, and as they are
at a baseline commit (a pull request's base, the last release, origin/main).
A vulnerability the baseline already has is printed as a warning and does
not fail; one the change brings in (a new package, or a bump to an affected
version) fails as before. With no baseline, every vulnerability fails.

    pip_audit_new.py [--base REF] [--json OUT] REQUIREMENTS...

REQUIREMENTS are hash-pinned requirements files; the files they include with
``-r`` are audited too. --json writes the full pip-audit report for the
current files (pre-existing vulnerabilities included), e.g. for a SARIF
upload. Exit status: 0 nothing new, 1 something new, 2 the audit itself
failed (a network error, a file that doesn't parse).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path, PurePosixPath
from typing import Any

_INCLUDE = re.compile(r"^\s*(?:-r|--requirement)(?:\s+|=)(\S+)")

Report = dict[str, Any]
Finding = tuple[str, str, str, list[str]]  # package, version, id, fixed in


def expand(paths: list[str], read: Callable[[str], str | None]) -> list[str]:
    """``paths`` plus every file they include with ``-r``, in order, once each.

    ``read`` returns a file's text, or None when it doesn't exist (at the
    baseline, a file added since); such a file is left out.
    """
    seen: list[str] = []

    def visit(path: str) -> None:
        path = str(PurePosixPath(os.path.normpath(path)))
        if path in seen:
            return
        text = read(path)
        if text is None:
            return
        seen.append(path)
        for line in text.splitlines():
            match = _INCLUDE.match(line)
            if match:
                visit(str(PurePosixPath(path).parent / match.group(1)))

    for path in paths:
        visit(path)
    return seen


def _pip_audit() -> str:
    # Next to the running interpreter: the venv's own pip-audit.
    return str(Path(sys.executable).with_name("pip-audit"))


def audit(root: Path, files: list[str]) -> Report:
    """pip-audit's JSON report for ``files`` (relative to ``root``)."""
    if not files:
        return {"dependencies": []}
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "audit.json"
        cmd = [_pip_audit(), "--disable-pip", "--timeout", "60"]
        for name in files:
            cmd += ["-r", str(root / name)]
        cmd += ["--format", "json", "--output", str(out)]
        # pip-audit exits 1 when it finds a vulnerability, and also when it
        # fails; only a report written tells the two apart.
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if not out.exists() or out.stat().st_size == 0:
            raise RuntimeError(proc.stderr.strip() or proc.stdout.strip())
        report: Report = json.loads(out.read_text())
        return report


def findings(report: Report) -> list[Finding]:
    found: list[Finding] = []
    for dep in report.get("dependencies", []):
        for vuln in dep.get("vulns", []):
            found.append(
                (
                    dep["name"].lower(),
                    dep.get("version", "?"),
                    vuln["id"],
                    vuln.get("fix_versions", []),
                )
            )
    return found


def _known_ids(report: Report) -> dict[str, set[str]]:
    """Package name -> every id (and alias) of its vulnerabilities."""
    ids: dict[str, set[str]] = {}
    for dep in report.get("dependencies", []):
        for vuln in dep.get("vulns", []):
            ids.setdefault(dep["name"].lower(), set()).update(
                [vuln["id"], *vuln.get("aliases", [])]
            )
    return ids


def split(head: Report, base: Report | None) -> tuple[list[Finding], list[Finding]]:
    """(brought in by the change, already on the baseline).

    Matched on package and advisory, never on version: bumping a package
    that stays affected by the same advisory brings nothing new in.
    """
    if base is None:
        return findings(head), []
    known = _known_ids(base)
    aliases: dict[tuple[str, str], set[str]] = {}
    for dep in head.get("dependencies", []):
        for vuln in dep.get("vulns", []):
            aliases[(dep["name"].lower(), vuln["id"])] = {
                vuln["id"],
                *vuln.get("aliases", []),
            }
    new: list[Finding] = []
    old: list[Finding] = []
    for finding in findings(head):
        ids = aliases[(finding[0], finding[2])]
        (old if ids & known.get(finding[0], set()) else new).append(finding)
    return new, old


def _describe(finding: Finding) -> str:
    name, version, vuln_id, fixed = finding
    fix = ", ".join(fixed) if fixed else "no fixed release yet"
    return f"{name} {version}: {vuln_id} (fixed in: {fix})"


def _git_show(ref: str) -> Callable[[str], str | None]:
    def read(path: str) -> str | None:
        proc = subprocess.run(
            # "./": relative to the current directory, as every path here is.
            ["git", "show", f"{ref}:./{path}"],
            capture_output=True,
            text=True,
            check=False,
        )
        return proc.stdout if proc.returncode == 0 else None

    return read


def _read_file(path: str) -> str | None:
    file = Path(path)
    return file.read_text() if file.is_file() else None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--base", help="git ref to compare against")
    parser.add_argument("--json", help="write the full report for the current files")
    parser.add_argument("requirements", nargs="+")
    args = parser.parse_args(argv)
    # Relative to here: `git show REF:PATH` can't read an absolute path, and
    # the baseline would then look empty — every vulnerability "new".
    args.requirements = [os.path.relpath(p) for p in args.requirements]
    in_ci = os.environ.get("GITHUB_ACTIONS") == "true"

    try:
        head = audit(Path.cwd(), expand(args.requirements, _read_file))
        base = None
        if args.base:
            read = _git_show(args.base)
            files = expand(args.requirements, read)
            with tempfile.TemporaryDirectory() as tmp:
                for name in files:
                    target = Path(tmp) / name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text(read(name) or "")
                base = audit(Path(tmp), files)
    except (RuntimeError, ValueError) as exc:
        print(f"pip-audit could not run: {exc}", file=sys.stderr)
        return 2

    if args.json:
        Path(args.json).write_text(json.dumps(head))

    new, old = split(head, base)
    count = len(head.get("dependencies", []))
    print(f"{count} dependencies audited")
    where = f"on {args.base}" if args.base else ""
    for finding in old:
        text = f"{_describe(finding)} — already {where}, not brought in by this change"
        print(
            f"::warning title=Known vulnerability::{text}"
            if in_ci
            else f"known: {text}"
        )
    label = "New vulnerability" if base is not None else "Vulnerability"
    for finding in new:
        text = _describe(finding)
        if base is not None:
            text += f" — not {where}: brought in by this change"
        print(f"::error title={label}::{text}" if in_ci else f"{label.upper()}: {text}")
    if not new:
        print("No vulnerability brought in by this change.")
    return 1 if new else 0


if __name__ == "__main__":
    sys.exit(main())
