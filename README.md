# ta-feedwatch

Queues new YouTube uploads in [TubeArchivist](https://github.com/tubearchivist/tubearchivist) within minutes, instead of waiting for TubeArchivist's scheduled subscription scan.

It reads the channels you're subscribed to in TubeArchivist, checks each channel's YouTube feed every few minutes, and hands every new upload to TubeArchivist's download queue with autostart. Nothing has to be reachable from the internet: the watcher only makes outgoing requests, to YouTube and to TubeArchivist. A small web app shows what it found and what happened to each video.

It's Python's standard library only, so the image has no packages of its own to keep up to date.

## How it works

- **Channels** come from TubeArchivist (`GET /api/channel/?filter=subscribed`), read again every 15 minutes. A channel you unsubscribe from stops being watched at the next read.
- **What's watched** follows TubeArchivist's subscription settings. A size of 0 for videos, Shorts or live streams, globally or on the channel, means TubeArchivist's own scan skips that kind, so the watcher does too. YouTube keeps a playlist per kind for every channel (`UULF…` videos, `UUSH…` Shorts, `UULV…` live streams), each with its own feed. A channel that wants all three gets one feed, its whole channel feed. Otherwise it gets one feed per kind it wants and has. `FOLLOW_TA_TYPES=false` watches everything.
- **Feeds** are read one at a time, a second apart, each every `POLL_MINUTES`, spread out over that time.
- **The first read of a feed only takes note** of the 15 videos already in it. After that, anything new is queued. A video published more than `MAX_AGE_DAYS` ago that turns up in a feed (because a newer one was deleted, say) is left alone.
- **Queueing:** the watcher first asks TubeArchivist about the video. If it's already in the library or already ignored, it's left alone. If it's already in the queue, it's moved to the front. Otherwise it's added with `POST /api/download/?autostart=true`, and TubeArchivist starts downloading it at once. A Short is handed over as a `/shorts/` address, so TubeArchivist files it as one.
- **Following it through:** the watcher follows TubeArchivist's task until the video is in the queue, then checks the queue every 2 minutes until the video is in the library.
- **Premieres and live streams:** TubeArchivist skips a video that's upcoming or still live, so the watcher tries again after 5, 15 and 30 minutes, then every 1 to 3 hours, for `GIVE_UP_HOURS` (48). After that it stops; TubeArchivist's own scan of the channel can still pick the video up later.

## Setting it up

1. **The service:** add it to TubeArchivist's compose file. See [docker-compose.example.yml](docker-compose.example.yml), which covers TubeArchivist both outside and inside gluetun. Inside gluetun, the watcher reaches TubeArchivist on `localhost` at its `TA_PORT` (8000 unless set).
2. **TA_HOST:** TubeArchivist refuses requests for a host name it doesn't know. It always accepts `localhost` and `tubearchivist`. Any other name in `TA_URL` (such as `gluetun`, or the server's address) has to be in TubeArchivist's `TA_HOST`, separated by a space.
3. **The web app:** open port 8095. The first visit asks you to choose a password and to paste TubeArchivist's API token, which is on TubeArchivist's Settings → Application page, under Integrations. The token has to be an admin's, as only admins may add to the download queue. It's checked with TubeArchivist before it's saved. Whoever opens the page first sets the password, so do this as soon as the container is up.

Both can be changed later on the web app's Settings page. Until there's a token, the watcher waits.

## Settings

| Variable | Default | What it does |
|---|---|---|
| `TA_URL` | (required) | TubeArchivist's address as the watcher reaches it, such as `http://tubearchivist:8000` |
| `TA_TOKEN` | | Optional: an admin's API token, in place of adding it on the Settings page. One saved on the page wins. `TA_TOKEN_FILE` reads it from a file (Docker secrets) |
| `TA_PUBLIC_URL` | | TubeArchivist's address as your browser opens it, for links on the page |
| `POLL_MINUTES` | 5 | How often each feed is read |
| `SYNC_MINUTES` | 15 | How often the subscribed channels and settings are read from TubeArchivist |
| `AUTOSTART` | true | `true`: download at once. `false`: only queue. `ta`: follow TubeArchivist's "auto start" subscription setting |
| `FOLLOW_TA_TYPES` | true | Watch only the kinds of upload TubeArchivist's subscription settings take |
| `MAX_AGE_DAYS` | 7 | Leave alone videos published longer ago than this |
| `GIVE_UP_HOURS` | 48 | Stop trying a video TubeArchivist won't add after this long |
| `YOUTUBE_API_KEY` | | Optional. When a feed fails, read the same playlist from the YouTube Data API instead (see below). `YOUTUBE_API_KEY_FILE` works too |
| `YOUTUBE_API_DAILY_LIMIT` | 9000 | The most Data API calls a day (the free quota is 10,000 units; a call costs 1) |
| `WEB_PASSWORD` | | Optional: the web app's password, in place of choosing one on the page. The page can't change it then. `WEB_PASSWORD_FILE` works too |
| `RESET_PASSWORD` | false | `true` clears the password chosen on the page and logs everyone out, so the next visit asks for a new one. Take it out again afterwards |
| `WEB_PORT` | 8095 | The web app's port |
| `PUID`, `PGID` | | Run as this user and group, and hand them the data folder (Unraid: 99 and 100) |
| `TZ` | | Time zone for the times on the page |
| `REQUEST_GAP_SECONDS` | 1 | The least time between two requests to YouTube |
| `LOG_LEVEL` | INFO | `DEBUG` also logs each feed's first read |

