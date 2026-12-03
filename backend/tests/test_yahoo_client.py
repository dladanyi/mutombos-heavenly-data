import json
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.cache import Cache
from app.errors import YahooAccessDenied, YahooUnavailable
from app.parsing import parse_game_weeks
from app.yahoo_client import YahooClient, pacific_today
from app.yahoo_http import FallbackHttp

FIXTURES = Path(__file__).parent / "fixtures"


def fixture(name):
    return json.loads((FIXTURES / name).read_text())


# Read from the fixtures so a re-capture doesn't need hand edits
# (2026-27: league 46425, 10 teams, week 3 ends 2026-11-08).
LEAGUE_META = fixture("league.json")["fantasy_content"]["league"][0]
LEAGUE_ID = str(LEAGUE_META["league_id"])
LEAGUE = f"league/nba.l.{LEAGUE_ID}"
NUM_TEAMS = int(LEAGUE_META["num_teams"])
WEEK3_END = parse_game_weeks(fixture("game_weeks.json"))[3].end
TOP0 = f"{LEAGUE}/players;sort=AR;sort_type=season;start=0;count=25/ownership"
TOP25 = f"{LEAGUE}/players;sort=AR;sort_type=season;start=25;count=25/ownership"
PREV = "league/" + fixture("league.json")["fantasy_content"]["league"][0]["renew"].replace("_", ".l.")
OLDEST = "league/" + fixture("prev_league.json")["fantasy_content"]["league"][0]["renew"].replace("_", ".l.")


class FakeHttp:
    def __init__(self):
        self.calls = Counter()
        self.failing = set()
        self.denied = set()  # paths that answer HTTP 403
        self.overrides = {}

    def get_json(self, path):
        self.calls[path] += 1
        if path in self.failing:
            raise YahooUnavailable(f"{path} down")
        if path in self.denied:
            raise YahooAccessDenied(f"Yahoo returned HTTP 403 for {path}")
        if path in self.overrides:
            return self.overrides[path]
        if path == LEAGUE:
            return fixture("league.json")
        if path == "game/nba/game_weeks":
            return fixture("game_weeks.json")
        if path == f"{LEAGUE}/teams/stats":
            return fixture("season_stats.json")
        if path.startswith(f"{LEAGUE}/teams/stats;type=week;week="):
            return fixture("week_stats.json")
        if path.startswith(f"{LEAGUE}/scoreboard;week="):
            return fixture("scoreboard.json")
        if path == f"{LEAGUE}/players;sort=AR;sort_type=season;start=0;count=25/ownership":
            return fixture("top_players_0.json")
        if path == TOP25:
            return fixture("top_players_25.json")
        if path == f"{LEAGUE}/standings":
            return fixture("prev_standings.json")  # same shape as the current league's standings
        if path == PREV:
            return fixture("prev_league.json")
        if path == f"{PREV}/standings":
            return fixture("prev_standings.json")
        if path == f"{PREV}/teams/stats":
            return fixture("prev_season_stats.json")
        if path == OLDEST:
            raise YahooAccessDenied(f"Yahoo returned HTTP 403 for {path}")
        raise AssertionError(f"unexpected path {path}")


class Clock:
    def __init__(self):
        self.now = 1_000_000.0

    def __call__(self):
        return self.now


class Today:
    def __init__(self, value):
        self.value = value

    def __call__(self):
        return self.value


@pytest.fixture
def setup():
    # Default: 4 days after week 3 ends, so weeks 1-3 are final.
    http, clock, today = FakeHttp(), Clock(), Today(WEEK3_END + timedelta(days=4))
    client = YahooClient(http, LEAGUE_ID, Cache(clock=clock), today=today)
    return client, http, clock, today


def week_path(n):
    return f"{LEAGUE}/teams/stats;type=week;week={n}"


def test_week_state_current(setup):
    client, *_ = setup
    assert client.week_state(7, current_week=7) == "current"
    assert client.week_state(8, current_week=7) == "current"


