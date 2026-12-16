"""Maintain and query the catalog of retained submission audits."""

from spendguard.platform.submission_audit_record_encoding import GATE_AUDIT_MIGRATION_BATCH


def maintain_submission_audit_catalog_batch(home, batch_size=GATE_AUDIT_MIGRATION_BATCH):
    """Repair the packed audit index in bounded background units."""
    from spendguard.platform.submission_audit_index_maintenance import maintain_packed_submission_audit_index
    return maintain_packed_submission_audit_index(home)




def publish_indexed_submission_audit(audit_path, record):
    """Publish a submission audit to the indexed compressed segment."""
    from spendguard.platform.submission_audit_packing import append_packed_submission_audit
    return append_packed_submission_audit(audit_path, record)




def lookup_moved_submission_audits(home, *, batch_id=None, jsonl_name=None):
    """Find retained submission audit records by batch or JSONL name."""
    from spendguard.platform.submission_audit_segment_verification import lookup_packed_submission_audits
    return lookup_packed_submission_audits(home, batch_id=batch_id, jsonl_name=jsonl_name)




def migrate_legacy_submission_audits(home, batch_size=GATE_AUDIT_MIGRATION_BATCH):
    """Pack a bounded batch of retained submission audit files."""
    from spendguard.platform.submission_audit_packing import pack_legacy_submission_audit_batch
    return pack_legacy_submission_audit_batch(home, batch_size)
