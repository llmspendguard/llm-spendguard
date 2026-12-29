"""Durable, verified publication of immutable compressed archive segments."""

import gzip
import hashlib
import os
import pathlib
import shutil
import tempfile

from .config_store import sync_published_directory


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
    fd, temporary = tempfile.mkstemp(dir=destination.parent, prefix=destination.name + ".")
    try:
        # Finish and fsync the temporary gzip before making it discoverable.
        # The readback hashes the full decompressed stream, with bounded RAM.
        with os.fdopen(fd, "wb") as raw:
            with gzip.GzipFile(fileobj=raw, mode="wb") as compressed:
                write_verified_gzip_segment_input(compressed, payload, source)
            raw.flush()
            os.fsync(raw.fileno())
        if not verified_gzip_segment_matches_source(temporary, payload=payload, source=source):
            raise OSError("compressed archive segment verification failed")
        link_verified_gzip_segment(temporary, destination, payload, source)
        # Persist the directory entry before the source journal can be removed.
        sync_published_directory(destination.parent)
    finally:
        os.unlink(temporary)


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
