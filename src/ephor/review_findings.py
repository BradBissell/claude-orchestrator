"""What the review agents said, and what became of each thing they said.

The review skills (``/review-pr``, ``/review-and-fix``, the
``/address-pr-comments`` pair) run a team of reviewer agents over a pull
request, and every finding they raise is acted on — fixed, dismissed, edited
into the human's review or thrown away — and then forgotten. That throws away
the one data set that could say whether a reviewer is any good: a reviewer
whose findings are mostly dismissed is noise, however confident it sounds.

So the skills append what happens to ``review-findings.ndjson`` beside the
rest of ephor's state, and this module reads it back. ephor never writes the
file; it is a reader of somebody else's tape, which shapes everything here:

* **Tolerant.** A malformed line, an unknown event, a field this version has
  never heard of — each is skipped or ignored, never an exception. The writer
  is a set of prompts edited independently of this code, and a reader that
  falls over on the first surprise reports nothing at all.
* **Two kinds of disposition.** A finding can be *resolved* (``fixed``,
  ``dismissed``, ``wrong`` — what the fixing agent or the human did about the
  code) and, separately, pass the human *gate* (``submitted``, ``edited``,
  ``discarded`` — what happened to it in the pending review the human
  submits). One finding often has both, so each is tracked on its own, the
  latest of each kind winning.
* **Rates carry their denominators.** ``fixed``, ``dismissed`` and ``wrong``
  are shares of the findings that were *resolved*, and ``submitted
  unchanged`` a share of those that reached the gate; a finding with no
  disposition yet is pending, not a vote either way. ``wrong`` alone is the
  precision proxy (lower is better): the share of what a reviewer said that
  was incorrect. ``dismissed`` is not — the writers' contract defines it as
  *valid but not acted on* (out of scope, deferred, declined) — so it is
  reported beside it, never folded in. Every rate is reported with its
  ``n``, because a 0% from two findings is not a 0% from two hundred.
* **Known gaps.** Nothing writes ``submitted`` or ``edited`` yet (the
  contract reserves them for ephor or a human), so "submitted as-is" stays
  empty until something does. The address-comments skills log dispositions
  for human and bot review comments that never had a ``finding`` line;
  those cannot be joined to a finding and are kept as *unmatched*
  (:attr:`FindingsLog.unmatched`), counted per reviewer, not dropped.

The line contract (one JSON object per line)::

    {"ts": "<ISO8601 UTC>", "event": "finding" | "disposition",
     "repo": "owner/name", "pr": 812, "ticket": "DR-123" | null,
     "finding_id": "<stable id>", "label": "issue|suggestion|question|nit|...",
     "blocking": true|false, "reviewer": "<role>", "model": "<model>",
     "source": "review-pr|review-and-fix|...|human",
     "path": "file" | null, "line": 42 | null,
     "disposition": "fixed|dismissed|wrong|submitted|edited|discarded",
     "note": "<optional>"}
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any

from ephor.config import state_dir
from ephor.flows import printable

FINDINGS_FILE = "review-findings.ndjson"
# An explicit path wins, for a writer configured somewhere other than the
# default state directory.
ENV_FINDINGS_PATH = "EPHOR_REVIEW_FINDINGS"

RESOLUTIONS = frozenset({"fixed", "dismissed", "wrong"})
GATES = frozenset({"submitted", "edited", "discarded"})
LABELS = ("issue", "suggestion", "question", "nit", "praise", "thought", "todo", "chore")


def findings_path() -> Path:
    """``$XDG_STATE_HOME/ephor/review-findings.ndjson`` (beside the session state dir)."""
    raw = os.environ.get(ENV_FINDINGS_PATH)
    if raw:
        return Path(raw).expanduser()
    return state_dir().parent / FINDINGS_FILE


@dataclass(frozen=True)
class Finding:
    """One finding, folded together with the latest disposition of each kind."""

    finding_id: str
    ts: str = ""
    repo: str = ""
    pr: int | None = None
    ticket: str = ""
    label: str = ""
    blocking: bool = False
    reviewer: str = ""
    model: str = ""
    source: str = ""
    path: str = ""
    line: int | None = None
    resolution: str = ""  # fixed | dismissed | wrong | "" (not yet)
    resolved_at: str = ""
    gate: str = ""  # submitted | edited | discarded | "" (never reached the gate)
    gated_at: str = ""

    @property
    def reviewer_model(self) -> str:
        """``reviewer · model``, the unit a reviewer's track record is kept for."""
        who = self.reviewer or "?"
        return f"{who} · {self.model}" if self.model else who


