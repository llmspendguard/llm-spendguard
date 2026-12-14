"""Retry evidence survives reboot when a durable fallback is writable."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix='sg-test-spend-retry-fallback-spool-survives-reboot-')
import builtins
import contextlib
import hashlib
import io
import json
import stat
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import platformdirs
import pytest

from _pytest_fixture_bridge import run_pytest_style

from spendguard import budget, config, ledger, ledger_deadletter
from spendguard.manage.admission import budget_ledger_access

RETRY_TEST_COST = "0.017"
RETRY_TEST_PROVIDER = "offline-retry-provider"
RETRY_TEST_MODEL = "offline-retry-model"
RETRY_TEST_INTENT = "offline:durable-retry"
RETRY_TEST_HOME_NAME = "isolated-home"
RETRY_TEST_TEMP_NAME = "os-temp"
RETRY_TEST_STATE_NAME = "state-root"
RETRY_TEST_LEGACY_PREFIX = "spendguard-capture-gap-"
RETRY_TEST_SPOOL_SUFFIX = ".jsonl"
RETRY_TEST_PRIVATE_DIR_MODE = 0o700
DURABLE_RETRY_ROOT_ENV_CONTRACT = "SPENDGUARD_DURABLE_RETRY_SPOOL_ROOT"
PROMOTION_TEST_MALFORMED_LINE = "not JSON\n"


class RejectRetryTestLedger:
    def record_event(self, event, **kwargs):
        raise OSError("injected ledger write failure")


def test_durable_spend_retry_fallback_is_outside_os_temp_dir(monkeypatch, tmp_path):
    temp_root = tmp_path / RETRY_TEST_TEMP_NAME
    state_root = tmp_path / RETRY_TEST_STATE_NAME
    temp_root.mkdir()
    monkeypatch.setattr(config, "HOME", tmp_path / RETRY_TEST_HOME_NAME)
    monkeypatch.setattr(tempfile, "tempdir", str(temp_root))
    monkeypatch.setenv(DURABLE_RETRY_ROOT_ENV_CONTRACT, str(state_root))
    paths = budget_ledger_access.spend_event_retry_paths()
    assert not paths[1].is_relative_to(Path(tempfile.gettempdir()))
    assert budget_ledger_access.SPENDGUARD_DURABLE_RETRY_SPOOL_ROOT_ENV == DURABLE_RETRY_ROOT_ENV_CONTRACT
    assert paths[1].is_relative_to(state_root)
    home_key = hashlib.sha256(str(config.HOME).encode()).hexdigest()
    assert paths[-1] == temp_root / f"{RETRY_TEST_LEGACY_PREFIX}{home_key}{RETRY_TEST_SPOOL_SUFFIX}"


def test_durable_spend_retry_fallback_defaults_to_platform_state_dir(monkeypatch, tmp_path):
    temp_root = tmp_path / RETRY_TEST_TEMP_NAME
    temp_root.mkdir()
    monkeypatch.setattr(config, "HOME", tmp_path / RETRY_TEST_HOME_NAME)
    monkeypatch.setattr(tempfile, "tempdir", str(temp_root))
    monkeypatch.delenv(DURABLE_RETRY_ROOT_ENV_CONTRACT, raising=False)
    fallback = budget_ledger_access.spend_event_retry_paths()[1]
    assert fallback.is_relative_to(platformdirs.user_state_path(budget_ledger_access.SPENDGUARD_STATE_APP_NAME))
    assert not fallback.is_relative_to(Path(tempfile.gettempdir()))


def test_missing_platformdirs_omits_durable_tier_without_raising(monkeypatch, tmp_path):
    temp_root = tmp_path / RETRY_TEST_TEMP_NAME
    temp_root.mkdir()
    monkeypatch.setattr(config, "HOME", tmp_path / RETRY_TEST_HOME_NAME)
    monkeypatch.setattr(tempfile, "tempdir", str(temp_root))
    monkeypatch.delenv(DURABLE_RETRY_ROOT_ENV_CONTRACT, raising=False)
    monkeypatch.setitem(sys.modules, "platformdirs", None)
    paths = budget_ledger_access.spend_event_retry_paths()
    home_key = hashlib.sha256(str(config.HOME).encode()).hexdigest()
    assert len(paths) == 2
    assert paths[-1] == temp_root / f"{RETRY_TEST_LEGACY_PREFIX}{home_key}{RETRY_TEST_SPOOL_SUFFIX}"
    assert not budget_ledger_access.spend_event_retry_spool_durability(paths[-1])


def test_legacy_os_temp_spend_retry_spool_is_still_drained():
    paths = budget_ledger_access.spend_event_retry_paths()
    with patch.object(budget, "_ledger", return_value=RejectRetryTestLedger()):
        budget._record_spend_event(RETRY_TEST_PROVIDER, RETRY_TEST_MODEL, "realtime", RETRY_TEST_COST,
                                   intent=RETRY_TEST_INTENT)
    payload = json.loads(paths[0].read_text())
    paths[0].unlink()
    ledger_deadletter.append_spend_deadletter_event(paths[-1], payload)
    assert ledger_deadletter.drain_spend_deadletter_events()["committed"] == 1
    assert not paths[-1].read_text().strip()
    current = ledger.SpendLedger()
    try:
        assert current.count_events() == 1
    finally:
        if current._conn is not None:
            current._conn.close()


def test_unwritable_home_capture_gap_lands_in_durable_fallback_and_says_so(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "HOME", tmp_path / RETRY_TEST_HOME_NAME)
    monkeypatch.setenv(DURABLE_RETRY_ROOT_ENV_CONTRACT,
                       str(tmp_path / RETRY_TEST_STATE_NAME))
    paths = budget_ledger_access.spend_event_retry_paths()
    original_open = builtins.open

    def reject_primary_retry_spool(path, *args, **kwargs):
        if str(path) == str(paths[0]):
            raise PermissionError("injected unwritable home spool")
        return original_open(path, *args, **kwargs)

    stderr = io.StringIO()
    with patch.object(budget, "_ledger", return_value=RejectRetryTestLedger()), \
            patch("builtins.open", side_effect=reject_primary_retry_spool), contextlib.redirect_stderr(stderr):
        budget._record_spend_event(RETRY_TEST_PROVIDER, RETRY_TEST_MODEL, "realtime", RETRY_TEST_COST)
    assert json.loads(paths[1].read_text())["event"]["model"] == RETRY_TEST_MODEL
    assert stat.S_IMODE(paths[1].parent.stat().st_mode) == RETRY_TEST_PRIVATE_DIR_MODE
    assert not paths[2].exists()
    assert str(paths[1]) in stderr.getvalue()
    assert "durable across reboot" in stderr.getvalue()


def test_capture_gap_in_os_temp_is_announced_as_not_durable(monkeypatch, tmp_path):
    temp_root = tmp_path / RETRY_TEST_TEMP_NAME
    temp_root.mkdir()
    monkeypatch.setattr(config, "HOME", tmp_path / RETRY_TEST_HOME_NAME)
    monkeypatch.setattr(tempfile, "tempdir", str(temp_root))
    monkeypatch.setenv(DURABLE_RETRY_ROOT_ENV_CONTRACT,
                       str(tmp_path / RETRY_TEST_STATE_NAME))
    paths = budget_ledger_access.spend_event_retry_paths()
    original_open = builtins.open

    def reject_durable_retry_spools(path, *args, **kwargs):
        if str(path) in {str(paths[0]), str(paths[1])}:
            raise PermissionError("injected unwritable durable spools")
        return original_open(path, *args, **kwargs)

    stderr = io.StringIO()
    with patch.object(budget, "_ledger", return_value=RejectRetryTestLedger()), \
            patch("builtins.open", side_effect=reject_durable_retry_spools), contextlib.redirect_stderr(stderr):
        budget._record_spend_event(RETRY_TEST_PROVIDER, RETRY_TEST_MODEL, "realtime", RETRY_TEST_COST)
    assert json.loads(paths[-1].read_text())["event"]["model"] == RETRY_TEST_MODEL
    assert str(paths[-1]) in stderr.getvalue()
    assert "NOT durable" in stderr.getvalue()


def isolated_legacy_promotion_paths(monkeypatch, tmp_path):
    temp_root = tmp_path / RETRY_TEST_TEMP_NAME
    temp_root.mkdir()
    monkeypatch.setattr(config, "HOME", tmp_path / RETRY_TEST_HOME_NAME)
    monkeypatch.setattr(tempfile, "tempdir", str(temp_root))
    monkeypatch.setenv(DURABLE_RETRY_ROOT_ENV_CONTRACT, str(tmp_path / RETRY_TEST_STATE_NAME))
    return tuple(path.resolve() for path in budget_ledger_access.spend_event_retry_paths())


def test_retained_row_in_legacy_temp_spool_is_promoted_to_home_spool(monkeypatch, tmp_path):
    paths = isolated_legacy_promotion_paths(monkeypatch, tmp_path)
    paths[-1].write_text(PROMOTION_TEST_MALFORMED_LINE)
    report = ledger_deadletter.drain_spend_deadletter_events()
    assert paths[0].read_text() == PROMOTION_TEST_MALFORMED_LINE
    assert paths[-1].read_text() == ""
    assert report["promoted"] == 1
    outcome = json.loads(paths[-1].with_name(paths[-1].name + ledger_deadletter.LEDGER_DEADLETTER_OUTCOME_SUFFIX).read_text().splitlines()[-1])
    assert outcome["outcome"] == "promoted"
    assert outcome["reason"] == f"moved to {paths[0]}"


def test_legacy_temp_spool_reached_through_a_symlinked_temp_dir_is_still_promoted(monkeypatch, tmp_path):
    real_temp = tmp_path / RETRY_TEST_TEMP_NAME
    real_temp.mkdir()
    linked_temp = tmp_path / "linked-temp"
    linked_temp.symlink_to(real_temp, target_is_directory=True)
    monkeypatch.setattr(config, "HOME", tmp_path / RETRY_TEST_HOME_NAME)
    monkeypatch.setattr(tempfile, "tempdir", str(linked_temp))
    monkeypatch.setenv(DURABLE_RETRY_ROOT_ENV_CONTRACT, str(tmp_path / RETRY_TEST_STATE_NAME))
    paths = budget_ledger_access.spend_event_retry_paths()
    legacy_path = paths[-1].resolve()
    legacy_path.write_text(PROMOTION_TEST_MALFORMED_LINE)
    assert budget_ledger_access.spend_event_retry_spool_durability(legacy_path) is False
    report = ledger_deadletter.drain_spend_deadletter_events()
    assert paths[0].read_text() == PROMOTION_TEST_MALFORMED_LINE
    assert legacy_path.read_text() == ""
    assert report["promoted"] == 1


def test_retained_row_promotes_to_durable_fallback_when_home_spool_unwritable(monkeypatch, tmp_path):
    paths = isolated_legacy_promotion_paths(monkeypatch, tmp_path)
    paths[-1].write_text(PROMOTION_TEST_MALFORMED_LINE)
    original_append = ledger_deadletter.append_promoted_spend_deadletter_lines

    def reject_home_promotion(path, lines):
        if path == paths[0]:
            raise PermissionError("injected unwritable home spool")
        return original_append(path, lines)

    monkeypatch.setattr(ledger_deadletter, "append_promoted_spend_deadletter_lines", reject_home_promotion)
    report = ledger_deadletter.drain_spend_deadletter_events()
    assert paths[1].read_text() == PROMOTION_TEST_MALFORMED_LINE
    assert paths[-1].read_text() == ""
    assert report["promoted"] == 1


def test_promoted_legacy_charge_keeps_its_original_dedup_key(monkeypatch, tmp_path):
    paths = isolated_legacy_promotion_paths(monkeypatch, tmp_path)
    payload = {"provider": RETRY_TEST_PROVIDER, "model": RETRY_TEST_MODEL, "kind": "realtime",
               "cost": RETRY_TEST_COST, "retry_attempts": ledger_deadletter.LEDGER_DEADLETTER_RETRY_LIMIT}
    line = json.dumps(payload) + "\n"
    paths[-1].write_text(PROMOTION_TEST_MALFORMED_LINE + line)
    report = ledger_deadletter.drain_spend_deadletter_events()
    promoted = json.loads(paths[0].read_text().splitlines()[1])
    expected = hashlib.sha256((str(paths[-1]) + str(1) + line).encode()).hexdigest()
    assert promoted["event"]["dedup_key"] == expected
    assert report["promoted"] == 2


def test_legacy_promotion_is_idempotent_when_target_already_holds_the_line(monkeypatch, tmp_path):
    paths = isolated_legacy_promotion_paths(monkeypatch, tmp_path)
    paths[0].parent.mkdir(parents=True)
    paths[0].write_text(PROMOTION_TEST_MALFORMED_LINE)
    paths[-1].write_text(PROMOTION_TEST_MALFORMED_LINE)
    report = ledger_deadletter.drain_spend_deadletter_events()
    assert paths[0].read_text() == PROMOTION_TEST_MALFORMED_LINE
    assert paths[-1].read_text() == ""
    assert report["promoted"] == 1


def test_legacy_promotion_failure_keeps_rows_in_temp_with_named_reason(monkeypatch, tmp_path):
    paths = isolated_legacy_promotion_paths(monkeypatch, tmp_path)
    paths[-1].write_text(PROMOTION_TEST_MALFORMED_LINE)

    def reject_all_durable_promotions(path, lines):
        raise PermissionError("injected durable spool failure")

    monkeypatch.setattr(ledger_deadletter, "append_promoted_spend_deadletter_lines", reject_all_durable_promotions)
    report = ledger_deadletter.drain_spend_deadletter_events()
    assert paths[-1].read_text() == PROMOTION_TEST_MALFORMED_LINE
    assert report["promoted"] == 0
    assert any("promotion to durable spool failed" in reason for reason in report["retained_reasons"])


def test_uncommitted_drain_promotes_nothing(monkeypatch, tmp_path):
    paths = isolated_legacy_promotion_paths(monkeypatch, tmp_path)
    paths[-1].write_text(PROMOTION_TEST_MALFORMED_LINE)
    with patch.object(ledger_deadletter, "require_ledger_writer_request_live",
                      side_effect=[None, RuntimeError("injected finalization failure")]), \
            pytest.raises(RuntimeError, match="injected finalization failure"):
        ledger_deadletter.drain_spend_deadletter_events()
    assert paths[-1].read_text() == PROMOTION_TEST_MALFORMED_LINE
    assert not paths[0].exists()
    assert not paths[1].exists()


if __name__ == "__main__":
    sys.exit(run_pytest_style(globals()))
