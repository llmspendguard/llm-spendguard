"""Usage-shaped provider reliability bank.

The bank is derived from retained, complete call_io evidence and the provider/lane
registries.  ``estimate`` is always zero-spend.  ``run`` defaults to replay-only;
metered work requires both ``--execute`` and an estimate within ``--budget-usd``.
"""
from spendguard.store.call_corpus import read_compressed_usage_bank_samples
import spendguard

import json
import hashlib
import math
from collections import defaultdict
from dataclasses import asdict, dataclass, is_dataclass

from ... import config, pricing
from ...egress.share import _scrub_text
from ...generate.execution import adapters
from ...generate.execution.schema import SCHEMA_JSON_OBJECT, schema_capability
from ...generate.work_integrity.output_contract import check_item
from ...store.call_corpus import call_corpus_accessors
from ...store.call_corpus import decompress_retained_text
from ...store.reference_data import lane_catalog, model_catalog


DEFAULT_STABILITY_RUNS = 3
DEFAULT_BUDGET_USD = 1.0
DEFAULT_REPLAY_SAMPLE_CELLS = 6
DEFAULT_ESTIMATED_OUTPUT_TOKENS = 500
MINIMUM_TOKEN_COUNT = 1
PATH_CHAT = "chat"
PATH_JSON_STRICT = "json-strict"
PATH_JSON_OBJECT = "json-object"
PATH_EMBED = "embed"
PATH_BATCH = "batch"
PATH_VISION = "vision"
PATH_RERANK = "rerank"
USAGE_BANK_MODE_PATHS = {"embedding": PATH_EMBED, "rerank": PATH_RERANK, "vision": PATH_VISION}
CALL_IO_BATCH_ID_PREFIX = "batch_"
USAGE_BANK_PATHS = (PATH_CHAT, PATH_JSON_STRICT, PATH_JSON_OBJECT, PATH_EMBED, PATH_BATCH, PATH_VISION, PATH_RERANK)
STATUS_PASS = "PASS"
STATUS_FAIL = "FAIL"
STATUS_UNREVIEWED = "UNREVIEWED"
STATUS_UNKNOWN = "UNKNOWN"
STATUS_UNPRICED = "UNPRICED"
USAGE_BANK_LANES_CONTEXT_KEY = "lanes"
# These fields describe the environment at estimate time and enter no cost.
# Lane measurements carry a read time, so freshness excludes them.
USAGE_BANK_ESTIMATE_CONTEXT_FIELDS = frozenset({USAGE_BANK_LANES_CONTEXT_KEY})


@dataclass(frozen=True, order=True)
class UsageBankCell:
    provider: str
    path: str
    effort: str
    model: str


@dataclass(frozen=True)
class UsageBankSample:
    cell: UsageBankCell
    prompt: object
    output: object
    system: object
    schema: object
    input_tokens: int
    output_tokens: int
    max_tokens: int | None = None


def scrub_usage_bank_value(value, intent=None):
    """Recursively scrub every string while preserving the complete structure."""
    if isinstance(value, str):
        return _scrub_text(value, intent)
    if isinstance(value, list):
        return [scrub_usage_bank_value(item, intent) for item in value]
    if isinstance(value, tuple):
        return tuple(scrub_usage_bank_value(item, intent) for item in value)
    if isinstance(value, dict):
        return {key: scrub_usage_bank_value(item, intent) for key, item in value.items()}
    return value


def _catalog_mode(provider, model):
    record = model_catalog.model_record(model) or {}
    if record.get("provider") not in (None, provider):
        return None
    capabilities = record.get("capabilities") or {}
    return capabilities.get("mode")


def _usage_path(provider, model, batch, schema):
    mode = _catalog_mode(provider, model)
    if mode in USAGE_BANK_MODE_PATHS:
        return USAGE_BANK_MODE_PATHS[mode]
    if isinstance(batch, str) and batch.startswith(CALL_IO_BATCH_ID_PREFIX):
        return PATH_BATCH
    if schema:
        return PATH_JSON_STRICT if schema_capability(provider) != SCHEMA_JSON_OBJECT else PATH_JSON_OBJECT
    return PATH_CHAT


