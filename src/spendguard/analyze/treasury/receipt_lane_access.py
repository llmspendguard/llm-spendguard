"""Call-time access to receipt inputs owned by this context."""


def refresh_receipt_lane_value():
    """Refresh lane valuation through its owning module."""
    from . import lane_value
    return lane_value.refresh_lane_value_if_stale()


