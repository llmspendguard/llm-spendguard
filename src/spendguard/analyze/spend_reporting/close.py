"""Monthly CLOSE (client view) — the local half of the close statement.

Prints the month's PROVIDER-TRUTH totals (computed locally from the providers' own usage/cost APIs —
same rows `spendguard truth --push` syncs), and for the CURRENT month adds priced-batch dollar coverage.
The full attributed statement — classes, projects,
teams, per-provider residual — lives on the org server (`/statements`, CSV export), which reconciles
its ledger against the truth rows this machine pushes. `--csv` writes the local view for records.

CLI: `spendguard close [--month YYYY-MM] [--csv PATH]`. Zero LLM spend.
"""

from ...capability_cli_parsing import add_registered_cli_argument
import datetime


def month_window(month):
    """(start, end) ISO dates for YYYY-MM."""
    y, m = int(month[:4]), int(month[5:7])
    start = f"{month}-01"
    end = f"{y + 1}-01-01" if m == 12 else f"{y}-{m + 1:02d}-01"
    return start, end


def build_close(month):
    """{month, providers: [{provider, usd, days}], total_usd, current_month, forecast?} from local
    provider truth. For the OPEN month with ≥5 observed days, forecast = MTD + remaining calendar days ×
    the observed daily median (p50) / 90th-percentile (p90) — a RUN-RATE projection, labeled as such
    (it extrapolates the month's own daily distribution; it does not model planned jobs)."""
    from ... import truth
    start, end = month_window(month)
    per = {}
    days = {}
    by_day = {}
    unusable = []
    for r in truth.rows(since=start):
        if start <= r["day"] < end:
            # A ROW THAT CANNOT BE ADDED UP IS NOT WORTH ZERO. `r["usd"]` went straight into the month's
            # arithmetic: a None or a string from a provider export raises here, and `usd or 0` — the
            # obvious "fix" — would silently drop real money out of a month-end close instead. Neither is
            # acceptable in the number that closes the books, so an unusable row is EXCLUDED and NAMED,
            # and the caller gets the count alongside the total.
            usd = r["usd"]
            if not isinstance(usd, (int, float)) or isinstance(usd, bool):
                unusable.append({"provider": r.get("provider"), "day": r.get("day"), "usd": repr(usd)[:40]})
                continue
            per[r["provider"]] = per.get(r["provider"], 0.0) + usd
            days.setdefault(r["provider"], set()).add(r["day"])
            by_day[r["day"]] = by_day.get(r["day"], 0.0) + usd
    providers = [{"provider": p, "usd": round(v, 6), "days": len(days[p])}
                 for p, v in sorted(per.items(), key=lambda kv: -kv[1])]
    today = datetime.date.today()
    out = {"month": month, "providers": providers,
           "total_usd": round(sum(p["usd"] for p in providers), 6),
           "current_month": month == today.strftime("%Y-%m")}
    if unusable:
        # SURFACED, not swallowed. A close whose total silently omits rows is the failure this whole
        # module exists to prevent; the count travels with the number it is missing from.
        out["unusable_rows"] = unusable
        import sys as _sys
        _sys.stderr.write(f"[close] WARN {len(unusable)} truth row(s) had a non-numeric usd and are "
                          f"EXCLUDED from the {month} total — e.g. {unusable[0]}\n")
    if out["current_month"] and len(by_day) >= 5:
        daily = sorted(by_day.values())
        p50 = daily[len(daily) // 2]
        p90 = daily[min(len(daily) - 1, int(0.9 * (len(daily) - 1) + 0.999))]
        last_dom = (datetime.date(today.year + (today.month == 12), today.month % 12 + 1, 1)
                    - datetime.timedelta(days=1)).day
        remaining = max(0, last_dom - today.day)
        out["forecast"] = {"days_observed": len(by_day), "remaining_days": remaining,
                           "p50_usd": round(out["total_usd"] + remaining * p50, 2),
                           "p90_usd": round(out["total_usd"] + remaining * p90, 2)}
    return out


def to_csv(stmt):
    lines = [f"# Monthly close (client provider-truth view),{stmt['month']}",
             f"total_usd,{stmt['total_usd']:.2f}", "", "provider,usd,days"]
    lines += [f"{p['provider']},{p['usd']:.2f},{p['days']}" for p in stmt["providers"]]
    return "\n".join(lines) + "\n"


def main(argv=None):
    import sys, argparse
    ap = argparse.ArgumentParser(prog="spendguard close",
                                 description="monthly close, client view: provider-truth totals (+ leak line for the current month)")
    add_registered_cli_argument(ap, 'close/close.main/ap/--month', default=datetime.date.today().strftime('%Y-%m'))
    add_registered_cli_argument(ap, 'close/close.main/ap/--csv')
    add_registered_cli_argument(ap, 'close/close.main/ap/--account')
    a = ap.parse_args(sys.argv[2:] if argv is None else argv)
    # PARSE IT, do not eyeball its shape. `len==7 and [4]=="-"` accepts '2024-ab' and '2024-99', which
    # then reach int() inside month_window and raise a bare ValueError from three frames down — or, for
    # '2024-99', build a window no row can ever fall in and close the month at $0.00 without complaint.
    try:
        datetime.date(int(a.month[:4]), int(a.month[5:7]), 1)
    except (ValueError, TypeError):
        print("close: --month must be YYYY-MM (a real year and month, e.g. 2026-08)"); return 2
    s = build_close(a.month)
    print(f"monthly close — {s['month']}   provider truth Σ ${s['total_usd']:,.2f}")
    # A close reads billed totals, which cannot establish whether every batch is accounted for. The period audit
    # inventories provider batches, including older batches with unknown costs, and is the source of that verdict.
    print("  batch completeness: not evaluated — close does not inventory all batches; run `spendguard saas reconcile`")
    for p in s["providers"]:
        print(f"  {p['provider']:<12} ${p['usd']:>10,.2f}   ({p['days']} billed days)")
    if not s["providers"]:
        print("  (no provider spend found for this month)")
    if s["current_month"]:
        f = s.get("forecast")
        if f:
            print(f"  run-rate forecast: month-end ~${f['p50_usd']:,.2f} (p50) … ${f['p90_usd']:,.2f} (p90) "
                  f"— {f['days_observed']} observed days × {f['remaining_days']} remaining (extrapolation, not a plan)")
        try:                                        # priced-batch dollar coverage for the open month
            from ... import ledger_sync
            line = ledger_sync.leak_line(month_window(a.month)[0])
            if line:
                print("  " + line)
        except Exception:
            print("  ⚠ dollar coverage of priced batches could not be evaluated for the open month")
    if a.account:
        print("  ── account axis (shared provider account) ──")
        print("  truth above is ACCOUNT-wide: on a shared account, each org's /statements residual includes")
        print("  its sibling orgs' spend. Dollar coverage of priced batches for the open month:")
        try:
            from ... import ledger_sync
            line = ledger_sync.leak_line(month_window(a.month)[0])
            print("  " + (line or "leak line unavailable"))
        except Exception:
            print("  ⚠ dollar coverage of priced batches could not be evaluated")
        print("  per-org residuals: each org's /statements (owner org carries the account truth)")
    print("  full attributed statement (classes/projects/teams + named residual): your org server → /statements")
    if a.csv:
        with open(a.csv, "w") as f:
            f.write(to_csv(s))
        print(f"  wrote {a.csv}")
    return 0
