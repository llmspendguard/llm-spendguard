"""Rebuildable per-transcript projection of batch attribution links."""
import glob
import json
import os
import sqlite3
import sys
import time

BATCH_LINK_CACHE_FILENAME = "transcript_batch_links.sqlite3"
BATCH_LINK_LOCK_NAME = "transcript_batch_links"
BATCH_LINK_FORMAT_VERSION = 1
BATCH_LINK_COMMIT_SECONDS = 1.0


class BatchLinkCacheFailure(Exception):
    """The optional projection cache could not be used."""


def _open_batch_link_db(path):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    db = sqlite3.connect(path)
    try:
        db.execute("CREATE TABLE IF NOT EXISTS files (path TEXT PRIMARY KEY, device INTEGER, inode INTEGER, "
                   "size INTEGER, mtime_ns INTEGER, ctime_ns INTEGER, version INTEGER, gap TEXT)")
        db.execute("CREATE TABLE IF NOT EXISTS links (file TEXT, ordinal INTEGER, seg_id TEXT, "
                   "project_prior TEXT, batch_ids TEXT, PRIMARY KEY(file, ordinal))")
        return db
    except Exception:
        db.close()
        raise


def _batch_link_file_identity(stat, convert_identity, convert_times):
    try:
        device, inode = convert_identity(stat.st_dev), convert_identity(stat.st_ino)
    except ValueError:
        return None
    times = convert_times(stat)
    if times is None:
        return None
    return (device, inode, stat.st_size, *times, BATCH_LINK_FORMAT_VERSION)


def _stream_cached_batch_file(db, path, stat, read_uncached_links, convert_identity, convert_times):
    identity = _batch_link_file_identity(stat, convert_identity, convert_times)
    if identity is None:
        db.execute("DELETE FROM links WHERE file=?", (path,))
        db.execute("DELETE FROM files WHERE path=?", (path,))
        yield from read_uncached_links(path)
        return
    row = db.execute("SELECT device,inode,size,mtime_ns,ctime_ns,version,gap FROM files WHERE path=?", (path,)).fetchone()
    if row and tuple(row[:6]) == identity:
        if row[6]:
            print(row[6], file=sys.stderr)
        for seg_id, prior, bids in db.execute(
                "SELECT seg_id,project_prior,batch_ids FROM links WHERE file=? ORDER BY ordinal", (path,)):
            yield {"seg_id": seg_id, "project_prior": prior, "batch_ids": json.loads(bids)}
        return
    gap = ["", False]
    def remember_gap(line, failed):
        gap[:] = [line, failed]
    db.execute("SAVEPOINT transcript_file")
    db.execute("DELETE FROM links WHERE file=?", (path,))
    db.execute("DELETE FROM files WHERE path=?", (path,))
    for ordinal, link in enumerate(read_uncached_links(path, remember_gap)):
        db.execute("INSERT INTO links VALUES (?,?,?,?,?)", (path, ordinal, link["seg_id"], link["project_prior"],
                                                          json.dumps(link["batch_ids"])))
        yield link
    if gap[1]:
        db.execute("ROLLBACK TO transcript_file")
    else:
        db.execute("INSERT INTO files VALUES (?,?,?,?,?,?,?,?)", (path, *identity, gap[0]))
    db.execute("RELEASE transcript_file")


def _prune_missing_batch_links(db, root, files, is_directory):
    listed = set(files)
    root_abs = os.path.abspath(root)
    for (path,) in db.execute("SELECT path FROM files").fetchall():
        candidate = os.path.abspath(path)
        inside = os.path.commonpath((root_abs, candidate)) == root_abs if is_directory else candidate == root_abs
        if inside and path not in listed:
            db.execute("DELETE FROM links WHERE file=?", (path,))
            db.execute("DELETE FROM files WHERE path=?", (path,))


def _list_batch_link_transcripts(root):
    if os.path.isdir(root):
        return sorted(glob.glob(os.path.join(root, "**", "*.jsonl"), recursive=True))
    return [root]


def iter_transcript_batch_links(root, cache_path, lock_factory, read_uncached_links, convert_identity, convert_times,
                                use_cache=True):
    """Yield links in the same file and segment order as the transcript scanner."""
    if not use_cache:
        files = _list_batch_link_transcripts(root)
        for path in files:
            yield from read_uncached_links(path)
        return
    try:
        lock = lock_factory(BATCH_LINK_LOCK_NAME)
        owned = lock.__enter__()
    except Exception as exc:
        raise BatchLinkCacheFailure("unavailable") from exc
    try:
        if not owned:
            raise BatchLinkCacheFailure("cache lock busy")
        try:
            is_directory = os.path.isdir(root)
            files = _list_batch_link_transcripts(root)
            db = _open_batch_link_db(cache_path)
            try:
                # A surrounding transaction prevents each per-file savepoint from committing.
                db.execute("BEGIN")
                _prune_missing_batch_links(db, root, files, is_directory)
                started = time.monotonic()
                for path in files:
                    try:
                        stat = os.stat(path)
                    except OSError:
                        yield from read_uncached_links(path)
                        continue
                    yield from _stream_cached_batch_file(db, path, stat, read_uncached_links, convert_identity,
                                                         convert_times)
                    if time.monotonic() - started >= BATCH_LINK_COMMIT_SECONDS:
                        db.commit()
                        db.execute("BEGIN")
                        started = time.monotonic()
                db.commit()
            finally:
                db.close()
        except (sqlite3.Error, OSError, ValueError, json.JSONDecodeError) as exc:
            raise BatchLinkCacheFailure("unavailable") from exc
    finally:
        lock.__exit__(None, None, None)
