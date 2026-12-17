#!/usr/bin/env python3
"""
Stremio addon that serves series stored in Google Drive folders.

It re-reads the Drive folder(s) every LIST_TTL seconds (default 30), so episodes uploaded by
tg_to_drive.py appear in Stremio without restarting anything.  Video bytes are proxied from
Drive through this server (with HTTP Range support, so seeking works).

Run:
  python addon_server.py --series "One Piece|https://drive.google.com/drive/folders/1sKEi3...|https://poster.jpg|-1001234567890"
  Format: Name|FOLDER_URL_OR_ID|POSTER_URL|TELEGRAM_CHANNEL_ID  (poster and channel are optional; leave the
  poster empty with "Name|FOLDER||-100123"; --series can be repeated for more series)

Then in Stremio: Addons -> search box -> paste  http://127.0.0.1:7000/manifest.json
(Remote/phone/TV: Stremio requires HTTPS for non-local addons - see README notes in chat.)

Settings (command line or .env):
  SERIES                  same as --series; several entries separated by ';'
  GOOGLE_CLIENT_ID        OAuth client id (type "Web application") for the Google sign-in on /configure
  ALLOWED_EMAIL           Google account(s) allowed to use delete/add on /configure (comma separated)
  PORT                    default 7000            (--port)
  HOST                    default 127.0.0.1       (--host; use 0.0.0.0 to listen on the network)
  ADDON_SECRET            optional secret path segment: install URL becomes /<secret>/manifest.json
  PUBLIC_URL              public base URL if behind a tunnel/proxy, e.g. https://my.example.com
  LIST_TTL                seconds to cache the Drive listing (default 30)
  TOKEN_FILE              OAuth token from tg_to_drive.py (default token.json)
  GCP_PROJECT, GCP_REGION, CLOUD_RUN_JOB
                           run the Telegram -> Drive copy as a Cloud Run Job when you press "Add"
                           (job name defaults to tg-migrate; the service account in SERVICE_ACCOUNT_FILE
                           needs roles/run.developer on that job). Without them "Add" only reports
                           that nothing is connected.
  SERVICE_ACCOUNT_FILE    use a Google service account instead (share the folder with its email;
                          give it Editor if you want to use the delete button)
  EPISODE_REGEX           optional regex, group 1 = episode number
"""
import argparse
import hashlib
import mimetypes
import os
import re
import sys
import threading
import time
from pathlib import Path

import requests
from flask import Blueprint, Flask, Response, abort, jsonify, request, stream_with_context
from werkzeug.middleware.proxy_fix import ProxyFix
from google.auth.transport.requests import Request as GRequest

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

SCOPE = "https://www.googleapis.com/auth/drive.readonly"  # the server only reads/streams; deleting is done by you, signed in
API = "https://www.googleapis.com/drive/v3/files"
VIDEO_EXT = {".mp4", ".mkv", ".avi", ".mov", ".webm", ".m4v", ".ts", ".wmv", ".flv"}
mimetypes.add_type("video/x-matroska", ".mkv")
mimetypes.add_type("video/mp4", ".m4v")

LIST_TTL = int(os.environ.get("LIST_TTL", "30"))
TOKEN_FILE = os.environ.get("TOKEN_FILE", "token.json")
SA_FILE = os.environ.get("SERVICE_ACCOUNT_FILE")
# Google sign-in for the /configure page (OAuth client of type "Web application")
GOOGLE_CLIENT_ID = os.environ.get("GOOGLE_CLIENT_ID", "").strip()
ALLOWED_EMAILS = {e.strip().lower() for e in re.split(r"[,;]", os.environ.get("ALLOWED_EMAIL", "")) if e.strip()}
TOKENINFO = "https://oauth2.googleapis.com/tokeninfo"
_verified = {}  # sha256(access token) -> unix time until which we trust the last check
_token_exp = {}  # sha256(access token) -> unix time when Google expires it
GCP_PROJECT = os.environ.get("GCP_PROJECT", "").strip()
GCP_REGION = os.environ.get("GCP_REGION", "").strip()
CLOUD_RUN_JOB = os.environ.get("CLOUD_RUN_JOB", "tg-migrate").strip()
RUN_API = "https://run.googleapis.com/v2"
SECRET = os.environ.get("ADDON_SECRET", "").strip("/")
PUBLIC_URL = os.environ.get("PUBLIC_URL", "").rstrip("/")

