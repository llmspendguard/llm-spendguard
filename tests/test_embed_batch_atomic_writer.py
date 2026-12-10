"""Atomic writer and CLI contract; run directly."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

if os.environ.get("SPENDGUARD_WRITER_TEST_CHILD") != "1":
    with tempfile.TemporaryDirectory(prefix="spendguard-writer-home-") as home:
        env = dict(os.environ, SPENDGUARD_HOME=home, SPENDGUARD_WRITER_TEST_CHILD="1")
        raise SystemExit(subprocess.call([sys.executable, *sys.argv], env=env))

from spendguard.interface import capability_cli_callable_generation as cli  # noqa: E402
from spendguard.interface import capability_cli_dispatch_generation as writer  # noqa: E402
from spendguard.store.call_corpus import BatchNotFinishedError, BatchTerminalError  # noqa: E402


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
                    with self.assertRaises((BatchNotFinishedError, RuntimeError)):
                        writer.write_embed_batch_jsonl("batch", destination, intent="test")
                staged = list(Path(directory).iterdir())
                self.assertEqual(len(staged), int(interrupted))
                if interrupted:
                    self.assertEqual(json.loads(staged[0].read_text())["custom_id"], "paid")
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
            self.assertFalse(destination.exists())
            self.assertEqual(json.loads(Path(result['output_path']).read_text())["custom_id"], "paid")
            with patch("spendguard.interface.capability_surface_generation.capture_capability_tool_call",
                       return_value=result):
                handled, exit_code = cli.invoke_callable_cli_command(
                    'collect-embed-batch', ['--batch-id', 'batch', '--output-path', str(destination),
                                            '--intent', 'test'])
            self.assertTrue(handled)
            self.assertNotEqual(exit_code, 0)

    def test_failed_output_and_publication_failure_preserve_paid_rows(self):
        with tempfile.TemporaryDirectory(prefix="spendguard-agent-writer-") as directory:
            destination = Path(directory) / "result.jsonl"

            def failed(*args, **kwargs):
                yield "paid", [1.0], {}
                raise BatchTerminalError("batch", "failed", {}, yielded=1, output_available=True)

            with patch("spendguard.interface.capability_registry.resolve_capability_callable", return_value=failed):
                result = writer.write_embed_batch_jsonl("batch", destination, intent="test")
            self.assertEqual(result['state'], 'failed')
            self.assertFalse(destination.exists())
            self.assertEqual(json.loads(Path(result['output_path']).read_text())['custom_id'], 'paid')
            self.assertEqual(cli.embed_collection_cli_exit_code('embed_batch_collect', result), 1)

            with patch("spendguard.interface.capability_registry.resolve_capability_callable", return_value=failed):
                with self.assertRaisesRegex(RuntimeError, 'stag') as caught:
                    writer.write_embed_batch_jsonl("batch", destination, intent="test")
            retained = set(Path(directory).iterdir()) - {Path(result['output_path'])}
            self.assertEqual(len(retained), 1)
            self.assertIn(str(retained.pop()), str(caught.exception))

    def test_complete_publication_needs_no_hard_links_and_keeps_conflicts(self):
        with tempfile.TemporaryDirectory(prefix="spendguard-agent-writer-") as directory:
            destination = Path(directory) / "result.jsonl"

            def complete(*args, **kwargs):
                yield "paid", [1.0], {}

            with patch("spendguard.interface.capability_registry.resolve_capability_callable", return_value=complete):
                with patch("os.link", side_effect=AssertionError("hard links unavailable")):
                    writer.write_embed_batch_jsonl("batch", destination, intent="test")
                with self.assertRaisesRegex(RuntimeError, 'staging file') as caught:
                    writer.write_embed_batch_jsonl("batch", destination, intent="test")
            self.assertEqual(json.loads(destination.read_text())['custom_id'], 'paid')
            retained = set(Path(directory).iterdir()) - {destination}
            self.assertEqual(len(retained), 1)
            self.assertIn(str(retained.pop()), str(caught.exception))

    def test_unavailable_exclusive_rename_keeps_staging_without_link(self):
        with tempfile.TemporaryDirectory(prefix="spendguard-agent-writer-") as directory:
            destination = Path(directory) / "result.jsonl"

            def complete(*args, **kwargs):
                yield "paid", [1.0], {}

            with patch("spendguard.interface.capability_registry.resolve_capability_callable", return_value=complete), \
                    patch("ctypes.CDLL", return_value=object()), patch("os.link") as hardlink:
                with self.assertRaisesRegex(RuntimeError, 'staging file') as caught:
                    writer.write_embed_batch_jsonl("batch", destination, intent="test")
            hardlink.assert_not_called()
            self.assertFalse(destination.exists())
            (staged,) = Path(directory).iterdir()
            self.assertIn(str(staged), str(caught.exception))
            self.assertEqual(json.loads(staged.read_text())['custom_id'], 'paid')

    def test_unknown_reconciliation_is_not_published_as_complete(self):
        with tempfile.TemporaryDirectory(prefix="spendguard-agent-writer-") as directory:
            destination = Path(directory) / "result.jsonl"

            def unknown(*args, **kwargs):
                yield "paid", [1.0], {}
                yield None, None, {"error": "MISSING_UNKNOWN", "reason": "input unavailable"}

            with patch("spendguard.interface.capability_registry.resolve_capability_callable", return_value=unknown):
                result = writer.write_embed_batch_jsonl("batch", destination, intent="test")
            self.assertFalse(destination.exists())
            self.assertEqual(len(Path(result['output_path']).read_text().splitlines()), 2)
            self.assertNotEqual(cli.embed_collection_cli_exit_code('embed_batch_collect', result), 0)

    def test_known_missing_is_partial_and_cli_fails(self):
        with tempfile.TemporaryDirectory(prefix="spendguard-agent-writer-") as directory:
            destination = Path(directory) / "result.jsonl"

            def missing(*args, **kwargs):
                yield "paid", [1.0], {}
                yield "missing", None, {"error": "MISSING"}

            with patch("spendguard.interface.capability_registry.resolve_capability_callable", return_value=missing):
                result = writer.write_embed_batch_jsonl("batch", destination, intent="test")
            self.assertFalse(destination.exists())
            self.assertEqual(result['state'], 'INCOMPLETE')
            self.assertEqual(result['missing_ids'], ['missing'])
            self.assertNotEqual(cli.embed_collection_cli_exit_code('embed_batch_collect', result), 0)

    def test_incomplete_vendor_download_is_published_as_partial(self):
        with tempfile.TemporaryDirectory(prefix="spendguard-agent-writer-") as directory:
            destination = Path(directory) / "result.jsonl"

            def incomplete_download(*args, **kwargs):
                yield "paid", [1.0], {}
                yield None, None, {"error": "VENDOR_FILE_INCOMPLETE", "reason": "download failed"}

            with patch("spendguard.interface.capability_registry.resolve_capability_callable",
                       return_value=incomplete_download):
                result = writer.write_embed_batch_jsonl("batch", destination, intent="test")
            self.assertFalse(destination.exists())
            self.assertEqual(result['state'], 'vendor-file-incomplete')
            self.assertEqual(len(Path(result['output_path']).read_text().splitlines()), 2)
            self.assertNotEqual(cli.embed_collection_cli_exit_code('embed_batch_collect', result), 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
