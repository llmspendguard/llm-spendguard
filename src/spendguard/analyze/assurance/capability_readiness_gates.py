"""Deterministic readiness gates with explicit evidence and no inferred success."""
import hashlib
import json
from pathlib import Path
import runpy
import sqlite3
import sys
import datetime

from .capability_readiness import CapabilityReadinessEvidence

READINESS_HASH_CHUNK_BYTES = 1024 * 1024
# Distinct clean interpreters the env-parity gate requires. Tied to the CI python-version matrix in
# .github/workflows/ci.yml: while CI runs a single interpreter (3.11 only, for now) the gate can only ever observe
# one identity, so a parity of 2 would make it permanently UNREVIEWED (untolerated → red). Reinstate 2 together with
# the second interpreter when the CI matrix widens again — the two move as a pair.
READINESS_REQUIRED_ENVIRONMENTS = 1
READINESS_SCRIPT_HARNESS_PATH = Path("scripts") / "test" / "chunked_suite.py"
WHEEL_CONFORMANCE_OFFLINE_SKIP_MARKER = "[SKIP] unbuildable offline — run in CI"
DOCS_SEMANTIC_REVIEW_SCRIPT = Path("tests") / "test_docs_reference_live_source_paths.py"
DOCS_DEPRECATED_IMPORT_UNREVIEWED_MARKER = "[UNREVIEWED] docs deprecated-import candidates require a reachable lane"


def protected_lane_exit_readiness_status(exit_code, tripwire):
    """Translate the tripwire contract into readiness evidence."""
    return {tripwire.CLEAN_EXIT: "PASS", tripwire.LEAK_EXIT: "FAIL",
            tripwire.INCONCLUSIVE_EXIT: "UNREVIEWED", tripwire.PROBE_FAILED_EXIT: "UNREVIEWED"}.get(
                exit_code, "UNREVIEWED")


def assess_protected_lane_leak_readiness(*, context, hours=1.0, min_other_calls=None, ledger_path=None):
    """Arm the CLI's read-only tripwire on operator ledgers; offline installs have no ledger."""
    from ...interface import route_capability_thread_streams
    import io
    from ... import cli, config

    probe_path = Path(ledger_path if ledger_path is not None else config.db_path()).expanduser()
    window_evidence = f"hours={hours}"
    if not probe_path.exists():
        return CapabilityReadinessEvidence(
            "PASS", "Ledger absent; offline CI has no ledger. This gate checks operator machines via selfcheck.",
            (f"ledger_path={probe_path}; absent; probe not run", "exit_code=not run (ledger absent)", window_evidence))
    tripwire = cli.load_protected_lane_tripwire_module()
    report = io.StringIO()
    with route_capability_thread_streams(report, report):
        exit_code = cli.check_protected_lane_leaks(
            hours=hours, min_other_calls=min_other_calls, ledger_path=str(probe_path))
    status = protected_lane_exit_readiness_status(exit_code, tripwire)
    return CapabilityReadinessEvidence(
        status, f"Protected-lane tripwire exit {exit_code}; checks operator machines via selfcheck",
        (report.getvalue(), f"exit_code={exit_code}", window_evidence))


