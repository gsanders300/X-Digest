import argparse
import base64
import functools
import html
import json
import math
import os
import random
import re
import smtplib
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from jinja2 import Environment, FileSystemLoader, select_autoescape

# Environment Configuration
TWITTERAPIS_KEY = os.environ.get("TWITTERAPIS_KEY")
GMAIL_USER = os.environ.get("GMAIL_USER")
GMAIL_APP_PASS = os.environ.get("GMAIL_APP_PASS")
RECIPIENT_EMAIL = os.environ.get("RECIPIENT_EMAIL")
HANDLES_FILE = os.environ.get("HANDLES_FILE", "handles.txt")
# The template ships beside this script; handles.txt is user config read from
# the working directory, so a private repo can run this file from its own root.
TEMPLATE_PATH = os.environ.get("TEMPLATE_PATH", str(Path(__file__).with_name("template.html")))
DISPLAY_TZ = os.environ.get("DISPLAY_TZ", "America/New_York")
# Optional relevance ranking: off without a key. The interests file is user
# config, read from the working directory like handles.txt.
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")
INTERESTS_FILE = os.environ.get("INTERESTS_FILE", "interests.txt")
# State storage: local JSON file by default; when STATE_GITHUB_REPO is set
# (for GitHub Actions), state is read and written on STATE_GITHUB_BRANCH via
# the GitHub REST API instead.
STATE_FILE = os.environ.get("STATE_FILE", "state.json")
STATE_GITHUB_REPO = os.environ.get("STATE_GITHUB_REPO")
STATE_GITHUB_BRANCH = os.environ.get("STATE_GITHUB_BRANCH", "state")
STATE_GITHUB_TOKEN = os.environ.get("STATE_GITHUB_TOKEN")

MAX_SEEN_IDS = 1000

# Sliding scan window: each run scans from the previous run's window end
# (minus a small overlap for timeline/index lag) up to its own start time.
WINDOW_OVERLAP = timedelta(minutes=10)
FIRST_RUN_LOOKBACK = timedelta(hours=24)

SMTP_TIMEOUT_SECONDS = 30
SMTP_MAX_ATTEMPTS = 3
SMTP_RETRY_BASE_DELAY = 2.0

# TwitterAPIs.com REST client settings (https://api.twitterapis.com).
TWITTERAPIS_BASE_URL = "https://api.twitterapis.com"
TWITTERAPIS_USER_TWEETS_URL = f"{TWITTERAPIS_BASE_URL}/twitter/user/tweets"
TWITTERAPIS_ACCOUNT_URL = f"{TWITTERAPIS_BASE_URL}/account/me"
TWITTERAPIS_TOP_UP_URL = "https://www.twitterapis.com/dashboard/buy-credits"
TWITTERAPIS_TIMEOUT_SECONDS = 30
TWITTERAPIS_MAX_RETRIES = 3
TWITTERAPIS_RETRY_BASE_DELAY = 2.0
TWITTERAPIS_MAX_RETRY_WAIT = 60.0
LOW_BALANCE_WARNING_USD = 0.25

# Per-handle pagination ceiling: each /twitter/user/tweets page returns ~20
# items ($0.0008/call). Normal handles stop on page 1 once a tweet is older
# than window_start; this ceiling bounds cost for bursty accounts or long gaps.
MAX_PAGES_PER_HANDLE_PER_DAY = 3
MAX_PAGES_PER_HANDLE_FLOOR = 3
MAX_PAGES_WINDOW_CAP_DAYS = 3

GITHUB_API_URL = "https://api.github.com"
GITHUB_API_TIMEOUT_SECONDS = 30
GITHUB_API_MAX_RETRIES = 2

# Curation: each author's best posts appear in full; every other post is
# listed one line each under "More posts", so nothing is dropped.
TOP_POSTS_PER_AUTHOR = 3
SHORT_QUOTE_CHARS = 80  # quote posts shorter than this (URLs removed) go to the list
SNIPPET_CHARS = 140

GEMINI_MODEL = "gemini-3.5-flash-lite"
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
GEMINI_BATCH_SIZE = 10
GEMINI_TIMEOUT_SECONDS = 60
GEMINI_POST_CHARS = 1500  # per-post text sent to the model
MIN_RELEVANCE = 3  # on a 1-5 scale; lower-scored posts never make top picks

# Sentinel so posts with a missing or unparseable date sort before dated ones.
_MIN_DT = datetime.min.replace(tzinfo=timezone.utc)


class StateStoreError(RuntimeError):
    """Raised when the digest state store cannot be read."""


class TwitterAPIsError(RuntimeError):
    """Raised when a TwitterAPIs.com request fails."""

    def __init__(self, message: str, status_code: int | None = None, fatal: bool = False):
        super().__init__(message)
        self.status_code = status_code
        self.fatal = fatal


@functools.lru_cache(maxsize=8)
def _resolve_timezone(name: str):
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        print(f"Notice: Unknown DISPLAY_TZ '{name}'. Using UTC.")
        return timezone.utc


def display_timezone():
    """Time zone used to show post times. Falls back to UTC on a bad name."""
    return _resolve_timezone(DISPLAY_TZ)


