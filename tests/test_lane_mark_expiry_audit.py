"""Expired marks are audited before removal, and fresh marks survive."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-lane-mark-expiry-audit-")
import datetime as dt
import os
import tempfile

os.environ.setdefault("SPENDGUARD_HOME", tempfile.mkdtemp(prefix="sg-mark-expiry-"))

from spendguard.analyze.measurement import lane_servability
from spendguard.store.call_corpus import call_corpus_accessors as corpus
from spendguard.store.reference_data import catalog

LANE = "expiry-test-lane"
OLD_MODEL = "expiry-test-old"
FRESH_MODEL = "expiry-test-fresh"
TTL_HOURS = 2
os.environ["SPENDGUARD_LANE_MARK_TTL_HOURS"] = str(TTL_HOURS)
lane_servability.audit_merge_lane_marks(LANE, [], [OLD_MODEL])
old = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=TTL_HOURS + 1)).isoformat()

def age_mark(data):
    data["lane_unserved_since"][LANE][OLD_MODEL] = old
    return data

catalog.config.update_json(catalog.CATALOG_CACHE, age_mark)
catalog._CACHE_MEM["mtime"] = None
lane_servability.audit_merge_lane_marks(LANE, [], [OLD_MODEL, FRESH_MODEL])
assert lane_servability.expire_lane_unserved_marks(LANE) == [OLD_MODEL]
assert catalog.lane_unserved_ids(LANE) == [FRESH_MODEL]
rows = corpus.resolve_calls_lane_model_outcomes(LANE)
assert rows[OLD_MODEL]["by_outcome"].get("gate_refused", 0) == 2
assert lane_servability.expire_lane_unserved_marks(LANE) == []
print("PASS expiry audits and clears only expired marks")

TRANSITION_MODEL = "expiry-test-transition"
lane_servability.audit_merge_lane_marks(LANE, [], [FRESH_MODEL, TRANSITION_MODEL])
lane_servability.audit_merge_lane_marks(LANE, [TRANSITION_MODEL], [FRESH_MODEL])
transitions = corpus.resolve_calls_lane_model_outcomes(LANE)
assert transitions[TRANSITION_MODEL]["by_outcome"].get("gate_refused", 0) == 2
print("PASS mark and unmark transitions are recorded")

try:
    catalog.merge_lane_observation(LANE, [], [FRESH_MODEL, TRANSITION_MODEL])
except RuntimeError as exc:
    assert "audit callback" in str(exc)
else:
    raise AssertionError("unaudited direct mark was accepted")
assert catalog.lane_unserved_ids(LANE) == [FRESH_MODEL]
print("PASS direct unaudited transitions fail closed")
