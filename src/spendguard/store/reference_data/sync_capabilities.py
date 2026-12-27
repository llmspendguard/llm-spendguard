"""Sync per-model CAPABILITIES from LiteLLM's community catalog through the catalog gateway — the GROUND-TRUTH source for
"does this model accept images / enforce a response schema / call functions / …" plus the token upper bounds.

WHY LiteLLM and not a judge or a hand-list: capability is a verifiable FACT. An LLM judge cannot know models past its
training cutoff (it abstains on exactly the current-gen ids you need), and a hand-curated list silently drifts as
models ship. LiteLLM's `model_prices_and_context_window.json` is CI-updated per release (the SAME dataset sync.py
prices from), so `spendguard sync-capabilities` — also run by the daily price refresh — keeps the catalog current
with no guessing. Reads `litellm.model_cost`, matches a catalog model by its id then its metered_id, and records:
  · `vision` (supports_vision) — read by model_catalog.vision_capable + the best-value vision guard;
  · `capabilities` {response_schema, function_calling, pdf_input, prompt_caching, mode} — the rest of the profile;
  · fills `context_window` / `output_ceiling` (the upper bounds) from max_input/output_tokens ONLY when the catalog
    has none — a curated value is never overwritten.
A model LiteLLM does not cover is LEFT ABSENT (never a guessed flag → the vision guard conservatively keeps the
caller's model). $0 — a local dataset read (no LLM, no network of its own). The whole-file write goes through
model_catalog.author_catalog_records (atomic + backups), which regenerates and verifies the shipped floor.
"""

from ...capability_cli_parsing import add_registered_cli_argument
from . import reference_data_accessors as _reference_data_accessors
import argparse
import copy
import datetime
import sys

from ... import model_catalog

CAPABILITY_SYNC_AUTHOR_REASON = "sync capabilities + upper bounds from LiteLLM"
CAPABILITY_SYNC_SOURCE = "litellm"

# LiteLLM supports_* field → our short capabilities key. supports_vision is handled separately (top-level `vision`,
# what the guard reads). `mode` (chat/embedding/…) rides along as useful profile data.
_CAP_FIELDS = {
    "supports_response_schema": "response_schema",
    "supports_function_calling": "function_calling",
    "supports_pdf_input": "pdf_input",
    "supports_prompt_caching": "prompt_caching",
    "supports_parallel_function_calling": "parallel_function_calling",
    "supports_tool_choice": "tool_choice",
}


def _fetch_server_catalog():
    """The server's /v1/models catalog {model_id: row}, fetched ONCE by a caller (never per-model) and passed down.
    FAIL-OPEN but VISIBLE: when saas is UNCONFIGURED there is no authoritative source to miss, so {} is silent (local
    IS the source); when saas is CONFIGURED but the server is UNREACHABLE, that is a real miss of the org-authoritative,
    daily-fresh catalog — announced LOUD (never a silent swap to possibly-staler local metadata), then {} so the local
    cache still carries the run. NOT memoised (a transient outage never stales the source for the process's life); a
    deliberate spend/deadline stop propagates."""
    from ...egress import saas_accessors
    ok, _reason = saas_accessors.resolve_ready()
    if not ok:
        return {}                                      # no server configured → local is the source, not a fallback
    try:
        m = saas_accessors.resolve_fetch_models()
    except Exception as e:
        import spendguard.manage.admission.admission_accessors as _g
        if _g.resolve_is_deliberate_stop(e):
            raise
        m = None
    if not m:                                          # CONFIGURED but unreachable/empty → LOUD, then local carries it
        import sys as _s
        print("[spendguard] sync-capabilities: the org-authoritative server /v1/models was UNREACHABLE this run — "
              "falling back to the LOCAL LiteLLM cache (capabilities may be less fresh than the server's daily cron)",
              file=_s.stderr, flush=True)
        return {}
    return m


def _server_row_to_litellm(row):
    """Map a server /v1/models row → the litellm-shape record this module consumes: the row's `capabilities` already
    carry the supports_* keys, plus `mode` and the max_input/output upper bounds. Mechanical field mapping."""
    out = dict(row.get("capabilities") or {})
    if row.get("mode"):
        out["mode"] = row["mode"]
    for k in ("max_input_tokens", "max_output_tokens"):
        if isinstance(row.get(k), int):
            out[k] = row[k]
    return out


