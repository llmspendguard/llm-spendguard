"""Persisted inventory of every locally discovered spendguard surface."""
from __future__ import annotations

from ..capability_cli_parsing import add_registered_cli_argument

import argparse
from datetime import datetime, timezone
import importlib.metadata
import importlib.util
import inspect
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import textwrap
import urllib.parse
from functools import lru_cache

from .. import config, fleet, setup
from ._version import __version__ as SPENDGUARD_WRITER_VERSION

MANIFEST_FILENAME = "surface-manifest.json"
MANIFEST_SCHEMA_VERSION = 1
MANIFEST_PROBE_TIMEOUT_SECONDS = 15.0
MANIFEST_DISTRIBUTION_NAME = "llm-spendguard"
MANIFEST_IMPORT_PACKAGE_NAME = "spendguard"
MANIFEST_CLI_EXECUTABLE_NAME = "spendguard"
MANIFEST_EDITABLE_KIND = "editable"
MANIFEST_WHEEL_KIND = "wheel"
MANIFEST_UNKNOWN_KIND = "unknown"
MANIFEST_DAEMON_CONSUMER_ROLE = fleet.CONSUMER_ROLE_DAEMON
MANIFEST_DAEMON_SURFACE_KIND = "mcp"
MANIFEST_RUNNING_CONSUMER_SURFACE_KIND = "consumer"
MANIFEST_UNREPRESENTABLE_CONSUMER_REASON = "missing_executable_and_supervision_identity"
MANIFEST_DIST_INFO_UNSTATTABLE_SENTINEL = "unstattable-dist-info"
MANIFEST_EGG_METADATA_SUFFIX = ".egg-info"
MANIFEST_PROJECT_CONFIGURATION_NAME = "pyproject.toml"


def determine_distribution_install_kind(distribution_name: str, import_package_name: str) -> dict:
    """Classify one installed distribution from metadata and import origin.

    This function is the install-kind SSOT: the current process calls it directly and the
    cross-interpreter probe executes this exact function source in the target interpreter.
    """
    dist = importlib.metadata.distribution(distribution_name)
    direct = dist.read_text("direct_url.json")
    kind = None
    reason = None
    editable_origin = None
    if direct:
        try:
            data = json.loads(direct)
            if data.get("dir_info", {}).get("editable") is True:
                kind = MANIFEST_EDITABLE_KIND
                parsed = urllib.parse.urlparse(data.get("url", ""))
                if parsed.scheme == "file":
                    editable_origin = str(Path(urllib.parse.unquote(parsed.path)).resolve())
            elif data.get("url"):
                parsed = urllib.parse.urlparse(data["url"])
                if (parsed.scheme == "file" or parsed.path.lower().endswith(".whl")
                        or data.get("archive_info") is not None):
                    kind = MANIFEST_WHEEL_KIND
        except (TypeError, ValueError, json.JSONDecodeError):
            reason = "invalid direct_url.json"
    metadata_root = Path(getattr(dist, "_path", "")).resolve()
    site_root = metadata_root.parent
    normalized = distribution_name.lower().replace("-", "_").replace(".", "_")
    if kind is None and metadata_root:
        markers = (tuple(site_root.glob(f"__editable__.{normalized}*.pth"))
                   + tuple(site_root.glob(f"__editable___{normalized}*finder.py"))
                   + tuple(site_root.glob(f"{normalized}*.egg-link")))
        if markers:
            kind = MANIFEST_EDITABLE_KIND
    if kind is None and metadata_root:
        spec = importlib.util.find_spec(import_package_name)
        origin = Path(spec.origin).resolve() if spec and spec.origin else None
        if origin:
            source_project = next((root for root in (site_root, site_root.parent)
                                   if (root / MANIFEST_PROJECT_CONFIGURATION_NAME).is_file()), None)
            if (metadata_root.suffix == MANIFEST_EGG_METADATA_SUFFIX
                    and origin.is_relative_to(site_root) and source_project is not None):
                # Build-generated checkout metadata can shadow the installed editable dist-info.
                # Its parent is a source root, so containment alone cannot prove a wheel install.
                kind = MANIFEST_EDITABLE_KIND
                editable_origin = str(source_project)
            else:
                kind = MANIFEST_WHEEL_KIND if origin.is_relative_to(site_root) else MANIFEST_EDITABLE_KIND
    if kind is None:
        reason = reason or "distribution metadata and import origin did not resolve install kind"
    return {
        "install_kind": kind or MANIFEST_UNKNOWN_KIND,
        "wheel_version": dist.version if kind == MANIFEST_WHEEL_KIND else None,
        "editable_origin": editable_origin,
        **({"verification_error": reason} if reason else {}),
    }


