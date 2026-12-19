"""Receipt rendering reads maintained cells without writing, including when stale."""
import contextlib
import datetime
import io
import json
import os
import sys
import time
from pathlib import Path
from unittest.mock import patch

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-receipt-render-snapshot-")
from _runner_budget_calibration import effective_runner_budget_scale  # noqa: E402
sys.dont_write_bytecode = True

from spendguard import budget, config  # noqa: E402
from spendguard.analyze.spend_reporting import receipt_cli, receipt_tally  # noqa: E402

RECEIPT_FIXTURE_RENDER_BOUND_SECONDS = 0.1
RECEIPT_FIXTURE_OLD_TIMESTAMP = "2000-01-01T00:00:00+00:00"
RECEIPT_FIXTURE_LINE = "fixture cached line"
RECEIPT_FIXTURE_TREE = "fixture cached tree"
RECEIPT_FIXTURE_JSON = {"fixture": "cached json"}
RECEIPT_FIXTURE_CACHE_NAME = "receipt_cache.json"

_receipt_audit_active = False
_receipt_audit_events = []


def audit_receipt_render_side_effects(event, args):
    if not _receipt_audit_active:
        return
    if event == "sqlite3.connect":
        if not isinstance(args[0], str) or not args[0].endswith("?mode=ro"):
            _receipt_audit_events.append((event, args))
    elif event in ("subprocess.Popen", "os.system", "os.remove", "os.rename", "os.mkdir"):
        _receipt_audit_events.append((event, args))
    elif event == "open":
        mode = args[1]
        flags = args[2]
        if (isinstance(mode, str) and any(flag in mode for flag in "wax+")) or (
            isinstance(flags, int) and flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND)
        ):
            _receipt_audit_events.append((event, args))


sys.addaudithook(audit_receipt_render_side_effects)


def run_receipt_fixture_render(arguments):
    global _receipt_audit_active
    output = io.StringIO()
    _receipt_audit_events.clear()
    _receipt_audit_active = True
    started = time.perf_counter()
    try:
        with contextlib.redirect_stdout(output), patch(
                "spendguard.manage.admission.admission_accessors.resolve__project", return_value="fixture-project"):
            result = receipt_cli.cli(arguments)
    finally:
        elapsed = time.perf_counter() - started
        _receipt_audit_active = False
    assert result == 0
    assert not _receipt_audit_events, _receipt_audit_events
    assert elapsed < RECEIPT_FIXTURE_RENDER_BOUND_SECONDS * effective_runner_budget_scale(), elapsed
    return output.getvalue(), elapsed


def write_receipt_fixture_snapshot(timestamp):
    from spendguard.analyze.spend_reporting import refresh_receipt_render_snapshot

    day = receipt_tally._windows()[0]
    budget._record_spend_event(provider="fixture", model=None, kind="est_chat", cost="12.50",
                               source="fixture", dedup_key="snapshot-render-fixture",
                               occurred_at=day + "T12:00:00+00:00", project="fixture-project")
    from _receipt_rollup_fixture import complete_receipt_fixture_rollup
    complete_receipt_fixture_rollup()
    snapshot = refresh_receipt_render_snapshot()
    snapshot["as_of"] = timestamp
    Path(config.HOME).mkdir(parents=True, exist_ok=True)
    (Path(config.HOME) / RECEIPT_FIXTURE_CACHE_NAME).write_text(
        '{"render_snapshot":' + json.dumps(snapshot) + ',\n"history":{}}', encoding="utf-8")


def test_receipt_missing_snapshot_is_read_only_and_explicit():
    for arguments in ([], ["--json"], ["--by-intent"], ["--by-intent", "--json"]):
        output, _ = run_receipt_fixture_render(arguments)
        assert "not yet computed" in output.lower(), output


def test_receipt_snapshot_renders_with_readonly_cells_and_no_writes():
    write_receipt_fixture_snapshot(datetime.datetime.now(datetime.timezone.utc).isoformat())
    for arguments, expected in (([], "12.50"), (["--all"], "12.50"),
                                (["--footer"], "12.50"), (["--flow"], "12.50"),
                                (["--line"], "12"), (["--json"], "12.5"),
                                (["--stop-hook"], "12"), (["--by-intent"], "as of"),
                                (["--by-intent", "--json"], "as_of"),
                                (["--precompact-hook", "--json"], "12.5"),
                                (["--sessionstart-hook", "--json"], "12.5"),
                                (["--precompact-hook", "--by-intent"], "as of"),
                                (["--sessionstart-hook", "--by-intent"], "as of")):
        output, elapsed = run_receipt_fixture_render(arguments)
        assert expected in output, output
        print(f"fixture receipt {arguments}: {elapsed * 1000:.3f} ms")
    original_stdin = sys.stdin
    try:
        sys.stdin = io.StringIO("{}")
        output, _ = run_receipt_fixture_render(["--statusline"])
        assert "12" in output, output
    finally:
        sys.stdin = original_stdin


def test_receipt_stale_snapshot_reports_its_as_of_time():
    write_receipt_fixture_snapshot(RECEIPT_FIXTURE_OLD_TIMESTAMP)
    output, _ = run_receipt_fixture_render([])
    assert "12.50" in output, output
    assert "as of" in output.lower(), output
    assert RECEIPT_FIXTURE_OLD_TIMESTAMP[:10] in output, output
    for arguments in (["--json"], ["--by-intent"], ["--by-intent", "--json"]):
        output, _ = run_receipt_fixture_render(arguments)
        assert RECEIPT_FIXTURE_OLD_TIMESTAMP[:10] in output, output


if __name__ == "__main__":
    import traceback

    receipt_contract_failures = []
    for receipt_contract_test in (test_receipt_missing_snapshot_is_read_only_and_explicit,
                                  test_receipt_snapshot_renders_with_readonly_cells_and_no_writes,
                                  test_receipt_stale_snapshot_reports_its_as_of_time):
        try:
            receipt_contract_test()
        except AssertionError:
            traceback.print_exc()
            receipt_contract_failures.append(receipt_contract_test.__name__)
    assert not receipt_contract_failures, receipt_contract_failures