def _litellm_record(model_id, metered_id, server_cat=None):
    """Per-model {supports_*, mode, max_input_tokens, max_output_tokens} for a catalog model — try its id then its
    metered_id, across three sources in freshness order: (0) the ORG-AUTHORITATIVE server catalog `server_cat` (GET
    /v1/models, its daily cron keeps it current — the "first place to check"; the caller fetches it ONCE and passes it
    in); (1) the local DAILY-github cache (sync.CACHE `capabilities` + `context`, refreshed by `sync-prices`); (2) the
    INSTALLED litellm.model_cost (fresh only on a pip upgrade). Each tier is fail-open to the next; None when none
    covers it. Never raises."""
    cands = [x for x in (model_id, metered_id) if x]
    srv = server_cat or {}                             # 0) the org-authoritative, daily-fresh server catalog — FIRST
    for c in cands:
        if isinstance(srv.get(c), dict):
            return _server_row_to_litellm(srv[c])
    try:                                               # 1) the daily-github cache — merge capabilities + limits
        import json
        from . import sync as _sync
        with open(_sync.CACHE) as fh:
            cache = json.load(fh) or {}
        caps, ctx = cache.get("capabilities") or {}, cache.get("context") or {}
        for c in cands:
            if isinstance(caps.get(c), dict) or isinstance(ctx.get(c), dict):
                return {**(ctx.get(c) or {}), **(caps.get(c) or {})}
    except Exception:
        pass
    try:                                               # 2) fallback: the installed litellm package (caps+limits in one record)
        import litellm
        for c in cands:
            rec = litellm.model_cost.get(c)
            if isinstance(rec, dict):
                return rec
    except Exception:
        pass
    return None


def _updates_for(models):
    """Compute the capability updates for every catalog model LiteLLM covers, WITHOUT mutating `models`. Returns
    (updates {mid: {field: value}}, summary). A curated limit (context_window/output_ceiling already has a value) is
    never scheduled for overwrite; capabilities/vision reflect LiteLLM ground truth."""
    updates, covered, vis_t, vis_f, filled, uncovered = {}, [], [], [], [], []
    server_cat = _fetch_server_catalog()               # fetch the org-authoritative catalog ONCE, reuse across models
    for mid, rec in models.items():
        ll = _litellm_record(mid, rec.get("metered_id"), server_cat)
        if not ll:
            uncovered.append(mid)                          # LiteLLM does not cover it → leave absent (never guess), but
            continue                                       # NAMED (identifier-bearing) so a dropped model is auditable

        covered.append(mid)
        u = {}
        sv = ll.get("supports_vision")
        if isinstance(sv, bool):
            u["vision"] = sv
            (vis_t if sv else vis_f).append(mid)
        caps = {}
        for f, key in _CAP_FIELDS.items():
            v = ll.get(f)
            if isinstance(v, bool):
                caps[key] = v
        if ll.get("mode"):
            caps["mode"] = ll["mode"]
        if caps:
            u["capabilities"] = caps
        # Upper bounds: fill ONLY when the catalog carries no curated value (never overwrite a verified one).
        cw = (rec.get("context_window") or {}).get("value") if isinstance(rec.get("context_window"), dict) else rec.get("context_window")
        if cw is None and isinstance(ll.get("max_input_tokens"), int):
            u["context_window"] = {"value": ll["max_input_tokens"], "source": "litellm"}
            filled.append(mid + ":ctx")
        oc = (rec.get("output_ceiling") or {}).get("value") if isinstance(rec.get("output_ceiling"), dict) else rec.get("output_ceiling")
        if oc is None and isinstance(ll.get("max_output_tokens"), int):
            u["output_ceiling"] = {"value": ll["max_output_tokens"], "source": "litellm"}
            filled.append(mid + ":out")
        if u:
            updates[mid] = u
    summary = {"covered": len(covered), "uncovered": len(uncovered), "uncovered_ids": uncovered[:50],
               "vision_true": len(vis_t), "vision_false": len(vis_f), "filled_limits": len(filled)}
    return updates, summary


