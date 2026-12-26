#!/usr/bin/env python3
"""Refresh shard weights from CI observation artifacts or a complete local gate log."""
import argparse
from collections import defaultdict
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import re
import statistics

GATE_DURATION_RECENT_OBSERVATIONS = 10
GATE_DURATION_LOCAL_MODES = ("hook-less CI", "hooked development")
GATE_DURATION_RECORD_DIRECTORY = "gate-duration-records"
GATE_DURATION_TEST_DIRECTORY = Path(__file__).resolve().parents[2] / "tests"
GATE_DURATION_TEST_PATTERN = "test_*.py"
GATE_DURATION_RUNNER_FILENAME = "test_runner.py"
GATE_DURATION_NODEID_PREFIX = "tests/test_runner.py::test_script["
GATE_DURATION_NODEID_SUFFIX = "]"
GATE_DURATION_SUITE_SUMMARY = re.compile(r"^OK: ([0-9]+)/([0-9]+) files passed$")
GATE_DURATION_LOCAL_LINE = re.compile(r"^\[file\] PASS: ([^/\s]+\.py) \(([0-9]+(?:\.[0-9]+)?)s\)$")


def gate_duration_time(value):
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.utcoffset() is None:
        raise ValueError("observation timestamp must include a timezone")
    return parsed.astimezone(timezone.utc)


def gate_duration_observation(record):
    if set(record) != {"nodeid", "seconds", "observed_at"}:
        raise ValueError("invalid duration observation fields")
    nodeid, seconds = record["nodeid"], record["seconds"]
    if (not isinstance(nodeid, str) or not nodeid.startswith(GATE_DURATION_NODEID_PREFIX)
            or not nodeid.endswith(GATE_DURATION_NODEID_SUFFIX)):
        raise ValueError("invalid subprocess nodeid")
    if type(seconds) not in (int, float) or not math.isfinite(seconds) or seconds < 0:
        raise ValueError("invalid observed duration")
    return nodeid, float(seconds), gate_duration_time(record["observed_at"])


def gate_duration_read_records(paths):
    observations = []
    for directory in paths:
        directory = Path(directory)
        record_directories = ([directory] if directory.name == GATE_DURATION_RECORD_DIRECTORY
                              else sorted(path for path in directory.rglob(GATE_DURATION_RECORD_DIRECTORY)
                                          if path.is_dir()))
        for record_directory in record_directories:
            for path in sorted(record_directory.glob("*.json")):
                observations.append(gate_duration_observation(json.loads(path.read_text())))
    if not observations:
        raise ValueError("no duration records found")
    return observations


def gate_duration_read_local_log(path):
    local = defaultdict(list)
    per_mode = {}
    completed = set()
    active_mode = None
    for line in Path(path).read_text().splitlines():
        for mode in GATE_DURATION_LOCAL_MODES:
            if line == f"[{mode}] starting":
                if active_mode is not None or mode in per_mode:
                    raise ValueError(f"overlapping or repeated local mode: {mode}")
                per_mode[mode] = set()
                active_mode = mode
            elif line == f"[{mode}] PASS: all files passed" and active_mode == mode:
                completed.add(mode)
                active_mode = None
        match = GATE_DURATION_LOCAL_LINE.fullmatch(line)
        if active_mode and line.startswith("[file] FAIL:"):
            raise ValueError(f"local mode contains a failed file: {active_mode}")
        if match and active_mode:
            nodeid = GATE_DURATION_NODEID_PREFIX + match.group(1) + GATE_DURATION_NODEID_SUFFIX
            if nodeid in per_mode[active_mode]:
                raise ValueError(f"duplicate local observation in {active_mode}: {nodeid}")
            local[nodeid].append(float(match.group(2)))
            per_mode[active_mode].add(nodeid)
    if not local:
        raise ValueError("no successful file durations found in local log")
    if completed != set(per_mode):
        raise ValueError("local log lacks successful completion for every started mode")
    if len({frozenset(seen) for seen in per_mode.values()}) != 1:
        raise ValueError("local modes contain different file inventories")
    medians = {nodeid: statistics.median(values) for nodeid, values in local.items()}
    observed_at = datetime.fromtimestamp(Path(path).stat().st_mtime, timezone.utc)
    return [(nodeid, seconds, observed_at) for nodeid, seconds in medians.items()]


