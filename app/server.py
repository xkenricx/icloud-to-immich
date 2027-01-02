"""The web server that drives the wizard page.

Desktop mode binds to 127.0.0.1 with a per-launch access key. Server mode
(Docker) listens on the network with a long-lived access key.

Every browser gets its own private *session* (an `App`): its own Immich
sign-in, iCloud sign-in, copy and idle timer. So several people in a household
can use one server at the same time without seeing or touching each other's
accounts. The browser keeps a random session id and sends it as X-Session.
"""

from __future__ import annotations

import json
import mimetypes
import os
import re
import secrets
import sys
import threading
import time
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import __version__
from .engine import Engine, Scope
from .icloud import ICloud, ICloudError
from .immich import Immich, ImmichError
from .state import State, data_dir, past_runs
from .takeout import BrowserTakeout, TakeoutSource, find_exports

IDLE_EXIT_SECONDS = 20 * 60        # a session with nobody watching and nothing running is signed out
PAGE_PAUSE_KEEP_SECONDS = 12 * 3600   # ...except a copy waiting for a sleeping computer to wake up
SCAN_DONE_KEEP_SECONDS = 2 * 3600     # ...or a library read that finished while nobody was watching
MAX_SESSIONS = 25                  # plenty for a household; stops runaway session creation
SID_RE = re.compile(r"^[A-Za-z0-9_-]{16,64}$")


def static_dir() -> Path:
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent))
    return base / "app" / "static"


def takeout_root() -> Path:
    """Server mode: the folder mapped into the container for Google Takeout exports."""
    return Path(os.environ.get("ICLOUD2IMMICH_TAKEOUT", "/takeout"))


# One iCloud account can only be moved by one session at a time: two copies of
# the same library racing each other would make a mess of the progress file.
RUN_OWNERS: dict[str, str] = {}    # run id -> session id
RUN_LOCK = threading.Lock()


