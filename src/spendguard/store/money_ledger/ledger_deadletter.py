"""Durable spend capture retry, replayed through the ledger's sole writer."""
import contextlib
import hashlib
import json
import os
import tempfile
import time
from collections import Counter
from pathlib import Path

from spendguard.platform import iter_jsonl_records

from ... import config
from spendguard.store.configuration import sync_published_directory
from .ledger_deadletter_outcomes import (
    LEDGER_DEADLETTER_OUTCOME_SUFFIX as LEDGER_DEADLETTER_OUTCOME_SUFFIX,
    SPEND_DEADLETTER_LEGACY_CHARGE_FIELDS,
    persist_spend_deadletter_outcome, spend_deadletter_retention_reason,
    journal_changed_spend_deadletter_retention, replace_changed_spend_deadletter_spool,
    append_reviewed_spend_deadletter_rows,
    partition_spend_deadletter_review_rows,
    decode_spend_deadletter_spool_line, spend_deadletter_retry_limit,
    LEDGER_DEADLETTER_OWNER_LOCK_NAME, LEDGER_DEADLETTER_RETRY_LIMIT as LEDGER_DEADLETTER_RETRY_LIMIT,
)
from .ledger_writer import (require_ledger_writer_request_live,
                            current_ledger_writer_connection,
                            isolate_nested_ledger_write, ledger_connection_commit_deferred,
                            locked_spend_deadletter_path, append_spend_deadletter_event as append_spend_deadletter_event)
from .ledger_writer import LEDGER_DEADLETTER_LOCK_SUFFIX as LEDGER_DEADLETTER_LOCK_SUFFIX
from .ledger import orchestrate_spend_deadletter_catchup, scan_last_spooled_lease_intents, apply_batched_spooled_leases

LEDGER_DEADLETTER_UNTOUCHED_REASON = "drain step limit reached"
LEDGER_DEADLETTER_FAILED_THIS_CATCHUP_REASON = "failed in this catch-up; the next one retries it"


def append_spend_deadletter_outcome_event(path, payload):
    """Journal under the catch-up owner's one outcome log for this list."""
    from .ledger_writer import append_locked_spend_deadletter_event
    append_locked_spend_deadletter_event(path, payload)


def validate_spooled_billed_violation(violation):
    """Accept complete and writer-produced fallback records, including legacy ones."""
    from spendguard.store.configuration import billed_violation_fields_complete
    if not isinstance(violation, dict):
        raise ValueError("invalid billed violation payload")
    if not billed_violation_fields_complete(violation):
        raise ValueError("invalid billed violation payload")


def drain_spend_deadletter_events(paths=None):
    """Replay short steps under the machine-wide catch-up owner lock."""
    _, max_step_rows, _ = spend_deadletter_step_settings()
    return orchestrate_spend_deadletter_catchup(
        paths, stage_and_commit_spend_deadletters, LEDGER_DEADLETTER_OWNER_LOCK_NAME,
        LEDGER_DEADLETTER_UNTOUCHED_REASON, max_step_rows)


def locate_last_spooled_lease_intents(retry_path, spool_lines):
    """Resolve final conversation intents in the spool and later side files."""
    return scan_last_spooled_lease_intents(
        retry_path, spool_lines, decode_spend_deadletter_spool_line,
        lease_conversation_from_spend_deadletter_payload, read_spend_deadletter_lines)

def lock_durable_promotion_targets(candidates, all_paths, spool_locks, spool_durability):
    """Lock earlier durable tiers in order before locking a nonempty temp tier."""
    targets, unavailable = [], set()
    if any(not spool_durability(path) and path.is_file() and path.stat().st_size for path in candidates):
        for path in (Path(item).resolve() for item in all_paths):
            if not spool_durability(path):
                break
            try:
                spool_locks.enter_context(locked_spend_deadletter_path(path))
            except OSError:
                unavailable.add(path)
                continue
            targets.append(path)
    return targets, unavailable


def lease_conversation_from_spend_deadletter_payload(payload):
    """Only a declared lease intent has a conversation ordering dependency."""
    # A diagnostic gap or an undecodable line names no conversation. Neither
    # may create an ordering edge to a later, readable lease or charge.
    if not isinstance(payload, dict):
        return None
    lease = payload.get("codex_session_lease")
    return lease.get("thread_id") if isinstance(lease, dict) else None


