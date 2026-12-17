"""Read the small, background-materialised receipt prefix without reading ledger data."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path

_SNAPSHOT_PREFIX = '{"render_snapshot":'
RECEIPT_SNAPSHOT_MAX_AGE_SECONDS = 3600


def receipt_snapshot_freshness(snapshot):
    """Return the human-readable timestamp and machine-readable staleness."""
    stamp = snapshot.get("as_of") if snapshot else None
    if not stamp:
        return "Receipt not yet computed", True
    try:
        stamped = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        if stamped.tzinfo is None:
            stamped = stamped.replace(tzinfo=timezone.utc)
        stale = (datetime.now(timezone.utc) - stamped).total_seconds() > RECEIPT_SNAPSHOT_MAX_AGE_SECONDS
    except (TypeError, ValueError):
        stale = True
    return ("stale · " if stale else "") + f"as of {stamp}", stale


def receipt_stop_snapshot_output(snapshot, info, input_error=None, host=None):
    """Render only context captured for this session by the background owner."""
    marker, _ = receipt_snapshot_freshness(snapshot)
    line = snapshot.get("stop_line") if snapshot else None
    line = line if isinstance(line, str) else "Receipt not yet computed"
    message = line + "  ·  " + marker
    context = snapshot.get("residency_context") if snapshot else None
    session = info.get("session_id") or info.get("sessionId")
    if host == "codex":
        sessions = snapshot.get("codex_sessions") if snapshot else None
        trajectory = sessions.get(session) if isinstance(sessions, dict) and session else None
        if isinstance(trajectory, dict) and all(key in trajectory for key in ("current", "turns", "model")):
            context = {"session_id": session, "lines": [
                f"Codex residency: {trajectory['current']:,} current input tokens; "
                f"{trajectory['turns']} turns ({trajectory['model']})."]}
        elif isinstance(sessions, dict) and sessions.get("error"):
            context = sessions
        else:
            context = None
    if input_error:
        message += "\nStop hook input unavailable: " + input_error
        message += "\nReceipt incomplete: one or more sections unavailable"
    elif isinstance(context, dict) and context.get("error"):
        message += "\nStop hook context unavailable: " + context["error"]
        message += "\nReceipt incomplete: one or more sections unavailable"
    elif isinstance(context, dict) and (
        not session or (context.get("session_id") and session == context.get("session_id"))
    ) and isinstance(context.get("lines"), list):
        message += "\n" + "\n".join(context["lines"])
    else:
        message += "\nStop hook context not yet computed for this session"
    failures = snapshot.get("failures") if snapshot else None
    if isinstance(failures, list) and failures:
        message += "\n" + "\n".join("Receipt section unavailable: " + str(item) for item in failures)
        message += "\nReceipt incomplete: one or more sections unavailable"
    return {"systemMessage": message}


@lru_cache(maxsize=1)
def _decode_receipt_snapshot(path: Path, modified_ns: int, size: int):
    """Decode only the snapshot's first line; the remaining cache may be large."""
    del modified_ns, size
    try:
        with path.open(encoding="utf-8") as cache:
            if cache.read(len(_SNAPSHOT_PREFIX)) != _SNAPSHOT_PREFIX:
                return None
            line = cache.readline().rstrip()
        # The first member is followed by a comma when the cache has other members.
        if line.endswith(","):
            line = line[:-1] + "}"
        document = json.loads(_SNAPSHOT_PREFIX + line)
        snapshot = document.get("render_snapshot")
        return snapshot if isinstance(snapshot, dict) else None
    except (OSError, UnicodeError, ValueError):
        return None


def read_receipt_render_snapshot(path: Path):
    """Return a snapshot, or None for absent, legacy, or unreadable cache data.

    Cache identity includes metadata so an atomic background refresh becomes visible
    to a long-lived process without repeatedly decoding the same snapshot.
    """
    try:
        stat = path.stat()
    except OSError:
        return None
    return _decode_receipt_snapshot(path, stat.st_mtime_ns, stat.st_size)
