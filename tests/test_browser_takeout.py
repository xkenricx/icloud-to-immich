"""Google Takeout read by the page on the person's own computer (v0.3.0).

The page sends the zips' file list and the info files, then answers one file request at
a time while copying. Here a thread plays the page, reading the real zips with zipfile.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
import zipfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from app.engine import Engine, Scope  # noqa: E402
from app.state import State  # noqa: E402
from app.takeout import BrowserTakeout, TakeoutError, TakeoutPageGone, missing_parts  # noqa: E402
from test_engine import FakeImmich, wait  # noqa: E402
from test_takeout import build  # noqa: E402


def listing(folder: Path):
    """What the page sends first: each zip's name and size, and its file list."""
    zips, entries = [], []
    for z in sorted(folder.glob("*.zip")):
        zips.append({"name": z.name, "size": z.stat().st_size})
        with zipfile.ZipFile(z) as zf:
            for info in zf.infolist():
                if not info.is_dir():
                    entries.append({"zip": z.name, "path": info.filename, "size": info.file_size,
                                    "mtime": 1700000000000})
    return zips, entries


def info_files(folder: Path, need):
    out = []
    for n in need:
        with zipfile.ZipFile(folder / n["zip"]) as zf:
            out.append({"zip": n["zip"], "path": n["path"], "text": zf.read(n["path"]).decode("utf-8")})
    return out


class Page(threading.Thread):
    """Plays the page: asks for work and sends each file in small pieces."""

    def __init__(self, src: BrowserTakeout, folder: Path, piece=7):
        super().__init__(daemon=True)
        self.src, self.folder, self.piece, self.running, self.sent = src, folder, piece, True, 0

    def run(self):
        while self.running:
            req = self.src.next_request(timeout=0.5)
            if not req:
                continue
            with zipfile.ZipFile(self.folder / req["zip"]) as zf:
                data = zf.read(req["path"])
            for off in range(0, len(data), self.piece):
                self.src.receive(req["rid"], off, data[off:off + self.piece])
            self.src.finish(req["rid"])
            self.sent += 1


class BrowserTakeoutTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name) / "export"
        self.dir.mkdir()
        build(self.dir)
        self.state = State("google|alex@example.com", "http://x", path=Path(self.tmp.name) / "s.sqlite")

    def tearDown(self):
        self.state.close()
        self.tmp.cleanup()

    def source(self):
        zips, entries = listing(self.dir)
        src = BrowserTakeout(zips, entries)
        src.add_json(info_files(self.dir, src.json_needed()))
        self.assertEqual(src.json_needed(), [])
        return src

    def test_copies_everything_with_files_sent_by_the_page(self):
        src = self.source()
        info = src.check()
        self.assertEqual((info["zips"], info["browser"], info["missing_parts"]), (2, True, []))
        page = Page(src, self.dir)
        page.start()
        im = FakeImmich()
        eng = Engine(src, im, self.state)
        eng.start_scan(); wait(eng)
        eng.start_transfer(Scope()); wait(eng)
        page.running = False
        self.assertEqual(eng.progress.phase, "done", eng.progress.log)
        s = eng.summary(Scope())
        self.assertEqual((s["verified"], s["in_scope"]), (s["in_scope"], 9))
        self.assertGreaterEqual(page.sent, 9)
        self.assertEqual(s["albums"], ["Beach Trip"])

    def test_scanning_needs_no_page_at_all(self):
        src = self.source()
        items = src.scan(lambda n, t: None)
        self.assertEqual(len(items), 9)                  # same as reading the folder directly

    def test_a_page_that_goes_away_pauses_instead_of_failing_everything(self):
        src = self.source()
        src.WAIT = 0.5
        eng = Engine(src, FakeImmich(), self.state)
        eng.start_scan(); wait(eng)
        eng.start_transfer(Scope())
        for _ in range(100):
            if not eng.busy:
                break
            time.sleep(0.05)
        self.assertEqual(eng.progress.phase, "error")
        self.assertIn("choose the same takeout files again", eng.progress.message.lower())
        self.assertNotIn("failed", set(self.state.statuses().values()))   # still to copy, not failed

    def test_a_damaged_file_in_a_zip_fails_only_that_photo(self):
        src = self.source()
        bad = {"n": 0}

        class Flaky(Page):
            def run(self):
                while self.running:
                    req = self.src.next_request(timeout=0.5)
                    if not req:
                        continue
                    if bad["n"] == 0:
                        bad["n"] += 1
                        self.src.finish(req["rid"], "Invalid signature", "zip")    # zip.js: a bad entry
                        continue
                    with zipfile.ZipFile(self.folder / req["zip"]) as zf:
                        data = zf.read(req["path"])
                    self.src.receive(req["rid"], 0, data)
                    self.src.finish(req["rid"])

        page = Flaky(src, self.dir)
        page.start()
        eng = Engine(src, FakeImmich(), self.state)
        eng.start_scan(); wait(eng)
        eng.start_transfer(Scope()); wait(eng)
        page.running = False
        s = eng.summary(Scope())
        self.assertEqual((s["failed"], s["verified"]), (1, 8))
        self.assertIn("couldn't read", self.state.failures()[0]["error"])
        self.assertIn("download it again", self.state.failures()[0]["error"])

    class Sleepy(Page):
        """Loses access to the first file it's asked for `times` times (the computer going
        to sleep: Chrome says "network error"), then sends everything normally."""
        times = 1

        def run(self):
            first, lost = None, 0
            while self.running:
                req = self.src.next_request(timeout=0.5)
                if not req:
                    continue
                first = first or req["path"]
                if req["path"] == first and lost < self.times:
                    lost += 1
                    self.src.finish(req["rid"], "network error", "access")
                    continue
                with zipfile.ZipFile(self.folder / req["zip"]) as zf:
                    data = zf.read(req["path"])
                self.src.receive(req["rid"], 0, data)
                self.src.finish(req["rid"])

    def test_losing_access_pauses_and_the_copy_then_carries_on(self):
        # Ten photos once failed in a row with "zip may be damaged: download it again"
        # when a computer went to sleep mid-copy. Now it pauses with nothing failed, and
        # carries on when started again (the page does that by itself once it's back).
        src = self.source()
        page = self.Sleepy(src, self.dir)
        page.start()
        eng = Engine(src, FakeImmich(), self.state)
        eng.start_scan(); wait(eng)
        eng.start_transfer(Scope()); wait(eng)
        self.assertEqual((eng.progress.phase, eng.progress.pause_reason), ("error", "page"))
        self.assertIn("went to sleep", eng.progress.message)
        self.assertNotIn("failed", set(self.state.statuses().values()))
        eng.start_transfer(Scope()); wait(eng)
        page.running = False
        s = eng.summary(Scope())
        self.assertEqual((eng.progress.phase, s["failed"], s["verified"]), ("done", 0, 9))

    def test_the_same_file_lost_twice_in_a_row_fails_just_that_file(self):
        src = self.source()
        page = self.Sleepy(src, self.dir)
        page.times = 2
        page.start()
        eng = Engine(src, FakeImmich(), self.state)
        eng.start_scan(); wait(eng)
        eng.start_transfer(Scope()); wait(eng)
        self.assertEqual(eng.progress.pause_reason, "page")             # first time: pause
        eng.start_transfer(Scope()); wait(eng)                         # second time: fail it
        page.running = False
        s = eng.summary(Scope())
        self.assertEqual((eng.progress.phase, s["failed"], s["verified"]), ("done", 1, 8))
        self.assertIn("twice in a row", self.state.failures()[0]["error"])

    def test_a_copy_waiting_for_a_sleeping_computer_keeps_its_session(self):
        import types
        import app.server as server
        from app.engine import Progress
        src = self.source()
        waiting = types.SimpleNamespace(engine=types.SimpleNamespace(
            progress=Progress(job="transferring", pause_reason="page")), google=src)
        self.assertEqual(server._idle_limit(waiting), server.PAGE_PAUSE_KEEP_SECONDS)
        other = types.SimpleNamespace(engine=types.SimpleNamespace(
            progress=Progress(job="transferring", pause_reason="signin")), google=None)
        self.assertEqual(server._idle_limit(other), server.IDLE_EXIT_SECONDS)

    def test_pieces_out_of_order_are_refused(self):
        src = self.source()
        src.add_json([])
        req_box = {}

        def ask():
            req_box["req"] = src.next_request(timeout=2)
        items = src.scan(lambda n, t: None)
        item = items[0]
        t = threading.Thread(target=lambda: req_box.setdefault("err", self._dl(src, item)), daemon=True)
        t.start()
        ask()
        with self.assertRaises(ValueError):
            src.receive(req_box["req"]["rid"], 5, b"xx")          # expected offset 0
        src.finish(req_box["req"]["rid"], "stopped")
        t.join(3)

    def _dl(self, src, item):
        try:
            src.download(item.id, "original", Path(self.tmp.name) / "x.bin")
        except TakeoutError as e:
            return e

    def test_a_reload_mid_copy_hands_the_file_to_the_new_page(self):
        """Real bug found in a browser test: the old page's waiting request took the first
        file after a reload and the copy hung. Now the new page gets it."""
        src = self.source()
        item = src.scan(lambda n, t: None)[0]
        old_page = src.page
        result = {}
        t = threading.Thread(target=lambda: result.setdefault("r", src.download(item.id, "original",
                             Path(self.tmp.name) / "x.bin")), daemon=True)
        t.start()
        stale = src.next_request(old_page, timeout=2)            # the old page grabbed it...
        self.assertIsNotNone(stale)
        new_page = src.page_back()                               # ...then the page reloaded
        self.assertIsNone(src.next_request(old_page, timeout=0.2))
        with self.assertRaises(ValueError):
            src.receive(stale["rid"], 0, b"x")                   # the old attempt is refused
        req = src.next_request(new_page, timeout=2)
        self.assertEqual(req["path"], stale["path"])
        with zipfile.ZipFile(self.dir / req["zip"]) as zf:
            data = zf.read(req["path"])
        src.receive(req["rid"], 0, data)
        src.finish(req["rid"])
        t.join(5)
        self.assertEqual(result["r"][0], len(data))

    def test_a_handed_out_file_that_never_arrives_is_handed_out_again(self):
        src = self.source()
        src.STALL = 0.5
        item = src.scan(lambda n, t: None)[0]
        result = {}
        t = threading.Thread(target=lambda: result.setdefault("r", src.download(item.id, "original",
                             Path(self.tmp.name) / "y.bin")), daemon=True)
        t.start()
        first = src.next_request(src.page, timeout=2)            # taken, then nothing arrives
        again = src.next_request(src.page, timeout=5)            # handed out again
        self.assertNotEqual(first["rid"], again["rid"])
        with zipfile.ZipFile(self.dir / again["zip"]) as zf:
            data = zf.read(again["path"])
        src.receive(again["rid"], 0, data)
        src.finish(again["rid"])
        t.join(5)
        self.assertEqual(result["r"][0], len(data))

    def test_no_photos_in_the_chosen_files(self):
        src = BrowserTakeout([{"name": "other.zip", "size": 10}], [{"zip": "other.zip", "path": "docs/a.txt", "size": 3}])
        with self.assertRaises(TakeoutError):
            src.check()

    def test_missing_parts_are_named(self):
        names = ["takeout-20261201T000000Z-001.zip", "takeout-20261201T000000Z-003.zip"]
        self.assertEqual(missing_parts(names), ["takeout-20261201T000000Z-002.zip"])
        self.assertEqual(missing_parts(names[:1]), [])
        # A part saved twice by the browser is still that part, not a gap.
        self.assertEqual(missing_parts(names + ["takeout-20261201T000000Z-002 (1).zip"]), [])
        # The longer form some exports use: each extra number is its own set of parts.
        longer = ["takeout-20261201T000000Z-1-001.zip", "takeout-20261201T000000Z-1-003.zip",
                  "takeout-20261201T000000Z-2-001.zip"]
        self.assertEqual(missing_parts(longer), ["takeout-20261201T000000Z-1-002.zip"])

    def test_export_date_read_from_any_part_name(self):
        name = "takeout-20261201T101500Z-1-002 (1).zip"
        src = BrowserTakeout([{"name": name, "size": 100}],
                             [{"zip": name, "path": "Takeout/Google Photos/Photos from 2024/a.jpg",
                               "size": 3, "mtime": 1700000000000}])
        info = src.check()
        self.assertEqual((info["exported"], info["files"]), ("2026-12-01", 1))
        self.assertEqual(info["missing_parts"], ["takeout-20261201T101500Z-1-001.zip"])   # only 002 chosen

    @staticmethod
    def big_folder(n_photos: int) -> BrowserTakeout:
        """One year folder: photos with info files, every third one a Live Photo with its .MOV."""
        name, entries, texts = "takeout-20261201T000000Z-001.zip", [], []
        for i in range(n_photos):
            base = f"Takeout/Google Photos/Photos from 2019/IMG_{i:05d}"
            photo = base + (".HEIC" if i % 3 == 0 else ".JPG")
            entries.append({"zip": name, "path": photo, "size": 1000 + i, "mtime": 1700000000000})
            if i % 3 == 0:
                entries.append({"zip": name, "path": base + ".MOV", "size": 900, "mtime": 1700000000000})
            entries.append({"zip": name, "path": photo + ".supplemental-metadata.json", "size": 200,
                            "mtime": 1700000000000})
            texts.append({"zip": name, "path": photo + ".supplemental-metadata.json", "text": json.dumps(
                {"title": photo.rsplit("/", 1)[1], "photoTakenTime": {"timestamp": str(1560000000 + i)}})})
        src = BrowserTakeout([{"name": name, "size": 1}], entries)
        src.add_json(texts)
        return src

    def test_big_folders_read_quickly(self):
        # Matching once searched the whole folder for every photo: 4,000 files took 17 s,
        # a 25,000-photo library many minutes. With look-ups it is well under a second.
        src = self.big_folder(6000)
        t0 = time.monotonic()
        items = src.scan(lambda done, total: None)
        self.assertLess(time.monotonic() - t0, 5)
        self.assertEqual(len(items), 6000)
        self.assertEqual(sum(1 for it in items if any(p.role == "live_video" for p in it.parts)), 2000)
        # step 2 counts 8,000 files; step 3 shows 6,000 photos: the 2,000 videos go with their photo
        rep = src.report
        self.assertEqual((rep.files, rep.items, rep.with_photo, rep.album_copies), (8000, 6000, 2000, 0))

    def test_progress_counts_the_photo_and_video_files(self):
        src = self.big_folder(1200)               # 1,200 photos + 400 Live Photo videos
        seen = []
        src.scan(lambda done, total: seen.append((done, total)))
        self.assertEqual(seen[0], (0, 1600))
        self.assertEqual(seen[-1], (1600, 1600))
        self.assertGreater(len(seen), 3)          # moves within a big folder, not only at its end
        self.assertEqual(seen, sorted(seen))


