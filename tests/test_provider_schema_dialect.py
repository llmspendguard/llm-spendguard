"""Our contract schema and a provider's schema are DIFFERENT LANGUAGES that look identical.

WHY THIS GUARD EXISTS. output_contract's schema carries `nonempty` — a spendguard concept, not JSON Schema,
which no provider has heard of. The harness handed that contract straight to the providers as if it were a
schema, and the results looked like vendor failures:

    gpt-5.5   400: "'additionalProperties' is required to be supplied and to be false"   -> reported as
              "openai cannot do strict schemas"
    kimi-k3   $.issues[0]: expected object, got str    -> the compat path said "return JSON" and never said
    glm-5.2   $: missing required key 'issues'            WHICH json, so the model invented a shape

Same class of error as reading a context window as an output ceiling: two things of the same shape meaning
different things. After the fix the `strict` rung went from 1 of 4 vendors passing to 4 of 4 — so three
"vendor failures" were ours.
"""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-provider-schema-dialect-")
import json
import sys

from spendguard.generate.execution.schema import json_schema_request
from spendguard.store.reference_data import model_catalog


def _documented_provider_schema_model():
    routes = model_catalog.catalog_pricing_metadata("structured_formats")["routes"]
    return next(model for model, facts in routes.items()
                if facts.get("chat", {}).get("method") == "chat_json_schema")

CONTRACT = {"type": "object", "required": ["issues"], "additionalProperties": False,
            "properties": {"issues": {"type": "array",
                                      "items": {"type": "object",
                                                "required": ["line", "issue"], "additionalProperties": False,
                                                "nonempty": ["issue"],          # OURS, not JSON Schema
                                                "properties": {"line": {"type": "integer"},
                                                               "issue": {"type": "string"}}}}}}


def test_our_private_keyword_never_reaches_any_provider():
    requests = {kind: json_schema_request(kind, CONTRACT, model=("claude-opus-5-6" if kind == "anthropic"
                                                                else _documented_provider_schema_model() if kind == "openai" else None))
                for kind in ("anthropic", "openai", "compat")}
    schemas = [requests["anthropic"]["output_config"]["format"]["schema"],
               requests["openai"]["response_format"]["json_schema"]["schema"]]
    for schema in schemas:
        pending = [schema]
        while pending:
            node = pending.pop()
            if isinstance(node, dict):
                assert "nonempty" not in node
                pending.extend(node.values())
            elif isinstance(node, list):
                pending.extend(node)
        item = schema["properties"]["issues"]["items"]
        assert item["properties"] == CONTRACT["properties"]["issues"]["items"]["properties"]
    assert json.loads(requests["compat"]["_schema_prompt"].splitlines()[-1]) == CONTRACT



def test_openai_strict_mode_rules_are_applied_recursively():
    """Strict mode has two rules beyond JSON Schema, and breaking either is a hard 400, not a soft failure:
    every object sets additionalProperties=false, and `required` lists EVERY property."""
    s = json_schema_request("openai", CONTRACT, model=_documented_provider_schema_model())["response_format"]["json_schema"]["schema"]
    assert s["additionalProperties"] is False
    assert s["required"] == ["issues"]
    item = s["properties"]["issues"]["items"]
    assert item["additionalProperties"] is False, "nested objects must comply too, or the request 400s"
    assert sorted(item["required"]) == ["issue", "line"]


def test_compat_endpoints_are_TOLD_the_shape_not_just_told_to_use_json():
    """json_object guarantees parseable JSON and nothing about the shape. If the shape does not travel in the
    prompt, the model has no way to know it — and it will confidently return a different one."""
    req = json_schema_request("compat", CONTRACT)
    assert "response_format" not in req
    assert "_schema_prompt" in req, "a compat endpoint's only channel for the shape is the prompt"
    shape = json.loads(req["_schema_prompt"].splitlines()[-1])
    assert shape["required"] == CONTRACT["required"]
    assert shape["properties"]["issues"]["items"]["properties"] == CONTRACT["properties"]["issues"]["items"]["properties"]
    assert shape == CONTRACT


