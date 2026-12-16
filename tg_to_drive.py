#!/usr/bin/env python3
"""
Copy episodes from a Telegram channel to a Google Drive folder.

Examples:
  # episode numbers are parsed from caption / file name (e.g. "Episode 650", "E650", "פרק 650")
  python tg_to_drive.py --channel @my_series_channel --start 650 --end 750 --folder-id 1AbC...xyz

  # or select by Telegram message ID range instead of episode number
  python tg_to_drive.py --channel -1001234567890 --start 5000 --end 5100 --folder-id 1AbC... --by-message-id

  # custom pattern (group 1 must be the episode number)
  python tg_to_drive.py --channel @chan --start 1 --end 20 --folder-id ... --pattern "S01E(\\d+)"

Setup:
  pip install telethon google-api-python-client google-auth-oauthlib
  1. https://my.telegram.org -> API development tools -> get api_id / api_hash
       export TG_API_ID=12345  TG_API_HASH=abcdef...
  2. Google Cloud Console -> enable "Google Drive API" -> OAuth client ID (type: Desktop app)
       download the JSON as credentials.json next to this script
  3. Folder ID = the last part of the Drive folder URL: drive.google.com/drive/folders/<FOLDER_ID>

First run asks for your Telegram phone/code and opens a browser for Google consent.
Re-running is safe: files already in the Drive folder (same name + size) are skipped.
"""
import argparse
import asyncio
import os
import re
import sys
import time
from pathlib import Path

from telethon import TelegramClient
from telethon.tl.types import DocumentAttributeFilename, DocumentAttributeVideo

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaIoBaseUpload
import httplib2
from google_auth_httplib2 import AuthorizedHttp

try:  # optional: load TG_API_ID / TG_API_HASH from a .env file
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

SCOPES = ["https://www.googleapis.com/auth/drive"]
DEFAULT_PATTERN = r"(?:episode|ep\.?|e|פרק|серия|эпизод|capitulo|épisode)\s*[#:.\-_ ]*\s*0*(\d+)"
CHUNK = 8 * 1024 * 1024  # 8 MiB, must be a multiple of 256 KiB
HTTP_TIMEOUT = 300       # seconds per request (default 60 is too short on slow uplinks)


# ----------------------------------------------------------------- Google Drive
def drive_service(creds_file: str, token_file: str):
    creds = None
    if os.path.exists(token_file):
        creds = Credentials.from_authorized_user_file(token_file, SCOPES)
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            flow = InstalledAppFlow.from_client_secrets_file(creds_file, SCOPES)
            creds = flow.run_local_server(port=0)
        Path(token_file).write_text(creds.to_json())
    raw = httplib2.Http(timeout=HTTP_TIMEOUT)
    # 308 means "resume incomplete" for Drive uploads, not a redirect
    raw.redirect_codes = raw.redirect_codes - {308}
    http = AuthorizedHttp(creds, http=raw)
    return build("drive", "v3", http=http, cache_discovery=False)


def list_existing(svc, folder_id):
    """Return {name: size} of files already in the folder."""
    existing, page = {}, None
    while True:
        r = svc.files().list(
            q=f"'{folder_id}' in parents and trashed=false",
            fields="nextPageToken, files(name,size)",
            pageSize=1000, pageToken=page,
            supportsAllDrives=True, includeItemsFromAllDrives=True,
        ).execute()
        for f in r.get("files", []):
            existing[f["name"]] = int(f.get("size", 0))
        page = r.get("nextPageToken")
        if not page:
            return existing


def upload(svc, path: Path, name: str, folder_id: str, retries=6):
    total = path.stat().st_size
    # open the file ourselves so the handle is always closed (Windows can't delete open files)
    with open(path, "rb") as fh:
        media = MediaIoBaseUpload(fh, mimetype="application/octet-stream",
                                  chunksize=CHUNK, resumable=True)
        req = svc.files().create(
            body={"name": name, "parents": [folder_id]},
            media_body=media, fields="id", supportsAllDrives=True,
        )
        resp, attempt = None, 0
        while resp is None:
            try:
                status, resp = req.next_chunk()
                attempt = 0
                if status:
                    print(f"\r   upload {status.progress()*100:5.1f}% of {total/1e6:.0f} MB", end="", flush=True)
            except (HttpError, ConnectionError, TimeoutError, OSError) as e:
                code = getattr(getattr(e, "resp", None), "status", None)
                if code and code not in (500, 502, 503, 504, 429):
                    raise
                attempt += 1
                if attempt > retries:
                    raise
                wait = min(60, 2 ** attempt)
                print(f"\n   upload hiccup ({e}); retry in {wait}s")
                time.sleep(wait)
    print()
    return resp["id"]


# --------------------------------------------------------------------- Telegram
def file_name(msg) -> str:
    doc = getattr(msg.media, "document", None)
    if doc:
        for a in doc.attributes:
            if isinstance(a, DocumentAttributeFilename):
                return a.file_name
    ext = (getattr(msg.file, "ext", None) or ".mp4") if msg.file else ".bin"
    return f"msg{msg.id}{ext}"


def safe(s: str) -> str:
    return re.sub(r'[\\/:*?"<>|\r\n]+', "_", s).strip()[:150]


def episode_of(msg, rx):
    for text in (msg.message or "", file_name(msg)):
        m = rx.search(text)
        if m:
            return int(m.group(1))
    return None


