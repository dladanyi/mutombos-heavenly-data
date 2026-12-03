# Fallback Yahoo Account Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** When Yahoo refuses the owner's account (HTTP 403), retry the request once with an
optional second account, so the season arrows reach seasons only that account can read.

**Architecture:** A `FallbackHttp` wrapper with the same `get_json(path)` as `YahooHttp`, built
in `create_app` only when `YAHOO_FALLBACK_REFRESH_TOKEN` is set. A new
`YahooTokenRejected(YahooUnavailable)` lets the wrapper tell a disconnected friend (end of
history) from an outage. `YahooClient` and the routes don't change.

**Tech Stack:** Python 3, Flask, requests, pytest.

**Spec:** `docs/specs/2026-12-02-fallback-account-design.md`

## Global Constraints

- Env var name: `YAHOO_FALLBACK_REFRESH_TOKEN`. Optional; an empty string counts as unset.
- The fallback uses the same `YAHOO_CONSUMER_KEY` / `YAHOO_CONSUMER_SECRET` as the owner.
- A request the owner answers never touches the fallback. Only `YahooAccessDenied` from the owner
  triggers it.
- Tokens never appear in logs, exception messages or responses.
- `YahooAccessDenied` and `YahooTokenRejected` both subclass `YahooUnavailable`. Catch the
  subclasses before the base class.
- Run backend tests with `cd backend && ../.venv/bin/python -m pytest -q`.
- Commit messages end with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.

## Review Focus

- **The owner's token is rejected (not a 403).** `YahooTokenRejected` from the primary must
  surface as an outage (503, as today) and must not fall back. Test in Task 2:
  `test_primary_token_rejected_does_not_fall_back`.
- **The friend disconnects mid-season.** The cooldown after a rejected renew must still raise
  `YahooTokenRejected`. Otherwise the next walk within 30 s reads it as an outage and marks the
  season list incomplete. Test in Task 1: `test_rejected_kind_survives_cooldown`.
- **Both accounts get a 403 on the oldest league.** The walk ends cleanly, and the "bad
  credential" check in `_league_or_denied` is still answered by the owner. Test in Task 2:
  `test_walk_ends_where_neither_account_has_access`.
- **The owner's credential breaks completely (403 everywhere).** Current-season requests are
  then retried as the friend and may be answered by the friend's account. That's acceptable: the
  spec's anti-goal covers requests the owner can answer. No extra test, but the reviewer should
  confirm nothing caches the friend's 403 as the owner's.
- **The new log lines carry only the path.** Test in Task 2: `test_fallback_logs_path_only`.

---

### Task 1: `YahooTokenRejected`, and a cooldown that keeps its kind

**Files:**
- Modify: `backend/app/errors.py`
- Modify: `backend/app/yahoo_http.py` (`_token`, `_renew`)
- Test: `backend/tests/test_yahoo_http.py`

**Interfaces:**
- Produces: `class YahooTokenRejected(YahooUnavailable)` in `app/errors.py`. Docstring: "Yahoo's
  token endpoint refused the refresh token (HTTP 4xx): revoked, expired or wrong app."
- Produces: `YahooHttp._renew` raises `YahooTokenRejected` when the token endpoint answers
  400–499 except 408 and 429, and plain `YahooUnavailable` for 408, 429, 5xx, timeouts and
  connection errors (as today). (408/429 added after the final review.)
  During the 30 s cooldown, `_token` raises the same class as the failure that started it.

- [ ] **Step 1: Write the failing tests**

```python
@pytest.mark.parametrize("status", [400, 401])
def test_rejected_refresh_token_raises_token_rejected(status):
    session = FakeSession(posts=[FakeResponse(status, {"error": "invalid_grant"})])
    with pytest.raises(YahooTokenRejected):
        make(session).get_json("a")

@pytest.mark.parametrize("failure", [FakeResponse(500, {}), requests.Timeout("slow")])
def test_token_endpoint_outage_is_not_token_rejected(failure):
    session = FakeSession(posts=[failure])
    with pytest.raises(YahooUnavailable) as exc:
        make(session).get_json("a")
    assert not isinstance(exc.value, YahooTokenRejected)

def test_rejected_kind_survives_cooldown():
    clock = Clock()
    session = FakeSession(posts=[FakeResponse(400, {"error": "invalid_grant"})])
    http = make(session, clock)
    with pytest.raises(YahooTokenRejected):
        http.get_json("a")
    clock.now += 10
    with pytest.raises(YahooTokenRejected):   # cooldown, no second POST
        http.get_json("a")
    assert len(session.post_calls) == 1

def test_outage_kind_survives_cooldown():
    # same shape with requests.Timeout first: the cooldown raises YahooUnavailable, not YahooTokenRejected
```

- [ ] **Step 2: Run them and see them fail**

