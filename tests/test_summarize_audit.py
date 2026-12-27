# tests/test_summarize_audit.py
"""The pip-audit jobs name each vulnerability and count it once.

pip-audit lists the same advisory twice for some packages: on 2026-12-27 the
dev/test lock produced eleven entries for six vulnerabilities, and the job
printed only the number. ``script/summarize_audit.py`` merges the entries and
names them; the scheduled job decides by its counts whether to open a pull
request.

The step tests run the REAL ``run`` blocks of ``pip-audit.yml`` under
``bash -e`` with ``_STUBS`` in front. Reach, stated so it is not mistaken for
more: pip-audit, poetry and git are shell functions here, so these tests cover
what the steps do with a report, not how the report comes about.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from script import summarize_audit

_REPO_ROOT = Path(__file__).resolve().parents[1]
_WORKFLOW = _REPO_ROOT / ".github" / "workflows" / "pip-audit.yml"
_PR_STEP = ("audit-pr", "Audit requirements (report-only; keep CI green)")
_AUTOFIX_STEP = ("autofix", "Audit and update Poetry dependencies")

# The n-th pip-audit call delivers $REPORTS/<n>.json. `git diff --quiet`
# returns 1: the update always changed the lock.
_STUBS = """
audits=0
pip-audit() { audits=$((audits + 1)); cp "$REPORTS/$audits.json" audit.json; return 1; }
poetry() { :; }
git() { [ "$1" != diff ]; }
python() { "$PYTHON" "$@"; }
"""


def _vuln(entry_id: str, *aliases: str, fixes: tuple[str, ...] = ()) -> dict[str, Any]:
    return {"id": entry_id, "aliases": list(aliases), "fix_versions": list(fixes)}


def _package(name: str, version: str, *vulns: dict[str, Any]) -> dict[str, Any]:
    return {"name": name, "version": version, "vulns": list(vulns)}


def _report(*packages: dict[str, Any]) -> dict[str, Any]:
    return {"dependencies": list(packages), "fixes": []}


# IDs, aliases and repetitions as pip-audit 2.10.1 reported them on 2026-12-27.
_ORJSON = (
    _vuln("PYSEC-2026-4404", "GHSA-gxwc-9pfr-x84p", "CVE-2026-111186"),
    _vuln("PYSEC-2026-4405", "CVE-2026-111189", "GHSA-xx49-6mph-j9xm"),
    _vuln("PYSEC-2026-4403", "GHSA-8w9h-qcf8-jg86", "CVE-2026-111182"),
    _vuln("PYSEC-2026-4406", "CVE-2026-120506", "GHSA-x24x-6cph-g679"),
)
_ECDSA = _vuln("PYSEC-2026-1325", "GHSA-wj6h-64fc-37mp", "CVE-2024-23342")
_PILLOW = _vuln("CVE-2026-137940", "GHSA-rr9w-vmjp-9cg9")
_OBSERVED = _report(
    _package("orjson", "3.13.0", *_ORJSON, *reversed(_ORJSON)),
    _package("ecdsa", "0.19.2", _ECDSA, _ECDSA),
    _package("pillow", "13.0.0", _PILLOW),
    _package("idna", "3.11"),
)
_OBSERVED_NAMES = (
    "ecdsa 0.19.2 (CVE-2024-23342); "
    "orjson 3.13.0 (CVE-2026-111182, CVE-2026-111186, CVE-2026-111189, "
    "CVE-2026-120506); pillow 13.0.0 (CVE-2026-137940)"
)
_SKIPPED = {"name": "private-pkg", "skip_reason": "not found on PyPI"}


def _write(path: Path, report: object) -> Path:
    path.write_text(json.dumps(report), encoding="utf-8")
    return path


@pytest.mark.parametrize(
    ("report", "counts"),
    [
        pytest.param(_OBSERVED, "0 6", id="observed-report"),
        pytest.param(_report(_package("idna", "3.11")), "0 0", id="no-findings"),
        pytest.param(
            _report(
                _package("a", "1", _vuln("PYSEC-1", "CVE-1"), _vuln("GHSA-1", "CVE-1"))
            ),
            "0 1",
            id="same-cve-under-two-ids",
        ),
        pytest.param(
            _report(_package("a", "1", _vuln("PYSEC-1", "GHSA-1"), _vuln("GHSA-1"))),
            "0 1",
            id="same-ghsa-without-cve",
        ),
        pytest.param(
            _report(_package("a", "1", _vuln("PYSEC-1"), _vuln("PYSEC-2"))),
            "0 2",
            id="own-ids-differ",
        ),
        pytest.param(
            _report(
                _package("a", "1", _vuln("GHSA-1", "CVE-1"), _vuln("GHSA-1", "CVE-2"))
            ),
            "0 2",
            id="different-cves-stay-apart",
        ),
        pytest.param(
            _report(
                _package("a", "1", _vuln("CVE-1")),
                _package("a", "2", _vuln("CVE-1")),
                _package("b", "1", _vuln("CVE-1")),
            ),
            "0 3",
            id="versions-and-packages-stay-apart",
        ),
        pytest.param(
            _report(
                _package("a", "1", _vuln("CVE-1"), _vuln("CVE-1", fixes=("2",))),
                _package("b", "1", _vuln("CVE-2")),
            ),
            "1 1",
            id="a-fix-in-either-entry-counts",
        ),
    ],
)
def test_duplicates_count_once(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    report: dict[str, Any],
    counts: str,
) -> None:
    """Standard output is exactly the two counts of distinct vulnerabilities."""

    assert summarize_audit.main([str(_write(tmp_path / "a.json", report))]) == 0

    captured = capsys.readouterr()
    assert captured.out == f"{counts}\n"
    assert captured.err == ""


def test_annotations_and_table_name_every_finding(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """One warning, one notice and the table carry package, version and ID."""

    report = _report(
        *_OBSERVED["dependencies"],
        _package("urllib3", "2.0", _vuln("CVE-9", fixes=("2.10", "main"))),
        _package("urllib3", "2.0", _vuln("GHSA-9", "CVE-9", fixes=("2.9",))),
    )
    summary = tmp_path / "summary.md"
    summary.write_text("before\n", encoding="utf-8")

    path = _write(tmp_path / "a.json", report)
    assert summarize_audit.main([str(path), "--annotate", f"--summary={summary}"]) == 0

    warning, notice = capsys.readouterr().err.splitlines()
    assert warning == (
        "::warning title=pip-audit (no fix available)::"
        f"6 without a fix: {_OBSERVED_NAMES}"
    )
    assert notice.startswith(
        "::notice title=pip-audit (fix available upstream)::"
        "1 with a fix version: urllib3 2.0 (CVE-9). "
    )
    text = summary.read_text(encoding="utf-8")
    assert text.startswith("before\n\n| Package |")
    assert text.count("\n| ") == 1 + 7
    assert "| ecdsa | 0.19.2 | CVE-2024-23342 | no fix |" in text
    assert "| urllib3 | 2.0 | CVE-9 | 2.9, 2.10, main |" in text


def test_nothing_is_announced_that_was_not_found(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """No table without findings, and no warning when every finding has a fix."""

    summary = tmp_path / "summary.md"
    clean = _write(tmp_path / "clean.json", _report(_package("a", "1")))
    fixable = _report(_package("a", "1", _vuln("CVE-1", fixes=("2",))))

    args = ["--annotate", f"--summary={summary}"]
    assert summarize_audit.main([str(clean), *args]) == 0
    assert capsys.readouterr().err == ""
    assert summary.read_text(encoding="utf-8") == ""

    path = _write(tmp_path / "fixable.json", fixable)
    assert summarize_audit.main([str(path), "--annotate"]) == 0
    (line,) = capsys.readouterr().err.splitlines()
    assert line.startswith("::notice ")


def test_advisory_text_cannot_leave_its_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """An ID from the advisory database starts no command and no table row."""

    hostile = _report(_package("a", "1", _vuln("X%\r\n::error::y|z")))
    summary = tmp_path / "summary.md"

    path = _write(tmp_path / "a.json", hostile)
    assert summarize_audit.main([str(path), "--annotate", f"--summary={summary}"]) == 0

    (line,) = capsys.readouterr().err.splitlines()
    assert "X%25%0D%0A::error::y|z" in line
    assert "| a | 1 | X% ::error::y\\|z | no fix |\n" in summary.read_text(
        encoding="utf-8"
    )


@pytest.mark.parametrize(
    ("content", "reason"),
    [
        pytest.param(None, "cannot read", id="missing"),
        pytest.param("{", "cannot read", id="not-json"),
        pytest.param("[]", "expected a JSON object", id="wrong-shape"),
        pytest.param(
            json.dumps(_report(_SKIPPED)),
            "private-pkg was not audited: not found on PyPI",
            id="skipped",
        ),
        pytest.param(
            json.dumps(_report({"name": "a", "skip_reason": "x\n::error::y"})),
            "a was not audited: x%0A::error::y",
            id="skipped-multiline-reason",
        ),
        pytest.param(
            json.dumps(_report({"name": "a", "version": "1"})),
            "a was not audited",
            id="no-vulns-list",
        ),
        pytest.param(
            json.dumps(_report(_package("a", "1", {"id": "X", "aliases": "CVE-1"}))),
            "'aliases' is not a list of strings",
            id="aliases-text",
        ),
        pytest.param(
            json.dumps(_report(_package("a", "1", {"id": "X", "aliases": [1]}))),
            "'aliases' is not a list of strings",
            id="aliases-number",
        ),
    ],
)
def test_unusable_report_returns_2(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    content: str | None,
    reason: str,
) -> None:
    """Nothing that was not audited may be reported as a count."""

    report = tmp_path / "a.json"
    if content is not None:
        report.write_text(content, encoding="utf-8")

    assert summarize_audit.main([str(report)]) == 2

    captured = capsys.readouterr()
    assert captured.out == ""
    (line,) = captured.err.splitlines()
    assert line.startswith("::error title=pip-audit summary failed::")
    assert reason in line


def test_unwritable_summary_returns_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A lost table is a failure, not a traceback."""

    report = _write(tmp_path / "a.json", _OBSERVED)

    assert summarize_audit.main([str(report), f"--summary={tmp_path}"]) == 2

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "cannot write" in captured.err


