# Deployment

> **Status:** production runs on Vercel at https://mutombos-heavenly-data.vercel.app since the
> cutover on 2026-10-13. Yahoo approved API access by 2026-11-05, and the API serves live data.

## How it deploys

The GitHub repo is connected to a Vercel project.

- A push to `main` deploys to **production**.
- Every other branch and every PR gets a **preview deployment** with its own URL.
- GitHub Actions only runs CI (tests and builds). It does not deploy.
- `main` is protected by the GitHub ruleset **Protect main**: changes arrive only through a pull
  request (no approving review required), the CI jobs `backend` and `frontend` must pass, and
  force pushes and branch deletion are blocked. There are no bypass actors. As the repo admin you
  can still edit or disable the ruleset under Settings → Rules → Rulesets.

`vercel.json` defines two **Services** in one project:

- `frontend` (root `frontend/`): Vite, auto-detected, built to static files on the CDN.
- `backend` (root `backend/`): Flask as a Python function. The entrypoint is `wsgi:app`
  (`backend/wsgi.py` calls `create_app()`), dependencies come from `backend/requirements.txt`,
  and the Python version is pinned by `backend/.python-version` (3.13).

Rewrites send `/api/*` and `/healthz` to `backend` and everything else to `frontend`. Flask
sees the original request path (`/api/league`, etc.).

## Cost: $0/month

The project is on the **Hobby** plan, which is free and for personal, non-commercial use.
Hobby usage is capped rather than billed: if a limit were ever reached, functions pause until
the next cycle, and nothing is charged. Caching keeps usage tiny:

- The CDN caches API responses (`Vercel-CDN-Cache-Control`). Finished weeks are cached for a
  year, so most requests never reach the function.
- The function's in-memory cache absorbs the rest.

## Environment variables

Set in Vercel → Project → Settings → Environment Variables, for **Production and Preview**:

| Name | Sensitive | Notes |
|---|---|---|
| `YAHOO_CONSUMER_KEY` | yes | From the Yahoo developer app |
| `YAHOO_CONSUMER_SECRET` | yes | From the Yahoo developer app |
| `YAHOO_REFRESH_TOKEN` | yes | See below |
| `YAHOO_LEAGUE_ID` | no | `46425` for the 2026-27 season |
| `YAHOO_FALLBACK_REFRESH_TOKEN` | yes | Optional. A second account's refresh token, used only when Yahoo refuses the first (older seasons). See below |

Changing an env var only takes effect on the next deployment (redeploy from the dashboard).

## Yahoo API access (required)

Since about **2026-07-22**, Yahoo only serves Fantasy Sports API data to apps approved through
its developer access program. Any other app gets HTTP 403 "This application is not authorized
to perform this action" on **every** endpoint (even `game/nba`), although login and token refresh
still succeed. This is what took the old Cloud Run site down.

Steps, as reported by other developers (yfpy issue #84), since Yahoo hasn't published an
official announcement:

1. Apply at https://sports.yahoo.com/developer/access/ and sign the agreement Yahoo sends
   (DocuSign).
2. After Yahoo confirms enablement, submit the app's Client ID at
   https://sports.yahoo.com/developer/application-confirmation/.
3. If the 403 continues, create a **new** app at https://developer.yahoo.com/apps/create/ (apps
   created before enablement reportedly can't be fixed), submit its Client ID, and get a new
   refresh token. Refresh tokens are tied to the app that issued them.
4. Don't rely on the confirmation email. Test with a real call:
   `curl -H "Authorization: Bearer <token>" "https://fantasysports.yahooapis.com/fantasy/v2/game/nba?format=json"`
   must return 200. `backend/scripts/capture_fixtures.py` does the same check.
   In production, the Vercel runtime logs show it too: failed Yahoo calls log a
   `Yahoo request failed` (or `Yahoo token refresh rejected`) line whose `yahoo_error` field
   holds Yahoo's own message, e.g. "This application is not authorized to perform this action."

Reported approval times are 3-8 weeks.

**Status (2026-10-21):** the original app still returned 403, so per step 3 a new app was created
and its Client ID submitted; waiting on Yahoo. Its credentials work (token refresh returns 200),
but Fantasy API calls still return 403. The Client ID is in `.env`.

**Status (2026-11-05):** approved. Fantasy API calls succeed and `/api/league?refresh=1`
returns 200.

## Refresh token

To get a refresh token (once, and again if Yahoo revokes it), run this in your own terminal:

```sh
set -a; source .env; set +a
.venv/bin/python backend/scripts/get_refresh_token.py
```

It prints a Yahoo sign-in URL, asks for the code Yahoo shows, and prints only the refresh
token.

`YAHOO_REDIRECT_URI` in `.env` must match the redirect URI registered on the Yahoo app exactly
(we use `https://localhost:8080`). Without the `https://` scheme, Yahoo's approval page hangs.
After approving, the browser goes to `https://localhost:8080/?code=...`, which won't load: copy
only the `code` value from the address bar and paste it straight away, since codes expire within
minutes and work once. If the exchange fails, the script prints Yahoo's error (e.g.
`invalid_grant`, `invalid_client`). Put it in `.env` and in the Vercel env var `YAHOO_REFRESH_TOKEN`, then redeploy.

