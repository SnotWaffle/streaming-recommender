#!/usr/bin/env python3
"""Streaming Recommender web server."""

import json
import re
import subprocess
import threading
import uuid
import urllib.request
import urllib.parse
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from http.server import HTTPServer, BaseHTTPRequestHandler
from pathlib import Path

try:
    from playwright.sync_api import sync_playwright
    PLAYWRIGHT_AVAILABLE = True
except ImportError:
    PLAYWRIGHT_AVAILABLE = False

SCRIPT_DIR = Path(__file__).parent
CONFIG_FILE = SCRIPT_DIR / "streaming-recommender-config.json"
CONFIG_LOCAL_FILE = SCRIPT_DIR / "streaming-recommender-config.local.json"

# ── Netflix scrape sessions ───────────────────────────────
# {session_id: {status, titles, error, code_event, verification_code}}
_scrape_sessions = {}


def _extract_show_name(title):
    """Port of extractShowName() from index.html."""
    patterns = [
        r'^(.+?):\s*Season\s+\d+:',
        r'^(.+?):\s*(?:Final\s+Season|Part\s+\d+|Volume\s+\d+|Chapter\s+\d+|Limited\s+Series|Mini.Series):',
    ]
    for p in patterns:
        m = re.match(p, title, re.IGNORECASE)
        if m:
            return m.group(1).strip()
    colon = title.find(':')
    return title[:colon].strip() if colon > 0 else title.strip()


def _aggregate_shows(entries, min_episodes=3):
    """Aggregate Netflix viewing history entries into per-show counts."""
    data = {}
    for entry in entries:
        raw_title = entry.get("title", "")
        if not raw_title:
            continue
        # Prefer seriesTitle from API when available (already the show name)
        series_title = entry.get("seriesTitle")
        name = series_title.strip() if series_title else _extract_show_name(raw_title)
        if not name:
            continue
        date_ms = entry.get("date")
        try:
            date_str = datetime.fromtimestamp(int(date_ms) / 1000, tz=timezone.utc).strftime("%Y-%m-%d") if date_ms else None
        except (ValueError, TypeError):
            date_str = None
        if name not in data:
            data[name] = {"name": name, "count": 0, "latestDate": None}
        data[name]["count"] += 1
        if date_str and (data[name]["latestDate"] is None or date_str > data[name]["latestDate"]):
            data[name]["latestDate"] = date_str
    results = [v for v in data.values() if v["count"] >= min_episodes]
    results.sort(key=lambda x: x["count"], reverse=True)
    return results


def _run_netflix_scrape(session_id, email, password):
    session = _scrape_sessions[session_id]
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(
                headless=True,
                args=["--disable-blink-features=AutomationControlled"],
            )
            ctx = browser.new_context(
                user_agent="Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
                viewport={"width": 1280, "height": 800},
            )
            page = ctx.new_page()

            # Log in
            page.goto("https://www.netflix.com/login", wait_until="domcontentloaded")
            page.wait_for_selector('input[name="userLoginId"], input[type="email"]', timeout=15000)
            page.fill('input[name="userLoginId"]', email)
            page.fill('input[name="password"]', password)
            page.click('button[data-uia="login-submit-button"], button[type="submit"]')
            page.wait_for_load_state("networkidle", timeout=30000)

            # 2FA check — Netflix may redirect to various verification URLs
            if any(x in page.url for x in ["emailverification", "mfa", "verification", "twoFactor"]):
                session["status"] = "verification_required"
                session["code_event"].wait(timeout=120)
                code = session.get("verification_code", "")
                code_field = page.query_selector('[autocomplete="one-time-code"], [data-uia="mfa-form-field"], input[name="code"]')
                if code_field:
                    code_field.fill(code)
                submit = page.query_selector('[data-uia="btn-mfa-submit"], button[type="submit"]')
                if submit:
                    submit.click()
                page.wait_for_load_state("networkidle", timeout=30000)

            if "login" in page.url:
                raise RuntimeError("Login failed — check your Netflix credentials.")

            # Profile selection: auto-click first profile if on profile picker
            if "profiles" in page.url or page.query_selector('[data-uia="profile-name"]'):
                first_profile = page.query_selector('[data-uia="profile-name"]')
                if first_profile:
                    first_profile.click()
                    page.wait_for_load_state("networkidle", timeout=15000)

            # Get BUILD_IDENTIFIER for Shakti API
            session["status"] = "scraping"
            page.goto("https://www.netflix.com/viewingactivity", wait_until="networkidle", timeout=30000)
            build_id = page.evaluate("""
                (() => {
                    try { return window.netflix.reactContext.models.serverDef.data.BUILD_IDENTIFIER; } catch(e) {}
                    const m = document.documentElement.innerHTML.match(/"BUILD_IDENTIFIER":"([^"]+)"/);
                    return m ? m[1] : null;
                })()
            """)
            if not build_id:
                raise RuntimeError("Could not retrieve Netflix build identifier.")

            # Paginate through all viewing history
            entries = []
            pg = 0
            while True:
                url = f"https://www.netflix.com/api/shakti/{build_id}/viewingactivity?pg={pg}&pgSize=100&includeFillerSlates=false"
                page.goto(url, wait_until="domcontentloaded")
                try:
                    data = json.loads(page.inner_text("body"))
                except Exception:
                    break
                batch = data.get("viewedItems", [])
                if not batch:
                    break
                entries.extend(batch)
                pg += 1

            browser.close()

        session["titles"] = _aggregate_shows(entries)
        session["status"] = "done"
    except Exception as exc:
        session["error"] = str(exc)
        session["status"] = "error"


