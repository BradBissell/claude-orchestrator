"""Everything waiting on you, best first.

ephor already notices each thing that needs a human: a session at a
permission prompt, a flow run awaiting confirmation, red CI, a ticket that
has sat in a lane too long. What it did not do is *order* them. A flat list
of twelve treats a question an agent asked an hour ago like a permission it
asked a second ago, and a red PR sitting in review — which blocks the very
review you are about to spend attention on — like an ageing ticket in To Do.

This module is the one ordering, used by ``ephor attention`` and by the
notifier's digest, so the phone and the terminal agree on what comes first.
The default order, and why:

1. **A PR in a review lane with red CI.** Reviewing it is wasted until it is
   green, and it holds the lane everything else queues behind.
2. **WAITING_ANSWER.** An agent stopped on a question it cannot answer
   itself; the longer it waits the more context it has to rebuild.
3. **Approval gates** — flow runs awaiting confirmation.
4. **WAITING_PERMISSION.** Stopped, but usually a one-key answer.
5. **ERROR**, then the work conditions the dashboard shows (red CI outside
   review, conflicts, changes requested).
6. **Tickets past ``alert_after``**, then **past ``warn_after``** in their
   lane.

Within a kind, the older item comes first, then the higher Jira priority.
A ticket's age in its lane is measured against that lane's own
``warn_after``, so a day in a lane that expects a week is younger than a
day in one that expects one. A session or run waiting on you is measured
on one common clock instead: a question has waited as long as it has,
whatever lane its ticket happens to sit in.

Reading is local and never blocks on the network: session state files, run
files and the flows snapshot. Red CI is only known for tickets the flows
tick looks PRs up for (an ``on_pr`` rule), and priority only once a tick has
run with this version's search fields — an item without either is still
listed, just without that signal.
"""

from __future__ import annotations

import re
import shlex
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any

from ephor.board import BoardSettings, Column
from ephor.constants import AgentStatus
from ephor.flows.runs import Run, RunState, age_sec, parse_iso
from ephor.flows.snapshot import Snapshot
from ephor.state.models import AgentState


class Kind(StrEnum):
    """Why something is waiting on you. Session-shaped kinds keep their status names."""

    CI_RED_REVIEW = "CI_RED_REVIEW"
    WAITING_ANSWER = "WAITING_ANSWER"
    AWAITING_CONFIRM = "AWAITING_CONFIRM"
    WAITING_PERMISSION = "WAITING_PERMISSION"
    ERROR = "ERROR"
    CI_FAILED = "CI_FAILED"
    CONFLICT = "CONFLICT"
    CHANGES_REQUESTED = "CHANGES_REQUESTED"
    AGEING_ALERT = "AGEING_ALERT"
    AGEING_WARN = "AGEING_WARN"
    REVIEW_REQUESTED = "REVIEW_REQUESTED"
    TICKET_DRIFT = "TICKET_DRIFT"


# Best first. A kind not listed (a reason a newer notifier invents) sorts last.
RANK_ORDER: tuple[str, ...] = tuple(Kind)

# Jira's default scheme, plus the names older and service-desk schemes use.
# Unknown or absent sorts as Medium: "if known" means it may only ever help an
# item up, never push an unprioritised one below everything.
_PRIORITY_RANK = {
    "blocker": 0,
    "highest": 0,
    "critical": 0,
    "high": 1,
    "major": 1,
    "medium": 2,
    "low": 3,
    "minor": 3,
    "lowest": 4,
    "trivial": 4,
}
_UNKNOWN_PRIORITY = 2

# The yardstick an age is measured against when its lane sets none.
DEFAULT_THRESHOLD_SEC = 3600.0

_REVIEW_LANE = re.compile(r"\breview\b|\bqa\b", re.IGNORECASE)


def rank_key(kind: str, *, age_ratio: float = 0.0, priority: str = "") -> tuple[int, float, int]:
    """The sort key everything waiting on you is ordered by (smaller is more urgent).

    ``age_ratio`` is the item's age over its lane's threshold (bigger is
    older, and sorts first); ``priority`` a Jira priority name. This is the
    single ranking :func:`rank` and the notifier's digest both use.
    """
    try:
        place = RANK_ORDER.index(kind)
    except ValueError:
        place = len(RANK_ORDER)
    return (
        place,
        -age_ratio,
        _PRIORITY_RANK.get(priority.strip().lower(), _UNKNOWN_PRIORITY),
    )


def is_review_lane(column: Column | None) -> bool:
    """True for a lane whose name or statuses say review or QA (``Peer Review``, ``QA``)."""
    if column is None:
        return False
    return any(_REVIEW_LANE.search(text) for text in (column.name, *column.statuses))


@dataclass(frozen=True)
class Item:
    """One thing waiting on you, and where to go to deal with it."""

    kind: str
    ticket: str
    reason: str
    age_sec: float | None = None
    threshold_sec: float = DEFAULT_THRESHOLD_SEC
    priority: str = ""
    # How to get there: a tmux pane, a URL, or an ephor command line.
    target_kind: str = ""  # "tmux" | "url" | "command" | ""
    target: str = ""
    session_id: str = ""
    run_id: str = ""

    @property
    def age_ratio(self) -> float:
        if self.age_sec is None:
            return 0.0
        return self.age_sec / max(self.threshold_sec, 1.0)

    @property
    def key(self) -> tuple[int, float, int]:
        return rank_key(self.kind, age_ratio=self.age_ratio, priority=self.priority)

    @property
    def jump(self) -> str:
        """A command line or URL that takes you to it."""
        if self.target_kind == "tmux" and self.target:
            return f"tmux switch-client -t {shlex.quote(self.target)}"
        return self.target

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "ticket": self.ticket,
            "reason": self.reason,
            "age_sec": self.age_sec,
            "age_ratio": round(self.age_ratio, 3),
            "priority": self.priority,
            "target_kind": self.target_kind,
            "target": self.target,
            "jump": self.jump,
            "session_id": self.session_id,
            "run_id": self.run_id,
        }


