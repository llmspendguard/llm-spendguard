"""Offline regression for receipt and doctor intent-family visibility."""
import datetime
import contextlib
import io
from pathlib import Path
from unittest.mock import patch

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home("sg-intent-family-visibility-")

from spendguard import budget, calls
from spendguard.manage.admission import intent_family_visibility as visibility
from spendguard.store.call_corpus import call_corpus_accessors
from spendguard.store.configuration import config_store

INTENT_VISIBILITY_CHECKOUT = Path(__file__).resolve().parents[1]

FAMILY = "visibility-test:*"
PREFIX = FAMILY[:-1]
CAP = 1.0
WINDOW = 3600
WARN = 0.8
now = datetime.datetime.now(datetime.timezone.utc)


def visibility_test_config(section, key, default=None):
    return {"intent_caps": {FAMILY: CAP}, "intent_cap_window_s": WINDOW,
            "intent_cap_warn_fraction": WARN}.get(key, default)


with calls._lock:
    db = calls._calls_db()
    db.execute("DELETE FROM calls")
    rows = [("outside", now, "elsewhere", CAP),
            ("old", now - datetime.timedelta(seconds=WINDOW * 2), PREFIX + "old", CAP),
            ("free", now, PREFIX + "free", 0)]
    for row_id, timestamp, intent, cost in rows:
        db.execute("INSERT INTO calls(id, ts, intent, cost) VALUES(?,?,?,?)",
                   (row_id, timestamp.isoformat(timespec="seconds"), intent, cost))
    db.commit()

with patch.object(config_store, "_cfg_get", side_effect=visibility_test_config), patch.object(visibility.config, "reclaim_config_value", side_effect=visibility_test_config):
    for amount, expected in [(0, "OK"), (0.5, "OK"), (WARN, "NEAR"), (CAP, "EXHAUSTED")]:
        with calls._lock:
            db.execute("DELETE FROM calls WHERE id=?", ("metered",))
            db.execute("INSERT INTO calls(id, ts, intent, cost) VALUES(?,?,?,?)",
                       ("metered", now.isoformat(timespec="seconds"), PREFIX + "call", amount))
            db.commit()
        result = visibility.intent_family_budget_statuses()[0]
        gate_spend = call_corpus_accessors.resolve_calls_intent_spend(PREFIX, WINDOW, family=True)
        assert result["spent"] == gate_spend == amount, result
        assert result["state"] == expected, result
        assert expected in "\n".join(visibility.intent_family_budget_lines())
    with patch.object(visibility, "resolve_calls_intent_spend", return_value=0.25) as aggregate:
        assert visibility.intent_family_budget_statuses()[0]["spent"] == 0.25
        aggregate.assert_called_once_with(PREFIX, WINDOW, family=True)
with patch.object(visibility, "intent_family_budget_lines", side_effect=RuntimeError("resolver unavailable")):
    failure_output = io.StringIO()
    with contextlib.redirect_stdout(failure_output):
        visibility.print_doctor_intent_family_budgets()
    assert "🔴 Intent family caps unavailable: resolver unavailable" in failure_output.getvalue()
    assert "— OK" not in failure_output.getvalue()
with patch.object(visibility.config, "reclaim_config_value", side_effect=lambda section, key, default=None: default):
    assert visibility.intent_family_budget_lines() == ["Intent family caps: none configured"]
print("PASS family visibility states, gate aggregate, exclusions, window, and empty configuration")

# Exercise the complete commands with the same isolated ledger, not just the shared renderer.
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

