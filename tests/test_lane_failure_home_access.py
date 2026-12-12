"""Refuse accesses to cached ambient homes across every pinned lane cell."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-lane-failure-home-access-")
import contextlib
import io
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

from lane_failure_categorical_model import cache_lane_failure_fixture_model_facts
from lane_failure_reference_text import read_lane_failure_reference
from lane_failure_numeric_matrix import observe_lane_failure_numeric_matrix
from test_lane_failure_categorical_table import LANE_SUITE_FIXTURE
from test_lane_failure_decision_grid import observe_lane_failure_cell


def verify_lane_failure_cached_home_never_accessed():
    from spendguard import config
    from spendguard.store.configuration import config_store, ledger_connection, provider_keys
    from spendguard.store.reference_data import catalog, model_catalog

    suite = read_lane_failure_reference(LANE_SUITE_FIXTURE)
    with tempfile.TemporaryDirectory(prefix="spendguard-agent-home-audit-") as directory:
        forbidden = Path(directory) / "ambient-home"
        forbidden.mkdir()
        attempts = []
        active = [True]

        def audit_lane_failure_home(event, args):
            if not active[0] or event not in {"open", "sqlite3.connect", "os.listdir", "os.scandir"}:
                return
            path = args[0]
            if not isinstance(path, (str, bytes, os.PathLike)):
                return
            candidate = Path(os.fsdecode(path)).absolute()
            if candidate == forbidden or forbidden in candidate.parents:
                attempts.append((event, str(candidate)))
                raise RuntimeError("lane fixture attempted ambient home access")

        sys.addaudithook(audit_lane_failure_home)
        try:
            with (patch.object(config, "HOME", forbidden),
                  patch.object(config_store, "HOME", forbidden),
                  patch.object(ledger_connection, "HOME", forbidden),
                  patch.object(provider_keys, "HOME", forbidden),
                  patch.object(provider_keys, "KEYS_ENV", forbidden / provider_keys.KEYS_ENV.name),
                  patch.object(model_catalog, "_resolve_catalog_home", lambda: forbidden),
                  patch.object(catalog, "CATALOG_CACHE", str(forbidden / Path(catalog.CATALOG_CACHE).name)),
                  cache_lane_failure_fixture_model_facts(),
                  contextlib.redirect_stderr(io.StringIO())):
                for row in suite["rows"]:
                    observe_lane_failure_cell(**row["cell"])
                observe_lane_failure_numeric_matrix(observe_lane_failure_cell, suite["header"]["defaults"])
        finally:
            active[0] = False
        assert not attempts, f"Lane fixture attempted ambient home access: {attempts}"


if __name__ == "__main__":
    verify_lane_failure_cached_home_never_accessed()
    print("PASS: all lane suite and numeric cells refuse cached ambient home access")
