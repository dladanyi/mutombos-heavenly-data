# Fallback Yahoo account for older seasons

Status: draft, 2026-12-02. Small change.

## Why

The site reads Yahoo with one account: the owner's. Yahoo only lets an account read seasons it
played in, so the season walk (`YahooClient.seasons()`) stops at 2025-26. Yahoo answers 2024-25
with HTTP 403. A friend who was in the league in earlier seasons can authorize the site's
already-approved Yahoo app. With the friend's refresh token the site can show those seasons too.
Everything the site reads (standings, stats, rosters, ownership) is league-wide, so the data is
the same whichever account fetches it.

## Goals

- When the owner's account gets a 403, retry the same request once with a second account. The
  season arrows then reach every season either account can read.
- The second account is optional. Without it, the site behaves exactly as it does today.

## Non-goals

- Remembering which account reads which league (approach 2 below).
- More than one extra account.
- UI changes. The ‹ arrows already step through however many seasons `/api/seasons` lists.
- Changes to the scripts (`capture_fixtures.py`, `check_league_weeks.py`, `get_refresh_token.py`).
  The friend's token comes from `get_refresh_token.py` as it is.

## Anti-goals

- The current season must never depend on the second account. A request that succeeds as the
  owner never touches it.
- The friend's token is never committed, logged or shown in a response.
- If the friend disconnects the app, the site must go back to stopping at 2025-26. It must not
  report an outage or return 503s.

## Approaches

1. **Fall back on a 403 (chosen).** A wrapper with the same `get_json(path)` as `YahooHttp` tries
   the owner first and the friend on a 403. It's set up in `create_app`, and `YahooClient` and the
   routes don't change. Cost: one refused request before each uncached old-season fetch. Finished
   seasons are cached forever, so this is rare.
2. **Remember which account reads each league.** The walk records the account on `SeasonRef`, and
   every past-season call routes to it. This makes no wasted requests, but every past-season
   client method and route needs the account passed in.
3. **Swap the friend's token in for everything.** This needs no code, but only works if the friend
   is in the current league. The whole site would then depend on the friend's account.

The user picked approach 1.

## Design

- **Config.** New optional env var `YAHOO_FALLBACK_REFRESH_TOKEN`. Its token is issued by the same
  Yahoo app, so it uses the same consumer key and secret. `Settings` gets
  `fallback_refresh_token: str | None`. An empty value counts as unset.
- **`FallbackHttp(primary, fallback)`** in `yahoo_http.py`, a `JsonGetter`:
  - Primary succeeds: return its answer. The fallback isn't called.
  - Primary raises `YahooAccessDenied`: call the fallback with the same path. Return its answer,
    or raise `YahooAccessDenied` if it also gets a 403, so the walk ends there as it does today.
  - Primary raises `YahooUnavailable` (anything but a 403): re-raise it. Don't try the fallback,
    because it's an outage, not a permissions question.
  - The fallback's token is **rejected** (the token endpoint answers 4xx other than 408 and 429,
    e.g. `invalid_grant` after the friend disconnects the app): raise the primary's `YahooAccessDenied`. The walk then
    ends at the owner's oldest season, as it does today.
  - The fallback has an **outage** (timeout, connection error, 5xx): raise `YahooUnavailable`. The
    walk marks itself incomplete and the cache keeps serving what it had, as it does for any
    outage today. It must not be read as "no access", because the walk would remember that stop
    for 24 hours (`PREVIOUS_LEAGUE_TTL`).
  - Log one info line when the fallback answers a request (path only), and a warning when its
    token is rejected.
- **Telling a rejected token from an outage.** Today `YahooHttp._renew` raises plain
  `YahooUnavailable` for both. Add `YahooTokenRejected(YahooUnavailable)` for a 4xx from the
  token endpoint. It subclasses `YahooUnavailable`, so the owner's account behaves exactly as
  before. The 30 s renew cooldown in `_token` must raise the same kind as the failure that started
  it. Otherwise a rejected token looks like an outage during the cooldown.
- **`create_app`.** Wrap only when the setting is present:
  `FallbackHttp(YahooHttp(key, secret, owner), YahooHttp(key, secret, friend))`.
- **A listed past season nobody can read any more** (the walk caches each league for a day, so a
  warm instance can still list a season after the friend disconnects): its routes answer 404
  "That season is no longer available.", never a 503, as long as the configured league still
  loads (checked uncached; otherwise the 403 is a bad credential and stays a 503, as before).
  Added after the final review and PR review.
- **The "bad credential" check.** `_league_or_denied` checks a 403 by fetching the current league
  through `self._http`. That now goes through the wrapper and is answered by the owner, so the
  check is unchanged.

## Tests

- `FallbackHttp`: each bullet above, plus a check that the fallback is never called when the
  primary succeeds or has an outage.
- `YahooHttp`: a 4xx token response raises `YahooTokenRejected`, a 5xx or timeout raises plain
  `YahooUnavailable`, and the cooldown keeps the kind.
- `load_settings`: with and without the fallback token, and with it set to an empty string.
- `create_app`: the client gets `FallbackHttp` only when the token is set.
- `YahooClient.seasons()` with a fake getter where the owner gets a 403 for an old league and the
  fallback reads it: the walk lists the extra seasons.

## Docs and rollout

- `deployment.md`: add the env var to the table, and a short section on getting the friend's token
  (the friend signs in to the app's link, you run `get_refresh_token.py`, store the token as
  Sensitive in Production and Preview, then redeploy). Link the friend-facing instructions doc.
- `architecture.md`, `api.md` (the walk ends where neither account has access), `decisions.md`.
- The code can merge before the friend's token exists. After the token is added and the site is
  redeployed, check that `/api/seasons` lists 2024-25 and that Full Season (on the Rankings tab) and Star Power (`#stars`) both reach it with the ‹ arrow.

## Left to the builder

- Exact names, log field names, and where the new tests sit.
- Whether the walk shows anything else worth testing once real 2024-25 data is available. For
  example, a season the friend missed would end the walk there.
