"""Dispatch reserved embedding and established chat batches."""
import hashlib
import os
import traceback

def submit_reserved_embedding_batch(jsonl_path, est, cap_dollars, expected_cost, submit, preflight,
                                    deadline_at, endpoint, intent, metadata, allow_duplicate_submission, *, owner, corpus_accessors, admission_accessors):
    """Reserve, preflight and submit an embedding batch against one frozen snapshot."""
    AUDIT_DIR = owner.AUDIT_DIR
    ESTIMATE_AUDIT_PATH_HASH_LENGTH = owner.ESTIMATE_AUDIT_PATH_HASH_LENGTH
    _batch_admission_logger = owner._batch_admission_logger
    BatchAdmissionDeadlineRefused = owner.BatchAdmissionDeadlineRefused
    _batch_admission_options = owner._batch_admission_options
    _preflight_first_request = owner._preflight_first_request
    _api_key = owner._api_key
    _BATCH_ADMISSION_RETRIES = owner._BATCH_ADMISSION_RETRIES
    config = owner.config
    if not submit:
        os.makedirs(AUDIT_DIR, exist_ok=True)
        rec = dict(est); rec["jsonl"] = jsonl_path; rec["cap"] = cap_dollars; rec["expected"] = expected_cost
        tag = hashlib.sha256(os.path.abspath(jsonl_path).encode()).hexdigest()[:ESTIMATE_AUDIT_PATH_HASH_LENGTH]
        audit_path = os.path.join(AUDIT_DIR, f"{os.path.basename(jsonl_path)}.{tag}.gate.json")
        config.update_json(audit_path, lambda _d: rec, quarantine_unparseable=True)
        print(f"[submit_gate] PASS (estimate only, submit=False). audit: {audit_path}")
        return None

    # Freeze precisely the bytes whose digest is reserved. A concurrent edit must
    # never cause the upload to diverge from that reservation.
    from .submission_recovery import prepare_submission_audit
    from .submission_snapshot import snapshot_submission_content, read_submission_preflight, run_reserved_submission_preflight
    snapshot, source_stat, digest = snapshot_submission_content(jsonl_path)
    with snapshot:
        rec, batch_metadata, audit_path = prepare_submission_audit(
            jsonl_path, AUDIT_DIR, est, cap_dollars, expected_cost, metadata, intent=intent,
            allow_duplicate_submission=allow_duplicate_submission, content_digest=digest)
        # MANDATORY PRE-FLIGHT — a gate whose purpose is preventing wasted spend must not submit N requests that cannot
        # succeed. Send the FIRST built request live and require a 2xx BEFORE client.batches.create AND BEFORE booking the
        # estimate (record_accepted_batch_estimate below), so a model-wrong param / rejected reasoning_effort / unservable
        # response_format / auth failure / stale id surfaces as ONE error — not N — and never settles as phantom spend.
        # preflight=False bypasses deliberately (a caller who already pre-flighted).
        try:
            if os.stat(jsonl_path) != source_stat:
                raise RuntimeError("REFUSED: request file changed during submission")
            if preflight:
                run_reserved_submission_preflight(
                    snapshot, deadline_at, endpoint, est,
                    lambda snap, deadline: read_submission_preflight(
                        snap, deadline, _batch_admission_logger, BatchAdmissionDeadlineRefused),
                    _batch_admission_options, _preflight_first_request)

        except BaseException:
            from .submission_recovery import release_submission_before_create
            release_submission_before_create(audit_path, rec)
            raise

        # passed the gate — submit via OpenAI, with the intent on the recording context so the gate's provisional batch
        # row (recorded synchronously inside the gated files.create) attributes to it, not '(none)'. Save + restore the
        # caller's exact context so the intent set here never leaks into a later call on this thread.
        _prev_ctx = dict(corpus_accessors.resolve_calls_current())
        corpus_accessors.resolve_calls_set_context(intent=intent, defer_batch_booking=True)
        create_started = False
        try:
            from openai import OpenAI
            client = OpenAI(api_key=_api_key("OPENAI_API_KEY"))
            if deadline_at is not None:
                client = client.with_options(max_retries=_BATCH_ADMISSION_RETRIES)
            if os.stat(jsonl_path) != source_stat:
                raise RuntimeError("REFUSED: request file changed during submission")
            f = client.files.create(file=snapshot, purpose="batch",
                                    **_batch_admission_options(deadline_at, "upload"))
            # metadata carries batch_tracker's deterministic offload key so a crash-retried offload adopts THIS batch
            # (found by that key in the provider's batch list) instead of creating a duplicate — the exactly-once tag.
            _extra = {"metadata": batch_metadata}
            from .submission_recovery import record_submission_completion, mark_submission_create_started
            create_options = _batch_admission_options(deadline_at, "create")
            mark_submission_create_started(audit_path, rec)
            create_started = True
            b = client.batches.create(input_file_id=f.id, endpoint=endpoint, completion_window="24h", **_extra,
                                      **create_options)
            try:
                record_submission_completion(audit_path, rec, b.id)
            finally:
                admission_accessors.resolve_record_accepted_batch_estimate({**est, "provider": "openai", "model": est["model"]},
                                                             batch_id=b.id, intent=intent)
        except BatchAdmissionDeadlineRefused:
            raise
        except Exception as exc:
            if deadline_at is not None:
                _batch_admission_logger.exception("Batch admission dispatch failed")
                raise BatchAdmissionDeadlineRefused(
                    f"REFUSED: batch admission dispatch failed: {exc!r}\n{traceback.format_exc()}") from exc
            raise
        finally:
            if not create_started:
                from .submission_recovery import release_submission_before_create
                release_submission_before_create(audit_path, rec)
            corpus_accessors._local.ctx = _prev_ctx             # restore the caller's exact context (never leak the submit intent)
        print(f"[submit_gate] SUBMITTED batch {b.id} (projected ${est['cost']:,.2f}). "
              f"Verify after: reconcile_openai_spend.py --estimate {est['cost']:.2f}")
        return b.id



