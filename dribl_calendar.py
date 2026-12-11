#!/usr/bin/env python3
"""
Dribl -> Apple Calendar (or any calendar) sync.

Reads teams.toml, pulls each team's draw from Dribl's public match-centre API,
and writes one subscribable .ics feed per team into docs/. GitHub Pages serves
docs/, and Apple Calendar refreshes the subscription on its own, so any change
in Dribl (time, ground, field, cancellation, new fixture, result) flows through.

Commands
  python dribl_calendar.py build                 # regenerate every feed in teams.toml
  python dribl_calendar.py find-teams "<URL>"    # list teams + IDs from a Dribl fixtures page URL
  python dribl_calendar.py build --from-json f.json   # offline: build from a saved API response
"""
from __future__ import annotations

import argparse
import html
import json
import re
import sys
import tomllib
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

API = "https://mc-api.dribl.com/api"
ROOT = Path(__file__).resolve().parent
DOCS = ROOT / "docs"
PRODID = "-//dribl-calendar//EN"
CANCELLED_WORDS = ("cancel", "postpon", "abandon", "washed")


# --------------------------------------------------------------------------- config
@dataclass
class Team:
    name: str
    file: str
    dribl_url: str = ""       # a team page link (…/team?id=…&tenant=…) or a filtered fixtures page link
    fixtures_page: str = ""   # older name for dribl_url
    tenant: str = ""
    season: str = ""
    club: str = ""
    competition: str = ""
    league: str = ""
    team: str = ""            # Dribl team hash id (preferred)
    team_name: str = ""       # or: case-insensitive text that appears in the team's name
    duration: int = 90        # minutes
    alert_minutes: int = 0    # 0 = no alert
    title_style: str = "opponent"   # "opponent" -> "⚽ v Corrimal (H)", "full" -> "Home v Away"
    strip: list[str] = field(default_factory=list)  # text to remove from team names in titles
    active: bool = True

    def __post_init__(self) -> None:
        url = self.dribl_url or self.fixtures_page
        parts = urlsplit(url)
        self.host = (parts.hostname or "").lower()
        if not self.host or self.host.startswith("mc-api"):
            raise SystemExit(f"[{self.name}] dribl_url must be the match-centre page you see in the browser, "
                             "e.g. https://competitions.footballnsw.com.au/team?id=…&tenant=… "
                             "or https://xxx.dribl.com/fixtures/?season=…&club=…")
        q = {k: v[0] for k, v in parse_qs(parts.query).items() if v and v[0]}
        if parts.path.rstrip("/").endswith("/team") and q.get("id") and not self.team:
            self.team = q["id"]          # team page link: the team id is in ?id=
        for key in ("tenant", "season", "club", "competition", "league"):
            if not getattr(self, key) and q.get(key):
                setattr(self, key, q[key])
        if not self.season and not self.team:
            raise SystemExit(f"[{self.name}] no season or team in dribl_url - paste your team's page link, "
                             "or filter the fixtures page by season and copy the URL again")

    @property
    def origin(self) -> str:
        return f"https://{self.host}"


def load_config(path: Path) -> tuple[dict, list[Team]]:
    cfg = tomllib.loads(path.read_text(encoding="utf-8"))
    teams = [Team(**t) for t in cfg.get("team", [])]
    return cfg.get("site", {}), teams


# --------------------------------------------------------------------------- dribl client
def _headers(origin: str) -> dict[str, str]:
    # Dribl's API only answers requests that look like they come from its own match-centre site.
    return {
        "Accept": "application/json",
        "Accept-Language": "en-AU,en;q=0.9",
        "Origin": origin,
        "Referer": origin + "/",
        "X-Requested-With": "XMLHttpRequest",
    }


def _get(url: str, origin: str) -> dict:
    # curl_cffi mimics Chrome's TLS handshake; Dribl's firewall rejects plain python-requests.
    from curl_cffi import requests

    r = requests.get(url, headers=_headers(origin), timeout=30, impersonate="chrome")
    if r.status_code != 200:
        raise RuntimeError(f"Dribl returned HTTP {r.status_code} for {url}\n{r.text[:500]}")
    return r.json()


