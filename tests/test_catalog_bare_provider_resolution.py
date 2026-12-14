"""Exact catalogue IDs determine their provider before prefix fallbacks."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix='sg-test-catalog-bare-provider-resolution-')
from spendguard.generate.execution.providers import provider_for
from spendguard.store.reference_data.model_catalog import all_records


def test_catalog_bare_provider_resolution():
    for model_id, record in all_records().items():
        assert provider_for(model_id) == record["provider"], model_id


if __name__ == "__main__":
    test_catalog_bare_provider_resolution()
    print("PASS: catalogue IDs resolve to their recorded providers")
