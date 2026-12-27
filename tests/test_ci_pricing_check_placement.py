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
    assert owners[0] == 'pricing-check'
    assert 'needs' not in jobs[owners[0]]
    aggregate = jobs['tests-passed']
    assert owners[0] in aggregate['needs']
    check = aggregate['steps'][-1]
    assert check['env']['PRICING_RESULT'] == '${{ needs.' + owners[0] + '.result }}'
    assert 'test "$PRICING_RESULT" = success' in check['run'].splitlines()


def test_ci_price_freshness_warns_once_in_pricing_check():
    workflow = yaml.safe_load(CI_PRICING_PLACEMENT_WORKFLOW.read_text())
    jobs = workflow['jobs']
    owners = [(name, step, line.strip()) for name, job in jobs.items()
              for step in job.get('steps', []) for line in step.get('run', '').splitlines()
              if line.strip().startswith('spendguard check-prices')]
    assert len(owners) == 1
    assert owners[0][0] == 'pricing-check'
    assert owners[0][2] == 'spendguard check-prices || true'
    pricing_steps = jobs['pricing-check']['steps']
    assert pricing_steps.index(owners[0][1]) > next(index for index, step in enumerate(pricing_steps)
                                                  if step.get('run') == 'spendguard pricing')
    assert all('spendguard check-prices' not in step.get('run', '')
               for step in jobs['test']['steps'])


if __name__ == '__main__':
    test_ci_pricing_check_is_required_once()
    test_ci_price_freshness_warns_once_in_pricing_check()
