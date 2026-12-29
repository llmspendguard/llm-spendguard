"""Fleet convergence and fail-closed release attestation (no model calls)."""
from __future__ import annotations

from ..capability_cli_parsing import add_registered_cli_argument

import argparse
import ast
from dataclasses import dataclass, field
from datetime import datetime, timezone
from importlib.resources import files as acceptance_resource_files
import hashlib
import json
import logging
import math
import os
import platform as host_platform
from pathlib import Path
import contextlib
import csv
import fcntl
import io
import shutil
import signal
import sqlite3
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import uuid
import zipfile
from typing import Any, Literal
from concurrent.futures import as_completed

from .. import config, consumer_audit, fleet, release, setup
from . import platform_accessors as _platform_accessors
from ._version import __version__ as SPENDGUARD_WRITER_VERSION
from .fleet import distribution_declared_module_versions
from . import offline_python_build
from . import distribution_user_site
from spendguard.analyze.assurance.capability_readiness import (
    ACCEPTANCE_FAILED, ACCEPTANCE_NOT_EVALUATED, ACCEPTANCE_PASSED, ACCEPTANCE_STATUSES,
    READINESS_MANIFEST_RESOURCE, judge_release_acceptance,
)


ACCEPTANCE_ATTESTATION_PREFIX = "spendguard-release-acceptance: "
ACCEPTANCE_ATTESTED_FIELDS = ("commit", "wheel_content_sha256", "results", "waivers")
PROMPT_ANSWERING_CATALOG_MODES = frozenset(("agent", "chat", "live", "responses", "vision"))
WHEEL_PACKAGE_PREFIX = "spendguard/"
WHEEL_SOURCE_ROOT = "src/"
WHEEL_IDENTITY_METADATA_FIELDS = ("Name", "Version", "Requires-Python")
WHEEL_BUILD_GENERATOR_FIELD = "Generator:"
SQLITE_FILE_HEADER = b"SQLite format 3\x00"
CATALOG_COMPILER_CACHE_KEY = "source_content_hash"
ACCEPTANCE_METERED_MESSAGE_FRAMING_TOKENS = 4096
ACCEPTANCE_ROUTE_ANSWERS_PROMISE_ID = "route-answers"
ACCEPTANCE_CUTOFF_PROMISE_ID = "cut-off-call-contained"
ACCEPTANCE_PRIVATE_REPLY_DIRECTORY = "reply-evidence"


@dataclass(frozen=True)
class AcceptancePromise:
    """One declared release promise and the measurement it requires."""
    id: str
    phase: Literal["before_publish", "after_deploy"]
    promise: str
    rows: list[dict[str, Any]]
    performer: str
    arguments: dict[str, Any]
    check_timeout_s: float
    estimate: dict[str, int]
    requires: dict[str, str] | None = None
    uses: dict[str, str] = field(default_factory=dict)
    exclusive: bool = False


def load_acceptance_promises():
    """Load the one declared list of release promises, in declaration order."""
    declaration = json.loads(acceptance_resource_files("spendguard").joinpath(READINESS_MANIFEST_RESOURCE).read_text(encoding="utf-8"))
    promises = tuple(AcceptancePromise(**promise) for promise in declaration["acceptance_promises"])
    if not promises or len({promise.id for promise in promises}) != len(promises):
        raise ValueError("Release promises must be declared, each under its own identifier")
    return promises


def non_prompt_answering_providers():
    """Metered providers with catalogued kinds that cannot answer a prompt."""
    from spendguard.generate.execution.execution_accessors import PROVIDERS as execution_provider_declarations
    from spendguard.store.reference_data.model_catalog import all_records as catalogued_model_records
    modes = {}
    for record in catalogued_model_records().values():
        capabilities = record.get("capabilities")
        mode = capabilities.get("mode") if isinstance(capabilities, dict) else None
        modes.setdefault(record.get("provider"), set()).add(mode)
    return tuple(sorted((provider, tuple(sorted(modes[provider])))
                        for provider in execution_provider_declarations
                        if modes.get(provider) and not modes[provider].intersection(PROMPT_ANSWERING_CATALOG_MODES)))


def acceptance_route_names(route_kind):
    """Every route of one kind, read from the lane and provider registries."""
    from spendguard.generate.execution.execution_accessors import PROVIDERS as execution_provider_declarations
    from spendguard.store.reference_data import all_lanes, lane_spec
    if route_kind == "plan_lane":
        return tuple(sorted(all_lanes()))
    if route_kind == "agentic_plan_lane":
        return tuple(sorted(lane for lane in all_lanes() if lane_spec(lane).get("agentic")))
    if route_kind == "metered_provider":
        return tuple(sorted(set(execution_provider_declarations) -
                            {provider for provider, _ in non_prompt_answering_providers()}))
    if route_kind in ("metered_api", "host"):
        return ("any",)
    raise ValueError(f"Unknown acceptance route kind: {route_kind}")


def acceptance_rows(phase, promises=None):
    """Every promised route and Python edge that needs a result in one phase."""
    return [{"id": f"{promise.id}/{declared['route_kind']}:{route}/{edge}", "promise": promise.id,
             "route_kind": declared["route_kind"], "route": route, "python_edge": edge}
            for promise in (load_acceptance_promises() if promises is None else promises) if promise.phase == phase
            for declared in promise.rows
            for route in acceptance_route_names(declared["route_kind"])
            for edge in declared["pythons"]]


def render_acceptance_attestation(record):
    """Public allowlisted facts and a digest that detects accidental edits."""
    attested = {field: record[field] for field in ACCEPTANCE_ATTESTED_FIELDS[:2]}
    attested["results"] = {name: {key: result[key] for key in ("state", "measured_at")}
                           for name, result in sorted(record["results"].items())}
    attested["waivers"] = [{key: waiver[key] for key in ("name", "reason")} for waiver in record["waivers"]]
    payload = json.dumps(attested, sort_keys=True, separators=(",", ":"))
    attested["digest"] = hashlib.sha256(payload.encode()).hexdigest()
    return ACCEPTANCE_ATTESTATION_PREFIX + json.dumps(attested, sort_keys=True, separators=(",", ":"))


def read_acceptance_attestation(tag_message):
    """The one attested record in a tag message, or None for an invalid message."""
    lines = [line.removeprefix(ACCEPTANCE_ATTESTATION_PREFIX) for line in tag_message.splitlines()
             if line.startswith(ACCEPTANCE_ATTESTATION_PREFIX)]
    try:
        attested = json.loads(lines[0]) if len(lines) == 1 else None
    except ValueError:
        return None
    if not isinstance(attested, dict) or set(attested) != {*ACCEPTANCE_ATTESTED_FIELDS, "digest"}:
        return None
    try:
        digest = attested.pop("digest")
        if not isinstance(digest, str) or digest != hashlib.sha256(
                json.dumps(attested, sort_keys=True, separators=(",", ":")).encode()).hexdigest():
            return None
        if not isinstance(attested["results"], dict) or not isinstance(attested["waivers"], list):
            return None
        if any(not isinstance(result, dict) or set(result) != {"state", "measured_at"}
               for result in attested["results"].values()):
            return None
        if any(not isinstance(waiver, dict) or set(waiver) != {"name", "reason"}
               for waiver in attested["waivers"]):
            return None
    except (TypeError, ValueError, KeyError):
        return None
    return attested


def _wheel_sqlite_row_bytes(row):
    """Frame each SQLite value by storage class and exact payload length."""
    encoded = bytearray()
    for value in row:
        if value is None:
            storage_class, payload = b"N", b""
        elif isinstance(value, int):
            storage_class, payload = b"I", str(value).encode("ascii")
        elif isinstance(value, float):
            storage_class, payload = b"R", struct.pack("!d", value)
        elif isinstance(value, str):
            storage_class, payload = b"T", value.encode("utf-8", "surrogateescape")
        else:
            storage_class, payload = b"B", bytes(value)
        encoded.extend(storage_class)
        encoded.extend(str(len(payload)).encode("ascii"))
        encoded.extend(b":")
        encoded.extend(payload)
    return bytes(encoded)


def _wheel_sqlite_content_identity(content):
    """Hash SQLite schema and row multisets, independent of file layout."""
    digest = hashlib.sha256()
    with contextlib.closing(sqlite3.connect(":memory:")) as connection:
        connection.text_factory = lambda raw: raw.decode("utf-8", "surrogateescape")
        connection.deserialize(content)
        connection.execute("PRAGMA query_only=ON")
        schema = connection.execute("SELECT type, name, tbl_name, sql FROM sqlite_master").fetchall()
        for encoded in sorted(_wheel_sqlite_row_bytes(row) for row in schema):
            digest.update(b"S")
            digest.update(_wheel_sqlite_row_bytes((encoded,)))
        for table in sorted(row[1] for row in schema if row[0] == "table"):
            quoted = '"' + table.replace('"', '""') + '"'
            cursor = connection.execute(f"SELECT * FROM {quoted}")
            columns = [description[0] for description in cursor.description]
            cache_key_position = columns.index("key") if table == "compile_meta" and "key" in columns else None
            rows = (_wheel_sqlite_row_bytes(row) for row in cursor
                    if cache_key_position is None or row[cache_key_position] != CATALOG_COMPILER_CACHE_KEY)
            digest.update(b"T")
            digest.update(_wheel_sqlite_row_bytes((table,)))
            for encoded in sorted(rows):
                digest.update(b"R")
                digest.update(_wheel_sqlite_row_bytes((encoded,)))
    return digest.hexdigest()


def _wheel_member_identity(name, content):
    """Hash every wheel member except RECORD and the build tool's WHEEL version line."""
    if name.endswith(".dist-info/RECORD"):
        return None
    if name.endswith(".dist-info/WHEEL"):
        content = b"".join(line for line in content.splitlines(keepends=True)
                           if not line.startswith(WHEEL_BUILD_GENERATOR_FIELD.encode()))
    if content.startswith(SQLITE_FILE_HEADER):
        return _wheel_sqlite_content_identity(content)
    return hashlib.sha256(content).hexdigest()


def read_wheel_identity(wheel):
    """Name, version, supported Pythons, file hash and content hash of a built wheel."""
    path = Path(wheel).expanduser().resolve(strict=True)
    digest, metadata = hashlib.sha256(), {}
    with zipfile.ZipFile(path) as archive:
        seen_members = set()
        for entry in sorted(archive.infolist(), key=lambda entry: entry.filename):
            name = entry.filename
            if name in seen_members:
                raise ValueError(f"duplicate wheel member: {name}")
            seen_members.add(name)
            content = b"" if entry.is_dir() else archive.read(entry)
            if name.endswith(".dist-info/METADATA"):
                metadata = dict(line.split(": ", 1) for line in content.decode("utf-8").split("\n\n", 1)[0].splitlines()
                                if line.split(":", 1)[0] in WHEEL_IDENTITY_METADATA_FIELDS)
            member = _wheel_member_identity(name, content)
            if member is not None:
                digest.update(f"{name}\0{member}\n".encode())
    return {"path": str(path), "name": path.name, "version": metadata["Version"],
            "requires_python": metadata.get("Requires-Python"),
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest(), "content_sha256": digest.hexdigest()}


def wheel_differences_from_commit(wheel, commit, repo_root):
    """Name packaged files that differ from the release commit."""
    listing = subprocess.run(["git", "-C", str(repo_root), "ls-tree", "-r", commit, "--", WHEEL_SOURCE_ROOT],
                             capture_output=True, text=True, check=True).stdout
    committed = {path.removeprefix(WHEEL_SOURCE_ROOT): facts.split()[2]
                 for facts, _, path in (line.partition("\t") for line in listing.splitlines())}
    committed_sources = {name for name in committed if name.startswith(WHEEL_PACKAGE_PREFIX) and name.endswith(".py")}
    differences, packaged = [], set()
    with zipfile.ZipFile(wheel) as archive:
        for entry in archive.infolist():
            if entry.is_dir() or not entry.filename.startswith(WHEEL_PACKAGE_PREFIX):
                continue
            packaged.add(entry.filename)
            content = archive.read(entry)
            if entry.filename not in committed:
                differences.extend([entry.filename] if entry.filename.endswith(".py") else [])
            elif not content.startswith(SQLITE_FILE_HEADER):
                blob = hashlib.sha1(b"blob %d\0" % len(content) + content, usedforsecurity=False).hexdigest()
                differences.extend([entry.filename] if blob != committed[entry.filename] else [])
    return sorted([*differences, *(committed_sources - packaged)])


# Re-export the daemon helpers through the accessor seam (binding, not a def, so the
# names do not collide with distribution_daemon's definitions); patch.object on these
# module attributes is still honored, and this does not import distribution_daemon.
attest_distribution_daemons = _platform_accessors.resolve_attest_distribution_daemons
is_distribution_mcp_consumer = _platform_accessors.resolve_is_distribution_mcp_consumer


DISTRIBUTION_MANIFEST_WRITER_MISMATCH_CODE = "writer_version_mismatch"
DISTRIBUTION_MANIFEST_REBUILT_OUTCOME = "rebuilt"
DISTRIBUTION_MANIFEST_REBUILD_FAILED_OUTCOME = "failed"
DISTRIBUTION_CONFIG_SECTION = "distribute"
# Ten parallel complete read-only probe tests under 40 CPU burners took at most
# 49.52 seconds (2026-12-17); one probe is bounded by the whole test runtime.
DISTRIBUTION_PROBE_TIMEOUT_S = 60.0
DISTRIBUTION_INSTALL_TIMEOUT_S = fleet._CONSUMER_EDITABLE_REFRESH_TIMEOUT_S
DISTRIBUTION_CHECKOUT_DIRECTORY = "distribution-checkouts"
DISTRIBUTION_PYTHON_MODULE_SUFFIX = ".py"
DISTRIBUTION_GIT_TREE_LIST_ARGUMENTS = ("ls-tree", "-r", "--name-only", "--full-tree")
DISTRIBUTION_GIT_REPOSITORY_ROOT_ARGUMENTS = ("rev-parse", "--show-toplevel")
DISTRIBUTION_WHEELS_DIRECTORY = "distribution-wheels"
DISTRIBUTION_WHEEL_PROVENANCE_SUFFIX = ".provenance.json"
DISTRIBUTION_WHEEL_BUILD_TEMP_PREFIX = "spendguard-wheel-build-"
DISTRIBUTION_GIT_ARCHIVE_FILENAME = "green.tar"
DISTRIBUTION_EPHEMERAL_MARKER = ".spendguard-ephemeral"
DISTRIBUTION_BUILD_TIMEOUT_SETTING = "install_timeout_s"
DISTRIBUTION_MAX_WORKERS_SETTING = "max_install_workers"
DISTRIBUTION_DEFAULT_MAX_WORKERS = 4
DISTRIBUTION_WHEEL_BUILD_COMMAND = ("-m", "pip", "wheel", "--no-deps", "--no-build-isolation")
DISTRIBUTION_PIP_PROBE_COMMAND = offline_python_build.PYTHON_BUILD_PIP_PROBE_COMMAND
DISTRIBUTION_PIP_BOOTSTRAP_COMMAND = offline_python_build.PYTHON_BUILD_PIP_BOOTSTRAP_COMMAND
DISTRIBUTION_BUILD_WHEELHOUSE_DIRECTORY = offline_python_build.PYTHON_BUILD_WHEELHOUSE_DIRECTORY
DISTRIBUTION_BUILD_PROJECT_FILENAME = offline_python_build.PYTHON_BUILD_PROJECT_FILENAME
DISTRIBUTION_BUILD_DIRECTORY_NAME = "build"
DISTRIBUTION_SOURCE_DIRECTORY_NAME = "src"
DISTRIBUTION_EGG_INFO_GLOB = "*.egg-info"
DISTRIBUTION_EDITABLE_PTH_GLOB = "**/site-packages/__editable__.llm_spendguard*.pth"
DISTRIBUTION_EDITABLE_EGG_LINK_GLOBS = ("**/site-packages/llm-spendguard.egg-link",
                                        "**/site-packages/llm_spendguard.egg-link")
DISTRIBUTION_GIT_METADATA_NAME = ".git"
DISTRIBUTION_GITDIR_PREFIX = "gitdir:"
DISTRIBUTION_WORKTREES_DIRECTORY = "worktrees"
DISTRIBUTION_SNAPSHOT_VANISHED_ENTRY_MESSAGE = "distribution snapshot omitted vanished source entry: %s"
DISTRIBUTION_PROBE_UNRESOLVABLE_OWNER_MESSAGE = "distribution probe root has unresolvable owner marker: %s"
DISTRIBUTION_WHEEL_ALREADY_CONVERGED_ACTION = "wheel-already-converged"
DISTRIBUTION_PROMOTE_RUNNING_COMMAND = "spendguard deploy"
DISTRIBUTION_EDITABLE_ALREADY_CONVERGED_ACTION = "editable-already-converged"
DISTRIBUTION_SNAPSHOT_MISSING_ENTRY_SENTINEL = "missing-after-walk"
DISTRIBUTION_SNAPSHOT_NONREGULAR_ENTRY_SENTINEL = "nonregular-entry"
DISTRIBUTION_SNAPSHOT_LOGGER = logging.getLogger(__name__)
DISTRIBUTION_PROBE_BASE_LOCK = threading.Lock()
DISTRIBUTION_WHEEL_PROOF_LOCK = threading.RLock()
DISTRIBUTION_USER_SITE_LOCKS = {}
DISTRIBUTION_USER_SITE_LOCKS_GUARD = threading.Lock()
DISTRIBUTION_PROBE_HOME_HASH_LENGTH = 16
DISTRIBUTION_PROBE_OWNER_PID_KEY = "owner_pid"
DISTRIBUTION_PROBE_OWNER_CREATE_TIME_KEY = "owner_create_time"
DISTRIBUTION_PROBE_OWNER_PSUTIL_VERSION_KEY = "owner_psutil_version"
DISTRIBUTION_PIP_DRY_RUN_OPTION = "--dry-run"
DISTRIBUTION_MINIMUM_HOST_PIP_PYTHON_VERSION = "22.3"
DISTRIBUTION_MINIMUM_HOST_PIP_BREAK_SYSTEM_VERSION = "23.0.1"
DISTRIBUTION_PIP_BREAK_SYSTEM_OPTION = "--break-system-packages"
DISTRIBUTION_PIP_NO_INDEX_OPTION = "--no-index"
DISTRIBUTION_PIP_FIND_LINKS_OPTION = "--find-links"
DISTRIBUTION_PIP_IGNORE_INSTALLED_OPTION = "--ignore-installed"
DISTRIBUTION_PIP_TARGET_OPTION = "--target"
DISTRIBUTION_PIP_DOWNLOAD_WHEEL_OPTIONS = ("-I", "-B", "-m", "pip", "download", "--only-binary=:all:")
DISTRIBUTION_HOST_PIP_PREFIX = ("--python",)
DISTRIBUTION_HOST_PIP_MODULE_COMMAND = ("-m", "pip")
DISTRIBUTION_PIP_VERSION_LABEL = "pip"
DISTRIBUTION_CONSUMER_PIP_VERSION_COMMAND = ("-B", "-m", "pip", "--version")
DISTRIBUTION_PIP_NO_MATCH_MESSAGE = "No matching distribution found for "
DISTRIBUTION_PIP_PARENT_SUFFIX = " (from "
DISTRIBUTION_INTERPRETER_PROBE = '''import json,sys,site
from pathlib import Path
preloaded = 'spendguard' in sys.modules
sites = site.getsitepackages()
try:
 import spendguard
except Exception as exc:
 print(json.dumps(dict(confirmed=False, site_packages=sites, error=f'{type(exc).__name__}: {exc}')))
 sys.exit(0)
from importlib.metadata import distribution, version
from spendguard import release
enforcing = False
error = None
try:
 spendguard.require()
 enforcing = preloaded
except Exception as exc:
 error = str(exc)
identity = release.served_sha() or {}
try:
 installed = distribution('llm-spendguard')
 metadata_version = version('llm-spendguard')
 loaded_from_distribution = (Path(spendguard.__file__).resolve() ==
                             Path(installed.locate_file('spendguard/__init__.py')).resolve())
 installed_record = installed.read_text('RECORD')
except Exception as exc:
 metadata_version = None
 loaded_from_distribution = False
 installed_record = None
 error = f"metadata unavailable: {exc}" if error is None else f"{error}; metadata unavailable: {exc}"
print(json.dumps(dict(confirmed=True,version=spendguard.__version__,
 import_path=str(Path(spendguard.__file__).resolve()), site_packages=sites,
 metadata_version=metadata_version,sha=identity.get('sha'),
 loaded_from_distribution=loaded_from_distribution, installed_record=installed_record,
 dirty=identity.get('dirty',True),gate_enforcing=enforcing,error=error)))
'''


def distribution_policy():
    """Operational budgets are configurable; invalid policy cannot silently pass."""
    policy = {"probe_timeout_s": float(config._cfg_get(DISTRIBUTION_CONFIG_SECTION, "probe_timeout_s", DISTRIBUTION_PROBE_TIMEOUT_S)),
            "install_timeout_s": float(config._cfg_get(DISTRIBUTION_CONFIG_SECTION, "install_timeout_s", DISTRIBUTION_INSTALL_TIMEOUT_S))}
    if any(not math.isfinite(value) or value <= 0 for value in policy.values()):
        raise ValueError("distribution timeouts must be finite and positive")
    return policy


def distribution_version_candidates_at_commit(sha):
    """Return package modules in ``sha`` that declare the distribution version at module level."""
    tree = release._git_src(*DISTRIBUTION_GIT_TREE_LIST_ARGUMENTS, sha)
    if tree is None:
        raise ValueError("cannot enumerate deployed SHA")
    package_name = __package__ or __name__.rpartition(".")[0]
    package_parts = tuple(package_name.split("."))
    candidates = []
    for tree_path_text in tree.splitlines():
        tree_path = Path(tree_path_text)
        tree_parts = tree_path.parts
        package_starts = range(len(tree_parts) - len(package_parts) + 1)
        belongs_to_package = any(
            tree_parts[package_start:package_start + len(package_parts)] == package_parts
            for package_start in package_starts
        )
        if not belongs_to_package or tree_path.suffix != DISTRIBUTION_PYTHON_MODULE_SUFFIX:
            continue
        source = release._git_src("show", f"{sha}:{tree_path.as_posix()}")
        if source is None:
            raise ValueError(f"cannot read deployed module {tree_path.as_posix()!r}")
        candidates.extend((tree_path.as_posix(), version) for version in
                          distribution_declared_module_versions(source, tree_path.as_posix()))
    return candidates


def resolve_distribution_target(version=None):
    """Resolve green and selected release identities from their committed trees."""
    pointer = release.green_pointer()
    if not pointer:
        raise ValueError("no deployed green pointer")
    candidates = distribution_version_candidates_at_commit(pointer["sha"])
    if len(candidates) != 1 or not isinstance(candidates[0][1], str) or not candidates[0][1]:
        raise ValueError("deployed version is not uniquely established")
    green_version = candidates[0][1]
    if pointer.get("version") and pointer["version"] != green_version:
        raise ValueError("pointer version disagrees with deployed commit")
    target_sha = pointer["sha"]
    if version is not None:
        target_sha = release._git_src("rev-parse", "--verify", f"refs/tags/v{version}^{{commit}}")
        if not target_sha:
            raise ValueError(f"cannot resolve release commit for version {version}")
        release_versions = distribution_version_candidates_at_commit(target_sha)
        if len(release_versions) != 1 or release_versions[0][1] != version:
            raise ValueError(f"release commit version disagrees with requested version {version}")
    repository = release._git_src(*DISTRIBUTION_GIT_REPOSITORY_ROOT_ARGUMENTS)
    if not repository:
        raise ValueError("cannot resolve deployed repository")
    return {"sha": target_sha, "version": version if version is not None else green_version,
            "green_version": green_version, "green_sha": pointer["sha"],
            "checkout": str(repository)}


def distribution_wheel_cache_path():
    """Return the configured-home wheel cache shared by convergence runs."""
    return Path(config.HOME) / DISTRIBUTION_WHEELS_DIRECTORY


def mark_distribution_ephemeral_dir(path):
    """Create a spendguard-owned disposable directory and record that ownership."""
    directory = Path(path)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / DISTRIBUTION_EPHEMERAL_MARKER).touch(exist_ok=True)
    return directory


def cached_distribution_wheels(version, commit=None):
    """Return cached wheels whose parsed distribution and version match exactly."""
    from .manifest import MANIFEST_DISTRIBUTION_NAME
    cache = distribution_wheel_cache_path()
    if commit is not None:
        cache = cache / commit
    candidates = list(cache.glob("*.whl")) if cache.is_dir() else []
    parsed = setup.distribution_packaging_evaluate("wheels", [candidate.name for candidate in candidates])
    matches = [candidate for candidate, item in zip(candidates, parsed)
               if item is not None and item == [MANIFEST_DISTRIBUTION_NAME, version]]
    return sorted(matches)


class DistributionRunWheelTarget(dict):
    """A run's public identity and its private, lifetime-scoped wheel proofs."""

    def __init__(self, target):
        super().__init__(target)
        self.wheel_proofs = {}


def proven_distribution_target_wheels(target):
    """Select wheels with intact build provenance for the selected commit or rollback."""
    identity = (str(distribution_wheel_cache_path()), target["version"], target["sha"])
    with DISTRIBUTION_WHEEL_PROOF_LOCK:
        proof_cache = getattr(target, "wheel_proofs", {})
        if identity in proof_cache:
            return list(proof_cache[identity])
        proven = {}
        for wheel in cached_distribution_wheels(target["version"], target["sha"]):
            provenance_path = wheel.with_name(wheel.name + DISTRIBUTION_WHEEL_PROVENANCE_SUFFIX)
            try:
                provenance = json.loads(provenance_path.read_text())
                content = wheel.read_bytes()
                if (provenance["sha"] == target["sha"]
                        and provenance["wheel_sha256"] == hashlib.sha256(content).hexdigest()):
                    proven[wheel] = (content, provenance["wheel_sha256"])
            except (OSError, ValueError, KeyError, TypeError):
                continue
        proof_cache[identity] = proven
        return list(proven)



def distribution_selected_wheel_memory(target, wheel):
    """Return the current run's authenticated wheel bytes and digest, if present."""
    identity = (str(distribution_wheel_cache_path()), target["version"], target.get("sha"))
    proof = getattr(target, "wheel_proofs", {}).get(identity, {}).get(wheel)
    return {"wheel_content": proof[0], "wheel_digest": proof[1]} if proof else {}


