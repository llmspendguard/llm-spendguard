"""Regenerate the architectural complexity baseline for the running Python minor."""

import argparse
import json
from pathlib import Path

from spendguard.analyze.assurance.architectural_fitness import (
    ARCHITECTURAL_COMPLEXITY_REVIEW_DIRECTORY,
    ARCHITECTURAL_COMPLEXITY_REVIEW_KEY_PREFIX,
    ARCHITECTURAL_FACT_RELATIVE_ROOT,
    ARCHITECTURAL_PACKAGE_RELATIVE_ROOT,
    load_architectural_fitness_baseline,
    regenerate_architectural_complexity_baseline,
    verify_architectural_review_transactions,
    write_architectural_complexity_review,
)


def parse_architectural_regeneration_arguments():
    """Collect the required human review narrative for a measured regeneration."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--justification", required=True)
    parser.add_argument("--justification-key", required=True)
    parser.add_argument("--reconcile-review")
    parser.add_argument("--reconcile-source")
    parser.add_argument("--reconcile-files", type=Path)
    return parser.parse_args()


def reconcile_architectural_review_fork(root, review_key, source, justification, justification_key):
    """Record a bridge between independently reviewed facts from a common base."""
    if (not justification.strip() or not justification_key.startswith(ARCHITECTURAL_COMPLEXITY_REVIEW_KEY_PREFIX)
            or justification_key == ARCHITECTURAL_COMPLEXITY_REVIEW_KEY_PREFIX or Path(justification_key).name != justification_key):
        raise ValueError("A justification and unique reviewed_ key are required")
    settings = load_architectural_fitness_baseline(root, allow_incomplete=True)
    reviews = root / ARCHITECTURAL_FACT_RELATIVE_ROOT / ARCHITECTURAL_COMPLEXITY_REVIEW_DIRECTORY
    transactions = [(path, json.loads(path.read_text())) for path in sorted(reviews.glob("*.json"))]
    selected = next(value for path, value in transactions if path.stem == review_key)
    minor = selected["minor"]
    previous = selected["records"][source]
    current = settings["complexity"]["interpreters"][minor]["files"][source]
    if previous["new"] == current or not any(
        item["minor"] == minor and source in item["records"]
        and item["records"][source]["old"] == previous["old"]
        and item["records"][source]["new"] == current
        for _, item in transactions
    ):
        raise ValueError("Reviews do not establish two divergent facts from the same base")
    path = reviews / (justification_key + ".json")
    if path.exists() or justification_key in settings["complexity"]:
        raise ValueError(f"Review key already exists: {justification_key}")
    bridge = {"justification": justification, "minor": minor,
              "records": {source: {"old": previous["new"], "new": current}}}
    verify_architectural_review_transactions(settings["complexity"], transactions + [(path, bridge)])
    write_architectural_complexity_review(root / ARCHITECTURAL_PACKAGE_RELATIVE_ROOT, path, bridge)
    return bridge


def main():
    arguments = parse_architectural_regeneration_arguments()
    repository_root = Path(__file__).resolve().parents[2]
    if arguments.reconcile_review:
        if not arguments.reconcile_source or arguments.reconcile_files:
            raise ValueError("Review reconciliation requires a source and no file list")
        reconcile_architectural_review_fork(repository_root, arguments.reconcile_review, arguments.reconcile_source,
                                            arguments.justification, arguments.justification_key)
        print(f"Reconciled reviewed fork for {arguments.reconcile_source}")
        return 0
    regeneration = regenerate_architectural_complexity_baseline(
        repository_root,
        justification=arguments.justification,
        justification_key=arguments.justification_key,
        reconcile_source=Path(arguments.reconcile_source) if arguments.reconcile_source else None,
        reconcile_files=(arguments.reconcile_files.read_text().splitlines()
                         if arguments.reconcile_files else None),
    )
    if regeneration["updated_files"]:
        print(
            f"Python complexity regressions recorded under {regeneration['justification_key']}: "
            f"{', '.join(regeneration['updated_files'])}; extremes {regeneration['measured_extremes']}"
        )
    else:
        print("Python complexity baseline: nothing to update")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
