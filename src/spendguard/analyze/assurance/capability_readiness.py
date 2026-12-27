"""Fail-closed readiness assessment; absence of evidence is never success.

The manifest is the versioned declaration rendered into docs/READINESS.md.
Gate implementations return evidence, not a truthy placeholder or inferred pass.

Release acceptance promises and their record verdicts share this declaration.
Wheel building and vendor operations belong to the distribution owner.
"""
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from importlib import import_module
from importlib.util import find_spec
from importlib.resources import files
import json
import subprocess
import sys

from pathlib import Path
from typing import Any, Literal

READINESS_MANIFEST_RESOURCE = "capability_readiness_manifest.json"
ACCEPTANCE_PASSED = "passed"
ACCEPTANCE_FAILED = "failed"
ACCEPTANCE_NOT_EVALUATED = "not_evaluated"
ACCEPTANCE_STATUSES = (ACCEPTANCE_PASSED, ACCEPTANCE_FAILED, ACCEPTANCE_NOT_EVALUATED)
ACCEPTANCE_NO_RESULT = "no_result"
READINESS_SUCCESS_EXIT = 0
READINESS_INCOMPLETE_EXIT = 1
READINESS_REPORT_STATES = ("PASS", "FAIL", "UNREVIEWED")

# Release evidence is merged across independent measurements of one commit and
# wheel. A prior pass remains usable only until the tag's creation time exceeds
# the declared age limit. Checking against publication time would make a slow
# publish invalidate a fully measured release after its tag was already cut.
# A row that was never measured has no timestamp that can be inferred safely.
# Waivers attach to exact rows, so an outage on one vendor or Python edge does
# not silently excuse another edge. The public tag carries only the reason code;
# the operator and diagnostic details remain in the local record.

@dataclass(frozen=True)
class CapabilityReadinessEvidence:
    status: Literal["PASS", "FAIL", "UNREVIEWED"]
    detail: str
    evidence: tuple[str, ...] = ()


@dataclass(frozen=True)
class CapabilityReadinessItem:
    id: str
    description: str
    gate: str | None
    arguments: dict[str, Any]
    reason: str
    standard: str | None = None
    section: str | None = None


@dataclass(frozen=True)
class CapabilityReadinessOutcome:
    id: str
    description: str
    status: Literal["PASS", "FAIL", "UNREVIEWED"]
    detail: str
    evidence: tuple[str, ...]


def acceptance_waiver_names(record, row_ids, reasons):
    """Return declared row waivers and whether any waiver was malformed."""
    waivers = record.get("waivers", ())
    valid = [waiver for waiver in waivers if isinstance(waiver, dict)
             and waiver.get("name") in row_ids and waiver.get("reason") in reasons]
    return {waiver["name"] for waiver in valid}, len(valid) != len(waivers)


def acceptance_row_status_at_time(result, reference, maximum_age):
    """A measured row expires against the annotated tag's creation time."""
    state = result.get("state")
    if state not in ACCEPTANCE_STATUSES:
        return ACCEPTANCE_NO_RESULT
    try:
        measured = datetime.fromisoformat(result["measured_at"])
        age = (reference - measured).total_seconds()
    except (KeyError, TypeError, ValueError):
        return ACCEPTANCE_NOT_EVALUATED
    return state if measured.tzinfo is not None and 0 <= age <= maximum_age else ACCEPTANCE_NOT_EVALUATED


def acceptance_release_identity_gaps(record, commit, wheel_content_sha256):
    """A row waiver cannot turn a different commit or wheel into this release."""
    return [{"name": label, "state": f"record is for {record.get(field) or 'nothing'}, not {expected}"}
            for label, field, expected in (("commit", "commit", commit),
                                           ("wheel", "wheel_content_sha256", wheel_content_sha256))
            if not expected or record.get(field) != expected]


