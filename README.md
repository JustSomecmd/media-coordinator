# media-coordinator

The coordinator between TubeArchivist, Jellyfin, the JRWI archiver and the apps (Tubedroid and Winchivist), and its feed reader, which queues new YouTube uploads in [TubeArchivist](https://github.com/tubearchivist/tubearchivist) within minutes.

One image, two roles:

- **`ROLE=coordinator`** (the default): the web app, the API for the apps (`docs/contract.md`), and all of TubeArchivist's work: reading the subscribed channels, queueing new uploads with autostart and following each into the library. It runs on the plain Docker network, on the LAN and the tailnet only.
- **`ROLE=feeds`**, the feed reader, ta-feedwatch: reads YouTube's channel feeds and reports what it finds to the coordinator. It runs behind its own VPN exit and holds no key to TubeArchivist, Jellyfin or the archiver.

This started as [ta-feedwatch](https://github.com/JustSomecmd/ta-feedwatch) (up to 0.4.0), which did both in one container. The plan for what the coordinator takes on from here, phase by phase, is in the project's `claude/coordinator-plan.md`; v0.1 of the API (phase 0) has device tokens, the ping, events and a live stream.

It's Python's standard library only, so the image has no packages of its own to keep up to date.

## How the feed side works

- **Channels** come from TubeArchivist (`GET /api/channel/?filter=subscribed`), read again every 15 minutes. A channel you unsubscribe from stops being watched at the next read.
- **What's watched** follows TubeArchivist's subscription settings. A size of 0 for videos, Shorts or live streams, globally or on the channel, means TubeArchivist's own scan skips that kind, so the coordinator does too. YouTube keeps a playlist per kind for every channel (`UULF…` videos, `UUSH…` Shorts, `UULV…` live streams), each with its own feed. A channel that wants all three gets one feed, its whole channel feed. Otherwise it gets one feed per kind it wants and has. `FOLLOW_TA_TYPES=false` watches everything.
- **Feeds** are read by the feed reader, one at a time and a second apart, each every `POLL_MINUTES`, spread out over that time. It asks the coordinator for the next due feed (`GET /api/feeds/next`, held open until one is due) and reports what it found (`POST /api/feeds/read`). The coordinator keeps every feed's schedule, health and ETag, and decides what's new.
- **The first read of a feed only takes note** of the 15 videos already in it. After that, anything new is queued. A video published more than `MAX_AGE_DAYS` ago that turns up in a feed (because a newer one was deleted, say) is left alone.
- **Queueing** is the coordinator's: it first asks TubeArchivist about the video. If it's already in the library or already ignored, it's left alone. If it's already in the queue, it's moved to the front. Otherwise it's added with `POST /api/download/?autostart=true`, and TubeArchivist starts downloading it at once. A Short is handed over as a `/shorts/` address, so TubeArchivist files it as one.
- **Following it through:** the coordinator follows TubeArchivist's task until the video is in the queue, then checks the queue every 2 minutes until the video is in the library.
- **Premieres and live streams:** TubeArchivist skips a video that's upcoming or still live, so the coordinator tries again after 5, 15 and 30 minutes, then every 1 to 3 hours, for `GIVE_UP_HOURS` (48). After that it stops; TubeArchivist's own scan of the channel can still pick the video up later.

## Setting it up

1. **Both containers,** from the same image. See [docker-compose.example.yml](docker-compose.example.yml). The coordinator publishes port 8095; the feed reader publishes nothing and reaches the coordinator by its container name.
2. **TA_HOST:** TubeArchivist refuses requests for a host name it doesn't know. It always accepts `localhost` and `tubearchivist`. Any other name in `TA_URL` (such as a VPN container's name, or the server's address) has to be in TubeArchivist's `TA_HOST`, separated by a space.
3. **The web app:** open port 8095. The first visit asks you to choose a password and to paste TubeArchivist's API token, which is on TubeArchivist's Settings → Application page, under Integrations. The token has to be an admin's, as only admins may add to the download queue. It's checked with TubeArchivist before it's saved. Whoever opens the page first sets the password, so do this as soon as the container is up.
4. **Allow the feed reader:** when it starts, the feed reader asks the coordinator for a token and writes a code such as `K7Q-2MX` to its log. The coordinator's Devices page shows the same code: check they match and press *Allow*. The reader picks up its token within a few seconds and keeps it in its data folder. Until then the bar says no feed reader has asked yet.
5. **Apps:** make a token for each on the Devices page (*Make a token*, kind *App*), and put the coordinator's address and the token in the app's Settings.

**Coming from ta-feedwatch 0.4.0:** point the coordinator at ta-feedwatch's data folder. On its first start it takes over `feedwatch.db` as `coordinator.db`, with the password, the TubeArchivist token, every feed's schedule and every video it followed, so nothing has to be set up again except allowing the feed reader.

## Settings

Since 0.14.0 most of the coordinator's settings can also be changed on its Settings page
(*Coordinator settings*): `TA_URL`, `TA_PUBLIC_URL`, `POLL_MINUTES`, `SYNC_MINUTES`, `AUTOSTART`,
`FOLLOW_TA_TYPES`, `MAX_AGE_DAYS`, `GIVE_UP_HOURS`, `BACKUP_HOUR` and
`BACKUP_KEEP`, `CLIENT_CONFIG_KEEP`. At each start, a value that's new in the compose file (the first start, or one
changed there since) is taken and saved; otherwise the saved value counts, whether the compose file
gave it before or the page changed it; otherwise the default. So after the first start, the compose
file's lines for these can go. `TA_URL`, `TA_PUBLIC_URL` and the two for backups are read at start: the page saves them,
and its *Restart* button stops the coordinator so Docker starts it again (with
`restart: unless-stopped`, as in the example). The rest below stay in the compose file.

The coordinator:

| Variable | Default | What it does |
|---|---|---|
| `ROLE` | coordinator | `coordinator` or `feeds` |
| `TA_URL` | (required once) | TubeArchivist's address as the coordinator reaches it, such as `http://tubearchivist:8000` |
| `TA_TOKEN` | | Optional: an admin's API token, in place of adding it on the Settings page. One saved on the page wins. `TA_TOKEN_FILE` reads it from a file (Docker secrets) |
| `TA_PUBLIC_URL` | | TubeArchivist's address as your browser opens it, for links on the page |
| `POLL_MINUTES` | 5 | How often each feed is read |
| `SYNC_MINUTES` | 15 | How often the subscribed channels and settings are read from TubeArchivist |
| `AUTOSTART` | true | `true`: download at once. `false`: only queue. `ta`: follow TubeArchivist's "auto start" subscription setting |
| `FOLLOW_TA_TYPES` | true | Watch only the kinds of upload TubeArchivist's subscription settings take |
| `MAX_AGE_DAYS` | 7 | Leave alone videos published longer ago than this |
| `GIVE_UP_HOURS` | 48 | Stop trying a video TubeArchivist won't add after this long |
| `WEB_PASSWORD` | | Optional: the web app's password, in place of choosing one on the page. The page can't change it then. `WEB_PASSWORD_FILE` works too |
| `RESET_PASSWORD` | false | `true` clears the password chosen on the page and logs everyone out, so the next visit asks for a new one. Take it out again afterwards |
| `WEB_PORT` | 8095 | The web app's and the API's port |
| `BACKUP_HOUR` | 4 | Local hour of the nightly copy of the database |
| `BACKUP_KEEP` | 7 | Nightly copies kept; 0 turns them off |
| `CLIENT_CONFIG_KEEP` | 10 | Configurations kept of each app on each device |

The feed reader:

| Variable | Default | What it does |
|---|---|---|
| `ROLE` | | `feeds` |
| `COORDINATOR_URL` | (required) | The coordinator's address as the reader reaches it, such as `http://media-coordinator:8095` |
| `FEEDS_TOKEN` | | Optional: a feed reader token made on the Devices page, in place of pairing. `FEEDS_TOKEN_FILE` works too |
| `REQUEST_GAP_SECONDS` | 1 | The least time between two requests to YouTube |

Both:

| Variable | Default | What it does |
|---|---|---|
| `PUID`, `PGID` | | Run as this user and group, and hand them the data folder |
| `TZ` | | Time zone for the times on the page and for `BACKUP_HOUR` |
| `DATA_DIR` | /data | The data folder |
| `LOG_LEVEL` | INFO | `DEBUG` also logs each feed read |

## The API

The contract is [docs/contract.md](docs/contract.md) (v0.6): `GET /api/ping` with `features`; device tokens in `Authorization: Bearer`; errors as `{"error", "code"}`; events (`video_found`, `video_downloaded`, `video_failed`, `ta_blocked`, `channel_subscribed`, `channel_unsubscribed`, `jellyfin_item_added`) through `GET /api/events?after=<id>` and the live stream `GET /api/stream`, which resumes with `Last-Event-ID`; and the feed reader's pairing and its two calls.

## The web app

- **Logging in:** with the password chosen on the first visit. A log-in lasts 30 days from its last use. *Log out* is on the Settings page.
- **Settings:** a new TubeArchivist token (checked before it's saved), and a new password (which logs out every other browser). Also:
  - **Jellyfin:** its address and a user's name and password. The coordinator signs in as that user and keeps only the session's token; Jellyfin lists it under Devices as *media-coordinator*. It then holds Jellyfin's live connection and tells the apps of each new movie, episode or video (`jellyfin_item_added`). A user's session is needed because Jellyfin sends news of new items only to users' sessions, not to API keys. Any user works; one that sees every library is best.
  - **JRWI archiver:** its address and a token made for the coordinator on the archiver's Settings page, and where Jellyfin's container sees the archiver's Jellyfin folder. The coordinator tells the archiver of each video TubeArchivist downloads, and asks Jellyfin to rescan the files the archiver changes, once the archiver has those parts (its phase 1); until then the page says what it lacks.
  - **Notifications (ntfy):** a topic address, an optional access token, and which events to send. *Send a test* checks it.
- **Links:** the coordinator keeps a table of what each video is on the other servers (TubeArchivist, Jellyfin, the archiver), read from Jellyfin's library and the archiver's posts every 6 hours and kept up to date between. Apps ask `GET /api/links`. Settings shows what's in it, with *Read both again*.
- **Progress:** apps send each play's place (`PUT /api/progress`); the coordinator keeps the time, device and player, decides watched by the archive's rule, and writes the place to TubeArchivist and Jellyfin. It copies JRWI saves from the archiver to Jellyfin and TubeArchivist, and plays in Jellyfin's own clients to TubeArchivist and the archiver. Settings sets whether it writes: off, **log only** (the default: the writes it would make are listed, not made) or on. While comparing, the apps report the writes they make themselves (`POST /api/progress/writes`), and Settings sets the two side by side, with a CSV file to download.
- **Push:** apps can register a UnifiedPush endpoint (`PUT /api/push`), and get chosen events pushed, encrypted, while they're closed. The Devices page marks devices that are pushed to.
- **Bot detection:** once a minute the coordinator reads TubeArchivist's task results, and when YouTube's bot detection stopped one, the log and the apps hear of it (`ta_blocked`).
- **Devices:** feed readers waiting to be allowed, with their codes; every app and feed reader with a token, when it was last used and from where, and *Take back*; and *Make a token* for a new app. A new token is shown once.

- **The bar at the top:** what the coordinator is doing this moment: which channel's feed it's checking (with a pulsing dot), or that it's waiting and which channel is next, with a countdown. Below that, how the last read went (nothing new, new videos, or the error) and how many feeds are still due. It changes as the coordinator moves on, without reloading the page. If the page stops hearing from the coordinator for 40 seconds, the bar says so, and if the feed reader hasn't asked for a feed for 2 minutes, the bar says that.
- **The cards:** whether TubeArchivist answers, how many channels and feeds are watched (and how many are failing), how often feeds are read, whether downloads start at once, and whether the feed reader is in touch.
- **Buttons:** *Check every feed now*, *Read channels again*, and *Stop feed reads*: the feed reader then asks YouTube nothing (no feeds, channels' pages or removed videos) until *Start feed reads*, also after a restart. New videos are left to TubeArchivist's own scan meanwhile.
- **New videos:** each one with what happened to it, a link to it in TubeArchivist, and a *Try again* button for one that wasn't added. Each says when it was found and how long after its upload time (as the feed lists it), for example *found 14:02, 4 min after upload*. A premiere or stream listed for a time still to come says how long before that time it was found.
- **Thumbnails:** once a video is in TubeArchivist's library, the page shows the thumbnail TubeArchivist keeps for it. The coordinator fetches it from TubeArchivist with its token (`/media/thumb/video/<id>.jpg`) and passes it on, so the browser never contacts YouTube or TubeArchivist for it. Videos not downloaded yet show an empty box.
- **Channels:** each feed's state and when the channel last had a new video.
- **Log:** what the coordinator did.

The bar gets its news over one open connection to `/events` (server-sent events). The rest of the page reloads its lists every 10 seconds, and within a few seconds when the coordinator changes something on them. Behind a reverse proxy, the proxy has to pass `/events` on as it comes rather than buffering it; when it doesn't, the page notices and asks `/now` every 3 seconds instead. `GET /api/status` gives the page's figures as JSON, to a logged-in browser. `GET /healthz` answers without logging in, for Docker's health check.

## Things to know

- **What's kept where:** everything is in `coordinator.db` in the coordinator's data folder, which only its own user can read. The password is kept only as an scrypt hash. The TubeArchivist, Jellyfin, archiver and ntfy tokens have to be sent, so they're kept as they are; the Jellyfin password isn't kept at all. Device tokens are kept only as SHA-256 hashes. The feed reader's data folder holds its own token and nothing else.
- **Nightly copies:** at `BACKUP_HOUR` the coordinator copies its database into `backups/` in its data folder, through SQLite's own backup, keeping `BACKUP_KEEP`. A plain file backup of the data folder then always has a whole copy, which a copy of the live file in WAL mode doesn't promise.
- **Only on the LAN and the tailnet.** The coordinator holds TubeArchivist's admin token, a Jellyfin session's token and the archiver's token. Don't publish its port to the internet.

- **The feeds can fail.** Since December 2025, people have reported YouTube's feed address answering 404 or 500 for random channels at times, while the same address works in a browser. A failed feed is tried again at its next turn, and the Channels list shows which ones fail. Since October 2026 it's reported again. When YouTube turns the feed reader away instead (HTTP 403, 429 or 503 for three channels in a row), no feed is read for 10 minutes or longer, and then each less often for some hours.
- **New VPN servers when YouTube blocks.** With gluetun's control server set up in Settings, the coordinator has gluetun reconnect, which picks another of the servers its settings allow: TubeArchivist's when bot detection or an HTTP 403 stops a download, and the feed reader's own when YouTube turns the feed reader away. Each has its own address, key and number of tries. Gluetun needs a role for it in `/gluetun/auth/config.toml`, with an API key and the routes `GET /v1/vpn/status`, `PUT /v1/vpn/status` and `GET /v1/publicip/ip`.
- **Removed from YouTube is checked with YouTube.** TubeArchivist marks a video as removed after almost any error from YouTube. So the feed reader asks YouTube itself about each one, through its own way out, and again a day later. The apps' list and the notification have only what can't be watched there any more, with the reason: removed, its account terminated, private or for members only. Members-only videos can be listed apart, and are asked about again every week. A video that's there after all goes on the list to reindex, which takes TubeArchivist's mark off.
- **Reindexing new downloads keeps a list.** With it turned on in Settings, each new download is reindexed some hours later, or all of a day's at a set time. TubeArchivist can lose a video on the way, such as when YouTube's bot detection stops the reindex, so a video stays on the list until TubeArchivist has reindexed it, and goes along the next time a reindex is asked for.
- **Subscriber counts come from YouTube's own pages.** TubeArchivist's are those of its last reindex, which can be weeks old or 0. So the feed reader reads every channel's page once a day, spread over the day, the way youtube.com itself does (`POST /youtubei/v1/browse`), without a key or an account, and through its own way out. The number of videos comes along; total views, join date and country come once a week. YouTube doesn't document this and can change it at any time: the Settings page (*Channels on YouTube*) says how it's going and has a switch, and without it the counts are TubeArchivist's again. 0.25.0 used a YouTube Data API key for this, and for feeds that failed. That's gone: 0.26.0 deletes a saved key at its first start, and `YOUTUBE_API_KEY` and `YOUTUBE_API_DAILY_LIMIT` do nothing.
- **The apps' settings, as files:** an app can keep its whole configuration in `client-configs/` in the coordinator's data folder, a readable JSON file for each change, the newest `CLIENT_CONFIG_KEEP` of each app on each device. So a backup of the data folder has them. One with a token or a password in it is refused. The Devices page has links to them and deletes them.
- **The search forgives typos.** `/api/search` finds channels, playlists and videos by name also with a letter wrong, missing or swapped. It works from the titles the coordinator keeps, so it asks TubeArchivist nothing, and what's searched for isn't logged.
- **Topics are the coordinator's own.** Apps can sort videos from channels you don't follow into topics (`/api/topics`), so one download doesn't add a whole channel to their list. What isn't sorted is under Unsorted. TubeArchivist knows nothing of them, and they're kept in the coordinator's database and its nightly copies.
- **A feed holds the newest 15 uploads.** If a channel posts more than 15 between two reads, the extra ones are left to TubeArchivist's own scan.
- **Keep TubeArchivist's own subscription scan on.** It catches anything the feeds miss.
- **The paid alternative:** TubeArchivist's sponsor perk at [members.tubearchivist.com](https://members.tubearchivist.com) gets YouTube's push notifications, about a minute after upload, through a client container with an outgoing connection. It has a channel limit per tier. The feed reader has no limit and is a few minutes slower.

## Development

```sh
pip install -r requirements.txt   # websockets and cryptography, the two packages beyond the standard library
python -m unittest discover -s tests -t .
```

The tests run the coordinator, an in-process feed reader and the web app against a made-up TubeArchivist and a made-up YouTube in `tests/fakes.py`, which answer as the real ones do, and the feed reader over HTTP against a running coordinator. The TubeArchivist side was written from TubeArchivist's source (November 2026).
