"""Read and render the gate's configured intent-family budgets."""
import json
import shlex

from spendguard.store import configuration as config
from spendguard.store.call_corpus import resolve_calls_intent_spend
from spendguard.store.spend_search import unfinished_exposure_of

DEFAULT_FAMILY_WARN_FRACTION = 0.8
FAMILY_CAP_RAISE_MULTIPLIER = 2
FAMILY_CAP_MINIMUM_RAISE_USD = 1.0


def intent_family_budget_statuses():
    """Return current metered family spend using the admission ledger aggregate.

    `spent` is measured. The estimate for unfinished calls is separate and counts toward the state.
    """
    caps = dict(config.reclaim_config_value("caps", "intent_caps", {}) or {})
    window = config.intent_cap_window_s()
    warning = float(config.reclaim_config_value("caps", "intent_cap_warn_fraction", DEFAULT_FAMILY_WARN_FRACTION))
    result = []
    for pattern in caps:
        if not isinstance(pattern, str) or not pattern.endswith(":*"):
            continue
        cap = config.matching_intent_family_caps(pattern[:-1])[pattern]
        spent = resolve_calls_intent_spend(pattern[:-1], window, family=True)
        unfinished = unfinished_exposure_of(spent)
        counted = spent + unfinished.estimated_usd                  # what admission compares with the cap
        fraction = counted / cap if cap else (float("inf") if counted else 0.0)
        state = "EXHAUSTED" if counted >= cap else "NEAR" if fraction >= warning else "OK"
        result.append(dict(pattern=pattern, spent=spent, cap=cap, fraction=fraction, window_s=window, state=state,
                           **unfinished.report_fields()))
    return result


def intent_family_budget_lines():
    """Render family budgets and executable remediation without mixing subscription value."""
    statuses = intent_family_budget_statuses()
    if not statuses:
        return ["Intent family caps: none configured"]
    lines = ["Intent family caps (real metered spend):"]
    for item in statuses:
        lines.append(f"  {item['pattern']}: ${item['spent']:.6f} / ${item['cap']:.6f} "
                     f"({item['fraction']:.1%}) over {item['window_s']}s — {item['state']}"
                     + (f" · plus ${item['unfinished_estimated_usd']:.6f} estimated for "
                        f"{item['unfinished_count']} unfinished call(s)" if item["unfinished_count"] else ""))
        if item["state"] != "OK":
            updated = dict(config.reclaim_config_value("caps", "intent_caps", {}) or {})
            updated[item["pattern"]] = max(item["cap"] * FAMILY_CAP_RAISE_MULTIPLIER,
                                           (item["spent"] + item["unfinished_estimated_usd"]) * FAMILY_CAP_RAISE_MULTIPLIER,
                                           FAMILY_CAP_MINIMUM_RAISE_USD)
            lines.append("    Raise cap: spendguard config set caps.intent_caps " + shlex.quote(json.dumps(updated)))
        if item["state"] == "EXHAUSTED":
            lines.append("    Metered calls refused → callers may degrade, e.g. honestreview NOT REVIEWED")
    return lines


def print_doctor_intent_family_budgets():
    """Report family cap status or its read failure in doctor output."""
    try:
        for family_line in intent_family_budget_lines():
            marker = "🔴" if "— EXHAUSTED" in family_line else "🟡" if "— NEAR" in family_line else "🟢"
            print(f"  {marker} {family_line}")
    except Exception as family_error:
        print(f"  🔴 Intent family caps unavailable: {family_error}")