def read_complete_usage_bank_samples():
    """Read WHOLE replay bodies through call_io's sanctioned pooled-ledger pattern."""
    ensure_schema = call_corpus_accessors.resolve__ensure_callio_schema
    with config.ledger_op("callio", ensure_schema) as connection:
        rows = read_compressed_usage_bank_samples(connection, ()).fetchall()
    samples = []
    for intent, provider, model, batch, prompt, output, in_tok, out_tok, system, encoded_schema, effort, max_tokens in rows:
        from .bakeoff import decode_retained_request_schema
        prompt, output, system = (decompress_retained_text(value) for value in (prompt, output, system))
        if not prompt:
            continue
        schema = decode_retained_request_schema(encoded_schema)
        cell = UsageBankCell(
            provider=provider,
            path=_usage_path(provider, model, batch, schema),
            effort=effort or "none",
            model=model,
        )
        samples.append(UsageBankSample(
            cell=cell,
            prompt=scrub_usage_bank_value(prompt, intent),
            output=scrub_usage_bank_value(output, intent),
            system=scrub_usage_bank_value(system, intent),
            schema=scrub_usage_bank_value(schema, intent),
            input_tokens=max(int(in_tok or MINIMUM_TOKEN_COUNT), MINIMUM_TOKEN_COUNT),
            output_tokens=max(int(out_tok or DEFAULT_ESTIMATED_OUTPUT_TOKENS), MINIMUM_TOKEN_COUNT),
            max_tokens=max_tokens,
        ))
    return samples


