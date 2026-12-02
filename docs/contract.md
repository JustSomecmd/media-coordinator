# media-coordinator API contract (v0.2)

The contract between the coordinator and the apps (Tubedroid, Winchivist and the shared Kotlin
library), and between the coordinator and its own feed reader. Written by the ta-feedwatch chat.
The same text is in the project as `claude/coordinator-contract.md`. The plan it follows is
`claude/coordinator-plan.md`.

v0.1 is phase 0: who is talking (device tokens), what the coordinator has (the ping), how errors
look, the live stream and its events, and the feed reader's two calls. Later phases add endpoints
behind new names in the ping's `features`; nothing in v0.1 changes meaning later.

v0.2 is phase 1: more event types (TubeArchivist's bot-detection stops, subscriptions, new items
in Jellyfin), each behind a feature name. No new endpoints: they come through the same events
call and stream.

## Changes

- **v0.2 (coordinator 0.6.0):** event types `ta_blocked`, `channel_subscribed`,
  `channel_unsubscribed` and `jellyfin_item_added`, and features `ta_blocked`,
  `subscription_events` and `jellyfin_events`. Nothing in v0.1 changed.
- **v0.1 (coordinator 0.5.0):** the first version.

## General rules

- **Where:** `http://<server>:8095` by default, on the LAN and the tailnet only. The coordinator
  holds TubeArchivist's admin token, so it's never exposed to the internet.
- **Auth:** every request under `/api/` except `GET /api/ping` and the feed reader's pairing calls
  needs a device token: `Authorization: Bearer <token>`. `Authorization: Token <token>` is taken
  too, as the archiver and TubeArchivist use that form. Tokens are never taken from the address.
  - A device token is made on the coordinator's Devices page (behind its password), shown once,
    and can be taken back there at any time. It looks like `mc_` followed by 43 letters, digits,
    `-` and `_`.
  - A missing, unknown or taken-back token gets `401` with code `bad_token`.
  - A token has a kind: `app` for Tubedroid, Winchivist and the like, or `feeds` for the feed
    reader. An `app` token can't make the feed reader's calls and a `feeds` token can't make
    anything else: `403` with code `wrong_kind`.
- **Times** are ISO 8601 with a UTC offset, such as `2026-12-02T01:30:00+00:00`. **Durations**
  are in seconds.
- **Errors** come back as `{"error": "message", "code": "name"}` with a 4xx or 5xx status.
  `error` is words for people and can change; `code` is for apps to act on. An app that only
  reads `error`, as it does for the archiver, works too. Codes in v0.1: `bad_token`,
  `wrong_kind`, `not_found`, `bad_request`, `other_site`, `too_many_streams`, `server_error`.
- **Changes from other sites:** a `POST`, `PUT`, `PATCH` or `DELETE` whose `Origin` (or, without
  one, `Referer`) is another address than the coordinator's own, or `null`, gets `403` with code
  `other_site`, as the archiver does (its v0.21). Apps don't send these headers.
- **Where a save came from** (for phase 3 on; nothing in v0.1 saves): the device is the token's,
  so it isn't sent. Each save carries `player`, an ID the app makes new each time a player
  opens (any string up to 64 characters; a UUID will do). Two tabs of Winchivist each have a
  player, so the coordinator can tell their saves apart.

## Endpoints

| Method and path | Token | What it does |
|---|---|---|
| `GET /api/ping` | none, or any | What the coordinator is and has (Ping, below). |
| `GET /api/events?after=<id>` | `app` | Events after an ID, oldest first (Events, below). |
| `GET /api/stream` | `app` | The live stream of events (The stream, below). |
| `POST /api/feeds/pair` | none | The feed reader asks for a token (Feed reader, below). |
| `GET /api/feeds/pair/<request>` | none | The feed reader collects its token once allowed. |
| `GET /api/feeds/next?wait=<s>` | `feeds` | The next feed to read. |
| `POST /api/feeds/read` | `feeds` | What a read found. |

### Ping

```json
{"name": "media-coordinator", "version": "0.6.0", "contract": "0.2",
 "features": ["devices", "events", "stream", "video_events", "ta_blocked",
              "subscription_events", "jellyfin_events"],
 "device": {"name": "Pixel", "kind": "app", "created": "2026-12-02T01:30:00+00:00"}}
```

- **No token needed.** Without one, `device` is left out. With a valid token, `device` says
  whose it is, so an app's Settings can check an address and token in one request, as it does
  with the archiver's ping. With an unknown or taken-back token, the ping answers `401` with
  code `bad_token`, so a wrong token shows as wrong rather than as a coordinator without
  `device`.
