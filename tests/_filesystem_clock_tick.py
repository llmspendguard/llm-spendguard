"""Wait until filesystem timestamps are unambiguously newer than fixture trees."""

import os
from pathlib import Path
import tempfile
import time

RESUME_CLOCK_POLL_SECONDS = 0.01
RESUME_CLOCK_MARGIN_TICKS = 2


def wait_for_filesystem_clock_past_tree(probe_directory, *tree_roots):
    reference = max(entry.lstat().st_ctime_ns for root in tree_roots
                    for entry in (Path(root), *Path(root).rglob('*')))
    descriptor, name = tempfile.mkstemp(dir=probe_directory)
    probe = Path(name)
    os.close(descriptor)
    observed = 0
    try:
        while observed < RESUME_CLOCK_MARGIN_TICKS:
            probe.write_text(str(time.time_ns()))
            timestamp = probe.lstat().st_ctime_ns
            if timestamp > reference:
                reference = timestamp
                observed += 1
            if observed < RESUME_CLOCK_MARGIN_TICKS:
                time.sleep(RESUME_CLOCK_POLL_SECONDS)
    finally:
        probe.unlink()
