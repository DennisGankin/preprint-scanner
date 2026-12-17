#!/bin/zsh
set -euo pipefail

PROJECT_DIR="${0:A:h:h}"
ENV_FILE="${PREPRINT_ENV_FILE:-$HOME/.config/preprint-scanner.env}"
UV_BIN="${UV_BIN:-$HOME/.local/bin/uv}"

if [[ ! -f "$ENV_FILE" ]]; then
  echo "Missing env file: $ENV_FILE" >&2
  exit 1
fi

if [[ ! -x "$UV_BIN" ]]; then
  echo "uv not found at $UV_BIN" >&2
  exit 1
fi

set -a
source "$ENV_FILE"
set +a

cd "$PROJECT_DIR"
mkdir -p reports
RUN_TAG="$(date '+%Y%m%d-%H%M%S')"
REPORT_MD="reports/preprint-report-${RUN_TAG}.md"
REPORT_JSON="reports/preprint-report-${RUN_TAG}.json"

"$UV_BIN" run python scripts/scan_preprints.py \
  --config config/lab_profile.yaml \
  --output "$REPORT_MD" \
  --json-output "$REPORT_JSON" \
  --log-level INFO

"$UV_BIN" run python scripts/post_to_slack.py \
  --report "$REPORT_MD" \
  --json-report "$REPORT_JSON"

# Keep latest copies for convenience.
cp "$REPORT_MD" reports/preprint-report.md
cp "$REPORT_JSON" reports/preprint-report.json