def test_the_schema_prompt_is_never_sent_as_an_api_parameter():
    """It is ours. Passing it through to the SDK would be an unknown kwarg and a 400."""
    from wire_recorder import record

    sent, result, request_count = record("moonshot", "schema-dialect-probe", schema=CONTRACT,
                                         metered_only=True, no_substitution=True)
    assert request_count == 1 and result.get("error_type") == "SchemaViolation", result
    assert "_schema_prompt" not in sent, "the private prompt key reached the provider wire"
    system_messages = [m.get("content", "") for m in sent.get("messages", []) if m.get("role") == "system"]
    assert system_messages and json.loads(system_messages[0].splitlines()[-1]) == \
       json.loads(json_schema_request("compat", CONTRACT)["_schema_prompt"].splitlines()[-1])


def test_anthropic_model_fact_selects_the_wire_shape():
    import uuid
    refusing = json_schema_request("anthropic", CONTRACT, model="claude-opus-5-6")
    assert "tool_choice" not in refusing
    assert refusing["output_config"]["format"]["type"] == "json_schema"
    accepting = json_schema_request("anthropic", CONTRACT, model="claude-haiku-4-5")
    assert accepting["output_config"]["format"]["type"] == "json_schema"
    from unittest.mock import patch
    from spendguard.store import reference_data
    original = reference_data.model_record
    original_effort = reference_data.model_default_effort_fact
    tool_only_model = uuid.uuid4().hex
    default_effort = original_effort("claude-opus-5-6")
    def tool_only_record(model):
        if model == tool_only_model:
            return {"provider": "anthropic", "capabilities": {"forced_tool_choice": {"value": True}}}
        return original(model)
    def tool_only_effort(model):
        return default_effort if model == tool_only_model else original_effort(model)
    with patch.object(reference_data, "model_record", side_effect=tool_only_record), \
            patch.object(reference_data, "model_default_effort_fact", side_effect=tool_only_effort):
        tool_request = json_schema_request("anthropic", CONTRACT, model=tool_only_model)
        explicit_tool_request = json_schema_request("anthropic", CONTRACT, model=tool_only_model,
                                                    output_config={"effort": "high"})
    assert tool_request["output_config"]["format"]["type"] == "json_schema"
    assert "tool_choice" not in tool_request
    assert explicit_tool_request["output_config"]["effort"] == "high"


def test_anthropic_dynamic_map_requests_prompt_validation():
    for contract in ({"type": "object", "additionalProperties": {"type": "string"}},
                     {"type": "object", "properties": {"known": {"type": "string"}},
                      "additionalProperties": True},
                     {"type": "object"}):
        request = json_schema_request("anthropic", contract, model="claude-opus-5-6",
                                      output_config={"effort": "high"})
        assert "tool_choice" not in request
        assert request["output_config"]["effort"] == "high"
        assert "format" not in request["output_config"]
        assert request["_schema_fallback_reason"]
        assert json.loads(request["_schema_prompt"].splitlines()[-1]) == contract


def test_anthropic_absent_additional_properties_close_declared_nodes():
    contract = {"type": "object", "properties": {"items": {"type": "array", "items": {
        "type": "object", "properties": {"label": {"type": "string"}}}}},
        "$defs": {"nested": {"type": "object", "properties": {"value": {"type": "integer"}}}}}
    for model in ("claude-opus-5-6", "claude-haiku-4-5"):
        request = json_schema_request("anthropic", contract, model=model)
        sent = request["output_config"]["format"]["schema"]
        assert sent["additionalProperties"] is False
        assert sent["properties"]["items"]["items"]["additionalProperties"] is False
        assert sent["$defs"]["nested"]["additionalProperties"] is False
        assert "_schema_prompt" not in request


