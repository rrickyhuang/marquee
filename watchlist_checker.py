"""
Marquee — watchlist_checker.py
Scrapes theatre showtimes and emails a weekly digest of Letterboxd watchlist matches.

SETUP:
1. pip install -r requirements.txt
2. Copy config.example.yaml → config.yaml and fill in your values
3. Copy .env.example → .env and add your Gmail app password
4. Run manually: python watchlist_checker.py
5. Schedule weekly: `python watchlist_checker.py --schedule` (Windows Task Scheduler).
   On macOS/Linux, use cron to run the script directly instead.

GMAIL APP PASSWORD:
  Google Account → Security → 2-Step Verification → App passwords
  Generate one for "Mail" — paste the 16-char string in .env.
"""

import csv
import glob
import io
import os
import re
import smtplib
import ssl
import sys
import time
import unicodedata
import urllib.request
import zipfile
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from difflib import SequenceMatcher
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from html import escape, unescape

import yaml

# Windows terminals often default to cp1252; force UTF-8 output
if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# ── CONFIG ────────────────────────────────────────────────────────────────────

_script_dir = os.path.dirname(os.path.abspath(__file__))

# Load .env from the same directory as this script (no extra packages needed)
_env_path = os.path.join(_script_dir, ".env")
if os.path.exists(_env_path):
    with open(_env_path) as _f:
        for _line in _f:
            _line = _line.strip()
            if _line and not _line.startswith("#") and "=" in _line:
                _k, _v = _line.split("=", 1)
                os.environ.setdefault(_k.strip(), _v.strip())


# Keys read when this script starts up; a missing one would otherwise surface as
# a bare KeyError traceback.
_REQUIRED_CONFIG = (
    "letterboxd.username",
    "email.from",
    "email.to",
    "theatres",
    "matching.threshold",
    "matching.uncertain_floor",
    "watchlist.lookahead_days",
)
_REQUIRED_THEATRE_KEYS = ("name", "cinemaclock_url", "homepage")


def _validate_config(cfg):
    """Raise a ValueError naming whatever is missing from config.yaml."""
    hint = "See config.example.yaml for the expected layout."
    if not isinstance(cfg, dict):
        raise ValueError(f"config.yaml is empty or not a mapping of settings. {hint}")
    missing = []
    for path in _REQUIRED_CONFIG:
        node = cfg
        for part in path.split("."):
            if not isinstance(node, dict) or node.get(part) is None:
                missing.append(path)
                break
            node = node[part]
    theatres = cfg.get("theatres")
    if theatres is not None and not isinstance(theatres, list):
        raise ValueError(f"config.yaml: 'theatres' must be a list. {hint}")
    for i, t in enumerate(theatres or [], start=1):
        for key in _REQUIRED_THEATRE_KEYS:
            if not isinstance(t, dict) or t.get(key) is None:
                missing.append(f"theatres[{i}].{key}")
    if missing:
        raise ValueError(f"config.yaml is missing required setting(s): {', '.join(missing)}. {hint}")


def load_config():
    config_path = os.path.join(_script_dir, "config.yaml")
    try:
        with open(config_path, encoding="utf-8") as f:
            cfg = yaml.safe_load(f)
    except FileNotFoundError:
        raise FileNotFoundError(
            "config.yaml not found. Copy config.example.yaml to config.yaml and fill in your values."
        )
    except yaml.YAMLError as e:
        raise ValueError(
            f"config.yaml is not valid YAML: {e}\n"
            "Compare it with config.example.yaml."
        ) from e
    _validate_config(cfg)
    return cfg


_cfg = load_config()

GMAIL_ADDRESS      = os.environ.get("GMAIL_ADDRESS") or _cfg["email"]["from"]
GMAIL_APP_PASSWORD = os.environ.get("GMAIL_APP_PASSWORD", "")
NOTIFY_EMAIL       = _cfg["email"]["to"]

MATCH_THRESHOLD = _cfg["matching"]["threshold"]
UNCERTAIN_FLOOR = _cfg["matching"]["uncertain_floor"]
LOOKAHEAD_DAYS  = _cfg["watchlist"]["lookahead_days"]
LOCATION        = _cfg.get("location", "Local Theatres")

THEATRES, THEATRE_HOMEPAGES = {}, {}
for _t in _cfg["theatres"]:
    THEATRES[_t["name"]] = _t["cinemaclock_url"]
    THEATRE_HOMEPAGES[_t["name"]] = _t["homepage"]

STALE_ZIP_DAYS         = 14   # warn when falling back to an export ZIP older than this
STALE_ZIP_NOTICE_DAYS  = 35   # banner notice (never an error) when the export ZIP is older than this
LETTERBOXD_ACTIVITY_RSS = f"https://letterboxd.com/{_cfg['letterboxd']['username']}/rss/"


# ── LETTERBOXD EXPORT ─────────────────────────────────────────────────────────

# Letterboxd names exports letterboxd-<user>-YYYY-MM-DD-HH-MM-utc.zip.
_EXPORT_NAME_DATE = re.compile(r"-(\d{4})-(\d{2})-(\d{2})-\d{2}-\d{2}-utc\.zip$", re.IGNORECASE)


def find_export_zip():
    """Path of the export ZIP in the project folder (the most recently modified), or None."""
    script_dir = os.path.dirname(os.path.abspath(__file__))
    zips = glob.glob(os.path.join(script_dir, "*.zip"))
    return max(zips, key=os.path.getmtime) if zips else None


