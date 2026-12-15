"""Top-level refusal types retain the identities raised by admission."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-public-refusal-class-identity-")

from spendguard import LaneUnavailableRefusal, MeteredCallRefused, SpendGateRefused
from spendguard.manage.admission import spend_refusal_error


def test_public_refusal_class_identity():
    assert LaneUnavailableRefusal is spend_refusal_error.LaneUnavailableRefusal
    assert MeteredCallRefused is spend_refusal_error.MeteredCallRefused
    assert SpendGateRefused is spend_refusal_error.SpendGateRefused
    assert issubclass(LaneUnavailableRefusal, MeteredCallRefused)
    assert issubclass(MeteredCallRefused, SpendGateRefused)


if __name__ == "__main__":
    test_public_refusal_class_identity()
    print("[OK] public refusal class identities and hierarchy")
