# media-coordinator API contract (v0.28)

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

v0.4 is phase 3, progress and watched (`/api/progress`, `/api/continue`), and v0.5 adds the
event that tells apps when the coordinator starts or stops writing progress. v0.6 lets apps
report the progress writes they make themselves, to compare with the coordinator's before it
takes over.

v0.9 is phase 6, downloads across devices: what each device holds, and word for the devices
holding a copy that changed.

v0.8 is phase 5, the account: shared settings, playlist places and server addresses.

v0.7 is phase 4, lists: Removed from YouTube, Watch Later and featured channels.

v0.3 is phase 2, the link table (`/api/links`), and the rest of phase 1: UnifiedPush
(`/api/push`).

## Changes

- **v0.28 (coordinator 0.37.0, from the Tubedroid chat's request of 2027-01-02 in
  `claude/coordinator-request-members-only.md`, asked for by the user):** members only apart from what's
  unavailable: `kind` and `counts` on `GET /api/removed` (feature `removed_kinds`). A members-only video is asked
  about again every week, and one that's gone after that is told of, with `was` in `video_removed`. Without
  `kind` the list is as in v0.27.
- **v0.27 (coordinator 0.36.0, from the Tubedroid chat's request of 2026-12-29 in
  `claude/coordinator-request-segments.md`, asked for by the user):** segments of a video marked by hand, to
  skip as SponsorBlock's are: `/api/segments` and the event `segments_changed` (feature `segments`). Nothing
  in v0.26 changed.
- **v0.26, with a stop button in coordinator 0.35.0 (2026-12-29, asked for by the user):** while feed reads
  are stopped on the main page, `GET /api/feeds/next` answers `204`. `refused` can be `HTTP 503`. No call changed.
- **v0.26, slower in coordinator 0.34.0 (2026-12-29, asked for by the user):** videos marked as removed are
  checked one about every 5 minutes, and a new VPN server for the feed reader takes two different videos
  turned away. No call changed.
- **v0.26 (coordinator 0.33.0, asked for by the user on 2026-12-29):** the feed reader's own VPN gets a
  new server when YouTube turns the feed reader away. For apps only a new event, `feeds_vpn_changed`;
  nothing in v0.25 changed. For the feed reader: `refused` in its reports.
- **v0.25 (coordinator 0.32.0, from the Tubedroid chat's request of 2026-12-28 in
  `claude/coordinator-request-marks.md`, asked for by the user):** a video can be taken off Continue
  watching with its place kept, `POST /api/continue/remove` and `/restore`, and the event
  `continue_changed` (feature `continue_remove`). A save with `finished` and without `player` is a mark by
  hand, so it doesn't count in the watch history. Nothing else in v0.24 changed.
- **v0.24 (coordinator 0.31.0, asked for by the user on 2026-12-28):** `GET /api/removed` has only the
  videos YouTube itself says can't be watched there any more, private and members-only ones too, each
  with the reason in `unavailable` (feature `removed_checked`); `checking` beside `total`. `video_removed`
  comes after that check, with `reason` and `words`. For the feed reader: `videos=yes` on
  `GET /api/feeds/next`, and `POST /api/feeds/video`.
- **v0.23 (coordinator 0.28.0, from the Tubedroid chat's two requests of 2026-12-27 in
  `claude/coordinator-request-search.md` and `claude/coordinator-request-client-configs.md`, asked for by
  the user):** a search that forgives typos, `GET /api/search` (feature `search`), and each app's own
  configuration kept as files, `/api/client-configs` (feature `client_configs`). Nothing in v0.22
  changed.
- **v0.22 (coordinator 0.27.0, from the Tubedroid chat's request of 2026-12-27 in
  `claude/coordinator-request-topics.md`, asked for by the user):** topics (features `topics` and
  `topic_suggestions`, event `topics_changed`); `topic_id`, `pinned` and `listed` on each channel of
  `GET /api/channels/sizes`; `POST /api/channels/changed` (feature `channels_changed`). A channel new
  to TubeArchivist now joins `GET /api/channels/sizes` within a minute or two, and `channel` there is
  read again every 15 minutes. Nothing in v0.21 changed.
- **v0.21 (coordinator 0.26.0, asked for by the user on 2026-12-27):** YouTube's own subscriber
  counts come from the channels' pages rather than the YouTube Data API, so there's no key any more.
  Each channel in `GET /api/channels/sizes` gains `youtube`: its videos and views on YouTube, the
  day it joined, its country, and whether YouTube still shows it (feature `youtube_channels`). For
  apps nothing in v0.20 changed. For the feed reader: `channels=yes` on `GET /api/feeds/next` and
  `POST /api/feeds/channel` replace `counts=yes` and `POST /api/feeds/counts`; `api_key`,
  `api_allowed`, `api_calls` and `source` are gone. An older reader still reads feeds.
- **v0.20 (coordinator 0.25.0, asked for by the user on 2026-12-27; the key and the feed reader's
  parts are gone in v0.21):** with a YouTube Data API key saved on the coordinator's Settings page, `subscribers` in `GET /api/channels/sizes` is YouTube's
  own count, looked up once a day; every channel gains `subscribers_source`. For the feed reader:
  `counts=yes` on `GET /api/feeds/next`, `POST /api/feeds/counts`, and `api_key` on a feed. Nothing
  in v0.19 changed, and no new feature name.
- **v0.19 (coordinator 0.24.0, from the Tubedroid chat's request of 2026-12-23 in
  `claude/coordinator-request-playlists.md`, asked for by the user):** TubeArchivist's playlists:
  reading one with its videos and every playlist at once (feature `playlists`), changing
  TubeArchivist's own ones (feature `playlist_edits`), and the event `playlist_changed`. Nothing
  in v0.18 changed.
- **v0.18 (coordinator 0.23.0, from the Tubedroid chat's two notes of 2026-12-22, asked for by the
  user):** `GET /api/playlist-sessions?video=1` gives each session the video to carry on with,
  its number and the playlist's name (feature `playlist_session_videos`); the `tubearchivist`
  part of each link in `/api/links` gains `thumb_url`, TubeArchivist's path to its thumbnail.
  Nothing in v0.17 changed: without `video=1` the sessions answer as before, and an app that
  doesn't know `thumb_url` ignores it.
- **v0.17 (coordinator 0.22.0, from the Tubedroid chat's note of 2026-12-22, asked for by the
  user):** every video ID TubeArchivist holds for a channel in one request,
  `GET /api/channels/<channel ID>/videos` (feature `channel_videos`). Nothing in v0.16 changed,
  except that a video deleted from TubeArchivist now leaves `GET /api/channels/sizes` within a
  few minutes rather than at the next 6-hourly read.
- **v0.16 (coordinator 0.21.0, asked for by the user on 2026-12-22):** a new VPN server for
  TubeArchivist's gluetun: `GET /api/vpn`, `POST /api/vpn/switch`, the event
  `vpn_server_changed` (feature `vpn_switch`). The coordinator also does it by itself when
  YouTube blocks TubeArchivist. Nothing in v0.15 changed.
- **v0.15 (coordinator 0.20.0, asked for by the user on 2026-12-21):** the coordinator keeps its own
  rule for when a TubeArchivist video counts as watched, starting as the archive's:
  `GET` and `PUT /api/watched-rule`, `watched_rule` in the ping, the event `watched_rule_changed`
  (feature `watched_rule`). Nothing else changed: JRWI episodes and Jellyfin's own items keep the
  archive's rule.
- **v0.14 (coordinator 0.19.0, from the Tubedroid chat's note of 2026-12-20 after its optimization
  pass):** `newest_download` on each channel of `GET /api/channels/sizes`, and `sort=newest`;
  with `video=1`, TubeArchivist's video object on the entries of `GET /api/continue` and
  `GET /api/history` (feature `video_objects`). Nothing in v0.13 changed: without `video=1` both
  answer as before.
- **v0.13, extended in coordinator 0.18.0 (2026-12-20, asked for by the user):**
  `GET /api/channels/sizes` gives a channel's last subscriber count above 0 while TubeArchivist
  says 0, with `subscribers_kept` and `subscribers_as_of`. Nothing else changed.
- **v0.13 (coordinator 0.17.0, from the Tubedroid chat's second note of 2026-12-20, asked for by
  the user):** `POST /api/seen/unseen` (feature `seen_unmark`): a video counts as unseen again.
  Nothing in v0.12 changed.
- **v0.12 (coordinator 0.16.0, from the Tubedroid chat's note of 2026-12-20, asked for by the
  user):** seen videos (feature `seen_videos`): `POST /api/seen`, `GET /api/seen`,
  `GET /api/seen/channels` and the event `seen_changed`. Nothing in v0.11 changed.
- **v0.11 (coordinator 0.15.0, asked for by the user on 2026-12-20):** `GET /api/history`
  (feature `history`): what was watched on a day, in the order first played. Nothing in v0.10
  changed.
- **v0.10, extended in coordinator 0.14.0 (2026-12-19):** `GET /api/channels/sizes` takes
  `sort=subscribers` and gives each channel's `subscribers` (TubeArchivist's `channel_subs`).
  Nothing else changed.
- **v0.10 (coordinator 0.13.0, asked for by the user on 2026-12-18):** `GET /api/channels/sizes`
  (feature `channel_sizes`): every channel's downloaded size. Nothing in v0.9 changed.
- **v0.9 (coordinator 0.11.0):** phase 6, from the Tubedroid chat's note of 2026-12-15.
  `PUT` and `GET /api/holdings`, `GET` and `POST /api/holdings/others` (feature `holdings`), and
  the events `held_video_handed_over` and `held_transcript_changed`, the first events meant for
  one device alone. Nothing in v0.8 changed: an app that doesn't send its list gets neither event.
- **v0.8 (coordinator 0.10.0):** phase 5, from the Tubedroid chat's note of 2026-12-15 and the
  user's decisions of that day. `GET` and `PATCH /api/settings` (feature `settings`) and the
  event `settings_changed`; `GET /api/playlist-sessions` and `PUT /api/playlist-sessions/{id}`
  (feature `playlist_sessions`) and the event `playlist_session_changed`; `GET /api/servers`
  (feature `server_addresses`). Nothing in v0.7 changed.
- **v0.7 (coordinator 0.9.0):** phase 4, from the Tubedroid chat's note of 2026-12-15.
  `GET /api/removed` (feature `removed_list`) and the event `video_removed`; `GET /api/watch-later`
  and `POST /api/watch-later/changed` (feature `watch_later`) and the event `watch_later_changed`;
  `GET /api/channels/featured` (feature `featured_channels`); error code `ta_error`. Nothing in
  v0.6 changed.
- **v0.6 (coordinator 0.8.2):** `POST /api/progress/writes` (feature `progress_compare`), asked
  for by the user. Nothing in v0.5 changed. Coordinator 0.8.3 tells an app's own play session
  through Jellyfin from a play in Jellyfin's own clients (Progress, below), with no change to the
  API. Coordinator 0.8.4 reads Jellyfin back after an app's session and compares (Progress,
  below); the comparison file gains rows of kind `jellyfin changed` and three columns at its end.
- **v0.5 (coordinator 0.8.1):** event type `progress_writes_changed` (with feature `progress`),
  asked for by the Tubedroid chat for the switch-over. Nothing in v0.4 changed.
- **v0.4 (coordinator 0.8.0):** `PUT` and `GET /api/progress`, `GET /api/continue`, the stream's
  `progress` messages, and `progress_writes` in the ping (feature `progress`). Nothing in v0.3
  changed.
