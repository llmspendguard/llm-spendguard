"""Contain serialization failures for embedding collection IDs."""

EMBED_OUTPUT_INCOMPLETE_STATE = "INCOMPLETE"


def record_embed_output_resource_failure(partial, custom_id, error, code, serializer):
    """Record an output gap without losing the collector's eventual verdict."""
    failures = partial.setdefault('_output_resource_failures', {})
    failures[code] = failures.get(code, 0) + 1
    return serializer((custom_id, None, {'error': code, 'reason': type(error).__name__}))


def _merge_embed_output_resource_failures(partial):
    """Merge output failures after the underlying stream provides its verdict."""
    partial.pop('_output_stage_failed_id', None)
    failures = partial.pop('_output_resource_failures', {})
    for code, count in failures.items():
        partial['state'] = EMBED_OUTPUT_INCOMPLETE_STATE
        partial.setdefault('counts', {})[code.lower()] = count
        partial.setdefault('reasons', []).append({'code': code, 'count': count})


def serialize_embed_output_rows(rows, partial, serializer, verdict_type, index_failure):
    """Serialize each complete ID group before exposing any of its lines."""
    failed_id = object()
    try:
        for record in rows:
            if isinstance(record, verdict_type):
                partial.update(record.details)
                _merge_embed_output_resource_failures(partial)
                continue
            custom_id = record[0]
            if custom_id == failed_id or (
                    '_output_stage_failed_id' in partial and custom_id == partial['_output_stage_failed_id']):
                continue
            try:
                line = serializer(record)
                failed = False
            except (MemoryError, RecursionError, OverflowError) as error:
                line = record_embed_output_resource_failure(partial, custom_id, error,
                                                               'EMBED_SERIALIZATION_RESOURCE_FAILURE', serializer)
                failed_id = custom_id
                failed = True
            yield custom_id, line, failed
    except index_failure as error:
        partial.update(state='INCOMPLETE', reasons=[{'code': 'INDEX_FAILURE', 'reason': str(error)}],
                       counts={'anomalies': None, 'missing': None})
        _merge_embed_output_resource_failures(partial)

