"""Archive rebuilds spend their budget between whole, durably recorded units."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-rebuild-budget-")

import gzip
import io
import json
import tarfile
import tempfile
from pathlib import Path
from unittest.mock import patch

from _private_module_time import private_module_time

from spendguard.manage.admission import true_down_restore_point_index as restore_index
from spendguard.manage.token_operations import delegate_archive_membership_index as delegate_index
from spendguard.manage.token_operations import lane_queue
from spendguard.store import configuration
from spendguard.platform import gate_audit_segment_index as gate_index


class RebuildTestClock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def finish_unit(self):
        self.now += 1.0


def check_delegate_rebuild_budget_and_resume():
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        for name in ("c", "a", "b"):
            with tarfile.open(root / (name + ".tar.gz"), "w:gz") as archive:
                body = json.dumps({delegate_index.DELEGATE_RECORD_EMPTY_FILES_KEY: [name]}).encode()
                member = tarfile.TarInfo(delegate_index.DELEGATE_RECORD_MANIFEST_MEMBER)
                member.size = len(body)
                archive.addfile(member, io.BytesIO(body))
        clock = RebuildTestClock()
        visited = []
        rebuild = delegate_index._rebuild_delegate_archive_index

        def rebuild_and_advance(path):
            result = rebuild(path)
            visited.append(path.name)
            clock.finish_unit()
            return result

        with patch.object(lane_queue, "time", private_module_time(lane_queue, monotonic=clock.monotonic)), \
             patch.object(delegate_index, "_rebuild_delegate_archive_index", side_effect=rebuild_and_advance), \
             patch.object(Path, "glob", side_effect=AssertionError("unbounded glob")):
            for name in ("a.tar.gz", "b.tar.gz", "c.tar.gz"):
                result = lane_queue.run_archive_index_maintenance_batches(
                    lambda: delegate_index.maintain_delegate_archive_index_batch(root), budget_seconds=1.0)
                assert result["units_done"] == 1
                assert result["cursor"] == name
                assert not result["complete"]
            result = lane_queue.run_archive_index_maintenance_batches(
                    lambda: delegate_index.maintain_delegate_archive_index_batch(root), budget_seconds=1.0)
        assert result["complete"]
        assert visited == ["a.tar.gz", "b.tar.gz", "c.tar.gz"]
        for name in ("a", "b", "c"):
            assert name in delegate_index._read_delegate_archive_index(root / (name + ".tar.gz"))["empty"]


def check_restore_rebuild_budget_and_resume():
    with tempfile.TemporaryDirectory() as temporary:
        home = Path(temporary)
        directory = home / "true-down-restore-points"
        directory.mkdir()
        for name in ("c", "a", "b"):
            with gzip.open(directory / (name + ".json.gz"), "wt") as stream:
                json.dump({"created": name}, stream)
        clock = RebuildTestClock()
        visited = []
        advance = restore_index._advance_true_down_index

        def advance_and_measure(directory, index):
            before = index.execute("SELECT cursor FROM progress").fetchone()[0]
            result = advance(directory, index)
            after = index.execute("SELECT cursor FROM progress").fetchone()[0]
            if after != before:
                visited.append(after)
                clock.finish_unit()
            return result

        with patch.object(configuration, "active_spendguard_home", return_value=home), \
             patch.object(lane_queue, "time", private_module_time(lane_queue, monotonic=clock.monotonic)), \
             patch.object(restore_index, "_advance_true_down_index", side_effect=advance_and_measure), \
             patch.object(Path, "glob", side_effect=AssertionError("unbounded glob")):
            for name in ("a.json.gz", "b.json.gz", "c.json.gz"):
                result = lane_queue.run_archive_index_maintenance_batches(
                    restore_index.maintain_true_down_restore_index_batch, budget_seconds=1.0)
                assert result["units_done"] == 1
                assert result["cursor"] == name
                assert not result["complete"]
                assert restore_index.read_indexed_true_down_points()["index_incomplete"]
            result = lane_queue.run_archive_index_maintenance_batches(
                    restore_index.maintain_true_down_restore_index_batch, budget_seconds=1.0)
            assert result["complete"]
            assert not restore_index.read_indexed_true_down_points()["index_incomplete"]
        assert visited == ["a.json.gz", "b.json.gz", "c.json.gz"]


def check_gate_rebuild_budget_and_resume():
    with tempfile.TemporaryDirectory() as temporary:
        path = Path(temporary) / "audit.jsonl"
        for name in ("3", "1", "2"):
            with gzip.open(path.with_name(path.name + "." + name + ".gz"), "wt") as stream:
                json.dump({"batch_id": name}, stream)
                stream.write("\n")
        clock = RebuildTestClock()
        visited = []
        read_entry = gate_index._gate_segment_catalog_entry

        def read_and_advance(segment):
            result = read_entry(segment)
            visited.append(segment.name)
            clock.finish_unit()
            return result

        with patch.object(lane_queue, "time", private_module_time(lane_queue, monotonic=clock.monotonic)), \
             patch.object(gate_index, "_gate_segment_catalog_entry", side_effect=read_and_advance), \
             patch.object(Path, "iterdir", side_effect=AssertionError("unbounded directory collection")):
            for suffix in ("1.gz", "2.gz", "3.gz"):
                result = lane_queue.run_archive_index_maintenance_batches(
                    lambda: gate_index.maintain_gate_audit_index_batch(path), budget_seconds=1.0)
                assert result["units_done"] == 1
                assert result["cursor"] == path.name + "." + suffix
                assert not result["complete"]
                try:
                    gate_index._load_gate_segment_catalog(path)
                except RuntimeError:
                    pass
                else:
                    raise AssertionError("partial gate index was published")
            result = lane_queue.run_archive_index_maintenance_batches(
                lambda: gate_index.maintain_gate_audit_index_batch(path), budget_seconds=1.0)
            assert result["complete"]
        assert visited == [path.name + "." + suffix for suffix in ("1.gz", "2.gz", "3.gz")]
        assert len(gate_index._load_gate_segment_catalog(path)) == len(visited)


def check_queue_rebuild_budget_and_resume():
    with tempfile.TemporaryDirectory() as temporary:
        home = Path(temporary)
        archive = home / lane_queue.QUEUE_ARCHIVE_FILENAME
        for number in (3, 1, 2):
            with gzip.open(archive.with_name(archive.name + f".{number}.gz"), "wt") as stream:
                json.dump({"id": number}, stream)
                stream.write("\n")
        clock = RebuildTestClock()
        visited = []
        index_insert = lane_queue._queue_archive_index_insert

        def insert_and_advance(connection, segment):
            result = index_insert(connection, segment)
            visited.append(Path(segment).name)
            clock.finish_unit()
            return result

        with patch.object(lane_queue.config, "HOME", home), \
             patch.object(lane_queue, "time", private_module_time(lane_queue, monotonic=clock.monotonic)), \
             patch.object(lane_queue, "_queue_archive_index_insert", side_effect=insert_and_advance), \
             patch.object(lane_queue, "_queue_archive_segment_paths", side_effect=AssertionError("whole directory scan")):
            for number in (1, 2, 3):
                result = lane_queue.run_archive_index_maintenance_batches(
                    lambda: lane_queue.maintain_queue_archive_index_batch(archive), budget_seconds=1.0)
                assert result["units_done"] == 1
                assert result["cursor"] == archive.name + f".{number}.gz"
                assert not result["complete"]
                try:
                    lane_queue._queue_archive_index_lookup(str(archive), number)
                except Exception as error:
                    assert "incomplete" in str(error)
                else:
                    raise AssertionError("partial queue index was published")
            result = lane_queue.run_archive_index_maintenance_batches(
                lambda: lane_queue.maintain_queue_archive_index_batch(archive), budget_seconds=1.0)
            assert result["complete"]
            for number in (1, 2, 3):
                segment, _ = lane_queue._queue_archive_index_lookup(str(archive), number)
                assert Path(segment).name == archive.name + f".{number}.gz"
        assert visited == [archive.name + f".{number}.gz" for number in (1, 2, 3)]


def check_rebuild_error_preserves_recorded_progress():
    with tempfile.TemporaryDirectory() as temporary:
        home = Path(temporary)
        clock = RebuildTestClock()
        calls = iter(({"indexed": 1, "cursor": "committed-unit", "complete": False},))

        def fail_after_committed_unit():
            try:
                return next(calls)
            except StopIteration:
                raise OSError("unit failed") from None

        with patch.object(configuration, "home_dir", return_value=home), \
             patch.object(lane_queue, "time", private_module_time(lane_queue, monotonic=clock.monotonic)):
            try:
                lane_queue.run_recorded_background_maintenance(
                    "rebuild-error-test", lambda: lane_queue.run_archive_index_maintenance_batches(
                        fail_after_committed_unit, budget_seconds=1.0))
            except OSError as error:
                assert str(error) == "unit failed"
            else:
                raise AssertionError("unit failure was suppressed")
            outcome = lane_queue.read_background_maintenance_status()["latest"]["rebuild-error-test"]
        assert outcome["result"]["units_done"] == 1
        assert outcome["result"]["cursor"] == "committed-unit"
        assert not outcome["result"]["complete"]
        assert outcome["result"]["last_error"] == {"class": "OSError", "message": "unit failed"}
        assert outcome["error"] == outcome["result"]["last_error"]


if __name__ == "__main__":
    check_delegate_rebuild_budget_and_resume()
    check_restore_rebuild_budget_and_resume()
    check_gate_rebuild_budget_and_resume()
    check_queue_rebuild_budget_and_resume()
    check_rebuild_error_preserves_recorded_progress()
    print("archive rebuild budgets and durable resume passed")