SERIES = {}  # series_id -> {"name", "folder", "poster", "channel"}
CACHE = {}   # series_id -> {"t", "eps", "byid"}
_cache_lock = threading.Lock()
_cred_lock = threading.Lock()
_creds = None


def get_token() -> str:
    global _creds
    with _cred_lock:
        if _creds is None:
            if SA_FILE:
                from google.oauth2 import service_account
                _creds = service_account.Credentials.from_service_account_file(SA_FILE, scopes=[SCOPE])
            else:
                from google.oauth2.credentials import Credentials
                _creds = Credentials.from_authorized_user_file(TOKEN_FILE)
        if not _creds.valid:
            _creds.refresh(GRequest())
            if not SA_FILE:
                try:
                    Path(TOKEN_FILE).write_text(_creds.to_json())
                except OSError as e:  # read-only mount (e.g. hosted secret files)
                    print(f"[warn] could not save refreshed token: {e}", file=sys.stderr)
        return _creds.token


def auth_headers():
    return {"Authorization": f"Bearer {get_token()}"}


# ------------------------------------------------------------ Cloud Run Job (Telegram -> Drive)
_gcp_creds = None
_job_lock = threading.Lock()


def job_enabled() -> bool:
    return bool(GCP_PROJECT and GCP_REGION and CLOUD_RUN_JOB and SA_FILE)


def gcp_token() -> str:
    """Access token of the service account for the Cloud Run API (separate from the read-only Drive one)."""
    global _gcp_creds
    with _cred_lock:
        if _gcp_creds is None:
            from google.oauth2 import service_account
            _gcp_creds = service_account.Credentials.from_service_account_file(
                SA_FILE, scopes=["https://www.googleapis.com/auth/cloud-platform"])
        if not _gcp_creds.valid:
            _gcp_creds.refresh(GRequest())
        return _gcp_creds.token


def _job_path() -> str:
    return f"{RUN_API}/projects/{GCP_PROJECT}/locations/{GCP_REGION}/jobs/{CLOUD_RUN_JOB}"


def _run_api(method: str, url: str, **kw):
    r = requests.request(method, url, headers={"Authorization": f"Bearer {gcp_token()}"}, timeout=30, **kw)
    if r.status_code >= 400:
        try:
            msg = r.json()["error"]["message"]
        except Exception:
            msg = r.text[:200]
        raise RuntimeError(f"Cloud Run API {r.status_code}: {msg}")
    return r.json() if r.content else {}


def _run_info(ex: dict) -> dict:
    """Condense a Cloud Run execution into what the page shows."""
    if ex.get("completionTime"):
        if ex.get("cancelledCount"):
            status = "cancelled"
        elif ex.get("failedCount"):
            status = "failed"
        else:
            status = "succeeded"
    elif ex.get("runningCount") or ex.get("startTime"):
        status = "running"
    else:
        status = "queued"
    args = []
    try:
        args = ex["template"]["containers"][0].get("args") or []
    except (KeyError, IndexError, TypeError):
        pass
    flat = " ".join(a.replace("=", " ") for a in args).split()
    def opt(name):
        return flat[flat.index(name) + 1] if name in flat and flat.index(name) + 1 < len(flat) else None
    folder = opt("--folder-id")
    series = next((s["name"] for s in SERIES.values() if s["folder"] == folder), None)
    return {"id": ex.get("name", "").rsplit("/", 1)[-1], "status": status, "created": ex.get("createTime"),
            "finished": ex.get("completionTime"), "series": series,
            "start": opt("--start"), "end": opt("--end")}


def list_runs(limit: int = 10) -> list:
    data = _run_api("GET", f"{_job_path()}/executions", params={"pageSize": limit})
    return [_run_info(e) for e in data.get("executions", [])]