def parse_post_date(value):
    """Best-effort parse of the many date shapes the actor emits."""
    if isinstance(value, (int, float)):
        try:
            # Some actor payloads use milliseconds instead of seconds.
            if abs(value) >= 100_000_000_000:
                value /= 1000
            return datetime.fromtimestamp(value, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None

    if not isinstance(value, str) or not value.strip():
        return None

    raw = value.strip()
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except ValueError:
        pass

    # Twitter's legacy format, e.g. "Fri Sep 19 09:15:00 +0000 2025"
    for fmt in ("%a %b %d %H:%M:%S %z %Y", "%Y-%m-%d %H:%M:%S%z", "%Y-%m-%d %H:%M:%S"):
        try:
            parsed = datetime.strptime(raw, fmt)
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def format_post_time(dt):
    if dt is None:
        return ""
    return dt.astimezone(display_timezone()).strftime("%b %d, %Y at %I:%M %p %Z").replace(" 0", " ")


def format_digest_date(value: str) -> str:
    """Convert an ISO date to the long date used in the email header."""
    try:
        return datetime.strptime(value, "%Y-%m-%d").strftime("%B %d, %Y").replace(" 0", " ")
    except (TypeError, ValueError):
        return value


def format_job_time(value: datetime) -> str:
    return value.astimezone(display_timezone()).strftime("%I:%M:%S %p %Z").lstrip("0")


def format_window_range(window_start: datetime, window_end: datetime) -> str:
    """Long form of the scanned interval in DISPLAY_TZ, with its duration."""
    tz = display_timezone()
    start_local = window_start.astimezone(tz)
    end_local = window_end.astimezone(tz)
    start_fmt = start_local.strftime("%b %d, %I:%M %p").replace(" 0", " ")
    if start_local.date() == end_local.date():
        end_fmt = end_local.strftime("%I:%M %p %Z").lstrip("0")
    else:
        end_fmt = end_local.strftime("%b %d, %I:%M %p %Z").replace(" 0", " ")
    hours = (window_end - window_start).total_seconds() / 3600.0
    return f"{start_fmt} - {end_fmt} ({hours:.1f} h)"


def format_subject_window(window_start: datetime, window_end: datetime) -> str:
    """Compact interval used in the subject line, e.g. 'Sep 20 06:00-12:00 EDT'."""
    tz = display_timezone()
    start_local = window_start.astimezone(tz)
    end_local = window_end.astimezone(tz)
    tz_abbr = end_local.strftime("%Z")
    if start_local.date() == end_local.date():
        return (
            f"{start_local.strftime('%b %d %H:%M')}-{end_local.strftime('%H:%M')} {tz_abbr}"
        )
    return (
        f"{start_local.strftime('%b %d %H:%M')}-{end_local.strftime('%b %d %H:%M')} {tz_abbr}"
    )


def previous_utc_day(now: datetime | None = None) -> tuple[datetime, datetime]:
    """Return the half-open UTC interval for the previous calendar day."""
    current = now or datetime.now(timezone.utc)
    current = current.astimezone(timezone.utc)
    today = current.replace(hour=0, minute=0, second=0, microsecond=0)
    return today - timedelta(days=1), today


def validate_environment(require_scraper: bool = True):
    required = ["GMAIL_USER", "GMAIL_APP_PASS", "RECIPIENT_EMAIL"]
    if require_scraper:
        required.insert(0, "TWITTERAPIS_KEY")
    if os.environ.get("STATE_GITHUB_REPO"):
        required.append("STATE_GITHUB_TOKEN")
    missing = [k for k in required if not os.environ.get(k)]
    if missing:
        raise ValueError(f"Missing required environment variables: {', '.join(missing)}")


def load_handles(filepath):
    if not os.path.exists(filepath):
        raise FileNotFoundError(f"Handles configuration file not found: {filepath}")

    """Return (handles, excluded) where excluded maps a lowercase handle to a
    regex of its excluded keywords. A line reads `handle` or
    `handle: keyword, another phrase` (X handles cannot contain ':')."""
    handles = []
    excluded = {}
    with open(filepath, "r", encoding="utf-8") as f:
        for line in f:
            clean = line.strip()
            if not clean or clean.startswith("#"):
                continue
            handle, _, keywords = clean.partition(":")
            handle = handle.strip().lstrip("@")
            handles.append(handle)
            words = [re.escape(w.strip()) for w in keywords.split(",") if w.strip()]
            if words:
                # Whole word or phrase, case-insensitive: "church" skips "Churchill".
                excluded[handle.lower()] = re.compile(
                    rf"(?<!\w)(?:{'|'.join(words)})(?!\w)", re.IGNORECASE
                )
    if not handles:
        raise ValueError(f"Handles configuration file is empty: {filepath}")
    return handles, excluded


def prune_seen_ids(seen_ids) -> list[str]:
    """Deduplicate while preserving insertion order, keeping the newest MAX_SEEN_IDS."""
    return list(dict.fromkeys(str(post_id) for post_id in seen_ids))[-MAX_SEEN_IDS:]


def extract_seen_ids(state: dict | None) -> list[str]:
    """Return remembered post IDs from a loaded state dict."""
    if not state:
        return []
    value = state.get("seen_post_ids")
    if value is None:
        return []
    if isinstance(value, list):
        return list(dict.fromkeys(str(post_id) for post_id in value))
    print("Notice: State seen_post_ids is malformed. Starting fresh.")
    return []


def extract_run_metadata(state: dict | None) -> dict | None:
    """Return the previous run's scan metadata, or None on a fresh start."""
    if not state:
        return None
    value = state.get("run_metadata")
    if value is None:
        return None
    if not isinstance(value, dict):
        print("Notice: Run metadata record is malformed. Treating as a first run.")
        return None
    window_end = parse_post_date(value.get("window_end"))
    if window_end is None:
        print("Notice: Run metadata has no usable window_end. Treating as a first run.")
        return None
    return {"window_end": window_end.astimezone(timezone.utc)}


def build_run_metadata(
    window_start: datetime,
    window_end: datetime,
    job_started_at: datetime,
    job_completed_at: datetime,
) -> dict:
    return {
        "window_start": window_start.astimezone(timezone.utc).isoformat(),
        "window_end": window_end.astimezone(timezone.utc).isoformat(),
        "job_started_at": job_started_at.astimezone(timezone.utc).isoformat(),
        "job_completed_at": job_completed_at.astimezone(timezone.utc).isoformat(),
    }


class LocalFileStateStore:
    """Persist digest state in a local JSON file."""

    def __init__(self, filepath: str | Path):
        self.path = Path(filepath)

    def load(self) -> dict | None:
        try:
            raw = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            print(f"Notice: No existing state file ({self.path}). Starting fresh.")
            return None
        except OSError as e:
            raise StateStoreError(f"Could not read state file '{self.path}': {e}") from e

        try:
            data = json.loads(raw)
        except ValueError:
            print(f"Notice: State file '{self.path}' is malformed. Starting fresh.")
            return {}
        if not isinstance(data, dict):
            print(f"Notice: State file '{self.path}' is malformed. Starting fresh.")
            return {}
        return data

    def save(self, state: dict):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.path.with_name(f".{self.path.name}.tmp")
        tmp_path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp_path, self.path)


class GitHubStateStore:
    """Persist digest state as a JSON file on a dedicated branch via GitHub REST API.

    A missing file or branch means a fresh start (after confirming the repository
    is reachable); an auth, permission, or API failure raises StateStoreError so a
    transient outage never silently wipes state or burns API credits.
    """

    def __init__(self, repo: str, token: str, branch: str = "state", path: str = "state.json"):
        self.repo = repo.strip("/")
        self.token = token
        self.branch = branch
        self.path = path.lstrip("/")
        self._sha: str | None = None
        self._branch_exists: bool = False

    def _request(
        self,
        method: str,
        endpoint: str,
        body: dict | None = None,
        allow_not_found: bool = False,
    ) -> tuple[int, dict]:
        url = f"{GITHUB_API_URL}{endpoint}"
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "x-digest",
        }
        payload = None
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"

        for attempt in range(GITHUB_API_MAX_RETRIES + 1):
            request = urllib.request.Request(url, data=payload, headers=headers, method=method)
            try:
                with urllib.request.urlopen(request, timeout=GITHUB_API_TIMEOUT_SECONDS) as resp:
                    raw = resp.read().decode("utf-8")
                    data = json.loads(raw) if raw else {}
                    return resp.status, data if isinstance(data, dict) else {}
            except urllib.error.HTTPError as e:
                err_body = _read_http_error_json(e)
                detail = err_body.get("message") or e.reason or f"HTTP {e.code}"
                if e.code == 404 and allow_not_found:
                    return 404, err_body
                if 500 <= e.code < 600 and attempt < GITHUB_API_MAX_RETRIES:
                    time.sleep(float(2**attempt))
                    continue
                raise StateStoreError(
                    f"GitHub state store {method} {endpoint} failed (HTTP {e.code}): {detail}"
                ) from e
            except (urllib.error.URLError, TimeoutError, OSError) as e:
                if attempt < GITHUB_API_MAX_RETRIES:
                    time.sleep(float(2**attempt))
                    continue
                raise StateStoreError(
                    f"GitHub state store {method} {endpoint} failed: {e}"
                ) from e
            except ValueError as e:
                raise StateStoreError(
                    f"GitHub state store returned invalid JSON for {endpoint}: {e}"
                ) from e

        raise StateStoreError(f"GitHub state store {method} {endpoint} failed after retries")

    def load(self) -> dict | None:
        quoted_path = urllib.parse.quote(self.path, safe="/")
        quoted_branch = urllib.parse.quote(self.branch, safe="")
        status, data = self._request(
            "GET",
            f"/repos/{self.repo}/contents/{quoted_path}?ref={quoted_branch}",
            allow_not_found=True,
        )
        if status == 404:
            # Verify the repo itself is accessible before treating 404 as a fresh start:
            # GitHub also returns 404 for private repos when the token lacks access.
            self._request("GET", f"/repos/{self.repo}")
            ref_status, _ = self._request(
                "GET",
                f"/repos/{self.repo}/git/ref/heads/{quoted_branch}",
                allow_not_found=True,
            )
            self._branch_exists = ref_status == 200
            self._sha = None
            print(
                f"Notice: No existing state file '{self.path}' on {self.repo}@{self.branch}. "
                "Starting fresh."
            )
            return None

        self._branch_exists = True
        self._sha = data.get("sha")
        try:
            decoded = base64.b64decode(data.get("content", "")).decode("utf-8")
            parsed = json.loads(decoded)
        except Exception:
            print(
                f"Notice: State file '{self.path}' on {self.repo}@{self.branch} is malformed. "
                "Starting fresh."
            )
            return {}
        if not isinstance(parsed, dict):
            print(
                f"Notice: State file '{self.path}' on {self.repo}@{self.branch} is malformed. "
                "Starting fresh."
            )
            return {}
        return parsed

    def save(self, state: dict):
        raw = (json.dumps(state, indent=2) + "\n").encode("utf-8")
        encoded = base64.b64encode(raw).decode("ascii")
        if self._branch_exists:
            quoted_path = urllib.parse.quote(self.path, safe="/")
            body = {
                "message": "Update digest state",
                "content": encoded,
                "branch": self.branch,
            }
            if self._sha:
                body["sha"] = self._sha
            _, resp = self._request("PUT", f"/repos/{self.repo}/contents/{quoted_path}", body=body)
            content_info = resp.get("content")
            if isinstance(content_info, dict) and content_info.get("sha"):
                self._sha = content_info["sha"]
            return

        # Bootstrap the orphan state branch on the very first save.
        _, blob = self._request(
            "POST",
            f"/repos/{self.repo}/git/blobs",
            body={"content": encoded, "encoding": "base64"},
        )
        blob_sha = blob["sha"]
        _, tree = self._request(
            "POST",
            f"/repos/{self.repo}/git/trees",
            body={
                "tree": [
                    {
                        "path": self.path,
                        "mode": "100644",
                        "type": "blob",
                        "sha": blob_sha,
                    }
                ]
            },
        )
        _, commit = self._request(
            "POST",
            f"/repos/{self.repo}/git/commits",
            body={
                "message": "Initialize digest state",
                "tree": tree["sha"],
                "parents": [],
            },
        )
        self._request(
            "POST",
            f"/repos/{self.repo}/git/refs",
            body={"ref": f"refs/heads/{self.branch}", "sha": commit["sha"]},
        )
        self._branch_exists = True
        self._sha = blob_sha


