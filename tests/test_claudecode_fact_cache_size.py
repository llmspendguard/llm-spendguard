"""Bound storage for a generated workload with assistant and non-assistant records."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-fact-size-")

import json
import os
import sqlite3
import tempfile
import uuid

from spendguard.generate.spend_capture import claudecode

FACT_SIZE_FILE_COUNT = 100
FACT_SIZE_ROWS_PER_FILE = 100
FACT_SIZE_MAX_BYTES_PER_ROW = 110
FACT_SIZE_MODEL = "claude-sonnet-4-5-20250929"
FACT_SIZE_DAY = "2026-12-20"


def test_session_fact_cache_size_per_generated_message():
    with tempfile.TemporaryDirectory() as root:
        db_path = os.path.join(root, "facts.sqlite")
        db = sqlite3.connect(db_path)
        try:
            claudecode._session_fact_tables(db)
            for file_index in range(FACT_SIZE_FILE_COUNT):
                path = os.path.join(root, "generated-project-with-a-representative-long-name",
                                    f"{uuid.uuid4()}.jsonl")
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "w") as transcript:
                    for position in range(FACT_SIZE_ROWS_PER_FILE):
                        assistant = position % 2 == 0
                        usage = {"input_tokens": 3, "output_tokens": 100,
                                 "cache_creation_input_tokens": 500, "cache_read_input_tokens": 12000,
                                 "service_tier": "standard", "cache_creation": {
                                     "ephemeral_5m_input_tokens": 500, "ephemeral_1h_input_tokens": 0}} if assistant else {}
                        message = {"id": f"msg_{file_index:08x}{position:016x}" if assistant else None,
                                   "model": FACT_SIZE_MODEL if assistant else None, "usage": usage}
                        if position % 10 == 0:
                            message["content"] = [{"type": "tool_use", "name": "Bash", "input": {}}]
                        transcript.write(json.dumps({"timestamp": FACT_SIZE_DAY, "message": message}) + "\n")
                claudecode._scan_session_fact_file(db, path, os.stat(path), None, None, file_index,
                                                   FACT_SIZE_FILE_COUNT, [0])
            db.commit()
            bytes_per_message = os.path.getsize(db_path) / (FACT_SIZE_FILE_COUNT * FACT_SIZE_ROWS_PER_FILE)
            print(f"generated session fact cache: {bytes_per_message:.2f} bytes/message")
            assert bytes_per_message < FACT_SIZE_MAX_BYTES_PER_ROW
        finally:
            db.close()


def test_session_fact_cache_keeps_every_usage_field_that_pricing_reads():
    """A usage field that pricing starts to read must be stored too, or cached sessions are undercounted."""
    fields_read = set()

    class RecordingUsage(dict):
        def get(self, key, default=None):
            fields_read.add(key)
            return super().get(key, default)

        def __getitem__(self, key):
            fields_read.add(key)
            return super().__getitem__(key)

    claudecode._row_cost(FACT_SIZE_MODEL, RecordingUsage({key: 1 for key in claudecode.SESSION_FACT_USAGE_FIELDS}))
    assert fields_read, "pricing read no usage field"
    assert fields_read <= set(claudecode.SESSION_FACT_USAGE_FIELDS), fields_read


if __name__ == "__main__":
    test_session_fact_cache_size_per_generated_message()
    test_session_fact_cache_keeps_every_usage_field_that_pricing_reads()
