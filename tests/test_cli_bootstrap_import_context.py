"""Normal user imports must retain eager public API initialization."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-cli-bootstrap-import-context-")
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory


USER_IMPORT_PROBE = '''def load():
    mod_name = "spendguard"
    import spendguard
    from spendguard.platform.cli_launch_context_detection import package_import_is_cli_launch
    assert not package_import_is_cli_launch()
    assert not spendguard._CLI_BOOTSTRAP_IS_LAZY
    assert callable(spendguard.require)
load()
'''
SUBMODULE_IMPORT_PROBE = '''from spendguard.interface.capability_surface_generation import build_capability_api_exports
import spendguard
assert not spendguard._CLI_BOOTSTRAP_IS_LAZY
assert callable(spendguard.estimate_cost)
assert build_capability_api_exports()
'''


def test_cli_bootstrap_excludes_user_import_contexts():
    with TemporaryDirectory() as temporary, TemporaryDirectory() as startup:
        root = Path(temporary)
        Path(startup, "sitecustomize.py").touch()
        environment = dict(os.environ, SPENDGUARD_HOME=str(root / "home"), SPENDGUARD_TEST_ISOLATED="1",
                           GATE_DISABLE="1", PYTHONNOUSERSITE="1", PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
                           PYTHONPATH=os.pathsep.join((startup, temporary, os.environ.get("PYTHONPATH", ""))))
        environment.pop("CODEX_SANDBOX", None)
        script = root / "user_script.py"
        script.write_text(USER_IMPORT_PROBE)
        package = root / "user_package"
        package.mkdir()
        (package / "__init__.py").touch()
        (package / "__main__.py").write_text(USER_IMPORT_PROBE)
        pytest_file = root / "test_user_import.py"
        pytest_file.write_text("def test_import():\n" + "".join("    " + line + "\n" for line in USER_IMPORT_PROBE.splitlines()))
        commands = ([sys.executable, "-c", USER_IMPORT_PROBE],
                    [sys.executable, "-c", SUBMODULE_IMPORT_PROBE],
                    [sys.executable, "-c", "import runpy, sys; runpy.run_path(sys.argv[1])", str(script)],
                    [sys.executable, "-m", "user_package"],
                    [sys.executable, "-m", "pytest", "-q", str(pytest_file)])
        for command in commands:
            result = subprocess.run(command, env=environment, capture_output=True, text=True, check=False)
            assert result.returncode == 0, (command, result.stdout, result.stderr)


if __name__ == "__main__":
    test_cli_bootstrap_excludes_user_import_contexts()
    print("PASS ordinary imports in direct, runpy, module and pytest contexts")
