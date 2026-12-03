"""Agent-written text reaches the terminal inert: no escapes, no Rich markup."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from ephor import cli, eventlog, review_findings, weekly
from ephor.cli import main

# Rich markup that crashes a render, one that makes a link, and terminal
# escapes: CSI colour, an OSC title change, an OSC 8 hyperlink, a C1 CSI.
HOSTILE = (
    "[/bold] [link=https://evil.example]click[/link] "
    "\x1b[31mred\x1b[0m \x1b]0;pwned\x07 \x1b]8;;https://evil.example\x1b\\x\x1b]8;;\x1b\\ \x9b2J"
)


@pytest.fixture(autouse=True)
def _wide(monkeypatch: pytest.MonkeyPatch) -> None:
    # Wide enough that no cell folds a marker across two lines.
    monkeypatch.setenv("COLUMNS", "500")


def _assert_inert(out: str) -> None:
    assert "\x1b" not in out and "\x07" not in out and "\x9b" not in out
    assert "[/bold]" in out
    assert "[link=https://evil.example]" in out


def test_log_detail_is_printed_inert(capsys: pytest.CaptureFixture[str]) -> None:
    eventlog.append(
        eventlog.EventKind.SESSION_STARTED, session_id="s1", ticket="DR-1", detail=HOSTILE
    )
    assert main(["log"]) == 0
    _assert_inert(capsys.readouterr().out)


def test_attention_project_name_is_printed_inert(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    sessions = tmp_path / "sessions"
    sessions.mkdir(exist_ok=True)
    now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    (sessions / "s1.json").write_text(
        json.dumps(
            {
                "schema_version": 4,
                "session_id": "s1",
                "cwd": "/tmp/x",
                "project_name": HOSTILE,
                "started_at": now,
                "status": "WAITING_PERMISSION",
                "last_event": "PermissionRequest",
                "last_event_time": now,
                "notification": {
                    "type": "permission",
                    "tool": HOSTILE,
                    "redacted_summary": HOSTILE,
                },
            }
        )
    )
    assert main(["attention"]) == 0
    _assert_inert(capsys.readouterr().out)


def test_weekly_report_names_are_printed_inert(capsys: pytest.CaptureFixture[str]) -> None:
    report = replace(
        weekly.compute([], now=datetime.now(UTC), weeks=1),
        lanes={HOSTILE: [60.0]},
        close_reasons={HOSTILE: 1},
        reviewers={HOSTILE: review_findings.FindingStats(findings=1)},
        unmatched={HOSTILE: 2},
        notes=[HOSTILE],
    )
    cli._print_weekly(report)  # must not raise on [/bold]
    _assert_inert(capsys.readouterr().out)


def test_findings_are_sanitized_when_read(tmp_path: Path) -> None:
    path = tmp_path / "findings.ndjson"
    path.write_text(
        json.dumps(
            {
                "event": "finding",
                "finding_id": "f1",
                "repo": "r",
                "pr": 1,
                "reviewer": "bot\x1b]0;pwned\x07\x9b2J",
                "label": "nit\x1b[31m",
            }
        )
        + "\n"
    )
    (finding,) = review_findings.read(path).findings
    assert "\x1b" not in finding.reviewer and "\x9b" not in finding.reviewer
    assert "\x07" not in finding.reviewer
    assert "\x1b" not in finding.label
