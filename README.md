# CTV: send a link, watch it on the TV

Send a video link (YouTube first, plus ~1800 other sites via yt-dlp) from any phone or PC on the LAN.
The server fetches the video, **starts playing it on the TV within a few seconds**, keeps the file, and gives
you a web library with thumbnails, animated previews, search, filters, grouping and bulk actions.

Everything runs on open-source tools: **yt-dlp** (fetch), **ffmpeg** (merge/remux/previews),
**DLNA/UPnP** (play on the TV), **LG webOS API** (extras), FastAPI + SQLite + plain JS (no build step).
It does not use the TV's YouTube app.

**How do I…?** Play, queue or just download from your phone, set up the Share button, start and stop CTV, and avoid
duplicate downloads: see **[docs/FAQ.md](docs/FAQ.md)**. How it is built (components, ports, connectivity diagram): **[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)**.

## Install (Ubuntu/Debian)

```sh
git clone … ctv && cd ctv
./deploy/install.sh          # venv, deps, systemd service
```
Open `http://<server-ip>:8000`, go to **TVs → Search the network** (or **Add by IP**), and paste a link.

**Working on the code?** Run the service from its own checkout instead, so edits here never go live by accident:
`deploy/deploy.sh` (once, and after every commit you want live). It backs up the database to `data/backups/`
(newest 10 kept), checks the committed `main` (or any ref: `deploy/deploy.sh <commit>`) out in `../ctv-live`,
restarts `ctv.service` with this repo's `data/`, and waits until CTV answers. Uncommitted changes are never deployed.

