"""Program character boundaries and missing Batch rates are explicit."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-carriage-character-rate-")

from unittest.mock import patch
from contextlib import ExitStack, nullcontext
import os
from pathlib import Path
import sys
import tempfile

from spendguard.generate.execution import adapters, lane_health, resolve_safe_input_chars
from spendguard.generate.execution import codex_exec
from spendguard.generate.execution.providers import provider_base_model
from spendguard.manage.token_operations import resource_state, token_operations_accessors
from spendguard.manage.token_operations import lane_recovery
from spendguard.store.reference_data import lane_registry, pricing

STAND_IN_VERSION_ONE = "0.160.1"
STAND_IN_VERSION_TWO = "0.160.2"
STAND_IN_LIMIT_CHARS = 100
STAND_IN_OVERFLOW_CHARS = STAND_IN_LIMIT_CHARS + 1


def test_codex_character_boundary_uses_characters_not_utf8_bytes():
    row = lane_registry.lane_spec("codex")
    limit = row["program_limit"]["value"]
    assert row["program_limit"]["unit"] == "characters"
    for letter in ("a", "é"):
        inside = lane_health.decide_lane_prompt_carriage("codex", letter * limit, as_argument=False)
        outside = lane_health.decide_lane_prompt_carriage("codex", letter * (limit + 1), as_argument=False)
        assert inside.how == lane_health.PROMPT_AS_ONE_MESSAGE
        assert outside.how == lane_health.PROMPT_NOT_CARRIED
        assert outside.limit_source == row["program_limit"]["source"]
        assert outside.limit_unit == "characters"
        with_system = lane_health.decide_lane_prompt_carriage(
            "codex", letter * (limit - len("system\n\n")), system="system", as_argument=False)
        assert with_system.how == lane_health.PROMPT_AS_ONE_MESSAGE
        assert lane_health.decide_lane_prompt_carriage(
            "codex", letter * (limit - len("system\n\n") + 1), system="system",
            as_argument=False).how == lane_health.PROMPT_NOT_CARRIED


def test_codex_size_answer_never_exceeds_program_boundary():
    limit = lane_registry.lane_spec("codex")["program_limit"]["value"]
    provider = lane_registry.lane_spec("codex")["provider"]
    model = f"{provider}:{provider_base_model(provider)}"
    assert resolve_safe_input_chars(model, reply_tokens=0, prompt_tokens=0) <= limit


def test_each_registry_route_size_answer_fits_carriage():
    for row in lane_registry.LANES:
        model = f"{row['provider']}:{provider_base_model(row['provider'])}"
        budget = resolve_safe_input_chars(model)
        assert budget is not None, row["lane"]
        assert budget.limit_source and budget.limit_unit and budget.lane == row["lane"]
        for letter in ("a", "é"):
            carriage = lane_health.decide_lane_prompt_carriage(row["lane"], letter * budget,
                                                               model=model, as_argument=False)
            assert carriage.how != lane_health.PROMPT_NOT_CARRIED, (row["lane"], carriage)


def test_codex_refusal_is_learned_without_retry_and_expires_on_version_change():
    with tempfile.TemporaryDirectory() as directory:
        versions = []
        for version in (STAND_IN_VERSION_ONE, STAND_IN_VERSION_TWO):
            binary = Path(directory, f"codex-{version}")
            binary.write_text(f"#!{sys.executable}\nprint('codex {version}')\n")
            binary.chmod(0o755)
            versions.append(str(binary))
        calls = []

        def refuse(*_args, **_kwargs):
            calls.append(True)
            return {"error": "input too large", "provider_error": {"code": -32602, "data": {
                "input_error_code": "input_too_large", "max_chars": STAND_IN_LIMIT_CHARS,
                "actual_chars": STAND_IN_OVERFLOW_CHARS}}}

        try:
            with patch.object(lane_health, "_codex_program_path", return_value=versions[0]), patch.object(
                    codex_exec, "_daemon_enabled", return_value=True), patch.object(
                    token_operations_accessors, "resolve_run_warm", side_effect=refuse), patch.object(
                    lane_health.config, "lane_exec_env", side_effect=lambda *_a: dict(os.environ)):
                first = codex_exec.run_prompt("a" * STAND_IN_OVERFLOW_CHARS)
                second = codex_exec.run_prompt("a" * STAND_IN_OVERFLOW_CHARS)
                assert first["reason"] == lane_recovery.LANE_PROMPT_OVER_CARRYING_LIMIT
                assert second["reason"] == lane_recovery.LANE_PROMPT_OVER_CARRYING_LIMIT
                assert len(calls) == 1
                assert lane_health.lane_program_limit("codex", STAND_IN_VERSION_ONE)[0] == STAND_IN_LIMIT_CHARS
            with patch.object(lane_health, "_codex_program_path", return_value=versions[1]):
                assert lane_health.lane_program_limit("codex", STAND_IN_VERSION_TWO)[0] is None
        finally:
            resource_state.record_measured_lane_carriage("codex", {})


def test_uncarriable_prompt_uses_same_vendor_api_only_when_allowed():
    row = lane_registry.lane_spec("codex")
    model = f"{row['provider']}:{provider_base_model(row['provider'])}"
    prompt = "a" * (row["program_limit"]["value"] + 1)
    original = adapters._call_once
    api_calls = []

    def dispatch(model_name, text, **options):
        if options.get("_skip_lane"):
            api_calls.append((model_name, text, options))
            return {"text": "served", "error": None, "executor": "api", "cost": 0.0}
        return original(model_name, text, **options)

    with ExitStack() as stack:
        stack.enter_context(patch.object(adapters, "_call_once", side_effect=dispatch))
        stack.enter_context(patch.object(adapters, "_lane_for", return_value=("codex", object())))
        stack.enter_context(patch.object(adapters, "_lane_too_big", return_value=False))
        stack.enter_context(patch.object(adapters, "_lane_model_cooling", return_value=False))
        stack.enter_context(patch.object(adapters, "lane_carries_prompt", return_value=True))
        stack.enter_context(patch.object(adapters, "_metered_fallback_admission", return_value=nullcontext()))
        stack.enter_context(patch.object(adapters, "_authoritative_lane_auth_status", return_value=None))
        stack.enter_context(patch.object(lane_recovery.gate, "resolve_require"))
        stack.enter_context(patch.object(lane_recovery.gate, "resolve__rt_precheck"))
        stack.enter_context(patch.object(lane_recovery.gate, "resolve__log"))
        refused = dispatch(model, prompt, max_tokens=32, executor="codex", _no_sub=True,
                           no_metered_fallback=True)
        assert refused["reason"] == lane_recovery.LANE_PROMPT_OVER_CARRYING_LIMIT
        assert not api_calls
        served = dispatch(model, prompt, max_tokens=32, executor="codex", _no_sub=True,
                          allow_metered_fallback=True)
        assert served["text"] == "served"
        assert served["fell_from"] == "codex"
        assert len(api_calls) == 1 and api_calls[0][0].split(":", 1)[0] == row["provider"]


def test_missing_batch_rate_has_named_error_and_marked_estimate():
    model = __name__
    priced_card = next(row for row in pricing.PRICING.values()
                       if row.get("in_") is not None and row.get("out") is not None)
    card = {key: value for key, value in priced_card.items() if key not in {"batch_in", "batch_out"}}
    with patch.object(pricing, "price", return_value=card):
        try:
            pricing.batch_cost(model, 1, 1)
        except pricing.PriceRateMissingError as error:
            assert error.model == model
            assert error.rate == "batch_in"
        else:
            raise AssertionError("missing Batch rate was accepted")
        estimate = pricing.estimate(model, 1, 1, 1)
        assert estimate == pricing.realtime_cost(model, 1, 1)
        assert estimate.is_estimate
        assert estimate.rate_basis == "realtime_upper_bound_for_unknown_batch"


if __name__ == "__main__":
    test_codex_character_boundary_uses_characters_not_utf8_bytes()
    test_codex_size_answer_never_exceeds_program_boundary()
    test_each_registry_route_size_answer_fits_carriage()
    test_codex_refusal_is_learned_without_retry_and_expires_on_version_change()
    test_uncarriable_prompt_uses_same_vendor_api_only_when_allowed()
    test_missing_batch_rate_has_named_error_and_marked_estimate()
