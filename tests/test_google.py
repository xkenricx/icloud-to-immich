"""Google Photos end to end: finding the export, copying with captions and locations,
the months that are safe to delete by hand, and the server keeping to its export folder."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.request
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from app.engine import Engine, Scope  # noqa: E402
from app.icloud import Item, Part  # noqa: E402
from app.state import State  # noqa: E402
from app.takeout import TakeoutError, TakeoutSource, describe_folder, export_date, find_exports  # noqa: E402
from test_engine import FakeImmich, wait  # noqa: E402
from test_takeout import ROOT as T, body, build, side  # noqa: E402


class GoogleImmich(FakeImmich):
    """Fake Immich with metadata, like Immich 2.4+ (values set through the API stick)."""
    keeps_api_metadata = True

    def asset(self, aid):
        out = super().asset(aid)
        exif = self.assets[aid].get("exif") or {}
        out["exifInfo"] = {"description": exif.get("description", ""),
                           "latitude": exif.get("latitude"), "longitude": exif.get("longitude")}
        return out

    def update_asset(self, aid, **fields):
        super().update_asset(aid, **fields)
        exif = self.assets[aid].setdefault("exif", {})
        for k in ("description", "latitude", "longitude"):
            if k in fields:
                exif[k] = fields[k]


class FindingTheExportTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_export_date_comes_from_the_part_names(self):
        zips = [self.root / "takeout-20261201T081500Z-001.zip", self.root / "takeout-20261201T081500Z-002.zip"]
        for z in zips:
            z.write_bytes(b"")
        self.assertEqual(export_date(zips), datetime(2026, 12, 1, 8, 15, tzinfo=timezone.utc))

    def test_finds_exports_in_the_root_and_one_level_down(self):
        (self.root / "alex").mkdir()
        (self.root / "sam").mkdir()
        (self.root / "empty").mkdir()
        build(self.root / "alex")
        unzipped = self.root / "sam" / "Takeout" / "Google Photos" / "Photos from 2024"
        unzipped.mkdir(parents=True)
        found = {f["name"]: f for f in find_exports([self.root])}
        self.assertEqual(sorted(found), ["alex", "sam"])
        self.assertEqual(found["alex"]["zips"], 2)
        self.assertEqual(found["alex"]["exported"], "2026-11-10")
        self.assertTrue(found["sam"]["unzipped"])
        self.assertIsNone(describe_folder(self.root / "empty"))

    def test_tgz_exports_get_a_clear_message(self):
        (self.root / "takeout-20261201T081500Z-001.tgz").write_bytes(b"x")
        with self.assertRaises(TakeoutError) as ctx:
            TakeoutSource(self.root).check()
        self.assertIn(".zip", str(ctx.exception))

    def test_check_reports_parts_size_and_date(self):
        build(self.root)
        info = TakeoutSource(self.root).check()
        self.assertEqual((info["zips"], info["exported"]), (2, "2026-11-10"))
        self.assertGreater(info["bytes"], 0)


class LocationRuleTest(unittest.TestCase):
    """Google's location only when the file has none of its own."""

    def test_location_in_the_file_wins(self):
        with tempfile.TemporaryDirectory() as d:
            with zipfile.ZipFile(Path(d) / "takeout-20261201T000000Z-001.zip", "w") as zf:
                zf.writestr(T + "Photos from 2024/a.jpg", body("a"))
                zf.writestr(T + "Photos from 2024/a.jpg.supplemental-metadata.json",
                            side("a.jpg", 1714000000, lat=1.5, lon=2.5,
                                 geoDataExif={"latitude": 1.5, "longitude": 2.5}))
                zf.writestr(T + "Photos from 2024/b.jpg", body("b"))
                zf.writestr(T + "Photos from 2024/b.jpg.supplemental-metadata.json",
                            side("b.jpg", 1714000001, lat=3.5, lon=4.5,
                                 geoDataExif={"latitude": 0.0, "longitude": 0.0}))
            src = TakeoutSource(d)
            src.check()
            items = {i.filename: i for i in src.scan(lambda n, t: None)}
            src.close()
        self.assertNotIn("latitude", items["a.jpg"].info)              # the file has its own
        self.assertEqual((items["b.jpg"].info["latitude"], items["b.jpg"].info["longitude"]), (3.5, 4.5))


class GoogleCopyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name) / "export"
        self.dir.mkdir()
        build(self.dir)
        self.state = State("google|alex@example.com", "http://x", path=Path(self.tmp.name) / "s.sqlite")
        self.src = TakeoutSource(self.dir)
        self.src.check()

    def tearDown(self):
        self.src.close()
        self.state.close()
        self.tmp.cleanup()

    def run_copy(self, im):
        eng = Engine(self.src, im, self.state)
        eng.start_scan(); wait(eng)
        eng.start_transfer(Scope()); wait(eng)
        self.assertEqual(eng.progress.phase, "done", eng.progress.log)
        return eng

    def by_title(self, eng, title):
        return next(i for i in eng.items if i.info.get("title") == title)

    def test_caption_and_google_location_are_added(self):
        im = GoogleImmich()
        self.run_copy(im)
        updates = [f for _, f in im.updates]
        self.assertTrue(any(f.get("description") == "Beach day" for f in updates))
        self.assertTrue(any(f.get("latitude") == 47.6 and f.get("longitude") == -122.3 for f in updates))

    def test_already_in_immich_only_gets_what_it_is_missing(self):
        im = GoogleImmich()
        # IMG_0003 is already in Immich, with a caption the person wrote there
        with zipfile.ZipFile(self.dir / "takeout-20261110T000000Z-001.zip") as zf:
            raw = zf.read(T + "Photos from 2024/IMG_0003.jpg")
        pre = im.preload(raw)
        im.assets[pre]["exif"] = {"description": "My own caption"}
        self.run_copy(im)
        self.assertEqual(im.assets[pre]["exif"]["description"], "My own caption")   # not undone
        self.assertNotIn(pre, [aid for aid, f in im.updates if "description" in f])

    def test_older_immich_copies_photos_but_skips_captions(self):
        im = GoogleImmich()
        im.keeps_api_metadata = False
        eng = self.run_copy(im)
        self.assertEqual(im.updates, [])
        self.assertGreater(eng.progress.counts.get("info_skipped", 0), 0)
        self.assertTrue(any("Immich 2.4" in line for line in eng.progress.log))
        self.assertEqual(eng.summary(Scope())["verified"], eng.summary(Scope())["in_scope"])

    def test_nothing_offered_for_automatic_delete(self):
        eng = self.run_copy(GoogleImmich())
        self.assertEqual(eng.deletable(Scope()), [])


def dated(i, when, *, undated=False):
    it = Item(id=f"x{i}", filename=f"IMG_{i}.jpg", kind="image", taken=when,
              parts=[Part("original", f"IMG_{i}.jpg", 10)])
    if undated:
        it.info["no_info_file"] = True
    return it


class MonthsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = State("google|a", "http://x", path=Path(self.tmp.name) / "s.sqlite")

    def tearDown(self):
        self.state.close()
        self.tmp.cleanup()

    def engine(self, items, verified):
        eng = Engine(None, None, self.state)
        eng.items = sorted(items, key=lambda i: i.taken)
        for it in items:
            self.state.upsert_item(it)
            if it.id in verified:
                self.state.set_status(it.id, "verified")
        return eng

    def months(self, eng):
        return {m["month"]: m for m in eng.months()["months"]}

    def test_a_month_is_safe_only_when_everything_in_it_is_confirmed(self):
        utc = timezone.utc
        items = [dated(1, datetime(2024, 1, 10, tzinfo=utc)), dated(2, datetime(2024, 1, 20, tzinfo=utc)),
                 dated(3, datetime(2024, 3, 10, tzinfo=utc)), dated(4, datetime(2024, 3, 12, tzinfo=utc))]
        m = self.months(self.engine(items, {"x1", "x2", "x3"}))
        self.assertTrue(m["2024-01"]["safe"])
        self.assertEqual((m["2024-03"]["in_immich"], m["2024-03"]["total"], m["2024-03"]["safe"]), (1, 2, False))

    def test_a_photo_near_the_month_boundary_blocks_both_months(self):
        utc = timezone.utc
        # 2 Feb 05:00 UTC can be 1 Feb (or even 31 Jan) in the photo's own time zone
        items = [dated(1, datetime(2024, 1, 15, tzinfo=utc)), dated(2, datetime(2024, 2, 1, 5, tzinfo=utc)),
                 dated(3, datetime(2024, 2, 15, tzinfo=utc))]
        m = self.months(self.engine(items, {"x1", "x3"}))
        self.assertFalse(m["2024-01"]["safe"])                 # x2 might show in January in Google
        self.assertFalse(m["2024-02"]["safe"])

    def test_undated_photos_block_every_month_until_confirmed(self):
        utc = timezone.utc
        items = [dated(1, datetime(2024, 1, 10, tzinfo=utc)),
                 dated(9, datetime(2026, 12, 1, tzinfo=utc), undated=True)]
        res = self.engine(items, {"x1"}).months()
        self.assertEqual((res["undated"], res["undated_pending"]), (1, 1))
        self.assertEqual([m["month"] for m in res["months"]], ["2024-01"])   # not in a month of its own
        self.assertFalse(res["months"][0]["safe"])
        self.assertTrue(self.engine(items, {"x1", "x9"}).months()["months"][0]["safe"])


