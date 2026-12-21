"""HTTP failures retain structured evidence for downstream lane handling."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-zai-http-evidence-")

import io
import urllib.error
import unittest
from email.message import Message
from unittest.mock import patch

from spendguard.generate.execution import execution_accessors, zai_exec

RATE_LIMIT_STATUS = 429
RETRY_AFTER_SECONDS = 17
EVIDENCE_REPETITIONS = 100


class ZaiLaneHttpFailureEvidenceTests(unittest.TestCase):
    def test_rate_limit_preserves_status_header_and_whole_body(self):
        payload = b"provider failure " * EVIDENCE_REPETITIONS
        for retry_after in (RETRY_AFTER_SECONDS, None):
            with self.subTest(retry_after=retry_after):
                headers = Message()
                if retry_after is not None:
                    headers["Retry-After"] = str(retry_after)

                def fail_request(*args, failure_headers=headers, **kwargs):
                    raise urllib.error.HTTPError(zai_exec._base_url(), RATE_LIMIT_STATUS, "limited", failure_headers,
                                                 io.BytesIO(payload))

                with (patch.object(zai_exec, "_key", return_value=True),
                      patch.object(zai_exec, "_ZAI_MAX_429_RETRIES", 0),
                      patch.object(execution_accessors, "admit_prepared_provider_call", side_effect=fail_request)):
                    result = zai_exec.run_prompt("fixture", model="fixture", max_tokens=1)
                self.assertEqual(result.get("status_code"), RATE_LIMIT_STATUS)
                self.assertNotIn("http_status", result)
                self.assertEqual(result.get("retry_after_s"), retry_after)
                self.assertIn(payload.decode(), result["error"])


if __name__ == "__main__":
    unittest.main()
