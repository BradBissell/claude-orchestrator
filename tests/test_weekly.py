"""`ephor audit --weekly`: factory metrics folded out of the event log."""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest

from ephor import board, eventlog, weekly
from ephor.cli import main
from ephor.eventlog import Event, EventKind
from ephor.review_findings import Finding

NOW = datetime(2026, 11, 19, 12, 0, tzinfo=UTC)  # Thursday of 2026-W47

BOARD = board.parse(
    {
        "board": {
            "projects": ["DR"],
            "columns": [
                "To Do",
                "In Progress",
                {"name": "Review", "statuses": ["Peer Review"]},
                "Done",
            ],
        }
    }
).board

_CATEGORY = {"To Do": "new", "In Progress": "indeterminate", "Peer Review": "indeterminate"}
_LANE = {"To Do": "To Do", "In Progress": "In Progress", "Peer Review": "Review", "Done": "Done"}
_INDEX = {"To Do": 0, "In Progress": 1, "Peer Review": 2, "Done": 3}


@pytest.fixture(autouse=True)
def _utc(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Weeks are local-time ISO weeks; pin local time so the buckets are the test's."""
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def _at(day: int, hour: int = 12, minute: int = 0) -> str:
    return datetime(2026, 11, day, hour, minute, tzinfo=UTC).isoformat()


def _move(ticket: str, at: str, frm: str, to: str, *, seq: int | None = None) -> Event:
    extra: dict[str, Any] = {
        "from_status": frm,
        "to_status": to,
        "appeared": not frm,
        "from_category": _CATEGORY.get(frm, "done" if frm == "Done" else ""),
        "to_category": _CATEGORY.get(to, "done"),
        "from_lane": _LANE.get(frm, ""),
        "to_lane": _LANE[to],
        "from_lane_index": _INDEX.get(frm, -1),
        "to_lane_index": _INDEX[to],
        **({"seq": seq} if seq is not None else {}),
    }
    return Event(EventKind.TICKET_TRANSITIONED, at, ticket=ticket, extra=extra)


def _status(sid: str, at: str, frm: str, to: str, ticket: str = "DR-1") -> Event:
    return Event(
        EventKind.STATUS_CHANGED, at, session_id=sid, ticket=ticket, detail=f"{frm} → {to}"
    )


def _events() -> list[Event]:
    return [
        # Out of the window entirely.
        _move("DR-9", "2026-10-01T12:00:00+00:00", "In Progress", "Done"),
        # DR-1: a full cycle in W46, with one review bounce.
        _move("DR-1", _at(9, 10), "", "To Do"),
        _move("DR-1", _at(10, 12), "To Do", "In Progress"),
        Event(EventKind.SESSION_STARTED, _at(10, 12, 5), session_id="s1", ticket="DR-1"),
        _status("s1", _at(10, 13), "WORKING", "WAITING_PERMISSION"),
        _status("s1", _at(10, 13, 10), "WAITING_PERMISSION", "WORKING"),
        _move("DR-1", _at(11, 12), "In Progress", "Peer Review"),
        Event(
            EventKind.FLOW_CREATED,
            _at(11, 12, 1),
            ticket="DR-1",
            extra={"run_id": "DR-1.review.10-1", "state": "awaiting_confirm"},
        ),
        Event(
            EventKind.FLOW_APPROVED,
            _at(11, 12, 21),
            ticket="DR-1",
            extra={"run_id": "DR-1.review.10-1", "state": "claimed"},
        ),
        _move("DR-1", _at(11, 18), "Peer Review", "In Progress"),
        _status("s1", _at(12, 9), "WORKING", "WAITING_ANSWER"),
        Event(EventKind.SESSION_ENDED, _at(12, 9, 30), session_id="s1"),
        _move("DR-1", _at(12, 12), "In Progress", "Peer Review"),
        # The same merge, seen by the dashboard and by the tick.
        Event(
            EventKind.PR_STATE_CHANGED, _at(13, 11), session_id="s1", detail="#12: OPEN → MERGED"
        ),
        Event(
            EventKind.PR_STATE_CHANGED,
            _at(13, 11, 1),
            ticket="DR-1",
            detail="#12: OPEN → MERGED",
            extra={"source": "flows"},
        ),
        _move("DR-1", _at(13, 12), "Peer Review", "Done"),
        # DR-2: already in progress when it came into view; done in W47.
        _move("DR-2", _at(16, 9), "", "In Progress"),
        Event(
            EventKind.PR_STATE_CHANGED, _at(17, 10), session_id="s2", detail="#20: OPEN → CLOSED"
        ),
        Event(
            EventKind.CLOSE_REASON,
            _at(17, 11),
            ticket="DR-2",
            extra={"reason": "abandoned", "pr": 0},
        ),
        Event(
            EventKind.CLOSE_REASON,
            _at(17, 12),
            ticket="DR-2",
            extra={"reason": "superseded", "pr": 20},
        ),
        _move("DR-2", _at(17, 12), "In Progress", "Done"),
        # DR-3: a PR closed with nothing recorded.
        Event(EventKind.PR_STATE_CHANGED, _at(18, 10), ticket="DR-3", detail="#30: OPEN → CLOSED"),
        # DR-4: an unanswered confirmation is not a latency.
        Event(
            EventKind.FLOW_CREATED,
            _at(18, 10),
            ticket="DR-4",
            extra={"run_id": "DR-4.review.10-1", "state": "awaiting_confirm"},
        ),
        Event(
            EventKind.FLOW_EXPIRED,
            _at(19, 10),
            ticket="DR-4",
            extra={"run_id": "DR-4.review.10-1", "state": "expired"},
        ),
    ]


def _report(**kw: Any) -> weekly.Report:
    finding = Finding(finding_id="f", ts=_at(17), reviewer="sec", model="m", label="issue")
    return weekly.compute(
        _events(),
        now=NOW,
        weeks=2,
        board=BOARD,
        work_sessions={"DR-2": ["s2"]},
        session_costs={"DR-1": [(datetime(2026, 11, 10, 12, 5, tzinfo=UTC), 4.0)]},
        findings=[finding, Finding(finding_id="old", ts="2026-01-01T00:00:00Z")],
        **kw,
    )


def test_percentile_is_nearest_rank() -> None:
    assert weekly.percentile([], 0.5) is None
    assert weekly.percentile([5.0], 0.85) == 5.0
    assert weekly.percentile([1.0, 2.0, 3.0], 0.5) == 2.0
    assert weekly.percentile([1.0, 2.0, 3.0], 0.85) == 3.0
    assert weekly.percentile([float(n) for n in range(1, 21)], 0.85) == 17.0


def test_weeks_are_iso_weeks_with_the_current_one_partial() -> None:
    report = _report()
    assert [w.label for w in report.weeks] == ["2026-W46", "2026-W47"]
    assert [w.partial for w in report.weeks] == [False, True]


def test_throughput_lead_time_and_rework() -> None:
    w46, w47 = _report().weeks
    assert w46.done == ["DR-1"]
    # Lead time from its first move into progress (Nov 10 12:00) to Done.
    assert w46.lead_sec == [3 * 86400.0]
    assert (w46.backward_moves, w46.done_with_rework, len(w46.rework_tickets)) == (1, 1, 1)
    # DR-2 has no observed start: counted, but no lead time — not a zero.
    assert w47.done == ["DR-2"] and w47.lead_sec == [] and w47.no_start == 1


def test_human_wait_is_session_waits_plus_confirm_latency() -> None:
    w46, w47 = _report().weeks
    # 10m permission + 20m confirm. The 30m answer the session ended in
    # was never given: it is not a wait on the human.
    assert w46.human_wait_min == [pytest.approx(30.0)]
    assert w46.confirm_sec == [1200.0]
    assert w47.human_wait_min == [0.0]
    # The expired DR-4 confirmation is not a latency.
    assert w47.confirm_sec == []


def test_a_dashboard_restart_does_not_stretch_a_wait_across_the_gap() -> None:
    events = [
        Event(EventKind.SESSION_STARTED, _at(16, 9), session_id="s9", ticket="DR-1"),
        _status("s9", _at(16, 10), "WORKING", "WAITING_ANSWER"),
        # The dashboard closes; the answer comes; it reopens at 15:00.
        Event(EventKind.SESSION_STARTED, _at(16, 15), session_id="s9", ticket="DR-1"),
        _status("s9", _at(16, 16), "WORKING", "IDLE"),
        # Seen continuously this time: ten minutes.
        _status("s9", _at(16, 17), "IDLE", "WAITING_PERMISSION"),
        _status("s9", _at(16, 17, 10), "WAITING_PERMISSION", "WORKING"),
    ]
    spells = weekly.session_waits(events, {"s9": "DR-1"}, NOW)
    assert [(w.kind, w.seconds) for w in spells] == [("WAITING_PERMISSION", 600.0)]


def test_agent_success_dedupes_and_buckets_close_reasons() -> None:
    report = _report()
    w46, w47 = report.weeks
    assert (w46.merged, w46.closed, w46.success_rate) == (1, 0, 1.0)
    assert (w47.merged, w47.closed, w47.success_rate) == (0, 2, 0.0)
    # The PR-specific reason beats the ticket-wide one; nothing recorded is "unrecorded".
    assert report.close_reasons == {"superseded": 1, "unrecorded": 1}
    # Superseded is not the agent's output; unrecorded may be.
    assert (w47.closed_agent, w47.agent_success_rate) == (1, 0.0)
    assert any("on_pr" in n for n in report.notes)


def test_cost_lane_cycle_time_and_findings() -> None:
    report = _report()
    w46, w47 = report.weeks
    assert w46.cost_per_done == [4.0]
    assert w47.cost_per_done == []  # no cost data: left out, not free
    assert list(report.lanes) == ["In Progress", "Review"]
    assert sorted(report.lanes["In Progress"]) == [18 * 3600.0, 86400.0]
    assert sorted(report.lanes["Review"]) == [6 * 3600.0, 86400.0]
    assert w47.findings.findings == 1 and w46.findings.findings == 0
    assert list(report.reviewers) == ["sec · m"]


def test_json_shape_carries_n_with_every_figure() -> None:
    data = _report().to_dict()
    w46 = data["weeks"][0]
    assert w46["lead_time_sec"] == {
        "n": 1,
        "p50": 259200.0,
        "p85": 259200.0,
        "no_observed_start": 0,
        "estimated_start": 0,
    }
    assert w46["agent_success"] == {
        "merged": 1,
        "closed_unmerged": 0,
        "n": 1,
        "rate": 1.0,
        "closed_agent_output_or_unrecorded": 0,
        "agent_output_n": 1,
        "agent_output_rate": 1.0,
    }
    assert data["total"]["done"]["n"] == 2
    assert data["cost_note"].endswith("not a bill")
    json.dumps(data)


def test_a_ticket_that_appears_in_progress_starts_at_jiras_date() -> None:
    appeared = _move("DR-6", _at(17), "", "In Progress")
    assert appeared.extra is not None
    appeared.extra["entered_at"] = _at(16, 12)
    events = [
        appeared,
        _move("DR-6", _at(18, 12), "In Progress", "Done"),
        # A ticket's time in Done is not cycle time.
        Event(
            EventKind.TICKET_TRANSITIONED,
            _at(19, 6),
            ticket="DR-6",
            extra={"from_status": "Done", "to_status": "Closed", "to_category": "done"},
        ),
    ]
    report = weekly.compute(events, now=NOW, weeks=1, board=BOARD)
    (week,) = report.weeks
    assert week.lead_sec == [2 * 86400.0]
    assert (week.estimated_start, week.no_start) == (1, 0)
    assert any("status-category change date" in n for n in report.notes)
    assert "Done" not in report.lanes


def test_old_lines_without_categories_fall_back_on_the_board() -> None:
    # As the tick wrote them before categories and lanes were logged — and
    # one older still, with only the detail string.
    old = [
        Event(
            EventKind.TICKET_TRANSITIONED,
            _at(16),
            ticket="DR-5",
            detail="To Do → In Progress",
            extra={"from_status": "To Do", "to_status": "In Progress", "seq": 1},
        ),
        Event(EventKind.TICKET_TRANSITIONED, _at(17), ticket="DR-5", detail="In Progress → Done"),
    ]
    report = weekly.compute(old, now=NOW, weeks=1, board=BOARD)
    (week,) = report.weeks
    assert week.done == ["DR-5"] and week.lead_sec == [86400.0]


def test_an_empty_tape_says_why_it_is_empty() -> None:
    report = weekly.compute([], now=NOW, weeks=1)
    assert report.total.done == []
    assert any("no ticket_transitioned lines" in n for n in report.notes)


def test_a_move_relogged_after_a_failed_snapshot_save_counts_once() -> None:
    # The tick logs moves before saving the snapshot; a failed save makes
    # the next tick log the same moves (same seq) again.
    events = [
        _move("DR-1", _at(16, 9), "To Do", "In Progress", seq=1),
        _move("DR-1", _at(16, 9, 5), "To Do", "In Progress", seq=1),
        _move("DR-1", _at(17, 9), "In Progress", "Done", seq=2),
        _move("DR-1", _at(17, 9, 5), "In Progress", "Done", seq=2),
    ]
    report = weekly.compute(events, now=NOW, weeks=1, board=BOARD)
    (week,) = report.weeks
    assert week.done == ["DR-1"]
    assert week.lead_sec == [86400.0]
    assert report.lanes == {"In Progress": [86400.0]}


def test_a_ticketless_dashboard_merge_and_the_ticks_are_one_outcome() -> None:
    events = [
        # A session never bound to a ticket: the dashboard's line has none.
        Event(EventKind.PR_STATE_CHANGED, _at(17), session_id="sx", detail="#5: OPEN → MERGED"),
        Event(
            EventKind.PR_STATE_CHANGED, _at(17, 12, 1), ticket="DR-1", detail="#5: OPEN → MERGED"
        ),
        # Re-logged by the tick after a failed snapshot save.
        Event(
            EventKind.PR_STATE_CHANGED, _at(17, 12, 2), ticket="DR-1", detail="#5: OPEN → MERGED"
        ),
    ]
    outcomes = weekly.pr_outcomes(events, {})
    assert [(o.ticket, o.number, o.state) for o in outcomes] == [("DR-1", 5, "MERGED")]


_LANES_BOARD = board.parse(
    {
        "board": {
            "projects": ["DR"],
            "columns": [
                "To Do",
                {"name": "In Progress", "statuses": ["In Progress", "In Dev"]},
                "Done",
            ],
        }
    }
).board


def _lane_move(ticket: str, at: str, frm: str, to: str, lanes: tuple[str, str]) -> Event:
    order = ["To Do", "In Progress", "Done"]
    category = {"To Do": "new", "Done": "done"}
    return Event(
        EventKind.TICKET_TRANSITIONED,
        at,
        ticket=ticket,
        extra={
            "from_status": frm,
            "to_status": to,
            "appeared": False,
            "from_category": category.get(frm, "indeterminate"),
            "to_category": category.get(to, "indeterminate"),
            "from_lane": lanes[0],
            "to_lane": lanes[1],
            "from_lane_index": order.index(lanes[0]),
            "to_lane_index": order.index(lanes[1]),
        },
    )


def test_a_status_change_inside_a_lane_does_not_split_the_visit() -> None:
    events = [
        _lane_move("DR-2", _at(16, 0), "To Do", "In Progress", ("To Do", "In Progress")),
        _lane_move("DR-2", _at(17, 0), "In Progress", "In Dev", ("In Progress", "In Progress")),
        _lane_move("DR-2", _at(18, 0), "In Dev", "Done", ("In Progress", "Done")),
    ]
    report = weekly.compute(events, now=NOW, weeks=1, board=_LANES_BOARD)
    assert report.lanes == {"In Progress": [2 * 86400.0]}


def test_leaving_the_board_ends_the_visit_and_the_cycle() -> None:
    back = _move("DR-8", _at(17), "", "In Progress")
    assert back.extra is not None
    back.extra["entered_at"] = _at(16, 12)
    events = [
        _move("DR-8", _at(10), "To Do", "In Progress"),
        # Off the board (reassigned) for a week, then back: what happened in
        # between was not seen.
        back,
        _move("DR-8", _at(18, 12), "In Progress", "Done"),
    ]
    report = weekly.compute(events, now=NOW, weeks=1, board=BOARD)
    (week,) = report.weeks
    # No In Progress visit has both ends seen.
    assert "In Progress" not in report.lanes
    # The cycle restarts at the reappearance, at Jira's date for it.
    assert week.lead_sec == [2 * 86400.0] and week.estimated_start == 1


def test_a_reopened_tickets_second_cycle_does_not_recount_the_first_cycles_waits() -> None:
    events = [
        Event(EventKind.SESSION_STARTED, _at(16, 0), session_id="s1", ticket="DR-3"),
        _move("DR-3", _at(16, 1), "To Do", "In Progress"),
        _status("s1", _at(16, 2), "WORKING", "WAITING_ANSWER", ticket="DR-3"),
        _status("s1", _at(16, 5), "WAITING_ANSWER", "WORKING", ticket="DR-3"),
        _move("DR-3", _at(16, 6), "In Progress", "Done"),
        # Reopened into a done-category status, then finished from review:
        # the second cycle's move into progress was never seen.
        Event(
            EventKind.TICKET_TRANSITIONED,
            _at(17, 6),
            ticket="DR-3",
            extra={
                "from_status": "Done",
                "to_status": "Reopened",
                "appeared": False,
                "from_category": "done",
                "to_category": "done",
            },
        ),
        _move("DR-3", _at(18, 6), "Peer Review", "Done"),
    ]
    (week,) = weekly.compute(events, now=NOW, weeks=1, board=BOARD).weeks
    assert week.done == ["DR-3", "DR-3"]
    assert week.human_wait_min == [180.0, 0.0]


def test_a_done_ticket_is_charged_only_the_sessions_of_its_own_cycle() -> None:
    events = [
        _move("DR-3", _at(16, 1), "To Do", "In Progress"),
        _move("DR-3", _at(16, 6), "In Progress", "Done"),
        _move("DR-3", _at(17, 6), "Done", "In Progress"),
        _move("DR-3", _at(18, 6), "In Progress", "Done"),
    ]
    sessions: list[weekly.SessionCost] = [
        # Launched before the ticket was moved: still this cycle's work.
        (datetime(2026, 11, 16, 0, 30, tzinfo=UTC), 1.0),
        (datetime(2026, 11, 17, 7, tzinfo=UTC), 2.0),
        # In flight after the last Done: nobody's cycle yet.
        (datetime(2026, 11, 18, 9, tzinfo=UTC), 40.0),
        (None, 8.0),
    ]
    report = weekly.compute(events, now=NOW, weeks=1, board=BOARD, session_costs={"DR-3": sessions})
    (week,) = report.weeks
    assert week.cost_per_done == [1.0, 2.0]
    assert any("no start time" in n for n in report.notes)


def test_a_wait_left_open_for_days_is_capped_and_counted() -> None:
    events = [
        _move("DR-1", _at(16, 9), "To Do", "In Progress"),
        Event(EventKind.SESSION_STARTED, _at(16, 9), session_id="s1", ticket="DR-1"),
        # Left at a question from Monday evening to Wednesday morning.
        _status("s1", _at(16, 18), "WORKING", "WAITING_ANSWER"),
        _status("s1", _at(18, 9), "WAITING_ANSWER", "WORKING"),
        _status("s1", _at(18, 10), "WORKING", "WAITING_PERMISSION"),
        _status("s1", _at(18, 10, 15), "WAITING_PERMISSION", "WORKING"),
        _move("DR-1", _at(18, 12), "In Progress", "Done"),
    ]
    report = weekly.compute(events, now=NOW, weeks=1, board=BOARD)
    (week,) = report.weeks
    assert week.human_wait_min == [8 * 60.0 + 15.0]
    assert report.waits_capped == 1
    assert any("1 session wait(s) longer than 8h" in n for n in report.notes)
    uncapped = weekly.compute(events, now=NOW, weeks=1, board=BOARD, wait_cap_sec=None)
    assert uncapped.weeks[0].human_wait_min == [39 * 60.0 + 15.0]
    assert uncapped.waits_capped == 0


def test_a_wait_that_ends_with_the_session_dying_is_not_a_wait() -> None:
    events = [
        Event(EventKind.SESSION_STARTED, _at(16, 9), session_id="s1", ticket="DR-1"),
        _status("s1", _at(16, 10), "WORKING", "WAITING_PERMISSION"),
        _status("s1", _at(16, 11), "WAITING_PERMISSION", "DEAD"),
        Event(EventKind.SESSION_STARTED, _at(16, 12), session_id="s2", ticket="DR-1"),
        _status("s2", _at(16, 13), "WORKING", "WAITING_ANSWER"),
        Event(EventKind.SESSION_ENDED, _at(16, 14), session_id="s2"),
    ]
    assert weekly.session_waits(events, {"s1": "DR-1", "s2": "DR-1"}, NOW) == []


def test_unmatched_dispositions_are_counted_not_dropped() -> None:
    from ephor.review_findings import Unmatched

    report = _report(
        unmatched=[
            Unmatched(ts=_at(17), reviewer="octocat", model="human", disposition="fixed"),
            Unmatched(ts=_at(17), reviewer="octocat", model="human", disposition="wrong"),
            Unmatched(ts="2026-01-01T00:00:00Z", reviewer="bot", disposition="fixed"),
        ]
    )
    assert report.unmatched == {"octocat · human": 2}
    assert report.to_dict()["review_findings"]["unmatched_dispositions"] == {"octocat · human": 2}
    assert any("2 review disposition(s) have no finding line" in n for n in report.notes)
    # Nothing writes submitted/edited yet, and the report says so.
    assert any("nothing writes them yet" in n for n in report.notes)


def test_tickets_that_leave_the_board_before_done_are_noted() -> None:
    events = [
        _move("DR-7", _at(16), "To Do", "In Progress"),
        _move("DR-8", _at(16), "To Do", "In Progress"),
        _move("DR-9", _at(16), "In Progress", "Done"),
    ]
    report = weekly.compute(events, now=NOW, weeks=1, board=BOARD, on_board={"DR-8"})
    assert any(
        "1 ticket(s) moved in this window left the board before Done (DR-7)" in n
        for n in report.notes
    )
    # Not known what is on the board: nothing is claimed.
    unknown = weekly.compute(events, now=NOW, weeks=1, board=BOARD)
    assert not any("left the board" in n for n in unknown.notes)


def test_a_log_that_starts_inside_the_window_is_noted() -> None:
    events = [_move("DR-1", _at(18), "To Do", "In Progress")]
    report = weekly.compute(events, now=NOW, weeks=2, board=BOARD)
    assert any("oldest event read" in n for n in report.notes)
    full = weekly.compute(
        [_move("DR-1", "2026-10-01T12:00:00+00:00", "To Do", "In Progress"), *events],
        now=NOW,
        weeks=2,
        board=BOARD,
    )
    assert not any("oldest event read" in n for n in full.notes)


# --- the CLI ---------------------------------------------------------------------


def _shifted(events: list[Event]) -> list[Event]:
    """The fixture moved by whole weeks so its "now" week is the one before the real clock's.

    The CLI reads the real clock. Whole weeks keep every weekday (so every
    bucket) where the fixture put it, and landing a week back keeps every
    line in the past whatever day the suite runs on.
    """
    from dataclasses import replace
    from datetime import timedelta

    real = datetime.now(UTC).date()
    real_monday = real - timedelta(days=real.weekday())
    fixture_monday = NOW.date() - timedelta(days=NOW.weekday())
    offset = timedelta(weeks=(real_monday - fixture_monday).days // 7 - 1)
    return [replace(e, at=(datetime.fromisoformat(e.at) + offset).isoformat()) for e in events]


def _write_log(events: list[Event]) -> None:
    path = eventlog.log_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w") as handle:
        for event in events:
            handle.write(
                json.dumps(
                    {
                        "kind": str(event.kind),
                        "at": event.at,
                        "session_id": event.session_id,
                        "ticket": event.ticket,
                        "detail": event.detail,
                        **({"extra": event.extra} if event.extra else {}),
                    }
                )
                + "\n"
            )


def test_audit_weekly_json(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("EPHOR_TRANSCRIPT_ROOT", str(tmp_path / "transcripts"))
    _write_log(_shifted(_events()))
    assert main(["audit", "--weekly", "--weeks", "3", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert len(data["weeks"]) == 3
    # Without a board.toml the report still reads the logged categories.
    assert data["total"]["done"]["tickets"] == ["DR-1", "DR-2"]


def test_audit_weekly_text(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("EPHOR_TRANSCRIPT_ROOT", str(tmp_path / "transcripts"))
    _write_log(_shifted(_events()))
    assert main(["audit", "--weekly"]) == 0
    out = capsys.readouterr().out
    for label in (
        "Done tickets",
        "lead time",
        "human wait",
        "agent success",
        "equiv $ / Done (its cycle)",
    ):
        assert label in out
    assert "not a bill" in out
    assert main(["audit", "--weekly", "--weeks", "0"]) == 2
    assert main(["audit", "--weekly", "--wait-cap", "soon"]) == 2
    assert main(["audit", "--weekly", "--wait-cap", "off"]) == 0


def test_audit_weekly_charges_each_done_its_own_cycles_sessions(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    from ephor import audit

    monkeypatch.setenv("EPHOR_TRANSCRIPT_ROOT", str(tmp_path / "transcripts"))
    events = _shifted(
        [
            _move("DR-3", _at(16, 1), "To Do", "In Progress"),
            Event(EventKind.SESSION_STARTED, _at(16, 2), session_id="a", ticket="DR-3"),
            _move("DR-3", _at(16, 6), "In Progress", "Done"),
            _move("DR-3", _at(17, 6), "Done", "In Progress"),
            Event(EventKind.SESSION_STARTED, _at(17, 7), session_id="b", ticket="DR-3"),
            _move("DR-3", _at(18, 6), "In Progress", "Done"),
        ]
    )
    _write_log(events)
    for sid, started, cost in (("a", events[1].at, 1.0), ("b", events[4].at, 2.0)):
        audit.record(
            audit.SessionAudit(session_id=sid, ticket="DR-3", equiv_cost_usd=cost, first_at=started)
        )
    assert main(["audit", "--weekly", "--weeks", "2", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    cost = data["total"]["equiv_cost_usd_per_done"]
    # Each Done is charged its own cycle's session, not the ticket's $3 total.
    assert (cost["n"], cost["p50"], cost["p85"]) == (2, 1.0, 2.0)


@pytest.mark.parametrize(
    "argv",
    [["audit", "--json"], ["audit", "--weeks", "2"], ["audit", "--wait-cap", "4h"]],
)
def test_weekly_only_flags_without_weekly_are_an_error(
    argv: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(argv) == 2
    assert "only apply with --weekly" in capsys.readouterr().err


def test_close_reason_is_recorded_in_the_log(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["work", "close-reason", "dr-7", "superseded", "--pr", "41"]) == 0
    (event,) = eventlog.read()
    assert event.kind is EventKind.CLOSE_REASON and event.ticket == "DR-7"
    assert event.extra == {"reason": "superseded", "pr": 41}
    assert "PR #41" in capsys.readouterr().out
    assert main(["work", "close-reason", "nonsense", "abandoned"]) == 2
    with pytest.raises(SystemExit):
        main(["work", "close-reason", "DR-7", "bored"])
    # `ephor work` and `--prune` are unchanged.
    assert main(["work", "--prune"]) == 0
