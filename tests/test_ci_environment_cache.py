"""Parse the fixed YAML execution contract; unused scalar text is never evidence."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-ci-environment-cache-")
from copy import deepcopy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

import yaml

CI_ENV_WORKFLOW = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "ci.yml"
CI_CACHE_STRICT_JOBS = ("test", "tests-passed", "pricing-check")
CI_CACHE_INSTALL_JOBS = (
    "test", "tests-passed", "pricing-check", "readiness-evidence", "readiness-partition", "readiness",
)
CI_CACHE_REUSE_CONDITION = "needs.gate-plan.outputs.reused != 'true'"
CI_CACHE_FINAL_CONDITION = "always() && " + CI_CACHE_REUSE_CONDITION
CI_CACHE_VERIFICATION_CONDITION = "${{ always() && needs.test.result == 'success' }}"
CI_CACHE_ACTION_NAME = "actions/cache"
CI_CACHE_PYTHON_VERSIONS_BY_JOB = {
    "pricing-check": ["3.11"],
}
CI_CACHE_VERSION_MATRIX_EXPRESSION = "${{ fromJSON(needs.gate-plan.outputs.python-versions) }}"
CI_CACHE_VERSION_OUTPUT_EXPRESSION = "${{ steps.plan.outputs.python-versions }}"
CI_CACHE_VERSION_EVENTS = {
    "pull_request": ["3.11"],
    "push": ["3.11", "3.14"],
    "schedule": ["3.11", "3.14"],
    "workflow_dispatch": ["3.11", "3.14"],
    "unknown_event": ["3.11", "3.14"],
}
CI_CACHE_REQUIRED_ENV = {"CI_TEST_EXTRAS": ".[openai,anthropic,otel,chat,dev]", "CI_PYDANTIC_FLOOR": "pydantic>=2"}
CI_CACHE_EXPECTED_COUNT = 1
CI_CACHE_INSTALL_LINES = (
    'if [ ! -x "${CI_TEST_VENV}/bin/python" ]; then',
    'uv venv --python "${{ steps.python.outputs.python-path }}" "$CI_TEST_VENV"',
    'fi',
    'echo "${PWD}/${CI_TEST_VENV}/bin" >> "$GITHUB_PATH"',
    'uv pip install --python "${CI_TEST_VENV}/bin/python" -e "$CI_TEST_EXTRAS" "$CI_PYDANTIC_FLOOR"',
)
CI_SHARD_INSTALL_LINES = CI_CACHE_INSTALL_LINES[1:2] + CI_CACHE_INSTALL_LINES[3:]
CI_CACHE_ACTION_INPUTS = {
    "astral-sh/setup-uv": {"enable-cache": "true", "cache-dependency-glob": "pyproject.toml"},
    "actions/cache": {
        "path": "${{ env.CI_TEST_VENV }}\n${{ env.TIKTOKEN_CACHE_DIR }}\n",
        "key": "${{ env.CI_TEST_CACHE_REVISION }}-${{ runner.os }}-${{ runner.arch }}-${{ steps.python.outputs.python-version }}-${{ hashFiles('pyproject.toml', '.github/workflows/ci.yml') }}",
    },
    "actions/setup-python": {"python-version": "${{ matrix.python-version }}"},
}
CI_CACHE_DISABLED_FIELDS = ("if", "continue-on-error", "defaults", "shell", "working-directory")
CI_CACHE_NOOP_COMMAND = "true"
CI_CACHE_UNUSED_FIELD = "x-unused-contract-evidence"
CI_BYTECODE_ENV_KEY = "UV_COMPILE_BYTECODE"
CI_BYTECODE_ENABLED_VALUE = "1"
CI_BYTECODE_INSTALL_COMMAND = "uv pip install"
CI_OFFLINE_PROXY_REFERENCE = "CI_OFFLINE_PROXY"
CI_OFFLINE_NAME_MARKER = "offline"
CI_TIKTOKEN_PREPARATION_COMMAND = "scripts/test/chunked_suite.py --prepare-tiktoken-cache"
CI_TIKTOKEN_INLINE_WARM_COMMAND = "tiktoken.get_encoding"
CI_TIKTOKEN_FAULT_JOB = "readiness-evidence"


def parse_ci_cache_run_lines(run_text):
    """Parse blank/comment lines from the fixed shell command format."""
    return tuple(line.strip() for line in run_text.splitlines()
                 if line.strip() and not line.lstrip().startswith("#"))


def verify_ci_cache_active_node(node, allowed_if=None):
    overrides = set(CI_CACHE_DISABLED_FIELDS).intersection(node)
    assert overrides == ({"if"} if allowed_if else set()), "Conditional/overridden CI execution"
    if allowed_if:
        assert node["if"] == allowed_if
    assert not node.get("env"), "CI environment shadowing"


def verify_ci_shared_install_job_contract(job_name, job):
    steps = job["steps"]
    install_steps = [step for step in steps if CI_CACHE_INSTALL_LINES[-1] in
                     parse_ci_cache_run_lines(step.get("run", ""))]
    assert len(install_steps) == CI_CACHE_EXPECTED_COUNT, f"{job_name}: shared install command"
    verification_condition = CI_CACHE_VERIFICATION_CONDITION if job_name == "tests-passed" else None
    verify_ci_cache_active_node(install_steps[0], verification_condition)
    cache_steps = [step for step in steps if
                   step.get("uses", "").partition("@")[0] == CI_CACHE_ACTION_NAME]
    assert len(cache_steps) == CI_CACHE_EXPECTED_COUNT, f"{job_name}: cache step"
    verify_ci_cache_active_node(cache_steps[0], verification_condition)
    assert steps.index(cache_steps[0]) < steps.index(install_steps[0])
    expected_cache = deepcopy(CI_CACHE_ACTION_INPUTS[CI_CACHE_ACTION_NAME])
    if job_name == "test":
        expected_cache["path"] = "${{ env.TIKTOKEN_CACHE_DIR }}\n"
        expected_cache["key"] += "-tiktoken-only"
    assert cache_steps[0]["with"] == expected_cache, f"{job_name}: cache inputs"


def verify_ci_environment_cache_contract(workflow_text):
    # BaseLoader preserves GitHub scalar spellings, including the key 'on'.
    workflow = yaml.load(workflow_text, Loader=yaml.BaseLoader)
    assert not set(CI_CACHE_DISABLED_FIELDS).intersection(workflow)
    for key, value in CI_CACHE_REQUIRED_ENV.items():
        assert workflow["env"][key] == value
    assert workflow["env"]["CI_TEST_VENV"]
    assert workflow["env"]["TIKTOKEN_CACHE_DIR"]
    jobs = workflow["jobs"]
    for job_name in CI_CACHE_INSTALL_JOBS:
        verify_ci_shared_install_job_contract(job_name, jobs[job_name])
    for job_name, job in jobs.items():
        if job_name in CI_CACHE_INSTALL_JOBS:
            continue
        assert all(CI_CACHE_INSTALL_LINES[-1] not in parse_ci_cache_run_lines(step.get("run", ""))
                   for step in job.get("steps", [])), f"{job_name}: unguarded installer"
    for job_name in CI_CACHE_STRICT_JOBS:
        job = workflow["jobs"][job_name]
        install_lines = CI_SHARD_INSTALL_LINES if job_name == "test" else CI_CACHE_INSTALL_LINES
        assert set(CI_CACHE_DISABLED_FIELDS).intersection(job) == ({"if"} if job_name in ("test", "tests-passed") else set())
        if job_name == "tests-passed":
            assert job["if"] == CI_CACHE_FINAL_CONDITION
        if job_name == "test":
            assert job["if"] == CI_CACHE_REUSE_CONDITION
        assert not set(workflow["env"]).intersection(job.get("env", {}))
        if job_name in CI_CACHE_PYTHON_VERSIONS_BY_JOB:
            assert job["strategy"]["matrix"]["python-version"] == CI_CACHE_PYTHON_VERSIONS_BY_JOB[job_name]
        else:
            assert job["strategy"]["matrix"]["python-version"] == CI_CACHE_VERSION_MATRIX_EXPRESSION
        assert not set(("include", "exclude")).intersection(job["strategy"]["matrix"])
        steps = job["steps"]
        install_steps = [step for step in steps if "run" in step
                         and parse_ci_cache_run_lines(step["run"]) == install_lines]
        assert len(install_steps) == CI_CACHE_EXPECTED_COUNT
        verification_condition = CI_CACHE_VERIFICATION_CONDITION if job_name == "tests-passed" else None
        verify_ci_cache_active_node(install_steps[0], verification_condition)
        for action, required_inputs in CI_CACHE_ACTION_INPUTS.items():
            action_steps = [step for step in steps if step.get("uses", "").partition("@")[0] == action]
            assert len(action_steps) == CI_CACHE_EXPECTED_COUNT
            action_step = action_steps[0]
            verify_ci_cache_active_node(action_step, verification_condition)
            assert action_step["uses"].partition("@")[2]
            expected_inputs = deepcopy(required_inputs)
            if job_name == "test" and action == "actions/cache":
                expected_inputs["path"] = "${{ env.TIKTOKEN_CACHE_DIR }}\n"
                expected_inputs["key"] += "-tiktoken-only"
            assert action_step["with"] == expected_inputs
            assert steps.index(action_step) < steps.index(install_steps[0])
            if action == "actions/setup-python":
                assert action_step["id"] == "python"


def resolve_ci_test_python_versions_for_event(workflow, event_name):
    """Execute the declared gate-plan output command for one GitHub event."""
    jobs = workflow["jobs"]
    assert jobs["gate-plan"]["outputs"]["python-versions"] == CI_CACHE_VERSION_OUTPUT_EXPRESSION
    plan = next(step for step in jobs["gate-plan"]["steps"] if step.get("id") == "plan")
    assert plan["env"]["CI_EVENT"] == "${{ github.event_name }}"
    commands = [line.strip() for line in plan["run"].splitlines()
                if line.strip().startswith('echo "python-versions=')]
    assert len(commands) == 1
    with tempfile.TemporaryDirectory() as directory:
        output = Path(directory) / "github-output"
        environment = {**os.environ, "CI_EVENT": event_name,
                       "PATH": str(Path(sys.executable).parent) + os.pathsep + os.environ.get("PATH", ""),
                       "CI_TEST_PYTHON_VERSIONS": workflow["env"]["CI_TEST_PYTHON_VERSIONS"],
                       "GITHUB_OUTPUT": str(output)}
        subprocess.run(["bash", "-e", "-c", commands[0]], env=environment, check=True)
        result = output.read_text().splitlines()
    assert len(result) == 1
    key, separator, value = result[0].partition("=")
    assert (key, separator) == ("python-versions", "=")
    return json.loads(value)


def test_ci_python_version_matrix_follows_event():
    workflow = yaml.load(CI_ENV_WORKFLOW.read_text(), Loader=yaml.BaseLoader)
    assert json.loads(workflow["env"]["CI_TEST_PYTHON_VERSIONS"]) == CI_CACHE_VERSION_EVENTS["push"]
    assert workflow["jobs"]["test"]["strategy"]["matrix"]["shard-index"] == "${{ fromJSON(needs.gate-plan.outputs.shards) }}"
    for event_name, expected in CI_CACHE_VERSION_EVENTS.items():
        versions = resolve_ci_test_python_versions_for_event(workflow, event_name)
        assert versions == expected, event_name
        for job_name in ("test", "tests-passed"):
            assert "name" not in workflow["jobs"][job_name]
            assert workflow["jobs"][job_name]["strategy"]["matrix"]["python-version"] == CI_CACHE_VERSION_MATRIX_EXPRESSION


def verify_ci_bytecode_precompiled_contract(workflow_text):
    workflow = yaml.safe_load(workflow_text)
    assert str(workflow["env"].get(CI_BYTECODE_ENV_KEY)) == CI_BYTECODE_ENABLED_VALUE, "workflow env"
    for job_name, job in workflow["jobs"].items():
        for step in job.get("steps", []):
            if CI_BYTECODE_INSTALL_COMMAND not in step.get("run", ""):
                continue
            step_name = step.get("name", step.get("id", "unnamed step"))
            for environment in (job.get("env", {}), step.get("env", {})):
                if CI_BYTECODE_ENV_KEY in environment:
                    assert str(environment[CI_BYTECODE_ENV_KEY]) == CI_BYTECODE_ENABLED_VALUE, (
                        f"{job_name}/{step_name}"
                    )


def verify_ci_offline_tiktoken_preparation(workflow_text):
    workflow = yaml.load(workflow_text, Loader=yaml.BaseLoader)
    for job_name, job in workflow["jobs"].items():
        prepared = False
        for step in job.get("steps", []):
            run_text = step.get("run", "")
            step_name = step.get("name", step.get("id", "unnamed step"))
            assert CI_TIKTOKEN_INLINE_WARM_COMMAND not in run_text, f"{job_name}/{step_name}: inline tiktoken warm"
            is_preparation = CI_TIKTOKEN_PREPARATION_COMMAND in run_text
            if not is_preparation and (CI_OFFLINE_PROXY_REFERENCE in run_text
                                       or CI_OFFLINE_NAME_MARKER in step_name.lower()):
                assert prepared, f"{job_name}/{step_name}: tiktoken cache not prepared earlier"
            if is_preparation:
                prepared = True


ci_cache_original_text = CI_ENV_WORKFLOW.read_text()
verify_ci_environment_cache_contract(ci_cache_original_text)
verify_ci_bytecode_precompiled_contract(ci_cache_original_text)
verify_ci_offline_tiktoken_preparation(ci_cache_original_text)
for ci_cache_job_name in CI_CACHE_INSTALL_JOBS:
    ci_cache_job_fault = yaml.load(ci_cache_original_text, Loader=yaml.BaseLoader)
    ci_cache_install_step = next(step for step in ci_cache_job_fault["jobs"][ci_cache_job_name]["steps"]
                                 if CI_CACHE_INSTALL_LINES[-1] in parse_ci_cache_run_lines(step.get("run", "")))
    ci_cache_install_step["run"] = ci_cache_install_step["run"].replace(
        CI_CACHE_INSTALL_LINES[-1], CI_CACHE_NOOP_COMMAND)
    ci_cache_job_fault[CI_CACHE_UNUSED_FIELD] = CI_CACHE_INSTALL_LINES[-1]
    try:
        verify_ci_environment_cache_contract(yaml.dump(ci_cache_job_fault))
    except AssertionError:
        pass
    else:
        raise AssertionError(f"Install command moved from {ci_cache_job_name} into an unused scalar was accepted")
# Preserve every old fragment verbatim while moving one required command out of execution.
ci_cache_unused_install_text = ci_cache_original_text.replace(
    CI_CACHE_INSTALL_LINES[-1], CI_CACHE_NOOP_COMMAND, CI_CACHE_EXPECTED_COUNT
) + f"\n{CI_CACHE_UNUSED_FIELD}: |\n  {CI_CACHE_INSTALL_LINES[-1]}\n"
try:
    verify_ci_environment_cache_contract(ci_cache_unused_install_text)
except AssertionError:
    pass
else:
    raise AssertionError("Install command in an unused YAML scalar was accepted")
ci_tiktoken_configuration = yaml.load(ci_cache_original_text, Loader=yaml.BaseLoader)
ci_tiktoken_steps = ci_tiktoken_configuration["jobs"][CI_TIKTOKEN_FAULT_JOB]["steps"]
ci_tiktoken_warm_index = next(index for index, step in enumerate(ci_tiktoken_steps)
                              if CI_TIKTOKEN_PREPARATION_COMMAND in step.get("run", ""))
for ci_tiktoken_fault_run in (CI_CACHE_NOOP_COMMAND, CI_TIKTOKEN_INLINE_WARM_COMMAND):
    ci_tiktoken_fault = deepcopy(ci_tiktoken_configuration)
    ci_tiktoken_fault["jobs"][CI_TIKTOKEN_FAULT_JOB]["steps"][ci_tiktoken_warm_index]["run"] = ci_tiktoken_fault_run
    try:
        verify_ci_offline_tiktoken_preparation(yaml.dump(ci_tiktoken_fault))
    except AssertionError:
        pass
    else:
        raise AssertionError("Missing or inline tiktoken preparation was accepted")
ci_cache_configuration = yaml.load(ci_cache_original_text, Loader=yaml.BaseLoader)
ci_cache_faults = []
for ci_cache_job_name in CI_CACHE_STRICT_JOBS:
    ci_cache_steps = ci_cache_configuration["jobs"][ci_cache_job_name]["steps"]
    for ci_cache_step_index, ci_cache_step in enumerate(ci_cache_steps):
        if ("run" in ci_cache_step and parse_ci_cache_run_lines(ci_cache_step["run"]) == (
                CI_SHARD_INSTALL_LINES if ci_cache_job_name == "test" else CI_CACHE_INSTALL_LINES)
                or ci_cache_step.get("uses", "").partition("@")[0] in CI_CACHE_ACTION_INPUTS):
            for ci_cache_disabled_field in ("if", "continue-on-error", "env"):
                ci_cache_fault = deepcopy(ci_cache_configuration)
                ci_cache_fault["jobs"][ci_cache_job_name]["steps"][ci_cache_step_index][ci_cache_disabled_field] = (
                    {"CI_PYDANTIC_FLOOR": ""} if ci_cache_disabled_field == "env" else "false")
                ci_cache_faults.append(ci_cache_fault)
            ci_cache_fault = deepcopy(ci_cache_configuration)
            ci_cache_moved_step = ci_cache_fault["jobs"][ci_cache_job_name]["steps"][ci_cache_step_index]
            ci_cache_fault[CI_CACHE_UNUSED_FIELD] = deepcopy(ci_cache_moved_step)
            ci_cache_moved_step.clear()
            ci_cache_moved_step["run"] = CI_CACHE_NOOP_COMMAND
            ci_cache_faults.append(ci_cache_fault)
for ci_cache_fault in ci_cache_faults:
    try:
        verify_ci_environment_cache_contract(yaml.dump(ci_cache_fault))
    except (AssertionError, KeyError):
        pass
    else:
        raise AssertionError("Disabled or unused cache/install contract was accepted")
print(f"CI YAML execution contract and {len(ci_cache_faults)} injected faults pass")

if __name__ == "__main__":
    test_ci_python_version_matrix_follows_event()
