"""The transfer engine: scope -> copy + verify -> albums -> (optional) delete.

Safety rule, enforced in `deletable()` and re-checked against Immich right before
each delete: an iCloud item may be deleted only when EVERY file it has (photo,
Live Photo video, edited version) is in Immich, not in the trash, and byte-for-byte
identical (SHA-1) to what was downloaded from iCloud.
"""

from __future__ import annotations

import shutil
import tempfile
import threading
import time
import traceback
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from .icloud import ICloudError, ICloudSessionExpired, Item
from .immich import ImmichError

ROLE_ORDER = {"live_video": 0, "original": 1, "edited": 2}
MAX_FAILURES_IN_A_ROW = 10


def _utc(when: datetime) -> datetime:
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


@dataclass
class Scope:
    mode: str = "all"            # all | older_than | range
    days: int = 90
    start: str | None = None     # YYYY-MM-DD
    end: str | None = None
    shared_library: bool = True  # include photos from an iCloud Shared Library

    def matches(self, item: Item) -> bool:
        if not self.shared_library and getattr(item, "shared_library", False):
            return False
        taken = item.taken if item.taken.tzinfo else item.taken.replace(tzinfo=timezone.utc)
        if self.mode == "older_than":
            return taken < datetime.now(timezone.utc) - timedelta(days=int(self.days))
        if self.mode == "range":
            day = taken.date().isoformat()
            return (not self.start or day >= self.start) and (not self.end or day <= self.end)
        return True


@dataclass
class Progress:
    phase: str = "idle"          # idle | scanning | transferring | albums | deleting | done | stopped | error
    job: str = ""                # which job this progress belongs to: scanning | transferring | deleting
    done: int = 0
    total: int = 0
    bytes_done: int = 0
    bytes_total: int = 0
    # Copying: what was already safely in Immich before this run, so the page can count
    # the whole choice ("1,493 of 25,293") instead of restarting at 0 after Continue.
    base_done: int = 0
    base_total: int = 0
    base_bytes: int = 0
    # Why a copy stopped early: "signin" (Apple ended the sign-in) or "page" (the page
    # sending Takeout files went quiet; it carries on by itself when that page is back).
    pause_reason: str = ""
    # Reading the library goes in stages ("photos", then "albums" for iCloud, then
    # "saving"), each with its own done/total, so the page shows a bar and time left.
    stage: str = ""
    stage_started: float = 0.0
    detail: dict = field(default_factory=dict)   # e.g. which album is being read
    current: str = ""
    message: str = ""
    started: float = 0.0
    ended: float = 0.0           # when the job finished (done, stopped or failed)
    counts: dict = field(default_factory=dict)
    log: list = field(default_factory=list)
    samples: list = field(default_factory=list)   # (time, bytes_done), for the recent speed

    def sample(self) -> None:
        now = time.time()
        self.samples.append((now, self.bytes_done))
        while self.samples and now - self.samples[0][0] > 600:   # keep the last 10 minutes
            self.samples.pop(0)

    def recent_rate(self) -> float:
        """Bytes/second over the last few minutes; the overall average hides slowdowns."""
        if len(self.samples) >= 2 and self.samples[-1][0] - self.samples[0][0] >= 60:
            (t0, b0), (t1, b1) = self.samples[0], self.samples[-1]
            return (b1 - b0) / (t1 - t0)
        elapsed = time.time() - self.started if self.started else 0
        return self.bytes_done / elapsed if elapsed > 0 else 0.0

    def note(self, text: str) -> None:
        self.log.append(f"{time.strftime('%H:%M:%S')}  {text}")
        del self.log[:-200]

    def stage_eta(self) -> float | None:
        """Seconds left in the current reading stage, once there's enough to judge by."""
        if not self.stage_started or self.done <= 0 or self.done >= self.total:
            return None
        elapsed = time.time() - self.stage_started
        if elapsed < 8 or self.done / self.total < 0.01:
            return None
        return elapsed / self.done * (self.total - self.done)


