import re
import time

import pytest

from app import create_app
from app.cache import CacheResult
from app.errors import YahooAccessDenied, YahooUnavailable
from app.errors import YahooFormatError
from app.parsing import LeagueInfo, MatchupResult, RankedPlayer, Standing, TeamStats
from app.yahoo_client import SeasonRef

FETCHED_AT = 1_791_000_000.0  # 2026-10-03T04:00:00Z


def result(stale=False, throttled=False, final=False):
    return CacheResult(data=None, fetched_at=FETCHED_AT, stale=stale, refresh_throttled=throttled, final=final)


TEAMS = [
    TeamStats("k.1", "Alpha", {"12": "100", "5": ".500", "9004003": "50/100", "19": "10"}),
    TeamStats("k.2", "Beta", {"12": "90", "5": ".400", "9004003": "40/100", "19": "12"}),
]


class FakeClient:
    def __init__(self):
        self.league_info = LeagueInfo("Mutombo's Heavenly Block Party", current_week=7, start_week=1, end_week=21)
        self.league_result = result()
        self.stats_result = result()
        self.state = "current"
        self.results = {"k.1": MatchupResult("W", 5, 3, 1, "k.2", "Beta"),
                        "k.2": MatchupResult("L", 3, 5, 1, "k.1", "Alpha")}
        # Final by default so the existing final-week header tests only depend on stats_result.
        self.results_result = result(final=True)
        self.results_error = None
        self.season_refs = [SeasonRef(2026, "478.l.1", True, False), SeasonRef(2025, "466.l.1", False, True)]
        self.seasons_complete = True
        self.seasons_result = result()
        self.walk_results = None
        self.top = [RankedPlayer(1, "p.1", "Victor Wembanyama", "SAS", "C", "team", "k.2"),
                    RankedPlayer(2, "p.2", "Free Agent", "BOS", "PG", "freeagents", None)]
        self.top_result = result()
        self.past_top_result = result(final=True)
        self.standing_rows = [Standing(2, "k.2", "Beta", 90, 88, 2, 0.506, 1),
                          Standing(1, "k.1", "Alpha", 100, 78, 2, 0.561, 3)]
        self.standings_result = result(final=True)
        self.current_standings_result = result()
        self.standings_error = None
        self.final_stats_result = result(final=True)
        self.error = None
        self.past_error = None  # raised only by the past-league fetches (not the season walk)
        self.current_readable = True  # what current_league_readable() answers
        self.week_teams = {}  # week -> teams; default TEAMS
        self.week_stats_errors = {}  # week -> exception
        self.results_errors = {}  # week -> exception
        self.current_week_state = "current"
        self.fetch_delay = 0.0  # seconds each week_stats / week_results call takes
        self.calls = []

    def _maybe_fail(self):
        if self.error:
            raise self.error

    def league(self, refresh=False):
        self.calls.append(("league", refresh))
        self._maybe_fail()
        return self.league_info, self.league_result

    def season_stats(self, refresh=False):
        self.calls.append(("season", refresh))
        self._maybe_fail()
        return TEAMS, self.stats_result

    def week_stats(self, week, current_week, refresh=False):
        self.calls.append(("week", week, current_week, refresh))
        self._maybe_fail()
        time.sleep(self.fetch_delay)
        if week in self.week_stats_errors:
            raise self.week_stats_errors[week]
        return self.week_teams.get(week, TEAMS), self.stats_result, self.state

    def week_state(self, week, current_week):
        self.calls.append(("week_state", week, current_week))
        return self.current_week_state if week == current_week else "final"

    def seasons(self, refresh=False):
        self.calls.append(("seasons", refresh))
        self._maybe_fail()
        return self.season_refs, self.seasons_complete, self.walk_results or [self.seasons_result]

    def top_players(self, refresh=False):
        self.calls.append(("top_players", refresh))
        self._maybe_fail()
        return self.top, self.top_result

    def season_top_players(self, league_key, finished, refresh=False):
        self.calls.append(("season_top_players", league_key, finished, refresh))
        self._maybe_fail()
        if self.past_error:
            raise self.past_error
        return self.top, self.past_top_result

    def season_teams(self, league_key, finished, refresh=False):
        self.calls.append(("season_teams", league_key, finished, refresh))
        self._maybe_fail()
        return TEAMS, self.final_stats_result

    def current_league_readable(self):
        self.calls.append(("current_league_readable",))
        return self.current_readable

    def standings(self, refresh=False):
        self.calls.append(("standings", refresh))
        if self.standings_error:
            raise self.standings_error
        return self.standing_rows, self.current_standings_result

    def final_season(self, league_key, finished, refresh=False):
        self.calls.append(("final_season", league_key, finished, refresh))
        if self.past_error:
            raise self.past_error
        return self.standing_rows, self.standings_result, TEAMS, self.final_stats_result

    def week_results(self, week, state, refresh=False):
        self.calls.append(("results", week, state, refresh))
        if self.results_error:
            raise self.results_error
        time.sleep(self.fetch_delay)
        if week in self.results_errors:
            raise self.results_errors[week]
        return self.results, self.results_result