def gate_duration_read_partial_suite_log(path, expected, recorded):
    """Accept a complete passing selected chunked-suite run, supplementing CI records."""
    lines = Path(path).read_text().splitlines()
    local = {}
    for line in lines:
        match = GATE_DURATION_LOCAL_LINE.fullmatch(line)
        if match:
            nodeid = GATE_DURATION_NODEID_PREFIX + match.group(1) + GATE_DURATION_NODEID_SUFFIX
            if nodeid in local:
                raise ValueError(f"duplicate local observation: {nodeid}")
            local[nodeid] = float(match.group(2))
    summary = GATE_DURATION_SUITE_SUMMARY.fullmatch(lines[-1]) if lines else None
    if (not summary or int(summary.group(1)) != int(summary.group(2))
            or int(summary.group(1)) != len(local) + 1
            or not any(line.startswith("[chaos] PASS: ") for line in lines)
            or any(line.startswith(("[file] FAIL:", "[chaos] FAIL:")) for line in lines)):
        raise ValueError("local chunked-suite log lacks a complete passing result")
    missing = sorted(expected - recorded - local.keys())
    if missing:
        raise ValueError(f"local chunked-suite log lacks {len(missing)} unrecorded files: {missing}")
    observed_at = datetime.fromtimestamp(Path(path).stat().st_mtime, timezone.utc)
    return [(nodeid, seconds, observed_at) for nodeid, seconds in local.items() if nodeid not in recorded]


def gate_duration_expected_nodes(durations, test_directory):
    active = {GATE_DURATION_NODEID_PREFIX + path.name + GATE_DURATION_NODEID_SUFFIX
              for path in Path(test_directory).glob(GATE_DURATION_TEST_PATTERN)
              if path.name != GATE_DURATION_RUNNER_FILENAME}
    return active.intersection(durations)


def gate_duration_recent_median(samples):
    """Return the median of the most recent dated observations."""
    ordered = sorted(samples, key=lambda sample: sample[0], reverse=True)
    return statistics.median(seconds for _, seconds in ordered[:GATE_DURATION_RECENT_OBSERVATIONS])


def regenerate_gate_duration_manifest(manifest, observations, expected):
    grouped = defaultdict(list)
    for nodeid, seconds, observed_at in observations:
        grouped[nodeid].append((observed_at, seconds))
    if not grouped:
        raise ValueError("no duration observations")
    missing = sorted(expected - grouped.keys())
    if missing:
        raise ValueError(f"duration records missing {len(missing)} previously timed files: {missing}")
    if not expected:
        raise ValueError("no previously timed active files to verify")
    updated = dict(manifest)
    updated["durations"] = dict(manifest["durations"])
    for nodeid, samples in grouped.items():
        updated["durations"][nodeid] = gate_duration_recent_median(samples)
    updated["updated_at"] = min(max(time for time, _ in grouped[nodeid]) for nodeid in expected).isoformat()
    return updated


def gate_duration_regenerator_main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--tests-directory", type=Path, default=GATE_DURATION_TEST_DIRECTORY)
    parser.add_argument("--records", nargs="+", type=Path)
    parser.add_argument("--local-log", nargs="+", type=Path)
    args = parser.parse_args()
    manifest = json.loads(args.manifest.read_text())
    expected = gate_duration_expected_nodes(manifest["durations"], args.tests_directory)
    if not args.records and not args.local_log:
        parser.error("at least one of --records or --local-log is required")
    active = {GATE_DURATION_NODEID_PREFIX + path.name + GATE_DURATION_NODEID_SUFFIX
              for path in args.tests_directory.glob(GATE_DURATION_TEST_PATTERN)
              if path.name != GATE_DURATION_RUNNER_FILENAME}
    if args.records and args.local_log:
        observations = gate_duration_read_records(args.records)
        observations = [item for item in observations if item[0] in active]
        recorded = {nodeid for nodeid, _, _ in observations}
        local_observations = []
        for log in args.local_log:
            if any(line == f"[{mode}] starting" for line in log.read_text().splitlines()
                   for mode in GATE_DURATION_LOCAL_MODES):
                local_observations += gate_duration_read_local_log(log)
            else:
                local_observations += gate_duration_read_partial_suite_log(log, set(), recorded)
        local_observations = [item for item in local_observations if item[0] not in recorded]
        missing = active - recorded - {item[0] for item in local_observations}
        if missing:
            raise ValueError(f"local logs lack {len(missing)} unrecorded files: {sorted(missing)}")
        observations += local_observations
    elif args.local_log:
        observations = [item for log in args.local_log for item in gate_duration_read_local_log(log)]
    else:
        observations = gate_duration_read_records(args.records)
    updated = regenerate_gate_duration_manifest(manifest, observations, expected)
    updated["durations"] = {nodeid: seconds for nodeid, seconds in updated["durations"].items()
                            if not nodeid.startswith(GATE_DURATION_NODEID_PREFIX) or nodeid in active}
    args.manifest.write_text(json.dumps(updated, indent=2, sort_keys=True) + "\n")
    print(f"updated {len({item[0] for item in observations})} files; oldest latest observation {updated['updated_at']}")


if __name__ == "__main__":
    gate_duration_regenerator_main()