@dataclass(frozen=True)
class Unmatched:
    """A disposition no finding line can be joined to (typically a human's or bot's comment)."""

    ts: str = ""
    reviewer: str = ""
    model: str = ""
    disposition: str = ""

    @property
    def reviewer_model(self) -> str:
        who = self.reviewer or "?"
        return f"{who} · {self.model}" if self.model else who


@dataclass(frozen=True)
class FindingsLog:
    """Everything the file holds, and how much of it could not be read."""

    findings: tuple[Finding, ...] = ()
    malformed: int = 0  # lines that were not a usable JSON object
    # Dispositions for a finding the file never introduced (or names
    # ambiguously): kept, not dropped, so a report can count them.
    unmatched: tuple[Unmatched, ...] = ()
    exists: bool = False

    @property
    def orphans(self) -> int:
        return len(self.unmatched)


def _text(value: object) -> str:
    """A string field, with control characters (ESC, C0/C1, OSC) and runs of space removed.

    The file is written by review agents; whatever reads a finding back —
    ``ephor audit --weekly`` prints reviewer and label names — must not be
    handed a terminal escape sequence.
    """
    return printable(value) if isinstance(value, str) else ""


def _int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _key(data: dict[str, Any]) -> tuple[str, int | None, str]:
    return (_text(data.get("repo")).lower(), _int(data.get("pr")), _text(data.get("finding_id")))


def read(path: Path | None = None) -> FindingsLog:
    """Fold the file into findings. Never raises; an absent file is an empty log.

    Findings are keyed on (repo, pr, finding_id); a disposition that does not
    name the repo or PR its finding did still finds it by ``finding_id``
    alone when that is unambiguous. A finding written twice keeps its first
    line — an append retried by the writer is one finding, not two.
    """
    target = path or findings_path()
    try:
        raw = target.read_text(errors="replace")
    except OSError:
        return FindingsLog()
    found: dict[tuple[str, int | None, str], Finding] = {}
    by_id: dict[str, list[tuple[str, int | None, str]]] = {}
    pending: list[dict[str, Any]] = []
    malformed = 0
    for line in raw.splitlines():
        if not line.strip():
            continue
        try:
            data = json.loads(line)
        except ValueError:
            malformed += 1
            continue
        if not isinstance(data, dict) or not _text(data.get("finding_id")):
            malformed += 1
            continue
        event = _text(data.get("event")).lower()
        if event == "finding":
            key = _key(data)
            if key in found:
                continue
            found[key] = Finding(
                finding_id=key[2],
                ts=_text(data.get("ts")),
                repo=_text(data.get("repo")),
                pr=key[1],
                ticket=_text(data.get("ticket")).upper(),
                label=_text(data.get("label")).lower(),
                blocking=data.get("blocking") is True,
                reviewer=_text(data.get("reviewer")),
                model=_text(data.get("model")),
                source=_text(data.get("source")),
                path=_text(data.get("path")),
                line=_int(data.get("line")),
            )
            by_id.setdefault(key[2], []).append(key)
        elif event == "disposition":
            # Folded after every finding is known: a disposition may be
            # appended by a process that raced the one writing its finding.
            pending.append(data)
        # Any other event is a newer writer's business, not an error.

    unmatched: list[Unmatched] = []
    for data in pending:
        key = _key(data)
        if key not in found:
            candidates = by_id.get(key[2], [])
            if len(candidates) != 1:
                unmatched.append(
                    Unmatched(
                        ts=_text(data.get("ts")),
                        reviewer=_text(data.get("reviewer")),
                        model=_text(data.get("model")),
                        disposition=_text(data.get("disposition")).lower(),
                    )
                )
                continue
            key = candidates[0]
        what = _text(data.get("disposition")).lower()
        when = _text(data.get("ts"))
        current = found[key]
        if what in RESOLUTIONS:
            found[key] = replace(current, resolution=what, resolved_at=when)
        elif what in GATES:
            found[key] = replace(current, gate=what, gated_at=when)
        else:
            malformed += 1
    return FindingsLog(
        findings=tuple(found.values()),
        malformed=malformed,
        unmatched=tuple(unmatched),
        exists=True,
    )


