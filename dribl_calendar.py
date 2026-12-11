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
from string import Template
from urllib.parse import parse_qs, urlencode, urlsplit
from zoneinfo import ZoneInfo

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
    title_style: str = "both"   # "both" -> "Home v Away (H)", "opponent" -> "⚽ v Away (H)", "full" -> "Home v Away"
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
    # plain fields for the web page
    side: str = "home"
    opponent: str = ""
    round: str = ""
    ground: str = ""
    competition: str = ""
    score: tuple | None = None   # (us, them) once played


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
    elif team.title_style == "both" and (team.team or team.team_name):
        # "Illawarra Stingrays v Sydney Olympic FC (H)", score in home-away order once played
        summary = f"{home} v {away} ({'H' if side == 'home' else 'A'})" + (f"  {hs}-{as_}" if played else "")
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
        side=side,
        opponent=away if side == "home" else home,
        round=a.get("full_round") or "",
        ground=", ".join(p for p in (ground, fld) if p),
        competition=a.get("competition_name") or "",
        score=((hs, as_) if side == "home" else (as_, hs)) if played else None,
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
SYDNEY = ZoneInfo("Australia/Sydney")

PAGE = Template("""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="theme-color" content="#182652">
<title>$title</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Oswald:wght@500;600&family=Raleway:wght@400;600;700&display=swap" rel="stylesheet">
<style>
:root{--navy:#182652;--navy-deep:#111c3d;--pink:#d01c5f;--pink-dark:#a8124a;--ink:#1f2732;
  --muted:#5b6577;--paper:#f7f7f7;--line:#e2e5eb;--display:"Oswald","Arial Narrow",sans-serif;
  --body:"Raleway",-apple-system,"Segoe UI",sans-serif}
*{box-sizing:border-box}
html{-webkit-text-size-adjust:100%}
body{margin:0;background:var(--paper);color:var(--ink);font:400 1rem/1.6 var(--body);
  font-variant-numeric:lining-nums tabular-nums}
a{color:var(--pink-dark)}
:focus-visible{outline:3px solid var(--pink);outline-offset:3px}
.wrap{max-width:40rem;margin:0 auto;padding:0 1.25rem}

.band{background:var(--navy);color:#fff;padding:3rem 0 4.5rem;border-bottom:6px solid var(--pink)}
h1{font:600 clamp(2.4rem,9vw,3.6rem)/1.02 var(--display);margin:0 0 1rem;letter-spacing:-.005em}
.lede{margin:0;max-width:32rem;color:#cdd3e4;font-size:1.05rem}

.next{background:var(--pink);color:#fff;margin:-3rem 0 2.5rem;padding:1.5rem 1.5rem 1.4rem;border-radius:4px}
.next h2{font:600 1rem/1 var(--body);margin:0 0 .9rem;color:#ffd6e4}
.next .when{font:500 clamp(1.9rem,7vw,2.4rem)/1.05 var(--display);margin:0}
.next .vs{font:600 1.3rem/1.3 var(--body);margin:.35rem 0 .8rem}
.next .where{margin:0;color:#ffe3ec}
.next a{color:#fff;font-weight:600}

section{margin-bottom:3rem}
h2.sec{font:600 1.6rem/1.15 var(--display);color:var(--navy);margin:0 0 1rem}
h3.team{font:600 1.15rem/1.3 var(--body);color:var(--navy);margin:0 0 .75rem}

.btn{display:block;text-align:center;text-decoration:none;font:700 1rem/1.2 var(--body);
  padding:1rem 1.1rem;border-radius:4px}
.btn.primary{background:var(--navy);color:#fff}
.btn.primary:hover{background:var(--navy-deep)}
.alt{display:grid;grid-template-columns:1fr 1fr;gap:.6rem;margin-top:1.4rem}
.alt .btn:last-child:nth-child(odd){grid-column:1/-1}
.alt .btn{display:flex;align-items:center;justify-content:center;background:#fff;color:var(--navy);
  border:2px solid var(--navy);padding:.75rem;font-size:.95rem;min-height:3.25rem}
.alt .btn:hover{background:#eef0f6}
.hint{font-size:.9rem;color:var(--muted);margin:.55rem 0 0}
.copy{display:flex;gap:.5rem;margin-top:1.4rem}
.copy input{flex:1;min-width:0;font:400 .85rem/1 var(--body);color:var(--muted);background:#fff;
  border:1px solid var(--line);border-radius:4px;padding:.7rem}
.copy button{font:700 .9rem/1 var(--body);color:var(--navy);background:none;border:2px solid var(--navy);
  border-radius:4px;padding:0 1rem;cursor:pointer;white-space:nowrap}

.fixtures{list-style:none;margin:0;padding:0;background:#fff;border-radius:4px;border:1px solid var(--line)}
.fixtures li{display:grid;grid-template-columns:2.6rem 1fr auto;gap:0 .9rem;align-items:start;
  padding:.9rem 1rem;border-top:1px solid var(--line)}
.fixtures li:first-child{border-top:0}
.rd{font:500 1.5rem/1.1 var(--display);color:#9aa3b5;text-align:right}
.opp{font-weight:700;display:block;line-height:1.35}
.meta{display:block;font-size:.88rem;color:var(--muted);line-height:1.45;margin-top:.15rem}
.ha{font-size:.85rem;font-weight:700;padding-top:.1rem;white-space:nowrap}
.home .ha{color:var(--pink-dark)}
.home .ha::before{content:"";display:inline-block;width:.55rem;height:.55rem;background:var(--pink);
  border-radius:1px;margin-right:.4rem;vertical-align:.05rem}
.away .ha{color:var(--muted)}
.past{opacity:.6}
.past .rd{color:#c3c9d4}
.res{font:500 1.05rem/1.2 var(--display);color:var(--navy);white-space:nowrap}
.off .opp{text-decoration:line-through}
.empty{background:#fff;border:1px dashed #c8cdd8;border-radius:4px;padding:1.25rem;color:var(--muted)}

footer{color:var(--muted);font-size:.85rem;padding:0 0 3rem}
@media (max-width:420px){.fixtures li{grid-template-columns:2rem 1fr auto;padding:.85rem .8rem}.rd{font-size:1.25rem}}
@media (prefers-reduced-motion:no-preference){.btn,.copy button{transition:background-color .15s}}
</style>
</head>
<body>
<header class="band">
  <div class="wrap">
    <h1>$heading</h1>
    <p class="lede">$lede</p>
  </div>
</header>
<main class="wrap">
$body
</main>
<footer class="wrap">
  <p>Games come from the Football NSW match centre and are checked every two hours.
  A subscribed calendar picks up changes on its own, so there's nothing to re-download.</p>
</footer>
<script>
document.querySelectorAll('[data-copy]').forEach(function (b) {
  b.addEventListener('click', function () {
    var input = document.getElementById(b.dataset.copy);
    var done = function () { b.textContent = 'Copied'; setTimeout(function () { b.textContent = 'Copy link'; }, 2000); };
    if (navigator.clipboard) { navigator.clipboard.writeText(input.value).then(done, function () { input.select(); }); }
    else { input.select(); document.execCommand('copy'); done(); }
  });
});
</script>
</body>
</html>
""")