class App:
    """One person's session."""

    def __init__(self, sid: str = "local") -> None:
        self.sid = sid
        self.lock = threading.Lock()
        self.immich: Immich | None = None
        self.immich_info: dict | None = None
        self.icloud: ICloud | None = None
        self.icloud_status = "signed_out"   # signed_out | needs_2fa | signed_in
        self.icloud_error = ""              # why Photos didn't open (status photos_waiting)
        self.photos_checks = 0              # how often Photos was tried for this sign-in
        self.photos_checked_at = 0.0
        self.source_kind = "icloud"         # icloud | google: where the photos come from
        self.google: TakeoutSource | None = None
        self.google_info: dict | None = None
        self.google_pending: BrowserTakeout | None = None   # files chosen in the page, info files arriving
        self.library_count: int | None = None
        self.engine: Engine | None = None
        self.state: State | None = None
        self.run_id: str | None = None
        self.scope = Scope()
        self.scanned = False
        self.last_seen = time.time()
        self.mode = MODE

    # ---------- actions ----------
    def connect_immich(self, url: str, key: str = "", email: str = "", password: str = "") -> dict:
        if self.engine and self.engine.busy:
            raise ValueError("Wait for the current step to finish.")
        if not url.strip():
            raise ValueError("Enter your Immich address: the one you type in your browser to open Immich.")
        use_key = bool(key.strip())
        if not use_key and not (email.strip() and password):
            raise ValueError("Enter the email and password you use to sign in to Immich.")
        host = (urllib.parse.urlsplit(url if "://" in url else "http://" + url).hostname or "").lower()
        if self.mode == "server" and host in ("localhost", "127.0.0.1", "::1"):
            raise ValueError("Use your Immich server's network address (like 192.168.1.10:2283), not "
                             "'localhost'. This app runs in its own container, so 'localhost' "
                             "means the app itself, not Immich.")
        im = Immich(url, key if use_key else None)
        if not use_key:
            im.login(email, password)
        try:
            info = im.connect()
        except Exception:
            im.logout()
            raise
        if self.immich and self.immich is not im:
            self.immich.logout()             # switching accounts: end the old Immich session
        self.immich, self.immich_info = im, info
        self._reset_engine()
        return info

    def sign_in(self, apple_id: str, password: str) -> str:
        if not apple_id.strip() or not password:
            raise ValueError("Enter both your Apple ID (usually your email address) and your password.")
        if self.icloud:
            self.icloud.close()
        self.icloud, self.icloud_error = ICloud(), ""
        result = self.icloud.sign_in(apple_id.strip(), password)
        if result == "ok":                 # a trusted session needs no code
            return self.open_photos()
        self.icloud_status = "needs_2fa"
        return result

    def code(self, code: str) -> str:
        """Returns "wrong", "ok", or "waiting" (signed in, but Photos isn't ready yet)."""
        if not self.icloud or self.icloud_status != "needs_2fa":
            raise ValueError("Sign in first.")
        if not self.icloud.verify_code(code):
            return "wrong"
        return self.open_photos()

    def open_photos(self) -> str:
        """Open iCloud Photos for a signed-in session.

        Real runs: after a good code, Apple sometimes isn't ready yet (the library is still
        being prepared for the web, or Advanced Data Protection's second approval hasn't
        come through), and a minute later it is. The sign-in itself is fine, so keep it and
        let the page check again: going back to the Apple ID form meant a second code."""
        try:
            self._signed_in()
        except ICloudError as e:
            self.icloud_status, self.icloud_error = "photos_waiting", str(e)
            self.photos_checks += 1
            self.photos_checked_at = time.time()
            return "waiting"
        self.icloud_error, self.photos_checks = "", 0
        return "ok"

    def retry_photos(self) -> str:
        if not self.icloud or self.icloud_status != "photos_waiting":
            raise ValueError("Sign in first.")
        return self.open_photos()

    def restart_icloud(self) -> None:
        """Back to the Apple ID form, e.g. to get a new code. Signing in again sends one."""
        if self.icloud:
            self.icloud.close()
        self.icloud, self.icloud_status, self.icloud_error = None, "signed_out", ""
        self.photos_checks, self.photos_checked_at = 0, 0.0

    def _signed_in(self) -> None:
        assert self.icloud is not None
        self.library_count = self.icloud.check_photos_access()
        self.icloud_status = "signed_in"
        try:
            self._reset_engine()
        except ValueError:
            # Same iCloud account already being moved in another browser.
            self.icloud.close()
            self.icloud, self.icloud_status = None, "signed_out"
            raise

    # ---------- Google Photos (a Takeout export) ----------
    def set_source(self, kind: str) -> None:
        if kind not in ("icloud", "google"):
            raise ValueError("Unknown photo source.")
        if self.busy:
            raise ValueError("Wait for the current step to finish.")
        if kind != self.source_kind:
            self.source_kind = kind
            self._drop_engine()
            self._reset_engine()

    def takeout_roots(self) -> list[Path]:
        # Desktop: only Downloads, where a browser saves the zips. (Looking in more
        # places would make macOS ask permission for each of them.)
        return [takeout_root()] if self.mode == "server" else [Path.home() / "Downloads"]

    def find_google(self) -> dict:
        roots = self.takeout_roots()
        return {"found": find_exports(roots), "roots": [str(r) for r in roots]}

    def open_google(self, folder: str) -> dict:
        if self.busy:
            raise ValueError("Wait for the current step to finish.")
        folder = folder.strip().strip('"').strip("'")
        if not folder:
            raise ValueError("Choose a folder, or type where your Takeout zip files are.")
        path = Path(folder).expanduser()
        if self.mode == "server":
            # Only inside the folder mapped for exports: the page must never be able to
            # read anything else in the container.
            root = takeout_root().resolve()
            real = (path if path.is_absolute() else root / path).resolve()
            if real != root and root not in real.parents:
                raise ValueError(f"On a server, the export has to be in the folder mapped to {takeout_root()} "
                                 "(see the compose file). Put the zip files there, then try again.")
            path = real
        src = TakeoutSource(path)
        try:
            info = src.check()
        except Exception:
            src.close()
            raise
        if self.google:
            self.google.close()
        self.google, self.google_info, self.source_kind = src, info, "google"
        try:
            self._reset_engine()
        except ValueError:
            self.close_google()
            raise
        return info

    # ---------- Google Photos, read on the person's own computer by the page ----------
    def open_google_browser(self, zips, entries) -> dict:
        """The page chose Takeout zips on its computer and sends their file list. Returns
        which of Google's info files it should send next, or {"attached": True} when these
        are the same files as the export already open (e.g. the page was reloaded): then the
        page just starts answering file requests again, even mid-copy."""
        if not isinstance(zips, list) or not zips or not isinstance(entries, list):
            raise ValueError("Choose the Takeout .zip files first.")
        signature = sorted((str(z.get("name", "")), int(z.get("size") or 0)) for z in zips if isinstance(z, dict))
        if isinstance(self.google, BrowserTakeout) and self.google.signature == signature:
            return {"attached": True, "page": self.google.page_back()}
        if self.busy:
            raise ValueError("Wait for the current step to finish.")
        self.google_pending = BrowserTakeout(zips, entries)
        return {"attached": False, "need": self.google_pending.json_needed()}

    def add_google_json(self, items) -> dict:
        if not self.google_pending:
            raise ValueError("Choose the Takeout files again.")
        self.google_pending.add_json(items if isinstance(items, list) else [])
        return {"still_needed": len(self.google_pending.json_needed())}

    def finish_google_browser(self) -> dict:
        src, self.google_pending = self.google_pending, None
        if not src:
            raise ValueError("Choose the Takeout files again.")
        info = src.check()
        if self.google:
            self.google.close()
        self.google, self.google_info, self.source_kind = src, info, "google"
        try:
            self._reset_engine()
        except ValueError:
            self.close_google()
            raise
        if self.state:     # so "welcome back" can say which files to choose again
            names = sorted(z["name"] for z in src.zip_info)
            self.state.set_meta("takeout", json.dumps({
                "zips": len(names), "exported": info.get("exported"),
                "first": names[0] if names else "", "last": names[-1] if names else ""}))
        return {**info, "page": src.page}

    def browser_source(self) -> BrowserTakeout:
        if not isinstance(self.google, BrowserTakeout):
            raise ValueError("No Takeout files from this computer are open.")
        return self.google

    def close_google(self) -> None:
        if self.google:
            self.google.close()
        self.google, self.google_info = None, None
        if self.source_kind == "google":
            self._drop_engine()

    def source(self):
        """Whatever the photos come from right now, once it's connected."""
        if self.source_kind == "google":
            return self.google
        return self.icloud if self.icloud and self.icloud_status == "signed_in" else None

    def _drop_engine(self) -> None:
        if self.state:
            self.state.close()
        with RUN_LOCK:
            self._release_run()
        self.engine, self.state, self.run_id, self.scanned = None, None, None, False

    def _reset_engine(self) -> None:
        src = self.source()
        if not (self.immich and src):
            return
        if src is self.google:
            # One Google run per Immich account: item ids are stable across exports, so a
            # later export (or scheduled export) carries on from the same progress.
            who = (self.immich_info or {}).get("email") or (self.immich_info or {}).get("user") or ""
            state = State(f"google|{who}", self.immich.url, label="your Google Photos export")
            taken = ("This Google Photos export is already being moved to this Immich account in "
                     "another browser. Use that browser, or sign out there first.")
        else:
            state = State(self.icloud.apple_id or "", self.immich.url)
            taken = ("This iCloud account is already being moved in another browser. "
                     "Use that browser, or sign out there first.")
        run_id = state.path.stem
        with RUN_LOCK:
            owner = RUN_OWNERS.get(run_id)
            if owner and owner != self.sid and owner in SESSIONS:
                state.close()
                raise ValueError(taken)
            self._release_run()
            RUN_OWNERS[run_id] = self.sid
        if self.state:
            self.state.close()
        self.state, self.run_id = state, run_id
        self.engine = Engine(src, self.immich, self.state)
        self.scanned = False

    def _release_run(self) -> None:
        if self.run_id and RUN_OWNERS.get(self.run_id) == self.sid:
            RUN_OWNERS.pop(self.run_id, None)

    def need_engine(self) -> Engine:
        if not self.engine:
            raise ValueError("Sign in to Immich and choose where your photos are first.")
        return self.engine

    @property
    def busy(self) -> bool:
        return bool(self.engine and self.engine.busy)

    def shutdown(self) -> None:
        """Sign this session out of everything and forget it."""
        if self.engine:
            self.engine.stop()
        if self.icloud:
            self.icloud.close()
        if self.google:
            self.google.close()
        if self.immich:
            self.immich.logout()
        if self.state:
            self.state.close()
        with RUN_LOCK:
            self._release_run()
        self.icloud_status, self.icloud_error = "signed_out", ""
        self.google, self.google_info = None, None

    # ---------- view ----------
    def snapshot(self, my_runs: set[str] | None = None) -> dict:
        eng = self.engine
        if eng and eng.session_expired and not eng.busy and self.icloud_status == "signed_in":
            # Apple ended the sign-in mid-copy: show the sign-in form again. The
            # engine's message ("sign in again, then Continue") stays in the log.
            self.icloud_status = "signed_out"
        # Welcome back: desktop shows this computer's runs; a shared server only
        # the runs this browser took part in, so nobody sees anyone else's.
        past = []
        src = self.source()
        if not src:
            past = past_runs(None if self.mode == "desktop" else (my_runs or set()))
        out = {
            "version": __version__,
            "mode": self.mode,
            "past": past,
            "run_id": self.run_id,
            # Optional household default so nobody has to type the Immich address.
            "default_immich_url": os.environ.get("ICLOUD2IMMICH_IMMICH_URL", "").strip(),
            "immich": {"connected": bool(self.immich_info), **(self.immich_info or {}),
                       "url": self.immich.url if self.immich else None,
                       "with_password": bool(self.immich and self.immich.signed_in_with_password),
                       "keeps_info": bool(self.immich and getattr(self.immich, "keeps_api_metadata", False))},
            "source": self.source_kind,
            "can_delete": bool(src) and getattr(src, "can_delete", True),
            "google": {"ready": bool(self.google), **(self.google_info or {}),
                       "root": str(takeout_root()) if self.mode == "server" else None,
                       # files read by a page: how long since a page last asked for work
                       "page_seen_ago": round(time.time() - self.google.last_seen)
                       if isinstance(self.google, BrowserTakeout) else None,
                       # after reading: how the export's files became photos and videos
                       "report": {k: v for k, v in vars(self.google.report).items() if k != "albums"}
                       if self.google and self.scanned else None},
            "icloud": {"status": self.icloud_status,
                       "apple_id": self.icloud.apple_id if self.icloud else None,
                       "library": self.library_count,
                       "shared": getattr(self.icloud, "shared_count", 0) if self.icloud else 0,
                       "delivery": self.icloud.delivery_method() if self.icloud else None,
                       "error": self.icloud_error,
                       "checks": self.photos_checks,
                       "checked_ago": round(time.time() - self.photos_checked_at) if self.photos_checked_at else None},
            "scope": vars(self.scope),
            "scanned": self.scanned,
            "busy": self.busy,
            "progress": None, "summary": None, "failures": [],
        }
        if eng:
            p = eng.progress
            elapsed = max(time.time() - p.started, 0.001) if p.started else 0
            out["progress"] = {**{k: v for k, v in vars(p).items() if k != "samples"},
                               "log": p.log[-60:], "elapsed": elapsed, "rate": p.recent_rate(),
                               "stage_eta": p.stage_eta()}
            if p.job == "scanning" and p.phase == "done" and not self.scanned and eng.items:
                self.scanned = True
            out["scanned"] = self.scanned
            if self.scanned:
                out["summary"] = eng.summary(self.scope)
                out["failures"] = self.state.failures(50) if self.state else []
        return out