def export_zip_age(path, now=None):
    """(age_days, exported_on) for an export ZIP.

    The export date comes from the file name, because the file's modified time is when it
    was copied to this machine, which would make an old export look new. Falls back to the
    modified time if the name doesn't carry a date.
    """
    now = now or datetime.now(timezone.utc)
    m = _EXPORT_NAME_DATE.search(os.path.basename(path))
    if m:
        try:
            exported = date(int(m[1]), int(m[2]), int(m[3]))
            return max((now.date() - exported).days, 0), exported
        except ValueError:
            pass  # impossible date in the name: use the file time instead
    mtime = os.path.getmtime(path)
    exported = datetime.fromtimestamp(mtime, timezone.utc).date()
    return max(int((now.timestamp() - mtime) // 86400), 0), exported


def export_zip_status():
    """{"found": False} or {"found": True, "age_days": int, "exported": date}."""
    path = find_export_zip()
    if not path:
        return {"found": False}
    age_days, exported = export_zip_age(path)
    return {"found": True, "age_days": age_days, "exported": exported}


def load_letterboxd_export():
    """Find the most recent Letterboxd export ZIP in the project folder.

    Returns (watched_norms, watchlist_entries) where:
      watched_norms:      set of normalized titles from watched.csv
      watchlist_entries:  list of (title, year, lb_url) from watchlist.csv
    Returns (set(), []) if no ZIP is found or readable.
    """
    zip_path = find_export_zip()
    if not zip_path:
        return set(), []
    print(f"  Export ZIP: {os.path.basename(zip_path)}")

    watched_norms = set()
    watchlist_entries = []
    try:
        with zipfile.ZipFile(zip_path) as z:
            names = z.namelist()
            if "watched.csv" in names:
                with z.open("watched.csv") as f:
                    for row in csv.DictReader(io.TextIOWrapper(f, encoding="utf-8")):
                        if row.get("Name"):
                            watched_norms.add(normalize(row["Name"]))
            if "watchlist.csv" in names:
                with z.open("watchlist.csv") as f:
                    for row in csv.DictReader(io.TextIOWrapper(f, encoding="utf-8")):
                        if row.get("Name"):
                            watchlist_entries.append((
                                row["Name"],
                                row.get("Year", ""),
                                row.get("Letterboxd URI", ""),
                            ))
    except Exception as e:
        print(f"  Warning: could not read export ZIP ({e})")

    return watched_norms, watchlist_entries


# ── WATCHLIST ──────────────────────────────────────────────────────────────────

def _parse_watchlist_page(html):
    """Extract (title, year, lb_url) tuples from one watchlist HTML page."""
    entries = []
    for tag in re.finditer(r'<[^>]*data-item-link="[^"]*"[^>]*>', html):
        tag = tag.group(0)
        link_m = re.search(r'data-item-link="([^"]*)"', tag)
        name_m = re.search(r'data-item-full-display-name="([^"]*)"', tag)
        if not link_m or not name_m:
            continue
        raw = unescape(name_m.group(1)).strip()
        year_m = re.search(r"\s*\((\d{4})\)\s*$", raw)
        title = raw[: year_m.start()].strip() if year_m else raw
        year = year_m.group(1) if year_m else ""
        if title:
            entries.append((title, year, "https://letterboxd.com" + link_m.group(1)))
    return entries


def fetch_watchlist_page(username=_cfg["letterboxd"]["username"], max_pages=100, errors=None):
    """Scrape the live watchlist from letterboxd.com/<user>/watchlist/.

    Letterboxd has no watchlist RSS (404), and plain urllib gets blocked by
    Cloudflare, so this uses curl_cffi to present a real-browser TLS
    fingerprint. Returns the complete list of (title, year, lb_url), or None if
    anything goes wrong (missing dependency, blocked, no films found, a page
    failing partway) so the caller can fall back to the export ZIP instead of
    trusting a partial list. If `errors` is a list, the reason for a failure is
    appended to it.
    """
    try:
        from curl_cffi import requests as cffi_requests
    except ImportError:
        print("  curl_cffi not installed — cannot scrape live watchlist")
        if errors is not None:
            errors.append("curl_cffi is not installed")
        return None

    entries, seen = [], set()
    try:
        for page in range(1, max_pages + 1):
            url = f"https://letterboxd.com/{username}/watchlist/" + (f"page/{page}/" if page > 1 else "")
            r = cffi_requests.get(url, impersonate="chrome", timeout=20)
            if r.status_code != 200:
                raise RuntimeError(f"HTTP {r.status_code} on page {page}")
            page_entries = _parse_watchlist_page(r.text)
            if not page_entries:
                if page == 1:
                    raise RuntimeError("no films found on page 1")
                break
            for e in page_entries:
                if e[2] not in seen:
                    seen.add(e[2])
                    entries.append(e)
            if f"/watchlist/page/{page + 1}/" not in r.text:
                break
            time.sleep(1)  # be polite
        else:
            raise RuntimeError(f"still more pages after {max_pages}")
    except Exception as e:
        print(f"  Live watchlist scrape failed ({e})")
        if errors is not None:
            errors.append(str(e))
        return None
    return entries


def load_watchlist():
    """Return (entries, info): the watchlist as (title, year, lb_url) triples, and
    a record of where it came from.

    Primary source is the live watchlist page (always current, and reflects
    removals). If that fails, falls back to the export ZIP, which is only as
    fresh as the last time it was exported. If neither works the list is empty.

    info = {"source": "live" | "zip" | "none", "count": int,
            "zip_age_days": int | None, "reason": str}
    where reason says why the live scrape wasn't used (empty for "live").
    """
    print("Loading watchlist...")
    errors = []
    live = fetch_watchlist_page(errors=errors)
    if live:
        print(f"  {len(live)} films from live watchlist page")
        return live, {"source": "live", "count": len(live), "zip_age_days": None, "reason": ""}
    live_reason = errors[-1] if errors else "no films returned"

    _, zip_entries = load_letterboxd_export()
    if not zip_entries:
        print("  Warning: live scrape failed and no export ZIP found — watchlist is empty")
        return [], {
            "source": "none", "count": 0, "zip_age_days": None,
            "reason": f"the live watchlist scrape failed ({live_reason}) and no export ZIP was found",
        }

    age_days, _ = export_zip_age(find_export_zip())
    print(f"  {len(zip_entries)} films from ZIP (fallback)")
    if age_days >= STALE_ZIP_DAYS:
        print(f"  Warning: export ZIP is {age_days} days old — watchlist may be out of date")
    return zip_entries, {
        "source": "zip", "count": len(zip_entries), "zip_age_days": age_days,
        "reason": f"the live watchlist scrape failed ({live_reason})",
    }


def load_watched_titles():
    """Return (watched, note): a set of normalized watched titles, and a note
    ("" when all sources loaded) saying what was unavailable.

    ZIP is the primary source (full history). The activity RSS
    (diary entries at /username/rss/) patches in recent watches not yet
    exported. This RSS feed is distinct from the watchlist RSS and is not
    Cloudflare-blocked.
    """
    watched_norms, _ = load_letterboxd_export()
    note = ""
    try:
        xml = fetch_html(LETTERBOXD_ACTIVITY_RSS)
        for item_m in re.finditer(r"<item>(.*?)</item>", xml, re.DOTALL):
            item = item_m.group(1)
            title_m = re.search(r"<letterboxd:filmTitle>(.*?)</letterboxd:filmTitle>", item)
            if title_m:
                watched_norms.add(normalize(title_m.group(1).strip()))
    except Exception as e:
        print(f"  Warning: could not fetch activity RSS ({e}); using ZIP only")
        note = f"Recent watches couldn't be loaded from Letterboxd ({e}), so the \"already watched\" tags use the export ZIP only."
    return watched_norms, note


# ── LETTERBOXD URL ────────────────────────────────────────────────────────────

def slugify(title):
    """Convert a film title to a Letterboxd-style URL slug."""
    t = _fold_accents(title).lower()
    t = re.sub(r"[^\w\s-]", "", t)
    t = re.sub(r"[\s_]+", "-", t)
    t = re.sub(r"-+", "-", t)
    return t.strip("-")


def _fold_accents(text):
    """Strip accents ("Amélie" -> "Amelie"); Letterboxd slugs are ASCII."""
    return "".join(c for c in unicodedata.normalize("NFD", text) if not unicodedata.combining(c))


# Characters a Letterboxd slug is built from reliably; anything else left after
# folding accents (parentheses, symbols, letters like "ø" or "³") makes the guessed
# slug unlikely to match a real film.
_SLUG_SAFE_TITLE = re.compile(r"[A-Za-z0-9\s'\u2019.,:;!?&-]+")
# CinemaClock appends format/event wording ("... 3D", "... 40th Anniversary",
# "... Dolby Atmos"), so it only counts near the end of the title. Bare words that
# are also real titles ("Anniversary", "Encore") are deliberately not listed.
_EVENT_SUFFIX = re.compile(
    r"\b(?:3D|IMAX|4DX|ScreenX|Dolby|D-BOX|Q\s*&\s*A|Sing-?Along|\d+(?:st|nd|rd|th)\s+Anniversary)\b"
    r"(?:\W+\w+){0,3}\W*$",
    re.IGNORECASE,
)


def _slug_is_reliable(title):
    """Whether slugify(title) is likely to be the film's real Letterboxd slug."""
    folded = _fold_accents(title)
    return bool(_SLUG_SAFE_TITLE.fullmatch(folded)) and not _EVENT_SUFFIX.search(folded)


def lb_film_url(title, year=""):
    """Slug-based Letterboxd film URL for ordinary titles; a search URL when the
    title is empty or its slug would be a guess (letters that don't fold to ASCII,
    unusual punctuation, or trailing format/event wording like "3D" or "Q&A")."""
    import urllib.parse
    slug = slugify(title)
    if slug and _slug_is_reliable(title):
        return f"https://letterboxd.com/film/{slug}/"
    query = urllib.parse.quote_plus(f"{title} {year}".strip())
    return f"https://letterboxd.com/search/{query}/"


# ── SCRAPING ──────────────────────────────────────────────────────────────────

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.5",
}


def fetch_html(url):
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=15) as r:
        return r.read().decode("utf-8", errors="replace")


