"""Malformed curated model records must not hide the served-model catalog."""
import contextlib
import io
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)

from spendguard import config, model_catalog, saas  # noqa: E402
from spendguard.store.reference_data import catalog  # noqa: E402

INVALID_RECORD_ID = "fixture/invalid"
VALID_RECORD_ID = "fixture/valid"
INVALID_FIELD = "notes"


def _run_catalog_invalid_record_isolation():
    invalid = {"id": INVALID_RECORD_ID, "provider": "fixture", INVALID_FIELD: "authored note"}
    valid = {"id": VALID_RECORD_ID, "provider": "fixture"}
    with TemporaryDirectory(prefix=__name__) as temporary:
        with patch.object(config, "HOME", Path(temporary)):
            messages = io.StringIO()
            with patch.object(saas, "_request", return_value={"models": {INVALID_RECORD_ID: invalid,
                                                                         VALID_RECORD_ID: valid}}):
                with contextlib.redirect_stderr(messages):
                    assert saas.sync_catalog_overlay() == 1
            assert VALID_RECORD_ID in model_catalog.all_records()
            assert INVALID_RECORD_ID not in model_catalog.all_records()
            assert INVALID_RECORD_ID in messages.getvalue() and INVALID_FIELD in messages.getvalue()
            assert "curated" in messages.getvalue()
            target = Path(model_catalog.catalog_authoring_path())
            target.write_text('{"models": {"' + INVALID_RECORD_ID + '": {"id": "' + INVALID_RECORD_ID
                              + '", "provider": "fixture", "notes": "authored note"}}}')
            messages = io.StringIO()
            with patch.object(catalog, "pull_live_catalog", return_value=(1, 1, {})), \
                 patch.object(catalog, "_load_catalog", return_value={"models": {"fixture": [VALID_RECORD_ID]}}), \
                 patch.object(saas, "_request", return_value={"models": {VALID_RECORD_ID: valid}}), \
                 contextlib.redirect_stdout(io.StringIO()) as output, contextlib.redirect_stderr(messages):
                assert catalog.main() != 0
            assert VALID_RECORD_ID in output.getvalue()
            assert str(target) in messages.getvalue() and INVALID_RECORD_ID in messages.getvalue()
            assert INVALID_FIELD in messages.getvalue()
            assert VALID_RECORD_ID in model_catalog.all_records()


def _run_catalog_curated_fact_ownership():
    measured = {"value": 100, "source": "measured: live bisection"}
    original = {"id": VALID_RECORD_ID, "provider": "fixture", "as_of": "2026-01-01",
                "price": {"in_": 1, "source": "fixture-source", "verified": "2026-01-01"},
                "capabilities": {"embed_max_batch": measured}}
    update = {"id": VALID_RECORD_ID, "provider": "fixture", "as_of": "2026-02-01",
              "price": {"in_": 2, "source": "fixture-source"}, "aliases": ["fixture-alias"]}
    conflicting = {"id": VALID_RECORD_ID, "provider": "fixture", "as_of": "2026-02-01",
                   "capabilities": {"embed_max_batch": {"value": 200, "source": "server"}}}
    with TemporaryDirectory(prefix=__name__) as temporary, patch.object(config, "HOME", Path(temporary)):
        import json
        Path(model_catalog.catalog_authoring_path()).write_text(json.dumps({"models": {VALID_RECORD_ID: original}}))
        with patch.object(saas, "_request", return_value={"models": {VALID_RECORD_ID: update}}):
            assert saas.sync_catalog_overlay() == 1
        updated = model_catalog.model_record(VALID_RECORD_ID)
        assert updated["capabilities"]["embed_max_batch"] == measured
        assert updated["price"]["verified"] == original["price"]["verified"]
        assert updated["price"]["in_"] == original["price"]["in_"]
        assert updated["aliases"] == update["aliases"]
        assert updated["as_of"] == update["as_of"]
        messages = io.StringIO()
        with patch.object(saas, "_request", return_value={"models": {VALID_RECORD_ID: conflicting}}), \
             contextlib.redirect_stderr(messages):
            assert saas.sync_catalog_overlay() == 0
        record = model_catalog.model_record(VALID_RECORD_ID)
        assert record["capabilities"]["embed_max_batch"] == measured
        assert record["as_of"] == update["as_of"]
        assert VALID_RECORD_ID in messages.getvalue() and "embed_max_batch" in messages.getvalue()


if __name__ == "__main__":
    _run_catalog_invalid_record_isolation()
    _run_catalog_curated_fact_ownership()
    print("PASS catalog invalid record isolation")
