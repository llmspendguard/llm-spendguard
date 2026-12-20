"""Doctor's recorded judge report follows its existing health initialization."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-doctor-health-initialization-")

import contextlib
import io
from unittest.mock import patch

from _pytest_fixture_bridge import run_pytest_style
from spendguard import budget, calls, gate
from spendguard.manage.admission import bulkgate


def test_doctor_eval_judge_initial_health_store_output_is_stable():
    budget._ledger()
    calls._calls_db()
    reports = []
    with patch.object(bulkgate, "require_eval", return_value=True):
        for _ in range(2):
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                gate._cli("doctor")
            reports.append([line for line in output.getvalue().splitlines()
                            if "eval judge" in line])
    assert len(reports[0]) == len(reports[1]) == 1
    assert reports[0] == reports[1]
    assert "no such table" not in reports[0][0]


if __name__ == "__main__":
    raise SystemExit(run_pytest_style(globals()))