def _first(payload: dict) -> dict:
    data = payload.get("data")
    item = data[0] if isinstance(data, list) and data else data
    return item if isinstance(item, dict) else {}


def lookup_tenant(team: Team) -> str:
    params = {"mc_link": team.host, "slug": team.host.split(".")[0]}
    item = _first(_get(f"{API}/tenants?{urlencode(params)}", team.origin))
    tenant = item.get("hash_id") or item.get("id")
    if not tenant:
        raise RuntimeError(f"Couldn't find the Dribl tenant for {team.host}. Add tenant = \"...\" to teams.toml "
                           "(see README: Troubleshooting).")
    return str(tenant)


def lookup_team(team: Team) -> None:
    """Fill season / competition / tenant from the team record, so a team page link is all you need."""
    item = _first(_get(f"{API}/teams/{team.team}", team.origin))
    attrs = {**item, **(item.get("attributes") or {})}
    team.season = team.season or attrs.get("season_id") or ""
    team.competition = team.competition or attrs.get("competition_id") or ""
    team.tenant = team.tenant or attrs.get("tenant_id") or ""
    if attrs.get("name"):
        print(f"  {team.name}: Dribl team '{attrs['name']}', {attrs.get('competition_name', '?')} "
              f"{attrs.get('season_name', '')}")
    if not team.season:
        raise RuntimeError(f"Dribl didn't return a season for team {team.team} - check the team link")


def fetch_fixtures(team: Team, max_pages: int = 80) -> list[dict]:
    if team.team and not team.season:
        lookup_team(team)
    if not team.tenant:
        team.tenant = lookup_tenant(team)
    params = {"date_range": "all", "season": team.season, "tenant": team.tenant, "timezone": "Australia/Sydney"}
    for key in ("club", "competition", "league"):
        if getattr(team, key):
            params[key] = getattr(team, key)
    base = f"{API}/fixtures?{urlencode(params)}"

    out: list[dict] = []
    cursor = None
    for _ in range(max_pages):
        payload = _get(base + (f"&cursor={cursor}" if cursor else ""), team.origin)
        out.extend(payload.get("data") or [])
        cursor = (payload.get("meta") or {}).get("next_cursor")
        if not cursor:
            return out
    raise RuntimeError(f"[{team.name}] more than {max_pages} pages of fixtures - narrow fixtures_page by competition/league")


# --------------------------------------------------------------------------- fixture -> event
def _a(fx: dict) -> dict:
    return fx.get("attributes") or {}


def is_ours(fx: dict, team: Team) -> str | None:
    """Return 'home' / 'away' if the fixture involves the configured team, else None."""
    a = _a(fx)
    if team.team:
        if a.get("home_team_hash_id") == team.team:
            return "home"
        if a.get("away_team_hash_id") == team.team:
            return "away"
        return None
    if team.team_name:
        needle = team.team_name.casefold()
        if needle in (a.get("home_team_name") or "").casefold():
            return "home"
        if needle in (a.get("away_team_name") or "").casefold():
            return "away"
        return None
    return "home"  # no team filter: whole club/league feed


def _clean(name: str, team: Team) -> str:
    for s in team.strip:
        name = name.replace(s, "")
    return re.sub(r"\s+", " ", name).strip()


def _parse_dt(v: str) -> datetime:
    return datetime.fromisoformat(v.replace("Z", "+00:00")).astimezone(timezone.utc)


@dataclass
class Event:
    uid: str
    start: datetime
    end: datetime
    summary: str
    location: str
    description: str
    url: str
    geo: tuple[float, float] | None
    cancelled: bool