@dataclass(frozen=True)
class FindingStats:
    """Counts for one group of findings, with every rate's denominator kept."""

    findings: int = 0
    blocking: int = 0
    fixed: int = 0
    dismissed: int = 0
    wrong: int = 0
    submitted: int = 0
    edited: int = 0
    discarded: int = 0

    @property
    def resolved(self) -> int:
        return self.fixed + self.dismissed + self.wrong

    @property
    def gated(self) -> int:
        return self.submitted + self.edited + self.discarded

    @property
    def fixed_rate(self) -> float | None:
        return self.fixed / self.resolved if self.resolved else None

    @property
    def wrong_rate(self) -> float | None:
        """wrong / resolved — the precision proxy (lower is better)."""
        return self.wrong / self.resolved if self.resolved else None

    @property
    def dismissed_rate(self) -> float | None:
        """dismissed / resolved — valid findings nobody acted on (not a precision figure)."""
        return self.dismissed / self.resolved if self.resolved else None

    @property
    def submitted_unchanged_rate(self) -> float | None:
        return self.submitted / self.gated if self.gated else None

    def to_dict(self) -> dict[str, Any]:
        return {
            "findings": self.findings,
            "blocking": self.blocking,
            "fixed": self.fixed,
            "dismissed": self.dismissed,
            "wrong": self.wrong,
            "submitted": self.submitted,
            "edited": self.edited,
            "discarded": self.discarded,
            "resolved": self.resolved,
            "gated": self.gated,
            "fixed_rate": self.fixed_rate,
            "wrong_rate": self.wrong_rate,
            "dismissed_rate": self.dismissed_rate,
            "submitted_unchanged_rate": self.submitted_unchanged_rate,
        }


def stats(findings: Iterable[Finding]) -> FindingStats:
    """Tally ``findings`` into one :class:`FindingStats`."""
    counts = dict.fromkeys(("findings", "blocking", *sorted(RESOLUTIONS), *sorted(GATES)), 0)
    for finding in findings:
        counts["findings"] += 1
        counts["blocking"] += finding.blocking
        if finding.resolution:
            counts[finding.resolution] += 1
        if finding.gate:
            counts[finding.gate] += 1
    return FindingStats(**counts)


def group(findings: Iterable[Finding], key: Callable[[Finding], str]) -> dict[str, FindingStats]:
    """:func:`stats` per ``key(finding)``, largest group first."""
    buckets: dict[str, list[Finding]] = {}
    for finding in findings:
        buckets.setdefault(key(finding) or "?", []).append(finding)
    ordered = sorted(buckets.items(), key=lambda kv: (-len(kv[1]), kv[0]))
    return {name: stats(members) for name, members in ordered}


def by_reviewer(findings: Iterable[Finding]) -> dict[str, FindingStats]:
    return group(findings, lambda f: f.reviewer_model)


def by_label(findings: Iterable[Finding]) -> dict[str, FindingStats]:
    return group(findings, lambda f: f.label)


def finding_time(finding: Finding) -> datetime | None:
    """When the finding was raised, or None when its ``ts`` is not a timestamp."""
    try:
        moment = datetime.fromisoformat(finding.ts.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else None


def describe(log: FindingsLog | None = None) -> str:
    """One line for ``ephor doctor``: where the file is and what is in it."""
    path = findings_path()
    current = log if log is not None else read(path)
    if not current.exists:
        return f"{path} (not written yet — the review skills append to it)"
    extra = []
    if current.malformed:
        extra.append(f"{current.malformed} unreadable line(s)")
    if current.orphans:
        extra.append(f"{current.orphans} unmatched disposition(s) (no finding line)")
    tail = f"; {', '.join(extra)}" if extra else ""
    return f"{path} ({len(current.findings)} finding(s){tail})"
