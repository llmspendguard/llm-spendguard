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


def test_schema_uses_catalog_judge(tmp_path):
    import importlib
    from spendguard.store.configuration import config_schema

    catalog = tmp_path / "catalog.json"
    catalog.write_text(json.dumps({"advisor_defaults": {"judge_model": "catalog-judge"}}))
    with (patch.object(config_store, "ADVISOR_DEFAULTS_CATALOG_PATH", catalog),
          patch.object(config_store, "_cfg_get", return_value=None),
          patch.dict("os.environ", {}, clear=True)):
        importlib.reload(config_schema)
        setting = next(row for row in config_schema.SETTINGS
                       if row["section"] == "advisor" and row["key"] == "judge_model")
        assert setting["default"] == "catalog-judge"
    importlib.reload(config_schema)


def test_compaction_uses_catalog_judge():
    from spendguard.generate.spend_capture import compaction
    from spendguard import config, pricing, ui

    with (patch.object(config, "advisor_judge_model", return_value="catalog-judge"),
          patch.object(config, "_cfg_get", return_value=None),
          patch.object(compaction, "_recent_convo", return_value="conversation"),
          patch.object(compaction, "_tail_context", return_value=(None, None, None)),
          patch.object(pricing, "realtime_cost", return_value=0) as estimate,
          patch.object(ui, "estimate_only")):
        compaction.agentic_advise("fixture", run=False)
    assert estimate.call_args.args[0] == "catalog-judge"


if __name__ == "__main__":
    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as directory:
        test_advisor_judge_catalog_default_and_precedence(Path(directory))
        test_schema_uses_catalog_judge(Path(directory))
        test_compaction_uses_catalog_judge()