- **`features`:** a name for each optional part the coordinator has. Apps ask only for what's
  listed and keep working without the coordinator, or with an older one. v0.1's names:
  - `devices`: device tokens and the `device` field of the ping;
  - `events`: `GET /api/events`;
  - `stream`: `GET /api/stream`;
  - `video_events`: the `video_*` events below;
  - `ta_blocked` (v0.2): the `ta_blocked` event below. Listed while the coordinator has a
    TubeArchivist token. An app that checks TubeArchivist's tasks itself for bot detection stops
    doing so when this is listed, so a stop isn't told twice;
  - `subscription_events` (v0.2): `channel_subscribed` and `channel_unsubscribed`. Listed while
    the coordinator has a TubeArchivist token;
  - `jellyfin_events` (v0.2): `jellyfin_item_added`. Listed while the coordinator is signed in
    to Jellyfin.

  Features that depend on a connection come and go with it, so an app reads them from each ping
  rather than once.
- **`contract`:** the version of this document the coordinator follows.

### Events

```json
{"id": 1043, "type": "video_downloaded", "at": "2026-12-02T01:31:12+00:00",
 "data": {"youtube_id": "dQw4w9WgXcQ", "title": "…", "channel_id": "UC…", "channel": "…",
          "kind": "videos", "published": "2026-12-02T01:12:00+00:00",
          "found_at": "2026-12-02T01:19:40+00:00"}}
```

- **`id`:** a whole number that only goes up. An app keeps the last one it handled.
- **`GET /api/events?after=<id>&limit=<n>`:** events with an `id` above `after`, oldest first,
  as `{"events": [...], "last_id": 1043}`. `limit` goes up to 500 (default 100). `last_id` is
  the newest event the coordinator has, so an app that got `limit` events asks again from the
  last one. Without `after`, it gives the newest `limit` events.
- **Kept for 7 days.** An `after` older than that gets what's left, and `"gap": true` in the
  answer, so the app knows some were missed and can reload what it shows.
- **Types in v0.1** (feature `video_events`), all with the `data` shown above:
  - `video_found`: the feed reader found a new upload on a subscribed channel, and the
    coordinator is handing it to TubeArchivist;
  - `video_downloaded`: TubeArchivist has it in its library, so it plays;
  - `video_failed`: TubeArchivist didn't take it and the coordinator has given up, with
    `data.message` saying why.
  
- **Types in v0.2:**
  - `ta_blocked` (feature `ta_blocked`): YouTube's bot detection stopped a TubeArchivist task.
    `data`: `{"task_id", "name", "label", "date_done", "message"}`. `name` is TubeArchivist's
    task name (`download_pending`, `update_subscribed`, …); `label` says it in words ("The
    download queue"); `message` is the start of TubeArchivist's error, up to 300 characters.
    Found by reading `GET /api/task/by-name/` once a minute: a task whose result or traceback
    mentions "bot detection" or "not a bot". Each task once; those that ended before the
    coordinator first looked aren't told.
  - `channel_subscribed`, `channel_unsubscribed` (feature `subscription_events`): a channel was
    subscribed or unsubscribed in TubeArchivist, seen at the coordinator's channel read (every
    `SYNC_MINUTES`, 15 by default). `data`: `{"channel_id", "channel"}`. Not sent for the
    coordinator's first read, which finds every channel.
  - `jellyfin_item_added` (feature `jellyfin_events`): a movie, episode, video or music video
    was added to Jellyfin. `data`: `{"jellyfin_id", "name", "type", "created", "path",
    "provider_ids"}`, plus `series`, `season` and `episode` for an episode and `year` when
    Jellyfin has one. Folders (series, seasons) aren't told. Items added while the coordinator
    was away from Jellyfin are told when it's back, from Jellyfin's newest 100.

  An app ignores types it doesn't know: later versions add more without a new feature name for
  each, as long as the ones above keep their meaning.

### The stream

`GET /api/stream` is a server-sent events stream (`text/event-stream`) of the same events.

```
retry: 3000

event: ready
data: {"last_id": 1043}

id: 1044
event: video_found
data: {"id": 1044, "type": "video_found", "at": "…", "data": {…}}

: keep-alive
```

- **The token goes in `Authorization`,** as for any other request. A browser's `EventSource` can't
  send it; apps use their HTTP client's SSE support (OkHttp's `okhttp-sse` in the library). The
  coordinator's own web page has its own stream behind its log-in cookie and doesn't use this one.
- **One stream per app,** however many tabs or players it has. The coordinator holds at most 16
  streams at once; past that it answers `503` with code `too_many_streams`, and the app falls
  back to asking `GET /api/events` every half minute.