def test_anthropic_inexpressible_uses_whole_schema_prompt():
    from spendguard.generate.execution.submit import build_message_batch_requests
    import uuid
    shapes = ({"type": "object", "additionalProperties": True,
               "properties": {"known": {"type": "string"}}},
              {"type": "object"},
              {"type": "object", "additionalProperties": {"type": "string"}},
              {"$ref": "external_schema"})
    for contract in shapes:
        accepting = json_schema_request("anthropic", contract, model="claude-haiku-4-5")
        refusing = json_schema_request("anthropic", contract, model="claude-opus-5-6")
        assert "tool_choice" not in accepting
        assert json.loads(accepting["_schema_prompt"].splitlines()[-1]) == contract
        assert "tool_choice" not in refusing and refusing["_schema_fallback_reason"]
        unknown = json_schema_request("anthropic", contract, model=uuid.uuid4().hex)
        assert "tool_choice" not in unknown
        for model in ("claude-haiku-4-5", "claude-opus-5-6"):
            rows, _ = build_message_batch_requests(["grade"], model, schema=contract)
            params = rows[0]["params"]
            assert "tool_choice" not in params
            assert json.dumps(contract) in params["messages"][0]["content"]
            from spendguard.store.reference_data import model_default_effort_fact
            assert params.get("output_config", {}).get("effort") == (
                model_default_effort_fact(model) or {}).get("value")


def test_anthropic_json_format_closes_nested_objects():
    request = json_schema_request("anthropic", CONTRACT, model="claude-opus-5-6")
    schema = request["output_config"]["format"]["schema"]
    assert schema["additionalProperties"] is False
    assert schema["properties"]["issues"]["items"]["additionalProperties"] is False


def test_anthropic_unsupported_keywords_keep_vendor_shape_and_local_checks():
    from spendguard.generate.work_integrity.output_contract import check_item
    contract = {"type": "object", "additionalProperties": False, "properties": {
        "items": {"type": "array", "minItems": 1, "items": {"type": "string", "minLength": 2}},
        "score": {"type": "number", "maximum": 5},
        "note": {"type": "string"}}, "required": ["items", "score"]}
    for model in ("claude-opus-5-6", "claude-opus-5-5"):
        request = json_schema_request("anthropic", contract, model=model)
        assert request["output_config"]["format"]["schema"]["properties"]["score"]["type"] == "number"
        assert "maximum" not in request["output_config"]["format"]["schema"]["properties"]["score"]
        assert "maximum" in request["_schema_prompt"]
    for reply in ({"items": [], "score": 1}, {"items": ["x"], "score": 1},
                  {"items": ["ok"], "score": 6},
                  {"items": ["ok"], "score": 1, "note": 7}):
        assert not check_item(json.dumps(reply), contract)[0], reply


def test_anthropic_one_of_only_becomes_equivalent_any_of():
    from spendguard.generate.work_integrity.output_contract import check_item
    contract = {"oneOf": [{"type": "string"}, {"type": "integer"}]}
    request = json_schema_request("anthropic", contract, model="claude-opus-5-6")
    sent = request["output_config"]["format"]["schema"]
    assert "oneOf" not in sent and sent["anyOf"] == contract["oneOf"]
    assert not check_item("true", contract)[0]


def test_anthropic_earlier_model_fact_orders_required_properties_first():
    contract = {"type": "object", "additionalProperties": False, "properties": {
        "optional": {"type": "string"}, "required_value": {"type": "string"}},
        "required": ["required_value"]}
    older = json_schema_request("anthropic", contract, model="claude-opus-5-5")
    newer = json_schema_request("anthropic", contract, model="claude-opus-5-6")
    newer_fields = newer["output_config"]["format"]["schema"]["properties"]
    assert list(older["output_config"]["format"]["schema"]["properties"]) == ["required_value", "optional"]
    assert list(newer_fields) == ["optional", "required_value"]


def test_anthropic_unverified_schema_keyword_is_removed_without_losing_the_contract():
    contract = {"type": "object", "additionalProperties": False,
                "properties": {"answer": {"type": "string", "x-custom": "hint"}}}
    request = json_schema_request("anthropic", contract, model="claude-opus-5-6")
    assert json.loads(request["_schema_prompt"].splitlines()[-1]) == contract


def test_anthropic_batch_and_realtime_share_format_schema():
    from spendguard.generate.execution.vendor_call import merge_anthropic_batch_schema
    contract = {"type": "object", "additionalProperties": False,
                "properties": {"score": {"type": "number"}},
                "required": ["score"]}
    model = "claude-opus-5-6"
    realtime = json_schema_request("anthropic", contract, model=model)
    batch = {"model": model, "max_tokens": 100,
             "messages": [{"role": "user", "content": "grade"}]}
    merge_anthropic_batch_schema(batch, contract, "result", model)
    assert batch["output_config"]["format"] == realtime["output_config"]["format"]
    assert batch["messages"][0]["content"] == "grade"