Run: `cd backend && ../.venv/bin/python -m pytest -q tests/test_yahoo_http.py -k "rejected or outage"`
Expected: FAIL with `ImportError: cannot import name 'YahooTokenRejected'`.

- [ ] **Step 3: Implement**

Add the class to `errors.py`. In `_renew`, raise `YahooTokenRejected` for `400 <= status < 500`
and keep the existing log line. In `_token`, remember the failure's class (for example
`self._renew_failed_kind: type[YahooUnavailable]`) and raise that class during the cooldown,
with the existing message.

- [ ] **Step 4: Run the whole backend suite**

Run: `cd backend && ../.venv/bin/python -m pytest -q`
Expected: all pass. `test_failed_token_refresh_not_retried_for_30s` still passes, because
`YahooTokenRejected` is a `YahooUnavailable`.

- [ ] **Step 5: Commit**

```bash
git add backend/app/errors.py backend/app/yahoo_http.py backend/tests/test_yahoo_http.py
git commit -m "feat: tell a rejected Yahoo refresh token from an outage"
```

---

### Task 2: `FallbackHttp`

**Files:**
- Modify: `backend/app/yahoo_http.py` (new class at the end)
- Test: `backend/tests/test_yahoo_http.py` (wrapper unit tests)
- Test: `backend/tests/test_yahoo_client.py` (walk tests)

**Interfaces:**
- Consumes: `YahooTokenRejected` (Task 1); the `JsonGetter` protocol (`get_json(path) -> dict`).
- Produces: `class FallbackHttp` with `__init__(self, primary: JsonGetter, fallback: JsonGetter)`
  and `get_json(self, path: str) -> dict`. Attributes `primary` and `fallback` are public, so
  Task 3's factory test can check them.

Behaviour (from the spec):

| Primary | Fallback | Result |
|---|---|---|
| answers | not called | primary's answer |
| `YahooUnavailable` (not a 403) | not called | re-raise |
| `YahooAccessDenied` | answers | fallback's answer; info log `"Yahoo fallback account used"`, `extra={"path": path}` |
| `YahooAccessDenied` | `YahooAccessDenied` | raise the fallback's `YahooAccessDenied` |
| `YahooAccessDenied` | `YahooTokenRejected` | raise the **primary's** `YahooAccessDenied`; warning log `"Yahoo fallback token rejected"`, `extra={"path": path}` |
| `YahooAccessDenied` | other `YahooUnavailable` | re-raise the fallback's (outage) |

- [ ] **Step 1: Write the failing unit tests** in `test_yahoo_http.py`

Use a small stub `class Getter` (a queue of return values or exceptions, recording the paths it
was called with). Tests, one per table row:

- `test_primary_answer_never_calls_fallback`: the fallback's call list is empty.
- `test_primary_outage_does_not_fall_back`: `YahooUnavailable("down")` from the primary is
  re-raised, and the fallback isn't called.
- `test_primary_token_rejected_does_not_fall_back`: the same with `YahooTokenRejected`.
- `test_primary_403_uses_fallback`: returns the fallback's dict, and the fallback was called
  with the same path.
- `test_both_403_raises_access_denied`.
- `test_fallback_token_rejected_reads_as_no_access`: raises `YahooAccessDenied`, and
  `exc.value is primary_error`.
- `test_fallback_outage_stays_an_outage`: raises `YahooUnavailable`, which is neither
  `YahooAccessDenied` nor `YahooTokenRejected`.
- `test_fallback_logs_path_only` (caplog): the info record for a fallback answer, and the warning
  record for a rejected fallback token, have `record.path == "league/x"`, and their messages are
  exactly the fixed strings in the table. The wrapper never sees a token, so this is all it can
  leak.

- [ ] **Step 2: Run them and see them fail**

Run: `cd backend && ../.venv/bin/python -m pytest -q tests/test_yahoo_http.py -k fallback`
Expected: FAIL with `ImportError: cannot import name 'FallbackHttp'`.

- [ ] **Step 3: Implement `FallbackHttp` in `yahoo_http.py`**, following the table.

- [ ] **Step 4: Write the failing walk tests** in `test_yahoo_client.py`

Build the client on `FallbackHttp(owner, friend)`, where both are `FakeHttp()`. `owner` already
answers `OLDEST` with a 403. On `friend`, set `overrides[OLDEST]` to a copy of
`prev_league.json` with `season` set to the season before PREV's, `league_key` set to OLDEST's
key, and `renew` removed.

- `test_walk_reaches_seasons_only_the_fallback_can_read`: `seasons()` lists `[2026, 2025, 2024]`
  and `complete` is True. `friend.calls[OLDEST] == 1`, and `friend` was never called for
  `LEAGUE` or `PREV`.
- `test_walk_ends_where_neither_account_has_access`: with no override on `friend` (`FakeHttp`
  already answers `OLDEST` with a 403), `seasons()` lists
  `[2026, 2025]` and `complete` is True. The bad-credential check fetched `LEAGUE` from `owner`
  (`owner.calls[LEAGUE] == 2`) and never from `friend`.

