"""Program argument bytes and temporarily paused plan size answers."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-plan-program-paused-")

import os
import sys
from types import SimpleNamespace
from unittest.mock import Mock, patch

from spendguard.generate.execution import adapters, lane_health, resolve_safe_input_chars
from spendguard.generate.execution import kimi_exec
from spendguard.generate.execution.providers import provider_base_model
from spendguard.manage.token_operations import LANE_PROMPT_OVER_CARRYING_LIMIT
from spendguard.store.reference_data import lane_registry
from spendguard.store.configuration import lane_subprocess_env
from spendguard.analyze.measurement.lane_servability import measure_lane_carried_size

KIMI_MEASURED_ARGUMENT_ENVIRONMENT_BYTES = 911_700
KIMI_MEMORY_PAGE_MARGIN_BYTES = 16_384
LARGE_ENVIRONMENT_BYTES = 100_000
TEST_PLAN_ALIAS = "catalog_alias"
TEST_SINGLE_ARGUMENT_BYTES = 16
UNVERIFIED_PROGRAM_VERSION = "unverified-program-version"
UNVERIFIED_MACHINE = "unverified-machine"


def test_paused_plan_uses_route_limit():
    row = lane_registry.lane_spec("claude-code")
    model = f"{row['provider']}:{provider_base_model(row['provider'])}"
    module = Mock()
    module.available.return_value = True
    calls = []

    def selected(provider, executor=None, include_cooling=False):
        calls.append(include_cooling)
        return (row["lane"], module) if include_cooling else None

    with patch.object(adapters, "_lane_for", side_effect=selected):
        ceiling = lane_health.lane_route_prompt_ceiling(row["lane"], model=model, sample="a")
        budget = resolve_safe_input_chars(model, reply_tokens=0, prompt_tokens=0,
                                          route=row["lane"], sample="a")
        assert budget.lane == row["lane"]
        assert budget <= ceiling.estimated_characters
        assert "paused plan included" in budget.limit_source
        assert calls == [True, False]


def test_kimi_program_ceiling_subtracts_command_environment_and_utf8_bytes():
    row = lane_registry.lane_spec("kimi-code")
    fact = row["program_limit"]
    assert fact["value"] == KIMI_MEASURED_ARGUMENT_ENVIRONMENT_BYTES
    assert fact["safety_margin_bytes"] == KIMI_MEMORY_PAGE_MARGIN_BYTES
    assert fact["safety_margin_reason"] == "one memory page on the measured machine"
    assert fact["unit"] == "argument and environment bytes"
    assert "scan" in fact["source"] and "alternate" in fact["source"]
    capacities = {}
    for extra in ("", "z" * LARGE_ENVIRONMENT_BYTES):
        with patch.object(lane_health, "_argument_space_capacities", return_value=(None, None)), \
             patch.dict(os.environ, {"CARRIAGE_TEST_FILL": extra}):
            for character in ("a", "é", "€", "😀"):
                ceiling = lane_health.lane_route_prompt_ceiling(row["lane"], as_argument=True, sample=character)
                assert ceiling.estimated_characters is not None
                capacities[(len(extra), character)] = ceiling.value
                inside = lane_health.decide_lane_prompt_carriage(
                    row["lane"], character * ceiling.estimated_characters, as_argument=True)
                outside = lane_health.decide_lane_prompt_carriage(
                    row["lane"], character * (ceiling.estimated_characters + 1), as_argument=True)
                assert inside.how != lane_health.PROMPT_NOT_CARRIED
                assert outside.how == lane_health.PROMPT_NOT_CARRIED
                assert "program" in outside.limit_source
    for character in ("a", "é", "€", "😀"):
        assert capacities[(0, character)] - capacities[(LARGE_ENVIRONMENT_BYTES, character)] == LARGE_ENVIRONMENT_BYTES


def test_other_cli_argument_acceptance_sources_name_the_sample_count():
    for lane in ("claude-code", "grok"):
        assert "seven sizes up to 1,046,000 bytes" in lane_registry.lane_spec(lane)["argument_acceptance"]["source"]


def test_kimi_stack_overflow_is_typed_as_program_prompt_limit():
    failed = SimpleNamespace(returncode=1, stderr=kimi_exec.KIMI_STACK_OVERFLOW_DIAGNOSTIC,
                             stdout="")
    with patch.object(kimi_exec, "_bin", return_value="kimi"), patch.object(
            kimi_exec, "kimi_prompt_travels_as_argument", return_value=True), patch.object(
            kimi_exec, "run_owned_lane_subprocess", return_value=failed), patch.object(
            lane_health.config, "lane_exec_env", return_value={}):
        result = kimi_exec.run_prompt("a")
    assert result["reason"] == LANE_PROMPT_OVER_CARRYING_LIMIT
    assert "program" in result["carrying_limit_source"]


def test_kimi_model_option_uses_same_command_as_execution():
    with patch.object(lane_health, "_argument_space_capacities", return_value=(None, None)):
        plain = lane_health.lane_route_prompt_ceiling("kimi-code", as_argument=True)
    with patch.object(lane_health, "_argument_space_capacities", return_value=(None, None)), patch.object(
            kimi_exec, "_kimi_model_alias", return_value=TEST_PLAN_ALIAS):
        selected = lane_health.lane_route_prompt_ceiling("kimi-code", as_argument=True)
        assert kimi_exec.kimi_prompt_command("kimi", "prompt", "catalog_model")[-2:] == ["-m", TEST_PLAN_ALIAS]
    extra = sum(len(os.fsencode(part)) + 1
                for part in ("-m", TEST_PLAN_ALIAS))
    assert plain.value - selected.value == extra


def test_kimi_allowed_edge_fits_scanned_total_after_page_margin():
    row = lane_registry.lane_spec("kimi-code")
    with patch.object(lane_health, "_argument_space_capacities", return_value=(None, None)), patch.object(
            lane_health.config, "cli_resolver", return_value=lambda: sys.executable), patch.object(
            lane_health._lane_health_accessors, "resolve__lane_for", return_value=(row["lane"], kimi_exec)), patch.object(
            lane_subprocess_env, "refuse_isolated_cli_launch"):
        for character in ("a", "é", "€", "😀"):
            ceiling = lane_health.lane_route_prompt_ceiling(row["lane"], as_argument=True, sample=character)
            prompt = character * ceiling.estimated_characters
            assert lane_health.decide_lane_prompt_carriage(
                row["lane"], prompt, as_argument=True).how != lane_health.PROMPT_NOT_CARRIED
            command = kimi_exec.kimi_prompt_command(sys.executable, prompt, None)
            environment = lane_health.config.lane_exec_env(sys.executable)
            total = (sum(len(os.fsencode(part)) + 1 for part in command)
                     + sum(len(os.fsencode(key)) + len(os.fsencode(value)) + 2
                           for key, value in environment.items()))
            assert total <= KIMI_MEASURED_ARGUMENT_ENVIRONMENT_BYTES - KIMI_MEMORY_PAGE_MARGIN_BYTES, (
                character, total)


def test_unverified_kimi_version_and_platform_are_marked_estimates():
    with patch.object(lane_health, "_argument_space_capacities", return_value=(None, None)):
        version_ceiling = lane_health.lane_route_prompt_ceiling(
            "kimi-code", as_argument=True, program_version=UNVERIFIED_PROGRAM_VERSION)
        assert "estimate for unverified program version" in version_ceiling.source
        with patch.object(lane_health.platform, "machine", return_value=UNVERIFIED_MACHINE):
            measured_version = lane_registry.lane_spec("kimi-code")["program_limit"]["version"]
            platform_ceiling = lane_health.lane_route_prompt_ceiling(
                "kimi-code", as_argument=True, program_version=measured_version)
            assert "estimate for unverified program version" in platform_ceiling.source


def test_kimi_size_answer_names_measured_effective_limit_at_every_edge():
    row = lane_registry.lane_spec("kimi-code")
    model = f"{row['provider']}:{provider_base_model(row['provider'])}"
    with patch.object(lane_health.config, "cli_resolver", return_value=lambda: sys.executable), patch.object(
            lane_health._lane_health_accessors, "resolve__lane_for", return_value=(row["lane"], kimi_exec)), patch.object(
            kimi_exec, "kimi_prompt_travels_as_argument", return_value=True):
        ceiling = lane_health.lane_route_prompt_ceiling(row["lane"], model=model, sample="a")
        for length in (ceiling.value - 1, ceiling.value, ceiling.value + 1):
            answer = measure_lane_carried_size(row["lane"], text="a" * length, model=model)
            assert answer["limit_bytes"] == ceiling.value
            assert answer["limit_unit"] == "bytes"
            assert answer["reason"] == ceiling.source
            assert any(source in answer["reason"] for source in (
                "program argument and environment limit measured", "SC_ARG_MAX", "MAX_ARG_STRLEN"))
            assert answer["would_travel_as"] == (lane_health.PROMPT_NOT_CARRIED if length > ceiling.value
                                                  else lane_health.PROMPT_AS_ONE_MESSAGE)


def test_single_argument_limit_is_reported_and_enforced():
    row = lane_registry.lane_spec("kimi-code")
    model = f"{row['provider']}:{provider_base_model(row['provider'])}"
    with patch.object(lane_health, "_argument_space_capacities",
                      return_value=(None, TEST_SINGLE_ARGUMENT_BYTES)), patch.object(
            kimi_exec, "kimi_prompt_travels_as_argument", return_value=True):
        ceiling = lane_health.lane_route_prompt_ceiling(row["lane"], model=model, sample="a")
        assert ceiling.value == TEST_SINGLE_ARGUMENT_BYTES
        for length in (TEST_SINGLE_ARGUMENT_BYTES, TEST_SINGLE_ARGUMENT_BYTES + 1):
            answer = measure_lane_carried_size(row["lane"], text="a" * length, model=model)
            assert answer["reason"] == ceiling.source
            assert "MAX_ARG_STRLEN" in answer["reason"]
            assert answer["would_travel_as"] == (
                lane_health.PROMPT_AS_ONE_MESSAGE if length == TEST_SINGLE_ARGUMENT_BYTES
                else lane_health.PROMPT_NOT_CARRIED)


if __name__ == "__main__":
    test_single_argument_limit_is_reported_and_enforced()
    test_kimi_size_answer_names_measured_effective_limit_at_every_edge()
    test_kimi_allowed_edge_fits_scanned_total_after_page_margin()
    test_paused_plan_uses_route_limit()
    test_kimi_program_ceiling_subtracts_command_environment_and_utf8_bytes()
    test_other_cli_argument_acceptance_sources_name_the_sample_count()
    test_kimi_stack_overflow_is_typed_as_program_prompt_limit()
    test_kimi_model_option_uses_same_command_as_execution()
    test_unverified_kimi_version_and_platform_are_marked_estimates()
