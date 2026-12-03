import pytest
import requests

from app.errors import YahooAccessDenied, YahooTokenRejected, YahooUnavailable
from app.yahoo_http import API_BASE, TOKEN_URL, FallbackHttp, YahooHttp


class FakeResponse:
    def __init__(self, status, body=None, text=None):
        self.status_code = status
        self._body = body
        self.text = text if text is not None else ""

    def json(self):
        if self._body is None:
            raise ValueError("not json")
        return self._body


class FakeSession:
    """Returns queued responses (or raises queued exceptions) and records calls."""

    def __init__(self, posts=(), gets=()):
        self.posts = list(posts)
        self.gets = list(gets)
        self.post_calls = []
        self.get_calls = []

    def _next(self, queue):
        item = queue.pop(0)
        if isinstance(item, Exception):
            raise item
        if callable(item):
            return item()
        return item

    def post(self, url, **kwargs):
        self.post_calls.append((url, kwargs))
        return self._next(self.posts)

    def get(self, url, **kwargs):
        self.get_calls.append((url, kwargs))
        return self._next(self.gets)


def token(access="t1", refresh=None, expires_in=3600):
    body = {"access_token": access, "token_type": "bearer", "expires_in": expires_in}
    if refresh:
        body["refresh_token"] = refresh
    return FakeResponse(200, body)


class Clock:
    def __init__(self, now=0.0):
        self.now = now

    def __call__(self):
        return self.now


def make(session, clock=None):
    return YahooHttp("key", "secret", "r-secret", session=session, clock=clock or Clock())


def test_first_call_fetches_token_then_data():
    session = FakeSession(posts=[token()], gets=[FakeResponse(200, {"ok": 1})])
    assert make(session).get_json("league/nba.l.1") == {"ok": 1}

    (post_url, post_kwargs), = session.post_calls
    assert post_url == TOKEN_URL
    assert post_kwargs["auth"] == ("key", "secret")
    assert post_kwargs["data"] == {"grant_type": "refresh_token", "refresh_token": "r-secret",
                                   "redirect_uri": "oob"}
    assert post_kwargs["timeout"] == 10.0

    (get_url, get_kwargs), = session.get_calls
    assert get_url == API_BASE + "league/nba.l.1"
    assert get_kwargs["params"] == {"format": "json"}
    assert get_kwargs["headers"]["Authorization"] == "Bearer t1"
    assert get_kwargs["timeout"] == 10.0


def test_token_reused_until_60s_before_expiry():
    clock = Clock()
    session = FakeSession(posts=[token("t1"), token("t2")],
                          gets=[FakeResponse(200, {})] * 3)
    http = make(session, clock)
    http.get_json("a")
    clock.now = 3539
    http.get_json("b")
    assert len(session.post_calls) == 1
    clock.now = 3541
    http.get_json("c")
    assert len(session.post_calls) == 2
    assert session.get_calls[-1][1]["headers"]["Authorization"] == "Bearer t2"


def test_new_refresh_token_is_used_next_time():
    clock = Clock()
    session = FakeSession(posts=[token("t1", refresh="r-new"), token("t2")],
                          gets=[FakeResponse(200, {})] * 2)
    http = make(session, clock)
    http.get_json("a")
    clock.now = 4000
    http.get_json("b")
    assert session.post_calls[1][1]["data"]["refresh_token"] == "r-new"


def test_401_renews_token_and_retries_once():
    session = FakeSession(posts=[token("t1"), token("t2")],
                          gets=[FakeResponse(401, {}), FakeResponse(200, {"ok": 1})])
    assert make(session).get_json("a") == {"ok": 1}
    assert len(session.post_calls) == 2
    assert len(session.get_calls) == 2
    assert session.get_calls[1][1]["headers"]["Authorization"] == "Bearer t2"


def test_repeated_401_raises():
    session = FakeSession(posts=[token("t1"), token("t2")],
                          gets=[FakeResponse(401, {}), FakeResponse(401, {})])
    with pytest.raises(YahooUnavailable, match="401"):
        make(session).get_json("a")
    assert len(session.get_calls) == 2


def test_retry_once_on_timeout():
    session = FakeSession(posts=[token()],
                          gets=[requests.Timeout("slow"), FakeResponse(200, {"ok": 1})])
    assert make(session).get_json("a") == {"ok": 1}
    assert len(session.get_calls) == 2


def test_retry_once_on_connection_error_then_raise():
    session = FakeSession(posts=[token()],
                          gets=[requests.ConnectionError("x"), requests.ConnectionError("y")])
    with pytest.raises(YahooUnavailable):
        make(session).get_json("a")
    assert len(session.get_calls) == 2


