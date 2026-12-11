"""Render the compiled capability scorecard on demand."""


def render_capability_scorecard() -> str:
    """Render the current catalog's capability and surface coverage counts."""
    from .capability_catalog_connection import open_capability_catalog

    with open_capability_catalog() as connection:
        rows = connection.execute(
            "SELECT section, label, value, denominator FROM capability_scorecard ORDER BY ordering"
        ).fetchall()
    return "\n".join(f"{section}: {label} {value}/{denominator}" for section, label, value, denominator in rows) + "\nStatic proof cannot observe runtime rebinding from another module (monkeypatching).\n"
