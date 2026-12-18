"""Provider-independent resolver bridge for cross-domain measurement consumers."""

import threading




def _bind_measurement_accessor(resolver):
    from spendguard.platform import bind_accessor_module_function

    return bind_accessor_module_function(resolver)


_measurement_accessor_lock = threading.Lock()
_measurement_resolvers = {}
_measurement_loader_lock = threading.Lock()
_measurement_pending_loaders = {}   # insertion-ordered loader -> None; removed only after it returned


def register_measurement_lazy_loader(loader):
    """Register an idempotent home loader; every unresolved access runs it until one run has returned.

    A concurrent first-touch runs the loader too instead of finding the pending set already emptied while
    another thread is still importing the home: the import lock then makes it wait for the home's forwarders.
    A loader that raises stays pending, so the next access re-raises the real error, not "not wired".
    """
    with _measurement_loader_lock:
        _measurement_pending_loaders[loader] = None


def _run_measurement_pending_loaders():
    with _measurement_loader_lock:
        loaders = tuple(_measurement_pending_loaders)
    for loader in loaders:
        loader()
        with _measurement_loader_lock:
            _measurement_pending_loaders.pop(loader, None)


def __getattr__(attribute_name):
    """Materialize resolver APIs from their fixed ``set_``/``resolve_`` protocol."""
    if attribute_name.startswith("set_") and attribute_name.endswith("_resolver"):
        symbol_name = attribute_name[len("set_"):-len("_resolver")]

        def set_measurement_symbol_resolver(resolver):
            with _measurement_accessor_lock:
                _measurement_resolvers[symbol_name] = _bind_measurement_accessor(resolver)

        set_measurement_symbol_resolver.__name__ = attribute_name
        globals()[attribute_name] = set_measurement_symbol_resolver
        return set_measurement_symbol_resolver
    if attribute_name.startswith("resolve_"):
        symbol_name = attribute_name[len("resolve_"):]

        def resolve_measurement_symbol(*args, **kwargs):
            resolver = _measurement_resolvers.get(symbol_name)
            if resolver is None:
                _run_measurement_pending_loaders()
                resolver = _measurement_resolvers.get(symbol_name)
            if resolver is None:
                raise RuntimeError(f"measurement_accessors.{symbol_name} resolver not wired")
            return resolver(*args, **kwargs)

        resolve_measurement_symbol.__name__ = attribute_name
        globals()[attribute_name] = resolve_measurement_symbol
        return resolve_measurement_symbol
    raise AttributeError(attribute_name)
