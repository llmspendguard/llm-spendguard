#!/usr/bin/env bash
set -euo pipefail

# Independently follow same-tree references back to complete successful CI.
exec python -m scripts.ci.ci_tree_evidence publish