# ---------- sessions ----------
MODE = "desktop"                    # desktop | server, set in serve()
SESSIONS: dict[str, App] = {}
SESSIONS_LOCK = threading.RLock()   # re-entrant: get_session() may prune while holding it


def get_session(sid: str) -> App:
    if not SID_RE.match(sid or ""):
        raise PermissionError("missing session")
    with SESSIONS_LOCK:
        app = SESSIONS.get(sid)
        if app is None:
            if len(SESSIONS) >= MAX_SESSIONS:
                _prune(force_oldest=True)
            app = SESSIONS[sid] = App(sid)
        app.last_seen = time.time()
        return app


def end_session(sid: str) -> None:
    with SESSIONS_LOCK:
        app = SESSIONS.pop(sid, None)
    if app:
        app.shutdown()


def _idle_limit(a) -> float:
    """How long a quiet session is kept. A copy from files on the person's computer that
    paused because that computer went quiet (asleep, frozen tab) keeps its session much
    longer, so it carries on by itself when the computer wakes up."""
    eng = getattr(a, "engine", None)
    if eng and isinstance(getattr(a, "google", None), BrowserTakeout) \
            and eng.progress.job == "transferring" and eng.progress.pause_reason == "page":
        return PAGE_PAUSE_KEEP_SECONDS
    return IDLE_EXIT_SECONDS