MANIFEST_INTERPRETER_PROBE = "\n".join((
    "import importlib.metadata,importlib.util,json,pathlib,sys,urllib.parse",
    f"MANIFEST_EDITABLE_KIND={MANIFEST_EDITABLE_KIND!r}",
    f"MANIFEST_WHEEL_KIND={MANIFEST_WHEEL_KIND!r}",
    f"MANIFEST_UNKNOWN_KIND={MANIFEST_UNKNOWN_KIND!r}",
    f"MANIFEST_EGG_METADATA_SUFFIX={MANIFEST_EGG_METADATA_SUFFIX!r}",
    f"MANIFEST_PROJECT_CONFIGURATION_NAME={MANIFEST_PROJECT_CONFIGURATION_NAME!r}",
    "Path=pathlib.Path",
    textwrap.dedent(inspect.getsource(determine_distribution_install_kind)),
    "print(json.dumps(determine_distribution_install_kind(*sys.argv[1:3])))",
))


def manifest_path() -> Path:
    """Return the configured manifest location."""
    return Path(config.HOME) / MANIFEST_FILENAME


def canonical_manifest_surface_path(value: str | os.PathLike[str]) -> str:
    """Canonicalize an existing or declared surface without requiring it to exist."""
    return str(Path(value).expanduser().resolve(strict=False))


def manifest_scan_root_mtimes(roots) -> dict:
    """Capture the mechanical invalidation key for interpreter enumeration roots."""
    result = {}
    for value in roots or ():
        path = Path(value).expanduser().absolute()
        try:
            result[str(path)] = path.stat().st_mtime_ns
        except OSError:
            result[str(path)] = None
    return result


def interpreter_distribution_metadata_mtime(python_executable: str) -> int | None:
    """Return the newest target dist-info mtime without importing target code."""
    executable = Path(python_executable).resolve(strict=False)
    venv = executable.parent.parent
    candidates = tuple(venv.glob("lib/python*/site-packages/llm_spendguard*.dist-info"))
    mtimes = []
    for candidate in candidates:
        try:
            mtimes.append(candidate.stat().st_mtime_ns)
        except OSError:
            continue
    return max(mtimes) if mtimes else None


def interpreter_distribution_metadata_candidates(python_executable: str) -> list:
    """Return every target dist-info identity for audit-cache invalidation."""
    executable = Path(python_executable).resolve(strict=False)
    venv = executable.parent.parent
    candidates = tuple(venv.glob("lib/python*/site-packages/llm_spendguard*.dist-info"))
    identities = []
    for candidate in sorted(candidates, key=lambda path: str(path.relative_to(venv))):
        candidate_name = str(candidate.relative_to(venv))
        try:
            candidate_mtime = candidate.stat().st_mtime_ns
        except OSError:
            candidate_mtime = MANIFEST_DIST_INFO_UNSTATTABLE_SENTINEL
        identities.append([candidate_name, candidate_mtime])
    return identities


def interpreter_audit_cache_key(python_executable: str) -> dict:
    return {"interpreter_realpath": str(Path(python_executable).resolve(strict=False)),
            "dist_info_candidates": interpreter_distribution_metadata_candidates(python_executable),
            "writer_version": SPENDGUARD_WRITER_VERSION}


