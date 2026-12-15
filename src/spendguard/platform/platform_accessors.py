"""Dependency-free inbound seam for platform-domain symbols."""

import threading

import functools
import importlib
import sys
import types


def _late_bind_platform_module_function(resolver):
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
    def call_current_platform_module_function(*args, **kwargs):
        resolver_module = sys.modules.get(resolver_module_name)
        current_resolver = getattr(resolver_module, resolver_function_name, None)
        if not callable(current_resolver):
            current_resolver = resolver
        return current_resolver(*args, **kwargs)

    return call_current_platform_module_function


CONSUMER_ROLE_DAEMON = "daemon"
CONSUMER_ROLE_EPHEMERAL = "ephemeral"
SUPERVISION_LAUNCHD = "launchd"
FLEET_RESTARTS_ENABLED_DEFAULT = True
FLEET_RESTARTS_ENABLED_ENV = "SPENDGUARD_FLEET_RESTARTS_ENABLED"
_SENTINEL = "spendguard-gate-hook/v1"
_PTH_SENTINEL = "spendguard-gate-hook/v2"
# Shared by installation checks and user-site management without importing
# the latter during package startup, preserving the package's import order.
USER_SITE_DISTRIBUTION_NAME = "llm-spendguard"

_platform_accessor_lock = threading.Lock()
_platform_resolvers = {}
_platform_resolver_providers = {"plan_quota_refusal": "spendguard.manage.admission.gate",
                                "plan_quota_exhausted_refusal": "spendguard.manage.admission.gate",
                                "interpreter_retirement_candidate": "spendguard.platform.fleet",
                                "distribution_config_value": "spendguard.platform.distribution",
                                "review_distribution_pending_restores": "spendguard.platform.distribution",
                                "launchd_host_health": "spendguard.platform.fleet",
                                "missing_leak_cache_refresh_job": "spendguard.platform.fleet",
                                "launchd_receipt_health": "spendguard.platform.fleet",
                                "distribution_probe_environment": "spendguard.platform.distribution",
                                "served_sha": "spendguard.platform.release",
                                "consumer_registered_here": "spendguard.platform.fleet",
                                "register_consumer": "spendguard.platform.fleet",
                                "lock_distribution_user_site_processes": "spendguard.platform.setup"}


def __getattr__(attribute_name):
    """Materialize resolver APIs from their fixed ``set_``/``resolve_`` protocol."""
    if attribute_name.startswith("set_") and attribute_name.endswith("_resolver"):
        symbol_name = attribute_name[len("set_"):-len("_resolver")]

        def set_platform_symbol_resolver(resolver):
            with _platform_accessor_lock:
                _platform_resolvers[symbol_name] = _late_bind_platform_module_function(resolver)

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
