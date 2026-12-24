# Google Photos as a source (design)

Status: **released in v0.2.0** (December 2026). The reader was checked against one real
Takeout (November 2026), and the whole flow against real Immich 3.4.3 and 4.0.1 servers
with a generated export (captions, locations, Live Photos, edits, albums, favorites and
archive all correct after Immich's own metadata jobs). **v0.3.0** added choosing the zips
in the page (below), tested with a real 60-part, 81 GB export of about 25,000 photos:
the whole export read, and thousands of photos copied into a real Immich, including
pausing, closing the page and continuing.

## Goal

The same wizard, with a choice at the start: **iCloud** or **Google Photos**.
Everything after that works the same way: copy, verify every file byte-for-byte,
recreate albums, Continue where you left off, and a private session per person.
A household with some iPhone users and some Google users can all use one app.

## Why Google Takeout (and not an API)

Re-checked against Google's own documentation in **December 2026**. Takeout is the
only official way to get a whole Google Photos library out, with originals and
metadata.

| Route | Whole library? | Why it doesn't work for a verified move |
|---|---|---|
| **Library API** | No | Since 31 March 2025 an app can only list and read media **it uploaded itself**. The read-everything scopes (`photoslibrary.readonly`, `photoslibrary`, `photoslibrary.sharing`) were removed. |
| **Picker API** | No | The person hand-picks items in a Google window, at most **2,000 per session**, with no "select all". Photo downloads have **location removed**, videos are **transcoded** (not the original bytes), and picked items carry no album, description or favorite. |
| **Data Portability API** | No | Has **no Google Photos scope at all** (only Maps and Street View photos). Only for people in the EEA, UK and Switzerland, and needs app verification with a security assessment. |
| **Google Drive** | No | Google Photos stopped syncing to Drive in 2019. |
| **Google's "copy to another service"** | Partly | Only to Apple, Microsoft or Flickr. It drops the video part of Live/motion photos and the Locked Folder. Not a route into Immich. |
| **Unofficial tools** (browser automation, private mobile or Takeout endpoints) | Sometimes | They drive a signed-in browser or reverse-engineered endpoints. Against Google's terms, can break any day, and would mean handling people's Google sessions. **Not used here.** |
| **Google Takeout** | **Yes** | Original files plus a JSON info file per photo, in zips the person downloads. |

Google has also never offered an API to **delete** photos, so "free up space" in
Google is always a guided manual step.

### Takeout facts the wizard must plan around

From Google's "Download your Google data" help page (December 2026):

- **Download links expire after about 7 days**, and **each archive can be downloaded
  at most 5 times.** The walkthrough must say: download every part soon after the
  email arrives.
- Google may **ask for the password (and 2-step verification) again** when downloading,
  "if you haven't recently". With several 50 GB parts, people may be asked more than
  once. Say so up front, so it doesn't look like something went wrong.
- Exports take **minutes to days**; most arrive the same day.
- Choose **.zip** (the reader doesn't read .tgz) and **50 GB** parts (fewest files).
- **"Add to Drive" counts against Google storage**, which is often exactly what's full
  for someone leaving. Recommend the emailed link. Dropbox, OneDrive and Box are also
  offered.
- **Scheduled exports** (every 2 months for a year) include **only new and updated
  photos** when Google Photos is the only product selected. Item ids are stable
  across exports (see Verification and resume), so a household that keeps using
  Google Photos for a while can bring each new export in later.
- Photos that are partway through being deleted aren't included, and very recent
  changes may be missing.

Sources: [Library API updates](https://developers.google.com/photos/support/updates),
[Picker sessions reference](https://developers.google.com/photos/picker/reference/rest/v1/sessions),
[Picker media items](https://developers.google.com/photos/picker/guides/media-items),
[Data Portability API scopes](https://developers.google.com/data-portability/user-guide/scopes),
[Download your Google data](https://support.google.com/accounts/answer/3024190),
[Copy your photos to another service](https://support.google.com/accounts/answer/9666875).

## User flow

| Step | iCloud (today) | Google Photos |
|---|---|---|
| 0. Source | choose iCloud | choose Google Photos |
| 1. Immich | sign in | sign in (same) |
| 2. Get the library | sign in to iCloud with 2FA | Takeout walkthrough, then point the app at the zips |
| 3. Choose | everything, last 30 days, older than, a period | same, using Takeout's dates |
| 4. Copy + verify | same engine | same engine, reading files straight out of the zips |
| 5. Free up space | automatic, gated by verification | **manual, guided**: the app lists which months are fully confirmed in Immich and gives the Google Photos steps to delete those, then empty Trash |

### Takeout walkthrough (shown in the app)

1. takeout.google.com → **Deselect all** → tick only **Google Photos**.
2. Leave **All photo albums included**, or pick some for a first test.
3. **Send download link via email**, **Export once**, **.zip**, **50 GB** (fewer files).
4. Wait for Google's email (minutes to days), then download every part into one folder.

### Giving the app the zips

- **Any setup, from v0.3.0: chosen in the page.** The person clicks **Choose your
  Takeout files** (or drags them in), and the zips stay on their computer. The page
  reads each zip's file list and Google's small info files with
  [zip.js](https://github.com/gildas-lormeau/zip.js) (BSD-3-Clause, bundled in
  `app/static/vendor`, Zip64 for big parts), and sends them up first. While copying,
  the server asks for one photo at a time (`BrowserTakeout` in `app/takeout.py`), and
  the page sends it in 8 MB pieces. The rest of the engine and verification is the same
  as for a folder.
  - A server page can't read the visitor's disk, and the File System Access API (which
    could remember a folder) needs https. So after the page closes, the person chooses
    the same files again and clicks Continue. The copy waits two minutes for the page,
    then pauses like an expired iCloud sign-in, without marking anything as failed.
  - A reload or a second tab hands the open requests to the newest page, and the old
    page stops. A file nobody is sending is handed out again after 30 seconds, and out-of-order or
    stranger pieces are refused.
  - Uploading whole zips to the server first was rejected: it needs server disk the size
    of the export.
- **Windows / Mac:** the app looks in **Downloads** (and the folders directly inside
  it), or the person types the folder. Only Downloads, because looking in more places
  makes macOS ask permission for each one.
- **Server (Docker):** a folder mapped read-only to `/takeout` (`ICLOUD2IMMICH_TAKEOUT`),
  for example a NAS share, with a folder per person if they like. The app lists exports
  in it and in the folders directly inside it, and refuses any path outside it
  (`../`, absolute paths elsewhere), so the page can never read other files.

The zips are read in place. Nothing needs unzipping, and nothing is copied to the
app's own disk except one file at a time while it's being uploaded.

## Takeout format and quirks the reader handles

Layout: `Takeout/Google Photos/<folder>/<files>`, spread across `takeout-…-001.zip`,
`-002.zip`, … A folder is either a year folder ("Photos from 2024") or an album.

- **Info files.** Each photo has a JSON sidecar holding the real date
  (`photoTakenTime.timestamp`), place (`geoData`), `description`, `favorited`,
  `archived` and `trashed`, plus the original file name in `title`.
- **Sidecar naming changed in 2024**: `IMG_1.jpg.json` became
  `IMG_1.jpg.supplemental-metadata.json`.
- **Long names are cut short**: the sidecar name is truncated (to about 51
  characters), e.g. `…jpg.supplemental-metad.json` or `…jpg.suppl.json`. Long media
  names get cut too. The sidecar's `title` keeps the full original name, so
  matching goes by `title` first.
- **Duplicates**: a second `IMG_1.jpg` becomes `IMG_1(1).jpg`, but its sidecar is
  `IMG_1.jpg(1).json` (the counter moves after the extension).
- **Edited photos** are an extra `IMG_1-edited.jpg` that shares the original's
  sidecar. It's uploaded as a stack with the edit on top, like iCloud edits. The
  suffix is localized ("-bearbeitet", "-modifié", …), so known variants are matched.
- **Albums contain copies**: a photo in an album also appears in its year folder.
  Copies are merged (same original name, same date, same size) into one item that
  belongs to those albums. An album folder has a `metadata.json` with its title.
- **iPhone Live Photos** uploaded to Google arrive as `IMG_1.HEIC` + `IMG_1.MOV`,
  which are paired like iCloud Live Photos. **Pixel motion photos** are a single
  `.MP.jpg` with the video inside, uploaded as-is (Immich understands them).
  Google warns that Takeout sometimes drops the motion part, so the app reports how
  many Live/motion photos arrived without their video.
- **Trash** (`trashed: true`) is skipped. **Archived** goes to Immich's Archive.
  **Favorites** stay favorites.
- **No sidecar**: still copied, using the date in the file itself (Immich reads it)
  and listed as "no info file" so nothing silently disappears.
- **Not in Takeout at all**: shared albums, and comments and likes from others.

## Verification and resume

Unchanged: each file's SHA-1 is computed while it's read out of the zip and must
match the checksum Immich stores. An item's id is stable across re-exports (from
its original name, date and size, not from which zip it was in), so a second
Takeout continues where the first left off.

## Free up space (manual)

No app can delete from Google Photos. Instead the app:

1. Shows which **months** are 100% confirmed in Immich (every item in that month).
2. Explains how to delete them in Google Photos: photos.google.com → scroll to the
   month → tick the date header to select the day or month → **Delete** (moves to
   Trash).
3. Reminds the user to empty **Trash** (Google keeps it for 60 days).
4. Warns about **Partner sharing / shared albums**: deleting in Google can remove
   items from other people's view.

## Checked against a real Takeout (November 2026)

One real export (a single 2026 Takeout zip, ~390 MB, one year folder):

| | Result |
|---|---|
| Media files / info files | 159 / 100: every info file matched, none left over |
| iPhone Live Photos | 59, stored by Google as `.HEIC` + `.MP4` with one info file; all paired |
| Files without an info file | 0 (one name needed a quirk rule to match) |
| Through the engine | 100/100 items verified, 159 files, 59 Live Photos linked, nothing offered for deletion |

Sidecars were all the 2024 `.supplemental-metadata.json` style. Fields seen: `title`,
`description`, `photoTakenTime`, `creationTime`, `geoData`, `geoDataExif`, `people`,
`googlePhotosOrigin`, `imageViews`, `url`.

Not covered by that export (still only tested against fake exports): albums, edited
copies, favorites/archived/trash, older sidecar naming, truncated names, split
multi-zip exports, and Pixel motion photos.

## Same photos in iCloud and Google Photos

Many iPhone users back up to *both*. If Google kept the **original** files, they're
byte-identical to the iCloud copies and Immich skips them as duplicates
automatically. If the account used **Storage saver**, Google re-compressed them, so
they'd arrive as near-duplicate copies (Immich's duplicate finder can clean those
up). The wizard should say this before a Google import when the person has already
imported from iCloud.

## What "verified" means for Google

For iCloud, the check proves Immich holds a byte-for-byte copy of the original. For
Google, it proves Immich holds a byte-for-byte copy of **what Google exported**. That
is the original only if the account kept originals. With Storage saver, Google
already re-compressed the files, and no tool can get the originals back. So the
wizard and README must say "exact copies of what Google gave you", never "your
originals". (Files from shared-album links are re-encoded too, which is why tools
that read those links can't match checksums with originals.)

## Other Google → Immich tools (December 2026)

- **immich-go**: command line, imports Takeout archives. Powerful, but technical.
- **gPhotos2Immich**: syncs Google Photos *shared albums* into Immich on a schedule
  by reading share links, with an experimental private-album import through a browser
  session. Popular (about 45k Docker downloads), which shows the demand. AGPL-licensed,
  so no code from it here, only ideas.

This app's place: a **guided, one-time move of a whole library** from Takeout, with
every file verified and a guided cleanup in Google Photos afterwards. That's the same
"move out, not sync" job as the iCloud mode, for people who won't use a command line.

## Captions, locations and dates from the info files

- **Date:** every upload sends Google's `photoTakenTime` as the file date, so a photo
  with no date of its own (screenshots, messaging apps) still lands on the right day.
- **Caption:** Google's `description` is set on the photo in Immich.
- **Location:** Google's `geoData` only when the file has none of its own
  (`geoDataExif` empty). A location in the file always wins.
- Both are set with `PUT /assets/{id}` only on **Immich 2.4.0+**. Since 2.4.0 Immich
  locks a value set through the API, and its own metadata reading skips locked values
  (`lockedProperties`, `lockedPropertiesBehavior: 'skip'` in `metadata.service.ts`), so
  the background metadata job can't overwrite them. On older Immich they're skipped and
  the log says how many.
- A photo that was **already in Immich** only gets what it's missing, so nothing the
  person set in Immich is undone.

## Which months are safe

A month is safe only when every photo in it is in Immich, **and** every photo within
14 hours of either end: dates in the export are UTC, but Google Photos shows each photo
in the time zone it was taken in, so a photo from late on the 31st can belong to either
month. Photos with **no info file** are dated by the export itself, so they could belong
to any month: until all of them are in Immich, **no month is marked safe**.

## Still to decide

- A size limit for very large single zips on small servers. Reading in place
  streams, so memory isn't the issue, but slow disks are.
