"""The cache snapshot is independently readable without losing other JSON data."""
import json
import tempfile
from pathlib import Path

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-receipt-snapshot-json-")

from spendguard.store.configuration.config_store import update_json  # noqa: E402


def test_receipt_snapshot_first_line_and_roundtrip():
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "cache.json"
        path.write_text(json.dumps({"history": {"retained": [1, 2]}}))
        snapshot = {"as_of": "2026-01-01T00:00:00Z", "totals": {"api": 3}}
        update_json(path, lambda data: data.update(render_snapshot=snapshot),
                    first_line_key="render_snapshot", keep_backups=0)
        with path.open() as stream:
            first_line = stream.readline()
        assert first_line.startswith('{"render_snapshot":')
        assert json.loads(first_line.removesuffix(',\n') + '}')["render_snapshot"] == snapshot
        assert json.loads(path.read_text()) == {"render_snapshot": snapshot, "history": {"retained": [1, 2]}}
        update_json(path, lambda data: data["history"].update(extra=True),
                    first_line_key="render_snapshot", keep_backups=0)
        result = json.loads(path.read_text())
        assert result["render_snapshot"] == snapshot
        assert result["history"] == {"retained": [1, 2], "extra": True}
        assert path.read_text().splitlines()[0] == first_line.rstrip('\n')


if __name__ == "__main__":
    test_receipt_snapshot_first_line_and_roundtrip()
