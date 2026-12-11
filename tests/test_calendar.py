"""Offline tests: run with  python -m pytest -q   (no network or curl_cffi needed)."""
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import dribl_calendar as dc  # noqa: E402

PAGE = "https://fsc.dribl.com/fixtures/?season=S1&club=C1&competition=&league=L1"


def fx(hid, date, home, away, hh="H1", ah="A1", status="pending", hs=None, as_=None, bye=False):
    return {"type": "fixtures", "hash_id": hid, "attributes": {
        "date": date, "full_round": "Round 3", "competition_name": "Juniors", "league_name": "U14 Girls",
        "ground_name": "Thomas Gibson Park", "field_name": "Field 2", "ground_address": "Thirroul NSW",
        "ground_latitude": -34.31, "ground_longitude": 150.92,
        "home_team_name": home, "away_team_name": away, "home_team_hash_id": hh, "away_team_hash_id": ah,
        "status": status, "bye_flag": bye, "home_score": hs, "away_score": as_, "match_hash_id": "M" + hid}}


def team(**kw):
    base = dict(name="Test", file="t.ics", fixtures_page=PAGE, team="OURS", duration=60)
    base.update(kw)
    return dc.Team(**base)


def test_page_url_parsed():
    t = team()
    assert (t.season, t.club, t.league, t.competition) == ("S1", "C1", "L1", "")
    assert t.origin == "https://fsc.dribl.com"


def test_team_page_url_parsed():
    t = dc.Team(name="S", file="s.ics",
                dribl_url="https://competitions.footballnsw.com.au/team?id=2KpplEnPKY&tenant=1RwNlWemjr")
    assert (t.team, t.tenant, t.season) == ("2KpplEnPKY", "1RwNlWemjr", "")
    assert t.origin == "https://competitions.footballnsw.com.au"


def test_real_stingrays_draw():
    import json
    t = dc.Team(name="S", file="s.ics", duration=80, strip=[" U15 Female"],
                dribl_url="https://competitions.footballnsw.com.au/team?id=2KpplEnPKY&tenant=1RwNlWemjr")
    data = json.loads((Path(__file__).parent / "data" / "stingrays_u15_2027.json").read_text())["data"]
    events = [e for e in (dc.to_event(f, t) for f in data) if e]
    assert len(events) == 26                                   # the two other games are filtered out
    r1 = min(events, key=lambda e: e.start)
    assert r1.summary == "⚽ v Sydney Olympic FC (H)"
    assert r1.start == datetime(2027, 3, 6, 22, 55, tzinfo=timezone.utc)   # Sun 7 Mar, 9:55am AEDT
    assert r1.location == "The Pond - Lakelands Oval, Dapto – Main"
    assert r1.url == "https://competitions.footballnsw.com.au/matchcentre?m=8NO5vrbE1d"


def test_home_away_titles_and_times():
    t = team()
    home = dc.to_event(fx("a", "2027-04-10T23:00:00.000000Z", "Thirroul U14", "Corrimal U14", hh="OURS"), t)
    away = dc.to_event(fx("b", "2027-04-17T23:00:00.000000Z", "Bulli U14", "Thirroul U14", ah="OURS"), t)
    assert home.summary == "⚽ v Corrimal U14 (H)"
    assert away.summary == "⚽ v Bulli U14 (A)"
    assert home.start == datetime(2027, 4, 10, 23, tzinfo=timezone.utc)   # 9am AEST Sunday
    assert (home.end - home.start).seconds == 3600
    assert home.location == "Thomas Gibson Park – Field 2, Thirroul NSW"
    assert home.url == "https://fsc.dribl.com/matchcentre?m=Ma"


def test_other_teams_byes_and_undated_skipped():
    t = team()
    assert dc.to_event(fx("c", "2027-04-10T23:00:00Z", "X", "Y"), t) is None
    assert dc.to_event(fx("d", "2027-04-10T23:00:00Z", "Thirroul", "BYE", hh="OURS", bye=True), t) is None
    assert dc.to_event(fx("e", None, "Thirroul", "Y", hh="OURS"), t) is None


def test_result_from_our_side():
    t = team()
    ev = dc.to_event(fx("f", "2027-04-10T23:00:00Z", "Bulli", "Thirroul", ah="OURS", hs=1, as_=3), t)
    assert ev.summary == "⚽ v Bulli (A)  W 3-1"


def test_postponed_marked_cancelled():
    t = team()
    ev = dc.to_event(fx("g", "2027-04-10T23:00:00Z", "Thirroul", "Y", hh="OURS", status="postponed"), t)
    assert ev.cancelled and ev.summary.startswith("[POSTPONED]")
    assert "STATUS:CANCELLED" in dc.build_ics([ev], t)


def test_team_name_match_and_full_titles():
    t = team(team="", team_name="thirroul", title_style="full", strip=[" U14"])
    ev = dc.to_event(fx("h", "2027-04-10T23:00:00Z", "Bulli U14", "Thirroul U14"), t)
    assert ev.summary == "Bulli v Thirroul"


def test_ics_valid_and_change_detection(tmp_path):
    t = team(alert_minutes=45)
    ev = dc.to_event(fx("i", "2027-04-10T23:00:00Z", "Thirroul", "A very long opponent name " * 3, hh="OURS"), t)
    ics = dc.build_ics([ev], t, now=datetime(2027, 1, 1, tzinfo=timezone.utc))
    assert ics.startswith("BEGIN:VCALENDAR\r\n") and ics.endswith("END:VCALENDAR\r\n")
    assert all(len(line.encode()) <= 75 for line in ics.split("\r\n"))
    assert "UID:i@dribl-calendar" in ics and "TRIGGER:-PT45M" in ics

    p = tmp_path / "t.ics"
    assert dc.write_if_changed(p, ics) is True
    # same content, new timestamp -> no write (so no git commit)
    assert dc.write_if_changed(p, dc.build_ics([ev], t, now=datetime(2027, 2, 1, tzinfo=timezone.utc))) is False
    # kick-off moved -> write
    ev2 = dc.to_event(fx("i", "2027-04-11T01:00:00Z", "Thirroul", "Y", hh="OURS"), t)
    assert dc.write_if_changed(p, dc.build_ics([ev2], t)) is True
