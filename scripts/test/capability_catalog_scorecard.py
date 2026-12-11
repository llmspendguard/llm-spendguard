"""Print mechanical catalog coverage; uncertain associations stay unreviewed."""
import ast
import json

from spendguard.interface.capability_sqlite_reader import open_capability_catalog


CATALOG_SIGNATURE_FACTS = """
WITH signature_facts AS (
 SELECT p.*, b.reference,
        (SELECT count(*) FROM capability_declaration_matches m JOIN parameter_declared d
         ON d.rowid = m.declaration_id WHERE d.capability_id = p.capability_id
         AND m.binding_index = p.binding_index AND m.signature_name = p.name) AS matches
 FROM parameter_from_signature p JOIN core_binding b
 ON b.capability_id = p.capability_id AND b.binding_index = p.binding_index
)
"""


def print_capability_catalog_scorecard(connection):
    """Use only SQL facts; no text is evaluated for descriptive quality."""
    resolved, total = connection.execute("SELECT coalesce(sum(resolved), 0), count(*) FROM core_binding").fetchone()
    print(f"core bindings resolved {resolved}/{total}; UNREVIEWED {total - resolved}/{total}")
    typed, untyped, unreviewed, total = connection.execute("""
        SELECT count(*) FILTER (WHERE annotation_text IS NOT NULL
                   AND annotation_text NOT IN ('Any', 'typing.Any', 'object', 'builtins.object')),
               count(*) FILTER (WHERE annotation_text IS NULL
                   OR annotation_text IN ('Any', 'typing.Any', 'object', 'builtins.object')),
               count(*) FILTER (WHERE b.resolved = 0), count(*)
        FROM parameter_from_signature p JOIN core_binding b
          ON p.capability_id = b.capability_id AND p.binding_index = b.binding_index
    """).fetchone()
    print(f"signature types annotated {typed}/{total}; untyped {untyped}/{total}; UNREVIEWED bindings {unreviewed}/{total}")
    missing, uncertain, total = connection.execute("""
        SELECT count(*) FILTER (WHERE status = 'not in signature'),
               count(*) FILTER (WHERE status = 'UNREVIEWED'), count(*) FROM capability_declaration_review
    """).fetchone()
    print(f"declared but not in signature {missing}/{total}; UNREVIEWED {uncertain}/{total}")
    missing, total = connection.execute(CATALOG_SIGNATURE_FACTS + """
        SELECT count(*) FILTER (WHERE matches = 0), count(*) FROM signature_facts
    """).fetchone()
    print(f"signature but not declared UNREVIEWED {missing}/{total}")
    print_capability_catalog_worklist(connection)
    print_capability_catalog_defaults(connection)
    print_capability_catalog_documentation(connection)
    for surface, present, total in connection.execute("""
        SELECT surface, sum(present), count(*) FROM capability_surface GROUP BY surface ORDER BY surface
    """):
        print(f"surface {surface}: present {present}/{total}; absent {total - present}/{total}; UNREVIEWED 0/{total}")


def print_capability_catalog_worklist(connection):
    """List independently queryable gaps, with unrecorded dispatch explicitly unreviewed."""
    for label, view, denominator in (
        ("without one resolved public core", "capability_missing_public_core", "capability"),
        ("nonplain binding references", "capability_nonplain_bindings", "core_binding"),
        ("raw argument list bindings", "capability_raw_argument_bindings", "core_binding"),
        ("untyped signature parameters", "capability_untyped_parameters", "parameter_from_signature"),
        ("parameters without docstring description", "capability_parameters_without_docstring", "parameter_from_signature"),
        ("surface binding divergence UNREVIEWED", "capability_surface_binding_divergence", "capability"),
    ):
        count = connection.execute(f"SELECT count(*) FROM {view}").fetchone()[0]
        total = connection.execute(f"SELECT count(*) FROM {denominator}").fetchone()[0]
        print(f"worklist {label} {count}/{total}")


def print_capability_catalog_defaults(connection):
    """Compare declared values with literal source defaults; leave expressions unreviewed."""
    rows = connection.execute("""
        SELECT d.required, p.required, d.declared_default, p.default_json
        FROM capability_declaration_review r JOIN parameter_declared d ON d.rowid = r.declaration_id
        JOIN capability_declaration_matches m ON m.declaration_id = d.rowid
        JOIN parameter_from_signature p ON p.capability_id = d.capability_id
             AND p.binding_index = m.binding_index AND p.name = m.signature_name
        WHERE r.status = 'matched' AND d.required IS NOT NULL AND d.declared_default IS NOT NULL
          AND p.has_default = 1
    """).fetchall()
    mismatch = reviewed = 0
    for declared_required, actual_required, declared_json, expression_json in rows:
        try:
            actual = ast.literal_eval(json.loads(expression_json))
            canonical_actual = json.dumps(actual, sort_keys=True, allow_nan=False)
            canonical_declared = json.dumps(json.loads(declared_json), sort_keys=True, allow_nan=False)
        except (ValueError, TypeError, SyntaxError):
            continue
        reviewed += 1
        mismatch += declared_required != actual_required or canonical_declared != canonical_actual
    total = connection.execute("SELECT count(*) FROM parameter_declared").fetchone()[0]
    print(f"default or required mismatches {mismatch}/{total}; UNREVIEWED {total - reviewed}/{total}")


def print_capability_catalog_documentation(connection):
    """The compiler recognizes some docstring formats, so nonmatches are unreviewed."""
    docstring, registry, none, uncertain, total = connection.execute("""
        WITH doc_facts AS (
          SELECT p.capability_id, p.binding_index, p.name,
            EXISTS(SELECT 1 FROM parameter_doc d WHERE d.capability_id = p.capability_id
              AND d.binding_index = p.binding_index AND d.name = p.name AND d.source = 'docstring') AS has_doc,
            EXISTS(SELECT 1 FROM parameter_doc d WHERE d.capability_id = p.capability_id
              AND d.binding_index = p.binding_index AND d.name = p.name AND d.source = 'registry') AS has_registry,
            EXISTS(SELECT 1 FROM parameter_doc d WHERE d.capability_id = p.capability_id
              AND d.binding_index = p.binding_index AND d.name = p.name AND d.source = 'none') AS has_none,
            EXISTS(SELECT 1 FROM parameter_doc d WHERE d.capability_id = p.capability_id
              AND d.binding_index = p.binding_index AND d.name = p.name AND d.source = 'UNREVIEWED') AS uncertain
          FROM parameter_from_signature p
        )
        SELECT count(*) FILTER (WHERE has_doc),
               count(*) FILTER (WHERE NOT has_doc AND NOT uncertain AND has_registry AND NOT has_none),
               count(*) FILTER (WHERE NOT has_doc AND NOT uncertain AND has_none AND NOT has_registry),
               count(*) FILTER (WHERE NOT has_doc AND (uncertain OR has_registry = has_none)), count(*)
        FROM doc_facts
    """).fetchone()
    print(f"parameter descriptions docstring {docstring}/{total}; registry-only {registry}/{total}; "
          f"none {none}/{total}; UNREVIEWED {uncertain}/{total}")


if __name__ == "__main__":
    with open_capability_catalog() as catalog_scorecard_connection:
        print_capability_catalog_scorecard(catalog_scorecard_connection)
