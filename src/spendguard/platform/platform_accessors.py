"""Dependency-free inbound seam for platform-domain symbols."""

import threading

import functools
import importlib
import os
import sys
import types


def bind_accessor_module_function(resolver):
    """Preserve module-attribute dispatch while retaining safe callable fallback."""
    resolver_module_name = getattr(resolver, "__module__", None)
    resolver_function_name = getattr(resolver, "__name__", None)
    resolver_qualified_name = getattr(resolver, "__qualname__", None)
    is_top_level_function = (
        isinstance(resolver, types.FunctionType)
        and isinstance(resolver_module_name, str)
        and isinstance(resolver_function_name, str)
        and resolver_function_name != "<lambda>"
        and resolver_qualified_name == resolver_function_name
    )
    if not is_top_level_function:
        return resolver

    @functools.wraps(resolver)
    def call_current_accessor_module_function(*args, **kwargs):
        resolver_module = sys.modules.get(resolver_module_name)
        current_resolver = getattr(resolver_module, resolver_function_name, None)
        if not callable(current_resolver):
            current_resolver = resolver
        return current_resolver(*args, **kwargs)

    return call_current_accessor_module_function


CONSUMER_ROLE_DAEMON = "daemon"
CONSUMER_ROLE_EPHEMERAL = "ephemeral"
SUPERVISION_LAUNCHD = "launchd"
FLEET_RESTARTS_ENABLED_DEFAULT = True
FLEET_RESTARTS_ENABLED_ENV = "SPENDGUARD_FLEET_RESTARTS_ENABLED"
# Runtime default for the declared fleet.restart_confirm_timeout_s setting: the bounded wait for
# observing a requested supervised restart running the target code before the rollout judges the row.
FLEET_RESTART_CONFIRM_TIMEOUT_DEFAULT_S = 30.0
_SENTINEL = "spendguard-gate-hook/v1"
_PTH_SENTINEL = "spendguard-gate-hook/v2"
# Shared by installation checks and user-site management without importing
# the latter during package startup, preserving the package's import order.
USER_SITE_DISTRIBUTION_NAME = "llm-spendguard"


def _resolve_interpreter_record_site(path):
    return os.path.realpath(os.path.abspath(path or "."))


def _order_interpreter_record_sites(sites):
    resolved = set(map(_resolve_interpreter_record_site, sites))
    ordered = [path for path in sys.path if _resolve_interpreter_record_site(path) in resolved]
    present = set(map(_resolve_interpreter_record_site, ordered))
    ordered.extend(path for path in sites if _resolve_interpreter_record_site(path) not in present)
    return ordered


def _interpreter_record_site_order():
    import site
    sites = list(site.getsitepackages())
    # A venv may see the base interpreter's user site but does not own it.
    if sys.prefix == sys.base_prefix and site.ENABLE_USER_SITE:
        sites.append(site.getusersitepackages())
    return _order_interpreter_record_sites(sites)


def _interpreter_record_is_owned(record, path, seen):
    return path.suffix == ".dist-info" and path not in seen and bool(record.read_text("RECORD"))


def _collect_interpreter_owned_records(distributions):
    from pathlib import Path

    records = []
    seen = set()
    for record in distributions:
        path = Path(record._path).resolve()
        if _interpreter_record_is_owned(record, path, seen) and record.version:
            records.append((str(path), record.version))
            seen.add(path)
    return records


def installed_interpreter_distribution_records():
    """Return RECORD-owned records in the interpreter's import search order."""
    from importlib.metadata import distributions

    try:
        return _collect_interpreter_owned_records(distributions(
            name=USER_SITE_DISTRIBUTION_NAME, path=_interpreter_record_site_order()))
    except Exception:
        return []


