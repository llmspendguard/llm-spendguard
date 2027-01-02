#!/usr/bin/env bash
set -euo pipefail

# Independently follow same-tree references back to complete successful CI.
python scripts/ci/ci_tree_evidence.py publish
