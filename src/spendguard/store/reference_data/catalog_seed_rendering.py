"""Pure deterministic rendering of authored catalog documents into seed SQL.

The gateway and the offline generator share this renderer. It accepts document
and schema values and performs no filesystem or database access.
"""
import datetime
import json

BATCH_STATE_PUBLISHED = "published"
BATCH_STATE_NOT_OFFERED = "not_offered"
BATCH_STATE_NOT_STATED = "not_stated"
BATCH_STATE_OPTIONS = frozenset((BATCH_STATE_PUBLISHED, BATCH_STATE_NOT_OFFERED, BATCH_STATE_NOT_STATED))
BATCH_RATE_FIELDS = ("batch_in", "batch_out")

MODEL_SCALAR_FIELDS = (
    "id", "provider", "retired_alias_of", "metered_id", "price", "price_error",
    "output_ceiling", "default_output_tokens", "context_window", "as_of", "provider_base", "reasoning",
    "vision", "capabilities", "billing_exempt_reason",
)
MODEL_SOURCE_FIELDS = frozenset((*MODEL_SCALAR_FIELDS, "aliases", "lane_spellings"))
MODEL_OPTIONAL_SOURCE_FIELDS = frozenset(("price_intervals", "successor"))
MODEL_OPTIONAL_SCALAR_FIELDS = ("price_intervals", "successor")


class CatalogUnsupportedModelFields(ValueError):
    """A model contains fields the catalog cannot preserve."""


def catalog_unsupported_model_fields(model_id, record, origin):
    """Identify unsupported fields without dropping authored data."""
    fields = sorted(set(record) - MODEL_SOURCE_FIELDS - MODEL_OPTIONAL_SOURCE_FIELDS)
    return f"{origin}: model {model_id!r}: unsupported model fields: {fields}" if fields else None


def catalog_batch_state_problems(model_id, card):
    """Validate one priced card's sourced Batch state and complete rate pair."""
    state = card.get("batch_state")
    if not isinstance(state, dict) or state.get("state") not in BATCH_STATE_OPTIONS:
        return [f"{model_id}: Batch state must be published, not_offered, or not_stated"]
    problems = []
    source = state.get("source")
    if not isinstance(source, str) or not source.strip():
        problems.append(f"{model_id}: Batch state source is required")
    try:
        checked = datetime.date.fromisoformat(state["verified"])
        if checked > datetime.datetime.now(datetime.timezone.utc).date():
            raise ValueError
    except (KeyError, TypeError, ValueError):
        problems.append(f"{model_id}: Batch state verified must be a non-future date")
    present = tuple(card.get(field) is not None for field in BATCH_RATE_FIELDS)
    if any(present) != all(present):
        problems.append(f"{model_id}: Batch input and output rates must be supplied together")
    elif (state["state"] == BATCH_STATE_PUBLISHED) != all(present):
        problems.append(f"{model_id}: Batch state disagrees with published rates")
    return problems


def catalog_seed_batch_state_problems(model_id, record):
    """Check every authored priced card before rendering the seed."""
    problems = []
    for card in [record.get("price"), *(record.get("price_intervals") or [])]:
        if isinstance(card, dict) and card.get("in_") is not None and card.get("out") is not None:
            problems.extend(catalog_batch_state_problems(model_id, card))
    return problems


def _catalog_seed_sql_literal(value):
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, (dict, list)):
        value = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return "'" + str(value).replace("'", "''") + "'"


def _catalog_seed_insert_statement(table, columns, values):
    return f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({', '.join(map(_catalog_seed_sql_literal, values))});"


def render_catalog_seed(document, schema_text, *, provenance_authored, provenance_sourced):
    """Return deterministic SQL preserving sparse records and section shapes.

    Missing optional values remain missing through ``present_fields``. Unknown
    model fields are rejected instead of being silently lost. An empty document
    is valid for local authoring; the shipped-seed CLI rejects empty catalogs.
    """
    models = document.get("models") or {}
    statements = [schema_text.rstrip(), "", "BEGIN IMMEDIATE;"]
    scalar_fields = (*MODEL_SCALAR_FIELDS, *MODEL_OPTIONAL_SCALAR_FIELDS)
    for model_id, record in sorted(models.items()):
        problem = catalog_unsupported_model_fields(model_id, record, "catalog document")
        if problem:
            raise CatalogUnsupportedModelFields(problem)
        if record.get("id") != model_id:
            raise ValueError(f"catalog key/id mismatch: {model_id!r} != {record.get('id')!r}")
        problems = catalog_seed_batch_state_problems(model_id, record)
        if problems:
            raise ValueError("; ".join(problems))
        statements.append(_catalog_seed_insert_statement(
            "models", (*scalar_fields, "present_fields", "provenance"),
            tuple(record.get(field) for field in scalar_fields)
            + (sorted(record), provenance_authored),
        ))
        for ordinal, alias in enumerate(record.get("aliases") or []):
            statements.append(_catalog_seed_insert_statement(
                "model_aliases", ("model_id", "ordinal", "alias", "provenance"),
                (model_id, ordinal, alias, provenance_authored),
            ))
        for lane, spellings in sorted((record.get("lane_spellings") or {}).items()):
            for ordinal, spelling in enumerate(spellings):
                statements.append(_catalog_seed_insert_statement(
                    "model_lane_spellings", ("model_id", "lane", "ordinal", "spelling", "provenance"),
                    (model_id, lane, ordinal, spelling, provenance_authored),
                ))
    for section, entries in sorted((key, value) for key, value in document.items() if key != "models"):
        section_is_object = isinstance(entries, dict)
        statements.append(_catalog_seed_insert_statement(
            "catalog_section_shapes", ("section", "is_object"), (section, section_is_object),
        ))
        normalized_entries = entries if section_is_object else {"value": entries}
        for entry_key, value in sorted(normalized_entries.items()):
            statements.append(_catalog_seed_insert_statement(
                "catalog_sections", ("section", "entry_key", "value", "provenance"),
                (section, entry_key, json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False),
                 provenance_sourced),
            ))
    statements.extend(("COMMIT;", ""))
    return "\n".join(statements)
