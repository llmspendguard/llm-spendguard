"""Offline regression for measured catalogue and exact-model route surfaces."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-exact-model-route-surface-contract-")
import contextlib
import io
import json
from pathlib import Path
import socket
import sys
from unittest.mock import patch

ROUTE_CONTRACT_CHILD_ARG = "--spendguard-route-contract-child"
from _pytest_fixture_bridge import (run_owned_route_child, require_owned_route_child_home,
                                    verify_route_child_rejects_unowned_home)

if ROUTE_CONTRACT_CHILD_ARG not in sys.argv[1:]:
    verify_route_child_rejects_unowned_home(__file__, [ROUTE_CONTRACT_CHILD_ARG], {})
    sys.exit(run_owned_route_child(__file__, [ROUTE_CONTRACT_CHILD_ARG], "spendguard-route-contract-"))
TEST_HOME = require_owned_route_child_home()

import spendguard  # noqa: E402
from spendguard import config, lane_catalog, lane_servability, mcp_server  # noqa: E402
from spendguard.analyze import measurement  # noqa: E402
from spendguard.interface.capability_cli_callable_generation import invoke_callable_cli_command  # noqa: E402
from spendguard.interface.capability_surface_generation import normalize_capability_tool_result  # noqa: E402
from spendguard.platform import lanes as platform_lanes  # noqa: E402

ROUTE_NAME = "capability_exact_model_routes_analyze_measurement_model_route_report_exact_model_route_report"
CATALOG_NAME = "capability_lanes__7_lane_catalog_catalog"
FIXTURE_LANE = "fixture-lane"
FIXTURE_PROVIDER = "fixture-provider"
BASE_MODEL = "fixture-base"
SERVED_MODEL = "fixture-served"
REJECTED_MODEL = "fixture-rejected"
UNSEEN_MODEL = "fixture-unseen"
NO_LANE_PROVIDER = "fixture-other-provider"
ASOF = "2026-01-01T00:00:00+00:00"
DETAIL = {"recent_ok": 2, "recent_fail": 1, "total_ok": 4, "last_ok": ASOF, "last_fail": ASOF}
OBSERVATION = {"served": [BASE_MODEL, SERVED_MODEL], "rejected": [REJECTED_MODEL], "shifted": [],
               "asof": ASOF, "detail": {BASE_MODEL: DETAIL, SERVED_MODEL: DETAIL,
                                         REJECTED_MODEL: {**DETAIL, "recent_ok": 0, "total_ok": 0}}}


def snapshot_route_test_home():
    """Capture all file paths and content so any store creation or mutation is visible."""
    return {str(path.relative_to(TEST_HOME)): b"sqlite shared memory" if path.name.endswith("-shm") else path.read_bytes()
            for path in Path(TEST_HOME).rglob("*") if path.is_file()}


def deny_route_test_network(*args, **kwargs):
    raise AssertionError("route report attempted network access")


@contextlib.contextmanager
def route_surface_fixture():
    assert config.HOME.resolve() == Path(TEST_HOME).resolve()
    assert Path(config.db_path()).resolve().is_relative_to(Path(TEST_HOME).resolve())
    assert Path(config.lane_queue_db_path()).resolve().is_relative_to(Path(TEST_HOME).resolve())
    with contextlib.ExitStack() as stack:
        network = stack.enter_context(patch.object(socket, "socket", side_effect=deny_route_test_network))
        stack.enter_context(patch.object(lane_catalog, "lanes", return_value=[FIXTURE_LANE]))
        stack.enter_context(patch.object(lane_catalog, "lane_provider", return_value=FIXTURE_PROVIDER))
        stack.enter_context(patch.object(lane_catalog, "configured_base", return_value=BASE_MODEL))
        stack.enter_context(patch.object(lane_catalog, "use_names", return_value=[]))
        stack.enter_context(patch.object(lane_servability, "observed_lane_models", return_value=OBSERVATION))
        stack.enter_context(patch("spendguard.analyze.measurement.exact_route_gate_report._exact_route_gate_evidence", return_value={"gates": {"state": {}}, "selection_exclusion": None}))
        stack.enter_context(patch.object(measurement, "observed_lane_models", return_value=OBSERVATION))
        yield
        assert network.call_count == 0


def test_route_report_matches_all_surfaces():
    with route_surface_fixture():
        before = snapshot_route_test_home()
        for provider, model, expected in ((FIXTURE_PROVIDER, SERVED_MODEL, "served"),
                                          (FIXTURE_PROVIDER, REJECTED_MODEL, "rejected"),
                                          (FIXTURE_PROVIDER, UNSEEN_MODEL, "never_observed"),
                                          (NO_LANE_PROVIDER, UNSEEN_MODEL, None)):
            requested = f"{provider}:{model}"
            api = getattr(spendguard, ROUTE_NAME)(model=requested)
            mcp = mcp_server._TOOLS[ROUTE_NAME][2]({"model": requested})
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                found, status = invoke_callable_cli_command("exact-model-routes", ["--model", requested])
            assert found and status == 0
            assert json.loads(output.getvalue()) == mcp == api
            assert api["metered"]["cost_axis"] == "billed"
            assert {"served", "priced", "price", "credentials", "exact_id"} <= api["metered"].keys()
            assert api["summary"]
            assert "Snapshot from recorded evidence and read-only checks" in api["nature"]
            assert "admission at call time" in api["nature"]
            if expected is None:
                assert not api["lanes"]
            else:
                route = next(row for row in api["lanes"] if row["lane"] == FIXTURE_LANE)
                assert route["verdict"] == expected
                assert route["cost_axis"] == "plan-covered ($0 billed)"
                assert route["declared_base"] is (model == BASE_MODEL)
                if expected == "served":
                    for field, value in DETAIL.items():
                        assert route[field] == value
        for malformed in ("", FIXTURE_PROVIDER, ":model", "provider:", "provider:model:extra"):
            try:
                getattr(spendguard, ROUTE_NAME)(model=malformed)
            except ValueError as exc:
                assert "provider:model" in str(exc)
            else:
                raise AssertionError(f"accepted malformed model: {malformed!r}")
        assert snapshot_route_test_home() == before


def test_catalogue_declared_and_measured_on_all_surfaces():
    with route_surface_fixture():
        before = snapshot_route_test_home()
        api = getattr(spendguard, CATALOG_NAME)()
        mcp = mcp_server._TOOLS[CATALOG_NAME][2]({})
        assert normalize_capability_tool_result(api) == mcp
        assert api[FIXTURE_LANE]["base"] == BASE_MODEL
        assert set(api[FIXTURE_LANE]["measured"]["served"]) == {BASE_MODEL, SERVED_MODEL}
        output = io.StringIO()
        with patch.object(platform_lanes, "lane_summary_lines", return_value=[]), contextlib.redirect_stdout(output):
            platform_lanes.main(["--catalog"])
        rendered = output.getvalue().lower()
        assert "declared base model per lane" in rendered
        assert all(value.lower() in rendered for value in (BASE_MODEL, SERVED_MODEL, REJECTED_MODEL, ASOF))
        with patch.object(lane_servability, "observed_lane_models", return_value={
                "served": [], "rejected": [], "shifted": [], "asof": None, "detail": {}}), \
                patch.object(measurement, "observed_lane_models", return_value={
                    "served": [], "rejected": [], "shifted": [], "asof": None, "detail": {}}), \
                patch.object(platform_lanes, "lane_summary_lines", return_value=[]), \
                contextlib.redirect_stdout(io.StringIO()) as empty_output:
            platform_lanes.main(["--catalog"])
        assert "no measured calls yet" in empty_output.getvalue().lower()
        assert snapshot_route_test_home() == before


def test_route_report_reads_real_observation_without_writing():
    from spendguard import calls
    from spendguard.store.configuration import ledger_connection

    calls.record_call(provider=FIXTURE_PROVIDER, model=SERVED_MODEL, kind="subscription", cost=0,
                      executor=FIXTURE_LANE, outcome="ok")
    with contextlib.ExitStack() as stack:
        network = stack.enter_context(patch.object(socket, "socket", side_effect=deny_route_test_network))
        stack.enter_context(patch.object(lane_catalog, "lanes", return_value=[FIXTURE_LANE]))
        stack.enter_context(patch.object(lane_catalog, "lane_provider", return_value=FIXTURE_PROVIDER))
        stack.enter_context(patch.object(lane_catalog, "configured_base", return_value=BASE_MODEL))
        stack.enter_context(patch("spendguard.analyze.measurement.exact_route_gate_report._exact_route_gate_evidence", return_value={"gates": {"state": {}}, "selection_exclusion": None}))
        opener = stack.enter_context(patch.object(ledger_connection, "open_ledger_connection",
                                                  wraps=ledger_connection.open_ledger_connection))
        before = snapshot_route_test_home()
        report = getattr(spendguard, ROUTE_NAME)(model=f"{FIXTURE_PROVIDER}:{SERVED_MODEL}")
        assert report["lanes"][0]["verdict"] == "served"
        assert report["lanes"][0]["total_ok"] >= 1
        after = snapshot_route_test_home()
        assert after == before, {k: (len(before.get(k, b"")), len(after.get(k, b""))) for k in before.keys() | after.keys() if before.get(k) != after.get(k)}
        assert opener.call_count
        for opened in opener.call_args_list:
            assert opened.args[0] == Path(config.db_path()).resolve().as_uri() + "?mode=ro"
            assert opened.kwargs["uri"] is True and opened.kwargs["tune"] is False
        assert network.call_count == 0


def test_route_read_failures_are_unavailable():
    from spendguard.store.call_corpus import call_corpus_accessors
    from spendguard.store.spend_search import ledger_read_accessors
    from spendguard.manage import admission
    from spendguard.store import reference_data
    from spendguard import ledger
    from spendguard.manage.admission.gate import SpendGateRefused

    requested = f"{FIXTURE_PROVIDER}:{SERVED_MODEL}"
    observe = lane_servability.observed_lane_models
    with route_surface_fixture(), \
            patch.object(lane_servability, "observed_lane_models", wraps=observe), \
            patch.object(measurement, "observed_lane_models", wraps=observe), \
            patch.object(call_corpus_accessors, "resolve_calls_lane_model_outcomes", side_effect=OSError("read")):
        api = getattr(spendguard, ROUTE_NAME)(model=requested)
        assert api["lanes"][0]["status"] == "unavailable"
        assert api["lanes"][0]["verdict"] is None
        assert api["lanes"][0]["error_class"] == "OSError"
        assert "evidence unavailable for" in api["summary"]
        assert mcp_server._TOOLS[ROUTE_NAME][2]({"model": requested}) == api
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            invoke_callable_cli_command("exact-model-routes", ["--model", requested])
        assert json.loads(output.getvalue()) == api
        assert getattr(spendguard, CATALOG_NAME)()[FIXTURE_LANE]["measured"]["status"] == "unavailable"
        assert mcp_server._TOOLS[CATALOG_NAME][2]({})[FIXTURE_LANE]["measured"]["status"] == "unavailable"
        with patch.object(platform_lanes, "lane_summary_lines", return_value=[]), contextlib.redirect_stdout(io.StringIO()) as output:
            platform_lanes.main(["--catalog"])
        assert "evidence unavailable" in output.getvalue()

    with route_surface_fixture(), \
            patch.object(lane_servability, "observed_lane_models", wraps=observe), \
            patch.object(ledger_read_accessors, "resolve_read_call_lane_outcomes", side_effect=OSError("read")):
        result = getattr(spendguard, ROUTE_NAME)(model=requested)
        assert result["lanes"][0]["status"] == "unavailable"
        assert result["lanes"][0]["error_class"] == "OSError"

    for owner, name in ((admission, "exact_route_preflight"), (admission, "route_metered_readiness"),
                        (reference_data, "route_model_price")):
        with route_surface_fixture(), contextlib.ExitStack() as stack:
            if name != "exact_route_preflight":
                stack.enter_context(patch.object(admission, "exact_route_preflight",
                                                 return_value={"served": "served", "priced": True}))
            if name == "route_metered_readiness":
                stack.enter_context(patch.object(reference_data, "route_model_price", return_value={}))
            stack.enter_context(patch.object(owner, name, side_effect=OSError("read")))
            result = getattr(spendguard, ROUTE_NAME)(model=requested)
            assert result["metered"]["status"] == "unavailable", name
            assert result["metered"]["error_class"] == "OSError"
            assert "evidence unavailable for metered" in result["summary"]
            assert mcp_server._TOOLS[ROUTE_NAME][2]({"model": requested}) == result
            with contextlib.redirect_stdout(io.StringIO()) as output:
                invoke_callable_cli_command("exact-model-routes", ["--model", requested])
            assert json.loads(output.getvalue()) == result
    for error in (SpendGateRefused("refused"), ledger.LockedError("locked")):
        with route_surface_fixture(), patch.object(admission, "exact_route_preflight", side_effect=error):
            try:
                getattr(spendguard, ROUTE_NAME)(model=requested)
            except type(error):
                pass
            else:
                raise AssertionError("governance stop was swallowed")
    with route_surface_fixture(), patch.object(reference_data, "route_model_price", side_effect=ValueError("read")):
        result = getattr(spendguard, ROUTE_NAME)(model=requested)
        assert result["metered"]["status"] == "unavailable"
        assert result["metered"]["error_class"] == "ValueError"


if __name__ == "__main__":
    test_catalogue_declared_and_measured_on_all_surfaces()
    test_route_report_matches_all_surfaces()
    test_route_report_reads_real_observation_without_writing()
    test_route_read_failures_are_unavailable()
    print("[OK] exact-model route and catalogue surfaces: 4 cases")
