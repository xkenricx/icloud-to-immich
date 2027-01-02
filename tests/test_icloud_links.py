"""Fresh download links for big libraries (issue #4).

Apple's links stop working after about an hour, and re-reading the whole library to
renew them takes about 36 minutes for 72,000 photos. So links are renewed for the next
photos only, by looking their records up by name: one quick request per batch. Reading
the whole library again is only the fallback, when that lookup isn't possible.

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

from pyicloud.common.cloudkit.client import CloudKitApiError, CloudKitAuthError  # noqa: E402
from pyicloud.exceptions import PyiCloudEndpointGoneException  # noqa: E402

from app import icloud as ic_mod  # noqa: E402
from app.icloud import ICloud, ICloudSessionExpired  # noqa: E402


class _Record:
    def __init__(self, name, gen):
        self.recordName, self.gen = name, gen


class _Asset:
    def __init__(self, aid, gen, library):
        self.id, self.master_id, self._library = aid, f"M-{aid}", library
        self.url = f"https://cvws.example/{gen}/{aid}"

    def download_url(self, version):
        return self.url


class _Client:
    def __init__(self):
        self.lookups, self.error = [], None

    def lookup(self, record_names, zone_id, desired_keys=None):
        self.lookups.append(list(record_names))
        if self.error:
            raise self.error
        return mock.Mock(records=[_Record(n, "fresh") for n in record_names])


class _Lib:
    """A pyicloud photo library: the records it looks up become fresh assets."""

    def __init__(self):
        self._client, self.zone_id, self.service = _Client(), {"zoneName": "PrimarySync"}, object()

    def asset_type(self, service, master, asset, library=None):
        assert master.recordName == f"M-{asset.recordName}"
        return _Asset(asset.recordName, asset.gen, library)


class _AllPhotos:
    """photos.all: iterating it is the slow full pass."""

    def __init__(self, ids, lib):
        self.ids, self.lib, self.passes = ids, lib, 0

    def __iter__(self):
        self.passes += 1
        return iter([_Asset(i, "fresh", self.lib) for i in self.ids])


class _Resp:
    status_code = 200

    def __init__(self, data):
        self.data = data

    def iter_content(self, n):
        yield self.data

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass


class BatchLinkTest(unittest.TestCase):
    def setUp(self):
        self.ids = [f"a{i}" for i in range(120)]
        self.lib = _Lib()
        self.ic = ICloud()
        self.ic.api = mock.MagicMock()
        self.all = _AllPhotos(self.ids, self.lib)
        self.ic.api.photos.all = self.all
        self.ic.api.photos.albums = {}
        self.ic._assets = {i: _Asset(i, "stale", self.lib) for i in self.ids}
        old = time.time() - ic_mod.LINK_MAX_AGE - 60              # read over 40 minutes ago
        self.ic._fetched = {i: old for i in self.ids}
        self.ic._links_at = time.time()                           # (the old whole-library clock)
        self.ic._order = list(self.ids)
        self.ic._pos = {i: k for k, i in enumerate(self.ids)}
        self.tmp = tempfile.TemporaryDirectory()
        self.dest = Path(self.tmp.name) / "f"
        for name, value in (("CKRecord", _Record), ("_record_name", lambda r: r.recordName),
                            ("CKZoneIDReq", lambda **kw: kw)):
            mock.patch.object(ic_mod, name, value).start()
        mock.patch.object(ic_mod.time, "sleep", lambda s: None).start()

        def get(url, **kw):
            if "/stale/" in url:
                raise PyiCloudEndpointGoneException("cvws.example/stale")
            return _Resp(b"ok")
        self.ic.api.session.get.side_effect = get

    def tearDown(self):
        mock.patch.stopall()
        self.ic.close()
        self.tmp.cleanup()

    def copy_all(self):
        for i in self.ids:
            self.ic.download(i, "original", self.dest)

    def test_old_links_are_renewed_a_batch_at_a_time_without_rereading(self):
        self.copy_all()
        self.assertEqual(self.all.passes, 0)                            # no 36-minute re-read
        self.assertEqual([len(n) // 2 for n in self.lib._client.lookups], [50, 50, 20])
        self.assertEqual(self.lib._client.lookups[0][:2], ["M-a0", "a0"])   # master + asset

    def test_fresh_links_need_no_lookup(self):
        self.ic._fetched = {i: time.time() for i in self.ids}
        self.ic._assets = {i: _Asset(i, "fresh", self.lib) for i in self.ids}
        self.copy_all()
        self.assertEqual((self.lib._client.lookups, self.all.passes), ([], 0))

    def test_a_link_that_dies_early_is_renewed_by_lookup(self):
        self.ic._fetched = {i: time.time() - 300 for i in self.ids}      # "young", but Apple says gone
        self.ic.download("a7", "original", self.dest)
        self.assertEqual(len(self.lib._client.lookups), 1)
        self.assertEqual(self.all.passes, 0)

    def test_if_icloud_wont_answer_the_lookup_it_reads_the_library_once(self):
        self.lib._client.error = CloudKitApiError("busy")
        self.copy_all()
        self.assertEqual(self.all.passes, 1)

    def test_an_ended_sign_in_during_the_lookup_pauses_for_sign_in(self):
        self.lib._client.error = CloudKitAuthError("auth")
        with self.assertRaises(ICloudSessionExpired):
            self.ic.download("a0", "original", self.dest)

    def test_the_fallback_says_how_long_reading_takes(self):
        seen = []
        self.ic.on_status = seen.append
        self.ic._assets = {f"x{i}": object() for i in range(72000)}
        self.all.ids = []
        self.ic._refresh_all()
        self.assertEqual(seen, ["Getting fresh download links from iCloud (about 36 minutes)…"])


class _ScanAsset:
    def __init__(self, aid, when):
        self.id = self.filename = aid
        self.resources = {"original": mock.Mock(url="https://x", filename=f"{aid}.HEIC", size=1)}
        self.is_live_photo, self.item_type, self.asset_date = False, "image", when


class ScanOrderTest(unittest.TestCase):
    def test_reading_notes_when_each_link_came_and_the_copying_order(self):
        t0 = datetime(2020, 1, 1, tzinfo=timezone.utc)
        assets = [_ScanAsset("late", t0 + timedelta(days=2)), _ScanAsset("early", t0),
                  _ScanAsset("mid", t0 + timedelta(days=1))]
        ic = ICloud()
        ic.api = mock.MagicMock()
        ic.api.photos.all = assets
        ic.api.photos.albums = []
        before = time.time()
        with mock.patch("app.icloud._edited_resource", return_value=None), \
             mock.patch("app.icloud._flag", return_value=False):
            ic.scan(lambda *a, **k: None)
        self.assertEqual(ic._order, ["early", "mid", "late"])           # by date taken
        self.assertEqual(ic._pos["late"], 2)
        self.assertTrue(all(t >= before for t in ic._fetched.values()))
        self.assertEqual(set(ic._fetched), {"early", "mid", "late"})
        ic.close()


if __name__ == "__main__":
    unittest.main()