class ServerGoogleTest(unittest.TestCase):
    """The page can only open exports inside the folder mapped for them (server mode)."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        base = Path(cls.tmp.name)
        cls.root = base / "takeout"
        (cls.root / "alex").mkdir(parents=True)
        build(cls.root / "alex")
        (base / "outside").mkdir()
        build(base / "outside")
        cls.env = mock.patch.dict(os.environ, {"ICLOUD2IMMICH_DATA": str(base / "data"),
                                               "ICLOUD2IMMICH_TAKEOUT": str(cls.root)})
        cls.env.start()
        import demo_server  # noqa: F401  (fake Immich; patches takeout_roots to the root above)
        import app.server as server
        cls.server = server
        server.MODE, server.NETWORK_MODE, server.TOKEN = "server", True, "k" * 32
        cls.httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.httpd.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.server._shutdown_all()
        cls.env.stop()
        cls.tmp.cleanup()

    def call(self, sid, path, body=None):
        req = urllib.request.Request(self.base + path, data=None if body is None else json.dumps(body).encode(),
                                     method="GET" if body is None else "POST",
                                     headers={"X-Token": "k" * 32, "X-Session": sid, "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def immich(self, sid, name):
        self.assertEqual(self.call(sid, "/api/immich", {"url": "192.168.1.10:2283", "email": f"{name}@home",
                                                        "password": "pw"})[0], 200)

    def test_opens_an_export_inside_the_mapped_folder(self):
        sid = "google-inside-session-0001"
        self.immich(sid, "alex")
        self.assertEqual(self.call(sid, "/api/source", {"kind": "google"})[0], 200)
        found = self.call(sid, "/api/google/find", {})[1]["found"]
        self.assertEqual([f["name"] for f in found], ["alex"])
        code, info = self.call(sid, "/api/google/open", {"folder": "alex"})        # relative to the root
        self.assertEqual(code, 200, info)
        state = self.call(sid, "/api/state")[1]
        self.assertEqual((state["source"], state["google"]["ready"], state["can_delete"]), ("google", True, False))
        self.call(sid, "/api/quit", {})

    def test_refuses_anything_outside_the_mapped_folder(self):
        sid = "google-outside-session-001"
        self.immich(sid, "sam")
        for folder in ("../outside", str(Path(self.tmp.name) / "outside"), "/etc", "alex/../../outside"):
            code, body = self.call(sid, "/api/google/open", {"folder": folder})
            self.assertEqual(code, 400, folder)
            self.assertIn("folder mapped to", body["error"])
        self.assertFalse(self.call(sid, "/api/state")[1]["google"]["ready"])
        self.call(sid, "/api/quit", {})

    def test_each_immich_account_has_its_own_google_progress(self):
        a, b = "google-person-a-session-01", "google-person-b-session-01"
        self.immich(a, "pat")
        self.immich(b, "lee")
        for sid in (a, b):
            self.assertEqual(self.call(sid, "/api/google/open", {"folder": "alex"})[0], 200)
        runs = {self.call(sid, "/api/state")[1]["run_id"] for sid in (a, b)}
        self.assertEqual(len(runs), 2)
        overview = urllib.request.Request(self.base + "/api/overview", headers={"X-Token": "k" * 32})
        with urllib.request.urlopen(overview, timeout=10) as r:
            self.assertGreaterEqual(json.loads(r.read())["signed_in"], 2)   # update.sh waits for them
        for sid in (a, b):
            self.call(sid, "/api/quit", {})


if __name__ == "__main__":
    unittest.main()