### Second account for older seasons

Yahoo only lets an account read seasons it played in, so the season arrows stop at the owner's
first season (2025-26). A friend who was in the league earlier can authorize the same Yahoo app.
This needs no Yahoo approval of their own, because the app is what Yahoo approved.

1. On a call or in a chat with the friend, run `get_refresh_token.py` as above and send them the
   sign-in link it prints. The link holds only the Client ID.
2. They sign in, click Agree, and send back the `code` value from the `https://localhost:8080/?code=...`
   address. Paste it straight away.
3. Store the printed token as `YAHOO_FALLBACK_REFRESH_TOKEN` (Sensitive, Production and Preview)
   and redeploy. Never commit it. **The script says to store it as `YAHOO_REFRESH_TOKEN`: ignore
   that here.** Overwriting the owner's token would make the whole site run on the friend's
   account.

Instructions written for the friend:
https://claude.ai/artifact/PXvX5Ub4c1tZvo3NYiu6s3 (private until shared).

Every request still goes as the owner. Only a 403 is retried as the friend (`FallbackHttp`), and
the runtime logs show a `Yahoo fallback account used` line when that answers. If the friend
revokes access, the logs show `Yahoo fallback token rejected` and the arrows stop at the owner's
first season again. Nothing else breaks. For up to a day a warm instance may still list the
friend's seasons; opening one then shows "That season is no longer available." Each fallback
answer is preceded by a `Yahoo request failed` warning (status 403) from the owner's account,
which is expected. A revoked friend token also logs `Yahoo token refresh rejected`, the same line
as an owner rejection; the `Yahoo fallback token rejected` warning right after it tells them
apart. Token-endpoint 408 and 429 count as outages, not rejections.

## Local development

```sh
# backend (terminal 1)
set -a; source .env; set +a
cd backend && ../.venv/bin/flask --app app:create_app run --port 8080

# frontend (terminal 2), proxies /api to :8080
cd frontend && npm run dev
```

## Smoke test after deploy

Use GET (`-o /dev/null -D -`), not `curl -I`: HEAD requests don't reliably show CDN hits
(on 2026-11-07, HEAD to `/api/league` kept returning MISS while GET returned HIT).

```sh
U=https://<deployment-url>
h() { curl -sS -o /dev/null -D - "$U$1" | grep -iE '^(cache-control|x-vercel-cache)'; }
curl -fsS $U/healthz
curl -fsS $U/api/league
h /api/rankings/season              # max-age=60; run twice within 60s: MISS, then HIT
h /api/rankings/week/1              # final week: max-age=86400; MISS, then HIT
h "/api/rankings/week/current?refresh=1"   # no-store
h "/api/league?refresh=1"                  # no-store
```

`HIT` alone doesn't prove a week is final (a settling week is cached too), so check that
`cache-control` is `public, max-age=86400`. Week 1 is only final once it ended more than 3 days
ago (`FINAL_DELAY_DAYS`), so early in a new season expect `max-age=60` (current) or `max-age=300`
(settling) instead.

## Each new season

When the league renews (new `YAHOO_LEAGUE_ID` in `.env` and Vercel, then redeploy):

1. Check that the league's weeks match Yahoo's NBA game calendar. The app decides when a week
   is final (and gets a 1-year CDN cache) from that calendar:

   ```sh
   set -a; source .env; set +a
   .venv/bin/python backend/scripts/check_league_weeks.py
   ```

   Exit codes: 0 = match, 1 = mismatch, 2 = couldn't check (Yahoo error, bad token; fix that
   and re-run, don't change finality). Run it once the schedule is out, and **again once the
   playoff bracket is set**. Until then, playoff weeks show "no matchups yet", only their
   combined span is checked, and the result says PROVISIONAL. If it reports a mismatch,
   switch finality to the league scoreboard's `week_start`/`week_end` (spec risk 3).
   2026-27: re-run after 2027-03-14.
