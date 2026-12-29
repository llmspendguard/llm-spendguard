"""Program character boundaries and missing Batch rates are explicit."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-carriage-character-rate-")

from unittest.mock import Mock, patch
from contextlib import ExitStack, nullcontext
import os
from pathlib import Path
import sys
import tempfile

from spendguard.generate.execution import adapters, lane_health, resolve_safe_input_chars
from spendguard.generate.execution import codex_exec
from spendguard.generate.execution import kimi_exec
from spendguard.generate.execution.providers import provider_base_model
from spendguard.manage.token_operations import resource_state, token_operations_accessors
from spendguard.manage.token_operations import lane_recovery
from spendguard.store.reference_data import lane_registry, pricing
from spendguard.store.reference_data.model_catalog import all_records, context_window, prompt_fit_context_window

STAND_IN_VERSION_ONE = "0.160.1"
STAND_IN_VERSION_TWO = "0.160.2"
STAND_IN_LIMIT_CHARS = 100
STAND_IN_OVERFLOW_CHARS = STAND_IN_LIMIT_CHARS + 1
ENGLISH_CHARS_PER_TOKEN = 3.0
UNKNOWN_WINDOW_TEST_LANE = "codex"
UNKNOWN_WINDOW_TEST_MODEL = "unlisted-chat-model"


def test_active_plan_budget_matches_exact_carriage_without_route_override():
    row = lane_registry.lane_spec("claude-code")
    model = max((name for name, record in all_records().items()
                 if record["provider"] == row["provider"]), key=lambda name: context_window(name) or 0)
    module = Mock()
    module.available.return_value = True
    with patch.object(adapters, "_executor", return_value="pool"), patch.object(
            adapters, "_lane_for", return_value=(row["lane"], module)):
        budget = resolve_safe_input_chars(model, reply_tokens=0, prompt_tokens=0)
        assert lane_health.decide_lane_prompt_carriage(
            row["lane"], "a" * budget, model=model).how != lane_health.PROMPT_NOT_CARRIED
        assert lane_health.decide_lane_prompt_carriage(
            row["lane"], "a" * (budget + 1), model=model).how == lane_health.PROMPT_NOT_CARRIED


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
        assert with_system.limit_chars == limit
        assert lane_health.decide_lane_prompt_carriage(
            "codex", letter * (limit - len("system\n\n") + 1), system="system",
            as_argument=False).how == lane_health.PROMPT_NOT_CARRIED
        ceiling = lane_health.lane_route_prompt_ceiling("codex", system="system", sample=letter,
                                                         as_argument=False)
        assert ceiling.value == limit - len("system\n\n")


def test_codex_size_answer_never_exceeds_program_boundary():
    limit = lane_registry.lane_spec("codex")["program_limit"]["value"]
    provider = lane_registry.lane_spec("codex")["provider"]
    model = f"{provider}:{provider_base_model(provider)}"
    module = Mock()
    module.available.return_value = True
    with patch.object(adapters, "_executor", return_value="pool"), patch.object(
            adapters, "_lane_for", return_value=("codex", module)):
        assert resolve_safe_input_chars(model, reply_tokens=0, prompt_tokens=0) == limit
        scaffold_tokens = int(limit // ENGLISH_CHARS_PER_TOKEN) + 1
        assert resolve_safe_input_chars(model, reply_tokens=0, prompt_tokens=scaffold_tokens,
                                        chars_per_token=ENGLISH_CHARS_PER_TOKEN) == 0


def test_each_registry_route_size_answer_fits_carriage():
    for row in lane_registry.LANES:
        model = f"{row['provider']}:{provider_base_model(row['provider'])}"
        module = Mock()
        module.available.return_value = True
        with patch.object(adapters, "_lane_for", return_value=(row["lane"], module)):
            budget = resolve_safe_input_chars(model, route=row["lane"])
            assert budget is not None, row["lane"]
            assert budget.limit_source and budget.limit_unit and budget.lane == row["lane"]
            for letter in ("a", "é"):
                sized = resolve_safe_input_chars(model, route=row["lane"], sample=letter)
                carriage = lane_health.decide_lane_prompt_carriage(row["lane"], letter * sized, model=model)
                assert carriage.how != lane_health.PROMPT_NOT_CARRIED, (row["lane"], carriage)


def test_catalog_models_route_ceiling_and_carriage_agree():
    records = all_records()
    for row in lane_registry.LANES:
        module = Mock()
        module.available.return_value = True
        with patch.object(adapters, "_lane_for", side_effect=lambda _provider, executor=None, include_cooling=False,
                          lane=row["lane"], lane_module=module: (
                              None if (executor or adapters._executor()) == "api" else (lane, lane_module))):
            for model, record in records.items():
                if record["provider"] != row["provider"]:
                    continue
                window, basis = prompt_fit_context_window(model, row["provider"])
                window_size = window * ENGLISH_CHARS_PER_TOKEN
                if context_window(model) is None:
                    assert "estimated" in basis, (model, basis)
                api_budget = resolve_safe_input_chars(model, reply_tokens=0, prompt_tokens=0, route="api")
                assert api_budget == window_size
                if context_window(model) is None:
                    assert "estimated" in api_budget.limit_source, (model, api_budget.limit_source)
                with patch.object(adapters, "_executor", return_value="api"):
                    assert resolve_safe_input_chars(model, reply_tokens=0, prompt_tokens=0) == window_size
                for letter in ("a", "é", "€", "😀"):
                    budget = resolve_safe_input_chars(model, reply_tokens=0, prompt_tokens=0,
                                                      route=row["lane"], sample=letter)
                    ceiling = lane_health.lane_route_prompt_ceiling(row["lane"], model=model, sample=letter)
                    expected = min(window_size, ceiling.estimated_characters
                                   if ceiling.estimated_characters is not None else window_size)
                    assert budget == expected, (row["lane"], model, letter, budget, expected)
                    assert lane_health.decide_lane_prompt_carriage(
                        row["lane"], letter * budget, model=model).how != lane_health.PROMPT_NOT_CARRIED
                    if budget < window_size:
                        assert lane_health.decide_lane_prompt_carriage(
                            row["lane"], letter * int(window_size), model=model).how == lane_health.PROMPT_NOT_CARRIED
                        assert lane_health.decide_lane_prompt_carriage(
                            row["lane"], letter * (budget + 1), model=model).how == lane_health.PROMPT_NOT_CARRIED
                with patch.object(module, "available", return_value=False):
                    assert resolve_safe_input_chars(model, reply_tokens=0, prompt_tokens=0,
                                                    route=row["lane"]) == window_size


def test_unknown_model_window_has_named_estimate_in_both_budget_forms():
    provider = lane_registry.lane_spec(UNKNOWN_WINDOW_TEST_LANE)["provider"]
    model = f"{provider}:{UNKNOWN_WINDOW_TEST_MODEL}"
    budget, basis = resolve_safe_input_chars(model, reply_tokens=0, prompt_tokens=0,
                                              route="api", with_basis=True)
    assert budget > 0 and "estimated" in basis, (budget, basis)
    assert "estimated" in budget.limit_source, budget.limit_source
    assert resolve_safe_input_chars(model, reply_tokens=0, prompt_tokens=0, route="api") == budget


def test_paused_catalog_plan_keeps_its_active_size_budget():
    records = all_records()
    for row in lane_registry.LANES:
        module = Mock()
        module.available.return_value = True
        for model, record in records.items():
            if record["provider"] != row["provider"]:
                continue
            seen = []

            def selected(provider, executor=None, include_cooling=False, calls=seen,
                         lane=row["lane"], lane_module=module):
                calls.append(include_cooling)
                return (lane, lane_module) if include_cooling else None

            with patch.object(adapters, "_lane_for", side_effect=selected):
                for letter in ("a", "é", "€", "😀"):
                    active = lane_health.lane_route_prompt_ceiling(row["lane"], model=model,
                                                                    sample=letter).estimated_characters
                    paused = resolve_safe_input_chars(model, reply_tokens=0, prompt_tokens=0,
                                                      route=row["lane"], sample=letter)
                    assert paused <= active if active is not None else paused is not None
                    assert paused.lane == row["lane"] and paused.way
                    assert "paused plan included" in paused.limit_source
            assert seen.count(True) >= 4 and seen.count(False) >= 4


def test_kimi_unproved_pipe_route_keeps_program_ceiling():
    row = lane_registry.lane_spec("kimi-code")
    model = f"{row['provider']}:{provider_base_model(row['provider'])}"
    module = Mock()
    module.available.return_value = True
    module.kimi_prompt_travels_as_argument.return_value = False
    module.kimi_prompt_command = kimi_exec.kimi_prompt_command
    with patch.object(adapters, "_lane_for", return_value=(row["lane"], module)), patch.object(
            lane_health._lane_health_accessors, "resolve__lane_for", return_value=(row["lane"], module)):
        window_size = context_window(model) * 3
        ceiling = lane_health.lane_route_prompt_ceiling(row["lane"], model=model)
        assert ceiling.argument_total_bytes is None
        assert ceiling.way == lane_health.PROMPT_AS_ONE_MESSAGE
        assert resolve_safe_input_chars(model, reply_tokens=0, prompt_tokens=0, route=row["lane"]) < window_size
        assert lane_health.decide_lane_prompt_carriage(
            row["lane"], "a" * window_size, model=model).how == lane_health.PROMPT_NOT_CARRIED
        assert "pipe carriage" in ceiling.source


def test_codex_refusal_is_learned_without_retry_and_expires_on_version_change():
    with tempfile.TemporaryDirectory() as directory:
        versions = []
        for version in (STAND_IN_VERSION_ONE, STAND_IN_VERSION_TWO):
            binary = Path(directory, f"codex-{version}")
            binary.write_text(f"#!{getattr(sys, '_base_executable', sys.executable)}\nprint('codex {version}')\n")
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
                assert lane_health.codex_installed_program_version() == STAND_IN_VERSION_ONE
                first = codex_exec.run_prompt("a" * STAND_IN_OVERFLOW_CHARS)
                second = codex_exec.run_prompt("a" * STAND_IN_OVERFLOW_CHARS)
                assert first["reason"] == lane_recovery.LANE_PROMPT_OVER_CARRYING_LIMIT
                assert second["reason"] == lane_recovery.LANE_PROMPT_OVER_CARRYING_LIMIT
                assert len(calls) == 1, len(calls)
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
    test_active_plan_budget_matches_exact_carriage_without_route_override()
    test_catalog_models_route_ceiling_and_carriage_agree()
    test_unknown_model_window_has_named_estimate_in_both_budget_forms()
    test_paused_catalog_plan_keeps_its_active_size_budget()
    test_codex_character_boundary_uses_characters_not_utf8_bytes()
    test_codex_size_answer_never_exceeds_program_boundary()
    test_each_registry_route_size_answer_fits_carriage()
    test_kimi_unproved_pipe_route_keeps_program_ceiling()
    test_codex_refusal_is_learned_without_retry_and_expires_on_version_change()
    test_uncarriable_prompt_uses_same_vendor_api_only_when_allowed()
    test_missing_batch_rate_has_named_error_and_marked_estimate()
