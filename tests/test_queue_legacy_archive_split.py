"""Legacy queue archives are split, resumed, and verified before removal."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-legacy-queue-split-")

import gzip
import json
import tempfile
from pathlib import Path

from spendguard.manage.token_operations import lane_queue

TEST_BOUND_BYTES = 96
TEST_ROW_COUNT = 7


def verify_legacy_queue_archive_split_resume():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        lane_queue.config.HOME = root
        lane_queue.QUEUE_ACTIVE_ARCHIVE_MAX_BYTES = TEST_BOUND_BYTES
        archive = root / lane_queue.QUEUE_ARCHIVE_FILENAME
        records = [{"id": row, "state": "done", "task": "x" * 20} for row in range(TEST_ROW_COUNT)]
        original = b"".join((json.dumps(record) + "\n").encode() for record in records)
        archive.write_bytes(original)
        first = lane_queue.maintain_queue_archive_index_batch(str(archive))
        assert first["state"] == "legacy_split"
        assert archive.exists()
        segments = lane_queue._queue_archive_segment_paths(str(archive))
        assert len(segments) == 1
        first_segment = Path(segments[0])
        original_segment = first_segment.read_bytes()
        second = lane_queue.maintain_queue_archive_index_batch(str(archive))
        assert second["state"] == "legacy_split"
        assert first_segment.read_bytes() == original_segment
        assert archive.exists()
        while lane_queue.maintain_queue_archive_index_batch(str(archive))["state"] == "legacy_split":
            pass
        assert not archive.exists()
        recovered = b"".join(gzip.open(segment, "rb").read()
                             for segment in lane_queue._queue_archive_segment_paths(str(archive)))
        assert recovered == original
        while True:
            result = lane_queue.maintain_queue_archive_index_batch(str(archive))
            if result["state"] == "complete":
                break
        last_segment = Path(lane_queue._queue_archive_segment_paths(str(archive))[-1]).name
        assert result["cursor"] == last_segment
        assert lane_queue.maintain_queue_archive_index_batch(str(archive))["cursor"] == last_segment
        assert lane_queue._queue_archive_index_lookup(str(archive), records[-1]["id"])[0]


def verify_legacy_queue_archive_rejects_corruption():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        lane_queue.config.HOME = root
        lane_queue.QUEUE_ACTIVE_ARCHIVE_MAX_BYTES = TEST_BOUND_BYTES
        archive = root / lane_queue.QUEUE_ARCHIVE_FILENAME
        archive.write_bytes(b"".join((json.dumps({"id": row, "task": "x" * 20}) + "\n").encode()
                                     for row in range(TEST_ROW_COUNT)))
        while True:
            outcome = lane_queue.maintain_queue_archive_index_batch(str(archive))
            if outcome.get("cursor") == archive.stat().st_size:
                break
        first = Path(lane_queue._queue_archive_segment_paths(str(archive))[0])
        first.write_bytes(gzip.compress(b"corrupt"))
        try:
            lane_queue.maintain_queue_archive_index_batch(str(archive))
        except OSError as error:
            assert "verification failed" in str(error)
        else:
            raise AssertionError("corrupt split segment was accepted")
        assert archive.exists()
        assert not lane_queue._queue_archive_index_path(str(archive)).exists()


if __name__ == "__main__":
    verify_legacy_queue_archive_split_resume()
    verify_legacy_queue_archive_rejects_corruption()
    print("legacy queue archive split: PASS")
