"""Validate embedding batch records against their shared declared shapes."""

import json
import math
from pathlib import Path

from spendguard.generate.work_integrity import check_output_contract_schema

EMBED_BATCH_ROW_SCHEMAS = json.loads((Path(__file__).parent / "embed_batch_row_schemas.json").read_text())


class EmbedIntegerOverflow(ValueError):
    """A JSON integer cannot be represented by an embedding float."""


def validate_embed_batch_row_shape(kind, row):
    """Enforce the declared shape of a decoded row."""
    check_output_contract_schema(row, EMBED_BATCH_ROW_SCHEMAS[kind])


def interpret_embed_vendor_schema(row, kind):
    """Validate and interpret a vendor response."""
    from spendguard.store.call_corpus import interpret_batch_row_response

    validate_embed_batch_row_shape("success" if kind == "output" else "error", row)
    return interpret_batch_row_response(row)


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