def catalog_overlay_conflict_report():
    """Report raw overlay omissions and disagreements against sourced shipped fields, without writing."""
    floor, synced, local = model_catalog.catalog_health_layers()
    conflicts = []
    provenance_keys = frozenset(("source", "verified", "as_of"))

    def fact_payload(value):
        if isinstance(value, dict):
            return {key: item for key, item in value.items() if key not in provenance_keys}
        return value

    missing = object()

    def inspect_overlay_fact(layer, identifier, field, shipped, overlay, inherited_source):
        sourced = inherited_source or (isinstance(shipped, dict) and
                                        any(shipped.get(key) for key in provenance_keys))
        # A sourced wrapper is one fact. Unsourced containers can contain independently sourced facts.
        if isinstance(shipped, dict) and shipped and not any(shipped.get(key) for key in provenance_keys):
            for key, value in shipped.items():
                child = overlay.get(key, missing) if isinstance(overlay, dict) else overlay
                inspect_overlay_fact(layer, identifier, f"{field}.{key}", value, child, sourced)
            return
        if shipped is None or not sourced:
            return
        if overlay is missing:
            kind = "absent"
        elif overlay is None:
            kind = "unknown"
        elif fact_payload(overlay) != fact_payload(shipped):
            kind = "contradiction"
        else:
            return
        conflicts.append({"layer": layer, "model": identifier, "field": field, "kind": kind})

    for layer, records in (("synced", synced), ("local", local)):
        for identifier, overlay in records.items():
            shipped = floor.get(identifier)
            if not isinstance(shipped, dict) or not isinstance(overlay, dict):
                continue
            sourced = any(shipped.get(key) for key in provenance_keys)
            for field, value in shipped.items():
                inspect_overlay_fact(layer, identifier, field, value, overlay.get(field, missing), sourced)
    counts = {kind: sum(item["kind"] == kind for item in conflicts)
              for kind in ("absent", "unknown", "contradiction")}
    return {"count": len(conflicts), "counts": counts, "fields": conflicts}


def audit_catalog_completeness():
    """COMPLETENESS report — is the catalog a full, current picture vs LiteLLM's daily-fresh list? Read-only, $0.
    Returns {catalog_n, covered, uncovered:[our models LiteLLM has no record for], no_vision:[our models with no
    vision verdict], discover:{provider:[LiteLLM ids of a provider we ALSO use that are NOT in our catalog]}}. The
    `discover` map surfaces newer models to consider adding (e.g. a provider shipped a successor) — matched by EXACT
    LiteLLM provider string against the providers our catalog already carries (an honest subset: a provider whose
    LiteLLM name differs from ours simply won't match, never a wrong guess)."""
    import json
    models = model_catalog.all_records()
    our_ids = set(models)
    our_provs = {m for r in models.values() if (m := r.get("provider"))}
    covered, uncovered, no_vision = [], [], []
    server_cat = _fetch_server_catalog()               # org-authoritative catalog ONCE (server-first, local fallback)
    for mid, rec in models.items():
        (covered if _litellm_record(mid, rec.get("metered_id"), server_cat) else uncovered).append(mid)
        if not isinstance(rec.get("vision"), bool):
            no_vision.append(mid)
    discover = {}
    try:
        from . import sync as _sync
        with open(_sync.CACHE) as fh:
            cache = json.load(fh) or {}
        ll_provs = cache.get("providers") or {}                # {litellm_id: provider}
        # a catalog id set that also covers metered_id spellings, so a match on either is not miscounted as "new"
        known = our_ids | {r.get("metered_id") for r in models.values() if r.get("metered_id")}
        for llid, prov in ll_provs.items():
            if prov in our_provs and llid not in known:
                discover.setdefault(prov, []).append(llid)
    except Exception:
        pass
    # Audit each effective card separately so a malformed vendor price cannot
    # hide missing rates on other models or turn the whole report into an error.
    return {"catalog_n": len(our_ids), "covered": len(covered), "uncovered": sorted(uncovered),
            "no_vision": sorted(no_vision), "discover": {p: sorted(v) for p, v in discover.items()},
            **model_catalog.catalog_optional_rate_audit(models),
            "overlay_conflicts": catalog_overlay_conflict_report()}