def _expired(a, now: float) -> bool:
    """Whether to sign a session out: nobody has looked for a while and nothing is running.
    A big library takes most of an hour to read, and people walk away. If the read finished
    after the page was last seen, keep the session SCAN_DONE_KEEP_SECONDS from the end of
    the read, so coming back doesn't mean signing in and reading it all again."""
    if a.busy or now - a.last_seen <= _idle_limit(a):
        return False
    p = getattr(getattr(a, "engine", None), "progress", None)
    if p is not None and p.job == "scanning" and p.phase == "done" \
            and p.ended > a.last_seen and now - p.ended <= SCAN_DONE_KEEP_SECONDS:
        return False
    return True


def _prune(force_oldest: bool = False) -> int:
    """Sign out sessions nobody has looked at for a while (never mid-copy)."""
    now = time.time()
    with SESSIONS_LOCK:
        idle = [s for s, a in SESSIONS.items() if _expired(a, now)]
        if force_oldest and not idle:
            quiet = [(a.last_seen, s) for s, a in SESSIONS.items() if not a.busy]
            idle = [min(quiet)[1]] if quiet else []
        apps = [SESSIONS.pop(s) for s in idle]
    for a in apps:
        a.shutdown()
    return len(apps)


def overview() -> dict:
    """What's going on overall, without anyone's details (used by update scripts)."""
    with SESSIONS_LOCK:
        apps = list(SESSIONS.values())
    return {"version": __version__, "sessions": len(apps),
            # iCloud signed in (or partway: code sent, waiting for Photos), or a Google export open
            "signed_in": sum(a.source() is not None or a.icloud_status in ("needs_2fa", "photos_waiting")
                             for a in apps),
            "busy": sum(a.busy for a in apps)}