CLI_EXECUTABLE = Path(sys.executable).with_name("spendguard")
# Shadow the interpreter's startup hook and disable user-site hooks for every CLI child.
# The marker proves that this child actually loaded our hook-less startup module.
NOHOOK_DIR = tempfile.TemporaryDirectory(prefix="sg-nohook-startup-")
NOHOOK_PATH = Path(NOHOOK_DIR.name)
NOHOOK_MARKER = NOHOOK_PATH / "startup-marker"
(NOHOOK_PATH / "sitecustomize.py").write_text(
    "import os, pathlib, sys\n"
    "assert 'spendguard' not in sys.modules\n"
    "pathlib.Path(os.environ['SG_NOHOOK_MARKER']).touch()\n"
)
NOHOOK_ENV = dict(os.environ, PYTHONPATH=str(NOHOOK_PATH), PYTHONNOUSERSITE="1",
                  SG_NOHOOK_MARKER=str(NOHOOK_MARKER), GATE_DISABLE="1")
STATE_CASES = ((0, "OK"), (WARN, "NEAR"), (CAP, "EXHAUSTED"))
from spendguard.analyze.spend_reporting import refresh_receipt_render_snapshot
from _receipt_rollup_fixture import complete_receipt_fixture_rollup

budget.record_charge(FAMILY, FAMILY, FAMILY, CAP)
complete_receipt_fixture_rollup()
for amount, expected in STATE_CASES:
    config_store.CONFIG_JSON.write_text(json.dumps({"caps": {"intent_caps": {FAMILY: CAP},
        "intent_cap_window_s": WINDOW, "intent_cap_warn_fraction": WARN}}))
    with calls._lock:
        db.execute("UPDATE calls SET cost=? WHERE id=?", (amount, "metered"))
        db.commit()
    refresh_receipt_render_snapshot()
    for command in ("receipt", "doctor"):
        NOHOOK_MARKER.unlink(missing_ok=True)
        completed = subprocess.run([str(CLI_EXECUTABLE), command], capture_output=True, text=True, check=False, env=NOHOOK_ENV)
        assert NOHOOK_MARKER.exists(), "hook-less startup module did not run"
        family_lines = [line for line in completed.stdout.splitlines() if f"{FAMILY}:" in line]
        assert len(family_lines) == 1 and f"— {expected}" in family_lines[0], (command, expected, completed.returncode, completed.stdout, completed.stderr)
        if expected in ("OK", "NEAR"):
            assert "🔴" not in family_lines[0], family_lines
        assert "Intent family caps unavailable" not in completed.stdout, completed.stdout
config_store.CONFIG_JSON.write_text(json.dumps({"caps": {"intent_caps": {}}}))
refresh_receipt_render_snapshot()
for command in ("receipt", "doctor"):
    completed = subprocess.run([str(CLI_EXECUTABLE), command], capture_output=True, text=True, check=False, env=NOHOOK_ENV)
    assert "Intent family caps: none configured" in completed.stdout, (command, completed.returncode, completed.stdout, completed.stderr)
NOHOOK_DIR.cleanup()
print("PASS hook-less receipt and doctor CLI family states: OK, NEAR, EXHAUSTED, none configured")

# These imports must cross contexts only through the declared package surfaces.
import ast

for source_path, forbidden_modules in {
    INTENT_VISIBILITY_CHECKOUT / "src/spendguard/analyze/spend_reporting/receipt_cli.py": {"spendguard.manage.admission.intent_family_visibility"},
    INTENT_VISIBILITY_CHECKOUT / "src/spendguard/analyze/spend_reporting/receipt_render.py": {"spendguard.manage.admission.intent_family_visibility"},
    INTENT_VISIBILITY_CHECKOUT / "src/spendguard/manage/admission/intent_family_visibility.py": {"spendguard.config", "spendguard.store.call_corpus.call_corpus_accessors"},
}.items():
    source_tree = ast.parse(source_path.read_text())
    imported_modules = set()
    for node in ast.walk(source_tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            imported_modules.add(node.module)
            imported_modules.update(f"{node.module}.{alias.name}" for alias in node.names)
        elif isinstance(node, ast.Import):
            imported_modules.update(alias.name for alias in node.names)
    assert not imported_modules & forbidden_modules, (source_path, imported_modules & forbidden_modules)
print("PASS family visibility imports use published context surfaces")