def test_current_week_past_its_end_follows_calendar(setup):
    """After the season, Yahoo leaves current_week on the last week; it must still go final."""
    client, _, _, today = setup
    today.value = WEEK3_END
    assert client.week_state(3, current_week=3) == "current"
    today.value = WEEK3_END + timedelta(days=1)
    assert client.week_state(3, current_week=3) == "settling"
    today.value = WEEK3_END + timedelta(days=4)
    assert client.week_state(3, current_week=3) == "final"


def test_current_week_calendar_failure_stays_current(setup):
    client, http, _, today = setup
    today.value = date(2027, 1, 1)
    http.failing.add("game/nba/game_weeks")
    assert client.week_state(3, current_week=3) == "current"


def test_week_state_boundary(setup):
    client, _, _, today = setup
    today.value = WEEK3_END + timedelta(days=3)
    assert client.week_state(3, current_week=7) == "settling"
    today.value = WEEK3_END + timedelta(days=4)
    assert client.week_state(3, current_week=7) == "final"
    today.value = WEEK3_END
    assert client.week_state(3, current_week=7) == "settling"


def test_pacific_today_uses_la_date():
    assert pacific_today(datetime(2026, 11, 13, 7, 30, tzinfo=timezone.utc)) == date(2026, 11, 12)
    assert pacific_today(datetime(2026, 11, 13, 8, 30, tzinfo=timezone.utc)) == date(2026, 11, 13)
    assert isinstance(pacific_today(), date)


def test_calendar_failure_means_not_final(setup):
    client, http, clock, today = setup
    today.value = date(2027, 1, 1)
    http.failing.add("game/nba/game_weeks")
    assert client.week_state(3, current_week=7) == "settling"
    http.failing.clear()
    assert client.week_state(3, current_week=7) == "settling"  # 30 s failure cooldown, no retry yet
    clock.now += 31
    assert client.week_state(3, current_week=7) == "final"
    assert http.calls["game/nba/game_weeks"] == 2


def test_week_missing_from_calendar_is_settling(setup):
    client, *_ = setup
    assert client.week_state(99, current_week=120) == "settling"


def test_calendar_fetched_once(setup):
    client, http, clock, _ = setup
    for week in range(1, 7):
        client.week_state(week, current_week=7)
        clock.now += 10 ** 7
    assert http.calls["game/nba/game_weeks"] == 1


def test_final_week_cached_forever(setup):
    client, http, clock, _ = setup
    _, first, state = client.week_stats(2, current_week=7)  # week 2 is final by the default date
    clock.now += 365 * 86400
    teams, second, _ = client.week_stats(2, current_week=7, refresh=True)
    assert state == "final"
    assert http.calls[week_path(2)] == 1
    assert first.final and second.final
    assert len(teams) == NUM_TEAMS


def test_settling_week_ttl_one_hour(setup):
    client, http, clock, today = setup
    today.value = WEEK3_END + timedelta(days=1)
    assert client.week_stats(3, current_week=4)[2] == "settling"
    clock.now += 3599
    client.week_stats(3, current_week=4)
    assert http.calls[week_path(3)] == 1
    clock.now += 2
    client.week_stats(3, current_week=4)
    assert http.calls[week_path(3)] == 2


def test_current_week_ttl_five_minutes(setup):
    client, http, clock, _ = setup
    client.week_stats(7, current_week=7)
    clock.now += 301
    client.week_stats(7, current_week=7)
    assert http.calls[week_path(7)] == 2


def test_week_fetched_while_settling_becomes_final_later(setup):
    client, http, clock, today = setup
    today.value = WEEK3_END + timedelta(days=3)
    _, result, state = client.week_stats(3, current_week=4)
    assert (state, result.final) == ("settling", False)
    today.value = WEEK3_END + timedelta(days=4)
    clock.now += 3601
    _, result, state = client.week_stats(3, current_week=4)
    assert (state, result.final) == ("final", True)
    clock.now += 10 ** 8
    client.week_stats(3, current_week=4)
    assert http.calls[week_path(3)] == 2