def judge_release_acceptance(record, *, commit, wheel_content_sha256, phase, rows, as_of=None):
    """Decide whether one recorded phase accepts the exact release artifact.

    ``rows`` is the complete declared route matrix, supplied by the release
    owner. Keeping the matrix explicit makes this judgement independent of
    wheel building, vendor calls, and the host that wrote the record.

    A failed or missing row is a named gap unless a written waiver names that
    row. A waiver never repairs a commit or wheel mismatch.
    Rows with unknown states count as missing results, so a partially written
    record cannot accidentally become green. The caller can display all gaps
    together; one broken route does not hide the other routes' outcomes.
    """
    from spendguard.store.configuration import declared_setting_entries, declared_setting_value

    record = record or {}
    declared_setting_entries()
    maximum_age = int(declared_setting_value("release_acceptance", "max_row_age_seconds"))
    if maximum_age < 0:
        raise ValueError("release acceptance maximum row age must be nonnegative")
    policy = json.loads(files("spendguard").joinpath(READINESS_MANIFEST_RESOURCE).read_text(encoding="utf-8"))["acceptance_policy"]
    reference = datetime.fromisoformat(as_of) if isinstance(as_of, str) else as_of or datetime.now(timezone.utc)
    if reference.tzinfo is None:
        raise ValueError("release acceptance reference time needs a timezone")
    results = record.get("results", {})
    waived, invalid_waiver = acceptance_waiver_names(record, {row["id"] for row in rows}, policy["waiver_reasons"])
    gaps = acceptance_release_identity_gaps(record, commit, wheel_content_sha256)
    if invalid_waiver:
        gaps.append({"name": "waiver", "state": "undeclared row or reason"})
    counts = dict.fromkeys((*ACCEPTANCE_STATUSES, ACCEPTANCE_NO_RESULT, "waived"), 0)
    for row in rows:
        result = results.get(row["id"], {})
        status = acceptance_row_status_at_time(result, reference, maximum_age)
        counts[status] += 1
        if status == ACCEPTANCE_PASSED:
            continue
        if row["id"] in waived:
            counts["waived"] += 1
        else:
            gaps.append({"name": row["id"], "state": status,
                         "detail": "missing or expired measurement time" if status == ACCEPTANCE_NOT_EVALUATED and result.get("state") == ACCEPTANCE_PASSED else result.get("detail", "")})
    if not rows:
        gaps.append({"name": phase, "state": "no promise is declared"})
    return {"phase": phase, "accepted": not gaps, "gaps": gaps, "counts": counts, "expected": len(rows),
            "evaluated": counts[ACCEPTANCE_PASSED] + counts[ACCEPTANCE_FAILED]}


def render_acceptance_definition():
    """Render the release procedure from the packaged promise declaration.

    The readiness checklist and the release runner read the same manifest.
    These instructions name the separate estimate and confirmed execution
    steps because a documentation render must never start vendor traffic.
    """
    lines = ["## Release acceptance", "",
             "A release needs a green acceptance record for its exact commit and wheel. The run installs the built wheel in",
             "fresh environments and measures each promise below against real vendors. A promise that could not run is",
             "`not_evaluated`, which is not green. Only a waiver by name, with a reason and a person, stands in for a pass.",
             "The estimate marks missing keys, protected plan lanes, and unserved models before any call.",
             "Failed replies are kept whole in the local private record folder with a path and SHA-256 digest.",
             "A row's reserved metered budget and measured billing are recorded separately; unknown billing stays unknown.",
             "The long-call request uses the route's recorded pace and a declared margin while retaining the 300-second minimum.",
             "The publish workflow refuses a tag whose message carries no matching record.",
             "A person who can push a release tag can also edit the workflow; forgery by that person is outside this gate's scope.", "",
             "1. `python scripts/ci/run_release_acceptance.py --commit <sha>` prints calls, separate estimated metered billing",
             "   and plan value, and estimated time; it spends nothing.",
             "2. Add `--confirm --max-metered-usd <budget>` to build the wheel, run pending `before_publish` rows and write the record and tag message.",
             "3. `git tag -a v<version> <sha> -F <tag message file>`; the file path is printed by step 2.",
             "4. After deploy, `python scripts/ci/run_release_acceptance.py --commit <sha> --phase after_deploy --confirm` records the rollout.",
             "   Until it is green, `spendguard release` reports the release as not accepted.", "",
             "A named waiver: `--waive <row> --waiver-reason <declared reason> --waived-by <name>`. Only the row and reason code are public.", ""]
    declaration = json.loads(files("spendguard").joinpath(READINESS_MANIFEST_RESOURCE).read_text(encoding="utf-8"))
    for promise in declaration["acceptance_promises"]:
        routes = ", ".join(f"{row['route_kind']} on {' and '.join(row['pythons'])} Python" for row in promise["rows"])
        lines.extend([f"- **{promise['id']}** (`{promise['phase']}`) — {promise['promise']}", f"  Rows: {routes}. Measured by `{promise['performer']}`."])
        if promise.get("requires"):
            lines.append(f"  Needs {promise['requires']['capability']} (`{promise['requires']['reference']}`); not evaluated where that is absent.")
        lines.append("")
    return lines


