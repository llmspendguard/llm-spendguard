"""Version-aware process identity verification shared by owner registries."""

import math

import psutil

WARM_OWNER_BOOT_EPSILON_S = 0.05
OWNER_LIVENESS_ALIVE = "alive"
OWNER_LIVENESS_DEAD = "dead"
OWNER_LIVENESS_UNKNOWN = "unknown"


def classify_recorded_owner_liveness(pid, recorded_create_time, recorded_psutil_version, process_provider=psutil):
    """Compare birth times only when recorded and observed by the same psutil version."""
    try:
        process = process_provider.Process(pid)
        if recorded_create_time is None or recorded_psutil_version != process_provider.__version__:
            return OWNER_LIVENESS_UNKNOWN
        recorded = float(recorded_create_time)
        observed = float(process.create_time())
        if not math.isfinite(recorded) or not math.isfinite(observed):
            return OWNER_LIVENESS_UNKNOWN
        return (OWNER_LIVENESS_DEAD if abs(observed - recorded) >= WARM_OWNER_BOOT_EPSILON_S
                else OWNER_LIVENESS_ALIVE)
    except process_provider.NoSuchProcess:
        return OWNER_LIVENESS_DEAD
    except Exception:
        return OWNER_LIVENESS_UNKNOWN


def foreign_process_error_origin(error):
    """Prefer an explicit exception cause; psutil can leave an access error in context only."""
    # The C extension's procargs failure can retain errno in the implicit chain.
    return error.__cause__ if error.__cause__ is not None else error.__context__
