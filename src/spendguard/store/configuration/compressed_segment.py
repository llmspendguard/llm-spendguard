"""Durable, verified publication of immutable compressed archive segments."""

import gzip
import hashlib
import logging
import os
import pathlib
import re
import shutil
import tempfile
import time
from contextlib import ExitStack, contextmanager

from .config_store import (
    SingleInstanceLockUnavailableError,
    single_instance_lock,
    sync_published_directory,
)

SEGMENT_TEMP_MARKER = ".publishing-"
SEGMENT_TEMP_SUFFIX = ".tmp"
SEGMENT_TEMP_RANDOM_CHARACTERS = 8
SEGMENT_COORDINATOR_RETRY_SECONDS = 0.01
SEGMENT_COORDINATOR_WAIT_SECONDS = 10.0
SEGMENT_LOGGER = logging.getLogger(__name__)

# Every publisher of one directory takes its directory lock before scanning or
# creating a temp. That keeps a sweeper from seeing the new inode in the gap
# before its owner lock is acquired. Compression and verification run after the
# directory lock is released, while the owner lock stays held through hard-link
# publication and directory sync. A killed process drops that inode lock, so a
# later publisher can distinguish its orphan from a live concurrent writer.
# The filename grammar below confines cleanup to this publisher's temp files.


def remove_unowned_gzip_segment_temporary(candidate, entry):
    """Keep a candidate when another process still holds its inode lock."""
    # All publishers hold the directory lock while scanning or creating, so a
    # changed inode cannot be a new publisher's temporary.
    before = entry.stat(follow_symlinks=False)
    with single_instance_lock(candidate.name, path=candidate) as owned:
        if not owned:
            return
        after = candidate.stat(follow_symlinks=False)
        if (before.st_dev, before.st_ino) == (after.st_dev, after.st_ino):
            candidate.unlink()


def is_gzip_segment_temporary_entry(entry, temporary_name):
    """Accept a regular file bearing the publisher's exact filename grammar."""
    return bool(temporary_name.fullmatch(entry.name)) and entry.is_file(follow_symlinks=False)


def reap_abandoned_gzip_segment_temporaries(destination):
    """Remove only exact publisher temps whose owner lock is available."""
    # Parse the fixed mkstemp filename format; no archive or lookalike matches.
    temporary_name = re.compile(
        re.escape(destination.name + SEGMENT_TEMP_MARKER)
        + rf"[a-z0-9_]{{{SEGMENT_TEMP_RANDOM_CHARACTERS}}}"
        + re.escape(SEGMENT_TEMP_SUFFIX)
    )
    for entry in os.scandir(destination.parent):
        if not is_gzip_segment_temporary_entry(entry, temporary_name):
            continue
        candidate = pathlib.Path(entry.path)
        try:
            remove_unowned_gzip_segment_temporary(candidate, entry)
        except (OSError, SingleInstanceLockUnavailableError) as error:
            SEGMENT_LOGGER.warning("could not remove abandoned gzip temporary %s: %s", candidate, error)


def report_gzip_segment_temporary_scan_failure(destination):
    """Treat cleanup failure as a reported best-effort event."""
    try:
        reap_abandoned_gzip_segment_temporaries(destination)
    except OSError as error:
        SEGMENT_LOGGER.warning("could not scan gzip temporaries for %s: %s", destination, error)


def open_locked_gzip_segment_temporary(destination, temporary_lease):
    """Name the new temp and acquire its lock before directory exclusion ends."""
    descriptor, temporary = tempfile.mkstemp(
        dir=destination.parent,
        prefix=destination.name + SEGMENT_TEMP_MARKER,
        suffix=SEGMENT_TEMP_SUFFIX,
    )
    try:
        if not temporary_lease.enter_context(single_instance_lock(temporary, path=temporary)):
            raise OSError("new gzip temporary was locked by another owner")
    except BaseException:
        os.unlink(temporary)
        raise
    finally:
        os.close(descriptor)
    return temporary


@contextmanager
def create_locked_gzip_segment_temporary(destination):
    """Serialize scanning with creation until the new temp owns its inode lock."""
    give_up_at = time.monotonic() + SEGMENT_COORDINATOR_WAIT_SECONDS
    with ExitStack() as temporary_lease:
        while True:
            with single_instance_lock(destination.name, path=destination.parent, directory=True) as coordinator:
                if coordinator:
                    report_gzip_segment_temporary_scan_failure(destination)
                    temporary = open_locked_gzip_segment_temporary(destination, temporary_lease)
                    break
            # The holder only scans and creates. One that never lets go is frozen: fail this
            # publication, which keeps its source for the next pass, instead of waiting for ever.
            if time.monotonic() >= give_up_at:
                raise OSError(f"gzip segment directory stayed locked: {destination.parent}")
            time.sleep(SEGMENT_COORDINATOR_RETRY_SECONDS)
        try:
            yield temporary
        finally:
            os.unlink(temporary)


def write_verified_gzip_segment_input(compressed, payload, source):
    """Stream a file source or write the caller's in-memory payload."""
    # Existing callers supply small in-memory payloads. Outcome rotation can
    # supply an arbitrarily large file, so that branch must stream end to end.
    if source is None:
        compressed.write(payload)
        return
    with open(source, "rb") as input_file:
        shutil.copyfileobj(input_file, compressed)


def link_verified_gzip_segment(temporary, destination, payload, source):
    """Preserve an existing immutable segment only when it has the same bytes."""
    # The immutable name can already exist after a crash. A link collision is
    # success only when its decompressed contents match the intended source.
    try:
        os.link(temporary, destination)
    except FileExistsError:
        if not verified_gzip_segment_matches_source(destination, payload=payload, source=source):
            raise OSError("compressed archive segment collision")


def publish_verified_gzip_segment(destination, payload=None, *, source=None):
    """Publish bytes without replacing an existing segment, verifying either copy."""
    # Exactly one source form is required so a caller cannot accidentally
    # validate one payload and publish another.
    if (payload is None) == (source is None):
        raise ValueError("provide exactly one segment source")
    destination = pathlib.Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with create_locked_gzip_segment_temporary(destination) as temporary:
        # Finish and fsync the temporary gzip before making it discoverable.
        # The readback hashes the full decompressed stream, with bounded RAM.
        with open(temporary, "wb") as raw:
            with gzip.GzipFile(fileobj=raw, mode="wb") as compressed:
                write_verified_gzip_segment_input(compressed, payload, source)
            raw.flush()
            os.fsync(raw.fileno())
        if not verified_gzip_segment_matches_source(temporary, payload=payload, source=source):
            raise OSError("compressed archive segment verification failed")
        link_verified_gzip_segment(temporary, destination, payload, source)
        # Persist the directory entry before the source journal can be removed.
        sync_published_directory(destination.parent)


def verified_gzip_segment_matches_source(segment, *, payload=None, source=None):
    """Read back the complete compressed segment using bounded memory."""
    # Hash the decompressed bytes; a valid gzip header alone does not establish
    # that the complete intended source survived compression and publication.
    with gzip.open(segment, "rb") as compressed:
        archived_hash = hashlib.file_digest(compressed, "sha256").digest()
    if source is None:
        return archived_hash == hashlib.sha256(payload).digest()
    with open(source, "rb") as input_file:
        return archived_hash == hashlib.file_digest(input_file, "sha256").digest()
