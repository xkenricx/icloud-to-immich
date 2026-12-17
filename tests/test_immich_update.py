"""Asset updates must work on Immich 3.x (PUT /assets/{id}) and on the next major
version, where the same endpoint only accepts PATCH."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.immich import Immich, ImmichError  # noqa: E402


class FakeImmichServer(Immich):
    def __init__(self, accepts: str, missing: bool = False):   # no network, no real setup
        self.accepts, self.missing, self.calls = accepts, missing, []

    def _req(self, method, path, **kw):
        self.calls.append((method, path, kw.get("json")))
        if self.missing:
            raise ImmichError("Immich error 404 on asset", 404)
        if method != self.accepts:
            raise ImmichError(f"Immich error 404 on {path}", 404)
        return None


class UpdateAssetTest(unittest.TestCase):
    def test_immich_3_uses_put(self):
        im = FakeImmichServer("PUT")
        im.update_asset("a1", isFavorite=True)
        self.assertEqual(im.calls, [("PUT", "/assets/a1", {"isFavorite": True})])

    def test_next_immich_falls_back_to_patch(self):
        im = FakeImmichServer("PATCH")
        im.link_live("a1", "v1")
        self.assertEqual([c[0] for c in im.calls], ["PUT", "PATCH"])
        self.assertEqual(im.calls[-1], ("PATCH", "/assets/a1", {"livePhotoVideoId": "v1"}))

    def test_other_errors_are_not_retried(self):
        im = FakeImmichServer("PUT")
        def denied(method, path, **kw):
            im.calls.append(method)
            raise ImmichError("Immich error 400 on asset", 400)
        im._req = denied
        with self.assertRaises(ImmichError):
            im.update_asset("a1", isFavorite=True)
        self.assertEqual(im.calls, ["PUT"])

    def test_asset_that_really_is_gone_still_raises(self):
        im = FakeImmichServer("PUT", missing=True)
        with self.assertRaises(ImmichError):
            im.update_asset("gone", isFavorite=True)


class LockedFolderTest(unittest.TestCase):
    """A real run: IMG_0928.PNG was in the person's Locked Folder. Immich matched it by
    checksum but answered 'Not found or no asset.read access' when the app read it."""

    def test_unreadable_asset_gets_a_plain_explanation(self):
        from app.immich import LOCKED_OR_UNREADABLE
        im = FakeImmichServer("PUT")
        def locked(method, path, **kw):
            raise ImmichError('Immich error 400 on /assets/x: {"message":"Not found or no asset.read access"}', 400)
        im._req = locked
        with self.assertRaises(ImmichError) as ctx:
            im.asset("x")
        self.assertEqual(str(ctx.exception), LOCKED_OR_UNREADABLE)
        self.assertIn("Locked Folder", str(ctx.exception))

    def test_other_asset_errors_are_unchanged(self):
        im = FakeImmichServer("PUT")
        def broken(method, path, **kw):
            raise ImmichError("Immich error 500 on /assets/x: boom", 500)
        im._req = broken
        with self.assertRaises(ImmichError) as ctx:
            im.asset("x")
        self.assertIn("500", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
