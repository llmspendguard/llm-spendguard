"""Phase-2C lane-usage status snapshot: bounded, scrubbed, and offline. Script-style."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-push-lane-usage-")
import os
import sys
import tempfile
import contextlib
import io
import json
from unittest.mock import patch
from types import SimpleNamespace
import uuid

os.environ["SPENDGUARD_HOME"] = tempfile.mkdtemp(prefix="sg-push-lane-usage-")
os.environ.setdefault("SPENDGUARD_TEST_ISOLATED", "1")
os.environ.setdefault("SPENDGUARD_NO_AUTOINSTALL", "1")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from spendguard import guard, lanes, overage, saas, setup  # noqa: E402
from spendguard.generate.execution import price_identity_judge  # noqa: E402

fails = []


def ck(label, condition):
    if not condition:
        fails.append(label)
    print(f"  [{'OK' if condition else 'FAIL'}] {label}")


originals = (lanes.lane_headroom, saas.saas_connection, saas.contributor_ok, saas.contributor, setup._probe,
             price_identity_judge.cross_check_openrouter, guard.shed_summary, guard.decision_rollup,
             overage.current_overage_status)
try:
    saas.saas_connection = lambda: {"visibility": "team"}
    saas.contributor_ok = lambda: (True, "ok")
    saas.contributor = lambda: "member"
    setup._probe = lambda executable: ("3", True, True)
    price_identity_judge.cross_check_openrouter = lambda: ([], None, None)
    guard.shed_summary = lambda: {"n_sheds": 0}
    guard.decision_rollup = lambda: {"n": 0, "by_route": []}
    overage.current_overage_status = lambda: {
        "on_overage_now": False, "observed_overage_windows": 0, "real_overage_by_month_usd": {}}
    rows = [{"lane": f"lane-{i}", "provider": "provider", "known": i != 2,
             "remaining_pct": (0.0, 100.0, None)[i % 3], "reset_ts": None,
             "remaining_abs": i * 10, "buckets": [{"private": "never push"}]} for i in range(18)]
    calls = []
    lanes.lane_headroom = lambda do_fetch=True: calls.append(do_fetch) or rows
    payload = saas.push_status(dry=True)
    snapshot = payload["lane_usage"]
    ck("cached headroom requested without provider fetch", calls == [False])
    ck("lane snapshot is capped at 16 and exclusions reported", len(snapshot["by_lane"]) == 16 and len(payload["warnings"]) == 2)
    ck("raw provider buckets are omitted", all("buckets" not in row for row in snapshot["by_lane"]))
    ck("remaining percent bounds and null are preserved",
       [row["remaining_pct"] for row in snapshot["by_lane"][:3]] == [0.0, 100.0, None])
    ck("snapshot has an ISO8601 UTC asof", snapshot["asof"].endswith("+00:00"))

    epoch = 1796918340.0
    lanes.lane_headroom = lambda do_fetch=True: [
        {**rows[i], "reset_ts": epoch if i < 3 else None, "remaining_abs": 0.5}
        for i in range(6)]
    six = saas.push_status(dry=True)["lane_usage"]["by_lane"]
    ck("six real-shape rows convert epoch to UTC and retain fractions", len(six) == 6
       and all(row["reset_ts"] == "2026-12-10T15:59:00+00:00" for row in six[:3])
       and all(row["remaining_abs"] == 0.5 for row in six))
    lanes.lane_headroom = lambda do_fetch=True: [{**rows[0], "reset_ts": "unparseable"}, rows[1]]
    with contextlib.redirect_stderr(io.StringIO()) as named_warning:
        malformed = saas.push_status(dry=True)
    ck("unparseable timestamp excludes named lane and reports rule", len(malformed["lane_usage"]["by_lane"]) == 1
       and rows[0]["lane"] in named_warning.getvalue() and "reset_ts" in malformed["warnings"][0])
    lanes.lane_headroom = lambda do_fetch=True: (_ for _ in ()).throw(RuntimeError("headroom unavailable"))
    with contextlib.redirect_stderr(io.StringIO()):
        failed_builder = saas.push_status(dry=True)
    ck("builder failure is named in result", any("lane_usage" in w and "headroom unavailable" in w
                                                 for w in failed_builder["warnings"]))

    lanes.lane_headroom = lambda do_fetch=True: []
    empty = saas.push_status(dry=True)
    ck("empty lane snapshot is omitted", "lane_usage" not in empty)

    # The transport is stubbed: invalid evidence is named, good rows reach the wire, and the caller sees failure.
    good = rows[0]
    bad = {**rows[1], "remaining_abs": -1}
    outgoing = []

    class CapturedLaneResponse:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self):
            return b'{}'

    def capture_lane_request(request, **_kwargs):
        outgoing.append(json.loads(request.data))
        return CapturedLaneResponse()

    warnings = io.StringIO()
    with patch.object(saas, "ready", return_value=(True, "configured")), \
         patch.object(saas, "saas_connection", return_value={"url": tempfile.gettempdir(), "api_key": uuid.uuid4().hex}), \
         patch.object(saas, "_require_safe_url"), \
         patch.object(saas.urllib.request, "Request", side_effect=lambda _url, data, method: SimpleNamespace(
             data=data, add_header=lambda *_args: None)), \
         patch.object(saas.config, "ssl_context", return_value=None), \
         patch.object(saas.urllib.request, "urlopen", side_effect=capture_lane_request), \
         contextlib.redirect_stderr(warnings):
        try:
            result = saas._request("POST", "/v1/status", {"lane_usage": {"asof": "now", "by_lane": [good, bad]}})
            failed = bool(result.get("warnings"))
        except RuntimeError as error:
            failed = "excluded" in str(error)
    ck("invalid lane excluded and valid lane sent", outgoing[0]["lane_usage"]["by_lane"] == [good])
    ck("excluded lane and value named", bad["lane"] in warnings.getvalue() and "remaining_abs=-1" in warnings.getvalue())
    ck("exclusion is returned without failing the push", failed)
finally:
    (lanes.lane_headroom, saas.saas_connection, saas.contributor_ok, saas.contributor, setup._probe,
     price_identity_judge.cross_check_openrouter, guard.shed_summary, guard.decision_rollup,
     overage.current_overage_status) = originals

print(f"\n{'[FAIL]' if fails else 'OK'} test_push_lane_usage: {len(fails)} failure(s)")
sys.exit(1 if fails else 0)
