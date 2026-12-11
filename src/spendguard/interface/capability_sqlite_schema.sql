CREATE TABLE capability (id TEXT PRIMARY KEY, semantic_id TEXT, description TEXT, contract_status TEXT, contract_notes TEXT, registry_json TEXT NOT NULL);
CREATE TABLE capability_surface (capability_id TEXT, surface TEXT, present INTEGER, names_json TEXT, absence_classification TEXT, reason TEXT, documentation TEXT, evidence_json TEXT);
CREATE TABLE core_binding (capability_id TEXT, binding_index INTEGER, reference TEXT, module TEXT, qualified_name TEXT, kind TEXT, resolved INTEGER, unresolved_reason TEXT, signature_fingerprint TEXT, docstring TEXT, plain_reference INTEGER, PRIMARY KEY(capability_id, binding_index));
CREATE TABLE parameter_from_signature (capability_id TEXT, binding_index INTEGER, name TEXT, position INTEGER, kind TEXT, annotation_text TEXT, schema_type TEXT, default_json TEXT, has_default INTEGER, required INTEGER);
CREATE TABLE declaration_extra (id INTEGER PRIMARY KEY, extra_json TEXT UNIQUE);
CREATE TABLE parameter_declared (capability_id TEXT, binding_reference TEXT, name TEXT, source_file TEXT, declared_type TEXT, declared_default TEXT, required INTEGER, help_text TEXT, extra_id INTEGER REFERENCES declaration_extra(id));
CREATE TABLE parameter_doc (capability_id TEXT, binding_index INTEGER, name TEXT, source TEXT, text TEXT);
CREATE TABLE compile_meta (key TEXT PRIMARY KEY, value TEXT);
