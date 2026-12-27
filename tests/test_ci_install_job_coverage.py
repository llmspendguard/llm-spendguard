"""A new job using the shared CI install must be covered by the cache guard."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-ci-install-job-coverage-")

from copy import deepcopy

import yaml

from test_ci_environment_cache import (
    CI_CACHE_INSTALL_LINES,
    CI_CACHE_NOOP_COMMAND,
    CI_CACHE_UNUSED_FIELD,
    CI_ENV_WORKFLOW,
    parse_ci_cache_run_lines,
    verify_ci_environment_cache_contract,
)

CI_INSTALL_JOB_ADDED = "pricing-check"


def test_ci_added_install_job_rejects_unused_scalar():
    workflow = yaml.load(CI_ENV_WORKFLOW.read_text(), Loader=yaml.BaseLoader)
    workflow["jobs"][CI_INSTALL_JOB_ADDED] = deepcopy(workflow["jobs"]["tests-passed"])
    install_step = next(step for step in workflow["jobs"][CI_INSTALL_JOB_ADDED]["steps"]
                        if CI_CACHE_INSTALL_LINES[-1] in parse_ci_cache_run_lines(step.get("run", "")))
    install_step["run"] = install_step["run"].replace(CI_CACHE_INSTALL_LINES[-1], CI_CACHE_NOOP_COMMAND)
    workflow[CI_CACHE_UNUSED_FIELD] = CI_CACHE_INSTALL_LINES[-1]
    try:
        verify_ci_environment_cache_contract(yaml.dump(workflow))
    except AssertionError:
        pass
    else:
        raise AssertionError("Install command in an added job's unused YAML scalar was accepted")


if __name__ == "__main__":
    test_ci_added_install_job_rejects_unused_scalar()
