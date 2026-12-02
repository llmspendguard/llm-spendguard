import os

import psutil
import pytest

from spendguard.manage.token_operations import execution_journal, warm_stdio_daemon


@pytest.mark.parametrize("version", [None, "different-version"])
def test_owner_liveness_preserves_live_pid_under_psutil_skew(monkeypatch, version):
    pid = os.getpid()
    birth = psutil.Process(pid).create_time()
    monkeypatch.setattr(psutil.Process, "create_time", lambda self: birth)
    stamped = birth + 9.0
    assert warm_stdio_daemon._warm_owner_identity_state(pid, repr(stamped), version) != warm_stdio_daemon.WARM_OWNER_IDENTITY_DEAD
    assert not warm_stdio_daemon._warm_owner_provably_dead(pid, repr(stamped), version)
    record = {"owner_pid": pid, "owner_birth": stamped, "owner_psutil_version": version}
    assert execution_journal._durable_execution_owner_alive(record)
    assert execution_journal._durable_execution_has_live_process(record)


def test_owner_liveness_detects_same_version_recycle_and_missing_pid(monkeypatch):
    pid = os.getpid()
    birth = psutil.Process(pid).create_time()
    monkeypatch.setattr(psutil.Process, "create_time", lambda self: birth)
    stamped = birth + 9.0
    assert warm_stdio_daemon._warm_owner_identity_state(pid, repr(stamped), psutil.__version__) == warm_stdio_daemon.WARM_OWNER_IDENTITY_DEAD
    assert not execution_journal._durable_execution_owner_alive(
        {"owner_pid": pid, "owner_birth": stamped, "owner_psutil_version": psutil.__version__})
    def missing_process(_pid):
        raise psutil.NoSuchProcess(_pid)
    monkeypatch.setattr(psutil, "Process", missing_process)
    assert warm_stdio_daemon._warm_owner_identity_state(pid, repr(stamped), psutil.__version__) == warm_stdio_daemon.WARM_OWNER_IDENTITY_DEAD
    assert not execution_journal._durable_execution_owner_alive({"owner_pid": pid, "owner_birth": stamped})


if __name__ == "__main__":
    for stamped_version in (None, "different-version"):
        with pytest.MonkeyPatch.context() as patch:
            test_owner_liveness_preserves_live_pid_under_psutil_skew(patch, stamped_version)
    with pytest.MonkeyPatch.context() as patch:
        test_owner_liveness_detects_same_version_recycle_and_missing_pid(patch)
