"""Exercise one independent portion of capability catalog currency."""

from _capability_sqlite_currency_checks import (
    CATALOG_SIGNATURE_CHECKS,
    run_capability_sqlite_currency_checks,
)


if __name__ == "__main__":
    run_capability_sqlite_currency_checks(CATALOG_SIGNATURE_CHECKS)
