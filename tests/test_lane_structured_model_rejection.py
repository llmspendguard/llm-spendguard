"""Structured provider model refusals become lane-admission knowledge; prose cannot poison it."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-lane-structured-model-rejection-")
import json
import os
import sys
import tempfile

os.environ["SPENDGUARD_HOME"] = tempfile.mkdtemp(prefix="spendguard-lane-rejection-")
os.environ.setdefault("SPENDGUARD_TEST_ISOLATED", "1")
os.environ.setdefault("SPENDGUARD_NO_AUTOINSTALL", "1")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from _script_checks import record_script_check
from spendguard.analyze.measurement import lane_servability
from spendguard.generate.execution import codex_exec
from spendguard.store.reference_data import catalog

fails = []
lane = "fixture-lane"
rejected_model = "fixture-unserved-model"
prose_only_model = "fixture-prose-only"
pool_rejected_model = "fixture-pool-unserved-model"

# Codex pool provider_error carries the provider's JSON envelope as message text.
pool_error = {"message": json.dumps({"type": "error", "status": 400, "error": {
    "type": "invalid_request_error", "code": "model_not_found", "message": "fixture refusal"}})}
pool_status = codex_exec._codex_structured_http_status(pool_error)
pool_code = codex_exec._codex_structured_error_code(pool_error)
record_script_check(fails, "pool JSON message exposes its status and error code",
                    pool_status == 400 and pool_code == "model_not_found")
record_script_check(
    fails, "ordinary or invalid JSON message is not interpreted as an error envelope",
    all(codex_exec._codex_structured_http_status({"message": message}) is None
        and codex_exec._codex_structured_error_code({"message": message}) is None
        for message in ("model_not_found", '{"status": 400')),
)
record_script_check(
    fails, "pool model rejection persists for admission",
    lane_servability.record_structured_lane_rejection(
        lane, pool_rejected_model, {"status_code": pool_status, "error_code": pool_code})
    and pool_rejected_model in set(catalog.lane_unserved_ids(lane) or []),
)

record_script_check(
    fails,
    "structured model_not_found is persisted for admission",
    lane_servability.record_structured_lane_rejection(
        lane, rejected_model, {"status_code": 400, "error_code": "model_not_found", "error": "fixture refusal"}
    ),
)
record_script_check(
    fails,
    "the rejected model is refused by the next admission lookup",
    rejected_model in set(catalog.lane_unserved_ids(lane) or []),
)
record_script_check(
    fails,
    "unstructured refusal prose cannot poison lane servability",
    not lane_servability.record_structured_lane_rejection(
        lane, prose_only_model, {"status_code": 400, "error": "not supported"}
    ) and prose_only_model not in set(catalog.lane_unserved_ids(lane) or []),
)

print(f"{'[FAIL]' if fails else 'OK'} test_lane_structured_model_rejection: {len(fails)} failure(s)")
sys.exit(1 if fails else 0)