def stage_distribution_dependency_wheels(cache):
    """Make shared dependency wheels available without exposing other release wheels."""
    from .manifest import MANIFEST_DISTRIBUTION_NAME
    candidates = list(distribution_wheel_cache_path().glob("*.whl"))
    parsed = setup.distribution_packaging_evaluate("wheels", [candidate.name for candidate in candidates])
    for candidate, identity in zip(candidates, parsed):
        if identity is not None and identity[0] != MANIFEST_DISTRIBUTION_NAME:
            shutil.copy2(candidate, cache / candidate.name)


def ignore_distribution_checkout_build_artifacts(directory, names):
    """Exclude generated build state from a disposable checkout copy."""
    root = Path(directory)
    return {name for name in names if name in (DISTRIBUTION_BUILD_DIRECTORY_NAME,
            DISTRIBUTION_GIT_METADATA_NAME) or name.endswith(DISTRIBUTION_EGG_INFO_GLOB[1:])}


def ensure_distribution_build_pip(settings):
    """Seed this builder offline; backend provisioning remains a separate step."""
    offline_python_build.ensure_python_build_pip(timeout=settings[DISTRIBUTION_BUILD_TIMEOUT_SETTING])


def ensure_distribution_build_backend(checkout, settings):
    """Provision the checkout's declared backend from shipped wheels, never PyPI.

    ensurepip only guarantees pip (not setuptools on Python 3.12+). Install the
    build requirements even when pip was already present: a uv venv can have pip
    without a backend. Pip checks requirement versions and fails closed if our
    wheelhouse cannot satisfy a newer checkout's build contract.
    """
    offline_python_build.ensure_python_build_backend(checkout, timeout=settings[DISTRIBUTION_BUILD_TIMEOUT_SETTING])


def ensure_distribution_wheel(target, checkout, settings):
    """Reuse or build the green wheel, then verify its embedded filename version."""
    cache = mark_distribution_ephemeral_dir(distribution_wheel_cache_path() / target["sha"])
    stage_distribution_dependency_wheels(cache)
    existing = proven_distribution_target_wheels(target)
    if len(existing) == 1:
        return existing[0]
    for stale_wheel in cached_distribution_wheels(target["version"], target["sha"]):
        stale_wheel.with_name(stale_wheel.name + DISTRIBUTION_WHEEL_PROVENANCE_SUFFIX).unlink(missing_ok=True)
        stale_wheel.unlink()
    ensure_distribution_build_pip(settings)
    with tempfile.TemporaryDirectory(prefix=DISTRIBUTION_WHEEL_BUILD_TEMP_PREFIX) as temporary_build:
        isolated_checkout = Path(temporary_build) / Path(checkout).name
        isolated_checkout.mkdir()
        archive = Path(temporary_build) / DISTRIBUTION_GIT_ARCHIVE_FILENAME
        subprocess.run(["git", "-C", str(checkout), "archive", "--format=tar",
                        "--output", str(archive), target["sha"]], check=True,
                       timeout=settings[DISTRIBUTION_BUILD_TIMEOUT_SETTING], capture_output=True)
        shutil.unpack_archive(str(archive), str(isolated_checkout))
        ensure_distribution_build_backend(isolated_checkout, settings)
        command = [sys.executable, *DISTRIBUTION_WHEEL_BUILD_COMMAND, "--wheel-dir", str(cache), str(isolated_checkout)]
        completed = subprocess.run(command, capture_output=True, text=True,
                                   timeout=settings[DISTRIBUTION_BUILD_TIMEOUT_SETTING], check=False)
    if completed.returncode:
        raise RuntimeError((completed.stderr or completed.stdout or "wheel build failed").strip())
    built = cached_distribution_wheels(target["version"], target["sha"])
    if not built:
        raise ValueError(f"built wheel version does not match target: {target['version']}")
    if len(built) != 1:
        raise ValueError(f"built wheel is ambiguous for target: {target['version']}")
    wheel = built[0]
    provenance_path = wheel.with_name(wheel.name + DISTRIBUTION_WHEEL_PROVENANCE_SUFFIX)
    content = wheel.read_bytes()
    digest = hashlib.sha256(content).hexdigest()
    provenance_path.write_text(json.dumps({"sha": target["sha"], "wheel_sha256": digest}))
    identity = (str(distribution_wheel_cache_path()), target["version"], target["sha"])
    with DISTRIBUTION_WHEEL_PROOF_LOCK:
        if isinstance(target, DistributionRunWheelTarget):
            target.wheel_proofs[identity] = {wheel: (content, digest)}
    return wheel


distribution_clean_environment = distribution_user_site.distribution_clean_environment


def distribution_config_value(key):
    """Read a distribution knob using its declarative schema default as the sole default."""
    from ..config_schema import SETTINGS
    entries = [entry for entry in SETTINGS if entry["section"] == DISTRIBUTION_CONFIG_SECTION
               and entry["key"] == key]
    if len(entries) != 1:
        raise KeyError(f"distribution setting is not uniquely registered: {key}")
    return config._cfg_get(DISTRIBUTION_CONFIG_SECTION, key, entries[0]["default"])


def distribution_probe_cache_paths():
    resolved_home = str(Path(config.HOME).expanduser().resolve(strict=False))
    home_namespace = hashlib.sha256(resolved_home.encode()).hexdigest()[:DISTRIBUTION_PROBE_HOME_HASH_LENGTH]
    cache = Path(str(distribution_config_value("probe_cache_root"))).expanduser() / home_namespace
    return (cache, cache / str(distribution_config_value("probe_cache_base_name")),
            cache / str(distribution_config_value("probe_cache_record_name")))


def distribution_configured_ledger_paths():
    """Resolve effective ledger identities and exact SQLite sidecar identities."""
    resolved_paths = set()
    for configured_path in (config.db_path(), config.lane_queue_db_path()):
        ledger_path = Path(configured_path).expanduser().resolve()
        resolved_paths.update({ledger_path, *(Path(str(ledger_path) + suffix)
                                              for suffix in ("-wal", "-shm", "-journal"))})
    return resolved_paths


def distribution_snapshot_excluded(directory, name):
    """Copy only bounded probe policy files, never arbitrary home state or backups."""
    source_home = Path(config.HOME).resolve(strict=False)
    parent = Path(directory).resolve(strict=False)
    if parent != source_home:
        return True
    entry = (parent / name).resolve(strict=False)
    if entry in distribution_configured_ledger_paths():
        return True
    if entry.is_dir() and (entry / DISTRIBUTION_EPHEMERAL_MARKER).exists():
        return True
    configured_probe_cache = (source_home / str(
        distribution_config_value("probe_cache_dirname"))).resolve(strict=False)
    if entry == configured_probe_cache and entry.is_dir():
        return True
    return name not in (config.CONFIG_JSON.name, config.FLAG.name, release.POINTER_NAME) or not entry.is_file()


def distribution_snapshot_fingerprint(source):
    """Hash the complete post-exclusion file-state manifest without reading file contents."""
    manifest_rows = []
    if not source.exists():
        return hashlib.sha256(b"").hexdigest()
    for directory, names, files in os.walk(source):
        names[:] = sorted(name for name in names
                          if not distribution_snapshot_excluded(directory, name))
        for name in sorted(files):
            path = Path(directory) / name
            if distribution_snapshot_excluded(directory, name):
                continue
            try:
                mode = path.stat().st_mode
                if not stat.S_ISREG(mode):
                    manifest_rows.append((path.relative_to(source).as_posix(),
                                          DISTRIBUTION_SNAPSHOT_NONREGULAR_ENTRY_SENTINEL,
                                          stat.S_IFMT(mode)))
                    continue
                details = path.stat()
            except OSError:
                manifest_rows.append((path.relative_to(source).as_posix(),
                                      DISTRIBUTION_SNAPSHOT_MISSING_ENTRY_SENTINEL,
                                      DISTRIBUTION_SNAPSHOT_MISSING_ENTRY_SENTINEL))
                continue
            manifest_rows.append((path.relative_to(source).as_posix(), details.st_size,
                                  details.st_mtime_ns))
    manifest_rows.sort(key=lambda row: row[0])
    encoded = json.dumps(manifest_rows, separators=(",", ":"), ensure_ascii=False).encode()
    return hashlib.sha256(encoded).hexdigest()


def adopt_legacy_distribution_probe_cache(cache):
    """Adopt a legacy cache under distribution_user_site's ownership threat model."""
    root = Path(str(distribution_config_value("probe_cache_root"))).expanduser().resolve()
    try:
        cache_info = cache.lstat()
        home = Path(config.HOME).resolve()
        resolved = cache.resolve()
        owner_root = home if resolved.is_relative_to(home) else root
        root_info = owner_root.stat()
        owned = all(info.st_uid == os.getuid() and not info.st_mode & 0o022
                    for info in (cache_info, root_info))
        if cache.is_symlink() or not owned or not resolved.is_relative_to(owner_root):
            return False
        (cache / DISTRIBUTION_EPHEMERAL_MARKER).open("x").close()
        return True
    except OSError:
        return False


def rebuild_or_reuse_distribution_probe_base():
    """Reuse an unchanged cached policy snapshot or atomically rebuild it once."""
    source = Path(config.HOME)
    cache, base, record = distribution_probe_cache_paths()
    cache.parent.mkdir(parents=True, exist_ok=True)
    try:
        cache.mkdir()
    except FileExistsError:
        if cache.is_symlink() or (not (cache / DISTRIBUTION_EPHEMERAL_MARKER).is_file()
                                  and not adopt_legacy_distribution_probe_cache(cache)):
            DISTRIBUTION_SNAPSHOT_LOGGER.warning("unowned distribution probe cache: %s", cache)
            return None
    else:
        (cache / DISTRIBUTION_EPHEMERAL_MARKER).open("x").close()
    sweep_stale_distribution_probe_base_builds(cache, base)
    fingerprint = distribution_snapshot_fingerprint(source)
    try:
        previous = json.loads(record.read_text())
    except (OSError, ValueError, TypeError):
        previous = {}
    if base.is_symlink() or (base.exists() and not (base / DISTRIBUTION_EPHEMERAL_MARKER).is_file()):
        raise OSError(f"unowned distribution probe base: {base}")
    if base.is_dir() and previous.get("fingerprint") == fingerprint:
        write_distribution_probe_owner_marker(
            base / str(distribution_config_value("probe_temp_marker_name")))
        return base
    if base.exists() or base.is_symlink():
        raise OSError(f"stale distribution probe base requires review: {base}")
    try:
        base.mkdir()
    except FileExistsError as exc:
        raise OSError(f"distribution probe base appeared during creation: {base}") from exc
    (base / DISTRIBUTION_EPHEMERAL_MARKER).open("x").close()
    write_distribution_probe_owner_marker(
        base / str(distribution_config_value("probe_temp_marker_name")))
    if source.exists():
        shutil.copytree(source, base, ignore=distribution_snapshot_ignored_entries,
                        copy_function=copy_distribution_snapshot_entry, dirs_exist_ok=True)
    if config.update_json(record, lambda _previous: {"fingerprint": fingerprint}) is None:
        raise OSError("could not persist distribution probe snapshot fingerprint")
    return base


def ensure_distribution_probe_base():
    """Serialize cached-base validation because deploy probes can run in worker threads."""
    with DISTRIBUTION_PROBE_BASE_LOCK:
        return rebuild_or_reuse_distribution_probe_base()


def sweep_stale_distribution_probe_roots():
    """Remove marked probe roots only when their recorded owner is provably gone."""
    temporary_root = Path(tempfile.gettempdir())
    prefix = str(distribution_config_value("probe_temp_prefix"))
    marker = str(distribution_config_value("probe_temp_marker_name"))
    sweep_distribution_probe_owner_candidates(temporary_root.glob(f"{prefix}*"), marker)


def sweep_stale_distribution_probe_base_builds(cache, base):
    """Reclaim interrupted builds and sibling cached bases with proven-dead owners."""
    marker = str(distribution_config_value("probe_temp_marker_name"))
    sweep_distribution_probe_owner_candidates(cache.glob(f"{base.name}.building-*"), marker)
    for candidate in cache.parent.iterdir():
        if candidate == cache or candidate.is_symlink() or not candidate.is_dir():
            continue
        if not (candidate / DISTRIBUTION_EPHEMERAL_MARKER).is_file():
            continue
        sweep_distribution_probe_owner_candidates(
            (candidate,), Path(base.name) / marker)


def sweep_distribution_probe_owner_candidates(candidates, marker):
    """Apply the recycle-safe owner proof uniformly to marked probe directories."""
    for candidate in candidates:
        marker_path = candidate / marker
        if not candidate.is_dir():
            continue
        if not marker_path.is_file():
            DISTRIBUTION_SNAPSHOT_LOGGER.warning("unowned distribution probe directory: %s", candidate)
            continue
        try:
            owner = json.loads(marker_path.read_text())
            owner_pid = int(owner[DISTRIBUTION_PROBE_OWNER_PID_KEY])
            owner_create_time = owner[DISTRIBUTION_PROBE_OWNER_CREATE_TIME_KEY]
        except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError):
            DISTRIBUTION_SNAPSHOT_LOGGER.warning(
                DISTRIBUTION_PROBE_UNRESOLVABLE_OWNER_MESSAGE, candidate)
            continue
        if owner_pid == os.getpid():
            continue
        identity = fleet._classify_fleet_pid_identity(
            owner_pid, owner_create_time, owner.get(DISTRIBUTION_PROBE_OWNER_PSUTIL_VERSION_KEY))
        if identity == fleet._FLEET_PID_GONE:
            shutil.rmtree(candidate, ignore_errors=True)


def write_distribution_probe_owner_marker(marker_path):
    """Record a recycle-safe process identity before exposing a sweepable probe root."""
    owner_pid = os.getpid()
    owner_create_time = repr(fleet.psutil.Process(owner_pid).create_time())
    marker = {DISTRIBUTION_PROBE_OWNER_PID_KEY: owner_pid,
              DISTRIBUTION_PROBE_OWNER_CREATE_TIME_KEY: owner_create_time,
              DISTRIBUTION_PROBE_OWNER_PSUTIL_VERSION_KEY: fleet.psutil.__version__}
    if config.update_json(marker_path, lambda _previous: marker) is None:
        raise OSError("could not persist distribution probe owner marker")


def clone_distribution_probe_base(base, destination, timeout_seconds):
    """Create a writable clone without hardlinks; fall back to a full independent copy."""
    try:
        clone = subprocess.run(["cp", "-c", "-R", str(base), str(destination)],
                               capture_output=True, check=False, timeout=timeout_seconds)
        cloned = clone.returncode == 0 and destination.is_dir()
    except (OSError, subprocess.SubprocessError):
        cloned = False
    if not cloned:
        if destination.exists():
            shutil.rmtree(destination)
        shutil.copytree(base, destination, copy_function=copy_distribution_snapshot_entry)


@contextlib.contextmanager
def distribution_probe_environment(timeout_seconds=None):
    """Observe the real policy through a disposable, bounded policy snapshot.

    Startup hooks and doctor may register an interpreter or initialize a ledger.
    Keeping policy and gate-disable markers preserves their proof while
    confining those incidental writes to temporary storage for every probe.
    """
    prefix = str(distribution_config_value("probe_temp_prefix"))
    marker = str(distribution_config_value("probe_temp_marker_name"))
    with tempfile.TemporaryDirectory(prefix=prefix) as probe_state_directory:
        root = Path(probe_state_directory)
        write_distribution_probe_owner_marker(root / marker)
        snapshot = root / Path(config.HOME).name
        snapshot.mkdir()
        source = Path(config.HOME)
        if source.exists():
            copy_distribution_probe_policy(source, snapshot)
        distribution_snapshot_configured_ledgers(snapshot)
        environment = distribution_clean_environment()
        environment["SPENDGUARD_HOME"] = str(snapshot)
        environment["PYTHONDONTWRITEBYTECODE"] = "1"
        yield environment


def copy_distribution_probe_policy(source, destination):
    """Copy the only root entries admitted by the existing snapshot policy."""
    for name in {config.CONFIG_JSON.name, config.FLAG.name, release.POINTER_NAME}:
        entry = source / name
        if not os.path.lexists(entry) or distribution_snapshot_excluded(source, name):
            continue
        copy_distribution_snapshot_entry(entry, destination / name)
    shutil.copystat(source, destination)


def copy_distribution_snapshot_entry(source, destination):
    """Copy stable probe state while tolerating an entry proven to have vanished."""
    try:
        return shutil.copy2(source, destination)
    except FileNotFoundError:
        if Path(source).exists():
            raise
        DISTRIBUTION_SNAPSHOT_LOGGER.warning(DISTRIBUTION_SNAPSHOT_VANISHED_ENTRY_MESSAGE, source)
        return str(destination)


def distribution_snapshot_runtime_endpoints(directory, names):
    """Runtime sockets/FIFOs/devices carry no stored policy and cannot be copied."""
    return [name for name in names
            if not (stat.S_ISREG((Path(directory) / name).stat().st_mode)
                    or stat.S_ISDIR((Path(directory) / name).stat().st_mode))]


def distribution_snapshot_ignored_entries(directory, names):
    """Compose runtime endpoint removal with configured recovery/output exclusions."""
    ignored = {name for name in names if distribution_snapshot_excluded(directory, name)}
    ignored.update(distribution_snapshot_runtime_endpoints(
        directory, [name for name in names if name not in ignored]))
    return sorted(ignored)


def distribution_manifest_age_seconds(persisted_manifest, now=None):
    verified = datetime.fromisoformat(persisted_manifest["last_verified_at"])
    current = now or datetime.now(timezone.utc)
    if verified.tzinfo is None:
        verified = verified.replace(tzinfo=timezone.utc)
    return max(0.0, (current - verified).total_seconds())


def distribution_manifest_cache_status(persisted_manifest, roots, audit_settings, now=None):
    """Validate writer identity, TTL, and scan-root state before serving enumeration."""
    from . import manifest
    writer = persisted_manifest.get("writer_version")
    status = {"writer_version": writer, "timestamp": persisted_manifest.get("last_verified_at"),
              "authoritative": False, "reason": None, "reason_code": None}
    if writer != SPENDGUARD_WRITER_VERSION:
        status["reason_code"] = DISTRIBUTION_MANIFEST_WRITER_MISMATCH_CODE
        status["reason"] = "writer version mismatch; stale, re-enumerate with spendguard manifest build"
        return status
    try:
        ttl = float(distribution_config_value("enumeration_cache_ttl_s"))
        if distribution_manifest_age_seconds(persisted_manifest, now=now) > ttl:
            status["reason"] = "enumeration cache TTL expired; stale, re-enumerate"
            return status
    except (KeyError, TypeError, ValueError):
        status["reason"] = "manifest timestamp invalid; stale, re-enumerate"
        return status
    configured_roots = audit_settings.get("workspace_roots", ()) if roots is None else roots
    current_mtimes = manifest.manifest_scan_root_mtimes(configured_roots)
    if persisted_manifest.get("enumeration_root_mtimes") != current_mtimes:
        status["reason"] = "enumeration roots changed; stale, re-enumerate"
        return status
    if persisted_manifest.get("gaps") or any(
            surface.get("surface_kind") == "venv" and not Path(surface["canonical_path"]).is_file()
            for surface in persisted_manifest.get("surfaces", ())):
        status["reason"] = "inventory incomplete or interpreter missing; stale, re-enumerate"
        return status
    status["authoritative"] = True
    return status


def distribution_manifest_install_cache_valid(surface, now=None):
    """Validate the independent short-lived install audit key."""
    from . import manifest
    try:
        ttl = float(distribution_config_value("audit_cache_ttl_s"))
        if distribution_manifest_age_seconds(surface, now=now) > ttl:
            return False
    except (KeyError, TypeError, ValueError):
        return False
    return surface.get("audit_cache_key") == manifest.interpreter_audit_cache_key(surface["canonical_path"])


def distribution_snapshot_configured_ledgers(snapshot):
    """Clone explicit SQLite targets and their complete WAL before observing them."""
    policy_path = snapshot / config.CONFIG_JSON.name
    if not policy_path.exists():
        return
    policy = json.loads(policy_path.read_text())
    budget_policy = policy.get("budget", {})
    configured_ledger_paths = distribution_configured_ledger_paths()
    for setting in ("db_path", "lane_queue_db_path"):
        configured_path = budget_policy.get(setting)
        if not configured_path:
            continue
        ledger_source = Path(configured_path).expanduser().resolve()
        if ledger_source not in configured_ledger_paths:
            raise ValueError(f"configured ledger identity was not resolved: {setting}")
        ledger_destination = snapshot / setting / ledger_source.name
        ledger_destination.parent.mkdir()
        sources = [ledger_source, Path(str(ledger_source) + "-wal")]
        evidence = {path: fleet.sqlite_snapshot_source_evidence(path) for path in sources}
        for path, content in evidence.items():
            if content is not None:
                (ledger_destination.parent / path.name).write_bytes(content[1])
        if any(fleet.sqlite_snapshot_source_evidence(path) != content
               for path, content in evidence.items()):
            raise OSError(f"configured ledger changed during distribution snapshot: {ledger_source}")
        budget_policy[setting] = str(ledger_destination)
    if config.update_json(policy_path, lambda previous: policy) is None:
        raise OSError("could not isolate configured distribution ledgers")


def prepare_distribution_checkout(target, settings):
    """Use a clean matching tree or a detached worktree at the exact blessed commit."""
    checkout = Path(target["checkout"])
    timeout = settings["probe_timeout_s"]
    def distribution_git_query(path, *arguments):
        result = subprocess.run(["git", "-C", str(path), *arguments], capture_output=True, text=True,
                                timeout=timeout, check=True)
        return result.stdout.strip()
    if (distribution_git_query(checkout, "rev-parse", "HEAD") == target["sha"]
            and not distribution_git_query(checkout, "status", "--porcelain", "--untracked-files=no")):
        return str(checkout)
    configured = config._cfg_get(DISTRIBUTION_CONFIG_SECTION, "checkout_root")
    destination = (Path(configured).expanduser() if configured else Path(config.HOME) / DISTRIBUTION_CHECKOUT_DIRECTORY) / target["sha"]
    if not configured:
        mark_distribution_ephemeral_dir(destination.parent)
    if not destination.exists():
        if configured:
            destination.parent.mkdir(parents=True, exist_ok=True)
        distribution_git_query(checkout, "worktree", "add", "--detach", str(destination), target["sha"])
    if (distribution_git_query(destination, "rev-parse", "HEAD") != target["sha"]
            or distribution_git_query(destination, "status", "--porcelain", "--untracked-files=no")):
        raise ValueError(f"deployed checkout is not clean at target SHA: {destination}")
    return str(destination)


def probe_distribution_interpreter(python, settings):
    try:
        timeout_seconds = settings.get("probe_timeout_s", DISTRIBUTION_PROBE_TIMEOUT_S)
        with distribution_probe_environment(timeout_seconds) as probe_environment:
            completed = subprocess.run([str(python), "-c", DISTRIBUTION_INTERPRETER_PROBE],
                                       env=probe_environment, capture_output=True, text=True,
                                       timeout=timeout_seconds, check=False)
        if completed.returncode:
            return {"confirmed": False, "error": completed.stderr or completed.stdout}
        result = json.loads(completed.stdout)
        if not isinstance(result, dict):
            raise ValueError("interpreter proof is not an object")
        return result
    except subprocess.TimeoutExpired:
        return {"confirmed": False, "error": "probe timed out", "timeout_s": timeout_seconds, "timed_out": True}
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        return {"confirmed": False, "error": str(exc)}


def distribution_interpreter_on_target(probe, target):
    return bool(probe.get("confirmed") and probe.get("version") == target["version"]
                and probe.get("metadata_version") == target["version"]
                and probe.get("sha") == target["sha"] and probe.get("dirty") is False)


def distribution_wheel_interpreter_on_target(probe, target, *, install=None):
    if install is not None:
        from . import manifest
        if install.get("install_kind") == manifest.MANIFEST_EDITABLE_KIND:
            return False
    return bool(probe.get("confirmed") and probe.get("version") == target["version"]
                and probe.get("metadata_version") == target["version"])


def compare_distribution_wheel_record(probe, target):
    """Compare the wheel's RECORD entries with those retained by the installer.

    Installers add entries to RECORD, so hashing its raw bytes is not portable.
    The wheel's own rows must all match; installer-added rows are immaterial.
    """
    if not isinstance(target, DistributionRunWheelTarget):
        target = DistributionRunWheelTarget(target)
    record = probe.get("installed_record")
    wheels = proven_distribution_target_wheels(target)
    if not record or len(wheels) != 1:
        return False, "UNREVIEWED: installed RECORD or unique target wheel unavailable"
    try:
        identity = (str(distribution_wheel_cache_path()), target["version"], target["sha"])
        content = target.wheel_proofs[identity][wheels[0]][0]
        with zipfile.ZipFile(io.BytesIO(content)) as wheel:
            records = [name for name in wheel.namelist() if name.endswith('.dist-info/RECORD')]
            if len(records) != 1:
                raise ValueError("wheel does not contain exactly one RECORD")
            wheel_rows = list(csv.reader(io.StringIO(wheel.read(records[0]).decode('utf-8'))))
        installed_rows = list(csv.reader(io.StringIO(record)))
        if any(len(row) != 3 for row in wheel_rows + installed_rows):
            raise ValueError("malformed RECORD row")
        installed = {row[0]: tuple(row[1:]) for row in installed_rows}
        if len(installed) != len(installed_rows) or len({row[0] for row in wheel_rows}) != len(wheel_rows):
            raise ValueError("duplicate RECORD path")
        wheel_entries = {row[0]: tuple(row[1:]) for row in wheel_rows}
        actual = {path: installed.get(path) for path in wheel_entries}
        expected_digest = hashlib.sha256(json.dumps(wheel_entries, sort_keys=True).encode()).digest()
        actual_digest = hashlib.sha256(json.dumps(actual, sort_keys=True).encode()).digest()
        return (True, None) if actual_digest == expected_digest else (False, "installed RECORD differs from target wheel")
    except (OSError, ValueError, UnicodeError, zipfile.BadZipFile, KeyError, csv.Error) as exc:
        return False, f"UNREVIEWED: wheel RECORD comparison failed: {exc}"


def distribution_framework_on_target(probe, target):
    """Accept a git identity or the exact selected wheel's installed RECORD."""
    if probe.get("timed_out"):
        return False, probe["error"]
    if distribution_interpreter_on_target(probe, target):
        return True, None
    if not distribution_wheel_interpreter_on_target(probe, target):
        return False, "identity_not_green: imported or metadata version differs"
    if probe.get("loaded_from_distribution") is not True:
        return False, "identity_not_green: loaded source differs from installed distribution"
    matches, reason = compare_distribution_wheel_record(probe, target)
    return matches, None if matches else f"identity_not_green: {reason}"