def sync_capabilities(dry_run=False):
    """Sync LiteLLM capabilities + upper bounds through the gateway for every covered model.

Return the summary; dry_run writes nothing. The gateway regenerates the seed and
SQLite floor together, verifies parity, and preserves a backup.
    """
    models = model_catalog.catalog_seed_document().get("models", {})
    updates, summary = _updates_for(models)
    run_date = datetime.datetime.now(datetime.timezone.utc).date()
    changed = model_catalog.merge_upstream_catalog_updates(copy.deepcopy(models), updates,
                                                           run_date, CAPABILITY_SYNC_SOURCE)
    summary["changed"] = changed
    summary["no_op"] = len(updates) - changed
    summary["dry_run"] = bool(dry_run)
    if dry_run or not updates:
        return summary

    def _merge_capability_updates(doc, snapshot):
        m = (doc or {}).get("models") or {}
        locked_updates, locked_summary = _updates_for(m)
        locked_changed = model_catalog.merge_upstream_catalog_updates(m, locked_updates,
                                                                  run_date, CAPABILITY_SYNC_SOURCE)
        summary.update(locked_summary, changed=locked_changed, no_op=len(locked_updates) - locked_changed)
        return doc

    model_catalog.author_catalog_records(_merge_capability_updates, reason=CAPABILITY_SYNC_AUTHOR_REASON, layer="seed")
    return summary


def cmd(argv=None):
    """`spendguard sync-capabilities` — refresh per-model capabilities (vision, response_schema, function_calling, …)
    and upper bounds from LiteLLM into the catalog. argv: optional list (default sys.argv[1:]); flags: --dry-run
    (report coverage, write nothing). Returns 0. Prints a one-line summary. LiteLLM-sourced, $0, no LLM."""
    a = argparse.ArgumentParser(prog="spendguard sync-capabilities")
    add_registered_cli_argument(a, 'sync-capabilities/sync_capabilities.cmd/a/--dry-run')
    add_registered_cli_argument(a, 'sync-capabilities/sync_capabilities.cmd/a/--audit')
    args = a.parse_args(sys.argv[1:] if argv is None else argv)
    if args.audit:
        r = audit_catalog_completeness()
        print(f"catalog completeness: {r['covered']}/{r['catalog_n']} models have LiteLLM capability data · "
              f"{len(r['uncovered'])} uncovered · {len(r['no_vision'])} with no vision verdict")
        conflicts = r["overlay_conflicts"]
        for field, identifiers in r["missing_rates"].items():
            print(f"  missing {field}: {', '.join(identifiers)}")
        # A malformed card is reported by identifier while other models keep
        # their completeness verdicts; the audit does not abort on that card.
        print(f"  unreadable prices: {r['unreadable_prices']}")
        print(f"  overlay vs sourced shipped fields: {conflicts['count']} differences {conflicts['counts']}")
        for conflict in conflicts["fields"]:
            print(f"    {conflict['layer']} {conflict['model']} {conflict['field']}: {conflict['kind']}")
        if r["uncovered"]:
            print(f"  uncovered (LiteLLM has no record — custom / too new; the vision guard stays conservative): {r['uncovered']}")
        disc = r["discover"]
        if disc:
            total = sum(len(v) for v in disc.values())
            print(f"  {total} LiteLLM model(s) of providers you already use are NOT in the catalog — consider adding:")
            for prov, ids in sorted(disc.items()):
                print(f"    {prov}: {', '.join(ids[:12])}{'  …(+%d)' % (len(ids) - 12) if len(ids) > 12 else ''}")
        return 0
    s = sync_capabilities(dry_run=args.dry_run)
    tag = "[DRY-RUN] " if s.get("dry_run") else ""
    print(f"sync-capabilities {tag}: LiteLLM covers {s['covered']}/{s['covered'] + s['uncovered']} catalog models · "
          f"vision true={s['vision_true']} false={s['vision_false']} · filled {s['filled_limits']} missing limit(s)"
          f" · changed={s['changed']} observed/no-op={s['no_op']}"
          f"{' (nothing written)' if s.get('dry_run') else ' → model_catalog.json'}")
    return 0


_reference_data_accessors.set_audit_catalog_completeness_resolver(
    lambda *args, **kwargs: audit_catalog_completeness(*args, **kwargs)
)
