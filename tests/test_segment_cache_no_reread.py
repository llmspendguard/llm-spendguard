"""Regression tests for the per-transcript batch link cache."""

from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix="sg-batch-links-")

import contextlib
import io
import json
import os
import sqlite3
from pathlib import Path
from types import SimpleNamespace
import tracemalloc
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from spendguard.analyze.learning import conv

MEMORY_SMALL_SEGMENTS = 200
MEMORY_LARGE_SEGMENTS = 4000
MEMORY_MAX_RATIO = 5
SQLITE_IDENTITY_SIGN_BIT = 1 << 63
SQLITE_IDENTITY_UNSIGNED_LIMIT = 1 << 64
SQLITE_OUT_OF_RANGE_FILE_TIME_NS = 9_999_999_999_000_000_000


def _batch_link_record(role, content, cwd=""):
    return {"type": role, "cwd": cwd, "message": {"content": content}}


def _write_batch_link_transcript(path, records):
    path.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")


def _batch_link_map_uncached(root):
    """The previous batch_project_map implementation, over its unchanged segments API."""
    store = conv._seg_get_all()
    result = {}
    for segment in conv.segments(root):
        decision = store.get(segment["seg_id"])
        for batch_id in segment["batch_ids"]:
            if batch_id in result:
                continue
            if decision and (decision.get("project") or decision.get("org")):
                result[batch_id] = {**decision, "org": conv._canon(decision.get("org")),
                                    "team": conv._canon(decision.get("team")),
                                    "project": conv._canon(decision.get("project")),
                                    "prior": segment["project_prior"], "seg_id": segment["seg_id"],
                                    "evidenced": True}
            else:
                org, team = conv._prior_org_team(segment["project_prior"])
                result[batch_id] = {"org": org, "team": team, "project": (segment["project_prior"] or "").lower(),
                                    "confidence": 0, "source": "prior", "prior": segment["project_prior"],
                                    "seg_id": segment["seg_id"], "evidenced": True}
    return result


def test_batch_link_cache_reuses_only_unchanged_files():
    with TemporaryDirectory() as root, patch.object(conv, "_seg_get_all", return_value={}), \
            patch.object(conv, "_prior_org_team", return_value=("", "")):
        paths = [Path(root) / (uuid4().hex + ".jsonl") for _ in range(2)]
        for path in paths:
            _write_batch_link_transcript(path, [_batch_link_record("user", uuid4().hex),
                                                _batch_link_record("assistant", "batch_" + uuid4().hex)])
        expected = _batch_link_map_uncached(root)
        assert conv.batch_project_map(root) == expected
        original = conv._stream_transcript_jsonl_lines
        reads = []

        def track_batch_link_read(path):
            reads.append(os.fspath(path))
            yield from original(path)

        with patch.object(conv, "_stream_transcript_jsonl_lines", side_effect=track_batch_link_read):
            assert conv.batch_project_map(root) == expected
            assert reads == []
            with paths[0].open("a", encoding="utf-8") as transcript:
                transcript.write(json.dumps(_batch_link_record("user", uuid4().hex)) + "\n")
            assert conv.batch_project_map(root) == _batch_link_map_uncached(root)
            # The oracle reads both files after the call; the first read belongs to the cache call.
            assert reads[0] == str(paths[0])
            assert reads.count(str(paths[0])) == 2
            assert reads.count(str(paths[1])) == 1


def test_batch_link_cache_matches_segments_and_replays_gaps():
    with TemporaryDirectory() as root, patch.object(conv, "_seg_get_all", return_value={}), \
            patch.object(conv, "_prior_org_team", return_value=("", "")):
        batch = "batch_" + uuid4().hex
        first = Path(root) / "a.jsonl"
        second = Path(root) / "b.jsonl"
        _write_batch_link_transcript(first, [_batch_link_record("assistant", batch, root),
            _batch_link_record("user", uuid4().hex), _batch_link_record("assistant", batch + " batch_" + uuid4().hex),
            _batch_link_record("user", uuid4().hex, str(Path(root) / "next")),
            _batch_link_record("assistant", "batch_" + uuid4().hex)])
        with first.open("ab") as transcript:
            transcript.write(b"{bad json\n\xff\n")
        _write_batch_link_transcript(second, [_batch_link_record("user", uuid4().hex),
                                              _batch_link_record("assistant", batch)])
        with contextlib.redirect_stderr(io.StringIO()):
            expected = _batch_link_map_uncached(root)
        gaps = []
        for _ in range(2):
            captured = io.StringIO()
            with contextlib.redirect_stderr(captured):
                assert conv.batch_project_map(root) == expected
            gaps.append(captured.getvalue())
        assert gaps[0] == gaps[1]
        assert "transcript_invalid_utf8" in gaps[0] and "transcript_malformed_line" in gaps[0]
        assert conv.batch_project_map(str(second)) == _batch_link_map_uncached(str(second))


