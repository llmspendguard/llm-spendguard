"""Test-only scope for inspecting the physical representation of retained text."""
import contextlib
import inspect
from pathlib import Path

from spendguard.store.call_corpus.content_compression import compressed_text_read_scope


@contextlib.contextmanager
def compressed_storage_inspection_scope():
    """Allow a test to inspect raw storage, never a source module."""
    caller = inspect.currentframe().f_back.f_back
    if not Path(caller.f_code.co_filename).resolve().is_relative_to(Path(__file__).resolve().parent):
        raise PermissionError("Raw compressed storage inspection is restricted to tests")
    with compressed_text_read_scope():
        yield