TMDB_BASE = "https://api.themoviedb.org/3"
TMDB_IMAGE_BASE = "https://image.tmdb.org/t/p/w342"
OMDB_BASE = "http://www.omdbapi.com/"

PROVIDER_IDS = {
    "Netflix": 8,
    "Prime Video": 9,
    "Amazon Prime Video": 9,
    "Disney+": 337,
    "Hulu": 15,
    "Max": 1899,
    "HBO Max": 1899,
    "Apple TV+": 350,
    "Peacock": 386,
    "Paramount+": 531,
    "Crunchyroll": 283,
}

PROVIDER_NAME_MAP = {
    "Amazon Prime Video": "Prime Video",
    "Disney Plus": "Disney+",
    "Apple TV Plus": "Apple TV+",
    "Peacock Premium": "Peacock",
    "Paramount Plus": "Paramount+",
    "Paramount+ Apple TV Channel": "Paramount+",
    "HBO Max": "Max",
}

MOVIE_GENRE_IDS = {
    "action": 28, "comedy": 35, "drama": 18, "horror": 27,
    "romance": 10749, "sci-fi": 878, "science fiction": 878,
    "thriller": 53, "animation": 16, "documentary": 99,
    "mystery": 9648, "crime": 80, "fantasy": 14,
}

TV_GENRE_IDS = {
    "action": 10759, "comedy": 35, "drama": 18, "sci-fi": 10765,
    "science fiction": 10765, "mystery": 9648, "animation": 16,
    "documentary": 99, "crime": 80, "horror": 27,
    "romance": 10749, "fantasy": 10765,
}

TMDB_GENRE_NAMES = {
    28: "Action", 35: "Comedy", 18: "Drama", 27: "Horror",
    10749: "Romance", 878: "Sci-Fi", 53: "Thriller", 16: "Animation",
    99: "Documentary", 9648: "Mystery", 80: "Crime", 14: "Fantasy",
    10759: "Action & Adventure", 10765: "Sci-Fi & Fantasy",
}

LANGUAGE_NAMES = {
    "ja": "Japanese", "ko": "Korean", "fr": "French", "de": "German",
    "es": "Spanish", "pt": "Portuguese", "zh": "Chinese", "it": "Italian",
    "ru": "Russian", "hi": "Hindi", "ar": "Arabic", "sv": "Swedish",
    "da": "Danish", "nl": "Dutch", "tr": "Turkish", "pl": "Polish",
    "th": "Thai", "id": "Indonesian", "vi": "Vietnamese", "he": "Hebrew",
}


def load_config():
    cfg = json.loads(CONFIG_FILE.read_text())
    if CONFIG_LOCAL_FILE.exists():
        cfg.update(json.loads(CONFIG_LOCAL_FILE.read_text()))
    return cfg


