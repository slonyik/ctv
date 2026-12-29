# CTV architecture

CTV is one Python process (FastAPI + asyncio) on a LAN server. It fetches videos with **yt-dlp**, joins and
converts them with **ffmpeg** (no re-encoding), keeps them in a library on disk, and plays them on TVs over **DLNA/UPnP**
(plus the **LG webOS** API for extras). The web UI is plain HTML/JS served by the same process.
There is no build step, no external database and no message broker.

Diagrams are [Mermaid](https://mermaid.js.org/) and render on GitHub.

- [1. Connectivity](#1-connectivity)
- [2. Ports and protocols](#2-ports-and-protocols)
- [3. Components](#3-components)
- [4. Main flows](#4-main-flows)
- [5. Data on disk](#5-data-on-disk)
- [6. Deployment](#6-deployment)
- [7. Extension points](#7-extension-points)
- [8. Deliberate limits](#8-deliberate-limits)

---

## 1. Connectivity

```mermaid
flowchart LR
    subgraph Internet
        YT["YouTube and ~1800 other sites<br/>(HTTPS)"]
        PYPI["PyPI<br/>(component updates)"]
    end

    subgraph LAN["Home LAN (trusted; UI and API need sign-in)"]
        PHONE["📱 Phone / 💻 PC<br/>browser, Share shortcut,<br/>bookmarklet, curl"]

        subgraph SERVER["CTV server (Docker, host network)"]
            API["FastAPI · :8000<br/>web UI · REST API · SSE"]
            STREAM["/stream · /media<br/>(served to the TV)"]
            PIPE["Download pipeline<br/>yt-dlp → ffmpeg"]
            PLAYER["Player + TV targets<br/>DLNA · webOS · WoL"]
            DISK[("data/<br/>SQLite · media · cache")]
        end

        TV["📺 TV<br/>DLNA MediaRenderer<br/>LG webOS"]
    end

    PHONE -- "HTTP :8000<br/>pages, API, live events (SSE)" --> API
    PHONE -- "HTTP :8000 /media<br/>Play in browser" --> STREAM
    PIPE -- "HTTPS" --> YT
    API -. "HTTPS (pip)" .-> PYPI
    PLAYER -- "SSDP M-SEARCH<br/>UDP 1900 multicast/unicast" --> TV
    PLAYER -- "UPnP SOAP over HTTP<br/>(TV's own port, from SSDP)" --> TV
    PLAYER -- "WebSocket wss :3001 / ws :3000<br/>(LG webOS, paired)" --> TV
    PLAYER -- "Wake-on-LAN<br/>UDP 9 broadcast" --> TV
    TV -- "HTTP GET :8000<br/>/stream/&lt;id&gt; · /media/&lt;id&gt;" --> STREAM
    PIPE --- DISK
    STREAM --- DISK
```

How it fits together:
- **The TV pulls the video.** CTV only tells the TV, over DLNA, which URL to fetch, and the TV then downloads it from CTV
  over HTTP. So the TV must be able to reach the server's LAN address. CTV picks the right address per TV
  (`config.local_ip_for`, the local IP that routes to that TV), so this also works on a server with several network cards.
- **Wake-on-LAN** goes out of the network card that routes to the TV (`discovery.wol_route`), as a subnet broadcast, a
  global broadcast, and a unicast to the TV.
- **Host networking is required** in Docker. SSDP discovery uses multicast, and the TV must reach the server's real LAN IP.
- **Internet access** is needed only to fetch videos (yt-dlp) and for component updates (pip). Playback from the library
  works offline.

## 2. Ports and protocols

| From → to | Port / protocol | Purpose | Code |
|---|---|---|---|
| Browser, phone → CTV | TCP 8000, HTTP | Web UI, REST API (`/api/...`, docs at `/docs`), live events (SSE `/api/events`) | `api/*`, `main.py` |
| TV → CTV | TCP 8000, HTTP | `/stream/<id>.ts` (growing file, not seekable), `/media/<id>.<ext>` (finished, Range/seek) | `streaming.py` |
| CTV → TV | UDP 1900, SSDP | Find DLNA renderers (multicast on every interface, or unicast to one IP) | `targets/discovery.py` |
| CTV → TV | TCP, TV's port, UPnP/SOAP | `SetAVTransportURI`, play, pause, seek, stop, volume, status polling every 2 s | `targets/dlna.py` |
| CTV → LG TV | TCP 3001 wss (3000 ws), WebSocket | Pairing, power state, power on/off, "Now playing" toast, volume, model/4K detection | `targets/lg_webos.py` |
| CTV → TV | UDP 9, broadcast | Wake-on-LAN magic packet | `targets/lg_webos.py:send_wol` |
| CTV → Internet | TCP 443, HTTPS | yt-dlp downloads; pip update checks and installs | `sources/ytdlp.py`, `updater.py` |

## 3. Components

```mermaid
flowchart TB
    subgraph UI["ctv/static (no build step)"]
        HTML["index.html · app.css<br/>app.js + modules home.js · queue.js · ui.js"]
    end

    subgraph HTTP["HTTP layer"]
        CORE["api/core.py<br/>submit · jobs · settings · config export/import · SSE · restart"]
        LIBAPI["api/library.py · tags · playlists<br/>list/search · bulk ops · folders"]
        TVAPI["api/tvs.py<br/>TVs · pairing · remote control · /api/tv/on|off"]
        UPDAPI["api/updates.py · api/logs.py · api/users.py"]
        AUTOAPI["automation.py · captions.py<br/>subscriptions · cleanup · diagnostics · subtitles"]
        STR["streaming.py<br/>/stream · /media"]
    end

    subgraph CORE_SVC["Services (created in main.py, shared via app.state)"]
        JOBS["pipeline.py · JobManager<br/>resolve → download → finalize"]
        PLAY["player.py · PlayerManager<br/>per-TV session, queue, resume, auto-wake"]
        SCAN["scanner.py<br/>index server folders in place"]
        TIM["timers.py<br/>start/stop later, repeating"]
        UPD["updater.py<br/>fail-safe pip updates"]
        BUS["events.py · EventBus<br/>pub/sub → SSE"]
        LOGB["logbuffer.py<br/>ring buffer + rotating file"]
    end

    subgraph ADAPT["Adapters"]
        SRC["sources/<br/>ytdlp.py · direct.py"]
        TGT["targets/<br/>dlna.py · lg_webos.py · discovery.py"]
        MEDIA["media.py<br/>ffmpeg / ffprobe"]
    end

    DB[("db.py · SQLite (WAL)<br/>library.py: query builder<br/>configio.py: export/import")]
    BOOT["boot.py<br/>entry point · rollback guard"]

    HTML <--> CORE & LIBAPI & TVAPI & UPDAPI & AUTOAPI
    AUTOAPI --> JOBS & DB
    TIM --> PLAY
    CORE --> JOBS & PLAY & SCAN
    LIBAPI --> JOBS & PLAY
    TVAPI --> PLAY & TGT
    UPDAPI --> UPD & LOGB
    JOBS --> SRC & MEDIA & DB
    JOBS -- "ready to play" --> PLAY
    PLAY --> TGT & DB
    SCAN --> MEDIA & DB
    STR --> DB
    JOBS & PLAY & SCAN & UPD --> BUS
    BUS --> CORE
    BOOT -. starts .-> HTTP
```

| Module | Responsibility |
|---|---|
| `boot.py` | Process entry point (standard library only). After a component update, rolls back to the previous versions if CTV fails to import, start, or stay up. |
| `main.py` | Builds the FastAPI app and wires the services together; serves `index.html` with versioned `app.js` and `app.css` links, and `/static` with `Cache-Control: no-cache` (the modules `app.js` imports have no version in their URL). |
| `config.py` | Environment settings (`CTV_*`) and the defaults and types of the runtime settings stored in the database. |
| `db.py` | One shared SQLite connection (WAL, autocommit) behind a lock, and the numbered schema migrations (`PRAGMA user_version`). Tables: `videos` (with two full-text indexes: word prefixes and trigrams for "contains"; ids are never reused), `plays`, `tvs`, `settings`, `folders`; `users`, `sessions`, per-user `user_videos` (watched state, resume position) and `watch_later`; `playlists`, `playlist_items`, `saved_views`; `tags`, `video_tags`, `tag_rules`; `timers`, `timer_presets`; `site_logins`; `cut_originals`; `captions`; `subscriptions`, `subscription_seen`. |
| `library.py` | Turns filter ("is", and `not_…` for "is not"; `any_of` holds groups of OR alternatives, ANDed with the rest, and anything invalid in it is refused with a 400), search (words, "phrases", -exclusions; starts-with, contains or exact phrase; anywhere, title, channel or tags), sort (incl. Best match) and group options into SQL (paged with `limit`/`offset`, at most 2000 a request; the UI fetches pages). Smart playlists become tag filters. Unit-tested. |
| `access.py`, `auth.py` | Who may see and change what (private videos, owner rule, private space), and sign-in: passwords, session cookies, API tokens, the per-route access levels. |
| `watch.py` | Per-user watched state and resume position. |
| `tagging.py` | Generated tags (from folder names, category, genre) and tag rules. |
| `timers.py` | Start and stop timers, once or repeating, and saved timers. |
| `automation.py` | Hourly: removal of completed shared downloads after N days (off by default), and personal subscriptions to public channels and playlists. Also the playback diagnostics. |
| `captions.py` | One subtitle track per finished video, fetched with yt-dlp and stored as WebVTT (browsers) and SRT (sent to DLNA TVs). |
| `sitelogins.py` | Cookies and passwords for sites that need a sign-in, handed to yt-dlp and direct downloads. |
| `backup.py` | Full database backup and restore (a restored file is put in place at the next start). |
| `pipeline.py` | Download jobs: deduplication, quality choice, yt-dlp → ffmpeg into a growing cache file, finalize into the library, retention. |
| `media.py` | ffprobe metadata, remux, screenshot, animated preview. |
| `streaming.py` | Serves files to TVs and browsers, with DLNA headers; follows a growing file like `tail -f`. |
| `player.py` | One session per TV: current video, queue and auto-advance, resume position, status polling, remote control, automatic turn-on. |
| `targets/` | TV adapters: generic DLNA, LG webOS (DLNA plus extras), discovery (SSDP, interface and wake-on-LAN route lookup). |
| `sources/` | Link adapters: yt-dlp (catch-all), direct media links. |
| `scanner.py` | Indexes videos in server folders in place. Never modifies, moves or deletes them. A missing or empty (unmounted) folder keeps its entries. |
| `updater.py` | Checks for and installs component updates (yt-dlp first), self-tests them, and reverts automatically if a test fails. |
| `configio.py` | Export and import of settings, TVs and folder names (all or nothing, with a dry run). |
| `events.py`, `logbuffer.py` | Live UI updates (SSE), and the log shown in the Logs tab. |
| `system.py` | Runtime info and the full restart (the process replaces itself). |
| `static/` | The web UI without a build step: `app.js` (an ES module) imports `home.js` (Home, Watch Later, History, Subscriptions), `queue.js` (the Remote's queue) and `ui.js` (sidebar navigation, Settings sections, icons, the confirm dialog and the ⋯ card menu). |

## 4. Main flows

### Send a link and play it on the TV

```mermaid
sequenceDiagram
    autonumber
    participant U as Phone / browser
    participant A as API (core.py)
    participant J as JobManager
    participant Y as yt-dlp + ffmpeg
    participant P as PlayerManager
    participant T as TV

    U->>A: POST /api/submit {url, action: play}
    A->>J: submit(url)
    J-->>A: video_id (or existing copy)
    A-->>U: 200 {video_id}
    J->>Y: resolve metadata, pick formats (min/max quality, TV cap)
    Y-->>J: video + audio into FIFOs → ffmpeg -c copy → cache/{id}.ts
    Note over J: ~8 s buffered → "ready"
    J->>P: play_video(tv, id)
    opt auto_wake and TV off
        P->>T: Wake-on-LAN + webOS power on
        P->>T: retry play every 3 s (≤ 60 s)
    end
    P->>T: DLNA SetAVTransportURI http://server:8000/stream/{id}.ts + Play
    T->>A: GET /stream/{id}.ts (follows the growing file)
    Y-->>J: download complete
    J->>J: finalize: remux → media/{folder}/{title} [{id}].mp4, probe, screenshot, preview
    Note over P,T: status polled every 2 s → resume position, auto-advance queue, SSE to UI
```

- **Queue and download-only** go through the same pipeline. A queued video is handed to the player's queue instead of
  played; a download-only video is never sent to a TV.
- **Already in the library:** the existing file is played straight from `/media/<id>.<ext>`, which is seekable.
- **Seeking while streaming** is not possible. Once the download finishes, a seek switches the TV to the finished file at that position.
- **Play without saving** (`action=stream`, `videos.stream_only=1`) runs the same pipeline without the finalize step.
  When the download is complete, the row gets status `linked` (a placeholder: metadata and a thumbnail from the cache
  file, no `path`, `filesize` NULL), so quota, retention and size totals leave it out. The cache file is served by
  `/stream` (seekable once complete) until the player leaves the video (`PlayerManager._left` → `JobManager.release_stream`).
  A safety check deletes it when no TV has played it for two checks a minute apart. Playback that stops early cancels
  the download, and the row still becomes `linked`. Playing a `linked` row runs a new stream job on the same row
  (`JobManager.start_on`). Downloading it (`/api/videos/<id>/download`) finalizes the cache file if it is complete,
  or downloads it again. A restart turns stream rows that were in progress into `linked`.
- **Play in browser** uses only `/media/<id>`: the browser's `<video>` plays finished files in order, and the TV is not involved.

### Live UI updates
Services publish events (`job`, `player`, `video_updated`, `scan`, `toast`, …) on the in-process `EventBus`.
`GET /api/events` streams them to every open browser as Server-Sent Events. There is no polling, except in the Logs tab.

### Fail-safe updates
`updater.py`: `pip freeze` → baseline test → `pip install --upgrade` → self-tests in separate processes (yt-dlp starts
and reads a test video, and a copy of CTV starts on a spare port) → on failure reinstall the recorded versions → on
success restart. `boot.py` reverts again if the restarted CTV can't come up.

## 5. Data on disk

Everything lives in `CTV_DATA_DIR` (`./data`, mounted at `/data` in Docker). It is not in git.

```
data/
├── ctv.db (+ -wal, -shm)   SQLite: the library, users, playlists, tags, timers, TVs (incl. LG pairing keys), settings, …
├── media/<folder>/…        finished videos  "<title> [<id>].mp4|.mkv"
├── cache/                  growing files while downloading (deleted after finalize)
├── thumbs/  previews/      screenshot and 5 s animated preview per video
├── logs/ctv.log*           rotating log (4 × 2 MB)
├── update-state.json       update history / pending rollback record
└── restore-pending.db      only after "Restore" in Settings: put in place at the next start
```

Videos in server folders (`scan_folders`) stay where they are. Only their metadata, screenshot and preview are stored.

## 6. Deployment

| | Docker | systemd |
|---|---|---|
| Start | `docker compose up -d --build` | `deploy/install.sh` → `ctv.service` |
| Network | `network_mode: host` (required) | host |
| Code | baked into the image; rebuild to update | git checkout + venv; with `deploy/deploy.sh`, a separate live checkout (`../ctv-live`, own venv) that runs a committed version |
| Data | `./data` bind mount | `./data` |
| Restart policy | `unless-stopped` | `Restart=on-failure` |

Use one or the other. Both listen on port 8000.

## 7. Extension points

- **New TV kind** (Chromecast, Kodi, Samsung…): subclass `targets/base.py:Target` (play, pause, seek, status, optional
  `wake`, `power_off`, `is_on`, `notify`) and register it in `targets/__init__.py:KINDS`. Capabilities drive what the UI shows.
- **New video source:** implement `sources/base.py:Source` (`can_handle`, `resolve` → metadata plus input commands) and add it to
  `sources/__init__.py:SOURCES`.

## 8. Deliberate limits

- **Security:** users sign in with a password (session cookie) or an API token (shortcuts). Every `/api` route has one
  access level from `ctv/auth.py`: *viewer* (signed in, or a guest when guest mode is on), *member* (any user) or *admin*;
  `tests/test_auth.py` fails if a route has none. `/media`, `/stream`, `/thumbs` and `/previews` stay open because the TV
  cannot sign in; a private video is served there only with its secret `media_key` in the path
  (`/media/p/<key>/<id>.<ext>`, sent to the TV) or to a signed-in owner/admin, and its thumbnail and preview file
  names contain the key too. Visibility and the owner rule live in `ctv/access.py`. There is no HTTPS of its own: passwords and tokens cross the LAN in clear text unless a reverse proxy
  adds TLS (see [HTTPS.md](HTTPS.md)). Run it only on a trusted network.
- **Storage and state:** single process with one SQLite file. Downloads in progress and the play queue are lost on restart.
- **No transcoding:** the TV must support the file's codecs. CTV picks H.264/AAC up to 1080p, and VP9 in MKV for 4K.
