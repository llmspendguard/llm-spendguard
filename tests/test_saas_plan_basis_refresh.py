"""Scheduled refresh owns local plan-usage basis and isolates source failures."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-saas-plan-basis-refresh-")

import datetime
import tempfile
from pathlib import Path
from unittest.mock import patch

import spendguard
from spendguard.egress import saas
from spendguard.generate.spend_capture import claudecode, codex, chat
from spendguard.analyze.spend_reporting import receipt_tally

assert Path(spendguard.__file__).resolve().is_relative_to(Path(__file__).resolve().parents[1] / "src")
today = datetime.date.today().isoformat()
digest = {"day": today, "cost": 1.0, "sid": "fixture", "project": "fixture", "model": "fixture"}
chat_row = {"day": today, "value": 1.0, "project": "fixture"}

def run_local_phases(durations, phase, operation, **kwargs):
    if phase == saas.SAAS_SYNC_PHASE.readiness:
        return True, ""
    if phase == saas.SAAS_SYNC_PHASE.due:
        return False, "not due"
    if phase == getattr(saas.SAAS_SYNC_PHASE, "plan_usage_basis", None):
        return operation(**kwargs)
    return {}

with (patch.object(saas, "measure_saas_reconciliation_phase", side_effect=run_local_phases),
      patch.object(claudecode, "_read_session_digests", return_value=[digest]),
      patch.object(claudecode, "_projects_dir", return_value=tempfile.gettempdir()),
      patch.object(codex, "_sessions_dir", return_value=tempfile.gettempdir()),
      patch.object(codex, "_session_digests", return_value=[digest]),
      patch.object(chat, "_day_rows", return_value=[chat_row]),
      patch.object(claudecode.config, "load_state", return_value={}),
      patch.object(saas, "ready", return_value=(True, "")),
      patch.object(saas, "due", return_value=(False, "not due"))):
    result = saas.sync(if_due=True)
    cache = receipt_tally._receipt_aggregate_cache_path()
    import json
    assert cache.exists(), "scheduled sync did not stamp plan-usage basis"
    sources = json.loads(cache.read_text())["est_value_by_source"]
    assert all(sources[source]["by_day"][today] == 1.0 for source in ("claude-code", "codex", "claude-ai")), sources
    for record in sources.values():
        record["asof"] = (datetime.date.today() - datetime.timedelta(days=1)).isoformat()
    cache.write_text(json.dumps({"est_value_by_source": sources}))
    with patch.object(codex, "_session_digests", side_effect=RuntimeError("fixture failure")):
        result = saas.sync(if_due=True)
    assert "fixture failure" in result["plan_usage_basis"]["codex"]["skipped"], result
    assert result["plan_usage_basis"]["claude-code"]["stamped"]
    assert result["plan_usage_basis"]["claude-ai"]["stamped"]
print("OK scheduled plan-usage basis refresh")

# Exercise the actual local parsers and persisted chat state, including a corrupt
# transcript whose final line is still being written.
from spendguard.store.configuration import config_store

with tempfile.TemporaryDirectory() as fixture_dir:
    fixture = Path(fixture_dir)
    cc_dir = fixture / "cc"
    codex_dir = fixture / "codex"
    cc_dir.mkdir()
    codex_dir.mkdir()
    utc_today = datetime.datetime.now(datetime.timezone.utc).date().isoformat()
    cc_record = {"type": "assistant", "cwd": fixture_dir, "timestamp": f"{utc_today}T10:00:00Z",
                 "message": {"role": "assistant", "model": "claude-opus-4-8",
                             "content": [{"type": "text", "text": "ok"}],
                             "usage": {"input_tokens": 1000, "output_tokens": 500,
                                       "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}}}
    (cc_dir / "session.jsonl").write_text(json.dumps(cc_record) + "\n")
    codex_path = codex_dir / "session.jsonl"
    codex_records = [
        {"type": "session_meta", "payload": {"timestamp": f"{utc_today}T10:00:00Z", "cwd": fixture_dir}},
        {"type": "turn_context", "payload": {"model": "gpt-5.5"}},
        {"type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": {
            "input_tokens": 3000, "cached_input_tokens": 1500, "output_tokens": 600}}}},
    ]
    codex_path.write_text("\n".join(map(json.dumps, codex_records)) + "\n")
    config_store.save_state("chat", {"convs": {"fixture": {"uuid": "fixture", "days": {
        utc_today: {"value": 10.0, "in_tok": 1000, "out_tok": 500, "turns": 3}}}}})
    cache.unlink(missing_ok=True)
    with (patch.object(saas, "measure_saas_reconciliation_phase", side_effect=run_local_phases),
          patch.object(claudecode, "_projects_dir", return_value=str(cc_dir)),
          patch.object(codex, "_sessions_dir", return_value=str(codex_dir))):
        result = saas.sync(if_due=True)
        records = json.loads(cache.read_text())["est_value_by_source"]
        for source in ("claude-code", "codex", "claude-ai"):
            assert result["plan_usage_basis"][source]["stamped"], result
            assert records[source]["by_day"][utc_today] > 0, records
        assert records["claude-ai"]["by_day"][utc_today] == 10.0
        for record in records.values():
            record["asof"] = (datetime.date.today() - datetime.timedelta(days=1)).isoformat()
        cache.write_text(json.dumps({"est_value_by_source": records}))
        with (cc_dir / "session.jsonl").open("a") as stream:
            stream.write("{truncated")
        with codex_path.open("a") as stream:
            stream.write("{truncated")
        result = saas.sync(if_due=True)
        assert result["plan_usage_basis"]["codex"].get("stamped"), "partial Codex transcript prevented basis stamp"
        assert result["plan_usage_basis"]["claude-code"]["stamped"], result
        assert result["plan_usage_basis"]["claude-ai"]["stamped"], result
        refreshed = json.loads(cache.read_text())["est_value_by_source"]
        for source in ("claude-code", "codex"):
            assert refreshed[source]["by_day"][utc_today] > 0, refreshed
