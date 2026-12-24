"""Apple refusing iCloud Photos right after sign-in must come out as plain words.

A real report (issue #2): with Advanced Data Protection on, sign-in ended in
"unexpected PyiCloudServiceUnavailable('Photos service not available')". pyicloud
wraps the real reason, and v0.1.9 didn't recognise that exception at all.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pyicloud.exceptions import (  # noqa: E402
    PyiCloudAPIResponseException,
    PyiCloudPCSTimeoutException,
    PyiCloudServiceNotActivatedException,
    PyiCloudServiceUnavailable,
)

from app.icloud import ICloud, ICloudError  # noqa: E402


def wrapped(outer, inner):
    """Raise `outer` from `inner`, the way pyicloud does, and return it."""
    try:
        try:
            raise inner
        except Exception as e:
            raise outer from e
    except Exception as e:
        return e


class _Refusing:
    def __init__(self, error):
        self.error = error

    @property
    def photos(self):
        raise self.error


class PhotosRefusedTest(unittest.TestCase):
    def message(self, error):
        ic = ICloud()
        ic.api = _Refusing(error)
        try:
            with self.assertRaises(ICloudError) as ctx:
                ic.check_photos_access()
        finally:
            ic.close()
        return str(ctx.exception)

    def test_the_reported_error_mentions_apples_second_approval(self):
        # Advanced Data Protection: the consent step on the trusted device wasn't granted in time
        msg = self.message(wrapped(PyiCloudServiceUnavailable("Photos service not available"),
                                   PyiCloudAPIResponseException("Unable to request PCS access!")))
        self.assertIn("Advanced Data Protection", msg)
        self.assertIn("Allow", msg)
        self.assertIn("Unable to request PCS access!", msg)        # Apple's reason, for support
        self.assertNotIn("new code", msg.lower())                    # the sign-in is kept now

    def test_library_still_being_prepared_for_the_web(self):
        msg = self.message(wrapped(
            PyiCloudServiceUnavailable("Photos service not available"),
            PyiCloudServiceNotActivatedException(
                "iCloud Photo Library not finished indexing. Please try again in a few minutes.")))
        self.assertIn("getting your photo library ready", msg)
        self.assertNotIn("PCS", msg)

    def test_web_access_switched_off(self):
        msg = self.message(PyiCloudServiceNotActivatedException("Private db access disabled for this account"))
        self.assertIn("Access iCloud Data on the Web", msg)

    def test_consent_timeout_is_explained_too(self):
        msg = self.message(PyiCloudPCSTimeoutException("Unable to request PCS access!"))
        self.assertIn("Advanced Data Protection", msg)

    def test_a_plain_service_unavailable_is_never_an_unexpected_error(self):
        msg = self.message(PyiCloudServiceUnavailable("Photos service not available"))
        self.assertIn("Apple didn't open iCloud Photos", msg)


if __name__ == "__main__":
    unittest.main()
