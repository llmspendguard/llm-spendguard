"""Doctor and both receipt forms expose launchd failures and uncertainty."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-launchd-health-surfaces-")
import contextlib
import io
from unittest.mock import patch

from spendguard import gate
from spendguard.analyze.spend_reporting import receipt_render
from spendguard.analyze.measurement import reliability
from spendguard.platform import platform_accessors


SURFACE_FIXTURES = (
    {"status": "RED", "jobs": [{"label": "fixture.job", "status": "RED", "detail": "exit 78",
                                "remediation": "repair configuration"}]},
    {"status": "UNKNOWN", "jobs": [{"label": "fixture.job", "status": "UNKNOWN", "detail": "timeout"}]},
)

for fixture in SURFACE_FIXTURES:
    with patch.object(platform_accessors, "resolve_launchd_host_health", return_value=fixture), \
            patch.object(reliability, "launchd_receipt_health",
                         return_value=f"launchd {fixture['status']} — fixture.job"), \
            patch.object(gate, "install"), patch.object(gate, "_stale_editable_install", return_value=(False, None, None)):
        captured = io.StringIO()
        with contextlib.redirect_stdout(captured):
            gate._cli("doctor")
        doctor_output = captured.getvalue()
        assert f"fixture.job: {fixture['status']}" in doctor_output
        assert fixture['jobs'][0]['detail'] in doctor_output
        if fixture['status'] == "RED":
            assert fixture['jobs'][0]['remediation'] in doctor_output
        tally = {"api": {}, "remote": {}, "external": {}}
        assert f"launchd {fixture['status']}" in receipt_render.render_tally(tally)
        assert f"launchd {fixture['status']}" in receipt_render.render_line(tally)

print("OK test_launchd_health_surfaces: RED and UNKNOWN on doctor and receipts")
