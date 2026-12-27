"""The catalogue check is required once by the final CI gate."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-ci-pricing-check-placement-")

from pathlib import Path

import yaml

CI_PRICING_PLACEMENT_WORKFLOW = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "ci.yml"


def test_ci_pricing_check_is_required_once():
    workflow = yaml.safe_load(CI_PRICING_PLACEMENT_WORKFLOW.read_text())
    jobs = workflow['jobs']
    owners = [name for name, job in jobs.items() for step in job.get('steps', [])
              if step.get('run') == 'spendguard pricing']
    assert len(owners) == 1
    assert owners[0] not in {'gate-plan', 'test', 'coverage', 'dependency-map'}
    assert 'needs' not in jobs[owners[0]]
    aggregate = jobs['tests-passed']
    assert owners[0] in aggregate['needs']
    check = aggregate['steps'][0]
    assert check['env']['PRICING_RESULT'] == '${{ needs.' + owners[0] + '.result }}'
    assert 'test "$PRICING_RESULT" = success' in check['run'].splitlines()


if __name__ == '__main__':
    test_ci_pricing_check_is_required_once()