def parse_relative_date(text, today):
    """Convert CinemaClock date strings to a date object. Returns None if unparseable.

    Handles: "Today", "Tomorrow", "Fri Mar 21", "Friday March 21", etc.
    """
    text = text.strip()
    lower = text.lower()
    if lower == "today":
        return today
    if lower == "tomorrow":
        return today + timedelta(days=1)
    text = re.sub(r"\bSept\b", "Sep", text, flags=re.IGNORECASE)  # %b only knows "Sep"
    # Formats like "Mar 18", "Fri Mar 21", "Friday March 21". Parsed with an explicit
    # year (a yearless strptime assumes 1900, which has no Feb 29); a date more than
    # 60 days in the past is taken to be next year's.
    for fmt in ("%b %d", "%B %d", "%a %b %d", "%A %b %d", "%a %B %d", "%A %B %d"):
        for year in (today.year, today.year + 1):
            try:
                candidate = datetime.strptime(f"{text} {year}", f"{fmt} %Y").date()
            except ValueError:
                continue
            if (candidate - today).days >= -60:
                return candidate
    return None


def fmt_time(data_time_str):
    """Convert CinemaClock data-time='HHMM' (24h) to '9:30pm' display string."""
    t = int(data_time_str)
    h, m = t // 100, t % 100
    suffix = "am" if h < 12 else "pm"
    h12 = h % 12 or 12
    return f"{h12}:{m:02d}{suffix}"


def extract_dated_showtimes(block, today, stats=None):
    """Scan a movie's HTML block and return list of {date, time} dicts.

    CinemaClock structure:
        <u>Thu <span class="timesdate">Mar 19</span></u>
        <i><span class="tix" data-time="1130">11:30am </span> ...</i>

    A showtime is only kept when the date header above it parsed. Times that
    follow an unparseable header, or that appear before any header, are dropped
    rather than guessed (the old behaviour put them on the previous header's day
    or on today). Pass a dict as `stats` to have the drops counted:
    stats["unparsed_headers"] and stats["undated_showtimes"].
    """
    if stats is None:
        stats = {}
    showtimes = []
    current_date = None

    # Match either a timesdate span (date like "Mar 18") or a tix/notix span (data-time="HHMM")
    token_re = re.compile(
        r'class=["\']timesdate["\'][^>]*>\s*([^<]+?)\s*<'
        r'|class=["\'](?:tix|notix)[^"\']*["\'][^>]*\bdata-time=["\'](\d{3,4})["\']',
        re.IGNORECASE,
    )

    for m in token_re.finditer(block):
        date_text, data_time = m.group(1), m.group(2)
        if date_text:
            current_date = parse_relative_date(date_text.strip(), today)
            if current_date is None:
                stats["unparsed_headers"] = stats.get("unparsed_headers", 0) + 1
        elif data_time:
            if current_date is None:
                stats["undated_showtimes"] = stats.get("undated_showtimes", 0) + 1
            else:
                showtimes.append({"date": current_date.isoformat(), "time": fmt_time(data_time)})

    return showtimes


def scrape_cinemaclock(url, attempts=2, retry_delay=2):
    """Scrape a CinemaClock theatre page. Returns (films, status).

    films is a list of {title, year, showtimes, url} dicts; showtimes is a list
    of {date: 'YYYY-MM-DD', time: 'H:MM'} dicts.

    status is {"state": "ok" | "failed" | "suspicious", "reason": str}, so an
    unreadable theatre isn't mistaken for a quiet week:
      failed      the page couldn't be fetched (after `attempts` tries) or parsed
      suspicious  it loaded but looks wrong: no film listings, listings with no
                  readable showtimes, or showtimes dropped for unreadable dates
    """
    html, error = None, None
    for attempt in range(1, attempts + 1):
        try:
            html = fetch_html(url)
            break
        except Exception as e:
            error = e
            if attempt < attempts:
                print(f"  Fetch failed ({e}); retrying in {retry_delay}s...")
                time.sleep(retry_delay)
    if html is None:
        print(f"  Error scraping {url}: {error}")
        return [], {"state": "failed", "reason": f"could not fetch the page ({error})"}

    try:
        today = date.today()
        date_stats = {}
        films = []
        blocks = re.split(r'(?=<div[^>]+class="showtimeblock movie)', html)
        for block in blocks:
            # Title: <h3 class='movietitle ...'><a href='/movies/slug'>TITLE</a></h3>
            title_m = re.search(
                r"<h3[^>]+class=['\"]movietitle[^'\"]*['\"][^>]*>"
                r".*?<a[^>]*href=['\"]([^'\"]+)['\"][^>]*>([^<]+)</a></h3>",
                block, re.DOTALL,
            )
            if not title_m:
                continue
            movie_path, title = title_m.group(1), unescape(title_m.group(2)).strip()
            if not title:
                continue
            movie_url = f"https://www.cinemaclock.com{movie_path}"

            # Year: CinemaClock's film slug ends in it (/movies/forgotten-island-2026)
            # for nearly every film; fall back to the first 4-digit year in the
            # moviegenre paragraph. Stays blank for one-off events.
            genre_m = re.search(
                r"class=['\"]moviegenre['\"][^>]*>(.*?)</p>", block, re.DOTALL
            )
            year = ""
            slug_m = re.search(r"-((?:19|20)\d{2})$", movie_path)
            if slug_m:
                year = slug_m.group(1)
            elif genre_m:
                yr = re.search(r"\b((?:19|20)\d{2})\b", genre_m.group(1))
                year = yr.group(1) if yr else ""

            # Runtime ("1h49m" / "45m") sits in the same moviegenre paragraph;
            # absent for one-off events.
            runtime = ""
            if genre_m:
                rt = re.search(r"(?<!\w)(?:(\d+)h)?(\d{1,2})m(?!\w)", genre_m.group(1))
                if rt:
                    runtime = f"{rt.group(1)}h{rt.group(2)}m" if rt.group(1) else f"{rt.group(2)}m"

            showtimes = extract_dated_showtimes(block, today, date_stats)
            films.append({
                "title": title,
                "year": year,
                "runtime": runtime,
                "showtimes": showtimes,
                "url": movie_url,
            })
    except Exception as e:
        print(f"  Error scraping {url}: {e}")
        return [], {"state": "failed", "reason": f"could not parse the page ({e})"}

    reasons = []
    if not films:
        reasons.append("no film listings found on the page (layout change, or a wrong theatre URL?)")
    elif not any(f["showtimes"] for f in films):
        reasons.append(f"{len(films)} film(s) listed but no showtimes could be read")
    dropped = date_stats.get("unparsed_headers", 0), date_stats.get("undated_showtimes", 0)
    if dropped[1]:
        reasons.append(
            f"{dropped[1]} showtime(s) skipped because their date header "
            + ("was unreadable" if dropped[0] else "was missing")
        )
    if reasons:
        status = {"state": "suspicious", "reason": "; ".join(reasons)}
        print(f"  ! {status['reason']}")
        return films, status
    return films, {"state": "ok", "reason": ""}




# ── MATCHING ──────────────────────────────────────────────────────────────────

