"""Bandit delegate preserves guarded successor disclosure and admission."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix="sg-bandit-successor-")

import socket
import warnings
from unittest.mock import patch
from spendguard import adapters, calls, lane_bandit, lane_balance, vendor_call
from spendguard.generate.execution import execution_accessors
from spendguard.manage.admission import gate
from spendguard.store.reference_data import reference_data_accessors
from test_retired_successor_contract import (REQUESTED, SUCCESSOR, PROVIDER, PROMPT, OUTPUT_TOKENS,
                                             RetiredSuccessorLaneFixture, assert_retired_successor_disclosure)

ARM = ("codex", REQUESTED)
INTENT = "bandit-successor-contract"
NOTICE = {"requested_model": REQUESTED, "model_used": SUCCESSOR, "reason": "retired",
          "basis": "catalog fact", "price_delta_per_mtok": {"input": 1, "output": 1}}


def test_bandit_delegate_routes_through_guard_and_discloses():
    result = {"text": "answer", "model": SUCCESSOR, "out_tok": 1, "substitution_notice": NOTICE}
    with patch.object(lane_balance.config, "_cfg_get", side_effect=lambda section, key, default=None: key == "lane_bandit" or default), \
         patch.object(reference_data_accessors, "resolve_arms", return_value=[ARM]), \
         patch.object(reference_data_accessors, "resolve_lane_provider", return_value=PROVIDER), \
         patch.object(reference_data_accessors, "resolve_parse_use_name", return_value=(REQUESTED, None)), \
         patch.object(reference_data_accessors, "resolve_quirk", return_value={"style": "separate"}), \
         patch.object(lane_bandit, "should_bakeoff", return_value=False), \
         patch.object(lane_bandit, "choose_arm", return_value=ARM), \
         patch.object(lane_bandit, "record_trial"), \
         patch.object(execution_accessors, "resolve_call", return_value=result) as guarded:
        actual = lane_balance.delegate(PROMPT, intent=INTENT, max_tokens=OUTPUT_TOKENS)
    assert actual["text"] == "answer", actual
    assert actual["model"] == SUCCESSOR and actual["substitution_notice"] == NOTICE
    assert guarded.call_args.kwargs["max_tokens"] == OUTPUT_TOKENS
    assert guarded.call_args.kwargs["executor"] == ARM[0]
    assert guarded.call_args.kwargs["no_metered_fallback"] is True


def test_bandit_delegate_real_successor_and_ledger():
    lane = RetiredSuccessorLaneFixture()
    original_config = lane_balance.config._cfg_get

    def bandit_enabled(section, key, default=None):
        return True if key == "lane_bandit" else original_config(section, key, default)

    with patch.object(socket.socket, "connect", side_effect=AssertionError("network disabled")), \
         patch.object(lane_balance.config, "_cfg_get", side_effect=bandit_enabled), \
         patch.object(reference_data_accessors, "resolve_arms", return_value=[ARM]), \
         patch.object(reference_data_accessors, "resolve_lane_model_ids", return_value=[SUCCESSOR]), \
         patch.object(reference_data_accessors, "resolve_lane_unserved_ids", return_value=[REQUESTED]), \
         patch.object(vendor_call, "served_check", return_value="served"), \
         patch.object(adapters, "_lane_for", return_value=(ARM[0], lane)), \
         patch.object(adapters, "_lane_too_big", return_value=False), \
         patch.object(adapters, "_lane_model_cooling", return_value=False), \
         patch.object(lane_bandit, "should_bakeoff", return_value=False), \
         patch.object(lane_bandit, "choose_arm", return_value=ARM), \
         patch.object(lane_bandit, "record_trial"):
        previous = calls._calls_db().execute("SELECT COALESCE(MAX(rowid), 0) FROM calls").fetchone()[0]
        with warnings.catch_warnings(record=True):
            result = lane_balance.delegate(PROMPT, intent=INTENT, max_tokens=OUTPUT_TOKENS)
        assert_retired_successor_disclosure(result, previous)
        assert lane.sent[-1] == (SUCCESSOR, PROMPT)


if __name__ == "__main__":
    gate.install(register_interpreter=False)
    test_bandit_delegate_routes_through_guard_and_discloses()
    test_bandit_delegate_real_successor_and_ledger()
