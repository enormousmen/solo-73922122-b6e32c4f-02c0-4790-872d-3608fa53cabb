#!/usr/bin/env bash
# End-to-end drill against a running instance (docker compose up -d).
#
#   ./examples/drill.sh [BASE_URL]
#
# Walks through: a ConfigMap shared by two Jobs, a finalizer that holds
# cleanup, the blocker query while a Job waits, refusal of new owners, and
# the UID-bound confirmation that lets everything finish. Names carry a
# unique suffix so the script can be re-run against a long-lived instance.
set -euo pipefail

BASE="${1:-http://localhost:8000}"
API="$BASE/api/v1"
RUN="$(date +%s)-$RANDOM"
JOB_A="batch-a-$RUN"
JOB_B="batch-b-$RUN"
JOB_C="batch-c-$RUN"
CM_NAME="shared-settings-$RUN"

say() { printf '\n\033[1m== %s ==\033[0m\n' "$*"; }
show() { if command -v jq >/dev/null; then jq .; else cat; fi; }
status() { curl -sS -o /dev/null -w '%{http_code}' "$1"; }
post() { curl -sS -X POST "$API/$1" -H 'content-type: application/json' -d "$2"; }

say "health"
curl -fsS "$BASE/healthz" | show

say "create two Jobs sharing one ConfigMap held by a finalizer"
post "jobs" "{\"name\":\"$JOB_A\"}" | show
post "jobs" "{\"name\":\"$JOB_B\"}" | show
CM=$(curl -fsS -X POST "$API/configmaps" -H 'content-type: application/json' \
  -d "{\"name\":\"$CM_NAME\",\"finalizers\":[\"example.com/hold\"],\"data\":{\"mode\":\"drill\"}}")
echo "$CM" | show
CM_UID=$(echo "$CM" | python3 -c 'import json,sys; print(json.load(sys.stdin)["configmap"]["uid"])')

say "attach both Jobs"
post "configmaps/$CM_NAME/owners" "{\"job_name\":\"$JOB_A\"}" | show
post "configmaps/$CM_NAME/owners" "{\"job_name\":\"$JOB_B\"}" | show

say "delete $JOB_A: the shared ConfigMap survives for $JOB_B"
curl -fsS -X DELETE "$API/jobs/$JOB_A" | show
echo "$JOB_A job: $(status "$API/jobs/$JOB_A") (404 = fully reaped)"
curl -fsS "$API/configmaps/$CM_NAME" | show

say "delete $JOB_B: ConfigMap enters deletion, finalizer holds it"
curl -fsS -X DELETE "$API/jobs/$JOB_B" | show

say "blocker query while $JOB_B waits"
curl -fsS "$API/deletions" | show

say "create a third ConfigMap that is deleted on its own (no Job)"
LONE_NAME="lone-config-$RUN"
LONE=$(curl -fsS -X POST "$API/configmaps" -H 'content-type: application/json' \
  -d "{\"name\":\"$LONE_NAME\",\"finalizers\":[\"example.com/lone\"]}")
LONE_UID=$(echo "$LONE" | python3 -c 'import json,sys; print(json.load(sys.stdin)["configmap"]["uid"])')
curl -fsS -X DELETE "$API/configmaps/$LONE_NAME" | show

say "deletions query: both the blocked Job's ConfigMap and the standalone one"
curl -fsS "$API/deletions" | python3 -c '
import json, sys
snap = json.load(sys.stdin)
print(json.dumps(snap, indent=2))
cms = {cm["uid"]: cm for cm in snap["deleting_configmaps"]}
for job in snap["deleting_jobs"]:
    for blocker in job["blockers"]:
        assert blocker["configmap_uid"] in cms, "blocker missing from list"
        assert cms[blocker["configmap_uid"]]["pending_finalizers"] == blocker["pending_finalizers"]
print("snapshot consistent: every blocker is listed with the same finalizers")
'
post "configmaps/$LONE_NAME/finalizers/complete" \
  "{\"finalizer\":\"example.com/lone\",\"uid\":\"$LONE_UID\"}" >/dev/null
echo "$LONE_NAME: $(status "$API/configmaps/$LONE_NAME") (404 = fully reaped)"

say "new owner is refused while the shared ConfigMap is deleting"
post "jobs" "{\"name\":\"$JOB_C\"}" | show
post "configmaps/$CM_NAME/owners" "{\"job_name\":\"$JOB_C\"}" | show

say "confirm the finalizer by UID: ConfigMap and Job complete"
post "configmaps/$CM_NAME/finalizers/complete" \
  "{\"finalizer\":\"example.com/hold\",\"uid\":\"$CM_UID\"}" | show
echo "$JOB_B job: $(status "$API/jobs/$JOB_B") (404 = fully reaped)"
echo "$CM_NAME: $(status "$API/configmaps/$CM_NAME") (404 = fully reaped)"

say "query started after the confirmation shows the cleanup"
curl -fsS "$API/deletions" | show

say "final deletion state"
curl -fsS "$API/deletions" | show

say "event log"
curl -fsS "$API/events?limit=20" | show