def normalize(title):
    """Lowercase, strip articles, remove punctuation for comparison."""
    t = title.lower()
    t = re.sub(r"^(the|a|an)\s+", "", t)
    t = re.sub(r"[^\w\s]", "", t)
    t = re.sub(r"\s+", " ", t).strip()
    return t


def similarity(a, b):
    return SequenceMatcher(None, normalize(a), normalize(b)).ratio()


def _title_words(title):
    """Normalized, accent-folded words of a title ("Amélie" and "Amelie" agree)."""
    folded = unicodedata.normalize("NFD", normalize(title))
    return set("".join(c for c in folded if not unicodedata.combining(c)).split())


def shares_enough_words(a, b):
    """Whether two titles share whole words covering more than half of the shorter
    title. SequenceMatcher scores unrelated short titles highly on common
    substrings ("Toy Story 5" vs "Tokyo Story", "Crossing" vs "Crashing"); a real
    match shares most of its words, however the rest differs."""
    wa, wb = _title_words(a), _title_words(b)
    if not wa or not wb:
        return False
    return len(wa & wb) / min(len(wa), len(wb)) > 0.5


def years_compatible(a, b, tolerance=1):
    """False only when both years are known and differ by more than tolerance
    (a same-titled remake or a different film). Unknown years never conflict;
    the tolerance covers festival-vs-theatrical release-year differences."""
    try:
        return abs(int(a) - int(b)) <= tolerance
    except (TypeError, ValueError):
        return True


YEAR_CONFLICT_MIN_SCORE = 0.95  # a year-conflicting candidate must be a near-exact title match


def match_against_watchlist(scraped_films, watchlist):
    """watchlist items are (title, year, lb_url) triples.

    Below the confident threshold a candidate must also share whole words with the
    showing (see shares_enough_words); a high character-level score alone isn't
    enough to surface a possible match.

    A candidate whose year conflicts with the showing's is usually a remake or
    unrelated film, so it only survives as a near-exact title match and is then
    never "confident" — only surfaced as a possible match. (CinemaClock's year is
    the local release year and Letterboxd's is the first release, so a genuine
    match can occasionally differ by more than a year; better flagged than lost.)
    """
    matches = []
    uncertain = []
    for film in scraped_films:
        best_key = (0, True)  # (score, year_ok) — prefer higher score, then agreeing years
        best_wl = None
        for entry in watchlist:
            year_ok = years_compatible(film.get("year"), entry[1] if len(entry) > 1 else "")
            score = similarity(film["title"], entry[0])
            if not year_ok and score < YEAR_CONFLICT_MIN_SCORE:
                continue
            if score < MATCH_THRESHOLD and not shares_enough_words(film["title"], entry[0]):
                continue
            if (score, year_ok) > best_key:
                best_key = (score, year_ok)
                best_wl = entry
        best_score, year_ok = best_key
        if best_wl is None:
            continue
        found = {**film, "wl_title": best_wl[0], "wl_year": best_wl[1] if len(best_wl) > 1 else "",
                 "lb_url": best_wl[2] if len(best_wl) > 2 else "", "score": best_score}
        if best_score >= MATCH_THRESHOLD and year_ok:
            matches.append(found)
        elif best_score >= UNCERTAIN_FLOOR:
            uncertain.append(found)
    return matches, uncertain


# ── EMAIL ─────────────────────────────────────────────────────────────────────

def _time_sort_key(time_str):
    """Return a (hour24, minute) tuple for sorting '9:30pm', '11:00am', etc."""
    m = re.match(r"(\d+):(\d+)(am|pm)", time_str)
    if not m:
        return (0, 0)
    h, mn, suffix = int(m.group(1)), int(m.group(2)), m.group(3)
    if suffix == "pm" and h != 12:
        h += 12
    elif suffix == "am" and h == 12:
        h = 0
    return (h, mn)


def group_by_film(entries):
    """Collapse flat [{title, theatre, time, ...}] into per-film groups.

    Returns list of:
        {title, year, runtime, wl_title, url,
         theatres: [{name, url, times: [str, ...]}, ...]}
    sorted alphabetically by title.
    """
    films = {}
    for e in entries:
        f = films.setdefault(e["title"], {
            "title": e["title"],
            "year": e["year"],
            "runtime": e.get("runtime", ""),
            "wl_title": e.get("wl_title", ""),
            "wl_year": e.get("wl_year", ""),
            "url": e["url"],
            "watched": e.get("watched", False),
            "theatres": {},
        })
        t = f["theatres"].setdefault(e["theatre"], {"url": e["theatre_url"], "times": []})
        t["times"].append(e["time"])

    result = []
    for f in films.values():
        theatres = [
            {"name": name, "url": info["url"],
             "times": sorted(info["times"], key=_time_sort_key)}
            for name, info in sorted(f["theatres"].items())
        ]
        result.append({**f, "theatres": theatres})
    return sorted(result, key=lambda f: f["title"])