def distribution_foreign_source_reason(python, probe, target, venv):
    """Identify imports and generated hook fallbacks outside trusted interpreter roots."""
    if not probe.get("confirmed") or not probe.get("import_path"):
        return "import_source_unproven: " + str(probe.get("error") or "interpreter did not report its source")
    venv_root = Path(venv).resolve()
    checkout, checkout_error = distribution_enclosing_working_tree(venv_root)
    if checkout_error:
        return checkout_error
    canonical_checkout = Path(target.get("checkout", Path(__file__).resolve().parents[3])).resolve()
    sites = [Path(path).resolve() for path in probe.get("site_packages", ())
             if Path(path).resolve().is_relative_to(venv_root)]
    imported = Path(probe["import_path"]).resolve()
    allowed = (canonical_checkout, *sites, *((checkout,) if checkout else ()))
    foreign = not any(imported.is_relative_to(root) for root in allowed)
    hook_sources = []
    for site in sites:
        for name in (setup._PTH_NAME, setup._SITECUSTOMIZE_HOOK_NAME):
            hook = site / name
            if not hook.exists():
                continue
            try:
                source = hook.read_text()
                if not any(marker in source for marker in (setup._SENTINEL, setup._PTH_SENTINEL)):
                    continue
                tree = ast.parse(source)
                for node in ast.walk(tree):
                    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                            and node.func.id == "exec" and node.args):
                        tree = ast.parse(ast.literal_eval(node.args[0]))
                        break
                for node in ast.walk(tree):
                    if (isinstance(node, ast.Assign) and any(isinstance(item, ast.Name) and item.id == "_src"
                            for item in node.targets) and isinstance(node.value, ast.Constant)
                            and isinstance(node.value.value, str)):
                        hook_sources.append(Path(node.value.value).resolve())
                    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                            and node.func.attr == "insert" and len(node.args) > 1
                            and isinstance(node.args[0], ast.Constant) and node.args[0].value == 0
                            and isinstance(node.args[1], ast.Constant) and isinstance(node.args[1].value, str)):
                        hook_sources.append(Path(node.args[1].value).resolve())
            except (OSError, SyntaxError, ValueError, TypeError) as exc:
                return f"hook_source_unproven: {hook}: {exc}"
    foreign_hooks = [source for source in hook_sources
                     if not any(source.is_relative_to(root) for root in allowed)]
    if foreign or foreign_hooks:
        detail = f"foreign_source: {imported}" if foreign else ""
        if foreign_hooks:
            detail += ("; " if detail else "") + "foreign_hook_source: " + ", ".join(map(str, foreign_hooks))
        return detail + ("; operator review: unlink the venv-local spendguard symlink if present; "
                         "remove its venv-local editable .pth and dist-info and foreign gate hook if present; "
                         "install the released wheel in this venv, then reinstall its gate hook; "
                         "do not delete or modify the foreign source tree")
    return None


def distribution_install_attestation(install, probe, target, *, dev_venv=False):
    """Return install-kind-aware target status and a stable machine reason."""
    if probe.get("timed_out"):
        return False, probe["error"]
    from . import manifest
    kind = install.get("install_kind")
    if dev_venv:
        on_target = kind == manifest.MANIFEST_EDITABLE_KIND and distribution_interpreter_on_target(probe, target)
        return on_target, None if on_target else "dev_editable_not_green"
    if kind == manifest.MANIFEST_WHEEL_KIND and probe.get("loaded_from_distribution") is False:
        return False, "hook_loads_other_source"
    if install.get("prefer_installed"):
        on_target = distribution_wheel_interpreter_on_target(probe, target)
        if on_target:
            on_target, reason = compare_distribution_wheel_record(probe, target)
            return on_target, reason
        return False, "identity_not_green"
    if kind == manifest.MANIFEST_EDITABLE_KIND:
        return False, "still_editable"
    if kind != manifest.MANIFEST_WHEEL_KIND:
        return False, "wheel_missing"
    if install.get("wheel_version") != target["version"]:
        return False, "wrong_version"
    if not distribution_wheel_interpreter_on_target(probe, target):
        return False, "identity_not_green"
    return compare_distribution_wheel_record(probe, target)


def distribution_common_git_directory(working_tree):
    """Resolve a working tree's shared git directory from directory or gitfile metadata."""
    git_metadata = working_tree / DISTRIBUTION_GIT_METADATA_NAME
    try:
        if git_metadata.is_dir():
            return git_metadata.resolve(), None
        if not git_metadata.is_file():
            return None, "git_metadata_unknown"
        marker = git_metadata.read_text().strip()
        if not marker.startswith(DISTRIBUTION_GITDIR_PREFIX):
            return None, "git_metadata_unknown"
        git_directory = Path(marker[len(DISTRIBUTION_GITDIR_PREFIX):].strip())
        if not git_directory.is_absolute():
            git_directory = working_tree / git_directory
        git_directory = git_directory.resolve()
        common_git_directory = (
            git_directory.parents[1]
            if git_directory.parent.name == DISTRIBUTION_WORKTREES_DIRECTORY
            else git_directory
        )
        return common_git_directory, None
    except (OSError, IndexError):
        return None, "git_metadata_unknown"


def distribution_enclosing_working_tree(venv_path):
    """Find the nearest resolved ancestor carrying git working-tree metadata."""
    try:
        resolved_venv_path = Path(venv_path).resolve()
        for candidate in (resolved_venv_path, *resolved_venv_path.parents):
            git_metadata = candidate / DISTRIBUTION_GIT_METADATA_NAME
            if git_metadata.is_dir() or git_metadata.is_file():
                return candidate, None
        return None, None
    except OSError:
        return None, "venv_working_tree_unknown"


def distribution_linked_worktree_refusal(python, target):
    """Exclude only interpreters in worktrees of the distribution checkout."""
    working_tree, error = distribution_enclosing_working_tree(Path(python).parent.parent)
    if error or working_tree is None:
        return "linked_worktree", error or "venv_working_tree_unknown"
    working_git, error = distribution_common_git_directory(working_tree)
    target_git, target_error = distribution_common_git_directory(Path(target["checkout"]))
    if error or target_error:
        return "linked_worktree", error or target_error
    return ("development_checkout", None) if working_git == target_git else (None, None)


def distribution_configured_dev_venv(canonical_checkout):
    """The one development venv distribute arms: `distribute.dev_venv` under the canonical checkout unless absolute."""
    configured_venv = Path(str(distribution_config_value("dev_venv"))).expanduser()
    return (Path(canonical_checkout) / configured_venv).resolve()


def distribution_dev_venv_status(install, target, venv_path):
    """Classify an editable by its source checkout and shared git metadata."""
    from . import manifest
    if setup.distribution_venv_is_hook_free(venv_path):
        return "hook_free_declared", None
    if install.get("install_kind") != manifest.MANIFEST_EDITABLE_KIND:
        return False, None
    canonical_checkout = Path(target.get("checkout", Path(__file__).resolve().parents[3])).resolve()
    origin = install.get("editable_origin")
    if not origin:
        return None, "editable_source_unknown"
    if install.get("editable_provenance_error"):
        return None, install["editable_provenance_error"]
    enclosing_working_tree, working_tree_error = distribution_enclosing_working_tree(origin)
    if working_tree_error:
        return None, working_tree_error
    if enclosing_working_tree is None:
        return False, None
    venv_tree, venv_error = distribution_enclosing_working_tree(venv_path)
    if venv_error:
        return None, venv_error
    if venv_tree == enclosing_working_tree:
        if venv_tree != canonical_checkout:
            return "development_checkout", None
        return (Path(venv_path).resolve() == distribution_configured_dev_venv(canonical_checkout)), None
    if enclosing_working_tree == canonical_checkout:
        if venv_error or venv_tree is None:
            return False, venv_error
        source_git, source_error = distribution_common_git_directory(canonical_checkout)
        venv_git, venv_git_error = distribution_common_git_directory(venv_tree)
        if source_error or venv_git_error:
            return None, "canonical_source_unknown" if source_error else "venv_working_tree_unknown"
        return ("development_checkout" if source_git == venv_git else False), None
    canonical_common_git, canonical_git_error = distribution_common_git_directory(canonical_checkout)
    if canonical_git_error:
        return None, "canonical_source_unknown"
    venv_common_git, venv_git_error = distribution_common_git_directory(enclosing_working_tree)
    if venv_git_error:
        return None, "venv_working_tree_unknown"
    if venv_common_git == canonical_common_git:
        return "development_checkout", None
    return False, None


def inspect_distribution_install(python, policy):
    """Inspect installation metadata without allowing startup hooks to mutate live state."""
    from . import manifest
    timeout = policy.get("probe_timeout_s", DISTRIBUTION_PROBE_TIMEOUT_S)
    with distribution_probe_environment(timeout) as environment:
        install = manifest.inspect_interpreter_install_kind(
            python, timeout_seconds=timeout, environment=environment)
    if install.get("install_kind") == manifest.MANIFEST_EDITABLE_KIND:
        venv = Path(python).parent.parent
        markers = tuple(venv.glob(DISTRIBUTION_EDITABLE_PTH_GLOB))
        egg_links = tuple(path for pattern in DISTRIBUTION_EDITABLE_EGG_LINK_GLOBS for path in venv.glob(pattern))
        if not markers and not egg_links:
            install["editable_provenance_error"] = "editable_pth_missing_or_unsupported"
        else:
            try:
                origins = {str(Path(line.strip()).resolve()) for marker in markers
                           for line in marker.read_text().splitlines()
                           if line.strip() and not line.startswith(("#", "import "))}
                for marker in egg_links:
                    lines = marker.read_text().splitlines()
                    if not lines or not lines[0].strip():
                        raise ValueError("empty egg-link")
                    origins.add(str((marker.parent / lines[0].strip()).resolve()))
                if not install.get("editable_origin") and len(origins) == 1:
                    source = Path(next(iter(origins)))
                    install["editable_origin"] = str(source.parent if source.name == DISTRIBUTION_SOURCE_DIRECTORY_NAME else source)
                expected = Path(install.get("editable_origin") or "").resolve()
                if origins != {str(expected / DISTRIBUTION_SOURCE_DIRECTORY_NAME)} and origins != {str(expected)}:
                    install["editable_provenance_error"] = "editable_pth_direct_url_disagree"
            except (OSError, ValueError) as exc:
                install["editable_provenance_error"] = f"editable_pth_unreadable: {exc}"
    install["prefer_installed"] = setup.interpreter_gate_hook_prefers_installed(python)
    return install


class ConsumerArmProvenanceRefusal(ValueError):
    """A consumer cannot be armed because its source is unproven."""


def distribution_service_declarations():
    """List user launchd declarations for service target selection."""
    directory = Path.home().joinpath(*fleet.FLEET_LAUNCHD_DIRECTORY_PARTS)
    return sorted(directory.glob("*.plist")) if directory.exists() else []


def distribution_consumer_inspection_allowed(venv, declarations):
    """Keep structurally excluded targets out of the preliminary consumer audit."""
    from . import distribution_service_targets

    if setup.distribution_venv_is_hook_free(venv):
        return False
    executable = Path(venv).joinpath(*consumer_audit.CONSUMER_AUDIT_POSIX_EXECUTABLE_PATHS[0])
    if fleet.interpreter_registration_refusal(executable) in ("temporary_root", "scratchpad"):
        return False
    service_class, _source = distribution_service_targets.classify_versioned_service_target(venv, declarations)
    return service_class not in ("superseded_service_venv", "service_reference_unknown")


def distribution_consumer_arm_allowed(venv, target, policy):
    """Recheck source provenance at the point where consumer audit may arm a venv."""
    from . import distribution_service_targets

    executable = Path(venv).joinpath(*consumer_audit.CONSUMER_AUDIT_POSIX_EXECUTABLE_PATHS[0])
    refusal = fleet.interpreter_registration_refusal(executable)
    if refusal in ("temporary_root", "scratchpad"):
        return False
    if refusal == "linked_worktree" and distribution_linked_worktree_refusal(executable, target)[0]:
        return False
    try:
        if setup.read_venv_version_pin(venv) is not None:
            return False
    except (OSError, ValueError):
        return False
    if setup.distribution_venv_is_hook_free(venv):
        return False
    service_class, _source = distribution_service_targets.classify_versioned_service_target(
        venv, distribution_service_declarations())
    if service_class == "superseded_service_venv":
        return False
    if service_class == "service_reference_unknown":
        raise ConsumerArmProvenanceRefusal(f"service reference unproved: {_source}")
    identity = setup.classify_distribution_interpreter_structure(executable, venv)
    install = inspect_distribution_install(identity["python"], policy)
    status, error = distribution_dev_venv_status(install, target, venv)
    probe = probe_distribution_interpreter(identity["python"], policy)
    error = distribution_foreign_source_reason(identity["python"], probe, target, venv) or error
    if error:
        if error == "editable_source_unknown":
            links = sorted(path for path in Path(venv).glob("**/site-packages/spendguard") if path.is_symlink())
            if links:
                error += "; " + "; ".join(f"spendguard -> {os.path.realpath(path)}" for path in links)
        raise ConsumerArmProvenanceRefusal(f"consumer arm source unproven: {error}")
    return status != "development_checkout"


DISTRIBUTION_PREFLIGHT_HELD_ACTION = "preflight-held"
DISTRIBUTION_UNIMPORTABLE_RUNTIME_MOVE_PATH = (
    "the shared user site moves with the interpreters that proved their own runtime, and until this one has "
    "its own it starts from theirs; it converges when dependency wheels it can load are in the wheel cache, or "
    "when this launcher is removed, and spendguard distribute runs again")


def distribution_contain_consumer_arm_refusal(venv, target, policy, rows, interpreter_rows=None, target_sites=None):
    """Keep refused targets untouched and continue auditing other venvs."""
    executable = Path(venv).joinpath(*consumer_audit.CONSUMER_AUDIT_POSIX_EXECUTABLE_PATHS[0])
    interpreter_rows = interpreter_rows or {}
    matches, _site = distribution_consumer_target_rows(executable, interpreter_rows, target_sites or {})
    if any(interpreter_rows[name].get("straggler_reason")
           or interpreter_rows[name].get("action_taken") == DISTRIBUTION_PREFLIGHT_HELD_ACTION for name in matches):
        return False
    try:
        return distribution_consumer_arm_allowed(venv, target, policy)
    except ConsumerArmProvenanceRefusal as exc:
        rows.append(distribution_surface_row(venv, "gate", reason=str(exc)))
        return False


def distribution_surface_row(surface, kind, on_version=False, healthy=False, fd_ok=None, action="none", reason=None, **evidence):
    return {"surface": str(surface), "kind": kind, "on_version": bool(on_version), "healthy": bool(healthy),
            "fd_ok": fd_ok, "action_taken": action,
            "straggler_reason": reason or (None if on_version and healthy and fd_ok is not False else "identity or health unproven"),
            **evidence}


def attest_distribution_host(target, settings):
    probe = probe_distribution_interpreter(sys.executable, settings)
    if probe.get("timed_out"):
        return distribution_surface_row("host", "host", reason=probe["error"], probe=probe)
    try:
        timeout_seconds = settings.get("probe_timeout_s", DISTRIBUTION_PROBE_TIMEOUT_S)
        with distribution_probe_environment(timeout_seconds) as probe_environment:
            result = subprocess.run([sys.executable, "-m", "spendguard", "doctor"],
                                    env=probe_environment, capture_output=True, text=True,
                                    timeout=timeout_seconds, check=False)
        healthy = bool(result.returncode == 0 and probe.get("confirmed") and probe.get("gate_enforcing"))
        reason = ("host gate proof unconfirmed" if not probe.get("confirmed") else
                  "host gate not enforcing" if not probe.get("gate_enforcing") else
                  f"host doctor exited {result.returncode}" if result.returncode else
                  "host identity differs from deployed target" if not distribution_interpreter_on_target(probe, target)
                  else None)
        return distribution_surface_row("host", "host", distribution_interpreter_on_target(probe, target),
                                        healthy, reason=reason, probe=probe, doctor_exit_code=result.returncode,
                                        doctor_output=result.stdout + result.stderr)
    except (OSError, subprocess.SubprocessError) as exc:
        return distribution_surface_row("host", "host", reason=f"doctor unproven: {exc}", probe=probe)


def observe_distribution_api_consumer(candidate, python, target, policy):
    """Prove one registration: its frozen identity, its installation and its live process.

    The same proof runs for the pre-restart registration and for the one observed after a
    restart, so a confirmed restart never stands in for the installation proof: a wheel
    registration has no commit and is on the target only when its interpreter holds the target
    wheel's own files."""
    pin = None
    pin_error = None
    expected = target["version"]
    if python:
        try:
            venv = Path(python).parent.parent
            expected = setup.expected_venv_version(venv, target["version"])
            pin = setup.read_venv_version_pin(venv)
        except (OSError, ValueError) as exc:
            pin_error = str(exc)
    probe = probe_distribution_interpreter(python, policy) if python else {"confirmed": False, "error": "registered interpreter unavailable"}
    install = None
    record_reason = None
    wheel_on_target = False
    if candidate.get("served_sha") is None and python and pin is None and not pin_error:
        try:
            install = inspect_distribution_install(python, policy)
            from . import manifest
            record_matches, record_reason = compare_distribution_wheel_record(probe, target)
            wheel_on_target = (install.get("install_kind") == manifest.MANIFEST_WHEEL_KIND
                               and distribution_install_attestation(install, probe, target)[0]
                               and probe.get("sha") is None and record_matches)
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            install = {"error": str(exc)}
            record_reason = None
            wheel_on_target = False
    if pin is not None:
        on_version = (candidate.get("version") == expected and probe.get("version") == expected
                      and probe.get("metadata_version") == expected)
        if not on_version:
            pin_error = f"pinned version {pin}, installed version {probe.get('metadata_version') or 'missing'}, running version {candidate.get('version') or 'missing'}"
    else:
        on_version = (not pin_error and candidate.get("version") == expected and
                      (wheel_on_target or (candidate.get("served_sha") == target["sha"]
                                           and distribution_interpreter_on_target(probe, target))))
    identity = fleet._classify_fleet_pid_identity(candidate.get("pid"), candidate.get("pid_create_time"), candidate.get("pid_psutil_version"))
    healthy = bool(candidate.get("identity_verified") and candidate.get("liveness") == fleet._FLEET_PID_VERIFIED_LIVE
                   and identity == fleet._FLEET_PID_VERIFIED_LIVE and candidate.get("dirty") is False
                   and candidate.get("gate_enforcing") is True
                   and probe.get("confirmed") and probe.get("gate_enforcing"))
    return {"registration": candidate, "python": python, "probe": probe, "pin": pin, "pin_error": pin_error,
            "install_error": (install or {}).get("error"), "record_reason": record_reason,
            "on_version": on_version, "healthy": healthy,
            "gone": identity == fleet._FLEET_PID_GONE}


def restart_unconverged_distribution_api_consumers(observations, target, policy):
    """Restart every listed consumer in one request, then re-prove each confirmed successor.

    One request means one shared confirmation wait however many services restart."""
    restarted = fleet.restart_stale(apply=True, consumer_id=[str(entry["consumer"]["pid"]) for entry in observations],
                                    all_supervised=True, confirm=True, target_version=target["version"])
    for entry in observations:
        consumer = entry["consumer"]
        outcome = fleet.fleet_restart_outcome_for_consumer(restarted, consumer)
        entry.update(action="restart-requested", restart=outcome)
        successor = next((confirmed["registration"] for confirmed in outcome.get(fleet.FLEET_RESTART_CONFIRMED_KEY) or ()
                          if confirmed.get("registration") is not None), None)
        if successor is not None:
            entry["proof"] = observe_distribution_api_consumer(
                successor, successor.get("python_executable") or entry["proof"]["python"], target, policy)


def distribution_api_consumer_row(entry):
    """Build the one surface row for a consumer from its last proof and its restart outcome."""
    proof, restarted, refusal = entry["proof"], entry["restart"], entry["refusal"]
    candidate, probe, on_version = proof["registration"], proof["probe"], proof["on_version"]
    unsupervised_stale = not on_version and not candidate.get("supervised") and refusal is None
    requested = restarted is not None and restarted.get(fleet.FLEET_RESTART_REQUESTED_KEY)
    reason = (refusal
              or (f"API installation inspection failed: {proof['install_error']}" if proof["install_error"] else proof["record_reason"])
              or (consumer_audit.CONSUMER_AUDIT_ROLL_OUT_UNSUPERVISED_STALE_REASON if unsupervised_stale else None)
              or ("required API consumer restart could not be requested"
                  if restarted is not None and not requested else None)
              or ("supervised restart was not observed on the target version within the declared confirmation wait"
                  if requested and not on_version else None))
    if proof["pin_error"]:
        reason = proof["pin_error"]
    if probe.get("timed_out"):
        reason = probe["error"]
    return distribution_surface_row(f"api:{entry['consumer']['pid']}", "api", on_version, proof["healthy"],
                                    action=entry["action"], reason=reason,
                                    registration=candidate, probe=probe, restart=restarted,
                                    pinned_version=proof["pin"],
                                    **({"unsupervised_stale": True} if unsupervised_stale else {}))


def attest_distribution_api_consumers(target, *, check=False, dry_run=False, settings=None, restart_refusal=None):
    """Require the process's own governance registration plus fresh installation proof.

    A running process is judged on one fact distribute and distribute --check both observe:
    whether it is running the target version's code, plus whether anything supervises it. A
    restart is requested only for a process that has not converged, and a supervised service is
    judged on the registration observed after its restart within the declared confirmation
    wait, never on the pre-restart snapshot."""
    policy = distribution_policy() if settings is None else settings
    entries = []
    unconverged = []
    for consumer in fleet.running_consumers(prune=False):
        if consumer.get("classification") == "UNREVIEWED":
            entries.append({"row": distribution_surface_row(consumer.get("inventory_surface", "consumer registry"),
                                                            "enumeration", reason=consumer.get("error"))})
            continue
        if (is_distribution_mcp_consumer(consumer)
                or consumer.get("liveness") == fleet._FLEET_PID_GONE):
            continue  # daemon helper owns live MCP proof
        refusal = restart_refusal(consumer) if restart_refusal else None
        proof = observe_distribution_api_consumer(consumer, consumer.get("python_executable"), target, policy)
        if refusal:
            proof.update(on_version=False, healthy=False)
        entry = {"consumer": consumer, "refusal": refusal, "proof": proof, "action": "none", "restart": None}
        entries.append(entry)
        restartable = not (proof["gone"] or refusal or proof["pin"] is not None or proof["pin_error"]
                           or (proof["on_version"] and proof["healthy"]))
        if restartable and dry_run and not check:
            entry["action"] = "would-restart"
        elif restartable and not check:
            unconverged.append(entry)
    if unconverged:
        restart_unconverged_distribution_api_consumers(unconverged, target, policy)
    # A process that died before its proof is not a row: the registry prune records its
    # retirement, and the next enumeration will not list the registration. A service this run
    # restarted always keeps its row: a successor that is already gone is not a clean result.
    return [entry["row"] if "row" in entry else distribution_api_consumer_row(entry)
            for entry in entries if "row" in entry or entry["restart"] is not None or not entry["proof"]["gone"]]


def install_distribution_wheel_after_live_probe(python, item, install, policy, target, selected_wheel=None):
    if item.get("venv") and setup.distribution_venv_is_hook_free(item["venv"]):
        return "hook-free-declared", 0
    probe = probe_distribution_interpreter(python, policy)
    if item.get("venv"):
        source_error = distribution_foreign_source_reason(python, probe, target, item["venv"])
        if source_error:
            raise ValueError(source_error)
    action = DISTRIBUTION_WHEEL_ALREADY_CONVERGED_ACTION
    if (not distribution_wheel_interpreter_on_target(probe, target, install=install)
            or not compare_distribution_wheel_record(probe, target)[0]):
        setup.refresh_consumer_wheel_package(
            python, selected_wheel or distribution_wheel_cache_path() / target["sha"],
            target["version"], policy["install_timeout_s"])
        action = "wheel-installed"
    prefer_installed = True  # This path is reserved for non-dev wheel consumers.
    hook_code = (setup.install_hook(
        item["venv"], install_pkg=False, prefer_installed=prefer_installed,
        expected_version=target["version"]) if item.get("venv")
        else setup.install_hook(user=True, python=python, install_pkg=False,
                                prefer_installed=prefer_installed, expected_version=target["version"]))
    return action, hook_code


def distribution_editable_install_already_on_target(probe, target, *, user_plan=None, artifacts=(), committed=False, early_only=False):
    """Share the editable install's live no-refresh decisions with preflight."""
    if user_plan and (not artifacts or committed) and distribution_framework_on_target(probe, target)[0] and probe.get("gate_enforcing"):
        return True
    if early_only or (user_plan and user_plan.get("externally_managed")):
        return False
    return not (user_plan and artifacts) and distribution_interpreter_on_target(probe, target)


