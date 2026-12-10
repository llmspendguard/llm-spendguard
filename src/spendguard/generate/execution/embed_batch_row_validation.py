"""Validate embedding batch records against their shared declared shapes."""

import json
import math
from pathlib import Path

from spendguard.generate.work_integrity import check_output_contract_schema

EMBED_BATCH_ROW_SCHEMAS = json.loads((Path(__file__).parent / "embed_batch_row_schemas.json").read_text())
# JSON number parsing below rejects non-finite values before schema validation.


class EmbedIntegerOverflow(ValueError):
    """A JSON integer cannot be represented by an embedding float."""


def validate_embed_batch_row_shape(kind, row):
    """Enforce the declared shape of a decoded row."""
    check_output_contract_schema(row, EMBED_BATCH_ROW_SCHEMAS[kind])


def embed_response_has_encoded_vectors(body):
    """Identify encoded vectors in a validated vendor response."""
    return any(isinstance(item.get("embedding"), str) for item in body.get("data", []))


def interpret_embed_vendor_schema(row, kind):
    """Validate and interpret a vendor response."""
    from spendguard.store.call_corpus import interpret_batch_row_response

    try:
        validate_embed_batch_row_shape("success" if kind == "output" else "error", row)
    except ValueError:
        if kind != "output":
            raise
        validate_embed_batch_row_shape("success_mixed_encoding", row)
        import base64
        import binascii
        try:
            for item in row["response"]["body"]["data"]:
                if isinstance(item["embedding"], str):
                    base64.b64decode(item["embedding"], validate=True)
        except (ValueError, binascii.Error) as error:
            raise ValueError("invalid base64 embedding") from error
    return interpret_batch_row_response(row)


def classify_embed_request_support(row):
    """Validate a request and identify declared unsupported shapes."""
    try:
        validate_embed_batch_row_shape("request", row)
        token_input = False
    except ValueError as original:
        token_input = True
        for kind in ("request_token_array", "request_token_arrays"):
            try:
                validate_embed_batch_row_shape(kind, row)
                break
            except ValueError:
                continue
        else:
            raise original
    encoding = row["body"].get("encoding_format", "float")
    if encoding != "float":
        validate_embed_batch_row_shape("unsupported_encoding", encoding)
    return token_input, encoding != "float"


def _reject_embed_json_constant(value):
    """Reject non-standard JSON number literals."""
    raise ValueError(f"non-standard JSON constant: {value}")


def _parse_embed_json_float(value):
    """Reject finite JSON literals that overflow Python's floating-point range."""
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"JSON number overflows float: {value}")
    return number


def _parse_embed_json_integer(value):
    """Preserve integer values while rejecting float conversion overflow."""
    number = int(value)
    try:
        float(number)
    except OverflowError as error:
        raise EmbedIntegerOverflow("JSON integer overflows float") from error
    return number


def parse_embed_batch_json(line):
    """Decode strict JSON, rejecting non-finite values during number parsing."""
    try:
        return json.loads(line, parse_constant=_reject_embed_json_constant,
                          parse_float=_parse_embed_json_float, parse_int=_parse_embed_json_integer)
    except EmbedIntegerOverflow as error:
        error.decoded_row = json.loads(line, parse_constant=_reject_embed_json_constant,
                                       parse_float=_parse_embed_json_float)
        raise
