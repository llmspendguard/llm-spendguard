"""Configuration declaration and environment accessor for capability catalogues."""

import os
from pathlib import Path

CAPABILITY_CATALOG_DIRECTORY_ENVIRONMENT_KEY = "SPENDGUARD_CAPABILITY_CATALOG_DIR"
CAPABILITY_CATALOG_SETTING = dict(
    section="core", key="capability_catalog_directory", store="env",
    env=CAPABILITY_CATALOG_DIRECTORY_ENVIRONMENT_KEY, default=None, kind="path", secret=False,
    desc="Directory for compiled capability catalogues; defaults to the spendguard home cache.",
)


def configured_capability_catalog_directory():
    """Return the explicitly selected catalogue directory, if any."""
    value = os.environ.get(CAPABILITY_CATALOG_DIRECTORY_ENVIRONMENT_KEY)
    return Path(value) if value else None




def resolve_config_schema_lazy_export(name, base_settings, config):
    """Resolve schema exports without importing catalogue settings during gate startup."""
    def resolved_settings():
        if CAPABILITY_CATALOG_SETTING not in base_settings:
            base_settings.append(CAPABILITY_CATALOG_SETTING)
        return base_settings

    def configured_agent_near_cap_threshold():
        declared = next(item for item in resolved_settings()
                        if item["section"] == "agent_spawn_gate" and item["key"] == "near_cap_remaining_pct")
        return float(config._cfg_get("agent_spawn_gate", "near_cap_remaining_pct", declared["default"]))

    def sections():
        out = {}
        for setting in resolved_settings():
            out.setdefault(setting["section"], []).append(setting)
        return out

    return {"SETTINGS": resolved_settings, "configured_agent_near_cap_threshold": lambda: configured_agent_near_cap_threshold,
            "sections": lambda: sections}[name]()
