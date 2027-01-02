"""Prove every readiness manifest gate blocks the final CI check exactly once."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-readiness-partition-coverage-")

import copy
import importlib.util
import json
from pathlib import Path

import yaml


READINESS_COVERAGE_ROOT = Path(__file__).resolve().parents[1]
READINESS_COVERAGE_WORKFLOW = READINESS_COVERAGE_ROOT / ".github" / "workflows" / "ci.yml"
READINESS_COVERAGE_CONFIGURATION = READINESS_COVERAGE_ROOT / "scripts" / "test" / "readiness_gate_partitions.json"
READINESS_COVERAGE_MANIFEST = READINESS_COVERAGE_ROOT / "src" / "spendguard" / "capability_readiness_manifest.json"
READINESS_COVERAGE_FLAGS = READINESS_COVERAGE_ROOT / "scripts" / "test" / "readiness_gate_partition_flags.py"
READINESS_COVERAGE_PRE_JOB = "readiness-partition"
READINESS_COVERAGE_FINAL_JOB = "readiness"
READINESS_COVERAGE_EVIDENCE_JOB = "readiness-evidence"
READINESS_COVERAGE_PRE_COMMAND = ('python scripts/test/readiness_gate_partition_flags.py '
                                  '--configuration scripts/test/readiness_gate_partitions.json '
                                  '--group "$READINESS_GATE_GROUP" --output "$RUNNER_TEMP/readiness-flags"')
READINESS_COVERAGE_GROUP_ENVIRONMENT = {"READINESS_GATE_GROUP": "${{ matrix.group }}"}
READINESS_COVERAGE_EVIDENCE_COMMAND = ('python scripts/test/readiness_gate_partition_flags.py '
                                       '--configuration scripts/test/readiness_gate_partitions.json '
                                       '--group environment_evidence --output "$RUNNER_TEMP/readiness-flags"')
READINESS_COVERAGE_OFFLINE_LINES = (
    'export HTTP_PROXY="$CI_OFFLINE_PROXY" HTTPS_PROXY="$CI_OFFLINE_PROXY" ALL_PROXY="$CI_OFFLINE_PROXY"',
    'export http_proxy="$CI_OFFLINE_PROXY" https_proxy="$CI_OFFLINE_PROXY" all_proxy="$CI_OFFLINE_PROXY"',
    'export NO_PROXY= no_proxy= PIP_NO_INDEX=1',
)
READINESS_COVERAGE_FORBIDDEN_OVERRIDES = {"continue-on-error", "defaults", "shell", "working-directory"}
READINESS_COVERAGE_ORIGINAL_TOLERANCE = {
    "wheel-source-module-conformance", "docs-present", "mcp-serves-current-source"}


def verify_readiness_gate_partition_workflow(workflow, configuration, manifest):
    jobs = workflow["jobs"]
    pre_job = jobs[READINESS_COVERAGE_PRE_JOB]
    final_job = jobs[READINESS_COVERAGE_FINAL_JOB]
    evidence_job = jobs[READINESS_COVERAGE_EVIDENCE_JOB]
    assert pre_job["needs"] == "gate-plan", "reuse is decided before readiness starts"
    reuse_condition = "needs.gate-plan.outputs.reused != 'true'"
    assert pre_job["if"] == evidence_job["if"] == reuse_condition
    assert evidence_job["needs"] == "gate-plan"
    assert pre_job["strategy"]["fail-fast"] == "false"
    assert pre_job["strategy"]["matrix"]["group"] == list(configuration["pre_evidence_groups"])
    assert final_job["if"] == "always() && " + reuse_condition
    assert set(final_job["needs"]) == {"gate-plan", READINESS_COVERAGE_PRE_JOB, READINESS_COVERAGE_EVIDENCE_JOB}
    cache_reference = next(step for step in jobs["tests-passed"]["steps"]
                           if step.get("name") == "Cache resolved environment and tiktoken vocabulary")
    for readiness_job in (pre_job, final_job, evidence_job):
        matching_caches = [step for step in readiness_job["steps"]
                           if step.get("name") == cache_reference["name"]]
        assert len(matching_caches) == 1
        assert matching_caches[0]["uses"] == cache_reference["uses"]
        assert matching_caches[0]["with"] == cache_reference["with"]
    for job in (pre_job, final_job):
        assert not READINESS_COVERAGE_FORBIDDEN_OVERRIDES.intersection(job)
        for step in job["steps"]:
            assert not READINESS_COVERAGE_FORBIDDEN_OVERRIDES.intersection(step)
            assert "if" not in step
    pre_runs = [step["run"].splitlines() for step in pre_job["steps"] if "run" in step]
    final_runs = [step["run"].splitlines() for step in final_job["steps"] if "run" in step]
    group_steps = [step for step in pre_job["steps"]
                   if READINESS_COVERAGE_PRE_COMMAND in [line.strip() for line in step.get("run", "").splitlines()]]
    assert len(group_steps) == 1
    assert group_steps[0]["env"] == READINESS_COVERAGE_GROUP_ENVIRONMENT, (
        "the group name reaches the shell through the environment, never inline")
    assert not any("${{ matrix." in line for step in pre_job["steps"] + final_job["steps"]
                   for line in step.get("run", "").splitlines())
    for command, runs in ((READINESS_COVERAGE_PRE_COMMAND, pre_runs),
                          (READINESS_COVERAGE_EVIDENCE_COMMAND, final_runs)):
        matching = [lines for lines in runs if command in [line.strip() for line in lines]]
        assert len(matching) == 1
        assert all(line in [entry.strip() for entry in matching[0]]
                   for line in READINESS_COVERAGE_OFFLINE_LINES)
        assert 'mapfile -d \'\' -t readiness_flags < "$RUNNER_TEMP/readiness-flags"' in [line.strip() for line in matching[0]]
        assert any(line.strip().startswith('spendguard selfcheck "${readiness_flags[@]}"')
                   for line in matching[0])
    assert any('spendguard selfcheck "${readiness_flags[@]}" --environment-report "$CI_READINESS_ENVIRONMENT_REPORT"'
               in [line.strip() for line in run] for run in final_runs)
    require_step = final_job["steps"][0]
    assert require_step["env"] == {
        "EVIDENCE_RESULT": "${{ needs.readiness-evidence.result }}",
        "PARTITION_RESULT": "${{ needs.readiness-partition.result }}",
    }
    assert require_step["run"].splitlines() == [
        'test "$EVIDENCE_RESULT" = success', 'test "$PARTITION_RESULT" = success']
    assert manifest["items"], "an empty manifest cannot establish readiness"
    assert set(configuration["tolerate_unreviewed"]) == READINESS_COVERAGE_ORIGINAL_TOLERANCE
    reasons = configuration["tolerate_unreviewed_reasons"]
    assert set(reasons) == set(configuration["tolerate_unreviewed"])
    assert all(isinstance(reason, str) and reason.strip() for reason in reasons.values())
    pre_groups = configuration["pre_evidence_groups"]
    evidence = configuration["evidence_group"]
    assert pre_groups and evidence["name"] not in pre_groups
    groups = {**pre_groups, evidence["name"]: evidence["gates"]}
    assert all(groups.values())
    assigned = [gate for gates in groups.values() for gate in gates]
    declared = {item["id"] for item in manifest["items"]}
    assert len(assigned) == len(set(assigned)) == len(declared)
    assert set(assigned) == declared
    assert any(item["id"] in evidence["gates"] and item.get("gate", "").endswith(":assess_capability_environment_evidence")
               for item in manifest["items"])
    flags_spec = importlib.util.spec_from_file_location("readiness_gate_partition_coverage_flags",
                                                        READINESS_COVERAGE_FLAGS)
    flags_module = importlib.util.module_from_spec(flags_spec)
    flags_spec.loader.exec_module(flags_module)
    for name, gates in groups.items():
        flags = flags_module.collect_readiness_partition_cli_flags(configuration, name)
        assert [flags[index + 1] for index, value in enumerate(flags[:-1]) if value == "--gate-filter"] == gates
        assert {flags[index + 1] for index, value in enumerate(flags[:-1]) if value == "--tolerate-unreviewed"} == set(gates) & set(configuration["tolerate_unreviewed"])


if __name__ == "__main__":
    readiness_workflow = yaml.load(READINESS_COVERAGE_WORKFLOW.read_text(), Loader=yaml.BaseLoader)
    readiness_configuration = json.loads(READINESS_COVERAGE_CONFIGURATION.read_text())
    readiness_manifest = json.loads(READINESS_COVERAGE_MANIFEST.read_text())
    verify_readiness_gate_partition_workflow(readiness_workflow, readiness_configuration, readiness_manifest)
    for group_name, gate_names in readiness_configuration["pre_evidence_groups"].items():
        for gate_name in gate_names:
            removed_gate = copy.deepcopy(readiness_configuration)
            removed_gate["pre_evidence_groups"][group_name].remove(gate_name)
            try:
                verify_readiness_gate_partition_workflow(readiness_workflow, removed_gate, readiness_manifest)
            except (AssertionError, ValueError):
                pass
            else:
                raise AssertionError(f"Removed readiness gate escaped coverage check: {gate_name}")
    removed_evidence_gate = copy.deepcopy(readiness_configuration)
    removed_evidence_gate["evidence_group"]["gates"].clear()
    try:
        verify_readiness_gate_partition_workflow(readiness_workflow, removed_evidence_gate, readiness_manifest)
    except (AssertionError, ValueError):
        pass
    else:
        raise AssertionError("Removed environment evidence gate escaped coverage check")
    for dependency in (READINESS_COVERAGE_PRE_JOB, READINESS_COVERAGE_EVIDENCE_JOB):
        detached_workflow = copy.deepcopy(readiness_workflow)
        detached_workflow["jobs"][READINESS_COVERAGE_FINAL_JOB]["needs"].remove(dependency)
        try:
            verify_readiness_gate_partition_workflow(detached_workflow, readiness_configuration, readiness_manifest)
        except AssertionError:
            pass
        else:
            raise AssertionError(f"Final readiness accepted a missing dependency: {dependency}")
    print("Readiness gate partition coverage PASS; removed-gate and detached-job mutations rejected")