@pytest.fixture
def client():
    return FakeClient()


@pytest.fixture
def static_dir(tmp_path):
    (tmp_path / "index.html").write_text("<html>app</html>")
    (tmp_path / "assets").mkdir()
    (tmp_path / "assets" / "app.js").write_text("console.log(1)")
    return tmp_path


@pytest.fixture
def http(client, static_dir):
    return create_app(client=client, static_dir=static_dir).test_client()


def headers(response):
    return response.headers.get("Cache-Control"), response.headers.get("Vercel-CDN-Cache-Control")


SHORT = ("public, max-age=60", "max-age=60")
NO_STORE = ("no-store", "no-store")


def test_healthz(http, client):
    response = http.get("/healthz")
    assert (response.status_code, response.get_data(as_text=True)) == (200, "ok")
    assert headers(response) == NO_STORE
    assert client.calls == []


def test_league_shape(http):
    response = http.get("/api/league")
    body = response.get_json()
    assert set(body) == {"name", "current_week", "start_week", "end_week", "categories"}
    assert (body["current_week"], body["start_week"], body["end_week"]) == (7, 1, 21)
    assert body["categories"][6] == {"key": "FG%", "higher_is_better": True, "detail_label": "FGM/FGA"}
    assert body["categories"][8] == {"key": "TO", "higher_is_better": False}
    assert headers(response) == SHORT


def test_season_rankings_shape(http):
    response = http.get("/api/rankings/season")
    body = response.get_json()
    assert (body["scope"], body["week"], body["stale"], body["refresh_throttled"]) == ("season", None, False, False)
    assert len(body["categories"]) == 9
    assert body["teams"][0]["name"] == "Alpha"
    assert body["teams"][0]["stats"]["FG%"] == {"value": 0.5, "rank": 1, "detail": "50/100"}
    assert headers(response) == SHORT


def test_current_week_resolves_number(http, client):
    response = http.get("/api/rankings/week/current")
    body = response.get_json()
    assert (body["scope"], body["week"]) == ("week", 7)
    assert ("week", 7, 7, False) in client.calls
    assert headers(response) == SHORT


def test_week_cache_headers_by_state(http, client):
    client.state = "settling"
    assert headers(http.get("/api/rankings/week/6")) == ("public, max-age=300", "max-age=3600")
    client.state = "final"
    client.stats_result = result(final=True)
    assert headers(http.get("/api/rankings/week/3")) == ("public, max-age=86400", "max-age=31536000")


def test_stale_and_errors_not_cached(http, client):
    client.stats_result = result(stale=True)
    response = http.get("/api/rankings/season")
    assert response.get_json()["stale"] is True
    assert headers(response) == NO_STORE
    assert headers(http.get("/api/rankings/week/99")) == NO_STORE
    client.error = YahooUnavailable("down")
    assert headers(http.get("/api/league")) == NO_STORE


def test_refresh_passes_flag_and_no_store(http, client):
    response = http.get("/api/rankings/week/6?refresh=1")
    assert ("week", 6, 7, True) in client.calls
    assert headers(response) == NO_STORE
    http.get("/api/rankings/season?refresh=1")
    assert ("season", True) in client.calls


def test_refresh_throttled_flag(http, client):
    client.stats_result = result(throttled=True)
    assert http.get("/api/rankings/season?refresh=1").get_json()["refresh_throttled"] is True