def test_league_and_season_ttl_five_minutes(setup):
    client, http, clock, _ = setup
    league, _ = client.league()
    client.season_stats()
    clock.now += 299
    client.league()
    client.season_stats()
    assert (http.calls[LEAGUE], http.calls[f"{LEAGUE}/teams/stats"]) == (1, 1)
    clock.now += 2
    client.league()
    client.season_stats()
    assert (http.calls[LEAGUE], http.calls[f"{LEAGUE}/teams/stats"]) == (2, 2)
    assert league.current_week == int(LEAGUE_META["current_week"])


def test_refresh_passed_through(setup):
    client, http, clock, _ = setup
    client.season_stats()
    clock.now += 31
    client.season_stats(refresh=True)
    assert http.calls[f"{LEAGUE}/teams/stats"] == 2


def test_format_error_serves_stale(setup):
    client, http, clock, _ = setup
    client.season_stats()
    clock.now += 301
    http.overrides[f"{LEAGUE}/teams/stats"] = {}
    teams, result = client.season_stats()
    assert result.stale is True
    assert len(teams) == NUM_TEAMS


def test_unavailable_without_cache_raises(setup):
    client, http, *_ = setup
    http.failing.add(LEAGUE)
    with pytest.raises(YahooUnavailable):
        client.league()


def scoreboard_path(n):
    return f"{LEAGUE}/scoreboard;week={n}"


def test_week_results_final_cached_forever(setup):
    client, http, clock, _ = setup
    results, first = client.week_results(2, "final")
    clock.now += 365 * 86400
    client.week_results(2, "final", refresh=True)
    assert http.calls[scoreboard_path(2)] == 1
    assert first.final and len(results) == NUM_TEAMS


def test_week_results_settling_ttl_one_hour(setup):
    client, http, clock, today = setup
    today.value = WEEK3_END + timedelta(days=1)
    _, result = client.week_results(3, "settling")
    assert not result.final
    clock.now += 3601
    client.week_results(3, "settling")
    assert http.calls[scoreboard_path(3)] == 2


def test_week_results_refresh_passed_through(setup):
    client, http, clock, today = setup
    today.value = WEEK3_END + timedelta(days=1)
    client.week_results(3, "settling")
    clock.now += 31
    client.week_results(3, "settling", refresh=True)
    assert http.calls[scoreboard_path(3)] == 2


def test_week_results_does_not_recompute_state(setup):
    client, http, *_ = setup
    client.week_results(3, "settling")
    assert http.calls["game/nba/game_weeks"] == 0



def test_seasons_walks_renew_chain(setup):
    client, http, *_ = setup
    seasons, complete, results = client.seasons()
    assert [(s.season, s.current, s.finished) for s in seasons] == [(2026, True, False), (2025, False, True)]
    assert seasons[1].league_key == PREV.removeprefix("league/")
    assert complete is True and results
    assert http.calls[OLDEST] == 1


def test_seasons_access_denied_stop_cached_one_day(setup):
    client, http, clock, _ = setup
    client.seasons()
    clock.now += 86399
    client.seasons()
    assert http.calls[OLDEST] == 1
    clock.now += 2
    client.seasons()
    assert http.calls[OLDEST] == 2


def test_seasons_outage_marks_incomplete_and_is_not_cached(setup):
    client, http, clock, _ = setup
    http.failing.add(PREV)
    seasons, complete, _ = client.seasons()
    assert [s.season for s in seasons] == [2026] and complete is False
    http.failing.discard(PREV)
    clock.now += 31
    seasons, complete, _ = client.seasons()
    assert [s.season for s in seasons] == [2026, 2025] and complete is True


def test_seasons_loop_guard(setup):
    client, http, *_ = setup
    looping = fixture("prev_league.json")
    looping["fantasy_content"]["league"][0]["renew"] = PREV.removeprefix("league/").replace(".l.", "_")
    http.overrides[PREV] = looping
    seasons, complete, _ = client.seasons()
    assert len(seasons) == 20


