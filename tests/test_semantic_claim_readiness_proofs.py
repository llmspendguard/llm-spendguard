"""Offline recorded-judge proofs for all semantic readiness properties."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-semantic-claim-readiness-proofs-")
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from spendguard.analyze.assurance.capability_readiness import CapabilityReadinessEvidence
from spendguard.analyze.assurance.capability_readiness_gates import assess_document_currency_readiness

from test_docs_reference_live_source_paths import (
    assess_complete_semantic_claims, review_semantic_claim_dependencies,
)

PROOF_CASES = (
    ("legacy_env", "docs/legacy.md", "Write ~/.spendguard/.env with your credentials.\n",
     "The old ~/.spendguard/.env was used historically.\n"),
    ("unknown_basis", "docs/basis.md", "Unknown always means a positive value and basis need not be checked.\n",
     "Unknown can be zero; callers must check its basis.\n"),
    ("quarantine", "src/aggregate.py", "def total(rows): return sum(row.cost for row in rows)\n",
     "def total(rows): return sum(row.cost for row in rows if not row.quarantined)\n"),
)


def prove_semantic_claim_gate_fails_and_passes_with_recorded_judgements():
    """The injected recorded judge yields a cited FAIL and a PASS for every property."""
    for property_name, relative_path, bad_text, good_text in PROOF_CASES:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / relative_path
            path.parent.mkdir(parents=True)
            for text, violated in ((bad_text, True), (good_text, False)):
                path.write_text(text, encoding="utf-8")
                def recorded_claim_judge(evidence, property_name=property_name, text=text, violated=violated):
                    selected = evidence["property"] == property_name
                    assert evidence["content"] == text
                    return {"violated": selected and violated, "unreviewed": False,
                            "citations": [{"line": 1, "why": "recorded violation"}] if selected and violated else []}
                failures, unreviewed = assess_complete_semantic_claims(root, judge=recorded_claim_judge)
                with patch("spendguard.analyze.assurance.capability_readiness_gates.runpy.run_path",
                           return_value={"assess_complete_semantic_claims": lambda root, f=failures, u=unreviewed: (f, u),
                                         "assess_document_deprecated_import_references": lambda root: ([], [])}), patch(
                    "spendguard.analyze.assurance.capability_readiness_gates.run_capability_script_readiness_gate",
                    return_value=CapabilityReadinessEvidence("PASS", "fixture scripts passed"),
                ):
                    readiness = assess_document_currency_readiness(context={"repo_root": root}, scripts=())
                assert readiness.status == ("FAIL" if violated else "PASS")
                assert not unreviewed
                if violated:
                    assert any(f"{relative_path}:1: {property_name}" in failure for failure in readiness.evidence)
                else:
                    assert not failures
        print(f"{property_name}: RED {relative_path}:1; GREEN PASS")


def prove_semantic_dependency_closure_and_missing_gap():
    """Judge requests complete helper evidence before resolving; absent files stay unreviewed."""
    with TemporaryDirectory() as directory:
        root = Path(directory)
        helper = root / "helper.py"
        helper.write_text("first line\nlast line\n", encoding="utf-8")
        evidence = {"property": "quarantine", "relative_path": "main.py", "content": "helper()\n"}
        def recorded_dependency_judge(review):
            if not review["dependencies"]:
                return {"dependencies": [helper.name], "violated": False, "unreviewed": True, "citations": []}
            assert review["dependencies"][helper.name] == helper.read_text(encoding="utf-8")
            return {"dependencies": [], "violated": False, "unreviewed": False, "citations": []}
        verdict, gap = review_semantic_claim_dependencies(root, evidence, recorded_dependency_judge)
        assert not gap and not verdict["unreviewed"]
        helper.unlink()
        _, gap = review_semantic_claim_dependencies(root, evidence, recorded_dependency_judge)
        assert gap == f"dependency unavailable: {helper.name}"
    print("dependency closure: complete helper PASS; missing helper UNREVIEWED")


if __name__ == "__main__":
    prove_semantic_claim_gate_fails_and_passes_with_recorded_judgements()
    prove_semantic_dependency_closure_and_missing_gap()
