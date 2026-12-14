"""Call-corpus work-done windows use the shared absolute-time boundary."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-workdone-time-bound-")
from contextlib import contextmanager
import sqlite3
from unittest.mock import patch

from spendguard import conv
from spendguard.analyze.reconciliation import workdone


def test_workdone_numeric_time_boundary():
    connection = sqlite3.connect(":memory:")
    connection.execute("CREATE TABLE call_io (ts TEXT, intent TEXT, batch TEXT)")
    connection.execute("INSERT INTO call_io VALUES (?, ?, ?)", ("1970-01-01T00:00:00+00:00", "intent", "batch"))

    @contextmanager
    def fake_workdone_ledger_op(*_args, **_kwargs):
        yield connection

    try:
        with patch.object(workdone.config, "ledger_op", fake_workdone_ledger_op), patch.object(conv, "batch_project_map", return_value={}):
            assert workdone._batch_intents(0)
            assert not workdone._batch_intents(0.0000001)
    finally:
        connection.close()


def test_workdone_normalizes_entry_window():
    with patch.object(workdone, "_repos", return_value={"repo": "project"}), \
         patch.object(workdone, "_git_commits", return_value=[]) as commits, \
         patch.object(workdone, "_batch_intents", return_value={}) as intents:
        for value, expected in ((0, "1970-01-01T00:00:00+00:00"), ("2024-01-02", "2024-01-02")):
            workdone.build_workdone(value)
            commits.assert_called_with("repo", expected)
            intents.assert_called_with(expected)
        try:
            workdone.build_workdone(False)
        except ValueError:
            pass
        else:
            raise AssertionError("boolean time bound must be rejected")


def test_workdone_day_numeric_string_equivalence():
    with patch.object(workdone, "_repos", return_value={"repo": "project"}), \
         patch.object(workdone, "_git_commits", return_value=[("1970-01-01", "commit")]), \
         patch.object(workdone, "_batch_intents", return_value={}):
        assert workdone.build_workdone(0) == workdone.build_workdone("1970-01-01T00:00:00+00:00") == []


if __name__ == "__main__":
    test_workdone_numeric_time_boundary()
    test_workdone_normalizes_entry_window()
    test_workdone_day_numeric_string_equivalence()
    print("workdone numeric time boundary passed")
