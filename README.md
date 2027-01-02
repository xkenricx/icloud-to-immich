# iCloud to Immich

[![Latest release](https://img.shields.io/github/v/release/xkenricx/icloud-to-immich)](https://github.com/xkenricx/icloud-to-immich/releases/latest)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue)](LICENSE)
![Runs on Docker, Windows, Mac](https://img.shields.io/badge/runs%20on-Docker%20%7C%20Windows%20%7C%20Mac-informational)

Move your photos and videos from **iCloud** or **Google Photos** into your own
**[Immich](https://immich.app)** photo server. Every file is checked to be an exact copy.
Afterwards, only if you want to, the app frees up the space in iCloud and on your iPhone,
or shows you which months are safe to delete from Google Photos.

[![Watch the 1 minute 38 second walkthrough](docs/media/demo-poster-play.jpg)](https://xkenricx.github.io/icloud-to-immich/#video)

You don't need to be technical. You follow six steps on a web page, and each one tells
you what to do.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/3-choose-dark.png">
    <img src="docs/images/3-choose-light.png" width="640" alt="Step 3 of the app, Choose what to move: options for the last 30 days, everything, only older photos or a specific period, with totals of 18,432 photos and videos, 96.4 GB, 6,210 Live Photos and 1,384 edited photos">
  </picture>
</p>

## Why this app?

Moving a big iCloud library into Immich usually means command-line tools: download
everything to a disk with one tool, import that folder into Immich with another, then
check by hand that it all arrived before you dare delete anything from iCloud. This app
does the whole move on one guided page:

- **No command line.** Six steps in your browser, in plain language.
- **Nothing is deleted until it's proven.** After each upload the app asks Immich for the
  file's checksum and compares it with what Apple sent. Only photos whose every file
  matches can be removed from iCloud, and only if you ask.
- **No spare disk needed.** Photos pass through one at a time on their way from Apple to
  your Immich. You don't need room for your whole library.
- **Keeps what matters.** Live Photos keep their motion, edited photos keep their
  original, albums are recreated, favorites stay favorites, hidden photos go to Archive.
- **Pause any time, never duplicates.** Stop and continue later. Anything already copied
  is skipped.
- **One install for the whole household.** Everyone signs in to their own Immich and
  their own iCloud, privately, at the same time.
- **Google Photos too.** Choose your Google Takeout zip files right where you downloaded
  them, with nothing to copy to your server first. Every file is verified, albums,
  captions and locations are kept, and a month-by-month guide shows what's safe to delete.
  See [Moving from Google Photos](#moving-from-google-photos).

### How it compares

| | iCloud to Immich | icloudpd + an Immich importer |
|---|---|---|
| How you use it | A guided web page | Command line |
| Free disk space needed | A few files at a time | Your whole library, copied in two stages |
| Checks each file arrived in Immich intact | Yes, by checksum, for every file | Up to you |
| Frees up iCloud space | Optional, only photos verified in Immich | icloudpd can delete after downloading, but it can't know what's in Immich |
| Albums, Live Photos, edits | Recreated and kept together | Depends on the tools and settings you pick |
| Best for | A one-time move, and people who aren't technical | Ongoing scheduled backups and scripting |

This app is built for **moving** your library. If you want a nightly backup that keeps
running forever, [icloudpd](https://github.com/icloud-photos-downloader/icloud_photos_downloader)
is an excellent tool for that.

### Is it safe to give it my Apple ID?

It's a fair question to ask of any app. Here's what this one does:

- **It runs only on your own computer or server.** It talks to Apple and to your Immich,
  and nothing else. There's no developer server, no account to create, and no tracking
  or telemetry.
- **Your Apple password is never saved.** It's held in memory just long enough to sign
  in. Apple's sign-in cookies live in a temporary folder that's deleted when you finish.
- **Other people on your network can't use it.** The page only works with its access
  key, and each person's browser gets its own private session.
- **It's open source** (MIT). Every line is in this repository, and the downloads are
  built from it by GitHub Actions, in public.
- **Security reports are welcome**, privately. See [SECURITY.md](SECURITY.md).

> **Not affiliated with Apple or Immich.** The app reaches iCloud through an
> *unofficial* connection that Apple could change at any time. The optional last step
> deletes photos from iCloud and all your Apple devices. The app only deletes what it
> has confirmed is safely in Immich, but this is free software with no warranty (see
> [LICENSE](LICENSE)). Keep a backup you trust.

---

## Which version should I use?

| If… | Use |
|---|---|
| Your Immich runs on **TrueNAS** (24.10 or newer) | **[On TrueNAS](#on-truenas)**: install it from the Apps catalog (recommended) |
| Your Immich runs on another home server, NAS or Raspberry Pi (Docker, Synology, Unraid, Portainer…) and you'd like the app to live there too | **[On your server](#on-your-server)** (recommended) |
| You just want to run it once from your computer | **[Windows](#windows)** or **[Mac](#mac)** |

All versions do exactly the same thing. Your photos go straight from Apple to your own
Immich and never pass through anyone else's computer.

---

## What you'll need

1. **Your Immich address**: what you type in your browser to open Immich, for example
   `192.168.1.10:2283`. The app remembers it after the first time.
2. **Your Immich email and password**: the ones you sign in to Immich with. Your photos
   go into *your own* Immich library.
   - *If you sign in to Immich with Google or another single-sign-on service* (so you have
     no Immich password), use an **API key** instead. In Immich: profile picture →
     **Account Settings** → **API Keys** → **New API Key**, leave all permissions on, and
     copy the key it shows (only once). In the app, click **Use an API key**.
     Prefer a key that can only do what this app needs? See
     [API key permissions](#api-key-permissions).
3. **Your Apple ID and password**, and your iPhone nearby for the 6-digit code Apple
   sends. Or, for Google Photos, a **Google Takeout export** (see
   [Moving from Google Photos](#moving-from-google-photos)).

> **If you use Advanced Data Protection** on your Apple account, turn on
> **Access iCloud Data on the Web** first (iPhone: Settings → your name → iCloud).
> Otherwise the app can't see your photos. When you sign in, Apple then asks **once more**
> on your iPhone, iPad or Mac, right after the 6-digit code, to allow access to your iCloud
> data on the web: tap **Allow** within a minute. Right after you turn web access on, Apple
> may need a while to get a big library ready; the app waits and checks again by itself.

### About the "access key" (the `#t=…` part of the link)

The app's own link ends in `#t=` followed by a long code. That code is the app's
**access key**. It keeps other people on your network from using the app.

It's **not** your Immich password or your Apple password. The app makes it for you, it
goes at the end of the app's link, and everyone in your household can use the same link.

If you ever open the app without its access key, it asks for it and tells you where to
find it. After that your browser remembers it.

---

## On TrueNAS

iCloud to Immich is in the TrueNAS Apps catalog. Watch the one-minute video, or follow the
steps below.

<a href="https://youtu.be/8FpqRYW9-ts"><img src="docs/images/truenas-video.jpg" width="520" alt="Video: install iCloud to Immich on TrueNAS, step by step (1 minute)"></a>

1. In TrueNAS, open **Apps → Discover Apps** and search for **iCloud to Immich**. If it
   doesn't show up, click **⋮** (three dots) → **Refresh Catalog** and search again.
2. Click **Install**. Fill in an **Access Key**: it works like a password for the app's
   page, at least 24 characters (letters, digits, `-` and `_`). Optionally add your
   **Immich URL**, so it's filled in for everyone. Leave the rest as it is and click
   **Install**.
3. When the app shows **Running**, click **Web UI**. The app opens ready to use, because
   the link includes your access key. **Bookmark it.**

Moving a Google Takeout export that's on the NAS? In the app's settings, add it under
**Additional Storage**: a host path to the folder with the zips, mount path `/takeout`,
**Read Only**. You can also choose the zips from your own computer instead, with nothing
to set up.

Updates arrive through TrueNAS like any other catalog app.

## On your server

This runs the app on the same machine as your Immich, so it's always there when you
need it. (On TrueNAS, use the [Apps catalog](#on-truenas) instead.)

1. **Add the app.** Copy the contents of [`docker-compose.example.yml`](docker-compose.example.yml)
   and paste it into your server's screen for adding an app from "compose" or "YAML":
   - **Portainer:** Stacks → **Add stack** → paste into the web editor → **Deploy the stack**
   - **Synology:** Container Manager → **Project** → **Create** → paste it in. (The image is
     also on Docker Hub as [`xkenricx/icloud-to-immich`](https://hub.docker.com/r/xkenricx/icloud-to-immich),
     so Container Manager's **Registry** search finds it too.)
   - **Anything with a terminal:** save it as `docker-compose.yml` and run `docker compose up -d`
2. **Find your link.** Open the app's **logs**:
   - Portainer: Containers → **icloud-to-immich** → **Logs**
   - Synology: Container Manager → Container → **icloud-to-immich** → **Log**
   - Terminal: `docker logs icloud-to-immich`

   Look for the box made of `=====` lines. Inside it is a link like
   `http://YOUR-SERVER-ADDRESS:PORT/#t=…`.
3. **Open it.** Replace `YOUR-SERVER-ADDRESS:PORT` with your server's address and
   `8120`, for example `http://192.168.1.10:8120/#t=…`, and keep everything after `#t=`
   as it is. **Bookmark it.** The link stays the same, even after restarts.

When you're done, click **Sign out**. The app stays on your server for next time, and
it also signs you out by itself after 20 minutes with the page closed (never while it's
reading your library or copying, and not until 2 hours after a read finishes, so you can
walk away from a big library). You can close the page while it's copying: the copy keeps
going on the server. (The one exception is a
Google export chosen from your computer, which needs the page open. See
[Moving from Google Photos](#moving-from-google-photos).)

### Sharing it with your household

Everyone can use the same link at the same time. Each person's browser gets its own
private session: they sign in to **their own** Immich account and **their own** iCloud,
and their photos go into their own Immich library. Nobody sees anyone else's sign-ins,
photos or progress, and signing out only signs *you* out.

Tip: to save everyone typing the Immich address, add this to the compose file and it's
filled in for them:

```yaml
    environment:
      ICLOUD2IMMICH_IMMICH_URL: "http://192.168.1.10:2283"   # your Immich address
```

To update to a newer version later, use your server's "pull / update" button for the
app. In a terminal: `docker compose pull && docker compose up -d`.

---

## Windows

1. Download **iCloudToImmich.exe** from the
   [latest release](https://github.com/xkenricx/icloud-to-immich/releases/latest).
2. Double-click it. Windows may say *"Windows protected your PC"*, because the app isn't
   signed by a paid certificate yet. Click **More info** → **Run anyway**.
3. A small black window opens (leave it open) and your web browser opens the app.
   That's it.

If you close the browser tab by accident, double-click the app again and it reopens the
same page. When you're finished, click **Sign out and close** on the page. Keep your
computer awake while it copies.

---

## Mac

1. Download **iCloudToImmich-mac.zip** from the
   [latest release](https://github.com/xkenricx/icloud-to-immich/releases/latest).
   (For Macs with Apple Silicon: M1 or newer.)
2. Double-click the zip to unpack it, then drag **iCloud to Immich** into your
   **Applications** folder.
3. Open it. The first time, macOS says it *"can't be opened"* because it isn't from the
   App Store or a paid developer account. To allow it:
   - Open **System Settings** → **Privacy & Security**, scroll down, and click
     **Open Anyway** next to "iCloud to Immich". Confirm with your password.
   - (On older macOS versions you can instead right-click the app → **Open** → **Open**.)
4. Your web browser opens the app. If you close the tab, open the app again.

When you're finished, click **Sign out and close** on the page. Keep your Mac awake
while it copies.

---

## Using the app

1. **Sign in to your Immich**: your Immich address, email and password.
2. **Sign in to iCloud**: your Apple ID, password, then the 6-digit code.
3. **Choose what to move.** The first time, it suggests **"Try it first: just the last
   30 days"**. Do that, then look at the result in Immich before moving everything.
   You can also choose **Everything**, **Only older photos** (keep recent ones on your
   phone), or **A specific period**.
4. **Copy to Immich.** Nothing is deleted in this step. You can pause and continue later.
   It never makes duplicates.
   - **Live Photos** keep their motion.
   - **Edited photos** arrive with your edit on top and the untouched original underneath.
   - **Albums** are recreated with the same names.
   - **Favorites** stay favorites, and **hidden** photos go to Immich's Archive.
   - **Already imported some of your library another way** (immich-go, icloudpd, Apple's
     privacy export)? Photos that are already in Immich as exact copies are checked and
     not uploaded again, and they can be freed from iCloud in step 5 like the rest. Each
     one still has to be downloaded from iCloud once to check it. Anything that isn't an
     exact copy is uploaded as usual.
5. **Free up space (optional).** Deletes the copied photos from iCloud and your Apple
   devices. You see exactly how many first and type `DELETE` to confirm. Anything not
   confirmed as an exact copy in Immich is never deleted.
6. **Finish**: sign out.

### What it looks like

*Screenshots with sample data.*

**1. Sign in to your Immich**

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/1-sign-in-dark.png">
  <img src="docs/images/1-sign-in-light.png" width="600" alt="Step 1: Immich address, email and password, with a link to use an API key instead">
</picture>

**4. Copy to Immich**

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/4-copying-dark.png">
  <img src="docs/images/4-copying-light.png" width="600" alt="Step 4 while copying: progress bar, 7,215 of 18,432 copied, 38.1 GB of 96.4 GB, about 2.2 hours left, and a Pause button">
</picture>

**5. Free up space (optional)**

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/5-free-up-space-dark.png">
  <img src="docs/images/5-free-up-space-light.png" width="600" alt="Step 5: a warning that 18,432 photos and videos confirmed in Immich would be deleted from iCloud, and a box where you type DELETE to confirm">
</picture>

> **Getting the space back:** deleted photos wait in **Recently Deleted** for 30 days,
> just like when you delete them in the Photos app. To free the space right away, on
> your iPhone open Photos → **Recently Deleted** → **Select** → **Delete All**.

### How long will it take?

Plan on roughly **an hour or two for every 20–25 GB** of photos and videos. The app
shows how much your selection is in step 3 and an estimate of the time left while it
copies.

It can seem slow, and that's expected. Here's why:

- **It copies one photo at a time, carefully.** For each one it downloads the file from
  Apple, uploads it to your Immich, then asks Immich to confirm it's an exact copy before
  moving on. A Live Photo is two files (the photo and its short video), and an edited
  photo is two more (your edit and the original). Most of the time goes on waiting for
  these back-and-forth trips, not on actually moving data.
- **Apple sets the download speed.** iCloud sends files at whatever pace it chooses, and
  that varies from day to day. Nothing on your side can make Apple go faster.
- **Lots of small photos take longer than a few big videos of the same total size**,
  because every photo has the same trips to make, however small it is.
- **Your Immich keeps working after each upload.** It makes thumbnails and reads the
  photo's details, which can slow uploads a little on a small server or a Raspberry Pi.

Things that **don't** make it faster: giving the app more memory (it only needs a little,
even for huge videos) or a faster computer to run it on.

What helps: start with a small test (**Try it first**), then run **Everything** and let it
work. On a server you can close the page while it copies, and it carries on. On Windows or
Mac, keep the computer awake. If it's interrupted for any reason, start it again: nothing
that's already copied is copied twice.

> Copying several photos at the same time would make it noticeably faster, and it's
> planned for a future version.

### Not supported yet

Apple ID hardware security keys, shared albums (planned), and Apple's old "two-step
verification". The iCloud Shared Library *is* copied: see the FAQ.

---

## Moving from Google Photos

Google doesn't let apps read your whole library or delete photos, so Google Photos works
from a **Google Takeout export**: zip files of your library that you download from
Google. (We checked every other way in December 2026: Takeout is the only one that gives
you the original files and their details. See [docs/google-photos.md](docs/google-photos.md).)

1. **Ask Google for your export.** Go to [takeout.google.com](https://takeout.google.com),
   click **Deselect all**, tick only **Google Photos**, then **Next step**. Choose **Send
   download link via email**, **Export once**, file type **.zip** and size **50 GB**, and
   click **Create export**.
2. **Download every part** when Google's email arrives (usually the same day, sometimes a
   few days later). Download them soon: the links stop working after about 7 days, and
   each part can only be downloaded 5 times. Google may ask for your password again for
   each part. Don't choose **Add to Drive**: it uses your Google storage.
3. **In the app, choose Google Photos in step 2, then Choose your Takeout files.** Select
   every part (`takeout-…-001.zip`, `-002.zip`, …) right where you downloaded them, or
   drag them onto the page. **Nothing is copied to your server first:** the zips stay on
   your computer, and the app reads each photo from them while it copies. Then carry on
   as usual: choose what to move, then copy.

   <picture>
     <source media="(prefers-color-scheme: dark)" srcset="docs/images/2-google-export-dark.png">
     <img src="docs/images/2-google-export-light.png" width="600" alt="Step 2 with Google Photos chosen: a Choose your Takeout files button, with a note that the files stay on this computer and the app reads each photo from them while it copies">
   </picture>

   Keep the page open, and the computer awake, until the copy finishes. A big export
   takes hours, so set the computer not to sleep while it's plugged in (on Windows:
   Settings, System, Power, *Screen and sleep*). If your browser puts background tabs to
   sleep (Edge's *sleeping tabs*, Chrome's *Memory Saver*), add the app's address to its
   list of sites to keep active. If the computer does go to sleep, the copy pauses
   without failing anything, and carries on by itself when the computer wakes up, as
   long as the page is still open (for up to 12 hours). If the page was closed, open it
   again, choose the same files, and click **Continue**: it picks up where it left off,
   and nothing is copied twice.

   Albums are recreated, favorites and archived photos carry over, iPhone Live Photos
   keep their motion, and edited photos keep their original. Captions you wrote in
   Google Photos, and locations Google added to photos that had none, come along too
   (this needs Immich 2.4 or newer).

   Rather have the copy keep going with the page closed? Put the zips in a folder the app
   can read instead:
   - **Windows or Mac app:** it finds them in your **Downloads** folder by itself, or type
     the folder you saved them in.
   - **On your server:** map the folder that holds them to `/takeout` in the compose file
     (the line is already there, just remove the `#`), then open **Or use a folder on your
     server** in step 2. A folder per person inside it is fine. The app only reads them.
     Like any file the app reads, they need to be readable by everyone on the server,
     which they usually are.
4. **Free up space by hand (optional).** Step 5 shows which **months** are safe to
   delete: every photo from that month is confirmed in Immich. It then shows how to
   delete a month in Google Photos and empty the trash.

   <picture>
     <source media="(prefers-color-scheme: dark)" srcset="docs/images/5-google-months-dark.png">
     <img src="docs/images/5-google-months-light.png" width="600" alt="Step 5 for Google Photos: months from 2022 to 2024 shown as chips, 33 of 36 marked safe to delete in green, with steps for deleting a month in Google Photos and a warning about photos added after the export">
   </picture>

Good to know:

- **"Exact copy" means an exact copy of what Google exported.** If your account used
  **Storage saver**, Google already shrank those photos, and no app can get the
  originals back.
- **Still using Google Photos for a while?** Takeout can also make **scheduled exports**
  (every 2 months for a year) that contain only new photos when Google Photos is the
  only product selected. Bring each one in the same way: what's already in Immich is
  skipped.
- **Why step 3 shows fewer photos than there are files:** Google puts a second copy of
  every album photo in that album's folder, and keeps a Live Photo's video and an edited
  version as files of their own. Each photo is counted once, and step 3 says how the
  numbers add up. Every photo and video type Immich accepts is copied, and anything else
  in the export is named there, so nothing is skipped silently.
- **Not in a Takeout export:** shared albums, and other people's comments and likes.
- **Already moved from iCloud?** Photos Google kept in original quality are recognized
  and skipped. Storage saver copies arrive as near-duplicates, which Immich's duplicate
  finder can tidy up.

---

## Common problems

| You see | What to do |
|---|---|
| **"This page needs its access key"** | Open the link from the app's logs (server) or reopen the app (Windows/Mac). See [About the access key](#about-the-access-key-the-t-part-of-the-link). |
| **"This iCloud account is already being moved in another browser"** | The same Apple ID is signed in on another device or browser. Carry on there, or click **Sign out** there first. |
| **"Immich didn't accept that email and password"** | Use the ones you sign in to Immich with. If you use Google or another single-sign-on service for Immich, click **Use an API key** instead. |
| **"Can't reach Immich"** | Use exactly the address you use to open Immich in your browser, including the number after the colon. |
| **"…not 'localhost'"** | On a server, use your Immich server's network address (like `192.168.1.10:2283`) instead of `localhost`. |
| **"Immich didn't accept that API key"** | Create a new API key in Immich and paste it again. Immich only shows a key once. Or sign in with your Immich email and password instead. |
| **"Apple ID or password is wrong"** | Check them at [appleid.apple.com](https://appleid.apple.com). |
| **"You're signed in. Apple didn't open iCloud Photos yet"** | With Advanced Data Protection, look for Apple's second prompt on your iPhone, iPad or Mac ("allow access to your iCloud data on the web") and tap **Allow**. Otherwise just wait: you stay signed in, and the app checks again by itself every 30 seconds for about 5 minutes, or click **Check again**. No new code is needed. |
| **"Apple is still getting your photo library ready for the web"** | This happens after turning on *Access iCloud Data on the Web*, or the first time a library is opened from the web. You stay signed in and the app checks again by itself; it often takes a minute or two, longer for a big library. If it's still not ready after the automatic checks, click **Check again** later. |
| **The code doesn't work, or never arrived** | Click **Start over to get a new one** under the code box. Signing in again makes Apple send a new code. |
| **"iCloud Photos can't be reached from the web"** | Turn on *Access iCloud Data on the Web* (see [What you'll need](#what-youll-need)). |
| **It seems slow** | That's normal: it copies and checks one photo at a time, and Apple sets the download speed. See [How long will it take?](#how-long-will-it-take) |
| **Some items "didn't copy"** | Click the button to try them again. They stay safely in iCloud until they copy. |
| **"This photo is in your Immich Locked Folder"** | Immich won't let the app look at Locked Folder photos without your PIN, so the app can't confirm they're exact copies and will never delete them from iCloud. You have two options: **check them in Immich yourself and delete them from iCloud by hand**, or **move them out of the Locked Folder, click Try again, free up space in step 5, then move them back into the Locked Folder**. |
| **"…is in the Immich trash"** | That photo is already in Immich, but in its trash. In Immich, open **Trash** and **Restore** it (or empty it from the trash), then try again. |
| **Google Photos: "No Google Photos export found here"** | Put all the Takeout zip files (`takeout-…-001.zip`, `-002.zip`, …) in the folder, then try again. |
| **Google Photos: "…isn't a complete zip file"** | That part is still downloading, or the download was cut off. Download it again from Google's email. |
| **Google Photos: "…in .tgz files"** | The app reads .zip exports. Ask Google for a new export and choose **.zip**. |
| **Google Photos: "On a server, the export has to be in the folder mapped to /takeout"** | Click **Choose your Takeout files** instead: the zips can stay on your computer. Or map the folder that holds them to `/takeout` in the compose file, restart the app, then pick it under **Or use a folder on your server**. |
| **Google Photos: "Choose the same Takeout files again" or "Copying paused: the page sending your Takeout files… was closed"** | The page reads the zips from your computer, so a closed (or reopened) page has to be given them again. Choose the same files in step 2 and click **Continue**. Nothing that's already copied is copied again. |
| **Google Photos: "Some parts look missing"** | Choose every part of the export together. Download any missing part from Google's email (the links last about 7 days). |
| **Google Photos: the page went white or stopped responding after you chose the files** | Quit the browser completely and open it again, then open the app in **one** tab and choose the files again. A browser that has been open for hours, or another tab of the app still holding a big export, can run out of memory while reading the zips' file lists. Nothing is lost: your progress is saved. |
| **Google Photos: "Copying paused: your browser lost access to the Takeout files"** | The computer went to sleep, the browser put the tab to sleep, or the zips went offline (an external drive or a cloud folder). If the page is still open, it carries on by itself. If it keeps pausing, quit and reopen the browser, check the zips are where you chose them, choose them again in step 2, and click **Continue**. |
| **Google Photos: "…couldn't read … twice in a row"** | Click **Try again** once the computer is awake and the zips are where you chose them. If the same file keeps failing, that part of the export may be damaged: download it again from Google's email. |
| **Google Photos: no month is marked safe** | Some photos aren't in Immich yet. Copy them in step 4 first. Photos with no date in the export could belong to any month, so they hold back every month until they're copied. |

Still stuck? [Open an issue](https://github.com/xkenricx/icloud-to-immich/issues) and
describe what you see. For security problems, see [SECURITY.md](SECURITY.md).

## FAQ

**Is this a backup or a sync?**
No, it's for moving your library out of iCloud, once (you can run it again later to
pick up new photos). For a nightly backup that keeps running, use
[icloudpd](https://github.com/icloud-photos-downloader/icloud_photos_downloader).

**I already imported my photos with immich-go or icloudpd. Can I still use this to
free up iCloud?**
Yes. Photos that are already in Immich as exact copies are checked, not uploaded again,
and can then be freed in step 5. Each one is still downloaded from iCloud once to check
it, so it takes about as long as a normal copy.

**Why does it download photos that are already in Immich?**
Apple doesn't give out a checksum Immich can compare with. Downloading each file is the
only way to prove the copy in Immich is exact before anything is deleted from iCloud.

**I share an iCloud Shared Library with my family. Is it copied?**
Yes. Apple keeps it apart from your own library, so the app reads it after yours, and
step 3 shows how many photos are in it, with an option to leave them out. It's never
deleted from iCloud in step 5: deleting a Shared Library photo removes it for everyone
who shares it. (Shared *albums* are different: Apple keeps only reduced-size copies
there. They aren't copied yet.)

**Does it ever delete anything from Immich?**
No. It only adds to Immich. The only thing it can delete is the iCloud copy of photos
it has confirmed are in Immich, and only in step 5, after you type `DELETE`.

**Some photos won't verify. Are they lost?**
No. Anything that isn't confirmed stays in iCloud and is never deleted. The usual
causes are photos in Immich's trash or Locked Folder: see
[Common problems](#common-problems).

**Can I put it on the internet?**
Please don't. It's protected by its access key, but it's meant for your home network,
like most self-hosted tools that handle passwords.

**Google Photos?**
Yes, from a Google Takeout export. See [Moving from Google Photos](#moving-from-google-photos).

**I have photos in iCloud and in Google Photos. Can I move both?**
Yes. Copy one, then click **Switch to Google Photos** (or **Switch to iCloud**) in step 2
and copy the other. Each keeps its own progress, the iCloud sign-in and the chosen Takeout
files are kept while you switch, and photos that are in both are only uploaded once.

**Do I have to copy my Google export to the server first?**
No. Choose the zip files in step 2 and they stay where they are: the page reads each
photo from them while it copies, so keep it open until it's done. (You can still put
them in the server's `/takeout` folder if you'd rather the copy keep going with the page
closed.)

**My Google copy stopped, paused, or the page went white. Did I lose anything?**
No. Progress is saved after every photo, and nothing is copied twice. For a copy that
takes hours, set the computer not to sleep while it's plugged in, keep the app in one
tab, and if the browser starts acting up, quit it, open it again, choose the same files
and click **Continue**. See [Common problems](#common-problems) for each message.

**Why can't it delete from Google Photos for me?**
Google doesn't offer apps any way to delete photos. Step 5 shows which months are safe
and how to delete them in Google Photos yourself.

## API key permissions

If you sign in to Immich with an API key, it can have just these 8 permissions instead of
all of them:

| Permission | What the app uses it for |
|---|---|
| `user.read` | Shows which Immich account you're signed in to |
| `asset.upload` | Uploads photos and videos, and asks Immich whether it already has a file |
| `asset.read` | Checks each copy's checksum to confirm it's exact |
| `asset.update` | Links Live Photos, and marks favorites and archived (hidden) photos |
| `stack.create` | Stacks an edited photo on top of its original |
| `album.read` | Finds albums you already have, so they aren't duplicated |
| `album.create` | Creates albums that don't exist yet |
| `albumAsset.create` | Adds photos to albums |

The app never deletes, trashes or downloads anything from Immich, and doesn't need any
admin permission. These are the same in Immich 3.x and the next major version.

## Privacy

Everything runs on your own computer or server. The app only talks to Apple (iCloud)
and to your Immich. Nothing is sent to the developer or anyone else. It only saves a
small progress file (photo IDs, file names, sizes and checksums: no photos and no
passwords) so a paused copy can carry on.

## Support

The app is free and always will be. If it saved you time, you can
[leave a tip on Ko-fi](https://ko-fi.com/xkendox). Tips help pay for code signing, so the
Windows and Mac downloads can stop showing security warnings.

## For developers

See [BUILDING.md](BUILDING.md).

## License

[MIT](LICENSE)
