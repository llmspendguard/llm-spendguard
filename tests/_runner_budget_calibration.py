"""Shared machine-speed calibration for isolated test runners and their children."""
import math
import os
import time


RUNNER_YARDSTICK_ITERATIONS = 10_000_000
RUNNER_YARDSTICK_MODULUS = 1_000_000_007
# Measured 2026-10-21 on the reference dev machine, gated Python 3.11,
# time.monotonic around runner_budget_cpu_yardstick, without coverage tracing.
RUNNER_YARDSTICK_BASELINE_S = 0.3443317089986522
MIN_RUNNER_SCALE = 1.0
RUNNER_BUDGET_SCALE_ENV = "SPENDGUARD_RUNNER_BUDGET_SCALE"
# How long a test may wait for a step that has already been arranged to happen.
# It only turns a hang into a failure; no assertion may depend on its length.
TEST_HANG_GUARD_SECONDS = 30.0
# The file-budget gate still rejects work beyond its calibrated duration.
# An upper clamp made normal CPU work fail when controller contention exceeded it.


class RunnerBudgetCalibrationError(RuntimeError):
    """Calibration cannot establish a finite positive compute measurement."""


def effective_runner_budget_scale():
    """Return the validated runner budget scale with a reference-speed floor."""
    raw_scale = os.environ.get(RUNNER_BUDGET_SCALE_ENV, "1.0")
    try:
        parsed_scale = float(raw_scale)
    except ValueError as error:
        raise RunnerBudgetCalibrationError(f"invalid runner budget scale: {raw_scale!r}") from error
    if not math.isfinite(parsed_scale) or parsed_scale <= 0:
        raise RunnerBudgetCalibrationError(f"invalid runner budget scale: {raw_scale!r}")
    return max(MIN_RUNNER_SCALE, parsed_scale)


def scaled_test_hang_guard_seconds():
    """Return the shared hang guard for a wait whose outcome is asserted by order, not by speed."""
    return TEST_HANG_GUARD_SECONDS * effective_runner_budget_scale()


def runner_budget_scale_from_environment_or_measurement():
    """Return the dispatched runner's scale, measuring it when running standalone."""
    if os.environ.get(RUNNER_BUDGET_SCALE_ENV) is not None:
        return effective_runner_budget_scale()
    _, measured_scale = measure_isolated_runner_budget_scale()
    return measured_scale


def runner_budget_cpu_yardstick():
    """Fixed pure integer CPU work: no I/O, randomness, sleeps or dependencies."""
    yardstick_accumulator = 0
    for yardstick_index in range(RUNNER_YARDSTICK_ITERATIONS):
        yardstick_accumulator = (
            yardstick_accumulator + yardstick_index * yardstick_index
        ) % RUNNER_YARDSTICK_MODULUS
    return yardstick_accumulator


def measure_isolated_runner_budget_scale():
    """Measure the machine-speed multiplier on a runner controller."""
    yardstick_started = time.monotonic()
    runner_budget_cpu_yardstick()
    yardstick_elapsed = time.monotonic() - yardstick_started
    if not math.isfinite(yardstick_elapsed) or yardstick_elapsed <= 0:
        raise RunnerBudgetCalibrationError(f"invalid yardstick elapsed: {yardstick_elapsed!r}")
    if not math.isfinite(RUNNER_YARDSTICK_BASELINE_S) or RUNNER_YARDSTICK_BASELINE_S <= 0:
        raise RunnerBudgetCalibrationError("invalid reference yardstick baseline")
    measured_scale = max(MIN_RUNNER_SCALE, yardstick_elapsed / RUNNER_YARDSTICK_BASELINE_S)
    return yardstick_elapsed, measured_scale
