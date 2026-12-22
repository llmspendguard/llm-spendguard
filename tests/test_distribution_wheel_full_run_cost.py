"""Count target-wheel I/O across a complete offline distribution check."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix="sg-test-wheel-full-run-cost-")
from contextlib import ExitStack
import csv
import hashlib
import io
import json
from pathlib import Path
import tempfile
from unittest.mock import patch
import zipfile

from spendguard import distribution

WHEEL_FULL_RUN_VERSION = "8.7.6"
WHEEL_FULL_RUN_COMMIT = "full-run-fixture-commit"
WHEEL_FULL_RUN_POLICY = {"probe_timeout_s": 2.0, "install_timeout_s": 3.0}
WHEEL_FULL_RUN_CONSUMERS = 2


def test_distribution_full_run_wheel_read_hash_once():
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        target = {"sha": WHEEL_FULL_RUN_COMMIT, "version": WHEEL_FULL_RUN_VERSION,
                  "green_version": WHEEL_FULL_RUN_VERSION, "checkout": str(root)}
        cache = root / distribution.DISTRIBUTION_WHEELS_DIRECTORY
        version = target["version"]
        name = f"llm_spendguard-{version}-py3-none-any.whl"
        record_name = f"llm_spendguard-{version}.dist-info/RECORD"
        record = io.StringIO(newline="")
        csv.writer(record).writerows([["spendguard/__init__.py", "fixture-digest", "1"],
                                     [record_name, "", ""]])
        wheel = cache / target["sha"] / name
        wheel.parent.mkdir(parents=True)
        with zipfile.ZipFile(wheel, "w") as archive:
            archive.writestr(record_name, record.getvalue())
            archive.writestr(f"llm_spendguard-{version}.dist-info/METADATA", f"Metadata-Version: 2.1\nName: llm-spendguard\nVersion: {version}\n")
        content = wheel.read_bytes()
        provenance = json.dumps({"sha": target["sha"], "wheel_sha256": hashlib.sha256(content).hexdigest()})
        wheel.with_name(name + distribution.DISTRIBUTION_WHEEL_PROVENANCE_SUFFIX).write_text(provenance)
        # Both layouts represent the same target; HEAD reads the former flat cache.
        flat_wheel = cache / name
        flat_wheel.write_bytes(content)
        flat_wheel.with_name(name + distribution.DISTRIBUTION_WHEEL_PROVENANCE_SUFFIX).write_text(provenance)
        interpreters = []
        probes = {}
        for index in range(WHEEL_FULL_RUN_CONSUMERS):
            venv = root / str(index)
            python = str(venv / "bin" / "python")
            site = str(venv / "site-packages")
            interpreters.append({"python": python, "venv": str(venv), "kind": "venv"})
            probes[python] = {"confirmed": True, "version": version, "metadata_version": version,
                              "sha": None, "dirty": False, "gate_enforcing": True,
                              "installed_record": record.getvalue(), "loaded_from_distribution": True,
                              "import_path": str(Path(site) / "spendguard" / "__init__.py"),
                              "site_packages": [site]}
        inventory = {"interpreters": interpreters, "gaps": []}
        install = {"install_kind": "wheel", "wheel_version": version}
        planned = [(item["python"], item, install, False, None) for item in interpreters]
        counters = {"reads": 0, "hashes": 0}
        real_open = io.open
        real_sha256 = hashlib.sha256
        def count_wheel_opens(path, *args, **kwargs):
            if isinstance(path, (str, Path)) and Path(path) in (wheel, flat_wheel):
                counters["reads"] += 1
            return real_open(path, *args, **kwargs)
        def count_wheel_hashes(data=b"", *args, **kwargs):
            if data == content:
                counters["hashes"] += 1
            return real_sha256(data, *args, **kwargs)
        with ExitStack() as stack:
            replacements = [
                (distribution.config, "HOME", root),
                (distribution, "resolve_distribution_target", lambda **_: target),
                (distribution, "distribution_policy", lambda: WHEEL_FULL_RUN_POLICY),
                (distribution, "review_distribution_pending_restores", lambda **_: []),
                (distribution, "sweep_distribution_interpreter_retirements", lambda *_, **__: []),
                (distribution.consumer_audit, "audit_consumer_workspaces", lambda *_, **__: {"consumers": [], "pruned_at_depth": []}),
                (distribution, "discover_distribution_inventory", lambda *_, **__: (inventory, None)),
                (distribution, "plan_distribution_interpreter_sources", lambda *_, **__: planned),
                (distribution, "probe_distribution_interpreter", lambda python, _policy: probes[python]),
                (distribution, "attest_distribution_api_consumers", lambda *_, **__: []),
                (distribution, "attest_distribution_daemons", lambda *_, **__: []),
                (distribution, "attest_distribution_host", lambda *_, **__: distribution.distribution_surface_row("host", "host", True, True)),
            ]
            for owner, name, value in replacements:
                stack.enter_context(patch.object(owner, name, value))
            stack.enter_context(patch.object(io, "open", side_effect=count_wheel_opens))
            stack.enter_context(patch.object(hashlib, "sha256", side_effect=count_wheel_hashes))
            result = distribution.distribute_fleet(check=True, roots=[], settings={})
        rows = [row for row in result["surfaces"] if row["surface"] in probes]
        assert len(rows) == WHEEL_FULL_RUN_CONSUMERS, result
        assert all(row["on_version"] for row in rows), rows
        assert counters == {"reads": 1, "hashes": 1}, counters


if __name__ == "__main__":
    test_distribution_full_run_wheel_read_hash_once()
