"""Reading the review skills' findings tape."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from ephor import review_findings as rf
from ephor.cli import main


def _line(**fields: Any) -> str:
    base: dict[str, Any] = {
        "ts": "2026-11-18T10:00:00Z",
        "event": "finding",
        "repo": "o/r",
        "pr": 812,
        "ticket": "dr-123",
        "label": "issue",
        "blocking": False,
        "reviewer": "security",
        "model": "claude-opus-5",
        "source": "review-pr",
        "path": "a.py",
        "line": 4,
    }
    base.update(fields)
    return json.dumps(base)


def _write(*lines: str) -> Path:
    path = rf.findings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n")
    return path


def test_findings_path_sits_beside_the_state_dir(monkeypatch: pytest.MonkeyPatch) -> None:
    from ephor.config import state_dir

    assert rf.findings_path() == state_dir().parent / "review-findings.ndjson"
    monkeypatch.setenv("EPHOR_REVIEW_FINDINGS", "/tmp/x.ndjson")
    assert rf.findings_path() == Path("/tmp/x.ndjson")


def test_an_absent_file_is_an_empty_log() -> None:
    log = rf.read()
    assert log.findings == () and not log.exists


def test_reading_tolerates_garbage_and_unknown_fields() -> None:
    _write(
        "not json",
        "[1, 2]",
        _line(finding_id="f1", brand_new_field={"x": 1}),
        _line(finding_id=""),  # no id: unusable
        _line(finding_id="f2", event="something_newer"),  # another writer's business
        _line(finding_id="f1", label="nit"),  # a retried append: first line wins
        _line(finding_id="f1", event="disposition", disposition="fixed"),
        _line(finding_id="f1", event="disposition", disposition="exploded"),
        _line(finding_id="ghost", event="disposition", disposition="wrong"),
    )
    log = rf.read()
    (finding,) = log.findings
    assert finding.finding_id == "f1" and finding.label == "issue"
    assert finding.ticket == "DR-123" and finding.pr == 812 and finding.line == 4
    assert finding.resolution == "fixed"
    # "not json", "[1, 2]", the id-less line, and the unknown disposition.
    assert log.malformed == 4
    assert log.orphans == 1


def test_resolution_and_gate_are_tracked_separately_latest_wins() -> None:
    _write(
        _line(finding_id="f1"),
        _line(finding_id="f1", event="disposition", disposition="dismissed"),
        _line(finding_id="f1", event="disposition", disposition="submitted"),
        _line(finding_id="f1", event="disposition", disposition="fixed"),
        # A disposition that omits repo/pr still finds an unambiguous finding.
        json.dumps({"event": "disposition", "finding_id": "f1", "disposition": "edited"}),
    )
    (finding,) = rf.read().findings
    assert (finding.resolution, finding.gate) == ("fixed", "edited")


def test_the_same_id_on_two_prs_is_two_findings() -> None:
    _write(
        _line(finding_id="f1", pr=1),
        _line(finding_id="f1", pr=2),
        json.dumps({"event": "disposition", "finding_id": "f1", "disposition": "fixed"}),
    )
    log = rf.read()
    assert len(log.findings) == 2
    # Ambiguous without its PR: counted as an orphan, applied to neither.
    assert log.orphans == 1
    assert all(f.resolution == "" for f in log.findings)


def test_stats_keep_their_denominators() -> None:
    _write(
        _line(finding_id="a", blocking=True),
        _line(finding_id="b"),
        _line(finding_id="c"),
        _line(finding_id="d", reviewer="style", model="claude-haiku-4-5", label="nit"),
        _line(finding_id="a", event="disposition", disposition="fixed"),
        _line(finding_id="b", event="disposition", disposition="dismissed"),
        _line(finding_id="c", event="disposition", disposition="wrong"),
        _line(finding_id="a", event="disposition", disposition="submitted"),
        _line(finding_id="b", event="disposition", disposition="edited"),
    )
    findings = rf.read().findings
    reviewers = rf.by_reviewer(findings)
    security = reviewers["security · claude-opus-5"]
    assert (security.findings, security.blocking, security.resolved, security.gated) == (3, 1, 3, 2)
    assert security.fixed_rate == pytest.approx(1 / 3)
    # Precision is wrong alone: dismissed means valid but not acted on.
    assert security.wrong_rate == pytest.approx(1 / 3)
    assert security.dismissed_rate == pytest.approx(1 / 3)
    assert security.submitted_unchanged_rate == pytest.approx(1 / 2)
    style = reviewers["style · claude-haiku-4-5"]
    # Nothing resolved yet: pending, not 0%.
    assert style.findings == 1 and style.fixed_rate is None and style.wrong_rate is None
    labels = rf.by_label(findings)
    assert list(labels) == ["issue", "nit"]
    assert labels["issue"].to_dict()["wrong_rate"] == pytest.approx(1 / 3)
    assert labels["issue"].to_dict()["dismissed_rate"] == pytest.approx(1 / 3)


def test_a_disposition_for_a_human_comment_is_kept_as_unmatched() -> None:
    _write(
        _line(finding_id="a"),
        _line(
            finding_id="h1",
            event="disposition",
            disposition="fixed",
            reviewer="octocat",
            model="human",
            ts="2026-11-17T10:00:00Z",
        ),
    )
    log = rf.read()
    assert log.orphans == 1
    (loose,) = log.unmatched
    assert (loose.reviewer_model, loose.disposition) == ("octocat · human", "fixed")


def test_doctor_names_the_findings_file(capsys: pytest.CaptureFixture[str]) -> None:
    main(["doctor"])
    out = capsys.readouterr().out
    assert "review findings" in out and "review-findings.ndjson" in out
    assert "not written yet" in out
    _write(_line(finding_id="a"), "garbage")
    main(["doctor"])
    assert "1 finding(s); 1 unreadable line(s)" in capsys.readouterr().out
