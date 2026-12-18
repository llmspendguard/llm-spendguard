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
        expected = {f"{number}{SUBMISSION_AUDIT_SUFFIX}": str(number) for number in range(5)}
        for name, content in expected.items():
            (home / name).write_text(content)
        (home / "unrelated").write_text("keep")
        batch_size = 2
        while any((home / name).exists() for name in expected):
            before = sum((home / name).exists() for name in expected)
            moved = migrate_legacy_submission_audits(home, batch_size=batch_size)
            after = sum((home / name).exists() for name in expected)
            assert moved == before - after and 0 < moved <= batch_size
        import base64
        import gzip
        rows = []
        for segment in target.glob("segment-*.jsonl.gz"):
            with gzip.open(segment, "rt") as stream:
                rows.extend(json.loads(line) for line in stream)
        assert {row["name"]: base64.b64decode(row["source_b64"]).decode() for row in rows} == expected
        assert (home / "unrelated").read_text() == "keep"

        collision = next(iter(expected))
        (home / collision).write_text("legacy")
        # Reused names retain both historical bytes in immutable segments.
        assert migrate_legacy_submission_audits(home, batch_size=batch_size) == 0
        assert migrate_legacy_submission_audits(home, batch_size=batch_size) == 1
        rows = []
        for segment in target.glob("segment-*.jsonl.gz"):
            with gzip.open(segment, "rt") as stream:
                rows.extend(json.loads(line) for line in stream)
        assert {base64.b64decode(row["source_b64"]).decode() for row in rows if row["name"] == collision} == {"legacy", expected[collision]}



if __name__ == "__main__":
    check_gate_audit_segments()
    check_legacy_audit_migration()
    print("OK test_gate_audit_segments")
