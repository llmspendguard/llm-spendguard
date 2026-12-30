"""Durable, serialized append of realtime capture records."""

import fcntl
import json
import os
import sys
import time

REALTIME_TORN_LINE_SUFFIX = " [unterminated realtime record]\n"


def append_realtime_records(log_path, pending, report_gap):
    """Append complete records and report uncertain writes without replaying them."""
    try:
        with open(log_path, "a+") as stream:
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
            stream.seek(0, os.SEEK_END)
            if stream.tell():
                stream.seek(stream.tell() - 1)
                if stream.read(1) != "\n":
                    stream.write(REALTIME_TORN_LINE_SUFFIX)
                    report_gap({}, ValueError("unterminated realtime log line"))
            for (day, provider, model), values in pending.items():
                calls, cost, in_tok, out_tok, cached = values
                stream.write(json.dumps({"day": day, "provider": provider, "model": model, "calls": calls,
                                         "cost": cost, "in_tok": in_tok, "out_tok": out_tok,
                                         "cached_in_tok": cached}) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
    except Exception as error:
        report_gap(pending, error)


def spool_capture_gap_diagnostic(payload, admission_accessors):
    """Try diagnostic destinations in order, containing all spool failures."""
    # The timestamp belongs to the durable marker, so health can report its
    # actual waiting age after later queue rewrites change the file mtime.
    recorded = {**payload, "spooled_at": time.time()}
    try:
        for candidate in admission_accessors.resolve_spend_event_retry_paths():
            try:
                admission_accessors.resolve_append_admission_deadletter(candidate, recorded)
                return candidate
            except Exception:
                continue
    except Exception:
        pass
    return None


def record_realtime_log_gap(pending, error, admission_accessors):
    """Keep uncertain log writes as diagnostics, never replay them as ledger charges."""
    marker = {"capture_gap": True, "realtime_log_gap": True, "error": repr(error),
              "records": [{"day": day, "provider": provider, "model": model, "values": values}
                          for (day, provider, model), values in pending.items()]}
    retry_path = spool_capture_gap_diagnostic(marker, admission_accessors)
    try:
        description = admission_accessors.resolve_describe_spend_event_retry_spool(retry_path)
        if retry_path is None:
            description += "; DURABLE MARKER FAILED"
        print(f"[spendguard] CAPTURE GAP: realtime log append failed ({error!r}); "
              f"diagnostic {description}", file=sys.stderr)
    except Exception:
        pass
