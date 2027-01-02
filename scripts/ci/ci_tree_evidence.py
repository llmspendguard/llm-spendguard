"""Reuse complete same-tree CI evidence; independently verify it before publishing.

Only GitHub's recorded identities, outcomes and artifact contents decide reuse.
No commit message, branch similarity, or age is evidence of equivalent code.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import subprocess
import zipfile

TREE_CI_WORKFLOW = '.github/workflows/ci.yml'
TREE_CI_WORKFLOW_API = 'actions/workflows/' + Path(TREE_CI_WORKFLOW).name
TREE_CI_RUN_API = 'actions/runs/{run_id}'
TREE_CI_COMMIT_API = 'git/commits/{sha}'
TREE_CI_ARTIFACT_API = 'actions/artifacts/{artifact_id}/zip'
TREE_CI_PLAN_ARTIFACT = 'selection-plan'
TREE_CI_PLAN_FILE = 'selection.json'
TREE_CI_TIMINGS_FILE = 'timings.json'
TREE_CI_REFERENCE_FILE = 'reuse.json'
TREE_CI_SHARDS_FILE = 'shards.json'
TREE_CI_MAP_FILE = 'dependency-map.json'
TREE_CI_MAP_PREFIX = 'test-dependencies-'
TREE_CI_VERSION_KEY = 'CI_TEST_PYTHON_VERSIONS'
TREE_CI_COMPLETE_EVENTS = ('push', 'schedule', 'workflow_dispatch')
TREE_CI_API_PAGE_SIZE = 100
TREE_CI_API_TIMEOUT = 20
TREE_CI_TREE_WORKERS = 8
TREE_CI_ERRORS = (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError,
                  IndexError, AttributeError, MemoryError, zipfile.BadZipFile)


def tree_ci_api(repository, endpoint, *, pages=False, binary=False):
    """Keep gh's token handling and paginate complete jobs/artifact inventories."""
    command = ['gh', 'api', '--method', 'GET', f'repos/{repository}/{endpoint}']
    if pages:
        command.extend(['--paginate', '--slurp'])
    answer = subprocess.check_output(command, timeout=TREE_CI_API_TIMEOUT)
    return answer if binary else json.loads(answer)


def tree_ci_inventory(repository, run_id, kind):
    suffix = '&filter=all' if kind == 'jobs' else ''
    pages = tree_ci_api(repository, f'{TREE_CI_RUN_API.format(run_id=run_id)}/{kind}?per_page={TREE_CI_API_PAGE_SIZE}{suffix}',
                        pages=True)
    entries = [entry for page in pages for entry in page[kind]]
    if not pages or any(page['total_count'] != len(entries) for page in pages):
        raise ValueError('incomplete API inventory')
    return entries


def tree_ci_artifact_json(repository, artifacts, name):
    matches = [artifact for artifact in artifacts if artifact['name'] == name]
    if (len(matches) != 1 or matches[0]['expired'] is not False
            or datetime.fromisoformat(matches[0]['expires_at'].replace('Z', '+00:00')) <= datetime.now(timezone.utc)):
        raise ValueError(f'missing, ambiguous or expired artifact: {name}')
    archive = tree_ci_api(repository, TREE_CI_ARTIFACT_API.format(artifact_id=matches[0]['id']), binary=True)
    with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
        if len(bundle.namelist()) != len(set(bundle.namelist())):
            raise ValueError('duplicate artifact members')
        return {name: json.loads(bundle.read(name)) for name in bundle.namelist()
                if name.endswith('.json')}


def tree_ci_run_identity(run, repository, workflow_id):
    return (type(run['id']) is int and run['repository']['full_name'] == repository
            and run['head_repository']['full_name'] == repository
            and run['workflow_id'] == workflow_id and run['path'] == TREE_CI_WORKFLOW
            and run['event'] in TREE_CI_COMPLETE_EVENTS and run['status'] == 'completed'
            and run['conclusion'] == 'success' and bool(run['head_sha']))


def tree_ci_latest_jobs(jobs):
    """GitHub reruns retain successful earlier jobs; newer attempts replace failures."""
    latest = {}
    for job in sorted(jobs, key=lambda job: job['run_attempt']):
        previous = latest.get(job['name'])
        if previous and previous['run_attempt'] == job['run_attempt']:
            raise ValueError('ambiguous job in the same attempt')
        latest[job['name']] = job
    return latest


