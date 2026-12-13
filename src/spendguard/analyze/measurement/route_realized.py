"""Read-only realized-routing history from the calls ledger. No calls, probes, or prices."""

from ...capability_cli_parsing import add_registered_cli_argument

import argparse
from pathlib import Path

from ...store.configuration.config_accessors import get_db_path
from ...store.spend_search.ledger_read_accessors import (
    get_ledger_calls_table,
    read_ledger_table_exists,
    read_routing_history,
    resolve__attach_corpus_call_time_disclosure,
    resolve__reattach_corpus_call_time_disclosure,
    resolve_normalize_ledger_time_bound,
)


def _route_call_corpus_missing():
    return not Path(get_db_path()).exists() or not read_ledger_table_exists(get_ledger_calls_table())


def route_realized_report(intent, *, since=None, as_of=None, limit=20):
    # An install with no call corpus has empty history; observing it must not initialize SQLite.
    if _route_call_corpus_missing():
        bounds = tuple((parameter, operator, resolve_normalize_ledger_time_bound(value, parameter, operator))
                       for parameter, operator, value in (("since", ">=", since), ("as_of", "<=", as_of))
                       if value not in (None, ""))
        return resolve__attach_corpus_call_time_disclosure({"intent": intent, "window": {"since": since, "as_of": as_of, "field": "ts"},
                "totals": {"jobs": 0, "billed_cost": 0.0, "billed_jobs": 0,
                           "zero_cost_jobs": 0, "unknown_routing_jobs": 0},
                "by_executor_lane": [], "by_served_model": [], "model_drift": [],
                "fell": {"total_fell_jobs": 0, "by_fell_reason": [], "by_fell_from": [],
                         "by_redirect_reason": []},
                "shares": {"metered_share_jobs": None, "metered_share_cost": None,
                           "zero_lane_share_jobs": None, "unknown_share_jobs": None},
                "samples": [], "caveats": ["no calls found for this intent in the requested ts window"]}, None, bounds)
    return read_routing_history(intent, since=since, as_of=as_of, limit=limit)


def routing_summary(intent, *, since=None, as_of=None):
    """Compact advise block, derived from the same full-report aggregation."""
    report = route_realized_report(intent, since=since, as_of=as_of, limit=0)
    return resolve__reattach_corpus_call_time_disclosure(
        {"window": report["window"], "by_executor_lane": report["by_executor_lane"],
         "shares": report["shares"]}, report)


def cmd(rest):
    ap = argparse.ArgumentParser(prog="spendguard route-realized")
    add_registered_cli_argument(ap, 'route-realized/route_realized.cmd/ap/--intent')
    add_registered_cli_argument(ap, 'route-realized/route_realized.cmd/ap/--since')
    add_registered_cli_argument(ap, 'route-realized/route_realized.cmd/ap/--as-of')
    add_registered_cli_argument(ap, 'route-realized/route_realized.cmd/ap/--limit', type=int)
    add_registered_cli_argument(ap, 'route-realized/route_realized.cmd/ap/--json')
    a = ap.parse_args(rest)
    report = route_realized_report(a.intent, since=a.since, as_of=a.as_of, limit=a.limit)
    from ...interface import print_realized_routing_cli_result
    return print_realized_routing_cli_result(route_realized_report, report, a.intent, a.json)