def _day(dt: datetime) -> str:
    return f"{dt:%a} {dt.day} {dt:%b}"


def _time(dt: datetime) -> str:
    return f"{dt.hour % 12 or 12}:{dt:%M}{'am' if dt.hour < 12 else 'pm'}"


def _h(s: object) -> str:
    return html.escape(str(s), quote=True)


def _round_no(label: str) -> str:
    m = re.fullmatch(r"\s*Round\s+(\d+)\s*", label or "")
    return m.group(1) if m else ""


def _team_block(t: Team, events: list[Event] | None, base: str, many: bool, now: datetime) -> str:
    https = base + t.file
    webcal = re.sub(r"^https?://", "webcal://", https)
    gcal = "https://calendar.google.com/calendar/render?" + urlencode({"cid": webcal})
    live = "https://outlook.live.com/calendar/0/addfromweb?" + urlencode({"url": https, "name": t.name})
    work = "https://outlook.office.com/calendar/0/addfromweb?" + urlencode({"url": https, "name": t.name})
    slug = re.sub(r"[^a-z0-9]+", "-", t.file.lower()).strip("-")
    out = []

    games = sorted(events or [], key=lambda e: e.start)
    nxt = next((e for e in games if e.end > now and not e.cancelled), None)
    if nxt:
        st = nxt.start.astimezone(SYDNEY)
        link = f'<p class="where"><a href="{_h(nxt.url)}">Match details</a></p>' if nxt.url else ""
        out.append(f"""<section class="next" aria-labelledby="next-{slug}">
  <h2 id="next-{slug}">Next game{' for ' + _h(t.name) if many else ''}</h2>
  <p class="when">{_h(_day(st))}, {_h(_time(st))}</p>
  <p class="vs">v {_h(nxt.opponent)}</p>
  <p class="where">{'Home' if nxt.side == 'home' else 'Away'} at {_h(nxt.ground)}</p>
  {link}
</section>""")

    out.append(f"""<section aria-labelledby="add-{slug}">
  <h2 class="sec" id="add-{slug}">Add the games to your calendar</h2>
  {f'<h3 class="team">{_h(t.name)}</h3>' if many else ''}
  <a class="btn primary" href="{_h(webcal)}">Add to Apple Calendar</a>
  <p class="hint">For iPhone, iPad and Mac. Changes show up within a few hours.</p>
  <div class="alt">
    <a class="btn" href="{_h(gcal)}" target="_blank" rel="noopener">Google Calendar</a>
    <a class="btn" href="{_h(live)}" target="_blank" rel="noopener">Outlook</a>
    <a class="btn" href="{_h(work)}" target="_blank" rel="noopener">Outlook for work or school</a>
  </div>
  <p class="hint">Google can take up to a day to show changes, and it has to be added from a computer.</p>
  <div class="copy">
    <input id="url-{slug}" readonly value="{_h(https)}" aria-label="Calendar link for {_h(t.name)}">
    <button type="button" data-copy="url-{slug}">Copy link</button>
  </div>
  <p class="hint">Any other calendar app: paste this link where it offers to subscribe to a calendar.</p>
</section>""")

    if games:
        year = games[0].start.astimezone(SYDNEY).year
        rows = []
        for e in games:
            st = e.start.astimezone(SYDNEY)
            cls = [e.side, "past" if e.end <= now else "", "off" if e.cancelled else ""]
            rd = _round_no(e.round)
            when = f"{_day(st)}, {_time(st)}"
            extra = f" ({_h(e.round)})" if e.round and not rd else ""
            if e.cancelled:
                right = '<span class="ha">Off</span>'
            elif e.score:
                us, them = e.score
                right = f'<span class="res">{_h(us)}–{_h(them)}</span>'
            else:
                right = f'<span class="ha">{"Home" if e.side == "home" else "Away"}</span>'
            rows.append(f"""  <li class="{' '.join(c for c in cls if c)}">
    <span class="rd" aria-label="Round {_h(rd)}">{_h(rd)}</span>
    <span><span class="opp">{_h(e.opponent)}</span><span class="meta">{_h(when)}{extra}<br>{_h(e.ground)}</span></span>
    {right}
  </li>""")
        out.append(f"""<section aria-labelledby="season-{slug}">
  <h2 class="sec" id="season-{slug}">The {year} season</h2>
  <ol class="fixtures">
{chr(10).join(rows)}
  </ol>
</section>""")
    elif events is not None:
        out.append('<section><p class="empty">The draw isn\'t out yet. Subscribe now and the games will '
                   'appear in your calendar as soon as they\'re published.</p></section>')
    return "\n".join(out)