## The web app

- **Logging in:** with the password chosen on the first visit. A log-in lasts 30 days from its last use. *Log out* is on the Settings page.
- **Settings:** a new TubeArchivist token (checked before it's saved), and a new password (which logs out every other browser).

- **The bar at the top:** what the watcher is doing this moment: which channel's feed it's checking (with a pulsing dot), or that it's waiting and which channel is next, with a countdown. Below that, how the last read went (nothing new, new videos, or the error) and how many feeds are still due. It changes as the watcher moves on, without reloading the page. If the page stops hearing from the watcher for 40 seconds, the bar says so.
- **The cards:** whether TubeArchivist answers, how many channels and feeds are watched (and how many are failing), how often feeds are read, whether downloads start at once, and the Data API calls used today.
- **Buttons:** *Check every feed now* and *Read channels again*.
- **New videos:** each one with what happened to it, a link to it in TubeArchivist, and a *Try again* button for one that wasn't added. Each says when it was found and how long after its upload time (as the feed lists it), for example *found 14:02, 4 min after upload*. A premiere or stream listed for a time still to come says how long before that time it was found.
- **Thumbnails:** once a video is in TubeArchivist's library, the page shows the thumbnail TubeArchivist keeps for it. The watcher fetches it from TubeArchivist with its token (`/media/thumb/video/<id>.jpg`) and passes it on, so the browser never contacts YouTube or TubeArchivist for it. Videos not downloaded yet show an empty box.
- **Channels:** each feed's state and when the channel last had a new video.
- **Log:** what the watcher did.

The bar gets its news over one open connection to `/events` (server-sent events). The rest of the page reloads its lists every 10 seconds, and within a few seconds when the watcher changes something on them. Behind a reverse proxy, the proxy has to pass `/events` on as it comes rather than buffering it; when it doesn't, the page notices and asks `/now` every 3 seconds instead. `GET /api/status` gives the page's figures as JSON, to a logged-in browser. `GET /healthz` answers without logging in, for Docker's health check.

## Things to know

- **What's kept where:** everything is in `feedwatch.db` in the data folder, which only the watcher's own user can read. The password is kept only as an scrypt hash. The token has to be sent to TubeArchivist, so it's kept as it is.

- **The feeds can fail.** Since December 2025, people have reported YouTube's feed address answering 404 or 500 for random channels at times, while the same address works in a browser. A failed feed is tried again at its next turn, and the Channels list shows which ones fail. With `YOUTUBE_API_KEY` set, a failed feed is read from the Data API instead, which uses the same playlists.
- **A feed holds the newest 15 uploads.** If a channel posts more than 15 between two reads, the extra ones are left to TubeArchivist's own scan.
- **Keep TubeArchivist's own subscription scan on.** It catches anything the feeds miss.
- **The paid alternative:** TubeArchivist's sponsor perk at [members.tubearchivist.com](https://members.tubearchivist.com) gets YouTube's push notifications, about a minute after upload, through a client container with an outgoing connection. It has a channel limit per tier. This watcher has no limit and is a few minutes slower.

## Development

```sh
python -m unittest discover -s tests -t .
```

The tests run the watcher and the web app against a made-up TubeArchivist and a made-up YouTube in `tests/fakes.py`, which answer as the real ones do. The TubeArchivist side was written from TubeArchivist's source (November 2026). Nothing has been tried against a real TubeArchivist or YouTube yet.
