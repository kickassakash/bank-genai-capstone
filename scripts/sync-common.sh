#!/usr/bin/env bash
# Copy the canonical shared helpers (libs/common/common) into every service as app/common.
# Each service builds from its own folder, so it carries its own copy (no cross-service imports).
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
for svc in "$ROOT"/services/*/; do
  [ -d "$svc/app" ] || continue
  rm -rf "$svc/app/common"
  cp -r "$ROOT/libs/common/common" "$svc/app/common"
  find "$svc/app/common" -name "__pycache__" -prune -exec rm -rf {} +
  echo "synced common -> ${svc#$ROOT/}app/common"
done