@pytest.mark.parametrize("week", ["8", "0", "abc", "-1", "7.5", "%C2%B2"])
def test_out_of_range_week_404(http, week):
    response = http.get(f"/api/rankings/week/{week}")
    assert response.status_code == 404
    assert response.get_json() == {"error": "not_found"}


def test_week_one_has_no_previous(http, client):
    client.league_info = LeagueInfo("L", current_week=1, start_week=1, end_week=21)
    assert http.get("/api/rankings/week/0").status_code == 404
    assert http.get("/api/rankings/week/current").get_json()["week"] == 1


def test_yahoo_unavailable_503_json(http, client):
    client.error = YahooUnavailable("Yahoo returned HTTP 403 for league/x")
    response = http.get("/api/rankings/season")
    assert response.status_code == 503
    assert response.get_json()["error"] == "yahoo_unavailable"


def test_stale_flag_propagates(http, client):
    client.league_result = result(stale=True)
    assert http.get("/api/rankings/week/current").get_json()["stale"] is True


def test_unexpected_error_500_json(http, client):
    client.error = RuntimeError("bug")
    response = http.get("/api/league")
    assert response.status_code == 500
    assert response.get_json() == {"error": "internal", "message": "Internal error"}


def test_unknown_api_path_404_json(http):
    response = http.get("/api/nope")
    assert response.status_code == 404
    assert response.get_json() == {"error": "not_found"}


def test_spa_fallback_and_static_file(http):
    assert http.get("/").get_data(as_text=True) == "<html>app</html>"
    assert http.get("/some/page").get_data(as_text=True) == "<html>app</html>"
    assert http.get("/assets/app.js").get_data(as_text=True) == "console.log(1)"


def test_missing_frontend_build_404_json(client, tmp_path):
    response = create_app(client=client, static_dir=tmp_path / "missing").test_client().get("/")
    assert response.status_code == 404
    assert response.get_json() == {"error": "not_found"}


def test_fetched_at_iso_utc(http):
    fetched_at = http.get("/api/rankings/season").get_json()["fetched_at"]
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", fetched_at)
    assert fetched_at == "2026-10-03T04:00:00Z"


def test_final_state_with_non_final_entry_gets_settling_headers(http, client):
    # Fetched while settling (1 h entry), served after the week turned final: must not be CDN-cached for a year.
    client.state = "final"
    client.stats_result = result(final=False)
    assert headers(http.get("/api/rankings/week/3")) == ("public, max-age=300", "max-age=3600")
    client.stats_result = result(final=True)
    assert headers(http.get("/api/rankings/week/3")) == ("public, max-age=86400", "max-age=31536000")


@pytest.mark.parametrize("alias", ["current", "previous"])
@pytest.mark.parametrize("state", ["settling", "final"])
def test_week_aliases_never_get_long_cdn_headers(http, client, alias, state):
    """An alias points at a different week after each rollover, so it keeps the 60 s headers."""
    client.state = state
    client.stats_result = result(final=state == "final")
    assert headers(http.get(f"/api/rankings/week/{alias}")) == SHORT


def test_previous_week_resolves_number(http, client):
    body = http.get("/api/rankings/week/previous").get_json()
    assert body["week"] == 6
    assert ("week", 6, 7, False) in client.calls


def test_previous_week_404_in_first_week(http, client):
    client.league_info = LeagueInfo("L", current_week=3, start_week=3, end_week=21)
    response = http.get("/api/rankings/week/previous")
    assert response.status_code == 404
    assert response.get_json() == {"error": "not_found"}


@pytest.mark.parametrize("state", ["current", "settling", "final"])
def test_week_body_reports_state(http, client, state):
    client.state = state
    assert http.get("/api/rankings/week/6").get_json()["state"] == state


def rows_by_name(response):
    return {t["name"]: t for t in response.get_json()["teams"]}


def test_current_week_rows_carry_live_matchup(http, client):
    client.results = {"k.1": MatchupResult(None, 7, 2, 0, "k.2", "Beta"),
                      "k.2": MatchupResult(None, 2, 7, 0, "k.1", "Alpha")}
    teams = rows_by_name(http.get("/api/rankings/week/current?refresh=1"))
    assert ("results", 7, "current", True) in client.calls
    assert teams["Alpha"]["result"] == {"outcome": None, "wins": 7, "losses": 2, "ties": 0,
                                        "opponent": {"team_key": "k.2", "name": "Beta"}}


