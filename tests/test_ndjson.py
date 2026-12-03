"""Agent-appended NDJSON: a hostile line costs one line, never the reader."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ephor import eventlog, ndjson, review_findings

DEEP = "[" * 100_000 + "]" * 100_000  # > 64 KiB, and deep enough to overflow the decoder


def test_objects_skips_long_and_non_object_lines(tmp_path: Path) -> None:
    path = tmp_path / "x.ndjson"
    lines = ['{"n": 1}', DEEP, "[1]", "not json", "", '{"n": 2}']
    path.write_text("\n".join(lines) + "\n")
    assert len(DEEP) > ndjson.MAX_LINE_BYTES
    assert list(ndjson.objects(path)) == [{"n": 1}, None, None, None, {"n": 2}]


def test_objects_skips_a_line_too_deep_to_decode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under 64 KiB can still be too deep: Python before 3.13 stops near 1000 levels."""
    path = tmp_path / "x.ndjson"
    path.write_text('{"deep": 1}\n{"n": 2}\n')
    real = json.loads

    def loads(text: str) -> object:
        if "deep" in text:
            raise RecursionError("maximum recursion depth exceeded")
        return real(text)

    monkeypatch.setattr(ndjson.json, "loads", loads)
    assert list(ndjson.objects(path)) == [None, {"n": 2}]


def test_a_line_exactly_at_the_limit_is_read(tmp_path: Path) -> None:
    path = tmp_path / "x.ndjson"
    pad = "x" * (ndjson.MAX_LINE_BYTES - len('{"p":""}'))
    path.write_text(f'{{"p":"{pad}"}}\n{{"p":"{pad}x"}}\n{{"n":3}}')
    assert [d and len(d.get("p", "")) for d in ndjson.objects(path)] == [len(pad), None, 0]


def _event_line(detail: str) -> str:
    return json.dumps(
        {"kind": "session_started", "at": "2026-11-21T00:00:00+00:00", "detail": detail}
    )


def test_eventlog_read_survives_a_deeply_nested_line() -> None:
    path = eventlog.log_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join([_event_line("before"), DEEP, _event_line("after")]) + "\n")
    assert [e.detail for e in eventlog.read()] == ["before", "after"]


def test_review_findings_read_survives_a_deeply_nested_line(tmp_path: Path) -> None:
    path = tmp_path / "findings.ndjson"
    good = json.dumps({"event": "finding", "finding_id": "f1", "repo": "r", "pr": 1})
    path.write_text("\n".join([DEEP, good]) + "\n")
    log = review_findings.read(path)
    assert [f.finding_id for f in log.findings] == ["f1"]
    assert log.malformed == 1