def normalize_title(t):
    return re.sub(r'\s+', ' ', re.sub(r'[^a-z0-9 ]', ' ', t.lower())).strip()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def send_json(self, data, status=200):
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", len(body))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def read_body(self):
        length = int(self.headers.get("Content-Length", 0))
        return self.rfile.read(length)

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            content = (SCRIPT_DIR / "index.html").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", len(content))
            self.end_headers()
            self.wfile.write(content)
        elif self.path == "/api/config":
            self.send_json(load_config())
        elif self.path.startswith("/api/netflix-scrape/"):
            session_id = self.path.split("/")[3]
            session = _scrape_sessions.get(session_id)
            if not session:
                self.send_json({"error": "Session not found"}, 404)
                return
            resp = {"status": session["status"]}
            if session["status"] == "done":
                resp["titles"] = session["titles"]
                del _scrape_sessions[session_id]
            elif session["status"] == "error":
                resp["error"] = session.get("error", "Unknown error")
                del _scrape_sessions[session_id]
            self.send_json(resp)
        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self):
        if self.path == "/api/config":
            data = json.loads(self.read_body())
            # Persist your edits (liked titles, watch list, etc.) to a local,
            # git-ignored override file rather than the tracked default config,
            # so your personal viewing data never lands in version control.
            # load_config() merges this file over the committed defaults.
            CONFIG_LOCAL_FILE.write_text(json.dumps(data, indent=2))
            self.send_json({"ok": True})
        elif self.path == "/api/recommend":
            try:
                config = json.loads(self.read_body())
                results = get_recommendations(config)
                self.send_json(results)
            except Exception as e:
                self.send_json({"error": str(e)}, 500)
        elif self.path == "/api/similar":
            try:
                body = json.loads(self.read_body())
                tmdb_id = body.get("tmdb_id")
                tmdb_media = body.get("tmdb_media")
                source_title = body.get("source_title", "")
                config = body.get("config", {})
                if not tmdb_id or not tmdb_media:
                    self.send_json({"error": "tmdb_id and tmdb_media are required"}, 400)
                    return
                tmdb_key = load_tmdb_key(config)
                omdb_key = load_omdb_key(config)
                if not tmdb_key:
                    self.send_json({"error": "TMDB API key required for similar search"}, 400)
                    return
                results = recommend_similar(config, tmdb_key, omdb_key, tmdb_id, tmdb_media, source_title)
                self.send_json(results)
            except Exception as e:
                self.send_json({"error": str(e)}, 500)
        elif self.path == "/api/netflix-scrape/start":
            if not PLAYWRIGHT_AVAILABLE:
                self.send_json({"error": "Playwright not installed on server. Run: pip install playwright && playwright install chromium"}, 503)
                return
            body = json.loads(self.read_body())
            email = body.get("email", "").strip()
            password = body.get("password", "")
            if not email or not password:
                self.send_json({"error": "Email and password are required"}, 400)
                return
            session_id = str(uuid.uuid4())
            _scrape_sessions[session_id] = {
                "status": "logging_in",
                "titles": None,
                "error": None,
                "code_event": threading.Event(),
                "verification_code": None,
            }
            threading.Thread(target=_run_netflix_scrape, args=(session_id, email, password), daemon=True).start()
            self.send_json({"session_id": session_id})
        elif self.path.startswith("/api/netflix-scrape/") and self.path.endswith("/verify"):
            parts = self.path.split("/")
            session_id = parts[3]
            session = _scrape_sessions.get(session_id)
            if not session:
                self.send_json({"error": "Session not found"}, 404)
                return
            body = json.loads(self.read_body())
            session["verification_code"] = body.get("code", "").strip()
            session["code_event"].set()
            self.send_json({"ok": True})
        else:
            self.send_response(404)
            self.end_headers()

    def do_OPTIONS(self):
        self.send_response(200)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()


def get_liked_titles(config, limit=None):
    """Return a flat list of title strings, sorted most-recently-added first.

    Handles both legacy string format and new {title, added} object format.
    limit applies only when provided; pass None to get all titles (e.g. for exclusion).
    """
    raw = config.get("liked_titles", [])
    items = []
    for entry in raw:
        if isinstance(entry, str):
            items.append((entry, ""))
        else:
            items.append((entry.get("title", ""), entry.get("added", "")))
    items.sort(key=lambda x: x[1], reverse=True)
    if limit is not None:
        items = items[:limit]
    return [title for title, _ in items if title]