def lease_intent_waits_for_earlier_spooled_intent(payload, waiting_conversations):
    """A lease is ordered only behind an unapplied intent for its own thread."""
    # Last-intent-wins applies within one thread; different threads and
    # non-lease money records do not depend on that pending intent.
    conversation = lease_conversation_from_spend_deadletter_payload(payload)
    return conversation is not None and conversation in waiting_conversations


def reason_spend_deadletter_row_waits(payload, line, failed_lines, waiting_conversations):
    """Say why a replayable row must wait, or None when it can be tried now."""
    if line in failed_lines:
        return payload.get("retry_error") or LEDGER_DEADLETTER_FAILED_THIS_CATCHUP_REASON
    if lease_intent_waits_for_earlier_spooled_intent(payload, waiting_conversations):
        return "earlier lease intent for same conversation is waiting"
    return None


def remember_failed_spend_deadletter_lines(failed_lines, retained, attempted_numbers):
    """Keep failed rows out of the later steps of this catch-up.

    A short disturbance must not use up every retry within one run of short steps.
    """
    failed_lines.update(line for number, line in retained if number in attempted_numbers)


def spend_deadletter_step_is_over(progressed_rows, rows_started, rows_work_s):
    """End a step after its work time, but never before it moved one row forward."""
    return progressed_rows and time.monotonic() - rows_started >= rows_work_s


def spend_deadletter_step_settings():
    """Read the validated replay budgets from the ledger settings."""
    retry_limit = spend_deadletter_retry_limit()
    max_rows = int(config._cfg_get("ledger", "deadletter_drain_max_rows", config.LEDGER_DEADLETTER_DRAIN_MAX_ROWS))
    if max_rows <= 0:
        raise ValueError("ledger.deadletter_drain_max_rows must be positive")
    step_work_s = float(config._cfg_get("ledger", "deadletter_step_work_s", config.LEDGER_DEADLETTER_STEP_WORK_S))
    if not 0 < step_work_s < float("inf"):
        raise ValueError("ledger.deadletter_step_work_s must be positive and finite")
    return retry_limit, max_rows, step_work_s


def commit_staged_spend_deadletter_replay(writer_connection):
    """Return the commit error after aborting any incomplete writer transaction."""
    try:
        require_ledger_writer_request_live()
        if getattr(writer_connection, "_ledger_writer_transaction_aborted", False):
            raise RuntimeError("Deadletter replay transaction was aborted")
        if writer_connection.in_transaction:
            writer_connection.commit()
        return None
    except BaseException as commit_error:
        from .ledger_writer import abort_current_ledger_writer_transaction
        abort_current_ledger_writer_transaction()
        return commit_error