- [ ] **Step 5: Run them.** Expected: PASS without further code changes. If they fail, the
  wrapper is wrong, not the client. Fix `FallbackHttp`.

Run: `cd backend && ../.venv/bin/python -m pytest -q tests/test_yahoo_client.py -k walk`

- [ ] **Step 6: Run the whole backend suite.** Expected: all pass.

- [ ] **Step 7: Commit**

```bash
git add backend/app/yahoo_http.py backend/tests/test_yahoo_http.py backend/tests/test_yahoo_client.py
git commit -m "feat: FallbackHttp retries a refused Yahoo request with a second account"
```

---

### Task 3: Config, app factory and docs

**Files:**
- Modify: `backend/app/config.py` (`Settings`, `load_settings`)
- Modify: `backend/app/__init__.py` (`create_app`)
- Modify: `docs/deployment.md`, `docs/architecture.md`, `docs/api.md`, `docs/decisions.md`
- Test: `backend/tests/test_config.py`, `backend/tests/test_api.py`

**Interfaces:**
- Consumes: `FallbackHttp(primary, fallback)` with public `.primary` / `.fallback` (Task 2).
- Produces: `Settings.fallback_refresh_token: str | None = None`, the last field with a default,
  so existing `Settings(...)` calls keep working.

- [ ] **Step 1: Write the failing tests**

In `test_config.py`:
- `test_fallback_token_is_optional`: `load_settings(REQUIRED).fallback_refresh_token is None`.
- `test_fallback_token_read_when_set`: `{**REQUIRED, "YAHOO_FALLBACK_REFRESH_TOKEN": "f"}` gives
  `"f"`.
- `test_empty_fallback_token_counts_as_unset`: `""` gives `None`.

In `test_api.py` (factory, no network: `YahooHttp.__init__` makes no calls):
- `test_factory_wraps_http_only_with_fallback_token`: call `create_app(settings=Settings("k",
  "s", "r", "123"))`, and the client's `_http` is a `YahooHttp`. With
  `fallback_refresh_token="f"` it's a `FallbackHttp` whose `.primary` and `.fallback` are both
  `YahooHttp`. Reaching into `_http` is fine in this test.

- [ ] **Step 2: Run them and see them fail**

Run: `cd backend && ../.venv/bin/python -m pytest -q tests/test_config.py tests/test_api.py -k "fallback or factory"`
Expected: FAIL (`unexpected keyword` / `AttributeError`).

- [ ] **Step 3: Implement.** `load_settings` reads the env var with `env.get(...) or None`. In
  `create_app`, build `YahooHttp(key, secret, settings.refresh_token)`. If
  `settings.fallback_refresh_token` is set, wrap it with
  `FallbackHttp(owner, YahooHttp(key, secret, settings.fallback_refresh_token))`.

- [ ] **Step 4: Run the whole backend suite.** Expected: all pass.

- [ ] **Step 5: Update the docs**
  - `deployment.md`: add a row to the env var table (`YAHOO_FALLBACK_REFRESH_TOKEN`, Sensitive: yes, "A second
    account's refresh token, used only when Yahoo refuses the first (older seasons)"). Add a
    subsection under "Refresh token", "Second account for older seasons": the friend opens the
    sign-in link from `get_refresh_token.py` during a call and sends the `code`. Store the
    printed token as Sensitive in Production and Preview, then redeploy. The friend can revoke
    access at any time, and the site then stops at the owner's oldest season. Link the friend
    instructions: https://claude.ai/artifact/PXvX5Ub4c1tZvo3NYiu6s3 (private until shared).
  - `architecture.md`: the auth paragraph mentions `FallbackHttp` and `YahooTokenRejected`.
  - `api.md`: the `renew` walk ends at a league **neither account** can read.
  - `decisions.md`: a 2026-12-02 entry covering the fallback on a 403 only, and approaches 2
    and 3 as rejected (one line each, from the spec).

- [ ] **Step 6: Refresh the graph**

Run (from the repo root): `graphify update .`
Expected: completes without errors.

- [ ] **Step 7: Commit**

```bash
git add backend/app/config.py backend/app/__init__.py backend/tests/test_config.py backend/tests/test_api.py docs/
git commit -m "feat: optional YAHOO_FALLBACK_REFRESH_TOKEN wires in the second account"
```

---

## After the branch is merged (not part of the build)

1. Get the friend's token with `get_refresh_token.py` and set `YAHOO_FALLBACK_REFRESH_TOKEN` in
   Vercel (Production + Preview, Sensitive). Redeploy.
2. Check that `/api/seasons` lists 2024-25, and that Full Season and Star Power reach it with ‹.
3. In the runtime logs, query "fallback" and look for `Yahoo fallback account used` lines.
