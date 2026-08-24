#!/usr/bin/env bash
# Provision BigQuery dataset, scan_events table, and IAM binding for hos-messaging-service.
#
# Run ONCE before deploying the updated messaging service.
# Requires: gcloud CLI authenticated as a project editor on your-gcp-project.
#
# Usage:
#   cd hos-messaging-service
#   bash infra/bigquery_setup.sh
#
# Safe to re-run — dataset/table creation steps are skipped if they already exist.

set -euo pipefail

PROJECT="your-gcp-project"
DATASET="hos_analytics"
TABLE="scan_events"
REGION="us-central1"
SCHEMA="infra/bq_scan_events_schema.json"

echo ""
echo "════════════════════════════════════════════════════"
echo "  BigQuery Setup — $PROJECT"
echo "  Dataset : $DATASET"
echo "  Table   : $TABLE"
echo "  Region  : $REGION"
echo "════════════════════════════════════════════════════"
echo ""

# ── 1. Dataset ───────────────────────────────────────────────────────────────
echo "→ Creating dataset $DATASET (skipped if exists)..."
if bq --project_id="$PROJECT" ls --datasets 2>/dev/null | grep -q "$DATASET"; then
  echo "  ✓ Dataset already exists."
else
  bq --project_id="$PROJECT" mk \
    --dataset \
    --location="$REGION" \
    --description="HolisticOS product analytics — scan events, usage, fraud signals" \
    "$PROJECT:$DATASET"
  echo "  ✓ Dataset created."
fi

# ── 2. Table ─────────────────────────────────────────────────────────────────
echo "→ Creating table $TABLE (skipped if exists)..."
if bq --project_id="$PROJECT" show "$PROJECT:$DATASET.$TABLE" 2>/dev/null; then
  echo "  ✓ Table already exists."
else
  bq --project_id="$PROJECT" mk \
    --table \
    --description="One row per food scan attempt — barcode, image, or label" \
    --time_partitioning_field=created_at \
    --time_partitioning_type=DAY \
    --clustering_fields=user_id,scan_method \
    "$PROJECT:$DATASET.$TABLE" \
    "$SCHEMA"
  echo "  ✓ Table created."
fi

# ── 3. IAM — grant the Cloud Run default SA write access to this dataset ─────
echo "→ Resolving default Cloud Run service account..."
PROJECT_NUMBER=$(gcloud projects describe "$PROJECT" --format="value(projectNumber)")
SA="${PROJECT_NUMBER}-compute@developer.gserviceaccount.com"
echo "  SA: $SA"

echo "→ Granting bigquery.dataEditor on dataset $DATASET to $SA..."
# Build the updated access JSON via a temp file to avoid shell quoting issues.
TMPFILE=$(mktemp)
bq --project_id="$PROJECT" show --format=prettyjson "$PROJECT:$DATASET" > "$TMPFILE"
python3 - <<PYEOF "$TMPFILE" "$SA"
import json, sys
path, sa = sys.argv[1], sys.argv[2]
with open(path) as f:
    d = json.load(f)
access = d.setdefault("access", [])
entry = {"role": "WRITER", "userByEmail": sa}
if entry not in access:
    access.append(entry)
    print(json.dumps(d))
else:
    print("already_granted")
PYEOF
UPDATED=$(python3 - <<PYEOF "$TMPFILE" "$SA"
import json, sys
path, sa = sys.argv[1], sys.argv[2]
with open(path) as f:
    d = json.load(f)
access = d.setdefault("access", [])
entry = {"role": "WRITER", "userByEmail": sa}
if entry not in access:
    access.append(entry)
import tempfile, os
tf = tempfile.mktemp()
with open(tf, 'w') as out:
    json.dump(d, out)
print(tf)
else:
    print("")
PYEOF
)

if [ -n "$UPDATED" ]; then
  bq --project_id="$PROJECT" update --source "$UPDATED" "$PROJECT:$DATASET"
  rm -f "$UPDATED"
  echo "  ✓ IAM binding added."
else
  echo "  ✓ IAM binding already present."
fi
rm -f "$TMPFILE"

# ── 4. Summary ───────────────────────────────────────────────────────────────
echo ""
echo "════════════════════════════════════════════════════"
echo "  ✓ Setup complete"
echo ""
echo "  Table   : $PROJECT:$DATASET.$TABLE"
echo "  SA write: $SA"
echo ""
echo "  Next steps:"
echo "  1. Deploy updated hos-messaging-service (adds google-cloud-bigquery)"
echo "  2. Smoke-test: POST /api/scan/event on the live service"
echo "  3. Verify row appears: bq query --use_legacy_sql=false \\"
echo "       'SELECT * FROM \`$PROJECT.$DATASET.$TABLE\` LIMIT 5'"
echo "════════════════════════════════════════════════════"
