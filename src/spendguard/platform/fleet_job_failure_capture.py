"""Run a fleet entry point and record uncaught failures in its bounded log."""

import importlib
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import runpy
import sys
import traceback

FLEET_JOB_FAILURE_LOG_MAX_BYTES = 5 * 1024 * 1024
FLEET_JOB_FAILURE_LOG_BACKUPS = 1
FLEET_JOB_FAILURE_RECORD_MAX_BYTES = FLEET_JOB_FAILURE_LOG_MAX_BYTES
FLEET_JOB_FAILURE_RECORD_MARKER_RESERVE_BYTES = 128
FLEET_JOB_FAILURE_RECORD_HEAD_BYTES = (FLEET_JOB_FAILURE_RECORD_MAX_BYTES - FLEET_JOB_FAILURE_RECORD_MARKER_RESERVE_BYTES) // 2
FLEET_JOB_FAILURE_RECORD_TAIL_BYTES = FLEET_JOB_FAILURE_RECORD_MAX_BYTES - FLEET_JOB_FAILURE_RECORD_MARKER_RESERVE_BYTES - FLEET_JOB_FAILURE_RECORD_HEAD_BYTES


def bound_fleet_job_failure_record(message):
    """Bound an operator log, which is not evidence for a model or decision."""
    encoded = message.encode("utf-8")
    if len(encoded) + 1 <= FLEET_JOB_FAILURE_RECORD_MAX_BYTES:
        return message
    head = encoded[:FLEET_JOB_FAILURE_RECORD_HEAD_BYTES].decode("utf-8", errors="ignore")
    tail = encoded[-FLEET_JOB_FAILURE_RECORD_TAIL_BYTES:].decode("utf-8", errors="ignore")
    elided = len(encoded) - len(head.encode("utf-8")) - len(tail.encode("utf-8"))
    return f"{head}\n[... {elided} bytes elided ...]\n{tail}"


def run_fleet_job_with_failure_capture(arguments):
    """Invoke a module or callable with the original arguments and preserve exit status."""
    label, log_path, mode, target, *target_arguments = arguments
    sys.argv = [target, *target_arguments]
    try:
        if mode == "module":
            runpy.run_module(target, run_name="__main__", alter_sys=True)
            return None
        if mode == "callable":
            module_name, callable_name = target.split(":", 1)
            entry_point = getattr(importlib.import_module(module_name), callable_name)
            entry_point()
            return None
        raise ValueError(f"Unknown fleet entry point mode: {mode}")
    except BaseException as error:
        if isinstance(error, SystemExit) and (error.code is None or error.code == 0):
            raise
        if isinstance(error, SystemExit):
            record_format = "Fleet job %s exited with code %s (Python: %s)"
            record_arguments = (label, error.code, sys.executable)
        else:
            record_format = "Fleet job %s failed (Python: %s)\n%s"
            record_arguments = (label, sys.executable, traceback.format_exc())
        Path(log_path).parent.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(log_path, maxBytes=FLEET_JOB_FAILURE_LOG_MAX_BYTES,
                                      backupCount=FLEET_JOB_FAILURE_LOG_BACKUPS, encoding="utf-8")
        try:
            record = logging.LogRecord(label, logging.ERROR, __file__, 0,
                                       record_format, record_arguments, None)
            message = logging.Formatter("%(asctime)s %(message)s").format(record)
            record.msg = bound_fleet_job_failure_record(message)
            record.args = ()
            handler.setFormatter(logging.Formatter("%(message)s"))
            handler.emit(record)
        finally:
            handler.close()
        raise


if __name__ == "__main__":
    sys.exit(run_fleet_job_with_failure_capture(sys.argv[1:]))
