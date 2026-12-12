"""Atomic publication follows the precomputed collection verdict; run directly."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-embed-batch-atomic-writer-")
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

if os.environ.get("SPENDGUARD_WRITER_TEST_CHILD") != "1":
    with tempfile.TemporaryDirectory(prefix="spendguard-agent-writer-home-") as directory:
        root = Path(directory)
        home, work = root / "home", root / "work"
        home.mkdir()
        work.mkdir()
        env = dict(os.environ, HOME=str(home), SPENDGUARD_HOME=str(root / "spendguard"),
                   SPENDGUARD_TEST_ISOLATED="1", SPENDGUARD_NO_AUTOINSTALL="1", SPENDGUARD_WRITER_TEST_CHILD="1")
        raise SystemExit(subprocess.call([sys.executable, str(Path(__file__).resolve()), *sys.argv[1:]],
                                         env=env, cwd=work))

from spendguard.interface import capability_cli_dispatch_generation as writer  # noqa: E402
from spendguard.store.call_corpus import BatchNotFinishedError  # noqa: E402
from spendguard.store.call_corpus.batch_result_interpretation import EmbedCollectionVerdict  # noqa: E402


def atomic_writer_verdict(state, reasons=None):
    return EmbedCollectionVerdict({"state": state, "reasons": reasons or [],
                                   "counts": {"anomalies": 0, "missing": 0}})


class EmbedBatchAtomicWriterTests(unittest.TestCase):
    def test_pending_and_interrupted_download_leave_no_file_and_retry(self):
        for interrupted in (False, True):
            with self.subTest(interrupted=interrupted), tempfile.TemporaryDirectory(
                    prefix="spendguard-agent-writer-") as directory:
                destination = Path(directory) / "result.jsonl"

                def incomplete(*args, _interrupted=interrupted, **kwargs):
                    if _interrupted:
                        yield atomic_writer_verdict("INCOMPLETE")
                        yield "paid", [1.0], {}
                        raise OSError("download interrupted")
                    raise BatchNotFinishedError("batch", "in_progress")

                def complete(*args, **kwargs):
                    yield "paid", [1.0], {}
                    yield atomic_writer_verdict("COMPLETE")

                with patch("spendguard.interface.capability_registry.resolve_capability_callable",
                           return_value=incomplete):
                    with self.assertRaises((BatchNotFinishedError, RuntimeError)) as caught:
                        writer.write_embed_batch_jsonl("batch", destination, intent="test")
                staged = list(Path(directory).iterdir())
                self.assertEqual(len(staged), 1)
                self.assertIn(str(staged[0]), str(caught.exception))
                if interrupted:
                    self.assertEqual(json.loads(staged[0].read_text())["custom_id"], "paid")
                with patch("spendguard.interface.capability_registry.resolve_capability_callable",
                           return_value=complete):
                    self.assertEqual(writer.write_embed_batch_jsonl("batch", destination, intent="test")['rows'], 1)
                self.assertEqual(set(Path(directory).iterdir()), {destination, *staged})
                self.assertEqual(json.loads(destination.read_text())["vector"], [1.0])

    def test_verdict_drives_publication_name_and_result(self):
        for state, reasons in (("COMPLETE", []), ("INCOMPLETE", [{"code": "MISSING_UNKNOWN"}]),
                               ("INCOMPLETE", [{"code": "MISSING_IDS", "count": 1}]),
                               ("INCOMPLETE", [{"code": "VENDOR_FILE_UNREADABLE", "file": "error"}]),
                               ("INCOMPLETE", [{"code": "ANOMALIES", "count": 1}]),
                               ("INCOMPLETE", [{"code": "BATCH_TERMINAL", "batch_state": "expired"}])):
            with self.subTest(reasons=reasons), tempfile.TemporaryDirectory(
                    prefix="spendguard-agent-writer-") as directory:
                destination = Path(directory) / "result.jsonl"

                def collection(*args, _state=state, _reasons=reasons, **kwargs):
                    yield "paid", [1.0], {}
                    yield atomic_writer_verdict(_state, _reasons)

                with patch("spendguard.interface.capability_registry.resolve_capability_callable",
                           return_value=collection):
                    result = writer.write_embed_batch_jsonl("batch", destination, intent="test")
                expected = destination if state == "COMPLETE" else destination.with_name(destination.name + ".partial-INCOMPLETE")
                self.assertEqual(Path(result['output_path']), expected)
                self.assertEqual(result['state'], state)
                self.assertEqual(result['reasons'], reasons)
                self.assertEqual(json.loads(expected.read_text())['custom_id'], 'paid')

    def test_complete_publication_needs_no_hard_links_and_keeps_conflicts(self):
        with tempfile.TemporaryDirectory(prefix="spendguard-agent-writer-") as directory:
            destination = Path(directory) / "result.jsonl"

            def complete(*args, **kwargs):
                yield "paid", [1.0], {}
                yield atomic_writer_verdict("COMPLETE")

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
                yield atomic_writer_verdict("COMPLETE")

            with patch("spendguard.interface.capability_registry.resolve_capability_callable", return_value=complete), \
                    patch("ctypes.CDLL", return_value=object()), patch("os.link") as hardlink:
                with self.assertRaisesRegex(RuntimeError, 'staging file') as caught:
                    writer.write_embed_batch_jsonl("batch", destination, intent="test")
            hardlink.assert_not_called()
            self.assertFalse(destination.exists())
            (staged,) = Path(directory).iterdir()
            self.assertIn(str(staged), str(caught.exception))
            self.assertEqual(json.loads(staged.read_text())['custom_id'], 'paid')


if __name__ == "__main__":
    unittest.main(verbosity=2)