def _load_token(network: bool) -> str:
    """The access key that every page request must carry.

    - ICLOUD2IMMICH_TOKEN set: use it (lets an admin choose the key).
    - Server/Docker mode: create one on first start and keep it in the data
      folder, so the link printed in the log stays the same across restarts.
    - Desktop mode: a fresh key each launch; the app opens the browser itself.
    """
    fixed = os.environ.get("ICLOUD2IMMICH_TOKEN", "").strip()
    if fixed:
        if len(fixed) < 24:
            sys.exit("ICLOUD2IMMICH_TOKEN must be at least 24 characters long.")
        return fixed
    if network:
        f = data_dir() / "access-key.txt"
        try:
            saved = f.read_text().strip()
            if len(saved) >= 24:
                return saved
        except OSError:
            pass
        key = secrets.token_urlsafe(32)
        f.write_text(key + "\n")
        try:
            os.chmod(f, 0o600)
        except OSError:
            pass
        return key
    return secrets.token_urlsafe(24)


TOKEN = ""  # set in serve()
# True when serving on a network interface (Docker). The token is then the only
# gate, so the Host-header loopback check is skipped.
NETWORK_MODE = False


class Handler(BaseHTTPRequestHandler):
    server_version = "iCloudToImmich"

    def log_message(self, fmt, *args):  # keep the console quiet
        pass

    # ---------- helpers ----------
    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code: int, obj) -> None:
        self._send(code, json.dumps(obj, default=str).encode(), "application/json")

    def _host_ok(self) -> bool:
        if NETWORK_MODE:
            return True
        host = (self.headers.get("Host") or "").split(":")[0]
        return host in ("127.0.0.1", "localhost")

    def _authed(self) -> bool:
        return secrets.compare_digest(self.headers.get("X-Token", ""), TOKEN)

    # ---------- routes ----------
    def do_GET(self):
        if not self._host_ok():
            return self._send(403, b"forbidden", "text/plain")
        parts = urllib.parse.urlsplit(self.path)
        path = parts.path
        if path == "/api/overview":
            if not self._authed():
                return self._json(403, {"error": "bad token"})
            return self._json(200, overview())
        if path == "/api/state":
            if not self._authed():
                return self._json(403, {"error": "bad token"})
            try:
                app = get_session(self.headers.get("X-Session", ""))
            except PermissionError:
                return self._json(400, {"error": "missing session"})
            q = urllib.parse.parse_qs(parts.query)
            mine = {r for r in (q.get("runs", [""])[0]).split(",") if re.fullmatch(r"[0-9a-f]{16}", r)}
            with app.lock:
                return self._json(200, app.snapshot(mine))
        name = "index.html" if path in ("/", "/index.html") else path.lstrip("/")
        f = (static_dir() / name).resolve()
        if static_dir().resolve() not in f.parents or not f.is_file():
            return self._send(404, b"not found", "text/plain")
        ctype = mimetypes.guess_type(f.name)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype.endswith("javascript"):
            ctype += "; charset=utf-8"
        self._send(200, f.read_bytes(), ctype)

    def do_POST(self):
        if not self._host_ok() or not self._authed():
            return self._json(403, {"error": "forbidden"})
        try:
            app = get_session(self.headers.get("X-Session", ""))
        except PermissionError:
            return self._json(400, {"error": "missing session"})
        length = int(self.headers.get("Content-Length") or 0)
        parts = urllib.parse.urlsplit(self.path)
        route = parts.path
        if route == "/api/google/browser/chunk":
            # A piece of one photo or video, read by the page from a Takeout zip on its
            # computer. Raw bytes, not JSON, and not under the session lock: a big file
            # mustn't hold up the page's status checks.
            if length > 32 << 20:
                return self._json(413, {"error": "piece too big"})
            q = urllib.parse.parse_qs(parts.query)
            try:
                app.browser_source().receive(q.get("rid", [""])[0], int(q.get("offset", ["-1"])[0]),
                                             self.rfile.read(length))
                return self._json(200, {"ok": True})
            except ValueError as e:
                return self._json(400, {"error": str(e)})
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            return self._json(400, {"error": "bad json"})
        if route in ("/api/google/browser/next", "/api/google/browser/done"):
            # Also outside the session lock: "next" waits up to ~25 s for the copy to ask
            # for a file.
            try:
                if route == "/api/google/browser/next" and not isinstance(app.google, BrowserTakeout):
                    return self._json(200, {"request": None, "replaced": True})   # closed or changed
                src = app.browser_source()
                if route == "/api/google/browser/next":
                    page = str(body.get("page", ""))
                    if page != src.page:            # another page (or a reload) took over
                        return self._json(200, {"request": None, "replaced": True})
                    return self._json(200, {"request": src.next_request(page)})
                src.finish(str(body.get("rid", "")), body.get("error") or None,
                           str(body.get("kind") or "") or None)
                return self._json(200, {"ok": True})
            except ValueError as e:
                return self._json(400, {"error": str(e)})
        if route == "/api/quit":
            end_session(app.sid)
            self._json(200, {"ok": True})
            if MODE == "desktop":   # desktop: one person, one window -> close the app
                threading.Thread(target=_exit_soon, daemon=True).start()
            return
        try:
            with app.lock:
                result = self.dispatch(app, route, body)
            self._json(200, result if result is not None else {"ok": True})
        except (ImmichError, ICloudError, ValueError, RuntimeError) as e:
            # Log what the person was shown, so a report like "it said Photos isn't
            # available" can be checked in the logs. Never includes request bodies.
            print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {route}: {e}", flush=True)
            self._json(400, {"error": str(e)})
        except Exception as e:  # pragma: no cover - last-resort guard
            print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {route}: unexpected {e!r}", flush=True)
            self._json(500, {"error": f"Unexpected error: {e}"})

    def dispatch(self, app: App, route: str, b: dict):
        if route == "/api/immich":
            return app.connect_immich(b.get("url", ""), b.get("api_key", ""),
                                      b.get("email", ""), b.get("password", ""))
        if route == "/api/icloud/signin":
            return {"result": app.sign_in(b.get("apple_id", ""), b.get("password", ""))}
        if route == "/api/icloud/restart":
            app.restart_icloud()
            return {"ok": True}
        if route == "/api/icloud/retry":
            return {"result": app.retry_photos()}
        if route == "/api/icloud/code":
            result = app.code(str(b.get("code", "")))
            if result == "wrong":
                raise ValueError("That code didn't work. Check it and try again.")
            return {"result": result}
        if route == "/api/source":
            app.set_source(str(b.get("kind", "")))
            return {"ok": True}
        if route == "/api/google/find":
            return app.find_google()
        if route == "/api/google/open":
            return app.open_google(str(b.get("folder", "")))
        if route == "/api/google/close":
            app.close_google()
            return {"ok": True}
        if route == "/api/google/browser/open":
            return app.open_google_browser(b.get("zips"), b.get("entries"))
        if route == "/api/google/browser/json":
            return app.add_google_json(b.get("items"))
        if route == "/api/google/browser/ready":
            return app.finish_google_browser()
        if route == "/api/google/months":
            return {**app.need_engine().months(), "exported": (app.google_info or {}).get("exported")}
        if route == "/api/scan":
            app.scanned = False
            app.need_engine().start_scan()
            return None
        if route == "/api/scope":
            s = Scope(mode=b.get("mode", "all"), days=int(b.get("days") or 90),
                      start=b.get("start") or None, end=b.get("end") or None,
                      shared_library=b.get("shared_library", True) is not False)
            if s.mode not in ("all", "older_than", "range"):
                raise ValueError("Unknown scope.")
            app.scope = s
            return app.need_engine().summary(s)
        if route == "/api/transfer":
            app.need_engine().start_transfer(app.scope)
            return None
        if route == "/api/stop":
            app.need_engine().stop()
            return None
        if route == "/api/delete/preview":
            items = app.need_engine().deletable(app.scope)
            return {"count": len(items), "bytes": sum(i.total_size for i in items)}
        if route == "/api/delete":
            if str(b.get("confirm", "")).strip().upper() != "DELETE":
                raise ValueError('Type DELETE to confirm.')
            app.need_engine().start_delete(app.scope, int(b.get("count", -1)))
            return None
        raise ValueError("Unknown action.")


