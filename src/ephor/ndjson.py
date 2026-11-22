"""Reading NDJSON files that something other than ephor appends to.

The event log and the review-findings log are written by agents and skills
as well as by ephor, so a line can be anything: torn, enormous, or a JSON
document nested deep enough that the decoder runs out of stack. Each of
those must cost one skipped line, never the reader — a reader that raises
takes every flows tick and report down with it.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

# No legitimate line comes near this; a longer one is skipped without being
# held in memory or handed to the decoder.
MAX_LINE_BYTES = 64 * 1024


def objects(path: Path, *, max_line: int = MAX_LINE_BYTES) -> Iterator[dict[str, Any] | None]:
    """Each non-blank line of ``path`` as a JSON object, or None when it is not one.

    Streams the file rather than reading it whole. None stands for a line
    that is too long, not JSON (including nesting too deep to decode) or not
    an object, so callers can count what they skipped. Raises OSError when
    the file cannot be opened, like ``open``.
    """
    with path.open("rb") as handle:
        while True:
            line = handle.readline(max_line + 1)
            if not line:
                return
            if len(line) > max_line and not line.endswith(b"\n"):
                # Too long: skip to the end of it without keeping it.
                while chunk := handle.readline(max_line + 1):
                    if chunk.endswith(b"\n"):
                        break
                yield None
                continue
            text = line.decode("utf-8", errors="replace")
            if not text.strip():
                continue
            try:
                data = json.loads(text)
            except (ValueError, RecursionError):
                yield None
                continue
            yield data if isinstance(data, dict) else None
