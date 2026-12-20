"""Doctor leaves an interrupted catalog transaction untouched."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-doctor-catalog-transaction-")

import base64
import contextlib
import io
import importlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

from spendguard.manage.admission import bulkgate, gate
from spendguard.store.configuration import config_store
from spendguard.store.reference_data import model_catalog


def test_doctor_catalog_interrupted_transaction_is_not_recovered():
    with tempfile.TemporaryDirectory() as directory, model_catalog.catalog_authoring_workspace(Path(directory)):
        paths = model_catalog._catalog_bundle_paths("seed")
        originals = {str(path): base64.b64encode(path.read_bytes()).decode("ascii") for path in paths}
        journal = paths[0].with_name(paths[0].name + model_catalog._CATALOG_TRANSACTION_SUFFIX)
        journal.write_text(json.dumps(originals))
        paths[0].write_bytes(b"interrupted catalog generation")
        before = {path: path.read_bytes() for path in (*paths, journal)}
        output = io.StringIO()
        with (patch.object(bulkgate, "require_eval", return_value=True),
              patch.object(config_store, "_cfg_get", return_value=None),
              patch.dict("os.environ", {}, clear=True), contextlib.redirect_stdout(output)):
            gate._report_doctor_eval_judge_policy()
        assert "NOT READY: recorded state unavailable: catalog pending recovery" in output.getvalue()
        assert {path: path.read_bytes() for path in (*paths, journal)} == before


def test_config_schema_import_does_not_recover_catalog():
    from spendguard.store.configuration import config_schema

    with tempfile.TemporaryDirectory() as directory, model_catalog.catalog_authoring_workspace(Path(directory)):
        paths = model_catalog._catalog_bundle_paths("seed")
        originals = {str(path): base64.b64encode(path.read_bytes()).decode("ascii") for path in paths}
        journal = paths[0].with_name(paths[0].name + model_catalog._CATALOG_TRANSACTION_SUFFIX)
        journal.write_text(json.dumps(originals))
        paths[0].write_bytes(b"interrupted catalog generation")
        before = {path: path.read_bytes() for path in (*paths, journal)}
        importlib.reload(config_schema)
        assert {path: path.read_bytes() for path in (*paths, journal)} == before
    importlib.reload(config_schema)


DOCTOR_TRANSACTION_TIMEOUT_SECONDS = 120


def test_doctor_cold_start_preserves_pending_catalog():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        package = root / "src" / "spendguard"
        shutil.copytree(Path(__file__).resolve().parents[1] / "src" / "spendguard", package,
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        copied_catalog = package / "store" / "reference_data"
        hook = "import spendguard\nspendguard.install()\n" if "sitecustomize" in sys.modules else ""
        (root / "src" / "sitecustomize.py").write_text(hook)
        with model_catalog.catalog_authoring_workspace(copied_catalog):
            paths = model_catalog._catalog_bundle_paths("seed")
            originals = {str(path): base64.b64encode(path.read_bytes()).decode("ascii") for path in paths}
            journal = paths[0].with_name(paths[0].name + model_catalog._CATALOG_TRANSACTION_SUFFIX)
            journal.write_text(json.dumps(originals))
            paths[0].write_bytes(b"interrupted catalog generation")
            before = {path: path.read_bytes() for path in (*paths, journal)}
            environment = dict(os.environ, HOME=str(root / "home"), SPENDGUARD_HOME=str(root / "spendguard"),
                               PYTHONUSERBASE=str(root / "userbase"), PYTHONPATH=str(root / "src"))
            for key in ("HOME", "SPENDGUARD_HOME", "PYTHONUSERBASE"):
                Path(environment[key]).mkdir()
            result = subprocess.run([sys.executable, "-m", "spendguard", "doctor"], cwd=root, env=environment,
                                    capture_output=True, text=True, timeout=DOCTOR_TRANSACTION_TIMEOUT_SECONDS)
            assert "doctor not checked: catalog pending recovery" in result.stdout, (result.returncode, result.stdout, result.stderr)
            assert {path: path.read_bytes() for path in (*paths, journal)} == before


if __name__ == "__main__":
    test_doctor_catalog_interrupted_transaction_is_not_recovered()
    test_config_schema_import_does_not_recover_catalog()
    test_doctor_cold_start_preserves_pending_catalog()
