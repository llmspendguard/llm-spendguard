"""Supply lane history at catalog and corpus boundaries for decision observations."""
import contextlib
from copy import deepcopy
from datetime import datetime, timezone
from unittest.mock import patch

from spendguard.store import call_corpus, reference_data
from spendguard.store.call_corpus import call_corpus_accessors
from spendguard.store.reference_data import reference_data_accessors


class LaneFailureHistoryStore:
    """A single lane's independent catalog marks and measured outcome history."""

    def __init__(self, *, lane, mark_times, served_ids, tiers, recent_outcomes, alltime_outcomes, write_error):
        self.lane = lane
        self.mark_times = dict(mark_times)
        self.served_ids = set(served_ids)
        self.tiers = dict(tiers)
        self.recent_outcomes = deepcopy(recent_outcomes)
        self.alltime_outcomes = deepcopy(alltime_outcomes)
        self.write_error = write_error
        self.calls = []

    def check_lane(self, lane):
        if lane != self.lane:
            raise ValueError(f"unexpected history lane: {lane!r}")

    def mark_ids(self, lane):
        self.check_lane(lane)
        return sorted(self.mark_times)

    def dated_marks(self, lane):
        self.check_lane(lane)
        return dict(self.mark_times)

    def available_ids(self, lane):
        self.check_lane(lane)
        return sorted(self.served_ids)

    def tier_id(self, lane, tier):
        self.check_lane(lane)
        return self.tiers.get(tier)

    def measured_outcomes(self, lane, since=None, **kwargs):
        self.check_lane(lane)
        return deepcopy(self.recent_outcomes if since is not None else self.alltime_outcomes)

    def merge_observation(self, lane, served, rejected, *, audit_transition, asof=None, **kwargs):
        self.check_lane(lane)
        new_marks = set(rejected)
        for model in sorted(set(self.mark_times) ^ new_marks):
            audit_transition(model, model in new_marks)
        if self.write_error is not None:
            raise self.write_error
        stamp = asof or datetime.now(timezone.utc).isoformat()
        self.mark_times = {model: self.mark_times.get(model, stamp) for model in new_marks}
        self.served_ids.update(served)

    def record_history_call(self, *args, **kwargs):
        if self.write_error is not None:
            raise self.write_error
        row = dict(zip(("provider", "model", "kind", "cost"), args, strict=False))
        row.update(kwargs)
        self.calls.append(row)
        model, outcome = row.get("model"), row.get("outcome")
        if model is not None and outcome is not None:
            for outcomes in (self.recent_outcomes, self.alltime_outcomes):
                model_outcomes = outcomes.setdefault(model, {})
                counts = model_outcomes.setdefault("by_outcome", {})
                counts[outcome] = counts.get(outcome, 0) + 1
                field = "ok" if outcome == "ok" else "fail"
                model_outcomes[field] = model_outcomes.get(field, 0) + 1
                model_outcomes[f"last_{field}"] = datetime.now(timezone.utc).isoformat()


@contextlib.contextmanager
def install_lane_failure_history(*, lane, mark_times, served_ids, tiers, recent_outcomes, alltime_outcomes,
                                 write_error=None, alternate_lane=None):
    """Stub storage only; expiry, preflight and substitution execute their real code."""
    history = LaneFailureHistoryStore(lane=lane, mark_times=mark_times, served_ids=served_ids, tiers=tiers,
                                      recent_outcomes=recent_outcomes, alltime_outcomes=alltime_outcomes,
                                      write_error=write_error)
    alternate = LaneFailureHistoryStore(lane=alternate_lane, mark_times={}, served_ids=set(), tiers={},
                                        recent_outcomes={}, alltime_outcomes={}, write_error=write_error)

    def lane_history_method(name):
        def invoke(selected_lane, *args, **kwargs):
            store = alternate if selected_lane == alternate_lane and alternate_lane is not None else history
            return getattr(store, name)(selected_lane, *args, **kwargs)
        return invoke

    with contextlib.ExitStack() as stack:
        for target, attribute, value in (
            (reference_data_accessors, "resolve_lane_unserved_ids", lane_history_method("mark_ids")),
            (reference_data_accessors, "resolve_lane_model_ids", lane_history_method("available_ids")),
            (reference_data_accessors, "resolve_lane_model_for_tier", lane_history_method("tier_id")),
            (reference_data, "resolve_lane_unserved_mark_times", lane_history_method("dated_marks")),
            (reference_data, "resolve_merge_lane_observation", lane_history_method("merge_observation")),
            (call_corpus, "resolve_calls_record_call", history.record_history_call),
            (call_corpus_accessors, "resolve_calls_record_call", history.record_history_call),
            (call_corpus_accessors, "resolve_calls_lane_model_outcomes", lane_history_method("measured_outcomes")),
        ):
            stack.enter_context(patch.object(target, attribute, value))
        yield history