_platform_accessor_lock = threading.Lock()
_platform_resolvers = {}
# Declared home of each platform symbol. A home absent from start-up is imported by the first call of its
# ``resolve_<symbol>``; the home's module end then registers the resolver, so the package import stays light.
_platform_resolver_providers = {"plan_quota_refusal": "spendguard.manage.admission.gate",
                                "plan_quota_exhausted_refusal": "spendguard.manage.admission.gate",
                                "interpreter_retirement_candidate": "spendguard.platform.fleet",
                                "launchd_host_health": "spendguard.platform.fleet",
                                "missing_leak_cache_refresh_job": "spendguard.platform.fleet",
                                "launchd_receipt_health": "spendguard.platform.fleet",
                                "consumer_registered_here": "spendguard.platform.fleet",
                                "register_consumer": "spendguard.platform.fleet",
                                "distribution_config_value": "spendguard.platform.distribution",
                                "distribution_probe_environment": "spendguard.platform.distribution",
                                "mark_distribution_ephemeral_dir": "spendguard.platform.distribution",
                                "review_distribution_pending_restores": "spendguard.platform.distribution",
                                "attest_distribution_daemons": "spendguard.platform.distribution_daemon",
                                "is_distribution_mcp_consumer": "spendguard.platform.distribution_daemon",
                                "_tracked_dirty": "spendguard.platform.release",
                                "exit_if_stale": "spendguard.platform.release",
                                "green_pointer": "spendguard.platform.release",
                                "release_status": "spendguard.platform.release",
                                "served_sha": "spendguard.platform.release",
                                "should_respawn": "spendguard.platform.release",
                                "_probe": "spendguard.platform.setup",
                                "_startup_gate_active": "spendguard.platform.setup",
                                "gate_pth_hidden_diagnosis": "spendguard.platform.setup",
                                "install_hook": "spendguard.platform.setup",
                                "lock_distribution_user_site_processes": "spendguard.platform.setup"}


def __getattr__(attribute_name):
    """Materialize resolver APIs from their fixed ``set_``/``resolve_`` protocol."""
    if attribute_name.startswith("set_") and attribute_name.endswith("_resolver"):
        symbol_name = attribute_name[len("set_"):-len("_resolver")]

        def set_platform_symbol_resolver(resolver):
            with _platform_accessor_lock:
                _platform_resolvers[symbol_name] = bind_accessor_module_function(resolver)

        set_platform_symbol_resolver.__name__ = attribute_name
        globals()[attribute_name] = set_platform_symbol_resolver
        return set_platform_symbol_resolver
    if attribute_name.startswith("resolve_"):
        symbol_name = attribute_name[len("resolve_"):]

        def resolve_platform_symbol(*args, **kwargs):
            resolver = _platform_resolvers.get(symbol_name)
            provider = _platform_resolver_providers.get(symbol_name)
            if resolver is None and provider is not None:
                importlib.import_module(provider)
                resolver = _platform_resolvers.get(symbol_name)
            if resolver is None:
                raise RuntimeError(f"platform_accessors.{symbol_name} resolver not wired")
            return resolver(*args, **kwargs)

        resolve_platform_symbol.__name__ = attribute_name
        globals()[attribute_name] = resolve_platform_symbol
        return resolve_platform_symbol
    raise AttributeError(attribute_name)

RECLAIM_DELEGATE_ABANDONMENT_AGE_HOURS_DEFAULT = 24


FILE_IDENTITY_BITS = 64
FILE_IDENTITY_MODULUS = 1 << FILE_IDENTITY_BITS
FILE_IDENTITY_SIGN_BIT = FILE_IDENTITY_MODULUS >> 1


def sqlite_file_identity(value):
    """Map a signed or unsigned filesystem identity to SQLite's signed representation."""
    if not isinstance(value, int) or not -FILE_IDENTITY_SIGN_BIT <= value < FILE_IDENTITY_MODULUS:
        raise ValueError("filesystem identity is outside the supported 64-bit range")
    return value if value < FILE_IDENTITY_SIGN_BIT else value - FILE_IDENTITY_MODULUS


def sqlite_file_identity_or_oserror(value):
    """Treat an unrepresentable filesystem identity as a filesystem refusal."""
    try:
        return sqlite_file_identity(value)
    except ValueError as error:
        raise OSError("filesystem identity is outside the supported 64-bit range") from error


def sqlite_file_times(info):
    """Return unchanged SQLite-representable nanosecond times, or refuse caching."""
    times = (info.st_mtime_ns, info.st_ctime_ns)
    if all(isinstance(value, int) and -FILE_IDENTITY_SIGN_BIT <= value < FILE_IDENTITY_SIGN_BIT
           for value in times):
        return times
    return None
