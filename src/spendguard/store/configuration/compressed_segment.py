"""Durable, verified publication of immutable compressed archive segments."""

import gzip
import os
import pathlib
import tempfile

from .config_store import sync_published_directory


def publish_verified_gzip_segment(destination, payload):
    """Publish bytes without replacing an existing segment, verifying either copy."""
    destination = pathlib.Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=destination.parent, prefix=destination.name + ".")
    try:
        with os.fdopen(fd, "wb") as raw:
            with gzip.GzipFile(fileobj=raw, mode="wb") as compressed:
                compressed.write(payload)
            raw.flush()
            os.fsync(raw.fileno())
        with gzip.open(temporary, "rb") as compressed:
            if compressed.read() != payload:
                raise OSError("compressed archive segment verification failed")
        try:
            os.link(temporary, destination)
        except FileExistsError:
            with gzip.open(destination, "rb") as existing:
                if existing.read() != payload:
                    raise OSError("compressed archive segment collision")
        sync_published_directory(destination.parent)
    finally:
        os.unlink(temporary)
