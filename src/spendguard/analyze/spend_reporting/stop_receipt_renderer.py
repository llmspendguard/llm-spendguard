"""Standalone Stop hook renderer; usable with Python's -S -I flags."""
import json
import os
from pathlib import Path
import runpy
import sys

RECEIPT_CACHE_NAME = "receipt_cache.json"
RECEIPT_READER_NAME = "receipt_snapshot_reader.py"
# Retained for consumers that clean up or wait for refreshes from older installations.
STOP_RECEIPT_LOCK = "stop_receipt_refresh.lock"


def render_stop_receipt_cached():
    """Read the background receipt snapshot without starting a refresh."""
    home = Path(os.environ.get("SPENDGUARD_HOME") or Path.home() / ".spendguard")
    reader = runpy.run_path(str(Path(__file__).with_name(RECEIPT_READER_NAME)))
    snapshot = reader["read_receipt_render_snapshot"](home / RECEIPT_CACHE_NAME)
    try:
        info = json.loads(sys.stdin.read() or "{}") if not sys.stdin.isatty() else {}
        if not isinstance(info, dict):
            raise ValueError("expected an object")
        error = None
    except (ValueError, OSError) as exc:
        info, error = {}, type(exc).__name__
    output = reader["receipt_stop_snapshot_output"](snapshot, info, error, os.getenv("SPENDGUARD_HOOK_HOST"))
    print(json.dumps(output), flush=True)


if __name__ == "__main__":
    render_stop_receipt_cached()
