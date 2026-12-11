"""Atomically regenerate a capability catalog."""

import argparse
import os
from pathlib import Path
import tempfile


def regenerate_capability_sqlite(compile_catalog, destination=None):
    """Atomically regenerate the catalog at the explicitly supplied destination."""
    if destination is None:
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument("destination", type=Path)
        destination = parser.parse_args().destination
    destination = Path(destination)
    descriptor, temporary = tempfile.mkstemp(prefix=destination.name, dir=destination.parent)
    os.close(descriptor)
    try:
        compile_catalog(temporary)
        os.replace(temporary, destination)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)

def capability_write_catalog_capabilities(connection, capabilities, registry_rows, digest):
    """Write the capability rows and their statically derived binding facts."""
    from .capability_declaration_rows import capability_write_registry_declarations
    from .capability_sqlite_values import capability_compiler_json

    # Preserve the full source declaration alongside the indexed projections.
    # Declarations can contain metadata for which there is no dedicated column.
    # Signature facts also contribute to the catalog's source currency digest.
    for capability in capabilities:
        connection.execute("INSERT INTO capability VALUES (?, ?, ?, ?, ?, ?)", (capability.id, capability.semantic_id, capability.description, capability.contract_status, capability.contract_notes, capability_compiler_json(registry_rows[capability.id])))
        capability_write_catalog_surfaces(connection, capability)
        capability_write_registry_declarations(connection, capability)
        capability_write_catalog_bindings(connection, capability, digest)


def capability_write_catalog_surfaces(connection, capability):
    from .capability_sqlite_values import capability_compiler_json
    for surface in capability.surfaces:
        connection.execute("INSERT INTO capability_surface VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (capability.id, surface.surface, int(surface.present), capability_compiler_json(surface.names), surface.absence_classification, surface.reason, surface.documentation, capability_compiler_json(surface.evidence)))


def capability_write_catalog_bindings(connection, capability, digest):
    from .capability_signature_rows import capability_write_signature
    from .capability_sqlite_values import capability_compiler_json
    for index, binding in enumerate(capability.core_bindings):
        digest.update(capability_compiler_json(capability_write_signature(connection, capability, index, binding)).encode())
