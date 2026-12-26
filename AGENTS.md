# AGENTS.md

## What this is

A single-file cron-style job: scrape posts since the last run from the X accounts in
`handles.txt` via an Apify actor, de-duplicate against remembered post IDs, render
`template.html` with Jinja2, and email the digest over Gmail SMTP. The scan window slides
automatically: each run covers the time since the previous one. The owner's runner fires
every 8 hours.
No web service, no linter config. The single-file layout is final — do not re-introduce a
package structure.

This is the **public** code repo. `handles.txt` here is an example list. The owner's real
handle list and secrets live in a private repo whose workflow calls
`.github/workflows/private-digest.yml@main` here. That reusable workflow checks this repo out
into `app/` at the latest release tag and runs `uv run --project app app/digest.py` on
Python 3.14 from the private repo's root (README "Keep your handle list private"). Never commit personal handles, email addresses,
dataset IDs, or secrets here.

## Commands

```bash
uv run --env-file .env digest.py                 # local full run (scrapes = costs Apify credits)
uv run --env-file .env digest.py --dataset-id ID # reuse an existing Apify dataset, no scrape
uv run --env-file .env digest.py --dataset-id ID --window-date 2026-09-19  # replay, pin the UTC day
uv run --locked python -m unittest discover -s tests  # run the test suite
```

- `--env-file .env` is required locally: `digest.py` reads `os.environ` only and has no
  dotenv loading. CI supplies the same vars from GitHub secrets instead.
- Dependencies live in `pyproject.toml` and are locked in `uv.lock` (uv project mode).
  Add one with `uv add`. `digest.py` has **no** inline script header: don't add one back,
  because uv would then run it in script mode and ignore the lock. Releases up to v1.2.2
  had the header; `uv run --project app` still runs them, which keeps `ref:` rollback working.
- Running `digest.py` from another directory needs `--project <repo dir>`, or uv won't
  find the dependencies.
- Prefer `--dataset-id` for any iteration on parsing/rendering/email. Every scrape hits a
  pay-per-result actor (`apisamurai/x-twitter-scraper` since v1.6.0). It replaced
  `xquik/x-tweet-scraper` on 2026-12-26, after xquik started returning nothing on
  free-plan API runs (its docs now say all its actors need a paid Apify plan).
  xquik itself replaced
  `kaitoeasyapi/twitter-x-data-tweet-scraper-pay-per-result-cheapest` on 2026-11-23, after
  kaitoeasyapi blocked API runs from Apify free-plan accounts (it returned one `mock_tweet`
  item with `id: -1` instead of posts). Apisamurai runs on the free plan over the API,
  up to 100 results per run.
- `--dataset-id` **without** `--window-date` skips window filtering entirely (a replayed
  dataset may cover any period); dedup and the author allowlist still apply. Pass
  `--window-date YYYY-MM-DD` to force filtering to one UTC day.
- The actor is `apisamurai/x-twitter-scraper` since v1.6.0, when xquik started
  returning nothing on free-plan API runs (its docs now say all its actors need
  a paid Apify plan). Apisamurai charges $0.25 per 1,000 tweets and allows up
  to 100 results per run on the free plan, so the run cap is a hard 90 (see
  "Scraping details"). Verify the actor page before trusting the price/limit:
  gates have changed without notice before.

## Env vars

`APIFY_TOKEN`, `GMAIL_USER`, `GMAIL_APP_PASS`, `RECIPIENT_EMAIL` (all required; validated up
front). Optional: `HANDLES_FILE`, `TEMPLATE_PATH`, `DISPLAY_TZ` (IANA name, default
`America/New_York`;
bad names fall back to UTC). GitHub secret names match exactly. `GMAIL_APP_PASS` is a Gmail
app password, not the account password. `HANDLES_FILE` resolves against the working
directory (user config); `TEMPLATE_PATH` defaults to `template.html` beside `digest.py`
(ships with the code). Keep that split: the private repo depends on it.
`GEMINI_API_KEY` (optional, never validated up front) turns on relevance ranking against
`INTERESTS_FILE` (default `interests.txt`, working directory like `HANDLES_FILE`). The
public repo ships no `interests.txt`: the owner's lives in the private repo.

## State and de-duplication

All state lives in a **named Apify key-value store**, not in the repo: store
`x-digest-state`, keys `seen_post_ids` and `run_metadata` (`digest.py`). Consequences:

- `run_metadata` holds the last successful run's `window_start`/`window_end` and
  `job_started_at`/`job_completed_at` (ISO-8601 UTC). Each sliding run scans from the stored
  `window_end` minus a 10-minute overlap (`WINDOW_OVERLAP`, absorbed by dedup — it covers X
  search indexing lag at the boundary) up to its own start time (`resolve_scan_window`).
  Missing/malformed metadata = first run = a 24-hour lookback (`FIRST_RUN_LOOKBACK`).
