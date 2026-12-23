"""Immich side: a thin client over the handful of REST endpoints the app needs.

Tested against Immich v3.3.6.
"""

from __future__ import annotations

import base64
import secrets
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

import requests

UNREACHABLE = ("Can't reach Immich at {url}. Check that you typed the same address you use to "
               "open Immich in your browser, including the number after the colon (the port), "
               "and that the server is turned on.")
SSL_PROBLEM = ("Immich at {url} uses a security certificate this app doesn't trust. Try the same "
               "address starting with http:// instead of https://, or the address you use on your "
               "home network.")
LOCKED_OR_UNREADABLE = (
    "This photo is in your Immich Locked Folder, so this app can't check it, and it won't delete "
    "it from iCloud. Either check it in Immich yourself and delete it from iCloud by hand, or move "
    "it out of the Locked Folder, click Try again here, free up space in step 5, then move it back "
    "into the Locked Folder.")


class ImmichError(Exception):
    """Raised with a message that is safe to show the user as-is."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status       # the HTTP status, when Immich answered with an error


def sha1_b64(sha1_hex: str) -> str:
    return base64.b64encode(bytes.fromhex(sha1_hex)).decode()


class StreamingMultipart:
    """A multipart/form-data body (text fields + one file) that reads the file from
    disk in chunks as it's sent, so memory use stays small whatever the file size.

    Byte-for-byte the same layout `requests` produces for data=... files=...,
    which Immich already accepts.
    """

    def __init__(self, fields: dict[str, str], file_field: str, filename: str, path: Path,
                 boundary: str | None = None) -> None:
        self.boundary = boundary or secrets.token_hex(16)
        b = self.boundary.encode()
        head = b""
        for k, v in fields.items():
            head += (b"--" + b + b"\r\n"
                     + f'Content-Disposition: form-data; name="{k}"\r\n\r\n'.encode()
                     + str(v).encode() + b"\r\n")
        safe = filename.replace('"', "%22").replace("\r", "").replace("\n", "")
        head += (b"--" + b + b"\r\n"
                 + f'Content-Disposition: form-data; name="{file_field}"; filename="{safe}"\r\n\r\n'.encode())
        self._parts = [head, None, b"\r\n--" + b + b"--\r\n"]   # None = the file
        self._path = path
        self._size = path.stat().st_size
        self._fh = None
        self._i = 0
        self._buf = b""
        self.content_type = f"multipart/form-data; boundary={self.boundary}"

    def __len__(self) -> int:
        return len(self._parts[0]) + self._size + len(self._parts[2])

    def __enter__(self):
        self._fh = self._path.open("rb")
        return self

    def __exit__(self, *exc) -> None:
        if self._fh:
            self._fh.close()

    def read(self, n: int = -1) -> bytes:
        """File-like read(); requests/http.client call this with a block size."""
        if n is None or n < 0:
            n = 1 << 20
        out = b""
        while len(out) < n and self._i < 3:
            if self._i == 1:
                chunk = self._fh.read(n - len(out))
                if chunk:
                    out += chunk
                    continue
                self._i += 1
                continue
            if not self._buf:
                self._buf = self._parts[self._i]
            take = self._buf[: n - len(out)]
            out += take
            self._buf = self._buf[len(take):]
            if not self._buf:
                self._i += 1
        return out


class Immich:
    def __init__(self, url: str, api_key: str | None, timeout: float = 600) -> None:
        url = url.strip()
        if "://" not in url:
            url = "http://" + url
        # People paste whatever is in their address bar (".../photos", ".../albums/123",
        # ".../api"). Immich is always served at the root, so keep scheme + host + port.
        parts = urlsplit(url)
        if not parts.hostname:
            raise ImmichError("That doesn't look like a web address. It should look like 192.168.1.10:2283.")
        self.url = f"{parts.scheme}://{parts.netloc}"
        self.api = self.url + "/api"
        self.timeout = timeout
        self.s = requests.Session()
        self.s.headers["Accept"] = "application/json"
        if api_key:
            self.s.headers["x-api-key"] = api_key.strip()
        self.signed_in_with_password = False

    def _req(self, method: str, path: str, **kw):
        kw.setdefault("timeout", self.timeout)
        try:
            r = self.s.request(method, self.api + path, **kw)
        except requests.exceptions.SSLError as e:
            raise ImmichError(SSL_PROBLEM.format(url=self.url)) from e
        except requests.ConnectionError as e:
            raise ImmichError(UNREACHABLE.format(url=self.url)) from e
        except requests.Timeout as e:
            raise ImmichError("Immich took too long to answer.") from e
        if r.status_code == 401:
            if self.signed_in_with_password:
                raise ImmichError("Your Immich sign-in has ended. Sign in to Immich again in step 1, "
                                  "then click Continue.")
            raise ImmichError("Immich didn't accept that API key. Copy it again from Immich (Account "
                              "Settings → API Keys). If you can't see it any more, create a new one.")
        if r.status_code == 403:
            raise ImmichError("That API key is missing permissions. In Immich, create a new API key "
                              "and leave every permission switched on.")
        if r.status_code >= 400:
            raise ImmichError(f"Immich error {r.status_code} on {path}: {r.text[:200]}", r.status_code)
        return r.json() if r.content else None

    # ---------- signing in with an Immich account ----------
    def password_login_allowed(self) -> bool:
        """Public endpoint: False when the server only allows single sign-on (OAuth)."""
        try:
            r = self.s.get(self.api + "/server/features", timeout=15)
        except requests.exceptions.SSLError as e:
            raise ImmichError(SSL_PROBLEM.format(url=self.url)) from e
        except requests.RequestException as e:
            raise ImmichError(UNREACHABLE.format(url=self.url)) from e
        if r.status_code != 200:
            raise ImmichError(f"Something answered at {self.url}, but it isn't Immich. Check the "
                              "number after the colon: it should be the port Immich uses "
                              "(2283 is the usual one; on TrueNAS it's often 30041).")
        return bool(r.json().get("passwordLogin", True))

    def login(self, email: str, password: str) -> None:
        """Sign in like the Immich app does; the session shows up as a device in the
        user's Immich account until logout()."""
        if not self.password_login_allowed():
            raise ImmichError("This Immich server doesn't allow signing in with a password (it "
                              "probably uses single sign-on). Click 'Use an API key instead' below.")
        try:
            r = self.s.post(self.api + "/auth/login", timeout=30,
                            json={"email": email.strip(), "password": password})
        except requests.RequestException as e:
            raise ImmichError(UNREACHABLE.format(url=self.url)) from e
        if r.status_code in (400, 401):
            raise ImmichError("Immich didn't accept that email and password. Use the same ones you "
                              "sign in to Immich with.")
        if r.status_code >= 400:
            raise ImmichError(f"Immich couldn't sign you in (error {r.status_code}).")
        token = r.json().get("accessToken")
        if not token:
            raise ImmichError("Immich signed you in but didn't return a session. Try an API key instead.")
        self.s.headers["Authorization"] = f"Bearer {token}"
        self.signed_in_with_password = True

    def logout(self) -> None:
        """End a password session so it disappears from the user's device list."""
        if not self.signed_in_with_password:
            return
        try:
            self.s.post(self.api + "/auth/logout", timeout=10)
        except requests.RequestException:
            pass
        self.s.headers.pop("Authorization", None)
        self.signed_in_with_password = False

    # ---------- connection ----------
    def connect(self) -> dict:
        try:
            ping = self.s.get(self.api + "/server/ping", timeout=15)
        except requests.exceptions.SSLError as e:
            raise ImmichError(SSL_PROBLEM.format(url=self.url)) from e
        except requests.RequestException as e:
            raise ImmichError(UNREACHABLE.format(url=self.url)) from e
        if ping.status_code != 200 or "pong" not in ping.text:
            raise ImmichError(f"Something answered at {self.url}, but it isn't Immich. Check the "
                              "number after the colon: it should be the port Immich uses "
                              "(2283 is the usual one; on TrueNAS it's often 30041).")
        version = self._req("GET", "/server/version")
        me = self._req("GET", "/users/me")
        self.version = (int(version["major"]), int(version["minor"]), int(version["patch"]))
        return {"version": f"{version['major']}.{version['minor']}.{version['patch']}",
                "user": me.get("name") or me.get("email"), "email": me.get("email")}

    @property
    def keeps_api_metadata(self) -> bool:
        """Immich 2.4.0+ locks a description or location set through the API, so reading
        the file's own metadata afterwards can't overwrite it. Older versions can."""
        return getattr(self, "version", (0, 0, 0)) >= (2, 4, 0)

    # ---------- assets ----------
    def upload(self, path: Path, filename: str, taken: datetime, *, favorite: bool = False,
               visibility: str | None = None, live_video_id: str | None = None) -> tuple[str, str]:
        """Returns (asset id, "created" | "duplicate")."""
        when = taken.isoformat()
        data = {"fileCreatedAt": when, "fileModifiedAt": when, "filename": filename,
                "isFavorite": "true" if favorite else "false"}
        if visibility:
            data["visibility"] = visibility
        if live_video_id:
            data["livePhotoVideoId"] = live_video_id
        # Stream the multipart body from disk. `requests`' own files= encoder builds
        # the whole body in memory, which got the app OOM-killed on a 1.75 GB video
        # inside a 512 MB container.
        body = StreamingMultipart(data, "assetData", filename, path)
        with body:
            res = self._req("POST", "/assets", data=body,
                            headers={"Content-Type": body.content_type,
                                     "Content-Length": str(len(body))})
        return res["id"], res.get("status", "created")

    def asset(self, asset_id: str) -> dict:
        try:
            return self._req("GET", f"/assets/{asset_id}")
        except ImmichError as e:
            # Seen for real: a photo in the person's Locked Folder. Immich's duplicate check
            # still finds it by checksum, but reading it needs the Locked Folder PIN.
            if e.status == 400 and "asset.read" in str(e):
                raise ImmichError(LOCKED_OR_UNREADABLE, 400) from e
            raise

    def verify(self, asset_id: str, sha1_hex: str) -> bool:
        """True only if Immich holds this asset, not in trash, with exactly our bytes."""
        a = self.asset(asset_id)
        return a.get("checksum") == sha1_b64(sha1_hex) and not a.get("isTrashed", False)

    def check_present(self, items: list[tuple[str, str]]) -> dict[str, str | None]:
        """For (key, sha1 hex) pairs: Immich asset id holding those bytes (not trashed), else None."""
        out: dict[str, str | None] = {}
        for i in range(0, len(items), 500):
            batch = items[i:i + 500]
            res = self._req("POST", "/assets/bulk-upload-check",
                            json={"assets": [{"id": k, "checksum": sha1_b64(c)} for k, c in batch]})
            for r in res["results"]:
                present = r.get("action") == "reject" and r.get("reason") == "duplicate" \
                    and not r.get("isTrashed", False)
                out[r["id"]] = r.get("assetId") if present else None
        return out

    def link_live(self, image_id: str, video_id: str) -> None:
        self.update_asset(image_id, livePhotoVideoId=video_id)

    def update_asset(self, asset_id: str, **fields) -> None:
        """Change fields such as isFavorite, visibility or livePhotoVideoId on one asset.
        Immich 3.x takes PUT; its next major version moves this to PATCH, so fall back."""
        try:
            self._req("PUT", f"/assets/{asset_id}", json=fields)
        except ImmichError as e:
            if e.status not in (404, 405):
                raise
            self._req("PATCH", f"/assets/{asset_id}", json=fields)

    def stack(self, primary_id: str, other_id: str) -> None:
        self._req("POST", "/stacks", json={"assetIds": [primary_id, other_id]})

    # ---------- albums ----------
    def albums(self) -> dict[str, str]:
        return {a["albumName"]: a["id"] for a in self._req("GET", "/albums")}

    def create_album(self, name: str, asset_ids: list[str]) -> str:
        return self._req("POST", "/albums", json={"albumName": name, "assetIds": asset_ids})["id"]

    def add_to_album(self, album_id: str, asset_ids: list[str]) -> None:
        for i in range(0, len(asset_ids), 500):
            self._req("PUT", f"/albums/{album_id}/assets", json={"ids": asset_ids[i:i + 500]})
