"""Recorded GitHub response shapes, with faults applied to each proof boundary."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix='sg-test-ci-tree-evidence-', enabled=__name__ == '__main__')
import base64
from copy import deepcopy
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest.mock import patch
import zipfile

import yaml

TREE_RECORD_ROOT = Path(__file__).resolve().parents[1]
TREE_RECORD_REPOSITORY = 'example/project'
TREE_RECORD_WORKFLOW_ID = 17
TREE_RECORD_RUN_ID = 101
TREE_RECORD_MAIN_ID = 102
TREE_RECORD_HEAD = 'a' * 40
TREE_RECORD_MAIN_HEAD = 'b' * 40
TREE_RECORD_TREE = 'c' * 40
TREE_RECORD_OTHER_TREE = 'd' * 40
TREE_RECORD_VERSIONS = ['3.11', '3.14']
TREE_RECORD_NOW = datetime(2027, 1, 2, tzinfo=timezone.utc)
TREE_RECORD_FUTURE = '2099-01-01T00:00:00Z'
TREE_RECORD_PAST = '2000-01-01T00:00:00Z'
TREE_RECORD_TESTS = ['tests/test_recorded_contract.py']
TREE_RECORD_SKIP = "needs.gate-plan.outputs.reused != 'true'"
TREE_RECORD_SCRIPT = 'scripts/ci/require_successful_ci_for_tagged_commit.sh'
TREE_RECORD_PYTHON_SHIM = '#!/usr/bin/env bash\nexec "$TREE_RECORD_PYTHON" -S "$@"\n'
TREE_RECORD_GH_SHIM = '#!/usr/bin/env bash\nexec "$TREE_RECORD_PYTHON" -S "$TREE_RECORD_HANDLER" "$@"\n'
TREE_RECORD_GH_PROGRAM = '''import base64, json, os, sys
from pathlib import Path
records = json.loads(Path(os.environ['TREE_RECORD_API']).read_text())
key = next(argument for argument in sys.argv if argument.startswith('repos/'))
answer = records[key]
sys.stdout.buffer.write(base64.b64decode(answer))
'''


def tree_record_subject():
    sys.path.insert(0, str(TREE_RECORD_ROOT))
    from scripts.ci import ci_tree_evidence
    return ci_tree_evidence


def tree_record_full_run():
    """Fields consumed from workflow-runs, jobs (filter=all), and artifacts APIs.

    Job names/attempt fields and artifact expiry fields follow the completed
    full workflow_dispatch response; identities and matrix size are test inputs.
    """
    run = {'id': TREE_RECORD_RUN_ID, 'repository': {'full_name': TREE_RECORD_REPOSITORY},
           'head_repository': {'full_name': TREE_RECORD_REPOSITORY},
           'workflow_id': TREE_RECORD_WORKFLOW_ID, 'path': '.github/workflows/ci.yml',
           'head_sha': TREE_RECORD_HEAD, 'event': 'workflow_dispatch',
           'head_branch': 'work', 'status': 'completed', 'conclusion': 'success',
           'display_title': 'identical message'}
    names = ['pricing-check (3.11)', 'gate-plan', 'dependency-map', 'readiness',
             'readiness-evidence (3.11)', 'readiness-partition (architecture_scans)',
             'selection-evidence']
    names += [f'tests-passed ({version})' for version in TREE_RECORD_VERSIONS]
    names += [f'test ({version}, {index})' for version in TREE_RECORD_VERSIONS for index in range(2)]
    jobs = [{'name': name, 'run_id': run['id'], 'head_sha': run['head_sha'],
             'run_attempt': 1, 'status': 'completed',
             'conclusion': 'skipped' if name == 'selection-evidence' else 'success'} for name in names]
    artifact_names = ['selection-plan', 'test-dependencies-' + run['head_sha'], 'readiness-environment-3.11']
    artifact_names += [f'{prefix}-{version}-{index}' for prefix in ('coverage', 'dependency-map')
                       for version in TREE_RECORD_VERSIONS for index in range(2)]
    artifacts = [{'id': index, 'name': name, 'expired': False, 'expires_at': TREE_RECORD_FUTURE}
                 for index, name in enumerate(artifact_names, start=1)]
    plan = {'selection.json': {'full': True, 'gap': False, 'tests': TREE_RECORD_TESTS},
            'timings.json': {'shard_count': 1, 'durations': {}}, 'shards.json': [0, 1]}
    dependency = {'commit': run['head_sha'], 'dirty': False,
                  'tests': {TREE_RECORD_TESTS[0]: {'paths': ['src/example.py']}}, 'durations': {}}
    return run, jobs, artifacts, plan, dependency


def tree_record_matches(record, tree=TREE_RECORD_TREE):
    run, jobs, artifacts, plan, _ = record
    return tree_record_subject().tree_ci_full_run_matches(
        run, tree, TREE_RECORD_TREE, TREE_RECORD_REPOSITORY, TREE_RECORD_WORKFLOW_ID,
        jobs, artifacts, plan, TREE_RECORD_VERSIONS, TREE_RECORD_NOW)


def tree_record_zip(contents):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, 'w') as archive:
        for name, value in contents.items():
            archive.writestr(name, json.dumps(value))
    return stream.getvalue()


def tree_record_api_answers(record, *, reused=False):
    run, jobs, artifacts, plan, dependency = record
    responses = {'actions/workflows/ci.yml': {'id': TREE_RECORD_WORKFLOW_ID},
                 f"actions/runs/{run['id']}": run,
                 f"git/commits/{run['head_sha']}": {'tree': {'sha': TREE_RECORD_TREE}},
                 f'git/commits/{TREE_RECORD_MAIN_HEAD}': {'tree': {'sha': TREE_RECORD_TREE}},
                 'actions/workflows/ci.yml/runs?per_page=100': {'workflow_runs': [run]},
                 f"actions/runs/{run['id']}/jobs?per_page=100&filter=all": [{'total_count': len(jobs), 'jobs': jobs}],
                 f"actions/runs/{run['id']}/artifacts?per_page=100": [{'total_count': len(artifacts), 'artifacts': artifacts}],
                 f"actions/artifacts/{artifacts[0]['id']}/zip": tree_record_zip(plan),
                 f"actions/artifacts/{artifacts[1]['id']}/zip": tree_record_zip({'dependency-map.json': dependency})}
    main = deepcopy(run)
    main.update(id=TREE_RECORD_MAIN_ID, head_sha=TREE_RECORD_MAIN_HEAD, event='push', head_branch='main')
    if reused:
        reference = {'run_id': run['id'], 'head_sha': run['head_sha'], 'tree': TREE_RECORD_TREE}
        reused_artifacts = [{'id': TREE_RECORD_MAIN_ID, 'name': 'selection-plan', 'expired': False,
                             'expires_at': TREE_RECORD_FUTURE}]
        responses[f"actions/runs/{main['id']}/artifacts?per_page=100"] = [{'total_count': len(reused_artifacts), 'artifacts': reused_artifacts}]
        responses[f"actions/artifacts/{main['id']}/zip"] = tree_record_zip(plan | {'reuse.json': reference})
    else:
        main = run
    responses[f"actions/workflows/ci.yml/runs?head_sha={main['head_sha']}&per_page=100"] = [{'workflow_runs': [main]}]
    return responses


def tree_record_lookup(responses):
    def recorded_tree_api(repository, endpoint, **options):
        assert repository == TREE_RECORD_REPOSITORY
        return deepcopy(responses[endpoint])
    return recorded_tree_api


def test_tree_ci_workflow_transport():
    workflow = yaml.load((TREE_RECORD_ROOT / '.github/workflows/ci.yml').read_text(), Loader=yaml.BaseLoader)
    jobs = workflow['jobs']
    assert jobs['gate-plan']['outputs']['reused'] == '${{ steps.plan.outputs.reused }}'
    for name in ('test', 'readiness-evidence', 'readiness-partition'):
        assert jobs[name]['if'] == TREE_RECORD_SKIP
        assert jobs[name]['needs'] == 'gate-plan'
    for name in ('tests-passed', 'readiness'):
        assert jobs[name]['if'] == 'always() && ' + TREE_RECORD_SKIP
        assert 'gate-plan' in jobs[name]['needs']
    assert jobs['dependency-map']['if'] == "needs.gate-plan.outputs.complete == 'true' && " + TREE_RECORD_SKIP
    assert 'if' not in jobs['pricing-check'] and 'needs' not in jobs['pricing-check']
    plan = next(step for step in jobs['gate-plan']['steps'] if step.get('id') == 'plan')
    assert 'if [ "$CI_EVENT" = push ]; then\n  python scripts/ci/ci_tree_evidence.py reuse' in plan['run']
    assert 'echo "$shards" > "$RUNNER_TEMP/selection-plan/shards.json"' in plan['run']
    transport = jobs['gate-plan']['steps'][-1]
    assert transport['if'] == "steps.plan.outputs.reused == 'true'"
    assert transport['with']['name'] == 'test-dependencies-${{ github.sha }}'


def test_tree_ci_recorded_decisions():
    assert tree_record_matches(tree_record_full_run())
    assert not tree_record_matches(tree_record_full_run(), TREE_RECORD_OTHER_TREE)
    for fault in ('selected', 'missing-python', 'cancelled', 'fork', 'expired', 'missing-artifact',
                  'duplicate-artifact', 'duplicate-job', 'workflow', 'partial', 'chain', 'missing-shard',
                  'missing-plan', 'missing-timings', 'empty-tests'):
        record = tree_record_full_run()
        run, jobs, artifacts, plan, _ = record
        if fault == 'selected':
            plan['selection.json']['full'] = False
        elif fault == 'missing-python':
            jobs[:] = [job for job in jobs if job['name'] != 'test (3.14, 1)']
        elif fault == 'cancelled':
            run['conclusion'] = 'cancelled'
        elif fault == 'fork':
            run['head_repository']['full_name'] = 'other/project'
        elif fault == 'expired':
            artifacts[0]['expires_at'] = TREE_RECORD_PAST
        elif fault == 'missing-artifact':
            artifacts.pop()
        elif fault == 'duplicate-artifact':
            artifacts.append(deepcopy(artifacts[0]))
        elif fault == 'duplicate-job':
            jobs.append(deepcopy(jobs[0]))
        elif fault == 'workflow':
            run['workflow_id'] += 1
        elif fault == 'partial':
            jobs[0]['conclusion'] = 'failure'
        elif fault == 'chain':
            plan['reuse.json'] = {}
        elif fault == 'missing-shard':
            plan['shards.json'] = [1]
        elif fault == 'missing-plan':
            del plan['selection.json']
        elif fault == 'missing-timings':
            del plan['timings.json']
        elif fault == 'empty-tests':
            plan['selection.json']['tests'] = []
        assert not tree_record_matches(record), fault
    rerun = tree_record_full_run()
    old = deepcopy(rerun[1][0])
    old['conclusion'] = 'failure'
    rerun[1][0]['run_attempt'] += 1
    rerun[1].append(old)
    assert tree_record_matches(rerun), 'successful failed-job rerun must replace the earlier failure'


def test_tree_ci_lookup_and_fallback():
    subject = tree_record_subject()
    responses = tree_record_api_answers(tree_record_full_run())
    with patch.object(subject, 'tree_ci_api', tree_record_lookup(responses)):
        found = subject.tree_ci_find_reusable(TREE_RECORD_REPOSITORY, TREE_RECORD_TREE,
                                              TREE_RECORD_WORKFLOW_ID, TREE_RECORD_VERSIONS, TREE_RECORD_MAIN_ID)
        assert found[0]['id'] == TREE_RECORD_RUN_ID
    incomplete = deepcopy(responses)
    incomplete[f'actions/runs/{TREE_RECORD_RUN_ID}/jobs?per_page=100&filter=all'][0]['total_count'] += 1
    with patch.object(subject, 'tree_ci_api', tree_record_lookup(incomplete)):
        assert subject.tree_ci_find_reusable(TREE_RECORD_REPOSITORY, TREE_RECORD_TREE,
            TREE_RECORD_WORKFLOW_ID, TREE_RECORD_VERSIONS, TREE_RECORD_MAIN_ID) is None
    invalid = deepcopy(responses['actions/workflows/ci.yml/runs?per_page=100']['workflow_runs'][0])
    invalid['id'] += TREE_RECORD_MAIN_ID
    responses['actions/workflows/ci.yml/runs?per_page=100']['workflow_runs'].insert(0, invalid)
    responses[f"actions/runs/{invalid['id']}/artifacts?per_page=100"] = [{'total_count': 0, 'artifacts': []}]
    with patch.object(subject, 'tree_ci_api', tree_record_lookup(responses)):
        assert subject.tree_ci_find_reusable(TREE_RECORD_REPOSITORY, TREE_RECORD_TREE,
            TREE_RECORD_WORKFLOW_ID, TREE_RECORD_VERSIONS, TREE_RECORD_MAIN_ID)[0]['id'] == TREE_RECORD_RUN_ID
    for event in ('push', 'schedule', 'workflow_dispatch', 'pull_request'):
        for unavailable in (False, True):
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                environment = {'GITHUB_REPOSITORY': TREE_RECORD_REPOSITORY, 'GITHUB_SHA': TREE_RECORD_MAIN_HEAD,
                    'GITHUB_RUN_ID': str(TREE_RECORD_MAIN_ID), 'GITHUB_EVENT_NAME': event,
                    'GITHUB_OUTPUT': str(root / 'output'), 'GITHUB_STEP_SUMMARY': str(root / 'summary')}
                with patch.dict(os.environ, environment), patch.object(sys, 'argv', ['ci-tree', 'reuse', '--directory', directory]), \
                     patch.object(subject, 'tree_ci_api', side_effect=OSError('offline') if unavailable else None,
                                  return_value={'id': TREE_RECORD_WORKFLOW_ID, 'tree': {'sha': TREE_RECORD_TREE}, 'workflow_runs': []}) as api:
                    subject.tree_ci_reuse_cli()
                    assert not (root / 'reuse.json').exists()
                    assert not (root / 'output').exists()
                    if event != 'push':
                        api.assert_not_called()
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        environment = {'GITHUB_REPOSITORY': TREE_RECORD_REPOSITORY, 'GITHUB_SHA': TREE_RECORD_MAIN_HEAD,
            'GITHUB_RUN_ID': str(TREE_RECORD_MAIN_ID), 'GITHUB_EVENT_NAME': 'push',
            'GITHUB_OUTPUT': str(root / 'output'), 'GITHUB_STEP_SUMMARY': str(root / 'summary')}
        with patch.dict(os.environ, environment), patch.object(sys, 'argv', ['ci-tree', 'reuse', '--directory', directory]), \
             patch.object(subject, 'tree_ci_api', tree_record_lookup(responses)):
            subject.tree_ci_reuse_cli()
        dependency = json.loads((root / 'dependency-map.json').read_text())
        assert dependency['commit'] == TREE_RECORD_MAIN_HEAD
        assert dependency['evidence_reuse']['head_sha'] == TREE_RECORD_HEAD
        from scripts.test.test_selection_policy import CORE_TEST_REASONS, choose_test_selection
        suite = sorted(set(CORE_TEST_REASONS) | set(dependency['tests']))
        dependency['tests'] = {name: {'paths': [], 'listed_directories': [],
            'complete': True} for name in suite}
        selection = choose_test_selection(dependency, suite, {}, TREE_RECORD_MAIN_HEAD, base_suite=suite)
        assert selection['gap'] is False and selection['full'] is False
        assert json.loads((root / 'timings.json').read_text()) == tree_record_full_run()[3]['timings.json']
        assert not (root / 'output').exists()
        assert TREE_RECORD_HEAD in (root / 'summary').read_text()


def verify_ci_tagged_commit_recordings():
    """Execute the real release shell guard against complete recorded API responses."""
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        executable = root / 'gh'
        executable.write_text(TREE_RECORD_GH_SHIM)
        executable.chmod(executable.stat().st_mode | 0o100)
        python_shim = root / 'python'
        python_shim.write_text(TREE_RECORD_PYTHON_SHIM)
        python_shim.chmod(python_shim.stat().st_mode | 0o100)
        handler = root / 'recorded_api.py'
        handler.write_text(TREE_RECORD_GH_PROGRAM)
        api_file = root / 'responses.json'
        environment = os.environ | {'PATH': os.pathsep.join((directory, str(Path(sys.executable).parent), os.environ['PATH'])),
            'TREE_RECORD_API': str(api_file), 'GITHUB_REPOSITORY': TREE_RECORD_REPOSITORY,
            'TREE_RECORD_PYTHON': sys.executable, 'TREE_RECORD_HANDLER': str(handler)}
        for fault in ('full', 'reused', 'tree', 'failed', 'expired', 'fork', 'chain', 'selected',
                      'reference-id', 'event', 'branch', 'empty', 'api'):
            record = tree_record_full_run()
            record[0].update(event='push', head_branch='main')
            reused = fault != 'full'
            if fault == 'failed':
                record[1][0]['conclusion'] = 'failure'
            if fault == 'expired':
                record[2][0]['expired'] = True
            if fault == 'fork':
                record[0]['head_repository']['full_name'] = 'other/project'
            if fault == 'chain':
                record[3]['reuse.json'] = {}
            if fault == 'selected':
                record[3]['selection.json']['full'] = False
            responses = tree_record_api_answers(record, reused=reused)
            if fault == 'reference-id':
                wrong_id = TREE_RECORD_RUN_ID + TREE_RECORD_MAIN_ID
                responses[f'actions/runs/{wrong_id}'] = record[0]
                reference = {'run_id': wrong_id, 'head_sha': TREE_RECORD_HEAD, 'tree': TREE_RECORD_TREE}
                responses[f'actions/artifacts/{TREE_RECORD_MAIN_ID}/zip'] = tree_record_zip(
                    record[3] | {'reuse.json': reference})
            sha = TREE_RECORD_MAIN_HEAD if reused else TREE_RECORD_HEAD
            runs_endpoint = f'actions/workflows/ci.yml/runs?head_sha={sha}&per_page=100'
            if fault == 'tree':
                responses[f'git/commits/{TREE_RECORD_HEAD}']['tree']['sha'] = TREE_RECORD_OTHER_TREE
            if fault in ('event', 'branch'):
                responses[runs_endpoint][0]['workflow_runs'][0]['event' if fault == 'event' else 'head_branch'] = 'pull_request' if fault == 'event' else 'work'
            if fault == 'empty':
                responses[runs_endpoint] = [{'workflow_runs': []}]
            if fault == 'api':
                responses = {}
            api_file.write_text(json.dumps({f'repos/{TREE_RECORD_REPOSITORY}/{key}': base64.b64encode(
                value if isinstance(value, bytes) else json.dumps(value).encode()).decode() for key, value in responses.items()}))
            result = subprocess.run(['bash', TREE_RECORD_SCRIPT], cwd=TREE_RECORD_ROOT,
                env=environment | {'GITHUB_SHA': sha}, capture_output=True, text=True)
            assert (result.returncode == 0) == (fault in ('full', 'reused')), (fault, result.stdout, result.stderr)


def test_tree_ci_release_reference():
    verify_ci_tagged_commit_recordings()


if __name__ == '__main__':
    test_tree_ci_workflow_transport()
    test_tree_ci_recorded_decisions()
    test_tree_ci_lookup_and_fallback()
    test_tree_ci_release_reference()
    print('OK test_ci_tree_evidence')