def create_state_store():
    """Return GitHubStateStore when STATE_GITHUB_REPO is configured, else LocalFileStateStore."""
    repo = os.environ.get("STATE_GITHUB_REPO") or STATE_GITHUB_REPO
    state_file = os.environ.get("STATE_FILE") or STATE_FILE
    if repo:
        token = os.environ.get("STATE_GITHUB_TOKEN") or STATE_GITHUB_TOKEN
        branch = os.environ.get("STATE_GITHUB_BRANCH") or STATE_GITHUB_BRANCH
        if not token:
            raise StateStoreError("STATE_GITHUB_REPO is set but STATE_GITHUB_TOKEN is empty")
        return GitHubStateStore(repo=repo, token=token, branch=branch, path=state_file)
    return LocalFileStateStore(state_file)


def resolve_scan_window(
    metadata: dict | None, job_start_utc: datetime
) -> tuple[datetime, datetime, bool]:
    """Return (window_start, window_end, first_run) for a sliding-window run.

    The window runs from the previous run's window end (minus WINDOW_OVERLAP,
    absorbed by dedup) up to this job's start. Without metadata, fall back to
    FIRST_RUN_LOOKBACK. The interval a failed run should have scanned is
    re-scanned automatically because failures never advance the metadata.
    """
    window_end = job_start_utc.astimezone(timezone.utc)
    if metadata is None:
        return window_end - FIRST_RUN_LOOKBACK, window_end, True
    window_start = metadata["window_end"] - WINDOW_OVERLAP
    if window_start >= window_end:
        # Clock skew or overlapping runs; still scan at least the overlap.
        window_start = window_end - WINDOW_OVERLAP
    return window_start, window_end, False


def max_pages_per_handle(window_hours: float = 24.0) -> int:
    """Pagination ceiling per handle scaled by scanned-window length."""
    scaled = math.ceil(MAX_PAGES_PER_HANDLE_PER_DAY * window_hours / 24.0)
    cap = MAX_PAGES_PER_HANDLE_PER_DAY * MAX_PAGES_WINDOW_CAP_DAYS
    return max(MAX_PAGES_PER_HANDLE_FLOOR, min(scaled, cap))


def _read_http_error_json(err: urllib.error.HTTPError) -> dict:
    try:
        raw = err.read().decode("utf-8", errors="replace")
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _retry_wait_seconds(err: urllib.error.HTTPError, body: dict, attempt: int) -> float:
    candidate = None
    if err.headers:
        candidate = err.headers.get("Retry-After")
    if candidate is None:
        candidate = body.get("retry_after_seconds")
    if candidate is not None:
        try:
            seconds = float(candidate)
            if seconds > 0:
                return min(max(seconds, 1.0), TWITTERAPIS_MAX_RETRY_WAIT)
        except (TypeError, ValueError):
            pass
    return min(TWITTERAPIS_RETRY_BASE_DELAY * (2**attempt), TWITTERAPIS_MAX_RETRY_WAIT)