- **v0.3 (coordinator 0.7.0):** `GET` and `POST /api/links` (feature `links`); `PUT`, `GET`
  and `DELETE /api/push` and `POST /api/push/test` (feature `unified_push`); error code
  `push_failed`. Nothing in v0.2 changed.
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
  reads `error`, as it does for the archiver, works too. Codes: `bad_token`,
  `wrong_kind`, `not_found`, `bad_request`, `other_site`, `too_many_streams`, `server_error`,
  since v0.3 `push_failed`, and since v0.7 `ta_error` (`502`: TubeArchivist couldn't be read for
  a list, with its reason in `error`).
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
| `POST /api/feeds/channel` | `feeds` | (v0.21) What a channel's page gave. |
| `POST /api/feeds/video` | `feeds` | (v0.24) What YouTube said of a video. |
| `GET /api/links?youtube_id=&jellyfin_id=&jrwi_post=` | `app` | (v0.3) What these are on the other servers (Links, below). |
| `POST /api/links` | `app` | (v0.3) The same, for many at once. |
| `PUT /api/push` | `app` | (v0.3) Push this device's events to its UnifiedPush endpoint (Push, below). |
| `GET /api/push` | `app` | (v0.3) This device's push registration. |
| `DELETE /api/push` | `app` | (v0.3) Stop pushing to this device. |
| `POST /api/push/test` | `app` | (v0.3) Push a test message now. |
| `PUT /api/progress` | `app` | (v0.4) A save: a place in a TubeArchivist video or a Jellyfin item (Progress, below). |
| `GET /api/progress?youtube_id=&jellyfin_id=` | `app` | (v0.4) The places kept for these. |
| `GET /api/progress?since=<time>` | `app` | (v0.4) Every place saved at or after a time. |
| `GET /api/continue?limit=12&video=1` | `app` | (v0.4) TubeArchivist videos started and not finished, last played first. `video=1` (v0.14): with TubeArchivist's video on each. |
| `GET /api/segments/<youtube_id>`, `GET /api/segments?youtube_ids=a,b` | `app` | (v0.27) The segments marked by hand in a video, or in many (Segments marked by hand, below). |
| `PUT` and `DELETE /api/segments/<youtube_id>/<id>` | `app` | (v0.27) Make or change one, and delete it. |
| `POST /api/continue/remove`, `POST /api/continue/restore` | `app` | (v0.25) Take videos off Continue watching with their places kept, and put them back. |
| `GET /api/history?date=2026-12-20&video=1` | `app` | (v0.11) What was watched that day, in the order first played (Progress, below). `video=1` (v0.14): with TubeArchivist's video on its videos. |
| `POST /api/seen` | `app` | (v0.12) These videos' pages were opened (Seen videos, below). |
| `GET /api/seen?youtube_ids=` | `app` | (v0.12) Which of these are seen. |
| `GET /api/seen/channels` | `app` | (v0.12) Each channel's unseen count, in one request. |
| `POST /api/seen/unseen` | `app` | (v0.13) These videos count as unseen again. |
| `GET /api/vpn` | `app` | (v0.16) TubeArchivist's VPN: its state, address and last new server (TubeArchivist's VPN, below). |
| `POST /api/vpn/switch` | `app` | (v0.16) Pick a new VPN server now. |
| `GET /api/watched-rule` | `app` | (v0.15) When a TubeArchivist video counts as watched (Progress, below). |
| `PUT /api/watched-rule` | `app` | (v0.15) Change it. |
| `POST /api/progress/writes` | `app` | (v0.6) The progress writes the app made itself (Comparing, below). |
| `GET /api/removed?page=1&size=25&kind=` | `app` | (v0.7) Videos removed from YouTube (Lists, below). `kind` (v0.28): `unavailable` or `members_only`. |
| `GET /api/watch-later` | `app` | (v0.7) Watch Later's playlist ID and counts. |
| `POST /api/watch-later/changed` | `app` | (v0.7) The app changed Watch Later: count it again now. |
| `GET /api/channels/featured?count=6&videos=10&seed=` | `app` | (v0.7) Channels picked at random, with their newest videos. |
| `GET /api/channels/sizes?sort=size&order=desc` | `app` | (v0.10) Every channel's downloaded size (Lists, below). |
| `GET /api/channels/<channel ID>/videos?type=` | `app` | (v0.17) Every video ID TubeArchivist holds for a channel (Lists, below). |
| `GET /api/settings` | `app` | (v0.8) The shared settings (The account, below). |
| `PATCH /api/settings` | `app` | (v0.8) Change some, each with when the device changed it. |
| `GET /api/playlist-sessions?video=1` | `app` | (v0.8) The playlists being watched through, and where each is. `video=1` (v0.18): with the video to carry on with. |
| `PUT /api/playlist-sessions/{playlistId}` | `app` | (v0.8) One playlist's place. |
| `GET /api/playlists?type=` | `app` | (v0.19) Every playlist (Playlists, below). |
| `GET /api/playlists/<id>` | `app` | (v0.19) A playlist with its downloaded videos in order. |
| `POST /api/playlists` | `app` | (v0.19) Make a playlist. |
| `POST /api/playlists/<id>/add`, `/remove`, `/move`, `/rename` | `app` | (v0.19) Change one of TubeArchivist's own playlists. |
| `DELETE /api/playlists/<id>` | `app` | (v0.19) Delete one; its videos stay. |
| `POST /api/playlists/<id>/changed` | `app` | (v0.19) The app changed a playlist in TubeArchivist itself. |
| `GET /api/topics`, `/api/topics/<id>`, `/api/topics/<id>/videos`, `/api/topics/of` | `app` | (v0.22) Topics, what's in them, and where things are (Topics, below). |
| `POST /api/topics`, `PATCH` and `DELETE /api/topics/<id>` | `app` | (v0.22) Make, change and delete a topic. |
| `POST /api/topics/place` | `app` | (v0.22) Put videos and channels in a topic. |
| `PUT /api/topics/pins/<channel ID>`, `PUT /api/topics/rule` | `app` | (v0.22) Which channels are listed by themselves. |
| `POST /api/channels/changed` | `app` | (v0.22) The app subscribed or unsubscribed: read the channels now. |
| `GET /api/search?q=` | `app` | (v0.23) Channels, playlists and videos by name, forgiving typos (Search, below). |
| `PUT` and `GET /api/client-configs`, `GET /api/client-configs/<id>` | `app` | (v0.23) The apps' own configurations, kept as files (below). |
| `GET /api/servers` | `app` | (v0.8) Where the apps reach each server, for a new device. Never a token. |
| `PUT /api/holdings` | `app` | (v0.9) This device's whole list of downloads, replacing the last (Downloads across devices, below). |
| `GET /api/holdings` | `app` | (v0.9) This device's list, as kept. |
| `GET /api/holdings/others?youtube_id=&jellyfin_id=&jrwi_item=` | `app` | (v0.9) The other devices holding these. |
| `POST /api/holdings/others` | `app` | (v0.9) The same, for many at once. |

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
    to Jellyfin;
  - `links` (v0.3): `/api/links`;
  - `unified_push` (v0.3): `/api/push`;
  - `progress` (v0.4): `/api/progress`, `/api/continue`, the stream's `progress` messages, and
    since v0.5 the `progress_writes_changed` event;
  - `progress_compare` (v0.6): `POST /api/progress/writes`;
  - `continue_remove` (v0.25): `POST /api/continue/remove` and `/restore`, and the `continue_changed` event;
  - `history` (v0.11): `GET /api/history`;
  - `watched_rule` (v0.15): `/api/watched-rule`, `watched_rule` in the ping and the
    `watched_rule_changed` event;
  - `vpn_switch` (v0.16): `/api/vpn`, `/api/vpn/switch` and the `vpn_server_changed` event.
    Listed while gluetun is set up on the coordinator's Settings page;
  - `seen_videos` (v0.12): `/api/seen`, `/api/seen/channels` and the `seen_changed` event.
    Listed while the coordinator has a TubeArchivist token;
  - `seen_unmark` (v0.13): `POST /api/seen/unseen`. Listed with `seen_videos`;
  - `video_objects` (v0.14): `video=1` on `GET /api/continue` and `GET /api/history`. Listed
    while the coordinator has a TubeArchivist token;
  - `removed_list` (v0.7): `GET /api/removed` and the `video_removed` event. Listed while the
    coordinator has a TubeArchivist token;
  - `removed_checked` (v0.24): the list has only what YouTube itself says is gone, private or for members
    only, with `unavailable` on each video. Listed with `removed_list`;
  - `removed_kinds` (v0.28): `kind` and `counts` on `GET /api/removed`. Listed with `removed_checked`;
  - `watch_later` (v0.7): `GET /api/watch-later`, `POST /api/watch-later/changed` and the
    `watch_later_changed` event. Listed while it has a TubeArchivist token;
  - `featured_channels` (v0.7): `GET /api/channels/featured`. Listed while it has a
    TubeArchivist token;
  - `channel_sizes` (v0.10): `GET /api/channels/sizes`. Listed while the coordinator has a
    TubeArchivist token;
  - `channel_videos` (v0.17): `GET /api/channels/<channel ID>/videos`. Listed while the
    coordinator has a TubeArchivist token;
  - `youtube_channels` (v0.21): `youtube` on each channel of `GET /api/channels/sizes`. Listed with
    `channel_sizes`;
  - `topics` and `topic_suggestions` (v0.22): `/api/topics` and the calls under it, the
    `topics_changed` event, and `suggested` on the videos in Unsorted. Listed while the coordinator
    has a TubeArchivist token;
  - `channels_changed` (v0.22): `POST /api/channels/changed`. Listed with `topics`;
  - `search` (v0.23): `GET /api/search`. Listed while the coordinator has a TubeArchivist token;
  - `client_configs` (v0.23): `/api/client-configs`;
  - `segments` (v0.27): `/api/segments` and the `segments_changed` event;
  - `settings` (v0.8): `/api/settings` and the `settings_changed` event;
  - `playlist_sessions` (v0.8): `/api/playlist-sessions` and the `playlist_session_changed`
    event;
  - `playlist_session_videos` (v0.18): `video=1` on `GET /api/playlist-sessions`. Listed while
    the coordinator has a TubeArchivist token;
  - `playlists` (v0.19): `GET /api/playlists`, `GET /api/playlists/<id>`,
    `POST /api/playlists/<id>/changed` and the `playlist_changed` event. Listed while the
    coordinator has a TubeArchivist token;
  - `playlist_edits` (v0.19): making, changing and deleting playlists. Listed with `playlists`;
  - `server_addresses` (v0.8): `GET /api/servers`;
  - `holdings` (v0.9): `/api/holdings`, `/api/holdings/others`, and the events
    `held_video_handed_over` and `held_transcript_changed`.
- **`progress_writes` (v0.4):** `off`, `log` or `on`: whether the coordinator writes places and
  watched marks to TubeArchivist, Jellyfin and the archiver (Progress, below). Present with the
  `progress` feature. Apps go on writing those themselves unless it's `on`.
- **`watched_rule` (v0.15):** `{"left_seconds", "short_percent"}`, when a TubeArchivist video
  counts as watched (Progress, below). Present with the `progress` feature.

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

- **Events for one device (v0.9):** `held_video_handed_over` and `held_transcript_changed` are
  each made for one device, and only that device's token sees them: in `GET /api/events`, on its
  stream and through its UnifiedPush registration. Their IDs are numbered with everyone else's,
  so another device sees gaps in the IDs, which mean nothing.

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

**`GET /api/feeds/next?wait=<seconds>&channels=yes`:** the next feed that's due, waiting up
to `wait` seconds (at most 30) for one.

```json
{"feed": {"channel_id": "UC…", "kind": "all", "etag": "…", "last_modified": "…"}}
```

