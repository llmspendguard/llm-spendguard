"""Compare ordinary and decorated schemas through the API shared with origin/main."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-everyday-format-invariants-")

import inspect
import json

from spendguard.generate.execution.schema import json_schema_request
from spendguard.store.reference_data import catalog_seed_document

EVERYDAY_SCHEMA_DIALECT_MARKER = "draft-marker"


def _has_vendor_shape_format(fields):
    return bool(fields.get("response_format") or fields.get("tool_choice") or
                (fields.get("output_config") or {}).get("format"))


def _vendor_shape_schema(fields):
    if fields.get("response_format"):
        return fields["response_format"]["json_schema"]["schema"]
    if (fields.get("output_config") or {}).get("format"):
        return fields["output_config"]["format"]["schema"]
    return fields["tools"][0]["input_schema"]


def test_decorated_schema_keeps_existing_vendor_enforcement_for_every_text_model():
    accepts_model = "model" in inspect.signature(json_schema_request).parameters

    def request_fields(kind, schema, model):
        options = {"model": model} if accepts_model else {}
        return json_schema_request(kind, schema, **options)

    ordinary = {"type": "object", "properties": {"answer": {"type": "string"}},
                "required": ["answer"]}
    decorated = (
        {**ordinary, "additionalProperties": False},
        {"type": "object", "properties": {"items": {"type": "array", "items": ordinary}},
         "required": ["items"]},
        {"type": "object", "properties": {"answer": {"type": "string", "maxLength": 9}},
         "required": ["answer"]},
        {"title": "Result", **ordinary},
        {"$schema": EVERYDAY_SCHEMA_DIALECT_MARKER, **ordinary},
    )
    catalog = catalog_seed_document(read_only=True)
    for model, record in catalog["models"].items():
        if (record.get("availability") or {}).get("answer_only"):
            continue  # Historical answers have no inference format contract.
        kind = record.get("provider")
        if kind not in ("openai", "anthropic") or record.get("capabilities", {}).get("mode") == "embedding":
            continue
        original_fields = request_fields(kind, ordinary, model)
        if not _has_vendor_shape_format(original_fields):
            continue
        for schema in decorated:
            fields = request_fields(kind, schema, model)
            assert _has_vendor_shape_format(fields), (model, schema, fields)
            vendor_schema = _vendor_shape_schema(fields)
            for annotation in ("$schema", "title"):
                if annotation in schema:
                    assert annotation not in vendor_schema, (model, annotation, vendor_schema)


def test_every_text_route_uses_its_recorded_format_and_annotations_need_no_prompt():
    catalog = catalog_seed_document(read_only=True)
    routes = catalog["structured_formats"]["routes"]
    kimi = next(model for model, record in catalog["models"].items()
                if record.get("provider") == "moonshot")
    options = {"model": kimi} if "model" in inspect.signature(json_schema_request).parameters else {}
    first = json_schema_request("compat", {"type": "object"}, **options)
    assert first.get("response_format", {}).get("type") == "json_schema", first
    from spendguard.generate.execution.schema import schema_request_choice
    schema = {"$schema": EVERYDAY_SCHEMA_DIALECT_MARKER, "title": "Result",
              "type": "object", "description": "An answer", "properties": {
                  "answer": {"type": "string", "default": "example", "examples": ["example"]}},
              "required": ["answer"]}
    for model, record in catalog["models"].items():
        if (record.get("availability") or {}).get("answer_only"):
            continue  # Historical answers have no inference format contract.
        if routes[model].get("_model", {}).get("status") == "not_text_model":
            continue
        kind = record["provider"] if record["provider"] in ("openai", "anthropic") else "compat"
        for route, fact in routes[model].items():
            selected = schema_request_choice(kind, schema, model=model, route=route)
            method = fact["method"]
            fields = selected["fields"]
            if method == "chat_json_schema" and fact["status"] == "supported":
                assert fields["response_format"]["type"] == "json_schema", (model, route, selected)
                vendor_schema = fields["response_format"]["json_schema"]["schema"]
                assert vendor_schema["additionalProperties"] is False
                assert vendor_schema["properties"]["answer"]["type"] == "string"
                assert not any(word in json.dumps(vendor_schema) for word in (
                    '"$schema"', '"title"', '"description"', '"default"', '"examples"'))
                assert selected["enforcement"] == "vendor", (model, route, selected)
                assert "_schema_prompt" not in fields, (model, route, selected)
            elif method == "chat_json_object" and fact["status"] == "supported":
                assert fields["response_format"] == {"type": "json_object"}, (model, route, selected)
                assert "JSON Schema" in fields["_schema_prompt"]
            elif method == "anthropic_json_schema" and fact["status"] == "supported":
                assert selected["enforcement"] == "vendor", (model, route, selected)
                assert "_schema_prompt" not in fields, (model, route, selected)
                assert _vendor_shape_schema(fields)["properties"]["answer"]["type"] == "string"
            elif method == "installed_cli_option" and fact["status"] == "supported":
                assert fact["option"], (model, route, fact)
            else:
                assert selected["enforcement"] == "checked_here", (model, route, selected)
                assert "JSON Schema" in fields["_schema_prompt"], (model, route, selected)


def test_metered_vendor_wire_carries_catalogued_format_and_billed_input_counts_it():
    from wire_recorder import record
    from spendguard.store.reference_data import request_billed_bound as bound
    from test_anthropic_streaming_transport import _recording_anthropic
    import anthropic
    from spendguard.generate.execution import adapters

    catalog = catalog_seed_document(read_only=True)
    schema = {"type": "object", "properties": {"answer": {"type": "string"}}, "required": ["answer"]}
    representatives = {}
    for model, model_fact in catalog["models"].items():
        route_fact = catalog["structured_formats"]["routes"].get(model, {}).get("chat", {})
        if (model_fact.get("capabilities", {}).get("mode") != "embedding"
                and route_fact.get("status") == "supported"
                and route_fact.get("method") in ("chat_json_schema", "chat_json_object")):
            representatives.setdefault(model_fact["provider"], (model, route_fact))
    assert representatives
    for vendor, (model, fact) in representatives.items():
        request, _result, count = record(vendor, model, schema=schema,
                                         metered_only=True, no_substitution=True)
        assert count == 1 and request, (vendor, model, count)
        assert request["response_format"]["type"] == fact["method"].removeprefix("chat_")
        payload = json.dumps(request, ensure_ascii=False, separators=(",", ":"))
        if fact["method"] == "chat_json_schema":
            assert request["response_format"]["json_schema"]["schema"]["properties"]["answer"]
        else:
            assert any(json.dumps(schema, ensure_ascii=False) in message["content"]
                       for message in request["messages"])
        counted = bound._bounded_structured_format_input(vendor, request, len(payload.encode("utf-8")))
        assert counted >= len(payload.encode("utf-8")), (vendor, request)
        if vendor == "openai":
            priced = {**request, "max_completion_tokens": request.get("max_completion_tokens") or
                      request.get("max_tokens")}
            priced.pop("max_tokens", None)
            assert bound.strict_request_billed_bound(model, vendor, priced) > 0
    anthropic_model, anthropic_details = next((model, details) for model, details in catalog["models"].items()
                                              if details["provider"] == "anthropic")
    fake, capture = _recording_anthropic()
    original = anthropic.Anthropic
    anthropic.Anthropic = fake
    try:
        adapters._call_once("anthropic:" + anthropic_model, "Return JSON.", schema=schema,
                            max_tokens=anthropic_details["output_ceiling"]["value"], _skip_lane=True)
    finally:
        anthropic.Anthropic = original
    assert capture["stream_called"] and capture["stream_kw"]
    anthropic_request = capture["stream_kw"]
    assert anthropic_request["output_config"]["format"]["type"] == "json_schema"
    anthropic_payload = json.dumps(anthropic_request, ensure_ascii=False, separators=(",", ":"))
    assert bound._bounded_structured_format_input("anthropic", anthropic_request,
                                                   len(anthropic_payload.encode("utf-8"))) >= len(anthropic_payload.encode("utf-8"))
    assert bound.strict_request_billed_bound(anthropic_model, "anthropic", anthropic_request) > 0


def test_vendor_word_subsets_preserve_unenforced_caller_rules():
    from spendguard.generate.execution.schema import schema_request_choice

    catalog = catalog_seed_document(read_only=True)
    limits_by_vendor = catalog["structured_formats"]["vendor_schema_words"]
    for model, record in catalog["models"].items():
        if (record.get("availability") or {}).get("answer_only"):
            continue  # Historical answers have no inference format contract.
        vendor = record["provider"]
        if vendor not in limits_by_vendor:
            continue
        fact = catalog["structured_formats"]["routes"].get(model, {}).get("chat", {})
        if fact.get("method") != "chat_json_schema":
            continue
        locally_limited = {"type": "object", "properties": {
            "answer": {"type": "string", "maxLength": len(EVERYDAY_SCHEMA_DIALECT_MARKER)}},
            "required": ["answer"]}
        selected = schema_request_choice("compat", locally_limited, model=model)
        documented = limits_by_vendor[vendor]["documented_keywords"]
        if "maxLength" in documented:
            assert selected["enforcement"] == "vendor" and "_schema_prompt" not in selected["fields"]
        else:
            assert selected["enforcement"] == "vendor_and_checked_here"
            assert "maxLength" in selected["fields"]["_schema_prompt"]
        unknown_combination = {**locally_limited, "oneOf": [{"type": "object"}]}
        fallback = schema_request_choice("compat", unknown_combination, model=model)
        assert fallback["enforcement"] == "checked_here", (model, fallback)
        assert fallback["fields"]["response_format"] == {"type": "json_object"}
        assert json.dumps(unknown_combination) in fallback["fields"]["_schema_prompt"]


if __name__ == "__main__":
    test_every_text_route_uses_its_recorded_format_and_annotations_need_no_prompt()
    test_decorated_schema_keeps_existing_vendor_enforcement_for_every_text_model()
    test_metered_vendor_wire_carries_catalogued_format_and_billed_input_counts_it()
    test_vendor_word_subsets_preserve_unenforced_caller_rules()
