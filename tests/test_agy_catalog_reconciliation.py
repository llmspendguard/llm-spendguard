"""The subscription listing reconciles prior lane evidence without live calls."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-agy-catalog-reconcile-")

from unittest.mock import patch

from spendguard import catalog, lane_servability


def test_agy_catalog_listing_reconciles_and_preserves_marks():
    old = "gemini-3.8-flash"
    served = ["gemini-helium-high", "gemini-4-hydrogen-low"]
    lane_servability.audit_merge_lane_marks("gemini", [old], [])
    with patch.object(catalog.config, "api_key", return_value=""), \
         patch.object(catalog._execution_accessors, "resolve_model_ids", return_value=served):
        catalog.pull_live_catalog()
        assert set(catalog.lane_model_ids("gemini")) == set(served)
        assert set(catalog.lane_listing_model_ids("gemini")) == set(served)
        assert old in catalog.lane_unserved_ids("gemini")
        assert "gemini-3.8-flash-high" in catalog.lane_unserved_ids("gemini")
        with patch.object(catalog._execution_accessors, "resolve_model_ids", return_value=[]):
            catalog.pull_live_catalog()
        assert old in catalog.lane_unserved_ids("gemini")
        assert set(catalog.lane_model_ids("gemini")) == set(served)
        assert set(catalog.lane_listing_model_ids("gemini")) == set(served)
        with patch.object(catalog._execution_accessors, "resolve_model_ids", return_value=[old]):
            catalog.pull_live_catalog()
        assert old not in (catalog.lane_unserved_ids("gemini") or [])
        assert set(served).issubset(set(catalog.lane_unserved_ids("gemini")))


if __name__ == "__main__":
    test_agy_catalog_listing_reconciles_and_preserves_marks()