def test_batch_link_cache_refreshes_decisions_and_file_identity():
    with TemporaryDirectory() as root, patch.object(conv, "_prior_org_team", return_value=("", "")):
        path = Path(root) / (uuid4().hex + ".jsonl")
        first = "batch_" + uuid4().hex
        second = "batch_" + uuid4().hex
        _write_batch_link_transcript(path, [_batch_link_record("user", uuid4().hex),
                                            _batch_link_record("assistant", first)])
        decisions = {}
        with patch.object(conv, "_seg_get_all", side_effect=lambda: decisions):
            prior = conv.batch_project_map(root)
            segment_id = prior[first]["seg_id"]
            decisions[segment_id] = {"project": "decided", "source": "human"}
            assert conv.batch_project_map(root)[first]["project"] == "decided"
            original_size = path.stat().st_size
            replacement = Path(root) / (uuid4().hex + ".tmp")
            replacement.write_bytes(path.read_bytes().replace(first.encode(), second.encode()))
            assert replacement.stat().st_size == original_size
            os.replace(replacement, path)
            assert set(conv.batch_project_map(root)) == {second}
            with path.open("a", encoding="utf-8") as transcript:
                transcript.write(json.dumps(_batch_link_record("assistant", first)) + "\n")
            assert set(conv.batch_project_map(root)) == {first, second}
            _write_batch_link_transcript(path, [_batch_link_record("assistant", first)])
            assert set(conv.batch_project_map(root)) == {first}
            path.unlink()
            assert conv.batch_project_map(root) == {}


def test_batch_link_cache_memory_independent_of_nonbatch_segments():
    with TemporaryDirectory() as root, patch.object(conv, "_seg_get_all", return_value={}):
        path = Path(root) / (uuid4().hex + ".jsonl")
        record = json.dumps(_batch_link_record("user", uuid4().hex * 100)) + "\n"
        peaks = []
        for count in (MEMORY_SMALL_SEGMENTS, MEMORY_LARGE_SEGMENTS):
            path.write_text(record * count, encoding="utf-8")
            tracemalloc.start()
            assert conv.batch_project_map(str(path)) == {}
            peaks.append(tracemalloc.get_traced_memory()[1])
            tracemalloc.stop()
        assert peaks[1] < peaks[0] * MEMORY_MAX_RATIO, peaks


def test_batch_link_cache_handles_corruption_busy_lock_and_private_prompts():
    from spendguard.analyze.learning import transcript_batch_link_cache as link_cache
    with TemporaryDirectory() as root, TemporaryDirectory() as cache_root, \
            patch.object(conv, "_seg_get_all", return_value={}), \
            patch.object(conv, "_prior_org_team", return_value=("", "")), \
            patch.object(conv.config, "db_path", return_value=str(Path(cache_root) / "ledger.sqlite")):
        path = Path(root) / (uuid4().hex + ".jsonl")
        prompt = uuid4().hex * 4
        _write_batch_link_transcript(path, [_batch_link_record("user", prompt),
                                            _batch_link_record("assistant", "batch_" + uuid4().hex)])
        expected = _batch_link_map_uncached(root)
        assert conv.batch_project_map(root) == expected
        cache = Path(cache_root) / link_cache.BATCH_LINK_CACHE_FILENAME
        assert cache.exists()
        assert prompt.encode() not in cache.read_bytes()
        cache.write_bytes(b"corrupt cache")
        warning = io.StringIO()
        with contextlib.redirect_stderr(warning):
            assert conv.batch_project_map(root) == expected
        assert warning.getvalue()
        with patch.object(conv.config, "single_instance_lock", return_value=contextlib.nullcontext(False)):
            warning = io.StringIO()
            with contextlib.redirect_stderr(warning):
                assert conv.batch_project_map(root) == expected
            assert warning.getvalue()


