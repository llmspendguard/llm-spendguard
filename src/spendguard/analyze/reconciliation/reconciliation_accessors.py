"""Dependency-free resolver bridge for cross-domain reconciliation consumers."""

import threading

import functools
import sys
import types


def _late_bind_reconciliation_module_function(resolver):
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
    def call_current_reconciliation_module_function(*args, **kwargs):
        resolver_module = sys.modules.get(resolver_module_name)
        current_resolver = getattr(resolver_module, resolver_function_name, None)
        if not callable(current_resolver):
            current_resolver = resolver
        return current_resolver(*args, **kwargs)

    return call_current_reconciliation_module_function

_reconciliation_accessor_lock = threading.Lock()
_reconciliation_resolvers = {}
_reconciliation_loader_lock = threading.Lock()
_reconciliation_pending_loaders = {}   # insertion-ordered loader -> None; removed only after it returned


def register_reconciliation_lazy_loader(loader):
    """Register an idempotent home loader; every unresolved access runs it until one run has returned.

    A concurrent first-touch runs the loader too instead of finding the pending set already emptied while
    another thread is still importing the home: the import lock then makes it wait for the home's forwarders.
    A loader that raises stays pending, so the next access re-raises the real error, not "not wired".
    """
    with _reconciliation_loader_lock:
        _reconciliation_pending_loaders[loader] = None


def _run_reconciliation_pending_loaders():
    with _reconciliation_loader_lock:
        loaders = tuple(_reconciliation_pending_loaders)
    for loader in loaders:
        loader()
        with _reconciliation_loader_lock:
            _reconciliation_pending_loaders.pop(loader, None)


def __getattr__(attribute_name):
    """Materialize resolver APIs from their fixed ``set_``/``resolve_`` protocol."""
    if attribute_name.startswith("set_") and attribute_name.endswith("_resolver"):
        symbol_name = attribute_name[len("set_"):-len("_resolver")]

        def set_reconciliation_symbol_resolver(resolver):
            with _reconciliation_accessor_lock:
                _reconciliation_resolvers[symbol_name] = _late_bind_reconciliation_module_function(resolver)

        set_reconciliation_symbol_resolver.__name__ = attribute_name
        globals()[attribute_name] = set_reconciliation_symbol_resolver
        return set_reconciliation_symbol_resolver
    if attribute_name.startswith("resolve_"):
        symbol_name = attribute_name[len("resolve_"):]

        def resolve_reconciliation_symbol(*args, **kwargs):
            resolver = _reconciliation_resolvers.get(symbol_name)
            if resolver is None:
                _run_reconciliation_pending_loaders()
                resolver = _reconciliation_resolvers.get(symbol_name)
            if resolver is None:
                raise RuntimeError(f"reconciliation_accessors.{symbol_name} resolver not wired")
            return resolver(*args, **kwargs)

        resolve_reconciliation_symbol.__name__ = attribute_name
        globals()[attribute_name] = resolve_reconciliation_symbol
        return resolve_reconciliation_symbol
    raise AttributeError(attribute_name)
