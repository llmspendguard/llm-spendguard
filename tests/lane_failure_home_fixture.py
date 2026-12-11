"""Redirect lane-observation user state to a disposable, empty fixture home."""
import contextlib
from pathlib import Path
import tempfile
from unittest.mock import patch


@contextlib.contextmanager
def isolate_lane_failure_home():
    """Hide import-time home bindings and in-memory served-catalog state per cell."""
    from spendguard import config
    from spendguard.store.configuration import config_store, ledger_connection, provider_keys
    from spendguard.store.reference_data import catalog, model_catalog

    with tempfile.TemporaryDirectory(prefix="spendguard-agent-lane-fixture-") as directory:
        home = Path(directory)
        with (patch.object(config, "HOME", home),
              patch.object(config_store, "HOME", home),
              patch.object(ledger_connection, "HOME", home),
              patch.object(provider_keys, "HOME", home),
              patch.object(provider_keys, "KEYS_ENV", home / provider_keys.KEYS_ENV.name),
              patch.object(model_catalog, "_resolve_catalog_home", lambda: home),
              patch.object(catalog, "CATALOG_CACHE", str(home / Path(catalog.CATALOG_CACHE).name)),
              patch.object(catalog, "_CACHE_MEM", {"mtime": None, "data": None})):
            yield home
