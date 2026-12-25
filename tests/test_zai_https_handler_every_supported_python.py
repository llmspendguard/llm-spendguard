"""The Z.ai HTTPS handler opens a connection on every Python version the package supports.

The handler read a private attribute of the standard library's HTTPS handler and passed the connection an argument,
both of which exist only on Python 3.11. On 3.12 and later every Z.ai HTTP call ended with an AttributeError before
anything was sent. Hostname checking belongs to the SSL context, which every supported version honours.
"""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-zai-https-python-")

import http.client
import inspect
import ssl
import unittest
import urllib.request
from unittest.mock import patch

from spendguard.generate.execution import zai_exec

ZAI_TEST_URL = "https://zai-handler-test.invalid/v1"
PRIVATE_HANDLER_ATTRIBUTE_ABSENT_AFTER_3_11 = "_check_hostname"


class ZaiHttpsHandlerEverySupportedPythonTests(unittest.TestCase):
    def open_with_recorded_connection_arguments(self, handler):
        recorded = {}

        def record_do_open(connection_factory, request, **connection_arguments):
            recorded["factory"] = connection_factory
            recorded["arguments"] = connection_arguments
            return "opened"

        with patch.object(handler, "do_open", side_effect=record_do_open):
            outcome = handler.open_zai_https(urllib.request.Request(ZAI_TEST_URL))
        return outcome, recorded

    def test_handler_opens_without_the_private_attribute_newer_pythons_lack(self):
        context = ssl.create_default_context()
        handler = zai_exec._ZaiHTTPSHandler(zai_exec._ZaiAttemptSocketOwner(), context)
        # Python 3.12 and later do not set this attribute; removing it reproduces them on 3.11.
        handler.__dict__.pop(PRIVATE_HANDLER_ATTRIBUTE_ABSENT_AFTER_3_11, None)
        outcome, recorded = self.open_with_recorded_connection_arguments(handler)
        self.assertEqual(outcome, "opened")
        self.assertIs(recorded["arguments"]["context"], context)

    def test_connection_arguments_are_accepted_by_this_python(self):
        context = ssl.create_default_context()
        handler = zai_exec._ZaiHTTPSHandler(zai_exec._ZaiAttemptSocketOwner(), context)
        _, recorded = self.open_with_recorded_connection_arguments(handler)
        accepted = inspect.signature(http.client.HTTPSConnection.__init__).parameters
        unknown = sorted(name for name in recorded["arguments"] if name not in accepted)
        self.assertEqual(unknown, [], f"arguments this Python's HTTPS connection does not take: {unknown}")

    def test_hostname_checking_stays_on_through_the_context(self):
        context = ssl.create_default_context()
        handler = zai_exec._ZaiHTTPSHandler(zai_exec._ZaiAttemptSocketOwner(), context)
        _, recorded = self.open_with_recorded_connection_arguments(handler)
        self.assertTrue(recorded["arguments"]["context"].check_hostname)
        self.assertEqual(recorded["arguments"]["context"].verify_mode, ssl.CERT_REQUIRED)
        connection = recorded["factory"]("zai-handler-test.invalid", **recorded["arguments"])
        self.assertIsInstance(connection, zai_exec._ZaiHTTPSConnection)


if __name__ == "__main__":
    unittest.main()
