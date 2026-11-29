# The Cheese Club Website

A public, read-only community website for The Cheese Club (Age of Empires IV), connected to the
Discord bot's existing Railway PostgreSQL database.

## Included
- Homepage with founders, community totals, top-5 previews and a searchable member directory
- AoE IV leaderboard (all queues, 1v1, 2v2, 3v3, 4v4), ranked by community match wins, with each
  player's official Solo and Team ratings from AoE4World
- Voice-activity leaderboard
- Match history with search and a match-detail view (teams, civilizations, bans)
- Member profiles, linkable with `?member=<id>` on `/`, `/community` and `/leaderboard`
- Automatic refresh every 30 seconds on the homepage and community page
- Live activity on the homepage: games in progress, recent activity and this week's highlights
- Player pages (`/player/<id>`): record, form, civilizations, streaks, rivals, teammates, achievements and recent matches
- Civilization stats (`/civs`): picks, win rates and bans per civilization, filterable by queue
- 12 achievements calculated from match history and voice time
- About page (`/about`) and privacy page (`/privacy`)
- Link previews (Open Graph) on every page, with player-specific previews on player pages
- "Log in with Discord" accounts with a member area (side menu):
  - `/dashboard`: record, streak, club rank, wins and losses per week, voice time per week, civs,
    last match and achievements in progress
  - `/stats`: official AoE4World rating over time, games per queue, and when you usually play
  - `/account`: link your AoE4 account (shared with the bot's `/aoe4link`) and Discord server status
  - `/settings`: hide your profile, log out
  - `/queue`: live queues (1v1, 2v2, 3v3, 4v4, 4v3, 3v2) with Join, Switch and Leave
  - Logged-in members also get a "Welcome back" strip on the homepage
- Placeholder pages for Tournament and Contact (greyed out in the navigation)

## Deploy as a NEW Railway service
1. Push this folder to a NEW GitHub repository.
2. In Railway, open the existing project and choose **Add Service → GitHub Repo**.
3. Select the new website repository.
4. Open the new website service's **Variables**:
   - Add `DATABASE_URL` as a Railway Variable Reference to the existing Postgres service's `DATABASE_URL`.
     Do not copy/paste or expose the actual database password in chat.
   - Add `PUBLIC_ID_SECRET` set to a long random string (for example the output of
     `python -c "import secrets; print(secrets.token_hex(32))"`). Keep it secret and never change it,
     or existing profile links will stop working. See "Member privacy" below.
   - Optional: `SITE_URL`, your public address such as `https://thecheeseclub.example.com`. Link previews
     use it to build full links. Without it the site works the address out from each request.
   - Optional: `HIDDEN_DISCORD_IDS`, a comma-separated list of Discord IDs for members who asked to be
     hidden. See "Member privacy" below.
   - Do not change the existing bot or Postgres variables.
5. Deploy. Railway will use the Procfile / railway.json start command.
6. Generate a public domain in the new website service's Settings → Networking.

## Logging in (Discord accounts)
Members log in with Discord; there are no passwords and no separate sign-up. To switch it on:
1. In the [Discord Developer Portal](https://discord.com/developers/applications), open your bot's
   application → **OAuth2**. Copy the **Client ID** and **Client Secret** (reset it if you can't see it).
2. Under **Redirects**, add your website address followed by `/auth/callback`, exactly, for example
   `https://thecheeseclub.up.railway.app/auth/callback`. Add one per address if you use several.
3. Add these variables to the website service in Railway:
   - `DISCORD_CLIENT_ID` and `DISCORD_CLIENT_SECRET`
   - `SESSION_SECRET`: a long random string, like `PUBLIC_ID_SECRET` but different. Changing it logs
     everyone out.
   - `SITE_URL`: must match the redirect address you registered.
   - Optional: `DISCORD_GUILD_ID` (your server's ID; otherwise the server the bot syncs members from)
     and `DISCORD_INVITE_URL` (default `https://discord.gg/thecheeseclub`).
Without the client ID and secret, the site works normally and the login page says logging in is not
switched on yet. Scopes requested: `identify` and `guilds` (only to check server membership; not stored).

## Database access
- The site reads the bot's tables: `aoe_queue_stats`, `aoe_matches`, `aoe4_links`, `vc_stats`,
  `vc_logs`, `vc_live` and `discord_member_profiles`.
- It writes in exactly two places, both for logged-in members acting on their own account:
  `aoe4_links` (linking or unlinking their AoE4 account, the same way the bot's `/aoe4link` does) and
  its own `website_member_settings` table (the "Hide my profile" choice), which it creates on startup.
- On startup it runs `CREATE TABLE IF NOT EXISTS discord_member_profiles`, so the site still works
  before the bot's member sync has created that table. It never alters or deletes tables or rows.
- Write endpoints require a logged-in member and a request from the website itself (cross-site requests
  are refused).

## Member privacy
Discord user IDs are never sent to browsers. Each member gets a stable public ID (`p` followed by
16 hex characters) made by encrypting their Discord ID with `PUBLIC_ID_SECRET`. Pages show only a
masked hint such as `4246**************`.
- If `PUBLIC_ID_SECRET` is not set, the key is derived from `DATABASE_URL`, so profile links change
  if the database password is rotated. Set `PUBLIC_ID_SECRET` to avoid this.
- `/api/players/{id}` also accepts a raw Discord ID, so older shared links keep working.
- Member search matches names, or a complete Discord ID. Partial Discord IDs are not searchable.
- To hide a member (as offered on the privacy page), add their Discord ID to `HIDDEN_DISCORD_IDS` and
  redeploy. They disappear from leaderboards, member lists, player pages and highlights, and show as
  "Hidden player" in match details. Their games still count towards totals and civilization stats.
- To delete a member's records entirely, remove their rows from the bot's database tables.

## Live data from the Discord bot
These need the bot version that saves live state (Cheese Club bot, November 2026 or later). With an
older bot the site still works and simply shows less.
- **Matches in progress:** the bot saves each running match's state to `aoe_matches.active_state`
  every 10 seconds when something changes. The website shows the phase, the teams as they are
  drafted, the map, and civ bans and picks **only once Discord has revealed them** (the server strips
  hidden picks before anything reaches a browser). Open match pop-ups refresh every 15 seconds.
- **Ratings at match time:** the AoE4World ratings the bot froze at queue pop are kept in
  `aoe_matches.elo_snapshot` and shown in match pop-ups. "Biggest upset" uses them when every
  player has one.
- **In voice now:** the bot keeps `vc_live` up to date with who is in a public voice channel
  (visible to @everyone, AFK excluded). Rows not refreshed for 10 minutes are ignored.

## Queueing from the website
Needs the bot version with website queueing (it creates `aoe_queue_live` and `aoe_queue_requests`).
- The bot publishes who is waiting in each queue every few seconds, plus a heartbeat. If the website
  hasn't heard from the bot for 60 seconds, it shows the queue as offline and disables joining.
- Join, Switch and Leave on the website create a request that the bot carries out with the same code
  as its Discord queue menu (same lock, auto-switching, 30-minute timeout, queue message and match
  start). The website then shows the bot's answer.
- Members must be in the server and linked to AoE4World (or bypassed by an admin). By default they
  must also be in a public voice channel. To drop that rule, set `WEB_QUEUE_REQUIRE_VOICE=false` on
  the **bot** service in Railway; the website then shows a reminder instead.

## Queue alerts and notifications
- Members choose their alerts in **Settings → Queue alerts**: which queues, when (1 or 2 players away,
  or when someone joins an empty queue), quiet hours in their own time zone, and how (Discord DM,
  the website's notification bell, and/or browser pop-ups while the site is open).
- The **bot** sends queue alerts (at most one per member every 15 minutes, never while they're
  already queued or playing, never during quiet hours or after "Mute for today"), test alerts, and
  the "removed after 30 minutes" notice. Set `WEBSITE_URL` on the **bot** service to your website's
  address so links in DMs point to the right place (default `https://thecheeseclub.up.railway.app`).
- The **website** adds "your match is starting", match result and new achievement notices for
  members who have logged in (a background job every 30 seconds). A member's first check only records
  the achievements they already have, so nobody gets a flood of old ones.
- Tables: `member_alert_settings`, `member_notifications` (created by both bot and website),
  `website_users` and `member_achievements_seen` (website).

## Tournaments
Four formats: **1v1 Cup** and **Team Cup** (2v2/3v3/4v4 fixed teams), both single elimination,
**Random Team 3v3** and **Free-for-all** (below). Admins can cancel or **delete** a tournament
(type its name to confirm); deleting removes it everywhere, but games played stay in match history. Tournament games are marked
as tournament games (`aoe_matches.is_tournament`): they appear in match history and live with a
"Tournament" label, but don't change queue stats, community ratings, player insights, civ stats or
highlights.
- **Admins** create tournaments at `/tournament/new`. Set `ADMIN_DISCORD_IDS` on the **website** service
  (comma-separated Discord IDs) to choose who can create, start, cancel, set winners and remove players.
- **Lifecycle:** sign-ups open as soon as a tournament is created. Check-in opens automatically before the
  start (15–60 minutes, chosen by the admin). At the start time the website drops players who didn't check
  in, fills free spots from checked-in players on the waiting list, seeds everyone by AoE4World rating
  (community rating if they have none) and builds the bracket, giving byes to the top seeds. Admins can also
  start early.
- **Playing:** when a match is ready, the bot DMs both players and the website shows an **I'm ready** button.
  Once both are ready, the bot starts the game in Discord (thread, map veto, civ bans) with a tournament
  heading. Results come from the normal match result. In best-of series the next game starts automatically.
  A game cancelled in Discord doesn't count, and both players press Ready again.
- Champions and runners-up appear in the Hall of Champions and as trophies on their player pages.
- Tables: `tournaments`, `tournament_players`, `tournament_matches`, `tournament_games` (created by the website).

### Team Cup (2v2 / 3v3 / 4v4)
- A captain registers a team (name + teammates from the club). Each teammate accepts or declines the
  invite on the website; the team is registered once everyone has accepted (waiting list when full).
  Players can be in one team per tournament. Captains can replace a teammate who hasn't accepted.
- The captain checks in the team. Teams are seeded by their players' average rating.
- Every player presses Ready; the bot starts the match with the teams already set.

### Free-for-all
- 2–8 players in one lobby, 1–5 rounds, points by final place (configurable, default 8,6,4,3,2,1,0,0).
- When everyone is ready, the bot opens a Discord thread for the lobby (players host it in-game).
- Age of Empires IV doesn't report finishing places, so a player submits the order on the website and
  others confirm (at least half the lobby, minimum 2, including the reporter). A dispute goes to an
  admin, who can also set or correct placements at any time; standings recalculate.
- FFA games are not added to match history or stats.
- Flow: the lobby's Discord thread opens straight away (Ban / Pick / I'm ready / My place buttons; the
  website has the same). Ready needs a locked-in civ. When everyone is ready, each player gets their own
  voice channel ("Tournament - Player - Round N", only that player and staff can join); players in voice
  are moved in. Each player reports their own place (taken places can't be picked; it can be changed);
  when all have reported, an admin confirms or edits. 30 seconds after the result, players go back to
  AOE IV General and the channels are deleted; the thread closes 30 minutes later.
- AFK: an admin can remove a player from a lobby at any time (did not play, 0 points) or start without
  the players who aren't ready.
- Civ selection: every player picks a civ (website, or the buttons in the Discord thread), hidden until
  all have picked, then revealed in both places and saved with the result. Optional when creating:
  **civ bans** (each player bans one civ first) and **unique civs** (no duplicate picks). Admins can end
  civ selection for an AFK player, and set or correct placements at any time.

### Admin corrections and deleting
- 1v1 and Team Cups: an admin can correct a finished match while the match it fed into hasn't started
  (the final can be corrected even after the tournament finished).
- Delete (type the name to confirm) can also remove the tournament's games from match history.

### Rating divisions and match details
- Any tournament can set a minimum and/or maximum AoE4World rating (community rating if a player has
  none); sign-ups, team registrations and invite acceptances outside the range are refused.
- The bot saves each match's final map and banned maps (`aoe_matches.map`, `map_bans`), shown in the
  match pop-up. Every tournament game links to that pop-up, live while it's being played.
- `/my-tournaments` (members): tournaments played, titles, podiums, tournament game record and recent
  games, separate from queue stats.

### All Random (2v2 / 3v3 / 4v4)
- Players sign up alone. Each round the website makes new 3v3 teams: random, but balanced by rating
  (team averages within about 60) and avoiding repeated teammates (and, less strongly, opponents).
- If the player count isn't a multiple of 6, the extra players sit out: whoever has sat out least goes
  first, and nobody sits out twice in a row if avoidable. They get the sit-out points and can be
  substituted in by an admin if someone doesn't show up.
- Points are individual: win (default 1), loss 0, sit-out (default 0.5). Ties: opponents' points, then
  fewer sit-outs, then rating. Standings are calculated from saved results, so corrections update them.
- Admin chooses the rounds, points, a map for each round (or random from a pool) and the pool.
- When all six players in a match press Ready, the bot starts it in Discord with the teams already set
  (no draft), runs civ bans and picks, and the normal result confirmation records the winner. After the
  last match of a round the next round's teams are made automatically; after the last round the top 3
  are recorded (Hall of Fame, player trophies).
- Admin: set or correct results, substitute, regenerate the current round (before anyone is ready),
  remove a player from later rounds. Every admin action is saved in `tournament_admin_log`.
- Tables: `tournament_team_matches`, `tournament_round_byes`, `tournament_admin_log`,
  `tournament_teams`, `tournament_team_members`, `tournament_ffa_matches`.

## Voice time
A member's voice time is their `vc_stats` total. Members with no `vc_stats` rows fall back to the
sum of their `vc_logs` sessions. Every page and endpoint uses this same rule.

## AoE4World ratings
Ratings are fetched from `https://aoe4world.com/api/v0/players/{profile_id}` and cached in memory
for 30 minutes. Profiles AoE4World doesn't know are also cached for 30 minutes. Temporary failures
keep the last good value and retry after 5 minutes.

## Known limitations
- Queue waiting lists are held in the bot's memory, so they are not available on the website yet.
- Tournament registration and brackets, member login and sign-up are future features.

## Project layout
- `main.py`: API and page routes
- `static/*.html`: one file per page, each with its own page-specific styles and script
- `static/common.js`: shared helpers (civilization flags, match details, ban text, navigation)
- `static/common.css`: shared styles for those helpers
- `static/civ-flags/`: civilization emblems (128×128)

## Local run
```bash
python -m venv .venv
# activate the environment
pip install -r requirements.txt
export DATABASE_URL='your-postgres-connection-string'
export PUBLIC_ID_SECRET='any-long-random-string'
uvicorn main:app --reload
```

## API routes
- `GET /api/health`
- `GET /api/overview`
- `GET /api/leaderboards/aoe?queue=all|1v1|2v2|3v3|4v4&limit=&scope=public|community`
- `GET /api/leaderboards/vc?limit=&scope=public|community`
- `GET /api/members?limit=&search=`
- `GET /api/matches?limit=&search=`
- `GET /api/matches/{match_id}`
- `GET /api/players/{public_id}`
- `GET /api/players/{public_id}/insights`
- `GET /api/civs?queue=all|1v1|2v2|3v3|4v4`
- `GET /api/activity`

`scope=community` raises the bar for inclusion: 5+ games for the AoE leaderboard and 100+ hours
for voice, versus 1 game and 10 hours for `public`.

## Error reports in Discord (#website-exception-logs)
Anything that fails is saved in `website_error_log`, and the Discord bot posts it in
#website-exception-logs (channel ID in the bot's `WEBSITE_ERRORS_CHANNEL_ID`, default set in
`website_errors.py`; it falls back to a channel named `website-exception-logs`). The website itself has
no Discord bot token and never talks to Discord.
- **Server errors:** any unhandled error in a page or API request (shown to the visitor as a clean 500
  with a reference code) and any deliberate 5xx. 4xx answers (not found, not allowed, bad input) are not
  failures and are not reported.
- **Background errors:** everything the site logs at ERROR (`log.exception(...)`): the tournament job,
  notifications, login, rating history, and so on.
- **Browser errors:** script errors on a page, sent by `common.js` to `/api/client-error` (same-site only,
  rate-limited, at most 3 per page load; browser extensions, other sites' scripts and offline errors are
  ignored).
- Repeats of the same error within 10 minutes only raise a counter (the message is edited to show x5),
  a burst of different errors is capped at 20 a minute and summarised, secrets (database URLs, tokens,
  cookies) are removed, and rows older than 14 days are deleted.
- `/api/admin/test-error` (admins only, open it in the browser while logged in) raises a harmless error
  so you can check the whole chain works.

## Queues
Eight queues, in the same order as the Discord join menu: 1v1, 2v2, 3v3, 4v4 and four uneven ones, 4v3
(7 players), 3v2 (5), 5v3 (8) and 2v1 (3). In an uneven queue the two captains decide who takes the bigger
side; the draft then fills both teams (2v1 needs no picking: the third player joins the bigger side
automatically). Adding another queue means: the bot's `QUEUE_CONFIGS`, `UNEVEN_QUEUES` and the join menu in
`cogs/aoe_queue.py`; `QUEUE_ORDER` (and the My Stats order) in `main.py`; the description in `queue.html`;
and a filter tab on the leaderboard, civs, community and home pages.

## Tournament channels in Discord
The bot (`tournament_feed.py`) keeps three channels up to date from this website's public API:
`#tournaments` (a board that edits itself, plus posts when sign-ups open, check-in opens, a tournament
starts, is cancelled or has a champion), `#tournament-matches` (one post per finished bracket match, All
Random round and FFA lobby) and `#tournament-leaderboard` (Hall of Fame, all-time rankings, live
standings). Channel IDs are bot variables `TOURNAMENTS_CHANNEL_ID`, `TOURNAMENT_MATCHES_CHANNEL_ID` and
`TOURNAMENT_LEADERBOARD_CHANNEL_ID` (they fall back to the channel names). `/api/tournaments/rankings`
(all-time titles, runner-ups, thirds, played and game record, hidden players left out) is used for the
rankings message. Deleting a tournament here removes its Discord posts too.

## All Random: locked roster, scheduled rounds, replacements and stand-ins
- **Lock roster** (admin, before the tournament starts): the registered players are placed and the teams for
  EVERY round are created at once (status `scheduled`), with each round's map and time, and shown to everyone.
  Each player gets one notification with their whole schedule. There is no check-in for a locked roster.
  Sign-ups after the lock become candidates (the waiting list); locked players can't withdraw.
- **Rounds open on their own:** with a time per round (set when creating the tournament, "Rounds on different
  dates and times") a round opens at its time and never earlier; without times it opens when the previous round
  is finished. Opening flips its matches to `ready` and the bot DMs the players. Starting early opens round 1 now.
  Unlocked tournaments keep making each round just in time, but a round with a scheduled time still waits for it.
- **Replace** (admin): a candidate takes a player's place in every round not yet played (including their sit-out);
  the replaced player keeps points already earned. **Stand-in** (admin): someone plays in an absent player's slot for
  one round (a candidate, a player sitting out that round, or any club member); the absent player scores nothing
  for it. **Reshuffle** / **Unlock** are possible until the first round opens (reshuffling clears stand-ins).
- A sit-out only counts in the standings once its round has opened.
- Tables/columns: `tournaments.roster_locked_at`, `tournaments.round_times`, `tournament_standins`.

## 1v1 Cup and Team Cup: series rules, schedule, forfeits, seeding, third place, replacements
Set when creating the tournament (old tournaments keep their old behaviour: 1v1 veto, Team Cup no map step):
- **Maps** (`map_mode`): `veto` (players/captains ban in turn until one is left), `ban` (each captain bans `map_bans`
  maps, then a random one is drawn), `fixed` (a map per game number in `game_maps`), `random` (from `map_pool`),
  `free` (Team Cup only: players agree in the lobby). Team Cups default to `ban`, 1v1 Cups to `veto`.
- **Civ bans** (`civ_bans`): 0-1 per player in a 1v1 Cup, 0-3 per captain in a Team Cup (default 1 / 2).
- **Unique civs** (`civ_unique`): `won` (a civ you won with can't be used again in the series) or `all` (no civ twice).
  The bot works this out from the earlier games of the series and removes those civs from the player's list.
- **Round times** (`round_times`): one per round of a full bracket, counted back from the final. A match whose round
  hasn't opened stays `pending`; the tick opens it at its time.
- **No-show forfeit** (`noshow_minutes`): when a match opens it gets a ready-by time. If only one side is ready when it
  passes, that side wins; if nobody is ready an admin is notified.
- **Seeding** (`seeding`): `rating`, `random` or `manual` (admins type seeds on the Players/Teams tab, then Save seeds).
- **Third place** (`third_place`): the semifinal losers play a third-place match; the tournament finishes when it and
  the final are both done. Needs at least 4 players.
- **Team Cup replacements** (admin): replace a team member at any time except while the team is playing a game; the
  replacement becomes captain if the captain is replaced, and the team's Ready status is cleared.
- **Results on the website:** during a game the players (captains in a team game) can report the winner or ask to
  cancel; the website queues it in `aoe_match_actions` and the bot applies it with the same captain/confirm rules as the
  Discord thread buttons. Deploy the website before the bot (it adds the columns and tables the bot reads).

## Ratings, All Random civ rules, tournament channels and the match room
- **Ratings:** for All Random and Team Cup (seeding, team balance, rating divisions, replacements) a player's rating is
  their AoE4World **team (TG)** rating, then their solo rating, then the club's own team rating, then its 1v1 rating.
  1v1 Cups and FFA use the solo rating, then the club's 1v1 rating (`_player_rating(uid, kind)`).
- **All Random civ rules:** `civ_bans` (0-3 per captain, default 2) and `civ_unique` (`off`, `won`, `all`) are set when
  creating the tournament; the bot starts each match with the round's map and these rules.
- **Standings** sit under the matches at full width; on a phone the W/L/Win%/Sat out/Form columns are hidden so nothing scrolls.
- **Channels (bot):** every tournament game thread (1v1 Cup, Team Cup, All Random, FFA) opens in `#tournament-queue`
  (created next to `#tournaments` if missing; override with `TOURNAMENT_QUEUE_CHANNEL_ID`). Tournament match history is
  posted in `#tournament-matches` (title with the tournament, round and match, and the map), never in `#queue-matches`.
- **Match room on the website:** during a tournament game a player sees the live step (coin flip, map veto, civ bans,
  civ picks, start, result) on the tournament page and can act on it: the page sends the step to `POST /api/tournaments/{id}/room`,
  which queues it in `aoe_match_actions` (with a `payload`); the bot applies it with the same rules and checks as the buttons
  in the Discord thread (captains only for bans, locks, start and results; the current banner for map bans). `_room_view`
  hides a side's bans until both have locked in, and picks until both teams have, exactly like Discord. The page refreshes
  every 5 seconds while a room is active.
- **An admin's result closes the live game.** "Set result" on a match card (a cup's `set_winner`, All Random's `team_result`)
  also queues an `admin_close` action for the bot when a game is being played: All Random records that team's victory (or
  cancels for "No result"), a cup closes the running game as cancelled and marks it void, and the match is final on the
  website at once. The bot closes the Discord match without any captain confirmation (the website already checked the
  admin). After that the match room, ready and result buttons refuse input, because the match is no longer being played.
- **Swap players (All Random, admin):** every match card of every round has a Swap control (`action: "swap"`, `round`,
  `a_user`, `b_user`). Two players trade places for THAT round only: across two matches, across the two teams of one match, or
  a player in a match with a player sitting the round out (who takes the slot while the other gets the sit-out). It works on
  scheduled and ready matches, refuses started or finished ones and teammates, recalculates the team averages and the captain,
  clears Ready flags (so the bot announces the match again), notifies everyone affected, and updates the "Teams are set" post.

## Start here page, a steady header, and the cheese loader
- **`/start`** (`static/start.html`) is the page for newcomers: three steps, what happens when a queue fills, the eight queues,
  the four tournament formats and a few answers, with live numbers (players in the queue, the next tournament, the latest
  champion) from `/api/queue` and `/api/tournaments`. A gold **Start here** pill is the first item of the top menu on every page
  (it's in each page's `<nav class="nav">`; the tournament pages are generated, so add it to their template too).
- **The header no longer flickers for logged-in members.** Every page ships with the visitor header ("Log in", "Join Discord"),
  and the real state used to arrive only after `/api/me` returned. Now `common.js` remembers the member (`localStorage.cc_me`, plus a
  readable `cc_in` hint cookie set at login and cleared at logout) and draws the member header at once, then confirms it with
  `/api/me`. Visitors see no change; if the server says the session has expired, the header is corrected and the memory cleared.
  CSS (`html.cc-in`) hides the visitor buttons until the real answer is known.
- **The cheese loader: one continuous cover per page change.** The server adds a cover (`#ccLoader`) to every page. A page starts
  covered from its very first frame (so there is never a bright gap or a flash of an empty page), the cheese only appears if the wait
  lasts more than ~0.3 s, and the cover fades away once the page and its first data requests are done. When you leave a page
  (a link, reload, back) the cover fades in over it (`beforeunload`), so the old page, the loading and the new page are one smooth
  dim and reveal instead of two separate covers. A small cheese (`#ccBusy`) shows in the corner while a request to the site takes more
  than ~0.7 s. Reduced-motion users get a static cheese.

## Achievements (24)
- The list is `ACHIEVEMENTS` in `main.py` (id, icon, name, description, metric, target), grouped by `ACHIEVEMENT_GROUPS`
  (Matches, Streaks, Civilizations, Social, Competition, Club, Rough days). Progress comes from `compute_insights` (community
  match history; **tournament games and cancelled matches are not counted and do not break a streak**), the voice log, the AoE4 link and
  `_tournaments_won`.
- The ladders: matches played 50 / 100 / 250 / 500, win streaks 3 / 5 / 10 / 15, wins with one civ 10 / 25, civs played 8 / every civ
  (`ALL_CIVS`, so a new civ in `CIV_NAMES` raises the target), teammates 10, tournaments won 1 / 5 (a Team Cup win counts for every
  accepted member of the winning team).
- **Comeback King:** a win where the other side's average rating, from the ratings the bot saved when the match started
  (`elo_snapshot`), is at least `GIANT_KILL_GAP` (150) above your own. Matches without a saved rating can't count.
- **Bad Day / Downfall** (5 / 10 losses in a row) are in `SECRET_ACHIEVEMENTS`: shown on a profile, and counted in the totals, only
  once earned, and they are never suggested as "in progress".
- **No notification flood:** `_seed_new_achievements` runs once at startup (marker `_system / pack_2026_11` in
  `member_achievements_seen`) and records what existing members already earned from the `NEW_ACHIEVEMENTS` as seen, before the
  notification job starts. Anything earned after that notifies normally. To add more achievements later, add them to the list and to a
  new pack marker (change `ACH_PACK` and `NEW_ACHIEVEMENTS`).
- **The player page shows a short list and a pop-up.** The Achievements panel shows six badges: the highest rung earned on each ladder
  (Invincible stands in for Hot Streak, On Fire and Unstoppable), filled up with the *next* rung of the other ladders, closest first
  (`achPreview` in `player.html`, using the `metric` each achievement carries). The joke badges are never in the preview. **See all**
  opens a dialog (`openAchievements`): every achievement grouped, with All / Earned / In progress filters; it closes with the X,
  Escape or a click outside, keeps keyboard focus inside while open, locks the page scroll behind it and gives focus back to the
  button; on a phone it is a bottom sheet.

## Match room: team columns, teammates' civs, flags, captain and admin lock-in
- **Who sees which civ** (`_room_view` in `main.py`): you see your own team's picks live, so teammates can plan together; the other team
  shows only "✓ picked" until **both** teams are locked in, then everything is revealed. The server never sends an opponent's civ to a
  browser before the reveal. An admin who is not playing gets the controls but no civ names.
- **Team columns** (`roomTeams` in the page): Team 1 (🔴) on the left, Team 2 (🔵) on the right, your own team marked, a ⭐ on each captain, flags next to civs.
  The captain is the one the bot assigned for the round (`captain1_id` / `captain2_id`); non-captains see "Waiting for ⭐ X to lock in / start".
- **Civ flags**: the civ dropdown is a custom listbox (`civPicker`: flag + name, banned or already-used civs greyed out, keyboard support: arrows, Home/End,
  type to jump, Enter, Escape). The page's 5-second refresh pauses while it is open. Flags also show in the ban chips and everywhere a civ is named.
- **Admin lock-in / start from the website:** every live All Random match card shows the admin the room (`roomSpectator`) with **Lock Team 1 / Lock Team 2 civs**
  (enabled when everyone on that team has picked) and **Start match**. `POST /api/tournaments/{id}/room` accepts `civ_lock` (with `team`) and `start` from an admin
  even if they are not in the match (`ADMIN_ROOM_ACTIONS`); the queued action carries `as_admin` (and `team`) in its payload, which only the server ever sets.
  The bot treats `as_admin` like a mod pressing Discord's lock buttons.
- **Your schedule** now reads "You, A, B vs C, D, E".
- **Discord (bot):** a private **👥 Team picks** button on the civ screen of every team match (queue, Team Cup, All Random) shows the player's own team's
  picks (ephemeral: only they see it; they press it again to refresh), and the private pick confirmation lists the team's picks too. The public status
  message still shows only ready / picking.
- **Flags wherever a civ is named.** `civFlag(name)` (flag image) is wrapped by `ccCivCell(name)` in `common.js` (and `civCell` on the tournament page): a flag next to the name.
  It is used in the match room (dropdown, team columns, ban chips, banned lists), the games of a cup match card ("G1: flag Mongols vs flag Rus"), the players of an
  All Random match card, the free-for-all pick / ban panel (which also uses the flag dropdown, `civPickerOf`), the dashboard's "Your last match" and the player page's
  "Favourite civ". Not covered: the free-for-all result form where an admin picks each place's civ (`.ordciv`) is still a plain `<select>`, which can't show images.
- **Pick confirmation in the match room.** Above the civ dropdown a status line (`pickStatusHtml`, an `aria-live` region) says where your pick stands: "Choose a civ", "X selected, not saved yet",
  "Your pick: X, Saved" or "Saved: X, you've selected Y: press Change pick". The button follows it (`Pick`, `Change pick`, or a disabled `✓ Picked`), the status line plays a short green
  highlight when the pick shows as saved (it survives a quick redraw), and your own row in your team's column gets a ✓. `roomSel.saved` (what the server has) vs `roomSel.pick` (what the dropdown shows) drive it.


## Round start and editing round times
- **How rounds start** (`tournaments.round_start`, chosen on the create form, changeable later):
  - `manual` ("At their time, or when an admin starts them", the default for new tournaments): a round opens only at its
    scheduled time or when an admin presses **Start <round> now** on the tournament page. A round never opens while the
    round before it is still being played: a round whose time has passed waits and opens as soon as that round finishes.
  - `auto` ("Automatically when the round before finishes"): the old behaviour, kept by every tournament created before this
    change. A round with a time still waits for it; locked All Random rounds with a time open at it even if the round before
    is still running, exactly as before.
- Works for every format with rounds: All Random (locked or not), Free-for-all with more than one round, and the 1v1 Cup and
  Team Cup (a whole bracket round opens together; `tournaments.bracket_round_open` remembers the highest open round).
- **Admin bell notices:** "<round> is done: start <next>" when a round without a time is waiting, and "<next> is waiting for
  <round>" when a timed round is late. Each is sent once.
- **Start <round> now** (admin action `open_round`) works in both modes once the round before is finished. Starting a round
  before its time records the real opening time in the schedule.
- **Edit schedule** (admin action `set_schedule`): change how rounds start, the start time (only before check-in opens), and the
  time of every round that hasn't opened (or remove it with "No time"). Times must be in the future and in order. Every
  registered player gets one notification listing what changed; the Discord "Teams are set" post updates itself.
- Code: the "Round start and round times" section in `main.py` (`_schedule_info`, `_round_gate`, `_admin_open_round`,
  `_save_schedule`, `_schedule_public`) and `static/round_admin.js` (the button and the editor). The bot needs no change.

## Security (website and bot)
**Website** (`security.py`, installed at the end of `main.py`):
- Headers on every response: pages can't be shown inside other sites (`X-Frame-Options: DENY`, `frame-ancestors 'none'`),
  `nosniff`, a strict referrer policy, HSTS over HTTPS, and a content policy that only allows outside resources from Google Fonts
  and Cloudflare Web Analytics (images from any https site). If a new outside script or font is ever added, add its address to
  `CSP` in `security.py`, or set `CSP_MODE=report` on the website service to stop enforcing while you fix it.
- Rate limits (per minute): 60 write actions per member, 120 admin tournament actions per admin, 90 searches per visitor,
  20 login attempts per visitor. Page loads and the pages' automatic refreshes are never limited. Over the limit: HTTP 429.
- Requests over 64 KB, or of unknown size, are refused (413 / 411).
- On every start the site checks `SESSION_SECRET`, `PUBLIC_ID_SECRET` (each 32+ characters, different from each other),
  `SITE_URL` (https) and `ADMIN_DISCORD_IDS`, and posts one "Website settings need attention" report if something is off.
- Team and tournament names are cleaned: invisible characters and Discord mention syntax (`@ < > \``) are removed.
- **Settings → Log out on every device** ends every session of that member (`website_users.session_epoch`).

**Bot** (`bot_security.py`, installed in `bot.py`):
- Staff-only commands: `STAFF_COMMANDS` lists every admin command (all `aoe_*` force/stat/setup commands and the other cogs'
  admin commands). Staff = Administrator or Manage Channels permission, or the 👑 Grandmaster / 👑 King / 🔨 Moderator role.
  Everyone else gets "Only staff can use this command". Win/loss amounts are limited to 1–50. On start the bot logs a warning
  if a command that calls itself admin-only isn't in the list. **A new admin command must be added to `STAFF_COMMANDS`.**
- The bot never pings @everyone, @here or a role unless a message asks for it (the queue hype ping and the Tournaments-role
  ping do), so names chosen by players can't mass-ping.
- Error reports in #bot-exception-logs have database passwords, tokens and similar secrets removed.
- Package versions are pinned in `requirements.txt`.

## Queue matches on the website, and Skip Map Ban
- **The whole queue match on the Queue page** (`static/match_room.js`, shown in place of the old "your match is on" banner):
  uneven team sizes, the captain coin flip and first/second pick, the player draft (with AoE4World ratings), replacing a
  captain before the draft starts, confirming or swapping teams, the 1v1 map coin flip, ban order and map bans, Skip Map
  Ban, civ bans, civ picks with flags, lock-in, start, the result, and cancel. Pending requests (cancel, a reported result,
  skipping the map ban or the civ bans) show who asked, with Agree / Withdraw.
- **Same rules as Discord:** every step goes to the bot through `aoe_match_actions`; the bot runs the same checks and the same
  code as the thread's buttons (`web_queue_room.py` in the bot for the steps before the civs, `_room_action` for the rest), so
  the Discord thread updates too and either place can be used at any moment. The bot saves the match state as soon as it
  has answered, and the page refreshes every 3 seconds (never while a menu is open).
- **Who sees what** (`queue_room.py`): only the match's players see it; the opponent's bans stay hidden until both sides lock
  in and the opponent's civs until both teams lock in. A website admin can open `/queue?match=<id>` to watch any queue match
  and act for AFK captains (team sizes, flip, pick order, draft picks, captains, confirm/swap, skips, lock-in, start); an
  admin's result or cancel closes the match straight away, like "Set result" on a tournament match.
- **"Your match is live" bar** on every other page (from `/api/me/notifications`, `live_match`), linking to the Queue page.
- API: `GET /api/me/match` (admins: `?id=`), `POST /api/me/match/action` with `match_id`, `action` and the step's fields
  (`choice`, `order`, `player`, `team`, `a`/`b`, `map`, `civs`, `civ`, `big`, `winner`). Players are sent as public IDs.
- **Skip Map Ban (bot, 1v1 queue only):** a ⏭️ button on the map coin flip, the ban-order choice and the map-ban screen. One player
  proposes, the other presses it too to agree (the proposer presses again to withdraw); a mod skips alone. A random map is
  drawn from the maps still in the pool and the match goes to civ bans. Tournament vetoes can't be skipped.
- The bot now also saves who won the draft coin flip (`draft_flip_winner`), so the website can show the pick-order choice.
- Voice channels, DMs and the thread messages themselves stay in Discord.
