"""Render the home reclamation command report."""
from collections import Counter


def render_reclaim_cli_report(report, apply, json_output, verbose):
    """Render removal counts, reasons and detailed reclaim results."""
    import json
    import sys

    if json_output:
        print(json.dumps(report, sort_keys=True))
    else:
        categories = report["categories"].values()
        removed = sum(item["deleted"] for item in categories)
        reasons: Counter[str] = Counter()
        for item in categories:
            reasons.update(item["reasons"])
        unknown = sum(item["could_not_evaluate"] for item in categories)
        print(f"removed {removed} item(s), allocated bytes of removed files {report['allocated_bytes_of_removed_files']}; "
              f"refused {sum(reasons.values())} {dict(reasons)}; could not evaluate {unknown}; "
              f"already removed by its owner {len(report.get('already_removed', []))}")
        mode = "APPLY" if apply else "DRY-RUN"
        print(f"spendguard reclaim {mode} (home artifacts only; ledger VACUUM is scripts/ops/ledger_reclaim.py)")
        for category, result in report["categories"].items():
            print(f"{category}: held {result['held_bytes']} bytes; eligible estimate {result['eligible_bytes']} bytes; "
                  f"refused {result['refused_bytes']} bytes; could not evaluate {result['could_not_evaluate']}; "
                  f"abandoned {result.get('abandoned', 0)}")
            for item in result.get('abandoned_items', []):
                print(f"  {item['reason']}: {item['path']}")
            for reason, count in result["reasons"].items():
                print(f"  {reason}: {count}")
        print(f"total: {report['total_count']} item(s), eligible estimate {report['total_bytes']} bytes; "
              f"allocated bytes of removed files {report['allocated_bytes_of_removed_files']}; "
              f"filesystem free space change {report['filesystem_free_space_change_bytes']} bytes")
        for category, count in report.get('unreviewed', {}).items():
            print(f"UNREVIEWED {category}: {count if count is not None else 'unknown'}")
        if report['free_space_discrepancy']:
            print("Allocated bytes of removed files and observed free-space change differ beyond the configured tolerance.")
        for path in report['registrations_pruned']:
            print(f"registration pruned: {path}")
        for refusal in report["refusals"]:
            print(f"REFUSED {refusal['path']}: {refusal['reason']}")
        for item in report.get('already_removed', []):
            print(f"ALREADY REMOVED {item['path']}: {item['reason']}")
    for failure in report["failures"]:
        print(f"FAILED {failure['path']}: {failure['reason']}", file=sys.stderr)
