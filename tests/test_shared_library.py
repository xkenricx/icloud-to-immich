"""The iCloud Shared Library (shared with family, full quality).

Apple keeps it apart from your own library, so it used to be skipped entirely. It's now
read too and copied like the rest, can be left out in step 3, and is never deleted in
step 5: deleting a Shared Library photo removes it for everyone who shares it.

Run:  python -m unittest discover -s tests
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from app.engine import Engine, Scope  # noqa: E402
from app.icloud import ICloud  # noqa: E402
from app.state import State  # noqa: E402
from test_engine import FakeICloud, FakeImmich, item, wait  # noqa: E402

T0 = datetime(2020, 1, 1, tzinfo=timezone.utc)


class _Asset:
    def __init__(self, aid, day):
        self.id = self.filename = aid
        self.resources = {"original": mock.Mock(url="https://x", filename=f"{aid}.HEIC", size=1)}
        self.is_live_photo, self.item_type, self.asset_date = False, "image", T0 + timedelta(days=day)


class _Lib:
    def __init__(self, scope, assets=()):
        self.scope, self.all = scope, list(assets)


class _Streams:
    """The shared *albums* service: also listed in photos.libraries, with no scope."""


def _photos(mine, shared, libraries_error=None):
    photos = mock.MagicMock()
    photos.all, photos.albums = mine, []
    if libraries_error:
        type(photos).libraries = mock.PropertyMock(side_effect=libraries_error)
    else:
        photos.libraries = {"root": _Lib("private", mine), "shared": _Streams(),
                            "shared:SharedSync-1234": _Lib("shared-library", shared)}
    return photos


class ReadingTest(unittest.TestCase):
    def scan(self, photos):
        ic = ICloud()
        ic.api = mock.MagicMock()
        ic.api.photos = photos
        calls = []
        with mock.patch("app.icloud._edited_resource", return_value=None), \
             mock.patch("app.icloud._flag", return_value=False):
            items = ic.scan(lambda n, t, *a: calls.append((n, t)))
        ic.close()
        return {i.id: i for i in items}, calls, ic

    def test_the_shared_library_is_read_after_your_own(self):
        mine = [_Asset(f"m{i}", i) for i in range(30)]
        shared = [_Asset(f"s{i}", i) for i in range(20)]
        items, calls, ic = self.scan(_photos(mine, shared))
        self.assertEqual(len(items), 50)
        self.assertFalse(items["m0"].shared_library)
        self.assertTrue(items["s0"].shared_library)
        self.assertEqual(ic.shared_count, 20)
        self.assertIn((50, 50), calls)                         # one count for both
        self.assertTrue(all(t == 50 for _, t in calls if t))

    def test_without_the_list_of_libraries_your_own_still_reads(self):
        mine = [_Asset(f"m{i}", i) for i in range(5)]
        items, _, ic = self.scan(_photos(mine, [], libraries_error=RuntimeError("zones")))
        self.assertEqual(sorted(items), [f"m{i}" for i in range(5)])
        self.assertEqual(ic.shared_count, 0)

    def test_a_shared_library_that_cant_be_read_is_left_out_not_the_whole_read(self):
        class Broken(list):
            def __iter__(self):
                yield _Asset("s0", 0)
                raise RuntimeError("CloudKit said no")
        photos = _photos([_Asset(f"m{i}", i) for i in range(4)], [])
        photos.libraries["shared:SharedSync-1234"].all = Broken([1, 2, 3])   # len 3, fails midway
        ic = ICloud()
        ic.api = mock.MagicMock()
        ic.api.photos = photos
        notes = []
        ic.on_note = notes.append
        with mock.patch("app.icloud._edited_resource", return_value=None), \
             mock.patch("app.icloud._flag", return_value=False):
            items = ic.scan(lambda *a: None)
        self.assertEqual(sorted(i.id for i in items), ["m0", "m1", "m2", "m3"])   # s0 taken back out
        self.assertEqual(ic.shared_count, 0)
        self.assertTrue(notes and "left out" in notes[0])
        ic.close()

    def test_signing_in_counts_the_shared_library_too(self):
        ic = ICloud()
        ic.api = mock.MagicMock()
        ic.api.photos = _photos([_Asset("m1", 1), _Asset("m2", 2)], [_Asset("s1", 1)])
        self.assertEqual(ic.check_photos_access(), 3)
        self.assertEqual(ic.shared_count, 1)
        ic.close()


class ChoosingAndDeletingTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = State("a@b.c", "http://x", path=Path(self.tmp.name) / "s.sqlite")
        items = [item(i) for i in range(6)]
        for it in items[3:]:
            it.shared_library = True
        self.eng = Engine(FakeICloud(items), FakeImmich(), self.state)
        self.eng.start_scan(); wait(self.eng)

    def tearDown(self):
        self.state.close()
        self.tmp.cleanup()

    def test_it_can_be_left_out_of_the_copy(self):
        self.assertEqual(self.eng.summary(Scope())["in_scope"], 6)
        s = self.eng.summary(Scope(shared_library=False))
        self.assertEqual((s["in_scope"], s["shared"], s["library_shared"]), (3, 0, 3))
        self.assertEqual(self.eng.summary(Scope())["shared"], 3)

    def test_it_is_copied_but_never_deleted(self):
        self.eng.start_transfer(Scope()); wait(self.eng)
        self.assertEqual(self.eng.summary(Scope())["verified"], 6)   # all six copied
        deletable = {i.id for i in self.eng.deletable(Scope())}
        self.assertEqual(deletable, {"asset0", "asset1", "asset2"})  # only your own library


if __name__ == "__main__":
    unittest.main()