- `204` with no body when none came due within `wait`. The reader asks again straight away.
- **`kind`:** `all` (the channel's whole feed), `videos`, `shorts` or `streams`, read from
  YouTube's `UU`, `UULF`, `UUSH` and `UULV` playlists.
- **`etag`, `last_modified`:** to send as `If-None-Match` and `If-Modified-Since`; `null` when
  not known.
- Handing a feed out books it for 2 minutes, so it isn't handed out twice. A reader that dies
  mid-read leaves it to come round again after that.

**`POST /api/feeds/read`:** what reading it found.

```json
{"channel_id": "UC…", "kind": "all", "status": "ok",
 "etag": "…", "last_modified": "…", "error": null,
 "entries": [{"video_id": "dQw4w9WgXcQ", "title": "…", "published": "2026-12-02T01:12:00+00:00"}]}
```

- **`status`:** `ok` (with `entries`, newest first, as the feed lists them), `not_modified`
  (YouTube answered `304`), or `error` (with `error` saying what went wrong).
- Answers `200` with `{"new": 2}`, how many new uploads the coordinator found in it. The
  coordinator keeps the feed's schedule, health and ETag, and decides what's new; the reader keeps
  nothing.

**Channels' pages (v0.21):** a reader that sends `channels=yes` on `GET /api/feeds/next` can get a
channel whose page to read in place of a feed:

```
→ {"channel": {"channel_id": "UC…", "about": true}}

POST /api/feeds/channel
{"channel_id": "UC…", "status": "ok", "error": null, "subscribers": 2510000,
 "videos": 1100, "videos_rounded": true, "unavailable": null,
 "about": {"videos": 1117, "views": 421312334, "joined": "2013-07-09", "country": "United States"}}
→ {"kept": true}
```

- **How it's read:** as youtube.com reads it, `POST /youtubei/v1/browse` with the channel's ID, no
  key and no account. YouTube doesn't document it.
- **`about`** in the job asks for the About panel too, a second request, about once a week per
  channel. In the report it's `null` when it wasn't asked or couldn't be read, or an object whose
  parts may each be `null`.
- **`subscribers`** is `null` for a page that shows no count. **`videos_rounded`** marks a "1.1K
  videos", which doesn't replace an exact number kept earlier.
- **`unavailable`:** YouTube's words when it doesn't show the channel ("This channel does not
  exist."), else `null`.
- **`status` `error`** with `error` saying what went wrong: the next channel waits an hour, twice as
  long after each error in a row, 12 hours at most. Feeds go on as usual.
- **One channel at a time,** at least 15 seconds apart, each once a day and spread over it. A job
  not reported within 2 minutes is handed out again. `kept` is `false` for any other channel.

**Videos marked as removed (v0.24):** a reader that sends `videos=yes` on `GET /api/feeds/next` can get a
video to ask YouTube about in place of a feed:

```
→ {"video": {"video_id": "…"}}

POST /api/feeds/video
{"video_id": "…", "status": "ok", "error": null, "verdict": "private",
 "words": "Please sign in. This is a private video. Please sign in to verify that you may see it."}
→ {"kept": true}
```

- **How it's asked:** `POST /youtubei/v1/player`, as YouTube's Vision Pro app asks (no key, no account), with
  a visitor's ID from `/youtubei/v1/visitor_id`. YouTube answers 200 for a video that's gone too, with the
  reason in `playabilityStatus`. When that says it's gone, or nothing clear, youtube.com's own client is
  asked too: the app calls videos made for kids unavailable, and doesn't say why one is gone.
- **`verdict`:** `removed`, `account_terminated`, `private`, `members_only`, `available` or `unknown`. A video
  that's blocked in a country, sold, or for some ages is `available`.
- **`status` `error`:** YouTube turned the reader away (bot detection, too many requests) or couldn't be
  reached. The next video waits an hour, twice as long after each in a row, 12 hours at most.
- **One video at a time,** about 5 minutes apart (0.34.0; 15 seconds before). One not reported within 3 minutes is handed out again.

**Turned away by YouTube (v0.26):** a report with `status` `error`, about a feed, a channel or a video, has
`refused`: why, when YouTube turned the reader away (`bot detection`, `HTTP 429`, `HTTP 403`, since 0.35.0
`HTTP 503`), else `null`. A feed's 404 or 500 isn't that, as YouTube gives those to everyone at times. A 503
can be either: it slows the feeds down (below), and brings a new server only for feeds that still get it
after they were left alone once.

- **A new VPN server:** with the reader's own gluetun set up on the Settings page, the coordinator has it
  reconnect after one such answer about a channel, or in a row about two videos (0.34.0) or three channels'
  feeds. At most 2 times
  (a setting, 0 for never) for one spell, which ends 6 hours after its last new server, or once what was
  turned away has worked again more than 10 minutes after it.
- **Meanwhile** `GET /api/feeds/next` answers `204`, and a read cut off by the switch (up to a minute after
  it) isn't counted. Then what was turned away is handed out again without the waits above, feeds spread out.
- **Feeds slow down (0.34.0):** after three channels' feeds turned away in a row none is handed out for 10
  minutes (twice as long each time again, 2 hours at most) or until there's a new address, and then each
  comes round half as often, or a quarter. Every 6 hours without it that's halved, until it's as usual.

### Links (v0.3)

What a video or episode is on the other servers: TubeArchivist, Jellyfin and the JRWI archiver,
from any one of its IDs there. One request in place of the apps' own lookups.

```
GET /api/links?youtube_id=JRWI136ytAA
GET /api/links?youtube_id=JRWI136ytAA,TAonly0001a&jrwi_post=298&jellyfin_id=8f2c…
POST /api/links  {"youtube_ids": ["…"], "jellyfin_ids": ["…"], "jrwi_posts": [298]}
```

```json
{"links": [
  {"for": {"youtube_id": "JRWI136ytAA"},
   "youtube_id": "JRWI136ytAA",
   "tubearchivist": {"youtube_id": "JRWI136ytAA", "channel_id": "UC…"},
   "jellyfin": [{"id": "8f2c…", "type": "Episode", "name": "…", "series_id": "…",
                 "source": "tubearchivist", "youtube_id": "JRWI136ytAA", "jrwi_post": null},
                {"id": "a1b9…", "type": "Episode", "name": "…", "series_id": "…",
                 "source": "jrwi", "youtube_id": null, "jrwi_post": 300}],
   "jrwi": {"item_id": 300, "show": "riptide", "title": "Through the Fire | Riptide #136",
            "posts": [{"post_id": 298, "version": "audio", "youtube_id": null, "archived": false, "handed_over": false},
                      {"post_id": 300, "version": "video", "youtube_id": null, "archived": true, "handed_over": false},
                      {"post_id": 301, "version": "youtube", "youtube_id": "JRWI136ytAA", "archived": false, "handed_over": false}]}}],
 "indexed": {"jellyfin": "2026-12-02T08:40:00+00:00", "jrwi": "2026-12-02T08:40:05+00:00"}}
```

- **Asking:** `youtube_id`, `jellyfin_id` and `jrwi_post` (a post ID of any version), each
  repeated or comma-separated, up to 100 in all; `POST` takes the same as lists. One link per
  thing asked, in the order asked (youtube IDs, then Jellyfin IDs, then posts, as given), with
  `for` saying which. Asking about the same episode two ways gives the same link twice.
- **`youtube_id`:** the YouTube video it is or has: the one asked, a Jellyfin item's, or the
  JRWI item's YouTube version. `null` when there's none.
- **`tubearchivist`:** set when TubeArchivist has the video; `null` when it doesn't or isn't
  known. `channel_id` when known. `thumb_url` (v0.18): TubeArchivist's own path to the video's
  thumbnail (its `vid_thumb_url`, such as `/cache/videos/…`), to fetch from TubeArchivist with the
  app's own token, or `null` when not known. It comes from the coordinator's whole read of
  TubeArchivist's videos (the channels' sizes, below: every 6 hours, with new downloads added
  within a minute) or from its own lookup of a video, so a video TubeArchivist has had a few
  minutes has it. A video in that read also counts as held by TubeArchivist without a lookup.
- **`jellyfin`:** every Jellyfin item for it: TubeArchivist's copy (`source` `tubearchivist`,
  matched by the TubeArchivist plugin's provider ID, else TubeArchivist's file name) and the
  archiver's video (`source` `jrwi`, matched by `ProviderIds.jrwi`, else `[jrwi-<post>]` in the
  file name). An archived video handed over to TubeArchivist has only TubeArchivist's copy.
- **`jrwi`:** the archiver's item with every post of it, or `null`. `archived` is whether the
  post has an archived video file; `handed_over` whether its archived video was deleted for
  TubeArchivist's copy (the post then carries the `youtube_id`).
- **`series`:** only when a Jellyfin series was asked: `{"jellyfin_id", "name", "channel_id",
  "jrwi_show"}`, its TubeArchivist channel or the archiver's show.
- **Nothing known:** a link with `youtube_id`, `tubearchivist` and `jrwi` `null` and `jellyfin`
  empty, not an error.
- **`indexed`:** when the coordinator last read Jellyfin's library and the archiver's posts
  whole, or `null` while it hasn't (not connected, or just started). An app that gets `null`
  for one keeps its own lookup for that server.
- **How fresh:** both are read whole every 6 hours; between, Jellyfin's live connection (items
  added, changed, removed) and the archiver's `new_item` and `video_handed_over` events keep
  them up to date, so a new download or episode is usually linked within a minute of Jellyfin or
  the archiver having it. A YouTube ID neither table knows is asked of TubeArchivist and the
  archiver at once (up to 20 per request; their answers are kept for a day and an hour).
- **Offline:** apps keep the links of what they've downloaded, as they keep their own now.

### Push (v0.3)

UnifiedPush, for the phone while its app is closed. The app registers its endpoint; the
coordinator then sends each new event of the types it chose there, encrypted for the app.

```
PUT /api/push
{"endpoint": "https://ntfy.sh/upAbC123?up=1", "p256dh": "BCVxsr7N…", "auth": "BTBZMqHH6r4Tts7J_aSIgg",
 "types": ["video_downloaded", "video_failed", "ta_blocked", "jellyfin_item_added"]}
→ {"push": {"endpoint": "…", "types": [...], "last_sent": null, "last_error": null}, "types": [every type that can be pushed]}
```

- **`endpoint`:** the address the UnifiedPush distributor (the ntfy app) gave the app. The
  coordinator has to reach it, so the ntfy server must be one it can reach (ntfy.sh, or your
  own).
- **`p256dh` and `auth`:** the public key (uncompressed P-256, base64url) and the 16-byte auth
  secret (base64url) the app's UnifiedPush connector made for the registration. UnifiedPush
  (Android spec AND_3) requires messages encrypted as Web Push messages are (RFC 8291,
  `aes128gcm`); the connector decrypts them.
- **`types`:** which events to push, of `video_found`, `video_downloaded`, `video_failed`,
  `ta_blocked`, `channel_subscribed`, `channel_unsubscribed`, `jellyfin_item_added`, `video_removed`,
  `held_video_handed_over`, `held_transcript_changed`, (v0.16) `vpn_server_changed` and (v0.26)
  `feeds_vpn_changed`. Left out,
  `video_downloaded`, `video_failed`, `ta_blocked` and `jellyfin_item_added`.
- **One endpoint per device** (per token). A new `PUT` replaces it; `DELETE /api/push` takes it
  away, and so does taking back the device's token.
- **Each message** is one event, as `GET /api/events` gives it, as JSON, encrypted: one HTTP
  `POST` to the endpoint, with no token (the endpoint is the secret), `TTL` a day, and `Urgency`
  `high` for `ta_blocked`, else `normal`. A message holds at most 3,993 bytes of JSON; a longer
  event has its text cut to 200 characters and `"cut": true`, and past that is only `id`,
  `type`, `at` and `cut`. The app reads `GET /api/events?after=` for the rest when it opens.
- **Gone:** a `404` or `410` from the endpoint drops the registration; the app registers again
  when its distributor gives it a new endpoint. Other errors are tried three times and shown
  in `last_error`.
- **`POST /api/push/test`:** pushes `{"id": null, "type": "push_test", …}` now and answers
  `{"sent": true}`, or `502` with code `push_failed` and the push server's answer.
- **No VAPID** yet: ntfy doesn't ask for it. A push server that does would refuse the
  registration in the connector.

### Progress (v0.4)

One save per play goes to the coordinator, which keeps the time, device and player of every
save and writes the place where it plays. JRWI episodes are the exception: apps save them to the
archiver as now, and the coordinator copies them on.

```
PUT /api/progress
{"youtube_id": "TAonly0001a", "position": 1234.5, "duration": 2400, "player": "3f0c…",
 "updated_at": "2026-12-02T16:03:11+00:00"}
→ {"youtube_id": "TAonly0001a", "position": 1234.5, "duration": 2400.0, "finished": false,
   "updated_at": "2026-12-02T16:03:11+00:00", "device": "Pixel", "player": "3f0c…", "source": "app"}
```

- **What's saved:** a TubeArchivist video by `youtube_id`, or a Jellyfin item by `jellyfin_id`
  (Jellyfin's own movies and episodes, as a small save beside the play session the app still
  reports to Jellyfin). A `jellyfin_id` that is TubeArchivist's copy of a video counts as that
  video, and the answer has its `youtube_id`.
- **Fields:** `position` in seconds (required); `duration` (the length, kept from earlier saves
  when left out); `player`, an ID the app makes each time a player opens (up to 64
  characters); `updated_at`, for a save made earlier (offline), with a UTC offset; `finished`,
  `true` or `false` to decide it outright (a watched button), or left out for the coordinator
  to decide. `device` comes from the token.
- **A mark by hand (v0.25)** is a save with `finished` and without `player`; so is one with `finished` that
  leaves the place where it was, or at the start (under a second). Any other save is a play. A player
  always sends its `player`, a watched button leaves it out.
- **Watched:** a save without `finished` is watched when what's left is at most the rule's
  seconds, or its share of something shorter; and not watched further back, so playing a watched
  video again from earlier takes the mark off. The answer's `finished` says what was decided.
  For a TubeArchivist video the rule is the coordinator's own (v0.15, below); for Jellyfin's own
  movies and episodes it's the archive's (`watched_left` from its ping, 120 until it's been read,
  and 5%).

**The watched rule for TubeArchivist videos (v0.15, feature `watched_rule`):**

```
GET /api/watched-rule
→ {"left_seconds": 120.0, "short_percent": 5.0, "source": "saved",
   "updated": "2026-12-21T10:00:00+00:00", "device": "the archive"}

PUT /api/watched-rule  {"left_seconds": 60}
→ the same, as saved, with "device": "Pixel"
```

- **The coordinator's own:** watched when at most `left_seconds` are left, or the last
  `short_percent` of a video where that's shorter (0 for either: within a second of the end).
  It decides every TubeArchivist video: saves from the apps without `finished`, and plays of
  TubeArchivist's copies in Jellyfin's own clients. JRWI episodes keep the archive's rule, as the
  archive decides them, and so do Jellyfin's own movies and episodes.
