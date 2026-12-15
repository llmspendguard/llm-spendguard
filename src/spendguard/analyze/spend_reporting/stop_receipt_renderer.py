"""Standalone Stop hook renderer; deliberately usable with Python's -S -I flags."""
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import time

STOP_RECEIPT_CACHE = "stop_receipt_cache.json"
STOP_RECEIPT_LOCK = "stop_receipt_refresh.lock"
STOP_RECEIPT_FRESHNESS_SECONDS = 120


def render_stop_receipt_cached():
    home = Path(os.environ.get("SPENDGUARD_HOME") or Path.home() / ".spendguard")
    try:
        info = json.loads((payload := sys.stdin.read()) or "{}")
    except (ValueError, OSError):
        payload, info = "{}", {}
    sid = info.get("session_id") or info.get("sessionId") or ""
    try:
        entry = json.loads((home / STOP_RECEIPT_CACHE).read_text())["sessions"][sid]
        output = entry["output"]
        # This measures the age of a stamp persisted by another process.
        age = max(0, int(time.time() - entry["updated_at"]))
        if age > STOP_RECEIPT_FRESHNESS_SECONDS:
            output["systemMessage"] += f"\nReceipt cached {age}s ago (stale; refreshing)."
    except (OSError, ValueError, KeyError, TypeError):
        output = {"systemMessage": "Receipt warming up; refresh requested."}
    print(json.dumps(output), flush=True)
    try:
        home.mkdir(parents=True, exist_ok=True)
        lock = open(home / STOP_RECEIPT_LOCK, "a+")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            lock.close()
            return
        env = dict(os.environ, SPENDGUARD_STOP_REFRESH="1", SPENDGUARD_NO_AUTOINSTALL="1")
        child = subprocess.Popen([sys.argv[1], "receipt", "--stop-hook"], stdin=subprocess.PIPE,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 start_new_session=True, pass_fds=(lock.fileno(),), env=env)
        child.stdin.write(payload.encode())
        child.stdin.close()
        lock.close()
    except (OSError, ValueError) as exc:
        import site
        site.addsitedir(site.getsitepackages([str(Path(sys.executable).parent.parent)])[0])
        from spendguard.analyze.spend_reporting.receipt_section_output import ReceiptSectionUnavailable
        print(f"Receipt refresh could not start: {ReceiptSectionUnavailable(exc).reason}", file=sys.stderr)


if __name__ == "__main__":
    render_stop_receipt_cached()
