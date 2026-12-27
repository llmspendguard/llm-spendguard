"""Resumable rebuilding of submission audit segment indexes."""
from contextlib import closing
import gzip
import os
from pathlib import Path
import sqlite3

from spendguard.platform.gate_audit_segment_index import gate_audit_lock
from spendguard.platform.submission_audit_record_encoding import (
    SUBMISSION_PACK_ACTIVE, SUBMISSION_PACK_INDEX, SUBMISSION_PACK_SEGMENT_BYTES,
    SUBMISSION_PACK_BUILDING, SUBMISSION_PACK_REQUIRED, _submission_pack_connect,
    _submission_pack_index_line,
)
from spendguard.store.configuration import sync_published_directory


def maintain_packed_submission_audit_index(home):
    """Rebuild one immutable segment per owner pass when the index is absent or corrupt."""
    from spendguard.generate.execution import SUBMISSION_AUDIT_DIRECTORY
    directory = Path(home) / SUBMISSION_AUDIT_DIRECTORY
    directory.mkdir(parents=True, exist_ok=True)
    index = directory / SUBMISSION_PACK_INDEX
    building = directory / SUBMISSION_PACK_BUILDING
    with gate_audit_lock(index):
        if not building.exists() and index.exists():
            try:
                with closing(sqlite3.connect(f"file:{index}?mode=ro", uri=True)) as connection:
                    if connection.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                        raise sqlite3.DatabaseError("index integrity check failed")
                    connection.execute("SELECT source, segment, ordinal FROM records LIMIT 1").fetchall()
                return {"complete": True, "indexed": 0}
            except sqlite3.DatabaseError:
                pass
        with closing(_submission_pack_connect(directory, building=True)) as connection, connection:
            indexed = {row[0] for row in connection.execute("SELECT segment FROM rebuild_segments")}
            pending = sorted(path for path in directory.glob("segment-*.jsonl.gz") if path.name not in indexed)
            if not pending and SUBMISSION_PACK_ACTIVE not in indexed and (directory / SUBMISSION_PACK_ACTIVE).exists():
                pending = [directory / SUBMISSION_PACK_ACTIVE]
            if pending:
                segment = pending[0]
                total = 0
                with gzip.open(segment, "rb") as stream:
                    for ordinal, line in enumerate(stream):
                        total += len(line)
                        if total > SUBMISSION_PACK_SEGMENT_BYTES:
                            raise OSError("submission audit segment exceeds bound")
                        _submission_pack_index_line(connection, line, segment.name, ordinal)
                if segment.name == SUBMISSION_PACK_ACTIVE:
                    connection.execute("UPDATE active SET bytes=?, raw_bytes=?, records=?",
                                       (segment.stat().st_size, total, ordinal + 1 if total else 0))
                connection.execute("INSERT INTO rebuild_segments VALUES (?)", (segment.name,))
                return {"complete": False, "indexed": 1}
        os.replace(building, index)
        marker = directory / SUBMISSION_PACK_REQUIRED
        with marker.open("ab") as stream:
            stream.flush()
            os.fsync(stream.fileno())
        sync_published_directory(directory)
        return {"complete": True, "indexed": 0}