- **Where it starts:** with the archive's (`watched_left` from the archiver's ping, and 5%),
  saved as the coordinator's own the first time the coordinator has read the archiver's ping, so
  a later change in the archive doesn't move it. `source` is `saved` from then on (`device` is
  `the archive` for that first copy), or `default` (120 and 5, nothing saved) before the
  archiver's ping has been read.
- **`PUT`:** either field or both; one left out keeps its value. `left_seconds` 0 to 3600,
  `short_percent` 0 to 50; anything else is `400`. It applies to saves from then on; marks
  already given aren't decided again. The coordinator's Settings page changes it too.
- **In the ping:** `watched_rule: {"left_seconds", "short_percent"}` beside `progress_writes`, so
  an app can say "N minutes left" by the same rule without asking.
- **`watched_rule_changed` event** (kept and numbered): `data: {"left_seconds", "short_percent",
  "device"}`, when it's changed (not for the first copy from the archive).
- **Older saves:** a save whose `updated_at` is older than what's kept changes nothing, and the
  answer is what's kept, so a late offline save can't undo a play since on another device.
- **The answer** is what's kept after the save. `source` is `app`, or `jellyfin` for a place
  read from Jellyfin's own clients (with `device` `Jellyfin`).
- **`GET /api/progress?youtube_id=a,b&jellyfin_id=c`:** `{"progress": [...]}`, one per ID asked,
  in order, with `position` `null` for one never saved.
- **`GET /api/progress?since=<time>&limit=200`:** `{"items": [...], "more": false, "next_since":
  "…"}`, every place saved at or after the time, oldest first, up to `limit` (at most 500). Ask
  again with `next_since` while `more` is `true`; the last ones come again, so skip what's held
  by ID and `updated_at`.
- **`GET /api/continue?limit=12`:** `{"items": [...]}`: TubeArchivist videos 10 seconds or more
  in and not finished, last played first (up to 50). Since coordinator 0.13.1, JRWI episodes'
  videos are left out (an episode's YouTube upload, or a members-only video handed over to
  TubeArchivist, as the link table knows them): they're the archive's, so apps show them in
  their JRWI section from the archiver's own `GET /api/continue`. A JRWI upload the link table
  hasn't matched yet (the archiver pairs new uploads at its checks, or when the coordinator tells
  it of a download) can show until it's matched.
- **On the stream:** every save that changes what's kept goes on `GET /api/stream` as
  `event: progress` with the answer's JSON, and no `id`: saves aren't kept as events (apps
  save every few seconds). An app that sees one from another device or player than its own,
  for what it's playing, can say so ("another device saved newer"). An app that was away
  reads `GET /api/progress` for what it needs.

**Taking a video off Continue watching (v0.25, feature `continue_remove`):**

```
POST /api/continue/remove   {"youtube_ids": ["…"]}   → {"changed": 1}
POST /api/continue/restore  {"youtube_ids": ["…"]}   → {"changed": 1}
```

- **Only the list changes.** The place, the mark and `updated_at` stay as they are, here and on the other
  servers, so a restored video is back in its old spot. Neither call counts as a play.
- **Until it's played again:** the next play made after the removal, on any device or in Jellyfin's own
  clients, puts it back. A mark by hand doesn't, nor does a save made before the removal and sent
  later (by its `updated_at`), whose place is still taken.
- **Up to 500 IDs,** safe to send twice. `changed` counts those that weren't off (or on) the list yet; a
  video without a place is skipped.
- **`continue_changed` event** (kept and numbered): `data: {"youtube_ids": [...], "removed": true, "device":
  "Pixel"}`, `false` when restored, with the IDs that changed. A play that puts one back makes none: it's
  on the stream as `progress`.
- **TubeArchivist's own pages** go by its own places and still list the video.

**TubeArchivist's video on the entries (v0.14, feature `video_objects`):** with `video=1`,
`GET /api/continue` and `GET /api/history` put TubeArchivist's own video object, as
`GET /api/video/<id>/` gives it, on each TubeArchivist video as `video`, so an app draws its cards
without asking TubeArchivist for each. The coordinator asks TubeArchivist four at once (at most 60
for one answer) and keeps each answer 3 minutes. The coordinator's own place and watched mark are
laid over the video's `player`. In Continue watching, a video TubeArchivist no longer has is left
out; in the watch history it stays, without `video`. An entry whose video couldn't be asked
(TubeArchivist unreachable) comes as before, without `video`, so an app looks that one up itself.

**What was watched each day (v0.11):**

```
GET /api/history?date=2026-12-20
→ {"date": "2026-12-20",
   "items": [{"kind": "youtube", "youtube_id": "…", "first_played": "2026-12-20T09:12:30+00:00",
              "last_played": "2026-12-20T09:40:02+00:00", "device": "Pixel"},
             {"kind": "jrwi", "jrwi_item": 300, "first_played": "…", "last_played": "…", "device": "Desktop"},
             {"kind": "jellyfin", "jellyfin_id": "8f2c…", "first_played": "…", "last_played": "…", "device": "Jellyfin"}],
   "days": ["2026-12-20", "2026-12-19", …]}
```

- **One entry per thing played that day,** in the order it was first played, however often it
  was played again: `first_played` and `last_played` that day, and the device of the first play.
  `date` is the coordinator's own day (its `TZ`); left out, today. `days` lists the days kept,
  newest first. Kept 30 days.
- **What counts as played:** a save from an app (`PUT /api/progress`), a play in Jellyfin's own
  clients, or an app's save of a JRWI episode in the archive past its start. A mark by hand (above)
  doesn't count, nor does Jellyfin's played mark going on or off without a place. Up to coordinator
  0.31.0 a mark on a video without a place did, and so did taking the mark off one that was part way; the
  update takes the marks it finds out of the last 30 days.
- **`kind`:** `youtube` (a TubeArchivist video, by `youtube_id`), `jellyfin` (Jellyfin's own
  movies and episodes, by `jellyfin_id`) or `jrwi` (the archiver's item, by `jrwi_item`). A JRWI
  episode's YouTube upload played through TubeArchivist counts as its episode, so it's listed
  once. Titles aren't included: apps look the IDs up as they do for Continue watching.

**What the coordinator writes, and where.** Set on its Settings page, and given in the ping as
`progress_writes`:

- **`log` (the default):** nothing is written; each write it would make is listed on its
  Settings page, to compare with what the apps write now.
- **`on`:**
  - **A TubeArchivist video:** the place to TubeArchivist (`POST /api/video/<id>/progress/`),
    held just short of TubeArchivist's own watched rule (half of a video under a minute, 90%
    up to 15 minutes, else 3 minutes before the end) so TubeArchivist doesn't mark it early
    (since 0.32.0 one of 5 seconds or less is dropped there with `DELETE`, as TubeArchivist doesn't
    save those and kept the place from before);
    the watched mark, on and off, by the rule above (`POST /api/watched/`); and the place and
    played mark to its copies in Jellyfin (`POST /UserItems/{id}/UserData`, which Jellyfin saves
    as given, without its own 90% rule).
  - **A JRWI episode:** from the archiver's saves (`GET /api/progress?since=`, archiver feature
    `progress_since`, read every 15 seconds): the archived video's place to its Jellyfin item,
    and the YouTube post's place to TubeArchivist and TubeArchivist's copy in Jellyfin (a
    handed-over video's place goes there too). The archive's `finished` goes with them.
    Saves the coordinator made itself (device `media-coordinator`) are skipped.
  - **Plays in Jellyfin's own clients:** Jellyfin tells the coordinator when a play stops (not
    while it plays). A TubeArchivist copy's place is kept and written to TubeArchivist, and
    Jellyfin's played mark counts as watched there. An archived JRWI video's place is saved to
    the archiver (`device` `media-coordinator`, `updated_at` from Jellyfin, `finished` left out
    so the archive decides); Jellyfin's played mark isn't passed on, as it comes at Jellyfin's
    90%, and marking it unplayed in Jellyfin sends `finished: false`. Jellyfin's own items are
    kept only. The first word about an item after the coordinator starts is only noted, as a
    play starting repeats the old place with a new time.
  - **A JRWI episode's YouTube upload in Jellyfin** (0.10.1): TubeArchivist's copy of an
    episode's YouTube upload (or of a handed-over video) keeps its place in the archive, as
    apps save it there. So Jellyfin's word about that copy is handled as for an archived video:
    an app's session (a save to the archive's post within the window) takes nothing from it and
    Jellyfin is read back against the archive; a play in Jellyfin's own clients sends its place
    to the archive (with `finished` left out) and to TubeArchivist by the archive's rule, and
    Jellyfin's played mark isn't passed on. Up to 0.10.0 such a session was taken for a play in
    Jellyfin's own clients, and Jellyfin's mark, by Jellyfin's rule, went to TubeArchivist,
    taking off the watched mark the archive had just given it.
  - **Archive saves sent later** (0.9.1): an app's save kept while offline or queued goes to the
    archiver with the time it was made, which can be older than saves the coordinator has read
    already, and `GET /api/progress?since=` orders by that time. So the coordinator asks from
    6 hours before the newest save it has read, and skips what it handled by item and time. A
    save held longer than that isn't seen. Up to 0.9.0 it asked from the newest save only, so
    such a save, a watched mark among them, never reached TubeArchivist or Jellyfin. A YouTube
    post the link table hasn't read yet is read from the archiver (`GET /api/posts/{id}`) as its
    save comes in, rather than skipped.
  - **An app's own play session through Jellyfin** (0.8.3, from the Tubedroid chat's note of
    2026-12-04): apps that play a TubeArchivist copy or an archived JRWI video from Jellyfin
    report the play session to Jellyfin, so Jellyfin tells of it when it stops, and marks the
    item played at its own 90%. Jellyfin's word is held 20 seconds, so the app's last save
    arrives first. Then, for a TubeArchivist copy the app saved here (`PUT /api/progress`)
    within 15 minutes of Jellyfin's change (0.8.5; see below), or an archived video whose place in the archive
    (`GET /api/progress/{post}`) an app saved within 10 minutes, it counts as the app's
    session: nothing is taken from it (no watched mark to TubeArchivist, no save to the
    archiver), and if Jellyfin left the item somewhere else than the app's place and the
    archive's rule say, the coordinator writes that back to the Jellyfin item. That write
    answers Jellyfin's own, so it always comes after it.
  - **Jellyfin's idle stop** (0.8.5, from the Winchivist note 17 of 2026-12-13): Jellyfin stops
    a play session that hasn't checked in for over 5 minutes at its 5-minute idle check, so 5
    to 10 minutes after the app's last report, with the last reported place; a session whose
    reports had no place ends as "played, no place". Since 0.8.5 the window above is 15
    minutes, and 30 minutes for "played, no place" when the app's last save wasn't finished.
    Up to 0.8.4 it was 10 minutes, and such a stop could be taken as a play in Jellyfin's own
    clients and kept as watched.
  - **Jellyfin read back** (0.8.4, from the Tubedroid chat's note of 2026-12-11, where Jellyfin
    had an item played with no place after the phone left it at 277.5 s, and the coordinator
    never saw why): once an app's session in Jellyfin is over (30 seconds after Jellyfin tells
    of it stopping, or 10 minutes after the app's last save of the video, or of a JRWI episode
    in the archive, whichever comes first), the coordinator reads the item's user data from
    Jellyfin once (`GET /Items?ids=` with its user) and compares it with what it holds. A
    difference (a place more than 15 seconds off, or another mark) that Jellyfin's
    `LastPlayedDate` ties to that session is listed (log only) or written back to the item
    (`on`). Jellyfin marks an item played on its own when it doesn't know the item's run time,
    whatever the place (`UpdatePlayState` in its `UserDataManager`); the listing says so when
    that's the case. A play in Jellyfin's own clients later than the session isn't flagged.
- **`off`:** saves are kept and answered; nothing is written or listed.
- **When it changes (v0.5):** a kept, numbered event `progress_writes_changed` with
  `data: {"from": "log", "to": "on"}`, on the stream and in `GET /api/events`. An app holding
  the stream switches within seconds (stopping its own writes for `on`, taking them up again
  for anything else); an app that was closed sees it in `GET /api/events?after=` when it opens.
  Apps also read `progress_writes` fresh from the ping each time a player opens.