@pytest.mark.parametrize("state", ["settling", "final"])
def test_finished_week_rows_carry_results(http, client, state):
    client.state = state
    teams = rows_by_name(http.get("/api/rankings/week/previous?refresh=1"))
    assert ("results", 6, state, True) in client.calls
    assert teams["Alpha"]["result"] == {"outcome": "W", "wins": 5, "losses": 3, "ties": 1,
                                        "opponent": {"team_key": "k.2", "name": "Beta"}}
    assert teams["Beta"]["result"]["outcome"] == "L"


def test_team_without_matchup_gets_null_result(http, client):
    client.state = "final"
    client.results = {}
    assert all(t["result"] is None for t in rows_by_name(http.get("/api/rankings/week/3")).values())


@pytest.mark.parametrize("error", [YahooUnavailable("down"), YahooFormatError("shape")])
def test_results_failure_keeps_rankings_and_is_not_cached(http, client, error):
    client.state = "final"
    client.stats_result = result(final=True)
    client.results_error = error
    response = http.get("/api/rankings/week/3")
    assert response.status_code == 200
    assert all(t["result"] is None for t in rows_by_name(response).values())
    assert headers(response) == NO_STORE


def test_final_week_needs_final_results_for_long_cdn_cache(http, client):
    client.state = "final"
    client.stats_result = result(final=True)
    client.results_result = result(final=False)
    assert headers(http.get("/api/rankings/week/3")) == ("public, max-age=300", "max-age=3600")


def test_stale_results_mark_response_stale(http, client):
    client.state = "settling"
    client.results_result = result(stale=True)
    response = http.get("/api/rankings/week/6")
    assert response.get_json()["stale"] is True
    assert headers(response) == NO_STORE


FINAL = ("public, max-age=86400", "max-age=31536000")


def test_seasons_list_shape_and_short_headers(http):
    response = http.get("/api/seasons")
    assert response.get_json() == {"seasons": [
        {"season": 2026, "league_key": "478.l.1", "current": True, "finished": False},
        {"season": 2025, "league_key": "466.l.1", "current": False, "finished": True}], "complete": True}
    assert headers(response) == SHORT


def test_seasons_list_incomplete_is_no_store(http, client):
    client.seasons_complete = False
    response = http.get("/api/seasons")
    assert response.get_json()["complete"] is False
    assert headers(response) == NO_STORE


def test_past_season_body(http, client):
    body = http.get("/api/seasons/2025").get_json()
    assert (body["season"], body["league_key"], body["stale"]) == (2025, "466.l.1", False)
    assert body["fetched_at"] == "2026-10-03T04:00:00Z"
    assert [s["rank"] for s in body["standings"]] == [1, 2]
    assert body["standings"][0] == {"rank": 1, "team_key": "k.1", "name": "Alpha", "wins": 100, "losses": 78,
                                    "ties": 2, "percentage": 0.561, "playoff_seed": 3}
    assert [t["name"] for t in body["teams"]] == ["Alpha", "Beta"]
    assert [c["key"] for c in body["categories"]][0] == "PTS"
    assert ("final_season", "466.l.1", True, False) in client.calls


def test_past_season_final_headers_only_when_both_final(http, client):
    assert headers(http.get("/api/seasons/2025")) == FINAL
    client.final_stats_result = result(final=False)
    assert headers(http.get("/api/seasons/2025")) == SHORT
    client.final_stats_result = result(final=True)
    client.standings_result = result(final=False)
    assert headers(http.get("/api/seasons/2025")) == SHORT


def test_current_in_progress_season_404(http):
    response = http.get("/api/seasons/2026")
    assert response.status_code == 404 and response.get_json() == {"error": "not_found"}


def test_current_finished_season_served(http, client):
    client.season_refs = [SeasonRef(2026, "478.l.1", True, True), client.season_refs[1]]
    response = http.get("/api/seasons/2026")
    assert response.status_code == 200 and response.get_json()["season"] == 2026
    assert ("final_season", "478.l.1", True, False) in client.calls


@pytest.mark.parametrize("season", ["abc", "2025-26", "1999", "-1", "9" * 5000, "٢٠٢٥", "02025"])
def test_bad_season_404(http, season):
    response = http.get(f"/api/seasons/{season}")
    assert response.status_code == 404 and response.get_json() == {"error": "not_found"}