def _twitterapis_get(
    url: str, params: dict | None = None, api_key: str | None = None
) -> dict:
    """Perform one authenticated GET against TwitterAPIs.com with bounded retries."""
    key = api_key if api_key is not None else (os.environ.get("TWITTERAPIS_KEY") or TWITTERAPIS_KEY)
    if not key:
        raise TwitterAPIsError("TWITTERAPIS_KEY is not configured", status_code=401, fatal=True)

    full_url = url
    if params:
        query_items = {k: str(v) for k, v in params.items() if v is not None and str(v) != ""}
        if query_items:
            full_url = f"{url}?{urllib.parse.urlencode(query_items)}"

    # The key goes only in the Authorization header, never in the URL or error messages.
    headers = {
        "Authorization": f"Bearer {key}",
        "Accept": "application/json",
        "User-Agent": "x-digest",
    }

    for attempt in range(TWITTERAPIS_MAX_RETRIES + 1):
        request = urllib.request.Request(full_url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(request, timeout=TWITTERAPIS_TIMEOUT_SECONDS) as resp:
                data = json.load(resp)
        except urllib.error.HTTPError as e:
            body = _read_http_error_json(e)
            detail = body.get("message") or body.get("error") or e.reason or f"HTTP {e.code}"
            if e.code == 401:
                raise TwitterAPIsError(
                    f"TwitterAPIs authentication failed (HTTP 401): {detail}",
                    status_code=401,
                    fatal=True,
                ) from e
            # After 60 unpaid 402s in a minute, TwitterAPIs answers 429 with top_up_url.
            if e.code == 402 or (e.code == 429 and body.get("top_up_url")):
                top_up = body.get("top_up_url") or TWITTERAPIS_TOP_UP_URL
                raise TwitterAPIsError(
                    f"TwitterAPIs out of credits (HTTP {e.code}): {detail}. Top up at {top_up}",
                    status_code=e.code,
                    fatal=True,
                ) from e
            if e.code in (400, 403, 404):
                raise TwitterAPIsError(
                    f"HTTP {e.code}: {detail}",
                    status_code=e.code,
                    fatal=False,
                ) from e
            if (e.code == 429 or 500 <= e.code < 600) and attempt < TWITTERAPIS_MAX_RETRIES:
                wait = _retry_wait_seconds(e, body, attempt)
                print(
                    f"Warning: TwitterAPIs HTTP {e.code} ({attempt + 1}/{TWITTERAPIS_MAX_RETRIES + 1}); "
                    f"retrying in {wait:.1f}s..."
                )
                time.sleep(wait)
                continue
            raise TwitterAPIsError(
                f"HTTP {e.code}: {detail}",
                status_code=e.code,
                fatal=False,
            ) from e
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            if attempt < TWITTERAPIS_MAX_RETRIES:
                wait = min(TWITTERAPIS_RETRY_BASE_DELAY * (2**attempt), TWITTERAPIS_MAX_RETRY_WAIT)
                print(
                    f"Warning: TwitterAPIs network error ({attempt + 1}/{TWITTERAPIS_MAX_RETRIES + 1}); "
                    f"retrying in {wait:.1f}s: {e}"
                )
                time.sleep(wait)
                continue
            raise TwitterAPIsError(f"Network error: {e}", status_code=None, fatal=False) from e
        except ValueError as e:
            raise TwitterAPIsError(f"Invalid JSON response: {e}", status_code=None, fatal=False) from e

        if not isinstance(data, dict):
            raise TwitterAPIsError("Unexpected non-object JSON response from TwitterAPIs")
        return data

    raise TwitterAPIsError("TwitterAPIs request failed after retries")


def _page_reached_window_start(
    tweets: list[dict], window_start: datetime | None, page_index: int
) -> bool:
    """True when this timeline page has crossed older than window_start.

    On page 0, index 0 may be a pinned tweet out of chronological order, so skip
    index 0 when checking dates if there are other dated items on the page.
    """
    if window_start is None:
        return False
    window_start_utc = window_start.astimezone(timezone.utc)
    dated = []
    for idx, item in enumerate(tweets):
        if not isinstance(item, dict):
            continue
        dt = parse_post_date(
            item.get("created_at")
            or item.get("createdAt")
            or item.get("date")
            or item.get("timestamp")
        )
        if dt is not None:
            dated.append((idx, dt.astimezone(timezone.utc)))
    if not dated:
        return False
    check_dts = [dt for _, dt in (dated[1:] if page_index == 0 and len(dated) > 1 and dated[0][0] == 0 else dated)]
    return any(dt < window_start_utc for dt in check_dts)


def fetch_handle_tweets(
    handle: str,
    window_start: datetime | None,
    max_pages: int,
    api_key: str | None = None,
) -> tuple[list[dict], bool, int]:
    """Page through one user's public timeline until window_start or exhaustion.

    Returns (tweets, truncated, calls_made).
    """
    collected: list[dict] = []
    cursor = ""
    seen_cursors: set[str] = set()
    calls_made = 0
    truncated = False

    for page_index in range(max_pages):
        params = {"username": handle}
        if cursor:
            params["cursor"] = cursor
        data = _twitterapis_get(TWITTERAPIS_USER_TWEETS_URL, params=params, api_key=api_key)
        calls_made += 1

        page_tweets = data.get("tweets")
        if not isinstance(page_tweets, list) or not page_tweets:
            break
        collected.extend(page_tweets)

        if _page_reached_window_start(page_tweets, window_start, page_index):
            break

        next_cursor = data.get("next_cursor")
        has_more = data.get("has_more")
        if has_more is False or not next_cursor or next_cursor in seen_cursors:
            break

        if page_index == max_pages - 1:
            truncated = True
            break

        seen_cursors.add(next_cursor)
        cursor = next_cursor

    return collected, truncated, calls_made


def fetch_twitterapis_posts(
    handles: list[str],
    window_start: datetime | None,
    window_end: datetime | None,
    max_pages: int,
    api_key: str | None = None,
) -> tuple[list[dict], list[str], str | None]:
    """Fetch timeline posts for all monitored handles from TwitterAPIs.com.

    Returns (raw_posts, warnings, partial_message). Fatal auth/credit errors
    propagate immediately. Per-handle 400/403/404 errors warn without blocking
    the scan window; transient per-handle failures return partial_message so
    collected posts still go out while the scan window holds for the next run.
    """
    if window_start is not None and window_end is not None:
        print(
            f"Fetching timelines for {len(handles)} handle(s) from TwitterAPIs.com "
            f"({window_start.astimezone(timezone.utc):%Y-%m-%d %H:%M:%S} UTC through "
            f"{window_end.astimezone(timezone.utc):%Y-%m-%d %H:%M:%S} UTC, "
            f"max_pages={max_pages})..."
        )
    else:
        print(
            f"Fetching timelines for {len(handles)} handle(s) from TwitterAPIs.com "
            f"(max_pages={max_pages})..."
        )

    raw_posts: list[dict] = []
    permanent_failures: list[tuple[str, str]] = []
    transient_failures: list[tuple[str, str]] = []
    truncated_handles: list[str] = []
    succeeded_handles = 0
    total_calls = 0

    for handle in handles:
        try:
            tweets, truncated, calls = fetch_handle_tweets(
                handle, window_start, max_pages, api_key=api_key
            )
        except TwitterAPIsError as e:
            if e.fatal:
                raise
            if e.status_code in (400, 403, 404):
                print(f"Warning: Skipped @{handle}: {e}")
                permanent_failures.append((handle, str(e)))
            else:
                print(f"Warning: Transient failure reading @{handle}: {e}")
                transient_failures.append((handle, str(e)))
            continue

        succeeded_handles += 1
        total_calls += calls
        raw_posts.extend(tweets)
        if truncated:
            truncated_handles.append(handle)

    print(
        f"Fetched {len(raw_posts)} raw item(s) across {succeeded_handles}/{len(handles)} "
        f"handle(s) in {total_calls} API call(s)."
    )

    if succeeded_handles == 0:
        all_errors = transient_failures + permanent_failures
        summary = "; ".join(f"@{h}: {err}" for h, err in all_errors[:3])
        raise TwitterAPIsError(f"Could not read any monitored handle ({summary})")

    fetch_warnings: list[str] = []
    for handle, err in permanent_failures:
        fetch_warnings.append(
            f"Skipped @{handle} ({err}). Check whether the account is protected, renamed, or suspended."
        )
    if truncated_handles:
        handle_list = ", ".join(f"@{h}" for h in truncated_handles)
        fetch_warnings.append(
            f"Reached the {max_pages}-page cap for {handle_list}; some older posts in the window may be missing."
        )

    partial_message = None
    if transient_failures:
        partial_message = "; ".join(f"@{h} ({err})" for h, err in transient_failures)

    return raw_posts, fetch_warnings, partial_message


def load_input_file(filepath: str | Path) -> list:
    """Load saved raw tweet items from a local JSON file (list or {tweets: [...]})."""
    print(f"Loading raw items from file: {filepath}")
    data = json.loads(Path(filepath).read_text(encoding="utf-8"))
    if isinstance(data, list):
        return data
    if isinstance(data, dict) and isinstance(data.get("tweets"), list):
        return data["tweets"]
    raise ValueError(f"Input file must contain a JSON list or an object with a 'tweets' list: {filepath}")


def save_raw_items(filepath: str | Path, raw_items: list):
    target = Path(filepath)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(raw_items, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"Saved {len(raw_items)} raw item(s) to {target}")


_URL_RE = re.compile(r"https?://\S+")
# Emoji sequences are symbols (So) glued together by skin-tone modifiers,
# variation selectors, keycaps and zero-width joiners (Sk/Mn/Me/Cf).
_EMOJI_CATEGORIES = {"So", "Sk", "Mn", "Me", "Cf"}


def _cp1252_char(b: int) -> str:
    # 5 bytes are undefined in cp1252; mis-decoders pass them through as U+0080-U+009F.
    try:
        return bytes([b]).decode("cp1252")
    except UnicodeDecodeError:
        return chr(b)


_CONT = "[" + re.escape("".join(_cp1252_char(b) for b in range(0x80, 0xC0))) + "]"
# A UTF-8 multibyte sequence that was decoded as cp1252, e.g. "’" shown as "â€™".
# Leads are narrowed so clean text like "Strauß’" or "CAFÉ…" is left alone.
# shortcut: repairs only Latin-1 (Â/Ã), punctuation (â) and emoji (ð); widen if
# mangled Cyrillic, Greek or CJK shows up in a digest.
_MOJIBAKE_RE = re.compile(f"[ÂÃ]{_CONT}|â{_CONT}{{2}}|ð{_CONT}{{3}}")


def _fix_one(match: re.Match) -> str:
    raw = bytes(ord(c) if ord(c) < 0x100 else c.encode("cp1252")[0] for c in match.group())
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return match.group()


def fix_mojibake(text: str) -> str:
    """Undo UTF-8 text that was decoded as cp1252 somewhere upstream."""
    return _MOJIBAKE_RE.sub(_fix_one, text)


def is_emoji_only(text: str) -> bool:
    """True when the text, ignoring URLs and whitespace, is nothing but emoji -
    a forward with no commentary of its own."""
    chars = [c for c in _URL_RE.sub("", text) if not c.isspace()]
    return any(unicodedata.category(c) == "So" for c in chars) and all(
        unicodedata.category(c) in _EMOJI_CATEGORIES for c in chars
    )


def one_line(text: str) -> str:
    """Text on one line, cut to SNIPPET_CHARS, for the "More posts" list."""
    flat = " ".join(text.split())
    return flat if len(flat) <= SNIPPET_CHARS else flat[: SNIPPET_CHARS - 1].rstrip() + "…"


def _first_present(mapping: dict, *keys):
    """Return the first key in mapping whose value is not None."""
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return None


def parse_post_items(
    raw_items: list,
    seen_ids: set,
    allowed_handles: set[str] | None = None,
    window_start: datetime | None = None,
    window_end: datetime | None = None,
    excluded_keywords: dict | None = None,
):
    """Parse scraped tweet items into normalized posts.

    Returns (new_posts, stats). stats counts dropped items by reason so the
    email can surface upstream output-shape drift instead of hiding it in logs.
    """
    new_posts = []
    stats = {
        "retweet": 0,
        "reply": 0,
        "unmonitored": 0,
        "bad_timestamp": 0,
        "outside_window": 0,
        "emoji_only": 0,
        "excluded_keyword": 0,
        "no_view_count": 0,
    }

    for item in raw_items:
        if not isinstance(item, dict):
            continue
        pid = str(
            item.get("id")
            or item.get("id_str")
            or item.get("tweet_id")
            or item.get("conversation_id")
            or ""
        )
        if not pid or pid in seen_ids:
            continue

        # /twitter/user/tweets returns an account's full timeline including retweets and
        # replies; drop them client-side before author/window checks.
        if item.get("is_retweet") or item.get("isRetweet") or item.get("retweeted_tweet"):
            stats["retweet"] += 1
            continue
        if item.get("is_reply") or item.get("isReply") or item.get("in_reply_to_status_id"):
            stats["reply"] += 1
            continue

        author_data = item.get("author")
        author_fields = author_data if isinstance(author_data, dict) else {}
        user_data = item.get("user")
        user_fields = user_data if isinstance(user_data, dict) else {}
        author = (
            author_fields.get("userName")
            or author_fields.get("username")
            or (author_data if isinstance(author_data, str) else None)
            or user_fields.get("screen_name")
            or item.get("user_screen_name")
            or item.get("username")
            or "User"
        )
        # X sends text HTML-escaped ("&amp;"); unescape once so autoescape doesn't double it.
        text = html.unescape(
            fix_mojibake((item.get("text") or item.get("full_text") or "").strip())
        )

        if allowed_handles is not None and author.lower() not in allowed_handles:
            stats["unmonitored"] += 1
            print(f"Ignored item from unmonitored author @{author} (ID: {pid})")
            continue
        keyword_re = (excluded_keywords or {}).get(author.lower())
        if keyword_re and keyword_re.search(text):
            stats["excluded_keyword"] += 1
            print(f"Ignored item from @{author} with an excluded keyword (ID: {pid})")
            continue
        if is_emoji_only(text):
            stats["emoji_only"] += 1
            print(f"Ignored emoji-only item (ID: {pid})")
            continue

        url = item.get("url") or item.get("tweet_url") or f"https://x.com/{author}/status/{pid}"

        entities = item.get("entities")
        entity_urls = entities.get("urls", []) if isinstance(entities, dict) else []
        urls = entity_urls or item.get("urls", [])
        extracted_links = []
        for u in urls:
            if isinstance(u, dict):
                extracted_links.append(u.get("expanded_url") or u.get("url"))
            elif isinstance(u, str):
                extracted_links.append(u)

        valid_links = [l for l in extracted_links if l]

        created_at = parse_post_date(
            item.get("createdAt")
            or item.get("created_at")
            or item.get("date")
            or item.get("timestamp")
        )
        if window_start is not None and window_end is not None:
            if created_at is None:
                stats["bad_timestamp"] += 1
                print(f"Ignored item with missing or invalid timestamp (ID: {pid})")
                continue
            if not window_start <= created_at.astimezone(timezone.utc) < window_end:
                stats["outside_window"] += 1
                print(f"Ignored item outside the UTC digest window (ID: {pid})")
                continue

        quoted_data = (
            item.get("quoted_tweet")
            or item.get("quotedTweet")
            or item.get("quoted_status")
        )
        quoted = None
        if isinstance(quoted_data, dict):
            quoted_author = quoted_data.get("author")
            quoted_author = quoted_author if isinstance(quoted_author, dict) else {}
            quoted_text = html.unescape(
                fix_mojibake((quoted_data.get("text") or quoted_data.get("full_text") or "").strip())
            )
            quoted = {
                "author": quoted_author.get("username") or quoted_author.get("userName") or "",
                "text": quoted_text,
                "snippet": one_line(quoted_text),
            }
        is_quote = bool(
            item.get("is_quote") or item.get("isQuoteStatus") or item.get("isQuote")
        ) or quoted is not None

        # Likes per view when views are available; fall back to likes when a read
        # omits view_count (documented as normal on the first page of /user/tweets).
        views = _first_present(item, "view_count", "viewCount", "views")
        likes_raw = _first_present(item, "favorite_count", "likeCount", "likes")
        try:
            likes = float(likes_raw or 0)
        except (TypeError, ValueError):
            likes = 0.0
        if views is None:
            stats["no_view_count"] += 1
        try:
            like_rate = likes / float(views) if views else 0.0
        except (TypeError, ValueError, ZeroDivisionError):
            like_rate = 0.0

        new_posts.append({
            "id": pid,
            "author": author,
            "text": text,
            "url": url,
            "links": list(dict.fromkeys(valid_links)),
            "created_at": created_at,
            "time_str": format_post_time(created_at),
            "quoted": quoted,
            "short_quote": is_quote and len(_URL_RE.sub("", text).strip()) < SHORT_QUOTE_CHARS,
            "has_views": views is not None,
            "likes": likes,
            "like_rate": like_rate,
            "snippet": one_line(text),
        })
        seen_ids.add(pid)

    return new_posts, stats


def drift_warnings(stats: dict, report_missing_views: bool = False) -> list[str]:
    """Warnings for stats that usually mean the API output shape changed.

    Retweet, reply, outside-window, emoji-only, and keyword drops are normal and
    stay in logs. Missing view counts are normal on page 1 of /user/tweets, so
    they only warn when report_missing_views is set.
    """
    warnings = []
    if stats.get("unmonitored"):
        warnings.append(
            f"{stats['unmonitored']} scraped item(s) were dropped because the author "
            "was missing or not in handles.txt - the scraper output shape may have changed."
        )
    if stats.get("bad_timestamp"):
        warnings.append(
            f"{stats['bad_timestamp']} scraped item(s) were dropped due to a missing "
            "or unparseable timestamp - the scraper output shape may have changed."
        )
    if report_missing_views and stats.get("no_view_count"):
        warnings.append(
            f"{stats['no_view_count']} post(s) had no view count, so they rank by likes "
            "instead of likes per view."
        )
    return warnings


def group_posts_by_author(posts: list) -> list:
    """Group posts by author. Author order is random on every run; posts inside
    a group are oldest first."""
    groups: dict[str, list] = {}
    for post in posts:
        groups.setdefault(post["author"].lower(), []).append(post)

    author_groups = list(groups.values())
    random.shuffle(author_groups)

    result = []
    for group in author_groups:
        group.sort(key=lambda p: p.get("created_at") or _MIN_DT)
        author = group[0]["author"]
        result.append({
            "author": author,
            "profile_url": f"https://x.com/{author}",
            "posts": group,
        })
    return result


def pick_top_posts(posts: list) -> tuple[list, list]:
    """Split posts into (top picks, the rest). Each author keeps their
    TOP_POSTS_PER_AUTHOR best posts, ranked by model relevance when scored,
    then likes per view (falling back to likes if view counts are missing for
    the group). Short quote posts and posts scored below MIN_RELEVANCE never
    make top picks. The rest is sorted by author, then time."""
    by_author: dict[str, list] = {}
    for post in posts:
        if not post.get("short_quote") and (post.get("relevance") or MIN_RELEVANCE) >= MIN_RELEVANCE:
            by_author.setdefault(post["author"].lower(), []).append(post)

    top_ids = set()
    for group in by_author.values():
        if all(p.get("has_views", True) for p in group):
            group.sort(
                key=lambda p: (
                    p.get("relevance") or MIN_RELEVANCE,
                    p.get("like_rate") or 0.0,
                    p.get("likes") or 0.0,
                ),
                reverse=True,
            )
        else:
            group.sort(
                key=lambda p: (
                    p.get("relevance") or MIN_RELEVANCE,
                    p.get("likes") or 0.0,
                ),
                reverse=True,
            )
        top_ids.update(p["id"] for p in group[:TOP_POSTS_PER_AUTHOR])

    top = [p for p in posts if p["id"] in top_ids]
    rest = sorted(
        (p for p in posts if p["id"] not in top_ids),
        key=lambda p: (p["author"].lower(), p.get("created_at") or _MIN_DT),
    )
    return top, rest


def _gemini_request(prompt: str) -> str:
    """Send one prompt to GEMINI_MODEL and return the JSON reply text."""
    body = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0,
            "responseMimeType": "application/json",
            "responseSchema": {
                "type": "ARRAY",
                "items": {
                    "type": "OBJECT",
                    "properties": {
                        "index": {"type": "INTEGER"},
                        "score": {"type": "INTEGER"},
                    },
                    "required": ["index", "score"],
                },
            },
        },
    }
    # The key goes in a header, not the URL, so it never appears in an error message.
    request = urllib.request.Request(
        GEMINI_URL.format(model=GEMINI_MODEL),
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", "x-goog-api-key": GEMINI_API_KEY},
    )
    with urllib.request.urlopen(request, timeout=GEMINI_TIMEOUT_SECONDS) as response:
        reply = json.load(response)
    parts = reply["candidates"][0]["content"]["parts"]
    return "".join(p.get("text", "") for p in parts if not p.get("thought"))