def test_anthropic_compilation_400_retries_once_with_whole_schema():
    import anthropic
    import uuid
    from types import SimpleNamespace
    from unittest.mock import patch
    from spendguard.generate.execution import adapters
    from spendguard.generate.work_integrity.output_contract import check_item

    contract = {"type": "object", "additionalProperties": False,
                "properties": {"score": {"type": "number"}},
                "required": ["score"]}
    wire = []
    reply_text = ['{"score": 4}']
    class AnthropicCompilationRejection(Exception):
        status_code = 400
    class AnthropicCompilationStream:
        def __enter__(self):
            return self
        def __exit__(self, *_args):
            return False
        def get_final_message(self):
            return SimpleNamespace(content=[SimpleNamespace(type="text", text=reply_text[0])],
                                   usage=SimpleNamespace(input_tokens=10, output_tokens=5),
                                   stop_reason="end_turn")
    class AnthropicCompilationMessages:
        def stream(self, **kwargs):
            wire.append(kwargs)
            if (kwargs.get("output_config") or {}).get("format"):
                raise AnthropicCompilationRejection("Schema is too complex for compilation")
            return AnthropicCompilationStream()
    class AnthropicCompilationClient:
        def __init__(self, **_kwargs):
            self.messages = AnthropicCompilationMessages()
        def close(self):
            pass
    with patch.object(anthropic, "Anthropic", AnthropicCompilationClient), \
            patch.object(adapters.config, "api_key", return_value=uuid.uuid4().hex):
        result = adapters._call_once("anthropic:claude-opus-5-6", "grade", schema=contract,
                                     max_tokens=100, _skip_lane=True)
        first_wire = list(wire)
        wire.clear()
        reply_text[0] = '{"score": "invalid"}'
        rejected = adapters._call_once("anthropic:claude-opus-5-6", "grade", schema=contract,
                                       max_tokens=100, _skip_lane=True)
    assert not result.get("error"), result
    assert len(first_wire) == 2 and len(wire) == 1, (first_wire, wire)
    assert first_wire[0]["output_config"]["format"]["type"] == "json_schema", first_wire
    assert "format" not in first_wire[1].get("output_config", {}), first_wire
    assert json.dumps(contract) in first_wire[1]["messages"][-1]["content"], first_wire
    assert "format" not in wire[0].get("output_config", {}), wire
    assert result["schema_fallback_reason"], result
    assert check_item(result["text"], contract)[0], result
    assert rejected["error"] and "number" in rejected["error"], rejected


def test_anthropic_compilation_400_retries_with_whole_schema_when_tool_accepted():
    import anthropic
    import uuid
    from types import SimpleNamespace
    from unittest.mock import patch
    from spendguard.generate.execution import adapters

    contract = {"type": "object", "additionalProperties": False,
                "properties": {"score": {"type": "number"}}}
    wire = []
    class CompilationRejection(Exception):
        status_code = 400
    class ToolStream:
        def __enter__(self):
            return self
        def __exit__(self, *_args):
            return False
        def get_final_message(self):
            return SimpleNamespace(content=[SimpleNamespace(type="text", text='{"score": 4}')],
                                   usage=SimpleNamespace(input_tokens=10, output_tokens=5), stop_reason="end_turn")
    class ToolMessages:
        def stream(self, **kwargs):
            wire.append(kwargs)
            if len(wire) == 1:
                raise CompilationRejection("Schema is too complex for compilation")
            return ToolStream()
    class ToolClient:
        def __init__(self, **_kwargs):
            self.messages = ToolMessages()
        def close(self):
            pass
    with patch.object(anthropic, "Anthropic", ToolClient), \
            patch.object(adapters.config, "api_key", return_value=uuid.uuid4().hex):
        result = adapters.call("anthropic:claude-haiku-4-5", "grade", schema=contract,
                               metered_only=True, no_substitution=True)
    assert len(wire) == 2
    assert wire[0]["output_config"]["format"]["type"] == "json_schema"
    assert "tool_choice" not in wire[1]
    assert json.dumps(contract) in wire[1]["messages"][-1]["content"]
    assert "format" not in wire[1].get("output_config", {})
    assert result["text"] == '{"score": 4}' and not result["error"]