def inspect_interpreter_install_kind(python_executable: str, *, timeout_seconds: float, environment=None) -> dict:
    """Read installed distribution metadata in the target interpreter."""
    try:
        # Target startup hooks can register the interpreter.  A metadata-only probe
        # must never write those registrations into the caller's active inventory.
        with tempfile.TemporaryDirectory() as probe_home:
            probe_environment = dict(os.environ if environment is None else environment)
            probe_environment["SPENDGUARD_HOME"] = probe_home
            completed = subprocess.run(
                [python_executable, "-c", MANIFEST_INTERPRETER_PROBE, MANIFEST_DISTRIBUTION_NAME,
                 MANIFEST_IMPORT_PACKAGE_NAME],
                capture_output=True, text=True, timeout=timeout_seconds, check=False, env=probe_environment,
            )
        if completed.returncode:
            return {"install_kind": MANIFEST_UNKNOWN_KIND, "wheel_version": None,
                    "verification_error": completed.stderr or completed.stdout}
        result = json.loads(completed.stdout)
        if result.get("install_kind") not in (
                MANIFEST_EDITABLE_KIND, MANIFEST_WHEEL_KIND, MANIFEST_UNKNOWN_KIND):
            raise ValueError("interpreter returned an invalid install kind")
        return result
    except (OSError, subprocess.SubprocessError, ValueError, json.JSONDecodeError) as exc:
        return {"install_kind": MANIFEST_UNKNOWN_KIND, "wheel_version": None,
                "verification_error": str(exc)}


@lru_cache(maxsize=1)
def _cached_current_distribution_install_kind() -> dict:
    """Cache only the install kind and its immutable supporting details for this process."""
    try:
        result = determine_distribution_install_kind(MANIFEST_DISTRIBUTION_NAME, MANIFEST_IMPORT_PACKAGE_NAME)
    except Exception as exc:
        result = {"install_kind": MANIFEST_UNKNOWN_KIND, "verification_error": str(exc)}
    return {key: value for key, value in result.items() if key != "wheel_version"}


def inspect_current_interpreter_install_kind(*, timeout_seconds: float = MANIFEST_PROBE_TIMEOUT_SECONDS) -> dict:
    """Inspect this process in-process, refreshing mutable wheel version metadata each call."""
    del timeout_seconds  # Kept for API compatibility; self-inspection does not perform timed I/O.
    result = dict(_cached_current_distribution_install_kind())
    try:
        result["wheel_version"] = (importlib.metadata.version(MANIFEST_DISTRIBUTION_NAME)
                                   if result["install_kind"] == MANIFEST_WHEEL_KIND else None)
    except Exception as exc:
        result["wheel_version"] = None
        result["verification_error"] = str(exc)
    return result


def _manifest_served_identity(python_executable: str, settings: dict) -> dict:
    """Resolve served identity through distribution's existing isolated probe."""
    from .distribution import probe_distribution_interpreter
    proof = probe_distribution_interpreter(python_executable, settings)
    return {"served_sha": proof.get("sha"), "role": "interpreter",
            **({"verification_error": proof.get("error")} if proof.get("error") else {})}


