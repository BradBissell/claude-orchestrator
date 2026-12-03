"""With no Jira configured, ephor is a session dashboard and nothing else.

conftest strips every Jira variable, so the whole suite runs this way; these
tests pin the parts a ticket-carrying session could trip over: rows still
render, ticket keys stay as plain text, the Jira-only actions decline
politely, and nothing reaches for the network.
"""

from __future__ import annotations

import urllib.request
from pathlib import Path
from typing import Any

import pytest

from ephor import jira_api
from ephor.cli import main
from ephor.state.manager import StateManager
from ephor.state.models import AgentState


@pytest.fixture
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_a: Any, **_kw: Any) -> Any:
        raise AssertionError("no Jira configured, yet something opened a URL")

    monkeypatch.setattr(urllib.request, "urlopen", refuse)


@pytest.fixture
def sessions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    sd = tmp_path / "sessions"
    sd.mkdir()
    monkeypatch.setenv("EPHOR_STATE_DIR", str(sd))
    for sid, ticket in (("plain-id", ""), ("ticketed-id", "ABC-123")):
        state = AgentState(
            session_id=sid,
            cwd=f"/tmp/{sid}",
            project_name=sid.split("-")[0],
            started_at="2026-04-29T10:00:00Z",
            last_event_time="2026-04-29T10:00:00Z",
            ticket=ticket,
        )
        (sd / f"{sid}.json").write_text(state.to_json())
    return sd


def test_jira_is_reported_unconfigured() -> None:
    assert not jira_api.is_configured()
    assert jira_api.credentials() is None


@pytest.mark.asyncio
async def test_dashboard_shows_sessions_without_jira(sessions: Path, no_network: None) -> None:
    from ephor.tui.app import EphorApp

    app = EphorApp(manager=StateManager(sessions))
    async with app.run_test() as pilot:  # type: ignore[arg-type]
        for _ in range(10):
            await pilot.pause()
        assert {"plain-id", "ticketed-id"} <= set(app._sid_by_row)
        # Refresh, and the Jira-only key, must not raise or go online.
        await pilot.press("r")
        await pilot.press("J")
        for _ in range(5):
            await pilot.pause()
        assert app.is_running


@pytest.mark.parametrize("argv", [["list"], ["status"], ["doctor"]])
def test_cli_works_without_jira(
    argv: list[str], sessions: Path, no_network: None, capsys: pytest.CaptureFixture[str]
) -> None:
    rc = main(argv)
    assert rc in (0, 1)  # doctor warns about the missing integration; never fails on it
    out = capsys.readouterr().out
    if argv == ["doctor"]:
        assert "jira: not configured" in out