def converge_editable_dev_venv_after_live_probe(python, item, classification_error, user_site_plans, selected_wheel, target, policy, checkout):
    action = "none"
    error = classification_error
    live_probe = None
    moved = []
    if item.get("venv") and setup.distribution_venv_is_hook_free(item["venv"]):
        removed = disarm_declared_hook_free_venv(item["venv"])
        return "hook-free-declared", None, None, removed
    if error:
        return action, error, live_probe, moved
    user_plan = user_site_plans.get(python)
    artifacts = ()
    process_lock = (distribution_user_site.lock_distribution_user_site_processes(
        user_plan["site"], distribution_config_value(distribution_user_site.USER_SITE_QUARANTINE_SETTING))
        if user_plan else contextlib.nullcontext())
    with process_lock:
        quarantine = None
        failure = None
        committed_quarantine = False
        try:
            if user_plan:
                distribution_user_site.prune_distribution_user_site_backups(
                    user_plan["site"], distribution_config_value(distribution_user_site.USER_SITE_QUARANTINE_SETTING),
                    int(distribution_config_value(distribution_user_site.USER_SITE_BACKUP_RETENTION_SETTING)))
                artifacts = distribution_user_site.recorded_distribution_user_artifacts(user_plan["site"])
                live_probe = probe_distribution_interpreter(python, policy)
                committed = distribution_user_site.has_committed_distribution_user_backup(
                    user_plan["site"], distribution_config_value(distribution_user_site.USER_SITE_QUARANTINE_SETTING))
                # Validate and stage the selected runtime before removing the old installation.
                runtime = distribution_user_site.prepare_selected_distribution_user_runtime(
                    selected_wheel, target["version"], distribution_config_value(
                        distribution_user_site.USER_SITE_RUNTIME_SETTING),
                    python=python, wheel_cache=distribution_wheel_cache_path(), timeout=policy["install_timeout_s"],
                    **distribution_selected_wheel_memory(target, selected_wheel))
                imported = live_probe.get("import_path")
                if (imported and Path(imported).resolve().is_relative_to(Path(runtime).resolve())
                        and distribution_editable_install_already_on_target(
                            live_probe, target, user_plan=user_plan, artifacts=artifacts, committed=committed,
                            early_only=True)):
                    return "user-hook-no-pip", None, live_probe, moved
                artifacts = distribution_user_site.recorded_distribution_user_artifacts(user_plan["site"])
                quarantine = distribution_user_site.quarantine_distribution_user_artifacts(
                    Path(user_plan["site"]), artifacts, distribution_config_value(
                        distribution_user_site.USER_SITE_QUARANTINE_SETTING))
                moved = [str(path) for path in artifacts]
            live_probe = probe_distribution_interpreter(python, policy)
            if item.get("venv"):
                source_error = distribution_foreign_source_reason(python, live_probe, target, item["venv"])
                if source_error:
                    raise ValueError(source_error)
            if user_plan:
                action = "user-hook-no-pip"
            elif distribution_editable_install_already_on_target(
                    live_probe, target, user_plan=user_plan, artifacts=artifacts):
                action = DISTRIBUTION_EDITABLE_ALREADY_CONVERGED_ACTION
            else:
                fleet._refresh_editable_install(python, checkout, policy["install_timeout_s"],
                                                wheel_cache=distribution_wheel_cache_path())
                action = "editable-reinstalled"
            if user_plan:
                hook_code = distribution_user_site.install_selected_distribution_user_hook(
                    python, selected_wheel, target["version"], distribution_config_value(
                        distribution_user_site.USER_SITE_RUNTIME_SETTING), setup._install_hook_source_path,
                    policy["probe_timeout_s"], wheel_cache=distribution_wheel_cache_path(),
                    **distribution_selected_wheel_memory(target, selected_wheel))
            else:
                if item.get("venv") and setup.distribution_venv_is_hook_free(item["venv"]):
                    removed = disarm_declared_hook_free_venv(item["venv"])
                    return "hook-free-declared", None, live_probe, removed
                hook_code = (setup.install_hook(item["venv"], install_pkg=False) if item.get("venv")
                             else setup.install_hook(user=True, python=python, install_pkg=False))
            if hook_code:
                raise RuntimeError(f"gate arm exited {hook_code}")
            if quarantine:
                verified = probe_distribution_interpreter(python, policy)
                if not distribution_framework_on_target(verified, target)[0] or not verified.get("gate_enforcing"):
                    raise RuntimeError(f"user-site convergence verification failed: {verified}")
                distribution_user_site.commit_distribution_user_quarantine(quarantine)
                committed_quarantine = True
                distribution_user_site.prune_distribution_user_site_backups(
                    user_plan["site"], distribution_config_value(distribution_user_site.USER_SITE_QUARANTINE_SETTING), int(distribution_config_value(
                        distribution_user_site.USER_SITE_BACKUP_RETENTION_SETTING)))
        except BaseException as exc:
            failure = exc
        finally:
            if failure is not None:
                if committed_quarantine:
                    error = f"convergence succeeded; backup retention failed: {failure}"
                elif quarantine:
                    try:
                        distribution_user_site.restore_quarantined_distribution_user_artifacts(quarantine)
                    except BaseException as restore_exc:
                        error = f"convergence failed: {failure}; restoration failed: {restore_exc}"
                    else:
                        try:
                            distribution_user_site.prune_distribution_user_site_backups(
                                user_plan["site"], distribution_config_value(distribution_user_site.USER_SITE_QUARANTINE_SETTING),
                                int(distribution_config_value(distribution_user_site.USER_SITE_BACKUP_RETENTION_SETTING)))
                        except Exception as prune_exc:
                            error = f"convergence failed: {failure}; prior installation restored; backup retention failed: {prune_exc}"
                        else:
                            error = f"convergence failed: {failure}; prior installation restored"
                else:
                    error = f"convergence failed: {failure}"
        if failure is not None and not isinstance(failure, Exception):
            raise failure
    return action, error, live_probe, moved


def discover_distribution_inventory(check, roots, audit_settings, rows):
    manifest_cache = None
    try:
        if check:
            from .manifest import manifest_path, read_surface_manifest
            persisted_manifest = read_surface_manifest() if manifest_path().is_file() else None
        else:
            persisted_manifest = None
        if persisted_manifest is not None:
            manifest_cache = distribution_manifest_cache_status(
                persisted_manifest, roots, audit_settings)
        # Nested venv creation does not change root mtimes; always re-enumerate.
        inventory = setup.discover_distribution_interpreters(roots=roots, settings=audit_settings)
        if persisted_manifest is not None and manifest_cache and manifest_cache.get("reason_code") == DISTRIBUTION_MANIFEST_WRITER_MISMATCH_CODE:
            rows.append(distribution_surface_row(
                "surface-manifest", "enumeration", reason=manifest_cache["reason"]))
    except Exception as exc:
        rows.append(distribution_surface_row("interpreter-discovery", "enumeration", reason=str(exc)))
        inventory = {"interpreters": [], "gaps": []}
    return inventory, manifest_cache


def disarm_excluded_venv_hooks(venv, *, remove=True):
    """Remove owned hooks without executing an excluded interpreter."""
    root = Path(venv).resolve()
    sites = list(root.glob("lib/python*/site-packages")) + [root / "Lib" / "site-packages"]
    removed = []
    for site in sites:
        if not site.resolve().is_relative_to(root):
            continue
        for name in (setup._SITECUSTOMIZE_HOOK_NAME, setup._PTH_NAME):
            path = site / name
            if path.is_symlink() or not path.is_file():
                continue
            if any(marker in path.read_text() for marker in (setup._SENTINEL, setup._PTH_SENTINEL)):
                if remove:
                    path.unlink()
                removed.append(str(path))
    return removed


def _restore_distribution_hook_bytes(path, content):
    """Replace a hook file via a sibling temporary so it is never absent mid-restore."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.restoring")
    try:
        temporary.write_bytes(content)
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def restore_distribution_hook_files(hooks):
    """Put snapshotted hook entries back, file bytes atomically, links and absences directly."""
    for path, (kind, content) in hooks.items():
        if kind == "file":
            _restore_distribution_hook_bytes(path, content)
            continue
        if path.is_symlink() or path.is_file():
            path.unlink()
        if kind == "link":
            path.symlink_to(content)


def run_distribution_venv_install_preserving_hooks(venv, install_call, *arguments):
    """Restore exact startup hook files when an attempted install does not succeed."""
    if not venv:
        return install_call(*arguments)
    root = Path(venv).resolve()
    sites = list(root.glob("lib/python*/site-packages")) + [root / "Lib" / "site-packages"]
    hooks = {}
    for site in sites:
        for name in (setup._SITECUSTOMIZE_HOOK_NAME, setup._PTH_NAME):
            path = site / name
            hooks[path] = ("link", os.readlink(path)) if path.is_symlink() else (
                ("file", path.read_bytes()) if path.is_file() else ("absent", None))

    try:
        result = install_call(*arguments)
    except BaseException:
        restore_distribution_hook_files(hooks)
        raise
    if result[1]:
        restore_distribution_hook_files(hooks)
    return result


def disarm_declared_hook_free_venv(venv, *, remove=True):
    """Find or remove only hooks bearing install_hook's ownership markers."""
    python = Path(venv).joinpath(*consumer_audit.CONSUMER_AUDIT_POSIX_EXECUTABLE_PATHS[0])
    site = setup._interpreter_purelib(str(python))
    if not site:
        raise RuntimeError("hook-free declaration: cannot resolve interpreter purelib")
    removed = []
    for name in (setup._SITECUSTOMIZE_HOOK_NAME, setup._PTH_NAME):
        path = Path(site) / name
        if path.is_symlink():
            continue
        if path.is_file() and any(marker in path.read_text() for marker in (setup._SENTINEL, setup._PTH_SENTINEL)):
            if remove:
                path.unlink()
            removed.append(str(path))
    return removed


def distribution_interpreter_probe_or_unreviewed(python, policy):
    """Keep an interpreter probe failure explicit in its row."""
    try:
        return probe_distribution_interpreter(python, policy)
    except Exception as exc:
        return {"confirmed": False, "error": f"{type(exc).__name__}: {exc}"}


def distribution_skipped_interpreter_row(python, kind, install, policy, target, *, action, exempt_gate=False,
                                         observed_probe=None, **evidence):
    """Report a skipped interpreter from its post-run probe, including uncertainty."""
    probe = observed_probe if observed_probe is not None else distribution_interpreter_probe_or_unreviewed(python, policy)
    confirmed = probe.get("confirmed") is True
    on_version = (distribution_interpreter_on_target(probe, target) if kind == "development_checkout"
                  else distribution_wheel_interpreter_on_target(probe, target))
    enforcing = probe.get("gate_enforcing") is True
    already_unarmed = False
    if not confirmed:
        reason = f"UNREVIEWED: interpreter probe unavailable: {probe.get('error') or 'unconfirmed'}"
    elif not enforcing and not exempt_gate:
        reason = "was already unarmed"
        already_unarmed = True
    elif not on_version:
        reason = "skipped interpreter version differs from target"
    else:
        reason = None
    # Every deliberately skipped row names the path that moves it to the new version; the
    # unreviewed probe gap above keeps its own reason (its class is unreviewed, not skipped).
    move_path = consumer_audit.CONSUMER_AUDIT_ROLL_OUT_CLASS_MOVE_PATHS.get(kind)
    if move_path and confirmed:
        reason = f"{reason}; {move_path}" if reason else move_path
    return distribution_surface_row(
        python, kind, on_version, confirmed and (enforcing or exempt_gate),
        action=action, reason=reason, probe=probe, install=install, already_unarmed=already_unarmed,
        **evidence)


def distribution_duplicate_user_site_row(python, primary, policy, target, *, observed_probe=None):
    """Report a shared user-site interpreter using its own observed runtime state."""
    probe = observed_probe if observed_probe is not None else distribution_interpreter_probe_or_unreviewed(python, policy)
    confirmed = probe.get("confirmed") is True
    on_version = primary["on_version"] and distribution_framework_on_target(probe, target)[0]
    healthy = primary["healthy"] and confirmed and probe.get("gate_enforcing") is True
    already_unarmed = False
    if not confirmed:
        reason = f"UNREVIEWED: interpreter probe unavailable: {probe.get('error') or 'unconfirmed'}"
    elif not probe.get("gate_enforcing"):
        reason = "was already unarmed"
        already_unarmed = True
    elif not on_version:
        reason = primary["straggler_reason"] or "skipped interpreter version differs from target"
    else:
        reason = None
    return distribution_surface_row(
        python, "duplicate_user_site", on_version, healthy, primary["fd_ok"],
        action="shared user site", reason=reason, duplicate_of=primary["surface"], probe=probe,
        already_unarmed=already_unarmed)


def distribution_interrupted_step_row(python, kind, action, exc, probe, target):
    """Judge an interrupted interpreter step on its retry probe; UNREVIEWED only without one."""
    if probe.get("confirmed") is not True:
        return distribution_surface_row(
            python, kind, action=action,
            reason=f"UNREVIEWED: interpreter attestation unavailable: {type(exc).__name__}: {exc}", probe=probe)
    on_version = bool(target.get("version")) and (
        distribution_wheel_interpreter_on_target(probe, target) if kind == "venv"
        else distribution_framework_on_target(probe, target)[0])
    healthy = probe.get("gate_enforcing") is True
    probe_reason = (None if on_version and healthy else
                    "gate not enforcing" if not healthy else "post-run interpreter version differs from target")
    reason = f"interpreter attestation unavailable: {type(exc).__name__}: {exc}"
    return distribution_surface_row(python, kind, on_version, healthy, action=action,
                                    reason=f"{reason}; {probe_reason}" if probe_reason else reason, probe=probe)


def refresh_distribution_interpreter_probes_after_audit(interpreter_rows, policy, target):
    """Make every interpreter row describe its state after consumer arming."""
    for python, row in interpreter_rows.items():
        prior_probe = row.get("probe") or {}
        probe = distribution_interpreter_probe_or_unreviewed(python, policy)
        row["probe"] = probe
        if row.get("own_runtime_error"):
            # Importing spendguard is less than importing its own whole runtime: the recorded failure stands.
            continue
        if row["kind"] in ("temporary_root", "scratchpad", "linked_worktree", "development_checkout",
                           "hook_free_declared", "superseded_service_venv"):
            updated = distribution_skipped_interpreter_row(
                python, row["kind"], row.get("install"), policy, target, action=row["action_taken"],
                exempt_gate=row["kind"] in ("hook_free_declared", "superseded_service_venv"),
                observed_probe=probe)
            if row["kind"] not in ("hook_free_declared", "superseded_service_venv") and (
                    prior_probe.get("gate_enforcing") and probe.get("confirmed") and not probe.get("gate_enforcing")):
                updated["straggler_reason"] = DISTRIBUTION_ROLL_OUT_LEFT_UNARMED_REASON
                updated["already_unarmed"] = False
            row.update(on_version=updated["on_version"], healthy=updated["healthy"],
                       straggler_reason=updated["straggler_reason"],
                       already_unarmed=updated["already_unarmed"])
            continue
        if row["kind"] == "duplicate_user_site":
            primary = interpreter_rows[row["duplicate_of"]]
            updated = distribution_duplicate_user_site_row(python, primary, policy, target, observed_probe=probe)
            row.update(on_version=updated["on_version"], healthy=updated["healthy"],
                       straggler_reason=updated["straggler_reason"],
                       already_unarmed=updated["already_unarmed"])
            continue
        if not probe.get("confirmed"):
            row.update(on_version=False, healthy=False)
            if row.get("straggler_reason") in (None, "identity or health unproven"):
                row["straggler_reason"] = (
                    f"UNREVIEWED: interpreter probe unavailable: {probe.get('error') or 'unconfirmed'}")
            continue
        post_run_on_target = (distribution_framework_on_target(probe, target)[0]
                              if row["kind"] == "duplicate_user_site"
                              else distribution_wheel_interpreter_on_target(probe, target))
        if row["on_version"] and row["kind"] != "version_pinned" and not post_run_on_target:
            row.update(on_version=False, straggler_reason="post-run interpreter version differs from target")
        if row["kind"] in ("hook_free_declared", "superseded_service_venv"):
            continue
        if not probe.get("gate_enforcing"):
            row["healthy"] = False
            if prior_probe.get("gate_enforcing"):
                gate_reason = DISTRIBUTION_ROLL_OUT_LEFT_UNARMED_REASON
            elif row.get("already_unarmed") is True or row.get("straggler_reason") == "was already unarmed":
                continue
            else:
                gate_reason = "gate not enforcing"
            existing_reason = row.get("straggler_reason")
            if existing_reason != gate_reason and not (existing_reason or "").startswith(f"{gate_reason}; "):
                row["straggler_reason"] = (
                    f"{gate_reason}; {existing_reason}" if existing_reason else gate_reason)
        elif row.get("already_unarmed") is True or row.get("straggler_reason") in ("gate not enforcing", "was already unarmed"):
            row.update(healthy=True, already_unarmed=False,
                       straggler_reason=(None if row["on_version"] else
                                         "post-run interpreter version differs from target"))


# The one rollout verdict decider lives in consumer_audit (already imported above, so no new
# cross-context edge); these bindings keep the distribution-facing names stable.
DISTRIBUTION_ROLL_OUT_VERDICT_CONVERGED = consumer_audit.CONSUMER_AUDIT_ROLL_OUT_VERDICT_CONVERGED
DISTRIBUTION_ROLL_OUT_VERDICT_DELIBERATE_SKIP = consumer_audit.CONSUMER_AUDIT_ROLL_OUT_VERDICT_DELIBERATE_SKIP
DISTRIBUTION_ROLL_OUT_VERDICT_RETIRED_GONE = consumer_audit.CONSUMER_AUDIT_ROLL_OUT_VERDICT_RETIRED_GONE
DISTRIBUTION_ROLL_OUT_VERDICT_UNREVIEWED = consumer_audit.CONSUMER_AUDIT_ROLL_OUT_VERDICT_UNREVIEWED
DISTRIBUTION_ROLL_OUT_VERDICT_STRAGGLER = consumer_audit.CONSUMER_AUDIT_ROLL_OUT_VERDICT_STRAGGLER
DISTRIBUTION_ROLL_OUT_VERDICT_PENDING = consumer_audit.CONSUMER_AUDIT_ROLL_OUT_VERDICT_PENDING
DISTRIBUTION_ROLL_OUT_VERDICT_HELD = consumer_audit.CONSUMER_AUDIT_ROLL_OUT_VERDICT_HELD
DISTRIBUTION_ROLL_OUT_DELIBERATE_SKIP_KINDS = consumer_audit.CONSUMER_AUDIT_ROLL_OUT_DELIBERATE_SKIP_KINDS
DISTRIBUTION_ROLL_OUT_LEFT_UNARMED_REASON = consumer_audit.CONSUMER_AUDIT_ROLL_OUT_LEFT_UNARMED_REASON
distribution_rollout_row_verdict = consumer_audit.rollout_row_verdict


def distribution_rollout_row_unreviewed(row, interpreter_surfaces):
    """Count unavailable interpreter probes and other unreviewed evidence."""
    return distribution_rollout_row_verdict(row, interpreter_surfaces) == DISTRIBUTION_ROLL_OUT_VERDICT_UNREVIEWED


def distribution_pending_process_entry(row):
    """List a pending process by pid and command name only — never its arguments."""
    registration = row.get("registration") or {}
    cmdline = (registration.get("cmdline") or "").split()
    return {"pid": registration.get("pid"),
            "command": Path(cmdline[0]).name if cmdline else None}


def distribution_pending_hold_entry(row):
    """List a held interpreter with what holds it and how it moves to the new version."""
    return {"surface": row["surface"], "held_by": row["held_by"],
            "way_forward": consumer_audit.CONSUMER_AUDIT_ROLL_OUT_CLASS_MOVE_PATHS[DISTRIBUTION_ROLL_OUT_VERDICT_HELD]}


def summarize_distribution_rollout(rows, planned, retired_dead):
    """Aggregate the shared per-row verdicts into the rollout summary and its exit code.

    Exit 0 exactly when no row is a straggler, unreviewed or held; deliberately skipped,
    proven-gone and pending-process rows are reported in their own counts and never decide the
    exit code. A held row is listed as pending, and keeps the run nonzero because someone must
    act on its holder. Every class that is neither converged nor straggler nor unreviewed names, in
    class_paths, the path that moves it to the new version.
    """
    interpreter_surfaces = {python for python, *_rest in planned}
    verdicts = [distribution_rollout_row_verdict(row, interpreter_surfaces) for row in rows]
    unreviewed = [row["surface"] for row, verdict in zip(rows, verdicts)
                  if verdict == DISTRIBUTION_ROLL_OUT_VERDICT_UNREVIEWED]
    stragglers = [row["surface"] for row, verdict in zip(rows, verdicts)
                  if verdict == DISTRIBUTION_ROLL_OUT_VERDICT_STRAGGLER]
    pending = [distribution_pending_process_entry(row) for row, verdict in zip(rows, verdicts)
               if verdict == DISTRIBUTION_ROLL_OUT_VERDICT_PENDING]
    held = [distribution_pending_hold_entry(row) for row, verdict in zip(rows, verdicts)
            if verdict == DISTRIBUTION_ROLL_OUT_VERDICT_HELD]
    deliberate_kinds = {kind: 0 for kind in DISTRIBUTION_ROLL_OUT_DELIBERATE_SKIP_KINDS}
    retired_gone = 0
    converged = 0
    for row, verdict in zip(rows, verdicts):
        if verdict == DISTRIBUTION_ROLL_OUT_VERDICT_DELIBERATE_SKIP:
            if row["kind"] in deliberate_kinds:
                deliberate_kinds[row["kind"]] += 1
        elif verdict == DISTRIBUTION_ROLL_OUT_VERDICT_RETIRED_GONE:
            retired_gone += 1
        elif verdict == DISTRIBUTION_ROLL_OUT_VERDICT_CONVERGED and row["kind"] != "declared-non-probeable":
            converged += 1
    already_unarmed_skipped = [row["surface"] for row in rows
                               if row.get("already_unarmed") is True
                               and row["kind"] in ("temporary_root", "scratchpad", "linked_worktree",
                                                   "development_checkout")]
    # A declared transport limitation is known coverage, not a failed or unknown proof.
    declared_non_probeable = sum(row["kind"] == "declared-non-probeable" and not row["straggler_reason"]
                                 for row in rows)
    summary = {"converged": converged, "total": len(rows), "coverage_denominator": len(rows),
               "stragglers": stragglers, "retired_dead": retired_dead, "retired_gone": retired_gone,
               "pending": pending + held,
               "unreviewed": unreviewed, "already_unarmed_skipped": already_unarmed_skipped,
               "declared_non_probeable": declared_non_probeable,
               "absent_registrations_pruned": 0,
               "development_checkouts": deliberate_kinds["development_checkout"],
               "hook_free_declared": deliberate_kinds["hook_free_declared"],
               "superseded_service_venvs": deliberate_kinds["superseded_service_venv"],
               "temporary_roots": deliberate_kinds["temporary_root"],
               "class_paths": dict(consumer_audit.CONSUMER_AUDIT_ROLL_OUT_CLASS_MOVE_PATHS),
               "classification_counts": annotate_distribution_target_classes(rows, planned)}
    return summary, int(bool(stragglers or unreviewed or held))


def append_distribution_interpreter_rows(planned, check, dry_run, checkout, editable_results,
                                         user_site_plans, install_results, wheel_error, checkout_error,
                                         policy, target, rows):
    for python, item, install, dev_status, classification_error in planned:
        action = "none"
        try:
            if dev_status == "version_pinned":
                probe = probe_distribution_interpreter(python, policy)
                installed = probe.get("metadata_version")
                pin = item.get("version_pin")
                error = item.get("version_pin_error")
                matches = bool(pin and installed and
                    all(setup.distribution_packaging_evaluate("versions", [[pin, installed], [installed, pin]])))
                if not error and not matches:
                    error = f"pinned version {pin}, installed version {installed or 'missing'}"
                rows.append(distribution_surface_row(
                    python, "version_pinned", matches,
                    bool(matches and not error and probe.get("confirmed") and probe.get("gate_enforcing")),
                    action=f"pinned version {pin or 'malformed'}, installed version {installed or 'missing'}",
                    reason=error, probe=probe, install=install,
                    pinned_version=pin, installed_version=installed))
                continue
            if dev_status == "duplicate_user_site" and not classification_error:
                primary = next(row for row in rows if row["surface"] == item["duplicate_of"])
                rows.append(distribution_duplicate_user_site_row(python, primary, policy, target))
                continue
            if dev_status in ("temporary_root", "scratchpad", "linked_worktree") and not classification_error:
                rows.append(distribution_skipped_interpreter_row(
                    python, dev_status, install, policy, target, action=f"{dev_status} skipped"))
                continue
            if dev_status == "superseded_service_venv" and not classification_error:
                hooks = disarm_excluded_venv_hooks(item["venv"], remove=not (check or dry_run))
                verb = "present" if check else "would remove" if dry_run else "removed"
                action = "superseded service venv skipped"
                if hooks:
                    action += f": {verb} " + ", ".join(hooks)
                rows.append(distribution_skipped_interpreter_row(
                    python, dev_status, install, policy, target, action=action, exempt_gate=True,
                    classification_source=item["classification_source"]))
                continue
            if dev_status == "hook_free_declared" and not classification_error:
                if not check and not dry_run:
                    (Path(item["venv"]) / setup.HOOK_FREE_VENV_MARKER).touch()
                hooks = disarm_excluded_venv_hooks(item["venv"], remove=not (check or dry_run))
                verb = "present" if check else "would remove" if dry_run else "removed"
                action = "hook-free-declared" + (f": {verb} " + ", ".join(hooks) if hooks else "")
                rows.append(distribution_skipped_interpreter_row(
                    python, "hook_free_declared", install, policy, target, action=action, exempt_gate=True))
                continue
            if dev_status == "development_checkout" and not classification_error:
                rows.append(distribution_skipped_interpreter_row(
                    python, "development_checkout", install, policy, target, action="development_checkout"))
                continue
            error = classification_error
            if dev_status is True and not error and not check and not dry_run and checkout:
                action, error, _live_probe, _moved = editable_results[python]
            elif dry_run and not check and not error:
                user_plan = user_site_plans.get(python)
                action = ("would-arm-user-hook-no-pip" if user_plan else
                          "would-reinstall-editable" if dev_status is True else "would-install-wheel")
            elif not check and not dry_run and dev_status is False and not error:
                action, error = install_results.get(python, ("wheel-install-failed", wheel_error or checkout_error))
            if action == DISTRIBUTION_PREFLIGHT_HELD_ACTION:
                # Nothing was installed: report the observed state; the hold is attached afterwards.
                error = None
            probe = probe_distribution_interpreter(python, policy)
            refreshed_install = (inspect_distribution_install(python, policy)
                if not check and not dry_run and error is None else install)
            if item.get("kind") == "venv":
                on_target, attestation_reason = distribution_install_attestation(
                    refreshed_install, probe, target, dev_venv=dev_status is True)
            else:
                on_target, attestation_reason = distribution_framework_on_target(probe, target)
            if probe.get("confirmed") and not probe.get("gate_enforcing") and not error and not attestation_reason:
                attestation_reason = "gate not enforcing"
            rows.append(distribution_surface_row(python, item["kind"], on_target and not error,
                                                 probe.get("confirmed") and probe.get("gate_enforcing") and not error,
                                                 action=action, reason=error or attestation_reason, probe=probe,
                                                 install=refreshed_install, dev_venv=dev_status is True,
                                                 classification_source=item.get("classification_source"),
                                                 quarantine_plan=(_moved if dev_status is True and not error and not check and not dry_run and checkout
                                                                  else [str(path) for path in user_site_plans.get(python, {}).get("artifacts", [])]),
                                                 arm_plan=str(Path(user_site_plans[python]["site"]) / "usercustomize.py") if python in user_site_plans else None))
        except Exception as exc:
            probe = distribution_interpreter_probe_or_unreviewed(python, policy)
            rows.append(distribution_interrupted_step_row(python, item["kind"], action, exc, probe, target))