def to_event(fx: dict, team: Team) -> Event | None:
    a = _a(fx)
    side = is_ours(fx, team)
    if side is None or a.get("bye_flag") or not a.get("date"):
        return None

    start = _parse_dt(a["date"])
    home = _clean(a.get("home_team_name") or "TBC", team)
    away = _clean(a.get("away_team_name") or "TBC", team)
    status = (a.get("status") or "").lower()
    cancelled = any(w in status for w in CANCELLED_WORDS)

    hs, as_ = a.get("home_score"), a.get("away_score")
    played = hs is not None and as_ is not None
    if team.title_style == "opponent" and (team.team or team.team_name):
        opp = away if side == "home" else home
        summary = f"⚽ v {opp} ({'H' if side == 'home' else 'A'})"
        if played:  # score from our side: "W 3-1"
            us, them = (hs, as_) if side == "home" else (as_, hs)
            try:
                res = "W " if int(us) > int(them) else "L " if int(us) < int(them) else "D "
            except (TypeError, ValueError):
                res = ""
            summary += f"  {res}{us}-{them}"
    else:
        summary = f"{home} v {away}" + (f"  {hs}-{as_}" if played else "")
    if cancelled:
        summary = f"[{status.upper()}] {summary}"

    ground, fld, addr = a.get("ground_name"), a.get("field_name"), a.get("ground_address")
    location = ", ".join(p for p in (f"{ground} – {fld}" if ground and fld else ground or fld, addr) if p)

    match_url = f"{team.origin}/matchcentre?m={a['match_hash_id']}" if a.get("match_hash_id") else ""
    desc = [f"{home} v {away}"]
    for label, key in (("Round", "full_round"), ("Competition", "competition_name"), ("League", "league_name")):
        if a.get(key):
            desc.append(f"{label}: {a[key]}")
    if fld:
        desc.append(f"Field: {fld}")
    if status and status != "pending":
        desc.append(f"Status: {status}")
    if match_url:
        desc.append(match_url)

    lat, lon = a.get("ground_latitude"), a.get("ground_longitude")
    seed = fx.get("hash_id") or a.get("match_hash_id") or f"{a['date']}|{home}|{away}"
    return Event(
        uid=f"{seed}@dribl-calendar",
        start=start,
        end=start + timedelta(minutes=team.duration),
        summary=summary,
        location=location,
        description="\n".join(desc),
        url=match_url,
        geo=(lat, lon) if lat is not None and lon is not None else None,
        cancelled=cancelled,
    )


# --------------------------------------------------------------------------- ics writer
def _esc(s: str) -> str:
    return s.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\r\n", "\\n").replace("\n", "\\n")


def _fold(line: str) -> str:
    """RFC 5545 line folding at 75 octets, without splitting UTF-8 characters."""
    out, cur = [], b""
    for ch in line:
        b = ch.encode("utf-8")
        if len(cur) + len(b) > (75 if not out else 74):
            out.append(cur.decode("utf-8"))
            cur = b""
        cur += b
    out.append(cur.decode("utf-8"))
    return "\r\n ".join(out)


