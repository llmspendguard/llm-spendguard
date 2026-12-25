"""Safe bounded diagnostics for unavailable receipt data."""
from contextlib import contextmanager
from contextvars import ContextVar

RECEIPT_ERROR_DISPLAY_LENGTH = 240


def receipt_error_display(error):
    """Redact and bound a single-line receipt diagnostic."""
    if getattr(error, "receipt_allocation_refused", False):
        raise error
    from pathlib import Path
    from .deid import redact
    # An error that carries operator commands states its own one-line summary, so no command is shown cut short.
    message = redact(getattr(error, "receipt_summary", None) or str(error), engine="regex", drop=[str(Path.home())])
    return f"{type(error).__name__}: {' '.join(message.split()) or '(no message)'}"[:RECEIPT_ERROR_DISPLAY_LENGTH]


class ReceiptSectionUnavailable(dict):
    """A receipt read failed; reason is already safe for display."""

    _reason_collector = ContextVar("receipt_unavailable_reason_collector", default=None)

    @classmethod
    @contextmanager
    def collect_reasons(cls):
        """Yield the reasons recorded inside the block, including those a section turned into text."""
        reasons = []
        token = cls._reason_collector.set(reasons)
        try:
            yield reasons
        finally:
            cls._reason_collector.reset(token)

    def __init__(self, error):
        self.reason = receipt_error_display(error)
        super().__init__(unavailable=self.reason)
        collected = self._reason_collector.get()
        if collected is not None:
            collected.append(self.reason)