def test_retry_once_on_500_then_raise():
    session = FakeSession(posts=[token()], gets=[FakeResponse(500, {}), FakeResponse(503, {})])
    with pytest.raises(YahooUnavailable, match="503"):
        make(session).get_json("a")
    assert len(session.get_calls) == 2


def test_999_not_retried():
    session = FakeSession(posts=[token()], gets=[FakeResponse(999, None)])
    with pytest.raises(YahooUnavailable, match="999"):
        make(session).get_json("a")
    assert len(session.get_calls) == 1


def test_404_raises_without_retry():
    session = FakeSession(posts=[token()], gets=[FakeResponse(404, {})])
    with pytest.raises(YahooUnavailable, match="404"):
        make(session).get_json("league/x")
    assert len(session.get_calls) == 1


def test_invalid_json_raises_unavailable():
    session = FakeSession(posts=[token()], gets=[FakeResponse(200, None, text="<html>")])
    with pytest.raises(YahooUnavailable):
        make(session).get_json("a")


def test_token_refresh_failure_raises_unavailable():
    session = FakeSession(posts=[FakeResponse(400, {"error": "invalid_grant"})])
    with pytest.raises(YahooUnavailable) as exc:
        make(session).get_json("a")
    assert session.get_calls == []
    assert "r-secret" not in str(exc.value)


def test_token_endpoint_timeout_raises_unavailable():
    session = FakeSession(posts=[requests.Timeout("slow")])
    with pytest.raises(YahooUnavailable):
        make(session).get_json("a")


def test_failed_token_refresh_not_retried_for_30s():
    clock = Clock()
    session = FakeSession(posts=[FakeResponse(400, {"error": "invalid_grant"}), token()],
                          gets=[FakeResponse(200, {"ok": 1})])
    http = make(session, clock)
    for _ in range(3):
        with pytest.raises(YahooUnavailable):
            http.get_json("a")
    assert len(session.post_calls) == 1
    clock.now += 31
    assert http.get_json("a") == {"ok": 1}
    assert len(session.post_calls) == 2


def test_401_after_another_request_renewed_reuses_new_token():
    """Concurrent 401s for the same rejected token renew it once, not once per request."""
    session = FakeSession(posts=[token("t1"), token("t2")])
    http = make(session)

    def first_response():
        # While this request is in flight, another request gets a 401 and renews the token.
        session.gets[:0] = [FakeResponse(401, {}), FakeResponse(200, {"other": 1})]
        assert http.get_json("other") == {"other": 1}
        return FakeResponse(401, {})

    session.gets = [first_response, FakeResponse(200, {"ok": 1})]
    assert http.get_json("league/nba.l.1") == {"ok": 1}
    assert len(session.post_calls) == 2
    assert session.get_calls[-1][1]["headers"]["Authorization"] == "Bearer t2"


@pytest.mark.parametrize("body", [
    {"access_token": "t1", "expires_in": None},
    {"access_token": "t1", "expires_in": "soon"},
    ["not", "a", "dict"],
    {"access_token": None},
])
def test_malformed_token_body_is_unavailable_and_cools_down(body):
    session = FakeSession(posts=[FakeResponse(200, body)])
    http = make(session)
    with pytest.raises(YahooUnavailable, match="unexpected body"):
        http.get_json("league/nba.l.1")
    with pytest.raises(YahooUnavailable, match="cooldown"):
        http.get_json("league/nba.l.1")
    assert len(session.post_calls) == 1
    assert session.get_calls == []


def test_failed_request_logs_yahoo_error_description(caplog):
    denied = {"error": {"lang": "en-us", "description": "This application is not authorized to perform this action."}}
    session = FakeSession(posts=[token()], gets=[FakeResponse(403, denied)])
    with pytest.raises(YahooUnavailable):
        make(session).get_json("league/nba.l.1")
    record, = [r for r in caplog.records if r.getMessage() == "Yahoo request failed"]
    assert record.status == 403
    assert record.yahoo_error == "This application is not authorized to perform this action."


def test_failed_request_logs_truncated_text_when_not_json(caplog):
    session = FakeSession(posts=[token()], gets=[FakeResponse(404, text="<error>" + "x" * 500)])
    with pytest.raises(YahooUnavailable):
        make(session).get_json("league/nba.l.1")
    record, = [r for r in caplog.records if r.getMessage() == "Yahoo request failed"]
    assert record.yahoo_error.startswith("<error>")
    assert len(record.yahoo_error) == 300


def test_token_refresh_rejection_logs_yahoo_error(caplog):
    rejected = {"error": "invalid_grant", "error_description": "Invalid refresh token"}
    session = FakeSession(posts=[FakeResponse(400, rejected)])
    with pytest.raises(YahooUnavailable):
        make(session).get_json("league/nba.l.1")
    record, = [r for r in caplog.records if r.getMessage() == "Yahoo token refresh rejected"]
    assert record.yahoo_error == "invalid_grant: Invalid refresh token"