# ── EMAIL STYLE — "Marquee" ticket/marquee visual identity ────────────────────
# Plain system fonts only (Georgia/Arial/Courier New) — no @font-face, since
# Gmail/Outlook strip embedded webfonts.
#
# Light mode only. Gmail's mobile app runs its own automatic dark-mode
# re-coloring pass over emails regardless of the <meta color-scheme> hint or
# an explicit @media (prefers-color-scheme: dark) block — an intentional dark
# palette was tried and abandoned because Gmail kept overriding specific
# elements (the board) back to dark anyway, so a maintained dark variant
# wasn't buying anything. Not worth the upkeep; this is light-only by design.
#
# NOTE: no CSS custom properties (var()) here — Gmail's mobile apps don't
# support them at all, which silently drops every color/background/border
# tied to a variable while structural CSS (flex, literal px, font-weight)
# survives. Every color below is a literal value.
#
# NOTE: no position:absolute layout (bulb frame) and no writing-mode/rotated
# text (ticket stub) — both rendered broken in real-world Gmail testing
# (bulbs collapsed into a stray inline blob; rotated stub text forced its
# flex sibling to an oversized height). Replaced with plain-flow rows and a
# simple horizontal bottom bar, which survive Gmail's rendering.
MARQUEE_CSS = """
  * { box-sizing: border-box; }
  body { margin:0; background:#d9c69a; font-family:Georgia,'Times New Roman',serif;
         padding:24px 12px; }
  .email { max-width:600px; margin:0 auto; background:#ecdcae;
           box-shadow:0 16px 44px rgba(28,21,18,0.25); }
  .proscenium { height:16px;
                background:repeating-linear-gradient(100deg, #8f0016 0 9px, #c20120 9px 18px); }
  .board-wrap { padding:30px 32px 8px; text-align:center;
                background:radial-gradient(ellipse 70% 100% at 50% 0%, rgba(232,165,48,0.30), transparent 70%); }
  .bulb-row { text-align:center; }
  .bulb-row.top { margin-bottom:12px; }
  .bulb-row.bottom { margin-top:12px; }
  .fbulb { display:inline-block; width:6px; height:6px; margin:0 4px; border-radius:50%; background:#e8a530;
           box-shadow:0 0 6px #e8a530, 0 0 2px #fff6dd inset; }
  .board { position:relative; display:inline-block; background:#faf6ec;
           background-image:repeating-linear-gradient(to bottom, transparent 0 13px, rgba(36,26,18,0.06) 13px 14px);
           border:3px solid #241a12; border-radius:3px; padding:18px 22px 16px;
           box-shadow:0 0 0 6px #e8a530; text-align:center; }
  .board-row { font-family:Arial,Helvetica,sans-serif; font-weight:900; font-size:38px; line-height:1;
               letter-spacing:-0.01em; color:#241a12; }
  .subhead { font-family:Arial,Helvetica,sans-serif; font-size:11px; font-weight:700;
             letter-spacing:0.08em; text-transform:uppercase; color:#8f0016;
             text-align:center; white-space:nowrap; margin:10px 0 0; }
  .subhead .star { color:#e8a530; margin:0 6px; }
  .subhead b { color:#241a12; font-style:normal; }
  .datestamp { text-align:center; font-size:12px; font-style:italic; color:#7c6c58; margin:10px 0 0; }
  .content { padding:8px 32px 30px; }
  .day-head { font-family:Arial,Helvetica,sans-serif; font-size:17px; font-weight:900;
              letter-spacing:0.03em; text-transform:uppercase; color:#c20120;
              text-shadow:1.5px 1.5px 0 rgba(0,0,0,0.25);
              border-bottom:4px double #c20120; padding-bottom:7px; margin:34px 0 18px; }
  /* Section title (one per email, e.g. "All Films Playing This Week") —
     reads as a level above the .day-head headings used in the watchlist
     sections above it. */
  .section-head { font-family:Arial,Helvetica,sans-serif; font-size:13px; font-weight:900;
                   letter-spacing:0.12em; text-transform:uppercase; color:#241a12;
                   text-align:center; border-top:2px solid #e8a530; border-bottom:2px solid #e8a530;
                   padding:8px 0; margin:40px 0 6px; }
  .verify-note { font-size:12px; font-style:italic; color:#7c6c58; margin:16px 0 10px; }
  .film-group { margin-bottom:8px; }
  .film-header { margin:20px 0 8px; }
  .film-title { color:#241a12; text-decoration:none; font-size:19px; font-weight:800; letter-spacing:0.01em; }
  .film-title.uncertain { color:#6f5c42; font-weight:700; }
  .film-year { font-family:Georgia,serif; color:#6f5c42; font-size:13px; margin-left:7px; }
  .wl-note { display:block; font-family:'Courier New',Courier,monospace; font-size:11px;
             color:#9c8a6c; margin-top:6px; }
  .tag { display:inline-block; font-family:'Courier New',Courier,monospace; text-transform:uppercase;
         letter-spacing:0.06em; font-size:9.5px; font-weight:700; color:#c20120;
         border:1px solid #c20120; padding:2px 7px; border-radius:3px; margin-left:8px; vertical-align:middle; }
  .tag.watched { color:#9c8a6c; border-color:#9c8a6c; }
  .ticket { position:relative; background:#faf3df;
            border:2px solid #241a12; border-radius:6px; box-shadow:0 6px 16px -4px rgba(28,21,18,0.25);
            overflow:hidden; margin-bottom:10px; }
  .ticket::before { content:""; position:absolute; top:0; left:0; right:0; height:5px; background:#c20120; }
  .ticket.uncertain::before { background:#e8a530; opacity:0.75; }
  .ticket.other::before { background:#e8a530; }
  .ticket-frame { position:absolute; inset:9px 6px 6px; border:1px dashed #d8c48f;
                  border-radius:4px; opacity:0.7; pointer-events:none; }
  .ticket-main { padding:14px 18px 8px; }
  .ticket-eyebrow { font-family:'Courier New',Courier,monospace; font-size:8px;
                    font-weight:700; letter-spacing:0.12em; text-transform:uppercase; color:#e8a530; }
  .ticket.uncertain .ticket-eyebrow { color:#9c8a6c; }
  .ticket-stars { font-size:7px; letter-spacing:4px; color:#e8a530; opacity:0.5; margin-left:6px; }
  .ticket.uncertain .ticket-stars { color:#9c8a6c; }
  .venue-name { display:block; font-family:Georgia,serif; font-weight:700; font-size:13.5px; color:#241a12;
                text-decoration:none; border-bottom:1px solid #9c8a6c; margin:6px 0 8px; }
  .ticket.uncertain .venue-name, .ticket.other .venue-name { color:#6f5c42; }
  .time { display:inline-block; font-family:'Courier New',Courier,monospace; font-weight:700; font-size:12px;
          color:#8f0016; background:rgba(194,1,32,0.10); border:1px solid rgba(194,1,32,0.4);
          border-radius:3px; padding:2px 7px; margin:0 5px 6px 0; }
  .ticket.uncertain .time, .ticket.other .time { color:#6f5c42; background:transparent; border-color:#9c8a6c; }
  .ticket-stub-bar { border-top:1px dashed #d8c48f; padding:5px 18px; text-align:right;
                     font-family:'Courier New',Courier,monospace; font-size:9px; letter-spacing:0.06em;
                     text-transform:uppercase; color:#9c8a6c; opacity:0.75; }
  .no-matches { color:#7c6c58; margin:16px 0; }
  .other-row { padding:6px 0; border-bottom:1px solid #d8c48f; }
  .other-title { font-family:Georgia,serif; font-weight:700; font-size:13.5px; color:#241a12; text-decoration:none; }
  .other-year { color:#7c6c58; font-size:11px; margin-left:5px; }
  .other-watched { color:#9c8a6c; font-size:10px; font-style:italic; margin-left:6px; }
  .other-venue { display:block; font-size:11.5px; color:#6f5c42; margin-top:2px; }
  .other-venue b { color:#8f0016; font-weight:700; }
  .divider { position:relative; height:1px; background:#d8c48f; margin:30px 0 20px; }
  .divider::after { content:"\\25C6"; position:absolute; left:50%; top:50%; transform:translate(-50%,-50%);
                     background:#ecdcae; color:#e8a530; padding:0 12px; font-size:10px; }
  /* Plain solid-color elements, not a CSS gradient/clip-path shape — Gmail
     doesn't reliably render either (confirmed: clip-path was ignored
     entirely and the repeating-gradient rendered as two flat bars instead
     of a repeating stripe). Individual elements with solid backgrounds
     can't fail to render. */
  .popcorn-wrap { text-align:center; margin:0 0 12px; }
  .popcorn-stripe { display:inline-block; width:3px; height:22px; }
  .popcorn-stripe.red { background:#c20120; }
  .popcorn-stripe.white { background:#ffffff; border-left:1px solid #d8c48f; border-right:1px solid #d8c48f; }
  .footer-stars { text-align:center; font-size:8px; letter-spacing:6px; color:#e8a530; opacity:0.5; margin:0 0 10px; }
  .footer { font-size:11px; color:#7c6c58; line-height:1.7; text-align:center; }
  .footer a { color:#c20120; text-decoration:none; }
  .footer-fineprint { font-family:'Courier New',Courier,monospace; font-size:9px; letter-spacing:0.04em;
                       color:#9c8a6c; opacity:0.65; text-align:center; margin:10px 0 0; }
"""


def _render_ticket(f, variant, eyebrow, stub_label, tag_html=""):
    """Render one film as a header plus one ticket per theatre (variant:
    'confident' | 'uncertain' | 'other'). Splitting per-theatre keeps each
    ticket short — a single ticket holding every theatre's showtimes for a
    wide-release film stretched into an unrecognizable wall of pills."""
    title_class = "film-title" if variant == "confident" else "film-title uncertain"
    wl_year = f' ({escape(str(f["wl_year"]))})' if f.get("wl_year") else ""
    wl_note = (
        f'<span class="wl-note">→ matched from watchlist: "{escape(f["wl_title"])}"{wl_year}</span>'
        if variant == "uncertain" and f.get("wl_title") else ""
    )
    header = f"""
    <div class="film-header {variant}">
      <a href="{f['url']}" class="{title_class}">{escape(f['title'])}</a><span class="film-year">{escape(str(f['year']))}</span>{tag_html}
      {wl_note}
    </div>
    """
    runtime_html = f" · {escape(f['runtime'])}" if f.get("runtime") else ""
    tickets = "".join(
        f"""
        <div class="ticket {variant}">
          <div class="ticket-frame" aria-hidden="true"></div>
          <div class="ticket-main">
            <span class="ticket-eyebrow">{eyebrow}</span><span class="ticket-stars">★ ★ ★</span>
            <a href="{t['url']}" class="venue-name">{escape(t['name'])}</a>
            {"".join(f'<span class="time">{tm}</span>' for tm in t['times'])}
          </div>
          <div class="ticket-stub-bar">{stub_label}{runtime_html} · No. {abs(hash(f['title'] + t['name'])) % 10000:04d}</div>
        </div>
        """
        for t in f["theatres"]
    )
    return f'<div class="film-group">{header}{tickets}</div>'


