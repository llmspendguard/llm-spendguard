"""End-to-end proof that reclaim resumes a large traversal within each tick."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-reclaim-manifest-budget-")

from pathlib import Path
import tempfile
import time
from unittest.mock import patch

from spendguard.manage.token_operations import lane_queue
from spendguard.platform import (
    home_reclaim, home_reclaim_allocation_ownership, home_reclaim_manifest_evidence,
    home_reclaim_processing, home_reclaim_scan, home_reclaim_walk_manifest,
)
from spendguard.platform.home_reclaim_walk_manifest import ReclaimWalkManifest

RECLAIM_BUDGET_SECONDS = 0.25
RECLAIM_DIRECTORY_COUNT = 100
RECLAIM_FILES_PER_DIRECTORY = 500
RECLAIM_TICK_LIMIT = RECLAIM_DIRECTORY_COUNT * 2 + 2
RECLAIM_BUDGET_MOCK_LSOF_RESERVE_SECONDS = 0.0
RECLAIM_BUDGET_DIRECTORY_SECONDS = RECLAIM_BUDGET_SECONDS / 3


def test_reclaim_manifest_tick_budget():
    with tempfile.TemporaryDirectory() as scratch:
        home = Path(scratch)
        candidate = home / "distribution-checkouts" / "candidate"
        candidate.mkdir(parents=True)
        for directory_number in range(RECLAIM_DIRECTORY_COUNT):
            directory = candidate / str(directory_number)
            directory.mkdir()
            for file_number in range(RECLAIM_FILES_PER_DIRECTORY):
                (directory / str(file_number)).touch()
        units = []
        ticks = []
        original_unit = ReclaimWalkManifest.list_next_directory
        fake_clock = [0.0]
        phase_times = {}
        selection_details = {}

        def measure_selection_detail(name, function):
            def measured_detail(*args, **kwargs):
                started = time.monotonic()
                try:
                    return function(*args, **kwargs)
                finally:
                    selection_details[name] = selection_details.get(name, 0.0) + time.monotonic() - started
            return measured_detail

        def measure_phase(name, function):
            def measured(*args, **kwargs):
                started = time.monotonic()
                try:
                    return function(*args, **kwargs)
                finally:
                    phase_times[name] = phase_times.get(name, 0.0) + time.monotonic() - started
            return measured

        def timed_unit(manifest):
            started = time.monotonic()
            try:
                return original_unit(manifest)
            finally:
                fake_clock[0] += RECLAIM_BUDGET_DIRECTORY_SECONDS
                units.append(time.monotonic() - started)

        with patch.object(time, "monotonic", side_effect=lambda: fake_clock[0]), \
             patch.object(home_reclaim_manifest_evidence, "reclaim_manifest_evidence",
                          measure_selection_detail("evidence", home_reclaim_manifest_evidence.reclaim_manifest_evidence)), \
             patch.object(home_reclaim_scan, "scan_reclaim_manifest_candidate",
                          measure_selection_detail("manifest_candidate", home_reclaim_scan.scan_reclaim_manifest_candidate)), \
             patch.object(lane_queue, "record_background_maintenance_outcome",
                          measure_phase("maintenance_record", lane_queue.record_background_maintenance_outcome)), \
             patch.object(home_reclaim_processing, "process_reclaim_selection",
                          measure_phase("selection", home_reclaim_processing.process_reclaim_selection)), \
             patch.object(home_reclaim_walk_manifest, "sweep_orphan_reclaim_walk_manifests",
                          measure_phase("orphan_sweep", home_reclaim_walk_manifest.sweep_orphan_reclaim_walk_manifests)), \
             patch.object(home_reclaim_allocation_ownership, "capture_reclaim_budgeted_open_paths",
                          measure_phase("open_paths", home_reclaim_allocation_ownership.capture_reclaim_budgeted_open_paths)), \
             patch.object(ReclaimWalkManifest, "list_next_directory", timed_unit), \
             patch("spendguard.store.configuration.home_dir", return_value=home), \
             patch.object(home_reclaim, "RECLAIM_LSOF_RESERVE_SECONDS_DEFAULT", RECLAIM_BUDGET_MOCK_LSOF_RESERVE_SECONDS), \
             patch.object(home_reclaim_allocation_ownership, "_reclaim_lsof_peak_seconds", RECLAIM_BUDGET_MOCK_LSOF_RESERVE_SECONDS), \
             patch("spendguard.platform.home_reclaim_allocation_ownership.capture_reclaim_open_paths", return_value=set()):
            for _ in range(RECLAIM_TICK_LIMIT):
                phase_times.clear()
                selection_details.clear()
                started = time.monotonic()
                report = lane_queue.run_recorded_background_maintenance(
                    "home_reclaim", lambda started=started: home_reclaim.reclaim_home_artifacts(
                        home=str(home), _deadline_at=started + RECLAIM_BUDGET_SECONDS))
                ticks.append(time.monotonic() - started)
                phases = dict(phase_times)
                phases["other"] = ticks[-1] - sum(phases.values())
                print(f"reclaim tick phase seconds: total={ticks[-1]:.6f} {phases} selection_detail={selection_details}",
                      flush=True)
                if report.get("status") != "deferred":
                    break
                status = lane_queue.read_background_maintenance_status()["latest"]["home_reclaim"]
                assert status["result"]["status"] == "deferred" and status["error"] is None
            else:
                raise AssertionError("reclaim did not finish across bounded ticks")
            bounded = report["categories"]["distribution_checkouts"]
            bounded_units = list(units)
            unbounded = home_reclaim.reclaim_home_artifacts(home=str(home))["categories"]["distribution_checkouts"]
        assert len(ticks) > 1, ticks
        assert bounded_units, "the reclaim entry point never used the manifest"
        assert max(ticks) <= RECLAIM_BUDGET_SECONDS + max(bounded_units), (ticks, max(bounded_units))
        assert bounded == unbounded, (bounded, unbounded)
        print(f"reclaim tick seconds: {ticks}; largest directory unit seconds: {max(bounded_units)}")


if __name__ == "__main__":
    test_reclaim_manifest_tick_budget()
