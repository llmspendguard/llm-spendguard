"""Public price and doctor doors announce cached served IDs without checked catalog records."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-served-notice-")

import datetime
import json
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

from spendguard.interface import cli
from spendguard.interface.capability_registry import CAPABILITIES
from spendguard.interface.capability_surface_generation import capture_capability_tool_call
from spendguard.manage.admission.gate import control_gate_runtime
from spendguard.store.reference_data import catalog, pricing

NOTICE_PROVIDER = "anthropic"
NOTICE_UNKNOWN_MODEL = "fixture-served-notice-unknown"


def _write_notice_served_ids(identifiers):
    destination = Path(catalog.CATALOG_CACHE)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(json.dumps({
        "_fetched": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "models": {NOTICE_PROVIDER: identifiers}}))
    catalog._CACHE_MEM["mtime"] = None


def test_served_notice_reaches_cli_api_mcp_and_disappears():
    _write_notice_served_ids([NOTICE_UNKNOWN_MODEL])
    pending = pricing.freshness()[3]
    assert pending[NOTICE_PROVIDER] == [NOTICE_UNKNOWN_MODEL]
    stream = StringIO()
    with redirect_stdout(stream):
        cli.cli_core_check_prices([], "check-prices", [])
    assert NOTICE_UNKNOWN_MODEL in stream.getvalue()
    assert "served models needing vendor check: 1" in stream.getvalue()
    variant = next(cap.variants[0] for cap in CAPABILITIES if cap.semantic_id == "check_prices")
    response = capture_capability_tool_call(variant, {})
    assert response[3][NOTICE_PROVIDER] == [NOTICE_UNKNOWN_MODEL]
    stream = StringIO()
    with redirect_stdout(stream):
        control_gate_runtime("doctor")
    assert "1 served models need vendor check" in stream.getvalue()
    assert "spendguard check-prices" in stream.getvalue()
    _write_notice_served_ids([])
    assert pricing.freshness()[3] == {}
    stream = StringIO()
    with redirect_stdout(stream):
        control_gate_runtime("doctor")
    assert "served models need vendor check" not in stream.getvalue()


if __name__ == "__main__":
    test_served_notice_reaches_cli_api_mcp_and_disappears()