def _ts(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def build_ics(events: list[Event], team: Team, now: datetime | None = None) -> str:
    now = now or datetime.now(timezone.utc)
    lines = [
        "BEGIN:VCALENDAR", "VERSION:2.0", f"PRODID:{PRODID}", "CALSCALE:GREGORIAN", "METHOD:PUBLISH",
        f"X-WR-CALNAME:{_esc(team.name)}", "X-WR-TIMEZONE:Australia/Sydney",
        # Hints for clients that honour them (Outlook/Google). Apple uses its own refresh setting.
        "REFRESH-INTERVAL;VALUE=DURATION:PT1H", "X-PUBLISHED-TTL:PT1H",
    ]
    # A subscribed feed is authoritative: each refresh replaces the calendar's contents, matched
    # by UID, so moved games move, removed games disappear and new games appear.
    for e in sorted(events, key=lambda e: (e.start, e.uid)):
        lines += [
            "BEGIN:VEVENT", f"UID:{e.uid}", f"DTSTAMP:{_ts(now)}",
            f"DTSTART:{_ts(e.start)}", f"DTEND:{_ts(e.end)}", f"SUMMARY:{_esc(e.summary)}",
        ]
        if e.location:
            lines.append(f"LOCATION:{_esc(e.location)}")
        if e.geo:
            lines.append(f"GEO:{e.geo[0]};{e.geo[1]}")
            # Apple Calendar's own map pin: gives a map, travel time and "time to leave" alerts
            title = e.location.replace('"', "'")
            lines.append(f'X-APPLE-STRUCTURED-LOCATION;VALUE=URI;X-APPLE-RADIUS=150;X-TITLE="{title}":'
                         f"geo:{e.geo[0]},{e.geo[1]}")
        if e.description:
            lines.append(f"DESCRIPTION:{_esc(e.description)}")
        if e.url:
            lines.append(f"URL:{e.url}")
        lines.append(f"STATUS:{'CANCELLED' if e.cancelled else 'CONFIRMED'}")
        lines.append("TRANSP:OPAQUE")
        if team.alert_minutes and not e.cancelled:
            lines += ["BEGIN:VALARM", "ACTION:DISPLAY", f"DESCRIPTION:{_esc(e.summary)}",
                      f"TRIGGER:-PT{int(team.alert_minutes)}M", "END:VALARM"]
        lines.append("END:VEVENT")
    lines.append("END:VCALENDAR")
    return "\r\n".join(_fold(l) for l in lines) + "\r\n"


def _without_dtstamp(ics: str) -> str:
    return "\n".join(l for l in ics.splitlines() if not l.startswith("DTSTAMP:"))


def write_if_changed(path: Path, ics: str) -> bool:
    """Only touch the file when something real changed, so git only commits real updates."""
    if path.exists() and _without_dtstamp(path.read_text(encoding="utf-8")) == _without_dtstamp(ics):
        return False
    path.write_text(ics, encoding="utf-8", newline="")
    return True


# --------------------------------------------------------------------------- subscribe page
def write_index(site: dict, teams: list[Team]) -> None:
    base = (site.get("base_url") or "").rstrip("/") + "/"
    rows = []
    for t in teams:
        https = base + t.file
        webcal = re.sub(r"^https?://", "webcal://", https)
        links = [
            ("apple", "Apple Calendar", webcal),
            ("google", "Google Calendar", "https://calendar.google.com/calendar/render?" + urlencode({"cid": webcal})),
            ("outlook", "Outlook (personal)",
             "https://outlook.live.com/calendar/0/addfromweb?" + urlencode({"url": https, "name": t.name})),
            ("outlook", "Outlook (work / school)",
             "https://outlook.office.com/calendar/0/addfromweb?" + urlencode({"url": https, "name": t.name})),
        ]
        buttons = "".join(f'<a class="btn {cls}" href="{html.escape(href)}" target="_blank" rel="noopener">{label}</a>'
                          for cls, label, href in links)
        rows.append(f'<li><span>{html.escape(t.name)}</span><div class="btns">{buttons}</div>'
                    f'<label>Or copy the link into any calendar app:</label>'
                    f'<input readonly value="{html.escape(https)}" onclick="this.select()"></li>')
    page = f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Team calendars</title>
<style>body{{font:16px/1.5 -apple-system,system-ui,sans-serif;max-width:560px;margin:40px auto;padding:0 16px;color:#1d1d1f}}
h1{{font-size:24px}}ul{{list-style:none;padding:0}}li{{padding:16px 0;border-bottom:1px solid #e5e5e7;display:grid;gap:8px}}
span{{font-weight:600;font-size:18px}}.btns{{display:grid;grid-template-columns:1fr 1fr;gap:8px}}
.btn{{color:#fff;text-decoration:none;padding:10px 12px;border-radius:10px;text-align:center;font-size:15px}}
.apple{{background:#1d1d1f}}.google{{background:#1a73e8}}.outlook{{background:#0f6cbd}}
label{{font-size:13px;color:#6e6e73}}
input{{font:13px ui-monospace,monospace;padding:6px;border:1px solid #d2d2d7;border-radius:6px;color:#6e6e73}}
p{{color:#6e6e73;font-size:14px}}</style></head><body><h1>Team calendars</h1>
<p>Pick your calendar app to subscribe. Changes in Dribl show up automatically: within a few hours
in Apple and Outlook, and within about a day in Google.</p>
<p>Google: open this page on a computer, or add it on calendar.google.com, because the Google phone app can't subscribe.</p>
<ul>{''.join(rows)}</ul></body></html>
"""
    (DOCS / "index.html").write_text(page, encoding="utf-8")


# --------------------------------------------------------------------------- commands
def cmd_build(args: argparse.Namespace) -> int:
    site, teams = load_config(Path(args.config))
    DOCS.mkdir(exist_ok=True)
    offline = json.loads(Path(args.from_json).read_text()) if args.from_json else None
    failures = 0
    for team in teams:
        if not team.active:
            print(f"- {team.name}: inactive, feed left as is")
            continue
        try:
            fixtures = (offline.get("data", offline) if isinstance(offline, dict) else offline) if offline is not None \
                else fetch_fixtures(team)
            seen, events = set(), []
            for fx in fixtures:
                ev = to_event(fx, team)
                if ev and ev.uid not in seen:
                    seen.add(ev.uid)
                    events.append(ev)
            if not events and fixtures:
                print(f"! {team.name}: {len(fixtures)} fixtures came back but none matched the team filter "
                      f"- run find-teams to check the team ID/name", file=sys.stderr)
                failures += 1
                continue
            if not fixtures:
                # Never blank a working calendar because Dribl had a hiccup.
                print(f"! {team.name}: Dribl returned no fixtures; keeping the existing feed", file=sys.stderr)
                continue
            changed = write_if_changed(DOCS / team.file, build_ics(events, team))
            upcoming = sum(e.start > datetime.now(timezone.utc) for e in events)
            print(f"{'*' if changed else '='} {team.name}: {len(events)} games ({upcoming} upcoming) "
                  f"-> docs/{team.file} {'UPDATED' if changed else 'no change'}")
        except Exception as exc:  # keep going for other teams, but fail the run
            failures += 1
            print(f"! {team.name}: {exc}", file=sys.stderr)
    write_index(site, [t for t in teams])
    return 1 if failures else 0


def cmd_find_teams(args: argparse.Namespace) -> int:
    t = Team(name="lookup", file="x.ics", fixtures_page=args.url)
    fixtures = fetch_fixtures(t)
    teams: dict[str, tuple[str, str, int]] = {}
    for fx in fixtures:
        a = _a(fx)
        for side in ("home", "away"):
            h, n = a.get(f"{side}_team_hash_id"), a.get(f"{side}_team_name")
            if h and n:
                _, _, c = teams.get(h, (n, a.get("league_name") or "", 0))
                teams[h] = (n, a.get("league_name") or "", c + 1)
    print(f"tenant = \"{t.tenant}\"   ({len(fixtures)} fixtures scanned)\n")
    print(f"{'team =':<8}{'ID':<14}{'games':>5}  name  [league]")
    for h, (n, lg, c) in sorted(teams.items(), key=lambda kv: (kv[1][1], kv[1][0])):
        print(f"{'':<8}{h:<14}{c:>5}  {n}  [{lg}]")
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build", help="regenerate all feeds")
    b.add_argument("--config", default=str(ROOT / "teams.toml"))
    b.add_argument("--from-json", help="build from a saved Dribl API response instead of fetching")
    b.set_defaults(func=cmd_build)
    f = sub.add_parser("find-teams", help="list team IDs from a Dribl fixtures page URL")
    f.add_argument("url")
    f.set_defaults(func=cmd_find_teams)
    args = p.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