def get_excluded_titles(config):
    """Return a flat list of excluded title strings."""
    raw = config.get("excluded_titles", [])
    titles = []
    for entry in raw:
        if isinstance(entry, str):
            titles.append(entry)
        else:
            t = entry.get("title", "")
            if t:
                titles.append(t)
    return titles


def get_watch_list_titles(config):
    raw = config.get("to_watch_list", [])
    return [e.get("title", "") for e in raw if isinstance(e, dict) and e.get("title")]


def load_tmdb_key(config):
    key_file = SCRIPT_DIR / config.get("tmdb_api_key_file", "tmdb-api-key.txt")
    if key_file.exists():
        return key_file.read_text().strip()
    return None


def load_omdb_key(config):
    key_file = SCRIPT_DIR / config.get("omdb_api_key_file", "omdb-api-key.txt")
    if key_file.exists():
        return key_file.read_text().strip()
    return None


def get_rt_score(omdb_key, title, year=None, media_type="movie"):
    if not omdb_key:
        return None
    omdb_type = "series" if media_type == "show" else "movie"
    # Try progressively looser queries; stop as soon as OMDb finds the title.
    queries = []
    if year:
        queries.append({"t": title, "type": omdb_type, "y": year})
    queries.append({"t": title, "type": omdb_type})
    queries.append({"t": title})  # no type constraint — catches misclassified titles
    try:
        for base in queries:
            params = {"apikey": omdb_key, **base}
            url = f"{OMDB_BASE}?{urllib.parse.urlencode(params)}"
            with urllib.request.urlopen(url, timeout=6) as r:
                data = json.loads(r.read())
            if data.get("Response") == "True":
                for rating in data.get("Ratings", []):
                    if rating.get("Source") == "Rotten Tomatoes":
                        return rating["Value"]
                break  # title found but OMDb has no RT score — no point retrying
    except Exception:
        pass
    return None


def enrich_with_rt_scores(omdb_key, items):
    if not omdb_key:
        return

    def fetch_one(item):
        year_str = str(item.get("year", "")).split("–")[0].split("-")[0].strip()
        year = year_str if year_str.isdigit() else None
        score = get_rt_score(omdb_key, item["title"], year, item.get("type", "movie"))
        if score:
            item["rt_score"] = score

    with ThreadPoolExecutor(max_workers=4) as ex:
        list(ex.map(fetch_one, items))


def tmdb_get(path, params):
    url = f"{TMDB_BASE}{path}?{urllib.parse.urlencode(params)}"
    with urllib.request.urlopen(url, timeout=10) as r:
        return json.loads(r.read())


def get_poster_url(tmdb_key, title, year=None):
    if not tmdb_key:
        return None
    try:
        params = {"api_key": tmdb_key, "query": title, "language": "en-US"}
        if year:
            y = str(year).split("–")[0].split("-")[0].strip()
            if y.isdigit():
                params["year"] = y
        data = tmdb_get("/search/multi", params)
        for result in data.get("results", []):
            poster = result.get("poster_path")
            if poster:
                return f"{TMDB_IMAGE_BASE}{poster}"
    except Exception:
        pass
    return None


def get_item_platforms(tmdb_key, media, item_id, user_platforms):
    try:
        data = tmdb_get(f"/{media}/{item_id}/watch/providers", {"api_key": tmdb_key})
        us = data.get("results", {}).get("US", {})
        justwatch_url = us.get("link")
        flatrate = us.get("flatrate", [])
        seen = set()
        matched = []
        for p in flatrate:
            raw = p.get("provider_name", "")
            display = PROVIDER_NAME_MAP.get(raw, raw)
            if display not in seen:
                seen.add(display)
                matched.append(display)
        user_matched = [p for p in matched if p in user_platforms]
        platforms = user_matched if user_matched else matched[:3]
        return platforms, justwatch_url
    except Exception:
        return [], None


