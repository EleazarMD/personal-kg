#!/bin/bash
# PCG Daily Consolidation (Dreaming) — runs at 6am UTC
# Iterates over all known users, running consolidation per-user in their own graph.
#
# Fixed 2026-12-06:
#   - loop variable renamed from UID (bash readonly) — the script had never
#     successfully entered the loop since the multi-user rewrite
#   - resolves Infisical universal-auth token so per-user Neo4j credentials
#     resolve (same pattern as start-personal-kg.sh)
#   - per-user store routing: each user's consolidation runs against their
#     own Neo4j instance via get_consolidation_service(user_id)
set -uo pipefail

WORKDIR="/home/eleazar/Projects/AIHomelab/services/personal-kg/services/personal-kg"
cd "$WORKDIR" || exit 1
source venv/bin/activate

# Resolve Infisical universal-auth token so per-user Neo4j credentials resolve.
CREDS="${INFISICAL_CREDS_FILE:-/home/eleazar/.config/infisical/kids-cig.env}"
SITE_URL="${INFISICAL_SITE_URL:-http://127.0.0.1:8791}"
if [[ -r "$CREDS" ]] && command -v infisical >/dev/null; then
  set -a
  source "$CREDS"
  set +a
  TOKEN=$(infisical login --method=universal-auth \
    --client-id="${INFISICAL_UNIVERSAL_AUTH_CLIENT_ID:-}" \
    --client-secret="${INFISICAL_UNIVERSAL_AUTH_CLIENT_SECRET:-}" \
    --domain="$SITE_URL" --silent --plain 2>/dev/null || true)
  if [[ -n "$TOKEN" ]]; then
    export INFISICAL_TOKEN="$TOKEN"
  fi
fi

LOG=/home/eleazar/Projects/AIHomelab/services/personal-kg/logs/consolidation.log

# Known users (from _USER_BOLT_URIS in pic_routes.py)
PCG_USER_IDS=(
  "dfd9379f-a9cd-4241-99e7-140f5e89e3cd"  # Eleazar
  "096f1fe3-16b3-4642-a1d9-2a11bf3843dd"  # Claudia
)

FAILURES=0
for PCG_UID in "${PCG_USER_IDS[@]}"; do
  PCG_TARGET_USER="$PCG_UID" python3 - <<'PYEOF' >> "$LOG" 2>&1
import asyncio
import os
from consolidation import get_consolidation_service

uid = os.environ["PCG_TARGET_USER"]
try:
    result = asyncio.run(
        get_consolidation_service(uid).run(lookback_hours=24, user_id=uid)
    )
    print(
        f"Consolidation [{uid[:8]}]: "
        f"{result.get('observations_gathered', 0)} obs -> "
        f"{result.get('insights_created', 0)} insights, "
        f"{result.get('promotions', 0)} promotions, "
        f"{result.get('decayed', 0)} decayed, "
        f"errors={len(result.get('errors', []))}"
    )
except Exception as e:
    print(f"Consolidation [{uid[:8]}]: FAILED {type(e).__name__}: {e}")
    raise SystemExit(1)
PYEOF
  if [[ $? -ne 0 ]]; then
    FAILURES=$((FAILURES + 1))
  fi
done

exit $FAILURES
