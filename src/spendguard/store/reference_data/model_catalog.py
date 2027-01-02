"""The sole public port for model records, pricing metadata and catalog authoring.

Use author_catalog_records to change a seed or local layer. The private physical
section owns JSON seeds, deterministic SQL generation, SQLite and transactions.

WHY THIS EXISTS: model facts were spread across six owner modules (pricing, models, catalog, lane_registry,
lane_catalog, reasoning_equivalence) + config + scattered literals, with no single per-model record — so a fresh
env had gemini/deepseek unpriced (they lived only in the synced LiteLLM cache), and a model id / price / ceiling /
reasoning-floor could be authored in several places at once. This module is the ONE place a model fact is authored.

Price tables are derived IN MEMORY from this catalog; the synced LiteLLM cache is a BREADTH fallback
for models not in the catalog. PUBLISHED fields (price, output_ceiling) carry the PROVIDER as origin via a `source` +
`verified` provenance; INTERNAL decisions (lane<->metered spelling, chosen reasoning floor) are authored here.

Record schema (the DATA CONTRACT — see validate()):
  id: str (stable key)                      provider: str
  aliases: [str]                            retired_alias_of: str | null
  metered_id: str                           lane_spellings: {lane: [use-name, ...]}
  price: {in_, out, cached_in, batch_in, batch_out, batch_cached_in?, source, verified} | null   price_error: str | null
  price_intervals: [{in_, out, ..., source, verified, valid_from, valid_until}] (optional)
  output_ceiling: {value: int|null, source: str|null}     context_window: {value: int|null, source, verified} | null
  default_output_tokens: {value: int, source: str, verified: date} | null
  as_of: "YYYY-MM-DD" | null (last tracked price/capability change; nullable legacy during bootstrap rollout)
  provider_base: true (ONLY on the one reliable base model per provider — the tier-3 fallback target; absent else)
  reasoning: {floor: str|null, effort_ok: bool, reasoning_floor: str|null, reasons_by_default: bool,
              tokens_param: str, style: one of REASONING_STYLES}

No dependency on pricing/models (avoids a circular import — pricing reads THIS at load). $0."""
import copy
import base64
import contextlib
import contextvars
import datetime
import fcntl
import functools
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import tempfile

from spendguard.store.configuration import sync_published_directory as _catalog_sync_directory

from .catalog_provenance import PROVENANCE_AUTHORED, PROVENANCE_SOURCED
from .catalog_seed_rendering import (
    BATCH_ALL_RATE_FIELDS as CATALOG_ALL_BATCH_RATE_FIELDS,
    BATCH_RATE_FIELDS as CATALOG_BATCH_RATE_FIELDS,
    BATCH_STATE_NOT_STATED, BATCH_STATE_PUBLISHED,
    CATALOG_MODEL_MODES,
    catalog_batch_state_problems,
    CatalogUnsupportedModelFields,
    render_catalog_seed,
)

_HERE = os.path.dirname(os.path.abspath(__file__))
_CATALOG_JSON_FILENAME = "model_catalog.json"
_CATALOG_DATABASE_PATH = os.path.join(_HERE, "catalog.sqlite")
_CATALOG_SEED_FILENAME = "catalog_seed.sql"
_CATALOG_SCHEMA_FILENAME = "catalog_schema.sql"
_CATALOG_TRANSACTION_SUFFIX = ".catalog-transaction.json"
_CATALOG_LOCAL_SEED_SUFFIX = ".seed.sql"
_CATALOG_BACKUP_SUFFIX = "~"
_CATALOG_STAGE_SUFFIX = ".price-author.tmp"
_CATALOG_ENCODING = "utf-8"
_CATALOG_BASE64_ENCODING = "ascii"
_CATALOG_MEMORY_DATABASE = ":memory:"
_CATALOG_BUILD_PROVENANCE_TABLE = "catalog_build_provenance"
_CATALOG_BUILD_SEED_DIGEST_KEY = "seed_sha256"
_CATALOG_FLOOR_CACHE_GENERATIONS = 8
_CATALOG_JSON_INDENT = 2
_CATALOG_LAYER_SEED = "seed"
_CATALOG_LAYER_LOCAL = "local"
_CATALOG_WORKSPACE = contextvars.ContextVar("catalog_authoring_workspace", default=None)
_CATALOG_SOURCE_OVERRIDE = contextvars.ContextVar("catalog_source_override", default=None)
def _catalog_doctor_launch():
    """Recognize doctor before a startup hook imports the package."""
    arguments = getattr(sys, "orig_argv", ())
    for index, argument in enumerate(arguments):
        if argument == "-m" and arguments[index + 1:index + 3] == ["spendguard", "doctor"]:
            return True
        if Path(argument).name == "spendguard" and arguments[index + 1:index + 2] == ["doctor"]:
            return True
    return False


_CATALOG_INSPECTION_ONLY = contextvars.ContextVar("catalog_inspection_only", default=False)
_CATALOG_INSPECTION_ONLY.set(_catalog_doctor_launch())

MODEL_CATALOG_COMPLETENESS_CONTRACT = {
    "aliases": ("list", "required"),
    "as_of": ("date", "required"),
    "billing_exempt_reason": ("str", "optional"),
    "capabilities": ("dict", "required"),
    "capabilities.embed_max_batch": ("dict", "optional"),
    "capabilities.embed_max_batch.source": ("str", "required"),
    "capabilities.embed_max_batch.value": ("positive_int", "required"),
    "capabilities.function_calling": ("bool", "optional"),
    "capabilities.forced_tool_choice": ("dict", "optional"),
    "capabilities.forced_tool_choice.value": ("bool", "required"),
    "capabilities.forced_tool_choice.source": ("str", "required"),
    "capabilities.forced_tool_choice.verified": ("date", "required"),
    "capabilities.structured_output_earlier_rules": ("dict", "optional"),
    "capabilities.structured_output_earlier_rules.value": ("bool", "required"),
    "capabilities.structured_output_earlier_rules.source": ("str", "required"),
    "capabilities.structured_output_earlier_rules.verified": ("date", "required"),
    "capabilities.image_input": ("dict", "optional"),
    "capabilities.image_input.formats": ("list", "required"),
    "capabilities.image_input.header": ("dict", "required"),
    "capabilities.image_input.max_body_bytes": ("positive_int", "required"),
    "capabilities.image_input.max_image_bytes": ("positive_int", "required"),
    "capabilities.image_input.max_pixels": ("positive_int", "required"),
    "capabilities.image_input.max_side_px": ("positive_int", "required"),
    "capabilities.image_input.min_pixels": ("positive_int", "required"),
    "capabilities.image_input.min_side_px": ("positive_int", "required"),
    "capabilities.image_input.source": ("str", "required"),
    "capabilities.image_input.token_rule_basis": ("str", "nullable"),
    "capabilities.image_input_source": ("str", "optional"),
    "capabilities.image_rules_absent_reason": ("str", "optional"),
    "capabilities.lane_use_absent_reason": ("str", "optional"),
    "capabilities.long_context": ("dict", "optional"),
    "capabilities.long_context.header": ("dict", "required"),
    "capabilities.long_context.source": ("str", "required"),
    "capabilities.long_context.value": ("positive_int", "required"),
    "capabilities.ltsafe_support_until": ("date", "optional"),
    "capabilities.mode": ("str", "required"),
    "capabilities.mode_source": ("str", "optional"),
    "capabilities.mode_verified": ("date", "optional"),
    "capabilities.aliases_exempt_reason": ("str", "optional"),
    "capabilities.batch_api_exempt_reason": ("str", "optional"),
    "capabilities.context_window_exempt_reason": ("str", "optional"),
    "capabilities.reasoning_exempt_reason": ("str", "optional"),
    "capabilities.reasoning_efforts_absent_reason": ("str", "optional"),
    "capabilities.reasoning_efforts": ("list", "optional"),
    # A chat model whose provider publishes NO authoritative output-token max declares that here (a non-empty,
    # reviewed reason). The completeness audit then exempts output_ceiling for it (it floors at runtime) instead of
    # fabricating a ceiling value — empty > wrong. Sits beside capabilities.mode, which already gates field
    # applicability in the same audit. See tests/test_published_output_ceilings.py (the deliberate Kimi floor).
    "capabilities.output_ceiling_exempt_reason": ("str", "optional"),
    "capabilities.parallel_function_calling": ("bool", "optional"),
    "capabilities.pdf_input": ("bool", "optional"),
    "capabilities.prompt_caching": ("bool", "optional"),
    "capabilities.implicit_cache_writes": ("dict", "optional"),
    "capabilities.implicit_cache_writes.value": ("bool", "required"),
    "capabilities.implicit_cache_writes.source": ("str", "required"),
    "capabilities.implicit_cache_writes.verified": ("date", "required"),
    "capabilities.question_context_tokens": ("positive_int", "optional"),
    "capabilities.regional_endpoint": ("dict", "optional"),
    "capabilities.regional_endpoint.host": ("str", "required"),
    "capabilities.regional_endpoint.price_multiplier": ("number", "required"),
    "capabilities.regional_endpoint.source": ("str", "required"),
    "capabilities.released": ("date", "optional"),
    "capabilities.release_source": ("str", "optional"),
    "capabilities.vendor_status": ("str", "optional"),
    "capabilities.vendor_model_source": ("str", "optional"),
    "capabilities.unit_not_stored": ("dict", "optional"),
    "capabilities.unit_not_stored.rates": ("dict", "required"),
    "capabilities.unit_not_stored.source": ("str", "required"),
    "capabilities.unit_not_stored.verified": ("date", "required"),
    "capabilities.token_rates_not_stored": ("dict", "optional"),
    "capabilities.token_rates_not_stored.input_per_million_tokens": ("number", "required"),
    "capabilities.token_rates_not_stored.source": ("str", "required"),
    "capabilities.token_rates_not_stored.verified": ("date", "required"),
    "capabilities.time_of_day_rate_not_stored": ("dict", "optional"),
    "capabilities.time_of_day_rate_not_stored.rates": ("dict", "required"),
    "capabilities.time_of_day_rate_not_stored.source": ("str", "required"),
    "capabilities.time_of_day_rate_not_stored.verified": ("date", "required"),
    "capabilities.vendor_status_source": ("str", "optional"),
    "capabilities.shutdown_date": ("date", "optional"),
    "capabilities.vendor_successor_id": ("str", "optional"),
    "capabilities.served_successor_id": ("str", "optional"),
    "capabilities.response_schema": ("bool", "optional"),
    "capabilities.source": ("str", "optional"),
    "capabilities.tool_choice": ("bool", "optional"),
    "capabilities.verified": ("date", "optional"),
    "context_window": ("dict", "required"),
    "context_window.source": ("str", "required"),
    "context_window.value": ("positive_int", "required"),
    "context_window.verified": ("date", "required"),
    "capabilities.dispatch_id": ("str", "optional"),
    "id": ("str", "required"),
    "lane_spellings": ("dict", "empty_allowed"),
    "metered_id": ("str", "required"),
    "output_ceiling": ("dict", "required"),
    "output_ceiling.source": ("str", "required"),
    "output_ceiling.value": ("positive_int", "required"),
    "output_ceiling.verified": ("date", "optional"),
    "default_output_tokens": ("dict", "optional"),
    "default_output_tokens.value": ("positive_int", "required"),
    "default_output_tokens.source": ("str", "required"),
    "default_output_tokens.verified": ("date", "required"),
    "price": ("dict", "required"),
    "price.audio_in": ("number", "optional"),
    "price.batch_cached_in": ("number", "optional"),
    "price.batch_cache_write": ("number", "optional"),
    "price.batch_cache_write_1h": ("number", "optional"),
    "price.batch_cache_write_12h": ("number", "optional"),
    "price.batch_in": ("number", "optional"),
    "price.batch_out": ("number", "optional"),
    "price.batch_state": ("dict", "optional"),
    "price.batch_state.state": ("str", "required"),
    "price.batch_state.source": ("str", "required"),
    "price.batch_state.support_source": ("str", "optional"),
    "price.batch_state.verified": ("date", "required"),
    "price.batch_state.rates": ("dict", "optional"),
    **{f"price.batch_state.{group}.{field}": ("dict", "optional")
       for group in ("rates", "long_rates") for field in CATALOG_ALL_BATCH_RATE_FIELDS},
    **{f"price.batch_state.{group}.{field}.{part}": (kind, "optional")
       for group in ("rates", "long_rates") for field in CATALOG_ALL_BATCH_RATE_FIELDS
       for part, kind in (("kind", "str"), ("cell", "str"), ("sentence", "str"),
                          ("multiplier", "number"), ("base", "str"), ("source", "str"),
                          ("verified", "date"))},
    "price.batch_state.long_rates": ("dict", "optional"),
    "price.cached_in": ("number", "optional"),
    "price.cache_write": ("number", "optional"),
    "price.cache_write_duration": ("str", "optional"),
    "price.cache_write_1h": ("number", "optional"),
    "price.cache_write_12h": ("number", "optional"),
    "price.in_": ("number", "required"),
    "price.long_prompt": ("dict", "optional"),
    "price.not_offered_rate_classes": ("list", "optional"),
    "price.out": ("number", "required"),
    "price.source": ("str", "required"),
    "price.verified": ("date", "required"),
    "price_error": ("str", "nullable"),
    "price_intervals": ("interval_list", "optional"),
    "provider": ("str", "required"),
    "provider_base": ("bool", "optional"),
    "reasoning": ("dict", "required"),
    "reasoning.default_effort": ("dict", "optional"),
    "reasoning.default_effort.value": ("str", "required"),
    "reasoning.default_effort.basis": ("str", "required"),
    "reasoning.default_effort.verified": ("date", "optional"),
    "reasoning.acceptance_output_tokens": ("positive_int", "optional"),
    "reasoning.acceptance_output_basis": ("str", "optional"),
    "reasoning.reasons_by_default_basis": ("str", "optional"),
    "reasoning.effort_ok": ("bool", "required"),
    "reasoning.floor": ("str", "nullable"),
    "reasoning.reasoning_floor": ("str", "nullable"),
    "reasoning.reasons_by_default": ("bool", "required"),
    "reasoning.style": ("str", "required"),
    "reasoning.source": ("str", "optional"),
    "reasoning.tokens_param": ("str", "required"),
    "reasoning.verified": ("date", "optional"),
    "retired_alias_of": ("str", "nullable"),
    "successor": ("dict", "optional"),
    "successor.id": ("str", "required"),
    "successor.decided": ("date", "required"),
    "successor.basis": ("str", "required"),
    "successor.scope": ("str", "optional"),
    "availability": ("dict", "optional"),
    **{f"availability.{field}": ("str", "optional") for field in
       ("state", "source", "checked", "shutdown", "reason", "kind", "route")},
    "availability.answer_only": ("bool", "optional"),
    "availability.conditional_successor": ("bool", "optional"),
    "vision": ("bool", "required"),
}

# The rate names are the same declared Batch classes that the seed renderer validates.
for _catalog_batch_basis_group in ("rates", "long_rates"):
    for _catalog_batch_rate_name in CATALOG_ALL_BATCH_RATE_FIELDS:
        _catalog_basis_path = f"price.batch_state.{_catalog_batch_basis_group}.{_catalog_batch_rate_name}"
        MODEL_CATALOG_COMPLETENESS_CONTRACT[_catalog_basis_path] = ("dict", "optional")
        for _catalog_basis_part, _catalog_basis_type in (
                ("kind", "str"), ("cell", "str"), ("sentence", "str"),
                ("multiplier", "number"), ("base", "str")):
            MODEL_CATALOG_COMPLETENESS_CONTRACT[f"{_catalog_basis_path}.{_catalog_basis_part}"] = (
                _catalog_basis_type, "required" if _catalog_basis_part == "kind" else "optional")

REASONING_STYLES = ("param", "suffix", "thinking", "none")   # enum domain for reasoning.style (DATA_CONTRACT)
CATALOG_PLAN_LANE_SUCCESSOR_SCOPE = "plan_lane"
CATALOG_AVAILABILITY_STATES = frozenset((
    "current", "offered_older", "shutdown_announced", "retired", "unlisted", "not_vendor", "not_confirmed_stopped"))