def review_distribution_pending_restores(*, resume):
    """Report every unfinished quarantine audit, optionally resuming it under the site lock."""
    try:
        root = Path(distribution_config_value(distribution_user_site.USER_SITE_QUARANTINE_SETTING)).expanduser()
    except (TypeError, ValueError, OSError) as exc:
        return [distribution_surface_row(distribution_user_site.USER_SITE_QUARANTINE_SETTING, "enumeration",
                                         reason=f"user-site restoration audit unavailable: {exc}")]
    rows = []
    if not root.exists():
        return rows
    directories = sorted(path for path in root.iterdir() if path.is_dir() and not path.is_symlink())
    for directory in directories:
        if directory.name.startswith(distribution_user_site.USER_SITE_STAGING_PREFIX):
            if not resume:
                site = None
                audit = directory / distribution_user_site.USER_SITE_AUDIT_FILENAME
                try:
                    if audit.exists():
                        site = json.loads(audit.read_text()).get('site')
                    else:
                        key = directory.name.removeprefix(distribution_user_site.USER_SITE_STAGING_PREFIX).split('-', 1)[0]
                        identity = root / (distribution_user_site.USER_SITE_IDENTITY_PREFIX + key)
                        if identity.is_symlink():
                            candidate = identity.resolve()
                            if hashlib.sha256(str(candidate).encode()).hexdigest() == key:
                                site = str(candidate)
                    if site:
                        lock = Path(site) / setup._USER_SITE_LOCK_FILENAME
                        with lock.open('rb') as handle:
                            try:
                                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                            except BlockingIOError:
                                continue
                            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                    age = max(0, datetime.now(timezone.utc).timestamp() - directory.stat().st_mtime)
                    reason = (f'abandoned user-site staging: site {site}; age {age:.0f} seconds' if site else
                              f'user-site staging inspection gap: site unknown; age {age:.0f} seconds')
                except FileNotFoundError as exc:
                    if not directory.exists():
                        published = directory.with_name(distribution_user_site.USER_SITE_FINAL_PREFIX + directory.name.removeprefix(distribution_user_site.USER_SITE_STAGING_PREFIX))
                        if published.is_dir() and published not in directories:
                            directories.append(published)
                        continue
                    reason = f'user-site staging inspection gap: site {site or "unknown"}; {exc}'
                except (OSError, ValueError, TypeError) as exc:
                    reason = f'user-site staging inspection gap: site {site or "unknown"}; {exc}'
                rows.append(distribution_surface_row(str(directory), 'enumeration', reason=reason))
            continue
        audit = directory / distribution_user_site.USER_SITE_AUDIT_FILENAME
        if not audit.exists():
            try:
                size = sum(path.lstat().st_size for path in directory.rglob('*') if path.is_file() or path.is_symlink())
                reason = f"legacy quarantine gap: {size} bytes; not proven unused"
            except OSError as exc:
                reason = f"legacy quarantine gap: size unavailable: {exc}; not proven unused"
            rows.append(distribution_surface_row(str(directory), "enumeration", reason=reason))
            continue
        try:
            state = json.loads(audit.read_text())
            if state.get("restored") or state.get("state") == "committed":
                continue
            if resume and state.get("state") == "snapshotting":
                with distribution_user_site.lock_distribution_user_site_processes(state["site"], root):
                    distribution_user_site.prune_distribution_user_site_backups(
                        state["site"], root, int(distribution_config_value(
                            distribution_user_site.USER_SITE_BACKUP_RETENTION_SETTING)))
                continue
            if resume:
                with distribution_user_site.lock_distribution_user_site_processes(state["site"], root):
                    distribution_user_site.restore_quarantined_distribution_user_artifacts(audit.parent)
                state = json.loads(audit.read_text())
                if state.get("restored"):
                    continue
            reason = "incomplete user-site restoration"
        except (OSError, ValueError, KeyError, RuntimeError) as exc:
            reason = f"user-site restoration unavailable: {exc}"
        rows.append(distribution_surface_row(str(audit), "enumeration", reason=reason))
    return rows


def sweep_distribution_interpreter_retirements(rows):
    """List registrations whose interpreter is proven absent; an apply run retires them."""
    try:
        return [entry["python_executable"] for entry in fleet.registered_interpreters()
                if fleet._fleet_interpreter_path_is_missing(entry)
                or fleet._fleet_interpreter_file_absent(entry)]
    except Exception as exc:
        rows.append(distribution_surface_row("retirement-audit", "enumeration", reason=str(exc)))
        return []


def prune_distribution_absent_interpreter_registrations():
    """Retire registrations with a proven-absent interpreter through the one registry writer.

    Returns (pruned count, error). A re-created environment registers itself again on its
    next gated run, so retiring an absent interpreter's record loses no live consumer.
    """
    try:
        before = fleet.registered_interpreters()
        after = fleet.registered_interpreters(retire=True, retire_absent=True)
        return len(before) - len(after), None
    except Exception as exc:
        return 0, f"{type(exc).__name__}: {exc}"


def rebuild_distribution_surface_manifest(roots, audit_settings):
    """Rewrite the surface manifest through its one writer and say what happened.

    Returns the report's ``manifest_cache`` record: the rebuilt cache's own validated status, or
    ``failed`` with the reason."""
    try:
        from . import manifest
        rebuilt = manifest.build_surface_manifest(roots=roots, settings=audit_settings)
        return {"outcome": DISTRIBUTION_MANIFEST_REBUILT_OUTCOME,
                **distribution_manifest_cache_status(rebuilt, roots, audit_settings)}
    except Exception as exc:
        return {"outcome": DISTRIBUTION_MANIFEST_REBUILD_FAILED_OUTCOME, "writer_version": None, "timestamp": None,
                "authoritative": False, "reason_code": None,
                "reason": f"surface manifest cache refresh failed: {type(exc).__name__}: {exc}"}


def refresh_distribution_inventories_after_apply(rows, roots, audit_settings):
    """Bring both stored inventories up to date after an apply run, whatever its verdict.

    Each is a record of what exists: retiring a registration rests on that interpreter's own
    proven absence, and the manifest states every surface's own gaps, so another row's verdict
    decides neither. Failures become unreviewed rows. Returns (pruned count, manifest record)."""
    pruned, prune_error = prune_distribution_absent_interpreter_registrations()
    if prune_error:
        rows.append(distribution_surface_row(
            "retirement-audit", "enumeration",
            reason=f"absent registration prune failed: {prune_error}"))
    manifest_cache = rebuild_distribution_surface_manifest(roots, audit_settings)
    if manifest_cache["outcome"] == DISTRIBUTION_MANIFEST_REBUILD_FAILED_OUTCOME:
        rows.append(distribution_surface_row("surface-manifest", "enumeration", reason=manifest_cache["reason"]))
    return pruned, manifest_cache


def plan_distribution_interpreter_sources(interpreters, policy, target):
    from . import distribution_service_targets

    planned = []
    service_declarations = distribution_service_declarations()
    for python, item in sorted(interpreters.items()):
        install, dev_status = {}, None
        try:
            managed_venv = item.get("kind") == "venv"
            venv_path = Path(item.get("venv") or python)
            if managed_venv:
                try:
                    pin = setup.read_venv_version_pin(venv_path)
                    pin_error = None
                except (OSError, ValueError) as exc:
                    pin, pin_error = None, str(exc)
                if pin is not None or pin_error:
                    item = {**item, "version_pin": pin, "version_pin_error": pin_error}
                    planned.append((python, item, item.get("install") or {}, "version_pinned", None))
                    continue
            if managed_venv and setup.distribution_venv_is_hook_free(venv_path):
                planned.append((python, item, {}, "hook_free_declared", None))
                continue
            refusal = fleet.interpreter_registration_refusal(python)
            refusal_error = None
            if refusal == "linked_worktree":
                refusal, refusal_error = distribution_linked_worktree_refusal(python, target)
            if refusal:
                planned.append((python, item, {}, refusal, refusal_error))
                continue
            if managed_venv:
                service_class, service_source = distribution_service_targets.classify_versioned_service_target(
                    venv_path, service_declarations)
                if service_class == "superseded_service_venv":
                    item = {**item, "classification_source": service_source}
                    planned.append((python, item, {}, service_class, None))
                    continue
                if service_class == "service_reference_unknown":
                    planned.append((python, item, {}, None, f"service reference unproved: {service_source}"))
                    continue
                if service_class in ("active_service_venv", "not_loaded_service_venv"):
                    item = {**item, "selection_class": service_class, "classification_source": service_source}
            install = item.get("install") or inspect_distribution_install(python, policy)
            dev_status, classification_error = (distribution_dev_venv_status(
                install, target, item.get("venv") or python)
                                                 if managed_venv else (True, None))
            if managed_venv and dev_status != "hook_free_declared":
                source_probe = probe_distribution_interpreter(python, policy)
                source_error = distribution_foreign_source_reason(python, source_probe, target, item.get("venv"))
                classification_error = source_error or classification_error
        except Exception as exc:
            classification_error = f"classification could not be determined: {type(exc).__name__}: {exc}"
        planned.append((python, item, install, dev_status, classification_error))

    return planned


def distribution_preflight_requirements(wheel_path, *, wheel_content=None):
    """Read declared requirement strings and their parsed names from the release wheel."""
    from email.parser import BytesParser
    with zipfile.ZipFile(io.BytesIO(wheel_content) if wheel_content is not None else wheel_path) as wheel:
        entries = [name for name in wheel.namelist() if name.endswith(distribution_user_site.USER_RUNTIME_METADATA_SUFFIX)]
        if len(entries) != 1:
            raise ValueError("wheel must contain exactly one METADATA")
        metadata = BytesParser().parsebytes(wheel.read(entries[0]))
    return [tuple(item) for item in setup.distribution_packaging_evaluate(
        "requirements", metadata.get_all("Requires-Dist", []))]


def distribution_editable_preflight_requirements(checkout):
    """Read the dependencies that an editable install resolves from its checkout."""
    try:
        import tomllib
    except ModuleNotFoundError:
        import tomli as tomllib
    with (Path(checkout) / DISTRIBUTION_BUILD_PROJECT_FILENAME).open("rb") as manifest:
        dependencies = tomllib.load(manifest)["project"].get("dependencies", [])
    return [tuple(item) for item in setup.distribution_packaging_evaluate("requirements", dependencies)]


DISTRIBUTION_USER_RUNTIME_DEPENDENCY_REASON = (
    "compatible runtime dependency wheel unavailable in cache or package index")
DISTRIBUTION_CONSUMER_PIP_MISSING_REASON = (
    "consumer interpreter has no pip; the wheel install runs the consumer's own pip")


def distribution_host_pip_capability():
    """Resolve a validated host pip command and retain failures for both candidates."""
    failures = []
    module_prefix = [sys.executable, *DISTRIBUTION_HOST_PIP_MODULE_COMMAND]
    candidates = [("module", module_prefix)]
    try:
        bundled_dir, wheels = setup.distribution_bundled_pip_wheels()
        if len(wheels) == 1:
            candidates.append(("bundled wheel", [sys.executable, str(wheels[0] / "pip")]))
        else:
            candidates.append(("bundled wheel", None))
            bundled_failure = f"expected exactly one pip wheel in {bundled_dir}, found {len(wheels)}"
    except ImportError as exc:
        candidates.append(("bundled wheel", None))
        bundled_failure = f"ensurepip unavailable: {exc}"
    for label, prefix in candidates:
        if prefix is None:
            failures.append(f"{label}: {bundled_failure}")
            continue
        try:
            with tempfile.TemporaryDirectory() as probe_home:
                environment = distribution_clean_environment()
                environment["SPENDGUARD_HOME"] = probe_home
                environment["PYTHONDONTWRITEBYTECODE"] = "1"
                result = subprocess.run([*prefix, "--version"], capture_output=True, text=True,
                                        timeout=DISTRIBUTION_PROBE_TIMEOUT_S, env=environment)
            if result.returncode:
                failures.append(f"{label}: exit {result.returncode}: {result.stderr.strip() or result.stdout.strip()}")
                continue
            parts = result.stdout.split()
            if len(parts) < 2 or parts[0] != DISTRIBUTION_PIP_VERSION_LABEL:
                raise ValueError(f"invalid pip version output: {result.stdout!r}")
            minimums = (DISTRIBUTION_MINIMUM_HOST_PIP_PYTHON_VERSION,
                        DISTRIBUTION_MINIMUM_HOST_PIP_BREAK_SYSTEM_VERSION)
            checks = setup.distribution_packaging_evaluate("versions", [[parts[1], minimum] for minimum in minimums])
            minimum_text = " and ".join(minimums)
            if not all(checks):
                failures.append(f"{label}: host pip {parts[1]} is too old; upgrade host pip to at least {minimum_text}")
                continue
            return prefix, None
        except (OSError, subprocess.SubprocessError, ValueError, ImportError) as exc:
            failures.append(f"{label}: {type(exc).__name__}: {exc}")
    return None, f"host pip ({sys.executable}) unavailable or invalid: {'; '.join(failures)}; install or upgrade host pip"


def distribution_preflight_consumer(python, policy, requirements, options, *, install_arguments=None, require_consumer_pip=False, host_pip_prefix=None):
    """Resolve offline with host pip, retaining complete output for every run."""
    if host_pip_prefix is None:
        host_pip_prefix, error = distribution_host_pip_capability()
        if error:
            return {"surface": python, "unprovidable_requirements": [], "probes": [], "evaluated": False, "error": error}
    prefix = [*host_pip_prefix, *DISTRIBUTION_HOST_PIP_PREFIX, str(python), "install",
              *options, DISTRIBUTION_PIP_DRY_RUN_OPTION]
    outcome = {"surface": python, "unprovidable_requirements": [], "probes": [], "evaluated": False}
    def run_distribution_resolver(command):
        try:
            with tempfile.TemporaryDirectory() as directory:
                environment = distribution_clean_environment()
                environment["PYTHONDONTWRITEBYTECODE"] = "1"
                result = subprocess.run(command, capture_output=True, text=True, cwd=directory,
                                        timeout=policy["install_timeout_s"], env=environment)
            return {"command": command, "returncode": result.returncode,
                    "stdout": result.stdout, "stderr": result.stderr}
        except (OSError, subprocess.SubprocessError) as exc:
            return {"command": command, "returncode": None, "stdout": "", "stderr": "",
                    "error": f"{type(exc).__name__}: {exc}"}
    drive_command = [*host_pip_prefix, *DISTRIBUTION_HOST_PIP_PREFIX, str(python), "--version"]
    outcome["drive"] = run_distribution_resolver(drive_command)
    if outcome["drive"]["returncode"] != 0:
        outcome["error"] = "host pip could not drive the consumer interpreter"
        return outcome
    if require_consumer_pip:
        outcome["consumer_pip"] = run_distribution_resolver([str(python), *DISTRIBUTION_CONSUMER_PIP_VERSION_COMMAND])
        if outcome["consumer_pip"]["returncode"] != 0:
            outcome["evaluated"] = outcome["consumer_pip"]["returncode"] is not None
            outcome["error"] = DISTRIBUTION_CONSUMER_PIP_MISSING_REASON
            outcome["consumer_pip_failed"] = True
            return outcome
    arguments = install_arguments if install_arguments is not None else [text for text, _ in requirements]
    if not arguments:
        outcome["evaluated"] = True
        return outcome
    outcome["pip"] = run_distribution_resolver([*prefix, *arguments])
    outcome["evaluated"] = outcome["pip"]["returncode"] is not None
    if outcome["pip"]["returncode"] != 0:
        missing_texts = []
        for requirement, name in requirements:
            probe = run_distribution_resolver([*prefix, requirement])
            probe.update(requirement=requirement, name=name)
            if probe["returncode"] != 0:
                outcome["unprovidable_requirements"].append(name)
                missing_texts.extend((line.rsplit(DISTRIBUTION_PIP_PARENT_SUFFIX, 1)[0] if line.endswith(")") else line).split(DISTRIBUTION_PIP_NO_MATCH_MESSAGE, 1)[1]
                                 for line in probe["stderr"].splitlines()
                                 if DISTRIBUTION_PIP_NO_MATCH_MESSAGE in line)
            if probe["returncode"] is None:
                outcome["evaluated"] = False
            outcome["probes"].append(probe)
        for parsed in setup.distribution_packaging_evaluate("requirements_optional", missing_texts):
            if parsed and parsed[1] not in outcome["unprovidable_requirements"]:
                outcome["unprovidable_requirements"].append(parsed[1])
    return outcome


def distribution_preflight_allows_install(check, dry_run, checkout, refused):
    """Allow mutation only after a successful preflight and prepared checkout."""
    return not check and not dry_run and bool(checkout) and not refused


def record_distribution_runtime_import(outcome, python, selected_wheel, target, policy, wheel_cache, read_only):
    """Record which staged runtime the interpreter imported, or which one it could not import.

    A read-only run probes a runtime that is already staged and never stages one; without one the
    import stays undetermined, and the outcome says so.
    """
    runtime_root = distribution_config_value(distribution_user_site.USER_SITE_RUNTIME_SETTING)
    selected = distribution_selected_wheel_memory(target, selected_wheel)
    try:
        if read_only:
            runtime = distribution_user_site.probe_staged_distribution_user_runtime(
                python, runtime_root, target["version"],
                selected.get("wheel_digest") or hashlib.sha256(Path(selected_wheel).read_bytes()).hexdigest(),
                policy.get("install_timeout_s", DISTRIBUTION_INSTALL_TIMEOUT_S))
        else:
            runtime = distribution_user_site.prepare_selected_distribution_user_runtime(
                selected_wheel, target["version"], runtime_root, python=python, wheel_cache=wheel_cache,
                timeout=policy["install_timeout_s"], **selected)
    except distribution_user_site.DistributionRuntimeImportFailure as exc:
        outcome.update(error=str(exc), unimportable_runtime=str(exc.runtime))
        return
    if runtime is None:
        outcome["runtime_import"] = "undetermined: no runtime is staged for this interpreter"
    else:
        outcome["imported_runtime"] = outcome["own_runtime"] = str(runtime)


def record_distribution_own_runtime(outcome, python, selected_wheel, target, policy):
    """Name the runtime this interpreter would start from, for one that did not import it."""
    selected = distribution_selected_wheel_memory(target, selected_wheel)
    try:
        outcome["own_runtime"] = str(distribution_user_site.distribution_interpreter_runtime_path(
            python, distribution_config_value(distribution_user_site.USER_SITE_RUNTIME_SETTING), target["version"],
            selected.get("wheel_digest") or hashlib.sha256(Path(selected_wheel).read_bytes()).hexdigest(),
            policy.get("install_timeout_s", DISTRIBUTION_INSTALL_TIMEOUT_S)))
    except (OSError, subprocess.SubprocessError) as exc:
        outcome["own_runtime_unknown"] = f"{type(exc).__name__}: {exc}"


def distribution_runtime_order(preflight):
    """Rank interpreters for installing a shared user site: proved runtime, undetermined, failed."""
    failed = {failure["surface"] for failure in preflight["failures"]}
    return {outcome["surface"]: 2 if outcome["surface"] in failed else 0 if outcome.get("imported_runtime") else 1
            for outcome in preflight.get("surfaces", ())}


def distribution_borrowed_runtime_owner(row, preflight):
    """Return the interpreter whose runtime this row was observed running instead of its own."""
    owned = {outcome["surface"]: outcome["own_runtime"] for outcome in preflight.get("surfaces", ())
             if outcome.get("own_runtime")}
    own = owned.get(row["surface"])
    imported = (row.get("probe") or {}).get("import_path")
    if not own or not imported:
        return None
    loaded = Path(imported).resolve()
    if loaded.is_relative_to(Path(own).resolve()):
        return None
    return next((name for name, runtime in sorted(owned.items())
                 if loaded.is_relative_to(Path(runtime).resolve())), None)


def evaluate_distribution_preflight(selected_wheel, check, dry_run, target, policy, wheel_candidates,
                                    editable_candidates=(), checkout=None, user_site_plans=None, host_pip_prefix=None,
                                    candidate_sites=None):
    """Resolve every candidate using its own offline installation command."""
    preflight = {"evaluated": False, "passed": False, "failures": [], "surfaces": []}
    if selected_wheel is None and (check or dry_run):
        cached_wheels = proven_distribution_target_wheels(target)
        selected_wheel = cached_wheels[0] if len(cached_wheels) == 1 else None
        if len(cached_wheels) > 1:
            preflight["reason"] = "multiple cached wheels match the target"
    candidates = [(entry, False) for entry in wheel_candidates] + [(entry, True) for entry in editable_candidates]
    if not candidates:
        preflight["reason"] = "no install candidates"
        return selected_wheel, preflight
    requirements = []
    if selected_wheel:
        try:
            wheel_proof = distribution_selected_wheel_memory(target, selected_wheel)
            requirements = distribution_preflight_requirements(
                selected_wheel, wheel_content=wheel_proof.get("wheel_content"))
        except Exception as exc:
            preflight["failures"].append({"surface": "release-wheel", "unprovidable_requirements": [], "error": str(exc)})
    for entry, editable in candidates:
        python, item, install = entry
        try:
            live_probe = probe_distribution_interpreter(python, policy)
            if candidate_sites is not None and item.get("venv"):
                sites = live_probe.get("site_packages", ())
                if sites:
                    candidate_sites[python] = str(Path(sites[0]).resolve())
            user_plan = (user_site_plans or {}).get(python)
            artifacts = user_plan.get("artifacts", ()) if user_plan else ()
            committed = (distribution_user_site.has_committed_distribution_user_backup(
                user_plan["site"], distribution_config_value(distribution_user_site.USER_SITE_QUARANTINE_SETTING))
                         if user_plan and artifacts else False)
            on_target = (distribution_editable_install_already_on_target(
                live_probe, target, user_plan=user_plan, artifacts=artifacts, committed=committed) if editable
                         else distribution_wheel_interpreter_on_target(live_probe, target, install=install))
            if on_target and not editable:
                on_target = compare_distribution_wheel_record(live_probe, target)[0]
        except Exception:
            on_target = False
        external = python in (user_site_plans or {})
        if on_target and not external:
            preflight["surfaces"].append({"surface": python, "evaluated": True,
                                          "status": "skipped (already on target)", "unprovidable_requirements": []})
            continue
        if (not editable or external) and not selected_wheel:
            outcome = {"surface": python, "unprovidable_requirements": [], "evaluated": False,
                       "error": preflight.get("reason", "release wheel unavailable")}
        else:
            try:
                if editable and not external:
                    manifest_text = release._git_src("show", f"{target['sha']}:{DISTRIBUTION_BUILD_PROJECT_FILENAME}")
                    if manifest_text is None:
                        raise RuntimeError("target pyproject.toml unavailable")
                    with tempfile.TemporaryDirectory() as snapshot:
                        (Path(snapshot) / DISTRIBUTION_BUILD_PROJECT_FILENAME).write_text(manifest_text)
                        editable_requirements = distribution_editable_preflight_requirements(snapshot)
                        build_requirement = setup._declared_setuptools_build_requirement(snapshot)
                        # The offline editable installer provisions the backend before building its command.
                        editable_options = setup.consumer_editable_install_options(
                            True, wheel_cache=distribution_wheel_cache_path())
                    outcome = distribution_preflight_consumer(python, policy, editable_requirements, editable_options, host_pip_prefix=host_pip_prefix)
                    build_options = [DISTRIBUTION_PIP_NO_INDEX_OPTION, DISTRIBUTION_PIP_FIND_LINKS_OPTION,
                                     str(Path(offline_python_build.__file__).with_name(DISTRIBUTION_BUILD_WHEELHOUSE_DIRECTORY))]
                    build_outcome = distribution_preflight_consumer(
                        python, policy, setup.distribution_packaging_evaluate("requirements", [build_requirement]), build_options, host_pip_prefix=host_pip_prefix)
                    outcome["build"] = build_outcome
                    outcome["evaluated"] = outcome["evaluated"] and build_outcome["evaluated"]
                    outcome["unprovidable_requirements"].extend(build_outcome["unprovidable_requirements"])
                    if build_outcome.get("pip", {}).get("returncode"):
                        outcome["build_failed"] = True
                elif external:
                    wheel_cache = distribution_wheel_cache_path()
                    options = [DISTRIBUTION_PIP_NO_INDEX_OPTION, DISTRIBUTION_PIP_FIND_LINKS_OPTION,
                               str(wheel_cache), DISTRIBUTION_PIP_IGNORE_INSTALLED_OPTION,
                               DISTRIBUTION_PIP_TARGET_OPTION, str(wheel_cache)]
                    resolver_arguments = dict(install_arguments=[str(selected_wheel)], require_consumer_pip=True,
                                              host_pip_prefix=host_pip_prefix)
                    outcome = distribution_preflight_consumer(python, policy, requirements, options, **resolver_arguments)
                    if outcome.get("pip", {}).get("returncode") and not check and not dry_run:
                        mark_distribution_ephemeral_dir(wheel_cache)
                        command = [str(python), *DISTRIBUTION_PIP_DOWNLOAD_WHEEL_OPTIONS,
                                   DISTRIBUTION_PIP_FIND_LINKS_OPTION, str(wheel_cache),
                                   "--dest", str(wheel_cache), str(selected_wheel)]
                        download = subprocess.run(command, capture_output=True, text=True,
                                                  timeout=policy["install_timeout_s"],
                                                  env=distribution_clean_environment())
                        download_result = {"command": command, "returncode": download.returncode,
                                           "stdout": download.stdout, "stderr": download.stderr}
                        if not download.returncode:
                            outcome = distribution_preflight_consumer(python, policy, requirements, options,
                                                                      **resolver_arguments)
                        outcome["download"] = download_result
                    if outcome.get("pip", {}).get("returncode"):
                        missing = ", ".join(outcome["unprovidable_requirements"])
                        outcome["error"] = (f"{DISTRIBUTION_USER_RUNTIME_DEPENDENCY_REASON}: {missing}"
                                            if missing else DISTRIBUTION_USER_RUNTIME_DEPENDENCY_REASON)
                    elif outcome.get("evaluated") and not outcome.get("consumer_pip_failed"):
                        record_distribution_runtime_import(
                            outcome, python, selected_wheel, target, policy, wheel_cache, check or dry_run)
                else:
                    wheel_options = setup.consumer_wheel_install_options(selected_wheel.parent)
                    wheel_requirement = str(selected_wheel)
                    outcome = distribution_preflight_consumer(
                        python, policy, requirements, wheel_options,
                        install_arguments=[wheel_requirement, *(text for text, _ in requirements)],
                        require_consumer_pip=True, host_pip_prefix=host_pip_prefix)
            except Exception as exc:
                outcome = {"surface": python, "unprovidable_requirements": [], "evaluated": False,
                           "error": f"{type(exc).__name__}: {exc}"}
            if external and not outcome.get("imported_runtime"):
                record_distribution_own_runtime(outcome, python, selected_wheel, target, policy)
        preflight["surfaces"].append(outcome)
        if outcome.get("consumer_pip_failed"):
            preflight["failures"].append(outcome)
        if not outcome.get("evaluated"):
            outcome["status"] = "not_evaluated"
            if not (check or dry_run) and not outcome.get("consumer_pip_failed"):
                preflight["failures"].append(outcome)
        elif not outcome.get("consumer_pip_failed") and (outcome.get("pip", {}).get("returncode") or outcome.get("build_failed") or outcome.get("unprovidable_requirements")
                                                         or outcome.get("unimportable_runtime")):
            preflight["failures"].append(outcome)
    preflight["evaluated"] = all(outcome.get("evaluated") for outcome in preflight["surfaces"])
    preflight["passed"] = preflight["evaluated"] and not preflight["failures"]
    if not preflight["evaluated"] and not preflight.get("reason"):
        preflight["reason"] = "; ".join(outcome.get("error", "not evaluated") for outcome in preflight["surfaces"] if not outcome.get("evaluated"))
    return selected_wheel, preflight