def build_surface_manifest(*, roots=None, settings=None, now=None) -> dict:
    """Eagerly discover, verify, and atomically persist the complete bounded inventory."""
    resolved_settings = config.consumer_audit_settings() if settings is None else settings
    verified_at = (now or datetime.now(timezone.utc)).isoformat()
    timeout_seconds = float(resolved_settings.get(
        "distribution_probe_timeout_s",
        config._cfg_get("distribute", "probe_timeout_s", MANIFEST_PROBE_TIMEOUT_SECONDS),
    ))
    discovery = setup.discover_distribution_interpreters(roots=roots, settings=resolved_settings)
    surfaces: dict[tuple[str, str], dict] = {}
    interpreter_installs: dict[str, dict] = {}
    for item in discovery["interpreters"]:
        python_executable = canonical_manifest_surface_path(item["python"])
        install = inspect_interpreter_install_kind(python_executable, timeout_seconds=timeout_seconds)
        install["prefer_installed"] = setup.interpreter_gate_hook_prefers_installed(python_executable)
        interpreter_installs[python_executable] = install
        identity = _manifest_served_identity(python_executable, {"probe_timeout_s": timeout_seconds})
        surfaces[("venv", python_executable)] = {
            "canonical_path": python_executable, "surface_kind": "venv",
            **install, **identity, "last_verified_at": verified_at,
            "audit_cache_key": interpreter_audit_cache_key(python_executable),
        }

    for consumer in fleet.running_consumers(prune=False):
        if consumer.get("classification") == "UNREVIEWED":
            discovery["gaps"].append({"surface": consumer.get("inventory_surface"),
                                      "reason": consumer.get("error")})
            continue
        role = consumer.get("role")
        executable = consumer.get("python_executable")
        supervision_identity = consumer.get("supervision_ref")
        if not executable and not supervision_identity:
            discovery["gaps"].append({
                "pid": consumer.get("pid"),
                "role": role,
                "reason": MANIFEST_UNREPRESENTABLE_CONSUMER_REASON,
            })
            continue
        surface_path = canonical_manifest_surface_path(executable) if executable else f"pid:{consumer['pid']}"
        surface_identity = supervision_identity or f"pid:{consumer['pid']}"
        surface_kind = (MANIFEST_DAEMON_SURFACE_KIND
                        if role == MANIFEST_DAEMON_CONSUMER_ROLE
                        else MANIFEST_RUNNING_CONSUMER_SURFACE_KIND)
        install = interpreter_installs.get(surface_path, {
            "install_kind": MANIFEST_UNKNOWN_KIND, "wheel_version": None,
        })
        surfaces[(surface_kind, surface_identity)] = {
            "canonical_path": surface_path, "surface_kind": surface_kind,
            **install,
            "served_sha": consumer.get("served_sha"), "role": role,
            "last_verified_at": verified_at,
        }

    cli_executable = shutil.which(MANIFEST_CLI_EXECUTABLE_NAME)
    if cli_executable:
        cli_path = canonical_manifest_surface_path(cli_executable)
        surfaces[("cli", cli_path)] = {
            "canonical_path": cli_path, "surface_kind": "cli",
            "install_kind": MANIFEST_UNKNOWN_KIND, "wheel_version": None,
            "served_sha": None, "role": "cli", "last_verified_at": verified_at,
        }

    configured_roots = (resolved_settings.get("workspace_roots", ()) if roots is None else roots)
    manifest = {"schema_version": MANIFEST_SCHEMA_VERSION, "writer_version": SPENDGUARD_WRITER_VERSION,
                "last_verified_at": verified_at,
                "enumeration_root_mtimes": manifest_scan_root_mtimes(configured_roots),
                "surfaces": sorted(surfaces.values(), key=lambda row: (row["surface_kind"], row["canonical_path"])),
                "gaps": discovery["gaps"]}
    destination = manifest_path()
    destination.parent.mkdir(parents=True, exist_ok=True)
    if config.update_json(destination, lambda _previous: manifest) is None:
        raise OSError(f"could not persist surface manifest: {destination}")
    return manifest


def read_surface_manifest() -> dict:
    """Read and validate the persisted manifest used as distribution's SSOT."""
    manifest = json.loads(manifest_path().read_text())
    if manifest.get("schema_version") != MANIFEST_SCHEMA_VERSION or not isinstance(manifest.get("surfaces"), list):
        raise ValueError("surface manifest schema is invalid")
    return manifest


def manifest_command(argv=None) -> int:
    """Build or show the persisted complete surface inventory."""
    parser = argparse.ArgumentParser(prog="spendguard manifest")
    add_registered_cli_argument(parser, 'manifest/manifest.manifest_command/parser/action')
    add_registered_cli_argument(parser, 'manifest/manifest.manifest_command/parser/--json')
    add_registered_cli_argument(parser, 'manifest/manifest.manifest_command/parser/--roots')
    arguments = parser.parse_args(argv)
    result = build_surface_manifest(roots=arguments.roots) if arguments.action == "build" else read_surface_manifest()
    if arguments.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        for surface in result["surfaces"]:
            print(" | ".join(str(surface.get(field)) for field in
                             ("surface_kind", "canonical_path", "install_kind", "wheel_version", "served_sha", "role")))
    return int(bool(result.get("gaps")))
