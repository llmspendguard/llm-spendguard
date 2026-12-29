"""Explicitly generate the observed lane-failure decision table."""
import ast
import contextlib
from copy import deepcopy
import functools
import inspect
import os
import textwrap
from unittest.mock import patch

from spendguard.manage.token_operations import lane_recovery

LANE_FAILURE_DIMENSIONS = {
    "failure": ("generic", "timeout", "auth", "rejected", "success", "quota", "empty", "shape", "deliberate_stop",
                "http_transient", "transient_error", "prompt_cut", "prompt_over_limit"),
    "evidence": ("none", "marked", "served_then_rejected", "rejected_then_served", "stale_mark_new_success", "active_mark_new_success"),
    "choice": ("pinned", "substitute_available", "substitute_unavailable"),
    "no_metered_fallback": (False, True),
    "allow_metered_fallback": (False, True),
    "auth": ("yes", "no", "unknown"),
    "ledger_fails": (False, True),
    "cooling": (False, True),
    "lane_too_big": (False, True),
    "measurement": (False, True),
    "metered_only": (False, True),
    "images": (False, True),
    "schema": ("none", "strict"),
    "generation_knobs": (False, True),
    "base_fallback": (None, False, True),
    "metered_failure": (False, True),
    "intent_present": (False, True),
    "caller_intent": (False, True),
    "ready_alternate": (False, True),
    "executor": ("ambient", "pool", "lane", "other_lane", "api"),
    "quota_evidence": ("unmeasured", "unknown", "within", "over", "no_cap"),
    "auth_over_quota": (False, True),
    "lane_call_alerts": (False, True),
    "prior_announcement": (False, True),
    "tier_declared": (False, True),
    "invalid_recovery": (False, True),
    "avoid_lane": (False, True),
    "substitute_failure": (False, True),
    "guarded_entry": (False, True),
    "proactive_substitute": (False, True),
    "queue_deadline": ("default", "zero"),
    "retry_backoff": ("default", "zero"),
}
LANE_FAILURE_DIMENSION_EVIDENCE = {
    "failure": "src/spendguard/generate/execution/adapters.py:1713,1718,1737,1751,1779,1787,1803",
    "evidence": "src/spendguard/generate/execution/adapters.py:421,1906",
    "choice": "src/spendguard/generate/execution/adapters.py:427,432,1827",
    "no_metered_fallback": "src/spendguard/generate/execution/adapters.py:1814,1923",
    "allow_metered_fallback": "src/spendguard/generate/execution/adapters.py:1923",
    "auth": "src/spendguard/generate/execution/adapters.py:1803",
    "ledger_fails": "src/spendguard/generate/execution/adapters.py:427,1923",
    "cooling": "src/spendguard/generate/execution/adapters.py:1637",
    "lane_too_big": "src/spendguard/generate/execution/adapters.py:1634",
    "measurement": "src/spendguard/generate/execution/adapters.py:427",
    "metered_only": "src/spendguard/generate/execution/adapters.py:1062",
    "images": "src/spendguard/generate/execution/adapters.py:1613",
    "schema": "src/spendguard/generate/execution/adapters.py:1644,1718",
    "generation_knobs": "src/spendguard/generate/execution/adapters.py:680",
    "base_fallback": "src/spendguard/generate/execution/adapters.py:723,1110",
    "metered_failure": "src/spendguard/generate/execution/adapters.py:1958,1970,1110",
    "intent_present": "src/spendguard/generate/execution/adapters.py:1831,1837",
    "caller_intent": "src/spendguard/generate/execution/adapters.py:630,842,869,901,1831,1837",
    "ready_alternate": "src/spendguard/generate/execution/adapters.py:1837,1838",
    "executor": "src/spendguard/generate/execution/adapters.py:89,1614,1621",
    "quota_evidence": "src/spendguard/generate/execution/adapters.py:1664; src/spendguard/analyze/treasury/lane_quota_cost.py:258",
    "auth_over_quota": "src/spendguard/generate/execution/adapters.py:1665; src/spendguard/analyze/treasury/lane_quota_cost.py:277",
    "lane_call_alerts": "src/spendguard/generate/execution/lane_health.py:90,119,131",
    "prior_announcement": "src/spendguard/generate/execution/lane_health.py:70,92,133",
    "tier_declared": "src/spendguard/analyze/measurement/lane_servability.py:231,234",
    "invalid_recovery": "src/spendguard/manage/token_operations/lane_recovery.py:30,31",
    "avoid_lane": "src/spendguard/analyze/treasury/lane_quota_cost.py:164,170",
    "substitute_failure": "src/spendguard/generate/execution/adapters.py:1855,1862,1875,1882",
    "guarded_entry": "src/spendguard/generate/execution/adapters.py:1214,1216",
    "proactive_substitute": "src/spendguard/generate/execution/adapters.py:2878,2881,2908,2919",
    "queue_deadline": "src/spendguard/generate/execution/adapters.py:1895; src/spendguard/manage/token_operations/lane_recovery.py:25",
    "retry_backoff": "src/spendguard/manage/token_operations/lane_recovery.py:25,93",
}
LANE_FAILURE_HELD_CONSTANTS = {
    "prompt": {"value": "lane-grid fixture prompt", "evidence": "src/spendguard/generate/execution/adapters.py:1707"},
    "system": {"value": None, "evidence": "src/spendguard/generate/execution/adapters.py:1707"},
    "reasoning": {"value": "unset; no learned effort", "evidence": "src/spendguard/generate/execution/adapters.py:1707,2861"},
    "refuse_billed": {"value": "alias of no_metered_fallback", "evidence": "src/spendguard/interface/crossllm.py:327"},
    "mark_expiration": {"value": "fresh marks are current; stale marks exceed the configured TTL", "evidence": "src/spendguard/analyze/measurement/_lane_servability_evidence.py:29"},
    "cooldown": {"value": "suppressed; cooling is a categorical fixture input", "evidence": "tests/test_lane_failure_decision_grid.py:160,166"},
    "dispatch_aimd": {"value": "per-cell in-memory learned limits and timing; no governor waiters", "evidence": "tests/test_lane_failure_decision_grid.py:174; src/spendguard/manage/token_operations/dispatch.py:336,376"},
    "lane_timeout": {"value": "fixture returns immediately; timeout cap and floor cannot affect its outcome", "evidence": "src/spendguard/generate/execution/adapters.py:1690"},
    "ambient_executor": {"value": "pool with configured fixture lanes", "evidence": "src/spendguard/generate/execution/adapters.py:92,1614"},
    "skip_lane": {"value": "derived from metered_only and internal recovery calls", "evidence": "src/spendguard/generate/execution/adapters.py:1062,1900"},
    "quota_fixture": {"value": "controlled measured cost, headroom and cap evidence; admission remains real", "evidence": "src/spendguard/generate/execution/adapters.py:1664; src/spendguard/analyze/treasury/lane_quota_cost.py:258"},
    "labelled_admission": {"value": "plan admission permits the named model; managed dispatch admits without shedding", "evidence": "src/spendguard/generate/execution/adapters.py:842,1001"},
    "route_through_queue": {"value": "disabled for labelled calls", "evidence": "src/spendguard/generate/execution/adapters.py:1036"},
    "input_guard": {"value": "fixture prompt fits model input window", "evidence": "src/spendguard/generate/execution/adapters.py:2940"},
    "upstream_preconditions": {"value": "valid schema and fitting payload", "evidence": "src/spendguard/generate/execution/adapters.py:2928,2940"},
    "model": {"value": "fixture OpenAI model with lane mapping", "evidence": "src/spendguard/generate/execution/adapters.py:1609"},
    "ambient_configuration": {"value": "environment and user configuration replaced with fixture defaults; numeric settings varied separately", "evidence": "tests/lane_failure_categorical_model.py:lane_failure_configured_defaults"},
    "transport": {"value": "fixture lane executor, metered key lookup and storm route replace their real counterparts; the storm submit path and its tokenizer are not executed; socket and process creation forbidden", "evidence": "tests/test_lane_failure_decision_grid.py:observe_lane_failure_cell"},
}
LANE_FAILURE_SETTING_NAMES = ("attempts", "backoff_s", "backoff_multiplier", "queue_deadline_s", "queue_poll_s", "lane_json_reask")