CATALOG_OFFERED_AVAILABILITY_STATES = frozenset(("current", "offered_older", "shutdown_announced"))
_REQUIRED_TOP = ("id", "provider")                            # a record must at least identify itself + its vendor
_TRACKED_FIELDS = ("price", "price_intervals", "vision", "capabilities", "context_window", "output_ceiling", "default_output_tokens")
CATALOG_DEFAULT_FACT_OWNERS = {
    "id": "server", "provider": "server", "aliases": "server", "retired_alias_of": "server",
    "metered_id": "server", "lane_spellings": "server", "provider_base": "server",
    "reasoning": "server", "billing_exempt_reason": "server", "as_of": "server",
    "vision": "litellm", "capabilities": "litellm", "context_window": "litellm",
    "output_ceiling": "litellm", "default_output_tokens": "seed", "price": "price_author", "price_error": "price_author",
    "price_intervals": "price_author", "successor": "seed", "availability": "seed", "capabilities.dispatch_id": "seed",
}
_CATALOG_MODEL_BEHAVIOR_FIELDS = ("output_ceiling", "default_output_tokens", "context_window", "reasoning", "vision", "capabilities")
_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
BILLING_EXEMPT_REASON_FIELD = "billing_exempt_reason"
CATALOG_UNIT_PRICES_FIELD = "unit_prices"
CATALOG_OVERLAY_FILENAME = "catalog_synced.json"
CATALOG_LOCAL_DATABASE_FILENAME = "catalog_local.sqlite"
CATALOG_SKIPPED_RECORDS_SECTION = "_unrenderable_catalog_records"
GEMINI_FLASH_FLOATING_ALIAS = "g-flash"
GEMINI_FLASH_CATALOG_PROVIDER = "gemini"
GEMINI_FLASH_BASE_SHAPE = re.compile(r"gemini-(?P<version>.*)-flash")
GEMINI_FLASH_NUMERIC_VERSION = re.compile(r"[0-9]+(?:\.[0-9]+)*")
GEMINI_FLASH_VERSION_SEPARATOR = "."
GEMINI_FLASH_VERSION_ZERO = 0


class LatestGeminiFlashResolutionError(ValueError):
    """The complete catalog cannot identify one latest Gemini Flash base."""


class CatalogOverlaySyncCount(int):
    """Integer-compatible accepted count carrying the number of skipped records."""

    def __new__(cls, accepted, skipped):
        result = super().__new__(cls, accepted)
        result.skipped = skipped
        if skipped:
            print(f"  curated overlay: {skipped} record(s) skipped", file=sys.stderr)
        return result


def isolate_unrenderable_catalog_records(document, skipped, author_ids_key, local_authors):
    """Preserve unrenderable records outside the rendered model set and report each one."""
    records = document["models"]
    for identifier, record in list(records.items()):
        try:
            _prepare_catalog_bundle({"models": {identifier: record}})
        except (ValueError, TypeError, OverflowError, sqlite3.Error) as error:
            quarantine = document.setdefault(CATALOG_SKIPPED_RECORDS_SECTION, {})
            if not isinstance(quarantine, dict):
                raise ValueError("catalog unrenderable records section must be an object") from error
            quarantine[identifier] = records.pop(identifier)
            skipped.append(identifier)
            print(f"  curated overlay skipped: {catalog_authoring_path()}: "
                  f"model {identifier!r}: {error}", file=sys.stderr)
    if author_ids_key in document:
        document[author_ids_key] = sorted(local_authors - set(skipped))


def latest_gemini_flash_base_id(models):
    """Return the numeric maximum of exact Gemini Flash base ids in a snapshot.

    ``provider_base`` selects one provider fallback, rather than family membership.
    Exact id grammar excludes lite, preview, and lane effort suffixes.
    """
    version_ids = {}
    for record_id, record in models.items():
        if (record.get("provider") != GEMINI_FLASH_CATALOG_PROVIDER or
                (record.get("capabilities") or {}).get("mode", "chat") != "chat"):
            continue
        family_match = GEMINI_FLASH_BASE_SHAPE.fullmatch(record_id)
        if family_match is None:
            continue
        version_text = family_match.group("version")
        if GEMINI_FLASH_NUMERIC_VERSION.fullmatch(version_text) is None:
            raise LatestGeminiFlashResolutionError(
                f"GAP gemini_flash_version_unparseable: {record_id!r}")
        version_components = [int(part) for part in version_text.split(GEMINI_FLASH_VERSION_SEPARATOR)]
        while version_components and version_components[-1] == GEMINI_FLASH_VERSION_ZERO:
            version_components.pop()
        version_key = tuple(version_components)
        if version_key in version_ids:
            raise LatestGeminiFlashResolutionError(
                f"GAP gemini_flash_version_tie: {version_ids[version_key]!r}, {record_id!r}")
        version_ids[version_key] = record_id
    if not version_ids:
        raise LatestGeminiFlashResolutionError("GAP gemini_flash_base_absent: no Gemini Flash base model")
    return version_ids[max(version_ids)]


_catalog_home_provider = None


def set_catalog_home_provider(provider):
    """Inject the resolver for the spendguard HOME directory — a zero-arg callable returning the home path.

    model_catalog is a dependency-free leaf by design (see module docstring): it authors per-model data with NO
    import of config/pricing. The two helpers that need the configurable HOME dir (catalog_authoring_path,
    _litellm_breadth_cache) therefore receive it through this provider, wired once by a same-context consumer
    (pricing sets `lambda: config.HOME` at import) instead of model_catalog importing config — which would pull
    this leaf back into the configuration import cycle. Idempotent; last writer wins."""
    global _catalog_home_provider
    _catalog_home_provider = provider


def _resolve_catalog_home():
    """The spendguard HOME directory via the injected provider. Fail LOUD if unset — a missing wiring is a bug to
    surface, never a silently-wrong path (spendguard fail-loud doctrine). Import spendguard (which loads pricing,
    the wirer) before resolving catalog paths."""
    if _catalog_home_provider is None:
        raise RuntimeError(
            "model_catalog catalog-home provider is not set; import spendguard (or "
            "spendguard.store.reference_data.pricing) so the home provider is wired before resolving catalog paths.")
    return _catalog_home_provider()


def catalog_authoring_path():
    """The configurable local catalog layer; the packaged floor is read-only."""
    return os.path.join(str(_resolve_catalog_home()), CATALOG_OVERLAY_FILENAME)


def tracked_catalog_payload(record):
    """Return a stable snapshot of the five fields that own row freshness."""
    record = record or {}
    return {field: copy.deepcopy(record[field]) for field in _TRACKED_FIELDS if field in record}


def merge_curated_sourced_facts(existing, incoming, model_id, field_path="", *, upstream="server"):
    """Merge independently owned facts, retaining provenance and reporting refusals."""
    mode_override = _merge_curated_capability_mode_override(existing, incoming, model_id, field_path, upstream)
    if mode_override is not None:
        return mode_override
    if isinstance(existing, dict) and isinstance(incoming, dict) and not existing.get("source"):
        merged = copy.deepcopy(existing)
        for field, value in incoming.items():
            if field == "as_of" and not field_path:
                continue
            if field == "capabilities" and not field_path and isinstance(value, dict) and upstream != "seed":
                if "dispatch_id" in value:
                    print(f"catalog fact refused: {model_id}: capabilities.dispatch_id: owner=seed, incoming={upstream}",
                          file=sys.stderr)
                    value = {key: fact for key, fact in value.items() if key != "dispatch_id"}
                    if not value:
                        continue
            child_path = f"{field_path}.{field}" if field_path else field
            if field in merged:
                merged[field] = merge_curated_sourced_facts(merged[field], value, model_id, child_path,
                                                            upstream=upstream)
            else:
                owner = CATALOG_DEFAULT_FACT_OWNERS.get(child_path, CATALOG_DEFAULT_FACT_OWNERS[child_path.split(".")[0]])
                if owner == upstream:
                    merged[field] = copy.deepcopy(value)
                else:
                    print(f"catalog fact refused: {model_id}: {child_path}: owner={owner}, incoming={upstream}",
                          file=sys.stderr)
        if not field_path:
            lower_price = _catalog_record_price_fact(existing)
            upper_price = _catalog_record_price_fact(incoming)
            if lower_price and upper_price and (_catalog_fact_authority(lower_price)
                    != _catalog_fact_authority(upper_price)) and (
                    catalog_fact_is_provisional(lower_price) or catalog_fact_is_provisional(upper_price)):
                winner = existing if _CATALOG_AUTHORITY_ORDER.index(_catalog_fact_authority(lower_price)) > (
                    _CATALOG_AUTHORITY_ORDER.index(_catalog_fact_authority(upper_price))) else incoming
                for price_field in CATALOG_PRICE_FACT_FIELDS:
                    merged.pop(price_field, None)
                    if price_field in winner:
                        merged[price_field] = copy.deepcopy(winner[price_field])
        return merged
    if (isinstance(existing, dict) and isinstance(incoming, dict)
            and catalog_fact_is_provisional(existing) and incoming.get(CATALOG_FACT_SOURCE_FIELD)
            and not catalog_fact_is_provisional(incoming)):
        return copy.deepcopy(incoming)
    source = existing.get("source") if isinstance(existing, dict) else None
    owner = source or CATALOG_DEFAULT_FACT_OWNERS.get(field_path, CATALOG_DEFAULT_FACT_OWNERS[field_path.split(".")[0]])
    writer = upstream
    if existing != incoming and owner != writer:
        print(f"catalog fact refused: {model_id}: {field_path}: owner={owner}, incoming={writer}", file=sys.stderr)
        return copy.deepcopy(existing)
    if isinstance(existing, dict) and isinstance(incoming, dict):
        return {**copy.deepcopy(existing), **copy.deepcopy(incoming)}
    if isinstance(existing, dict) and "value" in existing:
        return {**copy.deepcopy(existing), "value": copy.deepcopy(incoming)}
    return copy.deepcopy(incoming)


def _merge_curated_capability_mode_override(existing, incoming, model_id, field_path, upstream):
    """Replace an entire capability mode fact when its authority changes."""
    if (field_path != "capabilities" or not isinstance(existing, dict) or not isinstance(incoming, dict)
            or not existing.get("mode_source") or not incoming.get("mode_source")):
        return None
    lower_mode = {"source": existing["mode_source"], CATALOG_FACT_AUTHORITY_FIELD:
                  existing.get(CATALOG_FACT_AUTHORITY_FIELD)}
    upper_mode = {"source": incoming["mode_source"], CATALOG_FACT_AUTHORITY_FIELD:
                  incoming.get(CATALOG_FACT_AUTHORITY_FIELD)}
    if (_catalog_fact_authority(lower_mode) == _catalog_fact_authority(upper_mode)
            or not (catalog_fact_is_provisional(lower_mode) or catalog_fact_is_provisional(upper_mode))):
        return None
    remainder = merge_curated_sourced_facts(
        {key: value for key, value in existing.items() if key not in CATALOG_MODE_FACT_FIELDS},
        {key: value for key, value in incoming.items() if key not in CATALOG_MODE_FACT_FIELDS},
        model_id, field_path, upstream=upstream)
    winner = existing if _CATALOG_AUTHORITY_ORDER.index(_catalog_fact_authority(lower_mode)) > (
        _CATALOG_AUTHORITY_ORDER.index(_catalog_fact_authority(upper_mode))) else incoming
    return {**remainder, **{key: copy.deepcopy(value) for key, value in winner.items()
                           if key in CATALOG_MODE_FACT_FIELDS}}


def merge_upstream_catalog_updates(models, updates, today, upstream):
    """Apply sourced updates and count records whose tracked payload changed."""
    changed = 0
    for model_id, update in updates.items():
        if model_id in models:
            record = models[model_id]
            before = copy.deepcopy(record)
            merge_row_updates(record, update, today=today, upstream=upstream)
            changed += before != record
    return changed


def merge_row_updates(record, updates, today=None, *, upstream=None):
    """Merge updates, preserving other sourced capability facts and tracking freshness."""
    before = copy.deepcopy(record) if upstream else tracked_catalog_payload(record)
    updates = copy.deepcopy(updates)
    if upstream:
        merged = merge_curated_sourced_facts(record, updates, record.get("id"), upstream=upstream)
        record.clear()
        record.update(merged)
    else:
        record.update(updates)
    if (record if upstream else tracked_catalog_payload(record)) != before:
        stamp = today or datetime.datetime.now(datetime.timezone.utc).date()
        if isinstance(stamp, datetime.datetime):
            stamp = stamp.astimezone(datetime.timezone.utc).date()
        stamp = stamp.isoformat() if isinstance(stamp, datetime.date) else str(stamp)
        if not _ISO_DATE.fullmatch(stamp):
            raise ValueError("today must be a YYYY-MM-DD date")
        record["as_of"] = stamp
    return record


def _overlay_path():
    """The SERVER-SYNCED / local-override curated catalog overlay — a {"models": {id: record}} file in SPENDGUARD_HOME,
    the SAME logical shape as the shipped floor. Written through the catalog authoring API from the server's curated
    catalog (the data-plane T2 layer); a user may also drop it by hand to OVERRIDE the shipped floor locally. Distinct
    filename from catalog.py's live served-list cache (HOME/served_model_ids.json), a different store. Configuration
    errors propagate; config is imported lazily, as elsewhere in this leaf, to avoid a load-time cycle."""
    return catalog_authoring_path()


def _local_database_path():
    """The SQLite local catalog layer; local rows win over shipped rows by model id."""
    return os.path.join(str(_resolve_catalog_home()), CATALOG_LOCAL_DATABASE_FILENAME)


def _read_bytes(path):
    """Return file bytes, treating only an absent layer as missing."""
    if not path:
        return None
    try:
        with open(path, "rb") as f:
            return f.read()
    except FileNotFoundError:
        return None


def _parse_models(raw):
    """Return the complete authored model map, refusing a corrupt present layer."""
    document = _catalog_document_or_empty(raw)
    records = document.get("models", {})
    if not isinstance(records, dict):
        raise CatalogLayerCorruptionError("GAP catalog_layer_corrupt: models must be an object")
    return records


def _catalog_document_from_sqlite_bytes(raw):
    connection = sqlite3.connect(_CATALOG_MEMORY_DATABASE)
    try:
        connection.deserialize(raw)
        available = {row[1] for row in connection.execute("PRAGMA table_info(models)")}
        columns = tuple(field for field in _CATALOG_STORAGE_FIELDS if field in available)
        select_columns = ", ".join((*columns, "present_fields"))
        models = {}
        for row in connection.execute(f"SELECT {select_columns} FROM models ORDER BY id"):
            values = dict(zip((*columns, "present_fields"), row))
            present = set(json.loads(values.pop("present_fields")))
            record = {}
            for field in columns:
                if field not in present:
                    continue
                value = values[field]
                if field in _CATALOG_JSON_FIELDS and value is not None:
                    value = json.loads(value)
                elif field in _CATALOG_BOOLEAN_FIELDS and value is not None:
                    value = bool(value)
                record[field] = value
            record_id = record["id"]
            aliases = [item[0] for item in connection.execute(
                "SELECT alias FROM model_aliases WHERE model_id = ? ORDER BY ordinal", (record_id,))]
            if "aliases" in present:
                record["aliases"] = aliases
            lane_spellings = {}
            for lane, spelling in connection.execute(
                    "SELECT lane, spelling FROM model_lane_spellings WHERE model_id = ? ORDER BY lane, ordinal",
                    (record_id,)):
                lane_spellings.setdefault(lane, []).append(spelling)
            if "lane_spellings" in present:
                record["lane_spellings"] = lane_spellings
            models[record_id] = record
        document = {"models": models}
        for section, entry_key, value in connection.execute(
                "SELECT section, entry_key, value FROM catalog_sections ORDER BY section, entry_key"):
            document.setdefault(section, {})[entry_key] = json.loads(value)
        if connection.execute("SELECT name FROM sqlite_master WHERE name = ?", ("catalog_section_shapes",)).fetchone():
            for section, is_object in connection.execute("SELECT section, is_object FROM catalog_section_shapes"):
                if is_object:
                    document.setdefault(section, {})
                else:
                    document[section] = document[section]["value"]
        return document
    finally:
        connection.close()


_CATALOG_STORAGE_FIELDS = (
    "id", "provider", "retired_alias_of", "metered_id", "price", "price_error",
    "output_ceiling", "default_output_tokens", "context_window", "as_of", "provider_base", "reasoning", "vision",
    "capabilities", "billing_exempt_reason",
    "price_intervals", "successor", "availability",
)
_CATALOG_JSON_FIELDS = frozenset(("price", "output_ceiling", "default_output_tokens", "context_window", "reasoning", "capabilities", "price_intervals", "successor", "availability"))
_CATALOG_BOOLEAN_FIELDS = frozenset(("provider_base", "vision"))


CATALOG_FACT_SOURCE_FIELD = "source"
CATALOG_FACT_VERIFIED_FIELD = "verified"
CATALOG_FACT_PROVENANCE_FIELDS = (CATALOG_FACT_SOURCE_FIELD, CATALOG_FACT_VERIFIED_FIELD)
CATALOG_DATED_PRICE_CARDS_FIELD = "price_intervals"
CATALOG_PRICE_CARD_START_FIELD, CATALOG_PRICE_CARD_END_FIELD = "valid_from", "valid_until"
CATALOG_PRICE_FIELD_PROVENANCE_FIELD = "field_provenance"
CATALOG_PRICE_NOT_OFFERED_FIELD = "not_offered_rate_classes"
CATALOG_UNDATED_LOWER_PRICE_FIELD = "_undated_lower_price"
CATALOG_PRICE_RATE_FIELDS = frozenset(
    field.removeprefix("price.") for field, (kind, _presence) in MODEL_CATALOG_COMPLETENESS_CONTRACT.items()
    if field.startswith("price.") and kind == "number")
CATALOG_OPTIONAL_RATE_CLASSES = tuple(sorted(CATALOG_PRICE_RATE_FIELDS - {"in_", "out"}))
CATALOG_PROVISIONAL_UNVERIFIED_BATCH_FIELDS = tuple(
    field for field in CATALOG_OPTIONAL_RATE_CLASSES if field.startswith("batch_"))
