# Dribl → Apple Calendar

Keeps your team's Dribl draw in Apple Calendar. If a game moves, changes ground or field, gets postponed, or a new round is added, the calendar updates on its own.

## How it works

```
Dribl match centre API ──(every 2 h, GitHub Actions)──► docs/<team>.ics ──(GitHub Pages)──► Apple Calendar subscription
```

* `dribl_calendar.py` reads the same public data as the `<association>.dribl.com/fixtures` page and writes a standard iCalendar feed for each team.
* A scheduled GitHub Action runs it every 2 hours and only commits when something actually changed.
* GitHub Pages hosts the feed at a fixed URL. Apple Calendar *subscribes* to that URL, so every refresh replaces the calendar's contents. Moved games move, removed games disappear, and new games appear. Nothing gets duplicated, because each game keeps its Dribl ID as its calendar UID.
* Cost: $0. Nothing to run at home.

Each event has:

| | |
|---|---|
| Title | `⚽ v Corrimal Rangers (H)`, which becomes `⚽ v Corrimal Rangers (H)  W 3-1` once a result is in. Postponed or cancelled games are marked `[POSTPONED]` |
| Time | Kick-off from Dribl, length set by `duration` |
| Location | Ground, field and address, plus map coordinates |
| Notes | Full team names, round, competition, league, and a link to the Dribl match centre |

---

## Setup (about 15 minutes, once)

### 1. Put the code on GitHub
1. Create a free GitHub account if you don't have one.
2. Create a new **public** repository named `dribl-calendar`. GitHub Pages is free for public repos, and the draw is already public on Dribl.
3. Upload every file in this folder, including the hidden `.github` folder. The easiest way is **Add file → Upload files**: drag the folder contents in, then commit.
   *If the upload skips `.github`, create the file `.github/workflows/sync.yml` by hand with **Add file → Create new file** and paste its contents in.*

### 2. Turn on GitHub Pages
**Settings → Pages → Build and deployment → Source: Deploy from a branch → Branch: `main`, folder `/docs` → Save.**

Your feeds will be at `https://<your-username>.github.io/dribl-calendar/`.

### 3. Get your team's Dribl link
1. Open your association's Dribl fixtures page (`https://<association>.dribl.com/fixtures/`).
2. Use the filters to pick the **Season** and **Club**. Competition and League are optional but make it faster.
3. Copy the whole URL from the address bar. It looks like
   `https://xxx.dribl.com/fixtures/?season=AbC123&club=XyZ789&competition=...`

### 4. Pick the team
The easiest way is to set `team_name` to text that only your team's name contains, e.g. `"U14 Girls Div 1"` or `"Thirroul FC U14G"`.

For the most reliable match, get the team's ID. On any computer with Python 3.11 or later:
```bash
pip install curl_cffi
python dribl_calendar.py find-teams "https://xxx.dribl.com/fixtures/?season=...&club=..."
```
It lists every team in that draw with its ID. Copy yours into `team = "..."`.

### 5. Edit `teams.toml`
In GitHub, open `teams.toml`, click the pencil icon, and fill in:
```toml
[site]
base_url = "https://<your-username>.github.io/dribl-calendar/"

[[team]]
name = "Thirroul U14 Girls"        # calendar name in Apple Calendar
file = "thirroul-u14g.ics"
fixtures_page = "https://xxx.dribl.com/fixtures/?season=...&club=..."
team = "pN69xRgBm0"                # or leave "" and use team_name
team_name = ""
duration = 70
```
Commit. This starts the sync right away. Check the **Actions** tab: a green tick means the feed was built, and the run log lists how many games it found.

Got more than one team? Add another `[[team]]` block.

### 6. Subscribe in Apple Calendar
**iPhone:** open `https://<your-username>.github.io/dribl-calendar/` in Safari and tap **Add to Apple Calendar → Subscribe**.

**Mac (recommended, because it syncs to all your devices through iCloud):** Calendar → **File → New Calendar Subscription…**, paste the `.ics` URL, then set:
* **Location: iCloud**, so it appears on your iPhone, iPad and Watch
* **Auto-refresh: Every hour**
* Untick **Remove alerts** if you set `alert_minutes`

Share the same page with family or the team so they can subscribe too. It has a button for each app:

| App | How it adds | How quickly changes show up |
|---|---|---|
| Apple Calendar | Opens Calendar and subscribes | 1–3 h (hourly auto-refresh on Mac) |
| Outlook (personal: outlook.com / Hotmail) | Opens Outlook on the web with the subscription ready | A few hours |
| Outlook (work / school: Microsoft 365) | Same, for a work account | A few hours. *Some organisations block internet calendars* |
| Google Calendar | Opens Google Calendar and asks to add it | Often 12–24 h, and it can't be forced |

Manual alternatives: in Google, go to calendar.google.com → **+** next to Other calendars → **From URL** (on a computer only; the phone app can't subscribe). In classic Outlook desktop, choose **Add Calendar → From Internet**. In both, paste the `https://…ics` link.

---

## Day to day
* **Refresh timing:** GitHub checks Dribl every 2 hours. Apple then picks up the change at its next refresh (hourly if you set it up on the Mac as above). Expect changes within about 1–3 hours.
* **Need it now?** Go to GitHub, **Actions → Sync Dribl fixtures → Run workflow**. Then on the Mac choose **Calendar → View → Refresh Calendars**.
* **End of season:** set `active = false`. The feed stays online but stops updating. For next season, paste the new `fixtures_page` (the season ID changes), set `active = true`, and keep the same `file` so existing subscriptions carry on.
* GitHub pauses scheduled jobs after 60 days of inactivity. The workflow re-enables itself to prevent that.

## Troubleshooting
| Symptom | Fix |
|---|---|
| Run log: `none matched the team filter` | `team` / `team_name` is wrong. Run `find-teams`, or loosen `team_name` |
| `Couldn't find the Dribl tenant` | In Chrome, open the fixtures page, press F12, go to the **Network** tab and reload. Click the request starting `mc-api.dribl.com/api/fixtures` and copy its `tenant=` value into `tenant = "..."` |
| `HTTP 403` | Dribl's firewall changed. Re-run later; if it keeps happening, update `curl_cffi` in `requirements.txt` |
| Calendar doesn't change | Check the run log says `UPDATED`, then refresh Calendar. Subscriptions added on iPhone only can refresh slowly. Re-add on the Mac with Location: iCloud |
| Push step fails with 403 | Settings → Actions → General → Workflow permissions → **Read and write** |

## Local / testing
```bash
pip install curl_cffi pytest
python -m pytest -q                       # offline tests
python dribl_calendar.py build            # fetch + write docs/*.ics
python dribl_calendar.py build --from-json saved_response.json   # offline build
```

*Uses Dribl's undocumented public match-centre API, the same one its fixtures page uses, so Dribl could change it without notice. The run fails loudly rather than blanking your calendar: if Dribl returns nothing, the existing feed is kept.*
