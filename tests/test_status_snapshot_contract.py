"""Offline status contract checks and server-validator review sentinel."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-status-snapshot-contract-")
import contextlib
import hashlib
import io
import json
import os
import tempfile
import uuid
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import patch

from spendguard.egress import saas

_SERVER_VALIDATOR_DIGEST = "ab067609405b6007ab2173bc6d2de1219f13b2a8fc035eb88ad20317a1c50596"
_CLIENT_CONTRACT_DIGEST = "95a29c92c53455c179c5b267488e6ab1c315ebc35e41d4f59a91766ca0e403c6"
_SERVER_ROOT_ENV = "SPENDGUARD_SERVER_REPO"


def _status_contract_review_digest(source):
    start = source.index("export function validateStatusPayload(")
    end = source.index("\n}\n", start) + len("\n}\n")
    enum_start = source.index("export const DECISION_REASON_CLASSES")
    enum_end = source.index("\n", enum_start)
    return hashlib.sha256((source[enum_start:enum_end] + "\n" + source[start:end]).encode()).hexdigest()


def _verify_status_contract_review():
    root = os.environ.get(_SERVER_ROOT_ENV)
    if not root:
        print(f"UNREVIEWED: {_SERVER_ROOT_ENV} unset; server contract drift check skipped")
        return
    source_path = saas._STATUS_SERVER_CONTRACT["source"].split(":", 1)[0]
    source = (Path(root) / source_path).read_text()
    assert _status_contract_review_digest(source) == _SERVER_VALIDATOR_DIGEST, "server validator changed: review contract"
    assert hashlib.sha256(json.dumps(saas._STATUS_SERVER_CONTRACT, sort_keys=True).encode()).hexdigest() == _CLIENT_CONTRACT_DIGEST, "client contract changed: review server"
    assert _status_contract_review_digest(source.replace("r.remaining_pct > 100", "r.remaining_pct > 99")) != _SERVER_VALIDATOR_DIGEST
    _verify_status_server_parser(root, source)
    print("OK server validator and client contract review sentinel; server mutation detected")


def _verify_status_contract_rows():
    base = {"lane": "one", "provider": "provider", "known": True, "remaining_pct": 30.5,
            "reset_ts": "2026-01-01T00:00:00+00:00", "remaining_abs": 0.5}
    invalid = [{**base, field: value} for field, value in (
        ("lane", " "), ("lane", "x" * 65), ("provider", ""), ("provider", "x" * 65),
        ("known", 1), ("remaining_pct", -1), ("remaining_pct", 101), ("remaining_pct", float("nan")),
        ("reset_ts", 1), ("reset_ts", "x" * 41), ("remaining_abs", -1), ("remaining_abs", float("inf")))]
    payload = {"lane_usage": {"asof": "now", "by_lane": [base] + invalid}}
    with contextlib.redirect_stderr(io.StringIO()) as warnings:
        sanitized, exclusions = saas._sanitize_status_snapshots(payload)
    assert sanitized["lane_usage"]["by_lane"] == [base]
    assert len(exclusions) == len(invalid)
    sent = []
    class StatusResponse:
        def __enter__(self):
            return self
        def __exit__(self, *_args):
            return False
        def read(self):
            return b"{}"
    def capture_status_transport(request, **_kwargs):
        sent.append(json.loads(request.data))
        return StatusResponse()
    with patch.object(saas, "ready", return_value=(True, "ready")), \
         patch.object(saas, "saas_connection", return_value={"url": tempfile.gettempdir(), "api_key": uuid.uuid4().hex}), \
         patch.object(saas, "_require_safe_url"), \
         patch.object(saas.urllib.request, "Request", side_effect=lambda _url, data, method: SimpleNamespace(
             data=data, add_header=lambda *_args: None)), \
         patch.object(saas.urllib.request, "urlopen", side_effect=capture_status_transport), \
         contextlib.redirect_stderr(io.StringIO()):
        result = saas._request("POST", "/v1/status", payload)
    assert sent[0]["lane_usage"]["by_lane"] == [base] and len(result["warnings"]) == len(invalid)
    for field in ("lane", "provider", "known", "remaining_pct", "reset_ts", "remaining_abs"):
        assert field in warnings.getvalue()
    assert saas._status_reset_timestamp(1796918340.0) == "2026-12-10T15:59:00+00:00"
    rows = [{**base, "lane": str(i), "reset_ts": saas._status_reset_timestamp(1796918340.0) if i < 3 else None} for i in range(6)]
    clean, exclusions = saas._sanitize_status_snapshots({"lane_usage": {"asof": "now", "by_lane": rows}})
    assert len(clean["lane_usage"]["by_lane"]) == 6 and not exclusions
    print("OK lane contract rules over stubbed HTTP, six-row shape and UTC conversion")


def _verify_status_server_parser(root, source):
    import subprocess
    examples = {
        "lane_usage": {"asof": "now", "by_lane": [{"lane": "lane", "provider": "provider", "known": True,
                         "remaining_pct": 50, "reset_ts": None, "remaining_abs": 1}]},
        "overage": {"on_overage_now": True, "observed_windows": 1,
                    "by_month": [{"month": "2026-01", "billed_overage_usd": 1}]},
        "decisions": {"n": 1, "by_route": [{"requested_model": None, "requested_effort": None,
                      "chosen_model": None, "chosen_effort": None, "reason_class": "other", "n": 1,
                      "billed_usd": 1, "counterfactual_usd": 1, "savings_usd": -1}]},
        "shed": {"n_sheds": 1, "served_free_n": 1, "paid_n": 0, "avoided_overage_usd": 1,
                 "quota_preserved_usd": 1, "by_route": [{"from_lane": "a", "to_lane": "b", "class": "quota",
                 "n": 1, "served_free_n": 1, "counterfactual_usd": 1}]},
    }
    cases = []
    candidates = [None, True, False, -1, 0, 1, 100, 101, 0.5, 9007199254740992,
                  "", " ", "x", "x" * 40, "x" * 41, "x" * 64, "x" * 65, "2026-01", "other", "quota"]
    for name, snapshot in examples.items():
        contract = saas._STATUS_SERVER_CONTRACT[name]
        for field in contract["fields"]:
            for value in candidates:
                item = json.loads(json.dumps(snapshot))
                item[field] = value
                cases.append({name: item})
        for field in contract["row"]:
            for value in candidates:
                item = json.loads(json.dumps(snapshot))
                item[contract["array"]][0][field] = value
                cases.append({name: item})
        for count in (contract["max_rows"], contract["max_rows"] + 1):
            item = json.loads(json.dumps(snapshot))
            item[contract["array"]] *= count
            cases.append({name: item})
    start = source.index("export function validateStatusPayload(")
    end = source.index("\n}\n", start) + len("\n}\n")
    enum_start = source.index("export const DECISION_REASON_CLASSES")
    enum_end = source.index("\n", enum_start)
    script = r"""