CATALOG_PRICE_FACT_FIELDS = ("price", "price_intervals", "price_error")
CATALOG_FACT_AUTHORITY_FIELD = "authority"
CATALOG_MODE_FACT_FIELDS = frozenset(("mode", "mode_source", "mode_verified", CATALOG_FACT_AUTHORITY_FIELD))
CATALOG_LOCAL_AUTHOR_IDS_KEY = "_local_price_authors"
PROVISIONAL_CATALOG_SOURCE = "LiteLLM cached snapshot; not vendor-checked"
PROVISIONAL_CATALOG_AUTHORITY = "provisional"


def catalog_fact_is_provisional(fact):
    """Classify legacy and current cached facts at the single provenance boundary."""
    if isinstance(fact, dict):
        source = fact.get(CATALOG_FACT_SOURCE_FIELD) or fact.get("mode_source")
    else:
        source = fact
    return isinstance(source, str) and source.startswith(PROVISIONAL_CATALOG_SOURCE)


def _catalog_fact_authority(fact, *, authored=False):
    if authored or (isinstance(fact, dict) and fact.get(CATALOG_FACT_AUTHORITY_FIELD) == PROVENANCE_AUTHORED):
        return PROVENANCE_AUTHORED
    sourced = fact if not isinstance(fact, dict) or fact.get(CATALOG_FACT_SOURCE_FIELD) else None
    return PROVISIONAL_CATALOG_AUTHORITY if catalog_fact_is_provisional(sourced) else PROVENANCE_SOURCED


_CATALOG_AUTHORITY_ORDER = (PROVISIONAL_CATALOG_AUTHORITY, PROVENANCE_SOURCED, PROVENANCE_AUTHORED)


def _catalog_record_price_fact(record):
    if not isinstance(record, dict):
        return None
    return (record.get("price") or (record.get(CATALOG_DATED_PRICE_CARDS_FIELD) or [None])[-1]
            or record.get("price_error"))


def _catalog_overlay_fact_rejects_incoming(existing, incoming, *, lower_authored=False, upper_authored=False):
    """Whether a sourced lower fact wins whole over a dictionary overlay fact."""
    lower_rank = _CATALOG_AUTHORITY_ORDER.index(_catalog_fact_authority(existing, authored=lower_authored))
    upper_rank = _CATALOG_AUTHORITY_ORDER.index(_catalog_fact_authority(incoming, authored=upper_authored))
    if lower_rank != upper_rank:
        return lower_rank > upper_rank
    if existing.get(CATALOG_FACT_SOURCE_FIELD):
        if not incoming.get(CATALOG_FACT_SOURCE_FIELD):
            return True
        old_date = existing.get(CATALOG_FACT_VERIFIED_FIELD)
        new_date = incoming.get(CATALOG_FACT_VERIFIED_FIELD)
        if old_date and (not new_date or new_date < old_date):
            return True
    if incoming.get(CATALOG_FACT_SOURCE_FIELD) and existing.get(CATALOG_FACT_SOURCE_FIELD):
        payload_keys = set(existing) - set(CATALOG_FACT_PROVENANCE_FIELDS)
        if payload_keys and not any(incoming.get(key) is not None for key in payload_keys):
            return True
    return False


def _merge_catalog_overlay_fact(existing, incoming, *, lower_authored=False, upper_authored=False):
    """Keep known facts; sourced facts outrank unsourced or older sourced facts.

    Null means unknown. Nested fields retain their lower-layer values when
    absent, even when the incoming sourced fact supplies other fields.
    """
    if incoming is None:
        return copy.deepcopy(existing)
    if isinstance(existing, dict) and isinstance(incoming, dict):
        if _catalog_overlay_fact_rejects_incoming(
                existing, incoming, lower_authored=lower_authored, upper_authored=upper_authored):
            return copy.deepcopy(existing)
        if (existing.get("source") and incoming.get("source")
                and _catalog_fact_authority(existing, authored=lower_authored)
                != _catalog_fact_authority(incoming, authored=upper_authored)
                and (catalog_fact_is_provisional(existing) or catalog_fact_is_provisional(incoming))):
            return copy.deepcopy(incoming)
        merged = copy.deepcopy(existing)
        for key, value in incoming.items():
            if key in {"mode", "mode_source", "mode_verified"} and "mode_source" in existing and "mode_source" in incoming:
                if _catalog_overlay_fact_rejects_incoming(
                        {"source": existing["mode_source"]}, {"source": incoming["mode_source"]},
                        lower_authored=lower_authored, upper_authored=upper_authored):
                    continue
            if key in merged:
                merged[key] = _merge_catalog_overlay_fact(
                    merged[key], value, lower_authored=lower_authored, upper_authored=upper_authored)
            elif value is not None:
                merged[key] = copy.deepcopy(value)
        return merged
    return copy.deepcopy(incoming)


def _legacy_catalog_price_as_open_card(record):
    """A record's single price as one open dated card starting at its verified (or the record's as_of) date."""
    legacy = record.get("price")
    if not legacy:
        return None
    card = dict(legacy)
    card.setdefault(CATALOG_PRICE_CARD_START_FIELD, legacy.get("verified") or record.get("as_of"))
    card.setdefault(CATALOG_PRICE_CARD_END_FIELD, None)
    return card


def _catalog_price_card_window(card):
    """A price card's (start, end) when both order as dates: a date string, or None for an open side."""
    if not isinstance(card, dict):
        return None
    window = card.get(CATALOG_PRICE_CARD_START_FIELD), card.get(CATALOG_PRICE_CARD_END_FIELD)
    return window if all(edge is None or isinstance(edge, str) for edge in window) else None


def _catalog_price_window_holds(start, end, day):
    """Whether the half-open window [start, end) holds a day; None is an open side."""
    return (start is None or start <= day) and (end is None or day < end)


def _catalog_lower_price_spans(lower_record):
    """The lower layers' date-established price as (start, end, card) spans.

    Read as price_for_date_from_record reads a record: dated cards come before a single price, a dated card
    needs a start, and a single price is one open card from its verified or as_of date. An undated single
    price is available only for an undated query, never for an explicit historical date.
    """
    dated = lower_record.get(CATALOG_DATED_PRICE_CARDS_FIELD)
    if dated:
        cards = dated if isinstance(dated, list) else ()
    elif isinstance(lower_record.get("price"), dict):
        cards = (_legacy_catalog_price_as_open_card(lower_record),)
    else:
        cards = ()
    spans = []
    for card in cards:
        window = _catalog_price_card_window(card)
        if window is None or window[0] is None:
            continue
        spans.append((*window, card))
    return spans


def _layer_catalog_price_card_fields(lower_card, upper_card):
    """Keep upper rates where set; add per-rate origins only when a rate was inherited."""
    if (_catalog_fact_authority(lower_card) != _catalog_fact_authority(upper_card)
            and (catalog_fact_is_provisional(lower_card) or catalog_fact_is_provisional(upper_card))):
        winner = (lower_card if _catalog_overlay_fact_rejects_incoming(lower_card, upper_card)
                  else upper_card)
        return copy.deepcopy(winner)
    layered = copy.deepcopy(upper_card)
    provenance = copy.deepcopy(upper_card.get(CATALOG_PRICE_FIELD_PROVENANCE_FIELD) or {})
    inherited_rate = False
    for field in CATALOG_PRICE_RATE_FIELDS:
        if field in upper_card.get(CATALOG_PRICE_NOT_OFFERED_FIELD, ()):
            continue
        lower_value = lower_card.get(field)
        upper_value = upper_card.get(field)
        if lower_value is None and upper_value is None:
            continue
        inherited = upper_value is None and lower_value is not None
        inherited_rate |= inherited
        layered[field] = _merge_catalog_overlay_fact(lower_value, upper_value)
        origin = lower_card if inherited else upper_card
        prior = origin.get(CATALOG_PRICE_FIELD_PROVENANCE_FIELD) or {}
        provenance[field] = copy.deepcopy(prior.get(field) or {
            key: origin.get(key) for key in CATALOG_FACT_PROVENANCE_FIELDS})
    if inherited_rate and provenance:
        layered[CATALOG_PRICE_FIELD_PROVENANCE_FIELD] = provenance
    if ((upper_card.get("batch_state") or {}).get("state") in (None, BATCH_STATE_NOT_STATED)
            and (lower_card.get("batch_state") or {}).get("state") == BATCH_STATE_PUBLISHED
            and all(layered.get(field) == lower_card.get(field)
                    for field in CATALOG_BATCH_RATE_FIELDS)):
        layered["batch_state"] = copy.deepcopy(lower_card.get("batch_state"))
    if "long_prompt" not in upper_card and isinstance(lower_card.get("long_prompt"), dict):
        tier = copy.deepcopy(lower_card["long_prompt"])
        estimated = False
        for rate_class, shipped_long_rate in tier.get("rates", {}).items():
            shipped_base = lower_card.get(rate_class)
            saved_base = layered.get(rate_class)
            if saved_base is None or shipped_base is None or saved_base == shipped_base:
                continue
            if shipped_base:
                tier["rates"][rate_class] = shipped_long_rate / shipped_base * saved_base
            else:
                tier["rates"][rate_class] = saved_base
            estimated = True
        if estimated:
            tier["source"] = ("estimated from shipped long/base rate ratio: "
                              f"{tier.get('source')}; saved base: {upper_card.get('source')}")
            tier["verified"] = upper_card.get("verified") or tier.get("verified")
        layered["long_prompt"] = tier
    return layered


def _layer_dated_catalog_price_cards(lower_record, overlay_cards):
    """Layer an overlay's dated price cards over the lower layers' price for the same dates, by field.

    Dated cards replace the lower price for their dates, so a field one of them leaves absent or null would
    hide the lower layers' value. Each overlay card is cut at every date where the lower price starts or ends
    inside it, and each field of a piece is merged, by the rule every other catalog fact uses, with the same
    field of the one lower card in force over that piece. The fields an overlay card sets, its provenance and
    its outer dates stay its own. A piece with no lower card in force, or more than one, stays as written, and
    so does a card whose dates do not order.
    """
    spans = _catalog_lower_price_spans(lower_record)
    layered = []
    for card in overlay_cards:
        start, end = _catalog_price_card_window(card) or (None, None)
        if start is None or not spans:
            layered.append(copy.deepcopy(card))
            continue
        cuts = sorted({edge for span in spans for edge in span[:2]
                       if edge is not None and edge != start and _catalog_price_window_holds(start, end, edge)})
        edges = [start, *cuts, end]
        for piece_start, piece_end in zip(edges, edges[1:]):
            in_force = [lower_card for span_start, span_end, lower_card in spans
                        if _catalog_price_window_holds(span_start, span_end, piece_start)]
            piece = copy.deepcopy(card)
            if len(in_force) == 1:
                piece = _layer_catalog_price_card_fields(in_force[0], card)
            piece[CATALOG_PRICE_CARD_START_FIELD] = piece_start
            if piece_end != end:
                piece[CATALOG_PRICE_CARD_END_FIELD] = piece_end
            layered.append(piece)
    return layered


def _layer_single_catalog_price_over_dated_cards(lower_record, upper_record):
    """Preserve dated catalogue cards before the single price starts, then layer that price over later cards."""
    single_price = upper_record["price"]
    start = single_price.get("verified") or upper_record.get("as_of")
    if start is None:
        return None
    earlier = []
    for lower_card in lower_record[CATALOG_DATED_PRICE_CARDS_FIELD]:
        card = copy.deepcopy(lower_card)
        card_start, card_end = _catalog_price_card_window(card) or (None, None)
        if card_start is None or card_start >= start:
            continue
        if card_end is None or card_end > start:
            card[CATALOG_PRICE_CARD_END_FIELD] = start
        earlier.append(card)
    upper_card = {**single_price, CATALOG_PRICE_CARD_START_FIELD: start,
                  CATALOG_PRICE_CARD_END_FIELD: None}
    return [*earlier, *_layer_dated_catalog_price_cards(lower_record, [upper_card])]


def _layer_catalog_overlay_record(lower, record, *, lower_authored=False, upper_authored=False):
    """One overlay record over the layers below it: facts by field, dated price cards by field and by date.

    A list replaces the lower list whole in the fact merge, so the overlay's dated price cards are layered
    over the lower price first; the fact merge then decides, as for any record, what the overlay contributes.
    """
    raw_record = record
    dated_cards = record.get(CATALOG_DATED_PRICE_CARDS_FIELD) if isinstance(record, dict) else None
    if dated_cards and isinstance(dated_cards, list) and isinstance(lower, dict):
        record = {**record, CATALOG_DATED_PRICE_CARDS_FIELD: _layer_dated_catalog_price_cards(lower, dated_cards)}
    elif (isinstance(record, dict) and isinstance(record.get("price"), dict)
          and isinstance(lower, dict) and isinstance(lower.get(CATALOG_DATED_PRICE_CARDS_FIELD), list)):
        layered_cards = _layer_single_catalog_price_over_dated_cards(lower, record)
        if layered_cards is not None:
            record = {**record, CATALOG_DATED_PRICE_CARDS_FIELD: layered_cards}
    merged = _merge_catalog_overlay_fact(lower, record)
    lower_price_fact = _catalog_record_price_fact(lower)
    upper_price_fact = _catalog_record_price_fact(raw_record)
    if lower_price_fact and upper_price_fact:
        lower_rank = _CATALOG_AUTHORITY_ORDER.index(_catalog_fact_authority(
            lower_price_fact, authored=lower_authored))
        upper_rank = _CATALOG_AUTHORITY_ORDER.index(_catalog_fact_authority(
            upper_price_fact, authored=upper_authored))
        if lower_rank != upper_rank and (catalog_fact_is_provisional(lower_price_fact)
                                         or catalog_fact_is_provisional(upper_price_fact)):
            winner = lower if lower_rank > upper_rank else raw_record
            for field in CATALOG_PRICE_FACT_FIELDS:
                merged.pop(field, None)
            for field in CATALOG_PRICE_FACT_FIELDS:
                if field in winner:
                    merged[field] = copy.deepcopy(winner[field])
    if merged.get("retired_alias_of"):
        merged["price"] = None
        merged.pop("price_intervals", None)
        merged.pop("provider_base", None)
    merged_price = merged.get("price") if isinstance(merged, dict) else None
    if isinstance(merged_price, dict):
        for rate_class in merged_price.get(CATALOG_PRICE_NOT_OFFERED_FIELD, ()):
            merged_price.pop(rate_class, None)
    lower_price = lower.get("price") if isinstance(lower, dict) else None
    upper_price = record.get("price") if isinstance(record, dict) else None
    if isinstance(merged_price, dict) and isinstance(lower_price, dict) and isinstance(upper_price, dict):
        merged_price = merged["price"]
        accepted_upper = ({} if _catalog_overlay_fact_rejects_incoming(
            lower_price, upper_price, lower_authored=lower_authored, upper_authored=upper_authored)
                          else upper_price)
        layered_card = (_layer_catalog_price_card_fields(lower_price, accepted_upper)
                        if accepted_upper else None)
        provenance = layered_card.get(CATALOG_PRICE_FIELD_PROVENANCE_FIELD) if layered_card else None
        if provenance:
            merged_price[CATALOG_PRICE_FIELD_PROVENANCE_FIELD] = provenance
        if layered_card and "long_prompt" in layered_card:
            merged_price["long_prompt"] = layered_card["long_prompt"]
    if dated_cards and isinstance(lower, dict) and not lower.get(CATALOG_DATED_PRICE_CARDS_FIELD):
        undated = _legacy_catalog_price_as_open_card(lower)
        if undated is not None and undated[CATALOG_PRICE_CARD_START_FIELD] is None:
            merged[CATALOG_UNDATED_LOWER_PRICE_FIELD] = copy.deepcopy(lower["price"])
    return merged


@functools.lru_cache(maxsize=_CATALOG_FLOOR_CACHE_GENERATIONS)
def _merged_records(floor_b, legacy_overlay_b, local_b):
    """Merge catalog fields from the shipped floor and synced/override layers.

    Keyed by the raw BYTES, so the parse+merge is memoised per exact CONTENT
    — a restore / rsync / iCloud sync / touch that installs DIFFERENT content (even same-size, even with a reset
    mtime) still re-parses, because the bytes (the cache key) differ. There is no mtime/size reliance to go stale.
    ≤8 blobs held; the hot accessor path re-parses only on a genuine content change."""
    floor = _parse_models(floor_b)
    merged = copy.deepcopy(floor)
    local_authors = set(_catalog_document_or_empty(local_b).get(CATALOG_LOCAL_AUTHOR_IDS_KEY, ()))
    for overlay, is_local in ((_parse_models(legacy_overlay_b), False), (_parse_models(local_b), True)):
        for identifier, record in overlay.items():
            merged[identifier] = _layer_catalog_overlay_record(
                merged.get(identifier, {}), record, upper_authored=is_local and identifier in local_authors)
    for identifier, record in merged.items():
        record = dict(record)
        for field in ("successor", "availability"):
            record.pop(field, None)
            if field in floor.get(identifier, {}):
                record[field] = floor[identifier][field]
        capabilities = record.get("capabilities")
        seed_capabilities = floor.get(identifier, {}).get("capabilities")
        if isinstance(capabilities, dict) or isinstance(seed_capabilities, dict) and "dispatch_id" in seed_capabilities:
            capabilities = dict(capabilities) if isinstance(capabilities, dict) else {}
            capabilities.pop("dispatch_id", None)
            if isinstance(seed_capabilities, dict) and "dispatch_id" in seed_capabilities:
                capabilities["dispatch_id"] = seed_capabilities["dispatch_id"]
            record["capabilities"] = capabilities
        merged[identifier] = record
    return merged