class Engine:
    def __init__(self, icloud, immich, state) -> None:
        self.icloud, self.immich, self.state = icloud, immich, state
        self.items: list[Item] = []
        self.progress = Progress()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.session_expired = False   # set when Apple ended the sign-in mid-job

    # ---------- background job plumbing ----------
    @property
    def busy(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def _run(self, phase: str, fn: Callable[[], None]) -> None:
        if self.busy:
            raise RuntimeError("Something is already running.")
        self._stop.clear()
        self.progress = Progress(phase=phase, job=phase, started=time.time(), log=self.progress.log)

        def wrapper():
            try:
                fn()
                if self._stop.is_set():
                    self.progress.phase = "stopped"
                    self.progress.note("Stopped. Run again to pick up where it left off.")
                else:
                    self.progress.phase = "done"
            except (ICloudError, ImmichError) as e:
                self.progress.phase, self.progress.message = "error", str(e)
                self.progress.note(f"Error: {e}")
            except Exception as e:  # unexpected: keep the app alive and report
                self.progress.phase, self.progress.message = "error", f"Unexpected error: {e}"
                self.progress.note(traceback.format_exc(limit=3))
            self.progress.current = ""
            self.progress.ended = time.time()

        self._thread = threading.Thread(target=wrapper, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    # ---------- scan ----------
    def start_scan(self) -> None:
        def job():
            p = self.progress
            if hasattr(self.icloud, "on_note"):
                self.icloud.on_note = p.note        # e.g. a Shared Library it had to leave out

            def cb(n, total, stage="photos", detail=None):
                # time left is judged per stage, and again once a stage knows its total
                # (the albums are counted first, then read)
                if stage != p.stage or total != p.total:
                    p.stage_started = time.time()
                p.stage, p.done, p.total, p.detail = stage, n, total, detail or {}
            self.items = self.icloud.scan(cb)
            cb(0, len(self.items), "saving")
            self.state.upsert_items(self.items, progress=lambda n, t: cb(n, t, "saving"))
            p.note(f"Found {len(self.items)} items.")
        self._run("scanning", job)

    def summary(self, scope: Scope) -> dict:
        statuses = self.state.statuses()
        chosen = [i for i in self.items if scope.matches(i)]
        by = lambda s: [i for i in chosen if statuses.get(i.id, "pending") == s]  # noqa: E731
        albums = sorted({a for i in chosen for a in i.albums})
        copied = self.state.copied_ids()
        return {
            "library": len(self.items),
            "in_scope": len(chosen),
            "bytes": sum(i.total_size for i in chosen),
            "photos": sum(1 for i in chosen if i.kind == "image"),
            "videos": sum(1 for i in chosen if i.kind == "video"),
            "live": sum(1 for i in chosen if any(p.role == "live_video" for p in i.parts)),
            "edited": sum(1 for i in chosen if any(p.role == "edited" for p in i.parts)),
            "albums": albums,
            "verified": len(by("verified")),
            # of those: uploaded by this app; the rest were already in Immich
            "copied": sum(1 for i in by("verified") if i.id in copied),
            "failed": len(by("failed")),
            "deleted": len(by("deleted")),
            "pending": len(by("pending")),
            # iCloud Shared Library: how many are in the choice, and in the whole library
            "shared": sum(1 for i in chosen if getattr(i, "shared_library", False)),
            "library_shared": sum(1 for i in self.items if getattr(i, "shared_library", False)),
            "first": chosen[0].taken.date().isoformat() if chosen else None,
            "last": chosen[-1].taken.date().isoformat() if chosen else None,
            # whole-library span, so the page can offer only years that have photos
            "library_first": self.items[0].taken.date().isoformat() if self.items else None,
            "library_last": self.items[-1].taken.date().isoformat() if self.items else None,
        }

    # ---------- transfer ----------
    def start_transfer(self, scope: Scope) -> None:
        def job():
            statuses = self.state.statuses()
            chosen = [i for i in self.items if scope.matches(i)]
            todo = [i for i in chosen if statuses.get(i.id, "pending") not in ("verified", "deleted")]
            p = self.progress
            p.total, p.bytes_total = len(todo), sum(i.total_size for i in todo)
            p.base_total = len(chosen)
            p.base_done = len(chosen) - len(todo)
            p.base_bytes = sum(i.total_size for i in chosen) - p.bytes_total
            p.counts = {"verified": 0, "failed": 0, "already": 0}
            p.note(f"Copying {len(todo)} items to Immich.")
            if hasattr(self.icloud, "on_status"):
                self.icloud.on_status = lambda msg: setattr(p, "current", msg)
            p.sample()
            work = Path(tempfile.mkdtemp(prefix="icloud2immich-work-"))
            in_a_row = 0
            try:
                for item in todo:
                    if self._stop.is_set():
                        break
                    p.current = item.filename
                    try:
                        if self.transfer_item(item, work):
                            p.counts["already"] += 1
                        p.counts["verified"] += 1
                        in_a_row = 0
                    except ICloudSessionExpired as e:
                        # Not this item's fault: stop cleanly so the user can sign in
                        # again (or the page can come back), instead of marking
                        # everything left as failed.
                        self.session_expired = True
                        p.pause_reason = getattr(e, "pause_reason", "signin")
                        raise
                    except Exception as e:  # one bad item must never stop the whole copy
                        msg = str(e) if isinstance(e, (ICloudError, ImmichError)) \
                            else f"Unexpected problem: {e}"
                        self.state.set_status(item.id, "failed", msg)
                        p.counts["failed"] += 1
                        p.note(f"{item.filename}: {msg}")
                        in_a_row += 1
                        if in_a_row >= MAX_FAILURES_IN_A_ROW:
                            raise ICloudError(
                                f"Paused after {in_a_row} items in a row didn't copy. That usually "
                                "means iCloud, Immich or the network is having trouble. Check that "
                                f"Immich is up, then click Continue. Last problem: {msg}")
                    p.done += 1
                    p.bytes_done += item.total_size
                    p.sample()
            finally:
                shutil.rmtree(work, ignore_errors=True)
                if p.counts["already"]:
                    p.note(f"{p.counts['already']} were already in Immich: checked, not uploaded again.")
                if p.counts.get("info_skipped"):
                    p.note(f"{p.counts['info_skipped']} captions or locations from Google weren't added: "
                           "that needs Immich 2.4 or newer. The photos themselves are copied.")
            if not self._stop.is_set():
                self.progress.phase = "albums"
                self.sync_albums(scope)
        self._run("transferring", job)

    def transfer_item(self, item: Item, work: Path) -> bool:
        """Copy and verify every file of one item. Returns True when every file it had
        to handle was already in Immich, so nothing was uploaded."""
        ids: dict[str, str] = {}
        visibility = "archive" if item.hidden else None
        handled = reused = created = 0
        reused_roles: set[str] = set()
        for part in sorted(item.parts, key=lambda x: ROLE_ORDER[x.role]):
            row = self.state.part(item.id, part.role)
            if row is not None and row["verified"] and row["immich_id"]:
                ids[part.role] = row["immich_id"]
                continue
            handled += 1
            dest = work / f"{item.id[:16]}_{part.role}"
            try:
                size, sha1 = self.icloud.download(item.id, part.role, dest)
                if part.size and size != part.size:
                    where = "the Google export lists" if getattr(self.icloud, "kind", "") == "google" \
                        else "iCloud reported"
                    raise ICloudError(f"Download of {part.filename} didn't match the size {where} "
                                      f"({size} vs {part.size} bytes).")
                # Already in Immich with exactly these bytes (e.g. imported earlier with
                # immich-go or icloudpd)? Then use that copy instead of uploading again.
                # The checksum is still verified below, so the delete rule is unchanged.
                existing = self.immich.check_present([(part.role, sha1)]).get(part.role)
                if existing:
                    aid, status = existing, "existing"
                    self._adopt_existing(aid, part.role, item, ids)
                    reused += 1
                    reused_roles.add(part.role)
                elif part.role == "live_video":
                    aid, status = self.immich.upload(dest, part.filename, item.taken, visibility="hidden")
                elif part.role == "original":
                    aid, status = self.immich.upload(
                        dest, part.filename, item.taken, favorite=item.favorite,
                        visibility=visibility, live_video_id=ids.get("live_video"))
                    if status == "duplicate" and "live_video" in ids:
                        self.immich.link_live(aid, ids["live_video"])
                else:
                    aid, status = self.immich.upload(dest, part.filename, item.taken,
                                                     favorite=item.favorite, visibility=visibility)
                if status != "existing" and status != "duplicate":   # a new file in Immich
                    created += 1
                    self.state.set_how(item.id, "copied")
            finally:
                dest.unlink(missing_ok=True)
            ok = self.immich.verify(aid, sha1)
            self.state.set_part(item.id, part.role, sha1, aid, ok)
            if not ok:
                if self.immich.asset(aid).get("isTrashed"):
                    raise ImmichError(f"{part.filename} is in the Immich trash. Restore it in Immich "
                                      f"(Trash, then Restore) and try again, or empty it from the trash.")
                raise ImmichError(f"Immich's copy of {part.filename} doesn't match iCloud's.")
            ids[part.role] = aid

        primary = ids["original"]
        if "edited" in ids:
            try:
                self.immich.stack(ids["edited"], ids["original"])
                primary = ids["edited"]
            except ImmichError as e:
                self.progress.note(f"{item.filename}: copied, but couldn't stack edit with original ({e})")
        if handled:
            primary_role = "edited" if primary == ids.get("edited") else "original"
            self._apply_info(item, primary, fresh=primary_role not in reused_roles)
        self.state.set_status(item.id, "verified", None, primary_id=primary)
        if handled and not created:
            self.state.set_how(item.id, "already")      # only if no earlier try uploaded part of it
        return handled > 0 and created == 0

    def _apply_info(self, item: Item, asset_id: str, *, fresh: bool) -> None:
        """Caption and location the source knows but the file may not (Google keeps them
        in its info files). Only on Immich 2.4.0+, which locks values set this way so its
        own metadata reading can't overwrite them. A photo that was already in Immich only
        gets what it's missing, so nothing set in Immich is undone."""
        info = item.info or {}
        want: dict = {}
        if info.get("description"):
            want["description"] = info["description"]
        if info.get("latitude") is not None and info.get("longitude") is not None:
            want["latitude"], want["longitude"] = info["latitude"], info["longitude"]
        if not want:
            return
        if not getattr(self.immich, "keeps_api_metadata", False):
            self.progress.counts["info_skipped"] = self.progress.counts.get("info_skipped", 0) + 1
            return
        if not fresh:
            exif = self.immich.asset(asset_id).get("exifInfo") or {}
            if exif.get("description"):
                want.pop("description", None)
            if exif.get("latitude") is not None:
                want.pop("latitude", None)
                want.pop("longitude", None)
        if want:
            try:
                self.immich.update_asset(asset_id, **want)
            except ImmichError as e:
                self.progress.note(f"{item.filename}: copied, but its caption or location wasn't added ({e})")

    # ---------- months (for sources that can't delete, e.g. Google Photos) ----------
    def months(self) -> dict:
        """Per month: how many items the source has and how many are confirmed in Immich.

        "safe" means every item in that month is confirmed, and so is every item within
        14 hours of either end. Dates are UTC, but Google shows each photo in the time
        zone it was taken in (up to 14 hours away), so a photo from late on the 31st can
        sit in the next month here and in this month in Google Photos.

        Items without a known date (a Takeout file with no info file is dated by the
        export itself) could belong to any month in Google Photos, so no month is safe
        until every one of them is confirmed."""
        statuses = self.state.statuses()
        done = lambda i: statuses.get(i.id) in ("verified", "deleted")  # noqa: E731
        undated = [i for i in self.items if (i.info or {}).get("no_info_file")]
        dated = [i for i in self.items if not (i.info or {}).get("no_info_file")]
        undated_pending = sum(not done(i) for i in undated)
        margin = timedelta(hours=14)
        by: dict[str, dict] = {}
        for i in dated:
            m = by.setdefault(i.taken.strftime("%Y-%m"), {"total": 0, "in_immich": 0})
            m["total"] += 1
            m["in_immich"] += done(i)
        out = []
        for key in sorted(by):
            y, mo = int(key[:4]), int(key[5:])
            start = datetime(y, mo, 1, tzinfo=timezone.utc)
            end = datetime(y + (mo == 12), mo % 12 + 1, 1, tzinfo=timezone.utc)
            near = [i for i in dated if start - margin <= _utc(i.taken) < end + margin]
            out.append({"month": key, **by[key],
                        "safe": not undated_pending and all(done(i) for i in near)})
        return {"months": out, "undated": len(undated), "undated_pending": undated_pending}

    def _adopt_existing(self, aid: str, role: str, item: Item, ids: dict[str, str]) -> None:
        """Bring a file that was already in Immich in line with iCloud, without undoing
        anything the person set in Immich: link a Live Photo only if it isn't linked yet,
        and add (never remove) favorite and archive."""
        if role == "live_video":
            return
        asset = self.immich.asset(aid)
        changes: dict = {}
        if role == "original" and "live_video" in ids and not asset.get("livePhotoVideoId"):
            changes["livePhotoVideoId"] = ids["live_video"]
        if item.favorite and not asset.get("isFavorite"):
            changes["isFavorite"] = True
        if item.hidden and asset.get("visibility", "timeline") == "timeline":
            changes["visibility"] = "archive"
        if changes:
            self.immich.update_asset(aid, **changes)

    # ---------- albums ----------
    def sync_albums(self, scope: Scope) -> None:
        statuses = self.state.statuses()
        wanted: dict[str, list[str]] = {}
        for item in self.items:
            if not item.albums or not scope.matches(item):
                continue
            if statuses.get(item.id) not in ("verified", "deleted"):
                continue
            pid = self.state.primary_id(item.id)
            if pid:
                for name in item.albums:
                    wanted.setdefault(name, []).append(pid)
        if not wanted:
            return
        existing = self.immich.albums()
        for name, ids in wanted.items():
            self.progress.current = f"Album: {name}"
            if name in existing:
                self.immich.add_to_album(existing[name], ids)
            else:
                self.immich.create_album(name, ids)
            self.progress.note(f"Album '{name}': {len(ids)} items")

    # ---------- delete ----------
    def deletable(self, scope: Scope) -> list[Item]:
        """Items in scope whose every file is recorded as verified in Immich."""
        if not getattr(self.icloud, "can_delete", True):
            return []      # Google Photos: apps can't delete; the wizard guides the user instead
        out = []
        for item in self.items:
            if not scope.matches(item) or self.state.status(item.id) != "verified":
                continue
            if getattr(item, "shared_library", False):
                continue   # deleting it would remove it for everyone in the Shared Library
            rows = {r["role"]: r for r in self.state.parts(item.id)}
            if all(p.role in rows and rows[p.role]["verified"] and rows[p.role]["sha1"]
                   and rows[p.role]["immich_id"] for p in item.parts):
                out.append(item)
        return out

    def start_delete(self, scope: Scope, expected_count: int) -> None:
        candidates = self.deletable(scope)
        if len(candidates) != expected_count:
            raise RuntimeError("The number of items to delete changed. Review it again.")

        def job():
            p = self.progress
            p.total = len(candidates)
            p.counts = {"deleted": 0, "skipped": 0, "failed": 0}
            p.note("Re-checking every file against Immich before deleting.")
            def rows_for(item):
                roles = {pt.role for pt in item.parts}
                return [r for r in self.state.parts(item.id) if r["role"] in roles]

            keys = [(f"{item.id}|{r['role']}", r["sha1"]) for item in candidates for r in rows_for(item)]
            present = self.immich.check_present(keys)
            for item in candidates:
                if self._stop.is_set():
                    break
                p.current = item.filename
                rows = rows_for(item)
                safe = len(rows) == len(item.parts) and all(
                    present.get(f"{item.id}|{r['role']}") == r["immich_id"] for r in rows)
                if not safe:
                    p.counts["skipped"] += 1
                    self.state.set_status(item.id, "pending", "No longer verified in Immich; not deleted.")
                    p.note(f"{item.filename}: not in Immich any more, kept in iCloud.")
                else:
                    try:
                        self.icloud.delete(item.id)
                        self.state.mark_deleted(item.id)
                        p.counts["deleted"] += 1
                    except ICloudSessionExpired:
                        self.session_expired = True
                        raise
                    except Exception as e:
                        p.counts["failed"] += 1
                        p.note(f"{item.filename}: delete failed ({e})")
                p.done += 1
        self._run("deleting", job)