def test_final_season_finished_cached_forever(setup):
    client, http, clock, _ = setup
    key = PREV.removeprefix("league/")
    standings, std_result, teams, stats_result = client.final_season(key, finished=True)
    clock.now += 365 * 86400
    client.final_season(key, finished=True, refresh=True)
    assert http.calls[f"{PREV}/standings"] == 1 and http.calls[f"{PREV}/teams/stats"] == 1
    assert std_result.final and stats_result.final
    assert len(standings) == len(teams) == NUM_TEAMS and standings[0].rank == 1


def test_final_season_unfinished_uses_current_ttl(setup):
    client, http, clock, _ = setup
    key = PREV.removeprefix("league/")
    client.final_season(key, finished=False)
    clock.now += 301
    client.final_season(key, finished=False)
    assert http.calls[f"{PREV}/standings"] == 2


def test_bad_credential_does_not_cache_end_of_history(setup):
    """A 403 only means "no access to that season" when the current league loaded fine; with a
    bad credential everything is 403, the current league is served stale, and the walk must not
    overwrite the cached previous season with an end-of-history marker."""
    client, http, clock, _ = setup
    assert [s.season for s in client.seasons()[0]] == [2026, 2025]
    clock.now += 86401  # every cached league entry has expired
    http.denied |= {LEAGUE, PREV}
    seasons, _, results = client.seasons()
    assert [s.season for s in seasons] == [2026, 2025]
    assert any(r.stale for r in results)
    http.denied.clear()
    clock.now += 31  # past the failure cooldown
    assert [s.season for s in client.seasons()[0]] == [2026, 2025]


def test_cached_current_league_does_not_vouch_for_a_403(setup):
    """The current league served from its 5-minute cache says nothing about the credential:
    a 403 on a previous league must be re-checked against Yahoo before ending history."""
    client, http, clock, _ = setup
    client.seasons()
    clock.now += 86350
    client.league()  # current league refetched: fresh in cache for 300 s
    clock.now += 51  # previous-league entries have expired, the current one hasn't
    http.denied |= {LEAGUE, PREV}
    seasons, _, results = client.seasons()
    assert [s.season for s in seasons] == [2026, 2025]
    assert any(r.stale for r in results)


def test_current_season_key_falls_back_to_configured_league(setup):
    client, http, *_ = setup
    league = fixture("league.json")
    del league["fantasy_content"]["league"][0]["league_key"]
    http.overrides[LEAGUE] = league
    assert client.seasons()[0][0].league_key == f"nba.l.{LEAGUE_ID}"


def test_current_standings_ttl_five_minutes(setup):
    client, http, clock, _ = setup
    standings, result = client.standings()
    assert len(standings) == NUM_TEAMS and not result.final
    clock.now += 299
    client.standings()
    assert http.calls[f"{LEAGUE}/standings"] == 1
    clock.now += 2
    client.standings()
    assert http.calls[f"{LEAGUE}/standings"] == 2


def test_top_players_two_pages_cached_one_hour(setup):
    client, http, clock, _ = setup
    players, result = client.top_players()
    assert [p.rank for p in players] == list(range(1, 51)) and not result.final
    clock.now += 3599
    client.top_players()
    assert http.calls[TOP0] == http.calls[TOP25] == 1
    clock.now += 2
    client.top_players()
    assert http.calls[TOP0] == http.calls[TOP25] == 2


def test_top_players_second_page_failure_not_cached(setup):
    client, http, clock, _ = setup
    http.failing.add(TOP25)
    with pytest.raises(YahooUnavailable):
        client.top_players()
    http.failing.discard(TOP25)
    clock.now += 31
    players, _ = client.top_players()
    assert len(players) == 50 and http.calls[TOP0] == 2


def test_top_players_dedupes_a_player_on_both_pages(setup):
    """If Yahoo re-ranks between the two calls, a player can appear on both pages."""
    client, http, *_ = setup
    page0, page25 = fixture("top_players_0.json"), fixture("top_players_25.json")
    last = page0["fantasy_content"]["league"][1]["players"]["24"]
    page25["fantasy_content"]["league"][1]["players"]["0"] = last
    http.overrides[TOP25] = page25
    players, _ = client.top_players()
    keys = [p.player_key for p in players]
    assert len(keys) == len(set(keys)) == 49
    assert next(p.rank for p in players if p.player_key == keys[24]) == 25  # keeps the better rank


