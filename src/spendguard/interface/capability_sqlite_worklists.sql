CREATE VIEW capability_missing_public_core AS
SELECT c.id AS capability_id,
       (SELECT group_concat(kind, ', ') FROM (SELECT DISTINCT kind FROM core_binding b
        WHERE b.capability_id = c.id ORDER BY kind)) AS binding_kinds,
       (SELECT count(*) FROM core_binding b WHERE b.capability_id = c.id
        AND b.kind = 'public_core' AND b.resolved = 1) AS resolved_public_cores
FROM capability c WHERE (SELECT count(*) FROM core_binding b WHERE b.capability_id = c.id
                          AND b.kind = 'public_core' AND b.resolved = 1) != 1;
CREATE VIEW capability_nonplain_bindings AS
SELECT * FROM core_binding WHERE plain_reference = 0;
CREATE VIEW capability_single_argument_bindings AS
SELECT b.* FROM core_binding b WHERE b.resolved = 1
AND (SELECT count(*) FROM parameter_from_signature p WHERE p.capability_id = b.capability_id
     AND p.binding_index = b.binding_index) = 1
AND EXISTS (SELECT 1 FROM parameter_from_signature p WHERE p.capability_id = b.capability_id
            AND p.binding_index = b.binding_index AND p.name IN ('argv', 'args'));
CREATE VIEW capability_raw_argument_bindings AS
SELECT b.* FROM capability_single_argument_bindings b JOIN parameter_from_signature p
ON p.capability_id = b.capability_id AND p.binding_index = b.binding_index
WHERE p.kind IN ('POSITIONAL_OR_KEYWORD', 'POSITIONAL_ONLY')
AND (p.annotation_text IS NULL OR p.annotation_text IN
('list[str]', 'typing.List[str]', 'typing.Sequence[str]', 'Sequence[str]', 'List[str]',
 'builtins.list[str]', 'list[builtins.str]', 'builtins.list[builtins.str]',
 'typing.List[builtins.str]', 'typing.Sequence[builtins.str]'));
CREATE VIEW capability_unreviewed_argument_bindings AS
SELECT b.* FROM capability_single_argument_bindings b WHERE NOT EXISTS
(SELECT 1 FROM capability_raw_argument_bindings r WHERE r.capability_id = b.capability_id
 AND r.binding_index = b.binding_index);
CREATE VIEW capability_untyped_parameters AS
SELECT * FROM parameter_from_signature WHERE annotation_text IS NULL
OR annotation_text IN ('Any', 'typing.Any', 'object', 'builtins.object');
CREATE VIEW capability_unreviewed_annotations AS
SELECT * FROM parameter_from_signature WHERE annotation_text LIKE 'UNREVIEWED: %';
CREATE VIEW capability_parameters_without_docstring AS
SELECT p.* FROM parameter_from_signature p WHERE NOT EXISTS
(SELECT 1 FROM parameter_doc d WHERE d.capability_id = p.capability_id
AND d.binding_index = p.binding_index AND d.name = p.name AND d.source = 'docstring');
CREATE VIEW capability_surface_binding_divergence AS
SELECT c.id AS capability_id, 'UNREVIEWED: registry does not map binding kinds to surfaces' AS reason
FROM capability c;
CREATE VIEW capability_declaration_matches AS
SELECT d.rowid AS declaration_id, b.binding_index, p.name AS signature_name
FROM parameter_declared d JOIN core_binding b ON b.capability_id = d.capability_id AND b.resolved = 1
JOIN parameter_from_signature p ON p.capability_id = b.capability_id AND p.binding_index = b.binding_index
WHERE replace(ltrim(d.name, '-'), '-', '_') = p.name
AND NOT EXISTS (SELECT 1 FROM capability_unreviewed_argument_bindings u
                WHERE u.capability_id = b.capability_id AND u.binding_index = b.binding_index)
AND (d.binding_reference = b.reference OR
     (d.binding_reference IS NULL AND d.source_file = '{manual_source}' AND b.kind = 'public_core'
      AND (SELECT count(*) FROM core_binding x WHERE x.capability_id = d.capability_id
           AND x.kind = 'public_core' AND x.resolved = 1) = 1
      AND EXISTS (SELECT 1 FROM parameter_from_signature typed
                  WHERE typed.capability_id = b.capability_id AND typed.binding_index = b.binding_index
                  AND typed.annotation_text IS NOT NULL
                  AND typed.annotation_text NOT LIKE 'UNREVIEWED: %'
                  AND typed.annotation_text NOT IN ('Any', 'typing.Any', 'object', 'builtins.object'))
      AND NOT EXISTS (SELECT 1 FROM capability_raw_argument_bindings raw
                      WHERE raw.capability_id = b.capability_id AND raw.binding_index = b.binding_index)));
