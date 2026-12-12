"""A missing lane must not conceal a separate documentation failure."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-document-readiness-failure-precedence-")
from pathlib import Path
from unittest.mock import patch

from spendguard.analyze.assurance import capability_readiness_gates as readiness_gates
from spendguard.analyze.assurance.capability_readiness import CapabilityReadinessEvidence


def prove_document_readiness_failure_precedes_unreviewed():
    marker = readiness_gates.DOCS_DEPRECATED_IMPORT_UNREVIEWED_MARKER
    for status in ("FAIL", "PASS"):
        evidence = CapabilityReadinessEvidence(status, "fixture", (marker,))
        with patch.object(readiness_gates, "run_capability_script_readiness_gate", return_value=evidence), patch(
                "spendguard.analyze.assurance.capability_readiness_gates.runpy.run_path",
                return_value={"assess_complete_semantic_claims": lambda root: ([], []),
                              "assess_document_deprecated_import_references": lambda root: ([], [{"relative_path": "fixture", "line_number": 1}])}):
            result = readiness_gates.assess_document_currency_readiness(context={"repo_root": Path.cwd()}, scripts=[])
        assert result.status == ("FAIL" if status == "FAIL" else "UNREVIEWED")


if __name__ == "__main__":
    prove_document_readiness_failure_precedes_unreviewed()
    print("PASS document readiness failure precedence")
