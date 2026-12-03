# Architecture

> **Status:** implemented on branch `stability-refactor`; not yet deployed
> ([spec](specs/2026-10-12-stability-refactor-design.md)).

## Overview

One repo, one Vercel project, one URL. Vercel's CDN serves the React app as static files, and
the Flask app runs as a single Python function for `/api/*` and `/healthz`.

```
Browser ──► Vercel CDN ─┬─ /*          frontend/dist (static)
                        └─ /api/*, /healthz ──► CDN cache
                                                  └─ miss ──► Flask function ──► in-memory cache ──► Yahoo Fantasy API
```

## Backend (`backend/app/`)

| Module | Responsibility | Depends on |
|---|---|---|
| `config.py` | Reads and validates env vars; defines the nine ranked categories | - |
| `errors.py` | `YahooUnavailable`, `YahooFormatError`, `YahooAccessDenied` (HTTP 403) | - |
| `yahoo_http.py` | OAuth token refresh, GET with timeout, retry and 401 handling | requests |
| `cache.py` | TTL / final cache, stale-on-error, refresh throttle | - |
| `yahoo_client.py` | League, season, week, scoreboard and calendar fetches; current/settling/final rules; past-season walk (`renew`) and final standings; top-50 players (1 h, or forever for a finished season) | yahoo_http, cache, parsing |
| `parsing.py` | Yahoo JSON → `TeamStats`, `LeagueInfo`, `GameWeek`, `MatchupResult`, `Standing`, `RankedPlayer` | config |
| `rankings.py` | `TeamStats` → ranked table (per-category ranks, avg rank, median rank, place) | config |
| `stars.py` | Ranked players + teams → Star Power (top-10/25/50 counts, order, unowned) | parsing |
| `all_play.py` | Every team vs every other team: week all-play (Avg Cats, W–L–T, Win %, head-to-head) and season totals with real Record and Luck from each week's scoreboard | config, parsing, rankings |
| `api.py` | Flask routes, JSON errors, cache headers, local static serving | all of the above |
| `logging_setup.py` | JSON log lines (Vercel runtime logs) | - |

`backend/wsgi.py` is the Vercel entrypoint (`app = create_app()`).

`parsing`, `rankings` and `all_play` are pure functions, tested against saved Yahoo responses.
`/api/allplay/season` reads each completed week's stats and scoreboard through the same
cache as the week route (up to 6 weeks in parallel), so finished weeks are fetched from Yahoo
once per instance.

## Frontend (`frontend/src/`)

React + Vite + TypeScript. `api.ts` holds typed fetch functions whose types mirror
[api.md](api.md). A tab bar (`TabBar`) switches between three screens, kept in the URL hash
(`#stars` = Star Power, `#allplay` = All-Play) so a screen can be bookmarked and Back works. Star Power
(`StarPowerSection`, `StarPowerTable`) loads only when its tab is opened, and has its own ‹ › season
arrows (a finished season via `/api/stars/<season>`). Each team's player list is coloured by
tier from the response's `levels` (`medal()` colours): gold ★ within the first level, silver within
the second, bronze within the third (10 / 25 / 50 today); the "Not on a team" line under the
table is coloured the same way. The Rankings screen has
two sections: the week section (opens on the live week; ‹ ›
step back through finished weeks via `/api/rankings/week/<n>`) and Full Season. Components:
`Header`, `RankingsSection`, `RankingsTable`, `RankCell`, `ArrowNav` (the shared ‹ › buttons),
`useSeasonNav` (the season list and ‹ › arrows shared by Full Season and Star Power),
`FullSeasonSection` (the ‹ › season arrows; today's view while a season is in progress, the
final view once finished) and `StandingsTable` (champion line and final standings, with each team's Avg/Med Rk and
per-category ranks next to its finish).
All-Play (`AllPlaySection`) mounts when its tab is first opened. Its week part shows the same
week as the Rankings screen: `App` owns the chosen week, its data and the week header (title,
badge, ‹ ›, Refresh), and passes them to both screens, so the arrows on either tab move both and
switching never refetches. It renders `AllPlayTable` and `HeadToHeadGrid` from the week
response's `all_play` (ordered by `all_play.order`; formatting in `allPlayFormat.ts`), then
`AllPlaySeasonTable` from `/api/allplay/season`, which `App` loads once the tab is opened and
reloads with Refresh.
Their non-obvious headings (Avg Cats, All-Play, Win %, and Record and Luck on the season table)
are `ColumnHelp` buttons: a tap opens a short explanation card (copy in `columnHelpText.ts`),
portaled into `document.body` and closed by Close, Esc or a tap outside.
Medal colors come from the API's `rank` and `place` fields. A finished season's medals are on
its standings, so its rankings table doesn't colour Avg Rank.

## Caching

Two layers:

- **Vercel CDN:** regional and shared by every visitor. It survives function cold starts and
  is scoped to the deployment.
- **In-memory cache in the function:** per instance. Fluid Compute reuses warm instances, so
  it catches repeat misses. It is also what serves the last good data when Yahoo fails.

| Data | In-memory TTL | CDN | Browser |
|---|---|---|---|
| League, season, current week | 5 min | 60 s | 60 s |
| Settling week (ended less than 3 days ago) | 1 h | 1 h | 5 min |
| Final week (ended 3+ days before fetch) | forever | 1 year | 1 day |
| Season list (`/api/seasons`) | current league 5 min, previous leagues 1 day | 60 s | 60 s |
| Finished season's standings and stats | forever | 1 year | 1 day |
| Star Power (top-50 players) | 1 h | 1 h | 5 min |
| Finished season's Star Power | forever | 1 year | 1 day |

A week becomes final once it is more than 3 days past its end date (Pacific time, using
Yahoo's game-week calendar), which leaves time for Yahoo's stat corrections. Finality is
decided when the data is fetched, so a mid-week or pre-correction snapshot is never frozen.
Stale responses (served from memory when Yahoo fails) and `?refresh=1` responses are never
cached by the CDN or the browser. A manual refresh skips the in-memory cache at most once
every 30 s per entry. After a Yahoo failure, that entry isn't retried for 30 s (stale data or a
fast 503 instead), and a failed token refresh isn't retried for 30 s either, so an outage or
rate limit doesn't turn into one slow Yahoo call per visitor.

## Yahoo authentication

The consumer key, consumer secret and refresh token come from Vercel environment variables.
`yahoo_http.py` exchanges the refresh token for an access token in memory and renews it
before it expires (tokens last 1 h). It never prompts for input and never writes to disk.
A 4xx from the token endpoint (except 408 and 429) raises `YahooTokenRejected` (a
`YahooUnavailable`); timeouts, 408, 429 and 5xx raise plain `YahooUnavailable`.

When `YAHOO_FALLBACK_REFRESH_TOKEN` is set, `create_app` wraps the owner's `YahooHttp` in
`FallbackHttp` with a second `YahooHttp` for that token. A request the owner gets a 403 for is
retried once as the second account, so the season walk reaches seasons only that account played
in. A rejected fallback token reads as "no access" (the walk ends as it would without it), and a
fallback outage stays an outage. `YahooClient` doesn't know there are two accounts. If a past
season the cached walk still lists can no longer be read (403 for both) while the configured
league still loads, its routes answer 404 "That season is no longer available." instead of a
503. `YahooClient.current_league_readable()` is that uncached check, shared with the walk's
bad-credential test; if the configured league doesn't load (or the 403 was on it), it stays a
503.
