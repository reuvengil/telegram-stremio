# Telegram -> Drive copy on Google Cloud Run (step by step)

The "Add" button on `/configure` starts a **Cloud Run Job**: a container that runs `tg_to_drive.py`
once and then disappears. You pay only while it runs (a few cents at most; there is a free tier).

## 1. Files: what to overwrite, what to add

Starting from the version with the login screen:

| Action | File |
|---|---|
| **Overwrite** | `tg_to_drive.py` |
| **Overwrite** | `addon_server.py` |
| **Overwrite** | `web/configure.html` |
| **Merge** | `.env.example` (only appended 3 commented lines: `GCP_PROJECT`, `GCP_REGION`, `CLOUD_RUN_JOB`) |
| **Add (new)** | `Dockerfile.job` |
| **Add (new)** | `requirements-job.txt` |
| **Add (new)** | `cloudbuild.job.yaml` |
| **Add (new)** | `deploy_job.sh` |
| **Add (new)** | `DEPLOY_JOB.md` (this file) |
| Unchanged | `Dockerfile`, `docker-compose.yml`, `requirements.txt`, `.gitignore`, `.dockerignore` |

`Dockerfile` (the addon) and `Dockerfile.job` (the copy job) are two different images.
Commit and push everything to GitHub (never `.env`, `token.json`, `*.session*`, service-account JSON).

## 2. One-time Google Cloud setup (in the browser)

1. Open https://console.cloud.google.com and create a project (or use the one that already holds
   your service account). **Remember the project ID** (for example `my-stremio-123`).
   Important: the addon's service account must live in **this same project**.
2. Billing: *Billing -> Link a billing account* (needs a card; Cloud Run Jobs has a free tier).
3. Safety net: *Billing -> Budgets & alerts -> Create budget* for about $1, alert at 50% and 100%.

## 3. On your PC: create the Telegram login string (once)

In your project folder (PowerShell, venv active):

```powershell
$env:TG_API_ID="12345"; $env:TG_API_HASH="your_hash"
python tg_to_drive.py --make-session
```

Log in with your phone number and the code Telegram sends you. It prints:

```
TG_SESSION_STRING=1BQAN...long text...
```

Copy the part after `=`. It is a full login to your Telegram account: do not share it or commit it.
This is a separate login from your local `tg_session.session` file.

## 4. Create the job (Cloud Shell, no installs)

1. In the Google Cloud Console click the **`>_` Activate Cloud Shell** icon (top right).
2. Get your code into Cloud Shell:
   ```bash
   git clone https://github.com/YOUR-USER/YOUR-REPO.git
   cd YOUR-REPO
   ```
3. Run the setup script (replace the project ID; keep the region or pick one near you):
   ```bash
   PROJECT=my-stremio-123 REGION=europe-west1 ./deploy_job.sh
   ```
   It asks you to paste:
   - `TG_API_ID` and `TG_API_HASH` (https://my.telegram.org)
   - `TG_SESSION_STRING` from step 3
   - path to `token.json`: **press Enter to skip**. Not needed when runs are started from `/configure`
     (your Google sign-in is used instead).

   It then enables the needed APIs, saves the secrets in Secret Manager, builds the image
   (takes 2-4 minutes) and creates the job `tg-migrate`.

If you see a permission error during the build on a brand-new project, run:
```bash
PN=$(gcloud projects describe my-stremio-123 --format='value(projectNumber)')
gcloud projects add-iam-policy-binding my-stremio-123 \
  --member "serviceAccount:$PN-compute@developer.gserviceaccount.com" --role roles/cloudbuild.builds.builder
```
and run the script again (it is safe to repeat).

## 5. Let the addon start the job

The addon uses a service account (the JSON file you already mounted on Render). Find its email
(`client_email` inside that JSON, like `stremio@my-stremio-123.iam.gserviceaccount.com`) and run in Cloud Shell:

```bash
gcloud run jobs add-iam-policy-binding tg-migrate --region europe-west1 \
  --member serviceAccount:stremio@my-stremio-123.iam.gserviceaccount.com \
  --role roles/run.developer
```

This allows it to start this one job and read its runs, nothing else.

## 6. Render settings

In the Render service -> *Environment*, add:

```
GCP_PROJECT=my-stremio-123
GCP_REGION=europe-west1
CLOUD_RUN_JOB=tg-migrate
```

Also check that `SERIES` has the Telegram channel as the 4th field
(`One Piece|<folder url>||-1003968937989`) and that `SERVICE_ACCOUNT_FILE` is set. Redeploy.

## 7. Test

**A. Small test first (Cloud Shell, needs token.json, so skip if you did not add it):**
```bash
gcloud run jobs execute tg-migrate --region europe-west1 --wait \
  --args="--channel=-1003968937989,--start=651,--end=652,--folder-id=1sKEi3lq2atjioa_MY6ODDVjr8PVG4kQo"
```

**B. From the page (the real thing):** open `/configure`, sign in with Google, choose the series,
enter From 651 / To 652, press **Add**. A "Recent runs" row appears (running -> succeeded) and the
episode list refreshes by itself.

**Logs** if a run fails: Cloud Console -> Cloud Run -> Jobs -> `tg-migrate` -> *Executions* -> *Logs*.

## 8. Good to know

- **1-hour limit.** A run started from the page uses your Google sign-in token, which lasts about an
  hour. The job stops by itself before it expires and the run shows as *failed* with a log line
  "Run again for the rest". Press Add again; episodes already in Drive are skipped.
- **Telegram session revoked?** (log says auth key / session invalid) Repeat step 3 and add a new
  version of the secret:
  `printf %s "NEW_STRING" | gcloud secrets versions add tg-session --data-file=-`
- **One run at a time.** Add returns "already running" while a run is active.
- **Update the code later:** `git pull`, then run `./deploy_job.sh` again (answers can be re-entered;
  it adds new secret versions and rebuilds).
- **Shut everything down:** `gcloud run jobs delete tg-migrate --region europe-west1`.