@contextlib.contextmanager
def cache_lane_failure_fixture_model_facts():
    """Reuse real read-only facts while the isolated fixture catalog stays fixed."""
    from spendguard.store.reference_data import model_catalog, models, pricing

    cached_facts = functools.cache(models.facts)
    attempted_mutations = []

    def isolated_model_facts(model):
        return deepcopy(cached_facts(model))

    def reject_model_facts_mutation(*args, **kwargs):
        attempted_mutations.append((args, kwargs))
        raise AssertionError("A lane fixture attempted to modify cached model facts")

    with (patch.object(models, "facts", isolated_model_facts),
          patch.object(models, "add_fact", reject_model_facts_mutation),
          patch.object(models, "clear_fact", reject_model_facts_mutation),
          patch.object(pricing, "max_output", functools.cache(pricing.max_output)),
          patch.object(model_catalog, "model_record", functools.cache(model_catalog.model_record))):
        yield
        assert not attempted_mutations, "A lane fixture attempted to modify cached model facts"


def lane_failure_configured_defaults():
    """Read product defaults without inheriting configuration or environment overrides."""
    from spendguard import config

    with patch.dict(os.environ, {}, clear=True), patch.object(config, "_cfg_get", lambda section, key, default=None: default):
        return derive_lane_failure_product_defaults()


