"""Measure the installed Claude Stop receipt command with a representative payload."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import statistics
import subprocess
import time

from spendguard.analyze.spend_reporting.stop_receipt_renderer import STOP_RECEIPT_LOCK
from spendguard.config import HOME


def probe_installed_stop_receipt():
    parser = argparse.ArgumentParser()
    parser.add_argument("count", type=int)
    parser.add_argument("--settings", type=Path, default=Path.home() / ".claude" / "settings.json")
    args = parser.parse_args()
    if args.count <= 0:
        parser.error("count must be positive")
    settings = json.loads(args.settings.read_text())
    commands = [hook["command"] for group in settings["hooks"]["Stop"] for hook in group["hooks"]
                if "stop_receipt_renderer.py" in hook.get("command", "")]
    if len(commands) != 1:
        parser.error("expected exactly one installed fast Stop receipt")
    payload = json.dumps({"session_id": "probe", "cwd": os.getcwd(), "transcript_path": ""})
    elapsed = []
    for _ in range(args.count):
        start = time.perf_counter()
        subprocess.run(commands[0], shell=True, input=payload, text=True, capture_output=True, check=True)
        elapsed.append((time.perf_counter() - start) * 1000)
    # The renderer detaches its refresh and passes this lock to the child. Join
    # the last refresh before returning ownership of the configured home.
    with (HOME / STOP_RECEIPT_LOCK).open("r+") as refresh_lock:
        fcntl.flock(refresh_lock, fcntl.LOCK_EX)
    elapsed.sort()
    p90 = elapsed[min(len(elapsed) - 1, int(len(elapsed) * 0.9))]
    print(f"p50={statistics.median(elapsed):.1f}ms p90={p90:.1f}ms max={max(elapsed):.1f}ms")


if __name__ == "__main__":
    probe_installed_stop_receipt()
