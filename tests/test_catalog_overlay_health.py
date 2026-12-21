"""The local catalog audit names overlay omissions and contradictions without changing either layer."""
import contextlib
import io
import json
from unittest.mock import patch

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="spendguard-overlay-health-")

from spendguard import model_catalog, sync_capabilities  # noqa: E402


def test_catalog_health_layers_are_detached_parsed_records():
    documents = ({"models": {"sample": {"vision": True}}}, {"models": {"sample": {"vision": None}}}, None)
    layers = tuple(json.dumps(document).encode() if document else None for document in documents)
    with patch.object(model_catalog, "_catalog_layered_bytes", return_value=layers):
        floor, synced, local = model_catalog.catalog_health_layers()
        assert floor["sample"]["vision"] is True
        assert synced["sample"]["vision"] is None
        assert local == {}
        floor["sample"]["vision"] = False
        assert model_catalog.catalog_health_layers()[0]["sample"]["vision"] is True


def test_catalog_overlay_health_reports_each_sourced_conflict():
    seed = {"models": {"sample": {"context_window": {"value": 100, "source": "publisher"},
                                    "price": {"in": 2, "source": "publisher"},
                                    "successor": {"id": "next", "source": "publisher"},
                                    "capabilities": {"vision": {"value": True, "source": "publisher"}}}}}
    overlay = {"models": {"sample": {"context_window": None,
                                       "price": {"in": 3, "source": "other"}}}}
    layers = tuple(json.dumps(document).encode() if document else None for document in (seed, overlay, None))
    with patch.object(model_catalog, "_catalog_layered_bytes", return_value=layers), \
         patch.object(sync_capabilities, "_fetch_server_catalog", return_value={}), \
         patch.object(sync_capabilities, "_litellm_record", return_value=None):
        report = sync_capabilities.audit_catalog_completeness()
        conflicts = report["overlay_conflicts"]
        assert conflicts["count"] == 4
        assert {(item["model"], item["field"], item["kind"]) for item in conflicts["fields"]} == {
            ("sample", "context_window", "unknown"), ("sample", "price", "contradiction"),
            ("sample", "successor", "absent"), ("sample", "capabilities.vision", "absent")}
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            sync_capabilities.cmd(["--audit"])
        assert "4" in output.getvalue() and "sample" in output.getvalue() and "context_window" in output.getvalue()


if __name__ == "__main__":
    test_catalog_health_layers_are_detached_parsed_records()
    test_catalog_overlay_health_reports_each_sourced_conflict()
    print("PASS")
