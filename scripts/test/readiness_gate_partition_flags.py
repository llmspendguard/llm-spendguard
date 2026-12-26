"""Translate a declared readiness group into selfcheck CLI arguments."""

import argparse
import json
from pathlib import Path


def collect_readiness_partition_cli_flags(configuration, group_name):
    """Return arguments for one configured group without evaluating its gates."""
    groups = {**configuration["pre_evidence_groups"],
              configuration["evidence_group"]["name"]: configuration["evidence_group"]["gates"]}
    if group_name not in groups:
        raise ValueError(f"Unknown readiness partition: {group_name}")
    gates = groups[group_name]
    if not gates:
        raise ValueError(f"Empty readiness partition: {group_name}")
    tolerated = set(configuration["tolerate_unreviewed"])
    return [argument for gate in gates
            for argument in (("--gate-filter", gate, "--tolerate-unreviewed", gate)
                             if gate in tolerated else ("--gate-filter", gate))]


def readiness_partition_flags_main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--configuration", required=True, type=Path)
    parser.add_argument("--group", required=True)
    parser.add_argument("--output", required=True, type=Path)
    arguments = parser.parse_args()
    configuration = json.loads(arguments.configuration.read_text())
    flags = collect_readiness_partition_cli_flags(configuration, arguments.group)
    arguments.output.write_bytes(b"\0".join(flag.encode() for flag in flags) + b"\0")
    return 0


if __name__ == "__main__":
    raise SystemExit(readiness_partition_flags_main())
