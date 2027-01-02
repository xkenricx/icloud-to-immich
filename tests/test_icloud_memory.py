"""Memory with a big library (issue #4).

pyicloud's full records take ~30-60 KB per photo: gigabytes for 72,000 photos, and a
server went down. After reading, each photo now keeps only its record names; whole
records are fetched a batch at a time while copying, and at most LINK_CACHE are kept.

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
sys.path.insert(0, str(Path(__file__).resolve().parent))

from pyicloud.common.cloudkit.client import CloudKitApiError, CloudKitRateLimited  # noqa: E402

from app import icloud as ic_mod  # noqa: E402
from app.icloud import ICloud, ICloudError  # noqa: E402
from test_icloud_links import _Lib, _Record, _Resp  # noqa: E402

T0 = datetime(2020, 1, 1, tzinfo=timezone.utc)


class _ScanAsset:
    """What reading gets from pyicloud: a photo from a library that can look records up."""

    def __init__(self, aid, k, lib):
        self.id = self.filename = aid
        self.master_id, self._library = f"M-{aid}", lib
        self.resources = {"original": mock.Mock(url="https://x", filename=f"{aid}.HEIC", size=1)}
        self.is_live_photo, self.item_type, self.asset_date = False, "image", T0 + timedelta(minutes=k)

    def download_url(self, version):                  # when kept whole after a re-read
        return f"https://cvws.example/fresh/{self.id}"


class _Gone(_Lib):
    """A library where some photos were deleted in iCloud after reading."""

    def __init__(self, gone):
        super().__init__()
        real = self._client.lookup

        def lookup(record_names, zone_id, desired_keys=None):
            resp = real(record_names, zone_id, desired_keys)
            resp.records = [r for r in resp.records if r.recordName.removeprefix("M-") not in gone]
            return resp
        self._client.lookup = lookup


class MemoryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dest = Path(self.tmp.name) / "f"
        for name, value in (("CKRecord", _Record), ("_record_name", lambda r: r.recordName),
                            ("CKZoneIDReq", lambda **kw: kw)):
            mock.patch.object(ic_mod, name, value).start()
        mock.patch.object(ic_mod.time, "sleep", lambda s: None).start()
        mock.patch("app.icloud._edited_resource", return_value=None).start()
        mock.patch("app.icloud._flag", return_value=False).start()

    def tearDown(self):
        mock.patch.stopall()
        self.tmp.cleanup()

    def read(self, n, lib=None):
        self.lib = lib or _Lib()
        ic = ICloud()
        ic.api = mock.MagicMock()
        ic.api.photos.all = [_ScanAsset(f"a{k}", k, self.lib) for k in range(n)]
        ic.api.photos.albums = []
        ic.api.session.get.side_effect = lambda url, **kw: _Resp(b"ok")
        items = ic.scan(lambda *a, **k: None)
        self.addCleanup(ic.close)
        return ic, items

    def test_reading_keeps_no_whole_records(self):
        ic, items = self.read(300)
        self.assertEqual(len(items), 300)
        self.assertEqual(ic._assets, {})                    # nothing kept whole
        self.assertEqual(len(ic._refs), 300)                # just the record names
        self.assertEqual(self.lib._client.lookups, [])      # and nothing fetched yet

    def test_copying_fetches_a_batch_at_a_time_and_keeps_at_most_a_few_hundred(self):
        ic, items = self.read(500)
        most = 0
        for it in items:
            ic.download(it.id, "original", self.dest)
            most = max(most, len(ic._assets))
        self.assertEqual(len(self.lib._client.lookups), 10)          # 500 photos, 50 per lookup
        self.assertLessEqual(most, ic_mod.LINK_CACHE)
        self.assertEqual(len(ic._assets), ic_mod.LINK_CACHE)

    def test_a_photo_deleted_in_icloud_since_reading_is_explained(self):
        ic, items = self.read(10, lib=_Gone({"a3"}))
        with self.assertRaises(ICloudError) as cm:
            ic.download("a3", "original", self.dest)
        self.assertIn("no longer in iCloud", str(cm.exception))
        ic.download("a4", "original", self.dest)                     # the others still copy

    def test_if_icloud_wont_answer_a_big_library_asks_to_try_again_without_rereading(self):
        mock.patch.object(ic_mod, "SMALL_LIBRARY", 5).start()        # 10 photos count as big here
        ic, items = self.read(10)
        self.lib._client.error = CloudKitApiError("busy")
        with self.assertRaises(ICloudError) as cm:
            ic.download("a0", "original", self.dest)
        self.assertIn("Continue", str(cm.exception))                # no whole-library re-read

    def test_if_icloud_wont_answer_a_small_library_is_reread_as_before(self):
        ic, items = self.read(10)
        self.lib._client.error = CloudKitApiError("lookups refused for this account")
        ic.download("a0", "original", self.dest)                    # still copies
        self.assertIn("a0", ic._assets)                             # kept whole after the re-read
        ic.download("a9", "original", self.dest)
        self.assertEqual(len(self.lib._client.lookups), 1)          # re-read once, no more lookups

    def test_asked_to_slow_down_it_waits_and_tries_again(self):
        ic, items = self.read(10)
        calls = {"n": 0}
        real = self.lib._client.lookup

        def lookup(record_names, zone_id, desired_keys=None):
            calls["n"] += 1
            if calls["n"] == 1:
                raise CloudKitRateLimited("slow down", retry_after=2)
            return real(record_names, zone_id, desired_keys)
        self.lib._client.lookup = lookup
        ic.download("a0", "original", self.dest)
        self.assertEqual(calls["n"], 2)

    def test_links_are_fetched_again_before_they_expire(self):
        ic, items = self.read(10)
        ic.download("a0", "original", self.dest)
        ic._fetched["a1"] = time.time() - ic_mod.LINK_MAX_AGE - 5     # its batch was fetched long ago
        ic.download("a1", "original", self.dest)
        self.assertEqual(len(self.lib._client.lookups), 2)


if __name__ == "__main__":
    unittest.main()