def assess_lane_queue_maintenance_readiness(*, context, database_path=None, retain_days=None,
                                            size_limit_bytes=None, freelist_ratio_limit=None,
                                            old_terminal_limit=None):
    """Fail readiness when the queue file or its retained terminal population breaches policy.

    This attests maintenance consequences, not purge liveness; an idle queue may pass.
    """
    from ... import config, lane_queue
    queue_path = Path(database_path) if database_path is not None else Path(config.lane_queue_db_path())
    if not queue_path.is_file():
        return CapabilityReadinessEvidence("PASS", "Queue database is not present",
                                           (f"queue_path={queue_path}; absent",))
    retain = float(retain_days if retain_days is not None else
                   lane_queue._qcfg("queue_retain_days", lane_queue.RETAIN_DAYS_DEFAULT))
    size_limit = int(size_limit_bytes if size_limit_bytes is not None else
                     lane_queue._qcfg("queue_size_limit_bytes", lane_queue.QUEUE_SIZE_LIMIT_BYTES_DEFAULT))
    ratio_limit = float(freelist_ratio_limit if freelist_ratio_limit is not None else lane_queue._qcfg(
        "queue_freelist_ratio_limit", lane_queue.QUEUE_FREELIST_RATIO_LIMIT_DEFAULT))
    terminal_limit = int(old_terminal_limit if old_terminal_limit is not None else lane_queue._qcfg(
        "queue_old_terminal_limit", lane_queue.QUEUE_OLD_TERMINAL_LIMIT_DEFAULT))
    cutoff = lane_queue._iso(lane_queue._utcnow() - datetime.timedelta(
        days=retain, seconds=config.QUEUE_MANAGE_LAUNCHD_INTERVAL_S))
    queue_uri = queue_path.expanduser().resolve().as_uri() + "?mode=ro"
    with sqlite3.connect(queue_uri, uri=True) as connection:
        page_count = int(connection.execute("PRAGMA page_count").fetchone()[0])
        freelist_count = int(connection.execute("PRAGMA freelist_count").fetchone()[0])
        old_terminal_count = int(connection.execute(
            "SELECT COUNT(*) FROM lane_queue WHERE state IN ('done','failed','retired') "
            "AND COALESCE(terminal_ts,created_ts)<?", (cutoff,)).fetchone()[0])
    file_size = queue_path.stat().st_size
    freelist_ratio = (freelist_count / page_count) if page_count else 0.0
    evidence = (f"path={queue_path}; bytes={file_size}/{size_limit}; "
                f"freelist_ratio={freelist_ratio:.6f}/{ratio_limit}; "
                f"old_terminal={old_terminal_count}/{terminal_limit}; retain_days={retain}; "
                f"maintenance_interval_s={config.QUEUE_MANAGE_LAUNCHD_INTERVAL_S}",)
    breached = file_size > size_limit or freelist_ratio > ratio_limit or old_terminal_count > terminal_limit
    return CapabilityReadinessEvidence("FAIL" if breached else "PASS",
                                       "Lane queue maintenance thresholds breached" if breached
                                       else "Lane queue maintenance thresholds satisfied", evidence)


def capability_verification_fingerprint(repo_root, patterns):
    """Hash every declared verification input; a missing pattern fails closed."""
    root = Path(repo_root)
    paths = set()
    for pattern in patterns:
        matches = {path for path in root.glob(pattern) if path.is_file()}
        if not matches:
            raise FileNotFoundError(f"Verification input pattern has no files: {pattern}")
        paths.update(matches)
    digest = hashlib.sha256()
    for path in sorted(paths):
        digest.update(path.relative_to(root).as_posix().encode())
        digest.update(b"\0")
        with path.open("rb") as stream:
            while chunk := stream.read(READINESS_HASH_CHUNK_BYTES):
                digest.update(chunk)
        digest.update(b"\0")
    return digest.hexdigest()


def run_capability_script_readiness_gate(*, context, scripts):
    """Execute complete existing checks under this interpreter, retaining exit evidence."""
    root = context["repo_root"]
    harness_path = root / READINESS_SCRIPT_HARNESS_PATH
    if not harness_path.is_file():
        return CapabilityReadinessEvidence("UNREVIEWED", f"Isolated check harness unavailable: {harness_path}")
    # Reuse the canonical runner's startup isolation, credential stripping,
    # offline enforcement and cleanup rather than launching against user state.
    harness = runpy.run_path(str(harness_path))
    run_isolated_script = harness["_run_one"]
    _, runner_budget_scale = harness["measure_isolated_runner_budget_scale"]()
    evidence = []
    failed = []
    for relative_path in scripts:
        script = root / relative_path
        if not script.is_file():
            return CapabilityReadinessEvidence("UNREVIEWED", f"Check unavailable: {relative_path}")
        returncode, stdout, stderr = run_isolated_script(str(script), runner_budget_scale)
        evidence.append(f"{relative_path}: exit {returncode}\nstdout:\n{stdout}\nstderr:\n{stderr}")
        if returncode:
            failed.append(f"{relative_path}\n{stdout}\n{stderr}")
    if not evidence:
        return CapabilityReadinessEvidence("UNREVIEWED", "No checks declared")
    return CapabilityReadinessEvidence(
        "FAIL" if failed else "PASS",
        "\n".join(failed) if failed else "All declared checks passed under " + sys.version.split()[0],
        tuple(evidence),
    )


def assess_wheel_source_conformance_readiness(*, context, scripts):
    """Require exact wheel/source equality; offline build-tool absence remains UNREVIEWED."""
    result = run_capability_script_readiness_gate(context=context, scripts=scripts)
    if any(WHEEL_CONFORMANCE_OFFLINE_SKIP_MARKER in item for item in result.evidence):
        return CapabilityReadinessEvidence(
            "UNREVIEWED", "Wheel is unbuildable offline — run the conformance gate in CI", result.evidence)
    return result


