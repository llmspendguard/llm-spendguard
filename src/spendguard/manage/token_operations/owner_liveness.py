"""Shared process identity verification and safe foreign-process field reads."""

import math

import psutil

PROCARGS_DEFECT_MESSAGE = "psutil KERN_PROCARGS2 defect"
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


def read_foreign_process_field(process, field_name):
    """Translate the chained psutil procargs defect into a per-process access gap."""
    try:
        return getattr(process, field_name)()
    except SystemError as error:
        cause = error.__cause__ if error.__cause__ is not None else error.__context__
        if isinstance(cause, (OSError, psutil.Error)):
            raise psutil.AccessDenied(pid=process.pid, msg=f"{PROCARGS_DEFECT_MESSAGE}: {cause}") from error
        raise