def _floor_bytes_from_packaged_seed():
    """Serialized SQLite bytes for the BASE catalog, built in memory from the packaged, reviewable catalog_seed.sql.

    The physical catalog.sqlite is an OPTIONAL build artifact (emitted by the wheel's build_py and by dev/test
    builds); an editable or CI install, or any import entry point outside the test harness (e.g. `spendguard pricing`),
    can run before it exists. The seed itself ALWAYS ships with the package, so the base is derived from it here — in
    memory, never writing on import, so a read-only install is safe. Memoised per seed file generation.
    Returns None only when the seed is absent. Unreadable or corrupt
    layers fail closed rather than exposing an incomplete catalog."""
    seed_path = _catalog_bundle_paths(_CATALOG_LAYER_SEED)[1]
    return _floor_bytes_from_seed_signature(seed_path, _catalog_file_signature(seed_path))


@functools.lru_cache(maxsize=_CATALOG_FLOOR_CACHE_GENERATIONS)
def _floor_bytes_from_seed_signature(seed_path, seed_signature):
    seed = _read_bytes(seed_path) if seed_signature is not None else None
    if seed is None:
        return None
    connection = sqlite3.connect(_CATALOG_MEMORY_DATABASE)
    try:
        connection.executescript(seed.decode("utf-8"))
        return connection.serialize()
    finally:
        connection.close()


def _catalog_file_signature(path):
    try:
        fact = path.stat()
    except FileNotFoundError:
        return None
    return fact.st_ino, fact.st_size, fact.st_mtime_ns, fact.st_ctime_ns


@functools.lru_cache(maxsize=_CATALOG_FLOOR_CACHE_GENERATIONS)
def _verified_catalog_floor_bytes(seed_path, seed_signature, database_path, database_signature):
    """Read a compiled floor only when its recorded content digest matches this seed generation."""
    compiled = _read_bytes(database_path) if database_signature is not None else None
    if seed_signature is None:
        return compiled
    if compiled is not None:
        try:
            connection = sqlite3.connect(_CATALOG_MEMORY_DATABASE)
            try:
                connection.deserialize(compiled)
                row = connection.execute(
                    f"SELECT value FROM {_CATALOG_BUILD_PROVENANCE_TABLE} WHERE key = ?",
                    (_CATALOG_BUILD_SEED_DIGEST_KEY,)).fetchone()
            finally:
                connection.close()
            if row and row[0] == hashlib.sha256(_read_bytes(seed_path)).hexdigest():
                return compiled
        except sqlite3.DatabaseError:
            pass
    return _floor_bytes_from_seed_signature(seed_path, seed_signature)


def _floor_bytes():
    """The shipped BASE catalog bytes (T1 floor): the physical catalog.sqlite when present, else built from the
    packaged seed. All accessors use this one choke point; tests can override a
    logical document with catalog_source_override, without exposing a JSON path."""
    override = _CATALOG_SOURCE_OVERRIDE.get()
    if override is not None:
        return json.dumps(override).encode(_CATALOG_ENCODING)
    _, seed_path, floor_path = _catalog_bundle_paths(_CATALOG_LAYER_SEED)
    return _verified_catalog_floor_bytes(seed_path, _catalog_file_signature(seed_path),
                                         floor_path, _catalog_file_signature(floor_path))


def _load_records():
    """The {id: record} map, LAYERED per the data plane: the shipped curated floor (T1) OVERLAID by the server-synced
    / local-override catalog (SPENDGUARD_HOME/catalog_synced.json, T2) where present — synced records override/add by
    model id. CONTENT-keyed cache (see _merged_records) so a change is NEVER missed. Returns {} when NEITHER layer is
    present — an absent catalog has no curated records. Corrupt or unreadable
    present layers raise rather than silently exposing stale floor facts."""
    floor_b, legacy_overlay_b, local_b = _catalog_layered_bytes()
    if floor_b is None and legacy_overlay_b is None and local_b is None:
        return {}
    return _merged_records(floor_b, legacy_overlay_b, local_b)


def _bare(model_id):
    """The lookup key: strip a leading 'provider:' namespace. Reasoning suffixes / date snapshots are the caller's to
    normalize (pricing.normalize owns that) — this only removes the vendor prefix so 'deepseek:deepseek-v4-flash' and
    'deepseek-v4-flash' both find the record. No dependency on pricing (circular-import safe)."""
    if not isinstance(model_id, str):
        return ""
    return model_id.split(":", 1)[1] if ":" in model_id else model_id


def dispatch_model_id(record, canonical_id):
    """Preserve the requested retired record's dispatch identity, independent of its successor."""
    dispatch_id = (record.get("capabilities") or {}).get("dispatch_id")
    if dispatch_id:
        return dispatch_id
    if record.get("successor"):
        return record["id"]
    return canonical_id


def model_record(model_id, *, resolve_retired=False, on_synonym_gap=None, route=None):
    """The full catalog record for a model, or None if it has no curated record. Tries the id as given, then with the
    'provider:' prefix stripped, then each lane use-name (so 'gemini-3.8-flash-low' finds gemini-3.8-flash). Read-only.

    Callers that already hold a normalized base id (pricing does, before it looks up) get an exact hit; a caller
    passing a lane/suffixed/qualified id is resolved here. A floating alias raises
    LatestGeminiFlashResolutionError when its candidate set cannot resolve uniquely.

    With resolve_retired=True the record's retirement chain (retired_alias_of) is followed to the live canonical
    record; broken or cyclic chains are named gaps (see catalog_record_from_snapshot), never guessed canonicals.
    This is the public gateway path for retirement-aware resolution — callers never reach _load_records directly.
    `on_synonym_gap` is the optional one-message warning sink for a tolerated self-priced retirement gap (see
    catalog_record_from_snapshot): a non-leaf caller passes config.warn_once so this leaf stays config-free."""
    return catalog_record_from_snapshot(
        model_id, _load_records(), resolve_retired=resolve_retired, on_synonym_gap=on_synonym_gap, route=route)


def catalog_record_from_snapshot(model_id, models, *, resolve_retired=False, on_synonym_gap=None, route=None):
    """Resolve an authored spelling against one captured catalog snapshot.

    `on_synonym_gap`, when given, is called with a single human-readable message the one time a retirement chain
    ends in an unknown target that the retired record itself prices (the self-priced gap below). model_catalog is
    a config-free leaf (see module docstring), so it does not reach spendguard's warning registry itself — the
    non-leaf caller passes config.warn_once as this sink. None (the default) means the gap is tolerated silently."""
    if resolve_retired:
        record = catalog_record_from_snapshot(model_id, models, route=route)
        visited = set()
        while record and record.get("retired_alias_of"):
            identifier = record["id"]
            if identifier in visited:
                raise ValueError(f"model synonym gap: cyclic retirement for {model_id!r}")
            visited.add(identifier)
            target = record["retired_alias_of"]
            target_record = catalog_record_from_snapshot(target, models, route=route)
            if target_record is None:
                authored_price = price_for_date_from_record(record)
                if authored_price and authored_price.get("in_") is not None:
                    if on_synonym_gap is not None:
                        on_synonym_gap(
                            f"model synonym gap: unknown retirement target {target!r} for {model_id!r}; "
                            f"preserving self-priced catalog identity {identifier!r}")
                    return record
                raise ValueError(f"model synonym gap: unknown retirement target {target!r} for {model_id!r}")
            record = target_record
        return record
    if not model_id:
        return None
    if route and (routed := models.get(f"plan:{route}/{_bare(model_id)}")):
        return routed
    if route:
        base = catalog_record_from_snapshot(model_id, models)
        if base and (routed := models.get(f"plan:{route}/{base['id']}")):
            return routed
    if _bare(model_id) == GEMINI_FLASH_FLOATING_ALIAS:
        return models[latest_gemini_flash_base_id(models)]
    for key in (model_id, _bare(model_id)):
        if key in models:
            return models[key]
    # a lane use-name (…-low/-high) → its base, via the authored lane_spellings (no blind suffix regex)
    bare = _bare(model_id)
    for rid, rec in models.items():
        if (rec.get("availability") or {}).get("route", "api") != "api":
            continue
        if bare in (rec.get("aliases") or []):
            return rec
        for spellings in (rec.get("lane_spellings") or {}).values():
            if bare in spellings:
                return rec
    return None


def billing_exempt(model_id):
    """Whether the catalog explicitly declares this model non-billable (never infer from its name)."""
    return bool((model_record(model_id) or {}).get(BILLING_EXEMPT_REASON_FIELD))


def unit_price_table():
    """Catalog-authored non-token rates, overlaid using the same catalog layers as model records."""
    return catalog_pricing_metadata(CATALOG_UNIT_PRICES_FIELD)


def catalog_pricing_metadata(section):
    """Read authored pricing metadata through the catalog's floor and overlay layers."""
    floor_b, overlay_b, local_b = _catalog_layered_bytes()
    floor = _catalog_document_or_empty(floor_b)
    overlay = _catalog_document_or_empty(overlay_b)
    local = _catalog_document_or_empty(local_b)
    return {**floor.get(section, {}), **overlay.get(section, {}), **local.get(section, {})}


def _catalog_document_or_empty(raw):
    if raw is None:
        return {}
    try:
        if raw.lstrip().startswith(b"{"):
            return catalog_document_from_bytes(raw, _overlay_path())
        return _catalog_document_from_sqlite_bytes(raw)
    except CatalogLayerCorruptionError:
        raise
    except (sqlite3.Error, ValueError, TypeError, KeyError, UnicodeError) as exc:
        raise CatalogLayerCorruptionError(f"GAP catalog_layer_corrupt: {exc}") from exc


def cache_modifier_table():
    """Provider-published cache multipliers authored only in the catalog."""
    return catalog_pricing_metadata("cache_modifiers")


def catalog_model_stopped(record, *, today=None):
    """Evaluate recorded vendor availability against a controllable calendar date, without I/O."""
    fact = record.get("availability") or {}
    if fact.get("state") in ("retired", "unlisted", "not_vendor"):
        return True
    shutdown = fact.get("shutdown") if fact else (record.get("capabilities") or {}).get("shutdown_date")
    today = today or datetime.datetime.now(datetime.timezone.utc).date()
    return bool(shutdown and datetime.date.fromisoformat(shutdown) <= today)


def validate_catalog_answers(models=None, *, known_names=()):
    """Require one explicit replacement answer for every catalog and externally recorded spelling."""
    models = _load_records() if models is None else models
    problems = []
    for identifier in sorted(set(models) | set(known_names)):
        record = models.get(identifier) or {}
        fact = record.get("availability") or {}
        state = fact.get("state")
        if not fact.get("source"):
            problems.append(f"{identifier}: availability.source is required")
        if not fact.get("checked") and not fact.get("reason"):
            problems.append(f"{identifier}: availability.checked date or reason is required")
        if fact.get("checked"):
            try:
                datetime.date.fromisoformat(fact["checked"])
            except (TypeError, ValueError):
                problems.append(f"{identifier}: availability.checked must be a calendar date")
        replacement = record.get("successor")
        if replacement is not None and (not isinstance(replacement, dict) or
                any(not replacement.get(key) for key in ("id", "basis", "decided"))):
            problems.append(f"{identifier}: successor requires id, decided and basis")
        if state not in CATALOG_AVAILABILITY_STATES:
            problems.append(f"{identifier}: add availability with current status, a sourced successor, or a no-successor reason")
        elif record.get("successor") and fact.get("reason"):
            problems.append(f"{identifier}: successor and no-successor reason are mutually exclusive")
        elif state in ("retired", "unlisted", "not_vendor", "not_confirmed_stopped") \
                and not record.get("successor") and not fact.get("reason"):
            problems.append(f"{identifier}: add successor {{id, decided, basis}} or availability.reason")
        visited = {identifier}
        target = record
        while isinstance(target.get("successor"), dict) and target["successor"].get("id"):
            route = (target.get("availability") or {}).get("route", "api")
            target_id = target["successor"]["id"]
            key = f"{route}/{target_id}" if route != "api" else target_id
            if key in visited:
                problems.append(f"{identifier}: successor loop through {key}")
                break
            visited.add(key)
            target = models.get(key) or {}
    return problems


def catalog_offered_records(records):
    """Select callable API records, excluding stopped names and historical answer-only rows."""
    return {identifier: record for identifier, record in records.items()
            if not catalog_model_stopped(record) and not record.get("retired_alias_of")
            and not (record.get("availability") or {}).get("answer_only")
            and (record.get("availability") or {}).get("route", "api") == "api"}


def all_records(*, offered_only=False):
    """The whole {id: record} map, or the callable API subset when choosing a model."""
    records = _load_records()
    return catalog_offered_records(records) if offered_only else records


def ids():
    """Every curated model id, sorted."""
    return sorted(all_records())


def _parse_catalog_vendors(raw):
    """The {provider: vendor_record} map from catalog BYTES (the 'vendors' section) — per-vendor metered-API rate-limit
    SSOT. {} for an absent layer; corrupt present layers raise. (Named
    _parse_catalog_vendors, not _parse_vendors, to stay unique vs crossllm._parse_vendors — a different job.)"""
    vendors = _catalog_document_or_empty(raw).get("vendors", {})
    if not isinstance(vendors, dict):
        raise CatalogLayerCorruptionError("GAP catalog_layer_corrupt: vendors must be an object")
    return vendors


@functools.lru_cache(maxsize=8)
def _merged_vendors(floor_b, legacy_overlay_b, local_b):
    """Layer the two catalog blobs' vendors sections (synced T2 overrides the shipped floor T1 by provider),
    content-keyed exactly like _merged_records so a changed byte-blob always re-parses."""
    return {
        **_parse_catalog_vendors(floor_b),
        **_parse_catalog_vendors(legacy_overlay_b),
        **_parse_catalog_vendors(local_b),
    }


def _load_vendors():
    """The {provider: vendor_record} map, layered (shipped floor overlaid by the synced/override catalog). {} when
    neither layer is present — a missing vendors section degrades to 'no curated vendor', never an exception."""
    floor_b, legacy_overlay_b, local_b = _catalog_layered_bytes()
    if floor_b is None and legacy_overlay_b is None and local_b is None:
        return {}
    return _merged_vendors(floor_b, legacy_overlay_b, local_b)


def vendor_record(provider):
    """The catalog's per-vendor metered-API record (rate-limit tiers, cold_floor, header_names, model_family_map), or
    None when the vendor is not curated. Read-only. The SSOT the dispatch governor reads for its PROACTIVE cold cap."""
    if not provider:
        return None
    return _load_vendors().get(str(provider))


def _family_of(provider, model_id):
    """The rate-limit FAMILY bucket `model_id` falls in for `provider` (per the vendor's model_family_map), or None.
    Most-SPECIFIC family wins (so 'opus-5.5' beats 'opus') — matched on the bare id, no suffix regex."""
    fam_map = (vendor_record(provider) or {}).get("model_family_map") or {}
    bare = _bare(model_id)
    hit = None
    for fam, id_list in fam_map.items():
        if bare in (id_list or []) and (hit is None or len(fam) > len(hit)):
            hit = fam
    return hit


def rate_limit_for(model_id, provider=None, tier=None):
    """The PROACTIVE cold-cap dict ({rpm, itpm?, otpm?, tpm?}) for (model, tier) from the catalog vendors section, or
    None when the vendor is not curated (the caller then applies its own default — the catalog asserts no floor it does
    not have). `provider` defaults to the model's curated provider; `tier` to the vendor's cold_tier. For a per-family
    vendor (anthropic) it maps model→family→the tier row, falling to the vendor cold_floor for an unmapped model; for a
    per-key vendor (openai/gemini/zai/moonshot) it returns the cold_floor. The governor uses this as the FLOOR applied
    before any response header, then learns the real ceiling from headers on top. Read-only; never raises."""
    prov = provider or provider_of(model_id)
    rec = vendor_record(prov)
    if not rec:
        return None
    tiers = rec.get("tiers")
    if tiers:
        trow = (tiers.get(tier or rec.get("cold_tier")) or {}).get("models") or {}
        fam = _family_of(prov, model_id)
        if fam and fam in trow:
            return dict(trow[fam])
    return dict(rec["cold_floor"]) if isinstance(rec.get("cold_floor"), dict) else None