def _group_other_by_film(other_by_date):
    """Group the "all films playing" entries by film across all days —
    unlike group_by_film (used by the watchlist sections, which only ever
    sees one day at a time), this needs to keep each showtime's day label
    so a multi-day listing doesn't lose track of which day a time belongs to.

    Returns list of {title, year, url, watched,
        theatres: [{name, url, days: [{label, times}]}]}
    sorted alphabetically by title.
    """
    films = {}
    for date_str in sorted(other_by_date):
        d = datetime.strptime(date_str, "%Y-%m-%d")
        day_label = d.strftime("%a")  # e.g. "Thu"
        for e in other_by_date[date_str]:
            f = films.setdefault(e["title"], {
                "title": e["title"], "year": e["year"], "url": e["url"],
                "watched": e.get("watched", False), "theatres": {},
            })
            t = f["theatres"].setdefault(e["theatre"], {"days": {}})
            times = t["days"].setdefault(day_label, [])
            if e["time"] not in times:
                times.append(e["time"])

    result = []
    for f in films.values():
        # dict preserves insertion order, and days were inserted in
        # chronological order (outer loop above iterates sorted dates)
        theatres = [
            {
                "name": name,
                "days": [
                    {"label": label, "times": sorted(times, key=_time_sort_key)}
                    for label, times in info["days"].items()
                ],
            }
            for name, info in sorted(f["theatres"].items())
        ]
        result.append({**f, "theatres": theatres})
    return sorted(result, key=lambda f: f["title"])


def _render_other_row(f):
    """Compact plain-list row for the low-priority "all films playing" section
    — intentionally not ticket-styled: this is auxiliary info, not a watchlist
    match, so it shouldn't compete visually. It's also the bulk of the email's
    bytes, so it's kept lean: one line per theatre (all days inline), and no
    per-row theatre links (the footer already links every theatre)."""
    watched_html = '<span class="other-watched">(watched)</span>' if f.get("watched") else ""
    venue_lines = "".join(
        f'<span class="other-venue"><b>{escape(t["name"])}</b> '
        + " · ".join(f'{d["label"]} {", ".join(d["times"])}' for d in t["days"])
        + "</span>"
        for t in f["theatres"]
    )
    return (
        f'<div class="other-row"><a href="{f["url"]}" class="other-title">{escape(f["title"])}</a>'
        f'<span class="other-year">{escape(str(f["year"]))}</span>{watched_html}{venue_lines}</div>'
    )


# Gmail clips a message once its HTML passes ~102 KB (stripping formatting behind
# "View entire message"), so the digest is built to stay under this budget.
GMAIL_BUDGET_BYTES = 98_000


def _minify_css(css):
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    css = re.sub(r"\s+", " ", css)
    return re.sub(r"\s*([{};,>])\s*", r"\1", css).strip()


def _minify_html(html):
    html = re.sub(r"\s*\n\s*", " ", html)
    return re.sub(r">\s+<", "><", html).strip()


def collect_health(theatre_status, watchlist_info, watched_note="", zip_status=None):
    """Summarise a run's problems for the email banner and the exit status.

    Returns {"errors": [...], "notices": [...], "unchecked": {theatre: reason},
    "zip_line": str}. Errors mean the digest can't be fully trusted (and make the run
    exit non-zero); notices are worth knowing but don't. zip_status (from
    export_zip_status) adds the footer's ZIP-age line and, once the export is older
    than STALE_ZIP_NOTICE_DAYS or missing, a notice. It is never an error.
    """
    errors, notices = [], []
    unchecked = {}
    for name, st in theatre_status.items():
        if st["state"] != "ok":
            errors.append(f"{name}: {st['reason']}")
            unchecked[name] = st["reason"]
    if watchlist_info["source"] == "zip":
        age = watchlist_info["zip_age_days"]
        msg = (f"The watchlist came from an export ZIP ({age} day(s) old) because "
               f"{watchlist_info['reason']}; recent additions and removals may be missing.")
        (errors if age >= STALE_ZIP_DAYS else notices).append(msg)
    if watched_note:
        notices.append(watched_note)
    zip_line = ""
    if zip_status is not None:
        if zip_status["found"]:
            age, exported = zip_status["age_days"], f"{zip_status['exported']:%Y-%m-%d}"
            zip_line = f"Export ZIP: {age} day(s) old (exported {exported})"
            # A ZIP-sourced watchlist already reports its age above; don't say it twice.
            if age >= STALE_ZIP_NOTICE_DAYS and watchlist_info["source"] != "zip":
                notices.append(
                    f"The Letterboxd export ZIP is {age} days old (exported {exported}), so older "
                    "watches logged since then may be missing from the \"already watched\" tags. "
                    "Re-export from Letterboxd (Settings > Import & Export) and copy the ZIP to the server.")
        else:
            zip_line = "Export ZIP: none found"
            notices.append(
                "No Letterboxd export ZIP was found, so the \"already watched\" tags only reflect "
                "recent activity. Export your data from Letterboxd and copy the ZIP to the server.")
    return {"errors": errors, "notices": notices, "unchecked": unchecked, "zip_line": zip_line}


def _health_banner(health):
    """Visible warning block for the top of an email; empty when the run was clean."""
    if not health or not (health["errors"] or health["notices"]):
        return ""
    items = "".join(f"<li>{escape(m)}</li>" for m in health["errors"] + health["notices"])
    headline = "This run had problems — treat the results below as incomplete." if health["errors"] \
        else "Heads up about this run:"
    return (
        '<div style="border:2px solid #b3261e;background:#fdecea;color:#5c1a14;'
        'padding:10px 14px;margin:0 0 18px;font-size:13px;line-height:1.45;">'
        f'<b>⚠ {headline}</b><ul style="margin:6px 0 0 18px;padding:0;">{items}</ul></div>'
    )


