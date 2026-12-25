"""Safe bounded diagnostics for unavailable receipt data."""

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

    def __init__(self, error):
        self.reason = receipt_error_display(error)
        super().__init__(unavailable=self.reason)