- **`ready`** comes first, without an `id`, with the newest event's `id` at that moment. Events
  from before aren't sent again unless the app asks for them (below).
- **Every event has an `id`** (the SSE `id:` line is the event's `id`), its `type` as the SSE
  `event:` name, and the whole event as JSON on the `data:` line.
- **Picking up where it left off:** an app that reconnects sends `Last-Event-ID: <id>`, as SSE
  clients do on their own, and gets every event after it before the new ones. If that ID is
  older than the 7 days kept, `ready` carries `"gap": true`.
- **Keep-alive:** a comment line (`: keep-alive`) every 15 seconds when nothing happens, so the
  app and anything between can tell the stream is alive. An app that hears nothing for
  45 seconds reconnects.
- **The stream ends after 10 minutes,** and the app reconnects (with `Last-Event-ID`, so nothing
  is lost). That's when a taken-back token is noticed: the reconnect gets `401`.
- **The archiver's stream stays its own.** The coordinator doesn't pass on the archiver's events;
  an app that wants both holds both streams while it runs.

### Feed reader

The feed reader (`ROLE=feeds`) runs behind its own VPN exit and holds no key to TubeArchivist,
Jellyfin or the archiver. These calls are its only way in. Apps don't use them.

**Getting a token (pairing).** The reader has no web page, so its token is given by allowing it on
the coordinator's Devices page, not typed into its settings:

1. `POST /api/feeds/pair` with `{"name": "ta-feedwatch"}` answers `202` with
   `{"request": "<long random ID>", "code": "K7Q-2MX", "expires": "…"}`. The reader writes the
   code to its log.
2. The Devices page shows the request with its code. The user checks the code matches the
   reader's log and allows it (or turns it down). Requests not answered within 15 minutes are
   dropped; at most 5 wait at once (`429` past that).
3. The reader asks `GET /api/feeds/pair/<request>` every few seconds: `202` while waiting,
   `200` with `{"token": "mc_…"}` once allowed (given out once only), `404` when turned down or
   expired. It keeps the token in its data folder, and starts a new request if it ever gets
   `401` with it.

A `feeds` token can also be made on the Devices page and given to the reader as `FEEDS_TOKEN`.

**`GET /api/feeds/next?wait=<seconds>&api_key=<yes|no>`:** the next feed that's due, waiting up
to `wait` seconds (at most 30) for one.

```json
{"feed": {"channel_id": "UC…", "kind": "all", "etag": "…", "last_modified": "…",
          "api_allowed": false}}
```

- `204` with no body when none came due within `wait`. The reader asks again straight away.
- **`kind`:** `all` (the channel's whole feed), `videos`, `shorts` or `streams`, read from
  YouTube's `UU`, `UULF`, `UUSH` and `UULV` playlists.
- **`etag`, `last_modified`:** to send as `If-None-Match` and `If-Modified-Since`; `null` when
  not known.
- **`api_allowed`:** whether a failed read may fall back on the YouTube Data API, given
  `api_key=yes` (the reader has a key) and calls left in today's allowance.
- Handing a feed out books it for 2 minutes, so it isn't handed out twice. A reader that dies
  mid-read leaves it to come round again after that.

**`POST /api/feeds/read`:** what reading it found.

```json
{"channel_id": "UC…", "kind": "all", "status": "ok", "source": "feed",
 "etag": "…", "last_modified": "…", "api_calls": 0, "error": null,
 "entries": [{"video_id": "dQw4w9WgXcQ", "title": "…", "published": "2026-12-02T01:12:00+00:00"}]}
```

- **`status`:** `ok` (with `entries`, newest first, as the feed lists them), `not_modified`
  (YouTube answered `304`), or `error` (with `error` saying what went wrong).
- **`source`:** `feed`, or `api` when the entries came from the Data API.
- **`api_calls`:** how many Data API calls the read made, counted against the day's allowance.
- Answers `200` with `{"new": 2}`, how many new uploads the coordinator found in it. The
  coordinator keeps the feed's schedule, health and ETag, and decides what's new; the reader keeps
  nothing.

## Notifications

Not part of the API: the coordinator can also send chosen event types to an ntfy topic (its
Settings page), so the phone hears of them while no app runs. Apps that show their own
notifications from the stream should leave the types ntfy sends to ntfy, or the user gets two.

## Not in v0.2

Planned, each behind a feature name of its own when it comes: links between
the servers (phase 2), progress and watched (phase 3), lists (phase 4), the account's settings
and places (phase 5), downloads across devices (phase 6).
