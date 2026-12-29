"""Server sync must omit unknown fields rather than persist null facts."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-catalog-sync-unknown-")
from unittest.mock import patch

from spendguard.store.reference_data import catalog_price_authoring

SYNC_UNKNOWN_MODEL = "vendor/unknown-fields"
SYNC_UNKNOWN_PROVIDER = "vendor"
SYNC_UNKNOWN_BATCH_STATE = {"state": "not_stated", "source": "vendor", "verified": "2026-01-01"}


def test_synced_catalog_omits_unknown_fields():
    document = {"models": {}}
    incoming = {SYNC_UNKNOWN_MODEL: {"id": SYNC_UNKNOWN_MODEL, "provider": SYNC_UNKNOWN_PROVIDER,
                                    "context_window": None, "price": None, "vision": False,
                                    "capabilities": {"mode": "chat", "vision": None},
                                    "price_intervals": [{"in_": 1, "out": 2, "valid_until": None,
                                                         "batch_state": SYNC_UNKNOWN_BATCH_STATE}]}}

    def capture_catalog_sync(mutator, *, reason, layer="local"):
        mutator(document, incoming)

    with patch.object(catalog_price_authoring.model_catalog, "author_catalog_records", capture_catalog_sync):
        catalog_price_authoring.merge_synced_catalog_layer(incoming)
    record = document["models"][SYNC_UNKNOWN_MODEL]
    assert "context_window" not in record
    assert "price" not in record
    assert record["vision"] is False
    assert record["capabilities"] == {"mode": "chat"}
    assert record["price_intervals"] == [{"in_": 1, "out": 2,
                                           "batch_state": SYNC_UNKNOWN_BATCH_STATE}]
    assert incoming[SYNC_UNKNOWN_MODEL]["context_window"] is None


if __name__ == "__main__":
    test_synced_catalog_omits_unknown_fields()
    print("catalog sync unknown omission: PASS")