def prepare_distribution_preflight_refusal(preflight, wheel_candidates, editable_candidates,
                                            install_results, editable_results, rows, user_site_plans, candidate_sites,
                                            unproved=()):
    """Refuse failed consumers and hold other consumers sharing their install target.

    Each blocked consumer maps to its action, its reason and the interpreters holding it. A
    framework interpreter starts from its own runtime, so one that cannot stage or import its own
    holds no sibling whose own runtime passed. Any other failure holds the whole target.
    """
    if not preflight["failures"] and not unproved:
        return {}
    failures = {failure["surface"]: failure for failure in preflight["failures"]}
    global_failure = failures.get("release-wheel")
    if global_failure:
        rows.append(distribution_surface_row("release-wheel", "enumeration", action="preflight-refused",
                                             reason="refused by preflight: wheel metadata unavailable"))
    candidates = wheel_candidates + editable_candidates
    def target_for(entry):
        python, item, _ = entry
        return candidate_sites.get(python) if item.get("venv") else user_site_plans[python]["site"]
    own_runtime_passed = {outcome["surface"] for outcome in preflight.get("surfaces", ())
                          if outcome["surface"] not in failures
                          and (outcome.get("imported_runtime") or outcome.get("runtime_import"))}
    possible_holders = [(site, python, reason, False) for python, site, reason in unproved]
    possible_holders.extend(
        (target_for(entry), entry[0], "refused by preflight", entry[0] in user_site_plans)
        for entry in candidates if entry[0] in failures)
    def holders_of(entry):
        site = target_for(entry)
        return sorted({(name, why) for holder_site, name, why, own_runtime_only in possible_holders
                       if (site is None or holder_site is None or holder_site == site)
                       and not (own_runtime_only and entry[0] in own_runtime_passed)})
    blocked = {}
    for entry in candidates:
        python = entry[0]
        failure = failures.get(python) or global_failure
        if failure:
            if failure.get("unimportable_runtime"):
                # The probe's last line is the exception; the preflight outcome and the row keep all of it.
                blocked[python] = ("preflight-refused",
                                   "refused by preflight: cannot import its staged runtime: "
                                   f"{failure['error'].splitlines()[-1]}; {DISTRIBUTION_UNIMPORTABLE_RUNTIME_MOVE_PATH}", [])
                continue
            names = sorted(failure["unprovidable_requirements"])
            remedy = (DISTRIBUTION_USER_RUNTIME_DEPENDENCY_REASON
                      if failure.get("error") == DISTRIBUTION_USER_RUNTIME_DEPENDENCY_REASON
                      else DISTRIBUTION_CONSUMER_PIP_MISSING_REASON if failure.get("consumer_pip_failed")
                      else failure.get("error") or f"place a compatible wheel in {distribution_wheel_cache_path()}")
            reason = "refused by preflight: " + (", ".join(names) if names else "resolution failed") + "; " + remedy
            blocked[python] = ("preflight-refused", reason, [])
        elif related := holders_of(entry):
            holders = ", ".join(f"{name}: {why}" for name, why in related)
            move_path = consumer_audit.CONSUMER_AUDIT_ROLL_OUT_CLASS_MOVE_PATHS[DISTRIBUTION_ROLL_OUT_VERDICT_HELD]
            blocked[python] = (DISTRIBUTION_PREFLIGHT_HELD_ACTION,
                               f"held by shared or unproven target: {holders}; {move_path}",
                               sorted({name for name, _why in related}))
    for python, _item, _install in wheel_candidates:
        if python in blocked:
            install_results[python] = blocked[python][:2]
    for python, _item, _error in editable_candidates:
        if python in blocked:
            editable_results[python] = (*blocked[python][:2], None, [])
    return blocked


def distribution_unproved_target_identities(planned, user_site_plans, candidate_sites, policy):
    """Resolve even refused interpreters; unknown sites may alias any target.

    A framework interpreter whose class excludes it from installation is no holder: its user
    site belongs to every interpreter of that version, so it cannot hold it for the others.
    A venv owns its site, so an excluded venv still protects it.
    """
    unproved = []
    for python, item, _install, status, error in planned:
        if isinstance(status, str) and item.get("kind") != "venv":
            continue
        if status == "development_checkout" and not error:
            error = "development checkout excluded from installation"
        if not error:
            continue
        try:
            Path(python).stat()
        except FileNotFoundError:
            # A missing executable cannot perform an install into any target.
            continue
        except OSError:
            # An inaccessible executable is not proved absent.
            pass
        site = user_site_plans.get(python, {}).get("site")
        if item.get("venv"):
            try:
                sites = probe_distribution_interpreter(python, policy).get("site_packages", ())
                site = str(Path(sites[0]).resolve()) if sites else None
            except Exception:
                site = None
        candidate_sites[python] = site
        if site is None:
            error = f"{error}; install target could not be determined"
        unproved.append((python, site, error))
    return unproved


def annotate_distribution_undetermined_target_rows(rows, unproved):
    reasons = {python: reason for python, site, reason in unproved if site is None}
    for row in rows:
        if row["surface"] in reasons:
            row["straggler_reason"] = reasons[row["surface"]]


def distribution_consumer_target_rows(python, interpreter_rows, target_sites):
    """Map a consumer path to the install target, without resolving its executable."""
    path = str(Path(python).absolute())
    matches = [path] if path in interpreter_rows else [
        name for name in interpreter_rows if Path(name).parent.resolve() == Path(path).parent.resolve()]
    targets = {target_sites.get(name) for name in matches}
    if not matches or len(targets) != 1 or None in targets:
        return matches, None
    target = targets.pop()
    return [name for name in interpreter_rows if target_sites.get(name) == target], target


def distribution_consumer_restart_refusal(consumer, interpreter_rows, target_sites, target, host_row):
    """Permit a restart only after proof of the consumer's own install target."""
    python = consumer.get("python_executable")
    if not python:
        return "consumer runtime target unknown: interpreter unavailable"
    matches, site = distribution_consumer_target_rows(python, interpreter_rows, target_sites)
    # A sibling without a runtime of its own decides only for its own services.
    path = str(Path(python).absolute())
    matches = [name for name in matches
               if name == path or not interpreter_rows[name].get("own_runtime_error")] or matches
    if len({target_sites.get(name) for name in matches}) > 1:
        return "consumer runtime target unknown: interpreter rows disagree"
    for name in matches:
        row = interpreter_rows[name]
        if row.get("action_taken") in ("preflight-refused", DISTRIBUTION_PREFLIGHT_HELD_ACTION):
            return row.get("straggler_reason") or f"consumer runtime target {row['action_taken']}"
    checkout = target.get("checkout")
    if ((not matches or any(interpreter_rows[name].get("action_taken") == "development_checkout" for name in matches))
            and checkout and Path(sys.prefix).resolve().is_relative_to(Path(checkout).resolve())
            and Path(python).parent.resolve() == Path(sys.executable).parent.resolve()
            and host_row.get("on_version") and host_row.get("healthy")
            and not host_row.get("straggler_reason")):
        return None
    if any(interpreter_rows[name].get("action_taken") == "development_checkout" for name in matches):
        return "consumer runtime development checkout is not attested at target sha"
    if site is not None:
        for name in matches:
            row = interpreter_rows[name]
            if not row.get("straggler_reason") and row.get("action_taken") in (
                    "wheel-installed", DISTRIBUTION_WHEEL_ALREADY_CONVERGED_ACTION,
                    "editable-reinstalled", "user-hook-no-pip", DISTRIBUTION_EDITABLE_ALREADY_CONVERGED_ACTION):
                return None
        row = interpreter_rows[matches[0]]
        return f"consumer runtime target {row.get('action_taken')}: {row.get('straggler_reason') or 'not installed or already converged'}"
    return "consumer runtime target unknown"


def annotate_distribution_preflight_rows(rows, pip_failures, preflight, blocked, wheel_candidates, editable_candidates,
                                         user_site_plans=None):
    """Attach unabridged pip evidence and refusal status to affected surfaces.

    An interpreter observed converged waits for nothing, so its row keeps its proof. One that
    cannot import its own runtime, or was observed running a sibling's, is never converged,
    whatever its own probe reports.
    """
    candidate_surfaces = {entry[0] for entry in wheel_candidates + editable_candidates}
    for row in rows:
        if row["surface"] in pip_failures:
            row["pip"] = pip_failures[row["surface"]]
        owner = distribution_borrowed_runtime_owner(row, preflight)
        failure = next((f for f in preflight["failures"] if f["surface"] == row["surface"]), None)
        if owner and (row["surface"] not in blocked or not failure):
            error = f"runs the runtime staged for {owner}, not its own"
            row.update(action_taken="preflight-refused", on_version=False, healthy=False, own_runtime_error=error,
                       straggler_reason=f"{error}; {DISTRIBUTION_UNIMPORTABLE_RUNTIME_MOVE_PATH}")
        elif row["surface"] in blocked and row["surface"] in candidate_surfaces:
            converged = row["on_version"] and row["healthy"] and not row["straggler_reason"] and not owner
            if converged and not (failure and failure.get("unimportable_runtime")):
                continue
            if failure and row["surface"] in (user_site_plans or {}):
                row["own_runtime_error"] = failure.get("error") or blocked[row["surface"]][1]
            action, reason, held_by = blocked[row["surface"]]
            row.update(action_taken=action, straggler_reason=reason, on_version=False, healthy=False)
            if held_by:
                row["held_by"] = held_by
            if failure and "pip" in failure:
                row["pip"] = failure["pip"]


def deduplicate_distribution_user_site_targets(planned, user_site_plans, runtime_order=None):
    """Select the first proved framework interpreter for each canonical user site.

    ``runtime_order`` ranks the interpreters by the proof of their own runtime, so one without that
    proof never installs the site in place of a sibling that has it.
    """
    runtime_order = runtime_order or {}
    selected = {}
    result = []
    for python, item, install, status, error in sorted(planned, key=lambda entry: runtime_order.get(entry[0], 0)):
        plan = user_site_plans.get(python)
        if item.get("kind") != "venv" and plan and not error and isinstance(status, bool):
            site = str(Path(plan["site"]).resolve())
            if site in selected:
                result.append((python, {**item, "duplicate_of": selected[site]}, install,
                               "duplicate_user_site", None))
                continue
            selected[site] = python
        result.append((python, item, install, status, error))
    return result


def select_distribution_install_candidates(planned):
    """Separate installable wheel and editable consumers from the inventory."""
    wheels = [(python, item, install) for python, item, install, dev_status, error in planned
              if dev_status is False and error is None]
    editables = [(python, item, error) for python, item, _install, dev_status, error in planned
                 if dev_status is True and error is None]
    return wheels, editables


def preserve_distribution_wheel_failure(wheel_error, wheel_candidates, install_results):
    """Keep the wheel-build failure visible when preflight cannot inspect that wheel."""
    if wheel_error:
        for python, _item, _install in wheel_candidates:
            if python not in install_results:
                install_results[python] = ("wheel-install-failed", wheel_error)


def mark_distribution_unproved_candidate_targets(wheel_candidates, editable_candidates, user_site_plans, candidate_sites, unproved):
    for python, item, _ in wheel_candidates + editable_candidates:
        site = candidate_sites.get(python) if item.get("venv") else user_site_plans.get(python, {}).get("site")
        if site is None:
            unproved.append((python, None, "target identity could not be determined"))
    wheel_sites = {candidate_sites.get(python) if item.get("venv") else user_site_plans[python]["site"]
                   for python, item, _ in wheel_candidates}
    for python, item, _ in editable_candidates:
        site = candidate_sites.get(python) if item.get("venv") else user_site_plans[python]["site"]
        if site in wheel_sites:
            unproved.append((python, site, "shared target has conflicting install strategies"))


def install_distribution_target_groups(wheel_candidates, editable_candidates, wheel_error, blocked, candidate_sites, user_site_plans, policy, target, selected_wheel, checkout, install_results, editable_results, pip_failures):
    configured_workers = int(config._cfg_get(
        DISTRIBUTION_CONFIG_SECTION, DISTRIBUTION_MAX_WORKERS_SETTING,
        DISTRIBUTION_DEFAULT_MAX_WORKERS))
    worker_count = max(1, min(configured_workers, len(wheel_candidates) or 1))
    wheel_groups = {}
    for python, item, install in wheel_candidates:
        if not wheel_error and python not in blocked:
            site = candidate_sites.get(python) if item.get("venv") else user_site_plans[python]["site"]
            wheel_groups.setdefault(site, []).append((python, item, install))
    from spendguard.store.configuration import new_package_exit_bounded_executor
    with new_package_exit_bounded_executor(max_workers=worker_count) as executor:
        futures = {executor.submit(
            converge_editable_dev_venv_after_live_probe, entries[0][0], entries[0][1], None,
            user_site_plans, selected_wheel, target, policy, checkout) if not entries[0][1].get("venv") else executor.submit(
            run_distribution_venv_install_preserving_hooks, entries[0][1]["venv"],
            install_distribution_wheel_after_live_probe, *entries[0], policy, target, selected_wheel): entries
            for entries in wheel_groups.values()}
        for future in as_completed(futures):
            entries = futures[future]
            try:
                outcome = future.result()
                if not entries[0][1].get("venv"):
                    action, error, _probe, _moved = outcome
                    for python, _item, _install in entries:
                        install_results[python] = (action, error)
                    continue
                action, hook_code = outcome
                for python, _item, _install in entries:
                    install_results[python] = (action, None if not hook_code else f"gate arm exited {hook_code}")
            except Exception as exc:
                for python, _item, _install in entries:
                    install_results[python] = ("wheel-install-failed", f"convergence failed: {exc}")
                    if hasattr(exc, "pip_result"):
                        pip_failures[python] = exc.pip_result
    worker_count = max(1, min(configured_workers, len(editable_candidates) or 1))
    editable_groups = {}
    for python, item, classification_error in editable_candidates:
        if python not in blocked:
            site = candidate_sites.get(python) if item.get("venv") else user_site_plans[python]["site"]
            editable_groups.setdefault(site, []).append((python, item, classification_error))
    with new_package_exit_bounded_executor(max_workers=worker_count) as executor:
        futures = {executor.submit(
            run_distribution_venv_install_preserving_hooks, entries[0][1].get("venv"),
            converge_editable_dev_venv_after_live_probe, *entries[0],
            user_site_plans, selected_wheel, target, policy, checkout): entries
            for entries in editable_groups.values()}
        for future in as_completed(futures):
            entries = futures[future]
            try:
                outcome = future.result()
            except Exception as exc:
                outcome = ("none", f"convergence failed: {exc}", None, [])
            for python, _item, _error in entries:
                editable_results[python] = outcome


def distribution_http_restart_decision(http_consumers, restart_refusal, check, dry_run, target, policy, restart):
    refusals = [restart_refusal(consumer) for consumer in http_consumers] if restart_refusal else []
    refusal = next((reason for reason in refusals if reason), None)
    verification = None
    if not check and not dry_run and not refusal and (http_consumers or restart_refusal is None):
        verification = restart(intended_sha=target["sha"], settings=policy)
    return refusal, verification


def append_distribution_daemon_consumer_proofs(consumers, target, policy, check, dry_run, verification, restart_refusal, http_consumers, http_refusal, rows, prove, stdio_label, describe, request):
    for consumer in consumers:
        refusal = restart_refusal(consumer) if restart_refusal else None
        if consumer in http_consumers and http_refusal:
            refusal = refusal or f"shared HTTP consumer held: {http_refusal}"
        # stdio is a client-owned channel, not an independently addressable server.
        # Its declared transport must remain visible without claiming a live proof.
        if (not consumer.get("endpoint") and
                consumer.get("supervision_ref") == stdio_label):
            row = describe(consumer, target)
            if refusal:
                row.update(kind="daemon", on_version=False, healthy=False, straggler_reason=refusal)
            rows.append(row)
            continue
        action, restart_evidence, restart_ok = ("none", None, True) if refusal else request(
            consumer, verification, check, dry_run)
        row = prove(consumer, target, policy)
        row["action_taken"] = action
        if refusal:
            row.update(on_version=False, healthy=False, straggler_reason=refusal)
        if restart_evidence is not None:
            row["evidence"]["restart"] = restart_evidence
        if not restart_ok:
            row["healthy"] = False
            row["straggler_reason"] = "; ".join(filter(None, (
                row["straggler_reason"],
                (f"live MCP loaded {verification['loaded_sha']} instead of intended {verification['intended_sha']}: "
                 f"{verification['reason']}" if verification is not None and consumer.get("endpoint") else
                 "required daemon restart could not be requested"))))
        rows.append(row)



def annotate_distribution_target_classes(rows, planned):
    """Attach selection classes and count them across the reported surfaces."""
    classes = {}
    for python, item, _install, status, error in planned:
        classes[python] = ("classification_refused" if error else status if isinstance(status, str)
                           else item.get("selection_class") if item.get("selection_class")
                           else "development_venv" if status is True and item.get("kind") == "venv"
                           else "user_site" if item.get("kind") != "venv" else "consumer_venv")
    counts = {}
    for row in rows:
        label = classes.get(row["surface"], row["kind"])
        row["classification"] = label
        counts[label] = counts.get(label, 0) + 1
    return counts


def distribution_running_source_drift(target):
    """Report when the running source differs from the deployed green release."""
    running_sha = (release.served_sha() or {}).get("sha")
    green_version = target.get("green_version", target["version"]) if target else None
    green_sha = target.get("green_sha", target["sha"]) if target else None
    if target and (SPENDGUARD_WRITER_VERSION != green_version or
                   (running_sha and running_sha != green_sha)):
        return {"running": {"version": SPENDGUARD_WRITER_VERSION, "sha": running_sha},
                "target": {"version": green_version, "sha": green_sha},
                "promote_command": DISTRIBUTION_PROMOTE_RUNNING_COMMAND}
    return None


def distribute_fleet(*, check=False, roots=None, dry_run=False, settings=None, version=None):
    """Idempotent scheduler/library entry. Missing proof is unreviewed; provable non-convergence is a named straggler; only those two fail the run."""
    host_pip_prefix, host_pip_error = distribution_host_pip_capability()
    if host_pip_error:
        failure = {"surface": "host-pip", "unprovidable_requirements": [], "error": host_pip_error}
        host_rows = [distribution_surface_row("host-pip", "enumeration", reason=host_pip_error)]
        host_summary, host_exit_code = summarize_distribution_rollout(host_rows, [], None)
        return {"target": None, "running_source_drift": None, "check": check, "dry_run": dry_run,
                "surfaces": host_rows,
                "preflight": {"evaluated": False, "passed": False, "failures": [failure], "reason": host_pip_error},
                "manifest_cache": None, "enumeration": {"audit_pruned_at_depth": []},
                "summary": host_summary,
                "exit_code": host_exit_code}
    if not check and not dry_run:
        from .host_scheduler_boundary import require_host_installation_consistency
        require_host_installation_consistency(sys.executable)
    pending_restores = review_distribution_pending_restores(resume=not check and not dry_run)
    retirement_candidates = sweep_distribution_interpreter_retirements(pending_restores)
    if not check and not dry_run and not pending_restores:
        try:
            for consumer in fleet.running_consumers(prune=True):
                if consumer.get("classification") == "UNREVIEWED":
                    pending_restores.append(distribution_surface_row("fleet-preflight", "enumeration",
                                                                      reason=consumer.get("error")))
        except Exception as exc:
            pending_restores.append(distribution_surface_row("fleet-preflight", "enumeration", reason=str(exc)))
    if not check and not dry_run and pending_restores:
        pending_summary, pending_exit_code = summarize_distribution_rollout(pending_restores, [], None)
        return {"target": None, "running_source_drift": None, "check": check, "dry_run": dry_run, "surfaces": pending_restores,
                "manifest_cache": None, "enumeration": {"audit_pruned_at_depth": []},
                "summary": pending_summary, "exit_code": pending_exit_code}
    rows = pending_restores
    target = None
    audit_pruning = []
    manifest_cache = None
    audit_settings = None
    reached_attestation = False
    preflight = {"evaluated": False, "passed": False, "failures": []}
    pip_failures = {}
    planned = []
    try:
        target = DistributionRunWheelTarget(resolve_distribution_target(version=version))
        policy = distribution_policy()
        audit_settings = config.consumer_audit_settings() if settings is None else settings
        service_declarations = distribution_service_declarations()
        def inspect_allowed(venv):
            return distribution_consumer_inspection_allowed(venv, service_declarations)
        try:
            audit = consumer_audit.audit_consumer_workspaces(target["sha"], roots=roots, auto_arm=False,
                                                             dry_run=True, settings=audit_settings,
                                                             inspect_allowed=inspect_allowed)
        except Exception as exc:
            rows.append(distribution_surface_row("consumer-audit", "enumeration", reason=str(exc)))
            audit = {"consumers": [], "pruned_at_depth": []}
        inventory, manifest_cache = discover_distribution_inventory(check, roots, audit_settings, rows)
        interpreters = {str(Path(item["python"]).absolute()): item for item in inventory["interpreters"]}
        interpreter_identities = {setup.classify_distribution_interpreter_structure(
            item["python"], item.get("venv"))["python"] for item in inventory["interpreters"]}
        for consumer in audit["consumers"]:
            if consumer.get("final_verdict") == consumer_audit.CONSUMER_AUDIT_EXEMPT:
                continue
            if consumer.get("python"):
                classified = setup.classify_distribution_interpreter_structure(consumer["python"], consumer.get("venv"))
                if classified["python"] not in interpreter_identities:
                    interpreters[classified["python"]] = classified
                    interpreter_identities.add(classified["python"])
            else:
                rows.append(distribution_surface_row(consumer["repo"], "api", reason=consumer.get("hint") or "no interpreter"))
        for gap in inventory["gaps"]:
            gap_reason = gap["reason"]
            if gap.get("interpreter_absent"):
                gap_reason = (f"{gap_reason}; "
                              f"{consumer_audit.CONSUMER_AUDIT_ROLL_OUT_CLASS_MOVE_PATHS['retired_gone']}")
            rows.append(distribution_surface_row(
                gap["surface"], "enumeration", reason=gap_reason,
                **({"interpreter_absent": True} if gap.get("interpreter_absent") else {})))
        # Shared discovery walks beyond audit's workspace depth and names any real gaps.
        audit_pruning = audit["pruned_at_depth"]
        checkout = None
        checkout_error = None
        wheel_error = None
        selected_wheel = None
        if not check and not dry_run:
            try:
                checkout = prepare_distribution_checkout(target, policy)
                selected_wheel = ensure_distribution_wheel(target, checkout, policy)
            except Exception as exc:
                checkout_error = str(exc)
                wheel_error = f"wheel unavailable: {exc}"

        planned = plan_distribution_interpreter_sources(interpreters, policy, target)

        try:
            host_row = attest_distribution_host(target, policy)
        except Exception as exc:
            host_row = distribution_surface_row("host", "host", reason=str(exc))
        user_site_plans = {}
        user_site_errors = {}
        for python, item, _install, _dev_status, _classification_error in planned:
            if item.get("kind") == "venv" or _dev_status in (
                    "temporary_root", "scratchpad", "linked_worktree", "development_checkout"):
                # An excluded interpreter claims no user site; the installable ones sharing it do.
                continue
            try:
                paths = distribution_user_site.probe_distribution_user_site(python, policy["probe_timeout_s"])
                paths["site"] = str(Path(paths["site"]).resolve())
                with DISTRIBUTION_USER_SITE_LOCKS_GUARD:
                    DISTRIBUTION_USER_SITE_LOCKS.setdefault(paths["site"], threading.Lock())
                paths["artifacts"] = distribution_user_site.recorded_distribution_user_artifacts(paths["site"])
                user_site_plans[python] = paths
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                user_site_errors[python] = f"user-site inspection failed: {exc}"
        planned = [(python, item, install, dev_status, user_site_errors.get(python) or error)
                   for python, item, install, dev_status, error in planned]
        install_results = {}
        wheel_candidates, editable_candidates = select_distribution_install_candidates(planned)
        editable_results = {}
        candidate_sites = {}
        selected_wheel, preflight = evaluate_distribution_preflight(
            selected_wheel, check, dry_run, target, policy, wheel_candidates,
            editable_candidates, checkout, user_site_plans, host_pip_prefix, candidate_sites)
        unproved = distribution_unproved_target_identities(planned, user_site_plans, candidate_sites, policy)
        unproved = [entry for entry in unproved if not (
            entry[2] == "development checkout excluded from installation" and
            distribution_consumer_restart_refusal({"python_executable": entry[0]}, {}, {}, target, host_row) is None)]
        unproved_classifications = tuple(unproved)
        mark_distribution_unproved_candidate_targets(wheel_candidates, editable_candidates, user_site_plans, candidate_sites, unproved)
        # Every mode computes the same holds. A read-only run lists refusals in its preflight
        # section and refuses nothing, so its rows keep their observed reasons; a failed import of
        # the staged runtime is itself an observation, so every mode reports it on the row.
        unimportable = {failure["surface"] for failure in preflight["failures"] if failure.get("unimportable_runtime")}
        blocked = prepare_distribution_preflight_refusal(
            preflight, wheel_candidates, editable_candidates, install_results, editable_results,
            [] if check or dry_run else rows, user_site_plans, candidate_sites, unproved)
        if check or dry_run:
            blocked = {python: block for python, block in blocked.items()
                       if block[0] == DISTRIBUTION_PREFLIGHT_HELD_ACTION or python in unimportable}
        # Each interpreter needs its own dependency proof, even when it shares a user site.
        planned = deduplicate_distribution_user_site_targets(
            planned, user_site_plans, distribution_runtime_order(preflight))
        install_wheels, install_editables = select_distribution_install_candidates(planned)
        if distribution_preflight_allows_install(check, dry_run, checkout, False):
            install_distribution_target_groups(install_wheels, install_editables, wheel_error, blocked, candidate_sites, user_site_plans, policy, target, selected_wheel, checkout, install_results, editable_results, pip_failures)

        preserve_distribution_wheel_failure(wheel_error, wheel_candidates, install_results)

        append_distribution_interpreter_rows(planned, check, dry_run, checkout, editable_results,
                                             user_site_plans, install_results, wheel_error, checkout_error,
                                             policy, target, rows)
        annotate_distribution_undetermined_target_rows(rows, unproved_classifications)
        annotate_distribution_preflight_rows(rows, pip_failures, preflight, blocked,
                                             wheel_candidates, editable_candidates, user_site_plans)
        interpreter_rows = {row["surface"]: row for row in rows if row["surface"] in interpreters}
        target_sites = {python: (candidate_sites.get(python) if item.get("venv")
                                 else user_site_plans.get(python, {}).get("site"))
                        for python, item, _install, _status, _error in planned}
        # Retain audit arming rather than growing a parallel workspace policy.
        if not check and not dry_run:
            try:
                consumer_audit.audit_consumer_workspaces(target["sha"], roots=roots, auto_arm=True,
                                                          dry_run=False, settings=audit_settings,
                                                          inspect_allowed=inspect_allowed,
                                                          arm_allowed=lambda venv: distribution_contain_consumer_arm_refusal(
                                                              venv, target, policy, rows, interpreter_rows, target_sites))
            except Exception as exc:
                rows.append(distribution_surface_row("consumer-arming", "gate", reason=f"{type(exc).__name__}: {exc}"))
        refresh_distribution_interpreter_probes_after_audit(interpreter_rows, policy, target)
        for surface, proof in (("api-inventory", attest_distribution_api_consumers),
                               ("mcp-daemon", attest_distribution_daemons)):
            try:
                restart_refusal = (None if check or dry_run else
                                   lambda consumer: distribution_consumer_restart_refusal(consumer, interpreter_rows, target_sites, target, host_row))
                rows.extend(proof(target, check=check, dry_run=dry_run, settings=policy,
                                  restart_refusal=restart_refusal))
            except Exception as exc:
                rows.append(distribution_surface_row(getattr(exc, "surface", surface), "enumeration", reason=str(exc)))
        rows.append(host_row)
        reached_attestation = True
    except Exception as exc:
        rows.append(distribution_surface_row("distribution", "attestation", reason=f"proof unavailable: {type(exc).__name__}: {exc}"))
    try:
        retired_dead = fleet.fleet_retired_identity_count(fleet._INTERPRETER_REGISTRATION_TABLE)
    except Exception as exc:
        retired_dead = None
        rows.append(distribution_surface_row("retirement-audit", "enumeration", reason=str(exc)))
    pruned = 0
    if reached_attestation and not check and not dry_run:
        # --check and --dry-run stay read-only.
        pruned, manifest_cache = refresh_distribution_inventories_after_apply(rows, roots, audit_settings)
    summary, exit_code = summarize_distribution_rollout(rows, planned, retired_dead)
    summary["absent_registrations_pruned"] = pruned
    running_source_drift = distribution_running_source_drift(target)
    public_target = dict(target) if target else target
    return {"target": public_target, "running_source_drift": running_source_drift, "check": check, "dry_run": dry_run, "surfaces": rows,
            "manifest_cache": manifest_cache,
            "preflight": preflight,
            "would_retire": retirement_candidates if dry_run else [],
            "enumeration": {"audit_pruned_at_depth": audit_pruning},
            "summary": summary,
            "exit_code": exit_code}