def resolve_tmdb_id(tmdb_key, title):
    """Return (tmdb_id, media_type) for a title string, or (None, None) on failure."""
    try:
        params = {"api_key": tmdb_key, "query": title, "language": "en-US"}
        data = tmdb_get("/search/multi", params)
        for r in data.get("results", []):
            media = r.get("media_type")
            if media in ("movie", "tv"):
                return r.get("id"), media
    except Exception:
        pass
    return None, None


def get_media_details(tmdb_key, media, tmdb_id):
    """Fetch detail + videos for a single item via append_to_response. Returns dict of extra fields."""
    try:
        data = tmdb_get(
            f"/{media}/{tmdb_id}",
            {"api_key": tmdb_key, "language": "en-US", "append_to_response": "videos"},
        )
        extra = {}
        lang = data.get("original_language")
        if lang:
            extra["original_language"] = lang
        if media == "tv":
            s = data.get("number_of_seasons")
            e = data.get("number_of_episodes")
            if s:
                extra["seasons"] = s
            if e:
                extra["episodes"] = e
            runtimes = [r for r in data.get("episode_run_time", []) if r > 0]
            if runtimes:
                extra["avg_runtime"] = round(sum(runtimes) / len(runtimes))
        else:
            rt = data.get("runtime")
            if rt:
                extra["avg_runtime"] = rt
        videos = data.get("videos", {}).get("results", [])
        for v in videos:
            if v.get("site") == "YouTube" and v.get("type") == "Trailer":
                extra["trailer_url"] = f"https://www.youtube.com/watch?v={v['key']}"
                break
        return extra
    except Exception:
        return {}


def get_tmdb_recs_for_title(tmdb_key, source_title, tmdb_id, media, min_rating, liked_norm, excluded_norm, liked_genres=None, excluded_genres=None, endpoint="recommendations"):
    """Fetch TMDB recommendations or similar titles for one resolved title; return filtered candidate list."""
    genre_map = TV_GENRE_IDS if media == "tv" else MOVIE_GENRE_IDS
    allowed_genre_ids = {genre_map[g.lower()] for g in (liked_genres or []) if g.lower() in genre_map}
    blocked_genre_ids = {genre_map[g.lower()] for g in (excluded_genres or []) if g.lower() in genre_map}
    try:
        data = tmdb_get(f"/{media}/{tmdb_id}/{endpoint}", {"api_key": tmdb_key, "language": "en-US"})
        items = []
        for r in data.get("results", []):
            if r.get("vote_average", 0) < min_rating or r.get("vote_count", 0) < 50:
                continue
            item_genre_ids = set(r.get("genre_ids", []))
            if allowed_genre_ids and not (item_genre_ids & allowed_genre_ids):
                continue
            if blocked_genre_ids and item_genre_ids & blocked_genre_ids:
                continue
            title = r.get("title") or r.get("name", "")
            if normalize_title(title) in liked_norm or normalize_title(title) in excluded_norm:
                continue
            year = (r.get("release_date") or r.get("first_air_date") or "")[:4]
            poster = r.get("poster_path")
            genre_names = [TMDB_GENRE_NAMES.get(gid, "") for gid in r.get("genre_ids", [])[:3] if gid in TMDB_GENRE_NAMES]
            items.append({
                "tmdb_id": r.get("id"),
                "tmdb_media": media,
                "title": title,
                "rating": round(r.get("vote_average", 0), 1),
                "year": year,
                "type": "movie" if media == "movie" else "show",
                "genres": genre_names,
                "description": r.get("overview", ""),
                "why": f"Recommended because you liked \"{source_title}\".",
                "poster_url": f"{TMDB_IMAGE_BASE}{poster}" if poster else None,
            })
        return items
    except Exception:
        return []