def start_job(series: dict, start: int, end: int, drive_token: str = "", token_seconds: int = 0) -> dict:
    """Start one execution of the Cloud Run Job. Raises RuntimeError('busy: ...') if one is already active."""
    with _job_lock:
        active = [r for r in list_runs(5) if r["status"] in ("running", "queued")]
        if active:
            raise RuntimeError(f"busy: run {active[0]['id']} is still {active[0]['status']}")
        args = [f"--channel={series['channel']}", "--start", str(start), "--end", str(end),
                "--folder-id", series["folder"]]
        override = {"args": args}
        if drive_token:  # your sign-in token (valid ~1 h) is used for this run only; the job stops before it expires
            override["env"] = [{"name": "GOOGLE_ACCESS_TOKEN", "value": drive_token}]
            args += ["--deadline-seconds", str(max(60, token_seconds - 120))]
        body = {"overrides": {"containerOverrides": [override]}}
        op = _run_api("POST", f"{_job_path()}:run", json=body)
    name = (op.get("metadata") or {}).get("name") or op.get("name", "")
    return {"id": name.rsplit("/", 1)[-1]}


def list_folder(folder_id: str):
    files, page = [], None
    while True:
        r = requests.get(API, headers=auth_headers(), timeout=30, params={
            "q": f"'{folder_id}' in parents and trashed=false",
            "fields": "nextPageToken, files(id,name,size,mimeType,createdTime)",
            "pageSize": 1000, "pageToken": page,
            "supportsAllDrives": "true", "includeItemsFromAllDrives": "true",
        })
        r.raise_for_status()
        data = r.json()
        files += data.get("files", [])
        page = data.get("nextPageToken")
        if not page:
            return files


# ------------------------------------------------------------- episode detection
def parse_episode(name: str):
    """Return (season, episode) or None."""
    custom = os.environ.get("EPISODE_REGEX")
    if custom:
        m = re.search(custom, name, re.I)
        if m:
            return 1, int(m.group(1))
    m = re.search(r"(?<![A-Za-z0-9])S(\d{1,2})E(\d{1,4})(?!\d)", name, re.I)
    if m:
        return int(m.group(1)), int(m.group(2))
    m = re.search(r"(?<![A-Za-z0-9])E0*(\d+)(?!\d)", name, re.I)          # "E0650 - ..." from tg_to_drive.py
    if m:
        return 1, int(m.group(1))
    m = re.search(r"(?:episode|ep\.?|פרק|серия|эпизод)\s*[#:.\-_ ]*0*(\d+)", name, re.I)
    if m:
        return 1, int(m.group(1))
    return None


def snapshot(sid: str, force=False):
    """Cached, auto-refreshing view of a series folder."""
    with _cache_lock:
        c = CACHE.get(sid)
        now = time.time()
        if c and not force and now - c["t"] < LIST_TTL:
            return c
        try:
            files = list_folder(SERIES[sid]["folder"])
        except Exception as e:
            print(f"[warn] Drive listing failed for {sid}: {e}", file=sys.stderr)
            if c:  # serve stale data, retry in ~10s
                c["t"] = now - LIST_TTL + 10
                return c
            raise
        eps, byid = {}, {}
        for f in files:
            ext = os.path.splitext(f["name"])[1].lower()
            if ext not in VIDEO_EXT and not f.get("mimeType", "").startswith("video/"):
                continue
            pe = parse_episode(f["name"])
            if not pe:
                continue
            eps.setdefault(pe, []).append(f)
            byid[f["id"]] = f
        c = CACHE[sid] = {"t": now, "eps": eps, "byid": byid}
        return c


# --------------------------------------------------------------------- Flask app
CONFIGURE_FILE = Path(__file__).with_name("web") / "configure.html"


