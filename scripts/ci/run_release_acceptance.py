"""Estimate, measure, or verify the declared release promises from a gated interpreter."""

import spendguard

spendguard.require()

import argparse

from spendguard.platform.release import run_release_acceptance_cli
from spendguard.platform.distribution import RELEASE_ACCEPTANCE_AFTER_DEPLOY, RELEASE_ACCEPTANCE_BEFORE_PUBLISH


DEFAULT_RELEASE_ACCEPTANCE_COMMIT = "HEAD"


def run_release_acceptance_script(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--commit", default=DEFAULT_RELEASE_ACCEPTANCE_COMMIT)
    parser.add_argument("--wheel")
    parser.add_argument("--phase", choices=(RELEASE_ACCEPTANCE_BEFORE_PUBLISH, RELEASE_ACCEPTANCE_AFTER_DEPLOY),
                        default=RELEASE_ACCEPTANCE_BEFORE_PUBLISH)
    parser.add_argument("--promise", action="append")
    parser.add_argument("--row", action="append")
    parser.add_argument("--confirm", action="store_true")
    parser.add_argument("--max-metered-usd", type=float)
    parser.add_argument("--copy-to")
    parser.add_argument("--waive", action="append")
    parser.add_argument("--waiver-reason")
    parser.add_argument("--waived-by")
    parser.add_argument("--tag-message")
    parser.add_argument("--tag-created-at")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    return run_release_acceptance_cli(commit=args.commit, wheel=args.wheel, phase=args.phase,
                                      promise=args.promise, row=args.row, confirm=args.confirm,
                                      max_metered_usd=args.max_metered_usd, copy_to=args.copy_to,
                                      waive=args.waive, waiver_reason=args.waiver_reason,
                                      waived_by=args.waived_by, tag_message=args.tag_message,
                                      tag_created_at=args.tag_created_at,
                                      json_output=args.json)


if __name__ == "__main__":
    raise SystemExit(run_release_acceptance_script())