def test_unknown_season_while_incomplete_503(http, client):
    client.seasons_complete = False
    response = http.get("/api/seasons/2024")
    assert response.status_code == 503 and response.get_json()["error"] == "yahoo_unavailable"


def test_stale_season_no_store(http, client):
    client.standings_result = result(stale=True, final=True)
    response = http.get("/api/seasons/2025")
    assert response.get_json()["stale"] is True
    assert headers(response) == NO_STORE


def test_older_seasons_do_not_mark_a_requested_season_stale(http, client):
    client.season_refs = client.season_refs + [SeasonRef(2019, "390.l.1", False, True)]
    client.walk_results = [result(), result(), result(stale=True)]
    response = http.get("/api/seasons/2025")
    assert response.get_json()["stale"] is False
    assert headers(response) == FINAL


def test_season_rows_carry_record(http, client):
    teams = rows_by_name(http.get("/api/rankings/season?refresh=1"))
    assert teams["Alpha"]["record"] == {"wins": 100, "losses": 78, "ties": 2}
    assert teams["Beta"]["record"] == {"wins": 90, "losses": 88, "ties": 2}
    assert ("standings", True) in client.calls


def test_season_team_missing_from_standings_gets_null_record(http, client):
    client.standing_rows = [s for s in client.standing_rows if s.name == "Alpha"]
    assert rows_by_name(http.get("/api/rankings/season"))["Beta"]["record"] is None


@pytest.mark.parametrize("error", [YahooUnavailable("down"), YahooFormatError("shape")])
def test_season_record_failure_keeps_rankings_and_is_not_cached(http, client, error):
    client.standings_error = error
    response = http.get("/api/rankings/season")
    assert response.status_code == 200
    assert all(t["record"] is None for t in rows_by_name(response).values())
    assert headers(response) == NO_STORE


def test_stale_standings_mark_season_stale(http, client):
    client.current_standings_result = result(stale=True)
    response = http.get("/api/rankings/season")
    assert response.get_json()["stale"] is True and headers(response) == NO_STORE


STARS = ("public, max-age=300", "max-age=3600")


def test_stars_body_and_headers(http, client):
    response = http.get("/api/stars")
    body = response.get_json()
    assert body["levels"] == [10, 25, 50] and body["stale"] is False
    assert [(t["name"], t["place"], t["counts"]["10"]) for t in body["teams"]] == [("Beta", 1, 1), ("Alpha", 2, 0)]
    assert body["teams"][0]["players"][0]["name"] == "Victor Wembanyama"
    assert [u["name"] for u in body["unowned"]] == ["Free Agent"]
    assert body["fetched_at"] == "2026-10-03T04:00:00Z"
    assert headers(response) == STARS


def test_stars_refresh_and_stale_no_store(http, client):
    response = http.get("/api/stars?refresh=1")
    assert ("top_players", True) in client.calls and headers(response) == NO_STORE
    client.top_result = result(stale=True)
    response = http.get("/api/stars")
    assert response.get_json()["stale"] is True and headers(response) == NO_STORE


def test_stars_yahoo_down_503(http, client):
    client.error = YahooUnavailable("down")
    assert http.get("/api/stars").status_code == 503


def test_past_stars_body_and_final_headers(http, client):
    response = http.get("/api/stars/2025")
    body = response.get_json()
    assert (body["season"], body["league_key"], body["stale"]) == (2025, "466.l.1", False)
    assert body["levels"] == [10, 25, 50] and body["fetched_at"] == "2026-10-03T04:00:00Z"
    assert [(t["name"], t["place"]) for t in body["teams"]] == [("Beta", 1), ("Alpha", 2)]
    assert [u["name"] for u in body["unowned"]] == ["Free Agent"]
    assert ("season_top_players", "466.l.1", True, False) in client.calls
    assert ("season_teams", "466.l.1", True, False) in client.calls
    assert headers(response) == FINAL


def test_past_stars_refresh_reaches_both_fetches(http, client):
    http.get("/api/stars/2025?refresh=1")
    assert ("season_top_players", "466.l.1", True, True) in client.calls
    assert ("season_teams", "466.l.1", True, True) in client.calls


def test_past_stars_final_headers_only_when_both_final(http, client):
    client.past_top_result = result(final=False)
    assert headers(http.get("/api/stars/2025")) == STARS
    client.past_top_result = result(final=True)
    client.final_stats_result = result(final=False)
    assert headers(http.get("/api/stars/2025")) == STARS