def test_batch_link_cache_rereads_growth_during_stream():
    with TemporaryDirectory() as root, patch.object(conv, "_seg_get_all", return_value={}), \
            patch.object(conv, "_prior_org_team", return_value=("", "")):
        path = Path(root) / (uuid4().hex + ".jsonl")
        first = "batch_" + uuid4().hex
        second = "batch_" + uuid4().hex
        _write_batch_link_transcript(path, [_batch_link_record("assistant", first)])
        original = conv._stream_transcript_jsonl_lines
        reads = []

        def grow_batch_link_stream(filename):
            reads.append(filename)
            for line in original(filename):
                yield line
            if len(reads) == 1:
                with path.open("a", encoding="utf-8") as transcript:
                    transcript.write(json.dumps(_batch_link_record("assistant", second)) + "\n")

        with patch.object(conv, "_stream_transcript_jsonl_lines", side_effect=grow_batch_link_stream):
            conv.batch_project_map(root)
            assert set(conv.batch_project_map(root)) == {first, second}
            assert len(reads) == 2
            assert set(conv.batch_project_map(root)) == {first, second}
            assert len(reads) == 2


def test_batch_link_cache_accepts_sqlite_identity_boundaries():
    from spendguard.analyze.learning import transcript_batch_link_cache as link_cache
    with TemporaryDirectory() as root, TemporaryDirectory() as cache_root, \
            patch.object(conv, "_seg_get_all", return_value={}), \
            patch.object(conv, "_prior_org_team", return_value=("", "")), \
            patch.object(conv.config, "db_path", return_value=str(Path(cache_root) / "ledger.sqlite")):
        path = Path(root) / (uuid4().hex + ".jsonl")
        batch = "batch_" + uuid4().hex
        _write_batch_link_transcript(path, [_batch_link_record("assistant", batch, root)])
        expected = _batch_link_map_uncached(root)
        assert expected[batch]["project"] == Path(root).name.lower()
        assert conv.batch_project_map(root) == expected
        cache = Path(cache_root) / link_cache.BATCH_LINK_CACHE_FILENAME
        ordinary_stat = path.stat()
        with sqlite3.connect(cache) as db:
            assert db.execute("SELECT device,inode FROM files WHERE path=?", (str(path),)).fetchone() == (
                ordinary_stat.st_dev, ordinary_stat.st_ino)
        original_stat = os.stat
        original_read = conv._stream_transcript_jsonl_lines
        reads = []

        def count_identity_transcript_reads(filename):
            reads.append(filename)
            yield from original_read(filename)

        def identity_stat(filename, *args, **kwargs):
            result = original_stat(filename, *args, **kwargs)
            if os.fspath(filename) != str(path):
                return result
            return SimpleNamespace(st_dev=device, st_ino=inode, st_size=result.st_size,
                                   st_mtime_ns=result.st_mtime_ns, st_ctime_ns=result.st_ctime_ns,
                                   st_mode=result.st_mode)

        with patch.object(conv, "_stream_transcript_jsonl_lines", side_effect=count_identity_transcript_reads):
            # The initial row has the same raw identity as rows written by the old code.
            assert conv.batch_project_map(root) == expected
            assert not reads
            with patch.object(link_cache.os, "stat", side_effect=identity_stat):
                for device, inode in ((SQLITE_IDENTITY_SIGN_BIT, SQLITE_IDENTITY_UNSIGNED_LIMIT - 1),
                                      (-1, SQLITE_IDENTITY_SIGN_BIT)):
                    reads.clear()
                    assert conv.batch_project_map(root) == expected
                    assert reads == [str(path)]
                    reads.clear()
                    assert conv.batch_project_map(root) == expected
                    assert not reads
                for device, inode in ((SQLITE_IDENTITY_UNSIGNED_LIMIT, 0), (0, -SQLITE_IDENTITY_SIGN_BIT - 1)):
                    reads.clear()
                    assert conv.batch_project_map(root) == expected
                    assert reads == [str(path)]
                    with sqlite3.connect(cache) as db:
                        assert db.execute("SELECT count(*) FROM files WHERE path=?", (str(path),)).fetchone()[0] == 0
                        assert db.execute("SELECT count(*) FROM links WHERE file=?", (str(path),)).fetchone()[0] == 0