def stage_and_commit_spend_deadletters(paths, spool_locks, failed_lines):
    """Keep every spool locked until the one authoritative replay commit."""
    from spendguard.manage.admission.admission_accessors import resolve_spend_event_retry_paths as spend_event_retry_paths
    from .ledger import SpendLedger
    from spendguard.store.spend_search.ledger_read_contracts import LedgerQueryDeadline
    writer_connection = current_ledger_writer_connection()
    if ledger_connection_commit_deferred(writer_connection):
        raise RuntimeError("Deadletter drain requires ownership of its final commit")
    retry_limit, max_rows, step_work_s = spend_deadletter_step_settings()
    from spendguard.manage.admission.admission_accessors import resolve_spend_event_retry_spool_durability as spool_durability
    report = {"committed": 0, "retained": 0, "promoted": 0, "errors": [], "retained_reasons": {},
              "reviewed_reasons": Counter()}
    staged_spools = []
    locked_spool_paths = set()
    candidates = [Path(path).resolve() for path in (paths if paths is not None else spend_event_retry_paths())]
    candidates.sort(key=lambda path: not spool_durability(path))
    durable_targets, unavailable_targets = lock_durable_promotion_targets(
        candidates, spend_event_retry_paths(), spool_locks, spool_durability)
    locked_spool_paths.update(durable_targets)
    processed_paths = set()
    for candidate in candidates:
        candidate = Path(candidate).resolve()
        if candidate in processed_paths or candidate in unavailable_targets or not candidate.exists():
            continue
        processed_paths.add(candidate)
        if candidate not in locked_spool_paths:
            spool_locks.enter_context(locked_spend_deadletter_path(candidate))
        locked_spool_paths.add(candidate)
        step_started = time.monotonic()
        with contextlib.nullcontext(candidate) as retry_path:
            retained = []
            recovered_events = []
            superseded_events = []
            retention_reasons = []
            spool_lines = read_spend_deadletter_lines(retry_path)
            rollback_lines = list(spool_lines)
            last_lease_index, later_side_conversations = locate_last_spooled_lease_intents(
                retry_path, spool_lines)
            # Every step reads the whole list again. Rows get at least as long as that reading took;
            # else a slow machine moves one row per reading and a long list never ends.
            rows_started = time.monotonic()
            rows_work_s = max(step_work_s, rows_started - step_started)
            waiting_conversations = set()
            attempted_rows = 0
            finished_rows = 0
            attempted_numbers = set()
            lease_rows = []
            # An attempted row consumes the per-pass budget. Review-only rows
            # are retained but cannot starve later replayable money entries.
            for line_number, line in enumerate(spool_lines):
                if spend_deadletter_step_is_over(attempted_rows + finished_rows, rows_started, rows_work_s):
                    untouched = spool_lines[line_number:]
                    retained.extend(enumerate(untouched, start=line_number))
                    retention_reasons.extend([LEDGER_DEADLETTER_UNTOUCHED_REASON] * len(untouched))
                    break
                payload = None
                retry_chargeable_failure = False
                conversation = None
                try:
                    require_ledger_writer_request_live()
                    payload, retention_reason = decode_spend_deadletter_spool_line(line)
                    conversation = lease_conversation_from_spend_deadletter_payload(payload)
                    if conversation is not None and (last_lease_index[conversation] != line_number
                                                     or conversation in later_side_conversations):
                        superseded_events.append(payload)
                        finished_rows += 1
                        continue
                    if retention_reason is None:
                        retention_reason = spend_deadletter_retention_reason(payload, retry_limit)
                    if retention_reason:
                        # Only a durable list hands these rows to review; elsewhere they stay.
                        finished_rows += bool(spool_durability(retry_path))
                        retained.append((line_number, line))
                        retention_reasons.append(retention_reason)
                        if conversation is not None:
                            waiting_conversations.add(conversation)
                        continue
                    waiting_reason = reason_spend_deadletter_row_waits(
                        payload, line, failed_lines, waiting_conversations)
                    if waiting_reason:
                        retained.append((line_number, line))
                        retention_reasons.append(waiting_reason)
                        waiting_conversations.add(conversation)
                        continue
                    if attempted_rows >= max_rows:
                        untouched = spool_lines[line_number:]
                        retained.extend(enumerate(untouched, start=line_number))
                        retention_reasons.extend([LEDGER_DEADLETTER_UNTOUCHED_REASON] * len(untouched))
                        break
                    attempted_rows += 1
                    attempted_numbers.add(line_number)
                    if "codex_session_lease" in payload:
                        lease_rows.append((line_number, line, payload))
                        continue
                    failure = payload.get("billed_violation_delivery_failure")
                    if failure is not None:
                        violation = failure["violation"]
                        retry_chargeable_failure = True
                        validate_spooled_billed_violation(violation)
                        retry_chargeable_failure = False
                        with isolate_nested_ledger_write(writer_connection):
                            retry_chargeable_failure = True
                            config.record_billed_scope_violation(
                                failure["scope_label"], failure["violation"], late=failure["late"])
                        recovered_events.append(payload)
                        report["committed"] += 1
                        continue
                    retry_chargeable_failure = True
                    event = build_spend_deadletter_event(payload, retry_path, line_number, line)
                    retry_chargeable_failure = False
                    ledger = SpendLedger()
                    try:
                        require_ledger_writer_request_live()
                        with isolate_nested_ledger_write(current_ledger_writer_connection()):
                            retry_chargeable_failure = True
                            ledger.record_event(event, venv=payload.get("venv"))
                    finally:
                        if ledger._conn is not None:
                            ledger._conn.close()
                    recovered_events.append(event)
                    report["committed"] += 1
                except LedgerQueryDeadline as deadline_error:
                    report["errors"].append(repr(deadline_error))
                    retention_reasons.extend([repr(deadline_error)] * (len(spool_lines) - line_number))
                    retained.extend(enumerate(spool_lines[line_number:], start=line_number))
                    break
                except (Exception, config.LedgerConnectionLimitError) as retry_error:
                    report["errors"].append(repr(retry_error))
                    retention_reasons.append(repr(retry_error))
                    if conversation is not None:
                        waiting_conversations.add(conversation)
                    try:
                        if not retry_chargeable_failure:
                            retained.append((line_number, line))
                            continue
                        payload["retry_attempts"] = int(payload.get("retry_attempts", 0)) + 1
                        payload["retry_error"] = repr(retry_error)
                        rollback_lines[line_number] = json.dumps(payload) + "\n"
                        retained.append((line_number, rollback_lines[line_number]))
                    except (UnboundLocalError, TypeError, AttributeError, ValueError):
                        retained.append((line_number, line))
            apply_batched_spooled_leases(lease_rows, rollback_lines, retained, recovered_events,
                                         retention_reasons, report)
            remember_failed_spend_deadletter_lines(failed_lines, retained, attempted_numbers)
            retained.sort(key=lambda item: item[0])
            staged_spools.append((retry_path, retained, rollback_lines, recovered_events, retention_reasons,
                                  spool_lines, superseded_events))
    finalization_error = commit_staged_spend_deadletter_replay(writer_connection)
    committed = finalization_error is None
    finalize_spend_deadletter_spools(staged_spools, committed, finalization_error, durable_targets,
                                     spool_durability, report)
    if not committed:
        report["committed"] = 0
    if finalization_error is not None:
        raise finalization_error
    return report