def create_app():
    app = Flask(__name__)
    app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_host=1)
    prefix = f"/{SECRET}" if SECRET else ""
    bp = Blueprint("addon", __name__, url_prefix=prefix)

    @app.after_request
    def cors(resp):
        resp.headers["Access-Control-Allow-Origin"] = "*"
        resp.headers["Access-Control-Allow-Headers"] = "*"
        resp.headers["Access-Control-Allow-Methods"] = "GET, POST, HEAD, OPTIONS"
        return resp

    def base():
        return (PUBLIC_URL or request.url_root.rstrip("/")) + prefix

    def meta_stub(sid):
        s = SERIES[sid]
        m = {"id": sid, "type": "series", "name": s["name"]}
        if s["poster"]:
            m["poster"] = s["poster"]
            m["background"] = s["poster"]
        return m

    @bp.route("/manifest.json")
    def manifest():
        return jsonify({
            "id": "community.gdrive.series",
            "version": "1.0.0",
            "name": "Google Drive Series",
            "description": "Series stored in your Google Drive folders (auto-updating).",
            "resources": ["catalog", "meta", "stream"],
            "types": ["series"],
            "idPrefixes": ["gdrive_"],
            "behaviorHints": {"configurable": True, "configurationRequired": False},
            "catalogs": [{"type": "series", "id": "gdrive", "name": "Google Drive",
                          "extra": [{"name": "search", "isRequired": False}]}],
        })

    @bp.route("/catalog/series/gdrive.json")
    @bp.route("/catalog/series/gdrive/<path:extra>.json")
    def catalog(extra=""):
        q = ""
        m = re.search(r"search=([^&]*)", extra)
        if m:
            q = requests.utils.unquote(m.group(1)).lower()
        metas = [meta_stub(sid) for sid in SERIES if q in SERIES[sid]["name"].lower()]
        return jsonify({"metas": metas, "cacheMaxAge": 60})

    @bp.route("/meta/series/<sid>.json")
    def meta(sid):
        if sid not in SERIES:
            return jsonify({"meta": None})
        snap = snapshot(sid)
        videos = []
        for (season, ep) in sorted(snap["eps"]):
            first = min(snap["eps"][(season, ep)], key=lambda f: f["createdTime"])
            videos.append({
                "id": f"{sid}:{season}:{ep}", "title": f"Episode {ep}",
                "season": season, "episode": ep, "released": first["createdTime"],
            })
        m = meta_stub(sid)
        m["videos"] = videos
        m["description"] = f"{len(videos)} episodes from Google Drive"
        return jsonify({"meta": m, "cacheMaxAge": 60})

    @bp.route("/stream/series/<vid>.json")
    def stream(vid):
        try:
            sid, season, ep = vid.rsplit(":", 2)
            key = (int(season), int(ep))
        except ValueError:
            return jsonify({"streams": []})
        if sid not in SERIES:
            return jsonify({"streams": []})
        files = snapshot(sid)["eps"].get(key, [])
        streams = []
        for f in sorted(files, key=lambda f: f["name"]):
            mb = int(f.get("size", 0)) / 1e6
            ext = os.path.splitext(f["name"])[1].lower()
            streams.append({
                "name": "Google Drive",
                "title": f"{f['name']}\n{mb:.0f} MB",
                "url": f"{base()}/play/{sid}/{f['id']}{ext}",
                "behaviorHints": {"bingeGroup": sid, "notWebReady": ext != ".mp4",
                                  "videoSize": int(f.get("size", 0))},
            })
        return jsonify({"streams": streams, "cacheMaxAge": 30})

    @bp.route("/play/<sid>/<fid>", methods=["GET", "HEAD"])
    def play(sid, fid):
        fid = os.path.splitext(fid)[0] if "." in fid else fid  # strip the cosmetic extension
        if sid not in SERIES:
            abort(404)
        f = snapshot(sid)["byid"].get(fid) or snapshot(sid, force=True)["byid"].get(fid)
        if not f:
            abort(404)  # only files inside the configured folder can be streamed
        ctype = mimetypes.guess_type(f["name"])[0] or "video/mp4"
        size = int(f.get("size", 0))
        hdr = {"Content-Type": ctype, "Accept-Ranges": "bytes"}
        if request.method == "HEAD":
            hdr["Content-Length"] = str(size)
            return Response(status=200, headers=hdr)

        up_hdr = auth_headers()
        up_hdr["Accept-Encoding"] = "identity"
        if request.headers.get("Range"):
            up_hdr["Range"] = request.headers["Range"]
        r = requests.get(f"{API}/{fid}", headers=up_hdr, stream=True, timeout=(10, 60),
                         params={"alt": "media", "supportsAllDrives": "true"})
        if r.status_code not in (200, 206):
            code = r.status_code
            r.close()
            return Response(f"Drive returned {code}", status=416 if code == 416 else 502)
        for h in ("Content-Length", "Content-Range"):
            if h in r.headers:
                hdr[h] = r.headers[h]

        def gen():
            try:
                for chunk in r.iter_content(256 * 1024):
                    if chunk:
                        yield chunk
            finally:
                r.close()

        return Response(stream_with_context(gen()), status=r.status_code, headers=hdr)

    # ----------------------------------------------------- configure page + admin API
    def jerr(msg, code):
        return Response(jsonify(error=msg).get_data(), status=code, mimetype="application/json")

    def find_series(key):
        """Series id, or a case-insensitive name; None if unknown or ambiguous."""
        if key in SERIES:
            return key
        hits = [sid for sid, s in SERIES.items() if s["name"].lower() == key.strip().lower()]
        return hits[0] if len(hits) == 1 else None

    def google_auth_error():
        """None if the request carries a Google access token of an allowed account, else an error response."""
        if not GOOGLE_CLIENT_ID or not ALLOWED_EMAILS:
            return jerr("Sign-in is not configured: set GOOGLE_CLIENT_ID and ALLOWED_EMAIL on the server", 503)
        auth = request.headers.get("Authorization", "")
        if not auth.startswith("Bearer ") or len(auth) < 12:
            return jerr("Sign in with Google first", 401)
        token = auth[7:].strip()
        key = hashlib.sha256(token.encode()).hexdigest()
        if _verified.get(key, 0) > time.time():
            return None
        try:
            r = requests.get(TOKENINFO, params={"access_token": token}, timeout=10)
        except requests.RequestException:
            return jerr("Could not reach Google to verify the sign-in", 502)
        if r.status_code != 200:
            return jerr("Google sign-in is invalid or expired", 401)
        info = r.json()
        if info.get("aud") != GOOGLE_CLIENT_ID:
            return jerr("This token was issued to a different application", 401)
        if str(info.get("email_verified")).lower() != "true" or info.get("email", "").lower() not in ALLOWED_EMAILS:
            return jerr("This Google account is not allowed", 403)
        if len(_verified) > 200:
            _verified.clear(); _token_exp.clear()
        _verified[key] = time.time() + min(int(info.get("expires_in", 0)), 300)
        _token_exp[key] = time.time() + int(info.get("expires_in", 0))
        return None

    @bp.route("/configure")
    def configure():
        """Page opened by Stremio's 'Configure' button (in the browser, not inside Stremio)."""
        return Response(CONFIGURE_FILE.read_text(encoding="utf-8"), mimetype="text/html")

    @bp.route("/admin/me")
    def admin_me():
        """Lets the page check right after sign-in that this Google account is allowed."""
        err = google_auth_error()
        if err:
            return err
        return jsonify({"ok": True})

    @bp.route("/api/config")
    def api_config():
        return jsonify({"clientId": GOOGLE_CLIENT_ID, "enabled": bool(GOOGLE_CLIENT_ID and ALLOWED_EMAILS)})

    @bp.route("/api/series")
    def api_series():
        out = []
        for sid, s in SERIES.items():
            item = {"id": sid, "name": s["name"], "channel": bool(s["channel"])}
            try:
                nums = sorted(ep for (_, ep) in snapshot(sid)["eps"])
                item.update(episodes=len(nums), first=nums[0] if nums else None, last=nums[-1] if nums else None)
            except Exception as e:
                item["error"] = str(e)
            out.append(item)
        return jsonify(out)

    @bp.route("/api/series/<key>/episodes")
    def api_episodes(key):
        sid = find_series(key)
        if not sid:
            return jerr("Unknown series", 404)
        snap = snapshot(sid, force=request.args.get("refresh") == "1")
        eps = [{"season": s, "episode": e,
                "files": [{"id": f["id"], "name": f["name"], "size": int(f.get("size", 0))} for f in fs]}
               for (s, e), fs in sorted(snap["eps"].items())]
        return jsonify({"id": sid, "name": SERIES[sid]["name"], "channel": bool(SERIES[sid]["channel"]),
                        "episodes": eps})

    @bp.route("/admin/jobs")
    def admin_jobs():
        err = google_auth_error()
        if err:
            return err
        if not job_enabled():
            return jsonify({"enabled": False, "runs": []})
        try:
            return jsonify({"enabled": True, "runs": list_runs(10)})
        except Exception as e:
            return jerr(str(e), 502)

    @bp.route("/admin/series/<key>/add", methods=["POST"])
    def admin_add(key):
        err = google_auth_error()
        if err:
            return err
        sid = find_series(key)
        if not sid:
            return jerr("Unknown series", 404)
        body = request.get_json(silent=True) or {}
        try:
            start, end = int(body["start"]), int(body["end"])
        except (TypeError, ValueError, KeyError):
            return jerr('Send JSON like {"start": 651, "end": 700}', 400)
        if start < 1 or end < start or end - start > 500:
            return jerr("Range must satisfy 1 <= start <= end, at most 501 episodes", 400)
        s = SERIES[sid]
        if not s["channel"]:
            return jerr("No Telegram channel configured for this series (4th field of SERIES)", 400)
        if not job_enabled():
            print(f"[admin] add requested: {s['name']} {start}-{end} - no Cloud Run job configured")
            return jsonify({"accepted": True, "implemented": False, "series": s["name"],
                            "start": start, "end": end}), 202
        try:
            tok = request.headers.get("Authorization", "")[7:].strip()
            left = int(_token_exp.get(hashlib.sha256(tok.encode()).hexdigest(), 0) - time.time())
            if left < 600:
                return jerr("Your Google sign-in expires in less than 10 minutes. Sign out and in again, then retry.", 401)
            run = start_job(s, start, end, tok, left)
        except RuntimeError as e:
            if str(e).startswith("busy:"):
                return jerr("A copy is already running (" + str(e)[5:].strip() + "). Wait until it finishes.", 409)
            print(f"[admin] could not start job: {e}", file=sys.stderr)
            return jerr(str(e), 502)
        except Exception as e:
            print(f"[admin] could not start job: {e}", file=sys.stderr)
            return jerr(f"Could not start the job: {e}", 502)
        print(f"[admin] started run {run['id']}: {s['name']} {start}-{end}")
        return jsonify({"accepted": True, "implemented": True, "run": run["id"], "series": s["name"],
                        "start": start, "end": end}), 202

    @bp.route("/")
    def home():
        return (f"<h3>Google Drive Stremio addon</h3>"
                f"<p>Install URL: <code>{base()}/manifest.json</code></p>"
                f"<p>Series: {', '.join(s['name'] for s in SERIES.values())}</p>")

    @app.route("/healthz")
    def healthz():
        # liveness only: no secret needed and no Drive call, so it is fast and leaks nothing
        return jsonify({"status": "ok"})

    app.register_blueprint(bp)
    return app