def model_price(model_id):
    """The price sub-record {in_, out, cached_in, batch_in, batch_out, [batch_cached_in], source, verified} for a
    model, or None when the model is not in the catalog or has no price (a curated model may carry price_error). This
    is the CURATED rate; pricing.py layers it above the synced breadth cache and does the cost math."""
    rec = model_record(model_id)
    visited = set()
    while rec and not (rec.get("price") or rec.get("price_intervals")) and rec.get("retired_alias_of"):
        target = rec["retired_alias_of"]
        if target in visited:
            return None
        visited.add(target)
        rec = model_record(target)
    return price_for_date_from_record(rec)


def _normalize_catalog_price_query_date(on_date):
    """Normalize a price query to a UTC calendar date, treating naive timestamps as UTC."""
    target = on_date or datetime.datetime.now(datetime.timezone.utc).date()
    if isinstance(target, str):
        # Validate the whole string; do not accept arbitrary suffixes on a date.
        try:
            try:
                target = datetime.date.fromisoformat(target)
            except ValueError:
                target = datetime.datetime.fromisoformat(target)
        except ValueError as exc:
            raise ValueError("on_date must be a YYYY-MM-DD date") from exc
    if isinstance(target, datetime.datetime):
        if target.tzinfo is None:
            target = target.replace(tzinfo=datetime.timezone.utc)
        target = target.astimezone(datetime.timezone.utc).date()
    if not isinstance(target, datetime.date):
        raise ValueError("on_date must be a YYYY-MM-DD date")
    return target.isoformat()


def price_for_date_from_record(record, on_date=None):
    """Return the catalog rate interval covering ``on_date``; legacy prices are open intervals.

    Intervals are half-open ``[valid_from, valid_until)``.  A legacy ``price`` record is interpreted as
    beginning at its verified date (or the record's as_of date) so existing catalog values migrate without
    inventing a second rate source.
    """
    if not record:
        return None
    intervals = record.get("price_intervals")
    if not intervals:
        interval = _legacy_catalog_price_as_open_card(record)
        if interval is None:
            return None
        if on_date is None and interval["valid_from"] is None:
            return interval
        intervals = [interval]
    target = _normalize_catalog_price_query_date(on_date)
    matches = [interval for interval in intervals
               if interval.get("valid_from") is not None and interval["valid_from"] <= target
               and (interval.get("valid_until") is None or target < interval["valid_until"])]
    if len(matches) > 1:
        raise ValueError(f"overlapping price intervals for {record.get('id')!r} on {target}")
    if not matches:
        return None
    selected = dict(matches[0])
    origins = copy.deepcopy(selected.get(CATALOG_PRICE_FIELD_PROVENANCE_FIELD) or {})
    candidates = [*intervals, record.get("price")]
    candidates = sorted((card for card in candidates if isinstance(card, dict)),
                        key=lambda card: card.get("valid_from") or card.get("verified") or "", reverse=True)
    for field in CATALOG_OPTIONAL_RATE_CLASSES:
        if selected.get(field) is not None or field in selected.get(CATALOG_PRICE_NOT_OFFERED_FIELD, ()):
            continue
        for candidate in candidates:
            start = candidate.get("valid_from") or candidate.get("verified")
            if (candidate is matches[0] or not candidate.get("source") or not start or start > target
                    or _catalog_fact_authority(candidate) != _catalog_fact_authority(selected)
                    or candidate.get(field) is None
                    or any(candidate.get(base) != selected.get(base) for base in ("in_", "out"))):
                continue
            if any((other.get("valid_from") or other.get("verified") or "") > start
                   and (other.get("valid_from") or other.get("verified") or "") <= target
                   and other.get(field) is not None and other[field] != candidate[field]
                   for other in candidates):
                continue
            selected[field] = candidate[field]
            prior = (candidate.get(CATALOG_PRICE_FIELD_PROVENANCE_FIELD) or {}).get(field)
            origins[field] = copy.deepcopy(prior or {
                key: candidate.get(key) for key in CATALOG_FACT_PROVENANCE_FIELDS})
            break
    if origins:
        selected[CATALOG_PRICE_FIELD_PROVENANCE_FIELD] = origins
    if on_date is None:
        undated = record.get(CATALOG_UNDATED_LOWER_PRICE_FIELD)
        if isinstance(undated, dict):
            selected = _layer_catalog_price_card_fields(undated, selected)
    for rate_class in selected.get(CATALOG_PRICE_NOT_OFFERED_FIELD, ()):
        selected.pop(rate_class, None)
    return selected


def catalog_optional_rate_audit(records):
    """Group missing current rates, isolating malformed model cards by identifier."""
    cards, unreadable = {}, {}
    for identifier, record in records.items():
        try:
            cards[identifier] = price_for_date_from_record(record)
        except Exception as error:
            unreadable[identifier] = f"{type(error).__name__}: {error}"
    missing = {field: sorted(identifier for identifier, card in cards.items()
                             if card and card.get(field) is None
                             and field not in card.get(CATALOG_PRICE_NOT_OFFERED_FIELD, ()))
               for field in CATALOG_OPTIONAL_RATE_CLASSES}
    return {"missing_rates": missing, "unreadable_prices": unreadable}


def model_default_effort_fact(model_id):
    """Return a default effort only when its value and evidence basis are both authored."""
    record = model_record(model_id) or {}
    fact = (record.get("reasoning") or {}).get("default_effort")
    if not isinstance(fact, dict) or not all(isinstance(fact.get(key), str) and fact[key]
                                             for key in ("value", "basis")):
        return None
    return {"value": fact["value"], "basis": fact["basis"]}


from . import reference_data_accessors as _catalog_reference_data_accessors
_catalog_reference_data_accessors.set_model_default_effort_fact_resolver(model_default_effort_fact)
_catalog_reference_data_accessors.set_catalog_model_stopped_resolver(catalog_model_stopped)


def catalog_model_behavior(model_id):
    """Return the catalog-owned behavior/capability fields for one model.

    The returned mapping preserves each field's authored provenance shape and is
    detached from the catalog snapshot so callers cannot mutate shared state.
    ``None`` means the model is not present; an empty mapping means the model is
    present but has no authored behavior fields.
    """
    record = model_record(model_id)
    if record is None:
        return None
    return {field: copy.deepcopy(record[field])
            for field in _CATALOG_MODEL_BEHAVIOR_FIELDS if field in record}


def published_ceiling(model_id):
    """The curated published max-OUTPUT-tokens value (int) for a model, or None when unknown/not-curated. The
    RESOLVER (pricing.output_ceiling) reads this first, then live /models, then floors — this is just the datum."""
    behavior = catalog_model_behavior(model_id)
    oc = (behavior or {}).get("output_ceiling")
    v = (oc or {}).get("value")
    try:
        return int(v) if v else None
    except (TypeError, ValueError):
        return None


def default_output_tokens(model_id):
    """Provider's output-token default when the request omits a limit, if sourced in the catalog."""
    behavior = catalog_model_behavior(model_id)
    datum = (behavior or {}).get("default_output_tokens") or {}
    value = datum.get("value")
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def _validate_default_output_tokens_fact(record_id, datum, problems):
    """Validate a sourced vendor default without adding branches to the catalog walk."""
    if datum is None:
        return
    value = datum.get("value") if isinstance(datum, dict) else None
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0 or not datum.get("source") or not datum.get("verified"):
        problems.append(f"{record_id}: default_output_tokens needs a positive value, source and verified date")


def _validate_acceptance_reasoning_output_fact(record_id, reasoning, problems):
    """Keep the acceptance declaration and its evidence together."""
    if reasoning is None:
        return
    declared = reasoning.get("acceptance_output_tokens")
    if declared is not None and (not isinstance(declared, int) or isinstance(declared, bool) or declared <= 0
                                 or not reasoning.get("acceptance_output_basis")):
        problems.append(f"{record_id}: reasoning.acceptance_output_tokens needs a positive count and basis")


def context_window(model_id):
    """The curated INPUT context-window size (int tokens) for a model, or None when unknown/not-curated. This is the
    METERED API's window (provider-published, carried WITH source+verified provenance); a LANE's smaller practical
    input capacity is learned separately (resource_state size_ceiling) and must never be conflated with this. The
    datum only — a resolver may layer the synced breadth / a learned floor on top."""
    behavior = catalog_model_behavior(model_id)
    cw = (behavior or {}).get("context_window")
    v = cw.get("value") if isinstance(cw, dict) else None
    try:
        return int(v) if v else None
    except (TypeError, ValueError):
        return None


def prompt_fit_context_window(model_id, provider=None):
    """Return a prompt-fitting window and its basis, using the smallest relevant chat window when unknown."""
    known = context_window(model_id)
    if known is not None:
        return known, f"catalog context_window for {model_id}"
    records = all_records()
    own_provider = provider or (model_record(model_id) or {}).get("provider")
    scopes = ([(f"{own_provider} chat models", own_provider)] if own_provider else [])
    scopes.append(("all catalog chat models", None))
    for scope, selected_provider in scopes:
        windows = [context_window(identifier) for identifier, record in records.items()
                   if (record.get("capabilities") or {}).get("mode") == "chat"
                   and not record.get("retired_alias_of") and not catalog_model_stopped(record)
                   and (selected_provider is None or record.get("provider") == selected_provider)]
        smallest = min((window for window in windows if window is not None), default=None)
        if smallest is not None:
            return smallest, (f"estimated context_window from smallest {scope} window; "
                              "add a sourced context_window fact through model catalog authoring or sync")
    return None, "no catalog chat context_window available for an estimate"


def served_models_without_vendor_check(served):
    """Group cached served IDs with no vendor-checked record, with chat models first."""
    records = all_records()
    result = {}
    for provider, identifiers in sorted(served.items()):
        pending = []
        for identifier in identifiers:
            record = catalog_record_from_snapshot(identifier, records)
            if record is None:
                pending.append((identifier, None))
                continue
            price_fact = _catalog_record_price_fact(record)
            if catalog_fact_is_provisional(price_fact) or catalog_fact_is_provisional(record.get("price_error")):
                pending.append((identifier, (record.get("capabilities") or {}).get("mode")))
        if pending:
            result[provider] = [identifier for identifier, _mode in sorted(
                pending, key=lambda item: (item[1] != "chat", item[0]))]
    return result


def _refresh_provisional_price_from_table(row, previous, price, source, observed, not_offered, identifier):
    """Update one cached price, retaining its prior dated rate when the snapshot changes."""
    if not isinstance(price, dict) or price.get("in_") is None or price.get("out") is None:
        if not previous:
            row["price_error"] = f"{source}: token rate missing"
        return
    card = {key: value for key, value in price.items()
            if key not in CATALOG_PROVISIONAL_UNVERIFIED_BATCH_FIELDS}
    card.update(source=source, verified=observed)
    card["batch_state"] = {"state": BATCH_STATE_NOT_STATED, "source": source,
                           "verified": observed}
    current = price_for_date_from_record(previous) if previous else None
    price_is_provisional = not previous or (catalog_fact_is_provisional(current)
                                           or catalog_fact_is_provisional(previous.get("price_error")))
    if not price_is_provisional or (current and all(
            current.get(field) == card.get(field) for field in CATALOG_PRICE_RATE_FIELDS)):
        return
    if current and observed > (current.get("valid_from") or current.get("verified") or ""):
        intervals = copy.deepcopy(row.get("price_intervals") or [_legacy_catalog_price_as_open_card(row)])
        intervals[-1]["valid_until"] = observed
        intervals.append({**card, "valid_from": observed})
        row.pop("price", None)
        row["price_intervals"] = intervals
    elif row.get("price_intervals"):
        row["price_intervals"][-1] = {**card, "valid_from": row["price_intervals"][-1]["valid_from"]}
    else:
        row["price"] = card
    row.pop("price_error", None)
    not_offered[identifier] = set(CATALOG_OPTIONAL_RATE_CLASSES) - set(card)


def merge_provisional_served_catalog_records(served, table, local_author_ids):
    """Refresh cached served facts, retaining dated prices and removing superseded rows."""
    rates = table.get("models") or {}
    providers = table.get("providers") or {}
    contexts = table.get("context") or {}
    capabilities = table.get("capabilities") or {}
    observed = str(table.get("_fetched") or "").split("T", 1)[0]
    if not observed or not table.get("_source") or not isinstance(rates, dict) or not isinstance(providers, dict):
        raise ValueError("cached LiteLLM table lacks source, date, or model maps")
    source = f"{PROVISIONAL_CATALOG_SOURCE}: {table['_source']}"
    changed = []
    not_offered = {}
    floor_b, overlay_b, _local_b = _catalog_layered_bytes()
    vendor_records = _parse_models(floor_b)
    for vendor_id, vendor_row in _parse_models(overlay_b).items():
        if not (catalog_fact_is_provisional(vendor_row.get("price"))
                or catalog_fact_is_provisional(vendor_row.get("price_error"))
                or any(catalog_fact_is_provisional(card) for card in vendor_row.get("price_intervals", ()))):
            vendor_records[vendor_id] = _layer_catalog_overlay_record(vendor_records.get(vendor_id, {}), vendor_row)

    def _apply_provisional_served_records(document, snapshot):
        rows = document.setdefault("models", {})
        owners = local_author_ids(document)
        for identifier, row in list(rows.items()):
            if identifier in owners or not (catalog_fact_is_provisional(row.get("price"))
                                              or catalog_fact_is_provisional(row.get("price_error"))
                                              or any(catalog_fact_is_provisional(card)
                                                     for card in row.get("price_intervals", ()))):
                continue
            vendor = catalog_record_from_snapshot(identifier, vendor_records)
            if vendor and (vendor.get("price") or vendor.get("price_intervals") or vendor.get("price_error")):
                del rows[identifier]
                changed.append(identifier)
        for provider, identifiers in served.items():
            for identifier in identifiers:
                if identifier not in rows and catalog_record_from_snapshot(identifier, vendor_records):
                    continue
                base_identifier = canonical_priced_variant_id(identifier)
                if base_identifier != identifier and catalog_record_from_snapshot(base_identifier, snapshot):
                    continue
                previous = rows.get(identifier)
                exact = next((key for key in (identifier, f"{provider}/{identifier}", f"{provider}.{identifier}")
                              if providers.get(key) == provider), None)
                if previous and exact is None:
                    continue
                price = rates.get(exact)
                limits = contexts.get(exact) or {}
                row = copy.deepcopy(previous) if previous else {
                    "id": identifier, "provider": provider, "metered_id": identifier, "aliases": [], "as_of": observed}
                before = copy.deepcopy(row)
                if exact is None and not previous:
                    row["price_error"] = f"{source}: exact provider-matched model row missing"
                else:
                    _refresh_provisional_price_from_table(
                        row, previous, price, source, observed, not_offered, identifier)
                for key, field in (("max_input_tokens", "context_window"),
                                   ("max_output_tokens", "output_ceiling")):
                    value = limits.get(key)
                    existing_fact = row.get(field)
                    if (isinstance(value, int) and value > 0
                            and (not existing_fact or catalog_fact_is_provisional(existing_fact))
                            and (existing_fact or {}).get("value") != value):
                        row[field] = {"value": value, "source": source, "verified": observed}
                mode = (capabilities.get(exact) or {}).get("mode")
                existing_mode = row.get("capabilities") or {}
                if (mode and (not existing_mode.get("mode_source") or catalog_fact_is_provisional(
                        {"mode_source": existing_mode["mode_source"]})) and existing_mode.get("mode") != mode):
                    row["capabilities"] = {"mode": mode, "mode_source": source,
                                           "mode_verified": observed}
                if row != before or not previous:
                    row["as_of"] = observed
                    rows[identifier] = row
                    changed.append(identifier)

    author_catalog_records(_apply_provisional_served_records, reason=PROVISIONAL_CATALOG_SOURCE,
                           not_offered_rate_classes=not_offered, skip_unchanged=True)
    return changed




def configured_intent_context_windows(tiers):
    """Known context windows among configured model candidates, for a shared minimum fit budget."""
    models = (model for candidates in tiers.values()
              for model in ([candidates] if isinstance(candidates, str) else (candidates or [])))
    return [int(window) for model in models if (window := context_window(model))]


def canonical_priced_variant_id(model):
    """Parse dated and rate-equivalent variant spellings into the priced base ID."""
    if model is None:
        raise ValueError("model is None")
    value = model.strip()
    if value.startswith("ft:"):
        base = value.split(":", 2)[1]
        return "ft:" + canonical_priced_variant_id(base)
    value = re.sub(r"-\d{4}-\d{2}-\d{2}$|-\d{8}$", "", value)
    value = re.sub(r"-latest$", "", value)
    value = re.sub(r"-codex$", "", value)
    return re.sub(r"-(minimal|low|medium|high|xhigh|max|none)$", "", value)


def highest_catalog_output_limit(provider, field):
    """Return the largest recorded output limit, preferring the provider's records."""
    resolvers = {"ceiling": published_ceiling, "window": context_window}
    resolver = resolvers[field]
    records = all_records()
    for scope, selected_provider in ((f"{provider}'s catalogue entries", provider),
                                     ("the whole catalogue", None)):
        models = (identifier for identifier, record in records.items()
                  if selected_provider is None or record.get("provider") == selected_provider)
        highest = max((value for identifier in models if (value := resolver(identifier)) is not None), default=None)
        if highest is not None:
            return highest, scope
    return None