Development run: `.venv/bin/python -m ctv.main` (set `CTV_DATA_DIR` and `CTV_PORT` so it doesn't touch the live library). Tests: `.venv/bin/python -m pytest`.
For the optional browser test, install the `browser` extra and run `.venv/bin/python -m playwright install chromium`.
Set `CTV_TEST_CHROMIUM` to use an existing Chromium executable.

### Or with Docker
```sh
docker compose up -d --build     # http://<server-ip>:8000 · logs: docker compose logs -f
```
* Uses **host networking**, which is required: TV discovery uses SSDP multicast, and the TV must reach the server's LAN IP.
* The library lives in `./data` (bind mount). It must be writable by UID 1000; build with
  `--build-arg UID=$(id -u) --build-arg GID=$(id -g)` to match a different host user.
* yt-dlp and the other components are updated by CTV itself (see [Updates](#updates)). Updates live in the container
  until it is recreated (`docker compose up --build`); after that CTV updates again from the image's versions.
* Use either Docker or the systemd service (`deploy/install.sh`), not both: they share port 8000.
  To switch from systemd to Docker: `sudo systemctl disable --now ctv.service ctv-ytdlp-update.timer`.

### LG TV setup (one time)
* Turn on DLNA playback: *Settings → General → Devices → TV Management → "LG Connect Apps"*
  (older webOS: *Network → LG Connect Apps*). Without it the TV appears with "DLNA not enabled".
* Optional: on the TVs page click **Pair** and accept the prompt on the TV. Pairing turns on: auto-detecting 4K panels,
  a "▶ Now playing" banner, volume through webOS, **Turn off** (TVs page, or the power button in Remote; stops playback first and keeps the resume position), and **Turn on** (also enable *Settings → General → Devices →
  "Turn on via Wi-Fi/Mobile"* for wake-on-LAN).
* **Automatic turn-on:** when playback starts and the TV is off, CTV turns it on first and starts the video once the TV
  is up (about 10–30 s). A paired LG reports whether it is off; other TVs are woken after a failed play attempt. Needs the
  TV's MAC address (found by *Search the network* while the TV is on). Switch it off in *Settings → Playback → Turn the TV on automatically*.

## How it works

```
phone ─POST /api/submit─► server ─ yt-dlp (video) ─┐ FIFO
                                  yt-dlp (audio) ─┴► ffmpeg -c copy ─► cache/<id>.ts  (grows ~15× faster than realtime)
TV ◄── DLNA "play http://server/stream/<id>.ts" ◄─── after ~8 s are buffered          (HTTP response follows the growing file)
finalize: remux → media/<folder>/<title> [<id>].mp4 · ffprobe · screenshot · 5 s animated preview
```
* No re-encoding, so it uses almost no CPU. At 1080p and below the server picks H.264 + AAC, which every TV plays.
  Above 1080p (4K TVs) it picks VP9 in Matroska. (YouTube serves 4K only as VP9/AV1, and many LGs can't decode AV1.)
* While a video is still downloading, the TV can't seek (it's a growing stream). As soon as the download finishes, a seek from
  the web UI switches the TV to the finished file at that position. If a TV can't handle growing streams, set
  that TV's *Start playing* option to "after download".
* If a site serves an MP4 that can't be streamed through a pipe, the server downloads it to disk first and then plays it.
* A link that's already in the library replays the local copy instantly. Links to playlists queue every video in the playlist.
* **Play without saving** (`action=stream`) plays the same way but keeps no file. While the TV plays it, the video is in
  `cache/`: seekable once the download is complete, deleted when playback ends (stopped, finished, or another video
  started; also when no TV has played it for about two minutes, or on restart). Stopped early, the download stops too.
  The library keeps a **placeholder** (title, channel, thumbnail, link, watched state; status *not saved*) that uses no
  space. ▶ on it streams the video again, and ⤓ downloads it into the library (same video, same playlists and watched state).
  Sending the same link again with *play*, *queue* or *download* also turns the placeholder into a library video. Each user
  can hide placeholders with *Filters → Show videos played without saving* (saved for the account; for guests, in the browser).

## Users and sign-in
The first visit asks you to create the **admin** account. The admin adds the other users in *Settings → Users*.

| | Admin | User | Guest (optional) |
|---|---|---|---|
| Browse the library, play on the TV, remote control, turn the TV on/off | ✓ | ✓ | ✓ |
| Send links (also 🔒 private ones), manage folders | ✓ | ✓ | |
| Rename, move, pin, make private/share and delete **their own** videos | ✓ (any video) | ✓ | |
| Settings, adding/pairing TVs, updates, logs, restart, backup, users | ✓ | | |

* Browsers stay signed in for a year (cookie). "Sent by" in the library is the user's name.
* **Owners:** a video belongs to the user who sent it. Only they and admins can change or delete it; everyone can
  play it. Videos from before sign-in existed, and scanned server folders, have no owner (admin-only); an admin can
  assign one in the video's details, or to many at once (filter *Owner is no owner*, select all, *Owner…*).
* **🔒 Private videos** (select **Private** when sending, or *Make private* in the details) are visible only to their owner and
  admins. They live in `data/media/.private/<user id>/` and count toward the owner's **private space** (1 GB by
  default: *Settings → Advanced → Access*, per user in *Settings → Users*). When it is full, new private downloads are refused;
  nothing is deleted automatically, and the library size limit never removes private videos. *Share with everyone*
  moves the video back into the library and frees the space. Shortcuts send `private=1`.
* **Guest mode** (*Settings → Advanced → Access*, off by default) lets people who are not signed in browse and play.
* Shortcuts and scripts sign in with the user's **API token** (*Send from phone* tab): `Authorization: Bearer <token>`,
  `X-CTV-Token: <token>`, `?token=<token>` or a `token` form field. Making a new token disables the old one.
  Tokens are hidden in the log.
* The TV reads `/media` and `/stream` without signing in (TVs can't sign in), so anyone on the LAN who knows a
  shared video's number can fetch the file. Private videos are served only with a secret key in the URL (which CTV
  gives the TV) or to a signed-in owner or admin.
* Forgot the admin password? `python -m ctv.usercli passwd NAME` on the server (systemd: in the app folder as the
  service user; Docker: `docker compose exec ctv python -m ctv.usercli passwd NAME`). `list`, `add NAME --admin`,
  `admin NAME on|off` and `delete NAME` also exist.
* Over plain HTTP, passwords and tokens cross the LAN unencrypted: see [docs/HTTPS.md](docs/HTTPS.md).

## Sending links
| From | How |
|---|---|
| Any browser | Paste into the box at the top of the web UI (add it to your phone's home screen) |
| Desktop browser | The **Send to TV** bookmarklet (*Send from phone* tab; uses the browser's sign-in) |
| Android | *HTTP Shortcuts* app → POST form `url=` and `token=` to `http://server:8000/api/submit/form`, shown in the share menu |
| iPhone | Shortcuts → *Get contents of URL*, POST form `url=` (Share Sheet input) and `token=` |
| Shell | `curl -H 'Authorization: Bearer TOKEN' -d url='https://youtu.be/…' -d action=play http://server:8000/api/submit/form` |

`action` is `play` (default), `stream` (play without saving), `queue` or `download`. Add `audio_only=true` (the **Audio only**
box in the web UI) to fetch only the sound: the TV gets a black picture plus the audio (much less data and disk).

**Sound with a black screen**: 🎵 links are audio-only videos (a 🎵 badge; their thumbnail is the site's). On an LG
(paired), the moon button in **Remote** turns the screen off while the video plays and back on again;
*More playback options → Screen off* in the video details plays it with the screen off. It stays off for the rest of the queue and comes
back on at Stop or when the queue ends (any remote button lights it too). Start timers have a *🌑 with the screen off*
option. API: `POST /api/player/{tv}/screen_off` / `screen_on`, `…/play/{id}?screen_off=true`.
To turn the TV on or off with one tap from a phone, use `http://server:8000/api/tv/on?token=TOKEN` and `/api/tv/off?token=TOKEN` (GET or POST; default TV, or `&tv_id=`). The *Send from phone* tab shows them with your token filled in. The full API is at `http://server:8000/docs`.

## Home and Remote

Open **Home** for recent downloads, your playlists, **Continue watching** and **Watch Later**.
Use **Resume on TV** to continue the featured video. The × dismisses it until you play it again
and keeps your position. The + beside a recent title saves it for later. The ⋯ menu opens
playback options and details. **Watch Later**, **History** and **Subscriptions** are personal.
Guests see recent shared downloads. As in the Library, a thumbnail animates on hover and shows
**▶** (play on the TV; resume in *Keep watching*), **🖥** (play in the browser) and **＋** (add to the TV queue);
on a phone the round ▶ in its corner plays it.

The browser's **Back** button steps back through CTV's pages; with a video's details open, Back closes them first.

On a phone, **More** opens personal lists, TVs, account and administrative controls. On desktop,
the button beside CTV collapses the sidebar. CTV remembers this choice in your browser.
To change the TV, audio, privacy or what happens when you send a link, open **Send options**
beside the link field. On a phone the selected TV appears below the field.

Tap the compact player's title or open **Remote** for playback controls, ten-second jumps,
volume and the queue. Available controls depend on the TV. To put a video first in the queue,
open its details and choose **More playback options → Play next**. An idle TV starts it immediately.
Use ↑ and ↓ or drag entries to reorder them. The estimated queue time excludes the current video and
uses known durations and trim points. If another phone changes the order first, CTV refreshes the queue.

## Optional automation and subtitles

* **Subscriptions** follows public channels and playlists supported by yt-dlp. If a channel has
  multiple tabs, use its Videos URL. CTV checks the first 30 entries on startup and roughly hourly.
  Each account manages its own subscriptions. **Download new videos** adds newly discovered links to the
  shared library after the first successful check. The initial list is available for manual downloads.
  An entry that can't be downloaded is shown as the subscription's error and doesn't hold back newer ones.
  Changes beyond the first 30 entries can be missed. Unfollowing leaves existing downloads alone.
* **Settings → Library → Remove completed downloads after** is off at 0 days. When enabled, the hourly
  check permanently deletes eligible shared downloads and their kept originals. CTV records completion
  when TV playback ends within the last 30 seconds and has reached at least 90% of a known end time.
  Starting again resets the clock. Earlier viewing history and manual watched marks do not trigger deletion.
  Private, scanned, pinned, playing, queued, waiting and currently edited files are excluded, as are videos
  saved for later, with an unfinished account position, or that a pending start timer will play (its videos or
  its playlist). The separate library size limit still applies.
* **Video details → Subtitles** lets the owner or admin choose one source track for a finished download.
  Public sources may offer automatic captions. Browser players use WebVTT. Compatible DLNA TVs receive
  an external SRT reference on the next play. Some models ignore external captions. Cutting or restoring
  the video clears the track because the timing can change.
* **Settings → Playback → Playback diagnostics** checks TV connectivity, disk space, installed components and the
  ten most recent failed downloads. Select a failure to inspect the video and retry.

## Library
Grid or list view · animated preview on hover · search across title/channel/description/keywords/tags (SQLite FTS5; `#tag` for a tag) ·
sort by date added/watched/uploaded, length, title, channel, size, resolution, play count ·
group by any of those plus folder, source and sender.

**Filters** are built from conditions, each a field, an operator and a value (*Channel is not X*, *Date added on or after …*).
Fields: folder (with or without its subfolders), channel, tags, playlist, length, Watch Later / Continue watching, watched (by
you or by anyone), dates, quality, status, source, sender, owner, visibility, pinned and file origin. Conditions are combined
with *and*; each can have *or* alternatives. *Is not* leaves those videos out (videos without a channel, owner or known
length stay in). The active conditions are listed above the videos, where each can be removed.

**Search.** Every word must match. By default a word matches the start of a word ("ram" finds *Ramsay*). While you
search, two selectors appear next to the box:
- *Match*: *Word starts with* (any word: "nene" finds *Rock Bottom by **Nene**Royal*), *String starts with* (the whole
  title, channel or tag: "nene" finds only *Nene Royal…*; leading brackets and quotes are skipped), *Contains* (any part
  of a word: "ramsey" finds *GordonRamsey.Ultimate…*, via a trigram FTS5 index) or *Exact phrase*. Case and accents
  are ignored in all of them.
- *In*: *Anywhere*, *Title*, *Channel* or *Tags*.

In any mode, `"two words"` matches a phrase and `-word` leaves out videos that have it (`-#tag`: that have the tag). The sort switches to
*Best match* (title hits first, then channel, then tags, then the rest); clearing the search brings back the sort you
had. Saved views remember *Match* and *In*.
Bulk actions work on a selection **or on everything matching the current filter**: play all in order (the TV
advances by itself), add to queue, move to a folder (real subfolders under `data/media/`), pin, mark watched/unwatched,
add to a playlist, tag/untag, make private/share, set the owner (admins), delete.
Grid and list load 200 videos at a time and fetch more as you scroll (or with *Load more*); the summary line says how
many are loaded. Live updates keep what is loaded and where you are; a new search, filter or sort starts from the top.
A group heading's count ends in `+` while the rest of that group is still to load.

* **Tree:** *🗂 Tree* (toolbar) opens a sidebar with the library's **folders** (nested, counts include subfolders),
  **channels**, **tags** and **playlists** (⚡ = smart); click one to show it in the grid or list (a folder shows
  its subfolders too; Ctrl-click a tag to add it to the tag filter). On phones it slides in from the left. The
  **tree view** (next to grid and list) shows the current results as a collapsible tree *by* folder, channel,
  tag or playlist: each branch shows its count and length, its checkbox selects everything in it, and ▶ / ＋ play
  or queue the branch in order (a playlist in its own order). It always holds the whole library (or everything the
  search and filters match), fetched in parts. A search opens every branch so the matches show; you can still
  collapse them (or use *Collapse all* / *Expand all*), and a new search opens them again.
* **Watched state is per user:** play count, "last watched" and the resume position are kept for each signed-in user
  (the one who started playback on the TV; a queue keeps that person as it advances). ✓ on a card means you watched
  it, a progress bar shows where you stopped. Guests see the totals of everyone, which the retention limit also uses.
* **Start and end points** (✂): in a video's details, drag the two handles on the bar under the preview (or type the
  times, or take the preview player's position with *use current*) and *Save*. The video then starts at the start point
  and stops at the end point, on the TV and in the browser player, for everyone. Reaching the end point counts as
  finished (watched, and the queue moves on). The video always begins at the start point; *⏯ Continue at …* (details panel)
  resumes where you stopped. Only the video's owner or an admin can set them. A video still downloading (streamed) starts at 0, because the
  stream can't seek yet.
* **Save cut** (✂ *Save cut…* next to the start/end points): replaces the file with just that part, so it takes less
  space and the TV starts exactly at the start point. It is a *smart cut*: only the frames from the start point to the
  next keyframe (usually under 2–5 s) are re-encoded, in the same codec (H.264, VP9 or AV1) at high quality; the rest
  is copied unchanged, so it takes seconds even for long videos. If that isn't possible (an unusual codec), it cuts at
  the keyframe before the start point and playback skips the few extra seconds. The original stays next to the new
  file as `__remove__<name>`; *↶ Undo cut* in the details puts it back (with the old start/end points) while it exists.
  Kept originals are removed oldest first, before anything else, when free disk space drops below *Keep at least N GB
  free* (Settings → Library, default 3), or when the library limit or the owner's private space is exceeded. Only
  downloaded videos can be cut (not files from server folders), and not while a TV is playing them.
* **Saved views** lets you name and reuse the current search, filters, sort order and grouping.
  Views are personal. *Copy link* gives a `/#view=<id>` URL that opens the view, e.g. as a phone home-screen shortcut.
* **Playlists:** named, ordered lists, separate from folders (a video can be in many). *Add to playlist…* in the
  selection bar; pick it in the 🗂 Tree or with *Filters → Playlist is …* to see it in its order, arrange it with ↑ ↓ ✕, and *Play all*
  to play it on the TV. Everyone signed in sees every playlist; only its creator and admins change it. A private
  video in a playlist shows only for those who may see it.
* **Tags:** shared labels. Anyone signed in can tag the videos they can see: *+ add tag* in a video's details, or
  *🏷 Tag…* / *Untag…* in the selection bar. CTV also tags by itself (lighter chips): from **folder names**
  (`cook/RaymondBlanc/KitchenSecrets` → *Cook*, *Raymond Blanc*, *Kitchen Secrets*; generic names like `data` and
  season markers like `S01` are skipped), from the source's **category** (YouTube) and a file's **genre**, and from
  **rules** (*Filters → Manage tags…*: "title contains *ramsay* → *Gordon Ramsay*"; the text must start a word, case
  ignored; applied to the whole library and to new videos). Removing a generated tag from a video keeps it off that
  video. In *Manage tags…* whoever made a tag, or an admin, renames it (to another tag's name = merge) or deletes it
  everywhere; a deleted generated tag is not made again. The keywords a video came with (YouTube keywords) are shown
  under *Keywords* in the details and stay searchable, but are not tags. Click a tag chip to filter by it; *Filters →
  Tags* combines tags (*has all of* / *has any of* / *has none of*), and `#tag` (or `#"two words"`) in the
  search box finds a tag by its name or the start of it.
* **Smart playlists:** *Save as smart playlist…* (in *Filters*, once it has a tag condition) makes a playlist from tags: it always lists
  the videos that have them, also ones tagged later, in the order chosen (date added, title, …). *Edit tags…* in the
  playlist bar changes them. It plays, and works with timers, like any playlist; a timer plays what has the tags when
  it fires. Its videos can't be arranged or added by hand: change their tags instead.
* **Storage** (*Settings*, admins): disk use (library, kept originals of cut videos, other files, free, the size limit), space by folder, channel
  and owner, and a clean-up helper: *Show in library* lists shared, unpinned downloads not played (or never watched)
  for N days, biggest first, so you can select and delete them. Videos are deleted automatically only by the library
  size limit and, when it is turned on, by *Remove completed downloads after N days* (see
  [Optional automation](#optional-automation-and-subtitles)); kept originals of cut videos also by the free-space setting.
The detail panel shows full metadata and play history, can play the file in the browser, and offers resume or play-from-start.
**▶ Play in browser** (selection bar, video detail panel, the link dropdown, and *Play queue in browser* in the TV queue panel) plays the list in order right in the
web page, with previous/next and automatic advance; the TV and its queue are not touched. Only finished downloads play there,
and the browser must support the codec (4K VP9-in-MKV files may not play in every browser).
**⏰ Timers** start or stop TV playback later, once or repeating (*at* a time *every day*, *Mon–Fri*, *Sat–Sun* or
on chosen days, in the browser's time zone; a repeating timer moves to its next day after firing). *Save…* keeps a timer
under a name; *Saved timers* in the dialog sets it again with one click. Details: *Play later…* (video details → *More playback options*; *⏰ Play later…* in the selection bar and the playlist
bar) starts the videos in N minutes or at a date and time, replacing the TV queue. A playlist timer plays the playlist as it
is when the timer fires (in its order; deleting the playlist removes its timers);
the **Timers** button in **Remote** sets a stop timer (in N minutes, at a time, when the video ends or when the queue
ends; optionally also turning the TV off) or starts what is queued. A start timer turns the TV on if it is off. Timers
survive a restart; one whose time passed while CTV was off for more than 10 minutes is dropped (a repeating one skips
to its next day). Stopping playback by
hand cancels a "when it ends" timer. API: `GET/POST /api/timers`, `DELETE /api/timers/{id}`; saved timers: `GET/POST /api/timer-presets`,
`POST /api/timer-presets/{id}/use`, `DELETE /api/timer-presets/{id}`.

## Sites that need a sign-in
Some videos only download when you're signed in: age-restricted or members-only ones, YouTube's "confirm you're not a
bot", or sites behind a login. In **your account (the button with your name) → Site sign-ins**, add the site's domains and either **cookies**
(paste or load a cookies.txt, or paste the browser's `Cookie:` header line) or a **username and password**. Downloads
of links you send to those sites (subdomains included) use your sign-in: yt-dlp gets the cookies file and the
username/password; direct media links get `Cookie` / `Authorization` headers. *Test with a link* checks that it still
works. Admins can mark an entry *for everyone*; it is used when someone (or a guest) has no entry of their own.

Cookies and passwords are stored in the database (CTV needs them to sign in) and never shown again: the API only
says whether they are set. They are part of a full backup but not of the configuration export. New download sources
get the matching sign-in through `Source.resolve(…, auth=)` (see `ctv/sitelogins.py`). API: `GET/POST
/api/site-logins`, `PATCH/DELETE /api/site-logins/{id}`, `POST /api/site-logins/{id}/test?url=`.

## Videos already on the server
*Settings → Library → Server folders*: list one or more folders, and every video in them (mp4, mkv, webm, mov, avi, ts, …,
including subfolders) joins the library with metadata, a screenshot and a preview. Files are **indexed in place**:
CTV never changes, moves or deletes them. "Delete" only removes the library entry, and "Move" only changes the library
folder label. A rescan runs at startup, every 15 minutes (configurable) and from **Scan now**. It adds new files,
updates changed ones and unlists files that are gone. A folder that is temporarily unavailable (an unmounted disk, an
offline NAS) is skipped, never purged. That includes a folder that is there but holds no video while the library has
videos from it: usually a mount point whose disk or share is gone. Its videos stay, and *Server folders* shows it as
"empty (not mounted?)". To really drop a folder's videos, remove the folder from the list. Files modified in the last 30 s are skipped until they finish copying.

With Docker, mount the folder (read-only is fine) and enter the *container* path in Settings:
```yaml
    volumes:
      - /srv/videos:/videos:ro
```
TVs play the files as they are (no transcoding), so the codecs must be ones your TV supports. H.264/HEVC in MP4 or MKV is safe on LG.

## Configuration
Runtime settings are in the web UI (*Settings*): minimum and maximum quality (default 1080p, also capped per TV),
buffer seconds, turning the TV on automatically when playback starts, preview format (animated WebP by default, GIF optional), retention limit in GB (oldest unpinned videos are
removed first), free space to keep (kept originals of cut videos are removed below it), default folder, resume playback, TV notifications.

Environment variables (set in `/etc/systemd/system/ctv.service`):

| Variable | Default | |
|---|---|---|
| `CTV_DATA_DIR` | `./data` | library, database, thumbnails |
| `CTV_PORT` | `8000` | |
| `CTV_PUBLIC_HOST` | auto | IP the TV uses to reach this server (auto-detected per TV) |
| `CTV_MAX_DOWNLOADS` | `2` | parallel background downloads ("play now" always starts immediately) |

## Extending
* **New TV type** (Chromecast, Kodi, Samsung Tizen…): subclass `ctv/targets/base.py:Target` and register it in
  `ctv/targets/__init__.py:KINDS`. Generic DLNA already covers most TVs.
* **New video source**: implement the `Source` protocol in `ctv/sources/base.py` and add it to
  `ctv/sources/__init__.py:SOURCES`. yt-dlp already handles most sites.

## Full restart
*Settings → Advanced → Danger zone → Full restart…* restarts the whole CTV server. It cancels downloads in progress (retry them
afterwards), may interrupt playback, and requires typing `RESTART`.
It works the same everywhere: CTV shuts down gracefully and then replaces its own process (same PID). The Docker
container and the systemd service therefore stay up, and a manual run restarts in its terminal. If the new process fails to
start, Docker's restart policy or systemd's `Restart=on-failure` brings it back (a manual run stays stopped).
Same via API: `curl -X POST -H 'content-type: application/json' -d '{"confirm":"RESTART"}' http://server:8000/api/system/restart`.

## Updates
*Settings → Updates* shows the version of every component: yt-dlp, the Python libraries, ffmpeg, Python and CTV.
**Check for updates** asks pip what it would install, respecting compatibility. **Update** or **Update all**
installs the updates, and **Undo last update** puts the previous versions back.

Every update is **fail-safe**:
1. CTV records the exact installed versions (`pip freeze`).
2. For yt-dlp, it first tests whether the *current* version can read a short public video (the baseline).
3. It installs the update.
4. It self-tests the new versions in separate processes: yt-dlp starts, yt-dlp still reads the test video (this
   counts only if the baseline passed), and a temporary copy of CTV starts on a spare port and answers.
5. If anything fails, it reinstalls the recorded versions automatically.
6. On success, CTV asks for a restart. After the restart, `ctv.boot` keeps watching: if CTV can't import or start
   (or crashes 3 times), it reinstalls the previous versions and starts again. Once CTV has run healthily for 20 s,
   the update counts as verified.

Versions that had to be rolled back are never installed again automatically.

**Automatic updates** (setting):

| Policy | Behaviour |
|---|---|
| Check daily · install yt-dlp automatically (default) | yt-dlp is updated, self-tested and loaded with a restart once nothing is playing or downloading. Other components are only shown. |
| Check daily · I install updates myself | Only shows what is available, with a ● badge on the Settings tab |
| Manual | Checks only when you press the button |

ffmpeg, Python and CTV itself are updated outside CTV: rebuild the Docker image (`docker compose build --pull`) or use
the OS (`apt upgrade`, `git pull`). API: `GET /api/updates`, `POST /api/updates/check`, `POST /api/updates/install`,
`POST /api/updates/undo`.

## Logs
The **Logs** tab shows what CTV is doing, live. You can filter by level (debug, info, warnings, errors) and by area
(downloads, TVs and playback, library and folder scans, updates and restarts, server), and search the text.
HTTP requests are hidden unless you tick the box. **Debug logging** adds detail until the next restart. **Download log** saves the full log file.

The log is kept in `data/logs/ctv.log`, rotated at 4 × 2 MB, and shown across restarts: entries from before the
last restart appear above a "current run" marker. That includes the boot guard's messages when it rolls back an update.
The process also logs to stdout, so `docker compose logs` and `journalctl -u ctv` still work.

## Full backup and restore
*Settings → Backup → Download full backup* saves the whole database (`ctv-backup-<date>.db`): videos and their
details, users and passwords, private videos, per-user watched state, playlists, saved views, play history, settings and
TVs. It is a consistent snapshot taken while CTV runs. The video files, thumbnails and previews are **not** included:
back up `data/media` (and `data/thumbs`, `data/previews`) separately if you need them. The file holds password hashes,
API tokens and LG pairing keys, so keep it private.

**Restore full backup…** checks the file first (a CTV database, not damaged, not from a newer CTV) and shows what is in
it. After you type RESTORE, CTV restarts and puts the backup in place before it opens the database; the database it
replaces is kept as `data/ctv-before-restore-<time>.db`. A backup from an older CTV is upgraded when it starts. Video
files are not touched: videos added after the backup stay on disk but leave the library, and videos deleted since then
are listed but can't play. You may need to sign in again with the passwords from the backup.

API (admins): `GET /api/backup/download`, `POST /api/backup/restore[?dry_run=true]` (multipart: `file`, `confirm=RESTORE`).

## Backup and restore of the configuration
*Settings → Backup → Export configuration* saves the settings, the TVs (with LG pairing keys unless you untick the box)
and the library folder names to `ctv-config-<date>.json`. **Import configuration…** shows what would change before
anything is applied, and applies all of it or nothing. TVs are matched by their UPnP UDN, then by IP; a matched TV is
updated and keeps its pairing key unless the file brings one. Saved TVs missing from the file are only removed if you
tick that option. Videos, play history and environment variables are not part of the file; back up `data/` for those.

API: `GET /api/config/export[?keys=false]`, `POST /api/config/import[?dry_run=true&replace_tvs=true]` with the file as the JSON body.

## Troubleshooting
* *Video won't play / "Download failed"*: yt-dlp is probably outdated. Go to *Settings → Updates → Check for updates*.
* *TV not found*: the TV must be on, on the same subnet (SSDP multicast), with DLNA enabled. Otherwise add it by IP.
* *TV found but playback fails after a TV restart*: the server re-discovers the TV's DLNA port automatically. Use *Check* on the TVs page.
* *"The TV did not start …"*: the TV took the video but stayed stopped for 20 s, usually a format it can't play. CTV no
  longer counts it as playing, so the next Play or Queue starts at once.
* Logs: the **Logs** tab (filter *Warnings*), or `docker compose logs -f` / `journalctl -u ctv -f`.

## Not included yet (by design)
Plain HTTP by default, so passwords and tokens are readable on the LAN, and video files are served without sign-in (for the TV). Run it only on a trusted LAN. To add HTTPS (your own local CA or a certificate from a public CA), see **[docs/HTTPS.md](docs/HTTPS.md)**. Downloading may conflict with a site's terms of
service; this tool is for personal use, and that responsibility is yours.