def _wrap_email(subhead_label, body_html, theatre_urls, health=None):
    """Shared Marquee shell (proscenium, lit board, footer) around a body.

    health (from collect_health) adds a warning banner above the body and keeps
    theatres that couldn't be read out of the "Theatres checked" list.
    """
    unchecked = (health or {}).get("unchecked", {})
    today_str = datetime.now().strftime("%B %d, %Y")
    bulb_row = ('<span class="fbulb"></span>' * 9)
    theatre_list = " · ".join(
        f'<a href="{url}">{escape(name)}</a>'
        for name, url in theatre_urls.items()
        if name not in unchecked
    )
    theatres_line = f"Theatres checked: {theatre_list}<br>" if theatre_list else ""
    if unchecked:
        theatres_line += f"<b>Not checked (see warning above):</b> {escape(', '.join(unchecked))}<br>"
    zip_line = (health or {}).get("zip_line", "")
    if zip_line:
        theatres_line += f"{escape(zip_line)}<br>"
    html = f"""
    <html><head>
    <meta name="color-scheme" content="light">
    <meta name="supported-color-schemes" content="light">
    <style>{_minify_css(MARQUEE_CSS)}</style></head><body>
    <div class="email">
      <div class="proscenium"></div>
      <div class="board-wrap">
        <div class="bulb-row top" aria-hidden="true">{bulb_row}</div>
        <div class="board">
          <div class="board-row">MARQUEE</div>
          <p class="subhead"><span class="star">★</span>{escape(LOCATION)} <b>{subhead_label}</b><span class="star">★</span></p>
        </div>
        <div class="bulb-row bottom" aria-hidden="true">{bulb_row}</div>
        <p class="datestamp">{today_str}</p>
      </div>
      <div class="content">
        {_health_banner(health)}{body_html}
        <div class="divider"></div>
        <div class="popcorn-wrap" aria-hidden="true"><span class="popcorn-stripe red"></span><span class="popcorn-stripe white"></span><span class="popcorn-stripe red"></span><span class="popcorn-stripe white"></span><span class="popcorn-stripe red"></span></div>
        <p class="footer-stars">★ ★ ★</p>
        <p class="footer">
          {theatres_line}Showtimes via CinemaClock. Verify at venue before going.
        </p>
        <p class="footer-fineprint">One digest per household · No refunds, exchanges, or regrets · Void where showtimes have changed</p>
      </div>
    </div>
    </body></html>
    """
    return _minify_html(html)


def _log_size(label, html):
    size = len(html.encode("utf-8"))
    print(f"  {label} email size: {size / 1024:.0f} KB (Gmail clips at ~102 KB)")


def build_email_html(entries_by_date, theatre_urls, health=None):
    """Build the watchlist digest email, grouped by day.

    entries_by_date: {
        'YYYY-MM-DD': {
            'confident': [{title, year, wl_title, theatre, theatre_url, time, url}, ...],
            'uncertain': [...],
        }
    }
    """
    has_any = any(
        day["confident"] or day["uncertain"]
        for day in entries_by_date.values()
    )

    body = ""
    if not has_any:
        body += '<p class="no-matches">No watchlist matches this week.</p>'
    else:
        for date_str in sorted(entries_by_date):
            day = entries_by_date[date_str]
            if not day["confident"] and not day["uncertain"]:
                continue

            # Format day heading: "Wednesday, March 18"
            d = datetime.strptime(date_str, "%Y-%m-%d")
            day_label = d.strftime("%A, %B %-d") if sys.platform != "win32" else d.strftime("%A, %B {d}").replace("{d}", str(d.day))

            body += f'<h3 class="day-head">{day_label}</h3>'

            if day["confident"]:
                for f in group_by_film(day["confident"]):
                    tag_html = '<span class="tag">Rewatch</span>' if f.get("watched") else ""
                    body += _render_ticket(f, "confident", "Now Showing", "Admit One", tag_html)

            if day["uncertain"]:
                body += '<p class="verify-note">Possible matches — verify before going:</p>'
                for f in group_by_film(day["uncertain"]):
                    tag_html = '<span class="tag">Rewatch</span>' if f.get("watched") else ""
                    body += _render_ticket(f, "uncertain", "Possible Match", "Verify", tag_html)

    html = _wrap_email("Watchlist Digest", body, theatre_urls, health)
    _log_size("Watchlist", html)
    return html


def build_all_films_html(other_by_date, theatre_urls, max_bytes=GMAIL_BUDGET_BYTES, health=None):
    """Build the "everything playing" email, grouped by film (each film appears
    once with every theatre/day/time underneath). If it would exceed max_bytes,
    already-watched films are dropped, with a note saying so.

    other_by_date: {
        'YYYY-MM-DD': [{title, year, theatre, theatre_url, time, url}, ...]
    }
    """
    grouped = _group_other_by_film(other_by_date)

    def render(films, note=""):
        body = '<h2 class="section-head">All Films Playing This Week</h2>' + note
        if not films:
            body += '<p class="no-matches">Nothing listed for this week.</p>'
        return _wrap_email("All Films Playing", body + "".join(_render_other_row(f) for f in films), theatre_urls, health)

    html = render(grouped)
    if len(html.encode("utf-8")) > max_bytes:
        print("  ! all-films email over budget — omitting already-watched films")
        html = render(
            [f for f in grouped if not f.get("watched")],
            '<p class="verify-note">Already-watched films omitted to keep this email under Gmail&#8217;s size limit.</p>',
        )
    _log_size("All-films", html)
    return html


def build_failure_html(reasons):
    """A short "this run failed" email, for runs that can't produce a digest at all."""
    items = "".join(f"<p class=\"no-matches\">{escape(r)}</p>" for r in reasons)
    body = (
        '<h2 class="section-head">Run Failed</h2>' + items
        + '<p class="verify-note">No watchlist digest was produced this run. '
        "Check the console output of the scheduled run for details.</p>"
    )
    return _wrap_email("Run Failed", body, {})


# STARTTLS on 587, not implicit TLS on 465: many hosts block outbound 465 (and 25) by
# default, and a blocked port otherwise hangs until the OS gives up on the connect.
SMTP_HOST = "smtp.gmail.com"
SMTP_PORT = 587
SMTP_TIMEOUT = 30


def send_email(subject, html_body):
    if not GMAIL_APP_PASSWORD:
        print("Email not configured. Set GMAIL_APP_PASSWORD in .env.")
        return False
    try:
        msg = MIMEMultipart("alternative")
        msg["Subject"] = subject
        msg["From"] = GMAIL_ADDRESS
        msg["To"] = NOTIFY_EMAIL
        msg.attach(MIMEText(html_body, "html"))

        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=SMTP_TIMEOUT) as server:
            server.starttls(context=ssl.create_default_context())
            server.login(GMAIL_ADDRESS, GMAIL_APP_PASSWORD)
            server.sendmail(GMAIL_ADDRESS, NOTIFY_EMAIL, msg.as_string())
        print(f"✓ Email sent to {NOTIFY_EMAIL}")
        return True
    except Exception as e:
        print(f"✗ Email failed: {e}")
        return False


# ── MAIN ──────────────────────────────────────────────────────────────────────