def test_403_raises_access_denied():
    session = FakeSession(posts=[token()], gets=[FakeResponse(403, {})])
    with pytest.raises(YahooAccessDenied, match="403") as exc:
        make(session).get_json("league/454.l.37383")
    assert isinstance(exc.value, YahooUnavailable)
    assert len(session.get_calls) == 1


@pytest.mark.parametrize("status", [400, 401])
def test_rejected_refresh_token_raises_token_rejected(status):
    session = FakeSession(posts=[FakeResponse(status, {"error": "invalid_grant"})])
    with pytest.raises(YahooTokenRejected):
        make(session).get_json("a")


@pytest.mark.parametrize("failure", [FakeResponse(500, {}), FakeResponse(408, {}), FakeResponse(429, {}),
                                     requests.Timeout("slow")])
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
    with pytest.raises(YahooTokenRejected):  # cooldown: no second POST
        http.get_json("a")
    assert len(session.post_calls) == 1


def test_outage_kind_survives_cooldown():
    clock = Clock()
    session = FakeSession(posts=[requests.Timeout("slow")])
    http = make(session, clock)
    with pytest.raises(YahooUnavailable):
        http.get_json("a")
    clock.now += 10
    with pytest.raises(YahooUnavailable) as exc:  # cooldown: no second POST
        http.get_json("a")
    assert not isinstance(exc.value, YahooTokenRejected)
    assert len(session.post_calls) == 1


class Getter:
    """A JsonGetter stub: answers with (or raises) one queued item per call, recording paths."""

    def __init__(self, *items):
        self.items = list(items)
        self.paths = []

    def get_json(self, path):
        self.paths.append(path)
        item = self.items.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def test_primary_answer_never_calls_fallback():
    primary, fallback = Getter({"ok": 1}), Getter()
    assert FallbackHttp(primary, fallback).get_json("league/x") == {"ok": 1}
    assert fallback.paths == []


def test_primary_outage_does_not_fall_back():
    error = YahooUnavailable("down")
    primary, fallback = Getter(error), Getter()
    with pytest.raises(YahooUnavailable) as exc:
        FallbackHttp(primary, fallback).get_json("league/x")
    assert exc.value is error
    assert fallback.paths == []


def test_primary_token_rejected_does_not_fall_back():
    primary, fallback = Getter(YahooTokenRejected("revoked")), Getter()
    with pytest.raises(YahooTokenRejected):
        FallbackHttp(primary, fallback).get_json("league/x")
    assert fallback.paths == []


def test_primary_403_uses_fallback():
    primary, fallback = Getter(YahooAccessDenied("403")), Getter({"old": 1})
    assert FallbackHttp(primary, fallback).get_json("league/x") == {"old": 1}
    assert fallback.paths == ["league/x"]


def test_both_403_raises_access_denied():
    primary, fallback = Getter(YahooAccessDenied("403 owner")), Getter(YahooAccessDenied("403 friend"))
    with pytest.raises(YahooAccessDenied):
        FallbackHttp(primary, fallback).get_json("league/x")


def test_fallback_token_rejected_reads_as_no_access():
    primary_error = YahooAccessDenied("403 owner")
    primary, fallback = Getter(primary_error), Getter(YahooTokenRejected("revoked"))
    with pytest.raises(YahooAccessDenied) as exc:
        FallbackHttp(primary, fallback).get_json("league/x")
    assert exc.value is primary_error


def test_fallback_outage_stays_an_outage():
    primary, fallback = Getter(YahooAccessDenied("403")), Getter(YahooUnavailable("down"))
    with pytest.raises(YahooUnavailable) as exc:
        FallbackHttp(primary, fallback).get_json("league/x")
    assert not isinstance(exc.value, (YahooAccessDenied, YahooTokenRejected))


def test_fallback_logs_path_only(caplog):
    caplog.set_level("INFO", logger="app.yahoo_http")
    FallbackHttp(Getter(YahooAccessDenied("403")), Getter({"old": 1})).get_json("league/x")
    with pytest.raises(YahooAccessDenied):
        FallbackHttp(Getter(YahooAccessDenied("403")), Getter(YahooTokenRejected("no"))).get_json("league/x")
    used, rejected = caplog.records
    assert (used.levelname, used.getMessage(), used.path) == ("INFO", "Yahoo fallback account used", "league/x")
    assert (rejected.levelname, rejected.getMessage(), rejected.path) == (
        "WARNING", "Yahoo fallback token rejected", "league/x")
