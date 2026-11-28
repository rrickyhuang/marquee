# 🎬 Marquee

**Your Letterboxd watchlist, matched against what's actually screening near you — delivered to your inbox.**

Marquee scrapes local theatre showtimes, matches them against your Letterboxd
watchlist, and emails you a digest of the films you want to see that are playing
soon. A companion script asks Claude for monthly recommendations from what's
currently screening, based on your taste profile.

It's built for repertory- and arthouse-heavy cities: if your theatres are listed on
[CinemaClock](https://www.cinemaclock.com), Marquee can watch them for you.

---

## What you get

- **Watchlist digest** (`watchlist_checker.py`) — an email grouped by day → film
  → cinema → showtimes, covering the next few days (`watchlist.lookahead_days`). A second, separate email lists every film playing (grouped by film) so the digest stays under Gmail's ~102 KB clipping size.
  Confident matches are highlighted; uncertain fuzzy matches are flagged separately
  to verify. Films you've already watched are tagged as rewatches.
- **Monthly recommendations** (`recommendations.py`) — excludes everything you've
  already watched or watchlisted, then asks Claude to pick films currently playing that
  fit your taste, with a one-line reason for each.

Both send styled HTML emails via Gmail and can register themselves as scheduled tasks.

## Requirements

- Python 3.9+
- A Gmail account (for sending the digest) with an [App Password](https://support.google.com/accounts/answer/185833)
- An [Anthropic API key](https://console.anthropic.com/) — only for `recommendations.py`
- Theatres that are listed on [CinemaClock](https://www.cinemaclock.com)

## Setup

1. **Install dependencies:**
   ```
   pip install -r requirements.txt
   ```
2. **Create your config:** copy `config.example.yaml` → `config.yaml` and fill in your
   Letterboxd username, theatres, email, location, taste profile, and matching
   thresholds. Every field is documented inline in the example.
   - Find each theatre's CinemaClock URL by searching at
     [cinemaclock.com](https://www.cinemaclock.com) and copying the theatre page URL.
3. **Add your secrets:** copy `.env.example` → `.env` and fill in:
   - `GMAIL_APP_PASSWORD` — Google Account → Security → 2-Step Verification → App
     passwords → generate one for "Mail"
   - `ANTHROPIC_API_KEY` — required for `recommendations.py` only
4. **Add your Letterboxd data:** export your data from Letterboxd (Settings → Data →
   Export your data) and drop the `letterboxd-*.zip` into the project folder. Both
   scripts auto-select the most recently modified export. It supplies your watched
   history and is the fallback if the live watchlist scrape fails.

`config.yaml`, `.env`, and the export ZIP are all gitignored — your personal data never
gets committed.

## Usage

Run either script manually (works on any OS):
```
python watchlist_checker.py     # watchlist digest
python recommendations.py       # monthly AI recommendations
```

Run the tests:
```
pytest
```

### Scheduling (Windows)

On Windows, each script can register itself with Task Scheduler using the
interval/time from `config.yaml`:
```
python watchlist_checker.py --schedule      # every watchlist.schedule_interval_days
python recommendations.py --schedule        # monthly
```

The watchlist digest runs on a fixed day interval (`watchlist.schedule_interval_days`,
default 3) rather than a fixed weekday, so it can be kept in step with
`watchlist.lookahead_days` — matching intervals means every showtime gets covered by
some run, without long gaps between digests.

### Scheduling (Linux server)

`--schedule` is Windows-only. On an always-on Linux box, use cron with
`run_watchlist_checker.sh`, which logs each run to `logs/watchlist.log` and optionally
pings [healthchecks.io](https://healthchecks.io) (`HEALTHCHECKS_URL` in `.env`) so a failed
or missed run alerts you. See [docs/vps-setup.md](docs/vps-setup.md) for the full setup
(user, venv, timezone, secrets, cron line, log rotation).

## How it works

- **Watchlist source:** both scripts scrape your live watchlist page
  (`letterboxd.com/<user>/watchlist/`) using `curl_cffi`, which presents a real-browser
  TLS fingerprint to get past Cloudflare. Letterboxd has no watchlist RSS. If the
  scrape fails, `watchlist_checker.py` falls back to the export ZIP and warns when it's
  more than 14 days old.
- **Watched history** (`recommendations.py`): loads full history from the export ZIP,
  then layers the live activity RSS on top to catch recent watches not yet exported.
- **Export ZIP age** (`watchlist_checker.py`): the digest footer shows how old the ZIP
  is, read from the date in its file name (the file's modified time is only when it was
  copied). Past 35 days (`STALE_ZIP_NOTICE_DAYS`), or with no ZIP at all, the digest adds
  a notice and a ⚠ in the subject asking you to re-export. This never changes the exit
  status; only a stale ZIP used as the watchlist fallback does (14+ days, above).
- **Matching:** theatre listings are fuzzy-matched against Letterboxd titles, since
  CinemaClock titles can differ slightly. Thresholds are configurable in `config.yaml`
  under `matching:`.

## Limitations

- **CinemaClock-only.** Marquee scrapes CinemaClock, so it only works for theatres
  listed there. Scraping depends on CinemaClock's current HTML — if they redesign, the
  parser may need updating.
- **No built-in scheduler outside Windows.** `--schedule` registers a Task Scheduler
  entry on Windows only; on Linux you add the cron line yourself (see above).
- **Gmail-based email.** Sending uses Gmail SMTP with an app password. Other providers
  would need a small change to `send_email()`.

## Project layout

| File | Purpose |
|---|---|
| `watchlist_checker.py` | Watchlist-match digest |
| `recommendations.py` | Monthly AI recommendation digest |
| `config.example.yaml` | Template for your `config.yaml` (gitignored) |
| `.env.example` | Template for your secrets (`.env`, gitignored) |
| `run_watchlist_checker.sh` | Cron wrapper: logging + healthcheck pings (Linux) |
| `docs/vps-setup.md` | Running Marquee on a Linux server |
| `scripts/push_zip.ps1` | Windows helper: copy the newest export ZIP to the server |
| `test_wrapper.py` | Tests for the cron wrapper |
| `test_push_zip.py` | Tests for the ZIP push script (dry run, needs PowerShell) |
| `test_schedule.py` | Tests for the scheduling logic |
| `test_zip_age.py` | Tests for the export ZIP age and notice |
| `conftest.py` | Pytest setup (stubs config so scripts import cleanly) |
| `CLAUDE.md` | Context for AI assistants working on the repo |

## Contributing

Issues and pull requests are welcome. Known improvements and good first tasks are
tracked in the [issue tracker](https://github.com/rrickyhuang/letterboxd-watchlist/issues)
— several are self-contained (unused imports, docstring fixes, added test coverage).

## License

[MIT](LICENSE) © 2026 Ricky Huang

Not affiliated with Letterboxd or CinemaClock. Showtimes are scraped from CinemaClock;
always verify at the venue before heading out.
