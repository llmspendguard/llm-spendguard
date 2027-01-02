"""The model used when the caller names none is ONE declared setting: advisor.default_model (chat) and
advisor.embed_model (embeddings), both resolved through the configuration schema (env > config.json > schema
default). The unnamed-call built-in default is the owner-pinned gpt-6-luna; the advisor's reasoning default tracks
the newest opus generation the catalog names. Fails on a tree where these are undeclared _cfg_get overrides.
Hermetic and offline."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-declared-default-model-setting-")
import os
import sys
import tempfile

os.environ["SPENDGUARD_HOME"] = tempfile.mkdtemp(prefix="spendguard-declared-default-model-")
os.environ["SPENDGUARD_TEST_ISOLATED"] = "1"
os.environ["SPENDGUARD_NO_AUTOINSTALL"] = "1"
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from spendguard.store.reference_data import model_catalog  # noqa: E402
from spendguard.generate.execution import adapters, embeddings  # noqa: E402
from spendguard.store.configuration import config, config_store  # noqa: E402
from spendguard.store.configuration.config_schema import SETTINGS  # noqa: E402

fails = []


def ck(name, cond, extra=""):
    print(("  [OK] " if cond else "  [FAIL] ") + name + (f"  — {extra}" if extra and not cond else ""))
    if not cond:
        fails.append(name)


def _spec(section, key):
    return next((entry for entry in SETTINGS if entry["section"] == section and entry["key"] == key), None)


def _cheapest_priced_routable_chat():
    """Mirror of the fallback scan (the existing behaviour for an unusable declared model), derived independently."""
    rows = []
    for record_id, record in model_catalog.all_records(offered_only=True).items():
        capabilities = record.get("capabilities") or {}
        model_id = record.get("metered_id") or record_id
        price_in = (record.get("price") or {}).get("in_")
        if capabilities.get("mode") == "chat" and price_in is not None:
            try:
                adapters.provider_for(model_id)
            except ValueError:
                continue
            rows.append(((record.get("availability") or {}).get("state", "current") != "current", price_in, model_id))
    rows.sort()
    return rows[0][2]


def test_chat_default_model_is_declared():
    spec = _spec("advisor", "default_model")
    ck("advisor.default_model is declared in the configuration schema", spec is not None)
    if spec is None:
        return
    ck("its environment override follows the section's naming convention",
       spec.get("env") == "SPENDGUARD_DEFAULT_MODEL", str(spec.get("env")))
    ck("its store is config.json advisor.default_model",
       spec.get("store") == "config.json:advisor.default_model", str(spec.get("store")))
    ck("its built-in default is the owner-pinned gpt-6-luna", spec.get("default") == "gpt-6-luna",
       str(spec.get("default")))
    ck("the built-in default comes from a named constant, not a literal",
       spec.get("default") == getattr(config, "UNNAMED_CALL_DEFAULT_MODEL", None))


def test_embed_model_is_declared():
    spec = _spec("advisor", "embed_model")
    ck("advisor.embed_model is declared in the configuration schema", spec is not None)
    if spec is None:
        return
    ck("its environment override follows the section's naming convention",
       spec.get("env") == "SPENDGUARD_EMBED_MODEL", str(spec.get("env")))
    ck("its schema default is unset (catalog resolution stays the default behaviour)",
       spec.get("default") is None, str(spec.get("default")))


def test_unnamed_call_uses_declared_default():
    os.environ.pop("SPENDGUARD_DEFAULT_MODEL", None)
    ck("an unnamed chat call resolves to the declared default",
       adapters._chat_default_model() == "gpt-6-luna", adapters._chat_default_model())
    resolution = getattr(adapters, "_chat_default_model_resolution", None)
    ck("the default resolution explains itself to the caller", resolution is not None)
    if resolution is None:
        return
    model, reason = resolution()
    ck("the caller is told the declared default was used",
       model == "gpt-6-luna" and reason == "declared advisor.default_model", str((model, reason)))


def test_declared_env_override_wins():
    os.environ["SPENDGUARD_DEFAULT_MODEL"] = "claude-haiku-4-5"
    try:
        ck("SPENDGUARD_DEFAULT_MODEL overrides the built-in default",
           adapters._chat_default_model() == "claude-haiku-4-5", adapters._chat_default_model())
    finally:
        del os.environ["SPENDGUARD_DEFAULT_MODEL"]


def test_unusable_declared_model_falls_back_with_reason():
    expected = _cheapest_priced_routable_chat()
    os.environ["SPENDGUARD_DEFAULT_MODEL"] = "provider:configured-chat"
    try:
        resolution = getattr(adapters, "_chat_default_model_resolution", None)
        if resolution is None:
            ck("a declared model that is not priced/routable falls back to the cheapest priced routable chat model",
               adapters._chat_default_model() == expected, adapters._chat_default_model())
            return
        model, reason = resolution()
        ck("a declared model that is not priced/routable falls back to the cheapest priced routable chat model",
           model == expected, str((model, expected)))
        ck("the caller is told which model was used and why",
           "provider:configured-chat" in reason and "fell back" in reason, reason)
    finally:
        del os.environ["SPENDGUARD_DEFAULT_MODEL"]


def test_config_file_declared_override_wins():
    import json
    config_json = config.CONFIG_JSON
    config_json.parent.mkdir(parents=True, exist_ok=True)
    config_json.write_text(json.dumps({"advisor": {"default_model": "claude-haiku-4-5"}}))
    try:
        config_store.cfg_invalidate()
        ck("config.json advisor.default_model overrides the built-in default",
           adapters._chat_default_model() == "claude-haiku-4-5", adapters._chat_default_model())
    finally:
        config_json.unlink()
        config_store.cfg_invalidate()


def test_embed_default_reads_declared_setting():
    os.environ.pop("SPENDGUARD_EMBED_MODEL", None)
    oai = model_catalog.embedding_models("openai")
    ck("unset advisor.embed_model keeps the catalog resolution",
       embeddings._embed_default_model() == (oai[0][1] if oai else embeddings._DEFAULT_EMBED_MODEL),
       embeddings._embed_default_model())
    os.environ["SPENDGUARD_EMBED_MODEL"] = "gemini-embedding-001"
    try:
        ck("SPENDGUARD_EMBED_MODEL overrides the catalog resolution",
           embeddings._embed_default_model() == "gemini-embedding-001", embeddings._embed_default_model())
    finally:
        del os.environ["SPENDGUARD_EMBED_MODEL"]


def test_advisor_reasoning_default_remains_offered():
    spec = _spec("advisor", "model")
    ck("advisor.model stays declared", spec is not None)
    if spec is None:
        return
    records = model_catalog.all_records()
    reasoning_default = getattr(config, "ADVISOR_REASONING_DEFAULT_MODEL", None)
    ck("its schema default retains the approved reasoning default while it is offered",
       reasoning_default in records and not model_catalog.catalog_model_stopped(records[reasoning_default]),
       str(reasoning_default))
    ck("the schema default comes from a named constant, not a literal",
       spec.get("default") == getattr(config, "ADVISOR_REASONING_DEFAULT_MODEL", None))
    os.environ.pop("SPENDGUARD_ADVISOR_MODEL", None)
    ck("advisor_model() default tracks the same named constant",
       config_store.advisor_model() == reasoning_default, config_store.advisor_model())
    os.environ["SPENDGUARD_ADVISOR_MODEL"] = "claude-haiku-4-5"
    try:
        ck("SPENDGUARD_ADVISOR_MODEL still wins", config_store.advisor_model() == "claude-haiku-4-5",
           config_store.advisor_model())
    finally:
        del os.environ["SPENDGUARD_ADVISOR_MODEL"]


def test_recall_model_is_declared_and_current():
    spec = _spec("advisor", "recall_model")
    ck("advisor.recall_model is declared in the configuration schema", spec is not None)
    if spec is None:
        return
    ck("its environment override follows the section's naming convention",
       spec.get("env") == "SPENDGUARD_RECALL_MODEL", str(spec.get("env")))
    ck("the built-in default comes from a named constant, not a literal",
       spec.get("default") == getattr(config, "RECALL_DEFAULT_MODEL", None))
    records = model_catalog.all_records()
    successor = ((records.get("gpt-5-nano") or {}).get("successor") or {}).get("id")
    ck("the recall default is the catalog's recorded successor to the retired nano default",
       spec.get("default") == successor, f"{spec.get('default')} vs successor {successor}")
    ck("the recall default is not a catalog-superseded model",
       not model_catalog.catalog_model_stopped(records.get(spec.get("default")) or {}))
    os.environ.pop("SPENDGUARD_RECALL_MODEL", None)
    ck("recall_model() default tracks the same named constant",
       config_store.recall_model() == config.RECALL_DEFAULT_MODEL, config_store.recall_model())
    os.environ["SPENDGUARD_RECALL_MODEL"] = "claude-haiku-4-5"
    try:
        ck("SPENDGUARD_RECALL_MODEL still wins", config_store.recall_model() == "claude-haiku-4-5",
           config_store.recall_model())
    finally:
        del os.environ["SPENDGUARD_RECALL_MODEL"]


def test_adjudicator_model_is_declared():
    spec = _spec("advisor", "adjudicator_model")
    ck("advisor.adjudicator_model is declared in the configuration schema", spec is not None)
    if spec is None:
        return
    ck("its environment override follows the section's naming convention",
       spec.get("env") == "SPENDGUARD_ADVISOR_ADJUDICATOR_MODEL", str(spec.get("env")))
    ck("the built-in default comes from a named constant, not a literal",
       spec.get("default") == getattr(config, "ADVISOR_ADJUDICATOR_DEFAULT_MODEL", None))
    records = model_catalog.all_records()
    ck("the adjudicator default is not a catalog-superseded model",
       spec.get("default") in records
       and not model_catalog.catalog_model_stopped(records.get(spec.get("default")) or {}),
       str(spec.get("default")))
    os.environ.pop("SPENDGUARD_ADVISOR_ADJUDICATOR_MODEL", None)
    ck("advisor_adjudicator_model() default tracks the same named constant",
       config_store.advisor_adjudicator_model() == config.ADVISOR_ADJUDICATOR_DEFAULT_MODEL,
       config_store.advisor_adjudicator_model())


def test_opus_tier_defaults_name_one_model():
    # The advisor reasoning model and the adjudicator are both the Opus-tier built-in. When one moved to a newer
    # model and the other stayed, the catalog could not show the gap (it records no successor for the older one),
    # so the promise is stated directly: the two built-in defaults are one model, and that model is priced.
    reasoning = (_spec("advisor", "model") or {}).get("default")
    adjudicator = (_spec("advisor", "adjudicator_model") or {}).get("default")
    ck("the adjudicator built-in default is the advisor reasoning built-in default",
       adjudicator is not None and adjudicator == reasoning, f"adjudicator={adjudicator} reasoning={reasoning}")
    ck("that model is in the catalog", adjudicator in model_catalog.all_records(), str(adjudicator))
    os.environ.pop("SPENDGUARD_ADVISOR_ADJUDICATOR_MODEL", None)
    ck("advisor_adjudicator_model() returns it when nothing is configured",
       config_store.advisor_adjudicator_model() == reasoning, config_store.advisor_adjudicator_model())


def test_declared_reader_refuses_undeclared_reads():
    try:
        from spendguard.store.configuration import declared_setting_value
    except ImportError as exc:
        ck("the declared reader is published on the configuration surface", False, f"missing reader: {exc}")
        return
    ck("the declared reader is published on the configuration surface",
       "declared_setting_value" in sys.modules["spendguard.store.configuration"].__all__)
    try:
        declared_setting_value("advisor", "no_such_setting")
    except ValueError as exc:
        ck("the declared reader refuses an undeclared (section, key)", "undeclared" in str(exc), str(exc))
    else:
        ck("the declared reader refuses an undeclared (section, key)", False)


if __name__ == "__main__":
    test_chat_default_model_is_declared()
    test_embed_model_is_declared()
    test_unnamed_call_uses_declared_default()
    test_declared_env_override_wins()
    test_unusable_declared_model_falls_back_with_reason()
    test_config_file_declared_override_wins()
    test_embed_default_reads_declared_setting()
    test_advisor_reasoning_default_remains_offered()
    test_recall_model_is_declared_and_current()
    test_adjudicator_model_is_declared()
    test_opus_tier_defaults_name_one_model()
    test_declared_reader_refuses_undeclared_reads()
    print(f"\n{'[FAIL]' if fails else 'OK'} test_declared_default_model_setting: {len(fails)} failure(s)")
    sys.exit(1 if fails else 0)