def tree_ci_plan_matrix(plan, versions):
    if TREE_CI_REFERENCE_FILE in plan or plan[TREE_CI_PLAN_FILE]['full'] is not True:
        raise ValueError('selected or reused plan is not full evidence')
    tests = plan[TREE_CI_PLAN_FILE]['tests']
    timings = plan[TREE_CI_TIMINGS_FILE]
    if (not isinstance(tests, list) or not tests or len(tests) != len(set(tests))
            or not isinstance(timings['durations'], dict)
            or type(timings['shard_count']) is not int or timings['shard_count'] <= 0):
        raise ValueError('missing test inventory or timings')
    shards = plan[TREE_CI_SHARDS_FILE]
    if (not isinstance(shards, list) or not shards
            or any(type(index) is not int for index in shards)
            or shards != list(range(len(shards)))
            or not versions or len(versions) != len(set(versions))):
        raise ValueError('invalid recorded matrix')
    return shards


def tree_ci_jobs_complete(run, jobs, versions, shards):
    latest = tree_ci_latest_jobs(jobs)
    required = {'gate-plan', 'dependency-map', 'readiness', f'readiness-evidence ({versions[0]})'}
    required.update(f'tests-passed ({version})' for version in versions)
    required.update(f'test ({version}, {index})' for version in versions for index in shards)
    if not required <= latest.keys() or not any(name.startswith('readiness-partition (') for name in latest):
        return False
    for name, job in latest.items():
        expected = 'skipped' if name == 'selection-evidence' else 'success'
        if (job['status'] != 'completed' or job['conclusion'] != expected
                or job['head_sha'] != run['head_sha'] or job['run_id'] != run['id']):
            return False
    return True


def tree_ci_artifacts_complete(run, artifacts, versions, shards, now):
    names = set()
    for artifact in artifacts:
        if (artifact['name'] in names or artifact['expired'] is not False
                or datetime.fromisoformat(artifact['expires_at'].replace('Z', '+00:00')) <= now):
            return False
        names.add(artifact['name'])
    needed = {TREE_CI_PLAN_ARTIFACT, TREE_CI_MAP_PREFIX + run['head_sha']}
    needed.update(f'dependency-map-{version}-{index}' for version in versions for index in shards)
    needed.update(f'coverage-{version}-{index}' for version in versions for index in shards)
    return needed <= names and any(name.startswith('readiness-environment-') for name in names)


def tree_ci_full_run_matches(run, head_tree, target_tree, repository, workflow_id,
                             jobs, artifacts, plan, versions, now):
    """Pure, fail-closed decision over recorded API answers and the full plan ZIP."""
    try:
        shards = tree_ci_plan_matrix(plan, versions)
        return bool(target_tree and head_tree == target_tree
                    and tree_ci_run_identity(run, repository, workflow_id)
                    and tree_ci_jobs_complete(run, jobs, versions, shards)
                    and tree_ci_artifacts_complete(run, artifacts, versions, shards, now))
    except TREE_CI_ERRORS:
        return False


def tree_ci_commit_tree(repository, sha):
    return tree_ci_api(repository, TREE_CI_COMMIT_API.format(sha=sha))['tree']['sha']


def tree_ci_load_full_evidence(repository, run, target_tree, workflow_id, versions):
    artifacts = tree_ci_inventory(repository, run['id'], 'artifacts')
    plan = tree_ci_artifact_json(repository, artifacts, TREE_CI_PLAN_ARTIFACT)
    if not tree_ci_full_run_matches(run, tree_ci_commit_tree(repository, run['head_sha']),
                                    target_tree, repository, workflow_id,
                                    tree_ci_inventory(repository, run['id'], 'jobs'), artifacts,
                                    plan, versions, datetime.now(timezone.utc)):
        raise ValueError('run lacks complete successful same-tree evidence')
    dependency = tree_ci_artifact_json(repository, artifacts, TREE_CI_MAP_PREFIX + run['head_sha'])[TREE_CI_MAP_FILE]
    if (dependency['commit'] != run['head_sha'] or dependency['dirty'] is not False
            or set(dependency['tests']) != set(plan[TREE_CI_PLAN_FILE]['tests'])):
        raise ValueError('dependency map does not cover the full tested inventory')
    return plan, dependency


def tree_ci_find_reusable(repository, target_tree, workflow_id, versions, current_run):
    """One recent-run listing, parallel head-tree reads, then inspect matching runs."""
    runs = tree_ci_api(repository, f'{TREE_CI_WORKFLOW_API}/runs?per_page={TREE_CI_API_PAGE_SIZE}')['workflow_runs']
    candidates = [run for run in runs if run['id'] != current_run
                  and tree_ci_run_identity(run, repository, workflow_id)]
    with ThreadPoolExecutor(max_workers=TREE_CI_TREE_WORKERS) as pool:
        trees = list(pool.map(lambda run: tree_ci_commit_tree(repository, run['head_sha']), candidates))
    for run, tree in zip(candidates, trees):
        if tree != target_tree:
            continue
        try:
            plan, dependency = tree_ci_load_full_evidence(repository, run, target_tree, workflow_id, versions)
            return run, plan, dependency
        except (ValueError, KeyError, TypeError, IndexError, AttributeError, zipfile.BadZipFile):
            continue
    return None


