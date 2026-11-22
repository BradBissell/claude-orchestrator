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
import os
import stat
from collections.abc import Iterable
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # board imports launcher, which imports this module
    from ephor.board import BoardConfig

# What content_hash returns for a file it cannot read. A fixed marker rather
# than "": a profile that vanished must change the fingerprint, not fall back
# to the fingerprint of a rule with no profile at all.
UNREADABLE = "unreadable"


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
    named: set[str] = set()
    if cfg.flows.mcp_config:
        named.add(cfg.flows.mcp_config)
    for rule in cfg.rules:
        if rule.mcp_config:
            named.add(rule.mcp_config)
    return frozenset(normalize(p) for p in named)


def resume_problem(path: str, allowed: Iterable[str]) -> str:
    """Why a profile read back from a session's state file must not be replayed, or "".

    ``allowed`` holds the profiles configured now (board.toml, CLI flags),
    in any spelling; ``path`` must be one of them and pass :func:`file_problem`.
    """
    if normalize(path) not in {normalize(p) for p in allowed}:
        return (
            f"{path} is not a profile board.toml names — "
            "pass it explicitly to trust it (e.g. --mcp-config PATH)"
        )
    return file_problem(path)
