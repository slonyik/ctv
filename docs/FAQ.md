# CTV — How do I…?

`<server>` below means your CTV address, e.g. `192.168.50.226:8000`. Your phone must be on the same network.
The **Send from phone** tab in the web UI shows the same instructions with your address filled in.

- [Sign in, add users, guest mode, forgotten password](#sign-in-add-users-guest-mode-forgotten-password)
- [Keep a video private, or share it](#keep-a-video-private-or-share-it)
- [Play, queue or just download a video from my phone](#play-queue-or-just-download-a-video-from-my-phone)
- [Start or stop playing later (timers, sleep timer)](#start-or-stop-playing-later-timers-sleep-timer)
- [Watch a video without keeping it](#watch-a-video-without-keeping-it)
- [Listen with a black screen (music, podcasts, sleep)](#listen-with-a-black-screen-music-podcasts-sleep)
- [Pick up where I left off, save videos for later](#pick-up-where-i-left-off-save-videos-for-later)
- [Use my phone as a remote, reorder the queue](#use-my-phone-as-a-remote-reorder-the-queue)
- [Organise the library with tags and smart playlists](#organise-the-library-with-tags-and-smart-playlists)
- [Find a video when I only remember part of its name](#find-a-video-when-i-only-remember-part-of-its-name)
- [Get new videos from a channel automatically](#get-new-videos-from-a-channel-automatically)
- [Free up space by removing watched videos](#free-up-space-by-removing-watched-videos)
- [Turn on subtitles](#turn-on-subtitles)
- [Set up the Share button on Android / iPhone](#set-up-the-share-button-on-android--iphone)
- [Turn the TV on or off from my phone](#turn-the-tv-on-or-off-from-my-phone)
- [A video says "Sign in to confirm…", is age-restricted, or fails with 403](#a-video-says-sign-in-to-confirm-is-age-restricted-or-fails-with-403)
- [Does CTV download a video twice?](#does-ctv-download-a-video-twice)
- [Start, stop or restart CTV](#start-stop-or-restart-ctv)
- [Update yt-dlp and the other components](#update-yt-dlp-and-the-other-components)
- [See what CTV is doing, or why something failed](#see-what-ctv-is-doing-or-why-something-failed)
- [Back up my settings, or move CTV to another server](#back-up-my-settings-or-move-ctv-to-another-server)

---

## Sign in, add users, guest mode, forgotten password

- **First visit:** CTV asks you to create the **admin** account. On an existing install this happens on the first
  visit after the update. Whoever gets there first becomes admin, so do it right away.
- **Add people:** *Settings → Users → Add user*. A **user** can do everything except settings, TVs setup, updates,
  logs, restart, backup and user management. Tick *Admin* to give someone those too.
- **Your account:** the account button with your name (bottom of the sidebar; under **More** on a phone): change your password or sign out. Changing a password signs
  you out on your other devices.
- **Guest mode:** *Settings → Advanced → Access*. People who are not signed in can then browse and play, but not send links or
  change anything. Off by default.
- **Shortcuts and scripts** use your **API token** instead of a password (see below). The *Send from phone* tab
  shows it. **Make a new token** if it leaks: the old one stops working at once.
- **Forgot the admin password?** On the server:
  - Docker: `docker compose exec ctv python -m ctv.usercli passwd NAME`
  - systemd: in the CTV folder, as the user the service runs as: `.venv/bin/python -m ctv.usercli passwd NAME`
    (add `CTV_DATA_DIR=…` in front if you changed the data folder)
  - `python -m ctv.usercli list` shows the users; `add NAME --admin` creates another admin.

## Keep a video private, or share it

- **Private from the start:** tick **🔒** next to *Send* (shortcuts: add the field `private` = `1`). Only you and
  the admins see the video; it shows 🔒 in the library.
- **Later:** open the video and press **🔒 Make private**, or **Share with everyone** to show it to all users again.
- **Private space:** private videos are kept apart and count toward your private space (1 GB unless the admin
  changed it). The account menu shows how much is used. When it is full, CTV refuses new private downloads: share or
  delete one first. Shared videos don't count.
- **Who can change what:** every video belongs to whoever sent it. Others can play it, but only you and the admins
  can rename, move, pin, delete or share it.
- **Playing on the TV:** private videos play on the TV like any other. The TV is shared, so people in the room see
  it; other users' screens show only "🔒 Private video" in the player bar and Remote.

## Play, queue or just download a video from my phone

Every link is sent with one of three **actions**:

| Action | What happens | Web UI dropdown | `action=` |
|---|---|---|---|
| Play now | Starts on the TV after a few seconds of buffering (replaces what is playing) | ▶ Play now | `play` |
| Play without saving | Like Play now, but no file is kept: the library gets a placeholder to play again or download later | ▶ Play without saving | `stream` |
| Queue | Plays after the current video (immediately if the TV is idle) | ＋ Queue | `queue` |
| Download only | Saved to the library and nothing is sent to the TV; play it later from the library | ⤓ Download only | `download` |
| Play in browser | Downloads it, then plays it in the web page once the download is finished (the TV is not used) | ▶ Play in browser | web UI only |

**Without any setup:** open `http://<server>` on the phone, sign in, paste the link at the top, pick the action in the
dropdown next to it and tap **Send**. Tip: *Add to Home screen* in the browser menu gives you a one-tap icon.

**Good to know**
- **Queue:** the queue is in **Remote** (or **Queue** in the player bar at the bottom), where you can reorder or remove
  items or play one now. The TV moves to the next item when a video ends. Pressing stop on the TV remote does not skip ahead.
- **Download only:** at most two background downloads run at a time (`CTV_MAX_DOWNLOADS`), and the rest wait their
  turn. *Play now* always starts immediately. Pressing Play on a video that is still downloading streams what has arrived so far.
- **Watch on the phone or PC instead:** select videos in the library (or use **Play queue in browser** in Remote) and press
  **▶ Play in browser**. They play in order in the web page; the TV is not affected. Videos still downloading are skipped.
- **TV is off?** *Play now* turns it on first (wake-on-LAN) and starts the video once it is up, typically 10–30 s later.
  On LG, enable *Settings → General → Devices → "Turn on via Wi-Fi"* on the TV. You can switch this off in CTV's Settings.
- **Done watching?** the power button in **Remote** (or *Turn off* on the TVs page) stops playback, remembers the position
  and turns a paired LG TV off.
- **Playlists:** a playlist link with *play* plays the first video and queues the rest. With *queue* or *download*
  it queues or downloads every video.

## Start or stop playing later (timers, sleep timer)

- **Play something later:** open the video and choose **More playback options → Play later…** (or select videos and press **⏰ Play later…**). Choose *in N min* or *at* a
  date and time. At that time it replaces the TV queue and starts; the TV is turned on if it is off.
- **Play a playlist later:** open the playlist (*Filters → Playlist is …*, or the 🗂 Tree) and press **⏰ Play later…** in its bar. It plays the
  playlist as it is at that time, in its order: videos you add or remove meanwhile count. Deleting the playlist removes
  its timers.
- **Sleep timer:** press **Timers** in **Remote** and choose **Stop**: in N minutes, at a time, *when this video
  ends* or *when the queue ends*. Tick *also turn the TV off* to switch it off too.
- **Start the queue later:** **Timers** in Remote → *Start playing* plays what is queued on the TV at that time.
- **Every day / weekdays:** choose *at*, then *every day*, *Mon–Fri*, *Sat–Sun* or *on days…* and a time, e.g. the
  Morning playlist Mon–Fri at 07:00, or a sleep stop every night at 23:30. It stays until you cancel it (🔁 next to **Timers**).
- **Reuse a timer:** fill it in and press **Save…** and give it a name. Under **Saved timers**, **Set** sets it again
  (a *30 min* sleep timer counts from when you press Set; *at 07:00* means the next 07:00). Only who saved it (or an
  admin) can delete it.
- The pending timers are listed in the same dialog (and the next one next to **Timers**); *Cancel* removes one.
  Pressing Stop yourself cancels a *when it ends* timer.

## Watch a video without keeping it

Pick **▶ Play without saving** in the dropdown (or send `action=stream`). It starts on the TV just like *Play now*, but the
file is only temporary: it is deleted when you stop the video, it ends, or the TV plays something else. Seeking works once
the whole video has arrived. It uses no library or private space.

The video stays in the library as a dimmed card marked **Not saved**, with its thumbnail and link:
- **▶** streams it again (fetched from the site again).
- **⤓** (or *⤓ Download to library* in its details) keeps it for good: it becomes a normal library video. If it is
  still on the TV, the temporary file is used and nothing is downloaded again.
- Don't want to see them? Open **Filters** and untick **Show videos played without saving**. The choice is saved for your
  account (guests: in this browser). The filter *Status is Not saved* lists only these.

## Listen with a black screen (music, podcasts, sleep)

Two ways:
- **🌑 Screen off** (LG TVs, paired): press the moon button in **Remote** while something plays. The sound goes on, the screen
  turns black; press it again (or any button on the remote) to bring the picture back. *More playback options → Screen off* in a video's
  details starts it that way. The screen stays off for the rest of the queue and comes back on when you press Stop or
  the queue ends. A start timer can do the same (*🌑 with the screen off*) — e.g. music at night with a stop timer.
- **🎵 Audio only** (any TV): open **Send options** (beside the link box) and tick **Audio only** before sending. CTV fetches only the sound and sends the TV a
  black picture with it, so it downloads a fraction of the data and the saved file is small. The card shows 🎵. The
  same link without Audio only is a separate, full video. From a phone shortcut or curl add `audio_only=true`.

## Pick up where I left off, save videos for later

Open **Home**. **Continue watching** lists the videos you stopped part-way: tap one to resume it on the selected TV. The ×
hides it until you play it again (your position is kept). Tap **+** next to a recent download to put it on **Watch
Later**. Both lists are yours alone; guests see only the recent shared downloads. **Watch Later** and **History** (videos
you watched, newest first) also have their own pages in the sidebar (on a phone under **More**); Continue watching's
**View all** opens the same list in the Library. Hover a thumbnail for **▶** (play on the TV), **🖥** (play in the browser)
and **＋** (add to the queue); on a phone, tap the round ▶ in its corner.

## Use my phone as a remote, reorder the queue

On a phone, open **Remote**: play/pause, stop, ten-second jumps, volume and the queue of the TV picked under the link box.
To put a video next, open its details and choose **Play next** (an idle TV starts it right away). Reorder the queue with
↑ and ↓ or by dragging. If someone else changes the queue at the same time, yours is refreshed instead of overwriting
theirs. **More** has the TVs, your account and the admin pages.

## Organise the library with tags and smart playlists

- **Tag videos:** *+ add tag* in a video's details, or select several and use *🏷 Tag…*. CTV also adds tags itself from
  folder names, the YouTube category and *Filters → Manage tags…* rules ("title contains *ramsay* → *Gordon Ramsay*").
- **Find them:** click a tag chip, use *Filters → Tags has all of / any of / none of*, or type `#tag` in the search box.
- **Smart playlist:** filter by tags, then *Save as smart playlist…* (below the conditions). It always holds whatever has those tags, also
  videos tagged later, and plays like any playlist (timers too).
- **Browse:** *🗂 Tree* in the toolbar lists folders, channels, tags and playlists; the tree view (next to grid and list) groups the results; while searching, its branches can still be collapsed.

## Find a video when I only remember part of its name
Type in the Library search box. Each word must match the start of a word, so "ram" finds *Ramsay*. For part of a
word, set *Match* (next to the box while you search) to *Contains*: "ramsey" then finds *GordonRamsey.Ultimate…*.
*String starts with* finds only titles (or channels, tags) that begin with the text: "nene" then finds *Nene Royal…*
but not *Rock Bottom by NeneRoyal*.
*In* limits the search to the title, the channel or the tags. Put words in quotes for an exact phrase, and add
`-word` to leave out videos that have it: `pasta "julia child" -cake`. Results come in *Best match* order (title
matches first); clearing the search brings back your previous sort.

## Filter the library
Open *Filters* and build conditions, each one a field, an operator and a value: *Channel · is · Blender*. The library
updates as soon as a condition has its value.
- **＋ Add condition** narrows further: a video must meet every condition (*and*).
- **OR** on a condition adds an alternative: *Channel is Blender* **or** *Folder is Films* shows videos that meet either.
- The line above the videos shows what is active, also with the panel closed: *All › Channel is Blender › Length is not
  < 5 min*. Click a part to drop everything after it, its ✕ to remove only that condition, or *All* to clear the filters.

## Show everything except a channel, folder or playlist
In *Filters*, choose the field (channel, folder, source, sent by, status, length, owner or playlist) and the operator **is
not**. You can combine them: *Folder is cooking* and *Channel is not X*. *Folder is not* leaves out only that folder; *is
not under* leaves out its subfolders too. For tags, use *Tags has none of*, or type `-#tag` in the search box.

## Get new videos from a channel automatically

**Subscriptions** (in the sidebar; under **More** on a phone): paste a public channel or playlist link (for a channel with several tabs, its *Videos* page).
Tick **Download new videos** to have new uploads downloaded into the shared library; otherwise the list is there for you
to pick from. CTV checks at startup and about every hour, looking at the newest 30 entries. Subscriptions are personal,
and unfollowing keeps what was already downloaded. If one video can't be downloaded, the subscription shows the error
and the others still come.

## Free up space by removing watched videos

An admin sets *Settings → Library → Remove completed downloads after N days* (0 = off, the default). Once a shared
download has been played on a TV to the end, it is deleted N days later, unless it is pinned, private, from a server
folder, on Watch Later, part-watched by someone, queued or playing on a TV, or due to play from a timer. Playing it again
restarts the count. For a one-off clean-up, *Settings → Storage* lists old unwatched downloads to select and delete.

## Turn on subtitles

Open a finished video's details and pick a language under **Subtitles** (owner or admin). Automatic captions are offered
when the site has them. The browser player shows them; a DLNA TV gets them the next time the video plays, though some
models ignore subtitles sent this way. Cutting the video, or undoing a cut, removes the track because the timing changes.

## Set up the Share button on Android / iPhone

Use this to send a video straight from the YouTube app (or any app) with **Share**. Create one shortcut per action
you want, for example "Play on TV", "Queue on TV" and "Save to CTV". They differ only in the `action` field.
Each shortcut also sends your **API token** (*Send from phone* tab), which tells CTV who you are.

**Android:** install the free app **HTTP Shortcuts**, then create a new shortcut:
- **Method:** `POST`
- **URL:** `http://<server>/api/submit/form`
- **Request body:** *Form data*, with the fields
  - `url` = variable *Shared text*
  - `action` = `play`, `queue` or `download`
  - `token` = your API token
- turn on **Show in share menu**

**iPhone / iPad:** open the **Shortcuts** app and create a new shortcut:
- enable **Show in Share Sheet** (accepts URLs)
- add the action **Get contents of URL** with URL `http://<server>/api/submit/form`, method `POST`, and request body *Form*:
  - `url` = *Shortcut Input*
  - `action` = `play`, `queue` or `download`
  - `token` = your API token

Then in YouTube: **Share → *your shortcut***.

The same works from a computer:
```sh
curl -H 'Authorization: Bearer <token>' -d url='https://youtu.be/VIDEO_ID' -d action=queue http://<server>/api/submit/form
```

## Turn the TV on or off from my phone

Two addresses do it with one tap. They contain your API token (the *Send from phone* tab shows them ready to copy) and act
on the default TV; add `&tv_id=N` for another one (the ID is in the TVs page API, `/api/tvs`).

| | Address |
|---|---|
| Turn on | `http://<server>/api/tv/on?token=<token>` |
| Turn off | `http://<server>/api/tv/off?token=<token>` |

- **No app:** open the address in the phone's browser and *Add to Home screen*. Tapping the icon shows "Turning on …" or the error.
- **Android, HTTP Shortcuts:** new shortcut, method `POST`, that address, no body. Place it on the home screen as a widget.
- **iPhone, Shortcuts:** *Get contents of URL* with that address and method `POST`. Add it to the home screen.

Turn on needs the TV's MAC address (found by *Search the network* while the TV is on) and, on LG, *Turn on via Wi-Fi*
enabled on the TV. Turn off needs a paired LG TV. You usually don't need *Turn on* before playing: CTV turns the TV on by itself.

## A video says "Sign in to confirm…", is age-restricted, or fails with 403

Give CTV your sign-in for that site: **your account button → Site sign-ins → ＋ Add sign-in**.
1. Name it (e.g. *YouTube*) and enter the sites: `youtube.com youtu.be`.
2. Sign in to the site in your browser and get the cookies, either
   - with a browser extension that exports a **cookies.txt** (e.g. "Get cookies.txt LOCALLY"): *Load cookies.txt…*
     or paste it, or
   - from the developer tools (F12) → *Network*: click a request to the site and copy its **Cookie** request header.
   For sites with a normal login form, a username and password may work instead.
3. Paste a failing link into *Test with a link* and press **Test**, then **Retry** the video.

It is used only for links you send (admins can share one *for everyone*). Cookies expire; when downloads fail again,
paste fresh ones. For YouTube, use the cookies of a separate account rather than your main one.

## Does CTV download a video twice?

No. CTV checks twice:

1. **Same link:** if exactly that link is already in the library, or is downloading right now, CTV reuses it immediately.
2. **Same video, different link:** after reading the video's details (about 1–2 s), CTV compares the site and video ID.
   So these all count as one video:
   - `youtu.be/ID`
   - `m.youtube.com/watch?v=ID`
   - `…&t=42s`
   - `…&list=…`

   This also works while the first copy is still downloading: the new request attaches to the running download.
   *Play* waits for its buffer, and *queue* adds it to the queue. The UI shows "Already in the library" or "Already downloading".

**When it does download again**
- The earlier attempt **failed or was cancelled**; sending the link again counts as a retry.
- You **deleted** the video from the library.

**Limitations**
- An existing copy is reused even if your quality settings are now higher; it is not upgraded.
  Delete it and send the link again to get the new quality.
- Files indexed from **server folders** are not matched against links.

## Start, stop or restart CTV

**Docker** (run in the `ctv` folder; add `sudo` if your user is not in the `docker` group):

| Task | Command |
|---|---|
| Start, or update after code changes | `docker compose up -d --build` |
| Stop | `docker compose stop` |
| Logs | `docker compose logs -f` |
| Status | `docker ps --filter name=ctv` |

A container you stopped by hand stays stopped after a reboot. Otherwise it starts automatically.

**systemd** (installed with `deploy/install.sh`):

| Task | Command |
|---|---|
| Start, stop, restart | `sudo systemctl start ctv`, `sudo systemctl stop ctv`, `sudo systemctl restart ctv` |
| Logs | `journalctl -u ctv -f` |
| Put committed code live | `deploy/deploy.sh` (backs up the database, deploys `main` to `../ctv-live`, restarts, waits until CTV answers); `deploy/deploy.sh <commit>` goes back |

Use either Docker or systemd, not both: they share port 8000. To switch to Docker:
```sh
sudo systemctl disable --now ctv.service ctv-ytdlp-update.timer
```

**From the web UI:** *Settings → Advanced → Danger zone → Full restart…* restarts CTV in any setup.
It cancels downloads in progress and may interrupt playback, so you must type `RESTART` to confirm.
Use it when something is stuck.

## Update yt-dlp and the other components

*Settings → Updates* lists every component with its installed and available version.
1. Press **Check for updates**.
2. Press **Update** on a row, or **Update all**.
3. Wait about 10–60 s while CTV installs and self-tests the update (the log shows each step).
4. If a test fails, CTV puts the previous version back by itself. Otherwise a banner asks you to **Restart now**.
5. Changed your mind? **Undo last update**.

By default CTV checks daily and keeps yt-dlp current by itself, restarting only when nothing is playing or
downloading. Change this under *Automatic updates*. If videos suddenly fail to download, check for updates first:
YouTube changes often break older yt-dlp versions.

## See what CTV is doing, or why something failed

Open the **Logs** tab. It follows live by default.
- **Why did a video fail?** Set *Level* to **Warnings**. Each failure has a line like
  `Video 12 failed: <reason> (<link>)`. Common reasons are an outdated yt-dlp (check for updates), "No format between
  360p and 1080p" (very old or low-quality videos: lower *Minimum quality* in Settings), or a removed or private video.
- **TV not reacting?** Set *Area* to **TVs & playback**, and turn on **Debug logging** for more detail.
  Debug logging switches itself off at the next restart.
- **Why did CTV restart, or roll back an update?** Set *Area* to **Updates & restarts**. Entries from before the restart are
  shown above the "current run" marker.
- **Quick health check?** *Settings → Playback → Playback diagnostics* (admins) checks the TVs, disk space and installed components,
  and lists the ten latest failed downloads; pick one to see it and retry.
- **Sharing a problem?** Use **Download log** to get the whole log file (`data/logs/ctv.log`, plus older rotated files).

## Back up my settings, or move CTV to another server

**Back up:** *Settings → Backup → Export configuration*. The browser downloads
`ctv-config-<date>.json` with your settings, TVs and library folder names.

**Restore or copy to another server:** on the target CTV, press **Import configuration…** and pick the file. A preview
lists the settings that change, the TVs that are added or updated, and any warnings. Nothing changes until you press **Import**.

**Good to know**
- **Pairing keys:** with *Include LG pairing keys* ticked (the default), the new server controls the LG TV without pairing
  again. Anyone with the file can then control your TV, so keep it private. Untick it to leave the keys out and pair again after the import.
- **TVs already saved** are updated, not duplicated. Tick *Remove saved TVs that are not in the file* to make the TV list match the file exactly.
- **Server folders** in the file must exist on the new server (with Docker: mounted into the container). The preview warns if one is missing.
- **Not included:** videos, play history and resume positions, and environment settings such as the port. To move everything,
  copy the whole `data/` folder while CTV is stopped instead.