def embedding_models(provider=None):
    """Every curated EMBEDDING model (capabilities.mode == 'embedding'), optionally filtered to one provider — the SSOT
    for "which models embed", so NO caller hardcodes an embedding model id. Returns [(provider, metered_id)] sorted by
    input price ascending (cheapest first), so a caller wanting one default embedding model per provider takes the first
    for that provider. The `mode` marker is authored in the catalog exactly like a chat model's 'chat' mode; adding a
    provider's embedding model is a catalog ROW (data), never a code literal. Empty when the catalog curates none for the
    filter — an honest absence a caller surfaces, never a silent hardcoded fallback."""
    prov = (provider or "").strip().lower() or None
    rows = []
    for rid, rec in all_records(offered_only=True).items():
        caps = rec.get("capabilities")
        if not isinstance(caps, dict) or caps.get("mode") != "embedding":
            continue
        rp = (rec.get("provider") or "").strip().lower()
        if prov and rp != prov:
            continue
        price_in = (rec.get("price") or {}).get("in_")
        rows.append(((rec.get("availability") or {}).get("state") != "current",
                     price_in is None, price_in, rec.get("provider"), rec.get("metered_id") or rid))
    rows.sort(key=lambda t: (t[0], t[1], t[2], str(t[4])))
    return [(p, m) for _older, _unknown, _in, p, m in rows]


def embedding_input_token_limit(model_id):
    """The curated maximum input tokens for an embedding model, or None when absent/uncurated.

    Embedding records carry their provider-published input limit in ``context_window``.  This accessor narrows that
    general catalog fact to models explicitly authored with ``capabilities.mode == 'embedding'``, so chat windows can
    never be mistaken for an embedding request limit.  The catalog remains the sole owner of the numeric value.
    """
    rec = model_record(model_id)
    caps = (rec or {}).get("capabilities") if rec else None
    if not isinstance(caps, dict) or caps.get("mode") != "embedding":
        return None
    window = (rec or {}).get("context_window")
    value = window.get("value") if isinstance(window, dict) else None
    try:
        return int(value) if value is not None and int(value) > 0 else None
    except (TypeError, ValueError):
        return None


EMBED_WORST_CASE_CHARS_PER_TOKEN_DEFAULT = 1.0


def embedding_input_limits(model_id):
    """Return the catalog/config limits enforced before an embedding request."""
    from spendguard import config

    token_limit = embedding_input_token_limit(model_id)
    worst_case_chars_per_token = float(config._cfg_get(
        "safety", "embed_worst_case_chars_per_token", EMBED_WORST_CASE_CHARS_PER_TOKEN_DEFAULT
    ))
    if worst_case_chars_per_token <= 0:
        worst_case_chars_per_token = EMBED_WORST_CASE_CHARS_PER_TOKEN_DEFAULT
    return {
        "token_limit": token_limit,
        "char_limit": (int(token_limit * worst_case_chars_per_token) if token_limit is not None else None),
        "worst_case_chars_per_token": worst_case_chars_per_token,
    }


def chat_models(provider=None):
    """Every curated CHAT model (capabilities.mode == 'chat'), optionally filtered to one provider — the SSOT for
    "which models chat", so NO caller hardcodes a chat model id. Returns [(provider, metered_id)] sorted by input price
    ascending (cheapest first). Embedding-only and every other non-chat mode are excluded by the authored catalog mode;
    empty when the catalog curates no chat model for the filter."""
    prov = (provider or "").strip().lower() or None
    rows = []
    for rid, rec in _load_records().items():
        caps = rec.get("capabilities")
        if not isinstance(caps, dict) or caps.get("mode") != "chat":
            continue
        rp = (rec.get("provider") or "").strip().lower()
        if prov and rp != prov:
            continue
        price_in = (rec.get("price") or {}).get("in_")
        rows.append(((price_in if price_in is not None else 1e9), rec.get("provider"), rec.get("metered_id") or rid))
    rows.sort(key=lambda t: (t[0], str(t[2])))
    return [(p, m) for _in, p, m in rows]


def embed_batch_ceiling(model_id):
    """The PROVIDER-ENFORCED maximum number of inputs per /embeddings request for an embedding model, or None when the
    catalog doesn't record one (caller then uses its own default, no clamp). Reads `capabilities.embed_max_batch.value`
    — a per-model fact authored in the catalog (the SSOT), measured not assumed: exceeding it 400s the WHOLE chunk, so
    every input in it fails (a 5,768-text gemini run left 5,760 unembedded under one global default larger than 100).
    Gemini=100, OpenAI=2048, Voyage=1000 (each measured by live bisection). A plain int is also accepted for the field
    (value-only form). None on a missing/malformed entry — never a guessed number."""
    rec = model_record(model_id)
    caps = (rec or {}).get("capabilities") if rec else None
    if not isinstance(caps, dict):
        return None
    emb = caps.get("embed_max_batch")
    v = emb.get("value") if isinstance(emb, dict) else emb          # {value, source} (provenance) or a bare int
    try:
        return int(v) if v is not None and int(v) > 0 else None
    except (TypeError, ValueError):
        return None


def provider_base(provider):
    """The catalog's designated reliable BASE model id for `provider` — the ONE record flagged provider_base:true — or
    None. The tier-3 last-resort fallback target when a chosen model's lane AND metered API both fail
    (adapters.provider_base_model reads this; advisor.provider_base_model config can override per provider).
    Same-provider by construction, so a pinned/consensus call keeps its vendor identity."""
    prov = (provider or "").strip().lower()
    for rid, rec in _load_records().items():
        if (rec.get("provider") or "").strip().lower() == prov and rec.get("provider_base"):
            return rec.get("metered_id") or rid
    return None


def reasoning(model_id):
    """The reasoning sub-record {floor, effort_ok, reasoning_floor, reasons_by_default, tokens_param, style} for a
    model, or None when not curated. Per-model facts only; the lane<->metered effort SPELLING is reasoning_equivalence."""
    behavior = catalog_model_behavior(model_id)
    return (behavior or {}).get("reasoning")


def reasoning_profile_defaults(model_id):
    """Translate declared effort support into the request-profile field names.

    Missing facts stay absent so requests retain the provider's existing validation
    path. Stored per-model learnings are applied by the profile owner afterwards.
    """
    declared = reasoning(model_id) or {}
    return {applied: declared[authored] for authored, applied in
            (("effort_ok", "reasoning_effort_ok"), ("reasoning_floor", "reasoning_floor"))
            if declared.get(authored) is not None}


def provider_of(model_id):
    """The vendor that publishes/serves a model per the catalog, or None when not curated."""
    rec = model_record(model_id)
    return (rec or {}).get("provider") if rec else None


def _litellm_breadth_cache():
    """The synced LiteLLM breadth cache ({models, context, capabilities, …} at ~/.spendguard/litellm_prices.json) —
    the documented BREADTH fallback (see module docstring) covering ~3500 models; {} when absent. Read FRESH on each
    call (deliberately NO in-process memo: a cached verdict-source could serve a STALE capability after a sync, and a
    ~2MB parse is ~5ms and only on the FALLBACK path — a curated record short-circuits before this, so the hot 54
    never reach here). HOME is resolved through an injected provider (set_catalog_home_provider) so this leaf never imports config/pricing (no circular import)."""
    home = _resolve_catalog_home()
    try:
        with open(os.path.join(str(home), "litellm_prices.json")) as f:
            return json.load(f) or {}
    except Exception:
        return {}


def _cache_keys_for(model_id, rec):
    """The LiteLLM-cache key candidates for a model — its id, bare id, and (bare) metered_id — deduped, order-preserved.
    The cache is keyed by LiteLLM model names; a caller matches on any of these (mirrors how model_record resolves)."""
    out, seen = [], set()
    for k in (model_id, _bare(model_id), (rec or {}).get("metered_id"), _bare((rec or {}).get("metered_id") or "")):
        if k and k not in seen:
            seen.add(k)
            out.append(k)
    return out


def vision_capable(model_id):
    """Whether a model accepts IMAGE input — True/False/None (None = UNKNOWN, never assumed). Reads the curated
    catalog `vision` bool FIRST (an override), then falls back to the synced LiteLLM cache's supports_vision — so ANY
    model LiteLLM knows (~3500, not just the curated 54) resolves here, i.e. everything we use/might use. Per-model
    TRUTH (sync_capabilities.py sources the catalog flags from LiteLLM; the cache IS LiteLLM), never inferred from the
    id string. A caller routing a vision (images=) call treats NOT-True as 'not known-capable' and keeps its own model
    — so a best-value SWAP on a vision call is allowed ONLY to a model KNOWN to see images (adapters.call). The
    asymmetry is deliberate: a wrong True would send an image to a blind model; a wrong None only keeps the caller's
    (already-vision) model."""
    rec = model_record(model_id)
    behavior = catalog_model_behavior(model_id)
    v = (behavior or {}).get("vision")
    if isinstance(v, bool):
        return v
    caps = _litellm_breadth_cache().get("capabilities") or {}
    for key in _cache_keys_for(model_id, rec):
        c = caps.get(key)
        if isinstance(c, dict) and isinstance(c.get("supports_vision"), bool):
            return c["supports_vision"]
    return None


def model_capability(model_id, name):
    """A named boolean capability for a model → True/False/None (unknown). `name` is the SHORT key ('response_schema',
    'function_calling', 'pdf_input', 'prompt_caching', 'tool_choice'); for images use vision_capable(). Reads the
    curated catalog `capabilities` block FIRST, then the LiteLLM cache breadth (where the field is `supports_<name>`) —
    the same catalog-override-then-breadth resolution as vision_capable, so everything we use/might use is covered."""
    rec = model_record(model_id)
    behavior = catalog_model_behavior(model_id)
    cc = (behavior or {}).get("capabilities")
    if isinstance(cc, dict) and isinstance(cc.get(name), bool):
        return cc[name]
    caps = _litellm_breadth_cache().get("capabilities") or {}
    for key in _cache_keys_for(model_id, rec):
        c = caps.get(key)
        if isinstance(c, dict) and isinstance(c.get("supports_" + name), bool):
            return c["supports_" + name]
    return None


def anthropic_forced_tool_choice_fact(model_id):
    """Sourced per-model forced-tool permission, or None when no catalog fact exists."""
    record = model_record(model_id)
    if not record or record.get("provider") != "anthropic":
        return None
    fact = (record.get("capabilities") or {}).get("forced_tool_choice")
    return fact.get("value") if isinstance(fact, dict) and isinstance(fact.get("value"), bool) else None


# count_tokens measurements on 2026-12-28, with compact schema byte counts
# 107/211/1700: Opus 5.6 added 81/65/-567 tokens; Opus 5.5 added
# 82/37/-666; Haiku 4.5 added 34/-14/-735. The measured maximum is
# 82 above serialized schema bytes. The named allowance includes a 46-token
# margin and is used as an estimate for providers without their own measurement.
ANTHROPIC_FORMAT_PROMPT_ALLOWANCE_TOKENS = 128


def anthropic_json_format_node_violation(schema, path):
    """Explain a shape the closed Anthropic grammar cannot represent."""
    if ((schema.get("type") == "object" or "properties" in schema)
            and (("additionalProperties" in schema and schema["additionalProperties"] is not False)
                 or not schema.get("properties"))):
        return "%s permits dynamic keys" % path
    ref = schema.get("$ref")
    if ref is not None and (not isinstance(ref, str) or not ref.startswith("#/")):
        return "%s uses an external or root reference" % path
    if any(key in schema for key in ("not", "if", "then", "else", "dependentSchemas", "patternProperties")):
        return "%s uses a shape combinator the grammar cannot represent" % path
    return None


def anthropic_json_format_violation(schema, path="$"):
    """Find the first shape requiring prompt output and local validation."""
    if not isinstance(schema, dict):
        return None
    violation = anthropic_json_format_node_violation(schema, path)
    if violation:
        return violation
    for key, child in (schema.get("properties") or {}).items():
        violation = anthropic_json_format_violation(child, "%s.%s" % (path, key))
        if violation:
            return violation
    if isinstance(schema.get("items"), dict):
        violation = anthropic_json_format_violation(schema["items"], path + "[]")
        if violation:
            return violation
    for key in ("anyOf", "oneOf", "allOf"):
        for index, child in enumerate(schema.get(key) or ()):
            violation = anthropic_json_format_violation(child, "%s.%s[%s]" % (path, key, index))
            if violation:
                return violation
    for key in ("$defs", "definitions"):
        for child_name, child in (schema.get(key) or {}).items():
            violation = anthropic_json_format_violation(child, "%s.%s.%s" % (path, key, child_name))
            if violation:
                return violation
    return None


def as_price_table():
    """The catalog projected in memory: {provider: {model_id: {in_, out, cached_in, batch_in,
    batch_out, [batch_cached_in], _source}}}. The ONE place that knows how a catalog record becomes a price row —
    used by pricing._load to layer the
    catalog's curated rates above the synced breadth. Models with no usable price (price is None or lacks in_) are
    omitted (an unpriced model is a gap, never a $0 row)."""
    out = {}
    for rid, rec in _load_records().items():
        if rec.get("retired_alias_of"):
            continue
        p = price_for_date_from_record(rec) or {}
        if p.get("in_") is None:
            continue
        prov = rec.get("provider") or "?"
        row = {k: p[k] for k in ("in_", "out", "cached_in", "cache_write", "cache_write_duration",
                                 "cache_write_1h", "cache_write_12h", "batch_in", "batch_out",
                                 "batch_cached_in", "batch_cache_write", "batch_cache_write_1h",
                                 "batch_cache_write_12h", "batch_state", "long_prompt", "not_offered_rate_classes")
               if k in p and p[k] is not None}
        implicit_writes = (rec.get("capabilities") or {}).get("implicit_cache_writes")
        if isinstance(implicit_writes, dict):
            row["cache_write_behavior"] = "implicit" if implicit_writes["value"] else "explicit"
        src = p.get("source")
        if src:
            row["_source"] = src
        out.setdefault(prov, {})[rec.get("metered_id") or rid] = row
    return out


def _current_kind_price_cards(kind, price_table):
    """Select sourced current cards of the declared kind, retaining vendor identity.

    Availability is an explicit catalogue fact. A missing state does not establish
    that a card is current, and membership in PRICING alone does not establish it
    either: price history and test-only rows can remain there after service stops.
    The catalogue's offered filter first removes stopped models. The current-state
    check then removes older models that the vendor still offers.

    Kind is taken from availability or the capability mode. Chat and text share
    the text billing kind; embedding, speech, image, video and live remain separate.
    Both token rates must be present, including a declared zero output rate for an
    embedding card. A partially priced card cannot bound an unknown whole request.
    Vendor identity is retained so the caller can prefer its own vendor's cards
    before considering the catalogue-wide fallback.
    """
    cards = []
    for identifier, candidate in all_records(offered_only=True).items():
        fact = candidate.get("availability") or {}
        declared_kind = fact.get("kind") or (candidate.get("capabilities") or {}).get("mode")
        declared_kind = "text" if declared_kind == "chat" else declared_kind
        card = price_table.get(identifier)
        if (fact.get("state") == "current" and declared_kind == kind and card and
                card.get("in_") is not None and card.get("out") is not None):
            cards.append((candidate.get("provider"), card))
    return cards


def _highest_current_token_rates(cards, provider):
    """Bound each billable token component without assuming a discount.

    Input and output maxima can come from different cards. Applying each maximum
    bounds a request regardless of its input/output ratio; choosing a card by only
    one component could understate the other component. The result is a synthetic
    estimate card and never becomes an authored price fact for the requested model.
    Batch columns use the normal rate when that card has no published discount.
    This preserves a usable conservative estimate for batch budgeting as well.
    """
    fields = ("in_", "out", "cached_in", "cache_write", "cache_write_1h", "cache_write_12h")
    bound = {field: max(card.get(field) or 0 for card in cards) for field in fields}
    bound.update({"batch_in": max(card.get("batch_in") or card["in_"] for card in cards),
                  "batch_out": max(card.get("batch_out") or card["out"] for card in cards),
                  "provider": provider})
    return bound


def current_kind_catalog_price_bound(model, provider, price_table, *, kind="text"):
    """Bound an unknown price using declared current cards, preferring its vendor.

    The layered price table is supplied by the pricing owner; lifecycle and kind
    remain catalogue facts. Each component includes published long-prompt tiers.
    The returned synthetic card is an admission estimate, never an authored fact.
    """
    record = model_record(model) or {}
    provider = provider or record.get("provider")
    kind = (record.get("availability") or {}).get("kind") or (record.get("capabilities") or {}).get("mode") or kind
    kind = "text" if kind == "chat" else kind
    cards = _current_kind_price_cards(kind, price_table)
    candidates = [card for vendor, card in cards if vendor == provider]
    scope = f"the same vendor ({provider})"
    if not candidates:
        candidates = [card for _, card in cards]
        scope = "the whole catalogue"
    if not candidates:
        return None, None
    tiers = [tier for card in candidates for tier in (card, {**card, **(card.get("long_prompt") or {}).get("rates", {})})]
    return _highest_current_token_rates(tiers, provider), (
        f"estimated price from highest current {kind} per-token rates in {scope}; "
        "add a sourced price fact through model catalog authoring or sync")


