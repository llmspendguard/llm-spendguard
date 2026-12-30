"""Outcome history rolls into verified segments without losing crash evidence."""
import gzip
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

from _pytest_fixture_bridge import align_test_startup_home

if not os.environ.get("OUTCOME_ROTATION_TEST_HOME"):
    isolated = tempfile.mkdtemp(prefix="outcome-rotation-test-")
    os.environ["OUTCOME_ROTATION_TEST_HOME"] = isolated
    os.environ["SPENDGUARD_HOME"] = isolated
    os.execv(sys.executable, [sys.executable, *sys.argv])
align_test_startup_home(prefix=__name__)

from spendguard.store.money_ledger.ledger_writer import append_spend_deadletter_event

OUTCOME_ROTATION_HOME = Path(os.environ["OUTCOME_ROTATION_TEST_HOME"])
OUTCOME_ROTATION_RECORD = {"outcome": "retained", "reason": "fixture review", "count": 1}
OUTCOME_ROTATION_GAP = {"realtime_log_gap": {"reason": "fixture review"}}


def outcome_rotation_fixture(name):
    spool = OUTCOME_ROTATION_HOME / name
    outcome = spool.with_name(spool.name + ".outcomes.jsonl")
    append_spend_deadletter_event(outcome, OUTCOME_ROTATION_RECORD)
    return spool, outcome, outcome.read_bytes()


def test_outcome_rotation_recovers_each_crash_stage():
    from spendguard.store.money_ledger import ledger_deadletter_outcomes as outcomes
    for stage in ("rename", "publish", "delete"):
        spool, outcome, original = outcome_rotation_fixture(f"crash-{stage}.jsonl")
        pending = outcome.with_name(outcome.name + outcomes.LEDGER_DEADLETTER_OUTCOME_PENDING_SUFFIX)
        rotation_threshold = len(original)
        if stage == "rename":
            with patch.object(outcomes.os, "replace", side_effect=OSError("fixture crash")):
                try:
                    outcomes.maintain_spend_deadletter_outcomes([spool], rotation_threshold)
                except OSError:
                    pass
                else:
                    raise AssertionError("rename crash was not injected")
            assert outcome.read_bytes() == original and not pending.exists()
        elif stage == "publish":
            with patch("spendguard.store.configuration.publish_verified_gzip_segment",
                       side_effect=OSError("fixture crash")):
                try:
                    outcomes.maintain_spend_deadletter_outcomes([spool], rotation_threshold)
                except OSError:
                    pass
                else:
                    raise AssertionError("publish crash was not injected")
            assert pending.read_bytes() == original
        else:
            original_unlink = Path.unlink

            def crash_pending_unlink(path, *args, pending_path=pending,
                                     unlink_original=original_unlink, **kwargs):
                if path == pending_path:
                    raise OSError("fixture crash")
                return unlink_original(path, *args, **kwargs)

            with patch.object(Path, "unlink", crash_pending_unlink):
                try:
                    outcomes.maintain_spend_deadletter_outcomes([spool], rotation_threshold)
                except OSError:
                    pass
                else:
                    raise AssertionError("deletion crash was not injected")
            assert pending.read_bytes() == original
        outcomes.maintain_spend_deadletter_outcomes([spool], rotation_threshold)
        segments = list(OUTCOME_ROTATION_HOME.glob(outcome.name + ".*.gz"))
        assert len(segments) == 1
        with gzip.open(segments[0], "rb") as compressed:
            assert compressed.read() == original
        assert not pending.exists()


def test_outcome_rotation_reads_old_reason_and_counts_review_age():
    from spendguard.store.money_ledger import ledger_deadletter_outcomes as outcomes
    spool = OUTCOME_ROTATION_HOME / "review-health.jsonl"
    append_spend_deadletter_event(spool, OUTCOME_ROTATION_GAP)
    assert outcomes.spend_deadletter_outcome_reason_counts(OUTCOME_ROTATION_RECORD) == {
        OUTCOME_ROTATION_RECORD["reason"]: OUTCOME_ROTATION_RECORD["count"]}
    health = outcomes.spend_deadletter_review_health([spool])
    assert health["count"] == 1 and health["oldest_age_s"] >= 0
    assert health["age_is_lower_bound"]


if __name__ == "__main__":
    from _pytest_fixture_bridge import run_pytest_style
    raise SystemExit(run_pytest_style(globals()))
