#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-or-later
set -euo pipefail

# Compare deploy/self-hosting-scylladb with upstream's fluxerd catalog.
#
# Upstream no longer ships a multi-container compose stack. The environment
# its single container gives each child process (catalog.go) is the reference
# for our compose services. See env_drift.py for what is compared.
# Requires: docker (compose v2), python3.
#
# Usage: ./scripts/fork/env-drift/check.sh

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$HERE/../../.." && pwd)"
DEPLOY="$REPO_ROOT/deploy/self-hosting-scylladb"
NATIVE="$REPO_ROOT/fluxer_native/internal"

docker compose -f "$DEPLOY/docker-compose.yml" --env-file "$DEPLOY/.env.example" \
  config --no-interpolate --format json |
  python3 "$HERE/env_drift.py" \
    --catalog "$NATIVE/children/catalog.go" \
    --spec-dir "$NATIVE/spec" \
    --compose-file "$DEPLOY/docker-compose.yml" \
    --env-example "$DEPLOY/.env.example" \
    --allow "$HERE/allow.txt"
