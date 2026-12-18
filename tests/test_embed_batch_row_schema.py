"""Exercise every declared consumed field against the JSON type boundary."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-embed-batch-row-schema-")
import copy
import json
import math
import unittest

from spendguard.generate.execution.embed_batch_row_validation import (
    EMBED_BATCH_ROW_SCHEMAS, parse_embed_batch_json, validate_embed_batch_row_shape,
)

_ABSENT = object()
_CASES = (_ABSENT, None, True, 1, 1.5, float("nan"), float("inf"), "", "text", [], ["text"], {}, {"x": 1})
_EXAMPLES = {
    "request": {"custom_id": "id", "body": {"input": ["text"]}},
    "success": {"custom_id": "id", "error": None, "response": {"status_code": 200, "error": None,
        "body": {"error": None, "usage": {}, "data": [{"index": 0, "embedding": [1.0]}]}}},
    "error": {"custom_id": "id", "error": {"message": "bad"}, "response": None},
    "request_token_array": {"custom_id": "id", "body": {"input": [1]}},
    "request_token_arrays": {"custom_id": "id", "body": {"input": [[1]]}},
    "success_base64": {"custom_id": "id", "response": {"status_code": 200,
        "body": {"data": [{"index": 0, "embedding": "eA=="}]}}},
    "success_mixed_encoding": {"custom_id": "id", "response": {"status_code": 200,
        "body": {"data": [{"index": 0, "embedding": [1.0]}, {"index": 1, "embedding": "eA=="}]}}},
    "unsupported_encoding": "base64",
}


def _schema_example_value(schema):
    if "const" in schema:
        return schema["const"]
    types = schema.get("type", "object")
    types = [types] if isinstance(types, str) else types
    kind = types[0]
    if kind == "object":
        return {k: _schema_example_value(v) for k, v in schema.get("properties", {}).items()}
    if kind == "array":
        return [_schema_example_value(schema["items"])] if "items" in schema else ["x"]
    return {"string": "x", "integer": 1, "number": 1.0, "null": None, "boolean": True}[kind]


def _schema_field_paths(schema, path=()):
    for key, child in schema.get("properties", {}).items():
        yield path + (key,), child, key in schema.get("required", ())
        yield from _schema_field_paths(child, path + (key,))
    if "items" in schema:
        yield path + (0,), schema["items"], True
        yield from _schema_field_paths(schema["items"], path + (0,))


def _schema_oracle(value, schema):
    if value is _ABSENT:
        return False
    types = schema.get("type", [])
    types = [types] if isinstance(types, str) else types
    matches = {"object": lambda x: isinstance(x, dict), "array": lambda x: isinstance(x, list),
               "string": lambda x: isinstance(x, str), "integer": lambda x: type(x) is int,
               "number": lambda x: type(x) in (int, float) and math.isfinite(x),
               "null": lambda x: x is None, "boolean": lambda x: type(x) is bool}
    if types and not any(matches[k](value) for k in types):
        return False
    if "const" in schema and value != schema["const"]:
        return False
    if isinstance(value, str) and len(value) < schema.get("minLength", 0):
        return False
    if isinstance(value, list):
        if len(value) < schema.get("minItems", 0):
            return False
        if "items" in schema and not all(_schema_oracle(v, schema["items"]) for v in value):
            return False
    if isinstance(value, dict):
        if any(k not in value for k in schema.get("required", ())):
            return False
        if any(k in value and not _schema_oracle(value[k], s) for k, s in schema.get("properties", {}).items()):
            return False
    return True


class EmbedBatchSchemaBoundaryTests(unittest.TestCase):
    def test_nonfinite_json_numbers_are_rejected_at_parse_time(self):
        for literal in ("NaN", "Infinity", "-Infinity", "1e9999", "-1e9999"):
            with self.subTest(literal=literal), self.assertRaises(ValueError):
                parse_embed_batch_json(literal)

    def test_old_acceptance_symptoms_are_rejected(self):
        from spendguard.store.call_corpus.batch_result_interpretation import interpret_batch_row_response

        row = copy.deepcopy(_EXAMPLES["success"])
        row["response"]["error"] = {}
        body, error = interpret_batch_row_response(row)
        self.assertIsNotNone(body)  # The old interpreter accepted this conflicting shape.
        self.assertIsNone(error)
        with self.assertRaises(ValueError):
            validate_embed_batch_row_shape("success", row)
        request = copy.deepcopy(_EXAMPLES["request"])
        request["body"]["input"] = None
        value = request["body"]["input"]
        old_count = len(value) if isinstance(value, list) and (not value or not isinstance(value[0], int)) else 1
        self.assertEqual(old_count, 1)
        with self.assertRaises(ValueError):
            validate_embed_batch_row_shape("request", request)

    def test_all_declared_fields_and_json_types(self):
        # These contract anchors are independent of the declaration under test.
        for kind, path, value in (("success", ("response", "error"), {}),
                                  ("request", ("body", "input"), None)):
            row = copy.deepcopy(_EXAMPLES[kind])
            row[path[0]][path[1]] = value
            with self.subTest(kind=kind, path=path), self.assertRaises(ValueError):
                validate_embed_batch_row_shape(kind, row)
        for kind, schema in EMBED_BATCH_ROW_SCHEMAS.items():
            for path, field, required in _schema_field_paths(schema):
                for candidate in _CASES:
                    row = copy.deepcopy(_EXAMPLES[kind])
                    cursor, node = row, schema
                    for position, step in enumerate(path[:-1]):
                        child = node["items"] if isinstance(step, int) else node["properties"][step]
                        cursor[step] = ([_schema_example_value(child["items"])]
                                        if isinstance(path[position + 1], int)
                                        else _schema_example_value(child))
                        cursor, node = cursor[step], child
                    if candidate is _ABSENT:
                        if isinstance(path[-1], int):
                            del cursor[path[-1]]
                        else:
                            cursor.pop(path[-1], None)
                    else:
                        cursor[path[-1]] = copy.deepcopy(candidate)
                    expected = (not required if candidate is _ABSENT else _schema_oracle(candidate, field))
                    try:
                        row = parse_embed_batch_json(json.dumps(row))
                        validate_embed_batch_row_shape(kind, row)
                        accepted = True
                    except ValueError:
                        accepted = False
                    with self.subTest(kind=kind, path=path, value=repr(candidate)):
                        self.assertEqual(accepted, expected)


if __name__ == "__main__":
    unittest.main(verbosity=2)