def render_distribution_table(result):
    fields = ("surface", "kind", "import_path", "version", "on_version", "healthy", "fd_ok", "action_taken", "straggler_reason")
    cache = result.get("manifest_cache")
    lines = (["manifest/cache {}writer-version={} timestamp={} authoritative={}{}".format(
        f"{cache['outcome']} " if cache.get("outcome") else "",
        cache.get("writer_version"), cache.get("timestamp"), cache.get("authoritative"),
        f" reason={cache.get('reason')}" if cache.get("reason") else "")] if cache else [])
    drift = result.get("running_source_drift")
    drift_line = None
    if drift:
        running, target = drift["running"], drift["target"]
        drift_line = (f"running {running['version']} ({running['sha'] or 'unknown commit'}); "
                      f"target {target['version']} ({target['sha']}); promote: {drift['promote_command']}")
        lines.insert(0, drift_line)
    preflight = result.get("preflight")
    if preflight is not None:
        status = ("passed" if preflight.get("passed") else "failed") if preflight.get("evaluated") else "not evaluated"
        lines.append(f"preflight: {status}" + (f" — {preflight['reason']}" if preflight.get("reason") else ""))
        for surface in preflight.get("surfaces", []):
            if surface.get("status") or surface.get("method"):
                lines.append(f"  {surface['surface']}: preflight: {surface.get('status', surface.get('method'))}" +
                             (f" — {surface['error']}" if surface.get("error") else ""))
        for failure in preflight.get("failures", []):
            lines.append(f"  {failure['surface']}: {failure.get('error', 'resolution failed')}")
    lines.append(" | ".join(fields))
    lines.extend(" | ".join(str(row.get(field, (row.get("probe") or {}).get(field))) for field in fields)
                 for row in result["surfaces"])
    for row in result["surfaces"]:
        if row.get("quarantine_plan"):
            lines.extend(f"  would quarantine: {path}" for path in row["quarantine_plan"])
    lines.extend(f"  would retire: {path}" for path in result.get("would_retire", ()))
    if drift_line:
        lines.append(drift_line)
    lines.append(json.dumps({"summary": result["summary"], "target_version": (result.get("target") or {}).get("version"),
                             "exit_code": result["exit_code"]}, sort_keys=True))
    return "\n".join(lines)


def parse_distribution_cli_arguments(argv=None):
    """Share the command grammar with startup's verify-only dispatch."""
    parser = argparse.ArgumentParser(prog="spendguard distribute")
    add_registered_cli_argument(parser, 'distribute/distribution.parse_distribution_cli_arguments/parser/--check')
    add_registered_cli_argument(parser, 'distribute/distribution.parse_distribution_cli_arguments/parser/--json')
    add_registered_cli_argument(parser, 'distribute/distribution.parse_distribution_cli_arguments/parser/--roots')
    add_registered_cli_argument(parser, 'distribute/distribution.parse_distribution_cli_arguments/parser/--dry-run')
    add_registered_cli_argument(parser, 'distribute/distribution.parse_distribution_cli_arguments/parser/--version')
    return parser.parse_args(argv)


def distribute_command(argv=None):
    args = parse_distribution_cli_arguments(argv)
    if args.json:
        from ..interface import route_capability_thread_streams
        with route_capability_thread_streams(sys.stderr, None):
            result = distribute_fleet(check=args.check, roots=args.roots, dry_run=args.dry_run, version=args.version)
    else:
        result = distribute_fleet(check=args.check, roots=args.roots, dry_run=args.dry_run, version=args.version)
    print(json.dumps(result, indent=2, sort_keys=True) if args.json else render_distribution_table(result))
    return result["exit_code"]


_platform_accessors.set_mark_distribution_ephemeral_dir_resolver(
    lambda *args, **kwargs: mark_distribution_ephemeral_dir(*args, **kwargs)
)


from . import platform_accessors as _distribution_platform_accessors

_distribution_platform_accessors.set_distribution_probe_environment_resolver(distribution_probe_environment)
_distribution_platform_accessors.set_distribution_config_value_resolver(distribution_config_value)
_distribution_platform_accessors.set_review_distribution_pending_restores_resolver(review_distribution_pending_restores)


# A release is measured on fresh environments, one for each edge of the declared Python range.
ACCEPTANCE_WHEEL_EXTRAS = "[all]"
ACCEPTANCE_PYTHON_PROGRAM_PATTERN = "python3.*"
ACCEPTANCE_PROBE_TIMEOUT_S = 30.0


def read_python_version(program):
    """`major.minor.micro` of a Python program, or None when it does not run."""
    try:
        completed = subprocess.run([str(program), "-I", "-c", "import platform; print(platform.python_version())"],
                                   capture_output=True, text=True, timeout=ACCEPTANCE_PROBE_TIMEOUT_S, check=True)
    except (OSError, subprocess.SubprocessError):
        return None
    return completed.stdout.strip()


def discover_acceptance_pythons(requires_python):
    """The oldest and newest Python on this host that the declared range supports: {edge: {program, version}}."""
    programs = {program for folder in os.get_exec_path() if Path(folder).is_dir()
                for program in Path(folder).glob(ACCEPTANCE_PYTHON_PROGRAM_PATTERN)
                if program.name.removeprefix("python3.").isdecimal() and os.access(program, os.X_OK)}
    supported = {}
    for program in sorted({*programs, Path(sys.executable)}, key=str):
        version = read_python_version(program)
        if version and setup.distribution_packaging_evaluate("satisfies", [[f"python{requires_python}", version]])[0]:
            supported.setdefault(tuple(int(part) for part in version.split(".")[:2]),
                                 {"program": str(program), "version": version})
    if not supported:
        return {}
    edges = {"oldest": supported[min(supported)]}
    if len(supported) > 1:
        edges["newest"] = supported[max(supported)]
    return edges


def prepare_acceptance_environment(python, wheel, folder):
    """Create a fresh environment for one Python and install the built wheel in it."""
    from .distribution_user_site import distribution_clean_environment
    timeout = distribution_policy()["install_timeout_s"]
    program = folder / ("Scripts" if os.name == "nt" else "bin") / "python"
    for command in ([python["program"], "-I", "-m", "venv", str(folder)],
                    [str(program), "-I", "-m", "pip", "install", "--disable-pip-version-check", "--no-input",
                     str(wheel) + ACCEPTANCE_WHEEL_EXTRAS]):
        completed = subprocess.run(command, capture_output=True, text=True, timeout=timeout, check=False,
                                   env=distribution_clean_environment(), stdin=subprocess.DEVNULL)
        if completed.returncode:
            raise RuntimeError((completed.stderr or completed.stdout).strip())
    return str(program)


def retire_acceptance_environment(program):
    """Forget a fresh environment's own registration once its folder is gone, so no rollout waits for it."""
    return fleet.deregister_interpreter(program)


RELEASE_ACCEPTANCE_DIRECTORY = "release_acceptance"
RELEASE_ACCEPTANCE_RECORD_SUFFIX = ".json"
RELEASE_ACCEPTANCE_BEFORE_PUBLISH = "before_publish"
RELEASE_ACCEPTANCE_AFTER_DEPLOY = "after_deploy"
RELEASE_ACCEPTANCE_LATEST_RECORD = "latest.json"


def release_acceptance_record_directory(commit):
    """The durable folder holding one record per wheel accepted (or refused) for `commit`."""
    from ..store.configuration import active_spendguard_home
    return active_spendguard_home() / RELEASE_ACCEPTANCE_DIRECTORY / commit


def release_acceptance_state(commit):
    """What the recorded acceptance run says about `commit`: missing, unreadable, not_accepted_before_publish,
    awaiting_after_deploy, not_accepted or accepted. Reads recorded verdicts only; it judges nothing itself."""
    if not commit:
        return {"state": "missing", "detail": "no commit to look up", "record": None}
    path = release_acceptance_record_directory(commit) / RELEASE_ACCEPTANCE_LATEST_RECORD
    if not path.is_file():
        return {"state": "missing", "detail": f"no release acceptance record for {commit}", "record": None}
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
        verdicts = record["verdicts"]
    except (OSError, ValueError, KeyError, TypeError) as error:
        return {"state": "unreadable", "detail": f"{type(error).__name__}: {error}", "record": str(path)}
    before = verdicts.get(RELEASE_ACCEPTANCE_BEFORE_PUBLISH) or {"accepted": False, "gaps": []}
    after = verdicts.get(RELEASE_ACCEPTANCE_AFTER_DEPLOY)
    if not before["accepted"]:
        state, gaps = "not_accepted_before_publish", before["gaps"]
    elif after is None:
        state, gaps = "awaiting_after_deploy", []
    else:
        state, gaps = ("accepted", []) if after["accepted"] else ("not_accepted", after["gaps"])
    detail = "; ".join(f"{gap['name']}: {gap['state']}" for gap in gaps) or state.replace("_", " ")
    return {"state": state, "detail": detail, "record": record.get("record", str(path))}



ACCEPTANCE_RESULT_PREFIX = "spendguard-acceptance-result: "
ACCEPTANCE_ENVIRONMENT_PREFIX = "spendguard-acceptance-"
ACCEPTANCE_CONTENT_DIGEST_FILE_CHARACTERS = 16
ACCEPTANCE_TAG_MESSAGE_SUFFIX = ".tag-message.txt"
ACCEPTANCE_PRICE_TOKENS_PER_MILLION = 1_000_000
ACCEPTANCE_RUNNING_EDGE = "running"
# Runs under the fresh environment's own Python in isolated mode (-I), so neither the source tree nor the caller's
# Python settings can stand in for the installed wheel. A capability the wheel lacks is reported, never guessed.
ACCEPTANCE_WORKER_SOURCE = """
import importlib, json, pathlib, sys, traceback
request = json.loads(sys.stdin.read())
def find(reference):
    module, _, name = reference.partition(":")
    try:
        return getattr(importlib.import_module(module), name, None)
    except ModuleNotFoundError as error:
        if error.name and (module + ".").startswith(error.name + "."):
            return None
        raise
def perform():
    import spendguard
    spendguard.require()
    location, prefix = pathlib.Path(spendguard.__file__).resolve(), pathlib.Path(sys.prefix).resolve()
    if not location.is_relative_to(prefix):
        return {"state": "failed", "detail": "the package was not imported from the fresh environment"}
    needed = request["requires"]
    if needed and find(needed["reference"]) is None:
        return {"state": "not_evaluated", "detail": "the wheel lacks " + needed["capability"], "missing_capability": needed["reference"]}
    performer = find(request["performer"])
    if performer is None:
        return {"state": "not_evaluated", "detail": "the wheel lacks the check itself", "missing_capability": request["performer"]}
    return performer({**request, "uses": {name: find(reference) for name, reference in request["uses"].items()}})
try:
    result = perform()
except BaseException as error:
    result = {"state": "failed", "detail": type(error).__name__ + ": " + str(error), "evidence": traceback.format_exc()}
print("\\n" + request["result_prefix"] + json.dumps(result, default=str), flush=True)
"""


def _acceptance_git_output(repo_root, *arguments):
    return subprocess.run(["git", "-C", str(repo_root), *arguments], capture_output=True, text=True,
                          check=True).stdout


def acceptance_host_facts(pythons):
    """Python versions and each plan lane's vendor program version on this host."""
    from .distribution import ACCEPTANCE_PROBE_TIMEOUT_S
    from . import route_lane_cli_presence
    from ..store.reference_data import all_lanes, lane_spec
    programs = {}
    for lane in sorted(all_lanes()):
        try:
            has_program, program = route_lane_cli_presence(lane_spec(lane))
            if not has_program:
                programs[lane] = "no vendor program (keyed endpoint)"
                continue
            reported = subprocess.run([str(program), "--version"], capture_output=True, text=True,
                                      timeout=ACCEPTANCE_PROBE_TIMEOUT_S, check=True, stdin=subprocess.DEVNULL)
            programs[lane] = (reported.stdout or reported.stderr).strip()
        except Exception as error:
            programs[lane] = f"unknown ({type(error).__name__})"
    return {"platform": host_platform.platform(), "vendor_programs": programs,
            "pythons": {edge: python["version"] for edge, python in pythons.items()}}


def estimate_acceptance_row(row, promise):
    """Keep estimated plan value separate from estimated metered billing using input/output prices."""
    from spendguard.analyze.measurement.reliability import (acceptance_answer_prompt_maximum, acceptance_cutoff_prompts,
                                                           acceptance_metered_target,
                                                           acceptance_metered_model_choice, acceptance_model_output_bound,
                                                           _metered_target)
    from ..store.reference_data import lane_spec, realtime_cost, route_lane_base
    from spendguard.generate.execution.execution_accessors import PROVIDERS
    from spendguard.generate.execution import acceptance_lane_served_model
    from ..store.reference_data.model_catalog import context_window, model_record, published_ceiling
    calls = promise.estimate["calls"]
    tokens_in, tokens_out = (calls * promise.estimate[side] for side in ("input_tokens", "output_tokens"))
    estimate = {"id": row["id"], "calls": calls, "input_tokens": tokens_in, "output_tokens": tokens_out,
                "seconds": promise.estimate["seconds"], "plan_usd": None, "metered_usd": None,
                "max_metered_usd": None, "max_input_tokens": None, "max_output_tokens": None,
                "output_bound_kind": None, "output_declaration_reason": None, "paid_call_bounds": [],
                "note": "", "runnable": True, "unavailable_reason": None}
    if not calls:
        return {**estimate, "note": "no model call"}
    on_lane = row["route_kind"] in ("plan_lane", "agentic_plan_lane")
    replacement_reason = None
    if on_lane:
        provider, model = lane_spec(row["route"])["provider"], route_lane_base(row["route"])
        configured_model = model
    elif row["route_kind"] == "metered_provider":
        provider = row["route"]
        configured_model = _metered_target(provider)
        model, replacement_reason = acceptance_metered_model_choice(provider, configured_model)
    else:
        provider, model = acceptance_metered_target() or (None, None)
        configured_model = _metered_target(provider) if provider else None
        model, replacement_reason = acceptance_metered_model_choice(provider, configured_model) if model else (None, None)
    unavailable = None
    if on_lane:
        if row["route"] in config.shed_lanes():
            unavailable = "protected plan lane"
        elif not model:
            unavailable = "no configured model on this lane"
        else:
            model, replacement_reason = acceptance_lane_served_model(provider, model, row["route"])
            if not model:
                unavailable = "unserved model on this lane"
    elif row["route_kind"] == "metered_provider" and not config.api_key(PROVIDERS[provider]["key_env"]):
        unavailable = f"missing key ({PROVIDERS[provider]['key_env']})"
    elif not model:
        unavailable = "no keyed metered target"
    estimate.update(runnable=unavailable is None, unavailable_reason=unavailable)
    if not on_lane and model:
        from ..store.configuration import declared_setting_value
        from ..store.configuration.config_schema import (RELEASE_ACCEPTANCE_EXPECTED_OUTPUT_BASIS,
                                                         RELEASE_ACCEPTANCE_EXPECTED_OUTPUT_TOKENS_DEFAULT)
        reasoning = (model_record(model) or {}).get("reasoning") or {}
        declared = reasoning.get("acceptance_output_tokens")
        if not isinstance(declared, int) or isinstance(declared, bool) or declared <= 0:
            declared = int(declared_setting_value("release_acceptance", "expected_output_tokens"))
            basis = (RELEASE_ACCEPTANCE_EXPECTED_OUTPUT_BASIS if declared == RELEASE_ACCEPTANCE_EXPECTED_OUTPUT_TOKENS_DEFAULT
                     else f"release_acceptance.expected_output_tokens override ({declared} output tokens); "
                          f"reference basis: {RELEASE_ACCEPTANCE_EXPECTED_OUTPUT_BASIS}")
        else:
            basis = reasoning.get("acceptance_output_basis") or f"model declaration ({declared} output tokens)"
        expected_each = max(promise.estimate["output_tokens"], declared)
        tokens_out = calls * expected_each
        estimate.update(output_tokens=tokens_out,
                        output_declaration_reason=(f"promise estimate ({promise.estimate['output_tokens']} output tokens)"
                                                   if expected_each == promise.estimate["output_tokens"] else basis))
    note = replacement_reason or ""
    try:
        price = realtime_cost(f"{provider}:{model}", tokens_in, tokens_out) if model else None
    except Exception:
        price = None
    if price is None:
        try:
            price = _conservative_acceptance_catalog_value(provider, tokens_in, tokens_out)
        except ValueError as error:
            return {**estimate, "note": f"{provider}:{model} has no priced catalog fallback: {error}"}
        note = f"{note}; {provider}:{model} unpriced; conservative catalog maximum estimate" if note else f"{provider}:{model} unpriced; conservative catalog maximum estimate"
    estimate.update(model=f"{provider}:{model}" if model else None,
                    **{"plan_usd" if on_lane else "metered_usd": price}, note=note)
    if on_lane:
        estimate.update(requested_model=f"{provider}:{configured_model}" if configured_model else None,
                        used_model=f"{provider}:{model}" if model else None)
    if not on_lane:
        estimate.update(configured_model=f"{provider}:{configured_model}" if configured_model else None,
                        model_replacement_reason=replacement_reason)
    if on_lane:
        return estimate
    if model is None:
        return {**estimate, "note": "no keyed metered target in this environment; catalog maximum unknown"}
    bound, kind = acceptance_model_output_bound(model, provider)
    if bound is None:
        return {**estimate, "output_bound_kind": kind,
                "note": f"{provider}:{model} has no catalog output bound; metered row cannot start"}
    if row["promise"] == ACCEPTANCE_ROUTE_ANSWERS_PROMISE_ID:
        prompts = (acceptance_answer_prompt_maximum(),)
    elif row["promise"] == ACCEPTANCE_CUTOFF_PROMISE_ID:
        prompts = acceptance_cutoff_prompts(promise.arguments["paragraphs"])
    else:
        return {**estimate, "note": f"{provider}:{model} has no declared metered prompts; metered row cannot start"}
    if len(prompts) != calls:
        return {**estimate, "note": f"{provider}:{model} prompt/call count differs; metered row cannot start"}
    input_bounds = [len(prompt.encode("utf-8")) + ACCEPTANCE_METERED_MESSAGE_FRAMING_TOKENS for prompt in prompts]
    limits = [bound] * calls
    if row["promise"] == ACCEPTANCE_CUTOFF_PROMISE_ID:
        limits[0] = min(promise.arguments["output_tokens"], published_ceiling(model) or context_window(model)
                        or promise.arguments["output_tokens"])
    from ..store.reference_data import route_price_unknown_error
    priced_bounds = []
    for input_count, output in zip(input_bounds, limits, strict=True):
        try:
            cost = realtime_cost(f"{provider}:{model}", input_count, output)
            priced_bounds.append((cost, None))
        except route_price_unknown_error:
            cost = _conservative_acceptance_catalog_value(provider, input_count, output)
            priced_bounds.append((cost, "estimated price from the highest provider catalog rates; add a sourced price fact"))
    bounds = [cost for cost, _ in priced_bounds]
    rate_basis = next((basis for _, basis in priced_bounds if basis), None)
    if any(bound is None or bound < 0 for bound in bounds):
        return {**estimate, "note": f"{provider}:{model} has no priced catalog bound; metered row cannot start"}
    estimated_bound_note = kind if kind not in ("vendor_default", "published_ceiling", "context_window") else None
    return {**estimate, "max_metered_usd": sum(bounds), "max_input_tokens": max(input_bounds),
            "max_output_tokens": bound, "output_bound_kind": kind, "paid_call_bounds": bounds,
            "note": "; ".join(part for part in (note, estimated_bound_note, rate_basis) if part)}


def _conservative_acceptance_catalog_value(provider, tokens_in, tokens_out):
    """Estimate an unpriced route from its provider's highest published input and output rates."""
    from spendguard.store.reference_data.model_catalog import all_records
    records = tuple(all_records().values())
    pairs = _acceptance_catalog_price_pairs(record for record in records if record.get("provider") == provider)
    if not pairs:
        pairs = _acceptance_catalog_price_pairs(records)
    if not pairs:
        raise ValueError("no conservative plan value can be derived from the catalog")
    return (tokens_in * max(pair[0] for pair in pairs) + tokens_out * max(pair[1] for pair in pairs)) / ACCEPTANCE_PRICE_TOKENS_PER_MILLION


def _acceptance_catalog_price_pairs(records):
    prices = (record.get("price") or {} for record in records)
    return tuple((price["in_"], price["out"]) for price in prices
                 if price.get("in_") is not None and price.get("out") is not None)


def schedule_acceptance_rows(rows, promises):
    """Split rows into one chain for each route, which run in parallel, and the exclusive rows, which run last and alone."""
    chains, exclusive = {}, []
    for row in rows:
        chain = (row["route_kind"].removeprefix("agentic_"), row["route"])
        (exclusive if promises[row["promise"]].exclusive else chains.setdefault(chain, [])).append(row)
    return list(chains.values()), exclusive


def _estimate_acceptance_row_or_gap(row, promise):
    try:
        return estimate_acceptance_row(row, promise)
    except Exception as error:
        calls = promise.estimate["calls"]
        return {"id": row["id"], "calls": calls,
                "input_tokens": calls * promise.estimate["input_tokens"],
                "output_tokens": calls * promise.estimate["output_tokens"],
                "seconds": promise.estimate["seconds"], "plan_usd": None, "metered_usd": None,
                "max_metered_usd": None, "max_input_tokens": None, "max_output_tokens": None,
                "paid_call_bounds": [],
                "note": f"pricing failed for this row: {type(error).__name__}: {error}"}


def _acceptance_expected_wall_seconds(rows, promises):
    chains, exclusive = schedule_acceptance_rows(rows, promises)
    chain_seconds = [sum(promises[row["promise"]].estimate["seconds"] for row in chain) for chain in chains]
    return max(chain_seconds, default=0) + sum(promises[row["promise"]].estimate["seconds"] for row in exclusive)


def estimate_release_acceptance(rows, promises):
    """Calls, tokens, price and wall time of a run; prices that are unknown are counted, never read as zero."""
    estimates = [_estimate_acceptance_row_or_gap(row, promises[row["promise"]]) for row in rows]
    totals = {key: sum(estimate[key] for estimate in estimates) for key in ("calls", "input_tokens", "output_tokens")}
    for key in ("plan_usd", "metered_usd", "max_metered_usd"):
        known = [estimate[key] for estimate in estimates if estimate[key] is not None]
        totals[key] = sum(known) if known else None
    totals["known_max_metered_usd"] = totals["max_metered_usd"]
    if any(estimate["max_metered_usd"] is None for row, estimate in zip(rows, estimates, strict=True)
           if row["route_kind"] in ("metered_provider", "metered_api") and estimate["calls"]):
        totals["max_metered_usd"] = None
    paid = [estimate for estimate in estimates if estimate["calls"]]
    return {"rows": estimates, **totals,
            "unpriced_rows": [estimate["id"] for estimate in paid
                              if estimate["plan_usd"] is None and estimate["metered_usd"] is None],
            "expected_wall_seconds": _acceptance_expected_wall_seconds(rows, promises)}