def main():
    print(f"\n{'='*50}")
    print(f"Marquee — watchlist digest — {datetime.now().strftime('%Y-%m-%d %H:%M')}")
    print(f"{'='*50}")

    today = date.today()
    window_end = today + timedelta(days=LOOKAHEAD_DAYS - 1)  # lookahead_days inclusive

    # entries_by_date[date_str] = {"confident": [...], "uncertain": [...]}
    entries_by_date = defaultdict(lambda: {"confident": [], "uncertain": []})
    seen_showtimes: set[tuple] = set()  # (title, theatre, date, time) dedup key
    other_by_date = defaultdict(list)   # date_str → [{title, year, theatre, theatre_url, time, url}, ...]
    seen_other_showtimes: set[tuple] = set()
    total_matches = 0

    print("\nFetching watched titles...")
    watched_norms, watched_note = load_watched_titles()
    print(f"  {len(watched_norms)} watched films (ZIP + activity RSS)")

    watchlist, watchlist_info = load_watchlist()
    if not watchlist:
        reason = f"The watchlist could not be loaded: {watchlist_info['reason']}."
        print(f"\n✗ {reason}\n  Not running the digest against an empty watchlist.")
        send_email(f"⚠ Marquee: run failed — watchlist could not be loaded — {LOCATION}",
                   build_failure_html([reason]))
        return 1

    theatre_status = {}  # theatre name → {"state", "reason"} from scrape_cinemaclock
    for theatre_name, url in THEATRES.items():
        print(f"\nScraping: {theatre_name}...")
        scraped, theatre_status[theatre_name] = scrape_cinemaclock(url)
        print(f"  Found {len(scraped)} films listed")

        matches, uncertain = match_against_watchlist(scraped, watchlist)
        total_matches += len(matches)

        if matches:
            print(f"  ✓ {len(matches)} watchlist match(es):")
            for m in matches:
                showtimes_within = [
                    st for st in m["showtimes"]
                    if today <= date.fromisoformat(st["date"]) <= window_end
                ]
                dates_summary = ", ".join(
                    f"{st['date']} {st['time']}" for st in showtimes_within
                ) or f"dates outside {LOOKAHEAD_DAYS}-day window"
                print(f"    — {m['title']} ({m['year']})  [{dates_summary}]")
                for st in showtimes_within:
                    key = (m["title"], theatre_name, st["date"], st["time"])
                    if key in seen_showtimes:
                        continue
                    seen_showtimes.add(key)
                    entries_by_date[st["date"]]["confident"].append({
                        "title": m["title"],
                        "year": m["year"],
                        "runtime": m.get("runtime", ""),
                        "wl_title": m["wl_title"],
                        "wl_year": m.get("wl_year", ""),
                        "score": m["score"],
                        "theatre": theatre_name,
                        "theatre_url": THEATRE_HOMEPAGES.get(theatre_name, url),
                        "time": st["time"],
                        "url": m.get("lb_url") or lb_film_url(m["title"], m.get("year", "")),
                        "watched": normalize(m["title"]) in watched_norms,
                    })

        if uncertain:
            print(f"  ~ {len(uncertain)} uncertain match(es) (check manually)")
            for m in uncertain:
                for st in m["showtimes"]:
                    if today <= date.fromisoformat(st["date"]) <= window_end:
                        key = (m["title"], theatre_name, st["date"], st["time"])
                        if key in seen_showtimes:
                            continue
                        seen_showtimes.add(key)
                        entries_by_date[st["date"]]["uncertain"].append({
                            "title": m["title"],
                            "year": m["year"],
                            "runtime": m.get("runtime", ""),
                            "wl_title": m["wl_title"],
                            "wl_year": m.get("wl_year", ""),
                            "score": m["score"],
                            "theatre": theatre_name,
                            "theatre_url": THEATRE_HOMEPAGES.get(theatre_name, url),
                            "time": st["time"],
                            "url": m.get("lb_url") or lb_film_url(m["title"], m.get("year", "")),
                            "watched": normalize(m["title"]) in watched_norms,
                        })

        if not matches and not uncertain:
            print("  No matches")

        matched_norms = {normalize(m["title"]) for m in matches + uncertain}
        non_matches = [f for f in scraped if normalize(f["title"]) not in matched_norms]
        for film in non_matches:
            for st in film["showtimes"]:
                if today <= date.fromisoformat(st["date"]) <= window_end:
                    key = (film["title"], theatre_name, st["date"], st["time"])
                    if key in seen_other_showtimes:
                        continue
                    seen_other_showtimes.add(key)
                    other_by_date[st["date"]].append({
                        "title": film["title"],
                        "year": film["year"],
                        "theatre": theatre_name,
                        "theatre_url": THEATRE_HOMEPAGES.get(theatre_name, url),
                        "time": st["time"],
                        "url": lb_film_url(film["title"], film.get("year", "")),
                        "watched": normalize(film["title"]) in watched_norms,
                    })

    # Console summary grouped by day
    print(f"\n{'─'*50}")
    print("MATCHES BY DAY")
    print(f"{'─'*50}")
    if not entries_by_date:
        print(f"No matches in the next {LOOKAHEAD_DAYS} days.")
    else:
        for date_str in sorted(entries_by_date):
            day = entries_by_date[date_str]
            if not day["confident"] and not day["uncertain"]:
                continue
            d = datetime.strptime(date_str, "%Y-%m-%d")
            print(f"\n  {d.strftime('%A %b %-d') if sys.platform != 'win32' else d.strftime('%A %b {d}').replace('{d}', str(d.day))}")
            for f in group_by_film(day["confident"]):
                print(f"    ✓ {f['title']} ({f['year']})")
                for t in f["theatres"]:
                    print(f"        {t['name']}: {', '.join(t['times'])}")
            for f in group_by_film(day["uncertain"]):
                print(f"    ~ {f['title']} → {f['wl_title']}")
                for t in f["theatres"]:
                    print(f"        {t['name']}: {', '.join(t['times'])}")

    # Build and send email
    span = f"next {LOOKAHEAD_DAYS} days" if LOOKAHEAD_DAYS != 1 else "next day"
    health = collect_health(theatre_status, watchlist_info, watched_note, export_zip_status())
    if health["zip_line"]:
        print(f"  {health['zip_line']}")
    flag = "⚠ " if (health["errors"] or health["notices"]) else ""
    subject = (
        f"{flag}🎬 Marquee: {total_matches} watchlist film(s) playing the {span} — {LOCATION}"
        if total_matches
        else f"{flag}🎬 Marquee: no watchlist matches the {span} — {LOCATION}"
    )
    for msg in health["errors"] + health["notices"]:
        print(f"  ⚠ {msg}")
    html = build_email_html(dict(entries_by_date), THEATRES, health)
    sent_ok = [send_email(subject, html)]

    # Second, separate email for the full listing — kept apart so the watchlist
    # digest stays well under Gmail's clipping size.
    if other_by_date:
        all_films_subject = f"{flag}🎬 Marquee: everything playing the {span} — {LOCATION}"
        sent_ok.append(send_email(all_films_subject, build_all_films_html(dict(other_by_date), THEATRES, health=health)))

    print(f"\nDone. {total_matches} confirmed match(es) across all theatres.\n")
    if health["errors"] or not all(sent_ok):
        print("Finished with problems (see warnings above) — exiting with status 1.")
        return 1
    return 0


def register_scheduled_task():
    """Register/update Windows Task Scheduler entry for the watchlist digest.

    Runs on a fixed day interval (schedule_interval_days) rather than a
    fixed weekday, so the run cadence can be kept in step with
    lookahead_days — e.g. a 3-day lookahead paired with a 3-day interval
    means every showtime gets covered by some run, without long gaps.
    """
    if sys.platform != "win32":
        # Exit non-zero so a setup script or CI step doesn't mistake this for a registered task.
        from schedule_settings import unsupported_platform_message
        sys.exit(unsupported_platform_message(os.path.basename(__file__)))
    import subprocess
    script    = os.path.abspath(__file__)
    python    = sys.executable
    interval  = int(_cfg["watchlist"].get("schedule_interval_days", 3))
    time_     = _cfg["watchlist"].get("schedule_time", "20:00")
    task_name = "WatchlistChecker"
    cmd = (
        f'schtasks /create /f '
        f'/tn "{task_name}" '
        f'/tr "\\"{python}\\" \\"{script}\\"" '
        f'/sc daily /mo {interval} /st {time_}'
    )
    result = subprocess.run(cmd, shell=True, capture_output=True, text=True)
    if result.returncode == 0:
        print(f'✓ Task "{task_name}" registered — runs every {interval} day(s) at {time_}')
        from schedule_settings import apply_task_settings
        err = apply_task_settings([task_name])
        if err:
            print(f"  ⚠ Couldn't enable catch-up/wake/battery settings:\n  {err}")
    else:
        print(f'✗ schtasks failed:\n{result.stderr.strip()}')
        print("  You may need to run this from an elevated (admin) prompt.")


if __name__ == "__main__":
    if "--schedule" in sys.argv:
        register_scheduled_task()
    else:
        sys.exit(main())
