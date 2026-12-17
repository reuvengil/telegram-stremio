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
  ADMIN_TOKEN             enables the admin API / delete+add buttons on /configure (send as X-Admin-Token)
  PORT                    default 7000            (--port)
  HOST                    default 127.0.0.1       (--host; use 0.0.0.0 to listen on the network)
  ADDON_SECRET            optional secret path segment: install URL becomes /<secret>/manifest.json
  PUBLIC_URL              public base URL if behind a tunnel/proxy, e.g. https://my.example.com
  LIST_TTL                seconds to cache the Drive listing (default 30)
  TOKEN_FILE              OAuth token from tg_to_drive.py (default token.json)
  SERVICE_ACCOUNT_FILE    use a Google service account instead (share the folder with its email;
                          give it Editor if you want to use the delete button)
  EPISODE_REGEX           optional regex, group 1 = episode number
"""
import argparse
import hmac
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

SCOPE = "https://www.googleapis.com/auth/drive"  # full scope: needed to move files to the trash
API = "https://www.googleapis.com/drive/v3/files"
VIDEO_EXT = {".mp4", ".mkv", ".avi", ".mov", ".webm", ".m4v", ".ts", ".wmv", ".flv"}
mimetypes.add_type("video/x-matroska", ".mkv")
mimetypes.add_type("video/mp4", ".m4v")

LIST_TTL = int(os.environ.get("LIST_TTL", "30"))
TOKEN_FILE = os.environ.get("TOKEN_FILE", "token.json")
SA_FILE = os.environ.get("SERVICE_ACCOUNT_FILE")
ADMIN_TOKEN = os.environ.get("ADMIN_TOKEN", "")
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


def trash_file(file_id: str):
    """Move a file to the Drive trash (recoverable). Needs Editor access to the folder."""
    r = requests.patch(f"{API}/{file_id}", headers=auth_headers(), timeout=30,
                       params={"supportsAllDrives": "true"}, json={"trashed": True})
    if r.status_code >= 400:
        try:
            msg = r.json()["error"]["message"]
        except Exception:
            msg = r.text[:150]
        raise RuntimeError(f"Drive {r.status_code}: {msg}")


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

    def admin_error():
        """None if the request carries a valid admin token, else an error response."""
        if not ADMIN_TOKEN:
            return jerr("Admin API disabled: set ADMIN_TOKEN on the server", 503)
        if not hmac.compare_digest(request.headers.get("X-Admin-Token", ""), ADMIN_TOKEN):
            time.sleep(0.5)  # slow down guessing
            return jerr("Invalid admin token", 401)
        return None

    @bp.route("/configure")
    def configure():
        """Page opened by Stremio's 'Configure' button (in the browser, not inside Stremio)."""
        return Response(CONFIGURE_FILE.read_text(encoding="utf-8"), mimetype="text/html")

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
        eps = [{"season": s, "episode": e, "files": len(fs),
                "size": sum(int(f.get("size", 0)) for f in fs)}
               for (s, e), fs in sorted(snap["eps"].items())]
        return jsonify({"id": sid, "name": SERIES[sid]["name"], "channel": bool(SERIES[sid]["channel"]),
                        "episodes": eps})

    @bp.route("/admin/series/<key>/delete", methods=["POST"])
    def admin_delete(key):
        err = admin_error()
        if err:
            return err
        sid = find_series(key)
        if not sid:
            return jerr("Unknown series", 404)
        body = request.get_json(silent=True) or {}
        try:
            wanted = set()
            for e in body.get("episodes", []):
                wanted.add((int(e.get("season", 1)), int(e["episode"])) if isinstance(e, dict) else (1, int(e)))
        except (TypeError, ValueError, KeyError):
            return jerr('Bad "episodes": use [650, 651] or [{"season":1,"episode":650}]', 400)
        if not wanted:
            return jerr("No episodes given", 400)
        if len(wanted) > 500:
            return jerr("Too many episodes in one request (max 500)", 400)

        snap = snapshot(sid, force=True)
        targets, missing = [], []
        for k in sorted(wanted):
            if k in snap["eps"]:
                targets += [(k, f) for f in snap["eps"][k]]
            else:
                missing.append({"season": k[0], "episode": k[1]})
        info = lambda k, f: {"season": k[0], "episode": k[1], "file": f["name"]}
        if body.get("dry_run"):
            return jsonify({"dry_run": True, "would_trash": [info(k, f) for k, f in targets], "missing": missing})
        trashed, failed = [], []
        for k, f in targets:
            try:
                trash_file(f["id"])
                trashed.append(info(k, f))
            except Exception as e:
                failed.append({**info(k, f), "error": str(e)[:200]})
        snapshot(sid, force=True)
        print(f"[admin] {SERIES[sid]['name']}: trashed {len(trashed)} file(s), {len(failed)} failed")
        return jsonify({"trashed": trashed, "failed": failed, "missing": missing}), (200 if not failed else 207)

    def start_add_job(series: dict, start: int, end: int):
        """TODO: Telegram -> Drive migration for episodes start..end of this series.
        series["channel"] is the Telegram channel id, series["folder"] the Drive folder id.
        Intentionally empty for now."""
        return None

    @bp.route("/admin/series/<key>/add", methods=["POST"])
    def admin_add(key):
        err = admin_error()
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
        start_add_job(s, start, end)
        print(f"[admin] add requested: {s['name']} {start}-{end} (channel {s['channel']}) - not implemented yet")
        return jsonify({"accepted": True, "implemented": False, "series": s["name"],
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
    print(f"\nInstall in Stremio:  {shown}{'/' + SECRET if SECRET else ''}/manifest.json\n")
    if args.host == "0.0.0.0" and not SECRET:
        print("[warn] listening on all interfaces without ADDON_SECRET - anyone with the URL can stream your files.")
    try:
        from waitress import serve
        serve(app, host=args.host, port=args.port, threads=16, channel_timeout=300)
    except ImportError:
        app.run(host=args.host, port=args.port, threaded=True)


if __name__ == "__main__":
    main()