def _score_batch(batch: list, interests: str) -> dict[int, int]:
    """Score one batch. Returns {position: 1-5} for the positions the model answered."""
    entries = []
    for index, post in enumerate(batch):
        entry = {"index": index, "author": post["author"], "text": post["text"][:GEMINI_POST_CHARS]}
        if post.get("quoted"):
            entry["quoted"] = post["quoted"]["text"][:GEMINI_POST_CHARS]
        entries.append(entry)
    prompt = (
        "Score how well each X post matches the reader's interests, from 1 "
        "(unrelated) to 5 (squarely on one of them). A post's 'quoted' field is "
        "the post it quotes. Return one entry per post, using its index.\n\n"
        f"Reader's interests:\n{interests}\n\n"
        f"Posts (JSON):\n{json.dumps(entries, ensure_ascii=False)}"
    )
    scores = {}
    for entry in json.loads(_gemini_request(prompt)):
        if not isinstance(entry, dict):
            continue
        index, score = entry.get("index"), entry.get("score")
        if isinstance(index, int) and isinstance(score, int) \
                and 0 <= index < len(batch) and 1 <= score <= 5:
            scores[index] = score
    return scores


def score_posts(posts: list) -> str | None:
    """Set post["relevance"] (1-5) with Gemini against INTERESTS_FILE.

    Off without GEMINI_API_KEY. Short quote posts are skipped: they never make
    top picks. Returns a warning when any post goes unscored: the first failed
    request stops scoring, and unscored posts rank by likes per view, so a
    model outage never drops a post.
    """
    posts = [p for p in posts if not p.get("short_quote")]
    if not GEMINI_API_KEY or not posts:
        return None
    try:
        lines = Path(INTERESTS_FILE).read_text(encoding="utf-8").splitlines()
    except OSError as e:
        return f"Relevance ranking is off: cannot read {INTERESTS_FILE} ({e})."
    interests = "\n".join(
        line.strip() for line in lines if line.strip() and not line.strip().startswith("#")
    )
    if not interests:
        return f"Relevance ranking is off: {INTERESTS_FILE} has no interests in it."

    scored = 0
    error = ""
    try:
        for start in range(0, len(posts), GEMINI_BATCH_SIZE):
            batch = posts[start : start + GEMINI_BATCH_SIZE]
            scores = _score_batch(batch, interests)
            for index, post in enumerate(batch):
                # A 1-item request for any post the batch reply missed.
                score = scores.get(index) or _score_batch([post], interests).get(0)
                if score:
                    post["relevance"] = score
                    scored += 1
    except Exception as e:
        error = f" ({type(e).__name__}: {e})"
    if scored < len(posts):
        return (
            f"Relevance scores are missing for {len(posts) - scored} of {len(posts)} "
            f"posts{error}; those posts are ranked by likes per view."
        )
    return None


