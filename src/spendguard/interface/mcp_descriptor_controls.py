"""Daemon descriptor policy, pressure controls, and bracketed proof."""
import logging
import math
import resource
import time

import psutil

from spendguard.store.configuration import get_config_value, recycle_idle_ledger_connections
from pathlib import Path

MCP_FD_SOFT_LIMIT_DEFAULT = 4096
MCP_FD_HIGH_WATER_DEFAULT = 0.75
MCP_FD_POLL_DEFAULT_S = 1.0
MCP_FD_CONFIG_SECTION = "mcp"
MCP_FD_LOG = logging.getLogger(__name__)
MCP_CONNECTION_COUNT_KEYS = ("live_managed_connections", "transient_raw_ledger_connections")
MCP_LEDGER_AUXILIARY_SUFFIXES = ("-wal", "-shm")
# tests/test_sqlite_wal_descriptor_measurement.py measures 2 descriptors per WAL
# connection and 1 shared descriptor (3, 5, 7 for 1, 2, 3 connections).
PER_CONNECTION_LEDGER_FDS = 2
DEFERRED_PER_CLOSED_LEDGER_FDS = 1  # tests/test_sqlite_wal_descriptor_measurement.py
SHARED_LEDGER_FDS = 1
MCP_LEDGER_HIGH_WATER_KEY = "ledger_connection_high_water"




def _read_mcp_descriptor_connection_counts(reader):
    """Reject missing, malformed or inaccessible daemon accounting."""
    try:
        counts = reader()
        if not isinstance(counts, dict) or any(
                type(counts.get(key)) is not int or counts[key] < 0 for key in MCP_CONNECTION_COUNT_KEYS):
            return None
        high_water = counts.get(MCP_LEDGER_HIGH_WATER_KEY)
        if (type(high_water) is not int or high_water < sum(counts[key] for key in MCP_CONNECTION_COUNT_KEYS)):
            return None
        return counts
    except Exception:
        return None


def _sample_mcp_descriptor_bracket(process, family_paths, reader):
    before = _read_mcp_descriptor_connection_counts(reader)
    observed = sum(Path(entry.path).resolve() in family_paths for entry in process.open_files())
    total = process.num_fds()
    after = _read_mcp_descriptor_connection_counts(reader)
    if before is None or after is None:
        return observed, total, None
    live = sum(max(before[key], after[key]) for key in MCP_CONNECTION_COUNT_KEYS)
    high_water = max(before[MCP_LEDGER_HIGH_WATER_KEY], after[MCP_LEDGER_HIGH_WATER_KEY], live)
    bound = (PER_CONNECTION_LEDGER_FDS * live + DEFERRED_PER_CLOSED_LEDGER_FDS * (high_water - live)
             + SHARED_LEDGER_FDS)
    return observed, total, bound


def evaluate_mcp_descriptor_samples(process, ledger_path, reader, samples, spacing, soft_limit, fraction):
    """Sample all descriptors and classify the bracketed accounting evidence."""
    ledger_path = Path(ledger_path).resolve()
    family_paths = {ledger_path, *(Path(str(ledger_path) + suffix).resolve() for suffix in MCP_LEDGER_AUXILIARY_SUFFIXES)}
    readings = []
    for index in range(samples):
        if index:
            time.sleep(spacing)
        readings.append(_sample_mcp_descriptor_bracket(process, family_paths, reader))
    observed, total, bounds = map(list, zip(*readings, strict=True))
    valid = [(count, bound) for count, bound in zip(observed, bounds, strict=True) if bound is not None]
    if valid and all(count > bound for count, bound in valid):
        okay = False
    elif len(valid) != samples:
        okay = None
    else:
        okay = any(count <= bound for count, bound in valid) and max(total) < soft_limit * fraction
    return {"fd_ok": okay, "descriptor_counts": total, "ledger_samples": observed,
            "ledger_bounds": bounds, "ledger_path": str(ledger_path),
            "reason": None if okay else ("daemon did not report valid connection counts" if okay is None
                                          else "persistent ledger descriptor excess or headroom exhausted")}


class MCPDescriptorPressureError(RuntimeError):
    """The supervisor must replace a daemon that cannot recover descriptors."""


def mcp_descriptor_policy():
    """Read and validate operational policy before serving any requests."""
    target = int(get_config_value(MCP_FD_CONFIG_SECTION, "fd_soft_limit", MCP_FD_SOFT_LIMIT_DEFAULT))
    fraction = float(get_config_value(MCP_FD_CONFIG_SECTION, "fd_high_water_fraction", MCP_FD_HIGH_WATER_DEFAULT))
    interval = float(get_config_value(MCP_FD_CONFIG_SECTION, "fd_poll_interval_s", MCP_FD_POLL_DEFAULT_S))
    if target <= 0 or not math.isfinite(fraction) or not 0 < fraction < 1:
        raise ValueError("invalid MCP descriptor limit or high-water fraction")
    if not math.isfinite(interval) or interval <= 0:
        raise ValueError("invalid MCP descriptor polling interval")
    return target, fraction, interval


def raise_mcp_descriptor_soft_limit(target):
    """Raise the soft limit within the inherited hard limit; never lower it."""
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    permitted = target if hard == resource.RLIM_INFINITY else min(target, hard)
    if soft != resource.RLIM_INFINITY and permitted > soft:
        resource.setrlimit(resource.RLIMIT_NOFILE, (permitted, hard))
    effective, _ = resource.getrlimit(resource.RLIMIT_NOFILE)
    MCP_FD_LOG.info("MCP descriptor soft limit requested=%s effective=%s", target, effective)
    return effective


def enforce_mcp_descriptor_headroom(fraction):
    """Recycle idle handles, then stop serving if pressure remains."""
    soft, _ = resource.getrlimit(resource.RLIMIT_NOFILE)
    if soft == resource.RLIM_INFINITY:
        return
    process = psutil.Process()
    before = process.num_fds()
    if before < soft * fraction:
        return
    recycle_idle_ledger_connections()
    after = process.num_fds()
    MCP_FD_LOG.warning("MCP descriptor pressure: before=%s after=%s soft=%s", before, after, soft)
    if after >= soft * fraction:
        raise MCPDescriptorPressureError(
            f"MCP descriptor pressure persists after pool recycle: open={after} soft={soft}")

