# X-Digest

[![Tests](https://github.com/gsanders300/X-Digest/actions/workflows/tests.yml/badge.svg)](https://github.com/gsanders300/X-Digest/actions/workflows/tests.yml)
[![Latest release](https://img.shields.io/github/v/release/gsanders300/X-Digest)](https://github.com/gsanders300/X-Digest/releases/latest)
[![License: MIT](https://img.shields.io/github/license/gsanders300/X-Digest)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)](https://www.python.org/downloads/)
[![uv](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/uv/main/assets/badge/v0.json)](https://github.com/astral-sh/uv)

X-Digest sends one email with posts from a list of X accounts. The job collects posts
from a sliding window. The window starts where the previous run stopped and ends at the
start time of the current run. The job removes posts that it sent before. It groups the
new posts by author and sends the result through Gmail.

The email also shows your remaining TwitterAPIs.com credit balance when that data is
available.

This document uses ASD-STE100 Simplified Technical English.

## Highlights

- **Sliding scan window.** Each run scans the time since the previous run. A missed run
  loses no posts, and the scheduler can use any interval.
- **Direct timeline reads.** The program reads each account's public timeline through
  TwitterAPIs.com (`GET /twitter/user/tweets`), avoiding X search index gaps and search
  sampling limits. A per-handle page cap limits the cost of each run.
- **Safe state.** State lives in a local `state.json` file or on a dedicated `state`
  branch in GitHub Actions (no external database). If the program cannot read its state,
  it stops before calling TwitterAPIs.com. It saves post IDs only after Gmail accepts
  the email.
- **Visible failures.** Each run sends a digest, a no-posts notice, or an error report. A
  failed run exits with code 1, so the GitHub Actions run fails.
- **Tolerant parser.** The parser accepts many field names and timestamp formats. It
  counts the items that it removes and warns about format changes.
- **Top picks.** The email shows the best three posts of each author in full and lists the
  other posts on one line each. An optional Gemini step ranks posts by your interests.
- **Tests.** No-network unit tests run in GitHub Actions on Python 3.11 and 3.14.

## Current status

The program is a single Python script: `digest.py`. This single-file layout is final.

The program operates locally and in GitHub Actions. The GitHub Actions workflow does not
have a time schedule. To start it at fixed times, see [Run on a timer](#run-on-a-timer).
You can also start the workflow manually.

Each release has a version tag. A private repository can run a release of this code with
its own handle list. See [Keep your handle list private](#keep-your-handle-list-private).

TwitterAPIs.com charges $0.0008 for each timeline page read. Use `--save-raw` and
`--input-file` when you test changes.

## Quick start

These steps set up the job on your computer. To run the job only in GitHub Actions, do
steps 3, 4, and 6, and then go to [GitHub Actions](#github-actions).

### Requirements

You must have these items:

- [Git](https://git-scm.com/downloads)
- [uv](https://docs.astral.sh/uv/). When necessary, uv installs Python 3.11 or a later
  version automatically.
- A [TwitterAPIs.com](https://www.twitterapis.com/) account (pay-as-you-go; new accounts
  start with $0.50 of free credit, no card required)
- A Gmail account

The job reads each monitored account's timeline through `GET /twitter/user/tweets` on
[TwitterAPIs.com](https://www.twitterapis.com/). On 2026-12-26, each page read cost
$0.0008 (about 20 tweets per page) and the `/account/me` credit balance lookup was free.
For most accounts on an 8-hour schedule, one call per handle covers the window. Examine
the TwitterAPIs.com pricing page for current prices. The [page budget](#page-budget) sets
the maximum number of pages per handle for each run.

### Step 1: Install uv

On macOS or Linux:

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
```

On Windows (PowerShell):

```powershell
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
```

Open a new terminal after the installation. For other installation methods, see the
[uv installation guide](https://docs.astral.sh/uv/getting-started/installation/).

### Step 2: Get the code

```bash
git clone https://github.com/gsanders300/X-Digest.git
cd X-Digest
uv run digest.py --help
```

The last command shows the help text. It does not call TwitterAPIs.com or send an email.
On the first run, uv downloads Python and the dependencies.

Run all the commands in this document from the `X-Digest` folder. The program reads
`handles.txt` and local `state.json` from the current folder.

### Step 3: Get a TwitterAPIs.com API key

1. Sign up or sign in at [TwitterAPIs.com](https://www.twitterapis.com/).
2. Open the [Dashboard](https://www.twitterapis.com/dashboard).
3. Copy your API key (`TWITTERAPIS_KEY`).

### Step 4: Make a Gmail app password

The program sends the email through your Gmail account. For this, Gmail needs an app
password. An app password is not your Gmail account password.

1. Go to the [security settings](https://myaccount.google.com/security) of your Google
   account. Turn on **2-Step Verification**.
2. Go to the [App passwords](https://myaccount.google.com/apppasswords) page.
3. Make an app password. Give it a name, for example `X-Digest`.
4. Copy the 16-character password. Remove the spaces.

Google does not supply app passwords for some accounts. These include work and school
accounts, accounts with Advanced Protection, and accounts that use only security keys for
2-Step Verification.

### Step 5: Make the `.env` file

Make a file named `.env` in the `X-Digest` folder. Put your values in these lines:

```dotenv
TWITTERAPIS_KEY=your_twitterapis_key
GMAIL_USER=you@gmail.com
GMAIL_APP_PASS=your16characterapppassword
RECIPIENT_EMAIL=recipient@example.com
```

- `GMAIL_USER` is the Gmail address that owns the app password. The email comes from
  this address.
- `RECIPIENT_EMAIL` is the address that gets the digest. It can be the same address as
  `GMAIL_USER`.

Git ignores `.env` and `state.json`. Do not commit `.env`. For the optional settings, for
example the time zone, see [Environment variables](#environment-variables).

### Step 6: Select the X accounts

Open `handles.txt`. Replace the example handles with the X accounts that you want. Put
one handle on each line. For the full format, see [Handle file](#handle-file).

### Step 7: Do the first run

```bash
uv run --env-file .env digest.py
```

This command calls TwitterAPIs.com for each handle and sends one email to
`RECIPIENT_EMAIL`. The first run scans the previous 24 hours, saves `state.json` in the
current folder, and adds a first-run notice to the email.

The subject shows the result, for example:

```text
X Digest - 3 New Posts (Sep 20 06:00-12:00 EDT)
```

If the email has a red or yellow banner, see [Troubleshooting](#troubleshooting).

Run the same command again to get the posts since the previous run. To run the job
automatically, use [GitHub Actions](#github-actions), or start the command from a
scheduler on your computer, for example cron or Windows Task Scheduler.

## Safe test run

Save the raw response of one run to a file, and then replay that file without calling
TwitterAPIs.com again:

```bash
uv run --env-file .env digest.py --save-raw raw.json
uv run --env-file .env digest.py --input-file raw.json
```

The replay command still sends an email. It reads the state store and can add new post
IDs to it. A replay run does not apply a time filter and does not move the scan window
forward. Duplicate protection still applies, so an old file can produce a `No New Posts`
email.

Add `--window-date` to limit a replay to one UTC day:

```bash
uv run --env-file .env digest.py --input-file raw.json --window-date 2026-09-19
```

## How the program operates

The program does these steps:

1. It validates the required environment variables.
2. It opens the state store (local `state.json` or the GitHub `state` branch).
3. It reads the saved post IDs and the scan metadata of the previous run.
4. It calculates the scan window.
5. It reads the monitored handles and calculates the per-handle page cap.
6. It fetches each handle's public timeline from TwitterAPIs.com (`GET /twitter/user/tweets`),
   or reads `--input-file`.
7. It removes retweets, replies, invalid, unrelated, out-of-window, emoji-only, keyword-excluded,
   and duplicate items.
8. Optional: it scores posts with Gemini against `interests.txt`.
9. It reads the remaining TwitterAPIs.com credit balance from `GET /account/me` (free).
10. It creates a plain-text email part and an HTML email part.
11. It sends the email through Gmail SMTP.
12. It saves the updated post IDs and scan metadata after Gmail accepts the email.

Each `/twitter/user/tweets` request has a 30-second timeout and retries up to three times
on HTTP 429, HTTP 5xx, or network errors, honoring `Retry-After`. HTTP 401 (invalid key)
and HTTP 402 (out of credits) stop immediately without retries. Pagination for a handle
stops as soon as a timeline page crosses `window_start` (ignoring index 0 on page 1 when
other dated items exist, so an older pinned tweet does not stop pagination early).

## Scan window

The scan window uses UTC. The window has three modes.

### Sliding mode (default)

A run without command options uses the sliding mode. The window starts at the end of the
previous scan window, minus a 10-minute overlap. The window ends at the start time of the
current run. Duplicate protection removes the posts that the overlap collects again.

Run the job at any interval. Each run covers the time since the previous run. A run every
8 hours covers 8 hours. A missed run does not lose posts: the next run covers the full
gap.

When the state store has no scan metadata, the run is a first run. A first run scans the
previous 24 hours and adds a notice to the email.

The window moves forward only after a clean run. A clean run sent the email and had no
collection error. A run with zero new posts is a clean run and moves the window forward.
A failed run does not move the window, and the next run scans the same interval again.
A run where transient errors prevented reading one or more accounts also does not move
the window: the email contains the posts that arrived, and the next run scans the
interval again. A permanent per-account error (HTTP 400, 403, or 404, such as a protected
or renamed account) adds a yellow warning without blocking the window for the other
accounts.

### Pinned mode

The `--window-date` option sets the window to one UTC day:

```text
2026-09-19 00:00:00 UTC <= post time < 2026-09-20 00:00:00 UTC
```

A pinned run does not move the scan window forward.

### Replay mode

The `--input-file` option without `--window-date` applies no time filter. Duplicate
protection and the author filter still apply. A replay run does not move the scan window
forward.

The scan window does not use `DISPLAY_TZ`.

## Page budget

The program calculates a maximum number of timeline pages per handle for each run:

```text
max_pages = max(3, min(ceil(3 * window_hours / 24), 9))
```

Normal accounts stop on page 1 as soon as a post is older than the window start. The cap
bounds worst-case cost for very active accounts or long outage gaps (a maximum of 9 pages
per handle, about 180 timeline items). When a handle hits the page cap while still inside
the window, the email shows a yellow warning naming that handle.

Example caps per handle:

| Window | Max pages per handle |
| --- | --- |
| 8 hours | 3 (minimum) |
| 24 hours | 3 |
| 10 days | 9 (three-day limit) |

## Display time

The default display time zone is `America/New_York`. The email shows EST or EDT as
applicable. The subject interval, the scanned window, the job times, and the post times
use this display time zone.

Set `DISPLAY_TZ` to another IANA time zone name if necessary. If the name is not valid,
the program uses UTC and writes a notice to the log.

## Post filters

The program sends an item only when all these conditions are true:

- The item has a post ID.
- The ID is not in the state store.
- The item is not a retweet (`is_retweet`) or a reply (`is_reply`).
- The author is in `handles.txt`.
- The text has none of the excluded keywords for that author (see [Handle file](#handle-file)).
- The text is not only emoji.
- The timestamp is valid.
- The timestamp is in the scan window. (Replay mode does not apply this condition.)

The program counts the removed items by reason. Removals for an unknown author or an
invalid timestamp add a yellow warning to the email. These removals usually show a change
in the API response format.

The program accepts multiple field names for the post ID, author, text, URL, links,
likes, views, quoted post, and timestamp. It accepts ISO 8601 timestamps, Unix timestamps
in seconds or milliseconds, and the legacy X timestamp format.

## Handle file

The default handle file is `handles.txt`.

Use this format:

```text
# AI researchers
sama
@karpathy
ylecun: church, sunday service
```

To skip some posts from a handle, put a colon after the handle and a comma-separated list
of keywords or phrases. The program removes a post from that handle when its text contains
one of them as a whole word or phrase, in any letter case. For example, `church` removes
"Off to Church" but not "Churchill" or "churches". Add `churches` too if you want that
word removed. The rule applies only to the handle on the same line.

The program does these actions:

- It removes white space at the start and end of each line.
- It removes a leading `@` character.
- It ignores empty lines.
- It ignores lines that start with `#`.
- It stops with an error if the file does not exist or has no handles.

The program reads each handle's timeline separately with `GET /twitter/user/tweets`.

## Top picks

The email shows a maximum of three posts from each author in full (`TOP_POSTS_PER_AUTHOR`
in `digest.py`). The other posts go to a `More posts` list at the end of the email, with
one line of text and a link for each post. The program does not remove a post at this
step.

The program puts the posts of each author in sequence by likes per view when view counts
are present, or by likes when a timeline page omits view counts.

A quote post with less than 80 characters of its own text (`SHORT_QUOTE_CHARS`) always
goes to the list. A quote post in full shows the text of the quoted post below its own
text. A quote post in the list shows the start of the quoted post after its own text.

### Relevance ranking (optional)

Set `GEMINI_API_KEY` to rank posts by your interests before the program selects the top
picks. The program sends the posts to `gemini-3.5-flash-lite` in groups of 10. The model
gives each post a score from 1 (not related) to 5 (directly related) against the interests
file. The program then does these actions:

- It puts the posts of each author in sequence by score, and then by likes per view (or
  likes when view counts are absent).
- It puts a post with a score less than 3 (`MIN_RELEVANCE`) in the list, not in full.
- It sends a second request for one post when the model does not score it.
- It does not send short quote posts, because they always go to the list.

The default interests file is `interests.txt` in the working folder. Write one interest on
each line. The program ignores empty lines and lines that start with `#`. Example:

```text
# Topics to show in full
New AI model releases and benchmark results
AI safety research
Robotics hardware
```

If a request fails, the program stops the scoring and adds a yellow warning. The posts
without a score get the rank of a score of 3, so the email still contains all posts.
Without `GEMINI_API_KEY`, the program does not score posts and does not read the interests
file.

Each run sends one request for each 10 posts, plus one request for each post that the
model does not score. Rate limits apply to each Google Cloud project, not to each key.
Before you use a key that another job also uses, look at the limits of the project in
Google AI Studio.

## Environment variables

| Variable | Required | Default | Purpose |
| --- | --- | --- | --- |
| `TWITTERAPIS_KEY` | Yes (except `--input-file`) | None | Authenticates with TwitterAPIs.com. |
| `GMAIL_USER` | Yes | None | Sets the Gmail account and the email sender. |
| `GMAIL_APP_PASS` | Yes | None | Authenticates with Gmail SMTP. |
| `RECIPIENT_EMAIL` | Yes | None | Sets the email recipient. |
| `HANDLES_FILE` | No | `handles.txt` | Sets the path of the handle file. |
| `TEMPLATE_PATH` | No | `template.html` in the folder of `digest.py` | Sets the path of the Jinja2 HTML template. |
| `DISPLAY_TZ` | No | `America/New_York` | Sets the time zone for email dates and times. |
| `STATE_FILE` | No | `state.json` | Sets the local state file path, or the file path on the GitHub state branch. |
| `STATE_GITHUB_REPO` | No | None | GitHub `owner/repo` used to store state on a branch instead of a local file. |
| `STATE_GITHUB_BRANCH` | No | `state` | Branch name used when `STATE_GITHUB_REPO` is set. |
| `STATE_GITHUB_TOKEN` | When `STATE_GITHUB_REPO` is set | None | GitHub token with `contents: write` access for the state branch. |
| `GEMINI_API_KEY` | No | None | Turns on relevance ranking (see [Top picks](#top-picks)). |
| `INTERESTS_FILE` | No | `interests.txt` | Sets the path of the interests file for relevance ranking. |

`digest.py` reads the process environment. It does not load `.env` directly. Use
`uv run --env-file .env` for a local run. GitHub Actions supplies the required values
from repository secrets and the built-in `github.token`.

Do not commit `.env`. Do not put an API key or a Gmail app password in a tracked file.

## Command reference

### Show help

```bash
uv run digest.py --help
```

This command does not call TwitterAPIs.com or send an email.

### Start a full run

```bash
uv run --env-file .env digest.py
```

This command reads each handle from TwitterAPIs.com, scans the sliding window, and sends
an email.

### Save raw tweets for replay

```bash
uv run --env-file .env digest.py --save-raw raw.json
```

This command runs normally and saves the fetched tweet items to `raw.json`.

### Replay a saved file

```bash
uv run --env-file .env digest.py --input-file raw.json
```

This command does not call TwitterAPIs.com for tweets. It applies no time filter. It sends
an email and can add post IDs to the state store. It does not move the scan window.

### Replay a saved file with one UTC day

```bash
uv run --env-file .env digest.py --input-file raw.json --window-date 2026-09-19
```

This command limits the replay to posts from the given UTC day.

## Email content

The program sends an email on each normal run. It sends one of these results:

- A digest with new posts
- A `No New Posts` notice
- A `Scraper Returned Nothing` notice, when TwitterAPIs.com returns zero items across all handles
- A scraper error report

The email contains these parts:

| Part | Condition |
| --- | --- |
| Blue header with date, job times, and scanned window | Always |
| Red scraper-error banner | A collection step failed |
| Yellow warning banner | One or more warnings exist |
| Grey no-post notice | There are no new posts and no scraper error |
| Author sections with the top picks | There are new posts |
| `More posts` list | Some posts are not top picks |
| TwitterAPIs credit balance bar | TwitterAPIs balance data is available |

The header shows the job start time, the job completion time, and a `Posts scanned` line
with the scanned interval and its length. Example:

```text
Posts scanned: Sep 20, 6:00 AM - 12:00 PM EDT (6.0 h)
```

The yellow warning banner can contain these entries:

- One or more handles reached the page cap. Older posts in the window can be missing.
- One or more handles were skipped because of HTTP 400, 403, or 404 (protected, renamed,
  or suspended account).
- The scrape returned zero items across all accounts. The scan window did not move forward.
- The scraper could not read every account because of transient errors. Posts can be
  missing. The scan window did not move forward.
- Items were removed for an unknown author or an invalid timestamp.
- Relevance scores are missing for some posts.
- The TwitterAPIs balance is below $0.25 or is not available.
- The run was a first run with a 24-hour window.

The program puts the top picks from one author in one section (see
[Top picks](#top-picks)). It puts the oldest post first in each section. It changes the
sequence of author sections on each run. The `More posts` list is in sequence by author,
and then by time.

The credit balance bar has these colors:

| Color | Remaining balance |
| --- | --- |
| Blue | $1.00 or more |
| Orange | From $0.25 to less than $1.00 |
| Red | Less than $0.25 (also adds a yellow low-balance warning) |

The subject shows the scanned interval in the display time zone:

```text
X Digest - 3 New Posts (Sep 20 06:00-12:00 EDT)
X Digest - No New Posts (Sep 20 12:33-12:45 EDT)
X Digest - Scraper Returned Nothing (Sep 20 06:00-12:00 EDT)
X Digest - Scraper Error (Sep 20 06:00-12:00 EDT)
```

A pinned run shows the date, for example `(2026-09-19)`. A replay run shows `(replay)`.

## Email delivery

The program connects to `smtp.gmail.com` on port 587. It starts TLS before it sends the
Gmail credentials. The connection timeout is 30 seconds.

The program makes a maximum of three send attempts for an SMTP or network error. It waits
2 seconds before the second attempt and 4 seconds before the third attempt.

The program does not retry an authentication error. A different attempt cannot correct
an invalid app password.

## State and duplicate posts

The program stores its state as one JSON file (`state.json`). Locally, the file lives in
the working folder. In GitHub Actions, `digest.py` reads and writes `state.json` on an
orphan `state` branch in the repository through the GitHub REST API, so `main` stays
clean.

| Key | Value |
| --- | --- |
| `seen_post_ids` | A list of post IDs, maximum 1000 |
| `run_metadata` | The last window and job times, ISO 8601 UTC |

The `run_metadata` object has these keys: `window_start`, `window_end`, `job_started_at`,
and `job_completed_at`.

The ID list keeps insertion order. When the list has more than 1000 IDs, the program
removes the oldest IDs.

The program saves new IDs only after Gmail accepts an email that has new posts. A failed
email does not use the IDs. The program saves new scan metadata after each clean sliding
run, including a run with zero new posts. It does not save new scan metadata when the
scrape fails, is partial, or returns zero raw items across all accounts. The next run
scans that interval again.

A missing state file or `state` branch is a fresh start. A read failure from disk or the
GitHub API is different: the program stops before calling TwitterAPIs.com, sends an error
email, and exits with code 1. This rule prevents duplicate posts and prevents loss of the
saved state.

If a state save fails after a sent email, the program writes an error and exits with
code 1. The next run can send some posts again or scan the same window again. Duplicates
are the accepted result; lost posts are not.

To send an interval again, edit or delete `state.json` (locally, or on the `state` branch
in GitHub).

## Errors and exit codes

The program catches an error in handle loading, TwitterAPIs.com fetching, file loading, or
post parsing. It then sends an email with a red error banner.

The program treats a TwitterAPIs `/account/me` balance error as a warning. It sends the
email without the credit bar and adds a yellow warning entry.

| Condition | Exit code |
| --- | --- |
| Email sent, no scraper error, state saved | `0` |
| Email sent, scrape returned zero items (scan window held) | `0` |
| Scraper error, including when the error email was sent | `1` |
| Email build or delivery failure | `1` |
| State store read failure | `1` |
| State save failure after a sent email | `1` |
| Missing required environment variable | Nonzero |

GitHub Actions marks a run as failed when the exit code is not zero.

## GitHub Actions

The workflow `.github/workflows/digest.yml` runs the job in GitHub Actions. It does not
need your computer.

### Set up the workflow

1. Fork this repository. A fork of a public repository is public, thus your
   `handles.txt` is public too. To keep the list private, do the steps in
   [Keep your handle list private](#keep-your-handle-list-private) instead.
2. In your fork, edit `handles.txt` (see [step 6](#step-6-select-the-x-accounts)) and
   commit the change.
3. Go to the **Actions** tab of your fork. GitHub does not run the workflows of a fork
   until you enable them. Select the button that enables the workflows.
4. Go to **Settings > Secrets and variables > Actions**. Select **New repository
   secret**. Add these secrets, with the values from steps 3 to 5 of the
   [Quick start](#quick-start):
   - `TWITTERAPIS_KEY`
   - `GMAIL_USER`
   - `GMAIL_APP_PASS`
   - `RECIPIENT_EMAIL`
   - `GEMINI_API_KEY` (optional, for relevance ranking; see [Top picks](#top-picks))
5. Optional: to change `DISPLAY_TZ` or `HANDLES_FILE`, add the variable to the `env`
   block of the **Run digest script** step in `.github/workflows/digest.yml`. Example:

   ```yaml
           env:
             TWITTERAPIS_KEY: ${{ secrets.TWITTERAPIS_KEY }}
             # ... the other secrets ...
             DISPLAY_TZ: Europe/London
   ```

### Start a run manually

1. Go to the **Actions** tab. Select **Send Daily X Digest** in the left column.
2. Select **Run workflow**.
3. Optional: type a UTC day (`YYYY-MM-DD`) in `window_date` to scan one specific day.
4. Select the green **Run workflow** button.

Without a `window_date`, the workflow runs with the sliding window.

### Run on a timer

This workflow does not have a `schedule` trigger. Use one of these two methods.

**Method 1: an external scheduler.** Use a scheduler that can send an HTTPS POST request
at fixed times. Configure it to send this request:

```bash
curl -X POST \
  -H "Accept: application/vnd.github+json" \
  -H "Authorization: Bearer YOUR_TOKEN" \
  https://api.github.com/repos/OWNER/REPO/actions/workflows/digest.yml/dispatches \
  -d '{"ref":"main"}'
```

Replace `OWNER/REPO` with your repository. For `YOUR_TOKEN`, make a fine-grained personal
access token in **GitHub Settings > Developer settings > Personal access tokens**. Give it
access to only this repository, with the repository permission **Actions: Read and
write**.

**Method 2: a GitHub schedule.** Add a `schedule` trigger under `on:` in your copy of the
workflow:

```yaml
  schedule:
    - cron: "0 */8 * * *"
```

This example starts the workflow every 8 hours (UTC). GitHub documents two limits for
schedules: a scheduled run can start late when GitHub Actions has a high load, and GitHub
disables scheduled workflows in a public repository after 60 days with no repository
activity. A late run does not lose posts, because the sliding window covers the full gap.

### Workflow protections

The workflow has these protections:

- A concurrency group. A new run waits for the active run. Two runs cannot write to the
  `state` branch at the same time.
- A 20-minute job timeout.
- Workflow inputs go to the script through environment variables. The workflow does not
  put input values in the shell command text.

## Keep your handle list private

If you fork this public repository, your `handles.txt` is public too. To keep the list
private, use two repositories:

- This public repository has the code.
- A private repository has your `handles.txt`, the workflow file, the `state` branch, and
  the secrets.

The workflow in the private repository calls the reusable workflow
`.github/workflows/private-digest.yml` in this repository. That workflow checks out the
private repository, gets the latest release of the code from this repository into `app/`,
and runs it. The program reads `handles.txt` from the root of the private repository. It
reads `template.html` from the folder of `digest.py`. It stores `state.json` on the
private repository's `state` branch.

1. Make a private repository. Put your `handles.txt` in its root folder.
2. In the private repository, make the file `.github/workflows/digest.yml` with this
   content:

   ```yaml
   name: Send Daily X Digest

   on:
     workflow_dispatch:
       inputs:
         dataset_id:
           description: 'Legacy input kept for scheduler compatibility'
           required: false
           default: ''
         window_date:
           description: 'Optional UTC day (YYYY-MM-DD) to scan instead of the sliding window'
           required: false
           default: ''

   # Overlapping runs race the shared state branch; queue instead.
   concurrency:
     group: x-digest
     cancel-in-progress: false

   permissions:
     contents: write

   jobs:
     digest:
       uses: gsanders300/X-Digest/.github/workflows/private-digest.yml@main
       with:
         dataset_id: ${{ inputs.dataset_id }}
         window_date: ${{ inputs.window_date }}
       secrets:
         TWITTERAPIS_KEY: ${{ secrets.TWITTERAPIS_KEY }}
         GMAIL_USER: ${{ secrets.GMAIL_USER }}
         GMAIL_APP_PASS: ${{ secrets.GMAIL_APP_PASS }}
         RECIPIENT_EMAIL: ${{ secrets.RECIPIENT_EMAIL }}
   ```

3. Add the four secrets to the private repository (see step 4 of
   [Set up the workflow](#set-up-the-workflow)). For relevance ranking, also add a
   `GEMINI_API_KEY` secret, add the line
   `GEMINI_API_KEY: ${{ secrets.GEMINI_API_KEY }}` under `secrets:`, and put your
   `interests.txt` in the root folder (see [Top picks](#top-picks)).
4. Start a run manually to test the setup (see
   [Start a run manually](#start-a-run-manually)). To run on a timer, see
   [Run on a timer](#run-on-a-timer). Use the name of the private repository in the
   request.

The private digest runs the latest release, so a new release goes live at its next run. A
code change on the `main` branch of this repository does not change the private digest
until it is released. A change to `private-digest.yml` on `main` does change it at the
next run, without waiting for the tests. To go back to an older release, add
`ref: v2.0.0` (the tag you want) under `with:` in the private workflow.

To run the job on your computer, clone both repositories into the same parent folder. Put
your `.env` file in the private folder, and run the script from that folder:

```bash
uv run --project ../X-Digest --env-file .env ../X-Digest/digest.py
```

The `--project` option tells uv to use the dependencies of the X-Digest folder. The
private digest uses the same command with `--project app`, and it runs on Python 3.14.

## Releases

The project uses semantic versioning. Each release has a tag, for example `v1.0.0`, and a
[GitHub release](https://github.com/gsanders300/X-Digest/releases). The version in
`pyproject.toml` is the same as the latest tag.

To make a release:

1. Change `version` in `pyproject.toml`.
2. Run `uv lock`. This command writes the new version to `uv.lock`.
3. Commit the two files and push to `main`. When the **Tests** workflow passes, the
   **Release** workflow (`.github/workflows/release.yml`) makes the tag `vX.Y.Z` and the
   GitHub release from the version in `pyproject.toml`. The commit message becomes the
   release notes. A push that does not change the version, or that fails Tests, makes no
   release.

Dependabot (`.github/dependabot.yml`) opens two grouped pull requests every Saturday at
3am ET: one for the Python packages and one for the GitHub Actions. Major versions come in
separate pull requests: the auto-merge workflow increases their patch version but leaves
the merge to you, and the Dependabot watch workflow doesn't report them. Dependabot
security updates are outside the groups, so they can be a major version and merge like any
other update once Tests pass. Dependabot's view of PyPI can lag by a few days, so
a release from the last few days may wait a week. The Python check covers every package in `uv.lock`, including the dependencies of
the direct dependencies (`allow: dependency-type: all`). It skips `handles.txt`, which
Dependabot would otherwise read as a pip requirements file. The **Dependabot auto-merge** workflow increases the patch version on the Python
pull request and turns on auto-merge for both. A ruleset on `main` holds the merge until
the Tests checks pass, so each Python package update becomes a patch release. The
**Dependabot watch** workflow opens an issue when a Dependabot pull request stays open
for more than one day.

The automation needs these settings:

- A fine-grained personal access token for this repository only, with read and write
  access to Contents, Pull requests, and Workflows. Store it as the Dependabot secret
  `DEPENDABOT_AUTOMERGE_TOKEN`. A push or merge made with the default `GITHUB_TOKEN`
  does not start the Tests or Release workflows.
- **Allow auto-merge** in the repository settings.
- A ruleset on `main` that requires the `test (3.11)`, `test (3.14)`, and `version-bump`
  checks, with the repository admin role in the bypass list.

## Tests and verification

The test suite uses the Python standard `unittest` module. The tests do not call
TwitterAPIs.com, GitHub, Gemini, or Gmail.

The **Tests** workflow (`.github/workflows/tests.yml`) runs the tests and the lock check
on each push to `main` and on each pull request. It uses Python 3.11 and 3.14. It needs no
secrets. It fails when `uv.lock` does not agree with `pyproject.toml`. It also fails when
`digest.py`, `template.html`, `pyproject.toml`, or `uv.lock` changed since the latest tag
but the version in `pyproject.toml` is still that tag's version.

Run the tests from the repository root:

```bash
uv run --locked python -m unittest discover -s tests -v
```

The tests verify these functions:

- Scan window calculation: normal, first run, and future metadata
- Local file and GitHub branch state store read, write, bootstrap, and failure handling
- Per-handle page budget scaling and limits
- TwitterAPIs.com timeline pagination, pinned-tweet handling, retry/backoff, and error
  handling (401, 402, 429 with `top_up_url`, 404/403 per-handle skips, transient partial
  runs)
- TwitterAPIs.com `/account/me` credit balance footer and low-balance warnings
- EST and EDT display
- Window interval and subject formatting
- Empty-scrape subject, warning, and scan-window hold
- Partial-scrape warning and scan-window hold
- Long email-header date formatting
- Eastern start and completion times
- Source-style HTML layout and plain-text parity
- Template lookup from another working directory
- Millisecond timestamp parsing
- Post filtering (retweets, replies, quotes, keywords, emoji-only) and removal counts
- Top-picks ranking with view counts and fallback to likes when view counts are missing
- Empty handle file validation

Run this lock check after a dependency change:

```bash
uv run --locked digest.py --help
```

For an integration check, capture one run with `--save-raw` and replay it with
`--input-file`:

```bash
uv run --env-file .env digest.py --save-raw raw.json
uv run --env-file .env digest.py --input-file raw.json
```

Inspect the subject, the scanned window, the post count, the author groups, the post
times, the warning banners, and the credit balance bar in the received email.

The repository does not have a formatter, a linter, or a type checker.

## HTML template

`template.html` is a Jinja2 template. The program supplies this context:

| Name | Type | Content |
| --- | --- | --- |
| `posts` | List | The accepted new posts |
| `author_groups` | List | The top picks grouped by author |
| `more_posts` | List | The posts that are not top picks |
| `today_str` | String | The digest date in `YYYY-MM-DD` format |
| `today_display` | String | The digest date in long format |
| `scrape_error` | String or `None` | The collection error |
| `warnings` | List of strings | The nonfatal warnings |
| `usage` | Dictionary or `None` | The TwitterAPIs.com credit balance data |
| `started_str` | String or `None` | The display-zone job start time |
| `completed_str` | String or `None` | The display-zone email build time |
| `window_str` | String or `None` | The scanned interval with its length |

Each item in `posts` has these keys:

| Key | Content |
| --- | --- |
| `id` | The post ID |
| `author` | The X handle |
| `text` | The post text |
| `url` | The post URL |
| `links` | The unique links from the post |
| `created_at` | The parsed timestamp |
| `time_str` | The display-zone timestamp |
| `quoted` | `author`, `text`, and `snippet` of the quoted post, or `None` |
| `short_quote` | `True` for a quote post with less than 80 characters of its own text |
| `has_views` | `True` when the post included a view count |
| `likes` | Like count at fetch time |
| `like_rate` | Likes per view at fetch time (when `has_views` is `True`) |
| `snippet` | The text on one line, a maximum of 140 characters |
| `relevance` | The model score from 1 to 5. Only scored posts have this key. |

Each item in `author_groups` has `author`, `profile_url`, and `posts` keys.

The `usage` dictionary has `remaining_usd`, `used_usd`, `total_usd`, `bar_pct`, and
`bar_color` keys.

The function `build_plain_digest` makes the plain-text email part. When you change the
HTML content, make the equivalent change in the plain-text content.

Jinja2 automatic escaping is active for the HTML template.

## Dependencies and project files

`pyproject.toml` contains the runtime dependencies, and `uv.lock` locks their exact
versions:

- `jinja2>=3.1.0`
- `tzdata>=2024.1`

TwitterAPIs.com, GitHub state API, and Gemini requests use the Python standard library
(`urllib.request`), so no external HTTP or API SDK dependency is needed.

To add a runtime dependency, run `uv add PACKAGE`. This command updates both files.
`digest.py` stays a single file. It does not have inline script metadata. Releases up to
v1.2.2 used inline metadata, and the private digest can still run them.

## File reference

| Path | Purpose |
| --- | --- |
| `digest.py` | Runs the complete digest job. |
| `handles.txt` | Lists the monitored X handles. The file has an example list. |
| `template.html` | Defines the HTML email. |
| `interests.txt` | Lists your interests for relevance ranking. Optional, and not in this repository. |
| `state.json` | Local state file (created on first local run; gitignored). |
| `tests/test_digest.py` | Contains the no-network unit tests. |
| `.github/workflows/digest.yml` | Runs the job in GitHub Actions. |
| `.github/workflows/private-digest.yml` | Reusable workflow for a private handle repo. |
| `.github/workflows/tests.yml` | Runs the tests in GitHub Actions. |
| `.github/workflows/release.yml` | Creates a tagged GitHub release after Tests pass on `main`. |
| `.github/workflows/dependabot-auto-merge.yml` | Increases the version and merges Dependabot pull requests. |
| `.github/workflows/dependabot-watch.yml` | Opens an issue for a stuck Dependabot pull request. |
| `.github/dependabot.yml` | Configures the weekly dependency updates. |
| `LICENSE` | Contains the MIT license. |
| `.env` | Contains local secrets. Git does not track this file. |
| `AGENTS.md` | Gives repository instructions to coding agents. |
| `pyproject.toml` | Contains the project version and the runtime dependencies. |
| `uv.lock` | Locks the exact dependency versions. |

## Troubleshooting

| Problem | Cause | Corrective action |
| --- | --- | --- |
| `Missing required environment variables` | One or more required values are empty. | Use `--env-file .env`, or add the GitHub secrets. |
| `Handles configuration file not found` | The handle file path is not correct. | Run the command from the folder that contains `handles.txt`, or set `HANDLES_FILE`. |
| `Handles configuration file is empty` | The file has no active handles. | Add at least one handle that is not a comment. |
| `Jinja2 template not found` | The template path is not correct. | Keep `template.html` in the folder of `digest.py`, or set `TEMPLATE_PATH`. |
| `State store unavailable` in the email | The local state file could not be read, or the GitHub REST API rejected the state read. | Check file permissions or `permissions: contents: write` in the workflow. The next clean run scans the missed interval. |
| `TwitterAPIs authentication failed (HTTP 401)` | `TWITTERAPIS_KEY` is invalid, revoked, or rotated. | Copy your current key from `https://www.twitterapis.com/dashboard` and update `.env` or the GitHub secret. |
| `TwitterAPIs out of credits (HTTP 402)` | Your TwitterAPIs.com credit balance is empty. | Top up at `https://www.twitterapis.com/dashboard/buy-credits`. The scan window holds until the next successful run. |
| The subject contains `No New Posts` with a short interval. | The run started soon after the previous run. | No action is necessary. The window moved forward. |
| The subject contains `Scraper Returned Nothing`. | TwitterAPIs.com returned zero items across every monitored account. | Check the Actions log and TwitterAPIs.com status. The window holds until a run succeeds. |
| `Gmail authentication failed` | Gmail rejected the user or app password. | Use the Gmail address and a valid app password. |
| `Email attempt 1/3 failed` | An SMTP or network error occurred. | Wait for the automatic retry. |
| The email has a red banner. | A collection or state-load step failed. | Read the banner and check the workflow logs. |
| The email has a yellow banner. | A warning occurred. | Read the warning entries. |
| The email warns `Skipped @handle (HTTP 403/404)`. | One monitored account is protected, suspended, deleted, or renamed. | Remove or update that handle in `handles.txt`. Other accounts continue normally. |
| The email warns that the scraper could not read every account. | Transient errors (HTTP 429/5xx or network) blocked one or more handles after retries. | No action is necessary. The window holds, so the next run scans the interval again. |
| The email warns about the page cap. | One or more handles hit `max_pages` while still inside the scan window. | Older posts in that window can be missing. Increase run frequency or raise `MAX_PAGES_PER_HANDLE_PER_DAY`. |
| The email warns about removed items. | The API response format changed. | Save a raw payload with `--save-raw` and update `parse_post_items`. |
| The email warns that relevance scores are missing. | A Gemini request failed, for example at a rate limit. | Read the error in the warning. The posts without a score are ranked by likes per view (or likes). |
| `Relevance ranking is off` in the email | `GEMINI_API_KEY` is set, but the interests file is missing or empty. | Add `interests.txt` to the working folder, or set `INTERESTS_FILE`. |
| The log says `Ignored item outside the UTC digest window`. | Timeline pages include older posts outside the scan window. | Normal behavior. Use `--window-date` for single-day replays. |
| The displayed time is not correct. | `DISPLAY_TZ` is missing or not valid. | Use an IANA time zone name such as `America/New_York`. |

## Known limits

- The per-handle page cap limits each run. The job can miss older posts in a window when
  an account publishes more timeline items (including retweets) than the cap. The email
  shows a warning when this occurs.
- The job keeps only the newest 1000 sent IDs.
- The first page of `/twitter/user/tweets` can omit `view_count` on some reads; when that
  happens for an author, top picks fall back from likes per view to raw likes (after
  Gemini relevance when enabled).
- The API response format can change.
- The job sends to one `RECIPIENT_EMAIL` value.
- The workflow does not have a schedule. See [Run on a timer](#run-on-a-timer).
