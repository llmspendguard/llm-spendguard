"""Health reads only the decisive end of an unarchived snapshot journal."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)

import json
import tempfile
from pathlib import Path
from unittest.mock import patch

from spendguard.platform import snapshot_event_journal
from spendguard.platform.full_snapshot_retention import snapshot_retention_deferral_health

JOURNAL_TEST_RECORDS = 4096
JOURNAL_TEST_MAX_READ_BYTES = 32768


def test_snapshot_health_reads_only_journal_tail():
    with tempfile.TemporaryDirectory() as directory:
        status = Path(directory) / "background_maintenance_status.json"
        journal = status.with_name(status.name + snapshot_event_journal.SNAPSHOT_EVENT_SUFFIX)
        event = {"name": "full_snapshot_retention", "result": {"status": "complete"}, "error": None}
        journal.write_bytes((json.dumps(event) + "\n").encode() * JOURNAL_TEST_RECORDS)
        original_open = Path.open
        reads = []

        def counting_open(path, *args, **kwargs):
            stream = original_open(path, *args, **kwargs)
            if path == journal and args and args[0] == "rb":
                original_read = stream.read

                def counting_read(*read_args):
                    data = original_read(*read_args)
                    reads.append(len(data))
                    return data

                stream.read = counting_read
            return stream

        with patch.object(Path, "open", counting_open), patch("spendguard.store.configuration.home_dir", return_value=Path(directory)):
            result = snapshot_retention_deferral_health(0)
        assert result is None
        assert sum(reads) <= JOURNAL_TEST_MAX_READ_BYTES, (sum(reads), journal.stat().st_size)


if __name__ == "__main__":
    test_snapshot_health_reads_only_journal_tail()