async def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--channel", required=True, help="@username, t.me link, or numeric id (-100...)")
    ap.add_argument("--start", type=int, required=True)
    ap.add_argument("--end", type=int, required=True)
    ap.add_argument("--folder-id", required=True, help="target Google Drive folder ID")
    ap.add_argument("--by-message-id", action="store_true", help="treat range as Telegram message IDs")
    ap.add_argument("--pattern", default=DEFAULT_PATTERN, help="regex, group 1 = episode number")
    ap.add_argument("--prefix", default="", help="optional filename prefix, e.g. 'MySeries - '")
    ap.add_argument("--workdir", default="./tg_tmp", help="temp download dir")
    ap.add_argument("--creds", default="credentials.json")
    ap.add_argument("--token", default="token.json")
    ap.add_argument("--session", default="tg_session")
    ap.add_argument("--dry-run", action="store_true", help="only list what would be copied")
    args = ap.parse_args()

    if args.start > args.end:
        sys.exit("--start must be <= --end")
    api_id, api_hash = os.environ.get("TG_API_ID"), os.environ.get("TG_API_HASH")
    if not (api_id and api_hash):
        sys.exit("Set TG_API_ID and TG_API_HASH environment variables (https://my.telegram.org).")

    rx = re.compile(args.pattern, re.IGNORECASE)
    work = Path(args.workdir); work.mkdir(parents=True, exist_ok=True)
    svc = None if args.dry_run else drive_service(args.creds, args.token)
    existing = {} if args.dry_run else list_existing(svc, args.folder_id)
    print(f"Drive folder has {len(existing)} files already.")

    chan = args.channel
    if re.fullmatch(r"-?\d+", chan):
        chan = int(chan)

    async with TelegramClient(args.session, int(api_id), api_hash, flood_sleep_threshold=120,
                              request_retries=10, connection_retries=10, retry_delay=3,
                              timeout=30) as tg:
        entity = await tg.get_entity(chan)

        # collect matching messages
        found = {}  # key -> list[msg]
        if args.by_message_id:
            it = tg.iter_messages(entity, min_id=args.start - 1, max_id=args.end + 1)
        else:
            it = tg.iter_messages(entity)  # full scan (newest -> oldest)
        scanned = 0
        async for m in it:
            scanned += 1
            if scanned % 500 == 0:
                print(f"\r scanned {scanned} messages...", end="", flush=True)
            if not (m.video or m.document or m.audio):
                continue
            if args.by_message_id:
                found.setdefault(m.id, []).append(m)
            else:
                ep = episode_of(m, rx)
                if ep is not None and args.start <= ep <= args.end:
                    found.setdefault(ep, []).append(m)
        print(f"\nScanned {scanned} messages, matched {len(found)} item(s) "
              f"in range {args.start}-{args.end}.")

        if not args.by_message_id:
            missing = [e for e in range(args.start, args.end + 1) if e not in found]
            if missing:
                print(f"No file found for episodes: {missing[:50]}{' ...' if len(missing) > 50 else ''}")

        ok = skipped = failed = 0
        for key in sorted(found):
            for m in sorted(found[key], key=lambda x: x.id):
                orig = file_name(m)
                label = f"E{key:04d}" if not args.by_message_id else f"M{key}"
                name = safe(f"{args.prefix}{label} - {orig}")
                size = m.file.size or 0
                if existing.get(name) == size and size:
                    print(f"[skip] {name} (already in Drive)")
                    skipped += 1
                    continue
                print(f"[{label}] {name}  ({size/1e6:.0f} MB)")
                if args.dry_run:
                    continue
                tmp = work / name
                uploaded = False
                try:
                    def prog(cur, tot, _t=[0]):
                        if time.time() - _t[0] > 1:
                            _t[0] = time.time()
                            print(f"\r   download {cur/max(tot,1)*100:5.1f}%", end="", flush=True)
                    if size and tmp.exists() and tmp.stat().st_size == size:
                        print("   reusing complete file from previous run (no re-download)")
                    else:
                        for attempt in range(1, 6):
                            try:
                                await tg.download_media(m, file=str(tmp), progress_callback=prog)
                                if size and tmp.stat().st_size != size:
                                    raise IOError(f"incomplete download ({tmp.stat().st_size}/{size} bytes)")
                                break
                            except Exception as e:
                                if attempt == 5:
                                    raise
                                print(f"\n   download error ({e}); retry {attempt}/5 in {attempt * 10}s")
                                await asyncio.sleep(attempt * 10)
                        print()
                    upload(svc, tmp, name, args.folder_id)
                    existing[name] = tmp.stat().st_size
                    ok += 1
                    uploaded = True
                except Exception as e:  # keep going with the next episode
                    print(f"\n   FAILED: {e}")
                    print("   (file kept in workdir; next run will reuse it instead of re-downloading)")
                    failed += 1
                    uploaded = False
                finally:
                    # delete only after a successful upload, or if the file is incomplete
                    try:
                        if tmp.exists() and (uploaded or (size and tmp.stat().st_size != size)):
                            tmp.unlink()
                    except OSError as e:
                        print(f"   (could not delete temp file: {e})")

        print(f"\nDone. uploaded={ok} skipped={skipped} failed={failed}")


if __name__ == "__main__":
    asyncio.run(main())