- **The switch-over** (the Tubedroid chat's order, 2026-12-03): the apps' phase 3 versions go in
  while the coordinator is in `log`, writing as before and also sending every save here, so
  the log covers them; they stop their own writes when `progress_writes` turns `on`. At the
  same time the user turns off the TubeArchivist Jellyfin plugin's playback sync. The
  coordinator's Settings page says whether that sync is still on when its Jellyfin user is an
  administrator (Jellyfin shows plugin settings only to administrators), and reminds the user
  otherwise.
- **The log** on the Settings page lists each save that came in (device, player, place) with
  the writes it led to under it, so the two can be compared on one page.
- **Small moves:** a place less than 10 seconds from the last one written, with the same mark,
  isn't written again within a minute.
- **No loops:** writes to Jellyfin are remembered for two minutes and skipped when Jellyfin tells
  of them; saves to the archiver carry `device` `media-coordinator`.

### Comparing (v0.6)

Before the coordinator takes over writing progress, the user compares what it would write with
what the apps really write. So each app reports every progress write it makes itself, to
TubeArchivist, Jellyfin or the archiver, while the ping lists `progress_compare`:

```
POST /api/progress/writes
{"writes": [
  {"target": "tubearchivist", "id": "TAonly0001a", "at": "2026-12-03T20:00:00+00:00",
   "position": 1234.5, "watched": false, "player": "3f0c…", "played": "TAonly0001a", "ok": true, "error": null},
  {"target": "jellyfin", "id": "8f2c…", "at": "…", "position": 1234.5, "watched": null, "ok": true},
  {"target": "archiver", "id": "301", "at": "…", "position": 995.0, "watched": null, "ok": true}]}
→ {"kept": 3}
```

- **One entry per write the app made**, as it made it: `target` is `tubearchivist`, `jellyfin`
  or `archiver`; `id` is what was written to: the YouTube ID for TubeArchivist, the Jellyfin item
  ID, or the archiver's post ID (a number or text). Writes to the archiver count only when they
  copy a place from elsewhere (a JRWI place an app saves to the archiver as the episode plays is
  the app's own save, not a write to compare).
- **`at`** is when it was made, with a UTC offset (required). **`position`** is the place in
  seconds as written, or `null` for a write that only set the watched mark. **`watched`** is
  the mark the write set (`true`, `false`), or `null` when the write didn't set one and left it
  to the server's own rule. **`player`** is the player's ID, **`played`** what was playing when it
  isn't the same as `id` (such as the YouTube ID of a JRWI episode whose place the app copied to
  Jellyfin), **`ok`** whether the server took it, and **`error`** its answer when it didn't (up
  to 300 characters). `device` comes from the token.
- **Up to 200 at a time,** so an app can send them in batches, such as when a player closes or
  every minute; writes made offline can come later, as `at` places them.
- **Kept 30 days** (and the newest 100,000), as are the coordinator's own writes. With
  `progress_writes` `off`, nothing is kept (`{"kept": 0}`).
- **Only while comparing matters:** an app may stop sending once `progress_writes` is `on`, as it
  then writes nothing itself.

**The comparison** is on the coordinator's Settings page (Progress, "Compared with the apps"),
with counts for the last 7 days, and as a file to download (CSV, `progress/compare.csv?days=7`
or `30`, behind the page's log-in). Each row is one of:

- `final`: for each server and item, the last coordinator write and the last app write in the
  period: where each left it;
- `pair`: a coordinator write and the app write most like it, within 2 minutes (nearest in
  time and place together);
- `only coordinator`, `only apps`: writes with nothing on the other side within 2 minutes;
- `jellyfin changed` (0.8.4): Jellyfin read back after an app's session, found elsewhere than
  the coordinator holds; `coordinator_place` and `coordinator_watched` are what it holds,
  `jellyfin_place` and `jellyfin_played` what Jellyfin had, and `note` says more;
- `small move`: an app write with no pair, within 15 seconds of a coordinator write's place
  nearby in time (the coordinator writes places that moved under 10 seconds once a minute at
  most).

and has a `verdict`: `same` (places within 15 seconds, marks agree), `place differs` (with
`place_difference` in seconds), `watched differs`, or `can't compare`. The coordinator's place
is compared as saved (`coordinator_place`); `coordinator_sent` is what it would send, which for
TubeArchivist is held short of TubeArchivist's own rule. Times are the server's local time.

### Lists (v0.7)

Phase 4: lists each app used to work out from TubeArchivist itself on every visit to a page. The
videos and channels in them are TubeArchivist's own objects, as `GET /api/video/` and
`GET /api/channel/` give them, so apps keep their cards.

**Removed from YouTube** (feature `removed_list`):

```
GET /api/removed?page=1&size=25&kind=unavailable
→ {"videos": [{"youtube_id": "…", "title": "…", "active": false, "published": "…", "channel": {…},
               "player": {…}, …,
               "unavailable": {"reason": "private", "words": "…", "since": "2026-12-28T12:00:00+00:00",
                               "checked": "2026-12-29T12:01:00+00:00"}}],
   "total": 36, "checking": 0, "page": 1, "page_size": 25, "more": true, "indexed": "2026-12-15T14:02:11+00:00",
   "counts": {"removed":            {"videos": 24, "media_size": 25769803776, "duration": 91840.0},
              "account_terminated": {"videos": 3,  "media_size": 3221225472,  "duration": 11520.0},
              "private":            {"videos": 9,  "media_size": 9663676416,  "duration": 33900.0},
              "members_only":       {"videos": 5,  "media_size": 5368709120,  "duration": 18060.0}}}
```

- **`kind` (v0.28, feature `removed_kinds`):** `unavailable` for what's removed, private or gone with its account;
  `members_only` for what's on YouTube still, for the channel's members. Left out, both together; anything
  else is `400 bad_request`. `total`, `page` and `more` go by what was asked for.
- **`counts`** (v0.28): always all four reasons, whatever the `kind`, in bytes and seconds. For the counts
  alone, ask with `size=1`.

- **What's in it (v0.24):** the videos TubeArchivist marks `active: false` that YouTube itself says can't be
  watched there any more. TubeArchivist marks one after any error in a reindex but bot detection, so the
  coordinator has the feed reader ask YouTube about each. Newest published first. `size` up to 100
  (default 25); `more` says whether a later page has any. Up to v0.23 it had every one marked so.
- **`unavailable`** (v0.24): `reason` is `removed`, `account_terminated` (the channel's account is gone),
  `private` or `members_only`; take one you don't know as `removed`. `words` is what YouTube says, in English
  (or `null`), `since` when it came on the list, `checked` when YouTube was last asked.
  A video that goes from members only to one of the others, or back, has a new `since` (v0.28).
- **When it's checked** (v0.24; slower since 0.34.0): each newly marked video within some minutes, and again a
  day later, when it comes off the list if it's there after all. A video that's there stays off the list, and
  is asked about again every month while TubeArchivist's mark stays. `checking` is how many marked videos
  YouTube hasn't been asked about yet: they're not in the list or in `total`. After the update to 0.31.0
  that's all of them, one about every 5 minutes. A members-only video is asked about again every week
  (v0.28), as it can be opened to everybody or taken down. A video TubeArchivist's stats count as removed needn't be in the list.
- **How it's kept:** the coordinator reads TubeArchivist's video stats
  (`GET /api/stats/video/`, `active_false.doc_count`) every 15 minutes, and the list again whole
  when that count changes, and once a day whatever it is (one video back and another gone leaves
  the count as it was). A whole read is TubeArchivist's search (`video: active:no`) when that
  holds them all (it answers 30 at most), else every video page by page, or channel by channel
  past TubeArchivist's 10,000-result window. So a video reindexed in TubeArchivist's own pages
  shows here within 15 minutes.
- **`indexed`:** when the list was last read whole, or `null` before the first read (an app then
  keeps its own lookup).
- **`player`:** TubeArchivist's as read, except where the coordinator holds a newer place or mark
  for the video (phase 3); then `watched` and `position` are the coordinator's.
- **`video_removed` event** (kept and numbered, with the feature): a video that came on the list.
  `data`: `{"youtube_id", "title", "channel_id", "channel", "published", "reason", "words"}`, the last two
  (v0.24) as in `unavailable`, so it can be private or for members only. Not sent for videos marked before
  the coordinator's first read, or before the update to 0.31.0. None is sent when one comes off the list.
  (v0.28) One that goes from `members_only` to another reason is told again, as it's unavailable only then:
  `was` is then `members_only`, and `null` the first time. Other changes of reason aren't told.
  It can go to ntfy and UnifiedPush too (not by default).

**Watch Later** (feature `watch_later`):

```
GET /api/watch-later
→ {"playlist_id": "PL…", "name": "Watch Later", "total": 12, "unwatched": 3,
   "checked": "2026-12-15T14:03:00+00:00"}
```

- **Which playlist:** TubeArchivist's custom playlist named "Watch Later" (any case, spaces at
  the ends ignored), as the apps find it; with two, the one named exactly so. With none,
  `playlist_id` and `name` are `null` and both counts 0. Making the playlist stays with the apps;
  the coordinator finds it at its next read.
- **`total`:** the videos of the playlist TubeArchivist has (`GET /api/video/?playlist=`);
  videos in the playlist that aren't downloaded aren't counted, as TubeArchivist doesn't list
  them. **`unwatched`:** those not marked watched (`&watch=unwatched`), so a partly watched one
  counts.
- **`checked`:** when it was last read. A first `GET` before any read reads it then.
- **When it's read:** every minute while an app holds the stream, every 10 minutes otherwise,
  5 seconds after the coordinator writes a watched mark or place to TubeArchivist, and at once
  on `POST /api/watch-later/changed`, which an app sends after it adds a video to the playlist,
  takes one out, or makes the playlist. That answers the new counts, as `GET` does.
- **`watch_later_changed` event** (kept and numbered): whenever the playlist ID or a count
  changes, `data` as the answer above without `checked`.

**Featured channels** (feature `featured_channels`):

```
GET /api/channels/featured?count=6&videos=10&seed=2026-12-15
→ {"channels": [{"channel": {"channel_id": "UC…", "channel_name": "…", …},
                 "videos": [{…}, …]}],
   "seed": "2026-12-15"}
```

- **What's in it:** up to `count` (at most 20) of TubeArchivist's channels, subscribed or not,
  picked at random, each with its newest `videos` (at most 25) by published date. Channels with
  no videos downloaded are passed over.
- **`seed`:** the same seed picks the same channels in the same order (while TubeArchivist's
  channels stay the same), such as the date for one pick a day on every device. Without one, a
  new pick each time.
- **Kept:** TubeArchivist's channel list 6 hours, each channel's newest videos 30 minutes.

**Every channel's downloaded size** (feature `channel_sizes`, v0.10):

```
GET /api/channels/sizes?sort=size&order=desc
→ {"channels": [{"channel_id": "UC…", "name": "…", "media_size": 2800000000, "videos": 4, "duration": 2400.0,
                 "subscribers": 251000, "subscribers_source": "youtube",
                 "youtube": {"videos": 1117, "views": 421312334, "joined": "2013-07-09", "country": "United States",
                             "unavailable": null, "read": "2026-12-27T10:00:00+00:00",
                             "about_read": "2026-12-24T09:12:00+00:00"},
                 "topic_id": null, "pinned": false, "listed": true,
                 "channel": {"channel_id": "UC…", "channel_name": "…", "channel_subscribed": true, …}}],
   "total": {"media_size": 812345678901, "videos": 5321, "duration": 1234567.0},
   "indexed": "2026-12-18T10:00:00+00:00"}
```

- **Every channel TubeArchivist has,** subscribed or not, with what its downloaded videos come to:
  `media_size` in bytes (TubeArchivist's `media_size` of each video, summed), `videos`, and
  `duration` in seconds. A channel with nothing downloaded is listed with 0. `channel` is
  TubeArchivist's own channel object, as `GET /api/channel/` gives it, so apps keep their cards;
  `null` for a channel only its videos name.
- **`newest_download`** (v0.14): when the channel's newest video was downloaded (TubeArchivist's
  `date_downloaded`, seconds since 1970), `null` with nothing downloaded. Set at each whole read,
  and kept fresh between them by the coordinator's minute's look at TubeArchivist's newest
  downloads (a channel that's new to TubeArchivist gets it at the next whole read).
- **`sort`:** `size` (the default), `name`, `videos`, `duration`, (0.14.0) `subscribers` or
  (v0.14) `newest`;
  **`order`:** `desc` (the default) or `asc`. `total` sums them all.
- **`subscribers`** (0.14.0): TubeArchivist's `channel_subs`, the channel's YouTube subscriber
  count as TubeArchivist read it at its last reindex of the channel; `null` for a channel only
  its videos name, which sorts last either way. Since 0.14.0 the coordinator also asks
  TubeArchivist to reindex a channel whose count went from over 10,000 to 0 at a reindex (a
  setting on its page), so a 0 there is seldom YouTube's word.
- **Kept counts** (0.18.0): TubeArchivist's API can't be given a count (`POST /api/channel/<id>/`
  takes only `channel_subscribed` and `channel_overwrites`), so while TubeArchivist says 0 for a
  channel the coordinator once read above 0, `subscribers` is that last count, `subscribers_kept`
  is `true` and `subscribers_as_of` says when the coordinator last read it (its read of
  TubeArchivist's channels, every 15 minutes, so the count is as old as TubeArchivist's reindex
  before it). Otherwise `subscribers_kept` is `false` and `subscribers_as_of` is left out.
  `sort=subscribers` sorts by the count given. `channel.channel_subs` stays TubeArchivist's own,
  so an app shows `subscribers` (and may mark a kept one as old).
- **YouTube's own counts** (v0.20, without a key since v0.21): the feed reader reads every channel's
  page once a day, and `subscribers` is the count it shows (YouTube rounds it down to three
  significant figures), also while TubeArchivist says 0. It's used for 3 days after its read; then,
  and for a channel that shows no count or isn't on YouTube any more, `subscribers` is as described
  above. `subscribers_source` says which: `youtube`, `tubearchivist`, `kept`, or `null` with no
  count. An app needs no change to show the better count.
- **`youtube`** (v0.21, feature `youtube_channels`): what the channel's page on YouTube says, `null`
  until it's first read. `videos` is how many it has on YouTube (against the top `videos`, how many
  TubeArchivist holds) and may be rounded until the first weekly read of the About panel; `views`
  is the total of all its videos; `joined` is a date; `country` is in English. Each may be `null`.
  `unavailable` holds YouTube's words, in English, when it doesn't show the channel, and the rest is
  then from the last time it did. `read` is the last daily read, `about_read` the last read of
  `views`, `joined` and `country`, which is weekly. With the switch on the coordinator's Settings
  page off, these stay as last read.
- **`topic_id`, `pinned`, `listed`** (v0.22, feature `topics`): Topics, below.
- **How it's kept:** TubeArchivist's stats give only the ten biggest channels, so the coordinator
  reads every video page by page (channel by channel past TubeArchivist's 10,000-result window):
  two minutes after it starts, every 6 hours, 10 minutes after TubeArchivist downloads something
  (several downloads read once), and with any whole read of Removed from YouTube. A deleted video
  counts until the next read, which (0.22.0) comes within a few minutes once the coordinator's
  minute's look sees TubeArchivist's total fall. `indexed` is when the last read ended, or `null`
  before the first.

**Every video of a channel** (feature `channel_videos`, v0.17):

```
GET /api/channels/UC…/videos?type=videos
→ {"channel_id": "UC…", "youtube_ids": ["…", "…"], "total": 2, "indexed": "2026-12-22T10:00:00+00:00"}
```

- **Every video TubeArchivist holds for the channel,** newest published first (TubeArchivist's
  `published`; ties by ID), IDs only. A channel the coordinator doesn't know answers an empty
  list, not 404.
- **`type`** (optional): `videos`, `shorts` or `streams`, TubeArchivist's `vid_type`, to match a
  channel's tabs. Left out, every type. Anything else is `400 bad_request`.
- **Kept from the same reads as the channels' sizes** (above), so `indexed` is the same time. A
  download is added within the minute by the coordinator's look at TubeArchivist's newest
  downloads; a deleted video drops out at the whole read that look asks for when TubeArchivist's
  total falls, within a few minutes. So the list can be a little behind: an app adds any video it
  has loaded that's missing, and a video acted on that TubeArchivist no longer has answers 404
  from TubeArchivist, as before.
- **Size:** about 14 bytes per video, so 5,000 videos are about 70 KB.

### Seen videos (v0.12)

A video is seen once its video page has been opened in an app on any device. Playing it or
marking it watched doesn't count (the user's choice). Kept per account, so every device's
badges agree.

```
POST /api/seen  {"youtube_ids": ["dQw4w9WgXcQ"]}
→ {"new": 1}

GET /api/seen/channels
→ {"since": "2026-12-20T15:00:00+00:00", "indexed": "2026-12-20T15:10:00+00:00", "unseen": 4,
   "channels": [{"channel_id": "UC…", "unseen": 3}, {"channel_id": "UC…", "unseen": 1}]}

GET /api/seen?youtube_ids=a,b
→ {"seen": ["a"], "unseen": ["b"]}
```

- **`since`:** set when the feature first starts. Every video downloaded before it counts as seen,
  so the first start marks everything already there as seen. The coordinator's Settings page has
  "Mark everything seen", which sets it to now again and clears the list (a `seen_changed` event
  then carries each channel's new count of 0).
- **`POST /api/seen`:** sent as a video page opens. Up to 500 IDs; safe to send twice, and to send
  later from an offline queue. `new` is how many weren't seen yet. The device comes from the token.
- **`GET /api/seen/channels`:** every channel with unseen videos (none left out but those with 0),
  most first, counted from TubeArchivist's downloads after `since` less the seen ones. `unseen` is
  the total. `indexed` is when TubeArchivist's downloads were last read (`null` before the first
  read): TubeArchivist's first page is looked at every minute (since 0.17.1), so downloads
  TubeArchivist makes by itself count too. Since 0.18.1 a new download is read alone, and the
  downloads are read whole when TubeArchivist's total isn't what the new ones make it (a video
  deleted), at the start and every 6 hours. A new download shows within about a minute, and a
  deleted one drops out within about a minute too.
- **`GET /api/seen?youtube_ids=`** (up to 500): a video is seen if a device opened it, or if it
  isn't a download after `since` (older, or not on the server).
- **`seen_changed` event** (kept and numbered): `data: {"youtube_ids": [...], "device": "Pixel",
  "channels": [{"channel_id": "UC…", "unseen": 2}]}`, when a device opens videos that changed a
  count (with the IDs, at most 200, and the device), and when a read of TubeArchivist changes a
  channel's count (`youtube_ids` empty, `device` `null`). `channels` carries those channels' new
  counts, at most 40; an app that needs more asks `GET /api/seen/channels`. Opening a video that
  was already seen, or isn't a new download, tells nothing.

**Unseen again (v0.13, feature `seen_unmark`):**

```
POST /api/seen/unseen  {"youtube_ids": ["dQw4w9WgXcQ"]}
→ {"changed": 1}
```

- **The videos count as unseen again,** as if no device had opened them, until a device opens their
  page anew (`POST /api/seen`, which then counts them in `new`). Up to 500 IDs; the device comes
  from the token. `changed` counts those that were seen; one already unseen isn't counted.
- **Older videos too:** a video downloaded before `since` is seen by its date alone. Marked unseen,
  it's looked up in TubeArchivist and kept with its channel, counted in `GET /api/seen/channels`
  and answered `unseen` by `GET /api/seen`, until it's opened again, TubeArchivist no longer has
  it (checked at each read), or "Mark everything seen" clears it. A video TubeArchivist doesn't
  have is ignored and not counted. If TubeArchivist can't be reached for that lookup, the answer
  is `502` with code `ta_error`, and the app sends it again later.
- **`seen_changed`** as for opened videos: the IDs, the device and the changed channels' new counts.

### The account (v0.8)

Phase 5: what the apps kept per device that belongs to the account. Each app keeps its own copy
for when the coordinator isn't set up, doesn't list the feature or can't be reached.

**Shared settings** (feature `settings`):

```
GET /api/settings
→ {"settings": {"accent_color": "#336699", "autoplay": true, "jrwi_show_color.7": {"main": "#112233", "accent": null}},
   "updated": {"accent_color": "2026-12-15T10:00:00+00:00", "autoplay": "2026-12-15T11:00:00+00:00",
               "jrwi_show_color.7": "…", "subtitle_language": "2026-12-15T12:00:00+00:00"}}

PATCH /api/settings
{"settings": {"autoplay": false, "subtitle_language": null},
 "updated": {"autoplay": "2026-12-15T11:00:00+00:00"}, "updated_at": "2026-12-15T11:05:00+00:00"}
→ the same as GET, plus "applied": ["subtitle_language"], "kept": ["autoplay"]
```

- **Any key, any JSON value.** Keys are text of 1 to 128 characters; the values are the apps'
  business and aren't checked, so a new shared setting needs no coordinator release. The keys
  and their values are defined in the library (`SharedSettings`). At most 64 KiB in all; a change
  past that is refused whole (`400`).
- **The newest change wins, per key,** by when the device made it: `updated` gives a time per
  key, `updated_at` one for the rest, and without either the change counts as made when it
  arrives. A time later than now counts as now. A change no newer than what's kept (a tie
  included) is `kept` rather than `applied`, so a change sent later from a device that was offline
  doesn't undo a newer one from another.
