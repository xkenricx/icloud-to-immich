"""Reading a big library (issue #4): the list is saved in batches, and every stage after the
photo count (albums, saving) reports its own progress and time left, so the page never
sits at "72,493 of 72,493" with nothing happening.

Run:  python -m unittest discover -s tests
"""

from __future__ import annotations

import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.engine import Engine, Progress  # noqa: E402
from app.icloud import ICloud, Item, Part  # noqa: E402
from app.state import State  # noqa: E402

T0 = datetime(2015, 1, 1, tzinfo=timezone.utc)


def item(i, *, live=False, size=10):
    parts = [Part("original", f"IMG_{i}.HEIC", size)]
    if live:
        parts.append(Part("live_video", f"IMG_{i}.MOV", size))
    return Item(id=f"asset{i}", filename=f"IMG_{i}.HEIC", kind="image",
                taken=T0 + timedelta(minutes=i), parts=parts)


class CountingDB:
    """Wraps the sqlite connection to count commits."""

    def __init__(self, db):
        self._db, self.commits = db, 0

    def commit(self):
        self.commits += 1
        return self._db.commit()

    def __getattr__(self, name):
        return getattr(self._db, name)


def wait(eng, timeout=20):
    end = time.time() + timeout
    while time.time() < end:
        if not eng.busy:
            return
        time.sleep(0.01)
    raise AssertionError("engine job did not finish")


class BatchSaveTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = State("a@b.c", "http://x", path=Path(self.tmp.name) / "s.sqlite")

    def tearDown(self):
        self.state.close()
        self.tmp.cleanup()

    def status(self, item_id):
        return self.state._q("SELECT status FROM items WHERE id=?", (item_id,))[0]["status"]

    def test_saves_everything_with_few_commits_and_reports_progress(self):
        items = [item(i, live=i % 2 == 0) for i in range(5000)]
        self.state.db = CountingDB(self.state.db)
        seen = []
        self.state.upsert_items(items, progress=lambda n, t: seen.append((n, t)), chunk=2000)
        self.assertEqual(self.state.db.commits, 3)                 # 5,000 items in chunks of 2,000
        self.assertEqual(seen, [(2000, 5000), (4000, 5000), (5000, 5000)])
        self.assertEqual(self.state._q("SELECT COUNT(*) AS n FROM items")[0]["n"], 5000)
        self.assertEqual(self.state._q("SELECT COUNT(*) AS n FROM parts")[0]["n"], 7500)

    def test_big_library_saves_in_seconds(self):
        # A commit per row took ~45 minutes for 72,493 items on a fast disk.
        items = [item(i, live=True) for i in range(20000)]
        start = time.time()
        self.state.upsert_items(items)
        self.assertLess(time.time() - start, 15)

    def test_changed_files_send_a_copied_item_back_to_pending(self):
        self.state.upsert_items([item(1), item(2), item(3)])
        for i in (1, 2, 3):
            self.state._x("UPDATE items SET status='verified' WHERE id=?", (f"asset{i}",))
        # 1 unchanged, 2 got a Live Photo video, 3 was edited (the original's size changed)
        self.state.upsert_items([item(1), item(2, live=True), item(3, size=99)])
        self.assertEqual(self.status("asset1"), "verified")
        self.assertEqual(self.status("asset2"), "pending")
        self.assertEqual(self.status("asset3"), "pending")

    def test_the_same_item_twice_in_one_batch_is_fine(self):
        self.state.upsert_items([item(1), item(1, live=True)])
        self.assertEqual(self.state._q("SELECT COUNT(*) AS n FROM parts")[0]["n"], 2)

    def test_single_upsert_still_works(self):
        self.state.upsert_item(item(7))
        self.assertEqual(self.status("asset7"), "pending")


class StagedScanSource:
    """A source whose scan reports photos, then albums, like ICloud.scan."""

    def __init__(self, items, albums=3):
        self.items, self.albums = items, albums

    def scan(self, cb):
        cb(len(self.items), len(self.items))
        for k in range(self.albums):
            cb(k, self.albums, "albums")
        cb(self.albums, self.albums, "albums")
        return list(self.items)


class EngineStagesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = State("a@b.c", "http://x", path=Path(self.tmp.name) / "s.sqlite")

    def tearDown(self):
        self.state.close()
        self.tmp.cleanup()

    def test_scan_ends_with_a_finished_saving_stage(self):
        items = [item(i) for i in range(2500)]
        eng = Engine(StagedScanSource(items), None, self.state)
        stages = []
        real = self.state.upsert_items

        def spy(its, progress=None, chunk=2000):
            stages.append(eng.progress.stage)          # the page already says "Saving…"
            return real(its, progress=progress, chunk=chunk)
        self.state.upsert_items = spy
        eng.start_scan(); wait(eng)
        p = eng.progress
        self.assertEqual(p.phase, "done", p.log)
        self.assertEqual(stages, ["saving"])
        self.assertEqual((p.stage, p.done, p.total), ("saving", 2500, 2500))
        self.assertGreater(p.ended, p.started)      # when it finished, for the sign-out rule
        self.assertEqual(self.state._q("SELECT COUNT(*) AS n FROM items")[0]["n"], 2500)

    def test_a_two_argument_scan_still_works(self):
        # Google Takeout's scan reports (done, total) only.
        class Plain:
            def scan(self, cb):
                cb(2, 2)
                return [item(1), item(2)]
        eng = Engine(Plain(), None, self.state)
        eng.start_scan(); wait(eng)
        self.assertEqual(eng.progress.phase, "done", eng.progress.log)


class TimeLeftTest(unittest.TestCase):
    def test_no_guess_too_early_then_a_fair_one(self):
        p = Progress(stage="photos", stage_started=time.time() - 3, done=10, total=1000)
        self.assertIsNone(p.stage_eta())                       # only 3 seconds in
        p.stage_started = time.time() - 60
        self.assertAlmostEqual(p.stage_eta(), 60 / 10 * 990, delta=5)   # 10 done a minute in
        p.done = 1000
        self.assertIsNone(p.stage_eta())                       # finished


class _Asset:
    def __init__(self, aid):
        self.id = self.filename = aid
        self.resources = {"original": mock.Mock(url="https://x", filename=f"{aid}.HEIC", size=1)}
        self.is_live_photo, self.item_type, self.asset_date = False, "image", T0
        self._versions, self._master_record, self._asset_record = {}, {"fields": {}}, {"fields": {}}


class _Album(list):
    def __init__(self, name, assets):
        super().__init__(assets)
        self.name = name


class _Albums(list):
    """pyicloud's album container: iterating gives albums, `in` and [] go by name."""

    def __contains__(self, name):
        return any(a.name == name for a in self)

    def __getitem__(self, key):
        if isinstance(key, str):
            return next(a for a in self if a.name == key)
        return super().__getitem__(key)


class ICloudAlbumStageTest(unittest.TestCase):
    def test_albums_get_their_own_stage_after_the_photos(self):
        assets = [_Asset(f"a{i}") for i in range(60)]
        ic = ICloud()
        ic.api = mock.MagicMock()
        ic.api.photos.all = assets
        ic.api.photos.albums = _Albums([_Album("Library", assets), _Album("Trip", assets[:5]),
                                        _Album("Family", assets[5:9])])
        calls = []
        with mock.patch("app.icloud._edited_resource", return_value=None), \
             mock.patch("app.icloud._flag", return_value=False):
            items = ic.scan(lambda n, t, stage="photos": calls.append((stage, n, t)))
        self.assertEqual(len(items), 60)
        self.assertIn(("photos", 60, 60), calls)
        albums = [c for c in calls if c[0] == "albums"]
        self.assertEqual(albums, [("albums", 0, 2), ("albums", 1, 2), ("albums", 2, 2)])  # smart albums skipped
        by_id = {i.id: i for i in items}
        self.assertEqual(by_id["a0"].albums, ["Trip"])
        self.assertEqual(by_id["a6"].albums, ["Family"])


if __name__ == "__main__":
    unittest.main()