def recommend_via_tmdb(config, tmdb_key, omdb_key=None):
    platforms = config.get("platforms", [])
    liked_genres = config.get("liked_genres", [])
    excluded_genres = config.get("excluded_genres", [])
    seed_titles = get_liked_titles(config, limit=config.get("liked_titles_limit", 5))
    liked_titles_norm = {normalize_title(t) for t in get_liked_titles(config)}
    excluded_titles_norm = {normalize_title(t) for t in get_excluded_titles(config)} | \
                           {normalize_title(t) for t in get_watch_list_titles(config)}
    count = config.get("result_count", 8)
    min_rating = config.get("min_rating", 7.5)
    media_type = config.get("media_type", "both")

    provider_ids = [str(PROVIDER_IDS[p]) for p in platforms if p in PROVIDER_IDS]
    if platforms and not provider_ids:
        unknown = ", ".join(platforms)
        raise ValueError(f"None of the selected platforms are supported by TMDB: {unknown}. Try Claude mode instead.")
    provider_str = "|".join(provider_ids) if provider_ids else None

    def discover(media, genre_map):
        genre_ids = list(dict.fromkeys(
            str(genre_map[g.lower()]) for g in liked_genres if g.lower() in genre_map
        ))
        blocked_ids = {genre_map[g.lower()] for g in excluded_genres if g.lower() in genre_map}

        params = {
            "api_key": tmdb_key,
            "language": "en-US",
            "sort_by": "vote_average.desc",
            "vote_count.gte": 200,
            "vote_average.gte": min_rating,
            "watch_region": "US",
        }
        if provider_str:
            params["with_watch_providers"] = provider_str
        if genre_ids:
            params["with_genres"] = "|".join(genre_ids)

        def fetch_page(page):
            try:
                data = tmdb_get(f"/discover/{media}", {**params, "page": page})
            except Exception:
                return []
            page_items = []
            for r in data.get("results", []):
                title = r.get("title") or r.get("name", "")
                norm = normalize_title(title)
                if norm in liked_titles_norm or norm in excluded_titles_norm:
                    continue
                item_genre_ids = set(r.get("genre_ids", []))
                if blocked_ids and item_genre_ids & blocked_ids:
                    continue
                year = (r.get("release_date") or r.get("first_air_date") or "")[:4]
                poster = r.get("poster_path")
                genre_names = [TMDB_GENRE_NAMES.get(gid, "") for gid in r.get("genre_ids", [])[:3] if gid in TMDB_GENRE_NAMES]
                page_items.append({
                    "tmdb_id": r.get("id"),
                    "tmdb_media": media,
                    "title": title,
                    "rating": round(r.get("vote_average", 0), 1),
                    "year": year,
                    "type": "movie" if media == "movie" else "show",
                    "genres": genre_names,
                    "description": r.get("overview", ""),
                    "why": f"Highly rated {', '.join(liked_genres) or 'content'} available on your platforms.",
                    "poster_url": f"{TMDB_IMAGE_BASE}{poster}" if poster else None,
                })
            return page_items

        with ThreadPoolExecutor(max_workers=3) as ex:
            pages = list(ex.map(fetch_page, [1, 2, 3]))
        seen_titles: set = set()
        items = []
        for page_items in pages:
            for item in page_items:
                if item["title"] not in seen_titles:
                    seen_titles.add(item["title"])
                    items.append(item)
        return items

    # --- Recommendation-based candidates from liked titles ---
    rec_candidates = []
    if seed_titles:
        def fetch_recs(source_title):
            tmdb_id, media = resolve_tmdb_id(tmdb_key, source_title)
            if tmdb_id is None:
                return []
            if media_type == "movies" and media != "movie":
                return []
            if media_type == "shows" and media != "tv":
                return []
            return get_tmdb_recs_for_title(
                tmdb_key, source_title, tmdb_id, media,
                min_rating, liked_titles_norm, excluded_titles_norm,
                liked_genres=liked_genres,
                excluded_genres=excluded_genres,
            )

        with ThreadPoolExecutor(max_workers=5) as ex:
            for batch in ex.map(fetch_recs, seed_titles):
                rec_candidates.extend(batch)

    # Deduplicate and sort recommendation candidates by rating
    seen = set()
    deduped_recs = []
    for item in sorted(rec_candidates, key=lambda x: x["rating"], reverse=True):
        if item["title"] not in seen:
            seen.add(item["title"])
            deduped_recs.append(item)

    # Enrich top recommendation candidates with platform + detail info in parallel
    def enrich_item(item):
        media = item["tmdb_media"]
        item_id = item["tmdb_id"]
        p, url = get_item_platforms(tmdb_key, media, item_id, platforms)
        details = get_media_details(tmdb_key, media, item_id)
        return item, p, url, details

    platform_filtered_recs = []
    if deduped_recs:
        with ThreadPoolExecutor(max_workers=6) as ex:
            checked = list(ex.map(enrich_item, deduped_recs[:count * 3]))
        for item, item_platforms, justwatch_url, details in checked:
            on_user_platform = not platforms or any(p in platforms for p in item_platforms)
            if on_user_platform:
                item.update(details)
                item["platforms"] = item_platforms if item_platforms else (platforms[:2] if platforms else ["Streaming"])
                if justwatch_url:
                    item["justwatch_url"] = justwatch_url
                platform_filtered_recs.append(item)
                if len(platform_filtered_recs) >= count:
                    break

    final_results = platform_filtered_recs[:count]
    remaining = count - len(final_results)

    # Fill any remaining slots with genre-based discover() results
    if remaining > 0:
        existing = {item["title"] for item in final_results}
        discover_pool = []
        if media_type in ("movies", "both"):
            discover_pool.extend(discover("movie", MOVIE_GENRE_IDS))
        if media_type in ("shows", "both"):
            discover_pool.extend(discover("tv", TV_GENRE_IDS))

        seen_disc = set()
        fill_items = []
        for item in sorted(discover_pool, key=lambda x: x["rating"], reverse=True):
            if item["title"] not in seen_disc and item["title"] not in existing:
                seen_disc.add(item["title"])
                fill_items.append(item)
                if len(fill_items) >= remaining:
                    break

        with ThreadPoolExecutor(max_workers=6) as ex:
            fill_checked = list(ex.map(enrich_item, fill_items))
        for item, item_platforms, justwatch_url, details in fill_checked:
            item.update(details)
            item["platforms"] = item_platforms if item_platforms else (platforms[:2] if platforms else ["Streaming"])
            if justwatch_url:
                item["justwatch_url"] = justwatch_url

        final_results.extend(fill_items)

    enrich_with_rt_scores(omdb_key, final_results)
    return final_results


