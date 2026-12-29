"""Offline regression for capability sync preserving independently authored facts."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-capability-sync-provenance-pin-")
import copy
import contextlib
import io
import json

import pytest

from spendguard.store.reference_data import model_catalog, sync_capabilities

PIN_MODEL = "fixture-embedding"
PIN_DATE = "2026-11-14"
PIN_MEASURED = {"value": 100, "source": "measured: live bisection"}
PIN_CONTEXT = {"value": 8191, "source": "litellm", "verified": PIN_DATE}
PIN_PRICE = {"in_": 1.0, "out": 0.0, "source": "authored", "verified": PIN_DATE,
             "batch_state": {"state": "not_stated", "source": "authored", "verified": PIN_DATE}}
PIN_DOCUMENT = {"models": {PIN_MODEL: {
    "id": PIN_MODEL, "provider": "fixture", "as_of": PIN_DATE,
    "context_window": PIN_CONTEXT, "price": PIN_PRICE,
    "capabilities": {"response_schema": False, "function_calling": True,
                     "embed_max_batch": PIN_MEASURED},
}}}
PIN_UPSTREAM = {"supports_response_schema": True, "mode": "embedding", "max_input_tokens": 9000}


def test_overlay_owner_updates_aliases():
    row = {"id": PIN_MODEL, "aliases": ["old"]}
    merged = model_catalog.merge_curated_sourced_facts(row, {"aliases": ["old", "new"]}, PIN_MODEL)
    assert merged["aliases"] == ["old", "new"]


def test_missing_fact_requires_declared_owner(capsys):
    merged = model_catalog.merge_curated_sourced_facts({"id": PIN_MODEL}, {"vision": True}, PIN_MODEL)
    assert "vision" not in merged
    assert "owner=litellm, incoming=server" in capsys.readouterr().err


def test_incoming_source_cannot_impersonate_fact_owner(capsys):
    row = {"id": PIN_MODEL, "context_window": PIN_MEASURED}
    incoming = {"context_window": {**PIN_MEASURED, "value": 200}}
    merged = model_catalog.merge_curated_sourced_facts(row, incoming, PIN_MODEL)
    assert merged == row
    assert "incoming=server" in capsys.readouterr().err


def test_null_limit_keeps_provenance():
    row = {"id": PIN_MODEL, "context_window": {"value": None, "source": "litellm", "verified": PIN_DATE}}
    model_catalog.merge_row_updates(row, {"context_window": {"value": 9000, "source": "litellm"}}, upstream="litellm")
    assert row["context_window"] == {"value": 9000, "source": "litellm", "verified": PIN_DATE}


def test_conflict_does_not_block_other_fact(capsys):
    row = copy.deepcopy(PIN_DOCUMENT["models"][PIN_MODEL])
    model_catalog.merge_row_updates(row, {"capabilities": {"embed_max_batch": 1, "response_schema": True}},
                                    today="2026-11-15", upstream="litellm")
    assert row["capabilities"]["embed_max_batch"] == PIN_MEASURED
    assert row["capabilities"]["response_schema"] is True
    assert row["as_of"] == "2026-11-15"
    assert PIN_MODEL in capsys.readouterr().err


def test_invalid_existing_record_does_not_block_valid_sync(tmp_path, monkeypatch):
    from spendguard import config, saas
    from spendguard.store.reference_data import catalog
    monkeypatch.setattr(config, "HOME", tmp_path)
    invalid = {"id": "invalid", "provider": "fixture", "notes": "cannot render"}
    valid = {"id": "valid", "provider": "fixture"}
    (tmp_path / model_catalog.CATALOG_OVERLAY_FILENAME).write_text(json.dumps({"models": {"invalid": invalid}}))
    monkeypatch.setattr(saas, "_request", lambda *a, **k: {"models": {"valid": valid}})
    monkeypatch.setattr(catalog, "pull_live_catalog", lambda: (1, 1, {}))
    monkeypatch.setattr(catalog, "_load_catalog", lambda: {"models": {}})
    errors = io.StringIO()
    with contextlib.redirect_stderr(errors):
        assert catalog.main() != 0
    assert model_catalog.model_record("valid").items() >= valid.items()
    assert "invalid" in errors.getvalue()


def test_shipped_gemini_refuses_only_measured_fact(tmp_path, monkeypatch, capsys):
    from spendguard import config, saas
    monkeypatch.setattr(config, "HOME", tmp_path)
    original = model_catalog.model_record("gemini-embedding-001")
    incoming = {"id": original["id"], "provider": original["provider"], "aliases": ["fixture-alias"],
                "capabilities": {"embed_max_batch": {"value": 222}}}
    monkeypatch.setattr(saas, "_request", lambda *a, **k: {"models": {original["id"]: incoming}})
    assert saas.sync_catalog_overlay() == 1
    actual = model_catalog.model_record(original["id"])
    assert actual["capabilities"]["embed_max_batch"] == original["capabilities"]["embed_max_batch"]
    assert actual["aliases"] == incoming["aliases"]
    assert "embed_max_batch" in capsys.readouterr().err


def test_capability_sync_preserves_other_sources(tmp_path, monkeypatch):
    with model_catalog.catalog_authoring_workspace(tmp_path, document=PIN_DOCUMENT):
        monkeypatch.setattr(sync_capabilities, "_fetch_server_catalog", lambda: {})
        monkeypatch.setattr(sync_capabilities, "_litellm_record", lambda *args: copy.deepcopy(PIN_UPSTREAM))
        overlay = copy.deepcopy(PIN_DOCUMENT["models"])
        overlay[PIN_MODEL]["context_window"] = None
        monkeypatch.setattr(model_catalog, "all_records", lambda: overlay)
        sync_capabilities.sync_capabilities()
        row = model_catalog.catalog_seed_document()["models"][PIN_MODEL]
        observed = {
            "upstream changed": row["capabilities"].get("response_schema"),
            "upstream dropped": row["capabilities"].get("function_calling"),
            "measured": row["capabilities"].get("embed_max_batch"),
            "verified": row["context_window"].get("verified"),
            "hand authored": row.get("price"),
        }
        print("pin observations:", observed)
        assert observed == {"upstream changed": True, "upstream dropped": True,
                            "measured": PIN_MEASURED, "verified": PIN_DATE,
                            "hand authored": PIN_PRICE}
        assert sync_capabilities.sync_capabilities()["changed"] == 0
        assert model_catalog.catalog_seed_document()["models"][PIN_MODEL]["as_of"] == row["as_of"]


def test_capability_sync_keeps_upstream_fact_metadata():
    row = copy.deepcopy(PIN_DOCUMENT["models"][PIN_MODEL])
    row["capabilities"]["response_schema"] = {"value": False, "source": "litellm", "verified": PIN_DATE}
    model_catalog.merge_row_updates(row, {"capabilities": {"response_schema": True}}, upstream="litellm")
    assert row["capabilities"]["response_schema"] == {"value": True, "source": "litellm", "verified": PIN_DATE}


def test_capability_sync_refuses_sourced_collision(capsys):
    row = copy.deepcopy(PIN_DOCUMENT["models"][PIN_MODEL])
    model_catalog.merge_row_updates(row, {"capabilities": {"embed_max_batch": 1}}, upstream="litellm")
    assert row == PIN_DOCUMENT["models"][PIN_MODEL]
    assert "fixture-embedding: capabilities.embed_max_batch" in capsys.readouterr().err


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "--noconftest", "-o", "addopts=", "-q", "-s", "--tb=short"]))
