"""Capture gap diagnostics try every destination and contain spool errors."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-capture-gap-spool-")
from unittest.mock import Mock

from spendguard.generate.spend_capture import spool_capture_gap_diagnostic


def test_capture_gap_diagnostic_spool_fallback_and_containment():
    first, second = object(), object()
    payload = {"capture_gap": True}
    accessors = Mock()
    accessors.resolve_spend_event_retry_paths.return_value = [first, second]
    accessors.resolve_append_admission_deadletter.side_effect = [OSError(), None]
    assert spool_capture_gap_diagnostic(payload, accessors) is second
    writes = accessors.resolve_append_admission_deadletter.call_args_list
    assert [call.args[0] for call in writes] == [first, second]
    assert writes[0].args[1] == writes[1].args[1]
    assert writes[0].args[1]["capture_gap"] is True
    assert isinstance(writes[0].args[1]["spooled_at"], float)

    accessors.resolve_spend_event_retry_paths.side_effect = OSError()
    assert spool_capture_gap_diagnostic(payload, accessors) is None
    accessors.resolve_spend_event_retry_paths.side_effect = None
    accessors.resolve_append_admission_deadletter.side_effect = OSError()
    assert spool_capture_gap_diagnostic(payload, accessors) is None


if __name__ == "__main__":
    test_capture_gap_diagnostic_spool_fallback_and_containment()
