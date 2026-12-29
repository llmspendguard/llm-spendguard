"""An unobserved metered vendor has no guessed concurrency floor or ceiling."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-adaptive-metered-")

import os
from unittest.mock import patch

from spendguard.manage.token_operations import dispatch


STANDIN_VENDOR = "standin-unobserved"
PERSON_CHOICE = 6


def test_unobserved_vendor_does_not_wait_for_a_guessed_window():
    with patch.dict(os.environ, {"SPENDGUARD_DISPATCH_XP_OFF": "1"}):
        governor = dispatch.Governor()
        key, limit, _, is_lane = governor._key_and_limit(STANDIN_VENDOR, "model", skip_lane=True)
        assert key == "vendor:" + STANDIN_VENDOR and not is_lane and limit is None
        for _ in range(PERSON_CHOICE):
            governor._conn_admit(key, STANDIN_VENDOR, 1)
        assert governor._conn_inflight[key] == PERSON_CHOICE
        for _ in range(PERSON_CHOICE):
            governor._conn_release(key)


def test_persons_metered_choice_binds():
    key = "SPENDGUARD_DISPATCH_VENDOR_CONCURRENCY_" + STANDIN_VENDOR.upper().replace("-", "_")
    with patch.dict(os.environ, {key: str(PERSON_CHOICE)}):
        assert dispatch.Governor()._key_and_limit(STANDIN_VENDOR, "model", skip_lane=True)[1] == PERSON_CHOICE
        assert dispatch.concurrency_evidence_for("vendor:" + STANDIN_VENDOR)["source"] == "set by you"


if __name__ == "__main__":
    test_unobserved_vendor_does_not_wait_for_a_guessed_window()
    test_persons_metered_choice_binds()