- **`null` takes a key away.** It leaves `settings` but stays in `updated` with the time it was
  taken away, so an older change sent later doesn't bring it back.
- **Device-only overrides** stay in the apps: a setting the user keeps for one device is neither
  sent nor followed by that app.
- **`settings_changed` event** (kept and numbered): `data: {"keys": [...], "settings": {key:
  value, ...}, "device": "Pixel"}`, the keys a change applied, with their new values (`null` for
  one taken away) and the device whose token sent it.
- **The first time:** whichever device sends first sets the account's values. An app may ask the
  user, on connecting, whether to send its own or take the coordinator's.

**Playlist places** (feature `playlist_sessions`):

```
GET /api/playlist-sessions
→ {"sessions": [{"playlistId": "PL…", "playlistName": "…", "videoId": "…", "updatedAt": 1765800000000,
                 "done": false}]}

PUT /api/playlist-sessions/PL…
{"playlistId": "PL…", "playlistName": "…", "videoId": "…", "updatedAt": 1765800000000, "done": false}
→ {"sessions": [...], "kept": false}
```

- **The library's `TaPlaylistSession`,** with `updatedAt` in milliseconds and `done` for a
  playlist watched to its end. `playlistId` must be the one in the address.
- **The library's rules** (`merge` in `TaPlaylistSessionSync`): of each playlist the newest note
  wins (an older or equal one is `kept: true`, changing nothing); finished ones are dropped
  30 days after their note; 20 at most, newest first. A time later than now counts as now.
- **`playlist_session_changed` event** (kept and numbered): `data: {"session": {...}, "device":
  "Pixel"}`, once per note that changed what's kept. `device` is `Jellyfin` for a note read from
  Jellyfin's copy (below).
- **The video to carry on with (v0.18, feature `playlist_session_videos`):** with `video=1`,
  each session not yet `done` gains:
  - **`video`:** TubeArchivist's own video object (as `video=1` on `/api/continue` gives it, with
    the coordinator's place and watched mark laid over its `player`): the session's `videoId`
    while it isn't watched, else the next downloaded entry after it in the playlist's order (as
    TubeArchivist lists `playlist_entries`). `null` when there's none left, so the playlist is
    done.
  - **`number`** and **`count`:** that video's place among the playlist's downloaded entries,
    counted from 1 (`null` with no `video`, or when the session's video isn't among them), and
    how many downloaded entries there are.
  - **`playlist`:** `{"name", "channel_name"}`, TubeArchivist's `playlist_name` and
    `playlist_channel`.
  - **A playlist TubeArchivist no longer has:** `video`, `number`, `count` and `playlist` all
    `null`.
  - **Left as it is,** without these fields: a `done` session, and one whose playlist or video
    TubeArchivist couldn't be asked about just then, so an app asks TubeArchivist for it as now.
  - **Cost:** the playlists are asked of TubeArchivist four at once, and the videos as for
    `/api/continue`; each answer is kept 3 minutes.
- **Jellyfin's copy:** the apps kept these in the Jellyfin user's display preferences
  (`/DisplayPreferences/tubedroid?client=tubedroid`, `CustomPrefs.playlistSessions`). The
  coordinator reads that copy as soon as it's signed in to Jellyfin and merges it in, so no place
  is lost on the move. Until both apps use this list, it keeps Jellyfin's copy in step too (a
  switch on its Settings page, on unless turned off): read every 10 minutes and a few seconds
  after a `PUT`, merged in, and written back when Jellyfin's copy is behind, keeping the other
  custom prefs there. An app that still uses only Jellyfin's copy is then in step within
  10 minutes.

**Server addresses** (feature `server_addresses`):

```
GET /api/servers
→ {"tubearchivist": {"url": "http://192.168.1.10:8000"}, "archiver": null, "jellyfin": {"url": "…"}}
```

- **Where the apps reach each server,** for a device that has just connected to the coordinator
  to fill in the servers it hasn't set up; the user then enters each token or signs in as
  before. `null` for a server without one. Never a token.
- **Where they come from:** the addresses entered on the coordinator's Settings page (Account),
  each empty until set. Without one, TubeArchivist's is `TA_PUBLIC_URL`, and the archiver's and
  Jellyfin's are the addresses the coordinator itself uses, but only when they have a dotted
  name or an IP address that isn't loopback, as a bare name such as a Docker service's works
  only inside Docker.

### Downloads across devices (v0.9)

Phase 6. Each device says what it has downloaded; the coordinator tells the devices holding a copy
that changed on the archiver, and answers where else something is downloaded.

**What a device holds** (feature `holdings`):

```
PUT /api/holdings
{"jrwi": [{"item_id": 300, "post_id": 300, "kind": "video"}, {"item_id": 300, "post_id": 298, "kind": "audio"}],
 "youtube_ids": ["JRWI136ytAA"], "jellyfin_ids": ["8f2c…"]}
→ the same, as kept, with "updated": "2026-12-17T10:00:00+00:00"
```

