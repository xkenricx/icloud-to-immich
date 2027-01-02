"""iCloud Photos side: sign-in with 2FA, library listing, streaming download, delete.

Wraps pyicloud (unofficial iCloud web API). Session cookies live in a per-run
temp folder that the app deletes when the user finishes; the password is held
only in memory for the sign-in call and never written anywhere.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import tempfile
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable

import requests
from pyicloud import PyiCloudService
from pyicloud.exceptions import (
    PyiCloud2FARequiredException,
    PyiCloudAccountLockedException,
    PyiCloudAPIResponseException,
    PyiCloudAuthRequiredException,
    PyiCloudFailedLoginException,
    PyiCloudServiceNotActivatedException,
    PyiCloudServiceUnavailable,
)
from pyicloud.services.photos_cloudkit.mappers import build_photo_resource, record_field_value
from pyicloud.services.photos_cloudkit.service import PhotoAsset

try:  # for fetching fresh links for a few photos at a time (see _refresh_some)
    from pyicloud.common.cloudkit import CKRecord, CKZoneIDReq
    from pyicloud.common.cloudkit.client import CloudKitApiError, CloudKitAuthError, CloudKitRateLimited
    from pyicloud.services.photos_cloudkit.mappers import record_name as _record_name
    from pyicloud.services.photos_cloudkit.service import PHOTO_DESIRED_KEYS
    _CAN_LOOKUP = True
except ImportError:  # pragma: no cover - another pyicloud: fall back to re-reading the library
    _CAN_LOOKUP = False

# Smart albums Apple builds automatically; Immich has its own equivalents.
SMART_ALBUMS = {
    "Library", "Videos", "Live", "Recently Deleted", "Hidden", "Favorites", "Bursts",
    "Panoramas", "Screenshots", "Slo-mo", "Time-lapse", "Selfies", "Portrait",
    "Long Exposure", "Animated", "Screen Recordings", "RAW", "Spatial", "Recently Saved",
    "Recents", "Imports", "Duplicates",
}

CHUNK = 1 << 20


class ICloudError(Exception):
    """Raised with a message that is safe to show the user as-is."""


class ICloudSessionExpired(ICloudError):
    """Apple ended the sign-in. Stop and ask the user to sign in again, rather
    than marking every remaining item as failed."""

    def __init__(self) -> None:
        super().__init__("Your iCloud sign-in has expired. Sign in again in step 2, then click "
                         "Continue. Nothing that's already copied will be copied again.")


_AUTH_ERRORS = (PyiCloudAuthRequiredException, PyiCloud2FARequiredException)

ADP_APPROVAL = ("If you use Advanced Data Protection, Apple asks once more on your iPhone, iPad or "
                "Mac, right after the code, to allow access to your iCloud data on the web: tap "
                "Allow within a minute.")


def photos_refused_message(error: BaseException) -> str:
    """Plain words for Apple refusing iCloud Photos after a sign-in.

    With Advanced Data Protection, Apple needs a second approval on a trusted device
    before a web session can read Photos (pyicloud's PCS consent step), and right after
    "Access iCloud Data on the Web" is turned on, Apple can still be preparing the library.
    Both surface as one generic "Photos service not available", with the reason inside."""
    chain, cur = [], error
    while cur is not None and len(chain) < 6:
        chain.append(cur)
        cur = cur.__cause__
    reasons = [str(c) for c in chain if str(c)]
    text = " ".join(reasons).lower()
    # You're signed in at this point; the page keeps the sign-in and checks again, so these
    # never ask for a new code.
    if "not finished indexing" in text:
        return ("Apple is still getting your photo library ready for the web. That happens after "
                "'Access iCloud Data on the Web' is turned on, or the first time a library is "
                "opened from the web. It often takes a minute or two, longer for a big library.")
    if any(isinstance(c, PyiCloudServiceNotActivatedException) for c in chain) \
            and "indexing" not in text:
        return ("iCloud Photos can't be reached from the web for this account. If Advanced Data "
                "Protection is on, turn on 'Access iCloud Data on the Web' in Settings > [your "
                "name] > iCloud on your iPhone.")
    detail = f" ({reasons[-1]})" if reasons else ""
    return f"Apple didn't open iCloud Photos yet{detail}. {ADP_APPROVAL}"


DOWNLOAD_TRIES = 3
# Apple's signed download links stop working after about an hour, so each photo's links
# are renewed a little before that. They're looked up by record name for the next
# LINK_BATCH photos at once, in one quick request (_refresh_some). Re-reading the whole
# library (~1 minute per 2,000 photos) is the fallback: with a big library it takes about
# as long as the links last (issue #4). pyicloud's single-photo lookup is never used: it
# misses and falls back to paging through the entire library, a full pass *per item*.
LINK_MAX_AGE = int(os.environ.get("ICLOUD2IMMICH_LINK_MAX_AGE", 40 * 60))   # seconds; env for testing
LINK_BATCH = 50
# Memory: pyicloud's full records take ~30-60 KB per photo, gigabytes for a big library
# (issue #4: 72,000 photos brought a server down). After reading, each photo keeps only
# its record names; whole records are fetched a batch at a time while copying, and at
# most LINK_CACHE are kept.
LINK_CACHE = 4 * LINK_BATCH
# Up to this many photos, a failed lookup falls back to re-reading the whole library, the
# way links were renewed before 0.4 (a few hundred MB at most at this size).
SMALL_LIBRARY = 10_000


@dataclass
class Part:
    """One file belonging to an iCloud item."""
    role: str            # "original" | "live_video" | "edited"
    filename: str
    size: int | None


@dataclass
class Item:
    id: str
    filename: str
    kind: str            # "image" | "video"
    taken: datetime
    parts: list[Part]
    favorite: bool = False
    hidden: bool = False
    albums: list[str] = field(default_factory=list)
    # Source-specific extras (Google Takeout: description, GPS, "no info file").
    info: dict = field(default_factory=dict)
    # In an iCloud Shared Library (shared with family): copied, but never deleted here,
    # since deleting it removes it for everyone in that library.
    shared_library: bool = False

    @property
    def total_size(self) -> int:
        return sum(p.size or 0 for p in self.parts)


def _edited_resource(asset: PhotoAsset):
    for prefix in ("resJPEGFull", "resVidFull"):
        res = build_photo_resource(
            key="edited", prefix=prefix, master_record=asset.asset_record,
            filename=asset.filename, item_type_extensions=PhotoAsset.FILE_TYPE_EXTENSIONS,
            is_live_photo=False, item_type_lookup=PhotoAsset.ITEM_TYPES)
        if res is not None and res.url:
            return res
    return None


def _flag(asset: PhotoAsset, name: str) -> bool:
    try:
        return record_field_value(asset.asset_record, name) == 1
    except Exception:  # field shapes vary between record kinds
        return False


class ICloud:
    def __init__(self) -> None:
        self._dir = Path(tempfile.mkdtemp(prefix="icloud2immich-"))
        self.api: PyiCloudService | None = None
        self.apple_id: str | None = None
        self._assets: dict[str, PhotoAsset] = {}    # photos kept whole (see LINK_CACHE)
        self._refs: dict[str, tuple] = {}           # the rest: (master record name, library)
        self._cached: OrderedDict = OrderedDict()   # referenced photos now kept whole, oldest first
        self._links_at = 0.0                     # when the whole library was last re-read
        self._fetched: dict[str, float] = {}     # when each photo's links were fetched
        self._order: list[str] = []              # photos in copying order (by date taken)
        self._pos: dict[str, int] = {}
        self.on_status: Callable[[str], None] | None = None   # engine shows this as "current"
        self.on_note: Callable[[str], None] | None = None     # engine adds this to the activity log
        self.shared_count = 0                    # photos in the iCloud Shared Library, if any

    # ---------- sign-in ----------
    def sign_in(self, apple_id: str, password: str) -> str:
        """Returns "ok" or "needs_2fa"."""
        try:
            self.api = PyiCloudService(apple_id, password, cookie_directory=str(self._dir))
        except PyiCloudAccountLockedException as e:
            raise ICloudError("Apple says this account is locked. Unlock it at iforgot.apple.com, then try again.") from e
        except PyiCloudFailedLoginException as e:
            raise ICloudError("Apple ID or password is wrong.") from e
        except PyiCloudAPIResponseException as e:
            raise ICloudError(f"Apple refused the sign-in: {e}") from e
        self.apple_id = apple_id
        if self.api.requires_2sa and not self.api.requires_2fa:
            raise ICloudError("This account uses Apple's old two-step verification, which isn't supported. "
                              "Upgrade to two-factor authentication in your Apple ID settings.")
        if self.api.requires_2fa:
            if not self.api.request_2fa_code():
                raise ICloudError("This account requires a hardware security key, which isn't supported yet.")
            return "needs_2fa"
        return "ok"

    def delivery_method(self) -> str:
        return getattr(self.api, "two_factor_delivery_method", "unknown") if self.api else "unknown"

    def verify_code(self, code: str) -> bool:
        assert self.api is not None
        if not self.api.validate_2fa_code(code.strip().replace(" ", "")):
            return False
        if not self.api.is_trusted_session:
            self.api.trust_session()
        return True

    def check_photos_access(self) -> int:
        """Touch the Photos service; returns the number of photos and videos, the
        iCloud Shared Library included (self.shared_count says how many are in it)."""
        assert self.api is not None
        try:
            mine = len(self.api.photos.all)
        except (PyiCloudServiceUnavailable, PyiCloudAPIResponseException) as e:
            # pyicloud wraps the real reason (PyiCloudServiceUnavailable "Photos service not
            # available" around e.g. "not finished indexing"), so look down the chain.
            raise ICloudError(photos_refused_message(e)) from e
        self.shared_count = sum(n for _, n in self._shared_libraries())
        return mine + self.shared_count

    def _shared_libraries(self) -> list[tuple]:
        """The iCloud Shared Libraries this account is in (usually none, at most one), with
        how many photos and videos each has. Apple keeps them apart from your own library,
        so they're read on their own. Shared *albums* are something else (reduced-size
        copies in Apple's shared-albums service) and aren't read here."""
        assert self.api is not None
        try:
            libraries = list(self.api.photos.libraries.values())
        except _AUTH_ERRORS:
            raise
        except Exception:  # noqa: BLE001 - without it, the account's own library still copies
            return []
        found = []
        for lib in libraries:
            if getattr(lib, "scope", None) != "shared-library":
                continue            # your own library, or the shared *albums* service
            try:
                found.append((lib, len(lib.all)))
            except _AUTH_ERRORS:
                raise
            except Exception:  # noqa: BLE001 - one that can't be counted is left out
                continue
        return found

    # ---------- listing ----------
    def scan(self, progress: Callable[[int, int], None]) -> list[Item]:
        assert self.api is not None
        photos = self.api.photos
        shared = self._shared_libraries()
        self.shared_count = sum(n for _, n in shared)
        # your own library first, then any Shared Library (it has no albums or Hidden)
        sources = [(photos.all, False, 0)] + [(lib.all, True, count) for lib, count in shared]
        total = len(photos.all) + self.shared_count
        items: dict[str, Item] = {}
        self._assets = {}

        def add(asset: PhotoAsset, hidden: bool, in_shared: bool = False) -> None:
            if asset.id in items:
                items[asset.id].hidden = items[asset.id].hidden or hidden
                return
            parts = []
            orig = asset.resources.get("original")
            if orig is None or not orig.url:
                return
            parts.append(Part("original", orig.filename, orig.size))
            if asset.is_live_photo:
                vid = asset.resources.get("original_video")
                if vid is not None and vid.url:
                    parts.append(Part("live_video", vid.filename, vid.size))
            edited = _edited_resource(asset)
            if edited is not None:
                stem = Path(orig.filename).stem
                parts.append(Part("edited", f"{stem}_edited{Path(edited.filename).suffix}", edited.size))
            items[asset.id] = Item(
                id=asset.id, filename=asset.filename,
                kind="video" if asset.item_type == "movie" else "image",
                taken=asset.asset_date, parts=parts,
                favorite=_flag(asset, "isFavorite"), hidden=hidden or _flag(asset, "isHidden"),
                shared_library=in_shared)
            lib = getattr(asset, "_library", None)
            if self._can_look_up(lib):
                self._refs[asset.id] = (asset.master_id, lib)   # a few hundred bytes, not ~50 KB
            else:                                   # no lookups: kept whole, renewed by re-reading
                self._assets[asset.id] = asset
                self._fetched[asset.id] = time.time()   # its links are good for about an hour

        self._fetched, self._refs, self._cached = {}, {}, OrderedDict()
        n = 0
        for album, in_shared, count in sources:
            added = []
            try:
                for asset in album:
                    n += 1
                    if asset.id not in items:
                        added.append(asset.id)
                    add(asset, hidden=False, in_shared=in_shared)
                    if n % 25 == 0:
                        progress(min(n, total), total)
            except _AUTH_ERRORS:
                raise
            except Exception as e:  # noqa: BLE001
                if not in_shared:
                    raise                           # your own library: reported as always
                # A Shared Library that can't be read is left out; your own still copies.
                for item_id in added:
                    items.pop(item_id, None)
                    self._refs.pop(item_id, None)
                    self._assets.pop(item_id, None)
                    self._fetched.pop(item_id, None)
                self.shared_count -= count
                if self.on_note:
                    self.on_note(f"The iCloud Shared Library couldn't be read ({e}), so it's left "
                                 "out this time. Your own library is read as usual.")
        albums = photos.albums
        if "Hidden" in albums:
            for asset in albums["Hidden"]:
                add(asset, hidden=True)
        progress(total, total)

        self._read_albums([a for a in albums if a.name not in SMART_ALBUMS], items, progress)
        self._links_at = time.time()
        found = sorted(items.values(), key=lambda i: i.taken)
        self._order = [i.id for i in found]
        self._pos = {item_id: k for k, item_id in enumerate(self._order)}
        return found

    @staticmethod
    def _read_albums(own: list, items: dict, progress: Callable) -> None:
        """Note each photo's albums. Albums are read one by one after the photos, which
        takes a while with a big library, so this is its own stage on the page. It's counted
        in photos (one quick count per album), so one big album doesn't stall the bar or
        make the time left climb, and the album being read is named."""
        if not own:
            return
        progress(0, 0, "albums", {"counting": True})
        try:
            sizes = [max(0, int(len(a))) for a in own]
        except Exception:  # noqa: BLE001 - the counts are only for the progress bar
            sizes = None
        in_albums = sum(sizes) if sizes else 0
        before = 0
        for k, album in enumerate(own, 1):
            name = album.name.strip() or "Untitled album"
            size = sizes[k - 1] if sizes else None

            def tell(seen: int) -> None:
                detail = {"album": name, "index": k, "albums": len(own), "seen": seen, "size": size}
                if sizes:
                    progress(min(before + seen, in_albums), in_albums, "albums", {**detail, "by": "photos"})
                else:
                    progress(k - 1, len(own), "albums", detail)

            tell(0)
            seen = 0
            for asset in album:
                seen += 1
                if asset.id in items and name not in items[asset.id].albums:
                    items[asset.id].albums.append(name)
                if seen % 100 == 0:
                    tell(seen if size is None else min(seen, size))
            before += size or 0
        if sizes:
            progress(in_albums, in_albums, "albums", {"by": "photos"})
        else:
            progress(len(own), len(own), "albums", {})

    # ---------- download / delete ----------
    def _url(self, item_id: str, role: str) -> str | None:
        asset = self._assets[item_id]
        if role == "original":
            return asset.download_url("original")
        if role == "live_video":
            return asset.download_url("original_video")
        res = _edited_resource(asset)
        return res.url if res else None

    @staticmethod
    def _can_look_up(lib) -> bool:
        """Whether this pyicloud library can look records up by name (the typed CloudKit
        client real sign-ins use). Otherwise its photos are kept whole and renewed by
        re-reading the whole library."""
        client = getattr(lib, "_client", None)
        return _CAN_LOOKUP and client is not None and callable(getattr(client, "lookup", None))

    def _lookup_library(self, item_id: str):
        """The pyicloud library where this photo's records can be looked up by name, or None."""
        ref = self._refs.get(item_id)
        if ref is not None:
            return ref[1]
        lib = getattr(self._assets.get(item_id), "_library", None)
        return lib if self._can_look_up(lib) else None

    def _master_id(self, item_id: str) -> str:
        ref = self._refs.get(item_id)
        return ref[0] if ref is not None else self._assets[item_id].master_id

    def _link_time(self, item_id: str) -> float:
        """When this photo's download links were fetched."""
        if self._lookup_library(item_id) is not None:
            return self._fetched.get(item_id, 0.0)
        return self._links_at

    def _refresh(self, item_id: str) -> None:
        """Fresh links for this photo: one quick lookup for it and the next ones to copy, or,
        where lookups aren't possible, one pass over the whole library. If the lookup fails
        for a referenced photo, a small library is re-read as before 0.4 (that's fine at its
        size); a big one isn't, since that brings back the gigabytes the references avoid."""
        if self._lookup_library(item_id) is not None and self._refresh_some(self._upcoming(item_id)):
            return
        if item_id in self._refs and len(self._refs) + len(self._assets) > SMALL_LIBRARY:
            raise ICloudError("iCloud didn't answer when asked for download links. Nothing was "
                              "lost: click Continue to try again.")
        self._refresh_all()

    def _upcoming(self, item_id: str) -> list[str]:
        """This photo and the ones right after it in copying order: one lookup's worth."""
        k = self._pos.get(item_id)
        return [item_id] if k is None else self._order[k:k + LINK_BATCH]

    def _refresh_some(self, ids: list[str]) -> bool:
        """Fresh download links (and change tags) for just these photos: their two records
        each (CPLMaster + CPLAsset) looked up by name, LINK_BATCH photos per request. Takes a
        second, where re-reading the library takes about 36 minutes for 72,000 photos.
        Returns False if iCloud wouldn't answer, so the caller can re-read instead."""
        groups: dict[int, tuple] = {}
        for item_id in ids:
            lib = self._lookup_library(item_id)
            if lib is not None:
                groups.setdefault(id(lib), (lib, []))[1].append(item_id)
        if not groups:
            return False
        for lib, lib_ids in groups.values():
            for start in range(0, len(lib_ids), LINK_BATCH):
                chunk = lib_ids[start:start + LINK_BATCH]
                names = [name for i in chunk for name in (self._master_id(i), i)]
                found = self._look_up(lib, names)
                if found is None:
                    return False
                asked = time.time()
                records = {_record_name(r): r for r in found if isinstance(r, CKRecord)}
                for i in chunk:
                    master, asset = records.get(self._master_id(i)), records.get(i)
                    if master is not None and asset is not None:
                        self._assets[i] = lib.asset_type(lib.service, master, asset, library=lib)
                        self._fetched[i] = asked
                        if i in self._refs:                 # kept whole for now; oldest go first
                            self._cached[i] = None
                            self._cached.move_to_end(i)
                while len(self._cached) > LINK_CACHE:
                    gone, _ = self._cached.popitem(last=False)
                    self._assets.pop(gone, None)
                    self._fetched.pop(gone, None)
                if os.environ.get("ICLOUD2IMMICH_DEBUG"):
                    print(f"[links] fresh links for {len(chunk)} photos in {time.time() - asked:.1f}s; "
                          f"{len(self._assets)} kept whole", flush=True)
        return True

    @staticmethod
    def _look_up(lib, names: list[str]):
        """One CloudKit lookup; the records, or None if iCloud wouldn't answer. Asked to slow
        down, it waits (up to 30 seconds) and tries once more."""
        for attempt in (1, 2):
            try:
                return lib._client.lookup(record_names=names, zone_id=CKZoneIDReq(**lib.zone_id),
                                          desired_keys=PHOTO_DESIRED_KEYS).records
            except CloudKitRateLimited as e:
                if attempt == 2:
                    return None
                time.sleep(min(getattr(e, "retry_after", None) or 5, 30))
            except (CloudKitAuthError, *_AUTH_ERRORS) as e:
                raise ICloudSessionExpired() from e
            except PyiCloudAPIResponseException as e:
                if getattr(e, "code", None) in (401, 421):
                    raise ICloudSessionExpired() from e
                return None
            except (CloudKitApiError, requests.RequestException):
                return None
        return None

    def _refresh_all(self) -> None:
        """Fresh download links (and change tags) for every item, in one library pass."""
        assert self.api is not None
        if self.on_status:
            minutes = max(1, round(len(self._assets) / 2000))
            self.on_status(f"Getting fresh download links from iCloud (about {minutes} "
                           f"minute{'' if minutes == 1 else 's'})…")
        fresh: dict[str, PhotoAsset] = {}
        try:
            for asset in self.api.photos.all:
                fresh[asset.id] = asset
            albums = self.api.photos.albums
            if "Hidden" in albums:
                for asset in albums["Hidden"]:
                    fresh.setdefault(asset.id, asset)
            if self.shared_count:
                for lib, _ in self._shared_libraries():
                    for asset in lib.all:
                        fresh.setdefault(asset.id, asset)
        except _AUTH_ERRORS as e:
            raise ICloudSessionExpired() from e
        except PyiCloudAPIResponseException as e:
            if getattr(e, "code", None) in (401, 421):
                raise ICloudSessionExpired() from e
            raise ICloudError("iCloud didn't answer when asked for fresh download links. Nothing "
                              "was lost: click Continue to try again.") from e
        now = time.time()
        for item_id in [*self._assets, *self._refs]:   # referenced ones too (small libraries)
            if item_id in fresh:
                self._assets[item_id] = fresh[item_id]
                self._fetched[item_id] = now
        self._links_at = now

    def _ensure_fresh(self, item_id: str) -> None:
        if item_id in self._refs:
            # referenced only: fetch its batch when first needed, and again before links expire
            if item_id not in self._assets or time.time() - self._fetched.get(item_id, 0.0) > LINK_MAX_AGE:
                self._refresh(item_id)
        elif item_id in self._assets and time.time() - self._link_time(item_id) > LINK_MAX_AGE:
            self._refresh(item_id)
        if item_id not in self._assets:
            raise ICloudError("This item is no longer in iCloud (it may have been deleted).")

    def download(self, item_id: str, role: str, dest: Path) -> tuple[int, str]:
        """Stream one part to dest; returns (bytes, sha1 hex).

        Links are renewed before they expire, a batch of photos at a time. If one still
        fails (pyicloud raises its own errors before we see the response, e.g. on a 410),
        renew it and retry; plain network errors get a short pause.
        """
        assert self.api is not None
        self._ensure_fresh(item_id)
        for attempt in range(1, DOWNLOAD_TRIES + 1):
            url = self._url(item_id, role)
            if not url:
                raise ICloudError(f"iCloud has no download link for the {role.replace('_', ' ')}.")
            try:
                resp = self.api.session.get(url, stream=True, timeout=120)
                if resp.status_code == 200:
                    h, n = hashlib.sha1(), 0
                    with resp, dest.open("wb") as fh:
                        for chunk in resp.iter_content(CHUNK):
                            fh.write(chunk)
                            h.update(chunk)
                            n += len(chunk)
                    return n, h.hexdigest()
                resp.close()
                link_problem = True
            except _AUTH_ERRORS as e:
                raise ICloudSessionExpired() from e
            except PyiCloudAPIResponseException:
                link_problem = True                 # expired/withdrawn link (e.g. 410)
            except requests.RequestException:
                link_problem = False                # network blip
            if attempt == DOWNLOAD_TRIES:
                break
            if link_problem and time.time() - self._link_time(item_id) > 120:
                self._refresh(item_id)              # this one and the next ones, or everything
            else:
                time.sleep(2 * attempt)
            if item_id not in self._assets:
                raise ICloudError("This item is no longer in iCloud (it may have been deleted).")
        raise ICloudError(f"iCloud wouldn't give a working download after {DOWNLOAD_TRIES} tries. "
                          "It stays in iCloud; try it again later.")

    def delete(self, item_id: str) -> None:
        self._ensure_fresh(item_id)                 # also refreshes the record's change tag
        for attempt in (1, 2):
            try:
                self._assets[item_id].delete()
                return
            except _AUTH_ERRORS as e:
                raise ICloudSessionExpired() from e
            except PyiCloudAPIResponseException:
                if attempt == 2:
                    raise ICloudError("iCloud refused to delete this item. It's still there.")
                self._refresh(item_id)              # stale change tag; reload and retry once

    def close(self) -> None:
        """Forget the session: delete cookies and drop references."""
        self.api = None
        self._assets, self._refs, self._cached = {}, {}, OrderedDict()
        shutil.rmtree(self._dir, ignore_errors=True)