def test_anthropic_format_survives_later_effort_update():
    from spendguard.store.reference_data.models import apply_call_params
    request = {"model": "claude-opus-5-6", "max_tokens": 128_000}
    request.update(json_schema_request("anthropic", CONTRACT, model=request["model"],
                                       output_config={"effort": "high"}))
    apply_call_params(request["model"], request, dialect="anthropic")
    assert request["output_config"]["effort"] == "high"
    assert request["output_config"]["format"]["type"] == "json_schema"


def test_anthropic_live_and_batch_effort_and_local_violation():
    import anthropic
    import uuid
    from types import SimpleNamespace
    from unittest.mock import patch
    from spendguard.generate.execution import adapters
    from spendguard.generate.execution.submit import build_message_batch_requests
    from spendguard.store.call_corpus import call_corpus_accessors
    from spendguard.store.reference_data import model_default_effort_fact

    model = "claude-opus-5-6"
    contract = {"type": "object", "additionalProperties": False,
                "properties": {"score": {"type": "number"}},
                "required": ["score"]}
    calls = []
    class RecordedStream:
        def __enter__(self):
            return self
        def __exit__(self, *_args):
            return False
        def get_final_message(self):
            return SimpleNamespace(content=[SimpleNamespace(type="text", text='{"score": "invalid"}')],
                                   usage=SimpleNamespace(input_tokens=10, output_tokens=5), stop_reason="end_turn")
    class RecordedMessages:
        def stream(self, **kwargs):
            calls.append(kwargs)
            return RecordedStream()
    class RecordedClient:
        def __init__(self, **_kwargs):
            self.messages = RecordedMessages()
        def close(self):
            pass

    image = {"data_uri": "data:image/png;base64,aGVsbG8=", "media_type": "image/png",
             "b64": "aGVsbG8=", "w": 1, "h": 1}
    with patch.object(anthropic, "Anthropic", RecordedClient), \
            patch.object(adapters.config, "api_key", return_value=uuid.uuid4().hex), \
            patch.object(call_corpus_accessors, "resolve_calls_record_call",
                         wraps=call_corpus_accessors.resolve_calls_record_call) as record_call:
        default_result = adapters.call("anthropic:" + model, "grade", schema=contract,
                                       metered_only=True, no_substitution=True)
        explicit_result = adapters.call("anthropic:" + model, "grade", schema=contract, reasoning="high",
                                        metered_only=True, no_substitution=True)
        image_result = adapters.call("anthropic:" + model, "grade", schema=contract, images=[image],
                                     metered_only=True, no_substitution=True)
    assert record_call.call_count == 3
    assert len(calls) == 3, calls
    default_effort = model_default_effort_fact(model)["value"]
    assert calls[0]["output_config"]["effort"] == default_effort
    assert calls[1]["output_config"]["effort"] == "high"
    assert "thinking" not in calls[1]
    assert calls[2]["output_config"]["format"] == calls[0]["output_config"]["format"]
    assert any(block["type"] == "image" for block in calls[2]["messages"][0]["content"])
    for result in (default_result, explicit_result, image_result):
        assert result["text"] == '{"score": "invalid"}' and result["in_tok"] == 10 and result["out_tok"] == 5
        assert result["cost"] is not None and result["cost"] > 0
        assert result["schema_violation"] and "number" in result["error"]
    default_batch, _ = build_message_batch_requests(["grade"], model, schema=contract)
    explicit_batch, _ = build_message_batch_requests(["grade"], model, schema=contract, effort="high")
    assert default_batch[0]["params"]["output_config"] == calls[0]["output_config"]
    assert explicit_batch[0]["params"]["output_config"] == calls[1]["output_config"]


if __name__ == "__main__":
    from spendguard.generate.execution import schema as _schema_module
    fails = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                _schema_module._rejected_vendor_formats.clear()
                fn()
                print(f"  [OK] {name}")
            except AssertionError as e:
                fails += 1
                print(f"  [FAIL] {name} — {e}")
    print(f"\n{'[FAIL]' if fails else 'OK'} test_provider_schema_dialect: {fails} failure(s)")
    sys.exit(1 if fails else 0)
