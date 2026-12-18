"""Verify compacted delegate execution records preserve readable evidence."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-delegate-record-archive-")

from pathlib import Path
import os
import tarfile
from tempfile import TemporaryDirectory

from spendguard.platform.home_reclaim_exclusive_rename import reclaim_rename_without_replacement
from spendguard.manage.token_operations.delegate_execution_record_store import (
    delegate_record_archive_path,
    delegate_record_member_exists,
    ensure_verified_delegate_record_archive,
    list_delegate_record_directories,
    read_delegate_record_bytes,
)


def verify_delegate_record_archive_roundtrip():
    with TemporaryDirectory() as scratch:
        root = Path(scratch)
        directory = root / "record"
        directory.mkdir()
        contents = {"evidence": b"complete evidence\n", "empty": b"", "output": bytes(range(256))}
        for name, data in contents.items():
            (directory / name).write_bytes(data)
        (directory / "execution.lock").touch()
        (directory / "linked-output").symlink_to("output")
        (directory / "dangling").symlink_to("not-present")
        external = root / "external"
        external.write_bytes(b"external evidence")
        (directory / "external-link").symlink_to(external)
        archive = delegate_record_archive_path(directory)
        ensure_verified_delegate_record_archive(directory, archive, rename_without_replacement=reclaim_rename_without_replacement)
        original_archive = archive.read_bytes()
        assert list_delegate_record_directories(root) == [directory]
        ensure_verified_delegate_record_archive(directory, archive, rename_without_replacement=reclaim_rename_without_replacement)
        assert archive.read_bytes() == original_archive
        (directory / "evidence").unlink()
        try:
            ensure_verified_delegate_record_archive(directory, archive, rename_without_replacement=reclaim_rename_without_replacement)
        except ValueError:
            pass
        else:
            raise AssertionError("incomplete source accepted without a removal marker")
        ensure_verified_delegate_record_archive(directory, archive, rename_without_replacement=reclaim_rename_without_replacement,
                                                allow_missing_source=True)
        for member in directory.iterdir():
            member.unlink()
        directory.rmdir()
        for name, data in contents.items():
            assert read_delegate_record_bytes(directory, name) == data
        assert read_delegate_record_bytes(directory, "linked-output") == contents["output"]
        assert read_delegate_record_bytes(directory, "external-link") == external.read_bytes()
        assert not delegate_record_member_exists(directory, "dangling")
        with tarfile.open(archive, "r:gz") as stored:
            assert stored.getmember("dangling").linkname == "not-present"
        assert not delegate_record_member_exists(directory, "absent")
        assert list_delegate_record_directories(root) == [directory]


def verify_delegate_record_corruption_refused():
    with TemporaryDirectory() as scratch:
        directory = Path(scratch) / "record"
        directory.mkdir()
        (directory / "evidence").write_bytes(b"original")
        archive = delegate_record_archive_path(directory)
        ensure_verified_delegate_record_archive(directory, archive, rename_without_replacement=reclaim_rename_without_replacement)
        archive.write_bytes(b"corrupt")
        try:
            ensure_verified_delegate_record_archive(directory, archive, rename_without_replacement=reclaim_rename_without_replacement)
        except (OSError, ValueError, EOFError, tarfile.TarError):
            pass
        else:
            raise AssertionError("corrupt archive accepted")
        assert (directory / "evidence").read_bytes() == b"original"


def verify_delegate_archive_interrupted_temporary_file_recovery():
    with TemporaryDirectory() as scratch:
        root = Path(scratch)
        directory = root / "record"
        directory.mkdir()
        evidence = b"survives interruption"
        (directory / "evidence").write_bytes(evidence)
        archive = delegate_record_archive_path(directory)
        child = os.fork()
        if child == 0:
            def interrupt_archive_publication(temporary, target):
                os._exit(0)

            ensure_verified_delegate_record_archive(
                directory, archive, rename_without_replacement=interrupt_archive_publication,
            )
            os._exit(1)
        _, status = os.waitpid(child, 0)
        assert os.waitstatus_to_exitcode(status) == 0
        leftovers = set(root.iterdir()) - {directory}
        assert len(leftovers) == 1
        temporary, = leftovers
        assert temporary.is_file() and temporary.parent == archive.parent
        assert not archive.exists()
        assert list_delegate_record_directories(root) == [directory]
        ensure_verified_delegate_record_archive(
            directory, archive, rename_without_replacement=reclaim_rename_without_replacement,
        )
        assert temporary.exists()
        assert list_delegate_record_directories(root) == [directory]
        (directory / "evidence").unlink()
        directory.rmdir()
        assert read_delegate_record_bytes(directory, "evidence") == evidence


if __name__ == "__main__":
    verify_delegate_record_archive_roundtrip()
    verify_delegate_record_corruption_refused()
    verify_delegate_archive_interrupted_temporary_file_recovery()
    print("delegate execution record archive checks passed")
