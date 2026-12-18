"""Reads needed at a flow boundary, with explicit unavailable results."""

from .receipt_section_output import ReceiptSectionUnavailable


def refresh_flow_lane_value():
    try:
        from ...analyze.treasury import refresh_receipt_lane_value
        return refresh_receipt_lane_value(), None
    except Exception as error:
        return None, ReceiptSectionUnavailable(error)


def read_flow_aggregate(start_rid, chain):
    try:
        from spendguard.store.call_corpus import receipt_flow_call_aggregate
        return receipt_flow_call_aggregate(start_rid, chain), None
    except Exception as error:
        return None, ReceiptSectionUnavailable(error)


def read_flow_spend(start_usd):
    try:
        from spendguard.manage.admission import receipt_flow_spent_total
        return max(0.0, receipt_flow_spent_total() - (start_usd or 0.0)), None
    except Exception as error:
        return None, ReceiptSectionUnavailable(error)


def read_flow_project_scope():
    try:
        from spendguard.manage.admission import receipt_flow_project
        return receipt_flow_project() or None, None
    except Exception as error:
        return None, ReceiptSectionUnavailable(error)