- **The whole list, replacing the last:** `jrwi` is the archiver's own downloads (archived videos
  and audio: the item, the post, `video` or `audio`); `youtube_ids` the TubeArchivist videos held,
  through TubeArchivist or their Jellyfin copy; `jellyfin_ids` Jellyfin's own movies and episodes
  (written with or without dashes). At most 20,000 entries. Send it at start and a few seconds
  after a download is added or deleted. `GET /api/holdings` gives it back, for checking.
- **A device's list is the coordinator's only guide:** a device that never sent one gets none of
  the events below and keeps finding out for itself.
- **On the Devices page:** how many of each every device holds, and when it last sent its list.

**Word for the devices holding a copy that changed**, from the archiver's events (read every
20 seconds, phase 1):

- **`held_video_handed_over`:** the archiver deleted an archived video because TubeArchivist has
  it from YouTube (its `video_handed_over`). Made for each device whose list holds that item as
  `kind: video`. `data: {"item_id": 300, "post_id": 300, "youtube_id": "JRWI136ytAA", "title":
  "…", "archiver_event": 4521}`: the item, the members-only post handed over, and TubeArchivist's
  video to swap to (`null` only if the coordinator couldn't tell).
- **`held_transcript_changed`:** an episode's transcript or its timing changed (the archiver's
  `transcript_changed`). Made for each device holding the item, video or audio. Changes within a
  minute go as one event per device: `data: {"item_ids": [300, 301], "items": [{"item_id": 300,
  "why": "timed", "aligned": true}, {"item_id": 301, "why": "read"}]}`, at most 50 items an
  event (more make more events), so each fits UnifiedPush's 4 KB. `why` and `aligned` are the
  archiver's, when it gave them.
- **Kept and numbered** like other events, for that device alone (above), so a device that was
  off gets them from `GET /api/events?after=` when it comes back. Both types can be chosen for
  UnifiedPush (`PUT /api/push`, `types`); neither is pushed unless chosen.

**Where else it's downloaded:**

```
GET /api/holdings/others?youtube_id=JRWI136ytAA&jrwi_item=300
→ {"holdings": [{"for": {"youtube_id": "JRWI136ytAA"}, "devices": []},
                {"for": {"jrwi_item": 300},
                 "devices": [{"device": "Desktop", "kinds": ["audio", "video"], "updated": "2026-12-17T09:58:00+00:00"}]}]}
POST /api/holdings/others  {"youtube_ids": [...], "jellyfin_ids": [...], "jrwi_items": [...]}
```

- **One answer per thing asked,** in order (YouTube IDs, then Jellyfin IDs, then JRWI items; up to
  200): every other device holding it, not the one asking and not one whose token was taken back.
  `kinds` says which of a JRWI item's versions (empty for the others); `updated` is when that
  device last sent its list, so an app can say how sure it is.
- **No event:** apps ask when a page opens.

### Playlists (v0.19)

TubeArchivist's playlists, YouTube's (`regular`) and its own (`custom`), so the apps don't work
out what's in one, or how to change one, themselves.

**A playlist and its videos** (feature `playlists`):

```
GET /api/playlists/PL…
→ {"playlist": {"playlist_id": "PL…", "playlist_name": "…", "playlist_type": "regular",
                "playlist_entries": [{"youtube_id": "…", "title": "…", "idx": 0, "downloaded": true}, …], …},
   "videos": [{"youtube_id": "…", "title": "…", "published": "…", "date_downloaded": 1766400000,
               "vid_thumb_url": "/cache/videos/…", "vid_type": "videos", "active": true,
               "vid_last_refresh": …, "channel": {"channel_id": "UC…", "channel_name": "…"},
               "player": {…}, "stats": {…}}, …]}
```

- **`playlist`** is TubeArchivist's own object, asked of it on every call (one request), so the
  order is always TubeArchivist's.
- **`videos`:** the downloaded entries, in that order, each as TubeArchivist's video object with
  only the fields shown (no `description`, `streams`, `subtitles`, `sponsorblock` or `tags`), and
  the coordinator's place and watched mark laid over `player`. The video objects are kept an
  hour: a few missing ones are asked one by one, more are read page by page from
  `GET /api/video/?playlist=`. One TubeArchivist doesn't give comes with `youtube_id` and
  `title` alone.
- **`404`** with code `not_found` when TubeArchivist hasn't the playlist; **`502`** with
  `ta_error` when it can't be asked, so an app shows what it kept.

**Every playlist:** `GET /api/playlists?type=regular|custom` (left out: both) →
`{"playlists": [...]}`, TubeArchivist's objects with `entry_count` and `downloaded_count` added.
Custom ones keep their `playlist_entries` (an app's "Save to playlist" ticks the ones a video is
in); regular ones leave them out. Kept a minute, and read again after any change below.

**Changing TubeArchivist's own playlists** (feature `playlist_edits`). TubeArchivist can only
append a video, take one out, and move one to the top or the bottom, so the coordinator does the
rest with those, in as few moves as it can: putting one video in place costs one move more than
the number of videos between its new place and the nearer end of the playlist. Only `custom` playlists: a `regular` one answers `400`
with code `not_custom`.

| Call | Body | What it does |
|---|---|---|
| `POST /api/playlists` | `{"name", "youtube_ids"}` | A new playlist with those videos in that order (`youtube_ids` may be left out). Copying a playlist is this too. |
| `POST /api/playlists/<id>/add` | `{"youtube_ids", "after"}` | Adds those not in yet: at the end with `after` left out, at the top with `null`, else right after that video. One already in stays where it is. |
| `POST /api/playlists/<id>/remove` | `{"youtube_ids"}` or `{"watched": true}` | Takes them out, or every downloaded one the coordinator holds as watched. |
| `POST /api/playlists/<id>/move` | `{"youtube_id", "after"}` | Moves it to right after `after`, or to the top for `null`. |
| `POST /api/playlists/<id>/rename` | `{"name"}` | A rename (below). |
| `DELETE /api/playlists/<id>` | | Deletes the playlist. Its videos stay. |