def load_capability_readiness_manifest():
    """Load the packaged declaration; a malformed manifest is a readiness failure."""
    declaration = json.loads(files("spendguard").joinpath(READINESS_MANIFEST_RESOURCE).read_text(encoding="utf-8"))
    items = tuple(CapabilityReadinessItem(
        id=item["id"], description=item["description"], gate=item.get("gate"),
        arguments=item.get("arguments", {}), reason=item.get("reason", ""),
        standard=item.get("standard"),
        section=item.get("section"),
    ) for item in declaration["items"])
    if len({item.id for item in items}) != len(items):
        raise ValueError("Duplicate readiness item identifiers")
    if not items:
        raise ValueError("An empty readiness manifest cannot establish readiness")
    return declaration["revision"], items


def collect_readiness_provenance(repo_root):
    """Identify the checkout and interpreter that supplied the assessment."""
    root = Path(repo_root).expanduser().resolve()
    provenance = {"repo_root": str(root), "commit": None, "dirty": None,
                  "executable": sys.executable, "python_version": sys.version,
                  "spendguard_file": str(Path(find_spec("spendguard").origin).resolve())}
    try:
        provenance["commit"] = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=root, text=True, stderr=subprocess.PIPE).strip()
        provenance["dirty"] = bool(subprocess.check_output(
            ["git", "status", "--porcelain"], cwd=root, text=True, stderr=subprocess.PIPE).strip())
    except (OSError, subprocess.CalledProcessError) as error:
        provenance["git_error"] = str(error)
    return provenance


def readiness_provenance_outcome(provenance, expect_commit):
    """Fail closed when code or revision does not match the assessed checkout."""
    if expect_commit is not None and provenance["commit"] is not None and provenance["commit"] != expect_commit:
        return CapabilityReadinessOutcome("provenance", "Assessment provenance", "FAIL",
                                          f"Expected commit {expect_commit}; found {provenance['commit']}.", ())
    source = Path(provenance["repo_root"]) / "src"
    if not Path(provenance["spendguard_file"]).is_relative_to(source):
        return CapabilityReadinessOutcome("provenance", "Assessment provenance", "UNREVIEWED",
                                          "Imported spendguard is outside the assessed repository src.", ())
    if provenance["commit"] is None:
        return CapabilityReadinessOutcome("provenance", "Assessment provenance", "UNREVIEWED",
                                          f"Git provenance unavailable: {provenance.get('git_error')}", ())
    return None


def evaluate_readiness_manifest_item(item, context):
    """Run and validate one declared readiness gate."""
    if item.gate is None:
        result = CapabilityReadinessEvidence("UNREVIEWED", item.reason or "No gate has been reviewed.")
    else:
        try:
            module_name, function_name = item.gate.split(":", 1)
            gate_function = getattr(import_module(module_name), function_name)
            result = gate_function(context=context, **item.arguments)
            if not isinstance(result, CapabilityReadinessEvidence):
                raise TypeError("Readiness gates must return typed evidence")
            if result.status not in READINESS_REPORT_STATES:
                raise ValueError(f"Invalid readiness status: {result.status}")
            if result.status == "PASS" and not result.evidence:
                raise ValueError("PASS requires explicit gate evidence")
        except (ImportError, FileNotFoundError) as error:
            result = CapabilityReadinessEvidence("UNREVIEWED", f"Gate unavailable: {type(error).__name__}: {error}")
        except Exception as error:
            result = CapabilityReadinessEvidence("FAIL", f"Gate failed: {type(error).__name__}: {error}")
    return result


def assess_capability_readiness(*, repo_root=None, environment_report=None, expect_commit=None, gate_filter=None):
    """Run every declared gate; unavailable evidence remains explicitly UNREVIEWED."""
    revision, items = load_capability_readiness_manifest()
    selected_gates = None if gate_filter is None else frozenset(gate_filter)
    if selected_gates is not None:
        unknown_gates = selected_gates - {item.id for item in items}
        if unknown_gates:
            raise ValueError(f"Unknown readiness gate ids: {', '.join(sorted(unknown_gates))}")
    context = {
        "repo_root": Path.cwd() if repo_root is None else Path(repo_root),
        "environment_report": environment_report,
    }
    provenance = collect_readiness_provenance(context["repo_root"])
    provenance_outcome = readiness_provenance_outcome(provenance, expect_commit)
    outcomes = [provenance_outcome] if provenance_outcome else []
    for item in items:
        if selected_gates is not None and item.id not in selected_gates:
            continue
        result = evaluate_readiness_manifest_item(item, context)
        outcomes.append(CapabilityReadinessOutcome(item.id, item.description, result.status, result.detail, result.evidence))
    covered = sum(outcome.status != "UNREVIEWED" for outcome in outcomes)
    passed = sum(outcome.status == "PASS" for outcome in outcomes)
    report = {
        "provenance": provenance,
        "revision": revision,
        "coverage": {"covered": covered, "total": len(items) + bool(provenance_outcome), "passed": passed},
        "ready": selected_gates is None and passed == len(outcomes),
        "items": [asdict(outcome) for outcome in outcomes],
    }
    if selected_gates is not None:
        report["gate_filter"] = sorted(selected_gates)
        report["partial"] = True
    return report


