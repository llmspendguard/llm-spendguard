"""Gate audit rotation retains every record across live and compressed segments."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-gate-audit-segments-")

import json
import tempfile
from pathlib import Path

from spendguard.manage.admission import gate
from spendguard.platform.home_reclaim_scan import compact_gate_audit_log, migrate_legacy_submission_audits, read_gate_audit_records


def check_gate_audit_segments():
    with tempfile.TemporaryDirectory() as directory:
        log = Path(directory) / "gate_log.jsonl"
        original = gate.LOG
        gate.LOG = log
        try:
            for number in range(3):
                gate._log({"number": number})
                compact_gate_audit_log(log, max_bytes=1)
            gate._log({"number": 3})
            assert [record["number"] for record in read_gate_audit_records(log)] == list(range(4))
            assert len(list(log.parent.glob(log.name + ".*.gz"))) == 3
            # An interruption before compression leaves a readable plain segment.
            pending = log.with_name(log.name + ".4")
            pending.write_text(json.dumps({"number": 4}) + "\n")
            (log.parent / (log.name + ".4.gz")).write_bytes((log.parent / (log.name + ".1.gz")).read_bytes())
            compact_gate_audit_log(log, max_bytes=10**9)
            assert [record["number"] for record in read_gate_audit_records(log)] == [0, 1, 2, 0, 4, 3]
        finally:
            gate.LOG = original


def check_legacy_audit_migration():
    from spendguard.generate.execution.submit import SUBMISSION_AUDIT_DIRECTORY, SUBMISSION_AUDIT_SUFFIX

    with tempfile.TemporaryDirectory() as directory:
        home = Path(directory)
        target = home / SUBMISSION_AUDIT_DIRECTORY
        target.mkdir()
        for number in range(3):
            (home / (str(number) + SUBMISSION_AUDIT_SUFFIX)).write_text(str(number))
        (target / ("0" + SUBMISSION_AUDIT_SUFFIX)).write_text("existing")
        assert migrate_legacy_submission_audits(home, batch_size=1) == 1
        assert len(list(home.glob("*" + SUBMISSION_AUDIT_SUFFIX))) == 2
        assert migrate_legacy_submission_audits(home, batch_size=1) == 1
        assert migrate_legacy_submission_audits(home, batch_size=1) == 1
        assert sorted(path.read_text() for path in target.iterdir()) == ["0", "1", "2", "existing"]


if __name__ == "__main__":
    check_gate_audit_segments()
    check_legacy_audit_migration()
    print("OK test_gate_audit_segments")
