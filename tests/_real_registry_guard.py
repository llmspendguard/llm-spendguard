"""Reject registry writes that bypass a test process's isolated state home."""
from pathlib import Path

from spendguard.config import DEFAULT_SPENDGUARD_HOME

FLEET_REGISTRY_FILENAMES = ("fleet.db", "fleet.db-wal", "fleet.db-shm")


def assert_no_home_fleet_registry(scratch_home):
    registry_home = Path(scratch_home) / DEFAULT_SPENDGUARD_HOME.name
    found = [str(registry_home / name) for name in FLEET_REGISTRY_FILENAMES
             if (registry_home / name).exists()]
    if found:
        raise AssertionError(f"test wrote fleet registry outside SPENDGUARD_HOME: {found}")
