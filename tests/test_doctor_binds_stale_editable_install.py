"""Doctor warns about editable metadata lag and continues to bind genuine install drift."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-doctor-binds-stale-editable-install-")
import os
import sys
import io
import tempfile
import contextlib
import pathlib
from unittest.mock import patch

os.environ.setdefault("SPENDGUARD_HOME", tempfile.mkdtemp(prefix="sg-freshness-"))
os.environ.setdefault("SPENDGUARD_TEST_ISOLATED", "1")
os.environ.setdefault("SPENDGUARD_NO_AUTOINSTALL", "1")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from _script_checks import record_script_check  # noqa: E402

import spendguard  # noqa: E402
from spendguard.platform import platform_accessors  # noqa: E402
from spendguard import config, fleet, gate  # noqa: E402

config.HOME = pathlib.Path(os.environ["SPENDGUARD_HOME"])

fails = []
PINNED_CONSUMER_VENV = "/isolated/consumer"
PINNED_CONSUMER_VERSION = "0.14.0"
RESOLVED_REPOSITORY_PATH = "/resolved/repo"
SINGLE_EDITABLE_RECORD = "isolated.dist-info"


# ── A. _stale_editable_install(): code != metadata -> STALE; == -> fresh; unreadable -> NOT a skew ───────────────────
import importlib.metadata as _im  # noqa: E402
_orig_ver = _im.version
with patch.object(gate, "_editable_install_record_paths", return_value=[SINGLE_EDITABLE_RECORD]):
    try:
        _im.version = lambda n: "0.0.1-ancient"
        stale, code, meta = gate._stale_editable_install()
        record_script_check(fails, "code != metadata -> STALE", stale is True and meta == "0.0.1-ancient" and code == spendguard.__version__,
           extra=f"stale={stale} code={code} meta={meta}")
        _im.version = lambda n: spendguard.__version__
        stale2, _, _ = gate._stale_editable_install()
        record_script_check(fails, "code == metadata -> fresh (not stale)", stale2 is False)

        def _raise(n):
            raise _im.PackageNotFoundError(n)
        _im.version = _raise
        stale3, _, meta3 = gate._stale_editable_install()
        record_script_check(fails, "metadata UNREADABLE -> NOT a skew (meta None; never flag on a failed read)", stale3 is False and meta3 is None)
    finally:
        _im.version = _orig_ver

# Duplicate RECORD-owned installations remain drift even if the selected version matches.
with patch.object(_im, "version", return_value=spendguard.__version__), \
     patch("site.getsitepackages", return_value=["isolated-site"]), \
     patch.object(_im, "distributions", return_value=[
         type("Record", (), {"metadata": {"Name": "llm-spendguard"}, "_path": pathlib.Path(name),
                              "read_text": lambda self, key: "record"})()
         for name in ("first.dist-info", "second.dist-info")]):
    duplicate_stale, _, _ = gate._stale_editable_install()
    record_script_check(fails, "duplicate install records are drift", duplicate_stale is True)

# ── B. doctor EXITS NON-ZERO on a skew (binds); status does not; a fresh install exits 0 ─────────────────────────────
from spendguard import metadata_audit as _ma  # noqa: E402
_o_sei, _o_install, _o_bh = gate._stale_editable_install, gate.install, _ma.backbone_health
_o_consumer_drift = fleet.consumer_install_drift
_o_registration_status = fleet.enforcing_interpreter_registration_status
_original_stale_editable_startup_probe = platform_accessors.resolve__startup_gate_active
_original_stale_editable_enforcement_probe = gate._enforcement_armed
try:
    # These tests vary install/advisor health, independently of the host interpreter startup hook.
    platform_accessors.resolve__startup_gate_active = lambda _python: True
    gate._enforcement_armed = lambda: True
    _ma.backbone_health = lambda: {"cache": {"present": True, "models": 1, "age_days": 0}, "ok": True, "drift": []}
    gate.install = lambda *a, **k: None                    # don't patch the real SDKs in the test process
    fleet.consumer_install_drift = lambda: []
    fleet.enforcing_interpreter_registration_status = lambda: {
        "registered": True, "error": None, "python_executable": sys.executable}
    gate._stale_editable_install = lambda: (True, "9.9.9", "0.0.1")   # simulate a stale editable install

    _buf = io.StringIO()
    with patch.object(gate, "_editable_install_record_paths", return_value=[SINGLE_EDITABLE_RECORD]), \
         contextlib.redirect_stdout(_buf):
        rc = gate._cli("doctor")
    out = _buf.getvalue()
    record_script_check(fails, "doctor warns without failing on metadata lag", rc == 0, extra=f"rc={rc}")
    record_script_check(fails, "doctor names editable metadata lag", "editable metadata lags source" in out)
    record_script_check(fails, "doctor recommends sanctioned deploy",
       "spendguard deploy" in out, extra=out)

    with patch.object(gate, "_stale_editable_install", return_value=(True, "9.9.9", "9.9.9")), \
         patch.object(gate, "_editable_install_record_paths", return_value=["first.dist-info", "second.dist-info"]), \
         contextlib.redirect_stdout(_duplicate_output := io.StringIO()):
        gate._cli("doctor")
    _duplicate_text = _duplicate_output.getvalue()
    record_script_check(fails, "equal versions report duplicate records and remediation",
       "duplicate install records: first.dist-info, second.dist-info" in _duplicate_text
       and "spendguard deploy" in _duplicate_text and "editable metadata lags source" not in _duplicate_text)

    with contextlib.redirect_stdout(io.StringIO()):
        rc_status = gate._cli("status")
    record_script_check(fails, "status does NOT bind (exit 0) even on a skew — only the diagnostic doctor binds", rc_status == 0,
       extra=f"rc_status={rc_status}")

    gate._stale_editable_install = lambda: (False, "9.9.9", "9.9.9")   # a FRESH install (code == metadata)
    with contextlib.redirect_stdout(_fresh_doctor_output := io.StringIO()):
        rc_fresh = gate._cli("doctor")
    record_script_check(fails, "doctor on a FRESH install exits 0", rc_fresh == 0,
       extra=f"rc_fresh={rc_fresh}; output={_fresh_doctor_output.getvalue()}")

    fleet.consumer_install_drift = lambda: [{
        "venv": PINNED_CONSUMER_VENV, "metadata_version": PINNED_CONSUMER_VERSION,
        "remediation": (f"{PINNED_CONSUMER_VENV}/bin/python -m pip install -e "
                        f"{RESOLVED_REPOSITORY_PATH}")}]
    with contextlib.redirect_stdout(_buf := io.StringIO()):
        rc_pinned = gate._cli("doctor")
    pinned_out = _buf.getvalue()
    record_script_check(fails, "doctor binds a pinned consumer install", rc_pinned == 1)
    record_script_check(fails, "doctor names venv, version skew, and exact editable remediation",
       PINNED_CONSUMER_VENV in pinned_out and f"install pinned v{PINNED_CONSUMER_VERSION}" in pinned_out
       and f"{PINNED_CONSUMER_VENV}/bin/python -m pip install -e {RESOLVED_REPOSITORY_PATH}" in pinned_out)
finally:
    platform_accessors.resolve__startup_gate_active = _original_stale_editable_startup_probe
    gate._enforcement_armed = _original_stale_editable_enforcement_probe
    gate._stale_editable_install, gate.install, _ma.backbone_health = _o_sei, _o_install, _o_bh
    fleet.consumer_install_drift = _o_consumer_drift
    fleet.enforcing_interpreter_registration_status = _o_registration_status

print(f"\n{'OK' if not fails else 'FAIL'} test_doctor_binds_stale_editable_install: {len(fails)} failure(s)")
sys.exit(1 if fails else 0)
