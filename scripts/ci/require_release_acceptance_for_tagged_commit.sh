#!/usr/bin/env bash
# Refuse to publish unless the tag's message carries a green acceptance record for this exact commit and the wheel
# just built from it. The built wheel itself makes the decision, so the published code judges its own promises.
set -euo pipefail

wheels=(dist/*.whl)
if [ "${#wheels[@]}" -ne 1 ] || [ ! -f "${wheels[0]}" ]; then
  echo "::error::expected one built wheel in dist"
  exit 1
fi

# A tag checkout can hold only the commit behind an annotated tag, so read the tag object itself.
git fetch --force --depth 1 origin "refs/tags/${GITHUB_REF_NAME}:refs/tags/${GITHUB_REF_NAME}"
if [ "$(git rev-parse "refs/tags/${GITHUB_REF_NAME}^{commit}")" != "$GITHUB_SHA" ]; then
  echo "::error::tag ${GITHUB_REF_NAME} no longer names commit ${GITHUB_SHA}"
  exit 1
fi
tag_message="$(mktemp)"
gate_environment="$(mktemp -d)"
trap 'rm -f "$tag_message"; rm -rf "$gate_environment"' EXIT
git for-each-ref --format='%(contents)' "refs/tags/${GITHUB_REF_NAME}" > "$tag_message"

python -m venv "$gate_environment"
gate_python="$gate_environment/bin/python"
"$gate_python" -m pip install --disable-pip-version-check --no-input --no-index --no-deps "${wheels[0]}"
tag_created_at="$(git for-each-ref --format='%(taggerdate:iso-strict)' "refs/tags/${GITHUB_REF_NAME}")"
if ! "$gate_python" -I - "$GITHUB_SHA" "${wheels[0]}" "$tag_message" "$tag_created_at" <<'PY'
import sys
from spendguard.platform.distribution import render_release_acceptance, verify_acceptance_attestation

report = verify_acceptance_attestation(sys.argv[3], sys.argv[2], sys.argv[1], sys.argv[4])
print(render_release_acceptance(report))
raise SystemExit(report["exit_code"])
PY
then
  echo "::error::release acceptance is not green for ${GITHUB_SHA} and this wheel; the promises above are why"
  exit 1
fi