def rank(items: Iterable[Item]) -> list[Item]:
    """``items``, best first (:func:`rank_key`); ties keep their incoming order."""
    return sorted(items, key=lambda item: item.key)


def _lane_column(board: BoardSettings | None, status: str, category: str) -> Column | None:
    if board is None:
        return None
    lane = board.column_for(status, category)
    return next((c for c in board.columns if c.name == lane), None)


def collect(
    *,
    sessions: Iterable[AgentState],
    all_runs: Iterable[Run],
    snapshot: Snapshot | None,
    board: BoardSettings | None,
    now: datetime,
    session_ticket: Mapping[str, str] | None = None,
    browse_url: Any = None,
) -> list[Item]:
    """Everything waiting on you, ranked. Pure: every source is passed in.

    ``session_ticket`` (session id -> ticket) fills in sessions whose state
    file does not name one; ``browse_url(key)`` makes a Jira link for an
    ageing ticket with no PR to point at.
    """
    tickets = snapshot.on_board() if snapshot is not None else {}
    found: list[Item] = []

    def priority_of(ticket: str) -> str:
        record = tickets.get(ticket)
        return record.priority if record is not None else ""

    waiting = {
        AgentStatus.WAITING_ANSWER: Kind.WAITING_ANSWER,
        AgentStatus.WAITING_PERMISSION: Kind.WAITING_PERMISSION,
        AgentStatus.ERROR: Kind.ERROR,
    }
    for agent in sessions:
        kind = waiting.get(agent.status)
        if kind is None:
            continue
        ticket = (agent.ticket or (session_ticket or {}).get(agent.session_id, "")).upper()
        where = agent.project_name or agent.cwd
        what = str(kind).replace("_", " ").lower()
        if agent.notification is not None and agent.notification.tool:
            what = f"{what} ({agent.notification.tool})"
        found.append(
            Item(
                kind=kind,
                ticket=ticket,
                reason=f"{what} — {where}",
                age_sec=age_sec(agent.last_event_time or agent.started_at, now),
                priority=priority_of(ticket),
                target_kind="tmux" if agent.tmux_pane else "",
                target=agent.tmux_pane or "",
                session_id=agent.session_id,
            )
        )

    for run in all_runs:
        if run.state is not RunState.AWAITING_CONFIRM:
            continue
        stale = " (stale)" if run.stale else ""
        found.append(
            Item(
                kind=Kind.AWAITING_CONFIRM,
                ticket=run.ticket,
                reason=f"flow {run.flow} awaiting confirmation: {run.label}{stale}",
                age_sec=age_sec(run.rearmed_at or run.created_at, now),
                priority=priority_of(run.ticket),
                target_kind="command",
                target=f"ephor flows approve {run.run_id}",
                run_id=run.run_id,
            )
        )

    listed = {item.ticket for item in found if item.ticket}
    for ticket, record in tickets.items():
        if record.is_done:
            continue
        column = _lane_column(board, record.status, record.status_category)
        entered = parse_iso(record.entered_at)
        in_status = (now - entered).total_seconds() if entered is not None else None
        threshold = (column.warn_after if column is not None else None) or DEFAULT_THRESHOLD_SEC
        prs = snapshot.prs.get(ticket, ()) if snapshot is not None else ()
        open_prs = [pr for pr in prs if pr.is_open]
        red = [pr for pr in open_prs if pr.ci == "fail"]
        if red and is_review_lane(column):
            pr = red[0]
            found.append(
                Item(
                    kind=Kind.CI_RED_REVIEW,
                    ticket=ticket,
                    reason=f"PR #{pr.number} has red CI in {column.name if column else 'review'}",
                    age_sec=in_status,
                    threshold_sec=threshold,
                    priority=record.priority,
                    target_kind="url" if pr.url else "",
                    target=pr.url,
                )
            )
            listed.add(ticket)
            continue
        if ticket in listed or column is None or in_status is None:
            # Something more pressing on this ticket is already listed: the
            # ageing is the symptom, that is the cause.
            continue
        estimated = "~" if record.entered_estimated else ""
        if column.alert_after and in_status >= column.alert_after:
            kind, limit = Kind.AGEING_ALERT, column.alert_after
        elif column.warn_after and in_status >= column.warn_after:
            kind, limit = Kind.AGEING_WARN, column.warn_after
        else:
            continue
        if open_prs and open_prs[0].url:
            target_kind, target = "url", open_prs[0].url
        else:
            link = browse_url(ticket) if browse_url is not None else ""
            target_kind, target = ("url", link) if link else ("command", f"ephor log {ticket}")
        found.append(
            Item(
                kind=kind,
                ticket=ticket,
                reason=f"{estimated}{_span(in_status)} in {column.name} "
                f"(past {_span(limit)}){'; flagged' if record.flagged else ''}",
                age_sec=in_status,
                threshold_sec=threshold,
                priority=record.priority,
                target_kind=target_kind,
                target=target,
            )
        )
    return rank(found)


def _span(seconds: float) -> str:
    if seconds >= 2 * 86400:
        return f"{seconds / 86400:.0f}d"
    if seconds >= 5400:
        return f"{seconds / 3600:.0f}h"
    return f"{seconds / 60:.0f}m"