def test_batch_link_cache_rejects_out_of_range_file_times():
    from spendguard.analyze.learning import transcript_batch_link_cache as link_cache
    with TemporaryDirectory() as root, TemporaryDirectory() as cache_root, \
            patch.object(conv, "_seg_get_all", return_value={}), \
            patch.object(conv, "_prior_org_team", return_value=("", "")), \
            patch.object(conv.config, "db_path", return_value=str(Path(cache_root) / "ledger.sqlite")):
        paths = [Path(root) / (uuid4().hex + ".jsonl") for _ in range(2)]
        batches = ["batch_" + uuid4().hex for _ in paths]
        for path, batch in zip(paths, batches):
            _write_batch_link_transcript(path, [_batch_link_record("assistant", batch, root)])
        expected = _batch_link_map_uncached(root)
        assert all(expected[batch]["project"] == Path(root).name.lower() for batch in batches)
        cache = Path(cache_root) / link_cache.BATCH_LINK_CACHE_FILENAME
        original_stat = os.stat
        original_read = conv._stream_transcript_jsonl_lines
        reads = []

        def count_time_transcript_reads(filename):
            reads.append(os.fspath(filename))
            yield from original_read(filename)

        def out_of_range_time_stat(filename, *args, **kwargs):
            result = original_stat(filename, *args, **kwargs)
            if os.fspath(filename) != str(paths[0]):
                return result
            return SimpleNamespace(st_dev=result.st_dev, st_ino=result.st_ino, st_size=result.st_size,
                                   st_mtime_ns=mtime_ns if mtime_ns is not None else result.st_mtime_ns,
                                   st_ctime_ns=ctime_ns if ctime_ns is not None else result.st_ctime_ns,
                                   st_mode=result.st_mode)

        with patch.object(conv, "_stream_transcript_jsonl_lines", side_effect=count_time_transcript_reads):
            for mtime_ns, ctime_ns in ((SQLITE_OUT_OF_RANGE_FILE_TIME_NS, None),
                                       (None, SQLITE_OUT_OF_RANGE_FILE_TIME_NS)):
                assert conv.batch_project_map(root) == expected
                with sqlite3.connect(cache) as db:
                    assert db.execute("SELECT count(*) FROM files WHERE path=?", (str(paths[0]),)).fetchone()[0] == 1
                    assert db.execute("SELECT count(*) FROM links WHERE file=?", (str(paths[0]),)).fetchone()[0] == 1
                with patch.object(link_cache.os, "stat", side_effect=out_of_range_time_stat):
                    for _ in range(2):
                        reads.clear()
                        assert conv.batch_project_map(root) == expected
                        assert reads == [str(paths[0])]
                        with sqlite3.connect(cache) as db:
                            assert db.execute("SELECT count(*) FROM files WHERE path=?", (str(paths[0]),)).fetchone()[0] == 0
                            assert db.execute("SELECT count(*) FROM links WHERE file=?", (str(paths[0]),)).fetchone()[0] == 0
                            assert db.execute("SELECT count(*) FROM files WHERE path=?", (str(paths[1]),)).fetchone()[0] == 1


def test_build_signals_reuses_one_batch_link_map():
    from spendguard import backfill, conv as public_conv, reconcile_openai
    from spendguard.egress import signal
    with patch.object(backfill, "_openai_rows", return_value=[]), \
            patch.object(backfill, "_anthropic_rows", return_value=[]), \
            patch.object(reconcile_openai, "load_key", return_value=""), \
            patch.object(reconcile_openai, "fetch_batches", return_value=[]), \
            patch.object(public_conv, "batch_project_map", return_value={}) as batch_map:
        signal.build_signals()
        assert batch_map.call_count == 1


if __name__ == "__main__":
    test_batch_link_cache_reuses_only_unchanged_files()
    test_batch_link_cache_matches_segments_and_replays_gaps()
    test_batch_link_cache_refreshes_decisions_and_file_identity()
    test_batch_link_cache_memory_independent_of_nonbatch_segments()
    test_batch_link_cache_handles_corruption_busy_lock_and_private_prompts()
    test_batch_link_cache_rereads_growth_during_stream()
    test_batch_link_cache_accepts_sqlite_identity_boundaries()
    test_batch_link_cache_rejects_out_of_range_file_times()
    test_build_signals_reuses_one_batch_link_map()
