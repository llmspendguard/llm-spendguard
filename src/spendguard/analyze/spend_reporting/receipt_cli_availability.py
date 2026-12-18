"""Receipt command availability and hook input helpers."""
import json
import sys


def _load_receipt_lane_refresh():
    from .receipt_section_output import ReceiptSectionUnavailable
    try:
        from ...analyze.treasury import refresh_receipt_lane_value
        refresh_receipt_lane_value()
    except Exception as error:
        return ReceiptSectionUnavailable(error)
    return None

def _receipt_refresh_notice(unavailable):
    return f"Lane value refresh unavailable: {unavailable.reason} (amount unknown)"

def _receipt_hook_input():
    if sys.stdin.isatty():
        return {}, None
    try:
        return json.loads(sys.stdin.read() or "{}"), None
    except Exception as error:
        from .receipt_section_output import ReceiptSectionUnavailable
        return {}, ReceiptSectionUnavailable(error)