def test_past_stars_current_in_progress_404(http):
    response = http.get("/api/stars/2026")
    assert response.status_code == 404 and response.get_json() == {"error": "not_found"}


def test_past_stars_current_finished_served(http, client):
    client.season_refs = [SeasonRef(2026, "478.l.1", True, True), client.season_refs[1]]
    assert http.get("/api/stars/2026").get_json()["season"] == 2026
    assert ("season_top_players", "478.l.1", True, False) in client.calls


@pytest.mark.parametrize("season", ["abc", "1999", "9" * 5000, "٢٠٢٥"])
def test_past_stars_bad_season_404(http, season):
    assert http.get(f"/api/stars/{season}").status_code == 404


def test_past_stars_unknown_season_while_incomplete_503(http, client):
    client.seasons_complete = False
    assert http.get("/api/stars/2024").status_code == 503


def test_past_stars_stale_no_store(http, client):
    client.past_top_result = result(stale=True, final=True)
    response = http.get("/api/stars/2025")
    assert response.get_json()["stale"] is True and headers(response) == NO_STORE


def test_past_stars_yahoo_down_503(http, client):
    client.error = YahooUnavailable("down")
    assert http.get("/api/stars/2025").status_code == 503


def test_week_rows_carry_all_play(http):
    body = http.get("/api/rankings/week/current").get_json()
    alpha = next(t for t in body["teams"] if t["team_key"] == "k.1")
    assert alpha["all_play"]["place"] == 1
    # Alpha wins PTS, FG% and TO; the other 6 categories are missing for both teams, so they tie.
    assert alpha["all_play"]["vs"]["k.2"] == {"wins": 3, "losses": 0, "ties": 6}


def test_season_rows_have_no_all_play(http):
    body = http.get("/api/rankings/season").get_json()
    assert all("all_play" not in t for t in body["teams"])


def test_allplay_season_counts_completed_weeks_only(http, client):
    body = http.get("/api/allplay/season").get_json()
    assert body["scope"] == "allplay-season"
    assert (body["weeks"], body["first_week"], body["last_week"]) == (6, 1, 6)
    assert sorted(c[1] for c in client.calls if c[0] == "week") == [1, 2, 3, 4, 5, 6]
    assert body["teams"][0]["team_key"] == "k.1" and body["teams"][0]["wins"] == 6
    assert body["teams"][0]["record"] == {"wins": 30, "losses": 18, "ties": 6}
    assert body["fetched_at"] == "2026-10-03T04:00:00Z"


def test_allplay_season_includes_last_week_after_season(http, client):
    client.league_info = LeagueInfo("L", current_week=21, start_week=1, end_week=21)
    client.current_week_state = "settling"
    assert http.get("/api/allplay/season").get_json()["last_week"] == 21


def test_allplay_season_week_one_is_empty(http, client):
    client.league_info = LeagueInfo("L", current_week=1, start_week=1, end_week=21)
    body = http.get("/api/allplay/season").get_json()
    assert body["weeks"] == 0 and body["teams"] == []
    assert body["first_week"] is None and body["last_week"] is None


def test_allplay_season_failed_week_stats_is_503(http, client):
    client.week_stats_errors = {3: YahooUnavailable("down")}
    assert http.get("/api/allplay/season").status_code == 503


def test_allplay_season_failed_scoreboard_blanks_record_and_luck(http, client):
    client.results_errors = {2: YahooUnavailable("down")}
    resp = http.get("/api/allplay/season")
    assert resp.status_code == 200
    assert all(t["record"] is None and t["luck"] is None for t in resp.get_json()["teams"])
    assert resp.headers["Cache-Control"] == "no-store"


def test_allplay_season_headers_and_refresh(http, client):
    assert http.get("/api/allplay/season").headers["Cache-Control"] == "public, max-age=60"
    client.calls.clear()
    resp = http.get("/api/allplay/season?refresh=1")
    assert resp.headers["Cache-Control"] == "no-store"
    fetches = [c for c in client.calls if c[0] in ("week", "results")]
    assert fetches and all(c[-1] is True for c in fetches)


