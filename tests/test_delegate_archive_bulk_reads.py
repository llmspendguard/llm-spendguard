"""Archived execution payloads are read together in one archive pass."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-delegate-archive-bulk-")
import io
import json
import tarfile
import tempfile
from pathlib import Path
from unittest.mock import patch

from spendguard.manage.token_operations import delegate_execution_record_store as store


def test_delegate_archive_reads_requested_members_in_one_open():
    with tempfile.TemporaryDirectory() as temporary:
        directory = Path(temporary) / "execution"
        archive_path = store.delegate_record_archive_path(directory)
        contents = {"state.json": b"state", "output.txt": b"output"}
        with tarfile.open(archive_path, "w:gz") as archive:
            for name, body in {**contents, store.DELEGATE_RECORD_MANIFEST_MEMBER:
                               json.dumps({store.DELEGATE_RECORD_EMPTY_FILES_KEY: []}).encode()}.items():
                info = tarfile.TarInfo(name)
                info.size = len(body)
                archive.addfile(info, io.BytesIO(body))
        store.read_delegate_record_members(directory, contents)
        original = tarfile.open
        with patch.object(tarfile, "open", wraps=original) as opened:
            assert store.read_delegate_record_members(directory, contents) == contents
        assert opened.call_count == 1
        with patch.object(tarfile, "open", side_effect=AssertionError("unexpected archive read")):
            assert store.delegate_record_member_exists(directory, "state.json")
            assert not store.delegate_record_member_exists(directory, "missing")
        store._delegate_archive_index_path(archive_path).write_text("damaged")
        assert store.read_delegate_record_members(directory, contents) == contents
        from spendguard.manage.token_operations.lane_queue import read_background_maintenance_status
        assert read_background_maintenance_status()["latest"]["delegate_archive_index_rebuild"]["error"] is None
        store._delegate_archive_index_path(archive_path).unlink()
        with patch.object(store.os, "replace", side_effect=OSError("interrupted index publication")):
            try:
                store.read_delegate_record_members(directory, contents)
            except OSError:
                pass
            else:
                raise AssertionError("interrupted index publication did not fail")
        assert not store._delegate_archive_index_path(archive_path).exists()
        assert store.read_delegate_record_members(directory, contents) == contents


if __name__ == "__main__":
    test_delegate_archive_reads_requested_members_in_one_open()
    print("delegate archive bulk reads passed")
