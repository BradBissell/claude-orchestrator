"""Trust checks for the files that shape an agent launch.

An MCP profile (``--mcp-config``) decides which servers — which programs —
an agent starts. A launch reads its path from ``board.toml``, from an
``ephor start`` flag, or, on ``ephor resume``, from the session's state
file. The state file is the weak link: the agent runs as you, so an agent
that has been talked into it can rewrite its own state file (or replay the
hook with a forged ``EPHOR_MCP_CONFIG``) and point the next resume at a
profile of its choosing.

So a path read back from a state file is only a *claim*. :func:`resume_problem`
accepts it when it names a profile that is configured *now* — in
``board.toml`` or on the command line — and every profile, however it was
named, must pass :func:`file_problem`: a regular file you own that nobody
else can write. A file anyone else can write is a profile anyone else can
change between your approval and the launch.

:func:`content_hash` is what flow fingerprints carry, so editing a profile
expires the pending runs that were approved against its old contents.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # board imports launcher, which imports this module
    from ephor.board import BoardConfig

# What content_hash returns for a file it cannot read. A fixed marker rather
# than "": a profile that vanished must change the fingerprint, not fall back
# to the fingerprint of a rule with no profile at all.
UNREADABLE = "unreadable"

# What `--sandbox` and `[flows] sandbox = true` launch with. A fixed path ephor
# chose, not one a state file can choose, so resume trusts it like a
# configured profile (it still has to pass file_problem).
SANDBOX_PROFILE = "~/.claude/settings-profiles/sandbox.json"


def normalize(path: str) -> str:
    """``path`` with ``~`` expanded, made absolute and with symlinks resolved."""
    return os.path.realpath(Path(path).expanduser())


def file_problem(path: str) -> str:
    """Why the profile at ``path`` must not be used, or "" when it may.

    It must exist, be a regular file (after symlinks), belong to the user
    running ephor, and be writable by nobody else.
    """
    target = normalize(path)
    try:
        info = os.stat(target)
    except FileNotFoundError:
        return f"{path} does not exist"
    except OSError as exc:
        return f"{path} is unreadable ({exc.strerror or exc})"
    if not stat.S_ISREG(info.st_mode):
        return f"{path} is not a regular file"
    if info.st_uid != os.getuid():
        return f"{path} is owned by uid {info.st_uid}, not you"
    if info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        return f"{path} is writable by group or others (chmod go-w)"
    return ""


def content_hash(path: str) -> str:
    """Short sha256 of the file at ``path``, or :data:`UNREADABLE`."""
    try:
        data = Path(normalize(path)).read_bytes()
    except OSError:
        return UNREADABLE
    return hashlib.sha256(data).hexdigest()[:16]


def configured(config: BoardConfig | None = None) -> frozenset[str]:
    """Every profile ``board.toml`` names right now, normalized.

    ``config`` defaults to the board on disk; no board names nothing.
    """
    from ephor import board

    cfg = config if config is not None else board.load()
    if cfg is None:
        return frozenset()
    named: set[str] = set(cfg.flows.settings)
    if cfg.flows.mcp_config:
        named.add(cfg.flows.mcp_config)
    for rule in cfg.rules:
        if rule.mcp_config:
            named.add(rule.mcp_config)
        named.update(rule.settings)
    return frozenset(normalize(p) for p in named)


def resume_problem(path: str, allowed: Iterable[str]) -> str:
    """Why a profile read back from a session's state file must not be replayed, or "".

    ``allowed`` holds the profiles configured now (board.toml, CLI flags),
    in any spelling; ``path`` must be one of them and pass :func:`file_problem`.
    """
    if normalize(path) not in {normalize(p) for p in allowed}:
        return (
            f"{path} is not a profile board.toml names — "
            "pass it explicitly to trust it (--mcp-config PATH / --settings PATH)"
        )
    return file_problem(path)


# --- settings profiles ------------------------------------------------------------
#
# Claude Code takes one --settings value, a file or a JSON string. ephor lets a
# launch name several files (the sandbox, a permissions profile, a flow's own
# tweaks) and hands claude their merge as one JSON string.


def merge(base: Any, override: Any) -> Any:
    """``override`` deep-merged onto ``base``.

    Objects merge key by key, recursively; arrays concatenate with duplicates
    dropped (first occurrence kept); anything else — a scalar, or two values
    of different kinds — is ``override``.
    """
    if isinstance(base, dict) and isinstance(override, dict):
        merged = dict(base)
        for key, value in override.items():
            merged[key] = merge(merged[key], value) if key in merged else value
        return merged
    if isinstance(base, list) and isinstance(override, list):
        out: list[Any] = []
        seen: set[str] = set()
        for item in (*base, *override):
            key = json.dumps(item, sort_keys=True)
            if key not in seen:
                seen.add(key)
                out.append(item)
        return out
    return override


def settings_json(paths: Sequence[str]) -> tuple[str, str]:
    """``(merged JSON, problem)`` for the settings files ``paths``, in merge order.

    Each must pass :func:`file_problem` and hold a JSON object. On any
    problem the JSON is "" — a missing or unsafe profile refuses the launch,
    it is never silently dropped.
    """
    merged: dict[str, Any] = {}
    for path in paths:
        problem = file_problem(path)
        if problem:
            return "", f"settings {problem}"
        try:
            doc = json.loads(Path(normalize(path)).read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError, RecursionError) as exc:
            return "", f"settings {path} is not valid JSON ({exc})"
        if not isinstance(doc, dict):
            return "", f"settings {path} is not a JSON object"
        merged = merge(merged, doc)
    return json.dumps(merged, separators=(",", ":"), sort_keys=True), ""
