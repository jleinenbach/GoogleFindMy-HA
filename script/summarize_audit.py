# script/summarize_audit.py
"""Name the findings of a pip-audit JSON report and count each one once.

``.github/workflows/pip-audit.yml`` audits the dev/test lock. pip-audit can list
the same advisory several times for one package, so counting list entries
overstates the result, and a bare number does not say which package is affected.
This command merges repeated entries and prints how many vulnerabilities have a
fix and how many have none.

Two entries of the same package and version are the same vulnerability when they
carry the same CVE IDs; without a CVE the GHSA IDs decide, without either the
entry's own ID. Entries that cannot be matched this way stay separate: counting
one too many is visible, hiding one is not.

Usage:
    python -m script.summarize_audit audit.json
    python -m script.summarize_audit audit.json --annotate --summary summary.md

Standard output carries exactly one line, ``<fixable> <unfixable>``, for the
calling shell. ``--annotate`` writes GitHub annotations to standard error, and
``--summary`` appends a Markdown table to the given file. A failure is always
reported as an annotation, so the job shows its reason.

Exit status:
    0  report read, with or without findings
    2  report missing, malformed, or listing a package pip-audit skipped, or
       summary file not writable
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, NamedTuple

from packaging.version import InvalidVersion, Version

from script.audit_manifest import _validate_audit_shape


class Finding(NamedTuple):
    """One vulnerability of one package version."""

    name: str
    version: str
    label: str
    fix_versions: tuple[str, ...]


def report_error(data: Any) -> str | None:
    """Return why ``data`` cannot be summarized, or ``None`` when it can.

    pip-audit lists a package it could not audit without ``vulns`` and with a
    ``skip_reason``. Reading that as "no findings" would report an unaudited
    package as clean.
    """
    shape_error = _validate_audit_shape(data)
    if shape_error is not None:
        return shape_error
    for dependency in data["dependencies"]:
        name = dependency["name"]
        if "skip_reason" in dependency or "vulns" not in dependency:
            reason = dependency.get("skip_reason", "no 'vulns' list")
            return f"{name} was not audited: {reason}"
        for vuln in dependency["vulns"]:
            aliases = vuln.get("aliases", [])
            if not isinstance(aliases, list) or not all(
                isinstance(alias, str) for alias in aliases
            ):
                return f"{name} {vuln['id']}: 'aliases' is not a list of strings"
    return None


def _label(vuln: dict[str, Any]) -> str:
    """Return the IDs that identify ``vuln``: CVE, else GHSA, else its own ID."""
    ids = {vuln["id"], *vuln.get("aliases", [])}
    for prefix in ("CVE-", "GHSA-"):
        matching = sorted(entry for entry in ids if entry.startswith(prefix))
        if matching:
            return "/".join(matching)
    return str(vuln["id"])


def _version_key(version: str) -> tuple[bool, Version, str]:
    """Order versions by number (1.9 before 1.10); unparsable ones come last."""
    try:
        return (False, Version(version), version)
    except InvalidVersion:
        return (True, Version("0"), version)


def collect_findings(data: dict[str, Any]) -> list[Finding]:
    """Return every distinct vulnerability of a valid report, sorted."""
    fixes: dict[tuple[str, str, str], set[str]] = {}
    for dependency in data["dependencies"]:
        for vuln in dependency["vulns"]:
            key = (
                dependency["name"],
                str(dependency.get("version", "")),
                _label(vuln),
            )
            fixes.setdefault(key, set()).update(vuln.get("fix_versions", []))
    return [
        Finding(*key, tuple(sorted(fixes[key], key=_version_key)))
        for key in sorted(fixes)
    ]


def _by_package(findings: list[Finding]) -> str:
    """Return ``name version (ID, ID); name version (ID)`` for ``findings``."""
    packages: dict[str, list[str]] = {}
    for finding in findings:
        packages.setdefault(f"{finding.name} {finding.version}", []).append(
            finding.label
        )
    return "; ".join(
        f"{package} ({', '.join(labels)})" for package, labels in packages.items()
    )


def _annotation(level: str, title: str, message: str) -> str:
    """Return one workflow command; its message must stay on a single line."""
    escaped = message.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    return f"::{level} title={title}::{escaped}"


def build_annotations(fixable: list[Finding], unfixable: list[Finding]) -> list[str]:
    """Return at most one warning and one notice.

    GitHub shows ten annotations of a level per step, so one per finding would
    drop names exactly when there are many.
    """
    lines: list[str] = []
    if unfixable:
        lines.append(
            _annotation(
                "warning",
                "pip-audit (no fix available)",
                f"{len(unfixable)} without a fix: {_by_package(unfixable)}",
            )
        )
    if fixable:
        # Deliberately not phrased as a promise. The scheduled job runs
        # `poetry update --lock`, which can only move a package inside the
        # constraints it is given. Home Assistant pins several of its
        # dependencies exactly (aiohttp, cryptography, Pillow, PyJWT), and a
        # finding in one of those is resolved only by a Home Assistant release
        # whose own pin carries the fix. Claiming otherwise is what made four
        # consecutive autofix pull requests look actionable when they were not.
        lines.append(
            _annotation(
                "notice",
                "pip-audit (fix available upstream)",
                f"{len(fixable)} with a fix version: {_by_package(fixable)}. "
                "The scheduled job will attempt an update; findings in packages "
                "Home Assistant pins exactly cannot be moved by it.",
            )
        )
    return lines


def markdown_table(findings: list[Finding]) -> str:
    """Return the findings as a Markdown table, or an empty string for none."""
    if not findings:
        return ""
    rows = ["", "| Package | Version | Vulnerability | Fixed in |", "|---|---|---|---|"]
    for finding in findings:
        fixed = ", ".join(finding.fix_versions) or "no fix"
        cells = (finding.name, finding.version, finding.label, fixed)
        rows.append(
            "| "
            + " | ".join(" ".join(cell.replace("|", "\\|").split()) for cell in cells)
            + " |"
        )
    return "\n".join(rows) + "\n\n"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse the command line."""
    parser = argparse.ArgumentParser(
        description="Name the findings of a pip-audit JSON report, each one once."
    )
    parser.add_argument("report", type=Path, help="pip-audit JSON report to read")
    parser.add_argument(
        "--annotate",
        action="store_true",
        help="write GitHub annotations to standard error (default: off)",
    )
    parser.add_argument(
        "--summary",
        type=Path,
        help="append a Markdown table to this file (default: no table)",
    )
    return parser.parse_args(argv)


def _fail(message: str) -> int:
    """Report a failure on a single line and return its exit status."""
    print(_annotation("error", "pip-audit summary failed", message), file=sys.stderr)
    return 2


def main(argv: list[str] | None = None) -> int:
    """Summarize the report and return the exit status."""
    args = parse_args(argv)
    try:
        data = json.loads(args.report.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return _fail(f"cannot read {args.report}: {exc}")
    error = report_error(data)
    if error is not None:
        return _fail(f"unusable report {args.report}: {error}")

    findings = collect_findings(data)
    fixable = [finding for finding in findings if finding.fix_versions]
    unfixable = [finding for finding in findings if not finding.fix_versions]
    if args.summary is not None:
        try:
            with args.summary.open("a", encoding="utf-8") as handle:
                handle.write(markdown_table(findings))
        except OSError as exc:
            return _fail(f"cannot write {args.summary}: {exc}")
    if args.annotate:
        for line in build_annotations(fixable, unfixable):
            print(line, file=sys.stderr)
    print(f"{len(fixable)} {len(unfixable)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