def _submit_existing_non_embedding_batch(jsonl_path, est, cap_dollars, expected_cost, submit, preflight,
                                         deadline_at, endpoint, intent, metadata, *, owner, corpus_accessors, admission_accessors):
    AUDIT_DIR = owner.AUDIT_DIR
    config = owner.config
    _batch_admission_logger = owner._batch_admission_logger
    BatchAdmissionDeadlineRefused = owner.BatchAdmissionDeadlineRefused
    _batch_admission_options = owner._batch_admission_options
    _preflight_first_request = owner._preflight_first_request
    _api_key = owner._api_key
    _BATCH_ADMISSION_RETRIES = owner._BATCH_ADMISSION_RETRIES
    os.makedirs(AUDIT_DIR, exist_ok=True)
    rec = dict(est); rec["jsonl"] = jsonl_path; rec["cap"] = cap_dollars; rec["expected"] = expected_cost
    # DISAMBIGUATE by full path: keyed on basename alone, two jobs using same-named .jsonl files in DIFFERENT
    # directories mapped to one audit file and silently overwrote each other's trail. Append a short hash of the
    # absolute path (parsing, not a decision) so each source file keeps its own gate record.
    import hashlib as _hashlib
    _tag = _hashlib.sha256(os.path.abspath(jsonl_path).encode()).hexdigest()[:8]
    audit_path = os.path.join(AUDIT_DIR, f"{os.path.basename(jsonl_path)}.{_tag}.gate.json")
    config.update_json(audit_path, lambda _d: rec,      # a gate AUDIT record; losing it loses the trail
                       quarantine_unparseable=True)     # so a corrupt prior audit is moved aside (kept .corrupt) and the
    #                                                     current record STILL persists before submission — never a silent decline

    if not submit:
        print(f"[submit_gate] PASS (estimate only, submit=False). audit: {audit_path}")
        return None

    # MANDATORY PRE-FLIGHT — a gate whose purpose is preventing wasted spend must not submit N requests that cannot
    # succeed. Send the FIRST built request live and require a 2xx BEFORE client.batches.create AND BEFORE booking the
    # estimate (record_accepted_batch_estimate below), so a model-wrong param / rejected reasoning_effort / unservable
    # response_format / auth failure / stale id surfaces as ONE error — not N — and never settles as phantom spend.
    # preflight=False bypasses deliberately (a caller who already pre-flighted).
    if preflight:
        import json as _jpf
        _first = None
        try:
            with open(jsonl_path, errors="replace") as _pfh:
                for _ln in _pfh:
                    if _ln.strip():
                        _first = _jpf.loads(_ln)
                        break
        except Exception as exc:
            if deadline_at is not None:
                _batch_admission_logger.exception("Batch admission preflight input failed")
                raise BatchAdmissionDeadlineRefused(
                    f"REFUSED: preflight input failed: {exc!r}\n{traceback.format_exc()}") from exc
            _first = None
        if _first is not None:
            _batch_admission_options(deadline_at, "preflight")
            _pf = _preflight_first_request("openai", _first, endpoint, **(
                {"deadline_at": deadline_at} if deadline_at is not None else {}))
            if not _pf["ok"]:
                raise RuntimeError(
                    f"PRE-FLIGHT FAILED — NOT submitting {est['requests']:,} requests and NOT booking the estimate. "
                    f"First request rejected by {endpoint}: {_pf['error']}{_pf.get('hint', '')}  "
                    f"(set preflight=False to bypass deliberately).")

    # passed the gate — submit via OpenAI, with the intent on the recording context so the gate's provisional batch
    # row (recorded synchronously inside the gated files.create) attributes to it, not '(none)'. Save + restore the
    # caller's exact context so the intent set here never leaks into a later call on this thread.
    _prev_ctx = dict(corpus_accessors.resolve_calls_current())
    corpus_accessors.resolve_calls_set_context(intent=intent, defer_batch_booking=True)
    try:
        from openai import OpenAI
        client = OpenAI(api_key=_api_key("OPENAI_API_KEY"))
        if deadline_at is not None:
            client = client.with_options(max_retries=_BATCH_ADMISSION_RETRIES)
        with open(jsonl_path, "rb") as fh:        # the upload handle was never closed
            f = client.files.create(file=fh, purpose="batch",
                                    **_batch_admission_options(deadline_at, "upload"))
        # metadata carries batch_tracker's deterministic offload key so a crash-retried offload adopts THIS batch
        # (found by that key in the provider's batch list) instead of creating a duplicate — the exactly-once tag.
        _extra = {"metadata": metadata} if metadata else {}
        b = client.batches.create(input_file_id=f.id, endpoint=endpoint, completion_window="24h", **_extra,
                                  **_batch_admission_options(deadline_at, "create"))
        admission_accessors.resolve_record_accepted_batch_estimate({**est, "provider": "openai", "model": est["model"]})
    except BatchAdmissionDeadlineRefused:
        raise
    except Exception as exc:
        if deadline_at is not None:
            _batch_admission_logger.exception("Batch admission dispatch failed")
            raise BatchAdmissionDeadlineRefused(
                f"REFUSED: batch admission dispatch failed: {exc!r}\n{traceback.format_exc()}") from exc
        raise
    finally:
        corpus_accessors._local.ctx = _prev_ctx             # restore the caller's exact context (never leak the submit intent)
    print(f"[submit_gate] SUBMITTED batch {b.id} (projected ${est['cost']:,.2f}). "
          f"Verify after: reconcile_openai_spend.py --estimate {est['cost']:.2f}")
    return b.id


