"""Regression guards for response ownership and audit-write refusal."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-fd-refusal-cleanup-")

import errno
import socket
from unittest.mock import patch

from spendguard.generate.spend_capture import http_capture
from spendguard.manage.admission import gate


def verify_urllib_refusal_closes_socket():
    response, peer = socket.socketpair()
    try:
        wrapped = http_capture._wrap_urllib_open(lambda *_args, **_kwargs: response)
        with patch.object(http_capture, "_enabled", return_value=True), patch.object(
            http_capture, "_capture_urllib", side_effect=gate.GateLogWriteRefusal("audit")
        ):
            try:
                wrapped(None, None)
            except gate.GateLogWriteRefusal:
                assert response.fileno() == -1, "refused urllib response still owns a socket"
            else:
                raise AssertionError("audit refusal was swallowed")
    finally:
        response.close()
        peer.close()


def verify_gate_emfile_refuses_unlogged_call():
    with patch("builtins.open", side_effect=OSError(errno.EMFILE, "descriptor limit")):
        try:
            gate._log({})
        except gate.GateLogWriteRefusal as error:
            assert isinstance(error.__cause__, OSError) and error.__cause__.errno == errno.EMFILE
        else:
            raise AssertionError("gate accepted an unlogged call after EMFILE")


if __name__ == "__main__":
    verify_urllib_refusal_closes_socket()
    verify_gate_emfile_refuses_unlogged_call()
    print("[OK] urllib refusal socket cleanup and gate EMFILE refusal")