def recommend_similar(config, tmdb_key, omdb_key, tmdb_id, tmdb_media, source_title):
    """Return titles similar to a given TMDB item using the /similar endpoint."""
    platforms = config.get("platforms", [])
    liked_genres = config.get("liked_genres", [])
    excluded_genres = config.get("excluded_genres", [])
    min_rating = config.get("min_rating", 7.5)
    count = config.get("result_count", 8)
    liked_titles_norm = {normalize_title(t) for t in get_liked_titles(config)}
    excluded_titles_norm = {normalize_title(t) for t in get_excluded_titles(config)} | \
                           {normalize_title(t) for t in get_watch_list_titles(config)}

    candidates = get_tmdb_recs_for_title(
        tmdb_key, source_title, tmdb_id, tmdb_media,
        min_rating, liked_titles_norm, excluded_titles_norm,
        liked_genres=liked_genres, excluded_genres=excluded_genres,
        endpoint="similar",
    )

    def enrich_item(item):
        media = item["tmdb_media"]
        item_id = item["tmdb_id"]
        p, url = get_item_platforms(tmdb_key, media, item_id, platforms)
        details = get_media_details(tmdb_key, media, item_id)
        return item, p, url, details

    results = []
    if candidates:
        with ThreadPoolExecutor(max_workers=6) as ex:
            checked = list(ex.map(enrich_item, candidates[:count * 3]))
        for item, item_platforms, justwatch_url, details in checked:
            on_user_platform = not platforms or any(p in platforms for p in item_platforms)
            if on_user_platform:
                item.update(details)
                item["platforms"] = item_platforms if item_platforms else (platforms[:2] if platforms else ["Streaming"])
                if justwatch_url:
                    item["justwatch_url"] = justwatch_url
                results.append(item)
                if len(results) >= count:
                    break

    enrich_with_rt_scores(omdb_key, results)
    return results


