"""Configuration declaration and environment accessor for capability catalogues."""

import os
from pathlib import Path

CAPABILITY_CATALOG_DIRECTORY_ENVIRONMENT_KEY = "SPENDGUARD_CAPABILITY_CATALOG_DIR"
CAPABILITY_CACHE_DIRECTORY = "capability-catalog"
CAPABILITY_CACHE_PARENT = "cache"
CAPABILITY_CATALOG_SETTING = dict(
    section="core", key="capability_catalog_directory", store="env",
    env=CAPABILITY_CATALOG_DIRECTORY_ENVIRONMENT_KEY, default=None, kind="path", secret=False,
    desc="Directory for compiled capability catalogues; defaults to the spendguard home cache.",
)


def configured_capability_catalog_directory():
    """Return the explicitly selected catalogue directory, if any."""
    value = os.environ.get(CAPABILITY_CATALOG_DIRECTORY_ENVIRONMENT_KEY)
    return Path(value) if value else None




def resolved_capability_catalog_directory():
    """Resolve the shared catalogue directory from the active configuration."""
    from . import active_spendguard_home

    directory = configured_capability_catalog_directory()
    if directory is None:
        directory = active_spendguard_home() / CAPABILITY_CACHE_PARENT / CAPABILITY_CACHE_DIRECTORY
    return directory.expanduser().resolve()

