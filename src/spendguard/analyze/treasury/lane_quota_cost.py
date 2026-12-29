"""Measured lane token cost and fail-closed plan-quota admission."""
import fcntl
import hashlib
import json
import os

from spendguard.platform import platform_accessors as _platform_accessors
from ... import config, lane_economics, lane_registry
from spendguard.store.spend_search.ledger_read_contracts import LEDGER_CALLS_TABLE, LedgerReadCorruptDatabaseError, LedgerReadOpenError, LedgerReadTableAbsent, LedgerReadTimeout, LedgerSQLReadRequest
from spendguard.store.spend_search.ledger_read_accessors import resolve_read_ledger_sql as read_ledger_sql

MIN_SAMPLES_FOR_MEASURED = 5
MAX_PLAN_FRACTION_DEFAULT = 0.05
UNMEASURED_FANOUT_REFUSE_SIZE = 3
AVOID_CLAUDE_LANE_DEFAULT = True
DEGRADED_LANE_TOKEN_COST_BASIS = "degraded_cached_max"
DEGRADED_LANE_TOKEN_COST_REFUSAL = "lane token cost evidence is degraded; refusing admission closed"
LANE_TOKEN_COST_MAXIMA_STATE_NAME = "lane_token_cost_maxima"
LANE_TOKEN_COST_MAXIMA_LOCK_SUFFIX = ".lock"
LANE_TOKEN_COST_MAXIMA_BACKUP_COUNT = 0


def __getattr__(name):
    """Preserve the historical quota exception export through its owning context."""
    if name == "PlanQuotaRefusal":
        return _platform_accessors.resolve_plan_quota_refusal()
    raise AttributeError(name)


class DegradedLaneTokenCostSnapshot(dict):
    """Durable last-known maxima returned only when an authoritative read expires."""

    authoritative = False


