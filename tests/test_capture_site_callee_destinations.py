"""Each capture site retains output written by a called function."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-capture-site-callee-destinations-")
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from types import SimpleNamespace
from unittest.mock import patch

MARKER = "callee-marker"


def marker_result(value):
    def write_marker(*args, **kwargs):
        print(MARKER)
        return value
    return write_marker


def captured_site_result(action):
    out, err = StringIO(), StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        result = action()
    return result, out.getvalue(), err.getvalue()


def check_capture_site_destinations():
    from spendguard.analyze.assurance import capability_readiness_gates as readiness
    from spendguard.analyze.spend_reporting import report
    from spendguard.analyze.treasury import overage
    from spendguard.interface import capability_surface_generation as surface, cli, mcp_server
    from spendguard.platform import distribution, fleet, lanes
    from spendguard import claudecode, compaction
    from spendguard.manage.routing import lane_balance

    codes = SimpleNamespace(CLEAN_EXIT=0, LEAK_EXIT=1, INCONCLUSIVE_EXIT=2, PROBE_FAILED_EXIT=3,
                            main=marker_result(0))
    with patch.object(fleet, 'load_protected_lane_tripwire_module', return_value=codes), patch.object(cli, 'check_protected_lane_leaks', side_effect=marker_result(0)):
        evidence, out, err = captured_site_result(lambda: readiness.assess_protected_lane_leak_readiness(context=None, ledger_path=__file__))
        assert MARKER in str(evidence) and MARKER not in out + err

    report_host_out, report_host_err = StringIO(), StringIO()
    def write_report_marker(arguments):
        print(MARKER)
        assert MARKER not in report_host_out.getvalue()
        return 0
    with redirect_stdout(report_host_out), redirect_stderr(report_host_err), patch.object(report, '_install_watchdog', return_value=lambda: None), patch.object(report, 'generate_report', side_effect=write_report_marker):
        report.produce_periodic_spend_report()
    assert MARKER in report_host_out.getvalue() and MARKER not in report_host_err.getvalue()

    with patch.object(claudecode, '_overage_events', side_effect=marker_result([])), patch.object(claudecode, '_overage_windows', return_value=([], None)), patch.object(overage.config, 'db_path', return_value=__file__), patch.object(overage, 'ledger_read_table_exists', return_value=False):
        _, out, err = captured_site_result(overage._compute_overage_status)
        assert MARKER not in out + err

    variant = SimpleNamespace(result_serializer=None)
    with patch.object(surface, 'invoke_capability_tool_variant', side_effect=marker_result(None)):
        result, out, err = captured_site_result(lambda: surface.capture_capability_tool_call(variant, {}))
        assert MARKER in str(result) and MARKER not in out + err

    tripwire_host_out, tripwire_host_err = StringIO(), StringIO()
    def write_tripwire_marker(arguments):
        print(MARKER)
        assert MARKER not in tripwire_host_out.getvalue()
        return 0
    tripwire_codes = SimpleNamespace(**{**vars(codes), 'main': write_tripwire_marker})
    with redirect_stdout(tripwire_host_out), redirect_stderr(tripwire_host_err), patch.object(fleet, 'load_protected_lane_tripwire_module', return_value=tripwire_codes):
        cli.check_protected_lane_leaks(protect_executor='test', protect_provider='test')
    assert MARKER in tripwire_host_out.getvalue() and MARKER not in tripwire_host_err.getvalue()

    with patch.object(mcp_server, '_cc_titles', return_value={}), patch.object(claudecode, 'attribute_overage', side_effect=marker_result({})):
        _, out, err = captured_site_result(lambda: mcp_server.capability_top_conversations_operation({'by': 'overage'}))
        assert MARKER not in out + err

    with patch.object(mcp_server, '_cc_titles', return_value={}), patch.object(claudecode, 'compaction_candidates', side_effect=marker_result(([], (0, 0), {}))), patch.object(compaction, 'compact_snippet', return_value=''):
        _, out, err = captured_site_result(lambda: mcp_server.capability_compaction_candidates_operation({}))
        assert MARKER not in out + err

    arguments = SimpleNamespace(json=True, check=False, roots=None, dry_run=True, version=None)
    with patch.object(distribution, 'parse_distribution_cli_arguments', return_value=arguments), patch.object(distribution, 'distribute_fleet', side_effect=marker_result({'exit_code': 0})):
        _, out, err = captured_site_result(distribution.distribute_command)
        assert MARKER not in out and MARKER in err

    with patch.object(lane_balance, 'lane_bulk_gate_plan', side_effect=marker_result({})):
        _, out, err = captured_site_result(lambda: lanes._run_lane_bulk_gate_cli([], 'test', None, None, None, False, None, None, None, estimate=True))
        assert MARKER not in out and MARKER in err


if __name__ == '__main__':
    check_capture_site_destinations()
    print('capture site callee destinations passed')