def _validate_catalog_price_intervals(record_id, intervals):
    """Return contract problems for one record's effective-dated price history."""
    if not isinstance(intervals, list) or not intervals:
        return [f"{record_id}: price_intervals must be a non-empty list"]
    problems = []
    previous_until = None
    for index, interval in enumerate(intervals):
        start, until = interval.get("valid_from"), interval.get("valid_until")
        try:
            start_valid = datetime.date.fromisoformat(start).isoformat() == start
            until_valid = until is None or datetime.date.fromisoformat(until).isoformat() == until
        except (TypeError, ValueError):
            start_valid = until_valid = False
        if not start_valid or not until_valid or (until is not None and start >= until):
            problems.append(f"{record_id}: price_intervals[{index}] has an invalid effective window")
        if previous_until is not None and start < previous_until:
            problems.append(f"{record_id}: price_intervals overlap at index {index}")
        previous_until = until
    if intervals[-1].get("valid_until") is not None:
        problems.append(f"{record_id}: price_intervals has no open current interval")
    return problems


def _validate_catalog_long_prompt_rate(record_id, card):
    """Reject incomplete or unproven whole-request rate tiers."""
    if not isinstance(card, dict) or "long_prompt" not in card:
        return []
    tier = card["long_prompt"]
    if not isinstance(tier, dict):
        return [f"{record_id}: price.long_prompt must be an object"]
    problems = []
    threshold = tier.get("threshold_prompt_tokens")
    if not isinstance(threshold, int) or isinstance(threshold, bool) or threshold <= 0:
        problems.append(f"{record_id}: price.long_prompt threshold must be positive integer")
    if tier.get("counts") != "input_and_cache_creation":
        problems.append(f"{record_id}: price.long_prompt counts must include cached input and cache writes")
    rates = tier.get("rates")
    if not isinstance(rates, dict):
        problems.append(f"{record_id}: price.long_prompt rates must be an object")
    else:
        unavailable = tier.get("not_offered_rate_classes", [])
        if not isinstance(unavailable, list) or any(
                key not in ("in_", "out", "cached_in", "cache_write", "cache_write_1h",
                            "cache_write_12h", "batch_in", "batch_out", "batch_cached_in",
                            "batch_cache_write", "batch_cache_write_1h", "batch_cache_write_12h")
                for key in unavailable):
            problems.append(f"{record_id}: price.long_prompt.not_offered_rate_classes is invalid")
            unavailable = []
        for key in ("in_", "out", "cached_in", "cache_write", "cache_write_1h", "cache_write_12h", "batch_in", "batch_out",
                    "batch_cached_in", "batch_cache_write", "batch_cache_write_1h", "batch_cache_write_12h"):
            if card.get(key) is not None and key not in unavailable and not isinstance(rates.get(key), (int, float)):
                problems.append(f"{record_id}: price.long_prompt.rates.{key} must be numeric")
            if key in unavailable and key in rates:
                problems.append(f"{record_id}: price.long_prompt.rates.{key} conflicts with not offered")
        for key, rate in rates.items():
            if not isinstance(rate, (int, float)) or isinstance(rate, bool) or rate < 0:
                problems.append(f"{record_id}: price.long_prompt.rates.{key} must be a nonnegative number")
    if not isinstance(tier.get("source"), str) or not tier["source"].strip():
        problems.append(f"{record_id}: price.long_prompt.source is required")
    try:
        datetime.date.fromisoformat(tier["verified"])
    except (KeyError, TypeError, ValueError):
        problems.append(f"{record_id}: price.long_prompt.verified must be a date")
    return problems


def _validate_catalog_long_prompt_cards(record_id, record):
    """Validate optional prompt tiers on a current card and its dated intervals."""
    cards = [record.get("price"), *(record.get("price_intervals") or [])]
    return [problem for card in cards for problem in _validate_catalog_long_prompt_rate(record_id, card)]


def _validate_catalog_successor(record_id, record, models):
    """Require a sourced successor to name a current record of the same provider."""
    if "successor" not in record:
        return []
    fact = record["successor"]
    problems = []
    if not isinstance(fact, dict):
        return [f"{record_id}: successor must be an object"]
    for field in ("id", "decided", "basis"):
        if not isinstance(fact.get(field), str) or not fact[field].strip():
            problems.append(f"{record_id}: successor.{field} must be a nonempty string")
    decided = fact.get("decided")
    try:
        if not isinstance(decided, str) or not _ISO_DATE.fullmatch(decided):
            raise ValueError
        datetime.date.fromisoformat(decided)
    except ValueError:
        problems.append(f"{record_id}: successor.decided must be a calendar date (YYYY-MM-DD)")
    target_id = fact.get("id")
    if fact.get("scope") not in (None, CATALOG_PLAN_LANE_SUCCESSOR_SCOPE):
        problems.append(f"{record_id}: successor.scope must be {CATALOG_PLAN_LANE_SUCCESSOR_SCOPE!r} when set")
    route = (record.get("availability") or {}).get("route", "api")
    target_key = f"{route}/{target_id}" if route != "api" else target_id
    target = models.get(target_key) if isinstance(target_id, str) else None
    if target_id == record_id:
        problems.append(f"{record_id}: successor cannot refer to itself")
    elif target_id == record.get("retired_alias_of") and not record.get("availability"):
        problems.append(f"{record_id}: successor cannot equal its identity target")
    elif target is None:
        problems.append(f"{record_id}: successor {target_id!r} is not a catalog record")
    elif target.get("provider") != record.get("provider"):
        problems.append(f"{record_id}: successor {target_id!r} has a different provider")
    elif catalog_model_stopped(target):
        problems.append(f"{record_id}: successor {target_id!r} is retired")
    elif target.get("availability") and target["availability"].get("state") not in CATALOG_OFFERED_AVAILABILITY_STATES:
        problems.append(f"{record_id}: successor {target_id!r} is not confirmed offered")
    elif ((record.get("availability") or {}).get("kind") and
          (target.get("availability") or {}).get("kind") != record["availability"]["kind"]):
        problems.append(f"{record_id}: successor {target_id!r} has a different kind")
    elif target.get("successor") is not None and not (
            (target.get("availability") or {}).get("conditional_successor")):
        problems.append(f"{record_id}: successor {target_id!r} is a chain")
    return problems


def _catalog_batch_state_record_problems(record_id, record):
    """Check every authored priced card for one model."""
    cards = [record.get("price"), *(record.get("price_intervals") or [])]
    problems = []
    for card in cards:
        if isinstance(card, dict) and card.get("in_") is not None and card.get("out") is not None:
            problems.extend(catalog_batch_state_problems(record_id, card))
    return problems


def _catalog_model_mode_problems(record_id, capabilities):
    """Name a catalog model whose declared mode is outside the catalog contract."""
    if isinstance(capabilities, dict) and "mode" in capabilities and capabilities["mode"] not in CATALOG_MODEL_MODES:
        return [f"{record_id}: unknown capabilities.mode {capabilities['mode']!r}"]
    return []


def catalog_unpriced_reason_recorded(record):
    """A lifecycle-only answer needs no invented inference rate; ordinary rows must explain its absence."""
    return bool((record.get("availability") or {}).get("answer_only") or record.get("billing_exempt_reason")
                or record.get("price_error") or record.get("retired_alias_of"))


def validate_catalog(models=None, allow_legacy_missing_as_of=True):
    """Check the DATA CONTRACT and return a list of human-readable problems ([] = clean). Used by
    tests/test_model_catalog_ssot.py. Verifies: required top fields present; price fields (when a price exists) are
    numeric or explicitly null; output_ceiling.value is int-or-null; reasoning.style is in REASONING_STYLES; a
    retired_alias_of names a real catalog record OR the alias carries its own price (so the reference never dangles
    into nothing). ``as_of`` is a strict, non-future YYYY-MM-DD. Missing/null dates are an explicit temporary legacy
    rollout exception; pass ``allow_legacy_missing_as_of=False`` after bootstrap to require completeness. Pure; no I/O
    beyond the load."""
    validate_whole_catalog = models is None
    models = models if models is not None else _load_records()
    problems = []
    ids_present = set(models)
    today = datetime.datetime.now(datetime.timezone.utc).date()
    for rid, rec in models.items():
        problems.extend(_validate_catalog_successor(rid, rec, models))
        for f in _REQUIRED_TOP:
            if not rec.get(f):
                problems.append(f"{rid}: missing required field {f!r}")
        as_of = rec.get("as_of")
        if as_of is None:
            if not allow_legacy_missing_as_of:
                problems.append(f"{rid}: missing as_of (legacy rollout exception disabled)")
        elif not isinstance(as_of, str) or not _ISO_DATE.fullmatch(as_of):
            problems.append(f"{rid}: as_of {as_of!r} is not strict YYYY-MM-DD")
        else:
            try:
                parsed_as_of = datetime.date.fromisoformat(as_of)
            except ValueError:
                problems.append(f"{rid}: as_of {as_of!r} is not a real calendar date")
            else:
                if parsed_as_of > today:
                    problems.append(f"{rid}: as_of {as_of!r} is in the future")
        p = rec.get("price")
        problems.extend(_validate_catalog_long_prompt_cards(rid, rec))
        problems.extend(_catalog_batch_state_record_problems(rid, rec))
        if p is not None:
            for k in ("in_", "out", "cached_in", "batch_in", "batch_out"):
                v = p.get(k)
                if v is not None and not isinstance(v, (int, float)):
                    problems.append(f"{rid}: price.{k} is {type(v).__name__}, expected number|null")
        intervals = rec.get("price_intervals")
        if intervals is not None:
            problems.extend(_validate_catalog_price_intervals(rid, intervals))
        oc = (rec.get("output_ceiling") or {}).get("value")
        if oc is not None and not isinstance(oc, int):
            problems.append(f"{rid}: output_ceiling.value is {type(oc).__name__}, expected int|null")
        _validate_default_output_tokens_fact(rid, rec.get("default_output_tokens"), problems)
        cw = rec.get("context_window")
        if isinstance(cw, dict):
            cwv = cw.get("value")
            if cwv is not None and not isinstance(cwv, int):
                problems.append(f"{rid}: context_window.value is {type(cwv).__name__}, expected int|null")
        elif cw is not None:
            problems.append(f"{rid}: context_window is {type(cw).__name__}, expected object|null")
        style = (rec.get("reasoning") or {}).get("style")
        if style is not None and style not in REASONING_STYLES:
            problems.append(f"{rid}: reasoning.style {style!r} not in {REASONING_STYLES}")
        _validate_acceptance_reasoning_output_fact(rid, rec.get("reasoning"), problems)
        caps = rec.get("capabilities")
        problems.extend(_catalog_model_mode_problems(rid, caps))
        if isinstance(caps, dict) and "embed_max_batch" in caps:
            emb = caps["embed_max_batch"]
            emv = emb.get("value") if isinstance(emb, dict) else emb
            if not (isinstance(emv, int) and not isinstance(emv, bool) and emv > 0):
                problems.append(f"{rid}: capabilities.embed_max_batch value is {emv!r}, expected a positive int")
        tgt = rec.get("retired_alias_of")
        if tgt and tgt not in ids_present and not (p and p.get("in_") is not None):
            problems.append(f"{rid}: retired_alias_of {tgt!r} is neither a catalog record nor self-priced (dangling)")
        # as_price_table drops any model with no current `in_` rate; that omission must be TRACEABLE, never silent.
        # A model may be unpriced only by declaring WHY — deliberately billing-exempt, a recorded price gap, or a
        # retired alias that resolves to another record. Resolved via the SAME function as_price_table uses, so the
        # validation rule and the omission can never drift. (An interval contract problem is already reported above;
        # the sentinel avoids double-flagging it here as unpriced.) This is a WHOLE-CATALOG completeness rule: it
        # mirrors as_price_table, which projects only the shipped catalog (_load_records). A targeted call that passes
        # synthetic records is exercising the per-record rules above (e.g. as_of), not the price-table projection, so
        # a price-less stub there is legitimately unpriced and must NOT be flagged — hence the whole-catalog gate.
        if validate_whole_catalog:
            try:
                effective_in = (price_for_date_from_record(rec) or {}).get("in_")
            except ValueError:
                effective_in = "unresolved"
            if effective_in is None and not catalog_unpriced_reason_recorded(rec):
                problems.append(
                    f"{rid}: unpriced (no current in_ rate) and declares no billing_exempt_reason, price_error, "
                    f"or retired_alias_of — as_price_table would drop it from the price table without a trace")
    # provider_base: at most ONE per provider, and a flagged base must be PRICED (a last-resort fallback must be usable)
    bases = {}
    for rid, rec in models.items():
        if rec.get("provider_base"):
            bases.setdefault(rec.get("provider"), []).append(rid)
            if (rec.get("price") or {}).get("in_") is None:
                problems.append(f"{rid}: flagged provider_base but is unpriced (a base must be usable)")
    for prov, rids in bases.items():
        if len(rids) > 1:
            problems.append(f"provider {prov!r} has {len(rids)} provider_base records {rids}; expected exactly one")
    if validate_whole_catalog:
        problems.extend(validate_catalog_answers(models))
    return problems


class CatalogRecoveryNeeded(ValueError):
    """A read-only reader encountered a pending catalog transaction."""


class CatalogLayerCorruptionError(ValueError):
    """A catalog layer cannot be trusted as complete JSON."""


def catalog_document_from_bytes(raw, path):
    """Parse a whole layer, naming corruption rather than hiding missing facts."""
    try:
        document = json.loads(raw) if raw is not None else {}
        if not isinstance(document, dict):
            raise ValueError("catalog document must be an object")
        return document
    except CatalogLayerCorruptionError:
        raise
    except (ValueError, UnicodeError) as exc:
        raise CatalogLayerCorruptionError(f"GAP catalog_layer_corrupt: {path}: {exc}") from exc


def _catalog_bundle_paths(layer):
    """Private physical layout for one catalog generation."""
    if layer == _CATALOG_LAYER_SEED:
        directory = Path(_CATALOG_WORKSPACE.get() or _HERE)
        database = directory / Path(_CATALOG_DATABASE_PATH).name if _CATALOG_WORKSPACE.get() else Path(_CATALOG_DATABASE_PATH)
        return directory / _CATALOG_JSON_FILENAME, directory / _CATALOG_SEED_FILENAME, database
    if layer != _CATALOG_LAYER_LOCAL:
        raise ValueError(f"unknown catalog authoring layer: {layer!r}")
    source = Path(catalog_authoring_path())
    return source, source.with_suffix(_CATALOG_LOCAL_SEED_SUFFIX), Path(_local_database_path())


def _catalog_atomic_bytes(destination, payload):
    """Replace one file with flushed bytes, retaining its permissions."""
    staged = None
    try:
        with tempfile.NamedTemporaryFile(dir=destination.parent, prefix=destination.name,
                                         suffix=_CATALOG_STAGE_SUFFIX, delete=False) as stream:
            staged = Path(stream.name)
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        if destination.exists():
            os.chmod(staged, destination.stat().st_mode)
        os.replace(staged, destination)
    finally:
        if staged is not None:
            staged.unlink(missing_ok=True)


def _recover_catalog_bundle(paths):
    """Recover an interrupted generation before exposing any layer to a reader."""
    journal = Path(str(paths[0]) + _CATALOG_TRANSACTION_SUFFIX)
    if not journal.exists():
        return
    originals = json.loads(journal.read_bytes())
    if set(originals) != {str(path) for path in paths}:
        raise CatalogLayerCorruptionError(f"GAP catalog_transaction_corrupt: {journal}")
    for path in paths:
        previous = originals[str(path)]
        original = base64.b64decode(previous, validate=True) if previous is not None else None
        current = path.read_bytes() if path.exists() else None
        if current == original:
            continue
        if original is None:
            path.unlink(missing_ok=True)
        else:
            _catalog_atomic_bytes(path, original)
    _catalog_sync_directory(paths[0].parent)
    journal.unlink()
    _catalog_sync_directory(paths[0].parent)
    _clear_catalog_generation_caches()


@contextlib.contextmanager
def catalog_read_only_inspection():
    """Prevent catalog recovery during a complete read-only inspection."""
    token = _CATALOG_INSPECTION_ONLY.set(True)
    try:
        yield
    finally:
        _CATALOG_INSPECTION_ONLY.reset(token)


@contextlib.contextmanager
def _catalog_layer_lock(layer, *, authoring=False, read_only=False):
    """Lock the stable directory inode, including the very first read/write.

    Directory locking needs no file creation on read-only package installs and
    cannot race the creation of a separate lock file by the first writer.
    """
    paths = _catalog_bundle_paths(layer)
    if authoring:
        paths[0].parent.mkdir(parents=True, exist_ok=True)
    directory_fd = os.open(paths[0].parent, os.O_RDONLY)
    try:
        fcntl.flock(directory_fd, fcntl.LOCK_EX if authoring else fcntl.LOCK_SH)
        journal = Path(str(paths[0]) + _CATALOG_TRANSACTION_SUFFIX)
        if journal.exists():
            if read_only or _CATALOG_INSPECTION_ONLY.get():
                raise CatalogRecoveryNeeded("catalog pending recovery")
            fcntl.flock(directory_fd, fcntl.LOCK_EX)
            _recover_catalog_bundle(paths)
        yield paths
    finally:
        os.close(directory_fd)


