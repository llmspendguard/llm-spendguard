"""Retry evidence survives reboot when a durable fallback is writable."""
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

from _pytest_fixture_bridge import align_test_startup_home, run_pytest_style

align_test_startup_home(prefix=__name__)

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


if __name__ == "__main__":
    sys.exit(run_pytest_style(globals()))