def _run_step(
    tmp_path: Path, step: tuple[str, str], *reports: dict[str, Any]
) -> tuple[subprocess.CompletedProcess[str], str, dict[str, str]]:
    """Run one step; return the process, its job summary and its outputs."""

    job, name = step
    workflow = yaml.safe_load(_WORKFLOW.read_text(encoding="utf-8"))
    assert "defaults" not in workflow
    assert "defaults" not in workflow["jobs"][job]
    (block,) = (s for s in workflow["jobs"][job]["steps"] if s.get("name") == name)
    assert "shell" not in block
    assert "env" not in block
    assert "${{" not in block["run"]

    for number, report in enumerate(reports, start=1):
        _write(tmp_path / f"{number}.json", report)
    summary, outputs = tmp_path / "summary.md", tmp_path / "outputs"
    summary.touch()
    outputs.touch()
    bash = shutil.which("bash")
    assert bash is not None
    assert shutil.which("jq") is not None, "the steps under test need jq"
    result = subprocess.run(  # noqa: S603 - fixed interpreter, script from the repo
        [bash, "-e", "-c", _STUBS + block["run"]],
        cwd=tmp_path,
        env={
            "PATH": os.environ["PATH"],
            "PYTHON": sys.executable,
            "PYTHONPATH": str(_REPO_ROOT),
            "REPORTS": str(tmp_path),
            "TMPDIR": str(tmp_path),
            "GITHUB_STEP_SUMMARY": str(summary),
            "GITHUB_OUTPUT": str(outputs),
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    pairs = (
        line.split("=", 1) for line in outputs.read_text(encoding="utf-8").splitlines()
    )
    return result, summary.read_text(encoding="utf-8"), dict(pairs)


def test_pr_step_names_findings_and_stays_green(tmp_path: Path) -> None:
    """The pull request job warns with names and passes despite findings."""

    result, summary, _ = _run_step(tmp_path, _PR_STEP, _OBSERVED)

    assert result.returncode == 0, result.stderr
    assert f"6 without a fix: {_OBSERVED_NAMES}" in result.stderr
    assert "- Poetry dependencies: fixable=0, unfixable=6\n" in summary
    assert "| pillow | 13.0.0 | CVE-2026-137940 | no fix |" in summary


@pytest.mark.parametrize("step", [_PR_STEP, _AUTOFIX_STEP], ids=["pr", "autofix"])
@pytest.mark.parametrize(
    ("report", "reason"),
    [
        pytest.param(_report(), "measured nothing", id="no-packages"),
        pytest.param(_report(_SKIPPED), "was not audited", id="skipped"),
    ],
)
def test_step_fails_without_a_usable_audit(
    tmp_path: Path, step: tuple[str, str], report: dict[str, Any], reason: str
) -> None:
    """An audit that measured nothing, or not everything, turns the job red."""

    result, _, outputs = _run_step(tmp_path, step, report)

    assert result.returncode != 0
    assert reason in result.stderr
    assert outputs == {}


_FIX_1 = _vuln("CVE-1", fixes=("2",))
_FIX_2 = _vuln("CVE-2", fixes=("2",))


@pytest.mark.parametrize(
    ("before", "after", "changed", "listed"),
    [
        pytest.param((_FIX_1, _FIX_2), (_FIX_2,), "1", "CVE-2", id="one-fixed"),
        pytest.param((_FIX_1, _FIX_1), (_FIX_1,), "0", "CVE-1", id="duplicate-gone"),
        pytest.param((_FIX_1,), (_FIX_1,), "0", "CVE-1", id="nothing-fixed"),
        pytest.param((_FIX_1,), (_FIX_1, _FIX_2), "0", "CVE-1", id="one-more"),
    ],
)
def test_autofix_opens_a_pull_request_only_for_a_real_fix(
    tmp_path: Path,
    before: tuple[dict[str, Any], ...],
    after: tuple[dict[str, Any], ...],
    changed: str,
    listed: str,
) -> None:
    """Only fewer distinct findings count; the table lists what then remains."""

    result, summary, outputs = _run_step(
        tmp_path,
        _AUTOFIX_STEP,
        _report(_package("a", "1", *before)),
        _report(_package("a", "1", *after)),
    )

    assert result.returncode == 0, result.stderr
    assert outputs["changed"] == changed
    rows = [line for line in summary.splitlines() if line.startswith("| a |")]
    assert rows == [f"| a | 1 | {listed} | 2 |"]
    assert "- Remaining after this run:\n\n| Package |" in summary


@pytest.mark.parametrize(
    ("after", "reason"),
    [
        pytest.param(_report(), "measured nothing after the update", id="no-packages"),
        pytest.param(_report(_SKIPPED), "was not audited", id="skipped"),
    ],
)
def test_autofix_fails_without_a_usable_second_audit(
    tmp_path: Path, after: dict[str, Any], reason: str
) -> None:
    """A finding must not look fixed because its package was not audited again."""

    result, _, outputs = _run_step(
        tmp_path,
        _AUTOFIX_STEP,
        _report(_package("a", "1", _FIX_1)),
        after,
    )

    assert result.returncode != 0
    assert reason in result.stderr
    assert outputs == {}