# ---------- desktop single-instance ----------
# Double-clicking the app again (e.g. after closing the browser tab) should reopen
# the running copy, not start a second one with its own sign-in.

def _running_file() -> Path:
    return data_dir() / "running.json"


def _existing_instance() -> str | None:
    """URL of an already-running desktop copy that answers, else None."""
    try:
        info = json.loads(_running_file().read_text())
        url = f"http://127.0.0.1:{int(info['port'])}"
        req = urllib.request.Request(url + "/api/overview", headers={"X-Token": info["token"]})
        with urllib.request.urlopen(req, timeout=2) as r:
            if r.status == 200:
                return f"{url}/#t={info['token']}"
    except Exception:
        pass
    return None


def _forget_instance() -> None:
    if not NETWORK_MODE:
        try:
            _running_file().unlink()
        except OSError:
            pass


def _shutdown_all() -> None:
    with SESSIONS_LOCK:
        apps = list(SESSIONS.values())
        SESSIONS.clear()
    for a in apps:
        a.shutdown()


def _exit_now() -> None:
    _shutdown_all()
    _forget_instance()
    os._exit(0)


def _exit_soon() -> None:
    time.sleep(0.5)
    _exit_now()


def _watchdog(desktop_exit: bool) -> None:
    started = time.time()
    while True:
        time.sleep(30)
        n = _prune()
        if n:
            print(f"Signed out {n} session{'s' if n > 1 else ''} after 20 minutes without use.", flush=True)
        # Desktop: when nobody's left, close the app (it's one person's window).
        if desktop_exit and not SESSIONS and time.time() - started > IDLE_EXIT_SECONDS:
            print("No activity for 20 minutes: closed.", flush=True)
            _exit_now()


