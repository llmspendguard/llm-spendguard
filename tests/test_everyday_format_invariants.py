"""Compare ordinary and decorated schemas through the API shared with origin/main."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-everyday-format-invariants-")

import inspect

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


if __name__ == "__main__":
    test_decorated_schema_keeps_existing_vendor_enforcement_for_every_text_model()
