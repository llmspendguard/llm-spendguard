"""Receipt checkpoint batches resume atomically and remain generation-scoped."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-receipt-checkpoint-")

from pathlib import Path  # noqa: E402
from tempfile import TemporaryDirectory  # noqa: E402

from spendguard.analyze.spend_reporting.receipt_checkpoint_segments import (  # noqa: E402
    read_receipt_checkpoint_cursor,
    read_receipt_checkpoint_range,
    read_receipt_checkpoint_value,
    write_receipt_checkpoint_segment,
)


def test_receipt_checkpoint_ranges_resume_and_isolate_generations():
    with TemporaryDirectory() as directory:
        path = Path(directory) / "checkpoint.db"
        write_receipt_checkpoint_segment(path, "old", "projects", {"a": 1, "b": 2, "c": 3}, "c")
        write_receipt_checkpoint_segment(path, "new", "projects", {"b": 4}, "b")
        write_receipt_checkpoint_segment(path, "old", "diagnostics", {"b": {"issue": True}}, 1)
        assert read_receipt_checkpoint_range(path, "old", "projects", limit=2) == [("a", 1), ("b", 2)]
        assert read_receipt_checkpoint_range(path, "old", "projects", limit=2, after="a", before="c") == [("b", 2)]
        assert read_receipt_checkpoint_range(path, "new", "projects", limit=2) == [("b", 4)]
        assert read_receipt_checkpoint_value(path, "old", "diagnostics", "b") == {"issue": True}
        assert read_receipt_checkpoint_cursor(path, "old", "projects") == "c"
        assert read_receipt_checkpoint_cursor(path, "new", "projects") == "b"


def test_receipt_checkpoint_failed_batch_rolls_back_cursor_and_values():
    with TemporaryDirectory() as directory:
        path = Path(directory) / "checkpoint.db"
        write_receipt_checkpoint_segment(path, "generation", "projects", {"a": 1}, "a")
        try:
            write_receipt_checkpoint_segment(path, "generation", "projects", {"b": 2, "c": object()}, "c")
        except TypeError:
            pass
        else:
            raise AssertionError("invalid JSON value must fail")
        assert read_receipt_checkpoint_range(path, "generation", "projects", limit=3) == [("a", 1)]
        assert read_receipt_checkpoint_cursor(path, "generation", "projects") == "a"


if __name__ == "__main__":
    test_receipt_checkpoint_ranges_resume_and_isolate_generations()
    test_receipt_checkpoint_failed_batch_rolls_back_cursor_and_values()
