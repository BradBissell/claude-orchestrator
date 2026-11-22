"""Everything waiting on you, ranked: ephor.attention and `ephor attention`."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from ephor import attention, board
from ephor.attention import Kind
from ephor.cli import main
from ephor.flows import runs
from ephor.flows import snapshot as snap
from ephor.flows.runs import Run, RunState
from ephor.flows.snapshot import PrState, Snapshot, TicketState
from ephor.state.models import AgentState

NOW = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)

BOARD = board.parse(
    {
        "board": {
            "projects": ["DR"],
            "columns": [
                "To Do",
                {"name": "In Progress", "statuses": ["In Progress"], "warn_after": "1d"},
                {
                    "name": "Review",
                    "statuses": ["Peer Review"],
                    "warn_after": "1d",
                    "alert_after": "3d",
                },
                "Done",
            ],
        }
    }
).board


def _ago(**delta: float) -> str:
    return (NOW - timedelta(**delta)).isoformat()


def _agent(
    sid: str, status: str, *, ticket: str = "", minutes: float = 5, pane: str = ""
) -> AgentState:
    return AgentState.from_dict(
        {
            "session_id": sid,
            "cwd": "/w/repo",
            "project_name": "repo",
            "started_at": _ago(hours=5),
            "last_event_time": _ago(minutes=minutes),
            "status": status,
            "ticket": ticket,
            "tmux_pane": pane,
            "schema_version": 4,
        }
    )


def _run(ticket: str, *, minutes: float = 10, state: RunState = RunState.AWAITING_CONFIRM) -> Run:
    return Run(
        run_id=f"{ticket}.review.10-1",
        flow="review",
        ticket=ticket,
        trigger="on_enter",
        generation="10-1",
        state=state,
        created_at=_ago(minutes=minutes),
        updated_at=_ago(minutes=minutes),
        to_status="Peer Review",
    )


def _ticket(status: str, *, days: float, priority: str = "", **extra: Any) -> TicketState:
    category = "done" if status == "Done" else "indeterminate"
    return TicketState(
        status=status,
        status_id=status,
        status_category=category,
        entered_at=_ago(days=days),
        priority=priority,
        **extra,
    )


def _snapshot() -> Snapshot:
    return Snapshot(
        taken_at=NOW.isoformat(),
        tickets={
            "DR-1": _ticket("Peer Review", days=0.5),  # red CI in review
            "DR-2": _ticket("Peer Review", days=4),  # past alert_after
            "DR-3": _ticket("In Progress", days=2, priority="Highest"),  # past warn_after
            "DR-4": _ticket("In Progress", days=2, priority="Low"),  # past warn_after
            "DR-5": _ticket("In Progress", days=0.2),  # fine
            "DR-6": _ticket("Done", days=30),  # finished: never ageing
            "DR-7": _ticket("In Progress", days=5),  # ageing, but a session waits on it
            "DR-8": _ticket("In Progress", days=0.1),  # red CI, not in review
        },
        prs={
            "DR-1": (PrState(number=1, state="OPEN", url="https://gh/pr/1", ci="fail"),),
            "DR-2": (PrState(number=2, state="OPEN", url="https://gh/pr/2", ci="pass"),),
            "DR-8": (PrState(number=8, state="OPEN", url="https://gh/pr/8", ci="fail"),),
        },
    )


def _collect(**kw: Any) -> list[attention.Item]:
    return attention.collect(
        sessions=kw.pop(
            "sessions",
            [
                _agent("p1", "WAITING_PERMISSION", ticket="DR-9", minutes=30, pane="%3"),
                _agent("a1", "WAITING_ANSWER", minutes=1, pane="%4"),
                _agent("a2", "WAITING_ANSWER", ticket="DR-7", minutes=20),
                _agent("w1", "WORKING"),
                _agent("d1", "DEAD"),
            ],
        ),
        all_runs=kw.pop("all_runs", [_run("DR-10"), _run("DR-11", state=RunState.LAUNCHED)]),
        snapshot=kw.pop("snapshot", _snapshot()),
        board=kw.pop("board", BOARD),
        now=NOW,
        browse_url=lambda key: f"https://jira/browse/{key}",
        **kw,
    )


def test_the_default_rank_order() -> None:
    items = _collect()
    assert [(i.kind, i.ticket) for i in items] == [
        (Kind.CI_RED_REVIEW, "DR-1"),
        # Older first within a kind.
        (Kind.WAITING_ANSWER, "DR-7"),
        (Kind.WAITING_ANSWER, ""),
        (Kind.AWAITING_CONFIRM, "DR-10"),
        (Kind.WAITING_PERMISSION, "DR-9"),
        (Kind.AGEING_ALERT, "DR-2"),
        # Same age against the same lane: the higher priority first.
        (Kind.AGEING_WARN, "DR-3"),
        (Kind.AGEING_WARN, "DR-4"),
    ]


def test_each_item_says_where_to_go() -> None:
    by_ticket = {(i.kind, i.ticket): i for i in _collect()}
    assert by_ticket[(Kind.CI_RED_REVIEW, "DR-1")].jump == "https://gh/pr/1"
    assert by_ticket[(Kind.WAITING_PERMISSION, "DR-9")].jump == "tmux switch-client -t %3"
    assert (
        by_ticket[(Kind.AWAITING_CONFIRM, "DR-10")].jump == "ephor flows approve DR-10.review.10-1"
    )
    # An ageing ticket goes to its open PR, else its Jira page.
    assert by_ticket[(Kind.AGEING_ALERT, "DR-2")].jump == "https://gh/pr/2"
    assert by_ticket[(Kind.AGEING_WARN, "DR-3")].jump == "https://jira/browse/DR-3"
    assert "past 3d" in by_ticket[(Kind.AGEING_ALERT, "DR-2")].reason


def test_ageing_is_measured_against_the_lanes_own_threshold() -> None:
    lanes = board.parse(
        {
            "board": {
                "projects": ["DR"],
                "columns": [
                    {"name": "Slow", "statuses": ["Slow"], "warn_after": "7d"},
                    {"name": "Fast", "statuses": ["Fast"], "warn_after": "1d"},
                    "Done",
                ],
            }
        }
    ).board
    ages = Snapshot(
        taken_at=NOW.isoformat(),
        tickets={"DR-1": _ticket("Slow", days=10), "DR-2": _ticket("Fast", days=2)},
    )
    items = _collect(sessions=[], all_runs=[], snapshot=ages, board=lanes)
    # Ten days against seven is younger than two days against one.
    assert [i.ticket for i in items] == ["DR-2", "DR-1"]
    # No thresholds, no ageing.
    loose = board.parse({"board": {"projects": ["DR"], "columns": ["Slow", "Fast", "Done"]}}).board
    assert _collect(sessions=[], all_runs=[], snapshot=ages, board=loose) == []


def test_a_session_ticket_comes_from_the_work_records_when_its_file_has_none() -> None:
    items = _collect(
        sessions=[_agent("x", "WAITING_ANSWER")],
        all_runs=[],
        snapshot=None,
        session_ticket={"x": "dr-42"},
    )
    assert [(i.kind, i.ticket) for i in items] == [(Kind.WAITING_ANSWER, "DR-42")]


def test_rank_key_puts_unknown_kinds_last_and_known_priorities_first() -> None:
    assert attention.rank_key("CI_RED_REVIEW") < attention.rank_key("WAITING_ANSWER")
    assert attention.rank_key("WAITING_ANSWER") < attention.rank_key("NEW_THING")
    older = attention.rank_key("ERROR", age_ratio=2.0)
    assert older < attention.rank_key("ERROR", age_ratio=1.0)
    assert attention.rank_key("ERROR", priority="High") < attention.rank_key("ERROR")
    assert attention.rank_key("ERROR") < attention.rank_key("ERROR", priority="Lowest")


@pytest.mark.parametrize(
    ("name", "statuses", "expected"),
    [
        ("Review", ("in review",), True),
        ("Peer Review", ("peer review",), True),
        ("Testing", ("qa",), True),
        ("In Progress", ("in progress",), False),
        ("Reviewed-ish", ("done",), False),
    ],
)
def test_review_lanes_are_named_for_review_or_qa(
    name: str, statuses: tuple[str, ...], expected: bool
) -> None:
    assert attention.is_review_lane(board.Column(name, statuses)) is expected
    assert attention.is_review_lane(None) is False


def test_ephor_attention_cli(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["attention"]) == 0
    assert "nothing is waiting on you" in capsys.readouterr().out
    assert runs.create(_run("DR-10", minutes=0))
    assert main(["attention", "--json"]) == 0
    (item,) = json.loads(capsys.readouterr().out)
    assert item["kind"] == "AWAITING_CONFIRM" and item["ticket"] == "DR-10"
    assert item["jump"] == "ephor flows approve DR-10.review.10-1"
    assert main(["attention"]) == 0
    out = capsys.readouterr().out
    assert "awaiting confirm" in out and "DR-10" in out


def test_ephor_attention_reads_the_snapshot(capsys: pytest.CaptureFixture[str]) -> None:
    assert snap.save(
        Snapshot(
            taken_at=datetime.now(UTC).isoformat(),
            tickets={"DR-1": TicketState(status="Peer Review", status_id="10")},
            prs={"DR-1": (PrState(number=5, state="OPEN", url="https://gh/5", ci="fail"),)},
        )
    )
    assert main(["attention", "--json"]) == 0
    # No board.toml: the default lanes have no review lane, so red CI is not
    # "in review" — and nothing has an ageing threshold.
    assert json.loads(capsys.readouterr().out) == []