def fetch_twitterapis_usage(api_key: str | None = None) -> tuple[dict | None, list[str]]:
    """Return (usage, warnings) from TwitterAPIs.com's free /account/me endpoint."""
    key = api_key if api_key is not None else (os.environ.get("TWITTERAPIS_KEY") or TWITTERAPIS_KEY)
    if not key:
        return None, []
    try:
        data = _twitterapis_get(TWITTERAPIS_ACCOUNT_URL, api_key=key)
        remaining = float(data.get("credits_remaining") or 0.0)
        used = float(data.get("credits_used") or 0.0)
    except Exception as e:
        return None, [f"TwitterAPIs balance data is unavailable: {e}"]

    total = remaining + used
    remaining_pct = (remaining / total * 100.0) if total > 0 else 0.0

    usage_warnings: list[str] = []
    if remaining < LOW_BALANCE_WARNING_USD:
        bar_color = "#f4212e"
        usage_warnings.append(
            f"TwitterAPIs credit balance is low (${remaining:.2f} remaining). "
            f"Top up at {TWITTERAPIS_TOP_UP_URL}."
        )
    elif remaining < 1.0:
        bar_color = "#e65100"
    else:
        bar_color = "#1d9bf0"

    return {
        "remaining_usd": remaining,
        "used_usd": used,
        "total_usd": total,
        # Clamp the bar so it never overflows its container.
        "bar_pct": min(max(remaining_pct, 0.0), 100.0),
        "bar_color": bar_color,
    }, usage_warnings


