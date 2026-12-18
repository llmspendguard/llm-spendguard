"""Unknown config-file entries must be visible without changing the file."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix='sg-test-config-undeclared-file-visibility-')
import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile

if not os.environ.get("SPENDGUARD_VISIBILITY_TEST_ISOLATED"):
    os.environ["SPENDGUARD_VISIBILITY_TEST_ISOLATED"] = "1"
    os.environ["SPENDGUARD_HOME"] = tempfile.mkdtemp(prefix="spendguard-visibility-")
    os.execv(sys.executable, [sys.executable, *sys.argv])

from spendguard import config, setup

UNDECLARED_TEST_VALUE = 37
UNDECLARED_TEST_TEXT = "example"


def verify_undeclared_file_visibility():
    assert os.environ.get("SPENDGUARD_HOME")
    assert config.HOME.resolve().is_relative_to(Path(tempfile.gettempdir()).resolve())
    config.CONFIG_JSON.parent.mkdir(parents=True, exist_ok=True)
    original = {"dispatch": {"unregistered_limit": UNDECLARED_TEST_VALUE},
                "unregistered_section": {"option": UNDECLARED_TEST_TEXT},
                "tripwire": {"declared_metered": {"declared_mapping_child": {}}}}
    content = json.dumps(original)
    config.CONFIG_JSON.write_text(content)
    config._cfg._cache = None
    captured = io.StringIO()
    with contextlib.redirect_stdout(captured):
        assert setup.cmd_config([]) == 0
    output = captured.getvalue()
    assert "dispatch.unregistered_limit" in output
    assert "unregistered_section.option" in output
    assert str(config.CONFIG_JSON) in output
    assert "tripwire.declared_metered.declared_mapping_child" not in output
    assert UNDECLARED_TEST_TEXT not in output
    assert config.CONFIG_JSON.read_text() == content


if __name__ == "__main__":
    verify_undeclared_file_visibility()
    print("OK test_config_undeclared_file_visibility")
