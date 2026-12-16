"""Staged write failures propagate for every JSON update disposition."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)

from itertools import product
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from spendguard.store.configuration.config_store import update_json

STAGING_FAULT_RECORD_NAME = "record.json"
STAGING_FAULT_DIVISOR = 2


def verify_json_staging_fault_dispositions():
    original_write = Path.write_text
    with TemporaryDirectory(prefix=__name__) as directory:
        for rotate, replace, required, quarantine, in_place in product((False, True), repeat=5):
            target = Path(directory) / STAGING_FAULT_RECORD_NAME
            original_write(target, '{"original": true}')
            original = target.read_bytes()

            def fail_staged_json_write(path, data, *args, **kwargs):
                if path.suffix == ".tmp":
                    original_write(path, data[:len(data) // STAGING_FAULT_DIVISOR], *args, **kwargs)
                    raise InterruptedError("staged write interrupted")
                return original_write(path, data, *args, **kwargs)

            def change_json_payload(current, mutate_in_place=in_place):
                if mutate_in_place:
                    current["changed"] = True
                    return None
                return {"changed": True}

            with patch.object(Path, "write_text", fail_staged_json_write):
                try:
                    update_json(target, change_json_payload, keep_backups=0, rotate_previous=rotate,
                                replace_existing=replace, required=required, quarantine_unparseable=quarantine)
                except InterruptedError:
                    pass
                else:
                    raise AssertionError(f"staged fault not propagated: {rotate=}, {replace=}, {required=}, "
                                         f"{quarantine=}, {in_place=}")
            assert target.read_bytes() == original
            assert not list(target.parent.glob("*.tmp"))


if __name__ == "__main__":
    verify_json_staging_fault_dispositions()
    print("OK JSON staging faults propagate for every disposition")
