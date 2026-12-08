"""Compare provider-attested batch billing and local realtime capture against ledger records.

Only the batch comparison can raise a provider double-count alarm or block a push.
The realtime log is a self-reported capture floor, not provider billing.
"""

from ...capability_cli_parsing import registered_cli_option_token

from ... import config
from .trust_source_split import (print_realtime_capture, provider_attested_batches, realtime_capture_floor,
                                 realtime_capture_verdict)

WARN_FRAC = 0.15      # |recorded − truth| / truth beyond this → WARN
ALARM_RATIO = 1.4     # recorded ≥ this × truth → ALARM (almost certainly double-counting / accumulation)


def verdict(truth, recorded):
    """PURE: classify a recorded total against provider truth. Returns (level, message). level ∈
    unknown | ok | warn | alarm. truth=None (fetch failed) → UNKNOWN (never silently 'ok')."""
    if truth is None:
        return ("unknown", "provider truth UNKNOWN — billing fetch failed; cannot verify (fix the key/network), do NOT trust the total")
    if truth <= 0:
        return ("ok" if (recorded or 0) <= 0 else "warn",
                f"provider shows $0 but recorded ${recorded:.2f}" if (recorded or 0) > 0 else "no provider spend this period")
    ratio = (recorded or 0) / truth
    pct = (ratio - 1) * 100
    if ratio >= ALARM_RATIO:
        return ("alarm", f"recorded ${recorded:.2f} is {ratio:.2f}× the provider-billed ${truth:.2f} — likely DOUBLE-COUNT / accumulation")
    if abs((recorded or 0) - truth) / truth > WARN_FRAC:
        return ("warn", f"recorded ${recorded:.2f} vs provider-billed ${truth:.2f} ({pct:+.0f}%) — investigate")
    return ("ok", f"recorded ${recorded:.2f} ≈ provider-billed ${truth:.2f} ({pct:+.0f}%)")



def provider_truth(since=None):
    """Return provider-attested batch total, or None for an incomplete pull."""
    providers = provider_attested_batches(since)
    return None if any(v is None for v in providers.values()) else round(sum(providers.values()), 2)


def ledger_spend_kind(since, kind):
    """Read captured spend for one ledger kind, excluding mirrored reconciliation rows."""
    import spendguard.manage.admission.admission_accessors as budget
    rows = budget.resolve_by_day(kind=kind, since=since, exclude_reconciled=True)
    return round(sum(rows.values()), 2)


def attach_trust_server_crosscheck(out, since):
    """Attach the server crosscheck or its explicit failure."""
    try:
        from ...egress import saas_accessors
        x = saas_accessors.resolve_crosscheck(since=since)
        if x.get("error"):
            # A crosscheck that FAILED (network/auth) is NOT the same as "no server": dropping it left the CLI
            # silent and the overall level untouched, so an UNVERIFIED server side read as fine. Surface it so
            # the run never claims a sync it did not confirm.
            out["server_error"] = x["error"]
        else:
            out["server"] = {"rows": x.get("server_rows"), "value_drift": x.get("value_drift"),
                             "server_only_stale": x.get("server_only"), "local_only": x.get("local_only"),
                             "in_sync": x.get("in_sync")}
    except Exception as e:
        out["server_error"] = f"{type(e).__name__}: {str(e)[:80]}"


# Keep the two evidence classes separate: only provider-attested batch costs
# support a billing comparison. The local realtime log is a capture floor and
# cannot prove the provider bill or establish that the ledger double-counted.
# Even matching realtime records leave a named provider-verification gap.
def trust_report(since=None, with_server=True):
    """Compare provider-attested batch billing and the local realtime capture floor with ledger rows."""
    since = since or config.month_start_utc()
    attested = provider_attested_batches(since)
    truth = None if any(v is None for v in attested.values()) else round(sum(attested.values()), 2)
    batch = ledger_spend_kind(since, "batch")
    realtime = ledger_spend_kind(since, "realtime")
    floor, floor_error = realtime_capture_floor(since)
    capture = realtime_capture_verdict(floor, realtime)
    gap = "realtime not provider-verified: no admin/usage source configured"
    out = {"since": since, "provider_attested": attested, "self_reported_floor": floor,
           "ledger": {"batch": batch, "realtime": realtime}, "realtime_capture": capture,
           "coverage_gaps": [gap]}
    if floor_error:
        out["realtime_floor_error"] = floor_error
    lvl, msg = verdict(truth, batch)
    out["ledger_verdict"] = {"level": lvl, "msg": msg}
    if with_server:
        attach_trust_server_crosscheck(out, since)
    out["level"] = lvl if lvl in ("alarm", "unknown") else "warn"  # realtime is not provider-verified
    return out



def cmd(argv=None):
    since = None
    if argv:
        for i, a in enumerate(argv):
            if a == registered_cli_option_token('trust/--since') and i + 1 < len(argv):
                since = argv[i + 1]
    r = trust_report(since=since)
    lv = r["ledger_verdict"]
    icon = {"ok": "🟢", "warn": "🟡", "alarm": "🔴", "unknown": "⚪"}.get(lv["level"], "·")
    print(f"TRUST CHECK — provider billing vs recorded (since {r['since']})")
    print(f"  {icon} batch ledger: {lv['msg']}")
    print_realtime_capture(r)
    if r.get("server"):
        s = r["server"]
        flag = "" if s.get("in_sync") else f"  ⚠ drift={s.get('value_drift')} stale-on-server={s.get('server_only_stale')} local-only={s.get('local_only')}"
        print(f"  server: {s.get('rows')} rows{flag}")
    elif r.get("server_error"):
        print(f"  server: ⚠ crosscheck FAILED — {r['server_error']} (server sync UNVERIFIED)")
    if lv["level"] == "alarm":
        print("  *** ALARM: the recorded total is far above provider billing — investigate double-count before trusting/pushing. ***")
    elif r["level"] == "unknown":
        print("  *** CANNOT VERIFY: provider billing fetch failed — do NOT trust the total (fix the key/network). ***")
    # Exit on the OVERALL level (r['level']) — which folds in server drift AND an unverifiable billing fetch — not
    # the ledger verdict alone. 'unknown' (couldn't fetch billing) exits a non-zero 3, so a daily/CI run never reads
    # a failed verification as success.
    return {"alarm": 2, "warn": 1, "unknown": 3}.get(r["level"], 0)
