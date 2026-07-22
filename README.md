# Streaming Recommender

By [Aaron Gorman](https://aarongorman.dev) · more work at [aarongorman.dev/work](https://aarongorman.dev/work/)

A local web app for figuring out what to watch. You tell it which streaming
services you have and a few titles you already love; it returns recommendation
cards — poster, rating, a short "why you'll love it," and where to stream —
using either a fast metadata search or an AI pass that reasons over your taste.

> **No hosted demo.** This app needs your own API keys to do anything useful, so
> there's no public instance to poke at — it's meant to run on your machine.
> Clone it, add a (free) key, and run it locally. See below.

## Two recommendation modes

- **TMDB mode** — queries [The Movie Database](https://www.themoviedb.org/)
  Discover API directly by genre, provider, and rating. Instant and free.
- **Claude AI mode** — runs Claude with web search to find picks tailored to
  your specific liked titles, then enriches them with posters and ratings.
  Slower (~30–60s) and uses AI tokens, but far more personalized.

## Requirements

| For | You need |
|-----|----------|
| Running the app | Python 3.9+ |
| TMDB mode + poster art | A free **TMDB API key** — [themoviedb.org/settings/api](https://www.themoviedb.org/settings/api) |
| Rotten Tomatoes scores (optional) | A free **OMDb API key** — [omdbapi.com/apikey.aspx](https://www.omdbapi.com/apikey.aspx) |
| Claude AI mode | The [Claude Code CLI](https://docs.claude.com/en/docs/claude-code) (`claude`) installed and authenticated |
| "Import from Netflix" (optional) | [Playwright](https://playwright.dev/python/) — `pip install playwright && playwright install chromium` |

No keys are bundled with this repo, and the key files below are git-ignored so
you can't accidentally commit yours.

## Setup

1. **Add your TMDB key** (recommended — needed for posters and TMDB mode):
   ```bash
   echo "YOUR_TMDB_KEY" > tmdb-api-key.txt
   ```
   Optionally add an OMDb key for Rotten Tomatoes scores:
   ```bash
   echo "YOUR_OMDB_KEY" > omdb-api-key.txt
   ```
2. **Run it:**
   ```bash
   python3 server.py
   ```
   (or double-click `launch.command` on macOS)
3. Open <http://127.0.0.1:7400> in your browser.

## Configuration

The app ships with a small example `streaming-recommender-config.json` (a few
placeholder liked titles so the UI isn't empty). Everything is editable from the
sidebar — platforms, liked titles, genres, result count, minimum rating, media
type, and the recommendation mode.

When you hit **Save**, your preferences are written to a git-ignored
`streaming-recommender-config.local.json` that's merged over the committed
defaults at startup — so **your personal viewing data never ends up in version
control.**

| Key | Default | Description |
|-----|---------|-------------|
| `search_mode` | `"tmdb"` | `"tmdb"` or `"claude"` (toggle in the UI) |
| `model` | `"claude-sonnet-5"` | Claude model used in AI mode |
| `platforms` | `["Netflix", ...]` | Streaming services to search |
| `liked_titles` | `[{title, added}]` | Shows/movies you love; `added` is `YYYY-MM-DD` |
| `liked_genres` | `["comedy","drama"]` | Genres to weight toward |
| `liked_titles_limit` | `10` | Max liked titles sent to the recommender (most recent first) |
| `result_count` | `8` | Number of recommendations to return |
| `min_rating` | `7.5` | Minimum score out of 10 |
| `media_type` | `"both"` | `"shows"`, `"movies"`, or `"both"` |
| `port` | `7400` | Local server port |

## Import from Netflix (optional)

There's a helper that logs into **your own** Netflix account with Playwright and
pulls your viewing history so you can seed "liked titles" quickly. Your
credentials are entered at runtime and used only to drive that login — they are
never stored or logged. It's optional and best-effort (it depends on Netflix's
current page structure). If you don't want it, skip installing Playwright and
the feature simply reports itself unavailable.

## What's interesting about it

- **Two very different engines behind one card UI** — a deterministic metadata
  search and an LLM-with-web-search pass — normalized into the same result
  shape (poster, providers, rating, "why").
- **Provider-aware.** It maps TMDB "watch provider" data back to the specific
  services you actually pay for, so recommendations are things you can watch
  tonight without a new subscription.
- **Keyless-by-default privacy posture.** Secrets live in git-ignored key files
  and personal preferences in a git-ignored local config — the repo stays clean.
- A dependency-light Python standard-library HTTP server; the only extras are
  optional (Playwright for the Netflix import).

## License

[MIT](./LICENSE) © 2026 Aaron Gorman
