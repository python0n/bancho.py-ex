# bancho.py-ex - taksiegra

![GitHub last commit](https://img.shields.io/github/last-commit/python0n/bancho.py-ex/dev?label=Last%20commit&color=1783a3)
![GitHub License](https://img.shields.io/github/license/python0n/bancho.py-ex?label=License&color=1783a3)
![Based on](https://img.shields.io/badge/based%20on-osu--NoLimits%2Fbancho.py--ex-1783a3)
![Base](https://img.shields.io/badge/base-osuAkatsuki%2Fbancho.py-1783a3)

osu! server behind [taksiegra](https://osu.taksiegra.ovh). It is based on
[bancho.py-ex](https://github.com/osu-NoLimits/bancho.py-ex) by osu!NoLimits, which itself is built on
[bancho.py](https://github.com/osuAkatsuki/bancho.py) by cmyui and the osu!Akatsuki team.
It started as a fork and is now developed on its own.

Installation works like in the original, so use the [original wiki](https://osu-nolimits.github.io/wiki/).
This page lists what we changed. The version in `pyproject.toml` (5.x) is the one shown in our
changelog.

## From bancho.py-ex

- Redis pubsub for ranking maps, restricting, wiping, alerts, donator status and privileges
  ([docs](https://github.com/osu-NoLimits/bancho.py-ex/wiki/Pubsubs)).
- Internal API on `localhost:10000`.
- Optional: pp cap autoban, IRC server, Prometheus metrics, webhook for first places, osu! 2016 client.
- Server name and Discord invite set in `.env`.
- Beatmap submission from the osu! editor (BSS), `.osz` built on demand at `/d/<set_id>`.
- pp stored as `DECIMAL(16,3)` and absurd scores blocked before they are saved.

## What we added

### Beatmap submission (BSS)
- Every uploaded set has an owner (`bss_sets` table). Only the owner can update a set, only inside
  the BSS id range, and restricted players cannot upload at all.
- File type allow list and size limits for the `.osz` contents; storyboard subfolders are kept.
- A ranked set that gets updated goes back to Pending.
- Uploads are unpacked by [osz2-service](https://github.com/python0n/osz2-service), which is reached over the
  Docker network only (no public port). Star rating and max combo are counted the same way as pp.
- After an update the leaderboard of the right difficulty is used, not always the first one.

### Scores and pp
- Ranked score comes from the highest score on every Ranked, Approved and Loved map, like on the
  official server; grade counts are recalculated the same way.
- A score, its stats and its replay are saved together, so a crash in the middle leaves neither half
  a score nor a lost replay. A passed score without a replay is not accepted.
- The global and country rankings repair themselves if they ever drift from the scores.
- No duplicated pp: the best score is chosen and saved inside one transaction.
- Failed scores and best-by-score scores are saved instead of dropped.
- One leaderboard row per player.
- In score based modes the #1, placements, personal bests and #1 announcements go by the highest
  score; Relax and Autopilot go by pp. Beating your own #1 is not announced.
- Pinned scores (`scores.pinned`, `scores.pin_order`).
- Score submission checks the password before looking the map up, decrypts the score off the event
  loop and is limited per address. `getbeatmapinfo` checks at most 2000 maps per request and asks
  the osu!api about at most 50 of them.
- Achievement conditions from the database are checked against a small allow list (score fields,
  `mode_vn`, numbers, comparisons) instead of being passed to `eval`.
- Replays uploaded on the website and accepted by an admin are saved through `POST /v1/approve_replay`
  (website only, `X-Internal-Key`) with the same rules as scores from the game, stats and rank included.

### Multiplayer
- A match never hangs: leaving or losing connection while loading, skipping or playing finishes
  that step for everyone else.
- Match results are saved from the score frames the client sends, like official bancho, with
  accuracy and grade calculated the osu-web way, mods (ScoreV2 included) and the pass state.
- Results in the match chat are sorted by the win condition; the history link points to the
  match page on the website.
- `!mp` commands follow the osu! wiki. Rooms made with `!mp make` close after 30 minutes
  without players. Locking a taken slot and `!mp kick` really remove the player.
- Match history in `mp_match_games`, `mp_match_scores` and `mp_match_events`; the match chat in
  `mp_match_chat`, with `!mp password` masked, visible only to staff.
- Matches can be hidden by staff.
- Matches started as private are shown on the website only to staff and those who played in them.
- Players of lazer can join the same matches (`app/usecases/lazer_multi.py`), except Tag and win conditions
  other than score.
- Lazer and stable (or the website chat) can be open at once on one account: logging in to one does not end what
  the player is doing in the other (`app/usecases/lazer_sessions.py`).
- Tournament client: login next to a normal game, `TOURNAMENT` and `TOURNEY_MANAGER` privileges, scores for
  spectators, and players can be swapped between its windows during a map.

### IRC
- The same rules as in the game: silence, read only channels, blocked private messages,
  2000 character limit; messages to offline players go to their mailbox.
- Meant to sit behind a TLS proxy (e.g. nginx `stream` with `proxy_protocol`); the PROXY header is
  trusted only from the container's gateway (the host), not from other containers.
- Message flood limit, a time limit before logging in, and failed logins counted per connection.
- Private messages between IRC users and from the game to IRC users work, so do joining and
  leaving channels.

### Website chat
- `/ws/chat`: the IRC protocol over a WebSocket, used by the chat page of our Shiina. The connection is
  a normal client of the IRC server, so channels, PMs, mail, silences, blocks and `!mp` work the same.
  The website logs the player in with a one-time ticket in Redis (`chat:ticket:<ticket>`), never with
  the IRC key. Needs the `websockets` package, installed by the Dockerfile.
- Private messages from the game, IRC and the website are kept in `mail` (PM history); the last 100
  messages of public channels are kept in Redis for 7 days (`chat:history:<channel>`).
- Logging into the game while only IRC or the website chat is open takes that session over instead of
  failing with "User already logged in"; closing the game keeps the chat connected.
- Messages to offline players really go to their mailbox (offline players were seen as online before).

### Notifications
- `notifications` table read by the bell on our Shiina. Bancho adds: replay from the website accepted,
  someone took your #1 on a map, a map of your BSS set changed status (rank, love, unrank) by someone
  else. Shiina adds the rest itself.

### Accounts and moderation
- Restricted players are hidden from other players in the public `/v1` API. The website sends
  `X-Internal-Key` (`INTERNAL_API_KEY` in `.env`) to see them for staff.
- A wrong password no longer logs out an idle session of the same account.
- Wrong password limit per account and address (the game login and `/web/` are counted separately),
  bcrypt runs off the event loop; no plaintext password cache.
- Clan changes made on the website reach the game at once (`clan_change` pubsub).
- A password change on the website ends every session of the account: game client, IRC and website
  chat (`password_changed` pubsub).
- Staff accounts and staff privileges can only be changed by a developer; bancho checks it too,
  using the admin id sent with the pubsub message.
- Supporter lasts at most a year and the expiry job keeps running after errors.
- `!server` is for staff only.
- Map statuses from the panel are limited to Pending, Ranked, Approved, Qualified and Loved;
  `!map approve` and `!map qualify` added.
- The player's country comes from proxy headers (`X-Country-Code`, `X-Latitude`, `X-Longitude`, e.g.
  nginx with a local GeoIP database). The ip-api.com lookup over plain HTTP is only a fallback and
  can be turned off; without any location the login still works with the saved country.

### Lazer gateway
- `/v1/lazer/*`: endpoints for [tsg-lazer](https://github.com/python0n/tsg-lazer), the server our lazer client talks to.
  Accounts, scores, maps, friends, blocks, clans, comments and medals stay in one place, the gateway has no copy
  of them. Needs `X-Lazer-Key` and answers 404 to anything that came through the proxy (`X-Forwarded-For`).
- A score from lazer is saved like one from stable (best score rules, stats, ranks, medals, #1s), and what only
  lazer has is kept in `lazer_scores`. Custom speeds of DT, NC, HT and DC are used for pp.
- Status `4` for scores with mods that don't count: kept, without pp and never picked as a best score.
- Modes 12-18 for plays with the cheats of our client: own rankings and stats, no medals, hidden in the
  public API. Their #1s are announced only through Redis (`ex:announce`), not in the chat of the game.
- Players of lazer are on the same list of online players: stable, the website and the Discord bot see them.
- Requests of the gateway have limits of their own (all lazer players come from one address), and scores and logins are
  never refused because of them.
- `lazer_map_tags`, `lazer_reports`, `lazer_errors`: tags of maps, reports and errors sent by the client.

### Training center and TSG!tilt
- `app/usecases/training.py`: numbers counted by TSG Lazer from the replays on a player's computer, kept for the
  training center of the website. The replays themselves are never sent.
- `app/usecases/training_plan.py`, `training_practice.py`: exercises for today and practice of a chosen skill, with maps of the
  player's level. `tools/map_skills.py` fills the table with kinds of maps, their stars and BPM with mods.
- `app/usecases/duels.py`: maps for the duels of TSG!tilt, the level of both players and finished duels. The rules are in
  tsg-lazer.

### Seasons of TSG!cheat and TSG!tilt
- `app/usecases/seasons.py`: their rankings start from zero every quarter. The table of a season which ended is kept with
  places and titles, scores stay saved and say which season they are from.
- The normal modes, Relax and Autopilot have no seasons.

### Redis
- `ex:map_status_change` on every map status change; `#announce` and `#osu` messages; BSS uploads.
  Our Discord bot listens to these.
- Pubsub receivers skip a bad message instead of stopping and reconnect after Redis restarts.
- When the website sends a `req_id`, bancho puts the result in `ex:ack:<req_id>`, so the admin panel
  can show what really happened.
- Connection and pubsub leaks fixed.

## Settings added in `.env`

| Setting | What it does |
| --- | --- |
| `INTERNAL_API_KEY` | key the website sends to see restricted players and to save accepted replays; same value in Shiina's `.env` |
| `OSZ2_SERVICE_URL` | address of osz2-service, e.g. `http://osz2-service:8080` |
| `LAZER_API_KEY` | shared key of the lazer gateway; empty turns the gateway endpoints off |
| `LAZER_SCORES` | `True` lets the gateway save scores |
| `GEOLOC_IPAPI` | `false` turns off the ip-api.com fallback when the proxy sends the country headers |

## Frontend

The website is our [Shiina-Web](https://github.com/python0n/Shiina-Web). Other bancho.py
frontends should work too.

## Changelog

[taksiegra.ovh/changelog](https://taksiegra.ovh/changelog/)

## License and credits

MIT, see [LICENSE](/LICENSE). The original work is copyright cmyui (2021) and the osu!Akatsuki team;
this version keeps the notice and the same licence.

- [bancho.py](https://github.com/osuAkatsuki/bancho.py) - cmyui and osu!Akatsuki
- [bancho.py-ex](https://github.com/osu-NoLimits/bancho.py-ex) - osu!NoLimits

<a href="https://github.com/osu-NoLimits/bancho.py-ex/graphs/contributors">
  <img src="https://contrib.rocks/image?repo=osu-NoLimits/bancho.py-ex" alt="bancho.py-ex contributors" />
</a>

Maintained by [python0n](https://github.com/python0n).