PREV_TOP0 = f"{PREV}/players;sort=AR;sort_type=season;start=0;count=25/ownership"
PREV_TOP25 = f"{PREV}/players;sort=AR;sort_type=season;start=25;count=25/ownership"


@pytest.fixture
def past_top(setup):
    client, http, *_ = setup
    http.overrides[PREV_TOP0] = fixture("top_players_0.json")
    http.overrides[PREV_TOP25] = fixture("top_players_25.json")
    return setup


def test_season_top_players_finished_cached_forever(past_top):
    client, http, clock, _ = past_top
    key = PREV.removeprefix("league/")
    players, result = client.season_top_players(key, finished=True)
    assert [p.rank for p in players] == list(range(1, 51)) and result.final
    clock.now += 365 * 86400
    client.season_top_players(key, finished=True, refresh=True)
    assert http.calls[PREV_TOP0] == http.calls[PREV_TOP25] == 1
    assert http.calls[TOP0] == 0  # the current league's list is separate


def test_season_top_players_unfinished_cached_one_hour(past_top):
    client, http, clock, _ = past_top
    key = PREV.removeprefix("league/")
    _, result = client.season_top_players(key, finished=False)
    assert not result.final
    clock.now += 3601
    client.season_top_players(key, finished=False)
    assert http.calls[PREV_TOP0] == 2


def test_season_teams_shares_the_final_season_cache(setup):
    client, http, *_ = setup
    key = PREV.removeprefix("league/")
    teams, result = client.season_teams(key, finished=True)
    client.final_season(key, finished=True)
    assert len(teams) == NUM_TEAMS and result.final
    assert http.calls[f"{PREV}/teams/stats"] == 1


@pytest.fixture
def two_accounts():
    """The owner reads the current and previous leagues but gets a 403 for OLDEST (as FakeHttp
    does by default); the friend is a second FakeHttp behind FallbackHttp."""
    owner, friend, clock = FakeHttp(), FakeHttp(), Clock()
    client = YahooClient(FallbackHttp(owner, friend), LEAGUE_ID, Cache(clock=clock),
                         today=Today(WEEK3_END + timedelta(days=4)))
    return client, owner, friend


def oldest_league():
    """prev_league.json moved back a season to stand in for OLDEST, with no older league."""
    league = fixture("prev_league.json")
    meta = league["fantasy_content"]["league"][0]
    meta["season"] = str(int(meta["season"]) - 1)
    meta["league_key"] = OLDEST.removeprefix("league/")
    del meta["renew"]
    return league


def test_walk_reaches_seasons_only_the_fallback_can_read(two_accounts):
    client, owner, friend = two_accounts
    friend.overrides[OLDEST] = oldest_league()
    seasons, complete, _ = client.seasons()
    assert [s.season for s in seasons] == [2026, 2025, 2024]
    assert seasons[-1].league_key == OLDEST.removeprefix("league/")
    assert complete
    assert friend.calls[OLDEST] == 1
    assert friend.calls[LEAGUE] == 0 and friend.calls[PREV] == 0


def test_walk_ends_where_neither_account_has_access(two_accounts):
    client, owner, friend = two_accounts  # FakeHttp answers OLDEST with a 403 for both
    seasons, complete, _ = client.seasons()
    assert [s.season for s in seasons] == [2026, 2025]
    assert complete
    assert friend.calls[OLDEST] == 1
    assert owner.calls[LEAGUE] == 2  # the bad-credential check went to the owner...
    assert friend.calls[LEAGUE] == 0  # ...and never to the friend


def test_current_league_readable_fetches_uncached(setup):
    client, http, *_ = setup
    client.league()  # cached now; the check must still ask Yahoo
    assert client.current_league_readable() is True
    assert http.calls[LEAGUE] == 2


def test_current_league_unreadable_on_403_or_outage(setup):
    client, http, *_ = setup
    http.denied.add(LEAGUE)
    assert client.current_league_readable() is False
    http.denied.clear()
    http.failing.add(LEAGUE)
    assert client.current_league_readable() is False
