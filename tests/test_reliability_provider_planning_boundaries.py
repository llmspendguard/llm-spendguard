"""Provider planning and remediation timeout preserve incomplete evidence."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-provider-plan-boundary-")
import contextlib
from unittest.mock import Mock, patch

from spendguard import reliability
from spendguard.manage.admission import admission_accessors


def test_provider_target_exception_keeps_other_providers_and_cause():
    providers = {name: {"key_env": name} for name in ("broken", "working")}
    def target(provider):
        if provider == "broken":
            raise OSError("target evidence")
        return "model"
    with patch.object(reliability._execution_accessors, "PROVIDERS", providers), \
         patch.object(reliability._execution_accessors, "resolve__LANES", return_value={}), \
         patch.object(reliability.config, "api_key", return_value="present"), \
         patch.object(reliability, "_metered_target", side_effect=target):
        result = reliability.sweep(run=False)
    assert result["estimate"]["n_metered"] == 2
    assert any("target evidence" in reason for reason in result["outcome_reasons"])


def test_remediation_timeout_exception_is_marked_incomplete():
    database = Mock()
    database.execute.return_value.fetchone.return_value = None
    with patch.object(reliability, "_remediation_db", return_value=database), \
         patch.object(reliability.config, "ledger_op", return_value=contextlib.nullcontext(database)), \
         patch.object(reliability._execution_accessors, "resolve_call", side_effect=TimeoutError("deadline evidence")), \
         patch.object(admission_accessors, "resolve_is_deliberate_stop", return_value=False):
        result = reliability._classify_remediation("lane", "resource", "failure", model="model")
    assert result["timed_out"] is True
    assert "deadline evidence" in result["diagnostic"]["exception"]


if __name__ == "__main__":
    test_provider_target_exception_keeps_other_providers_and_cause()
    test_remediation_timeout_exception_is_marked_incomplete()
