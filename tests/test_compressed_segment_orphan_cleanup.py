"""A later archive publication reaps only abandoned publisher temporaries."""

import gzip
import multiprocessing
import os
import signal
import tempfile
from pathlib import Path
from unittest.mock import patch

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)

from spendguard.store.configuration.compressed_segment import publish_verified_gzip_segment


ARCHIVE_NAME = "segment.gz"
PAYLOAD_REPETITIONS = 1024
PAYLOAD = b"archive evidence" * PAYLOAD_REPETITIONS
UNRELATED_NAME = ARCHIVE_NAME + ".publishing-lookalike.tmp"
ABANDONED_PREFIX = ARCHIVE_NAME + ".publishing-"
ABANDONED_SUFFIX = ".tmp"


def hold_segment_writer(destination, writer_ready, writer_release):
    """Stop after gzip has written bytes, while the publication still owns its temp."""
    from spendguard.store.configuration import compressed_segment

    original_write = gzip.GzipFile.write

    def write_then_hold(compressed, data):
        midpoint = len(data) // 2
        original_write(compressed, data[:midpoint])
        writer_ready.send(True)
        writer_release.recv()
        return midpoint + original_write(compressed, data[midpoint:])

    with patch.object(compressed_segment.gzip.GzipFile, "write", write_then_hold):
        compressed_segment.publish_verified_gzip_segment(destination, PAYLOAD)


def start_held_segment_writer(context, destination):
    ready_parent, ready_child = context.Pipe(duplex=False)
    release_child, release_parent = context.Pipe(duplex=False)
    process = context.Process(target=hold_segment_writer, args=(destination, ready_child, release_child))
    process.start()
    assert ready_parent.recv() is True
    return process, release_parent


def test_killed_segment_writer_is_reaped_on_next_publication():
    context = multiprocessing.get_context("spawn")
    with tempfile.TemporaryDirectory() as directory:
        destination = Path(directory) / ARCHIVE_NAME
        writer, _ = start_held_segment_writer(context, destination)
        os.kill(writer.pid, signal.SIGKILL)
        writer.join()
        assert writer.exitcode == -signal.SIGKILL
        assert any(path != destination for path in destination.parent.iterdir())
        publish_verified_gzip_segment(destination, PAYLOAD)
        assert destination.is_file()
        with gzip.open(destination, "rb") as archived:
            assert archived.read() == PAYLOAD
        assert list(destination.parent.iterdir()) == [destination]


def test_live_segment_writer_is_never_reaped_by_another_process():
    context = multiprocessing.get_context("spawn")
    with tempfile.TemporaryDirectory() as directory:
        destination = Path(directory) / ARCHIVE_NAME
        writer, release = start_held_segment_writer(context, destination)
        try:
            live_temporaries = set(destination.parent.glob(ARCHIVE_NAME + ".publishing-*.tmp"))
            assert len(live_temporaries) == 1
            publish_verified_gzip_segment(destination, PAYLOAD)
            assert all(path.exists() for path in live_temporaries)
        finally:
            release.send(True)
            writer.join()
        assert writer.exitcode == 0
        assert list(destination.parent.iterdir()) == [destination]


def test_similar_name_is_not_reaped():
    with tempfile.TemporaryDirectory() as directory:
        destination = Path(directory) / ARCHIVE_NAME
        unrelated = destination.parent / UNRELATED_NAME
        unrelated.write_bytes(PAYLOAD)
        publish_verified_gzip_segment(destination, PAYLOAD)
        assert unrelated.read_bytes() == PAYLOAD


def test_failed_abandoned_temp_removal_is_reported_without_failing_publication():
    from spendguard.store.configuration import compressed_segment

    with tempfile.TemporaryDirectory() as directory:
        destination = Path(directory) / ARCHIVE_NAME
        descriptor, abandoned_name = tempfile.mkstemp(
            dir=directory, prefix=ABANDONED_PREFIX, suffix=ABANDONED_SUFFIX,
        )
        os.close(descriptor)
        abandoned = Path(abandoned_name)
        original_unlink = Path.unlink

        def fail_abandoned_removal(path, *args, **kwargs):
            if path == abandoned:
                raise PermissionError("injected removal failure")
            return original_unlink(path, *args, **kwargs)

        with patch.object(Path, "unlink", fail_abandoned_removal), patch.object(
            compressed_segment.SEGMENT_LOGGER, "warning",
        ) as report:
            publish_verified_gzip_segment(destination, PAYLOAD)
        assert destination.is_file() and abandoned.exists()
        assert any(str(abandoned) in str(call) for call in report.call_args_list)


def test_frozen_directory_owner_fails_publication_and_keeps_the_source():
    from spendguard.store.configuration import compressed_segment
    from spendguard.store.configuration.config_store import single_instance_lock

    with tempfile.TemporaryDirectory() as directory:
        destination = Path(directory) / "archive" / ARCHIVE_NAME
        destination.parent.mkdir()
        source = Path(directory) / "journal"
        source.write_bytes(PAYLOAD)
        with single_instance_lock(ARCHIVE_NAME, path=destination.parent, directory=True) as held:
            assert held
            with patch.object(compressed_segment, "SEGMENT_COORDINATOR_WAIT_SECONDS", 0.0):
                try:
                    publish_verified_gzip_segment(destination, source=source)
                except OSError as error:
                    assert "stayed locked" in str(error)
                else:
                    raise AssertionError("a publication must not wait for ever")
        assert source.read_bytes() == PAYLOAD
        assert list(destination.parent.iterdir()) == []
        publish_verified_gzip_segment(destination, source=source)
        assert gzip.decompress(destination.read_bytes()) == PAYLOAD


if __name__ == "__main__":
    test_killed_segment_writer_is_reaped_on_next_publication()
    test_live_segment_writer_is_never_reaped_by_another_process()
    test_similar_name_is_not_reaped()
    test_failed_abandoned_temp_removal_is_reported_without_failing_publication()
    test_frozen_directory_owner_fails_publication_and_keeps_the_source()
