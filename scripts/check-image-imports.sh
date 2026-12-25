#!/usr/bin/env bash
# Imports app.handler inside each built function image, so a missing file, a
# missing package or a syntax error stops the pipeline before the release.
#
#   scripts/check-image-imports.sh IMAGE...
#
# No network and no real values: the variables below are dummies for the
# functions that read them at import. Fails on ImportError,
# ModuleNotFoundError, SyntaxError and AttributeError, and when the image
# cannot be run; any other error at import is only printed. PARALLEL images at
# a time (4). /var/runtime is where the Lambda runtime keeps its own boto3.
set -uo pipefail

[ $# -gt 0 ] || { echo "usage: scripts/check-image-imports.sh IMAGE..." >&2; exit 2; }

DUMMIES=(PYTHONPATH=/var/runtime AWS_DEFAULT_REGION=eu-north-1 'REPLAYABLE_FUNCTION_ARNS=[]')
for name in ALERT_TOPIC_ARN CATERING_LIFECYCLE_FUNCTION_ARN COGNITO_CLIENT_ID \
  COGNITO_CLIENT_SECRET COGNITO_USER_POOL_ID ENVIRONMENT \
  EXPIRE_LAYOUT_VERSION_FUNCTION_ARN LIFECYCLE_STREAM_DLQ_URL LIVE_LAYOUT_ELEMENT_TABLE_NAME \
  LOCATION_TABLE_NAME MENU_IMAGES_BUCKET_NAME MENU_TABLE_NAME \
  NOTIFICATION_FUNCTION_ARN NOTIFICATION_STREAM_DLQ_URL PRINT_STREAM_DLQ_URL \
  PUBLISHED_LAYOUT_SNAPSHOT_TABLE_NAME SCHEDULED_INVOCATION_DLQ_URL SCHEDULER_INVOKE_ROLE_ARN \
  SLOT_OCCUPANCY_TABLE_NAME TENANT_TABLE_NAME USER_TABLE_NAME; do DUMMIES+=("$name=dummy"); done
ARGS=()
for pair in "${DUMMIES[@]}"; do ARGS+=(-e "$pair"); done

CHECK='
import sys, traceback
try:
    import app
    app.handler
except (ImportError, SyntaxError, AttributeError):
    traceback.print_exc()
    sys.exit(1)
except Exception as exc:
    print("warning: import raised " + type(exc).__name__ + ": " + str(exc))
'

# Images that pass are written down, so anything that goes wrong counts as failed.
PASSED=$(mktemp) || exit 1
trap 'rm -f "$PASSED"' EXIT
check() {
  docker run --rm --network none --platform linux/arm64 "${ARGS[@]}" \
    --entrypoint python3 "$1" -c "$CHECK" && echo "$1" >> "$PASSED"
}
started=0
for image in "$@"; do
  check "$image" &
  started=$((started + 1))
  [ $((started % ${PARALLEL:-4})) -ne 0 ] || wait
done
wait

failed=()
for image in "$@"; do
  grep -Fxq -- "$image" "$PASSED" || failed+=("$image")
done
if [ "${#failed[@]}" -gt 0 ]; then
  echo "::error::image import check failed: ${failed[*]}"
  exit 1
fi
echo "$# image(s) import app.handler"
