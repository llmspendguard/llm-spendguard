"""A scoped estimate uses one coherent set of source records per tally."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-receipt-scoped-estimate-")

from unittest.mock import patch  # noqa: E402
from uuid import uuid4  # noqa: E402

from spendguard.analyze.spend_reporting import receipt_tally  # noqa: E402

FIRST_ESTIMATE_FIXTURE_VALUE = 1.0
SECOND_ESTIMATE_FIXTURE_VALUE = 2.0


def test_scoped_estimate_reads_once_and_refreshes_between_calls():
    today = receipt_tally._windows()[0]
    project = uuid4().hex
    def source_records(value):
        return {"fixture": {"asof": today, "by_day": {today: value}, "cells": {
            "fixture": {"project": project, "by_day": {today: value}}}}}
    with patch.object(receipt_tally, "_receipt_est_records", side_effect=[source_records(FIRST_ESTIMATE_FIXTURE_VALUE), source_records(SECOND_ESTIMATE_FIXTURE_VALUE)]) as read:
        first = receipt_tally._est_tally(project=project)
        second = receipt_tally._est_tally(project=project)
    assert read.call_count == 2
    assert first["today"] == FIRST_ESTIMATE_FIXTURE_VALUE
    assert second["today"] == SECOND_ESTIMATE_FIXTURE_VALUE


if __name__ == "__main__":
    test_scoped_estimate_reads_once_and_refreshes_between_calls()