def render_capability_readiness_report(report):
    """Render each result and the two distinct counts: coverage and passing gates."""
    lines = [f"Provenance {key}: {value}" for key, value in report["provenance"].items()]
    lines.append(f"Readiness revision {report['revision']}")
    for item in report["items"]:
        lines.append(f"{item['status']} {item['id']}: {item['detail']}")
    coverage = report["coverage"]
    lines.append(f"Coverage {coverage['covered']}/{coverage['total']}; passing {coverage['passed']}/{coverage['total']}")
    if report.get("partial"):
        lines.append(f"Partial gate run; filter: {', '.join(report['gate_filter'])}")
    return "\n".join(lines)


def capability_selfcheck_exit_code(report, tolerate_unreviewed=()):
    """Return success only when every outcome passes or is explicitly tolerated UNREVIEWED."""
    tolerated_identifiers = frozenset(tolerate_unreviewed) - {"provenance"}
    acceptable_states = (
        item["status"] == "PASS"
        or (item["status"] == "UNREVIEWED" and item["id"] in tolerated_identifiers)
        for item in report["items"]
    )
    return READINESS_SUCCESS_EXIT if all(acceptable_states) else READINESS_INCOMPLETE_EXIT


def render_capability_readiness_definition():
    """Derive the versioned readiness checklist directly from its manifest."""
    revision, items = load_capability_readiness_manifest()
    lines = ["# Readiness", "", f"Definition revision: {revision}", "",
             "Square means every checklist item has a reviewed deterministic gate and every gate passes.",
             "`spendguard selfcheck` runs each gate and exits nonzero for FAIL or UNREVIEWED.",
             "Coverage counts PASS and FAIL items with reviewed gates; UNREVIEWED counts as neither coverage nor success.",
             "A supplied clean-environment report must match the current input fingerprint and its complete verification logs.",
             "", "## Project invariants", ""]
    for item in items:
        if item.standard is not None or item.section is not None:
            continue
        lines.extend([f"- [ ] **{item.id}** — {item.description}",
                      f"  Gate: `{item.gate}`; inputs: `{json.dumps(item.arguments, sort_keys=True)}`.", ""])
    lines.extend(["## External standards — reviewed offline subsets", "",
                  "PASS covers the declared offline subset, not certification or an external badge. Reviewed N/A checks remain tracked below.", ""])
    for item in items:
        if item.standard is not None:
            lines.extend([f"- [ ] [{item.description}]({item.standard}) — {item.reason}",
                          f"  Gate: `{item.gate}`."])
            for check in item.arguments.get("reviews", []):
                lines.append(f"  - **{check['id']}** ({check['disposition']}): {check['reason']} Tracking: {check['tracking']}.")
            lines.append("")
    lines.extend(["## Architectural & code quality", "",
                  "Objective offline fitness functions enforce the recorded scope and measured ratchets. Reviewed exclusions are tracked explicitly.", ""])
    for item in items:
        if item.section != "architecture":
            continue
        lines.extend([f"- [ ] **{item.id}** — {item.description}",
                      f"  Gate: `{item.gate}`; inputs: `{json.dumps(item.arguments, sort_keys=True)}`.",
                      f"  Review: {item.reason}", ""])
    lines.extend(render_acceptance_definition())
    return "\n".join(lines).rstrip("\n") + "\n"


def run_capability_selfcheck(*, repo_root=None, environment_report=None, json_output=False, tolerate_unreviewed=(), expect_commit=None, gate_filter=None):
    """Print readiness; explicit named UNREVIEWED tolerances affect only the process exit."""
    try:
        report = assess_capability_readiness(repo_root=repo_root, environment_report=environment_report,
                                             expect_commit=expect_commit, gate_filter=gate_filter)
    except Exception as error:
        report = {
            "provenance": collect_readiness_provenance(repo_root or Path.cwd()),
            "revision": None, "coverage": {"covered": 0, "total": None, "passed": 0},
            "ready": False,
            "items": [{"id": "manifest", "description": "Readiness manifest", "status": "FAIL", "detail": f"{type(error).__name__}: {error}", "evidence": []}],
        }
    print(json.dumps(report, indent=2) if json_output else render_capability_readiness_report(report))
    return capability_selfcheck_exit_code(report, tolerate_unreviewed)