# -------------------------------------------------------------------------- main
def add_series(spec: str):
    parts = [p.strip() for p in spec.split("|")]
    if len(parts) < 2:
        sys.exit(f'Bad --series "{spec}". Use: "Name|FOLDER_URL_OR_ID|poster URL (optional)|TELEGRAM_CHANNEL_ID (optional)"')
    name, folder = parts[0], parts[1]
    m = re.search(r"/folders/([\w-]+)", folder)
    folder = m.group(1) if m else folder
    sid = "gdrive_" + folder
    SERIES[sid] = {"name": name, "folder": folder, "poster": parts[2] if len(parts) > 2 else "",
                  "channel": parts[3] if len(parts) > 3 else ""}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--series", action="append", default=[], help='"Name|FOLDER_URL_OR_ID|poster(optional)"')
    ap.add_argument("--host", default=os.environ.get("HOST", "127.0.0.1"))
    ap.add_argument("--port", type=int, default=int(os.environ.get("PORT", "7000")))
    args = ap.parse_args()

    specs = args.series + [s for s in os.environ.get("SERIES", "").split(";") if s.strip()]
    if not specs:
        sys.exit("No series configured. Use --series \"Name|FOLDER_URL_OR_ID\" (or SERIES in .env).")
    for s in specs:
        add_series(s)

    get_token()  # fail fast if auth is broken
    for sid in SERIES:
        n = len(snapshot(sid)["eps"])
        print(f"- {SERIES[sid]['name']}: {n} episodes found in Drive")

    app = create_app()
    shown = PUBLIC_URL or f"http://{'127.0.0.1' if args.host in ('0.0.0.0', '') else args.host}:{args.port}"
    print(f"\nInstall in Stremio:  {shown}{'/' + SECRET if SECRET else ''}/manifest.json")
    local = PUBLIC_URL or f"http://localhost:{args.port}"
    print(f"Manage page:         {local}{'/' + SECRET if SECRET else ''}/configure   (Google sign-in needs this exact origin)\n")
    if args.host == "0.0.0.0" and not SECRET:
        print("[warn] listening on all interfaces without ADDON_SECRET - anyone with the URL can stream your files.")
    try:
        from waitress import serve
        serve(app, host=args.host, port=args.port, threads=16, channel_timeout=300)
    except ImportError:
        app.run(host=args.host, port=args.port, threaded=True)


if __name__ == "__main__":
    main()