def recommend_via_claude(config, tmdb_key, omdb_key=None):
    platforms = config.get("platforms", [])
    limit = config.get("liked_titles_limit", 10)
    liked_titles = get_liked_titles(config, limit=limit)
    excluded_titles = get_excluded_titles(config) + get_watch_list_titles(config)
    liked_genres = config.get("liked_genres", [])
    count = config.get("result_count", 8)
    min_rating = config.get("min_rating", 7.5)
    media_type = config.get("media_type", "both")
    model = config.get("model", "claude-sonnet-4-6")

    platforms_str = ", ".join(platforms)
    titles_str = ", ".join(f'"{t}"' for t in liked_titles)
    excluded_str = ", ".join(f'"{t}"' for t in excluded_titles)
    genres_str = ", ".join(liked_genres)

    if media_type == "shows":
        type_instruction = "TV shows only (no movies)"
        type_value = "show"
    elif media_type == "movies":
        type_instruction = "movies only (no TV shows)"
        type_value = "movie"
    else:
        type_instruction = "TV shows and/or movies"
        type_value = "show or movie"

    prompt = f"""You are a streaming content recommendation assistant. Use WebSearch to find {count} personalized recommendations.

USER PREFERENCES:
- Titles they already love: {titles_str}
- Genres they enjoy: {genres_str}
- Their streaming platforms: {platforms_str}
- Minimum rating: {min_rating}/10
- Media type wanted: {type_instruction}

TASK: Find {count} {type_instruction} that this user would enjoy and that are currently streaming on one of their platforms.

SEARCH STRATEGY:
1. Search for "best {genres_str} {type_value} on {platforms[0] if platforms else 'streaming'} rated site:justwatch.com OR site:rottentomatoes.com OR site:imdb.com"
2. Search "similar to {liked_titles[0] if liked_titles else 'popular shows'} streaming {' '.join(platforms[:2])}"
3. Search "{genres_str} {type_value} {platforms_str} highly rated 2020 2021 2022 2023 2024"
4. For each candidate, verify it is ACTUALLY on one of these platforms: {platforms_str}
5. Confirm the IMDb or RT rating is at or above {min_rating}/10 (IMDb) or equivalent

STRICT RULES:
- Only include content available on: {platforms_str}
- Rating must be >= {min_rating} on IMDb (out of 10)
- Do NOT include any title from the user's liked list: {titles_str}
- Do NOT include any title from the user's excluded list: {excluded_str if excluded_str else "(none)"}
- Return exactly {count} items

Output ONLY a JSON code block with no other text before or after it:

```json
[
  {{
    "title": "Show or Movie Title",
    "platforms": ["Netflix", "Hulu"],
    "rating": 8.2,
    "year": "2019–2023",
    "type": "show",
    "genres": ["comedy", "drama"],
    "description": "One or two sentence summary.",
    "why": "Why this matches the user's taste based on their liked titles and genres."
  }}
]
```"""

    result = subprocess.run(
        ["claude", "-p", prompt, "--model", model, "--allowedTools", "WebSearch"],
        capture_output=True, text=True, timeout=300,
    )
    if result.returncode != 0:
        raise RuntimeError(f"Claude exited with code {result.returncode}: {result.stderr.strip()}")

    match = re.search(r"```json\s*(\[.*?\])\s*```", result.stdout, re.DOTALL)
    if not match:
        match = re.search(r"(\[.*\])", result.stdout, re.DOTALL)
    if not match:
        raise ValueError("No JSON array found in Claude response")

    items = json.loads(match.group(1))

    for item in items:
        item["poster_url"] = get_poster_url(tmdb_key, item["title"], item.get("year"))

    enrich_with_rt_scores(omdb_key, items)
    return items


def get_recommendations(config):
    tmdb_key = load_tmdb_key(config)
    omdb_key = load_omdb_key(config)
    mode = config.get("search_mode", "tmdb")

    if mode == "tmdb":
        if not tmdb_key:
            raise ValueError("TMDB search mode requires a TMDB API key. Add it to tmdb-api-key.txt.")
        return recommend_via_tmdb(config, tmdb_key, omdb_key)
    else:
        return recommend_via_claude(config, tmdb_key, omdb_key)


if __name__ == "__main__":
    config = load_config()
    host = config.get("host", "127.0.0.1")
    port = config.get("port", 7400)
    server = HTTPServer((host, port), Handler)
    url = f"http://{host}:{port}"
    print(f"Streaming Recommender running at {url}", flush=True)
    if host in ("127.0.0.1", "localhost"):
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