def derive_lane_failure_product_defaults():
    # Recover the defaults passed by the actual call sites instead of keeping another copy.
    from spendguard.analyze.measurement import lane_servability
    from spendguard.generate.execution import adapters, lane_health
    from spendguard.analyze.treasury import lane_quota_cost

    defaults = {}
    for owner in (adapters._call_once, lane_recovery.retry_free_lane,
                  lane_recovery.lane_retry_delay, lane_recovery._lane_retry_delay_for_result):
        tree = ast.parse(textwrap.dedent(inspect.getsource(owner)))
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call)
                    and ((isinstance(node.func, ast.Attribute) and node.func.attr == "recovery_setting")
                         or (isinstance(node.func, ast.Name) and node.func.id == "recovery_setting"))
                    and len(node.args) >= 2
                    and isinstance(node.args[0], ast.Constant) and node.args[0].value in LANE_FAILURE_SETTING_NAMES):
                value = node.args[1]
                if isinstance(value, ast.Constant):
                    default = value.value
                elif isinstance(value, ast.Attribute) and isinstance(value.value, ast.Name) and value.value.id == "lane_recovery":
                    default = getattr(lane_recovery, value.attr)
                else:
                    raise ValueError(f"Unsupported recovery default: {ast.dump(value)}")
                key = node.args[0].value
                if key in defaults and defaults[key] != default:
                    raise ValueError(f"Conflicting recovery defaults for {key}")
                defaults[key] = default
    missing = set(LANE_FAILURE_SETTING_NAMES) - defaults.keys()
    if missing:
        raise ValueError(f"Recovery defaults not found: {sorted(missing)}")
    result = {key: lane_recovery.recovery_setting(key, defaults[key]) for key in LANE_FAILURE_SETTING_NAMES}
    base_default = str(adapters.config._cfg_get("advisor", "base_fallback_default", True)).strip().lower() \
        not in ("0", "false", "no", "off")
    result.update({
        "base_fallback_default": base_default,
        "max_plan_fraction": lane_quota_cost.max_plan_fraction(),
        "mark_ttl_hours": lane_servability._int_cfg(
            "mark_ttl_hours", lane_servability._LANE_MARK_TTL_HOURS_DEFAULT, "SPENDGUARD_LANE_MARK_TTL_HOURS"),
        "guarded_retries": inspect.signature(adapters.call).parameters["retries"].default,
        "pool_cooldown_s": lane_health._pool_cooldown_s(),
        "max_quota_cool_s": lane_health._max_quota_cool_s(),
    })
    return result