const fs = require('fs'), vm = require('vm');
const input = JSON.parse(fs.readFileSync(0, 'utf8'));
const ts = require(input.typescript);
const js = ts.transpileModule(input.code, {compilerOptions:{module: ts.ModuleKind.CommonJS}}).outputText;
const context = {exports:{}}; vm.runInNewContext(js, context);
process.stdout.write(JSON.stringify(input.cases.map(body => context.exports.validateStatusPayload(body).ok)));
"""
    typescript = str(Path(root) / "node_modules" / "typescript")
    inp = {"typescript": typescript, "code": source[enum_start:enum_end] + "\n" + source[start:end], "cases": cases}
    result = subprocess.run(["node", "-e", script], input=json.dumps(inp), text=True, capture_output=True, check=True)
    accepted = json.loads(result.stdout)
    for payload, server_accepts in zip(cases, accepted):
        with contextlib.redirect_stderr(io.StringIO()):
            _, warnings = saas._sanitize_status_snapshots(payload)
        assert server_accepts == (not warnings), f"server/client contract differs: {payload!r}: {warnings!r}"
    print(f"OK TypeScript-parsed server validator matches client on {len(cases)} contract probes")

if os.environ.get("SPENDGUARD_TEST_STATUS_MUTATION") == "accept_all":
    saas._status_contract_rule_valid = lambda *_args, **_kwargs: True
elif os.environ.get("SPENDGUARD_TEST_STATUS_MUTATION") == "raw_epoch":
    saas._status_reset_timestamp = lambda value: value
_verify_status_contract_rows()
_verify_status_contract_review()