CREATE VIEW capability_declaration_review AS
SELECT d.rowid AS declaration_id, d.capability_id, d.name, d.source_file,
       CASE WHEN (SELECT count(*) FROM capability_declaration_matches m WHERE m.declaration_id = d.rowid) = 1
            THEN 'matched'
            WHEN (SELECT count(*) FROM capability_declaration_matches m WHERE m.declaration_id = d.rowid) = 0
                 AND d.binding_reference IS NOT NULL AND
                 (SELECT count(*) FROM core_binding b WHERE b.capability_id = d.capability_id
                  AND b.reference = d.binding_reference AND b.resolved = 1) = 1
                 AND NOT EXISTS (SELECT 1 FROM capability_raw_argument_bindings r
                                 WHERE r.capability_id = d.capability_id AND r.reference = d.binding_reference)
                 AND NOT EXISTS (SELECT 1 FROM capability_unreviewed_argument_bindings u
                                 WHERE u.capability_id = d.capability_id AND u.reference = d.binding_reference)
            THEN 'not in signature'
            ELSE 'UNREVIEWED' END AS status,
       CASE WHEN EXISTS (SELECT 1 FROM capability_raw_argument_bindings r
                         WHERE r.capability_id = d.capability_id AND
                         (r.reference = d.binding_reference OR
                          (d.binding_reference IS NULL AND r.kind = 'public_core')))
            THEN 'handler takes a raw argument list'
            WHEN EXISTS (SELECT 1 FROM capability_unreviewed_argument_bindings u
                         WHERE u.capability_id = d.capability_id AND
                         (u.reference = d.binding_reference OR
                          (d.binding_reference IS NULL AND u.kind = 'public_core')))
            THEN 'single args or argv annotation requires review'
            WHEN d.binding_reference IS NULL THEN 'no unique matching typed binding parameter'
            ELSE 'binding unresolved or ambiguous' END AS reason
FROM parameter_declared d;
CREATE VIEW capability_scorecard AS
WITH classes(label, ordinal) AS (VALUES ('SINGLE', 1), ('ADAPTED', 2), ('DIVERGENT', 3), ('UNREVIEWED_PARTIAL', 4), ('UNREVIEWED_SPLIT', 5), ('UNREVIEWED_NONE', 6)),
     kinds(label, ordinal) AS (VALUES ('core', 1), ('adapter-of-core', 2), ('distinct', 3), ('absent-deliberate', 4), ('absent-undeclared', 5), ('unreviewed', 6))
SELECT 'Capabilities' AS section, label, (SELECT count(*) FROM capability_core_classification WHERE class = label) AS value,
       (SELECT count(*) FROM capability) AS denominator, ordinal AS ordering FROM classes
UNION ALL
SELECT 'Surface cells', label, (SELECT count(*) FROM capability_surface_binding WHERE binding_kind = label),
       (SELECT count(*) * 3 FROM capability), 10 + ordinal FROM kinds
UNION ALL
SELECT 'Bindings', 'resolved', (SELECT count(*) FROM core_binding WHERE resolved = 1),
       (SELECT count(*) FROM core_binding), 20
UNION ALL
SELECT 'Bindings', 'raw argv', (SELECT count(*) FROM capability_raw_argument_bindings),
       (SELECT count(*) FROM core_binding), 21
UNION ALL
SELECT 'Export bindings', e.surface,
       (SELECT count(*) FROM capability_surface_binding s, json_each(s.binding_reference)
        WHERE s.surface = e.surface), count(*), 22
FROM capability_export_binding e
WHERE e.capability_id IS NOT NULL AND e.capability_id IN (SELECT id FROM capability) GROUP BY e.surface
UNION ALL
SELECT 'Legacy MCP tools', 'mapped', count(DISTINCT export_name),
       (SELECT count(DISTINCT export_name) FROM capability_export_binding WHERE origin = 'legacy'), 23
FROM capability_export_binding WHERE origin = 'legacy' AND capability_id IS NOT NULL
UNION ALL
SELECT 'Legacy MCP tools', 'unmapped', count(DISTINCT export_name),
       (SELECT count(DISTINCT export_name) FROM capability_export_binding WHERE origin = 'legacy'), 24
FROM capability_export_binding WHERE origin = 'legacy' AND capability_id IS NULL
UNION ALL
SELECT 'Unresolved cells', unresolved_reason, count(*),
       (SELECT count(*) FROM capability_surface_binding WHERE binding_kind = 'unreviewed'), 30
FROM (SELECT DISTINCT s.capability_id, s.surface, c.unresolved_reason
      FROM capability_surface_binding s JOIN capability_core_candidate c ON c.capability_id = s.capability_id
      WHERE s.binding_kind = 'unreviewed' AND c.unresolved_reason IS NOT NULL)
GROUP BY unresolved_reason;
