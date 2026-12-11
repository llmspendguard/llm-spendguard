"""Read complete realtime log records for the reconciliation floor."""

import json


def collect_realtime_log_floor(_fh, since):
    log_pd = {}
    skipped = 0
    excluded_log_rows = {"out_of_window": 0, "missing_day": 0}
    with _fh:                                                    # `with` → the handle is closed deterministically (was leaked)
        for ln in _fh:
            # ONE bad line must SKIP, never abort. The outer try/except used to wrap the WHOLE loop, so a single
            # line that json-parsed but then failed downstream (a non-numeric cost, a non-dict row) discarded
            # EVERY line already parsed. Guard the full per-line body instead → a bad line is lost, the rest survive.
            try:
                if not ln.endswith("\n"):
                    raise ValueError("unterminated realtime log line")
                r = json.loads(ln)
                d = r.get("day", "")
                if not d or d < since:
                    excluded_log_rows["missing_day" if not d else "out_of_window"] += 1
                    continue
                k = (r.get("provider") or "?", d)
                log_pd[k] = log_pd.get(k, 0.0) + float(r.get("cost") or 0)
            except Exception:
                skipped += 1                                     # a malformed line is DROPPED realtime spend — count it, never lose it silently
                continue
    return log_pd, skipped, excluded_log_rows
