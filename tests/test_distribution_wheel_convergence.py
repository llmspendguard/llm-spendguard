"""Offline proofs for cached wheels, dev preservation, and kind-aware attestation."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-distribution-wheel-convergence-")
from datetime import datetime, timezone
from contextlib import ExitStack
from pathlib import Path
import sys
import csv
import hashlib
import io
import json
import zipfile
import subprocess
import tomllib
from threading import Barrier, Lock, get_ident
from types import SimpleNamespace
from unittest.mock import patch
from _runner_budget_calibration import scaled_test_hang_guard_seconds

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
# Startup enforcement can preload the installed package; exercise this worktree's source instead.
for distribution_wheel_module_name in list(sys.modules):
    if (distribution_wheel_module_name == "spendguard"
            or distribution_wheel_module_name.startswith("spendguard.")):
        del sys.modules[distribution_wheel_module_name]
from spendguard import distribution, manifest

WHEEL_FIXTURE_VERSION = "8.7.6"
WHEEL_FIXTURE_OLD_VERSION = "7.6.5"
WHEEL_FIXTURE_SHA = "fixture-green-sha"
WHEEL_FIXTURE_STALE_SHA = "fixture-stale-sha"
WHEEL_FIXTURE_POLICY = {"probe_timeout_s": 2.0, "install_timeout_s": 3.0}
WHEEL_FIXTURE_REAL_GIT_POLICY = {**WHEEL_FIXTURE_POLICY,
                                 "install_timeout_s": distribution.DISTRIBUTION_INSTALL_TIMEOUT_S}
EDITABLE_POOL_FIXTURE_WORKERS = 3
EDITABLE_POOL_FIXTURE_FAILURE = "editable fixture failure"
WHEEL_FIXTURE_SITE_DIRECTORY = "site-packages"


@patch.object(distribution.fleet, 'interpreter_registration_refusal', new=lambda *_: None)
def test_distribution_editable_pool_concurrency_and_failure_isolation(tmp_path):
    target = wheel_fixture_target(tmp_path)
    (tmp_path / '.git').mkdir(exist_ok=True)
    (tmp_path / distribution.DISTRIBUTION_BUILD_PROJECT_FILENAME).write_text('[project]\ndependencies = []\n')
    interpreters = [{"python": str(tmp_path / str(index) / "bin" / "python"),
                     "venv": str(tmp_path / str(index)), "kind": "venv"}
                    for index in range(EDITABLE_POOL_FIXTURE_WORKERS)]
    failed_python = interpreters[0]["python"]
    rendezvous = Barrier(EDITABLE_POOL_FIXTURE_WORKERS)
    events_lock = Lock()
    entered = set()
    installed = set()
    hooks = set()
    refresh_threads = set()
    caller_thread = get_ident()
    healthy_probe = {"confirmed": True, "version": WHEEL_FIXTURE_VERSION,
                     "metadata_version": WHEEL_FIXTURE_VERSION, "sha": target["sha"],
                     "dirty": False, "gate_enforcing": True,
                     "import_path": str(tmp_path / "spendguard" / "__init__.py"), "site_packages": []}

    def editable_pool_fixture_refresh(python, checkout, timeout, *, wheel_cache):
        assert checkout == str(tmp_path)
        assert timeout == WHEEL_FIXTURE_POLICY["install_timeout_s"]
        with events_lock:
            entered.add(python)
            refresh_threads.add(get_ident())
        rendezvous.wait(timeout=scaled_test_hang_guard_seconds())
        if python == failed_python:
            raise RuntimeError(EDITABLE_POOL_FIXTURE_FAILURE)
        with events_lock:
            installed.add(python)

    def editable_pool_fixture_probe(python, _policy):
        with events_lock:
            current = python in installed
        probe = healthy_probe if current else {**healthy_probe, "sha": WHEEL_FIXTURE_STALE_SHA}
        return {**probe, "site_packages": [str(Path(python).parent.parent / WHEEL_FIXTURE_SITE_DIRECTORY)]}

    def editable_pool_fixture_hook(venv, *, install_pkg):
        assert install_pkg is False
        with events_lock:
            hooks.add(venv)
        return 0

    original_attestation = distribution.distribution_install_attestation

    def editable_pool_fixture_attestation(*args, **kwargs):
        # Every convergence action must finish before the first row is attested.
        assert entered == {item["python"] for item in interpreters}
        assert installed == {item["python"] for item in interpreters if item["python"] != failed_python}
        assert hooks == {item["venv"] for item in interpreters if item["python"] != failed_python}
        return original_attestation(*args, **kwargs)

    with ExitStack() as patches:
        patches.enter_context(patch("spendguard.platform.host_scheduler_boundary.require_host_installation_consistency"))
        replacements = [
            (distribution, "resolve_distribution_target", {"return_value": target}),
            (distribution, "distribution_policy", {"return_value": WHEEL_FIXTURE_POLICY}),
            (distribution, "review_distribution_pending_restores", {"return_value": []}),
            (distribution.config, "_cfg_get", {"return_value": EDITABLE_POOL_FIXTURE_WORKERS}),
            (distribution.consumer_audit, "audit_consumer_workspaces",
             {"return_value": {"consumers": [], "pruned_at_depth": []}}),
            (distribution.setup, "discover_distribution_interpreters",
             {"return_value": {"interpreters": interpreters, "gaps": []}}),
            (distribution, "inspect_distribution_install", {"return_value": editable_fixture_install(tmp_path)}),
            (distribution, "distribution_dev_venv_status", {"return_value": (True, None)}),
            (distribution, "prepare_distribution_checkout", {"return_value": str(tmp_path)}),
            (distribution, "ensure_distribution_wheel", {}),
            (distribution, "distribution_preflight_requirements", {"return_value": []}),
            (distribution.release, "_git_src", {"return_value": '[project]\nname = "fixture"\nversion = "1"\ndependencies = []\n[build-system]\nrequires = ["setuptools"]\n'}),
            (distribution, "distribution_editable_preflight_requirements", {"return_value": []}),
            (distribution, "distribution_preflight_consumer", {"side_effect": lambda python, *_, **kwargs: {
                "surface": python, "evaluated": True, "unprovidable_requirements": []}}),
            (distribution.fleet, "_refresh_editable_install", {"side_effect": editable_pool_fixture_refresh}),
            (distribution.setup, "install_hook", {"side_effect": editable_pool_fixture_hook}),
            (distribution, "probe_distribution_interpreter", {"side_effect": editable_pool_fixture_probe}),
            (distribution, "distribution_install_attestation", {"side_effect": editable_pool_fixture_attestation}),
            (distribution, "attest_distribution_api_consumers", {"return_value": []}),
            (distribution, "attest_distribution_daemons", {"return_value": []}),
            (distribution, "attest_distribution_host",
             {"return_value": distribution.distribution_surface_row("host", "host", True, True)}),
        ]
        for owner, attribute, options in replacements:
            patches.enter_context(patch.object(owner, attribute, **options))
        result = distribution.distribute_fleet(settings={})
    assert len(refresh_threads) == EDITABLE_POOL_FIXTURE_WORKERS
    assert caller_thread not in refresh_threads
    rows = {row["surface"]: row for row in result["surfaces"]}
    assert rows[failed_python]["straggler_reason"] == f"convergence failed: {EDITABLE_POOL_FIXTURE_FAILURE}"
    for python in installed:
        assert rows[python]["action_taken"] == "editable-reinstalled"
        assert rows[python]["straggler_reason"] is None
        assert rows[python]["on_version"] is True


def wheel_fixture_target(root):
    return {"sha": WHEEL_FIXTURE_SHA, "version": WHEEL_FIXTURE_VERSION,
            "green_version": WHEEL_FIXTURE_VERSION, "checkout": str(root)}


def create_convergence_fixture_wheel(root, target):
    directory = root / distribution.DISTRIBUTION_WHEELS_DIRECTORY / target["sha"]
    directory.mkdir(parents=True, exist_ok=True)
    wheel = directory / f"llm_spendguard-{target['version']}-py3-none-any.whl"
    record_name = f"llm_spendguard-{target['version']}.dist-info/RECORD"
    stream = io.StringIO(newline="")
    csv.writer(stream).writerows([["spendguard/__init__.py", "fixture-digest", "1"], [record_name, "", ""]])
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr(record_name, stream.getvalue())
    wheel.with_name(wheel.name + distribution.DISTRIBUTION_WHEEL_PROVENANCE_SUFFIX).write_text(
        json.dumps({"sha": target["sha"], "wheel_sha256": hashlib.sha256(wheel.read_bytes()).hexdigest()}))
    return stream.getvalue()


def editable_fixture_install(checkout):
    return {"install_kind": manifest.MANIFEST_EDITABLE_KIND, "wheel_version": None,
            "editable_origin": str(checkout)}


def test_distribution_dev_venv_inside_checkout_is_dev(tmp_path):
    (tmp_path / distribution.DISTRIBUTION_GIT_METADATA_NAME).mkdir()
    venv = tmp_path / "venv"
    with patch.object(distribution, 'distribution_config_value', return_value='venv'):
        assert distribution.distribution_dev_venv_status(
            editable_fixture_install(tmp_path), wheel_fixture_target(tmp_path), venv) == (True, None)


def test_distribution_dev_venv_inside_checkout_worktree_is_dev(tmp_path):
    checkout = tmp_path / "checkout"
    common_git = checkout / distribution.DISTRIBUTION_GIT_METADATA_NAME
    common_git.mkdir(parents=True)
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    worktree_git_directory = common_git / distribution.DISTRIBUTION_WORKTREES_DIRECTORY / "fixture"
    (worktree / distribution.DISTRIBUTION_GIT_METADATA_NAME).write_text(
        f"{distribution.DISTRIBUTION_GITDIR_PREFIX} {worktree_git_directory}")
    venv = worktree / "venv" / "bin" / "python"
    assert distribution.distribution_dev_venv_status(
        editable_fixture_install(checkout), wheel_fixture_target(checkout), venv) == ("development_checkout", None)


def test_distribution_editable_consumer_outside_working_tree_is_not_dev(tmp_path):
    checkout = tmp_path / "checkout"
    (checkout / distribution.DISTRIBUTION_GIT_METADATA_NAME).mkdir(parents=True)
    consumer_python = tmp_path / "consumer" / "venv" / "bin" / "python"
    assert distribution.distribution_dev_venv_status(
        editable_fixture_install(checkout), wheel_fixture_target(checkout), consumer_python) == (False, None)


def test_distribution_non_editable_consumer_is_not_dev(tmp_path):
    install = {"install_kind": manifest.MANIFEST_WHEEL_KIND, "wheel_version": WHEEL_FIXTURE_VERSION,
               "editable_origin": None}
    consumer_python = tmp_path / "consumer" / "venv" / "bin" / "python"
    assert distribution.distribution_dev_venv_status(
        install, wheel_fixture_target(tmp_path / "checkout"), consumer_python) == (False, None)


def test_distribution_prefer_installed_attestation_accepts_target_wheel_probe(tmp_path):
    target = wheel_fixture_target(tmp_path)
    record = create_convergence_fixture_wheel(tmp_path, target)
    target_probe = {"confirmed": True, "version": WHEEL_FIXTURE_VERSION,
                    "metadata_version": WHEEL_FIXTURE_VERSION, "installed_record": record}
    for stale_install in (
            {"install_kind": manifest.MANIFEST_EDITABLE_KIND, "wheel_version": None,
             "prefer_installed": True},
            {"install_kind": manifest.MANIFEST_WHEEL_KIND, "wheel_version": WHEEL_FIXTURE_OLD_VERSION,
             "prefer_installed": True}):
        with patch.object(distribution.config, "HOME", tmp_path):
            assert distribution.distribution_install_attestation(stale_install, target_probe, target) == (True, None)
            missing_record = {key: value for key, value in target_probe.items() if key != "installed_record"}
            assert distribution.distribution_install_attestation(stale_install, missing_record, target)[0] is False
    for provenance in (tmp_path / distribution.DISTRIBUTION_WHEELS_DIRECTORY / target["sha"]).glob(
            "*" + distribution.DISTRIBUTION_WHEEL_PROVENANCE_SUFFIX):
        provenance.unlink()
    fresh_target = wheel_fixture_target(tmp_path)
    with patch.object(distribution.config, "HOME", tmp_path):
        assert distribution.distribution_install_attestation(stale_install, target_probe, fresh_target)[0] is False


def test_distribution_wheel_attestation_rejects_src_first_hook(tmp_path):
    target = wheel_fixture_target(tmp_path)
    install = {"install_kind": manifest.MANIFEST_WHEEL_KIND,
               "wheel_version": WHEEL_FIXTURE_VERSION, "prefer_installed": False}
    probe = {"confirmed": True, "version": WHEEL_FIXTURE_VERSION,
             "metadata_version": WHEEL_FIXTURE_VERSION, "loaded_from_distribution": False}
    assert distribution.distribution_install_attestation(install, probe, target) == (
        False, "hook_loads_other_source")


def test_distribution_unreadable_worktree_metadata_is_unknown(tmp_path):
    checkout = tmp_path / "checkout"
    (checkout / distribution.DISTRIBUTION_GIT_METADATA_NAME).mkdir(parents=True)
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    (worktree / distribution.DISTRIBUTION_GIT_METADATA_NAME).write_text("unknown metadata")
    status, error = distribution.distribution_dev_venv_status(
        editable_fixture_install(checkout), wheel_fixture_target(checkout), worktree / "venv")
    assert status is None and error == "venv_working_tree_unknown"


def test_distribution_wheel_build_cache_and_version_cross_check(tmp_path):
    target = wheel_fixture_target(tmp_path)
    wheel_name = f"llm_spendguard-{WHEEL_FIXTURE_VERSION}-py3-none-any.whl"
    preserved = tmp_path / distribution.DISTRIBUTION_BUILD_DIRECTORY_NAME / "foreign"
    preserved.parent.mkdir()
    preserved.write_bytes(b"foreign build evidence")
    convergence_project_manifest = Path(__file__).resolve().parents[1] / "pyproject.toml"
    (tmp_path / convergence_project_manifest.name).write_bytes(convergence_project_manifest.read_bytes())
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "add", convergence_project_manifest.name], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=fixture", "-c",
                    "user.email=fixture@example.invalid", "commit", "-qm", "fixture"], check=True)
    target["sha"] = subprocess.check_output(["git", "-C", str(tmp_path), "rev-parse", "HEAD"], text=True).strip()
    real_run = subprocess.run
    convergence_build_requirements = tomllib.loads(convergence_project_manifest.read_text())["build-system"]["requires"]
    convergence_backend_install = [
        "-m", "pip", "install", "--upgrade", "--no-index", "--find-links",
        str(Path(distribution.__file__).with_name(distribution.DISTRIBUTION_BUILD_WHEELHOUSE_DIRECTORY)),
        *convergence_build_requirements,
    ]

    def fixture_build(command, **options):
        if command[0] == "git":
            return real_run(command, **options)
        if command[1:] == list(distribution.DISTRIBUTION_PIP_PROBE_COMMAND):
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if command[1:] == convergence_backend_install:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        assert "--no-deps" in command and "--no-build-isolation" in command
        (Path(command[command.index("--wheel-dir") + 1]) / wheel_name).touch()
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    with patch.object(distribution.config, "HOME", tmp_path / "state"), patch.object(
            distribution.subprocess, "run", side_effect=fixture_build) as builder:
        first = distribution.ensure_distribution_wheel(target, tmp_path, WHEEL_FIXTURE_REAL_GIT_POLICY)
        second = distribution.ensure_distribution_wheel(target, tmp_path, WHEEL_FIXTURE_REAL_GIT_POLICY)
    assert first == second
    assert preserved.read_bytes() == b"foreign build evidence"
    assert [invocation.args[0][1:] for invocation in builder.call_args_list if invocation.args[0][0] != "git"] == [
        list(distribution.DISTRIBUTION_PIP_PROBE_COMMAND),
        convergence_backend_install,
        [*distribution.DISTRIBUTION_WHEEL_BUILD_COMMAND, "--wheel-dir", str(first.parent),
         builder.call_args_list[-1].args[0][-1]],
    ]

    wrong_target = {**target, "version": WHEEL_FIXTURE_OLD_VERSION}
    with patch.object(distribution.config, "HOME", tmp_path / "state"), patch.object(
            distribution.subprocess, "run", side_effect=fixture_build):
        try:
            distribution.ensure_distribution_wheel(wrong_target, tmp_path, WHEEL_FIXTURE_REAL_GIT_POLICY)
        except ValueError as exc:
            assert "built wheel version does not match target" in str(exc)
            assert WHEEL_FIXTURE_OLD_VERSION in str(exc)
        else:
            raise AssertionError("wrong-version rollback wheel was silently accepted")

@patch.object(distribution, "compare_distribution_wheel_record", new=lambda *_: (True, None))
@patch.object(distribution.fleet, 'interpreter_registration_refusal', new=lambda *_: None)
def test_distribution_consumer_uses_wheel_and_canonical_dev_stays_editable(tmp_path):
    tmp_path = tmp_path.resolve()
    (tmp_path / distribution.DISTRIBUTION_BUILD_PROJECT_FILENAME).write_text('[project]\ndependencies = []\n')
    (tmp_path / distribution.DISTRIBUTION_GIT_METADATA_NAME).mkdir()
    dev_python = str(tmp_path / "dev" / "bin" / "python")
    consumer_python = str(tmp_path / "consumer" / "bin" / "python")
    default_consumer_python = str(tmp_path / "default-consumer" / "bin" / "python")
    inventory = {"interpreters": [
        {"python": dev_python, "venv": str(tmp_path / "dev"), "kind": "venv"},
        {"python": consumer_python, "venv": str(tmp_path / "consumer"), "kind": "venv"},
        {"python": default_consumer_python, "venv": str(tmp_path / "default-consumer"), "kind": "venv"},
    ], "gaps": []}
    installs = []
    hook_modes = {}

    def fixture_kind(python, *_args, **_options):
        if python == dev_python:
            return {"install_kind": manifest.MANIFEST_EDITABLE_KIND, "wheel_version": None,
                    "editable_origin": str(tmp_path)}
        return {"install_kind": manifest.MANIFEST_WHEEL_KIND, "wheel_version": WHEEL_FIXTURE_VERSION,
                "editable_origin": None, "prefer_installed": python == consumer_python}

    target = wheel_fixture_target(tmp_path)
    healthy_wheel_probe = {"confirmed": True, "version": WHEEL_FIXTURE_VERSION,
                           "metadata_version": WHEEL_FIXTURE_VERSION, "sha": None,
                           "dirty": True, "gate_enforcing": True,
                           "import_path": str(tmp_path / "spendguard" / "__init__.py"), "site_packages": []}
    healthy_editable_probe = {**healthy_wheel_probe, "sha": target["sha"], "dirty": False}
    stale_wheel_probe = {**healthy_wheel_probe, "version": WHEEL_FIXTURE_OLD_VERSION,
                         "metadata_version": WHEEL_FIXTURE_OLD_VERSION}
    stale_editable_probe = {**healthy_editable_probe, "version": WHEEL_FIXTURE_OLD_VERSION,
                            "metadata_version": WHEEL_FIXTURE_OLD_VERSION,
                            "sha": WHEEL_FIXTURE_STALE_SHA}

    def fixture_probe(python, _policy):
        install_kind = "editable" if python == dev_python else "wheel"
        installed = any(event[0] == install_kind and event[1] == python for event in installs)
        if python == dev_python:
            probe = healthy_editable_probe if installed else stale_editable_probe
        else:
            probe = healthy_wheel_probe if installed else stale_wheel_probe
        return {**probe, "site_packages": [str(Path(python).parent.parent / WHEEL_FIXTURE_SITE_DIRECTORY)]}

    def fixture_install_hook(venv, *, install_pkg, prefer_installed=False, expected_version=None):
        assert install_pkg is False
        assert expected_version == (None if venv == str(tmp_path / "dev") else WHEEL_FIXTURE_VERSION)
        hook_modes[venv] = prefer_installed
        return 0

    healthy_host = distribution.distribution_surface_row("host", "host", True, True)
    config_value = distribution.distribution_config_value
    with patch("spendguard.platform.host_scheduler_boundary.require_host_installation_consistency"), \
            patch.object(distribution, "distribution_config_value", side_effect=lambda key: "dev" if key == "dev_venv" else config_value(key)), \
            patch.object(distribution, "resolve_distribution_target", return_value=target), patch.object(
            distribution, "distribution_policy", return_value=WHEEL_FIXTURE_POLICY), patch.object(
            distribution.consumer_audit, "audit_consumer_workspaces",
            return_value={"consumers": [], "pruned_at_depth": []}), patch.object(
            distribution.setup, "discover_distribution_interpreters", return_value=inventory), patch.object(
            distribution, "inspect_distribution_install", side_effect=fixture_kind), patch.object(
            distribution, "prepare_distribution_checkout", return_value=str(tmp_path)), patch.object(
            distribution, "ensure_distribution_wheel"), patch.object(
            distribution, "distribution_preflight_requirements", return_value=[]), patch.object(
            distribution.release, "_git_src", return_value='[project]\nname = "fixture"\nversion = "1"\ndependencies = []\n[build-system]\nrequires = ["setuptools"]\n'), patch.object(
            distribution.setup, "_consumer_editable_install_command", return_value=["pip", "install"]), patch.object(
            distribution, "distribution_preflight_consumer",
            side_effect=lambda python, *_, **kwargs: {"surface": python, "evaluated": True, "unprovidable_requirements": [], "pip": {"returncode": 0}}), patch.object(
            distribution.setup, "refresh_consumer_wheel_package",
            side_effect=lambda python, cache, version, timeout: installs.append(("wheel", python, version))), patch.object(
            distribution.fleet, "_refresh_editable_install",
            side_effect=lambda python, checkout, timeout, **kwargs: installs.append(("editable", python, checkout))), patch.object(
            distribution.setup, "install_hook", side_effect=fixture_install_hook), patch.object(
            distribution, "probe_distribution_interpreter", side_effect=fixture_probe), patch.object(
            distribution, "attest_distribution_api_consumers", return_value=[]), patch.object(
            distribution, "attest_distribution_daemons", return_value=[]), patch.object(
            distribution, "attest_distribution_host", return_value=healthy_host):
        result = distribution.distribute_fleet()
    assert result["exit_code"] == 0, result
    assert result["summary"] == {"converged": 4, "total": 4, "coverage_denominator": 4,
                                 "stragglers": [], "retired_dead": 0, "retired_gone": 0,
                                 "pending": [], "absent_registrations_pruned": 0, "unreviewed": [],
                                 "already_unarmed_skipped": [],
                                 "declared_non_probeable": 0, "development_checkouts": 0, "hook_free_declared": 0,
                                 "superseded_service_venvs": 0, "temporary_roots": 0,
                                 "class_paths": dict(distribution.consumer_audit.CONSUMER_AUDIT_ROLL_OUT_CLASS_MOVE_PATHS),
                                 "classification_counts": {"consumer_venv": 2, "development_venv": 1, "host": 1}}, result["summary"]
    rows = {row["surface"]: row for row in result["surfaces"]}
    assert rows[consumer_python]["on_version"] is True
    assert rows[default_consumer_python]["on_version"] is True
    assert ("wheel", consumer_python, WHEEL_FIXTURE_VERSION) in installs
    assert ("wheel", default_consumer_python, WHEEL_FIXTURE_VERSION) in installs
    assert ("editable", dev_python, str(tmp_path)) in installs
    assert hook_modes[str(tmp_path / "consumer")] is True
    assert hook_modes[str(tmp_path / "default-consumer")] is True
    assert not any(event[0] == "wheel" and event[1] == dev_python for event in installs)


@patch.object(distribution.fleet, 'interpreter_registration_refusal', new=lambda *_: None)
def test_distribution_check_reports_install_kind_reasons(tmp_path):
    target = wheel_fixture_target(tmp_path)
    record = create_convergence_fixture_wheel(tmp_path, target)
    probe = {"confirmed": True, "version": WHEEL_FIXTURE_VERSION,
             "installed_record": record, "metadata_version": WHEEL_FIXTURE_VERSION, "sha": None,
             "dirty": True, "gate_enforcing": True}
    correct_python = str(tmp_path / "correct" / "bin" / "python")
    wrong_python = str(tmp_path / "wrong" / "bin" / "python")
    editable_python = str(tmp_path / "editable" / "bin" / "python")
    for executable in (correct_python, wrong_python, editable_python):
        executable_path = Path(executable)
        executable_path.parent.mkdir(parents=True, exist_ok=True)
        executable_path.touch()
    verified_at = datetime.now(timezone.utc).isoformat()
    persisted = {"schema_version": manifest.MANIFEST_SCHEMA_VERSION,
                 "writer_version": manifest.SPENDGUARD_WRITER_VERSION,
                 "last_verified_at": verified_at,
                 "enumeration_root_mtimes": manifest.manifest_scan_root_mtimes(()),
                 "gaps": [], "surfaces": [
        {"surface_kind": "venv", "canonical_path": correct_python,
         "install_kind": manifest.MANIFEST_WHEEL_KIND, "wheel_version": WHEEL_FIXTURE_VERSION,
         "last_verified_at": verified_at,
         "audit_cache_key": manifest.interpreter_audit_cache_key(correct_python)},
        {"surface_kind": "venv", "canonical_path": wrong_python,
         "install_kind": manifest.MANIFEST_WHEEL_KIND, "wheel_version": WHEEL_FIXTURE_OLD_VERSION,
         "last_verified_at": verified_at,
         "audit_cache_key": manifest.interpreter_audit_cache_key(wrong_python)},
        {"surface_kind": "venv", "canonical_path": editable_python,
         "install_kind": manifest.MANIFEST_EDITABLE_KIND, "wheel_version": None,
         "editable_origin": str(tmp_path / "other"), "last_verified_at": verified_at,
         "audit_cache_key": manifest.interpreter_audit_cache_key(editable_python)},
    ]}
    manifest_file = tmp_path / manifest.MANIFEST_FILENAME
    manifest_file.touch()
    healthy_host = distribution.distribution_surface_row("host", "host", True, True)
    inventory = {"interpreters": [
        {"python": surface["canonical_path"], "venv": str(Path(surface["canonical_path"]).parent.parent),
         "kind": "venv", "install": surface} for surface in persisted["surfaces"]], "gaps": []}
    def probe_wheel_fixture_interpreter(python, policy):
        site = Path(python).parent.parent / "site-packages"
        return {**probe, "import_path": str(site / "spendguard" / "__init__.py"), "site_packages": [str(site)]}
    with patch.object(distribution.config, "HOME", tmp_path), patch.object(distribution.setup, "discover_distribution_interpreters", return_value=inventory), patch.object(distribution, "resolve_distribution_target", return_value=target), patch.object(
            distribution, "distribution_policy", return_value=WHEEL_FIXTURE_POLICY), patch.object(
            distribution.consumer_audit, "audit_consumer_workspaces",
            return_value={"consumers": [], "pruned_at_depth": []}), patch.object(
            manifest, "manifest_path", return_value=manifest_file), patch.object(
            manifest, "read_surface_manifest", return_value=persisted), patch.object(
            distribution, "probe_distribution_interpreter", side_effect=probe_wheel_fixture_interpreter), patch.object(
            distribution, "attest_distribution_api_consumers", return_value=[]), patch.object(
            distribution, "attest_distribution_daemons", return_value=[]), patch.object(
            distribution, "attest_distribution_host", return_value=healthy_host):
        result = distribution.distribute_fleet(check=True, roots=[])
    rows = {row["surface"]: row for row in result["surfaces"]}
    assert rows[correct_python]["on_version"] is True
    assert rows[correct_python]["straggler_reason"] is None
    assert rows[wrong_python]["straggler_reason"] == "wrong_version"
    assert rows[editable_python]["straggler_reason"] == "still_editable"
    assert result["exit_code"] != 0


if __name__ == "__main__":
    import tempfile
    with tempfile.TemporaryDirectory() as temporary_directory:
        test_distribution_editable_pool_concurrency_and_failure_isolation(Path(temporary_directory))
    with tempfile.TemporaryDirectory() as temporary_directory:
        test_distribution_dev_venv_inside_checkout_is_dev(Path(temporary_directory))
    with tempfile.TemporaryDirectory() as temporary_directory:
        test_distribution_dev_venv_inside_checkout_worktree_is_dev(Path(temporary_directory))
    with tempfile.TemporaryDirectory() as temporary_directory:
        test_distribution_editable_consumer_outside_working_tree_is_not_dev(Path(temporary_directory))
    with tempfile.TemporaryDirectory() as temporary_directory:
        test_distribution_non_editable_consumer_is_not_dev(Path(temporary_directory))
    with tempfile.TemporaryDirectory() as temporary_directory:
        test_distribution_unreadable_worktree_metadata_is_unknown(Path(temporary_directory))
    with tempfile.TemporaryDirectory() as temporary_directory:
        test_distribution_wheel_build_cache_and_version_cross_check(Path(temporary_directory))
    with tempfile.TemporaryDirectory() as temporary_directory:
        test_distribution_consumer_uses_wheel_and_canonical_dev_stays_editable(Path(temporary_directory))
    with tempfile.TemporaryDirectory() as temporary_directory:
        test_distribution_check_reports_install_kind_reasons(Path(temporary_directory))
    with tempfile.TemporaryDirectory() as temporary_directory:
        test_distribution_prefer_installed_attestation_accepts_target_wheel_probe(Path(temporary_directory))
    with tempfile.TemporaryDirectory() as temporary_directory:
        test_distribution_wheel_attestation_rejects_src_first_hook(Path(temporary_directory))
    print("PASS distribution wheel convergence")
