"""Read the compiled capability catalog without loading implementation modules."""

import json
import sqlite3

from .capability_catalog_connection import (
    CAPABILITY_CATALOG_RESOURCE as CAPABILITY_CATALOG_RESOURCE,
    open_capability_catalog as open_capability_catalog,
)
from .capability_catalog_records import (
    CatalogCapabilityRecord,
    CatalogSignatureParameter,
    CatalogSurfaceRecord,
)


def catalog_capabilities(connection: sqlite3.Connection) -> tuple[CatalogCapabilityRecord, ...]:
    """Return all capabilities in stable ID order."""
    # The final column carries the full registry row, including optional fields.
    # Decode it without filling omissions from the normalized column defaults.
    rows = connection.execute(
        "SELECT id, semantic_id, description, contract_status, contract_notes "
        ", registry_json FROM capability ORDER BY id"
    )
    return tuple(CatalogCapabilityRecord(*row[:-1], json.loads(row[-1])) for row in rows)


def catalog_capability(connection: sqlite3.Connection, capability_id: str) -> CatalogCapabilityRecord | None:
    """Return a capability by ID, or None when it is absent."""
    row = connection.execute(
        "SELECT id, semantic_id, description, contract_status, contract_notes "
        ", registry_json FROM capability WHERE id = ?", (capability_id,)
    ).fetchone()
    return CatalogCapabilityRecord(*row[:-1], json.loads(row[-1])) if row is not None else None


def catalog_surfaces(connection: sqlite3.Connection, capability_id: str) -> tuple[CatalogSurfaceRecord, ...]:
    """Return declared exposures, including deliberate and unreviewed absences."""
    rows = connection.execute(
        "SELECT capability_id, surface, present, names_json, absence_classification, "
        "reason, documentation, evidence_json FROM capability_surface "
        "WHERE capability_id = ? ORDER BY surface", (capability_id,)
    )
    return tuple(CatalogSurfaceRecord(row[0], row[1], bool(row[2]), tuple(json.loads(row[3])),
                                      row[4], row[5], row[6], tuple(json.loads(row[7]))) for row in rows)


def catalog_signature_parameters(
    connection: sqlite3.Connection, capability_id: str
) -> tuple[CatalogSignatureParameter, ...]:
    """Return signature-derived parameters, grouped by binding and position."""
    rows = connection.execute(
        "SELECT capability_id, binding_index, name, position, kind, annotation_text, "
        "schema_type, default_json, has_default, required FROM parameter_from_signature "
        "WHERE capability_id = ? ORDER BY binding_index, position", (capability_id,)
    )
    return tuple(CatalogSignatureParameter(*row[:8], bool(row[8]), bool(row[9])) for row in rows)

