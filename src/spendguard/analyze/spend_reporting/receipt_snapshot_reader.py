"""Read the small, background-materialised receipt prefix without reading ledger data."""
from __future__ import annotations

import json
import hashlib
import os
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path

_SNAPSHOT_PREFIX = '{"render_snapshot":'
RECEIPT_SNAPSHOT_MAX_AGE_SECONDS = 3600
_STOP_TRANSCRIPT_TAIL_BYTES = 65536
_STOP_DEFAULT_SNIPPET = "~/Documents/claude/compaction_review/compact_snippet.txt"
_STOP_DEFAULT_CONTEXT_THRESHOLD = 100000
STOP_RENUDGE_GROWTH_FRACTION = 0.5
STOP_COMPACT_FALLBACK = (
    "/compact Preserve verbatim: the current task goal + the immediate next action; every decision I made and WHY "
    "(the rationale, not just the choice); all file paths, ids, numbers, ports. Keep open questions awaiting my "
    "reply. Collapse exploration and tool dumps to their conclusions only.")


def stop_compaction_should_fire(home, session, context, threshold):
    """Serialize each session's transient debounce state."""
    import fcntl
    key = hashlib.sha256(session.encode()).hexdigest()
    state_dir = Path(home) / "compaction_nudge_sessions"
    state_dir.mkdir(parents=True, exist_ok=True)
    with (state_dir / (key + ".lock")).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        state_path = state_dir / key
        migrating = False
        try:
            previous = state_path.read_text().strip()
            if not previous:
                raise ValueError("empty compaction state")
        except FileNotFoundError:
            migrating = True
            try:
                legacy = json.loads((Path(home) / "compaction_nudge_state.json").read_text())
                previous = str(legacy.get(session) or 0)
            except FileNotFoundError:
                previous = "0"
        last = int(previous) or None
        if context < threshold:
            value = "0"
            fire = False
        elif last is not None and context < last * (1 + STOP_RENUDGE_GROWTH_FRACTION):
            if not migrating:
                return False
            value = previous
            fire = False
        else:
            value = str(context)
            fire = True
        temporary = state_dir / (key + ".tmp")
        try:
            with temporary.open("w") as staged:
                staged.write(value)
            os.replace(temporary, state_path)
        finally:
            temporary.unlink(missing_ok=True)
        return fire


def _live_stop_compaction(info, home):
    """Check this session's latest transcript usage and debounce its warning."""
    transcript = info.get("transcript_path") or info.get("transcriptPath")
    if not transcript:
        return ""
    try:
        with open(transcript, "rb") as stream:
            stream.seek(0, os.SEEK_END)
            stream.seek(max(0, stream.tell() - _STOP_TRANSCRIPT_TAIL_BYTES))
            # This reader also runs under -S -I without the package on sys.path.
            lines = stream.read().decode("utf-8", "ignore").split("\n")
        context = 0
        for line in reversed(lines):
            try:
                message = json.loads(line).get("message") or {}
                usage = message.get("usage") or {}
            except (ValueError, AttributeError):
                continue
            if usage:
                context = sum(int(usage.get(key, 0) or 0) for key in
                              ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
                break
        if not context:
            return ""
        try:
            hint = json.loads((home / "compaction_hint.json").read_text())
            threshold = int(hint.get("threshold_tokens") or _STOP_DEFAULT_CONTEXT_THRESHOLD)
        except (OSError, ValueError, TypeError, AttributeError):
            try:
                config = json.loads((home / "config.json").read_text())
                threshold = int((config.get("advisor") or {}).get("compaction_context_tokens")
                                or _STOP_DEFAULT_CONTEXT_THRESHOLD)
            except (OSError, ValueError, TypeError, AttributeError):
                threshold = _STOP_DEFAULT_CONTEXT_THRESHOLD
        session = str(info.get("session_id") or info.get("sessionId") or os.path.basename(transcript))
        if not stop_compaction_should_fire(home, session, context, threshold):
            return ""
        dollar = ""
        try:
            from spendguard.store.reference_data import route_model_price
            price = route_model_price(message.get("model")) if message.get("model") else None
            rate = (price or {}).get("cached_in")
            if rate is not None:
                dollar = " (~$%.2f/turn re-read)" % (context * float(rate) / 1e6)
        except Exception:
            pass
        return f"⚠ {context // 1000}K tok/turn{dollar} · /compact (guided)"
    except (OSError, ValueError, TypeError, AttributeError, ImportError):
        return ""


def _stop_compact_command(home):
    """Use the configured compaction instructions when present."""
    try:
        config = json.loads((home / "config.json").read_text())
        path = (config.get("advisor") or {}).get("compact_snippet_file")
        if path:
            command = Path(os.path.expanduser(str(path))).read_text().strip()
            if command:
                return command
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    try:
        command = Path(os.path.expanduser(_STOP_DEFAULT_SNIPPET)).read_text().strip()
        if command:
            return command
    except OSError:
        pass
    return STOP_COMPACT_FALLBACK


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
    output = {"systemMessage": message}
    if not input_error and host != "codex":
        home = Path(os.environ.get("SPENDGUARD_HOME") or Path.home() / ".spendguard")
        nudge = _live_stop_compaction(info, home)
        if nudge:
            command = _stop_compact_command(home)
            output["systemMessage"] += "\n" + nudge + "\n→ paste to compact well:  " + command
            output["hookSpecificOutput"] = {"hookEventName": "Stop", "additionalContext":
                                            nudge + "\nProactive compaction action: " + command}
    return output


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