2. Nothing to do for past seasons: the season that just ended appears under Full Season's ‹
   arrow automatically (via the new league's `renew` link). A 403 for an older league in the
   logs is expected when this Yahoo account wasn't in it.
3. Re-capture the test fixtures once week 3 has finished (`backend/tests/fixtures/README.md`),
   and update the two calendar dates pinned in `test_parsing.py`.

## Rollback

Promote the previous production deployment: `vercel rollback`, or Dashboard → Deployments →
⋯ → Promote.

## Current state (2026-11-06)

- **Project:** `mutombos-heavenly-data` in the personal Hobby scope (`ladanyi77-gmailcoms-projects`),
  created 2026-03-15. This repo is linked to it (`.vercel/`, git-ignored).
- **Framework preset:** Services. Install, build and output settings are on auto-detect.
- **Env vars (Production + Preview):** `YAHOO_CONSUMER_KEY`, `YAHOO_CONSUMER_SECRET`,
  `YAHOO_REFRESH_TOKEN` (sensitive, from the new Yahoo app), and `YAHOO_LEAGUE_ID=46425`. The old
  `YAHOO_ACCESS_TOKEN`, `YAHOO_GUID`, `YAHOO_TOKEN_TIME` and `YAHOO_TOKEN_TYPE` were removed.
  The *Development* copies still hold old values and are only used by `vercel dev` / `env pull`.
- **Deployment Protection:** previews only. The production URL is public.
- **Git:** linked to `dladanyi/mutombos-heavenly-data`, production branch `main`. Pushes trigger
  deployments again (fixed 2026-10-13 by restoring the Vercel GitHub app's access to the repo):
  branches get previews, and `main` deploys to production.
- **Preview verified 2026-10-13** (prebuilt upload and Git-triggered build): `/healthz`
  returns 200, the page loads, the API returned a clean 503 while Yahoo access was pending,
  unknown `/api` paths return 404 JSON, and the logs are JSON.
- **Production verified against live Yahoo data 2026-11-06** (post-approval checklist):
  - The page renders three tables (current week, full season, last week), 10 teams each, at
    desktop (1440px) and phone (390px) widths. There are no console errors, and the page
    doesn't scroll sideways. On a phone each table scrolls inside its card with a "swipe"
    hint. On desktop the last column or two also need a scroll inside the card (cosmetic).
  - Final past weeks (`/api/rankings/week/1`, `/2`): MISS on the first request, then
    `x-vercel-cache: HIT`.
  - Re-checked 2026-11-07 with GET: `/healthz` 200; weeks 1 and 2 send
    `cache-control: public, max-age=86400` (the final headers), MISS then HIT; season and
    league send `public, max-age=60`, MISS then HIT; `?refresh=1` on
    `/api/rankings/week/current` and `/api/league` returns `no-store`.
- **GitHub repo:** public since 2026-10-13, so it can use rulesets on the free plan. The ruleset
  "Protect main" (id 25037399) is active on the default branch.

To deploy a preview by hand (uploads only the build output, never source or `.env`):

```sh
npx vercel@latest build && npx vercel@latest deploy --prebuilt
npx vercel@latest curl https://<preview-url>/healthz   # previews are protected; this authenticates
```

## Cutover from Cloud Run (done 2026-10-13)

1. Created the Vercel project, added the env vars and checked the `stability-refactor`
   preview.
2. Merged PR #1 to `main` (`9eaf5b3`). Vercel deployed it to production. No Cloud Build ran.
3. Smoke-tested production: `/healthz` 200 `ok`, `/` serves the app, the `/api/*` endpoints
   return a clean 503 JSON (Yahoo access pending) with `no-store`, and unknown `/api` paths
   return 404 JSON.
4. Deleted the old GCP resources in project `mutombo-heavenly-block-party`: Cloud Build
   trigger `aa70e010-…` (global), Cloud Run services `mutombos-heavenly-data` and `helloworld`
   (`us-west1`), and Artifact Registry repos `cloud-run-source-deploy` and
   `mutombos-heavenly-data` (`us-west1`). Nothing in this app uses GCP any more.
