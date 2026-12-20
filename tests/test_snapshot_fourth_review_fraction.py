"""Fractional snapshot deferral ages remain fractional."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix=__name__)
import datetime
from unittest.mock import patch
from spendguard.platform import full_snapshot_retention as retention


def test_snapshot_fractional_deferral_age():
    start = datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc)
    status = {"latest": {"full_snapshot_retention": {"result": {"status": "deferred", "deferral_count": 1,
                                                                    "deferral_started_at": start.isoformat()}}}}
    with patch.object(retention, "read_snapshot_maintenance_status", return_value=status), \
            patch("spendguard.store.configuration.config_store._cfg_get", side_effect=lambda _section, key, _default: 0.5 if key == "full_snapshot_deferral_age_limit_seconds" else None):
        assert retention.snapshot_retention_deferral_health(start.timestamp() + 0.25)["status"] == "OBSERVED"
        assert retention.snapshot_retention_deferral_health(start.timestamp() + 0.5)["status"] == "RED"


if __name__ == "__main__":
    test_snapshot_fractional_deferral_age()
