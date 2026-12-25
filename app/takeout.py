"""Google Photos source: reads a Google Takeout export (zips, or an unzipped folder).

Same interface the engine uses for iCloud: scan() -> [Item], download() streams one
file and returns (bytes, sha1). Google offers no way for apps to delete photos, so
can_delete is False and the wizard guides the user through deleting by hand.

Format notes and quirks: docs/google-photos.md.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import shutil
import threading
import time
import zipfile
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Callable

from .icloud import ICloudError, ICloudSessionExpired, Item, Part

CHUNK = 1 << 20

# Everything Immich accepts (its own list of image and video types), so no photo or video
# Google kept is left behind. Anything else in the export is counted and named in step 3,
# never skipped silently.
IMAGE_EXT = {".jpg", ".jpeg", ".jpe", ".heic", ".heif", ".hif", ".png", ".gif", ".webp", ".avif",
             ".tif", ".tiff", ".bmp", ".jxl", ".jp2", ".psd", ".svg", ".insp",
             ".dng", ".cr2", ".cr3", ".crw", ".nef", ".nrw", ".arw", ".srf", ".sr2", ".orf", ".ori",
             ".raf", ".rw2", ".rwl", ".pef", ".srw", ".x3f", ".3fr", ".ari", ".cap", ".cin", ".dcr",
             ".erf", ".fff", ".iiq", ".k25", ".kdc", ".mrw", ".raw"}
VIDEO_EXT = {".mov", ".mp4", ".m4v", ".3gp", ".3gpp", ".avi", ".mkv", ".webm", ".mts", ".m2ts", ".m2t",
             ".mpg", ".mpeg", ".mpe", ".wmv", ".flv", ".vob", ".mxf", ".insv", ".mp"}
MEDIA_EXT = IMAGE_EXT | VIDEO_EXT

# Google's "-edited" suffix is translated into the account's language.
EDITED_SUFFIXES = ("-edited", "-bearbeitet", "-modifié", "-modifie", "-editado", "-modificato",
                   "-bewerkt", "-redigerad", "-redigeret", "-redigert", "-muokattu", "-edytowane",
                   "-upraveno", "-szerkesztett", "-düzenlendi", "-編集済み", "-已修改", "-편집됨")

SIDECAR_TAIL = ".supplemental-metadata"
DUP_JSON = re.compile(r"^(?P<base>.*?)\((?P<n>\d+)\)\.json$")    # IMG.jpg(1).json
PHOTOS_ROOT = "Google Photos/"
# Google names the parts takeout-20261216T181512Z-001.zip: the export's own timestamp. Some
# exports carry one more number (…Z-1-001.zip), and a browser that saves a part a second time
# adds " (1)" (…-002 (1).zip). Groups: timestamp, the extra number with its dash, part number.
ZIP_NAME = re.compile(r"^takeout-(\d{8}T\d{6}Z)((?:-\d+)?)-(\d+)(?: \(\d+\))?\.zip$", re.IGNORECASE)


def _zip_parts(folder: Path) -> list[Path]:
    try:
        return sorted(p for p in folder.iterdir() if p.is_file() and p.suffix.lower() == ".zip")
    except OSError:
        return []


def export_date(zips: list[Path]) -> datetime | None:
    """When Google made the export: from the part names, else the newest zip's date."""
    stamps = []
    for z in zips:
        m = ZIP_NAME.match(z.name)
        if m:
            try:
                stamps.append(datetime.strptime(m.group(1), "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc))
            except ValueError:
                pass
    if stamps:
        return max(stamps)
    try:
        return max(datetime.fromtimestamp(z.stat().st_mtime, timezone.utc) for z in zips) if zips else None
    except OSError:
        return None


def describe_folder(folder: Path) -> dict | None:
    """A quick look (no zip is opened): is this a folder of Takeout zips, or an unzipped export?"""
    zips = [z for z in _zip_parts(folder) if z.name.lower().startswith("takeout")]
    unzipped = (folder / "Takeout" / "Google Photos").is_dir() or (folder / "Google Photos").is_dir()
    if not zips and not unzipped:
        return None
    when = export_date(zips)
    return {"path": str(folder), "name": folder.name or str(folder), "zips": len(zips),
            "bytes": sum(z.stat().st_size for z in zips), "unzipped": unzipped and not zips,
            "exported": when.date().isoformat() if when else None}


def find_exports(roots: list[Path]) -> list[dict]:
    """Folders holding a Google Takeout export: each root and the folders directly inside it."""
    found, seen = [], set()
    for root in roots:
        if not root.is_dir():
            continue
        try:
            candidates = [root] + sorted(p for p in root.iterdir() if p.is_dir() and not p.name.startswith("."))
        except OSError:
            continue
        for folder in candidates:
            key = str(folder.resolve())
            if key in seen:
                continue
            seen.add(key)
            info = describe_folder(folder)
            if info:
                found.append(info)
    return found


class TakeoutError(ICloudError):
    """Safe to show the user as-is (reuses the engine's handling for source errors)."""


@dataclass
class _Entry:
    container: Path | None     # zip file, or None for an unzipped file on disk
    member: str                # path inside the zip, or the file path on disk
    size: int
    mtime: datetime


@dataclass
class _Media:
    folder: str
    name: str
    entry: _Entry
    used: bool = False


@dataclass
class ScanReport:
    zips: int = 0
    items: int = 0
    trashed_skipped: int = 0
    no_info_file: int = 0
    album_copies_merged: int = 0
    live_pairs: int = 0
    edited: int = 0
    albums: list = field(default_factory=list)
    # How the export's photo and video files (step 2's number) became items (step 3's):
    # files = items + with_photo + album_copies + trashed_skipped, exactly.
    files: int = 0
    with_photo: int = 0          # Live Photo videos and edited versions, kept with their photo
    album_copies: int = 0        # files of the copies Google puts in album folders, counted once
    # Files that are neither photos/videos Immich takes nor Google's info files: not copied,
    # but counted and named (".mod": 3), so nothing is left behind without a word.
    other_files: int = 0
    other_types: dict = field(default_factory=dict)


def _stem_ext(name: str) -> tuple[str, str]:
    p = PurePosixPath(name)
    return p.stem, p.suffix


def _is_media(name: str) -> bool:
    return PurePosixPath(name).suffix.lower() in MEDIA_EXT


def _sidecar_title_key(json_name: str) -> str:
    """'IMG_1.jpg.supplemental-metad.json' -> 'IMG_1.jpg' (also old and dup styles)."""
    base = json_name[:-5] if json_name.lower().endswith(".json") else json_name
    m = re.match(r"^(.*?)(\(\d+\))$", base)
    if m:
        base = m.group(1)
    # strip any (truncated) ".supplemental-metadata" tail
    for cut in range(len(SIDECAR_TAIL), 1, -1):
        if base.lower().endswith(SIDECAR_TAIL[:cut]):
            return base[: -cut]
    return base


class TakeoutSource:
    can_delete = False
    kind = "google"

    def __init__(self, folder: str | Path) -> None:
        self.folder = Path(folder).expanduser()
        self.apple_id = None           # the engine/state use this as the account label
        self.report = ScanReport()
        self._entries: dict[str, _Entry] = {}      # "folder/name" under Google Photos/
        self._parts: dict[tuple[str, str], _Entry] = {}
        self._zips: dict[Path, zipfile.ZipFile] = {}

    # ---------- discovery ----------
    def check(self) -> dict:
        """Find the export; raises with a plain message if it isn't one."""
        if not self.folder.is_dir():
            raise TakeoutError(f"Can't find the folder {self.folder}. Check the path.")
        if any(p.suffix.lower() in (".tgz", ".gz") for p in self.folder.iterdir() if p.is_file()) \
                and not _zip_parts(self.folder):
            raise TakeoutError("This export is in .tgz files, which this app can't read. Ask Google "
                               "for a new export and choose the .zip file type.")
        self._index()
        if not self._entries:
            raise TakeoutError("No Google Photos export found here. Put the Takeout .zip files "
                               "(takeout-…-001.zip, -002.zip, …) in this folder, all parts together.")
        zips = _zip_parts(self.folder)
        when = export_date(zips)
        return {"zips": self.report.zips, "files": sum(_is_media(k) for k in self._entries),
                "bytes": sum(z.stat().st_size for z in zips),
                "exported": when.date().isoformat() if when else None,
                "folder": str(self.folder), "name": self.folder.name or str(self.folder)}

    def _add(self, path_in_export: str, entry: _Entry) -> None:
        i = path_in_export.find(PHOTOS_ROOT)
        if i < 0:
            return
        rel = path_in_export[i + len(PHOTOS_ROOT):]
        if rel.count("/") != 1 or rel.endswith("/"):
            return                                   # only <folder>/<file>
        self._entries[rel] = entry

    def _index(self) -> None:
        self._entries.clear()
        zips = sorted(p for p in self.folder.iterdir() if p.suffix.lower() == ".zip")
        self.report.zips = len(zips)
        for z in zips:
            try:
                zf = zipfile.ZipFile(z)
            except zipfile.BadZipFile as e:
                raise TakeoutError(f"{z.name} isn't a complete zip file. It may still be "
                                   "downloading, or the download was cut off: download that "
                                   "part again.") from e
            self._zips[z] = zf
            for info in zf.infolist():
                if info.is_dir():
                    continue
                self._add(info.filename.replace("\\", "/"),
                          _Entry(z, info.filename, info.file_size, datetime(*info.date_time, tzinfo=timezone.utc)))
        # an already-unzipped export works too
        for f in self.folder.rglob("*"):
            if f.is_file() and f.suffix.lower() != ".zip":
                st = f.stat()
                self._add(f.relative_to(self.folder).as_posix(),
                          _Entry(None, str(f), st.st_size, datetime.fromtimestamp(st.st_mtime, timezone.utc)))

    def _read_json(self, entry: _Entry) -> dict | None:
        try:
            if entry.container is None:
                raw = Path(entry.member).read_bytes()
            else:
                raw = self._zips[entry.container].read(entry.member)
            data = json.loads(raw.decode("utf-8-sig"))
            return data if isinstance(data, dict) else None
        except (OSError, ValueError, KeyError):
            return None

    # ---------- scan ----------
    def scan(self, progress: Callable[[int, int], None]) -> list[Item]:
        if not self._entries:
            self._index()
        rep = self.report = ScanReport(zips=self.report.zips)
        folders: dict[str, dict[str, _Entry]] = {}
        for rel, e in self._entries.items():
            folder, name = rel.split("/", 1)
            folders.setdefault(folder, {})[name] = e

        merged: dict[tuple, Item] = {}
        # Progress counts photo and video files, the same number step 2 shows.
        total, done = sum(1 for rel in self._entries if _is_media(rel)), 0
        progress(0, total)
        for folder, files in sorted(folders.items()):
            album = None
            meta = files.get("metadata.json")
            if meta is not None:
                album = ((self._read_json(meta) or {}).get("title") or folder).strip() or folder
                rep.albums.append(album)
            media = {name: _Media(folder, name, e) for name, e in files.items() if _is_media(name)}
            sidecars = [(name, e) for name, e in files.items()
                        if name.lower().endswith(".json") and name != "metadata.json"]
            for name in files:
                if not _is_media(name) and not name.lower().endswith(".json"):
                    ext = PurePosixPath(name).suffix.lower() or "(no type)"
                    rep.other_files += 1
                    rep.other_types[ext] = rep.other_types.get(ext, 0) + 1

            def tick(i: int, base: int = done, cap: int = len(media)) -> None:
                progress(base + min(i, cap), total)
            for item, entries in self._folder_items(folder, media, sidecars, tick):
                key = (item.info.get("title", item.filename).lower(),
                       int(item.taken.timestamp()), item.parts[0].size)
                if key in merged:                       # same photo in a year folder and an album
                    rep.album_copies_merged += 1
                    target = merged[key]
                    # Keep every file either copy found (the edit or Live video may only
                    # sit next to one of them). A file both copies have stays the one
                    # already listed: their -edited files can differ (a real export had
                    # two one byte apart), and the download must be the listed one.
                    have = {p.role for p in target.parts}
                    for p in item.parts:
                        if p.role not in have:
                            target.parts.append(p)
                            self._parts[(target.id, p.role)] = entries[p.role]
                    target.favorite = target.favorite or item.favorite
                    target.hidden = target.hidden or item.hidden
                    for k, v in item.info.items():
                        target.info.setdefault(k, v)
                else:
                    target = merged[key] = item
                    for role, e in entries.items():
                        self._parts[(item.id, role)] = e
                if album and album not in target.albums:
                    target.albums.append(album)
            done += len(media)
            progress(done, total)
        items = sorted(merged.values(), key=lambda i: i.taken)
        rep.items = len(items)
        kept = sum(len(i.parts) for i in items)
        rep.files, rep.with_photo = total, kept - len(items)
        rep.album_copies = max(0, total - kept - rep.trashed_skipped)
        return items

    def _folder_items(self, folder: str, media: dict[str, _Media], sidecars,
                      tick: Callable[[int], None] | None = None) -> list[tuple[Item, dict[str, _Entry]]]:
        """Each item with the zip entry behind each of its parts. scan() registers the
        entries only for the parts the merged item keeps."""
        rep = self.report
        out: list[tuple[Item, dict[str, _Entry]]] = []
        # Look-ups built once per folder. Searching the whole folder for every photo
        # made a 4,000-file folder take 17 s, and a big library many minutes.
        videos: dict[str, list[_Media]] = {}             # stem -> videos with that stem, folder order
        longs: list[tuple[str, _Media, str, str]] = []   # names long enough to be cut short
        for name, m in media.items():
            stem, ext = _stem_ext(name)
            if ext.lower() in VIDEO_EXT:
                videos.setdefault(stem, []).append(m)
            if len(name) >= 40:
                longs.append((name, m, stem, ext))
        # Photos before videos, so a Live Photo's image claims its .MOV before the
        # .MOV's own sidecar (if any) turns it into a separate video.
        def photo_first(s):
            return (PurePosixPath(_sidecar_title_key(s[0])).suffix.lower() in VIDEO_EXT, s[0])
        for i, (json_name, entry) in enumerate(sorted(sidecars, key=photo_first), 1):
            if tick and i % 500 == 0:
                tick(i)
            data = self._read_json(entry)
            if not data or "title" not in data:
                continue
            m = self._match(folder, json_name, data["title"], media, longs)
            if m is None:
                continue
            if data.get("trashed"):
                m.used = True
                rep.trashed_skipped += 1
                continue
            out.append(self._make_item(m, data, media, videos))
        # files with no sidecar at all: still copied, never silently dropped
        for m in media.values():
            if m.used:
                continue
            m.used = True
            rep.no_info_file += 1
            it, entries = self._make_item(m, None, media, videos)
            it.info["no_info_file"] = True
            out.append((it, entries))
        return out

    def _match(self, folder: str, json_name: str, title: str, media: dict[str, _Media],
               longs: list[tuple[str, _Media, str, str]]) -> _Media | None:
        stem, ext = _stem_ext(title)
        dup = DUP_JSON.match(json_name)
        want = f"{stem}({dup.group('n')}){ext}" if dup else title
        hit = media.get(want)
        if hit and not hit.used:
            hit.used = True
            return hit
        # Long names are cut short in the export (around 47 characters): match a
        # truncated media name. Only names that long qualify, so a short
        # "IMG_1.jpg" can never be mistaken for "IMG_1 copy.jpg".
        wstem, wext = _stem_ext(want)
        for name, m, s, e in longs:
            if m.used:
                continue
            if e.lower() == wext.lower() and wstem.startswith(s) and not _edited_base(name):
                m.used = True
                return m
        return None

    def _make_item(self, m: _Media, data: dict | None, media: dict[str, _Media],
                   videos: dict[str, list[_Media]]) -> tuple[Item, dict[str, _Entry]]:
        rep = self.report
        stem, ext = _stem_ext(m.name)
        parts = [Part("original", m.name, m.entry.size)]
        entries = {"original": m.entry}

        # edited copy: IMG_1-edited.jpg next to IMG_1.jpg
        for suffix in EDITED_SUFFIXES:
            ed = media.get(f"{stem}{suffix}{ext}")
            if ed and not ed.used:
                ed.used = True
                parts.append(Part("edited", ed.name, ed.entry.size))
                entries["edited"] = ed.entry
                rep.edited += 1
                break
        # iPhone Live Photo uploaded to Google: IMG_1.HEIC + IMG_1.MOV
        if ext.lower() in IMAGE_EXT:
            for v in videos.get(stem, ()):
                if not v.used:
                    v.used = True
                    parts.append(Part("live_video", v.name, v.entry.size))
                    entries["live_video"] = v.entry
                    rep.live_pairs += 1
                    break

        taken = m.entry.mtime
        info: dict = {"title": (data or {}).get("title") or m.name, "folder": m.folder}
        if data:
            ts = (data.get("photoTakenTime") or {}).get("timestamp") \
                or (data.get("creationTime") or {}).get("timestamp")
            if ts:
                try:
                    taken = datetime.fromtimestamp(int(ts), timezone.utc)
                except (ValueError, OverflowError, OSError):
                    pass
            if (data.get("description") or "").strip():
                info["description"] = data["description"].strip()
            # Google's location, only when the file itself has none (geoDataExif is what
            # Google read from the file). A location in the file always wins.
            geo, in_file = data.get("geoData") or {}, data.get("geoDataExif") or {}
            if (geo.get("latitude") or geo.get("longitude")) \
                    and not (in_file.get("latitude") or in_file.get("longitude")):
                info["latitude"], info["longitude"] = geo.get("latitude"), geo.get("longitude")
        kind = "video" if ext.lower() in VIDEO_EXT else "image"
        item = Item(id=self._id_hint(m, data), filename=m.name, kind=kind, taken=taken, parts=parts,
                    favorite=bool((data or {}).get("favorited")),
                    hidden=bool((data or {}).get("archived")), info=info)
        return item, entries

    def _id_hint(self, m: _Media, data: dict | None) -> str:
        """Stable across re-exports: original name + date + size, not which zip it was in."""
        title = (data or {}).get("title") or m.name
        ts = ((data or {}).get("photoTakenTime") or {}).get("timestamp") or ""
        return "g" + hashlib.sha1(f"{title}|{ts}|{m.entry.size}".encode()).hexdigest()[:23]

    # ---------- download ----------
    def download(self, item_id: str, role: str, dest: Path) -> tuple[int, str]:
        entry = self._parts.get((item_id, role))
        if entry is None:
            raise TakeoutError("This file isn't in the export any more. Was a zip moved or deleted?")
        h, n = hashlib.sha1(), 0
        try:
            if entry.container is None:
                src = open(entry.member, "rb")
            else:
                src = self._zips[entry.container].open(entry.member)
            with src, dest.open("wb") as out:
                while chunk := src.read(CHUNK):
                    out.write(chunk)
                    h.update(chunk)
                    n += len(chunk)
        except (OSError, zipfile.BadZipFile, KeyError) as e:
            raise TakeoutError(f"Couldn't read this file from the export ({e}). The zip may be "
                               "damaged: download that part again.") from e
        return n, h.hexdigest()

    def delete(self, item_id: str) -> None:
        raise TakeoutError("Google doesn't let apps delete photos. Delete them in Google Photos instead.")

    def close(self) -> None:
        for zf in self._zips.values():
            zf.close()
        self._zips.clear()


def _edited_base(name: str) -> bool:
    stem, _ = _stem_ext(name)
    return any(stem.endswith(s) for s in EDITED_SUFFIXES)


def missing_parts(names: list[str]) -> list[str]:
    """Takeout parts that look missing: takeout-<stamp>-001.zip and -003.zip but no -002."""
    by_stamp: dict[str, set[int]] = {}
    for n in names:
        m = ZIP_NAME.match(n)
        if m:
            by_stamp.setdefault(m.group(1) + m.group(2), set()).add(int(m.group(3)))
    out = []
    for stamp, nums in sorted(by_stamp.items()):
        out += [f"takeout-{stamp}-{i:03d}.zip" for i in range(1, max(nums) + 1) if i not in nums]
    return out


class TakeoutPageGone(ICloudSessionExpired):
    """The page that reads the Takeout on the person's computer went away (closed, reloaded,
    computer asleep). Stop cleanly, like an expired iCloud sign-in, instead of marking
    every remaining photo as failed. If that same page comes back with its files, it
    starts the copy again by itself (pause_reason "page")."""
    pause_reason = "page"

    def __init__(self) -> None:
        ICloudError.__init__(self, "Copying paused: the page sending your Takeout files stopped answering "
                             "(it was closed, or the computer went to sleep). Nothing failed. If that page "
                             "is still open, the copy carries on by itself once the computer is awake again. "
                             "Otherwise choose the same Takeout files again in step 2, then click Continue. "
                             "Nothing that's already copied will be copied again.")


class TakeoutAccessLost(ICloudSessionExpired):
    """The page is there but couldn't read a file or send it (the computer was going to
    sleep, a frozen background tab, the network dropped). Not the zip's fault: pause like
    TakeoutPageGone instead of failing photos with "download it again"."""
    pause_reason = "page"

    def __init__(self) -> None:
        ICloudError.__init__(self, "Copying paused: your browser lost access to the Takeout files for a "
                             "moment, usually because this computer went to sleep or the page was put to "
                             "sleep in the background. Nothing failed. If this page is still open, the copy "
                             "carries on by itself once the computer is awake again. If it keeps pausing, "
                             "check the zips are still where you chose them (an external drive or a cloud "
                             "folder can go offline), choose them again in step 2, and click Continue.")


class BrowserTakeout(TakeoutSource):
    """A Takeout export read by the page on the person's own computer, not by the server.

    The page (zip.js) sends the zips' file list and Google's small info files up front, so
    scanning works exactly as for a folder. While copying, download() asks the page for one
    file at a time: the page reads it out of the zip and sends it in pieces. Nothing is
    copied to the server first, and the page has to stay open while it copies."""

    WAIT = 120            # seconds without any sign of the page before it counts as gone
    STALL = 30            # seconds a handed-out file may make no progress before it's handed out again
    via_browser = True

    def __init__(self, zips: list[dict], entries: list[dict]) -> None:
        super().__init__(Path("."))
        self.zip_info = [{"name": str(z.get("name", "")), "size": int(z.get("size") or 0)} for z in zips]
        self.signature = sorted((z["name"], z["size"]) for z in self.zip_info)
        self._listing = entries
        self._json: dict[tuple[str, str], str] = {}
        self._lock = threading.Condition()
        self._queue: deque[str] = deque()
        self._requests: dict[str, dict] = {}
        self.last_seen = time.time()
        self.closed = False
        # The page currently serving files. A page from before a reload can still have a
        # request waiting on the server; it must never be handed a file it can't send.
        self.page = secrets.token_hex(8)
        # Files the browser lost access to: the first time pauses the copy (the computer was
        # probably going to sleep); the same file again right after fails just that file.
        self._access_errors: dict[tuple[str, str], int] = {}
        self._index()

    # ---------- what the page sends up front ----------
    def _index(self) -> None:
        self._entries.clear()
        names = {z["name"] for z in self.zip_info}
        self.report.zips = len(self.zip_info)
        for e in self._listing:
            if not isinstance(e, dict):
                continue
            zip_name, path = str(e.get("zip", "")), str(e.get("path", "")).replace("\\", "/")
            if zip_name not in names or not path or path.endswith("/"):
                continue
            try:
                mtime = datetime.fromtimestamp(float(e.get("mtime") or 0) / 1000, timezone.utc)
            except (ValueError, OverflowError, OSError):
                mtime = datetime.fromtimestamp(0, timezone.utc)
            self._add(path, _Entry(zip_name, path, int(e.get("size") or 0), mtime))   # type: ignore[arg-type]

    def json_needed(self) -> list[dict]:
        return [{"zip": e.container, "path": e.member} for rel, e in self._entries.items()
                if rel.lower().endswith(".json") and (e.container, e.member) not in self._json]

    def add_json(self, items: list[dict]) -> None:
        for it in items:
            if isinstance(it, dict) and isinstance(it.get("text"), str):
                self._json[(str(it.get("zip", "")), str(it.get("path", "")))] = it["text"]

    def _read_json(self, entry: _Entry) -> dict | None:
        raw = self._json.get((entry.container, entry.member))     # type: ignore[arg-type]
        if raw is None:
            return None
        try:
            data = json.loads(raw.lstrip("﻿"))
        except ValueError:
            return None
        return data if isinstance(data, dict) else None

    def check(self) -> dict:
        if not self._entries:
            raise TakeoutError("There's no Google Photos export in the files you chose. Choose the Takeout "
                               ".zip files (takeout-…-001.zip, -002.zip, …), all parts together.")
        names = [z["name"] for z in self.zip_info]
        stamps = []
        for n in names:
            m = ZIP_NAME.match(n)
            if m:
                try:
                    stamps.append(datetime.strptime(m.group(1), "%Y%m%dT%H%M%SZ"))
                except ValueError:
                    pass
        return {"zips": len(names), "files": sum(_is_media(k) for k in self._entries),
                "bytes": sum(z["size"] for z in self.zip_info),
                "exported": max(stamps).date().isoformat() if stamps else None,
                "folder": "", "name": "this computer", "browser": True,
                "missing_parts": missing_parts(names)}

    # ---------- one file at a time, while copying ----------
    def download(self, item_id: str, role: str, dest: Path) -> tuple[int, str]:
        entry = self._parts.get((item_id, role))
        if entry is None:
            raise TakeoutError("This file isn't in the export any more. Were different Takeout files chosen?")
        req = {"rid": "", "zip": entry.container, "path": entry.member, "size": entry.size, "dest": dest,
               "fh": None, "sha": hashlib.sha1(), "n": 0, "done": threading.Event(), "error": None,
               "touched": time.time(), "taken": False}
        with self._lock:
            self._enqueue(req)
        try:
            while not req["done"].wait(1):
                now = time.time()
                if self.closed or now - self.last_seen > self.WAIT:
                    raise TakeoutPageGone()
                if req["taken"] and now - req["touched"] > self.STALL:
                    with self._lock:              # handed to a page that isn't sending it
                        self._enqueue(req)
        finally:
            with self._lock:
                self._requests.pop(req["rid"], None)
                if req["rid"] in self._queue:
                    self._queue.remove(req["rid"])
            if req["fh"]:
                req["fh"].close()
        name = PurePosixPath(entry.member).name
        if req["error"]:
            if req.get("kind") == "access":         # the browser lost the file or the network
                key = (item_id, role)
                self._access_errors[key] = self._access_errors.get(key, 0) + 1
                if self._access_errors[key] < 2:
                    raise TakeoutAccessLost()
                raise TakeoutError(f"Your browser couldn't read {name} from {entry.container} twice in a row "
                                   f"({req['error']}). If this computer stayed awake, that zip may be damaged: "
                                   "download that part again.")
            raise TakeoutError(f"Your browser couldn't read {name} from {entry.container} ({req['error']}). "
                               "That zip may be damaged: download it again.")
        self._access_errors.pop((item_id, role), None)
        if entry.size and req["n"] != entry.size:
            raise TakeoutError(f"{PurePosixPath(entry.member).name} arrived incomplete "
                               f"({req['n']} of {entry.size} bytes). Try again.")
        if req["n"] == 0 and not entry.size:
            dest.write_bytes(b"")
        return req["n"], req["sha"].hexdigest()

    def _enqueue(self, req: dict) -> None:
        """(Re)queue a file under a fresh id, so pieces from an earlier attempt are refused.
        Call with the lock held."""
        if req["rid"]:
            self._requests.pop(req["rid"], None)
            if req["rid"] in self._queue:
                self._queue.remove(req["rid"])
        if req["fh"]:
            req["fh"].close()
        req.update(rid=secrets.token_hex(8), fh=None, sha=hashlib.sha1(), n=0, taken=False, touched=time.time())
        self._requests[req["rid"]] = req
        self._queue.append(req["rid"])
        self._lock.notify_all()

    def next_request(self, page: str | None = None, timeout: float = 25) -> dict | None:
        """The page asks for work: the next file to send, waiting a little for one. Only the
        current page gets work: a request left over from before a reload gets nothing."""
        end = time.time() + timeout
        with self._lock:
            while True:
                if self.closed or (page is not None and page != self.page):
                    return None
                self.last_seen = time.time()
                if self._queue:
                    break
                left = end - time.time()
                if left <= 0:
                    return None
                self._lock.wait(min(left, 5))
            rid = self._queue.popleft()
            req = self._requests.get(rid)
            if not req:
                return None
            req["taken"], req["touched"] = True, time.time()
            return {"rid": rid, "zip": req["zip"], "path": req["path"], "size": req["size"]}

    def receive(self, rid: str, offset: int, data: bytes) -> None:
        req = self._requests.get(rid)
        if not req or not req["taken"]:
            raise ValueError("That file isn't wanted any more.")
        if offset != req["n"]:
            raise ValueError(f"Out of order: expected byte {req['n']}, got {offset}.")
        if req["fh"] is None:
            req["fh"] = Path(req["dest"]).open("wb")
        req["fh"].write(data)
        req["sha"].update(data)
        req["n"] += len(data)
        req["touched"] = self.last_seen = time.time()

    def finish(self, rid: str, error: str | None = None, kind: str | None = None) -> None:
        """kind "access": the browser lost the file or the network (not a bad zip)."""
        req = self._requests.get(rid)
        if not req:
            return
        if req["fh"]:
            req["fh"].close()
            req["fh"] = None
        req["error"] = (error or "")[:200] or None
        req["kind"] = kind if kind in ("access", "zip") else None
        req["done"].set()

    def page_back(self) -> str:
        """The same Takeout files were chosen again (e.g. after a reload): this page takes
        over. Anything handed to the old page goes back in the queue for the new one."""
        with self._lock:
            self.page = secrets.token_hex(8)
            self.last_seen = time.time()
            for req in [r for r in self._requests.values() if r["taken"]]:
                self._enqueue(req)
            self._lock.notify_all()             # wakes the old page's waiting request, which leaves
            return self.page

    def close(self) -> None:
        self.closed = True
        with self._lock:
            self._lock.notify_all()