def _durable_lane_cost_scope_key(intent):
    """Identify one ledger and intent without exposing either in the state-file schema."""
    identity = json.dumps(
        [os.path.realpath(os.fspath(config.db_path())), intent],
        separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()


def _durable_lane_cost_state_path():
    return config.state_path(LANE_TOKEN_COST_MAXIMA_STATE_NAME)


def _write_authoritative_lane_cost_maxima(intent, measured_costs):
    """Merge authoritative costs into durable per-ledger maxima under a process lock."""
    state_path = _durable_lane_cost_state_path()
    lock_path = state_path.with_name(state_path.name + LANE_TOKEN_COST_MAXIMA_LOCK_SUFFIX)
    state_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as lock_handle:
        fcntl.flock(lock_handle, fcntl.LOCK_EX)

        def merge_scope_maxima(state):
            scopes = state.setdefault("scopes", {})
            scope = scopes.setdefault(_durable_lane_cost_scope_key(intent), {})
            for lane, measured in measured_costs.items():
                previous = scope.get(lane)
                measured_tokens = measured.get("tokens_per_call")
                previous_tokens = None if previous is None else previous.get("tokens_per_call")
                if previous is None or previous_tokens is None or (
                        measured_tokens is not None and measured_tokens > previous_tokens):
                    scope[lane] = dict(measured)
                elif measured.get("samples", 0) > previous.get("samples", 0):
                    previous["samples"] = measured["samples"]

        config.update_json(state_path, merge_scope_maxima, reason=LANE_TOKEN_COST_MAXIMA_STATE_NAME,
                           keep_backups=LANE_TOKEN_COST_MAXIMA_BACKUP_COUNT, quarantine_unparseable=True)


def _read_degraded_lane_cost_maxima(intent):
    """Read durable maxima without ever mutating the degrade store."""
    try:
        state = json.loads(_durable_lane_cost_state_path().read_text())
        costs = state.get("scopes", {}).get(_durable_lane_cost_scope_key(intent))
        if not isinstance(costs, dict) or not costs:
            return None
        degraded = DegradedLaneTokenCostSnapshot({
            lane: {**cost, "basis": DEGRADED_LANE_TOKEN_COST_BASIS}
            for lane, cost in costs.items() if isinstance(cost, dict)
        })
        return degraded or None
    except (OSError, ValueError, TypeError):
        return None


def _configured_bool(section, key, env_name, default):
    raw = os.environ.get(env_name)
    if raw is None:
        raw = config._cfg_get(section, key, default)
    if isinstance(raw, bool):
        return raw
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


def max_plan_fraction():
    raw = os.environ.get("SPENDGUARD_MAX_PLAN_FRACTION")
    if raw is None:
        raw = config._cfg_get("routing", "max_plan_fraction", MAX_PLAN_FRACTION_DEFAULT)
    try:
        return min(1.0, max(0.0, float(raw)))
    except (TypeError, ValueError):
        return MAX_PLAN_FRACTION_DEFAULT


def avoid_anthropic_lane_enabled():
    return _configured_bool("routing", "avoid_claude_lane", "SPENDGUARD_AVOID_CLAUDE_LANE",
                            AVOID_CLAUDE_LANE_DEFAULT)


def measured_lane_token_cost(intent=None):
    """Ledger-derived average tokens/call, preferring an adequately sampled intent slice."""
    lane_expr = "COALESCE(NULLIF(resolved_lane,''),NULLIF(executor,''))"
    params = (intent,) if intent else ()
    suffix = " AND intent=?" if intent else ""
    average_sql = "CASE WHEN COUNT(in_tok)=COUNT(*) AND COUNT(out_tok)=COUNT(*) THEN AVG(in_tok+out_tok) END"
    query = (f"SELECT {lane_expr}, COUNT(*), {average_sql} "
             f"FROM calls WHERE {lane_expr} IS NOT NULL{suffix} GROUP BY {lane_expr}")
    try:
        intent_rows = {str(lane): (int(count), float(avg) if avg is not None else None)
                       for lane, count, avg in (row.values for row in read_ledger_sql(
                           LedgerSQLReadRequest(
                               query, params, required_tables=(LEDGER_CALLS_TABLE,))))}
        global_rows = read_ledger_sql(LedgerSQLReadRequest(
            f"SELECT {lane_expr}, COUNT(*), {average_sql} "
            f"FROM calls WHERE {lane_expr} IS NOT NULL GROUP BY {lane_expr}",
            required_tables=(LEDGER_CALLS_TABLE,)))
    except (LedgerReadTimeout, LedgerReadCorruptDatabaseError):
        degraded_costs = _read_degraded_lane_cost_maxima(intent)
        if degraded_costs is None:
            raise
        return degraded_costs
    except (LedgerReadOpenError, LedgerReadTableAbsent):
        # A fresh installation has no measurements; quota admission already
        # represents that as unmeasured. Incomplete settlements still raise.
        return {}
    out = {}
    for lane, count, avg in (row.values for row in global_rows):
        lane = str(lane)
        chosen_count, chosen_avg = intent_rows.get(lane, (int(count), float(avg) if avg is not None else None))
        if chosen_count < MIN_SAMPLES_FOR_MEASURED:
            chosen_count, chosen_avg = int(count), float(avg) if avg is not None else None
        out[lane] = {"tokens_per_call": chosen_avg, "samples": chosen_count,
                     "basis": ("unknown" if chosen_avg is None else
                               "measured" if chosen_count >= MIN_SAMPLES_FOR_MEASURED else "unmeasured")}
    try:
        _write_authoritative_lane_cost_maxima(intent, out)
    except (OSError, ValueError, TypeError):
        # The ledger remains authoritative. Failure to refresh optional degrade evidence
        # must not turn a successful authoritative read into a quota outage.
        pass
    return out


def anthropic_lane_names():
    return {name for name in lane_registry.all_lanes()
            if (lane_registry.lane_spec(name) or {}).get("provider") == "anthropic"}


def apply_anthropic_avoidance(candidate_lanes, *, auth_over_quota=False):
    candidates = list(candidate_lanes)
    if not avoid_anthropic_lane_enabled():
        return candidates
    anthropic = anthropic_lane_names()
    alternatives = [lane for lane in candidates if lane not in anthropic]
    if alternatives:
        return alternatives
    if candidates and not auth_over_quota:
        raise _platform_accessors.resolve_plan_quota_refusal()("Anthropic is the sole ready+capable lane; refusing plan quota while "
                               "routing.avoid_claude_lane is on (pass auth_over_quota=True to authorize).")
    return candidates


def estimate_lane_quota(calls_per_lane, *, intent=None, headroom_rows=None, token_costs=None):
    """Return auditable per-lane quota projections without inventing an unknown cap."""
    headroom_rows = list(headroom_rows if headroom_rows is not None else _platform_accessors.resolve_lane_headroom(do_fetch=True))
    by_lane = {row.get("lane"): row for row in headroom_rows}
    economics = {row.get("lane"): row for row in lane_economics.economics(headroom_rows=headroom_rows)}
    token_costs = token_costs if token_costs is not None else measured_lane_token_cost(intent)
    cost_evidence_degraded = isinstance(token_costs, DegradedLaneTokenCostSnapshot)
    statements = []
    for lane, n_calls in calls_per_lane.items():
        cost = token_costs.get(lane) or {"tokens_per_call": None, "samples": 0, "basis": "unmeasured"}
        per_call = cost.get("tokens_per_call")
        est_tokens = float(n_calls) * float(per_call) if per_call is not None else None
        headroom = by_lane.get(lane) or {}
        binding = (economics.get(lane) or {}).get("binding") or {}
        cap = binding.get("cap")
        if cap is None:
            measured_caps = lane_economics.measured_lane_caps(lane)
            cap = min((row["cap"] for row in measured_caps), default=None)
        remaining_pct = headroom.get("remaining_pct")
        quota_known = bool(headroom.get("known") and cap is not None and remaining_pct is not None)
        pct = (100.0 * est_tokens / cap) if est_tokens is not None and cap else None
        projected = (float(remaining_pct) - pct) if remaining_pct is not None and pct is not None else None
        rate = binding.get("eff_usd_per_tok")
        statements.append({"lane": lane, "calls": int(n_calls), **cost, "est_tokens": est_tokens,
                           "cap_tokens": cap, "pct_of_cap": pct, "live_remaining_pct": remaining_pct,
                           "quota_known": quota_known,
                           "cost_evidence_degraded": cost_evidence_degraded,
                           "projected_remaining_after": projected,
                           "effective_token_usd": est_tokens * rate if est_tokens is not None and rate is not None else None})
    return statements


def quota_preflight(calls_per_lane, *, intent=None, auth_over_quota=False, headroom_rows=None, token_costs=None,
                    emit=None, lane_capacities=None):
    statements = estimate_lane_quota(calls_per_lane, intent=intent, headroom_rows=headroom_rows,
                                     token_costs=token_costs)
    refusals = []
    # Preserve whether known headroom was exceeded separately from other refusals.
    exhausted = False
    limit_pct = max_plan_fraction() * 100.0
    for row in statements:
        pct = row["pct_of_cap"]
        row["statement"] = (f"quota lane={row['lane']} calls={row['calls']} est_tokens={row['est_tokens']} "
                            f"effective_token_usd={row['effective_token_usd']} pct_of_cap={pct} "
                            f"headroom={row['live_remaining_pct']}% basis={row['basis']} samples={row['samples']}")
        if emit:
            emit(row["statement"])
        if row["cost_evidence_degraded"] and row["calls"]:
            refusals.append(f"{row['lane']}: {DEGRADED_LANE_TOKEN_COST_REFUSAL}")
        if not row["quota_known"]:
            continue
        if row["basis"] != "measured" and row["calls"] > UNMEASURED_FANOUT_REFUSE_SIZE:
            refusals.append(f"{row['lane']}: unmeasured quota cost for fan of {row['calls']} calls")
        if pct is None:
            if row["calls"] > UNMEASURED_FANOUT_REFUSE_SIZE:
                refusals.append(f"{row['lane']}: cap/headroom cannot be measured; refusing fan closed")
            continue
        if pct > limit_pct:
            refusals.append(f"{row['lane']}: projected {pct:.2f}% of cap exceeds authorized {limit_pct:.2f}%")
        if row["live_remaining_pct"] is None:
            refusals.append(f"{row['lane']}: live headroom unknown; projected {pct:.2f}% cannot be authorized")
        elif pct > float(row["live_remaining_pct"]):
            exhausted = True
            shortfall = pct - float(row["live_remaining_pct"])
            refusals.append(f"{row['lane']}: projected {pct:.2f}% exceeds headroom "
                            f"{float(row['live_remaining_pct']):.2f}% (shortfall {shortfall:.2f}%)")
    if refusals and not auth_over_quota:
        refusal_type = _platform_accessors.resolve_plan_quota_exhausted_refusal() if exhausted else _platform_accessors.resolve_plan_quota_refusal()
        raise refusal_type("; ".join(refusals) + "; pass auth_over_quota=True to authorize")
    return {"ok": not refusals or auth_over_quota, "refusals": refusals, "lanes": statements}


def planned_round_robin_lane_calls(call_count, lane_names, lane_capacities=None):
    """Project a fan in proportion to configured dispatch capacity.

    Runtime completions and health can shift work between lanes; this is an
    admission projection, not a guarantee about the eventual allocation.
    """
    names = list(lane_names)
    if not names:
        return {}
    capacities = [max(1, int((lane_capacities or {}).get(name) or 1)) for name in names]
    total_capacity = sum(capacities)
    shares = [divmod(int(call_count) * capacity, total_capacity) for capacity in capacities]
    extra = int(call_count) - sum(share for share, _ in shares)
    order = sorted(range(len(names)), key=lambda index: (-shares[index][1], index))
    allocated = {index for index in order[:extra]}
    result = {}
    for index, name in enumerate(names):
        result[name] = result.get(name, 0) + shares[index][0] + int(index in allocated)
    return result


def enforce_single_call_plan_fraction(lane, projected_tokens, *, auth_over_quota=False, headroom_rows=None,
                                      token_costs=None):
    # Single-call admission reads the routing snapshot; live multi-lane probes belong
    # to explicit preflights, outside the dispatch hot path.
    if headroom_rows is None:
        headroom_rows = _platform_accessors.resolve_lane_headroom(do_fetch=False)
    row = estimate_lane_quota({lane: 1}, headroom_rows=headroom_rows, token_costs=token_costs)[0]
    if row["cost_evidence_degraded"] and not auth_over_quota:
        raise _platform_accessors.resolve_plan_quota_refusal()(f"{lane}: {DEGRADED_LANE_TOKEN_COST_REFUSAL} "
                               "(pass auth_over_quota=True to authorize)")
    if not row["quota_known"]:
        return row
    cap = row.get("cap_tokens")
    if cap is None:
        if not auth_over_quota:
            raise _platform_accessors.resolve_plan_quota_refusal()(f"{lane}: plan availability cannot be measured; refusing call closed "
                                   "(pass auth_over_quota=True to authorize)")
        return row
    fraction = float(projected_tokens) / float(cap)
    if fraction > max_plan_fraction() and not auth_over_quota:
        raise _platform_accessors.resolve_plan_quota_refusal()(
            f"{lane}: projected call {projected_tokens} tokens / availability {cap} tokens = {fraction:.2%}, "
            f"above {max_plan_fraction():.2%}; pass auth_over_quota=True to authorize")
    return row


def handle_alternative_plan_share(*, lane, model, eligible_lanes, error=None,
                                  projected_tokens=None, token_costs=None, auth_over_quota=False):
    """Check or describe a protected alternative without marking its provider failed.

    A single eligible lane is the caller's only choice, so its original refusal remains
    the result. Other deliberate stops and provider errors are never converted here.
    """
    if error is None:
        if projected_tokens is None:
            return None
        try:
            enforce_single_call_plan_fraction(
                lane, projected_tokens, auth_over_quota=auth_over_quota, token_costs=token_costs)
        except _platform_accessors.resolve_plan_quota_refusal() as refusal:
            error = refusal
        else:
            return None
    if callable(eligible_lanes):
        eligible_lanes = eligible_lanes()
    if not isinstance(error, _platform_accessors.resolve_plan_quota_refusal()) or eligible_lanes <= 1:
        raise error
    return {"lane": lane, "model": model, "error": str(error), "share_refusal": True,
            "reason_class": "plan_share"}