def write_index(site: dict, teams: list[Team], games: dict[str, list[Event]] | None = None,
                now: datetime | None = None) -> None:
    now = now or datetime.now(timezone.utc)
    games = games or {}
    base = (site.get("base_url") or "").rstrip("/") + "/"
    many = len(teams) > 1
    heading = site.get("title") or (teams[0].name if len(teams) == 1 else "Team calendars")
    lede = site.get("intro") or ""
    if not lede and len(teams) == 1 and games.get(teams[0].file):
        g = games[teams[0].file]
        comp = next((e.competition for e in g if e.competition), "")
        year = min(e.start for e in g).astimezone(SYDNEY).year
        lede = (f"All {len(g)} games of the {year} {comp} season, in your own calendar. "
                f"When the draw changes, your calendar changes with it.")
    lede = lede or "Every game in your own calendar. When the draw changes, your calendar changes with it."
    body = "\n".join(_team_block(t, games.get(t.file), base, many, now) for t in teams)
    page = PAGE.substitute(title=_h(heading), heading=_h(heading), lede=_h(lede), body=body)
    (DOCS / "index.html").write_text(page, encoding="utf-8")


# --------------------------------------------------------------------------- commands
def cmd_build(args: argparse.Namespace) -> int:
    site, teams = load_config(Path(args.config))
    DOCS.mkdir(exist_ok=True)
    offline = json.loads(Path(args.from_json).read_text()) if args.from_json else None
    failures = 0
    games: dict[str, list[Event]] = {}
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
                # ...but fail the run, so a blocked or broken Dribl fetch gets noticed.
                print(f"! {team.name}: Dribl returned no fixtures; keeping the existing feed", file=sys.stderr)
                failures += 1
                continue
            games[team.file] = events
            changed = write_if_changed(DOCS / team.file, build_ics(events, team))
            upcoming = sum(e.start > datetime.now(timezone.utc) for e in events)
            print(f"{'*' if changed else '='} {team.name}: {len(events)} games ({upcoming} upcoming) "
                  f"-> docs/{team.file} {'UPDATED' if changed else 'no change'}")
        except Exception as exc:  # keep going for other teams, but fail the run
            failures += 1
            print(f"! {team.name}: {exc}", file=sys.stderr)
    write_index(site, teams, games)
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
