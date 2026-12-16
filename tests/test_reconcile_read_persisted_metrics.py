"""Reconciliation read evidence survives the process that recorded it."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-reconcile-read-evidence-")

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest.mock import patch

from spendguard import budget, config, ledger_read, reconcile_estimate_stage
from spendguard.analyze.reconciliation import reconcile_gap_ownership
from spendguard.ledger import SpendLedger
from spendguard.store.spend_search import ledger_read_accessors

RECONCILE_EVIDENCE_DAY = "2026-12-01"
RECONCILE_EVIDENCE_ROW = "evidence-row"
RECONCILE_EVIDENCE_PROVIDER = "provider"
RECONCILE_EVIDENCE_PROJECT = "project"
RECONCILE_EVIDENCE_MODEL = "model"
RECONCILE_EVIDENCE_AMOUNT = "1"
RECONCILE_EVIDENCE_BATCH = "batch"
RECONCILE_EVIDENCE_OTHER_MARKER = "other-marker"
RECONCILE_EVIDENCE_ROW_COUNT = 3
RECONCILE_EVIDENCE_WRITER_COUNT = 4


def test_reconcile_read_evidence_crosses_processes():
    with tempfile.TemporaryDirectory(prefix="sg-read-evidence-") as directory:
        ledger_path = Path(directory) / "ledger.db"
        name = "reconcile-estimate"
        with ledger_read_accessors.observe_reconcile_read(ledger_path, name) as observation:
            observation["rows"] += RECONCILE_EVIDENCE_ROW_COUNT
        code = ("import json,sys; from spendguard import config,ledger_read; "
                "config.db_path=lambda:sys.argv[1]; print(json.dumps(ledger_read.ledger_read_metrics()))")
        output = subprocess.check_output([sys.executable, "-c", code, str(ledger_path)], env=os.environ, text=True)
        evidence = json.loads(output)["reconciliation_reads"][name]
        assert evidence["name"] == name
        assert evidence["rows"] == RECONCILE_EVIDENCE_ROW_COUNT
        assert evidence["elapsed_seconds"] >= 0
        with patch.object(config, "db_path", return_value=ledger_path):
            assert ledger_read.ledger_read_metrics()["reconciliation_reads"][name] == evidence
        with ledger_read_accessors.observe_reconcile_read(ledger_path, name):
            pass
        evidence_path = ledger_read_accessors.reconcile_read_evidence_path(ledger_path, name)
        history_path = evidence_path.with_name(evidence_path.name + ledger_read_accessors.RECONCILE_READ_EVIDENCE_HISTORY_SUFFIX)
        history = [json.loads(line) for line in history_path.read_text().splitlines()]
        assert len(history) == 2
        assert history[0] == evidence


def test_reconcile_reads_publish_real_evidence():
    with tempfile.TemporaryDirectory(prefix="sg-real-read-evidence-") as directory:
        ledger_path = Path(directory) / "ledger.db"
        ledger = SpendLedger(db_path=ledger_path, owned_connection=config.open_ledger_connection(ledger_path))
        ledger._conn.execute(
            "INSERT INTO spend_events(id,day,provider,project_primary,model,batch_usd,cost_type,reconciled,recon_marker) "
            "VALUES(?,?,?,?,?,?,?,?,?)", (RECONCILE_EVIDENCE_ROW, RECONCILE_EVIDENCE_DAY,
            RECONCILE_EVIDENCE_PROVIDER, RECONCILE_EVIDENCE_PROJECT, RECONCILE_EVIDENCE_MODEL,
            RECONCILE_EVIDENCE_AMOUNT, RECONCILE_EVIDENCE_BATCH, 0, budget._RECONCILED))
        ledger._conn.commit()
        since = RECONCILE_EVIDENCE_DAY
        reconcile_gap_ownership.apply_reconcile_gap_provider_ownership(ledger, since)
        with reconcile_estimate_stage.stage_reconcile_estimate_cells(since, RECONCILE_EVIDENCE_OTHER_MARKER, str, path=ledger_path):
            pass
        list(reconcile_estimate_stage.iter_reconcile_gate_project_days(since, path=ledger_path))
        with patch.object(config, "db_path", return_value=ledger_path):
            evidence = ledger_read.ledger_read_metrics()["reconciliation_reads"]
        assert set(evidence) == set(ledger_read_accessors.RECONCILE_READ_EVIDENCE_NAMES)
        for name, observation in evidence.items():
            assert observation["name"] == name
            assert observation["rows"] == 1
            assert observation["complete"]
            assert observation["elapsed_seconds"] >= 0
        ledger._conn.close()


def test_reconcile_evidence_failure_preserves_read_error():
    with tempfile.TemporaryDirectory(prefix="sg-read-evidence-error-") as directory:
        ledger_path = Path(directory) / "ledger.db"
        try:
            with patch.object(ledger_read_accessors.os, "open", side_effect=OSError("evidence unavailable")):
                with ledger_read_accessors.observe_reconcile_read(ledger_path, "reconcile-estimate"):
                    raise ValueError("read failed")
        except ValueError as exc:
            assert str(exc) == "read failed"
        else:
            raise AssertionError("the read error was lost")


def test_reconcile_evidence_concurrent_append():
    with tempfile.TemporaryDirectory(prefix="sg-read-evidence-concurrent-") as directory:
        ledger_path = Path(directory) / "ledger.db"
        name = "reconcile-estimate"
        code = ("import sys\nfrom spendguard.store.spend_search.ledger_read_accessors import observe_reconcile_read\n"
                "with observe_reconcile_read(sys.argv[1], sys.argv[2]) as observation:\n"
                "    observation['rows'] = 1\n")
        writers = [subprocess.Popen([sys.executable, "-c", code, str(ledger_path), name], env=os.environ)
                   for _ in range(RECONCILE_EVIDENCE_WRITER_COUNT)]
        for writer in writers:
            assert writer.wait() == 0
        evidence_path = ledger_read_accessors.reconcile_read_evidence_path(ledger_path, name)
        history_path = evidence_path.with_name(evidence_path.name + ledger_read_accessors.RECONCILE_READ_EVIDENCE_HISTORY_SUFFIX)
        history = [json.loads(line) for line in history_path.read_text().splitlines()]
        assert len(history) == RECONCILE_EVIDENCE_WRITER_COUNT
        assert all(entry["name"] == name and entry["complete"] for entry in history)
        with patch.object(config, "db_path", return_value=ledger_path):
            assert ledger_read.ledger_read_metrics()["reconciliation_reads"][name] in history


if __name__ == "__main__":
    test_reconcile_read_evidence_crosses_processes()
    test_reconcile_reads_publish_real_evidence()
    test_reconcile_evidence_failure_preserves_read_error()
    test_reconcile_evidence_concurrent_append()