def finalize_spend_deadletter_spools(staged_spools, committed, finalization_error, durable_targets,
                                     spool_durability, report):
    """Journal and publish staged spools in tier order after the replay outcome."""
    for retry_path, retained, rollback_lines, recovered_events, retention_reasons, spool_lines, superseded_events in staged_spools:
        if not committed:
            retained = list(enumerate(rollback_lines))
        # Record the outcome before shrinking the queue; failed journaling leaves
        # original evidence available for a safe, deduplicated replay.
        if committed and recovered_events:
            persist_spend_deadletter_outcome(append_spend_deadletter_outcome_event, retry_path, "recovered", recovered_events,
                                             "ledger replay committed")
        if committed and superseded_events:
            persist_spend_deadletter_outcome(append_spend_deadletter_outcome_event, retry_path, "superseded",
                                             superseded_events, "later lease intent for same conversation")
            report["superseded"] = report.get("superseded", 0) + len(superseded_events)
        if committed and retained and not spool_durability(retry_path):
            retained, promoted, promotion_error = promote_retained_spend_deadletters(
                retry_path, retained, durable_targets)
            report["promoted"] += promoted
            if promotion_error:
                retention_reasons.extend([promotion_error] * len(retained))
        review_rows = []
        if committed and spool_durability(retry_path):
            retry_limit, _, _ = spend_deadletter_step_settings()
            review_rows, retained = partition_spend_deadletter_review_rows(retry_path, retained, retry_limit)
        retained = [line for _, line in retained]
        if retained:
            journal_changed_spend_deadletter_retention(
                append_spend_deadletter_outcome_event, retry_path, retained,
                {repr(finalization_error): len(retained)} if not committed else
                dict(Counter(retention_reasons)))
        report["retained"] += len(retained) + len(review_rows)
        for reason in retention_reasons:
            report["retained_reasons"][reason] = report["retained_reasons"].get(reason, 0) + 1
        report["reviewed_reasons"].update(row["reason"] for row in review_rows)
        if review_rows:
            append_reviewed_spend_deadletter_rows(retry_path, review_rows)
        replace_changed_spend_deadletter_spool(replace_spend_deadletter_spool, retry_path, retained, spool_lines)