def render_html_template(
    posts: list,
    today_str: str,
    author_groups: list,
    scrape_error: str | None = None,
    warnings: list[str] | None = None,
    usage: dict | None = None,
    started_str: str | None = None,
    completed_str: str | None = None,
    window_str: str | None = None,
    more_posts: list | None = None,
) -> str:
    template_file = Path(TEMPLATE_PATH)
    if not template_file.exists():
        raise FileNotFoundError(f"Jinja2 template not found: {TEMPLATE_PATH}")

    env = Environment(
        loader=FileSystemLoader(template_file.parent),
        autoescape=select_autoescape(["html", "xml"]),
    )
    template = env.get_template(template_file.name)
    return template.render(
        posts=posts,
        today_str=today_str,
        today_display=format_digest_date(today_str),
        author_groups=author_groups,
        scrape_error=scrape_error,
        warnings=warnings or [],
        usage=usage,
        started_str=started_str,
        completed_str=completed_str,
        window_str=window_str,
        more_posts=more_posts or [],
    )


def build_plain_digest(
    posts: list,
    today_str: str,
    author_groups: list,
    scrape_error: str | None = None,
    warnings: list[str] | None = None,
    usage: dict | None = None,
    started_str: str | None = None,
    completed_str: str | None = None,
    window_str: str | None = None,
    more_posts: list | None = None,
) -> str:
    lines = ["X Daily Digest", format_digest_date(today_str), ""]

    if started_str:
        lines.append(f"Started: {started_str}")
    if completed_str:
        lines.append(f"Completed: {completed_str}")
    if window_str:
        lines.append(f"Posts scanned: {window_str}")
    if started_str or completed_str or window_str:
        lines.append("")

    if scrape_error:
        lines += ["SCRAPER ERROR", scrape_error, ""]

    if warnings:
        lines.append("WARNINGS" if len(warnings) > 1 else "WARNING")
        lines += warnings
        lines.append("")

    if posts:
        for group in author_groups:
            lines.append(f"-- @{group['author']} --")
            for post in group["posts"]:
                lines.append(f"  {post['text']}")
                quoted = post.get("quoted")
                if quoted:
                    by = f"@{quoted['author']}: " if quoted["author"] else ""
                    lines.append(f"  > {by}{quoted['text']}")
                if post["time_str"]:
                    lines.append(f"  {post['time_str']}")
                if post["links"]:
                    lines.append("  Links:")
                    lines += [f"    - {link}" for link in post["links"]]
                lines.append(f"  {post['url']}")
                lines.append("")
        if more_posts:
            lines.append(f"-- More posts ({len(more_posts)}) --")
            for post in more_posts:
                line = f"  @{post['author']}: {post.get('snippet') or post['text']}"
                quoted = post.get("quoted")
                if quoted:
                    who = f"@{quoted['author']}" if quoted["author"] else "a post"
                    line += f" (quoting {who}: {quoted['snippet']})"
                lines.append(line)
                lines.append(f"  {post['url']}")
            lines.append("")
    elif not scrape_error:
        lines += [
            "No new posts from the monitored X accounts in the scanned window.",
            "",
        ]

    if usage:
        lines += [
            f"TwitterAPIs credits: ${usage['remaining_usd']:.2f} remaining "
            f"(${usage['used_usd']:.2f} used)",
            "",
        ]

    return "\n".join(lines)


def subject_line(
    posts: list, scrape_error: str | None, window_label: str, scrape_empty: bool = False
) -> str:
    if scrape_error:
        return f"X Digest - Scraper Error ({window_label})"
    if scrape_empty:
        return f"X Digest - Scraper Returned Nothing ({window_label})"
    if not posts:
        return f"X Digest - No New Posts ({window_label})"
    count = len(posts)
    return f"X Digest - {count} New Post{'s' if count != 1 else ''} ({window_label})"


def send_email(
    posts: list,
    today_str: str | None = None,
    subject_label: str | None = None,
    window_str: str | None = None,
    scrape_error: str | None = None,
    warnings: list[str] | None = None,
    usage: dict | None = None,
    job_start: datetime | None = None,
    scrape_empty: bool = False,
) -> bool:
    """Send the digest. Returns True only when Gmail accepted the message.

    today_str is the digest date shown in the header (defaults to the send
    date), subject_label is the interval or date in the subject line,
    window_str is the human "Posts scanned" interval, and scrape_empty marks
    a scrape that returned zero items.
    """
    if not today_str:
        today_str = datetime.now(display_timezone()).strftime("%Y-%m-%d")
    if not subject_label:
        subject_label = today_str
    top_posts, more_posts = pick_top_posts(posts)
    author_groups = group_posts_by_author(top_posts)
    completed_at = datetime.now(display_timezone())
    started_str = format_job_time(job_start) if job_start else None
    completed_str = format_job_time(completed_at)

    try:
        msg = EmailMessage()
        msg["Subject"] = subject_line(posts, scrape_error, subject_label, scrape_empty)
        msg["From"] = GMAIL_USER
        msg["To"] = RECIPIENT_EMAIL

        # Plain text first; the HTML alternative is the preferred part.
        msg.set_content(
            build_plain_digest(
                posts,
                today_str,
                author_groups,
                scrape_error,
                warnings,
                usage,
                started_str,
                completed_str,
                window_str,
                more_posts,
            )
        )
        msg.add_alternative(
            render_html_template(
                posts,
                today_str,
                author_groups,
                scrape_error,
                warnings,
                usage,
                started_str,
                completed_str,
                window_str,
                more_posts,
            ),
            subtype="html",
        )
    except Exception as e:
        print(f"Error: Failed to build digest email: {e}")
        return False

    for attempt in range(1, SMTP_MAX_ATTEMPTS + 1):
        try:
            with smtplib.SMTP("smtp.gmail.com", 587, timeout=SMTP_TIMEOUT_SECONDS) as server:
                server.starttls()
                server.login(GMAIL_USER, GMAIL_APP_PASS)
                server.send_message(msg)
            print(f"Email sent: {msg['Subject']}")
            return True
        except smtplib.SMTPAuthenticationError as e:
            print(f"Error: Gmail authentication failed: {e}")
            return False
        except (smtplib.SMTPException, OSError) as e:
            if attempt >= SMTP_MAX_ATTEMPTS:
                print(f"Error: Failed to send digest email after {attempt} attempts: {e}")
                return False
            delay = SMTP_RETRY_BASE_DELAY * (2 ** (attempt - 1))
            print(
                f"Warning: Email attempt {attempt}/{SMTP_MAX_ATTEMPTS} failed; "
                f"retrying in {delay:.1f}s. Error: {e}"
            )
            time.sleep(delay)
        except Exception as e:
            print(f"Error: Failed to send digest email: {e}")
            return False

    return False