def run_acceptance_check(row, promise, program, folder, *, record_directory=None, measured_lines_per_second=None,
                         measured_tokens_per_line=None, measured_model=None):
    """Measure one row in its own process under the fresh environment, bounded by the declared check time."""
    from .distribution_user_site import distribution_clean_environment
    folder.mkdir()
    arguments = {**promise.arguments}
    if measured_lines_per_second is not None:
        arguments["measured_lines_per_second"] = measured_lines_per_second
        arguments["measured_tokens_per_line"] = measured_tokens_per_line
        arguments["measured_model"] = measured_model
    request = {**row, "performer": promise.performer, "requires": promise.requires, "uses": promise.uses,
               "arguments": arguments, "workdir": str(folder), "result_prefix": ACCEPTANCE_RESULT_PREFIX,
               "record_directory": str(record_directory) if record_directory else None}
    process = subprocess.Popen([program, "-I", "-c", ACCEPTANCE_WORKER_SOURCE], cwd=folder, text=True,
                               env=distribution_clean_environment(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, start_new_session=True)
    try:
        output, errors = process.communicate(json.dumps(request), timeout=promise.check_timeout_s)
    except subprocess.TimeoutExpired:
        from ..manage.token_operations import signal_owned_process_group
        signal_owned_process_group(process.pid, signal.SIGKILL)
        process.communicate()
        return {"state": ACCEPTANCE_FAILED, "detail": f"no result within {promise.check_timeout_s} s"}
    reported = [line.removeprefix(ACCEPTANCE_RESULT_PREFIX) for line in output.splitlines()
                if line.startswith(ACCEPTANCE_RESULT_PREFIX)]
    if not reported:
        return {"state": ACCEPTANCE_FAILED, "detail": f"the check exited {process.returncode} without a result",
                "evidence": errors}
    return json.loads(reported[-1])


def perform_acceptance_row(row, promise, programs, root, version, *, record_directory=None, prior_results=None):
    """Measure one row and time it; whatever goes wrong becomes that row's result and stops no other row."""
    started = time.monotonic()
    try:
        if promise.phase == RELEASE_ACCEPTANCE_AFTER_DEPLOY:
            # The one check of the deployed release runs in this process: it acts on this host's own installation.
            result = check_fleet_is_converged({**row, "arguments": promise.arguments, "version": version})
        elif isinstance(programs.get(row["python_edge"]), str):
            from spendguard.analyze.measurement.reliability import acceptance_long_call_wording_identity
            earlier = (prior_results or {}).get(row["id"], {}).get("evidence") or {}
            sections, duration = earlier.get("lines_requested"), earlier.get("elapsed_s")
            same_wording = earlier.get("long_call_wording_identity") == acceptance_long_call_wording_identity()
            measured_rate = (sections / duration if same_wording and isinstance(sections, int)
                             and isinstance(duration, (int, float)) and duration > 0 else None)
            measured_tokens_per_line = (earlier["out_tok"] / sections if measured_rate and
                                        isinstance(earlier.get("out_tok"), (int, float)) and earlier["out_tok"] > 0 else None)
            measured_model = earlier.get("model") or earlier.get("used_model") if same_wording else None
            folder = root / hashlib.sha256(row["id"].encode()).hexdigest()
            if record_directory is None and measured_rate is None:
                result = run_acceptance_check(row, promise, programs[row["python_edge"]], folder)
            else:
                result = run_acceptance_check(row, promise, programs[row["python_edge"]], folder,
                                              record_directory=record_directory,
                                              measured_lines_per_second=measured_rate,
                                              measured_tokens_per_line=measured_tokens_per_line,
                                              measured_model=measured_model)
        else:
            result = programs.get(row["python_edge"]) or {
                "state": ACCEPTANCE_NOT_EVALUATED, "detail": "this host has only one supported Python version"}
        if not isinstance(result, dict) or result.get("state") not in ACCEPTANCE_STATUSES:
            result = {"state": ACCEPTANCE_FAILED, "detail": f"the check returned no valid state: {result!r}"}
    except Exception as error:
        result = {"state": ACCEPTANCE_FAILED, "detail": f"{type(error).__name__}: {error}"}
    return {**row, **result, "seconds": round(time.monotonic() - started, 3),
            "measured_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}


def perform_acceptance_rows(rows, promises, *, wheel, pythons, version, max_metered_usd=None, estimates=None,
                            record_directory=None, prior_results=None):
    """Run every row: routes in parallel, checks of one route in turn, exclusive checks last and alone.

    Checks of one route share that route's capacity, so running them together would measure the queue instead.
    """
    from spendguard.store.configuration import new_package_exit_bounded_executor
    chains, exclusive = schedule_acceptance_rows(rows, promises)
    needed = {row["python_edge"] for row in rows} & set(pythons)
    with tempfile.TemporaryDirectory(prefix=ACCEPTANCE_ENVIRONMENT_PREFIX, ignore_cleanup_errors=True) as temporary:
        root = Path(temporary)
        with new_package_exit_bounded_executor(max(1, len(chains), len(needed)),
                                               thread_name_prefix="release-acceptance") as pool:
            installs = {edge: pool.submit(prepare_acceptance_environment, pythons[edge], wheel, root / edge)
                        for edge in sorted(needed)}
            programs = {edge: _acceptance_environment_outcome(install, pythons[edge]) for edge, install in installs.items()}

            priced = {entry["id"]: entry for entry in (estimates or {}).get("rows", ())}

            def measure_or_explain(row):
                if record_directory is None and prior_results is None:
                    return perform_acceptance_row(row, promises[row["promise"]], programs, root, version)
                return perform_acceptance_row(row, promises[row["promise"]], programs, root, version,
                                              record_directory=record_directory, prior_results=prior_results)

            def perform_chain(chain):
                return [measure_or_explain(row) for row in chain]
            if max_metered_usd is None:
                performed = [chain.result() for chain in [pool.submit(perform_chain, chain) for chain in chains]]
                performed.append(perform_chain(exclusive))
            else:
                from ..store.configuration import declared_setting_value
                runaway_multiple = float(declared_setting_value("release_acceptance", "output_runaway_multiple"))
                spent, performed, stopped_by = 0.0, [], None
                metered_rows = [row for chain in chains for row in chain
                                if row["route_kind"] in ("metered_provider", "metered_api")]
                other_rows = [row for chain in chains for row in chain if row not in metered_rows]
                ordered_metered = sorted(metered_rows, key=lambda row: (
                    priced[row["id"]].get("max_metered_usd") is None,
                    priced[row["id"]].get("max_metered_usd") or 0, row["id"]))
                for chain in (other_rows, ordered_metered, exclusive):
                    measured = []
                    for row in chain:
                        estimate = priced[row["id"]]
                        metered = row["route_kind"] in ("metered_provider", "metered_api")
                        maximum = estimate.get("max_metered_usd")
                        if metered and (stopped_by or maximum is None or spent + maximum > max_metered_usd):
                            reason = (f"metered run stopped by {stopped_by}" if stopped_by else
                                      estimate["note"] if maximum is None else
                                      f"metered maximum {maximum:.6f} plus spent {spent:.6f} exceeds cap {max_metered_usd:.6f}")
                            measured.append({**row, "state": ACCEPTANCE_NOT_EVALUATED,
                                             "detail": reason,
                                             "model": estimate.get("model"),
                                             "configured_model": estimate.get("configured_model"),
                                             "model_replacement_reason": estimate.get("model_replacement_reason"),
                                             "reserved_metered_usd": 0.0,
                                             "measured_metered_usd": None,
                                             "measured_at": datetime.now(timezone.utc).isoformat(timespec="seconds")})
                            continue
                        result = measure_or_explain(row)
                        if metered:
                            result["model"] = estimate.get("model")
                            result["configured_model"] = estimate.get("configured_model")
                            result["model_replacement_reason"] = estimate.get("model_replacement_reason")
                            evidence = result.get("evidence") or {}
                            from ..store.reference_data import realtime_cost
                            calls = (evidence.get("paid_calls") if isinstance(evidence, dict) else None)
                            if calls is None:
                                calls = [evidence] + [None] * (len(estimate["paid_call_bounds"]) - 1)
                            billed, observed_output = [], 0
                            if len(calls) != len(estimate["paid_call_bounds"]):
                                stopped_by = row["id"]
                                result["state"] = ACCEPTANCE_FAILED
                                result["detail"] = "metered_paid_call_count_unknown: later metered rows stopped"
                                calls = [None] * len(estimate["paid_call_bounds"])
                            for call_evidence, bound in zip(calls, estimate["paid_call_bounds"], strict=True):
                                never_reached = (isinstance(call_evidence, dict) and
                                                 call_evidence.get("vendor_reached") is False)
                                known = (isinstance(call_evidence, dict) and
                                         isinstance(call_evidence.get("in_tok"), int) and
                                         call_evidence["in_tok"] > 0 and
                                         isinstance(call_evidence.get("out_tok"), int) and
                                         call_evidence["out_tok"] >= 0)
                                try:
                                    actual = (realtime_cost(estimate["model"], call_evidence["in_tok"], call_evidence["out_tok"])
                                              if known else None)
                                except Exception:
                                    actual = None
                                # A zero returned by the price lookup does not prove a paid call was free.
                                # Only explicit pre-send evidence can establish a measured zero.
                                billed.append(0.0 if never_reached else actual if actual is not None and actual > 0
                                              else None)
                                if known:
                                    observed_output += call_evidence["out_tok"]
                            result["reserved_metered_usd"] = sum(bound for value, bound in
                                                                  zip(billed, estimate["paid_call_bounds"], strict=True)
                                                                  if value is None)
                            measured_amounts = [value for value in billed if value is not None]
                            result["measured_metered_usd"] = sum(measured_amounts) if measured_amounts else None
                            result["metered_usd"] = (result["measured_metered_usd"]
                                                      if len(measured_amounts) == len(billed) else None)
                            spent += sum(value if value is not None else bound for value, bound in
                                         zip(billed, estimate["paid_call_bounds"], strict=True))
                            declared_output = estimate["output_tokens"]
                            if observed_output > runaway_multiple * declared_output:
                                stopped_by = row["id"]
                                result["state"] = ACCEPTANCE_FAILED
                                result["detail"] = (f"metered_output_runaway: {observed_output} output tokens exceed "
                                                    f"{runaway_multiple:g} times declared {declared_output}; "
                                                    "later metered rows stopped")
                        measured.append(result)
                    performed.append(measured)
        for program in programs.values():
            if isinstance(program, str):
                retire_acceptance_environment(program)
    return {result["id"]: result for chain in performed for result in chain}


def _acceptance_environment_outcome(install, python):
    """The environment's program, or the failed result every row on that Python gets."""
    try:
        return install.result()
    except Exception as error:
        return {"state": ACCEPTANCE_FAILED, "evidence": str(error),
                "detail": f"the wheel does not install on Python {python['version']}: {type(error).__name__}"}


def check_fleet_is_converged(request):
    """Distribute, then check, on this host: both must exit 0 and every consumer must be on the released version."""
    evidence, problems = [], []
    for check in (False, True):
        label = "distribute --check" if check else "distribute"
        try:
            attestation = release.converge_deployed_release(check=check)
        except Exception as error:
            evidence.append({"check": check, "error": f"{type(error).__name__}: {error}"})
            problems.append(f"{label} raised {type(error).__name__}: {error}")
            continue
        behind = [surface["surface"] for surface in attestation["surfaces"] if not surface["on_version"]]
        target = attestation["target"]
        evidence.append({"check": check, "exit_code": attestation["exit_code"], "target": target,
                         "surfaces": len(attestation["surfaces"]), "not_on_version": behind})
        problem = (f"{label} exited {attestation['exit_code']}" if attestation["exit_code"] else
                   f"{label} targeted {(target or {}).get('version')}, not {request['version']}"
                   if (target or {}).get("version") != request["version"] else
                   f"{label} saw no registered consumer" if not attestation["surfaces"] else
                   f"{len(behind)} consumer(s) not on {request['version']}: {', '.join(behind)}" if behind else None)
        if problem:
            problems.append(problem)
    return {"state": ACCEPTANCE_FAILED if problems else ACCEPTANCE_PASSED, "evidence": evidence,
            "detail": "; ".join(problems) if problems else
            f"every consumer reports {request['version']}; distribute and its check exit 0"}


def acceptance_record_path(commit, wheel_content_sha256):
    """Where the record of one commit and wheel is kept."""
    name = wheel_content_sha256[:ACCEPTANCE_CONTENT_DIGEST_FILE_CHARACTERS] + RELEASE_ACCEPTANCE_RECORD_SUFFIX
    return release_acceptance_record_directory(commit) / name


def write_acceptance_record(commit, wheel, *, phase, results, host, waivers, started, copy_to=None):
    """Add one run and its waivers to the durable record, judge it again, and write the tag message beside it."""
    from spendguard.store.configuration import update_json
    path = acceptance_record_path(commit, wheel["content_sha256"])
    path.parent.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")

    def merge(record):
        record = record or {"commit": commit, "wheel_content_sha256": wheel["content_sha256"], "wheels": [],
                            "runs": [], "results": {}, "waivers": [], "verdicts": {}}
        facts = {key: wheel[key] for key in ("name", "version", "sha256", "requires_python")}
        record["wheels"].extend([] if facts in record["wheels"] else [facts])
        record["waivers"].extend({**waiver, "at": now} for waiver in waivers)
        if results:
            record["runs"].append({"phase": phase, "started": started, "finished": now, "host": host,
                                   "wheel_sha256": wheel["sha256"], "results": results})
            record["results"].update(results)
        for judged in {phase, *record["verdicts"]}:
            record["verdicts"][judged] = judge_release_acceptance(
                record, commit=commit, wheel_content_sha256=wheel["content_sha256"], phase=judged,
                rows=acceptance_rows(judged))
        record["updated"] = now
        return record
    record = update_json(path, merge, reason="release acceptance", required=True)
    update_json(release_acceptance_record_directory(commit) / RELEASE_ACCEPTANCE_LATEST_RECORD,
                lambda _current: {"verdicts": record["verdicts"], "record": str(path)},
                reason="release acceptance", required=True)
    tag_message = path.with_suffix(ACCEPTANCE_TAG_MESSAGE_SUFFIX)
    tag_message.write_text(f"v{wheel['version']}\n\n{render_acceptance_attestation(record)}\n", encoding="utf-8")
    if copy_to:
        destination = Path(copy_to).expanduser()
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, destination)
    return record, path, tag_message


def build_commit_wheel(commit, repo_root):
    """Build the commit's wheel with the repository's own build, or reuse the one already built from it."""
    from .distribution import distribution_policy, distribution_version_candidates_at_commit, ensure_distribution_wheel
    declared = {version for _, version in distribution_version_candidates_at_commit(commit)}
    if len(declared) != 1:
        raise ValueError(f"commit {commit} declares {len(declared)} versions")
    return ensure_distribution_wheel({"sha": commit, "version": declared.pop()}, str(repo_root),
                                     distribution_policy())


def select_acceptance_rows(phase, selected, selected_rows=None):
    """The declared rows of a phase, or only those of the named promises; an unknown name is an error."""
    promises = {promise.id: promise for promise in load_acceptance_promises()}
    unknown = sorted(set(selected or ()) - {name for name, promise in promises.items() if promise.phase == phase})
    if unknown:
        raise ValueError(f"not a {phase} promise: {', '.join(unknown)}")
    declared = acceptance_rows(phase)
    unknown_rows = set(selected_rows or ()) - {item["id"] for item in declared}
    if unknown_rows:
        raise ValueError(f"not a {phase} row: {', '.join(sorted(unknown_rows))}")
    return [item for item in declared if (not selected or item["promise"] in selected)
            and (not selected_rows or item["id"] in selected_rows)], promises


def _named_acceptance_waivers(phase, names, reason, waived_by):
    known = {row["id"] for row in acceptance_rows(phase)}
    unknown = sorted(set(names or ()) - known)
    if unknown:
        raise ValueError(f"cannot waive what is not declared: {', '.join(unknown)}")
    if names and not ((reason or "").strip() and (waived_by or "").strip()):
        raise ValueError("a waiver needs a written reason and the name of the person who waives")
    policy = json.loads(acceptance_resource_files("spendguard").joinpath(READINESS_MANIFEST_RESOURCE).read_text(encoding="utf-8"))["acceptance_policy"]
    if names and reason not in policy["waiver_reasons"]:
        raise ValueError("waiver reason is not declared")
    return [{"name": name, "reason": reason, "waived_by": waived_by} for name in names or ()]


def verify_acceptance_attestation(tag_message_path, wheel, commit, tag_created_at=None):
    """Judge a tag message's record against the commit being released and the wheel just built from it."""
    attested = read_acceptance_attestation(Path(tag_message_path).read_text(encoding="utf-8"))
    identity = read_wheel_identity(wheel)
    if tag_created_at is None:
        raise ValueError("annotated tag creation time is required")
    declared = acceptance_rows(RELEASE_ACCEPTANCE_BEFORE_PUBLISH)
    verdict = judge_release_acceptance(attested, commit=commit, wheel_content_sha256=identity["content_sha256"],
                                       phase=RELEASE_ACCEPTANCE_BEFORE_PUBLISH,
                                       rows=declared, as_of=tag_created_at)
    if attested is not None:
        verdict["gaps"].extend({"name": name, "state": "undeclared row"}
                               for name in sorted(set(attested["results"]) - {row["id"] for row in declared}))
        verdict["accepted"] = not verdict["gaps"]
    return {"state": "accepted" if verdict["accepted"] else "refused", "exit_code": 0 if verdict["accepted"] else 1,
            "commit": commit, "wheel": identity, "verdict": verdict, "waivers": (attested or {}).get("waivers", [])}


def _acceptance_wheel(wheel, commit, phase, repo_root):
    """The wheel under test and its identity; it must hold exactly the commit's source."""
    path = Path(wheel).expanduser().resolve(strict=True) if wheel else build_commit_wheel(commit, repo_root)
    differences = wheel_differences_from_commit(path, commit, repo_root)
    if differences:
        raise ValueError(f"the wheel is not built from {commit}; {len(differences)} file(s) differ: {', '.join(differences)}")
    identity = read_wheel_identity(path)
    if phase == RELEASE_ACCEPTANCE_AFTER_DEPLOY and not acceptance_record_path(commit, identity["content_sha256"]).is_file():
        raise ValueError(f"no {RELEASE_ACCEPTANCE_BEFORE_PUBLISH} record exists for {commit} and this wheel")
    return path, identity


def run_release_acceptance(*, commit: str = "HEAD", wheel: str | None = None,
                           phase: str = RELEASE_ACCEPTANCE_BEFORE_PUBLISH, promise: list[str] | None = None,
                           row: list[str] | None = None, max_metered_usd: float | None = None,
                           confirm: bool = False, copy_to: str | None = None, waive: list[str] | None = None,
                           waiver_reason: str | None = None, waived_by: str | None = None,
                           tag_message: str | None = None, tag_created_at: str | None = None,
                           repo_root: str | None = None) -> dict:
    """Measure a release's declared promises on its built wheel and record the result for that commit and wheel.

    Without confirm it returns the calls, tokens, estimated price and time, and makes no call. With confirm it
    installs the wheel in fresh environments on the oldest and newest supported Python here and runs every check.
    A waiver is recorded without a run. tag_message verifies a release tag's record instead, and runs nothing.
    """
    root = Path(repo_root).expanduser() if repo_root else Path.cwd()
    commit = _acceptance_git_output(root, "rev-parse", "--verify", f"{commit}^{{commit}}").strip()
    if tag_message:
        if not wheel:
            raise ValueError("verifying a tag message needs the wheel that will be published")
        return verify_acceptance_attestation(tag_message, wheel, commit, tag_created_at)
    rows, promises = select_acceptance_rows(phase, promise, row)
    waivers = _named_acceptance_waivers(phase, waive, waiver_reason, waived_by)
    requires_python = tomllib.loads(_acceptance_git_output(root, "show", f"{commit}:pyproject.toml"))["project"]["requires-python"]
    from .distribution import discover_acceptance_pythons
    pythons = discover_acceptance_pythons(requires_python)
    if not confirm and not waivers:
        return {"state": "estimate", "exit_code": 0, "commit": commit, "phase": phase,
                "pythons": {edge: python["version"] for edge, python in pythons.items()},
                "estimate": estimate_release_acceptance(rows, promises),
                "not_applicable": [f"{provider}: {', '.join(modes)} models only"
                                   for provider, modes in non_prompt_answering_providers()]}
    path, identity = _acceptance_wheel(wheel, commit, phase, root)
    started = datetime.now(timezone.utc).isoformat(timespec="seconds")
    previous_path = acceptance_record_path(commit, identity["content_sha256"])
    previous = json.loads(previous_path.read_text(encoding="utf-8")) if previous_path.is_file() else {}
    if previous and (previous.get("commit") != commit or previous.get("wheel_content_sha256") != identity["content_sha256"]):
        raise ValueError("existing acceptance record has another release identity")
    pending = [item for item in rows if not judge_release_acceptance(
        {"commit": commit, "wheel_content_sha256": identity["content_sha256"],
         "results": {item["id"]: previous.get("results", {}).get(item["id"], {})}, "waivers": []},
        commit=commit, wheel_content_sha256=identity["content_sha256"], phase=phase,
        rows=[item], as_of=started)["accepted"]] if confirm else []
    estimate = estimate_release_acceptance(pending, promises) if confirm else None
    metered = [entry for entry in (estimate or {}).get("rows", ()) if entry["calls"] and
               next(item for item in pending if item["id"] == entry["id"])["route_kind"] in ("metered_provider", "metered_api")]
    if metered and (max_metered_usd is None or not math.isfinite(max_metered_usd) or max_metered_usd < 0):
        raise ValueError("--confirm needs a finite nonnegative --max-metered-usd for metered rows")
    reply_directory = (release_acceptance_record_directory(commit) / ACCEPTANCE_PRIVATE_REPLY_DIRECTORY /
                       uuid.uuid4().hex)
    results = perform_acceptance_rows(pending, promises, wheel=path, pythons=pythons, version=identity["version"],
                                      max_metered_usd=max_metered_usd if metered else None,
                                      estimates=estimate, record_directory=reply_directory,
                                      prior_results=previous.get("results")) if confirm and pending else {}
    record, record_path, message_path = write_acceptance_record(
        commit, identity, phase=phase, results=results, host=acceptance_host_facts(pythons) if confirm else {},
        waivers=waivers, started=started, copy_to=copy_to)
    verdict = record["verdicts"][phase]
    return {"state": "accepted" if verdict["accepted"] else "refused", "exit_code": 0 if verdict["accepted"] else 1,
            "commit": commit, "phase": phase, "wheel": identity, "verdict": verdict, "results": results,
            "waivers": record["waivers"], "record": str(record_path), "tag_message": str(message_path),
            "estimate": estimate}


def _acceptance_price_text(amount):
    return "unknown" if amount is None else f"~${amount:.4f}"


def _render_acceptance_estimate(report):
    estimate = report["estimate"]
    lines = [f"release acceptance for {report['commit']} ({report['phase']}): ESTIMATE, nothing was called",
             "Python: " + (", ".join(f"{edge} {version}" for edge, version in report["pythons"].items()) or "none supported")]
    for row in estimate["rows"]:
        prices = [f"{label} {_acceptance_price_text(row[key])}" for label, key in (
            ("estimated plan value", "plan_usd"), ("estimated metered billing", "metered_usd"),
            ("most metered billing", "max_metered_usd")) if row[key] is not None]
        lines.append(f"  {row['id']}: {row['calls']} call(s), ~{row['input_tokens']} in / ~{row['output_tokens']} out tokens"
                     + "".join(f"; {part}" for part in (*prices, row["note"]) if part)
                     + (f"; cannot run: {row['unavailable_reason']}" if row.get("runnable") is False else ""))
    lines += [f"calls {estimate['calls']}; estimated metered billing {_acceptance_price_text(estimate['metered_usd'])}"
              f"; most metered billing {_acceptance_price_text(estimate['max_metered_usd'])}"
              f" (known subtotal {_acceptance_price_text(estimate['known_max_metered_usd'])})"
              f" :: estimated plan value {_acceptance_price_text(estimate['plan_usd'])}; "
              f"{len(estimate['unpriced_rows'])} row(s) without a known rate, not counted as zero",
              f"expected wall time ~{estimate['expected_wall_seconds']} s plus building and installing",
              *(f"not applicable: {name}" for name in report["not_applicable"]), "add --confirm to run"]
    return "\n".join(lines)


def render_release_acceptance(report):
    """The report as text: an estimate, or the verdict with every gap named."""
    if report["state"] == "estimate":
        return _render_acceptance_estimate(report)
    verdict = report["verdict"]
    lines = [f"release acceptance for {report['commit']} ({verdict['phase']}): {report['state'].upper()}",
             f"evaluated {verdict['evaluated']} of {verdict['expected']}: "
             + ", ".join(f"{count} {name.replace('_', ' ')}" for name, count in verdict["counts"].items())]
    lines += [f"  {gap['name']}: {gap['state']}" + (f" — {gap['detail']}" if gap.get("detail") else "") for gap in verdict["gaps"]]
    # A tag's message leaves out who waived a check, because a tag is public.
    lines += [f"  waived {waiver['name']}" + (f" by {waiver['waived_by']}" if waiver.get("waived_by") else "")
              + f": {waiver['reason']}" for waiver in report["waivers"]]
    return "\n".join([*lines, *(f"{key.replace('_', ' ')}: {report[key]}" for key in ("record", "tag_message") if key in report)])


def run_release_acceptance_cli(*, commit: str = "HEAD", wheel: str | None = None,
                               phase: str = RELEASE_ACCEPTANCE_BEFORE_PUBLISH, promise: list[str] | None = None,
                               row: list[str] | None = None, max_metered_usd: float | None = None,
                               confirm: bool = False, copy_to: str | None = None, waive: list[str] | None = None,
                               waiver_reason: str | None = None, waived_by: str | None = None,
                               tag_message: str | None = None, tag_created_at: str | None = None,
                               repo_root: str | None = None,
                               json_output: bool = False) -> int:
    """Print an acceptance estimate, run or tag check; exit 0 only for an estimate or an accepted release."""
    try:
        if confirm:
            preliminary = run_release_acceptance(commit=commit, wheel=wheel, phase=phase, promise=promise, row=row,
                                                 repo_root=repo_root)
            print(render_release_acceptance(preliminary), flush=True)
        report = run_release_acceptance(
            commit=commit, wheel=wheel, phase=phase, promise=promise, row=row, max_metered_usd=max_metered_usd,
            confirm=confirm, copy_to=copy_to, waive=waive,
            waiver_reason=waiver_reason, waived_by=waived_by, tag_message=tag_message,
            tag_created_at=tag_created_at, repo_root=repo_root)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"release acceptance refused: {type(error).__name__}: {error}", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2, default=str) if json_output else render_release_acceptance(report))
    return report["exit_code"]
