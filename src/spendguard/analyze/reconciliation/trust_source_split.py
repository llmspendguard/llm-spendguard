"""Collect provider batch sources and the self-reported realtime capture floor."""

# A positive difference means the local log missed ledger-recorded calls.
# A negative difference means the ledger missed calls seen in the log. Neither
# direction is evidence of double-counting against provider-attested billing.
def realtime_capture_verdict(floor, ledger):
    """Describe differences between the local log and the ledger without asserting billing truth."""
    if floor is None:
        return {"level": "unknown", "msg": "realtime log unavailable; capture cannot be checked"}
    gap = round(ledger - floor, 2)
    if gap > 0:
        return {"level": "warn", "msg": f"log below ledger by ${gap:.2f} = realtime-log capture loss"}
    if gap < 0:
        return {"level": "warn", "msg": f"log above ledger by ${-gap:.2f} = ungated/missed realtime"}
    return {"level": "ok", "msg": "realtime log and ledger agree"}


# Present the same capture and coverage fields carried by the structured report.
# A log read error is distinct from an unavailable provider usage source.
def realtime_provider_coverage():
    """Name the provider source that the current checks cannot verify."""
    return {"status": "partial", "gaps": ["realtime not provider-verified: no admin/usage source configured"]}


def overall_trust_level(batch_level, capture_level, report):
    """Combine runnable checks while preserving alarm and unknown states."""
    levels = (batch_level, capture_level)
    if "alarm" in levels:
        return "alarm"
    if "unknown" in levels:
        return "unknown"
    if "warn" in levels or report.get("server_error") or report.get("server", {}).get("in_sync") is False:
        return "warn"
    return "ok"


def print_realtime_capture(report):
    """Print the realtime capture result and its coverage gaps."""
    if "realtime_capture" not in report:
        return
    print(f"  realtime ledger: ${report['ledger']['realtime']:.2f}; log floor: "
          + (f"${report['self_reported_floor']:.2f}" if report['self_reported_floor'] is not None else "unavailable"))
    print(f"  realtime capture: {report['realtime_capture']['msg']}")
    print("  coverage: partial — not fully verified")
    for gap in report["coverage"]["gaps"]:
        print(f"  coverage gap: {gap}")
    if report.get("realtime_floor_error"):
        print(f"  realtime log error: {report['realtime_floor_error']}")





# Inject the reader so this module does not acquire an admission-domain dependency.
# Its exception remains an explicit missing-evidence result, including import failures.
def read_realtime_capture_floor(since, read_by_day):
    """Read the self-reported realtime log; a read failure is an explicit gap."""
    try:
        rows, _ = read_by_day(since=since)
        return round(sum(v for d, v in rows.items() if str(d) >= str(since)), 2), None
    except Exception as exc:
        return None, f"{type(exc).__name__}: {exc}"


# Each supplied reader owns its provider boundary and can fail independently.
# A failed provider remains unknown; successful providers retain their own totals.
def collect_provider_attested_batches(since, read_openai, read_anthropic):
    """Read each provider independently; failed pulls remain unknown."""
    since = str(since)
    results = {}
    for provider in ("openai", "anthropic"):
        try:
            if provider == "openai":
                rows, _ = read_openai()
            else:
                rows, _ = read_anthropic(since=since)
            results[provider] = round(sum(v for d, v in rows.items() if str(d) >= since), 2)
        except Exception:
            results[provider] = None
    return results