def main():
    job_start = datetime.now(display_timezone())
    parser = argparse.ArgumentParser(description="Send X Digest Email")
    parser.add_argument(
        "--input-file",
        dest="input_file",
        help="Path to a JSON file of saved raw tweets (skips calling TwitterAPIs.com)",
        default=None,
    )
    parser.add_argument(
        "--save-raw",
        dest="save_raw",
        help="Optional path to save fetched raw tweets as JSON for later replay",
        default=None,
    )
    parser.add_argument(
        "--window-date",
        dest="window_date",
        help="UTC day (YYYY-MM-DD) to keep posts from, instead of the sliding "
        "window since the last run. With --input-file and no --window-date, "
        "window filtering is skipped entirely (de-duplication still applies).",
        default=None,
    )
    args = parser.parse_args()

    validate_environment(require_scraper=not args.input_file)
    job_start_utc = job_start.astimezone(timezone.utc)

    # Run mode: "sliding" scans since the last run (the normal cron path),
    # "pinned" filters to one explicit UTC day, "replay" reuses a saved JSON file
    # with no window filter. Only sliding runs advance the stored scan metadata.
    if args.window_date:
        mode = "pinned"
        try:
            window_start = datetime.strptime(args.window_date, "%Y-%m-%d").replace(
                tzinfo=timezone.utc
            )
        except ValueError:
            parser.error(f"--window-date must be YYYY-MM-DD, got {args.window_date!r}")
        window_end = window_start + timedelta(days=1)
    elif args.input_file:
        mode = "replay"
        window_start = window_end = None
    else:
        mode = "sliding"
        window_start = window_end = None  # resolved after the state load

    warnings: list[str] = []

    # 1. State store. Fail fast on read errors: scraping without dedup state
    # burns credits, risks duplicate emails, and a later save would overwrite
    # the remembered IDs with a partial list.
    try:
        state_store = create_state_store()
        raw_state = state_store.load()
        stored_seen_ids = extract_seen_ids(raw_state)
        run_metadata = extract_run_metadata(raw_state) if mode == "sliding" else None
    except Exception as e:
        error = f"State store unavailable: {type(e).__name__}: {e}"
        print(f"Error: {error}")
        usage, usage_warnings = fetch_twitterapis_usage()
        warnings.extend(usage_warnings)
        send_email(
            [],
            scrape_error=error,
            warnings=warnings,
            usage=usage,
            job_start=job_start,
        )
        sys.exit(1)

    seen_ids = set(stored_seen_ids)

    if mode == "sliding":
        window_start, window_end, first_run = resolve_scan_window(
            run_metadata, job_start_utc
        )
        if first_run:
            warnings.append(
                "First run (no previous scan metadata): scanned the last "
                f"{int(FIRST_RUN_LOOKBACK.total_seconds() // 3600)} hours."
            )

    # Labels for the subject line and the "Posts scanned" display.
    if mode == "sliding":
        digest_date_str = window_end.astimezone(timezone.utc).strftime("%Y-%m-%d")
        subject_label = format_subject_window(window_start, window_end)
        window_str = format_window_range(window_start, window_end)
    elif mode == "pinned":
        digest_date_str = window_start.strftime("%Y-%m-%d")
        subject_label = digest_date_str
        window_str = f"{format_digest_date(digest_date_str)} (full UTC day)"
    else:  # replay
        digest_date_str = previous_utc_day()[0].strftime("%Y-%m-%d")
        subject_label = "replay"
        window_str = "No window filter (replayed file)"

    # 2. Fetch timelines (or load saved JSON), then Parse & Filter.
    # A failure here still produces an email that carries the error banner.
    new_posts = []
    scrape_error = None
    scrape_empty = False
    scrape_partial = None  # failed handles when transient errors skip some accounts
    hold_note = (
        " The scan window was not moved forward, so the next run scans this interval again."
        if mode == "sliding"
        else ""
    )
    try:
        handles, excluded_keywords = load_handles(HANDLES_FILE)
        allowed_handles = {handle.lower() for handle in handles}
        if window_start is not None and window_end is not None:
            window_hours = (window_end - window_start).total_seconds() / 3600.0
        else:
            window_hours = 24.0
        max_pages = max_pages_per_handle(window_hours)

        if args.input_file:
            raw_posts = load_input_file(args.input_file)
            fetch_warnings = []
        else:
            raw_posts, fetch_warnings, scrape_partial = fetch_twitterapis_posts(
                handles, window_start, window_end, max_pages
            )
            if args.save_raw:
                save_raw_items(args.save_raw, raw_posts)

        warnings.extend(fetch_warnings)
        # /twitter/user/tweets returns recent history even on quiet windows, so
        # zero raw items across all handles signals a real upstream problem.
        scrape_empty = not raw_posts
        if scrape_partial:
            warnings.append(
                "The scraper could not read every account, so posts may be missing. "
                f"Failed handles: {scrape_partial}{hold_note}"
            )
        elif scrape_empty:
            warnings.append(
                "The scraper returned no items at all across the monitored accounts."
                f"{hold_note}"
            )
        new_posts, parse_stats = parse_post_items(
            raw_posts,
            seen_ids,
            allowed_handles=allowed_handles,
            window_start=window_start,
            window_end=window_end,
            excluded_keywords=excluded_keywords,
        )
        warnings.extend(drift_warnings(parse_stats))
        if parse_stats["excluded_keyword"]:
            # Shown beside the scan window so an over-broad rule gets noticed.
            window_str += f", {parse_stats['excluded_keyword']} hidden by keyword rules"
    except Exception as e:
        scrape_error = f"{type(e).__name__}: {e}"
        print(f"Error: Scrape or fetch failed: {scrape_error}")

    # 3. Optional relevance scores for ranking. A failure only adds a warning.
    relevance_warning = score_posts(new_posts)
    if relevance_warning:
        print(f"Warning: {relevance_warning}")
        warnings.append(relevance_warning)

    # 4. Account balance for the email footer (free /account/me call).
    usage, usage_warnings = fetch_twitterapis_usage()
    for usage_warning in usage_warnings:
        print(f"Warning: {usage_warning}")
        warnings.append(usage_warning)

    # 5. Deliver & Persist. The digest is sent on every run, even with no posts,
    # so the credit balance footer stays visible.
    sent = send_email(
        new_posts,
        today_str=digest_date_str,
        subject_label=subject_label,
        window_str=window_str,
        scrape_error=scrape_error,
        warnings=warnings,
        usage=usage,
        job_start=job_start,
        scrape_empty=scrape_empty,
    )

    # Persist. Seen IDs advance only when there are new posts; the scan-window
    # metadata advances on every clean sliding run - including zero-post runs -
    # or the same interval would be re-scanned forever. Failed sends, scrape
    # errors, and empty or partial scrapes do not advance it, so that interval is
    # re-scanned next run (after an outage, the fixed run backfills it).
    save_failed = False
    if sent:
        try:
            next_state = dict(raw_state) if isinstance(raw_state, dict) else {}
            state_changed = False
            if new_posts:
                next_state["seen_post_ids"] = prune_seen_ids(
                    [*stored_seen_ids, *(post["id"] for post in new_posts)]
                )
                state_changed = True
            else:
                print("No new posts.")

            if mode == "sliding" and scrape_partial:
                print("Scan window not advanced: the scraper skipped some accounts.")
            elif mode == "sliding" and scrape_empty:
                print("Scan window not advanced: the scraper returned no items.")
            elif mode == "sliding" and not scrape_error:
                next_state["run_metadata"] = build_run_metadata(
                    window_start,
                    window_end,
                    job_start_utc,
                    datetime.now(timezone.utc),
                )
                state_changed = True

            if state_changed:
                state_store.save(next_state)
        except Exception as e:
            save_failed = True
            print(
                "Error: Digest was sent but saving state failed; the next run "
                f"may repeat posts or re-scan this window: {e}"
            )

    if not sent or scrape_error or save_failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
