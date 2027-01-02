"""Offline contract checks for exact route format selection and local shape checks."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)

import json
import subprocess
import types
import uuid
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from spendguard.generate.execution.schema import (
    drop_openai_optional_nulls, schema_request_choice, unserved_endpoint_reason,
)
from spendguard.generate.work_integrity.output_contract import check_item
from spendguard.store.reference_data import model_catalog


UNKNOWN_OPENAI_MODEL = "unrecorded-" + uuid.uuid4().hex
ROUTE_SCHEMA_DIALECT_MARKER = "draft-marker"


def _documented_chat_model():
    routes = model_catalog.catalog_pricing_metadata("structured_formats")["routes"]
    return next(model for model, facts in routes.items()
                if facts.get("chat", {}).get("method") == "chat_json_schema"
                and not model_catalog.catalog_model_stopped(model_catalog.model_record(model) or {}))


def _responses_only_model():
    routes = model_catalog.catalog_pricing_metadata("structured_formats")["routes"]
    return next(model for model, facts in routes.items()
                if facts.get("chat", {}).get("endpoint") == "responses")


def test_exact_chat_choice_and_unknown_fallback():
    schema = {"type": "object", "properties": {"name": {"type": "string"}},
              "required": ["name"], "additionalProperties": False}
    documented = schema_request_choice("openai", schema, model=_documented_chat_model())
    assert documented["enforcement"] == "vendor"
    assert documented["fields"]["response_format"]["json_schema"]["schema"] == schema
    unknown = schema_request_choice("openai", schema, model=UNKNOWN_OPENAI_MODEL)
    assert unknown["enforcement"] == "assumed"
    assert "response_format" in unknown["fields"]
    assert "missing" in unknown["reason"]


def test_optional_null_restore_and_dynamic_map_fallback():
    model = _documented_chat_model()
    schema = {"type": "object", "properties": {"maybe": {"type": "string"}},
              "additionalProperties": False}
    selected = schema_request_choice("openai", schema, model=model)
    wire = selected["fields"]["response_format"]["json_schema"]["schema"]
    assert wire["required"] == ["maybe"]
    assert wire["properties"]["maybe"]["type"] == ["string", "null"]
    assert drop_openai_optional_nulls({"maybe": None}, schema) == {}
    mapped = {"type": "object", "additionalProperties": {"type": "string"}}
    fallback = schema_request_choice("openai", mapped, model=model)
    assert fallback["enforcement"] == "checked_here"
    assert json.loads(fallback["fields"]["_schema_prompt"].splitlines()[-1]) == mapped
    open_object = {"type": "object", "properties": {"known": {"type": "string"}}}
    open_choice = schema_request_choice("openai", open_object, model=model)
    assert open_choice["enforcement"] == "vendor"
    assert open_choice["fields"]["response_format"]["json_schema"]["schema"]["additionalProperties"] is False


def test_unknown_openai_format_rejection_retries_once_and_is_remembered():
    from wire_recorder import _Recorder, WireRecorderValidationRejection, record
    from spendguard.generate.execution import schema as format_schema

    format_schema._rejected_vendor_formats.discard(("openai", UNKNOWN_OPENAI_MODEL, "chat"))
    contract = {"type": "object", "properties": {"value": {"type": "string"}}, "required": ["value"]}

    def formatted_rejection(_self, **request):
        _Recorder.calls += 1
        _Recorder.seen = request
        if "response_format" in request:
            raise WireRecorderValidationRejection("format rejected")
        message = types.SimpleNamespace(content='{"value":"ok"}')
        return types.SimpleNamespace(choices=[types.SimpleNamespace(message=message)],
                                     usage=types.SimpleNamespace(prompt_tokens=1, completion_tokens=1))

    with patch.object(_Recorder, "_create", formatted_rejection):
        first_wire, first, first_calls = record("openai", UNKNOWN_OPENAI_MODEL, schema=contract,
                                                metered_only=True, no_substitution=True)
        second_wire, second, second_calls = record("openai", UNKNOWN_OPENAI_MODEL, schema=contract,
                                                    metered_only=True, no_substitution=True)
    assert first_calls == 2 and first.get("error") is None, first
    assert second_calls == 1 and second.get("error") is None, second
    assert "response_format" not in first_wire and "response_format" not in second_wire
    assert json.dumps(contract) in first_wire["messages"][0]["content"]
    assert schema_request_choice("openai", contract, model=UNKNOWN_OPENAI_MODEL)["enforcement"] == "checked_here"


def test_compat_schema_rejection_uses_recorded_json_object_fallback_once():
    from wire_recorder import _Recorder, WireRecorderValidationRejection, record
    from spendguard.generate.execution import schema as format_schema

    catalog = model_catalog.catalog_seed_document(read_only=True)
    model, fact = next((model, routes["chat"]) for model, routes in
                       catalog["structured_formats"]["routes"].items()
                       if routes.get("chat", {}).get("method") == "chat_json_schema"
                       and routes["chat"].get("fallback_method") == "chat_json_object")
    vendor = catalog["models"][model]["provider"]
    contract = {"type": "object", "properties": {"value": {"type": "string"}}, "required": ["value"]}
    format_schema._rejected_vendor_formats.discard(("compat", model, "chat"))

    def refuse_schema(_self, **request):
        _Recorder.calls += 1
        _Recorder.seen = request
        if request.get("response_format", {}).get("type") == "json_schema":
            raise WireRecorderValidationRejection("response_format schema rejected")
        message = types.SimpleNamespace(content='{"value":"ok"}')
        return types.SimpleNamespace(choices=[types.SimpleNamespace(message=message)],
                                     usage=types.SimpleNamespace(prompt_tokens=1, completion_tokens=1))

    try:
        with patch.object(_Recorder, "_create", refuse_schema):
            first_wire, first, first_calls = record(vendor, model, schema=contract,
                                                    metered_only=True, no_substitution=True)
            second_wire, second, second_calls = record(vendor, model, schema=contract,
                                                       metered_only=True, no_substitution=True)
        assert fact["fallback_method"] == "chat_json_object"
        assert first_calls == 2 and second_calls == 1
        assert first.get("error") is None and second.get("error") is None
        assert first_wire["response_format"] == {"type": "json_object"}
        assert second_wire["response_format"] == {"type": "json_object"}
        assert json.dumps(contract) in first_wire["messages"][0]["content"]
    finally:
        format_schema._rejected_vendor_formats.discard(("compat", model, "chat"))


def test_every_catalogued_text_model_has_sourced_route_facts_and_keeps_vendor_shape():
    catalog = model_catalog.catalog_seed_document(read_only=True)
    assert not model_catalog.validate_catalog_answers(catalog["models"])
    routes = catalog["structured_formats"]["routes"]
    shape = {"type": "object", "properties": {"value": {"type": "string"}}, "required": ["value"]}
    everyday_shapes = {
        "ordinary": shape,
        "closed": {**shape, "additionalProperties": False},
        "nested_list": {"type": "object", "properties": {"items": {"type": "array", "items": shape}},
                        "required": ["items"]},
        "limits": {"type": "object", "properties": {"value": {"type": "string", "maxLength": 9},
                    "count": {"type": "integer", "minimum": 0}}, "required": ["value"]},
        "annotations": {"title": "Result", "type": "object", "properties": {
            "value": {"type": "string", "title": "Value", "default": "example"}}, "required": ["value"]},
        "map": {"type": "object", "additionalProperties": {"type": "number"}},
        "schema_and_defs": {"$schema": ROUTE_SCHEMA_DIALECT_MARKER, "type": "object",
                            "$defs": {"entry": shape}, "properties": {"entry": {"$ref": "#/$defs/entry"}},
                            "required": ["entry"]},
        "nonempty": {"type": "object", "properties": {"value": {"type": "string", "nonempty": True}},
                     "required": ["value"]},
    }
    for model, record in catalog["models"].items():
        if (record.get("availability") or {}).get("answer_only"):
            continue  # Historical answers have no inference format contract.
        model_routes = routes.get(model)
        assert model_routes, model
        model_fact = model_routes.get("_model")
        if model_fact:
            assert model_fact["status"] == "not_text_model" and model_fact["source"]
            assert model_fact["verified"]
            assert set(model_routes) == {"_model"}, model
            continue
        expected = (("messages", "batch_messages") if record["provider"] == "anthropic"
                    else ("chat", "batch_chat"))
        for route in expected:
            fact = model_routes.get(route)
            assert fact and fact.get("source") and fact.get("status") in (
                "supported", "not_supported", "not_stated"), (model, route)
            kind = "anthropic" if record["provider"] == "anthropic" else (
                "openai" if record["provider"] == "openai" else "compat")
            for case, everyday_shape in everyday_shapes.items():
                selected = schema_request_choice(kind, everyday_shape, model=model, route=route)
                if record["provider"] in ("openai", "anthropic") and fact["status"] == "supported":
                    expected = ("checked_here" if case == "map" else
                                "vendor" if case in ("annotations", "schema_and_defs") else None)
                    if expected:
                        assert selected["enforcement"] == expected, (model, route, case, selected)
                    else:
                        assert selected["enforcement"] in ("vendor", "vendor_and_checked_here"), (
                            model, route, case, selected)
        for lane in record.get("lane_spellings", {}):
            assert model_routes.get(lane, {}).get("source"), (model, lane)
    for model, model_routes in routes.items():
        for route, fact in model_routes.items():
            assert fact.get("source") and fact.get("verified") and fact.get("status") in (
                "supported", "not_supported", "not_stated", "not_text_model"), (model, route)


def test_every_model_has_exactly_one_format_disposition():
    catalog = model_catalog.catalog_seed_document(read_only=True)
    assert not model_catalog.validate_catalog_answers(catalog["models"])
    routes = catalog["structured_formats"]["routes"]
    inference_models = {model for model, record in catalog["models"].items()
                        if not (record.get("availability") or {}).get("answer_only")}
    assert inference_models <= set(routes) <= set(catalog["models"])
    for model, record in catalog["models"].items():
        if (record.get("availability") or {}).get("answer_only"):
            continue  # Historical answers have no inference format contract.
        facts = routes[model]
        if "_model" in facts:
            assert set(facts) == {"_model"}, (model, facts)
            assert facts["_model"]["status"] == "not_text_model", model
        else:
            expected = ({"messages", "batch_messages"} if record["provider"] == "anthropic"
                        else {"chat", "batch_chat"})
            assert expected <= set(facts), (model, facts)
            for route in expected:
                assert facts[route]["status"] in ("supported", "not_supported", "not_stated")
        assert all(fact.get("source") and fact.get("verified") for fact in facts.values()), model


def test_annotations_and_unenforced_limits_preserve_vendor_shape():
    model = _documented_chat_model()
    schema = {"$schema": ROUTE_SCHEMA_DIALECT_MARKER,
              "type": "object", "properties": {"value": {"type": "integer", "minimum": 1,
                                                       "default": 2}}, "required": ["value"]}
    choice = schema_request_choice("openai", schema, model=model)
    assert choice["enforcement"] == "vendor"
    assert "_schema_prompt" not in choice["fields"]
    wire = choice["fields"]["response_format"]["json_schema"]["schema"]
    assert "$schema" not in wire and "default" not in wire["properties"]["value"]
    assert not check_item('{"value":0}', schema)[0]
    claude = schema_request_choice("anthropic", schema, model="claude-opus-5-5", route="messages")
    assert claude["enforcement"] == "vendor_and_checked_here"
    assert claude["fields"]["output_config"]["format"]["schema"]["properties"]["value"]["type"] == "integer"
    assert "minimum" in claude["fields"]["_schema_prompt"]


def test_help_lookup_timeout_or_failure_does_not_hold_up_format_choice():
    from spendguard.generate.execution import schema as format_schema
    with TemporaryDirectory() as directory:
        executable = Path(directory) / "plan-cli"
        executable.write_text("fixture", encoding="utf-8")
        with patch.object(format_schema.subprocess, "run", side_effect=subprocess.TimeoutExpired("help", 1)) as run:
            assert not format_schema.installed_schema_option_fact(str(executable), format_schema.PLAN_JSON_SCHEMA_OPTION)
            assert run.call_args.kwargs.get("timeout") is not None


def test_optional_enum_and_reference_nulls_keep_caller_meaning():
    schema = {"type": "object", "properties": {
        "enum_value": {"type": "string", "enum": ["accepted"]},
        "linked": {"$ref": "#/$defs/nullable_value"},
    }, "$defs": {"nullable_value": {"anyOf": [{"type": "string"}, {"type": "null"}]}},
        "additionalProperties": False}
    selected = schema_request_choice("openai", schema, model=_documented_chat_model())
    wire = selected["fields"]["response_format"]["json_schema"]["schema"]
    assert wire["properties"]["enum_value"] == {
        "anyOf": [{"type": "string", "enum": ["accepted"]}, {"type": "null"}]}
    assert drop_openai_optional_nulls({"enum_value": None, "linked": None}, schema) == {"linked": None}

    from wire_recorder import _Recorder, record

    def completed_reply(_self, **request):
        _Recorder.calls += 1
        _Recorder.seen = request
        message = types.SimpleNamespace(content=json.dumps({"enum_value": None, "linked": None}))
        return types.SimpleNamespace(choices=[types.SimpleNamespace(message=message)],
                                     usage=types.SimpleNamespace(prompt_tokens=1, completion_tokens=1))

    with patch.object(_Recorder, "_create", completed_reply):
        request, result, calls = record("openai", _documented_chat_model(), schema=schema,
                                        metered_only=True, no_substitution=True)
    assert calls == 1 and result["error"] is None
    assert request["response_format"]["json_schema"]["schema"] == wire
    assert json.loads(result["text"]) == {"linked": None}


def test_endpoint_mismatch_is_named_before_dispatch():
    model = _responses_only_model()
    message = unserved_endpoint_reason(model)
    assert model in message and "Responses API" in message and "Closest served Chat model" in message


def test_local_references_combinators_and_unknown_keyword():
    schema = {"$defs": {"number": {"type": "integer", "minimum": 1}},
              "allOf": [{"$ref": "#/$defs/number"}, {"not": {"const": 2}}]}
    assert check_item("3", schema)[0] is True
    assert check_item("2", schema)[0] is False
    assert check_item("0", schema)[0] is False
    assert check_item("3", {**schema, "unevaluatedProperties": False})[0] is False
    choice = schema_request_choice("openai", {"oneOf": [{"type": "string"}]},
                                   model=_documented_chat_model())
    assert choice["enforcement"] == "checked_here"
    assert "unknown strict keyword oneOf" in choice["reason"]


def test_plan_cli_format_option_rejection_is_remembered():
    from spendguard.generate.execution import schema as format_schema
    with TemporaryDirectory() as directory:
        executable = Path(directory) / "plan-cli"
        executable.write_text("fixture", encoding="utf-8")
        option = format_schema.PLAN_JSON_SCHEMA_OPTION
        diagnostic = subprocess.CompletedProcess([], 2, stdout="", stderr=f"error: unknown option '{option}'")
        with patch.object(format_schema, "_installed_schema_option_fact", return_value=True):
            assert format_schema.installed_schema_option_fact(str(executable), option)
            assert format_schema.rejected_schema_option_diagnostic(str(executable), option, diagnostic)
            assert not format_schema.installed_schema_option_fact(str(executable), option)


def test_claude_and_antigravity_processes_retry_only_rejected_schema_options():
    from spendguard.generate.execution import antigravity_exec, schema as format_schema, subscription_exec
    from spendguard.store.configuration import config
    schema = {"type": "object", "properties": {"value": {"type": "string"}},
              "required": ["value"], "nonempty": ["value"]}
    observed = []

    def claude_process(command, **_kwargs):
        observed.append(command)
        if len(observed) == 1:
            return subprocess.CompletedProcess([], 2, stdout="", stderr="error: unknown option '--json-schema'")
        result = {"type": "result", "is_error": False, "result": '{"value":"ok"}',
                  "usage": {"input_tokens": 1, "output_tokens": 1}}
        return subprocess.CompletedProcess([], 0, stdout=json.dumps(result), stderr="")

    with patch.object(format_schema, "installed_schema_option_fact", return_value=True), \
            patch.object(config, "lane_exec_env", return_value={}), \
            patch.object(subscription_exec, "_bin", return_value="plan-cli"), \
            patch.object(subscription_exec, "run_owned_lane_subprocess", side_effect=claude_process):
        answer = subscription_exec.run_prompt("prompt", schema=schema)
    assert answer["error"] is None and "rejected" in answer["schema_fallback_reason"]
    assert format_schema.PLAN_JSON_SCHEMA_OPTION in observed[0]
    assert format_schema.PLAN_JSON_SCHEMA_OPTION not in observed[1]
    assert json.dumps(schema) in observed[1][observed[1].index("--append-system-prompt") + 1]

    observed.clear()

    def antigravity_process(command, **_kwargs):
        observed.append(command)
        if len(observed) == 1:
            return subprocess.CompletedProcess([], 2, stdout="", stderr="error: unknown option '--json-schema'")
        result = {"conversation_id": "fixture", "status": "SUCCESS", "response": '{"value":"ok"}',
                  "usage": {"input_tokens": 1, "output_tokens": 1}}
        return subprocess.CompletedProcess([], 0, stdout=json.dumps(result), stderr="")

    with patch.object(format_schema, "installed_schema_option_fact", return_value=True), \
            patch.object(config, "lane_exec_env", return_value={}), \
            patch.object(antigravity_exec, "_bin", return_value="plan-cli"), \
            patch.object(antigravity_exec, "_agy_cut_byte_count", return_value=0), \
            patch.object(antigravity_exec, "run_owned_lane_subprocess", side_effect=antigravity_process):
        answer = antigravity_exec.run_prompt("prompt", schema=schema)
    assert answer["error"] is None and "rejected" in answer["schema_fallback_reason"]
    assert format_schema.PLAN_JSON_SCHEMA_OPTION in observed[0]
    assert format_schema.PLAN_JSON_SCHEMA_OPTION not in observed[1]
    assert json.dumps(schema) in " ".join(observed[1])


def test_grok_and_codex_processes_receive_schema_options():
    from spendguard.generate.execution import codex_exec, grok_exec, schema as format_schema
    from spendguard.store.configuration import config
    from spendguard.manage.token_operations import token_operations_accessors
    schema = {"type": "object", "properties": {"value": {"type": "string"}},
              "required": ["value"], "nonempty": ["value"]}
    observed = []

    def grok_process(command, **_kwargs):
        observed.append(command)
        if len(observed) == 1:
            return subprocess.CompletedProcess([], 2, stdout="", stderr="error: unknown option '--json-schema'")
        return subprocess.CompletedProcess([], 0, stdout='{"value":"ok"}', stderr="")

    with patch.object(format_schema, "installed_schema_option_fact", return_value=True), \
            patch.object(config, "lane_exec_env", return_value={}), \
            patch.object(grok_exec, "_bin", return_value="plan-cli"), \
            patch.object(grok_exec, "_begin_non_agentic_grok_completion", side_effect=lambda command: (command, {"neutral_directory": "."})), \
            patch.object(grok_exec, "_finish_grok_completion"), \
            patch.object(grok_exec, "run_owned_lane_subprocess", side_effect=grok_process):
        answer = grok_exec.run_prompt("prompt", schema=schema)
    assert answer["error"] is None and "rejected" in answer["schema_fallback_reason"]
    assert format_schema.PLAN_JSON_SCHEMA_OPTION in observed[0]
    assert format_schema.PLAN_JSON_SCHEMA_OPTION not in observed[1]
    assert json.dumps(schema) in observed[1][observed[1].index("-p") + 1]

    with TemporaryDirectory() as directory:
        def codex_process(command, _timeout, _environment, _cwd):
            observed.append(command)
            if format_schema.CODEX_OUTPUT_SCHEMA_OPTION in command:
                return subprocess.CompletedProcess([], 2, stdout="", stderr="error: unknown option '--output-schema'")
            output = Path(command[command.index(codex_exec.CODEX_OUTPUT_LAST_MESSAGE_FLAG) + 1])
            output.write_text('{"value":"ok"}', encoding="utf-8")
            return subprocess.CompletedProcess([], 0, stdout="", stderr="")

        with patch.object(format_schema, "installed_schema_option_fact", return_value=True), \
                patch.object(config, "lane_exec_env", return_value={}), \
                patch.object(codex_exec, "_bin", return_value="plan-cli"), \
                patch.object(codex_exec, "_run_cold_codex_with_reaper", side_effect=codex_process):
            answer = codex_exec.run_cold_prompt("prompt", cwd=directory, schema=schema)
        assert answer["error"] is None and "rejected" in answer["schema_fallback_reason"]
        assert format_schema.CODEX_OUTPUT_SCHEMA_OPTION in observed[-2]
        assert format_schema.CODEX_OUTPUT_SCHEMA_OPTION not in observed[-1]
        assert json.dumps(schema) in observed[-1][-1]

    warm_request = {}

    def warm(_prompt, **kwargs):
        warm_request.update(kwargs)
        return {"text": '{"value":"ok"}', "thread": "fixture", "turn": "fixture", "process_pid": 1}

    with patch.object(codex_exec, "_daemon_enabled", return_value=True), \
            patch.dict(token_operations_accessors._token_operations_resolvers, {"run_warm": warm}):
        answer = codex_exec.run_prompt("prompt", schema=schema)
    assert answer["error"] is None
    assert warm_request["output_schema"] == schema


def test_codex_warm_protocol_rejection_retries_and_remembers():
    from spendguard.generate.execution import codex_exec
    from spendguard.manage.token_operations import token_operations_accessors
    schema = {"type": "object", "properties": {"value": {"type": "string"}}, "required": ["value"]}
    attempts = []

    def warm(_prompt, **kwargs):
        attempts.append(kwargs)
        if len(attempts) == 1:
            return {"error": "invalid params: unknown field outputSchema"}
        return {"text": '{"value":"ok"}', "thread": "fixture", "turn": "fixture", "process_pid": 1}

    with patch.object(codex_exec, "_daemon_enabled", return_value=True), \
            patch.object(codex_exec, "_bin", return_value="rejected-plan-cli"), \
            patch.dict(token_operations_accessors._token_operations_resolvers, {"run_warm": warm}):
        answer = codex_exec.run_prompt("prompt", schema=schema)
        again = codex_exec.run_prompt("prompt", schema=schema)
    assert answer["error"] is None and "rejected" in answer["schema_fallback_reason"]
    assert "output_schema" in attempts[0]
    assert "output_schema" not in attempts[1] and "output_schema" not in attempts[2]
    assert again["error"] is None and "rejected" in again["schema_fallback_reason"]


if __name__ == "__main__":
    test_exact_chat_choice_and_unknown_fallback()
    test_optional_null_restore_and_dynamic_map_fallback()
    test_unknown_openai_format_rejection_retries_once_and_is_remembered()
    test_compat_schema_rejection_uses_recorded_json_object_fallback_once()
    test_every_catalogued_text_model_has_sourced_route_facts_and_keeps_vendor_shape()
    test_every_model_has_exactly_one_format_disposition()
    test_annotations_and_unenforced_limits_preserve_vendor_shape()
    test_help_lookup_timeout_or_failure_does_not_hold_up_format_choice()
    test_optional_enum_and_reference_nulls_keep_caller_meaning()
    test_endpoint_mismatch_is_named_before_dispatch()
    test_local_references_combinators_and_unknown_keyword()
    test_plan_cli_format_option_rejection_is_remembered()
    test_claude_and_antigravity_processes_retry_only_rejected_schema_options()
    test_grok_and_codex_processes_receive_schema_options()
    test_codex_warm_protocol_rejection_retries_and_remembers()