def lane_failure_unreachable_reason(cell):
    # Inputs describe independent request and environment facts; bypassed branches remain reachable requests.
    return None


def lane_failure_table_header():
    return {"dimensions": LANE_FAILURE_DIMENSIONS, "dimension_evidence": LANE_FAILURE_DIMENSION_EVIDENCE,
            "defaults": lane_failure_configured_defaults(), "held_constant": LANE_FAILURE_HELD_CONSTANTS,
            "out_of_scope_arcs": {
                "src/spendguard/generate/execution/adapters.py:661→662": "invalid model contract rejected before dispatch",
                "src/spendguard/generate/execution/adapters.py:693→694": "undeclared generation parameter rejected before dispatch",
                "src/spendguard/generate/execution/adapters.py:1469→1471": "image preparation; image requests bypass lanes",
                "src/spendguard/generate/execution/adapters.py:1471→1472": "image preparation; image requests bypass lanes",
                "src/spendguard/generate/execution/adapters.py:1471→1479": "image preparation; image requests bypass lanes",
                "src/spendguard/generate/execution/adapters.py:1473→1474": "image preparation; image requests bypass lanes",
                "src/spendguard/generate/execution/adapters.py:1473→1475": "image preparation; image requests bypass lanes",
                "src/spendguard/generate/execution/adapters.py:1495→1496": "image token calculation; image requests bypass lanes",
                "src/spendguard/generate/execution/adapters.py:2718→2719": "invalid output budget rejected before dispatch",
                "src/spendguard/generate/execution/adapters.py:2810→2811": "oversized input rejected before dispatch",
                "src/spendguard/generate/execution/adapters.py:2819→2820": "oversized input rejected before dispatch",
                "src/spendguard/generate/execution/adapters.py:2937→2938": "invalid schema rejected before dispatch",
                "src/spendguard/generate/execution/adapters.py:2964→2965": "caller output-cap warning before dispatch",
                "src/spendguard/generate/execution/adapters.py:1590→1591": "generation-parameter metadata on calls forced to the metered path",
                "src/spendguard/generate/execution/adapters.py:1596→1597": "generation-parameter metadata on calls forced to the metered path",
                "src/spendguard/generate/execution/adapters.py:1596→1598": "generation-parameter metadata on calls forced to the metered path",
                "src/spendguard/generate/execution/adapters.py:1598→1599": "generation-parameter warning on calls forced to the metered path",
                "src/spendguard/generate/execution/adapters.py:1598→1610": "generation-parameter warning on calls forced to the metered path",
                "src/spendguard/generate/execution/adapters.py:1753→1760": "operator chatter after a successful lane response",
                "src/spendguard/generate/execution/lane_health.py:99→100": "login hint wording; the table records alert presence",
                "src/spendguard/generate/execution/lane_health.py:138→139": "login command wording; the table records alert presence",
                "src/spendguard/generate/execution/lane_health.py:138→141": "login hint selection; the table records alert presence",
                "src/spendguard/generate/execution/lane_health.py:143→144": "login hint wording; the table records alert presence",
                "src/spendguard/generate/execution/lane_health.py:143→145": "login hint wording; the table records alert presence",
            },
            "unreachable": [], "unreachable_rationale": (
                "The dimensions describe independent request and environment facts; a request remains reachable "
                "when an earlier branch bypasses a later fact.")}