def representative_usage_bank_samples(samples):
    """Return median and p95 token-size samples for every observed cell."""
    grouped = defaultdict(list)
    for sample in samples:
        grouped[sample.cell].append(sample)
    representatives = {}
    for cell, rows in grouped.items():
        ordered = sorted(rows, key=lambda row: row.input_tokens + row.output_tokens)
        indexes = {len(ordered) // 2, max(0, math.ceil(len(ordered) * 0.95) - 1)}
        representatives[cell] = [ordered[index] for index in sorted(indexes)]
    return representatives


def _cheapest_catalog_model(provider, path):
    eligible_modes = {"embedding"} if path == PATH_EMBED else {"agent", "chat", "live", "responses", "vision"}
    candidates = []
    for model, record in model_catalog.all_records(offered_only=True).items():
        if record.get("provider") != provider:
            continue
        mode = ((record.get("capabilities") or {}).get("mode"))
        if path == PATH_RERANK or mode not in eligible_modes:
            continue
        try:
            rate = pricing.price(model, provider=provider)
        except (KeyError, ValueError):
            continue
        price_key = "batch_out" if path == PATH_BATCH else "out"
        if rate.get(price_key) is not None:
            candidates.append(((record.get("availability") or {}).get("state") != "current", rate[price_key], model))
    return min(candidates)[2] if candidates else None


def estimate_usage_bank(samples, stability_runs=DEFAULT_STABILITY_RUNS):
    """Price every observed metered cell without opening a provider call."""
    if stability_runs < 1:
        raise ValueError("stability_runs must be positive")
    representatives = representative_usage_bank_samples(samples)
    by_provider = defaultdict(float)
    rows = []
    for cell, cell_samples in sorted(representatives.items()):
        model = _cheapest_catalog_model(cell.provider, cell.path)
        if model is None:
            rows.append({"cell": cell, "model": None, "probes": 0, "cost_usd": None, "status": STATUS_UNPRICED})
            continue
        anchor = cell_samples[-1]
        cost_fn = pricing.batch_cost if cell.path == PATH_BATCH else pricing.realtime_cost
        try:
            one_cost = cost_fn(model, anchor.input_tokens, anchor.max_tokens or anchor.output_tokens, provider=cell.provider)
        except (KeyError, ValueError):
            one_cost = None
        if one_cost is None or not math.isfinite(one_cost) or one_cost < 0:
            rows.append({"cell": cell, "model": model, "probes": 0, "cost_usd": None, "status": STATUS_UNPRICED})
            continue
        cost = one_cost * stability_runs
        by_provider[cell.provider] += cost
        rows.append({"cell": cell, "model": model, "probes": stability_runs, "cost_usd": cost})
    return {
        "input_digest": hashlib.sha256(json.dumps([asdict(sample) for sample in samples], sort_keys=True, ensure_ascii=False).encode()).hexdigest(),
        "cells": len(representatives),
        USAGE_BANK_LANES_CONTEXT_KEY: lane_catalog.catalog(),
        "metered_probes": sum(row["probes"] for row in rows),
        "providers_usd": dict(sorted(by_provider.items())),
        "total_usd": None if any(row["cost_usd"] is None for row in rows) else sum(by_provider.values()),
        "rows": rows,
    }


def replay_usage_bank(samples, cell_limit=None):
    representatives = representative_usage_bank_samples(samples)
    selected = sorted(representatives.items())
    if cell_limit is not None:
        selected = selected[:cell_limit]
    results = []
    for cell, cell_samples in selected:
        checks = []
        for sample in cell_samples:
            if sample.schema is None:
                checks.append((None, "no retained output contract"))
            else:
                ok, _salvaged, reason = check_item(sample.output, sample.schema)
                checks.append((ok, reason))
        decided = [ok for ok, _reason in checks if ok is not None]
        status = STATUS_UNREVIEWED if not decided else STATUS_PASS if all(decided) else STATUS_FAIL
        results.append({"cell": cell, "status": status, "checks": checks})
    return {"covered": len(results), "denominator": len(representatives), "results": results}


def enforce_usage_bank_execution_gate(estimate, execute, budget_usd):
    if not execute:
        raise RuntimeError("metered pass refused: explicit --execute is required")
    if budget_usd is None:
        raise RuntimeError("metered pass refused: --budget-usd is required")
    if not math.isfinite(float(budget_usd)) or float(budget_usd) < 0:
        raise RuntimeError("metered pass refused: invalid budget")
    if estimate["total_usd"] is None:
        raise RuntimeError("metered pass refused: UNPRICED estimate")
    if not math.isfinite(estimate["total_usd"]) or estimate["total_usd"] < 0:
        raise RuntimeError("metered pass refused: invalid estimate")
    if estimate["total_usd"] > budget_usd:
        raise RuntimeError(
            f"metered pass refused: estimate ${estimate['total_usd']:.6f} exceeds budget ${budget_usd:.6f}"
        )


def execute_usage_bank_metered(samples, estimate, execute=False, budget_usd=None, stability_runs=DEFAULT_STABILITY_RUNS):
    """Run eligible cells while enforcing the budget before and after every call.

    Batch, embedding, and vision cells stay UNREVIEWED until their native submitter
    has complete retained inputs; silently substituting chat would test a different path.
    """
    spendguard.require()
    current_estimate = estimate_usage_bank(samples, stability_runs)
    if usage_bank_estimate_freshness_basis(estimate) != usage_bank_estimate_freshness_basis(current_estimate):
        raise RuntimeError("metered pass refused: estimate does not match current inputs and pricing")
    estimate = current_estimate
    enforce_usage_bank_execution_gate(estimate, execute, budget_usd)
    representatives = representative_usage_bank_samples(samples)
    estimate_rows = {row["cell"]: row for row in estimate["rows"]}
    actual_spend = 0.0
    results = []
    unsupported_paths = {PATH_BATCH, PATH_EMBED, PATH_VISION, PATH_RERANK}
    for cell, cell_samples in sorted(representatives.items()):
        estimate_row = estimate_rows[cell]
        if cell.path in unsupported_paths or estimate_row["model"] is None:
            results.append({"cell": cell, "status": STATUS_UNREVIEWED,
                            "reason": "native path or priced model unavailable", "runs": []})
            continue
        projected_cell_cost = estimate_row["cost_usd"]
        if actual_spend + projected_cell_cost > budget_usd:
            raise RuntimeError("metered pass stopped before call: remaining budget cannot cover the cell estimate")
        run_rows = []
        for run_index in range(stability_runs):
            remaining_cost = projected_cell_cost * (stability_runs - run_index) / stability_runs
            if actual_spend + remaining_cost > budget_usd:
                raise RuntimeError("metered pass stopped before call: remaining budget cannot cover remaining estimates")
            sample = cell_samples[run_index % len(cell_samples)]
            response = adapters.call(
                f"{cell.provider}:{estimate_row['model']}", sample.prompt,
                system=sample.system or None, schema=sample.schema,
                max_tokens=sample.max_tokens or max(sample.output_tokens, MINIMUM_TOKEN_COUNT),
                reasoning=None if cell.effort == "none" else cell.effort,
                metered_only=True, no_substitution=True, measurement=True,
                sig="spendguard:usage-bank",
            )
            if response.get("cost") is None:
                raise RuntimeError("metered pass stopped: UNKNOWN response cost; actual spend is unavailable")
            response_cost = float(response["cost"])
            if not math.isfinite(response_cost) or response_cost < 0:
                raise RuntimeError("metered pass stopped: UNKNOWN invalid response cost")
            actual_spend += response_cost
            if actual_spend > budget_usd:
                raise RuntimeError("metered pass exceeded --budget-usd on actual cumulative spend")
            if response.get("error"):
                run_rows.append({"ok": False, "cost_usd": response_cost, "reason": response.get("error")})
                continue
            ok, _salvaged, reason = check_item(response.get("text"), sample.schema) if sample.schema else (True, False, "")
            run_rows.append({"ok": ok, "cost_usd": response_cost, "reason": reason})
        outcomes = [row["ok"] for row in run_rows]
        status = STATUS_PASS if outcomes and all(outcomes) else STATUS_FAIL
        results.append({"cell": cell, "status": status, "stable": len(set(outcomes)) == 1, "runs": run_rows})
    return {"estimate": estimate, "actual_api_usd": actual_spend, "results": results}



def usage_bank_json_value(value):
    """Convert bank results to portable JSON values for capability surfaces."""
    if is_dataclass(value):
        return usage_bank_json_value(asdict(value))
    if isinstance(value, dict):
        return {key: usage_bank_json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [usage_bank_json_value(item) for item in value]
    return value


def usage_bank_estimate_freshness_basis(estimate):
    """Compare all estimate fields except declared environment context."""
    value = usage_bank_json_value(estimate)
    if not isinstance(value, dict):
        return value
    return {key: item for key, item in value.items() if key not in USAGE_BANK_ESTIMATE_CONTEXT_FIELDS}


def usage_bank_measurement(action="estimate", estimate_receipt=None, budget_usd=None,
                           stability_runs=DEFAULT_STABILITY_RUNS, cell_limit=None):
    """Estimate, replay retained outputs, or execute using a prior matching estimate."""
    samples = read_complete_usage_bank_samples()
    if action == "estimate":
        result = estimate_usage_bank(samples, stability_runs)
    elif action == "replay":
        result = replay_usage_bank(samples, cell_limit)
    elif action == "execute":
        if estimate_receipt is None:
            raise RuntimeError("metered pass refused: separate estimate receipt required")
        result = execute_usage_bank_metered(samples, estimate_receipt, execute=True,
                                           budget_usd=budget_usd, stability_runs=stability_runs)
    else:
        raise ValueError("action must be estimate, replay, or execute")
    return usage_bank_json_value(result)