class ServerBrowserFlowTest(unittest.TestCase):
    """The whole thing over HTTP, the way the page talks to the server."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        base = Path(cls.tmp.name)
        cls.export = base / "export"
        cls.export.mkdir()
        build(cls.export)
        cls.env = mock.patch.dict(os.environ, {"ICLOUD2IMMICH_DATA": str(base / "data"),
                                               "ICLOUD2IMMICH_TAKEOUT": str(base / "none")})
        cls.env.start()
        import app.server as server
        cls.server = server
        # Importing demo_server swaps in fakes and turns off the size check for every test that
        # runs after it. Save what it touches so tearDownClass can put it all back.
        cls.saved = {name: getattr(server, name) for name in ("ICloud", "Immich", "MODE", "NETWORK_MODE", "TOKEN")}
        cls.saved_roots = server.App.takeout_roots
        cls.saved_transfer = server.Engine.transfer_item
        cls.had_demo = "demo_server" in sys.modules
        import demo_server  # noqa: F401
        server.MODE, server.NETWORK_MODE, server.TOKEN = "server", True, "k" * 32
        cls.httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.httpd.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.server._shutdown_all()
        for name, value in cls.saved.items():
            setattr(cls.server, name, value)
        cls.server.App.takeout_roots = cls.saved_roots
        cls.server.Engine.transfer_item = cls.saved_transfer
        if not cls.had_demo:
            sys.modules.pop("demo_server", None)    # a later import patches afresh
        cls.env.stop()
        cls.tmp.cleanup()

    def call(self, sid, path, body=None, raw=None):
        data = raw if raw is not None else (None if body is None else json.dumps(body).encode())
        req = urllib.request.Request(self.base + path, data=data, method="GET" if data is None else "POST",
                                     headers={"X-Token": "k" * 32, "X-Session": sid,
                                              "Content-Type": "application/octet-stream" if raw is not None else "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def page_loop(self, sid, stop, page):
        while not stop.is_set():
            code, body = self.call(sid, "/api/google/browser/next", {"page": page})
            req = body.get("request") if code == 200 else None
            if not req:
                continue
            with zipfile.ZipFile(self.export / req["zip"]) as zf:
                data = zf.read(req["path"])
            for off in range(0, max(len(data), 1), 4096):
                self.call(sid, f"/api/google/browser/chunk?rid={req['rid']}&offset={off}", raw=data[off:off + 4096])
            self.call(sid, "/api/google/browser/done", {"rid": req["rid"]})

    def wait_state(self, sid, cond, limit=60):
        end = time.time() + limit
        while time.time() < end:
            s = self.call(sid, "/api/state")[1]
            if cond(s):
                return s
            time.sleep(0.2)
        raise AssertionError("timed out")

    def test_choose_files_in_the_page_and_copy(self):
        sid = "browser-flow-session-00001"
        self.assertEqual(self.call(sid, "/api/immich", {"url": "192.168.1.10:2283", "email": "gail@home",
                                                        "password": "pw"})[0], 200)
        zips, entries = listing(self.export)
        code, res = self.call(sid, "/api/google/browser/open", {"zips": zips, "entries": entries})
        self.assertEqual((code, res["attached"]), (200, False))
        self.assertTrue(res["need"])
        self.call(sid, "/api/google/browser/json", {"items": info_files(self.export, res["need"])})
        code, info = self.call(sid, "/api/google/browser/ready", {})
        self.assertEqual((code, info["browser"], info["zips"]), (200, True, 2))
        stop = threading.Event()
        threading.Thread(target=self.page_loop, args=(sid, stop, info["page"]), daemon=True).start()
        self.call(sid, "/api/scan", {})
        self.wait_state(sid, lambda s: s["scanned"] and not s["busy"])
        self.call(sid, "/api/scope", {"mode": "all"})
        self.call(sid, "/api/transfer", {})
        s = self.wait_state(sid, lambda s: not s["busy"] and (s["progress"] or {}).get("job") == "transferring")
        stop.set()
        self.assertEqual((s["summary"]["verified"], s["summary"]["in_scope"]), (9, 9), s["progress"]["log"])
        self.assertEqual(s["google"]["browser"], True)
        # "welcome back" knows it's a Google run and which files to choose again
        from app.state import past_runs
        back = [r for r in past_runs() if r["kind"] == "google"]
        self.assertEqual(len(back), 1)
        self.assertEqual(back[0]["takeout"], {"zips": 2, "exported": info["exported"],
                                              "first": zips[0]["name"], "last": zips[-1]["name"]})
        # the same files chosen again (a reload) re-attach instead of starting over
        code, res = self.call(sid, "/api/google/browser/open", {"zips": zips, "entries": entries})
        self.assertEqual((code, res["attached"]), (200, True))
        self.assertNotEqual(res["page"], info["page"])                   # the new page takes over
        code, res = self.call(sid, "/api/google/browser/next", {"page": info["page"]})
        self.assertEqual((code, res), (200, {"request": None, "replaced": True}))   # the old one stops
        self.call(sid, "/api/quit", {})

    def test_file_pieces_need_the_session_that_opened_them(self):
        code, _ = self.call("stranger-session-000000001", "/api/google/browser/chunk?rid=x&offset=0", raw=b"abc")
        self.assertEqual(code, 400)


if __name__ == "__main__":
    unittest.main()