def _catalog_layered_bytes():
    """Capture complete generations for every logical reader, recovering first."""
    with _catalog_layer_lock(_CATALOG_LAYER_SEED):
        floor = _floor_bytes()
    try:
        with _catalog_layer_lock(_CATALOG_LAYER_LOCAL):
            overlay = _read_bytes(_overlay_path())
            local = _read_bytes(_local_database_path())
    except FileNotFoundError:
        # A nonexistent home has no local generation. No file observations are
        # performed after that absence, so a concurrent first author is safe.
        overlay, local = None, None
    return floor, overlay, local


def catalog_health_layers():
    """Return detached shipped, synced, and local model records for read-only audits."""
    return tuple(_parse_models(raw) for raw in _catalog_layered_bytes())


def _clear_catalog_generation_caches():
    _floor_bytes_from_seed_signature.cache_clear()
    _verified_catalog_floor_bytes.cache_clear()
    _merged_records.cache_clear()
    _merged_vendors.cache_clear()


def _prepare_catalog_bundle(document, *, require_batch_basis=True):
    """Generate and verify every byte before publishing a catalog generation."""
    directory = Path(_CATALOG_WORKSPACE.get() or _HERE)
    schema = (directory / _CATALOG_SCHEMA_FILENAME).read_text(encoding=_CATALOG_ENCODING)
    seed = render_catalog_seed(document, schema, provenance_authored=PROVENANCE_AUTHORED,
                               provenance_sourced=PROVENANCE_SOURCED,
                               require_batch_basis=require_batch_basis)
    connection = sqlite3.connect(_CATALOG_MEMORY_DATABASE)
    try:
        connection.executescript(seed)
        connection.execute(f"CREATE TABLE {_CATALOG_BUILD_PROVENANCE_TABLE} (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        connection.execute(f"INSERT INTO {_CATALOG_BUILD_PROVENANCE_TABLE} (key, value) VALUES (?, ?)",
                           (_CATALOG_BUILD_SEED_DIGEST_KEY, hashlib.sha256(seed.encode(_CATALOG_ENCODING)).hexdigest()))
        connection.commit()
        database = connection.serialize()
    finally:
        connection.close()
    reconstructed = _catalog_document_from_sqlite_bytes(database)
    if reconstructed != document:
        raise ValueError(f"catalog generated parity failure: {_catalog_differing_cells(document, reconstructed)}")
    encoded = (json.dumps(document, indent=_CATALOG_JSON_INDENT, ensure_ascii=False) + "\n").encode(_CATALOG_ENCODING)
    return encoded, seed.encode(_CATALOG_ENCODING), database


def _publish_catalog_bundle(paths, payloads):
    """Publish under the layer lock with a durable undo journal for crash recovery.

    SQLite replacement is atomic. Gateway multi-file readers hold the same lock;
    a failure or process death between replacements restores the entire previous
    generation on the next gateway access, before returning any records.
    """
    originals = {str(path): base64.b64encode(path.read_bytes()).decode(_CATALOG_BASE64_ENCODING) if path.exists() else None
                 for path in paths}
    source = paths[0]
    if source.exists():
        backup = Path(str(source) + _CATALOG_BACKUP_SUFFIX)
        backup.write_bytes(source.read_bytes())
        if backup.read_bytes() != source.read_bytes():
            raise OSError("catalog snapshot verification failed")
    journal = Path(str(source) + _CATALOG_TRANSACTION_SUFFIX)
    _catalog_atomic_bytes(journal, json.dumps(originals).encode(_CATALOG_ENCODING))
    _catalog_sync_directory(source.parent)
    try:
        for path, payload in zip(paths, payloads):
            _catalog_atomic_bytes(path, payload)
        _catalog_sync_directory(source.parent)
        journal.unlink()
        _catalog_sync_directory(source.parent)
    except BaseException:
        _recover_catalog_bundle(paths)
        raise
    finally:
        _clear_catalog_generation_caches()


def author_catalog_records(mutator, *, reason, layer=_CATALOG_LAYER_LOCAL,
                           not_offered_rate_classes=None, skip_unchanged=False):
    """Atomically author a catalog, regenerating its SQL and SQLite with parity.

    ``mutator(document, snapshot)`` runs under the writer lock. ``document`` is
    the chosen author's whole JSON document and ``snapshot`` is the full logical
    model map including the floor. Return the new document (or mutate in place).
    Local authors preserve the immutable shipped floor; ``layer='seed'`` is the
    explicit maintainers' operation for updating the reviewable packaged seed.
    Returns the authoring destination for display by existing CLI callers.
    """
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("catalog authoring reason is required")
    with _catalog_layer_lock(layer, authoring=True) as paths:
        original = paths[0].read_bytes() if paths[0].exists() else None
        if layer == _CATALOG_LAYER_SEED and original is None:
            raise CatalogLayerCorruptionError(f"GAP catalog_seed_missing: {paths[0]}")
        document = catalog_document_from_bytes(original, paths[0])
        records = document.setdefault("models", {})
        if not isinstance(records, dict):
            raise ValueError("catalog models must be an object")
        if layer == _CATALOG_LAYER_SEED:
            floor = records
        else:
            with _catalog_layer_lock(_CATALOG_LAYER_SEED):
                floor = _catalog_document_or_empty(_floor_bytes()).get("models", {})
        snapshot = copy.deepcopy(floor)
        for identifier, record in records.items():
            snapshot[identifier] = _layer_catalog_overlay_record(snapshot.get(identifier, {}), record)
        working = copy.deepcopy(document)
        result = mutator(working, snapshot)
        document = working if result is None else result
        if skip_unchanged and document == catalog_document_from_bytes(original, paths[0]):
            return str(paths[0])
        declarations = not_offered_rate_classes or {}
        for identifier, record in document.get("models", {}).items():
            previous = records.get(identifier)
            old_cards = [previous.get("price"), *(previous.get("price_intervals") or [])] if previous else []
            for card in [record.get("price"), *(record.get("price_intervals") or [])]:
                if not isinstance(card, dict) or card in old_cards:
                    continue
                inherited = (card.get(CATALOG_PRICE_FIELD_PROVENANCE_FIELD) or {})
                stripped_batch = False
                for field in CATALOG_OPTIONAL_RATE_CLASSES:
                    origin = inherited.get(field)
                    if origin and (origin.get("source"), origin.get("verified")) != (card.get("source"), card.get("verified")):
                        card.pop(field, None)
                        inherited.pop(field, None)
                        stripped_batch |= field in CATALOG_BATCH_RATE_FIELDS
                if stripped_batch:
                    card["batch_state"] = {"state": BATCH_STATE_NOT_STATED, "source": card.get("source"),
                                           "verified": card.get("verified")}
                if not inherited:
                    card.pop(CATALOG_PRICE_FIELD_PROVENANCE_FIELD, None)
                prior = price_for_date_from_record(previous, card.get("valid_from") or card.get("verified")) if previous else None
                if not prior:
                    continue
                if catalog_fact_is_provisional(prior) and not catalog_fact_is_provisional(card):
                    continue
                if all(prior.get(key) == card.get(key) for key in ("in_", "out")):
                    continue
                missing = [field for field in CATALOG_OPTIONAL_RATE_CLASSES
                           if prior.get(field) is not None and card.get(field) is None
                           and field not in declarations.get(identifier, ())]
                if missing:
                    raise ValueError(f"changed input/output omits known rate classes: {', '.join(missing)}; "
                                     "supply each rate or declare it not offered")
            if layer == _CATALOG_LAYER_SEED and record != previous:
                problems = _catalog_batch_state_record_problems(identifier, record)
                if problems:
                    raise ValueError("; ".join(problems))
        try:
            payloads = _prepare_catalog_bundle(document, require_batch_basis=layer == _CATALOG_LAYER_SEED)
        except CatalogUnsupportedModelFields as error:
            raise CatalogUnsupportedModelFields(f"{paths[0]}: {error}") from error
        _publish_catalog_bundle(paths, payloads)
    return str(paths[0])


def catalog_seed_document(*, read_only=False, allow_pending=False):
    """A detached snapshot of the complete reviewable authoring seed."""
    try:
        with _catalog_layer_lock(_CATALOG_LAYER_SEED, read_only=read_only) as paths:
            return catalog_document_from_bytes(paths[0].read_bytes(), paths[0])
    except CatalogRecoveryNeeded:
        if allow_pending:
            return None
        raise


def catalog_floor_document():
    """The shipped SQLite floor reconstructed without local overlays."""
    with _catalog_layer_lock(_CATALOG_LAYER_SEED):
        return copy.deepcopy(_catalog_document_or_empty(_floor_bytes()))


def _catalog_differing_cells(expected, actual, prefix=""):
    if isinstance(expected, dict) and isinstance(actual, dict):
        differences = []
        for key in sorted(expected.keys() | actual.keys()):
            path = f"{prefix}.{key}" if prefix else str(key)
            if key not in expected or key not in actual:
                differences.append(path)
            else:
                differences.extend(_catalog_differing_cells(expected[key], actual[key], path))
        return differences
    return [] if expected == actual else [prefix]


def catalog_seed_parity(*, layer=_CATALOG_LAYER_SEED):
    """Compare every cell of JSON, SQL reconstruction and the physical artifact."""
    with _catalog_layer_lock(layer) as paths:
        document = catalog_document_from_bytes(paths[0].read_bytes(), paths[0])
        connection = sqlite3.connect(_CATALOG_MEMORY_DATABASE)
        try:
            connection.executescript(paths[1].read_text(encoding=_CATALOG_ENCODING))
            from_seed = _catalog_document_from_sqlite_bytes(connection.serialize())
        finally:
            connection.close()
        if paths[2].exists():
            database = paths[2].read_bytes()
        elif layer == _CATALOG_LAYER_SEED:
            database = _floor_bytes_from_packaged_seed()
        else:
            raise CatalogLayerCorruptionError(f"GAP catalog_database_missing: {paths[2]}")
        from_database = _catalog_document_from_sqlite_bytes(database)
        differences = [f"seed:{cell}" for cell in _catalog_differing_cells(document, from_seed)]
        differences.extend(f"sqlite:{cell}" for cell in _catalog_differing_cells(document, from_database))
        return {"model_count": len(document.get("models", {})), "differing_cells": differences}


@contextlib.contextmanager
def catalog_source_override(document):
    """Temporarily inject a logical floor snapshot, without physical handles."""
    token = _CATALOG_SOURCE_OVERRIDE.set(copy.deepcopy(document))
    try:
        yield
    finally:
        _CATALOG_SOURCE_OVERRIDE.reset(token)


@contextlib.contextmanager
def catalog_authoring_workspace(directory, *, document=None):
    """Use a complete isolated seed workspace, primarily for offline verification."""
    snapshot = catalog_seed_document() if document is None else copy.deepcopy(document)
    schema_directory = Path(_CATALOG_WORKSPACE.get() or _HERE)
    schema = (schema_directory / _CATALOG_SCHEMA_FILENAME).read_bytes()
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    token = _CATALOG_WORKSPACE.set(str(directory))
    try:
        (directory / _CATALOG_SCHEMA_FILENAME).write_bytes(schema)
        payloads = _prepare_catalog_bundle(snapshot)
        for path, payload in zip(_catalog_bundle_paths(_CATALOG_LAYER_SEED), payloads):
            path.write_bytes(payload)
        _clear_catalog_generation_caches()
        yield
    finally:
        _CATALOG_WORKSPACE.reset(token)
        _clear_catalog_generation_caches()


"""Merge audited lane observations into the model catalog's cached data."""


def merge_audited_lane_observation(data, lane, served_ids, rejected_ids, marked_now, stamp, audit_transition):
    """Apply lane model transitions and their individual timestamps to a catalog snapshot."""
    data = dict(data or {})
    lm = dict(data.get("lane_models") or {})
    lu = dict(data.get("lane_unserved") or {})
    marks = dict(data.get("lane_unserved_since") or {})
    prior_marks = dict(marks.get(lane) or {})
    previous_ids = set(lu.get(lane) or [])
    changed_ids = previous_ids ^ set(rejected_ids)
    if changed_ids and not callable(audit_transition):
        raise RuntimeError("lane mark transitions require an audit callback")
    for model in sorted(changed_ids):
        audit_transition(model, model in rejected_ids)
    previous_stamp = (data.get("lane_observed_asof") or {}).get(lane) or marked_now
    marks[lane] = {model: prior_marks.get(model, previous_stamp if model in previous_ids else marked_now)
                   for model in rejected_ids}
    data["lane_unserved_since"] = marks
    prior_served = [m for m in (lm.get(lane) or []) if m not in set(rejected_ids)]
    lm[lane] = sorted((set(prior_served) | set(served_ids)) - set(rejected_ids))
    lu[lane] = rejected_ids
    obs = dict(data.get("lane_observed_asof") or {})
    obs[lane] = stamp
    data["lane_models"], data["lane_unserved"], data["lane_observed_asof"] = lm, lu, obs
    return data


def catalog_lane_mark_times(data, lane, rejected_ids):
    """Return individual rejection marks, falling back to the legacy lane timestamp."""
    data = data or {}
    stamps = (data.get("lane_unserved_since") or {}).get(lane) or {}
    legacy = (data.get("lane_observed_asof") or {}).get(lane)
    return {model: stamps.get(model) or legacy for model in (rejected_ids or [])}


def catalog_mark_is_newer_than_observation(data, lane, model, observed_at):
    """Keep a rejection when a complete listing cannot prove it is newer."""
    stamp = catalog_lane_mark_times(data, lane, [model]).get(model)
    if not stamp:
        return True
    try:
        marked = datetime.datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        observed = datetime.datetime.fromisoformat(observed_at.replace("Z", "+00:00"))
        if marked.tzinfo is None:
            marked = marked.replace(tzinfo=datetime.timezone.utc)
        if observed.tzinfo is None:
            observed = observed.replace(tzinfo=datetime.timezone.utc)
        return marked >= observed
    except (AttributeError, TypeError, ValueError):
        return True


def normalize_declared_model_effort(level, prof):
    """Apply a declared effort floor/support fact; unknown support passes through.

    The caller supplies its merged model profile so measured per-model learnings
    keep their precedence. Only the declared ordinal and capability facts decide.
    """
    lv = (level or "").strip().lower()
    if lv not in ("minimal", "low", "medium", "high"):
        return level                              # unrecognised → pass through; the caller meant it
    floor = prof.get("reasoning")
    if floor is not None:                          # a MANDATORY-floor model (gpt-5.5='none', gpt-5-nano/o-series='minimal')
        if lv == "minimal" and floor != "?":
            return floor                          # this model's VERIFIED lowest effort ('none' | 'minimal')
        return lv                                 # low|medium|high are the API's own universal values
    # No mandatory floor. A model that nonetheless ACCEPTS reasoning_effort (measured — e.g. Gemini metered) passes
    # the tier through; a DIRECT call never reaches here (reasoning falsy), so this only ever honors an EXPLICIT tier
    # and never forces one. 'minimal' maps to the model's measured floor when it has one (Gemini: 'minimal' 400s →
    # 'none'). A model with neither a floor nor reasoning_effort_ok is a verified NON-reasoning model → drop the param.
    if prof.get("reasoning_effort_ok"):
        return (prof.get("reasoning_floor") or lv) if lv == "minimal" else lv
    if prof.get("reasoning_effort_ok") is False:
        return None
    return level                                  # no fact: let the provider's unsupported-setting path decide



def embedding_input_limit_violation(model, token_count, character_count):
    """Return a declared embedding-limit violation, or None when input fits.

    Exact token counts take precedence. When the tokenizer is unavailable, only
    the catalogue's conservative character bound is used; no text is truncated.
    """
    limits = embedding_input_limits(model)
    token_limit = limits["token_limit"]
    if token_limit is None:
        return None
    if token_count is not None:
        if token_count > token_limit:
            return f"input {token_count} tokens > {token_limit} token limit — split it"
    elif character_count > limits["char_limit"]:
        return f"input {character_count} chars > {limits['char_limit']} conservative character limit — split it"
    return None


def configured_embedding_model_or_fallback(fallback):
    """The embed model to use when a caller passes none: the DECLARED `advisor.embed_model` (env
    SPENDGUARD_EMBED_MODEL > config.json advisor.embed_model > the schema default, unset) when it names a model,
    else the CATALOG's cheapest OpenAI embedding model (model_catalog.embedding_models — the SSOT for "which models
    embed"). No embedding-model id is hardcoded at a call site; adding/retiring one is a catalog ROW. The bare
    literal is a fail-safe used ONLY when the catalog curates no OpenAI embedding model, never the normal path."""
    try:
        from spendguard.store.configuration import declared_setting_value
        declared = declared_setting_value("advisor", "embed_model")
        if declared:
            return declared

        oai = embedding_models("openai")
        return oai[0][1] if oai else fallback     # (provider, model_id), cheapest input first
    except Exception:
        return fallback
