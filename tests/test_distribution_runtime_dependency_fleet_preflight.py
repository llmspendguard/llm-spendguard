"""Distribution runtime dependency cases."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-distribution-runtime-dependency-")

from _distribution_runtime_dependency_fixture import (
    DISTRIBUTION_FLEET_SECOND_DEPENDENCY, DISTRIBUTION_PIN_DEPENDENCY,
    DISTRIBUTION_PIN_NEW_VERSION, DISTRIBUTION_PIN_OLD_VERSION, distribution_fleet_real_venv_case,
)


def test_distribution_refusal_does_not_block_other_workspace_arming():
    arm_decisions = []
    result, rows, pythons, _, _, _ = distribution_fleet_real_venv_case(
        [{0, 1}, {0}], arm_decisions=arm_decisions)
    assert arm_decisions == [True, False], (arm_decisions, result)
    assert rows[pythons[1]]['straggler_reason']



def test_distribution_refused_consumer_is_not_restarted():
    result, rows, pythons, _, _, _, restarts = distribution_fleet_real_venv_case(
        [{0, 1}, {0}], consumer_restarts=True)
    requested = [call.kwargs['consumer_id'] for call in restarts]
    assert requested == [['1']], (requested, result)
    assert rows['api:2']['straggler_reason'] == rows[pythons[1]]['straggler_reason']
    assert rows[pythons[1]]['straggler_reason']



def test_distribution_mixed_runtime_preflight_proof():
    result, rows, pythons, versions, before, after = distribution_fleet_real_venv_case([{0, 1}, {0}])
    assert versions == [DISTRIBUTION_PIN_NEW_VERSION, DISTRIBUTION_PIN_OLD_VERSION], (versions, result)
    assert before[1] == after[1]
    assert result['exit_code'] != 0 and not result['preflight']['passed']
    assert [failure['surface'] for failure in result['preflight']['failures']] == [pythons[1]]
    assert rows[pythons[1]]['action_taken'] == 'preflight-refused'
    assert DISTRIBUTION_FLEET_SECOND_DEPENDENCY in rows[pythons[1]]['straggler_reason']
    assert DISTRIBUTION_PIN_DEPENDENCY not in rows[pythons[1]]['straggler_reason']
    assert 'preflight' not in (rows[pythons[0]]['straggler_reason'] or '')



def test_distribution_distinct_missing_requirements_proof():
    result, rows, pythons, _, before, after = distribution_fleet_real_venv_case([{0}, {1}])
    assert before == after
    assert result['exit_code'] != 0
    for python, missing, present in zip(pythons, [DISTRIBUTION_FLEET_SECOND_DEPENDENCY, DISTRIBUTION_PIN_DEPENDENCY],
                                         [DISTRIBUTION_PIN_DEPENDENCY, DISTRIBUTION_FLEET_SECOND_DEPENDENCY]):
        assert missing in rows[python]['straggler_reason'] and present not in rows[python]['straggler_reason'], rows[python]



def test_distribution_systemic_preflight_failure_pin():
    result, _, _, versions, before, after = distribution_fleet_real_venv_case([set(), set()])
    assert result['exit_code'] != 0 and len(result['preflight']['failures']) == len(versions)
    assert all(version == DISTRIBUTION_PIN_OLD_VERSION for version in versions)
    assert before == after



def test_distribution_all_preflights_pass_pin():
    result, rows, pythons, versions, _, _ = distribution_fleet_real_venv_case([{0, 1}, {0, 1}])
    assert result['exit_code'] == 0, result
    assert result['preflight']['passed'] and not result['preflight']['failures']
    assert all(version == DISTRIBUTION_PIN_NEW_VERSION for version in versions)
    assert all(rows[python]['action_taken'] not in ('preflight-refused', 'preflight-held') for python in pythons)



if __name__ == '__main__':
    test_distribution_refusal_does_not_block_other_workspace_arming()
    test_distribution_refused_consumer_is_not_restarted()
    test_distribution_mixed_runtime_preflight_proof()
    test_distribution_distinct_missing_requirements_proof()
    test_distribution_systemic_preflight_failure_pin()
    test_distribution_all_preflights_pass_pin()
