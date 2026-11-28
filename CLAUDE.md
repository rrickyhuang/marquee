# Marquee — Project Context

Context for AI assistants working on this repo. Personal, user-specific data
(Letterboxd handle, location, taste profile, five-star films, theatres, email) lives in
`config.yaml`, which is gitignored — copy `config.example.yaml` to get started. Nothing
in this file should contain personal data; keep it that way.

## About this project
Marquee — scrapes local theatre showtimes and emails a digest of Letterboxd
watchlist matches, covering the next few days (`watchlist.lookahead_days`). A separate
`recommendations.py` script generates monthly AI-powered film recommendations.
User-specific settings (theatres, taste profile, email, location, thresholds) live in
`config.yaml`.

## Workflow note
Discuss changes in chat before implementing; Claude Code handles execution only.

## Profile & taste
The user's Letterboxd handle, location, theatre habits, taste profile, and five-star
films are all defined in `config.yaml` under `letterboxd`, `location`, `theatres`, and
`taste_profile`. `recommendations.py` passes the `taste_profile` block to Claude to
personalize recommendations.

## Theatres
Defined in `config.yaml`. Each entry has a name, CinemaClock URL (for scraping), and
homepage URL (for email links). Find CinemaClock URLs at https://www.cinemaclock.com.

## Matching Notes
- Fuzzy matching — CinemaClock titles may differ slightly from Letterboxd titles
- Thresholds live in `config.yaml` under `matching:` (confident, uncertain floor,
  exclude, recommendation score) and `watchlist.lookahead_days` for the lookahead window

## Data Sources
- Watchlist: both scripts scrape the live watchlist page via `curl_cffi` (no watchlist RSS exists; plain urllib is Cloudflare-blocked); `watchlist_checker.py` falls back to the export ZIP if the scrape fails
- Watched (`recommendations.py` only): always loads full history from export ZIP, then layers the live master RSS on top to catch recent watches not yet exported
- Watchlist exclusion (`recommendations.py`): live scrape, ZIP as fallback
- Export ZIP: drop any `letterboxd-*.zip` into the project folder; scripts auto-select the most recently modified one. Gitignored.
- Export ZIP age (`watchlist_checker.py`): shown in the digest footer, parsed from the date in the file name (mtime only as a fallback, since it's the copy time). A notice, never an error or non-zero exit, appears past `STALE_ZIP_NOTICE_DAYS` (35) or when no ZIP exists. A stale ZIP used as the watchlist fallback is still an error at 14 days.

## Email & Scheduling
- Watchlist digest: `watchlist_checker.py` — runs every `watchlist.schedule_interval_days`
  at `watchlist.schedule_time` (Windows Task Scheduler, `/sc daily /mo N`). Kept in step
  with `watchlist.lookahead_days` so runs cover the calendar without gaps or overlap.
- On the Linux VPS the digest runs from cron via `run_watchlist_checker.sh` (logs to
  `logs/watchlist.log`, pings healthchecks.io); setup in `docs/vps-setup.md`. Server
  timezone must match the user's local time (the script uses `date.today()`)
- Monthly recommendations: `recommendations.py` — day(s)/time from `config.yaml` (`recommendations.schedule_*`), via Windows Task Scheduler
- Secrets in `.env`: `GMAIL_APP_PASSWORD`, `ANTHROPIC_API_KEY` (see `.env.example`)
- Email addresses and all other settings in `config.yaml`
- Digest grouped by: day → film → cinema → showtimes
- A second email ("everything playing", grouped by film) is sent separately so each stays under Gmail's ~102 KB clip limit; sizes are logged each run
- Film titles link to Letterboxd. Theatre names link to theatre homepage.
