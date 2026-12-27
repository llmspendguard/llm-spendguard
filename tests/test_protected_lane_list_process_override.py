"""The declared environment variable for the protected-plan list applies to one process and never edits the saved list."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-protected-lane-list-process-override-")

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "src"
VARIABLE = "SPENDGUARD_SHED_LANES"
SAVED_LANE, OTHER_LANE = "claude-code", "codex"
READ = "from spendguard.store.configuration import config\nprint('|'.join(sorted(config.shed_lanes())))"
READ_BEFORE_SCHEMA = ("from spendguard.store.configuration import config_store\n"
                      "config_store._declared_settings_registry = None\n"
                      "print('|'.join(sorted(config_store.shed_lanes())))")


def protected_lanes_in_a_process(override, program=READ):
    with tempfile.TemporaryDirectory() as folder:
        settings = Path(folder) / "config.json"
        settings.write_text(json.dumps({"advisor": {"shed_lanes": SAVED_LANE}}), encoding="utf-8")
        saved = settings.read_bytes()
        environment = {**os.environ, "HOME": folder, "SPENDGUARD_HOME": folder, "PYTHONPATH": str(SOURCE),
                       "SPENDGUARD_NO_AUTOINSTALL": "1"}
        environment.pop(VARIABLE, None)
        if override is not None:
            environment[VARIABLE] = override
        done = subprocess.run([sys.executable, "-W", "ignore", "-c", program], env=environment, text=True,
                              capture_output=True, check=False)
        assert done.returncode == 0, done.stderr
        assert settings.read_bytes() == saved
        return {lane for lane in done.stdout.strip().split("|") if lane}


def test_the_override_replaces_the_saved_list_for_one_process():
    assert protected_lanes_in_a_process(OTHER_LANE) == {OTHER_LANE}
    assert protected_lanes_in_a_process(f"{OTHER_LANE}, {SAVED_LANE}") == {OTHER_LANE, SAVED_LANE}
    assert protected_lanes_in_a_process("none") == set()


def test_an_unset_or_empty_override_keeps_the_saved_protection():
    assert protected_lanes_in_a_process(None) == {SAVED_LANE}
    assert protected_lanes_in_a_process("") == {SAVED_LANE}


def test_a_read_before_the_schema_is_wired_keeps_the_saved_protection():
    assert protected_lanes_in_a_process(None, READ_BEFORE_SCHEMA) == {SAVED_LANE}


if __name__ == "__main__":
    for case in (test_the_override_replaces_the_saved_list_for_one_process,
                 test_an_unset_or_empty_override_keeps_the_saved_protection,
                 test_a_read_before_the_schema_is_wired_keeps_the_saved_protection):
        case()
        print("ok", case.__name__)