def _say(*lines: str) -> None:
    for line in lines:
        print(line, flush=True)


def serve(open_browser: bool = True, port: int = 0, host: str = "127.0.0.1",
          idle_exit: bool = True, server_mode: bool | None = None) -> None:
    """server_mode defaults to "listening beyond this computer" (Docker).

    idle_exit: sign out idle sessions (and, on desktop, close when nobody's left).
    """
    global NETWORK_MODE, TOKEN, MODE
    NETWORK_MODE = host not in ("127.0.0.1", "localhost") if server_mode is None else server_mode
    MODE = "server" if NETWORK_MODE else "desktop"

    if not NETWORK_MODE:
        existing = _existing_instance()
        if existing:
            _say("iCloud to Immich is already running. Opening it in your browser.")
            if open_browser:
                webbrowser.open(existing)
            return

    TOKEN = _load_token(NETWORK_MODE)
    httpd = ThreadingHTTPServer((host, port), Handler)
    bar = "=" * 70
    if NETWORK_MODE:
        base = os.environ.get("ICLOUD2IMMICH_URL", "").strip().rstrip("/")
        link = f"{base}/#t={TOKEN}" if base else f"http://YOUR-SERVER-ADDRESS:PORT/#t={TOKEN}"
        _say(bar, f"  iCloud to Immich {__version__} is running.", "",
             "  Open this link in your web browser:", "", f"  {link}", "")
        if not base:
            _say("  Replace YOUR-SERVER-ADDRESS:PORT with this server's address and the",
                 "  port you chose (for example 192.168.1.10:8120).", "")
        _say("  Bookmark it, and share it with others in your household: everyone",
             "  signs in to their own Immich and iCloud, privately. The link stays the",
             "  same every time, and it works like a password: anyone on your network",
             "  with it can use the app.", bar)
    else:
        url = f"http://127.0.0.1:{httpd.server_port}/#t={TOKEN}"
        try:
            _running_file().write_text(json.dumps({"port": httpd.server_port, "token": TOKEN}))
        except OSError:
            pass
        _say(bar, f"  iCloud to Immich {__version__} is running.", "",
             "  Your web browser should open by itself. If it doesn't, copy this",
             "  link into your browser:", "", f"  {url}", "",
             "  Leave this window open while you use the app.",
             "  When you're finished, click 'Sign out and close' on the web page.", bar)
        if open_browser:
            threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    # Idle sessions are always signed out (on a shared server that's what keeps
    # nobody's iCloud sign-in lying around). idle_exit only decides whether the
    # desktop app also closes itself once nobody's using it.
    threading.Thread(target=_watchdog, args=(idle_exit and not NETWORK_MODE,), daemon=True).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        _shutdown_all()
        _forget_instance()
