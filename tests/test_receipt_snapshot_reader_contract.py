"""The render reader consumes only the independently serialized snapshot."""
import json
import tempfile
from pathlib import Path
from unittest.mock import patch

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-receipt-snapshot-reader-")

from spendguard.analyze.spend_reporting import receipt_snapshot_reader as reader  # noqa: E402


def test_receipt_snapshot_reader_bounded_and_refresh_visible():
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "cache.json"
        snapshot = {"as_of": "first", "cost": 12}
        path.write_text('{"render_snapshot":' + json.dumps(snapshot) + ',\n"history":' + json.dumps([0] * 10000) + '}')
        reader._decode_receipt_snapshot.cache_clear()
        with patch.object(reader.json, "loads", wraps=json.loads) as loads:
            assert reader.read_receipt_render_snapshot(path) == snapshot
            assert reader.read_receipt_render_snapshot(path) == snapshot
            assert loads.call_count == 1
            snapshot["as_of"] = "second refresh"
            path.write_text('{"render_snapshot":' + json.dumps(snapshot) + ',\n"history":[]}')
            assert reader.read_receipt_render_snapshot(path) == snapshot
            assert loads.call_count == 2
        path.write_text('{"history":' + json.dumps([0] * 10000) + '}')
        with patch.object(reader.json, "loads", side_effect=AssertionError("legacy cache parsed")):
            assert reader.read_receipt_render_snapshot(path) is None


if __name__ == "__main__":
    test_receipt_snapshot_reader_bounded_and_refresh_visible()
