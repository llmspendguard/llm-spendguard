"""Atomic writer and CLI contract; run directly."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from spendguard.interface import capability_cli_callable_generation as cli
from spendguard.interface import capability_cli_dispatch_generation as writer
from spendguard.store.call_corpus import BatchNotFinishedError, BatchTerminalError


class EmbedBatchAtomicWriterTests(unittest.TestCase):
    def test_pending_and_interrupted_download_leave_no_file_and_retry(self):
        for interrupted in (False, True):
            with self.subTest(interrupted=interrupted), tempfile.TemporaryDirectory(
                    prefix="spendguard-agent-writer-") as directory:
                destination = Path(directory) / "result.jsonl"

                def incomplete(*args, _interrupted=interrupted, **kwargs):
                    if _interrupted:
                        yield "paid", [1.0], {}
                        raise OSError("download interrupted")
                    raise BatchNotFinishedError("batch", "in_progress")

                def complete(*args, **kwargs):
                    yield "paid", [1.0], {}

                with patch("spendguard.interface.capability_registry.resolve_capability_callable",
                           return_value=incomplete):
                    with self.assertRaises((BatchNotFinishedError, OSError)):
                        writer.write_embed_batch_jsonl("batch", destination, intent="test")
                self.assertEqual(list(Path(directory).iterdir()), [])
                with patch("spendguard.interface.capability_registry.resolve_capability_callable",
                           return_value=complete):
                    self.assertEqual(writer.write_embed_batch_jsonl("batch", destination, intent="test")['rows'], 1)
                self.assertEqual(json.loads(destination.read_text())["vector"], [1.0])

    def test_partial_file_reports_lifecycle_and_cli_fails(self):
        with tempfile.TemporaryDirectory(prefix="spendguard-agent-writer-") as directory:
            destination = Path(directory) / "result.jsonl"

            def partial(*args, **kwargs):
                yield "paid", [1.0], {}
                error = BatchTerminalError("batch", "expired", {"reason": "expired"})
                error.yielded, error.failed, error.missing = 1, 0, 2
                error.output_available = True
                raise error

            with patch("spendguard.interface.capability_registry.resolve_capability_callable", return_value=partial):
                result = writer.write_embed_batch_jsonl("batch", destination, intent="test")
            self.assertEqual((result['state'], result['yielded'], result['failed'], result['missing']),
                             ('expired', 1, 0, 2))
            self.assertIn('only the completed rows', result['message'])
            self.assertEqual(json.loads(destination.read_text())["custom_id"], "paid")
            with patch("spendguard.interface.capability_surface_generation.capture_capability_tool_call",
                       return_value=result):
                handled, exit_code = cli.invoke_callable_cli_command(
                    'collect-embed-batch', ['--batch-id', 'batch', '--output-path', str(destination),
                                            '--intent', 'test'])
            self.assertTrue(handled)
            self.assertNotEqual(exit_code, 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