def build_spend_deadletter_event(payload, retry_path, line_number, line):
    """Convert legacy charge retries into deduplicated spend events."""
    from spendguard.manage.admission.admission_accessors import resolve_charge_to_event as charge_to_event, resolve__attribute as _attribute
    event = payload.get("event")
    if event is None:
        event = charge_to_event(*(payload[field] for field in SPEND_DEADLETTER_LEGACY_CHARGE_FIELDS),
                                intent=payload.get("intent", ""))
        _attribute(event, payload.get("project", ""))
        for field in ("in_tok", "out_tok", "occurred_at", "source"):
            if payload.get(field) is not None:
                event[field] = payload[field]
        event["dedup_key"] = hashlib.sha256(
            (str(retry_path) + str(line_number) + line).encode()).hexdigest()
        payload["event"] = event
    return event


def materialize_promoted_spend_deadletter_line(retry_path, line_number, line):
    """Preserve the original identity of a legacy charge before moving it."""
    try:
        payload = json.loads(line)
        if (isinstance(payload, dict) and "event" not in payload
                and all(field in payload for field in SPEND_DEADLETTER_LEGACY_CHARGE_FIELDS)):
            build_spend_deadletter_event(payload, retry_path, line_number, line)
            return json.dumps(payload) + "\n"
    except Exception:
        pass
    return line


def append_promoted_spend_deadletter_lines(path, lines):
    """Append under the caller's existing spool lock and make the append durable."""
    created = not path.exists()
    with path.open("a", encoding="utf-8", errors="surrogateescape", newline="") as spool:
        spool.writelines(lines)
        spool.flush()
        os.fsync(spool.fileno())
    if created:
        sync_published_directory(path.parent)


def promote_retained_spend_deadletters(source, retained, targets):
    """Publish retained evidence before allowing the source spool to shrink."""
    lines = [materialize_promoted_spend_deadletter_line(source, number, line)
             for number, line in retained]
    failure = RuntimeError("no durable spool lock available")
    for target in targets:
        try:
            existing = set(read_spend_deadletter_lines(target)) if target.exists() else set()
            missing = []
            for line in lines:
                if line not in existing:
                    missing.append(line)
                    existing.add(line)
            if missing:
                append_promoted_spend_deadletter_lines(target, missing)
            persist_spend_deadletter_outcome(append_spend_deadletter_outcome_event, source, "promoted", lines,
                                             f"moved to {target}")
            return [], len(lines), None
        except Exception as error:
            failure = error
    return retained, 0, f"promotion to durable spool failed: {failure!r}"


def read_spend_deadletter_lines(retry_path):
    """Read complete spool lines; callers hold the spool lock."""
    with retry_path.open(encoding="utf-8", errors="surrogateescape", newline="") as original_spool:
        return list(iter_jsonl_records(original_spool.read(), keepends=True))


def replace_spend_deadletter_spool(retry_path, retained):
    """Durably publish staged evidence while its caller retains the spool lock."""
    descriptor, replacement = tempfile.mkstemp(dir=retry_path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", errors="surrogateescape", newline="") as spool:
            spool.writelines(retained)
            spool.flush()
            os.fsync(spool.fileno())
        os.replace(replacement, retry_path)
        sync_published_directory(retry_path.parent)
    finally:
        if os.path.exists(replacement):
            os.unlink(replacement)

def spool_billed_delivery_failure(failure):
    """Attempt the existing dead-letter destinations and report their outcome."""
    import sys
    spool_error = None
    retry_path = None
    try:
        from spendguard.manage.admission.admission_accessors import resolve_append_admission_deadletter as append_admission_deadletter, resolve_spend_event_retry_paths as spend_event_retry_paths
        for path in spend_event_retry_paths():
            try:
                append_admission_deadletter(path, {"billed_violation_delivery_failure": failure})
                retry_path = path
                spool_error = None
                break
            except Exception as exc:
                spool_error = exc
    except Exception as exc:
        spool_error = exc
    try:
        from spendguard.manage.admission import admission_accessors
        marker = f"; {admission_accessors.resolve_describe_spend_event_retry_spool(retry_path)}"
        print(f"[spend_gate] violation delivery failed: {failure!r}; spool error: {spool_error!r}{marker}", file=sys.stderr)
    except Exception:
        pass
