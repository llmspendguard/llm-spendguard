"""The reviewed importer must reject source rates it cannot write."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)

import sys
from pathlib import Path


CATALOG_IMPORTER_DIRECTORY = Path(__file__).resolve().parents[1] / "scripts"
CATALOG_AUDIT_MODEL = "audit-model"
CATALOG_AUDIT_INPUT = 2.0
CATALOG_AUDIT_CACHE_READ = 0.2
CATALOG_AUDIT_IMPLICIT_CACHE_READ = 0.4


def test_catalog_importer_reports_unreached_reviewed_price_rates():
    sys.path.insert(0, str(CATALOG_IMPORTER_DIRECTORY))
    try:
        from catalog_load_official_facts import (catalog_assert_declared_rates_reached_card,
                                                 catalog_reviewed_price_dict_rates)
    finally:
        sys.path.remove(str(CATALOG_IMPORTER_DIRECTORY))
    declared = catalog_reviewed_price_dict_rates({
        "input": CATALOG_AUDIT_INPUT,
        "explicit_cache_read": CATALOG_AUDIT_CACHE_READ,
        "implicit_cached_input": CATALOG_AUDIT_IMPLICIT_CACHE_READ,
    })
    assert declared == {"in_": CATALOG_AUDIT_INPUT,
                        "cached_in": CATALOG_AUDIT_CACHE_READ}
    try:
        catalog_assert_declared_rates_reached_card(
            CATALOG_AUDIT_MODEL, declared, {"in_": CATALOG_AUDIT_INPUT}, "reviewed price")
    except ValueError as error:
        assert "cached_in" in str(error)
    else:
        raise AssertionError("The importer accepted a source cache price it omitted")


if __name__ == "__main__":
    test_catalog_importer_reports_unreached_reviewed_price_rates()
