#!/usr/bin/env bash
# One-time setup of the Cloud Run Job that runs tg_to_drive.py.
# Run from the project folder in Cloud Shell, Git Bash or WSL (gcloud must be installed and logged in).
#
# Before you start, have these on your PC:
#   - TG_API_ID and TG_API_HASH            (https://my.telegram.org)
#   - TG_SESSION_STRING                    python tg_to_drive.py --make-session
#   - token.json (optional)                created by running tg_to_drive.py once on your PC.
#       Not needed when runs are started from /configure: the page hands over your 1-hour Google
#       sign-in and the job stops before it expires. Add it for unattended or long runs.
#
# Usage:  PROJECT=my-project REGION=europe-west1 ./deploy_job.sh
set -euo pipefail

PROJECT="${PROJECT:?set PROJECT=your-gcp-project-id}"
REGION="${REGION:-europe-west1}"
JOB="${JOB:-tg-migrate}"
REPO="${REPO:-tg-migrate}"
IMAGE="$REGION-docker.pkg.dev/$PROJECT/$REPO/$JOB:latest"

gcloud config set project "$PROJECT"
gcloud services enable run.googleapis.com artifactregistry.googleapis.com \
  secretmanager.googleapis.com cloudbuild.googleapis.com

# --- 1. secrets (asks you to paste/choose values; nothing is stored in the repo) -------------
mk_secret() {  # name, source: "-" reads stdin
  gcloud secrets describe "$1" >/dev/null 2>&1 || gcloud secrets create "$1" --replication-policy=automatic
  gcloud secrets versions add "$1" --data-file="$2"
}
read -rp  "TG_API_ID: "   v; printf %s "$v" | mk_secret tg-api-id -
read -rsp "TG_API_HASH: " v; echo; printf %s "$v" | mk_secret tg-api-hash -
read -rsp "TG_SESSION_STRING: " v; echo; printf %s "$v" | mk_secret tg-session -
read -rp  "Path to token.json (Enter to skip): " f
SECRETS="TG_API_ID=tg-api-id:latest,TG_API_HASH=tg-api-hash:latest,TG_SESSION_STRING=tg-session:latest"
SECRET_NAMES="tg-api-id tg-api-hash tg-session"
if [ -n "$f" ]; then
  mk_secret google-token "$f"
  SECRETS="$SECRETS,GOOGLE_TOKEN_JSON=google-token:latest"; SECRET_NAMES="$SECRET_NAMES google-token"
fi

# --- 2. image ---------------------------------------------------------------------------------
gcloud artifacts repositories describe "$REPO" --location "$REGION" >/dev/null 2>&1 || \
  gcloud artifacts repositories create "$REPO" --repository-format=docker --location "$REGION"
gcloud builds submit --config cloudbuild.job.yaml --substitutions "_IMAGE=$IMAGE" .

# --- 3. let the job's service account read the secrets ---------------------------------------
PROJECT_NUMBER="$(gcloud projects describe "$PROJECT" --format='value(projectNumber)')"
JOB_SA="${JOB_SA:-$PROJECT_NUMBER-compute@developer.gserviceaccount.com}"
for s in $SECRET_NAMES; do
  gcloud secrets add-iam-policy-binding "$s" \
    --member "serviceAccount:$JOB_SA" --role roles/secretmanager.secretAccessor >/dev/null
done

# --- 4. the job -------------------------------------------------------------------------------
# 2 GiB: Cloud Run's temp disk is memory-backed, an episode is downloaded there before the upload.
# max-retries 0: a re-run is safe (existing files are skipped) but we don't want silent repeats.
SPEC=(--image "$IMAGE" --region "$REGION" --cpu 1 --memory 2Gi --task-timeout 6h --max-retries 0
      --set-secrets "$SECRETS")
gcloud run jobs describe "$JOB" --region "$REGION" >/dev/null 2>&1 \
  && gcloud run jobs update "$JOB" "${SPEC[@]}" \
  || gcloud run jobs create "$JOB" "${SPEC[@]}"

cat <<MSG

Done. Test it (replace values):
  gcloud run jobs execute $JOB --region $REGION --wait \\
    --args="--channel=-1001234567890,--start=651,--end=652,--folder-id=YOUR_DRIVE_FOLDER_ID"
(this manual test needs token.json; runs started from /configure use your sign-in instead)

Logs:  gcloud run jobs executions list --job $JOB --region $REGION
To let the addon's 'Add' button start runs, grant its service account access to this job:
  gcloud run jobs add-iam-policy-binding $JOB --region $REGION \\
    --member serviceAccount:YOUR-ADDON-SA@$PROJECT.iam.gserviceaccount.com --role roles/run.developer
MSG