- The metadata advances on **every clean sliding run, including zero-post runs** — otherwise
  the same interval would be re-scanned forever. It does **not** advance on scrape errors,
  failed sends, replay/pinned runs (`--dataset-id`/`--window-date`), or a scrape that
  returned **zero raw items** (`scrape_empty`), so that interval is automatically re-scanned
  by the next run. Zero raw items is how a broken actor build looks: it reports SUCCEEDED
  with an empty dataset (v1.0.2 sent "No New Posts" for 9 days this way). The actor also
  returns zero items for a genuinely quiet window (no placeholder row), so a quiet window
  holds too and the next run rescans it. Such runs get a
  `Scraper Returned Nothing` subject and a warning but still exit 0.
- It also does not advance on a **partial** scrape (`scrape_partial`): apisamurai's
  `SUMMARY` record (in the run's default key-value store) says why each input stopped,
  and `unread_accounts_message` treats "provider error", "spending limit" and "free
  plan limit" as partial — a plain "limit reached" is the result cap doing its job,
  not a partial run. The old xquik actor wrote a `run-report` record with outcome
  `"partial"` instead (usually Xquik answering HTTP 503 "busy"); that path is kept
  for replayed xquik datasets. Either way the actor still reports SUCCEEDED. The
  posts that did arrive are sent and marked seen, a warning quotes the actor's
  status message, and the next run rescans the interval. A protected account alone
  reports `"complete"`. Before v1.5.1, a 1-post partial run on 2026-12-18 advanced
  the window and skipped 16 hours of posts.
- Re-running after a successful send produces a "No New Posts" email covering a short window
  — the second run is not a no-op bug. To force a resend of an interval, clear or edit the
  `run_metadata` record (and if needed `seen_post_ids`) in the Apify console.
- A **missing** record is a fresh start; an **API failure** while reading either record
  raises `StateStoreError` and the run fails fast *before* the scrape: an error-banner email
  goes out, exit 1, no Apify credits burned, and the stored state is never overwritten with a
  partial list. Do not "fix" this back to silently returning `[]`.
- Seen IDs are only persisted when `send_email` returned `True` **and** there was at least
  one new post, so a failed send does not burn the IDs. If the send succeeded but a state
  save failed, the run logs it and exits 1 (the next digest may repeat posts or re-scan the
  window — that is the accepted trade-off, duplicates over losses).
- The ID list preserves insertion order and is pruned to the newest 1000 IDs.

## Scraping details worth knowing

- Handles are batched 8-per-search-term into
  `from:a OR from:b ... -filter:replies since_time:<epoch> until_time:<epoch>` — unix-epoch
  operators, precise to the second. This is deliberate on a pay-per-result actor: date-only
  `since:`/`until:` would re-fetch (and re-bill) the same day's posts on every run.
- `maxItems` is a hard total of 90 per run (`MAX_ITEMS_PER_RUN`, `max_items_budget`),
  whatever the handle count or window length — the free-plan cap is 100 results
  per run, so 90 leaves a margin. Apisamurai's `maxItems` is per search term, so
  `trigger_apify_scrape` splits the 90 across the terms (`ceil(90 / terms)` per
  term). The actor sorts `Top`, so the cap keeps the most-engaged posts in the
  window, not the first ones chronologically; fresh posts lose out to older ones
  that have had time to collect engagement. A long outage gap cannot raise the
  cap, so it cannot fully backfill either. When a scrape we triggered returns a
  full cap of items, a yellow truncation warning is added to the email. The cap
  is also the worst-case cost ceiling per run.
- The actor call carries a 600 s platform-side run timeout and a 660 s client wait. The
  timeout kwargs differ by client version (`timeout_secs`/`wait_secs` in 1.x/2.x,
  `run_timeout`/`wait_duration` timedeltas in 3.x), so `trigger_apify_scrape` picks them by
  inspecting the installed `call` signature — keep that when touching the call.
- `handles.txt` is one handle per line; leading `@` and `#` comment lines are stripped.
  An optional `handle: keyword, some phrase` suffix excludes that handle's posts whose text
  contains a keyword (whole word/phrase, case-insensitive). `load_handles` returns
  `(handles, excluded)`; keyword drops are a stdout-only `excluded_keyword` stat. Never put
  the `:` suffix in a search term.
- Actor items are shape-unstable, hence the chained `.get()` fallbacks for id/author/text/url.
  Keep that defensive style when editing `parse_post_items`.
- `parse_post_items` returns `(posts, stats)`; `stats` counts drops by reason. Unmonitored-
  author and bad-timestamp drops become email warnings via `drift_warnings` (they usually mean
  the actor's output shape changed); outside-window drops stay stdout-only.
- The actor input sets top-level `excludeRetweets: true`, so the actor drops reposts
  before billing and before they count toward `maxItems`. (xquik used
  `tweetTypes.excludeRetweets`; apisamurai does not accept that shape.) Don't send
  kaitoeasyapi-only input fields such as `proxyConfig`: xquik logged them as unknown.
- Apisamurai rows use `likes`/`views` where xquik used `likeCount`/`viewCount`;
  `parse_post_items` accepts both via `_first_number`, so the likes-per-view
  ranking still works. The search terms still use `since_time:`/`until_time:`
  epoch operators — that is unverified on apisamurai; the client-side window
  filter in `parse_post_items` is the backstop, and the first live run must
  confirm the window is honoured (see the v1.6.0 PR).
- Items whose text is nothing but emoji once URLs and whitespace are removed
  (`is_emoji_only`) are dropped as no-commentary forwards (stdout-only `emoji_only` stat).
- Post text arrives with occasional mojibake (UTF-8 decoded as cp1252: `â€™` for `’`).
  `fix_mojibake` repairs it before any filtering. Its lead characters are deliberately
  narrow (`Â`/`Ã`, `â`, `ð`) so clean text like `Strauß’` is never rewritten.

## Email pipeline

- The job **always sends** an email: real digest, "no new posts" notice, or a red scraper-error
  banner. Scrape/fetch failures are caught in `main` and reported in the mail, not raised.
- `main` exits 1 when the send failed, a scrape error occurred, the state store was
  unreadable, or the post-send state save failed — so GitHub Actions turns red even though
  the mail went out.
- `send_email` returns `bool` and retries 3 times with exponential backoff, except on
  `SMTPAuthenticationError` (fail fast — a bad app password never fixes itself).
- The subject carries the scanned interval in `DISPLAY_TZ` (e.g.
  `X Digest - 4 New Posts (Sep 20 06:00-12:00 EDT)`), the header shows a
  `Posts scanned: Sep 20, 6:00 AM - 12:00 PM EDT (6.0 h)` line plus job
  `Started`/`Completed` times. Pinned-day runs label with the date, unfiltered replays with
  `replay` / "No window filter (replayed dataset)".
- Curation shows only the top picks. `send_email` calls `pick_top_posts`: each author's best
  `TOP_POSTS_PER_AUTHOR` (3) render in full; everything else is marked seen but is not
  shown anywhere in the email — there is no "More posts" list since v1.6.0. Rank is
  `relevance` (when scored), then `like_rate` (likes per view). Don't rank by raw likes:
  each post is scored once at scrape time, and on real data raw likes at 6-8 h old ran
  2.5x those at 0-2 h while likes per view stayed flat. Quote posts under
  `SHORT_QUOTE_CHARS` of own text (URLs removed) and posts scored below
  `MIN_RELEVANCE` never make top picks. All posts are still marked seen, so the
  subject line's count can exceed the number of posts shown.
- `score_posts` (optional, `GEMINI_API_KEY`) sends posts to `GEMINI_MODEL` over plain
  `urllib` (no SDK dependency) in batches of 10 keyed by position, with a 1-item request for
  any position the reply misses. Short quotes are never sent (they can't be top picks).
  The key goes in the `x-goog-api-key` header, never the URL.
  The first failed request stops scoring; unscored posts rank as `MIN_RELEVANCE`, and a
  yellow warning names the error. It runs outside the scrape `try` so a model failure can
  never become a scrape error. Free-tier limits are per Google project and visible only in
  AI Studio: don't quote numbers.
- Quote posts carry `quoted` (`author`, `text`, `snippet` from `quoted_tweet`,
  mojibake-fixed and unescaped like the post text); list lines show the quoted snippet. A post item missing `viewCount` counts as `no_view_count`,
  which `drift_warnings` reports.
- Top picks render grouped by author, author order shuffled every run, oldest post first
  inside a group. `group_posts_by_author` builds that structure from the top picks; the
  template iterates `author_groups`, not `posts` (`posts` is still passed, but only
  for counts/empty checks). The subject counts all new posts.
- Template context: `posts`, `author_groups`, `today_str`, `today_display`,
  `scrape_error`, `warnings` (a **list** of strings — cap hit, shape drift, usage fetch
  failure, relevance scoring failure, first-run notice), `usage`, `started_str`,
  `completed_str`, `window_str` (the "Posts scanned" interval). `build_plain_digest`
  mirrors the HTML — change both or the text part silently drifts.
- Apify cost footer comes from `client.user().limits()`: `current.monthly_usage_usd` and
  `limits.max_monthly_usage_usd`. apify-client 3.x returns pydantic models, older 1.x/2.x
  returns plain camelCase dicts, and `pyproject.toml` allows `>=1.8.0,<4` — hence the
  `_field` helper. A failure here is non-fatal: it becomes a yellow warning entry. The `<4`
  cap keeps an untested major release out of the live digest (the runner follows the latest
  release); raise it in `pyproject.toml` only after the suite passes on the new major.
- Post timestamps come from unstable actor keys (`createdAt`/`created_at`/`date`/`timestamp`),
  so `parse_post_date` handles epoch numbers, ISO-8601, and the legacy
  `Fri Sep 19 09:15:00 +0000 2025` form, and returns `None` rather than raising.

## CI

`.github/workflows/digest.yml` triggers on `repository_dispatch: apify-digest-ready`
(payload `client_payload.dataset_id`) and manual `workflow_dispatch`. There is deliberately
no `schedule:` block — an **external tool** fires the cron; do not add one. The workflow has
a `concurrency` group (queued, not cancelled — overlapping runs race the shared state
store), a 20-minute job timeout, and passes the dataset ID via the `DATASET_ID` env var
rather than inline `${{ }}` interpolation in the script (shell-injection guard — keep it
that way).

`.github/workflows/private-digest.yml` is the `workflow_call` workflow the owner's private
repo runs live. The caller keeps the triggers and the `concurrency` group and passes the 4
required secrets, plus the optional `GEMINI_API_KEY` (`required: false`, so callers that
don't pass it keep working), by name (`secrets: inherit` is documented only within one organization or enterprise). It is called from
`main`, so an edit to it goes live at the next digest **without** the Tests gate: keep its
inputs (`dataset_id`, `window_date`, `ref`) and secret names stable, and test a change with
a manual `--dataset-id` replay from the private repo.

`.github/workflows/tests.yml` runs `uv run --locked digest.py --help` and the unittest
suite (also `--locked`, so a stale `uv.lock` fails) on Python 3.11 and 3.14 for each push
to `main` and each pull request. It needs no secrets. Its `version-bump` job fails when
`digest.py`, `template.html`, `pyproject.toml`, or `uv.lock` differ from the latest `v*`
tag while `pyproject.toml` still holds that tag's version. The live runner's Python
(`python-version` in `private-digest.yml`) must be a version this matrix covers.

Every `uses:` is pinned to a commit SHA with a version comment; keep new ones pinned.
Security updates are separate PRs outside the groups, so they can arrive as major versions
and auto-merge after Tests (Geoff accepted this on 2026-11-11). Dependabot's PyPI view can lag by days.
Dependency updates are automated (README "Releases"): `.github/dependabot.yml` opens
grouped Python and Actions PRs Saturday 3am ET. Majors go to separate `-major` groups:
auto-merge bumps the version on those PRs but does not merge them, and Dependabot watch
does not report them. Review and merge them by hand. The uv entry needs
`allow: dependency-type: all` (the default checks only the 3 direct dependencies, not the
rest of `uv.lock`) and `exclude-paths: handles.txt` (Dependabot parses `.txt` files as pip
requirements and looked the handles up on PyPI). A Dependabot Updates run log should show
`"allowed-updates":[{"dependency-type":"all"}]` and a `Dependency Snapshot` listing exactly
the `uv.lock` packages.
`dependabot-auto-merge.yml` bumps the patch version on the Python PR and enables
auto-merge with the `DEPENDABOT_AUTOMERGE_TOKEN` Dependabot secret (a GITHUB_TOKEN push
or merge would not start Tests or Release). That job holds a write token, so it must
never install or run dependency code. The `main` ruleset requiring the Tests checks is
what holds the merge. `dependabot-watch.yml` (daily cron, fine here) opens an issue when
a Dependabot PR stays open more than a day. The no-`schedule:` rule is for `digest.yml`.

## Releases

Semantic versioning; `version` in `pyproject.toml` must equal the latest `vX.Y.Z` tag. Follow
the README "Releases" steps: bump the version, `uv lock`, push.
`release.yml` runs on `workflow_run` after Tests succeeds for a push to `main`, tags
`v<version>` from `pyproject.toml`, and skips when that tag exists, so a code change that
should ship must bump the version in the same push. Don't run `gh release create` by hand.
The owner's private runner (via `private-digest.yml`) checks out the **latest release** on
every run, so a new release goes live at its next digest. Keep the Tests gate: it is the only thing between a push and
the live digest.

## Verification

- `uv run --locked digest.py --help` must pass after a dependency change.
- Run the unittest suite (command above); `tests/test_digest.py` imports `digest` from the
  repo root, so run it from there.
- The realistic end-to-end check is a `--dataset-id` run against a known dataset and
  inspecting the sent email. No formatter or type checker is configured.
