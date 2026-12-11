"""Typed records returned by capability catalog accessors."""

from dataclasses import dataclass


@dataclass(frozen=True)
class CatalogCapabilityRecord:
    # The original registry object retains fields beyond the indexed columns.
    # Its nested metadata is available without reconstructing a declaration.
    id: str
    semantic_id: str
    description: str
    contract_status: str
    contract_notes: str
    registry_data: dict


@dataclass(frozen=True)
class CatalogSurfaceRecord:
    capability_id: str
    surface: str
    present: bool
    names: tuple[str, ...]
    absence_classification: str | None
    reason: str
    documentation: str | None
    evidence: tuple[str, ...]


@dataclass(frozen=True)
class CatalogSignatureParameter:
    capability_id: str
    binding_index: int
    name: str
    position: int
    kind: str
    annotation_text: str | None
    schema_type: str | None
    default_json: str | None
    has_default: bool
    required: bool
