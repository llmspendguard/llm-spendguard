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


def reclaim_owned_capability_catalog_directory(home):
    """Return the catalog path only when it is contained by the selected home."""
    lexical_home = Path(os.path.abspath(Path(home).expanduser()))
    home = lexical_home.resolve()
    configured = configured_capability_catalog_directory()
    directory = configured if configured is not None else home / CAPABILITY_CACHE_PARENT / CAPABILITY_CACHE_DIRECTORY
    directory = Path(os.path.abspath(directory.expanduser()))
    if not directory.is_relative_to(home) and not directory.is_relative_to(lexical_home):
        return None
    base = home if directory.is_relative_to(home) else lexical_home
    current = base
    for part in directory.relative_to(base).parts:
        current = current / part
        if current.is_symlink():
            return None
    return directory




def resolved_capability_catalog_directory():
    """Resolve the shared catalogue directory from the active configuration."""
    from . import active_spendguard_home

    directory = configured_capability_catalog_directory()
    if directory is None:
        directory = active_spendguard_home() / CAPABILITY_CACHE_PARENT / CAPABILITY_CACHE_DIRECTORY
    return directory.expanduser().resolve()
