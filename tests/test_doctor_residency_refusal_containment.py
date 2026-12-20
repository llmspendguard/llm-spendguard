"""Expected bounded residency refusals degrade doctor without weakening ledger reads."""
import contextlib
import io
import logging
import os
from pathlib import Path
from unittest.mock import patch

from _pytest_fixture_bridge import align_test_startup_home

DOCTOR_RESIDENCY_REFUSAL_HOME_PREFIX = "doctor-residency-refusal-"
align_test_startup_home(DOCTOR_RESIDENCY_REFUSAL_HOME_PREFIX)

import spendguard
from spendguard import budget, calls, claudecode, config, gate, ledger_read, setup
from spendguard.platform import platform_accessors

DOCTOR_RESIDENCY_SCHEMA_REASON = "injected missing residency schema"
DOCTOR_RESIDENCY_CONTINUATION_LINE = "delegation lanes ready: injected continuation"
DOCTOR_RESIDENCY_TRACEBACK_MARKER = "Traceback (most recent call last)"
from spendguard.interface.capability_registry import CAPABILITIES

DOCTOR_RESIDENCY_COMMAND = next(surface.names[0] for capability in CAPABILITIES
                                if capability.semantic_id == "residency_refresh"
                                for surface in capability.surfaces if surface.surface == "CLI")
DOCTOR_RESIDENCY_STALE_LINE = f"residency : unknown (never refreshed; run spendguard {DOCTOR_RESIDENCY_COMMAND})"


def run_doctor_residency_refusal_containment():
    spendguard.require()
    assert config.HOME == Path(os.environ["SPENDGUARD_HOME"])
    assert Path(config.db_path()).parent == config.HOME
    budget._ledger()  # Initialize only the isolated fixture's schema before doctor status reads.
    calls._calls_db()
    refusal_cases = (
        ledger_read.LedgerReadTimeout(ledger_read.DEFAULT_LEDGER_READ_TIME_BUDGET_S),
        ledger_read.LedgerReadSchemaError(DOCTOR_RESIDENCY_SCHEMA_REASON),
    )
    for refusal in refusal_cases:
        @contextlib.contextmanager
        def inject_doctor_residency_connection_refusal(path=None, refusal_to_raise=refusal):
            assert path is None or Path(path).parent == config.HOME
            raise refusal_to_raise
            yield  # The injected failure happens at context entry, before any ledger can open.

        doctor_output = io.StringIO()
        doctor_errors = io.StringIO()
        refusal_logs = io.StringIO()
        refusal_handler = logging.StreamHandler(refusal_logs)
        refusal_handler.setLevel(logging.WARNING)
        refusal_logger = logging.getLogger("spendguard")
        refusal_logger.addHandler(refusal_handler)
        try:
            with patch.object(ledger_read, "_ledger_read_connection",
                              inject_doctor_residency_connection_refusal):
                try:
                    ledger_read.read_cc_residency_totals()
                except ledger_read.LedgerReadError as caught_refusal:
                    assert caught_refusal is refusal, "containment refusal must retain its typed identity"
                else:
                    raise AssertionError("bounded read must refuse instead of returning partial totals")
            # The explicit refresh retains the typed refusal. Doctor itself is cache-only and
            # must neither touch this reader nor turn the refusal into a traceback.
            with patch.object(ledger_read, "read_cc_residency_totals", side_effect=refusal), \
                    patch.object(setup, "_startup_gate_active", return_value=True), \
                    patch("spendguard.manage.admission.bulkgate.require_eval", return_value=False), \
                    patch.object(platform_accessors, "resolve_consumer_install_drift", return_value=[]), \
                    patch.object(platform_accessors, "resolve_enforcing_interpreter_registration_status",
                                 return_value={"registered": True, "error": None}), \
                    patch.object(platform_accessors, "resolve_reconcile_registered_host_installations",
                                 return_value={"escapes": [], "gaps": [], "complete": True, "discovered": []}), \
                    patch("spendguard.delegate_router.delegation_doctor_line",
                          return_value=DOCTOR_RESIDENCY_CONTINUATION_LINE), \
                    contextlib.redirect_stdout(doctor_output), \
                    contextlib.redirect_stderr(doctor_errors):
                try:
                    claudecode.refresh_residency_summary_cache()
                except ledger_read.LedgerReadError as caught_refresh_refusal:
                    assert caught_refresh_refusal is refusal
                else:
                    raise AssertionError("explicit residency refresh must preserve the typed refusal")
                assert claudecode.residency_summary_lines(DOCTOR_RESIDENCY_COMMAND) == [DOCTOR_RESIDENCY_STALE_LINE]
                assert gate._cli("doctor") == 0
        finally:
            refusal_logger.removeHandler(refusal_handler)
        rendered_doctor = doctor_output.getvalue()
        assert DOCTOR_RESIDENCY_STALE_LINE in rendered_doctor
        assert DOCTOR_RESIDENCY_CONTINUATION_LINE in rendered_doctor
        assert DOCTOR_RESIDENCY_TRACEBACK_MARKER not in rendered_doctor
        assert DOCTOR_RESIDENCY_TRACEBACK_MARKER not in doctor_errors.getvalue()
        assert not refusal_logs.getvalue(), refusal_logs.getvalue()
    print("Doctor residency refusals: typed fail-closed reads; named status gaps; continuation and exit zero")


if __name__ == "__main__":
    run_doctor_residency_refusal_containment()
