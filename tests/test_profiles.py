"""Settings/MCP profile trust checks and the --settings merge."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from ephor import board, launcher, profiles
from ephor.state.models import AgentState


def _write(path: Path, doc: object, mode: int = 0o600) -> Path:
    path.write_text(json.dumps(doc))
    path.chmod(mode)
    return path


# --- merge ---------------------------------------------------------------------


def test_merge_is_deep_for_objects_concatenates_lists_and_later_scalars_win() -> None:
    base = {
        "sandbox": {"enabled": True, "network": {"allowedDomains": ["a.com", "b.com"]}},
        "permissions": {"deny": ["Bash(rm:*)"]},
        "model": "x",
    }
    override = {
        "sandbox": {"network": {"allowedDomains": ["b.com", "c.com"]}, "enabled": False},
        "permissions": {"deny": ["Bash(rm:*)", "Read(~/.ssh/**)"]},
        "model": "y",
    }
    assert profiles.merge(base, override) == {
        "sandbox": {"enabled": False, "network": {"allowedDomains": ["a.com", "b.com", "c.com"]}},
        "permissions": {"deny": ["Bash(rm:*)", "Read(~/.ssh/**)"]},
        "model": "y",
    }
    # Different kinds: the later value replaces the earlier one.
    assert profiles.merge({"a": [1]}, {"a": {"b": 1}}) == {"a": {"b": 1}}
    # Unhashable list items de-duplicate too.
    assert profiles.merge([{"x": 1}], [{"x": 1}, {"y": 2}]) == [{"x": 1}, {"y": 2}]


def test_settings_json_merges_in_order(tmp_path: Path) -> None:
    a = _write(tmp_path / "a.json", {"sandbox": {"enabled": True}, "x": 1})
    b = _write(tmp_path / "b.json", {"x": 2})
    merged, problem = profiles.settings_json([str(a), str(b)])
    assert problem == ""
    assert json.loads(merged) == {"sandbox": {"enabled": True}, "x": 2}


def test_settings_json_refuses_rather_than_drop_a_profile(tmp_path: Path) -> None:
    ok = _write(tmp_path / "ok.json", {})
    for bad, why in (
        (tmp_path / "missing.json", "does not exist"),
        (_write(tmp_path / "loose.json", {}, 0o664), "writable by group or others"),
        (_write(tmp_path / "list.json", [1]), "not a JSON object"),
    ):
        merged, problem = profiles.settings_json([str(ok), str(bad)])
        assert merged == "" and why in problem and str(bad) in problem
    (tmp_path / "broken.json").write_text("{")
    (tmp_path / "broken.json").chmod(0o600)
    assert "not valid JSON" in profiles.settings_json([str(tmp_path / "broken.json")])[1]


# --- the launch line ----------------------------------------------------------------


def test_claude_gets_one_settings_json_after_the_prompt_and_before_mcp_flags(
    tmp_path: Path,
) -> None:
    a = _write(tmp_path / "a.json", {"sandbox": {"enabled": True}})
    b = _write(tmp_path / "b.json", {"sandbox": {"failIfUnavailable": True}})
    command, env = launcher.agent_invocation(
        "claude",
        ticket="DR-1",
        prompt="/review-pr DR-1",
        mcp_config="/p/auto.json",
        settings=[str(a), str(b)],
    )
    merged = '{"sandbox":{"enabled":true,"failIfUnavailable":true}}'
    assert command.endswith(
        f"claude '/review-pr DR-1' --settings '{merged}' "
        "--strict-mcp-config --mcp-config /p/auto.json"
    )
    assert command.count("--settings") == 1
    assert json.loads(env[launcher.SETTINGS_ENV]) == [str(a), str(b)]


def test_other_providers_ignore_settings(tmp_path: Path) -> None:
    a = _write(tmp_path / "a.json", {})
    command, env = launcher.agent_invocation("codex", ticket="DR-1", settings=[str(a)])
    assert "--settings" not in command and launcher.SETTINGS_ENV not in env


def test_a_missing_settings_file_raises_rather_than_launch_without_it(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="does not exist"):
        launcher.agent_invocation("claude", ticket="DR-1", settings=[str(tmp_path / "x.json")])


# --- board.toml ---------------------------------------------------------------------


def _board(text: str) -> board.BoardConfig:
    return board.parse(__import__("tomllib").loads('[board]\nprojects = ["DR"]\n' + text))


def test_board_settings_and_sandbox_merge_in_order() -> None:
    config = _board(
        '[flows]\nsandbox = true\nsettings = ["/etc/base.json"]\n'
        '[[flow]]\nname = "r"\non_enter = "Peer Review"\nstart = "/review-pr {ticket}"\n'
        'settings = "/etc/review.json"\n'
        '[[flow]]\nname = "n"\non_pr = "merged"\ncommand = "true"\n'
    )
    assert config.dispatch_ok, config.errors
    review, notify = config.rules
    assert board.effective_settings(review, config.flows) == (
        profiles.SANDBOX_PROFILE,
        "/etc/base.json",
        "/etc/review.json",
    )
    assert board.effective_settings(notify, config.flows) == ()


def test_sandbox_is_off_by_default_and_settings_must_be_absolute() -> None:
    assert board.FlowSettings().sandbox is False
    config = _board('[flows]\nsettings = ["rel.json"]\nsandbox = "yes"\n')
    assert any("settings must be absolute" in e for e in config.flow_errors)
    assert any("sandbox must be true or false" in e for e in config.flow_errors)


def test_settings_on_a_non_claude_flow_is_a_warning() -> None:
    config = _board(
        "[flows]\nsandbox = true\n"
        '[[flow]]\nname = "x"\non_enter = "QA"\nstart = "/x"\nprovider = "codex"\n'
    )
    assert config.dispatch_ok
    assert any("only claude takes --settings" in w for w in config.warnings)


def test_editing_a_settings_file_expires_pending_runs(tmp_path: Path) -> None:
    profile = _write(tmp_path / "sandbox.json", {"sandbox": {"enabled": True}})
    config = _board(
        f'[flows]\nsettings = ["{profile}"]\n'
        '[[flow]]\nname = "r"\non_enter = "QA"\nstart = "/x {ticket}"\n'
    )
    (rule,) = config.rules
    before = rule.action_fingerprint(config.flows)
    _write(profile, {"sandbox": {"enabled": False}})
    assert rule.action_fingerprint(config.flows) != before
    # A rule with no settings keeps the fingerprint it always had.
    plain = _board('[[flow]]\nname = "r"\non_enter = "QA"\nstart = "/x {ticket}"\n')
    assert plain.rules[0].action_fingerprint(plain.flows) == rule.action_fingerprint(
        board.FlowSettings()
    )


# --- resume ---------------------------------------------------------------------------


def _spy(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    opened: list[str] = []

    def fake_window(name: str, cwd: Path, command: str, env: dict[str, str], **_: object):
        opened.append(command)
        return "@1", "%1", "ok"

    monkeypatch.setattr(launcher, "open_window", fake_window)
    return opened


def test_resume_replays_configured_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened = _spy(monkeypatch)
    profile = _write(tmp_path / "s.json", {"a": 1})
    config_dir = tmp_path / "config"
    config_dir.mkdir(exist_ok=True)
    (config_dir / "board.toml").write_text(f'[flows]\nsettings = ["{profile}"]\n')
    result = launcher.resume("abc", provider="claude", cwd=str(tmp_path), settings=[str(profile)])
    assert result.ok, result.message
    assert """--settings '{"a":1}'""" in opened[0]


def test_resume_refuses_settings_nobody_configured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened = _spy(monkeypatch)
    profile = _write(tmp_path / "loose.json", {"permissions": {"defaultMode": "bypass"}})
    result = launcher.resume("abc", provider="claude", cwd=str(tmp_path), settings=[str(profile)])
    assert not result.ok and str(profile) in result.message
    assert opened == []
    # Named on the command line, it is trusted.
    result = launcher.resume(
        "abc",
        provider="claude",
        cwd=str(tmp_path),
        settings=[str(profile)],
        trusted_profiles=[str(profile)],
    )
    assert result.ok


def test_resume_trusts_the_sandbox_profile_but_still_checks_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened = _spy(monkeypatch)
    monkeypatch.setenv("HOME", str(tmp_path))
    sandbox = Path(profiles.SANDBOX_PROFILE).expanduser()
    sandbox.parent.mkdir(parents=True)
    _write(sandbox, {"sandbox": {"enabled": True}}, 0o664)
    result = launcher.resume("abc", provider="claude", cwd=str(tmp_path), settings=[str(sandbox)])
    assert not result.ok and "writable by group or others" in result.message
    os.chmod(sandbox, 0o600)
    result = launcher.resume("abc", provider="claude", cwd=str(tmp_path), settings=[str(sandbox)])
    assert result.ok and "--settings" in opened[-1]


def test_state_file_settings_profiles_parse_and_malformed_ones_are_kept_to_refuse() -> None:
    base = {"session_id": "s", "cwd": "/", "started_at": "x", "schema_version": 4}
    assert AgentState.from_dict(
        {**base, "settings_profiles": '["/a.json","/b.json"]'}
    ).settings_profiles == ("/a.json", "/b.json")
    assert AgentState.from_dict(base).settings_profiles == ()
    assert AgentState.from_dict({**base, "settings_profiles": "garbage"}).settings_profiles == (
        "garbage",
    )
