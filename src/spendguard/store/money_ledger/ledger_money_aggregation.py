"""Shared exact aggregation and real LLM spend measures."""
from decimal import Decimal, InvalidOperation

LLM_USD_COLS = ("batch_usd", "realtime_usd")


class _DecSum:
    """A SQLite aggregate that sums decimal-string money columns EXACTLY (Python Decimal), because SQL
    SUM() on a TEXT column coerces to float and reintroduces the error we moved off micros to avoid.
    Registered per-connection as `dec_sum`; returns a decimal string."""

    def __init__(self):
        self.acc = Decimal(0)

    def step(self, value):
        if value not in (None, ""):
            try:
                self.acc += Decimal(str(value))
            except (InvalidOperation, ValueError):
                pass

    def finalize(self):
        return str(self.acc)
