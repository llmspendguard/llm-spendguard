"""The guarded rollup reads grouped sufficient statistics, including beyond the row cap."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-savings-grouped-rollup-")
import math
from unittest.mock import patch

from spendguard.analyze.measurement import guard
from spendguard.egress import saas
from spendguard.config import LEDGER_READ_ROW_CAP


def check_savings_grouped_rollup():
    db = guard._savings_db()
    records = []
    for index in range(LEDGER_READ_ROW_CAP + 37):
        records.append(("2026-01-01", "project", "cache", (index % 17 + 1) / 7,
                        (0.1, 0.3, 0.7, None)[index % 4]))
    records.extend([("2026-01-01", None, "other", -2.0, 0.3),
                    ("2026-01-01", None, "other", 0.0, 0.3)])
    db.executemany("INSERT INTO savings (day,project,source,amount,cv) VALUES (?,?,?,?,?)", records)
    db.commit()
    expected = {}
    for day, project, source, amount, cv in records:
        entry = expected.setdefault((day, project or "", source), [0, 0., 0., 0., 0.])
        entry[0] += 1
        for offset, value in enumerate(guard._lognormal_cumulants(amount, 0.3 if cv is None else cv), 1):
            entry[offset] += value
    actual = guard.by_dims_guarded()
    assert len(actual) == len(expected)
    for row in actual:
        reference = expected[(row["day"], row["project"], row["source"])]
        assert row["n"] == reference[0]
        for index in range(1, 5):
            # Grouped sums reorder floating-point additions and factor multiplication;
            # the relative tolerance accommodates accumulated IEEE-754 rounding.
            assert math.isclose(row[f"k{index}"], reference[index], rel_tol=1e-11, abs_tol=1e-12), (row, reference)
    with patch.object(saas, "saas_connection", return_value={"enabled": True, "visibility": "team"}), \
         patch.object(saas, "contributor_ok", return_value=(True, "ok")), \
         patch.object(saas, "_rollup_rows", return_value=[]):
        payload = saas.push_rollup(dry=True)
    assert sum(row["n"] for row in payload["guarded_totals"]) == len(records)
    print("PASS grouped savings rollup exceeds row cap and matches raw cumulants")


if __name__ == "__main__":
    check_savings_grouped_rollup()