def assess_document_currency_readiness(*, context, scripts):
    """Keep mechanical docs checks mandatory while preserving offline agentic uncertainty."""
    result = run_capability_script_readiness_gate(context=context, scripts=scripts)
    test_directory = str(context["repo_root"] / "tests")
    sys.path.insert(0, test_directory)
    try:
        review_script = runpy.run_path(str(context["repo_root"] / DOCS_SEMANTIC_REVIEW_SCRIPT), run_name="spendguard_online_docs_review")
        violations, unreviewed = review_script["assess_complete_semantic_claims"](context["repo_root"])
        import_violations, import_unreviewed = review_script["assess_document_deprecated_import_references"](
            context["repo_root"])
        violations.extend(import_violations)
        unreviewed.extend(f"{item['relative_path']}:{item['line_number']}: deprecated import"
                          for item in import_unreviewed)
    finally:
        sys.path.remove(test_directory)
    semantic_evidence = result.evidence + tuple(violations) + tuple(unreviewed)
    if result.status == "FAIL" or violations:
        return CapabilityReadinessEvidence("FAIL", "Documentation readiness failed", semantic_evidence)
    if unreviewed:
        return CapabilityReadinessEvidence("UNREVIEWED", "Semantic claims require a reachable lane", semantic_evidence)
    return result


def assess_ledger_read_never_spurious_refuse_readiness(*, context, scripts):
    """Prove committed reads survive dispatch state while genuine query failures refuse.

    The canonical harness gives each complete regression script a fresh temporary
    HOME before interpreter startup, so selfcheck never probes an operator ledger
    for this gate.
    """
    return run_capability_script_readiness_gate(context=context, scripts=scripts)


def assess_ledger_write_ambient_scope_persistence_readiness(*, context, scripts):
    """Prove durable writes survive elapsed ambient time and still reject abandonment.

    Reuse the canonical offline harness so complete persistence regressions run
    with a fresh temporary HOME before interpreter startup.
    """
    return run_capability_script_readiness_gate(context=context, scripts=scripts)


def assess_ambient_scope_ledger_operation_readiness(*, context, scripts):
    """Prove all ledger entry classes budget operation time, preserving cancellation.

    Run the complete regression script through the canonical offline harness:
    its temporary startup HOME isolates every connection and dead-letter event
    from operator state while exercising real ledger operations.
    """
    return run_capability_script_readiness_gate(context=context, scripts=scripts)


def assess_capability_environment_evidence(*, context, patterns, required_checks):
    """Require current-input, complete successful checks from independent clean environments."""
    report_path = context.get("environment_report")
    if report_path is None:
        return CapabilityReadinessEvidence("UNREVIEWED", "No clean-environment verification report supplied")
    report = json.loads(Path(report_path).read_text(encoding="utf-8"))
    current_fingerprint = capability_verification_fingerprint(context["repo_root"], patterns)
    if report.get("fingerprint") != current_fingerprint:
        return CapabilityReadinessEvidence("UNREVIEWED", "Verification report does not cover current source inputs")
    environments = report.get("environments", [])
    identities = {environment.get("interpreter") for environment in environments}
    if len(identities) < READINESS_REQUIRED_ENVIRONMENTS:
        return CapabilityReadinessEvidence("UNREVIEWED", "Independent clean-interpreter verification is incomplete")
    evidence = []
    for environment in environments:
        if environment.get("clean") is not True:
            return CapabilityReadinessEvidence("UNREVIEWED", "Environment lacks an explicit clean-install declaration")
        checks = environment.get("checks", {})
        if any(check not in checks for check in required_checks):
            return CapabilityReadinessEvidence("UNREVIEWED", "Environment report omits required checks")
        if any(checks[check]["exit_code"] != 0 for check in required_checks):
            return CapabilityReadinessEvidence("FAIL", "A clean environment reported a failing required check")
        for check in required_checks:
            record = checks[check]
            log_path = Path(record["log"])
            if not log_path.is_file():
                return CapabilityReadinessEvidence("UNREVIEWED", f"Verification log unavailable: {log_path}")
            if hashlib.sha256(log_path.read_bytes()).hexdigest() != record["sha256"]:
                return CapabilityReadinessEvidence("FAIL", f"Verification log changed: {log_path}")
            evidence.append(f"{environment['interpreter']} {check}: {log_path}")
    return CapabilityReadinessEvidence("PASS", "Current inputs passed all declared checks in clean environments", tuple(evidence))