- **The answer:** `200` with `{"playlist": {…}, "complete": true, "error": null}`, the playlist as
  TubeArchivist has it afterwards. When only part went through (TubeArchivist stopped answering
  halfway), `complete` is `false` and `error` says what. `add` and `make` also give `not_added`
  (videos TubeArchivist hasn't got); `remove` gives `removed`; `rename` gives `old_id`; `DELETE`
  gives `{"playlist": null, "deleted": "<id>"}`.
- **Refused before anything changes:** `400` with `bad_request` (a name of 1 to 200 characters;
  1 to 2,000 YouTube IDs; `after` a video in the playlist), `400` with `not_custom`, `404`, or
  `502` with `ta_error`.
- **One change at a time per playlist:** a second waits for the first. A change carries on when the app
  goes away. The call waits up to 20 seconds; one still running then answers
  `202 {"pending": true, "playlist_id": "<id>"}` (`null` for a new one), and `playlist_changed`
  tells when it's done.
- **A rename:** TubeArchivist can't rename a custom playlist, so the coordinator makes a new one
  with that name, adds every video in order, checks that they're all there in that order, and
  only then deletes the old one. **The ID changes** (`playlist.playlist_id`, and `old_id`). The
  playlist's place (`/api/playlist-sessions`) goes to the new ID, the old note marked `done`, with
  `playlist_session_changed` for both. If anything fails before the check, the old playlist stays
  and `complete` is `false` (a part-made new one may be left, named in `error`). Watch Later isn't
  renamed, and no playlist is renamed to it, as both apps and the coordinator find it by name:
  `400`.
- **Watch Later's counts** are read again at once after any change to it, so
  `watch_later_changed` follows without a call from the app.

**`playlist_changed` event** (kept and numbered): `data: {"playlist_id", "what", "new_id",
"device", "complete", "error"}`, one per change, however many videos it moved. `what` is `made`,
`changed`, `renamed` (with `new_id`; `null` when the rename didn't happen) or `deleted`.

**`POST /api/playlists/<id>/changed`:** an app that changed a playlist in TubeArchivist itself
says so: `playlist_changed` with `what` `changed` goes out, and the answer is `{"playlist": {…}}`.

**Not here:** the play queue (each device's own), sorting a playlist (worked out on the device),
shuffle and loop (the players').

### Topics (v0.22)

Where videos from channels the user doesn't follow are sorted, so one tutorial doesn't add a whole
channel to the apps' list. Feature `topics`, listed while the coordinator has a TubeArchivist token.
The coordinator's own: nothing in TubeArchivist changes, and its nightly copy has them.

**How it works:**

1. **A topic** has an ID that never changes, a name, and a place in the user's order.
2. **A channel or a single video can be put in a topic,** each in one at most. A channel brings all
   its videos, later downloads included. A video's own topic goes before its channel's.
3. **A channel is `listed`** (on the apps' Channels tab) when it's subscribed to in TubeArchivist,
   or pinned, or isn't in a topic and has at least `channel_videos` videos downloaded (5 to start with).
4. **Unsorted** is every video with no topic, its own or its channel's, whose channel isn't
   `listed`. So each video is under a listed channel, in a topic or in Unsorted.
5. **A subscribed or pinned channel can be in a topic too,** and shows in both places.

**Reading:**

```
GET /api/topics
→ {"topics": [{"id": "t_8f3k0a91c2", "name": "Woodworking", "videos": 14, "unseen": 2, "channels": 1,
               "newest_download": 1798380000, "thumbs": ["/cache/videos/…", "…", "…", "…"]}],
   "unsorted": {"id": "unsorted", "videos": 31, "unseen": 4, "newest_download": 1798390000, "thumbs": ["…"]},
   "rule": {"channel_videos": 5}, "indexed": "2026-12-27T18:00:00+00:00"}
```

- **In the user's order,** an empty topic with 0. `videos` counts all of a topic's videos,
  `channels` the channels put in it whole, `unseen` as `GET /api/seen/channels` counts. `thumbs`
  are the `vid_thumb_url` of its newest four downloads.
- **`indexed`:** when TubeArchivist's videos were last read whole. `null` in the first two minutes
  or so of a coordinator that hasn't yet (and after the update to 0.27.0): the lists may then be
  short, or out of order. New downloads count within a minute, deleted ones drop out within a few.
- **`GET /api/topics/<id>`** (`unsorted` too): `{"topic": {…}, "placed": [{"channel_id", "name",
  "videos"}]}`, the topic as above and the channels put in it whole, by name.
- **`GET /api/topics/<id>/videos?page=1&size=25&sort=downloaded&order=desc`** (`unsorted` too) →
  `{"videos": [{…}], "page", "size", "total", "indexed"}`. TubeArchivist's own objects with the
  fields `GET /api/playlists/<id>` gives, and the coordinator's place and mark over `player`.
  - **`topic_by`** on each: `video` when it was put there itself, `channel` when its channel was,
    `null` in Unsorted.
  - **`sort`** is `downloaded` or `published`, `order` `desc` or `asc`; `size` up to 100.
  - **A video deleted a moment ago is left out,** so a page can be a little shorter than `size`: go
    by `total`. `502 ta_error` when TubeArchivist can't be asked.
  - **`only=ids`** → `{"youtube_ids": […], "total", "indexed"}`, all of them, in the same order.
- **`GET /api/topics/of?youtube_ids=a,b&channel_ids=UC…`** (500 together) → `{"videos":
  [{"youtube_id", "topic_id", "topic_by"}], "channels": [{"channel_id", "topic_id", "pinned",
  "listed"}]}`, in the order asked. `topic_id` is `null` with no topic.
- **`GET /api/channels/sizes`** has `topic_id`, `pinned` and `listed` on each channel.

**Changing:**

| Call | Body | Answer |
|---|---|---|
| `POST /api/topics` | `{"name"}` | `{"topic"}`: a new topic, last in the order. |
| `PATCH /api/topics/<id>` | `{"name", "after"}` | `{"topic"}`: renamed, or moved to right after the topic `after` (`null` for the top). Either or both. |
| `DELETE /api/topics/<id>` | | `{"topic": null, "deleted": "<id>"}`. What was in it goes where the rules put it. No video is deleted. |
| `POST /api/topics/place` | `{"topic_id", "youtube_ids", "channel_ids"}` | `{"topic", "changed", "not_taken"}`: these put in the topic, out of the one they were in. `null` for `topic_id` takes their own place away (`topic` is then `null`). |
| `PUT /api/topics/pins/<channel ID>` | `{"pinned": true}` | `{"channel_id", "topic_id", "pinned", "listed"}` |
| `PUT /api/topics/rule` | `{"channel_videos": 5}` | `{"rule": {"channel_videos": 5}}`: from how many videos a channel is listed by itself, 1 or more. `null` for never. |

- **Names** are 1 to 100 characters, runs of spaces made one. `409 name_taken` for a name another
  topic has, whatever the capitals, and for "Unsorted". At most 200 topics (`400 too_many`).
  `404 not_found` for a topic that's gone.
- **`place`** takes 1 to 500 together and is safe to send twice (`changed` is then 0). `not_taken`
  has what isn't a YouTube video's or channel's ID.
- **A video TubeArchivist doesn't have yet can be placed;** it counts once it's downloaded (its place
  is kept a year). A deleted video keeps its place for 30 days. A channel's place and pin stay for good.

**Suggestions** (feature `topic_suggestions`): each video in Unsorted has `suggested`, `{"topic_id",
"name"}` or `null`. It's the topic most of the channel's other videos were put in; else the topic
with the most videos of the same YouTube category (TubeArchivist's `category`); else the category's own
name, with `topic_id` `null` when no topic is named so. Nothing is placed by itself.

**The event `topics_changed`** (kept and numbered): `{"what", "topic_ids", "youtube_ids",
"channel_ids", "device"}`, one for a change of many.

- **`what`:** `made`, `changed` (name or order), `deleted`, `placed`, `pinned` or `rule`, with the
  device; and `videos`, with `device` `null`, when a download, a deletion, a subscription or a seen
  mark changed a topic's videos or counts, a few seconds after it's known.
- **`topic_ids`** has every topic whose videos or counts changed, `unsorted` among them.
  **`channel_ids`** also has every channel whose `listed` changed, so an open Channels tab knows to
  read itself again. At most 200 of `youtube_ids` and of `channel_ids`; both can be empty for what
  changed while the coordinator was restarting.

**Subscriptions** (feature `channels_changed`): `listed` follows TubeArchivist's channels, read every
15 minutes. An app that subscribes or unsubscribes in TubeArchivist sends `POST /api/channels/changed`
afterwards; the coordinator reads the channels now and answers `{"read": true}` (`502 ta_error`).
TubeArchivist adds a channel subscribed to by its link in the background, so for a new one send it
once the channel is there.

### Search (v0.23)

Channels' and playlists' names and videos' titles, forgiving typos. Feature `search`, listed while the
coordinator has a TubeArchivist token.

```
GET /api/search?q=harbor&channels=10&playlists=10&videos=30&videos_page=1
→ {"q": "harbor",
   "channels": [{"channel_id": "UC…", "name": "Harbour Workshop", "videos": 214, "channel": {…}, …, "near": true}],
   "playlists": [{"playlist": {…}, "near": true}],
   "videos": [{"youtube_id": "…", "title": "…", …, "near": true}],
   "total": {"channels": 1, "playlists": 1, "videos": 37},
   "exact": {"channels": 0, "playlists": 0, "videos": 0},
   "indexed": "2026-12-27T18:00:00+00:00"}
```

- **Each kind has its own limit,** 0 to 100, 0 leaving it out (its `total` is then 0). `videos_page`
  gives more videos.
- **What comes back:** a channel as in `GET /api/channels/sizes` (with `videos` counted just now), a
  playlist as in `GET /api/playlists`, a video as in `GET /api/topics/<id>/videos` without `topic_by`.
- **`near`** is `true` for what was only found by forgiving a typo; `exact` counts the others.
- **`indexed`:** when TubeArchivist's videos were last read whole; `null` until that has kept their
  titles once (a few minutes after the update to 0.28.0). Go on asking TubeArchivist until then.
- **Nothing to search for** in `q` (empty, or no letters or figures): empty lists.
- **Fresh:** a new download is found within about a minute, a deleted one drops out within a few. A
  title changed by a reindex waits for the next whole read (6 hours at most). Playlists are read again
  in the background when the last read is over a minute old, so a new one shows a few letters later.
- **Quick:** nothing is asked of TubeArchivist while the app waits. With 5,000 made-up titles an
  answer took under 10 ms, with 30,000 about 50 ms.
- **`q` isn't kept,** nor written to the log.

**What matches.** The library's own matching (offline, or without a coordinator) follows the same rules.
`tests/test_search.py` has a table of examples.

1. **Before comparing,** in what's typed and in the names: small letters; accents off; `ø ł đ ð þ æ œ ı`
   as `o l d d th ae oe i`; letters in other shapes (𝐁𝐨𝐥𝐝, ＡＢＣ) as plain ones; apostrophes dropped;
   everything else that isn't a letter or a figure as a space. The first 200 characters and 12 words of
   `q` count.
2. **Every word typed has to be** a word of the name, the beginning of one, or nearly one (`near`), in
   any order.
3. **Nearly:** a letter wrong, missing or too many, or two neighbours swapped, is one typo. A word of
   1 to 3 letters as typed forgives none, of 4 to 7 one, of 8 or more two. The last word may also be nearly
   the beginning of a longer one. A word with a figure in it is never matched nearly, on either side.
4. **Two neighbouring words count as one word too,** typed or in a name, and so do all the words typed,
   and all of a channel's or playlist's name. What's glued together from the words typed may be
   nearly one word of the name ("wrok shop" for Workshop), but not nearly two glued together: that would
   forgive more than the words do by themselves ("harbuo workshop" has two typos in six letters, and
   isn't Harbour Workshop).
5. **Text written without spaces** (Japanese, Chinese, Thai, Lao, Khmer, Burmese): what's typed has to be
   in it as it is.
6. **For a video,** words may be in its channel's name instead, with at least one in the title.
7. **The order:** fewest typos first (none before any), then fewest beginnings that aren't whole words,
   then the words next to each other as typed. After that, videos by newest download, channels by how
   many videos they have here, playlists by how many of theirs are downloaded.

### Segments marked by hand (v0.27)

Parts of a TubeArchivist video the user marked in an app, to skip as SponsorBlock's are. Feature
`segments`. TubeArchivist can't take them: its own come from sponsor.ajay.app alone and are read anew at
every reindex. So they're the coordinator's, and an app reads both. Nothing is sent to SponsorBlock.

```
GET /api/segments/<youtube_id>
→ {"youtube_id": "…", "segments": [{"id": "1b4e28ba-…", "start": 252.0, "end": 311.5, "category": "sponsor",
                                    "device": "Pixel", "changed": "2026-12-29T16:30:00+00:00"}]}

GET /api/segments?youtube_ids=a,b
→ {"videos": [{"youtube_id": "…", "segments": […]}]}

PUT /api/segments/<youtube_id>/<id>      {"start": 252.0, "end": 311.5, "category": "sponsor"}   → the segment
DELETE /api/segments/<youtube_id>/<id>   → {"deleted": true}
```

- **The app makes the `id`** (a UUID; letters, figures, `-` and `_`, up to 64), so one sent twice is one
  segment. A `PUT` for one that's there changes it; the same again changes nothing and tells no one.
- **The last to arrive counts.** There's no time in a `PUT`, so one kept offline and sent later goes over a
  change made since, and brings back a segment deleted since.
- **By start,** the earliest first. A video without any answers an empty list; asked about many (up to 100),
  those without any are left out.
- **`category`:** `sponsor`, `selfpromo`, `interaction`, `intro`, `outro`, `preview`, `filler` or
  `music_offtopic`.
- **`start` and `end`** are seconds in TubeArchivist's file, kept to the millisecond: `start` 0 or more, `end`
  at least a second later. They aren't checked against the video's length, and segments may overlap.
- **Refused for good:** `400 bad_request`, and `409 too_many` for a new one past 100 in a video. `DELETE` of one
  that's gone: `404 not_found`.
- **`segments_changed` event** (kept and numbered): `{"youtube_id", "device"}`, for each one made, changed or
  deleted.
- **How long:** until 30 days after TubeArchivist's video is deleted. For a video TubeArchivist never got, a
  year after the last change. No event tells of that. They're in the coordinator's nightly copy.

### The apps' own configurations (v0.23)

Each app can keep its whole configuration on the coordinator, as plain files in its data folder, so
whatever backs that folder up has them too. Feature `client_configs`. The coordinator doesn't look at
what's in one, apart from tokens.

| Call | What it does |
|---|---|
| `PUT /api/client-configs` | This device's: `{"app", "app_version", "format", "made", "config"}` → `{"id", "saved": true}`, or `"saved": false` when it's the same as the last. |
| `GET /api/client-configs` | Every one kept, of every device, newest first: `{"configs": [{"id", "device", "device_id", "this_device", "app", "app_version", "format", "made", "saved", "checked", "bytes"}]}`. |
| `GET /api/client-configs/<id>` | One, whole: the file's fields, with `id` and `this_device`. |

- **The file:** `client-configs/<device>-<device id>/<app>-<date and time>.json`, such as
  `client-configs/pixel-9-7/tubedroid-20261227T180412Z.json`: `{"device", "device_id", "app",
  "app_version", "format", "made", "saved", "config"}`, indented. Written whole under another name and
  then renamed, and never changed after that. Folders are `700`, files `600`.
- **`app`** is small letters, figures and `-`, up to 32. **`config`** is an object of at most 1 MiB
  (`400 too_large`). `app_version` (text), `format` (a whole number, the app's own) and `made` (a time) may
  be left out; `made` is then the time of saving.
- **The same** goes by `config` alone, whatever the order of its keys. Only `checked` moves then: when
  the app last sent it.
- **Kept:** the newest 10 for each app on each device (a setting on the coordinator's page,
  `CLIENT_CONFIG_KEEP`). A device whose token is taken back keeps its files; the Devices page has a
  link to each app's newest and a button to delete a device's.
- **The folder is the list:** put back from a backup, everything is there again. `checked` then says the
  same as `saved` until the app sends it again.
- **No tokens or passwords:** `400 has_secret`, with where it is (never what), for any text that isn't
  empty under a key with `token`, `password`, `passwd`, `secret` or `api_key` in its name (capitals and
  signs don't matter, so `apiKey` too), also in a list or an object under it; for a password in an
  address (`http://name:password@…`); and for one of the coordinator's own tokens anywhere.
- **`503 cant_save`** when the data folder can't be written to.

### TubeArchivist's VPN (v0.16)

TubeArchivist runs behind gluetun, whose control server can stop and start the VPN; gluetun then
picks a server at random from what its own settings allow (it can't be given one). The coordinator
uses that (feature `vpn_switch`, listed while gluetun's address and API key are set on its Settings
page).

```
GET /api/vpn
→ {"status": "running", "address": {"public_ip": "203.0.113.2", "country": "…", "city": "…"},
   "switching": false, "error": null, "attempts": 2,
   "spell": {"started": 1766400000.0, "last_block": …, "used": 1, "last_switch": …} | null,
   "last": {"at": "2026-12-22T10:00:00+00:00", "why": "bot detection", "by": "automatic, 1 of 2",
            "from": {"public_ip": "203.0.113.1", …}, "to": {"public_ip": "203.0.113.2", …},
            "tries": 1, "seconds": 9.4, "same_address": false} | null}

POST /api/vpn/switch
→ 202 {"started": true}            (409 with code "busy" while one is under way)
```

- **A switch:** the VPN is stopped and started again, and the coordinator waits (up to 90 seconds)
  for it to run on an address. If it comes back on the same address it tries again, three times at
  most. Then it starts TubeArchivist's download queue again (and the subscription rescan, if bot
  detection had stopped that), with any downloads that failed with 403 moved to the front.
- **By itself:** when YouTube's bot detection stops a TubeArchivist task (the `ta_blocked` event),
  or a download fails with HTTP 403 (TubeArchivist's message on the queue item, looked at every
  2 minutes), at most `attempts` switches (a setting on the coordinator's page, 2 unless changed,
  0 for never) for one spell of blocks. A spell ends when TubeArchivist downloads something after a
  switch, or after 6 hours without a block. Blocks within 3 minutes of a switch count as the same.
  `spell` shows the current one.
- **`vpn_server_changed` event** (kept and numbered): `data: {"why", "by", "from", "to",
  "same_address"}`, as in `last`. `why` is `bot detection`, `HTTP 403` or `asked`; `by` is
  `automatic, N of M`, the device's name, or `the web page`. It can go to ntfy and UnifiedPush
  (not by default).
- **During a switch** TubeArchivist's own pages and API stay reachable; only its way out to the
  internet drops for a few seconds, so a download running then can fail and is tried again.
- **The feed reader's VPN (v0.26)** is another gluetun, with settings of its own on the Settings page
  (Turned away by YouTube, above). `GET /api/vpn` and `POST /api/vpn/switch` are only about
  TubeArchivist's. Its new servers are told of as **`feeds_vpn_changed`** (kept and numbered), with the
  same `data` as `vpn_server_changed`; `why` can also be `HTTP 429`.

## Notifications

Not part of the API: the coordinator can also send chosen event types to an ntfy topic (its
Settings page), so the phone hears of them while no app runs. Apps that show their own
notifications from the stream should leave the types ntfy sends to ntfy, or the user gets two.

## Not in v0.9

Every phase of the plan is in. Anything further comes behind a feature name of its own.