def tree_ci_publish_proof(repository, sha, workflow_id, versions):
    """An exact main push must be green; references must lead directly to full proof."""
    tree = tree_ci_commit_tree(repository, sha)
    pages = tree_ci_api(repository, f'{TREE_CI_WORKFLOW_API}/runs?head_sha={sha}&per_page={TREE_CI_API_PAGE_SIZE}',
                        pages=True)
    for run in (run for page in pages for run in page['workflow_runs']):
        if not (tree_ci_run_identity(run, repository, workflow_id) and run['head_sha'] == sha
                and run['event'] == 'push' and run['head_branch'] == 'main'):
            continue
        try:
            artifacts = tree_ci_inventory(repository, run['id'], 'artifacts')
            plan = tree_ci_artifact_json(repository, artifacts, TREE_CI_PLAN_ARTIFACT)
            if TREE_CI_REFERENCE_FILE in plan:
                reference = plan[TREE_CI_REFERENCE_FILE]
                source = tree_ci_api(repository, TREE_CI_RUN_API.format(run_id=reference['run_id']))
                if (source['id'] != reference['run_id'] or source['id'] == run['id']
                        or source['head_sha'] != reference['head_sha']
                        or reference['tree'] != tree):
                    raise ValueError('invalid reuse reference')
            else:
                source = run
            tree_ci_load_full_evidence(repository, source, tree, workflow_id, versions)
            return run['id']
        except TREE_CI_ERRORS:
            continue
    raise ValueError('no independently verified successful main push CI proof for tagged commit')


def tree_ci_configured_versions(workflow):
    """Parse the workflow's declared JSON scalar, not general YAML or its meaning."""
    declarations = [line.strip().partition(': ')[2] for line in Path(workflow).read_text().splitlines()
                    if line.startswith('  ' + TREE_CI_VERSION_KEY + ': ')]
    if len(declarations) != 1:
        raise ValueError('expected one JSON Python-version declaration')
    versions = json.loads(declarations[0].strip("'"))
    if not isinstance(versions, list) or not versions or not all(isinstance(version, str) for version in versions):
        raise ValueError('expected a nonempty list of Python versions')
    return versions


def tree_ci_reuse_cli():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=('reuse', 'publish'))
    parser.add_argument('--directory', type=Path)
    args = parser.parse_args()
    try:
        if args.mode == 'reuse' and os.environ.get('GITHUB_EVENT_NAME') != 'push':
            return
        repository, sha = os.environ['GITHUB_REPOSITORY'], os.environ['GITHUB_SHA']
        versions = tree_ci_configured_versions(TREE_CI_WORKFLOW)
        workflow_id = tree_ci_api(repository, TREE_CI_WORKFLOW_API)['id']
        if args.mode == 'publish':
            print(f'verified main push CI proof: {tree_ci_publish_proof(repository, sha, workflow_id, versions)}')
            return
        tree = tree_ci_commit_tree(repository, sha)
        evidence = tree_ci_find_reusable(repository, tree, workflow_id, versions, int(os.environ['GITHUB_RUN_ID']))
        if evidence is None:
            print('No complete same-tree CI proof; running the full suite')
            return
        run, plan, dependency = evidence
        reference = {'run_id': run['id'], 'head_sha': run['head_sha'], 'tree': tree}
        args.directory.mkdir(parents=True, exist_ok=True)
        dependency = dependency | {'commit': sha, 'evidence_reuse': reference}
        for name, content in {**plan, TREE_CI_MAP_FILE: dependency, TREE_CI_REFERENCE_FILE: reference}.items():
            # Only the known JSON artifact protocol is transported, never arbitrary archive paths.
            if name in (TREE_CI_PLAN_FILE, TREE_CI_TIMINGS_FILE, TREE_CI_MAP_FILE, TREE_CI_REFERENCE_FILE, TREE_CI_SHARDS_FILE):
                (args.directory / name).write_text(json.dumps(content, sort_keys=True) + '\n')
        message = (f"Reused FULL CI run {run['id']} at {run['head_sha']} (tree {tree}). "
                   'Coverage, readiness and timings come from that run; the dependency map is rebound to this identical tree.')
        print(message)
        with open(os.environ['GITHUB_STEP_SUMMARY'], 'a') as summary:
            summary.write(message + '\n')
    except TREE_CI_ERRORS as error:
        if args.mode == 'publish':
            parser.exit(1, f'::error::{error}\n')
        # A failed lookup or transport must never leave a usable partial reference.
        if args.directory:
            (args.directory / TREE_CI_REFERENCE_FILE).unlink(missing_ok=True)
        print(f'CI evidence lookup unavailable ({type(error).__name__}); running the full suite')


if __name__ == '__main__':
    tree_ci_reuse_cli()
