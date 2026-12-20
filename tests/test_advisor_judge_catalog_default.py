"""Advisor judge resolves its shipped model from catalog data."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-advisor-judge-catalog-")

import json
from unittest.mock import patch

from spendguard.store.configuration import config_store


def test_advisor_judge_catalog_default_and_precedence(tmp_path):
    catalog = tmp_path / "catalog.json"
    catalog.write_text(json.dumps({"advisor_defaults": {"judge_model": "catalog-judge"}}))
    with patch.object(config_store, "ADVISOR_DEFAULTS_CATALOG_PATH", catalog, create=True), \
         patch.object(config_store, "_cfg_get", return_value=None), \
         patch.dict("os.environ", {}, clear=True):
        assert config_store.advisor_judge_model() == "catalog-judge"
    with patch.object(config_store, "_cfg_get", return_value="configured-judge"), \
         patch.dict("os.environ", {}, clear=True):
        assert config_store.advisor_judge_model() == "configured-judge"
    with patch.object(config_store, "_cfg_get", return_value="configured-judge"), \
         patch.dict("os.environ", {"SPENDGUARD_ADVISOR_JUDGE_MODEL": "env-judge"}, clear=True):
        assert config_store.advisor_judge_model() == "env-judge"
    shipped = json.loads(config_store.ADVISOR_DEFAULTS_CATALOG_PATH.read_text(encoding="utf-8"))
    with patch.object(config_store, "_cfg_get", return_value=None), patch.dict("os.environ", {}, clear=True):
        assert config_store.advisor_judge_model() == shipped["advisor_defaults"]["judge_model"]


if __name__ == "__main__":
    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as directory:
        test_advisor_judge_catalog_default_and_precedence(Path(directory))