def test_allplay_season_stale_input_is_no_store(http, client):
    client.results_result = result(stale=True)
    resp = http.get("/api/allplay/season")
    assert resp.get_json()["stale"] is True
    assert resp.headers["Cache-Control"] == "no-store"


def test_allplay_season_refresh_throttled_only_when_every_live_input_is(http, client):
    client.stats_result = result(throttled=True)
    client.results_result = result(throttled=True)
    assert http.get("/api/allplay/season?refresh=1").get_json()["refresh_throttled"] is True
    client.results_result = result(final=True)  # final inputs ignore refresh
    assert http.get("/api/allplay/season?refresh=1").get_json()["refresh_throttled"] is True
    client.stats_result = result()
    assert http.get("/api/allplay/season?refresh=1").get_json()["refresh_throttled"] is False


def test_allplay_season_all_final_refresh_counts_as_throttled(http, client):
    # Every counted week final: nothing can be refreshed, so a refresh was effectively ignored.
    client.stats_result = result(final=True)
    client.results_result = result(final=True)
    assert http.get("/api/allplay/season?refresh=1").get_json()["refresh_throttled"] is True
    assert http.get("/api/allplay/season").get_json()["refresh_throttled"] is False


def test_allplay_season_fetches_weeks_in_parallel(http, client):
    # 6 weeks x (stats + scoreboard) at 0.1 s each would take 1.2 s one after another.
    client.fetch_delay = 0.1
    start = time.monotonic()
    body = http.get("/api/allplay/season").get_json()
    assert time.monotonic() - start < 0.9  # sequential would be 1.2 s
    assert body["weeks"] == 6 and body["teams"][0]["wins"] == 6


def test_allplay_season_stale_league_is_stale_and_no_store(http, client):
    client.league_result = result(stale=True)
    resp = http.get("/api/allplay/season")
    assert resp.get_json()["stale"] is True
    assert resp.headers["Cache-Control"] == "no-store"


def test_factory_wraps_http_only_with_fallback_token(monkeypatch, tmp_path):
    from app.config import Settings
    from app.yahoo_http import FallbackHttp, YahooHttp
    monkeypatch.setattr("app.logging_setup.configure_logging", lambda: None)  # keep pytest's handlers

    def built_http(settings):
        app = create_app(settings=settings, static_dir=tmp_path)
        return app.config["YAHOO_CLIENT"]._http

    assert type(built_http(Settings("k", "s", "r", "123"))) is YahooHttp
    wrapped = built_http(Settings("k", "s", "r", "123", fallback_refresh_token="f"))
    assert isinstance(wrapped, FallbackHttp)
    assert type(wrapped.primary) is YahooHttp and type(wrapped.fallback) is YahooHttp
    assert (wrapped.primary._refresh_token, wrapped.fallback._refresh_token) == ("r", "f")


@pytest.mark.parametrize("path", ["/api/seasons/2025", "/api/stars/2025"])
def test_past_season_no_account_can_read_is_404_with_message(http, client, path):
    """A season still listed by a cached walk after the fallback account was disconnected:
    'no longer available', never an outage."""
    client.past_error = YahooAccessDenied("403")
    response = http.get(path)
    assert response.status_code == 404
    assert response.get_json() == {"error": "not_found", "message": "That season is no longer available."}
    assert headers(response) == NO_STORE


@pytest.mark.parametrize("path", ["/api/seasons/2026", "/api/stars/2026"])
def test_finished_current_season_403_stays_503(http, client, path):
    """A 403 on the configured league means the owner's credential is broken: an outage."""
    client.season_refs = [SeasonRef(2026, "478.l.1", True, True), client.season_refs[1]]
    client.past_error = YahooAccessDenied("403")
    assert http.get(path).status_code == 503


def test_past_season_outage_stays_503(http, client):
    client.past_error = YahooUnavailable("down")
    assert http.get("/api/seasons/2025").status_code == 503


@pytest.mark.parametrize("path", ["/api/seasons/2025", "/api/stars/2025"])
def test_past_season_403_with_broken_owner_credential_stays_503(http, client, path):
    """Yahoo also answers 403 for a bad credential: if the configured league doesn't load either,
    it's an outage, as before this feature (with or without a fallback account)."""
    client.past_error = YahooAccessDenied("403")
    client.current_readable = False
    assert http.get(path).status_code == 503
    assert ("current_league_readable",) in client.calls
