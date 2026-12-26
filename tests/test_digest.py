import base64
import io
import json
import os
import re
import sys
import tempfile
import unittest
import urllib.error
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import digest


class FakeStateStore:
    def __init__(self, state=None):
        self.state = state
        self.saved = None

    def load(self):
        return self.state

    def save(self, state):
        self.saved = state


def _json_response(payload, status=200):
    raw = json.dumps(payload).encode("utf-8")
    resp = io.BytesIO(raw)
    resp.status = status
    return resp


def _http_error(code, payload=None, headers=None, reason="Error"):
    raw = json.dumps(payload).encode("utf-8") if payload is not None else b""
    return urllib.error.HTTPError(
        url="https://api.twitterapis.com/test",
        code=code,
        msg=reason,
        hdrs=headers or {},
        fp=io.BytesIO(raw),
    )


class DigestTests(unittest.TestCase):
    def test_previous_utc_day_uses_calendar_boundaries(self):
        now = datetime(2026, 9, 20, 14, 16, tzinfo=timezone.utc)

        start, end = digest.previous_utc_day(now)

        self.assertEqual(start, datetime(2026, 9, 19, tzinfo=timezone.utc))
        self.assertEqual(end, datetime(2026, 9, 20, tzinfo=timezone.utc))

    def test_validate_environment_checks_required_vars(self):
        base = {
            "TWITTERAPIS_KEY": "k",
            "GMAIL_USER": "u",
            "GMAIL_APP_PASS": "p",
            "RECIPIENT_EMAIL": "r",
        }
        with mock.patch.dict(os.environ, base, clear=True):
            digest.validate_environment()

        no_key = {k: v for k, v in base.items() if k != "TWITTERAPIS_KEY"}
        with mock.patch.dict(os.environ, no_key, clear=True):
            with self.assertRaisesRegex(ValueError, "TWITTERAPIS_KEY"):
                digest.validate_environment(require_scraper=True)
            digest.validate_environment(require_scraper=False)

        with mock.patch.dict(os.environ, {**base, "STATE_GITHUB_REPO": "o/r"}, clear=True):
            with self.assertRaisesRegex(ValueError, "STATE_GITHUB_TOKEN"):
                digest.validate_environment()
        with mock.patch.dict(
            os.environ, {**base, "STATE_GITHUB_REPO": "o/r", "STATE_GITHUB_TOKEN": "tok"}, clear=True
        ):
            digest.validate_environment()

    def test_eastern_display_uses_est_and_edt(self):
        original = digest.DISPLAY_TZ
        digest.DISPLAY_TZ = "America/New_York"
        try:
            winter = digest.format_post_time(
                datetime(2026, 1, 15, 17, tzinfo=timezone.utc)
            )
            summer = digest.format_post_time(
                datetime(2026, 7, 15, 16, tzinfo=timezone.utc)
            )
        finally:
            digest.DISPLAY_TZ = original

        self.assertEqual(winter, "Jan 15, 2026 at 12:00 PM EST")
        self.assertEqual(summer, "Jul 15, 2026 at 12:00 PM EDT")

    def test_digest_date_uses_source_email_format(self):
        self.assertEqual(digest.format_digest_date("2026-09-20"), "September 20, 2026")

    def test_job_time_uses_eastern_display(self):
        original = digest.DISPLAY_TZ
        digest.DISPLAY_TZ = "America/New_York"
        try:
            result = digest.format_job_time(
                datetime(2026, 9, 20, 12, 5, 24, tzinfo=timezone.utc)
            )
        finally:
            digest.DISPLAY_TZ = original

        self.assertEqual(result, "8:05:24 AM EDT")

    def test_html_uses_source_email_layout(self):
        post = {
            "id": "1",
            "author": "sama",
            "text": "Post text",
            "url": "https://x.com/sama/status/1",
            "links": [],
            "created_at": datetime(2026, 9, 19, 12, tzinfo=timezone.utc),
            "time_str": "Sep 19, 2026 at 8:00 AM EDT",
        }
        groups = [{
            "author": "sama",
            "profile_url": "https://x.com/sama",
            "posts": [post],
        }]

        html = digest.render_html_template(
            [post],
            "2026-09-20",
            groups,
            started_str="8:05:24 AM EDT",
            completed_str="8:06:08 AM EDT",
        )

        self.assertIn("X Daily Digest", html)
        self.assertIn("September 20, 2026", html)
        self.assertIn("max-width: 700px", html)
        self.assertIn("background: #0077b5", html)
        self.assertIn("Read on X &rarr;", html)
        self.assertIn("Started: 8:05:24 AM EDT", html)
        self.assertIn("Completed: 8:06:08 AM EDT", html)

    def test_template_renders_from_another_working_directory(self):
        # A private config repo runs app/digest.py from its own root.
        original = os.getcwd()
        with tempfile.TemporaryDirectory() as directory:
            os.chdir(directory)
            try:
                html = digest.render_html_template([], "2026-09-20", [])
            finally:
                os.chdir(original)

        self.assertIn("X Daily Digest", html)

    def test_parse_post_date_accepts_epoch_milliseconds(self):
        parsed = digest.parse_post_date(1_758_278_400_000)

        self.assertEqual(
            parsed, datetime(2025, 9, 19, 10, 40, tzinfo=timezone.utc)
        )

    def test_parser_keeps_only_monitored_posts_inside_window(self):
        start = datetime(2026, 9, 19, tzinfo=timezone.utc)
        end = datetime(2026, 9, 20, tzinfo=timezone.utc)
        items = [
            {
                "id": "valid",
                "author": "Sama",
                "text": "A real post",
                "createdAt": "2026-09-19T12:00:00Z",
                "entities": "unexpected shape",
            },
            {
                "id": "today",
                "author": {"userName": "sama"},
                "text": "Too new",
                "createdAt": "2026-09-20T00:00:00Z",
            },
            {
                "id": "unknown-date",
                "author": {"userName": "sama"},
                "text": "No usable date",
            },
            {
                "id": "other-author",
                "author": {"userName": "someone_else"},
                "text": "Not monitored",
                "createdAt": "2026-09-19T12:00:00Z",
            },
            {
                "id": "emoji-only",
                "author": {"userName": "sama"},
                "text": "🔥🔥 https://t.co/abc123",
                "createdAt": "2026-09-19T12:00:00Z",
            },
            {
                "id": "rt-1",
                "author": {"username": "sama"},
                "text": "RT @other: hi",
                "created_at": "Sat Sep 19 12:00:00 +0000 2026",
                "is_retweet": True,
            },
            {
                "id": "reply-1",
                "author": {"username": "sama"},
                "text": "@other agreed",
                "created_at": "Sat Sep 19 12:00:00 +0000 2026",
                "is_reply": True,
            },
        ]
        seen_ids = set()

        posts, stats = digest.parse_post_items(
            items,
            seen_ids,
            allowed_handles={"sama"},
            window_start=start,
            window_end=end,
        )

        self.assertEqual([post["id"] for post in posts], ["valid"])
        self.assertEqual(seen_ids, {"valid"})
        self.assertEqual(stats["unmonitored"], 1)
        self.assertEqual(stats["bad_timestamp"], 1)
        self.assertEqual(stats["outside_window"], 1)
        self.assertEqual(stats["emoji_only"], 1)
        self.assertEqual(stats["retweet"], 1)
        self.assertEqual(stats["reply"], 1)

    def test_parser_supports_twitterapis_tweet_fields(self):
        start = datetime(2026, 2, 20, 12, tzinfo=timezone.utc)
        end = datetime(2026, 2, 20, 18, tzinfo=timezone.utc)
        items = [
            {
                "id": "1759123456789012345",
                "text": "Reading &gt; scrolling https://t.co/short",
                "created_at": "Fri Feb 20 14:02:11 +0000 2026",
                "url": "https://x.com/naval/status/1759123456789012345",
                "author": {"id": "745273", "username": "naval", "name": "Naval"},
                "favorite_count": 500,
                "view_count": 10000,
                "is_retweet": False,
                "is_reply": False,
                "is_quote": True,
                "quoted_tweet": {
                    "id": "111",
                    "text": "Original thought",
                    "author": {"username": "paulg"},
                },
                "entities": {
                    "urls": [{"url": "https://t.co/short", "expanded_url": "https://example.com/a"}]
                },
            },
            {
                "id": "1759123456789012346",
                "text": "First page read with null view_count",
                "created_at": "Fri Feb 20 15:00:00 +0000 2026",
                "author": {"username": "naval"},
                "favorite_count": 250,
                "view_count": None,
                "is_retweet": False,
                "is_reply": False,
                "is_quote": False,
            },
        ]

        posts, stats = digest.parse_post_items(
            items, set(), allowed_handles={"naval"}, window_start=start, window_end=end
        )

        self.assertEqual(len(posts), 2)
        first, second = posts
        self.assertEqual(first["text"], "Reading > scrolling https://t.co/short")
        self.assertEqual(first["links"], ["https://example.com/a"])
        self.assertEqual(first["likes"], 500.0)
        self.assertEqual(first["like_rate"], 0.05)
        self.assertTrue(first["has_views"])
        self.assertTrue(first["short_quote"])
        self.assertEqual(first["quoted"]["author"], "paulg")
        self.assertFalse(second["has_views"])
        self.assertEqual(second["likes"], 250.0)
        self.assertEqual(second["like_rate"], 0.0)
        self.assertEqual(stats["no_view_count"], 1)
        # Missing view_count is normal on /user/tweets page 1 and does not fire drift warnings.
        self.assertEqual(digest.drift_warnings(stats), [])

    def test_is_emoji_only(self):
        for text in ["🔥", "👀 🚀", "👍🏽", "❤️", "👨‍👩‍👧", "🇺🇸", "💯 https://t.co/x"]:
            self.assertTrue(digest.is_emoji_only(text), text)
        for text in ["", "https://t.co/x", "wow 🔥", "This 👇", "100", "^^", "!!"]:
            self.assertFalse(digest.is_emoji_only(text), text)

    def test_fix_mojibake(self):
        for clean in ["That’s it", "“quoted”", "café 🔥", "naïve — ok", "plain"]:
            mangled = "".join(digest._cp1252_char(b) for b in clean.encode("utf-8"))
            self.assertEqual(digest.fix_mojibake(mangled), clean, mangled)
            self.assertEqual(digest.fix_mojibake(clean), clean)
        self.assertEqual(digest.fix_mojibake("Thatâ€™s 🔥"), "That’s 🔥")
        for clean in ["Strauß’ Walzer", "„Viel Spaß“", "CAFÉ…", "“CAFÉ”", "“café…”"]:
            self.assertEqual(digest.fix_mojibake(clean), clean)

    def test_html_entities_in_post_text_are_not_double_escaped(self):
        items = [{
            "id": "amp",
            "author": {"userName": "sama"},
            "text": "Fable 5.2 &amp; Gemini &lt;3 That’s “it” 🔥",
        }]
        posts, _ = digest.parse_post_items(items, set(), allowed_handles={"sama"})
        self.assertEqual(posts[0]["text"], "Fable 5.2 & Gemini <3 That’s “it” 🔥")

        groups = digest.group_posts_by_author(posts)
        html = digest.render_html_template(posts, "2026-09-20", groups)
        self.assertIn("Fable 5.2 &amp; Gemini &lt;3 That’s “it” 🔥", html)
        self.assertNotIn("&amp;amp;", html)
        plain = digest.build_plain_digest(posts, "2026-09-20", groups)
        self.assertIn("Fable 5.2 & Gemini <3 That’s “it” 🔥", plain)

    def test_parser_skips_window_filter_when_no_window_given(self):
        items = [
            {
                "id": "undated",
                "author": {"userName": "sama"},
                "text": "No usable date",
            },
        ]

        posts, stats = digest.parse_post_items(
            items, set(), allowed_handles={"sama"}
        )

        self.assertEqual([post["id"] for post in posts], ["undated"])
        self.assertEqual(stats["bad_timestamp"], 0)

    def test_drift_warnings_only_for_shape_drift_reasons(self):
        warnings = digest.drift_warnings(
            {
                "retweet": 5,
                "reply": 4,
                "emoji_only": 3,
                "unmonitored": 2,
                "bad_timestamp": 1,
                "outside_window": 4,
                "no_view_count": 3,
            }
        )

        self.assertEqual(len(warnings), 2)
        self.assertIn("2 scraped item(s)", warnings[0])
        self.assertIn("1 scraped item(s)", warnings[1])
        self.assertEqual(
            digest.drift_warnings({"retweet": 2, "reply": 1, "emoji_only": 5, "outside_window": 2}),
            [],
        )

    def test_max_pages_per_handle_scales_with_window(self):
        self.assertEqual(digest.max_pages_per_handle(8.0), 3)  # floor
        self.assertEqual(digest.max_pages_per_handle(24.0), 3)  # 1 day
        self.assertEqual(digest.max_pages_per_handle(48.0), 6)  # 2 days
        self.assertEqual(digest.max_pages_per_handle(24.0 * 10), 9)  # 3-day cap

    def test_scan_window_continues_from_last_run_with_overlap(self):
        job_start = datetime(2026, 9, 20, 12, 0, 4, tzinfo=timezone.utc)
        metadata = {"window_end": datetime(2026, 9, 20, 6, 0, 12, tzinfo=timezone.utc)}

        start, end, first_run = digest.resolve_scan_window(metadata, job_start)

        self.assertEqual(end, job_start)
        self.assertEqual(
            start, datetime(2026, 9, 20, 6, 0, 12, tzinfo=timezone.utc) - digest.WINDOW_OVERLAP
        )
        self.assertFalse(first_run)

    def test_scan_window_first_run_uses_lookback(self):
        job_start = datetime(2026, 9, 20, 12, tzinfo=timezone.utc)

        start, end, first_run = digest.resolve_scan_window(None, job_start)

        self.assertEqual(end, job_start)
        self.assertEqual(start, job_start - digest.FIRST_RUN_LOOKBACK)
        self.assertTrue(first_run)

    def test_scan_window_clamps_future_metadata(self):
        job_start = datetime(2026, 9, 20, 12, tzinfo=timezone.utc)
        metadata = {"window_end": datetime(2026, 9, 21, 3, tzinfo=timezone.utc)}

        start, end, first_run = digest.resolve_scan_window(metadata, job_start)

        self.assertEqual(end, job_start)
        self.assertEqual(start, job_start - digest.WINDOW_OVERLAP)
        self.assertFalse(first_run)

    def test_local_state_store_round_trip_and_errors(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            store = digest.LocalFileStateStore(path)
            self.assertIsNone(store.load())

            window_start = datetime(2026, 9, 20, 6, tzinfo=timezone.utc)
            window_end = datetime(2026, 9, 20, 12, tzinfo=timezone.utc)
            state = {
                "seen_post_ids": digest.prune_seen_ids(["2", "1", "2"]),
                "run_metadata": digest.build_run_metadata(
                    window_start, window_end, window_end, window_end
                ),
            }
            store.save(state)

            loaded = store.load()
            self.assertEqual(digest.extract_seen_ids(loaded), ["2", "1"])
            self.assertEqual(digest.extract_run_metadata(loaded)["window_end"], window_end)

            # Malformed file recovers cleanly as empty dict.
            path.write_text("{not valid json", encoding="utf-8")
            self.assertEqual(store.load(), {})

            # Directory path triggers OSError -> StateStoreError.
            dir_store = digest.LocalFileStateStore(directory)
            with self.assertRaises(digest.StateStoreError):
                dir_store.load()

    def test_run_metadata_missing_or_malformed_is_first_run(self):
        self.assertIsNone(digest.extract_run_metadata(None))
        self.assertIsNone(digest.extract_run_metadata({}))
        self.assertIsNone(digest.extract_run_metadata({"run_metadata": ["not", "a", "dict"]}))
        self.assertIsNone(digest.extract_run_metadata({"run_metadata": {"window_end": "garbage"}}))

    def test_seen_ids_keep_order_and_prune_oldest(self):
        pruned = digest.prune_seen_ids(str(index) for index in range(1002))

        self.assertEqual(len(pruned), 1000)
        self.assertEqual(pruned[0], "2")
        self.assertEqual(pruned[-1], "1001")

    def test_github_state_store_loads_and_updates_existing_file(self):
        saved_state = {"seen_post_ids": ["10"], "run_metadata": {"window_end": "2026-09-20T06:00:00+00:00"}}
        raw_b64 = base64.b64encode(json.dumps(saved_state).encode("utf-8")).decode("ascii")
        # GitHub's Contents API wraps base64 content with newlines every 60 chars.
        encoded = "\n".join(raw_b64[i : i + 60] for i in range(0, len(raw_b64), 60)) + "\n"
        replies = [
            _json_response({"sha": "old-sha", "content": encoded}),
            _json_response({"content": {"sha": "new-sha"}}),
        ]
        urlopen = mock.Mock(side_effect=replies)
        store = digest.GitHubStateStore("owner/repo", "gh-token", branch="state", path="state.json")

        with mock.patch("urllib.request.urlopen", urlopen):
            loaded = store.load()
            self.assertEqual(loaded, saved_state)
            store.save({"seen_post_ids": ["10", "11"]})

        self.assertEqual(urlopen.call_count, 2)
        get_req = urlopen.call_args_list[0].args[0]
        self.assertEqual(get_req.get_method(), "GET")
        self.assertIn("/repos/owner/repo/contents/state.json?ref=state", get_req.full_url)
        self.assertEqual(get_req.get_header("Authorization"), "Bearer gh-token")

        put_req = urlopen.call_args_list[1].args[0]
        self.assertEqual(put_req.get_method(), "PUT")
        body = json.loads(put_req.data)
        self.assertEqual(body["sha"], "old-sha")
        self.assertEqual(body["branch"], "state")
        self.assertEqual(json.loads(base64.b64decode(body["content"])), {"seen_post_ids": ["10", "11"]})

    def test_github_state_store_bootstraps_orphan_branch_on_first_save(self):
        replies = [
            _http_error(404, {"message": "Not Found"}),  # GET contents -> missing
            _json_response({"id": 1}),                   # GET /repos/owner/repo -> accessible
            _http_error(404, {"message": "Not Found"}),  # GET ref/heads/state -> missing branch
            _json_response({"sha": "blob-sha"}, status=201),
            _json_response({"sha": "tree-sha"}, status=201),
            _json_response({"sha": "commit-sha"}, status=201),
            _json_response({"ref": "refs/heads/state"}, status=201),
        ]
        urlopen = mock.Mock(side_effect=replies)
        store = digest.GitHubStateStore("owner/repo", "gh-token", branch="state", path="state.json")

        with mock.patch("urllib.request.urlopen", urlopen):
            self.assertIsNone(store.load())
            store.save({"seen_post_ids": ["1"]})

        methods_and_urls = [(c.args[0].get_method(), c.args[0].full_url) for c in urlopen.call_args_list]
        self.assertEqual(methods_and_urls[3][0], "POST")
        self.assertTrue(methods_and_urls[3][1].endswith("/git/blobs"))
        self.assertTrue(methods_and_urls[4][1].endswith("/git/trees"))
        self.assertTrue(methods_and_urls[5][1].endswith("/git/commits"))
        commit_body = json.loads(urlopen.call_args_list[5].args[0].data)
        self.assertEqual(commit_body["parents"], [])
        self.assertTrue(methods_and_urls[6][1].endswith("/git/refs"))

    def test_github_state_store_inaccessible_repo_raises_instead_of_fresh_start(self):
        replies = [
            _http_error(404, {"message": "Not Found"}),  # GET contents
            _http_error(404, {"message": "Not Found"}),  # GET /repos/owner/repo
        ]
        store = digest.GitHubStateStore("owner/bad-repo", "gh-token")

        with mock.patch("urllib.request.urlopen", mock.Mock(side_effect=replies)):
            with self.assertRaises(digest.StateStoreError):
                store.load()

    def test_window_range_formats_same_day_interval(self):
        original = digest.DISPLAY_TZ
        digest.DISPLAY_TZ = "America/New_York"
        try:
            result = digest.format_window_range(
                datetime(2026, 9, 20, 10, 0, tzinfo=timezone.utc),
                datetime(2026, 9, 20, 16, 0, 4, tzinfo=timezone.utc),
            )
            subject = digest.format_subject_window(
                datetime(2026, 9, 20, 10, 0, tzinfo=timezone.utc),
                datetime(2026, 9, 20, 16, 0, 4, tzinfo=timezone.utc),
            )
        finally:
            digest.DISPLAY_TZ = original

        self.assertEqual(result, "Sep 20, 6:00 AM - 12:00 PM EDT (6.0 h)")
        self.assertEqual(subject, "Sep 20 06:00-12:00 EDT")

    def test_window_range_formats_cross_day_interval(self):
        original = digest.DISPLAY_TZ
        digest.DISPLAY_TZ = "America/New_York"
        try:
            result = digest.format_window_range(
                datetime(2026, 9, 20, 22, 0, tzinfo=timezone.utc),
                datetime(2026, 9, 21, 4, 0, tzinfo=timezone.utc),
            )
        finally:
            digest.DISPLAY_TZ = original

        self.assertEqual(result, "Sep 20, 6:00 PM - Sep 21, 12:00 AM EDT (6.0 h)")

    def test_empty_handles_file_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "handles.txt"
            path.write_text("# comments only\n", encoding="utf-8")

            with self.assertRaisesRegex(ValueError, "is empty"):
                digest.load_handles(path)

    def test_handles_file_keyword_exclusions(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "handles.txt"
            path.write_text(
                "# comment\n@Sama : church, Sunday service\nkarpathy\nylecun:\n",
                encoding="utf-8",
            )
            handles, excluded = digest.load_handles(path)

        self.assertEqual(handles, ["Sama", "karpathy", "ylecun"])
        self.assertEqual(set(excluded), {"sama"})

        items = [
            {"id": "1", "author": {"userName": "sama"}, "text": "Off to CHURCH."},
            {"id": "2", "author": {"userName": "sama"}, "text": "A sunday  service"},
            {"id": "3", "author": {"userName": "sama"}, "text": "Sunday service today"},
            {"id": "4", "author": {"userName": "sama"}, "text": "Reading Churchill"},
            {"id": "5", "author": {"userName": "karpathy"}, "text": "church"},
        ]
        posts, stats = digest.parse_post_items(
            items,
            set(),
            allowed_handles={"sama", "karpathy"},
            excluded_keywords=excluded,
        )

        self.assertEqual([post["id"] for post in posts], ["2", "4", "5"])
        self.assertEqual(stats["excluded_keyword"], 2)

    def test_fetch_handle_tweets_ignores_old_pinned_tweet_and_stops_at_window(self):
        window_start = datetime(2026, 9, 20, 6, 0, tzinfo=timezone.utc)
        page1 = {
            "tweets": [
                {"id": "pinned", "created_at": "2024-01-01T00:00:00Z"},
                {"id": "n1", "created_at": "2026-09-20T11:00:00Z"},
                {"id": "n2", "created_at": "2026-09-20T09:00:00Z"},
            ],
            "next_cursor": "cur-2",
            "has_more": True,
        }
        page2 = {
            "tweets": [
                {"id": "n3", "created_at": "2026-09-20T07:00:00Z"},
                {"id": "old", "created_at": "2026-09-20T05:00:00Z"},
            ],
            "next_cursor": "cur-3",
            "has_more": True,
        }
        urlopen = mock.Mock(side_effect=[_json_response(page1), _json_response(page2)])

        with mock.patch("urllib.request.urlopen", urlopen):
            tweets, truncated, calls = digest.fetch_handle_tweets(
                "naval", window_start, max_pages=5, api_key="secret-key"
            )

        self.assertEqual([t["id"] for t in tweets], ["pinned", "n1", "n2", "n3", "old"])
        self.assertFalse(truncated)
        self.assertEqual(calls, 2)
        req1 = urlopen.call_args_list[0].args[0]
        self.assertEqual(req1.get_header("Authorization"), "Bearer secret-key")
        self.assertNotIn("secret-key", req1.full_url)
        self.assertIn("username=naval", req1.full_url)
        req2 = urlopen.call_args_list[1].args[0]
        self.assertIn("cursor=cur-2", req2.full_url)

    def test_fetch_handle_tweets_stops_on_cyclic_cursor_and_flags_page_cap(self):
        window_start = datetime(2026, 9, 20, 6, 0, tzinfo=timezone.utc)
        # Cyclic cursor stops cleanly without truncation.
        cyclic = [
            _json_response({"tweets": [{"id": "1", "created_at": "2026-09-20T11:00:00Z"}], "next_cursor": "same"}),
            _json_response({"tweets": [{"id": "2", "created_at": "2026-09-20T10:00:00Z"}], "next_cursor": "same"}),
        ]
        with mock.patch("urllib.request.urlopen", mock.Mock(side_effect=cyclic)):
            tweets, truncated, calls = digest.fetch_handle_tweets("u", window_start, max_pages=5, api_key="k")
        self.assertEqual(calls, 2)
        self.assertFalse(truncated)
        self.assertEqual([t["id"] for t in tweets], ["1", "2"])

        # Reaching max_pages while still inside window_start flags truncated=True.
        capped = [
            _json_response({"tweets": [{"id": "1", "created_at": "2026-09-20T11:00:00Z"}], "next_cursor": "c2", "has_more": True}),
            _json_response({"tweets": [{"id": "2", "created_at": "2026-09-20T10:00:00Z"}], "next_cursor": "c3", "has_more": True}),
        ]
        with mock.patch("urllib.request.urlopen", mock.Mock(side_effect=capped)):
            _, truncated, calls = digest.fetch_handle_tweets("u", window_start, max_pages=2, api_key="k")
        self.assertEqual(calls, 2)
        self.assertTrue(truncated)

    def test_twitterapis_retries_503_and_fails_fast_on_401_402_and_nocredit_429(self):
        # Retry 503 using Retry-After header and succeed.
        replies = [
            _http_error(503, {"error": "upstream_unavailable"}, headers={"Retry-After": "3"}),
            _json_response({"tweets": [{"id": "ok"}]}),
        ]
        sleep = mock.Mock()
        with mock.patch("urllib.request.urlopen", mock.Mock(side_effect=replies)), \
                mock.patch("time.sleep", sleep):
            data = digest._twitterapis_get(digest.TWITTERAPIS_USER_TWEETS_URL, {"username": "a"}, api_key="k")
        self.assertEqual(data["tweets"][0]["id"], "ok")
        sleep.assert_called_once_with(3.0)

        # Fail fast on 401, 402, and 429 carrying top_up_url (no retries).
        for err in [
            _http_error(401, {"error": "unauthorized", "message": "Invalid key"}),
            _http_error(402, {"error": "insufficient_credits", "message": "Out of credits"}),
            _http_error(
                429,
                {
                    "error": "rate_limited",
                    "message": "No credits",
                    "top_up_url": "https://www.twitterapis.com/dashboard/buy-credits",
                },
            ),
        ]:
            urlopen = mock.Mock(side_effect=err)
            with mock.patch("urllib.request.urlopen", urlopen), mock.patch("time.sleep") as no_sleep:
                with self.assertRaises(digest.TwitterAPIsError) as ctx:
                    digest._twitterapis_get(digest.TWITTERAPIS_USER_TWEETS_URL, {"username": "a"}, api_key="k")
            self.assertTrue(ctx.exception.fatal)
            self.assertEqual(urlopen.call_count, 1)
            no_sleep.assert_not_called()

    def test_fetch_twitterapis_posts_handles_permanent_vs_transient_per_handle_errors(self):
        start = datetime(2026, 9, 20, 6, tzinfo=timezone.utc)
        end = datetime(2026, 9, 20, 12, tzinfo=timezone.utc)

        def fake_fetch(handle, _start, _max_pages, api_key=None):
            if handle == "good":
                return [{"id": "1"}], False, 1
            if handle == "gone":
                raise digest.TwitterAPIsError("HTTP 404: not_found", status_code=404, fatal=False)
            if handle == "flaky":
                raise digest.TwitterAPIsError("HTTP 503: busy", status_code=503, fatal=False)
            raise AssertionError(handle)

        # Permanent 404 warns without making the run partial.
        with mock.patch.object(digest, "fetch_handle_tweets", side_effect=fake_fetch):
            raw, warns, partial = digest.fetch_twitterapis_posts(["good", "gone"], start, end, 3)
        self.assertEqual(raw, [{"id": "1"}])
        self.assertTrue(any("@gone" in w for w in warns))
        self.assertIsNone(partial)

        # Transient 503 sets partial_message so the scan window holds.
        with mock.patch.object(digest, "fetch_handle_tweets", side_effect=fake_fetch):
            raw, warns, partial = digest.fetch_twitterapis_posts(["good", "flaky"], start, end, 3)
        self.assertEqual(raw, [{"id": "1"}])
        self.assertIn("@flaky", partial)

        # If every handle fails, raise TwitterAPIsError.
        with mock.patch.object(digest, "fetch_handle_tweets", side_effect=fake_fetch):
            with self.assertRaises(digest.TwitterAPIsError):
                digest.fetch_twitterapis_posts(["gone", "flaky"], start, end, 3)

    def test_fetch_twitterapis_usage_and_email_footer_parity(self):
        ok_reply = _json_response({"credits_remaining": 4.5, "credits_used": 0.5})
        with mock.patch("urllib.request.urlopen", mock.Mock(return_value=ok_reply)):
            usage, warnings = digest.fetch_twitterapis_usage(api_key="k")
        self.assertEqual(warnings, [])
        self.assertEqual(usage["remaining_usd"], 4.5)
        self.assertEqual(usage["used_usd"], 0.5)
        self.assertEqual(usage["bar_color"], "#1d9bf0")

        html = digest.render_html_template([], "2026-09-20", [], usage=usage)
        plain = digest.build_plain_digest([], "2026-09-20", [], usage=usage)
        self.assertIn("TwitterAPIs credits:", html)
        self.assertIn("$4.50 remaining", html)
        self.assertIn("($0.50 used)", html)
        self.assertIn("TwitterAPIs credits: $4.50 remaining ($0.50 used)", plain)

        # Low balance (< $0.25) turns red and emits warning.
        low_reply = _json_response({"credits_remaining": 0.18, "credits_used": 0.32})
        with mock.patch("urllib.request.urlopen", mock.Mock(return_value=low_reply)):
            low_usage, low_warnings = digest.fetch_twitterapis_usage(api_key="k")
        self.assertEqual(low_usage["bar_color"], "#f4212e")
        self.assertEqual(len(low_warnings), 1)
        self.assertIn("$0.18 remaining", low_warnings[0])

    def test_subject_flags_empty_scrape_below_scraper_error(self):
        self.assertEqual(
            digest.subject_line([], None, "replay", scrape_empty=True),
            "X Digest - Scraper Returned Nothing (replay)",
        )
        self.assertEqual(
            digest.subject_line([], "boom", "replay", scrape_empty=True),
            "X Digest - Scraper Error (replay)",
        )

    def _run_sliding_main(
        self, raw_items, seen_ids, handles=(["user1"], {}), fetch_warnings=None, partial=None
    ):
        last_end = datetime(2026, 9, 20, 6, tzinfo=timezone.utc)
        initial_state = {
            "seen_post_ids": list(seen_ids),
            "run_metadata": {"window_end": last_end.isoformat()},
        }
        store = FakeStateStore(initial_state)
        env = {
            "TWITTERAPIS_KEY": "k",
            "GMAIL_USER": "u",
            "GMAIL_APP_PASS": "p",
            "RECIPIENT_EMAIL": "r",
        }
        send_email = mock.Mock(return_value=True)
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(sys, "argv", ["digest.py"]), \
                mock.patch.multiple(
                    digest,
                    create_state_store=mock.Mock(return_value=store),
                    load_handles=mock.Mock(return_value=handles),
                    fetch_twitterapis_posts=mock.Mock(
                        return_value=(raw_items, fetch_warnings or [], partial)
                    ),
                    fetch_twitterapis_usage=mock.Mock(return_value=(None, [])),
                    send_email=send_email,
                ):
            digest.main()
        return send_email, store

    def test_empty_scrape_is_flagged_and_does_not_advance_window(self):
        send_email, store = self._run_sliding_main([], [])

        kwargs = send_email.call_args.kwargs
        self.assertTrue(kwargs["scrape_empty"])
        self.assertTrue(any("returned no items" in w for w in kwargs["warnings"]))
        self.assertIsNone(store.saved)

    def test_quiet_scrape_with_items_still_advances_window(self):
        # Items came back but were all seen before: zero new posts, healthy API.
        send_email, store = self._run_sliding_main([{"id": "1"}], ["1"])

        self.assertFalse(send_email.call_args.kwargs["scrape_empty"])
        self.assertIsNotNone(store.saved)
        self.assertNotEqual(
            store.saved["run_metadata"]["window_end"], "2026-09-20T06:00:00+00:00"
        )

    def test_partial_scrape_sends_posts_but_does_not_advance_window(self):
        item = {
            "id": "1",
            "author": {"username": "user1"},
            "text": "Hello",
            "created_at": "2026-09-20T12:00:00Z",
        }
        send_email, store = self._run_sliding_main(
            [item], [], partial="@user2 (HTTP 503: busy)"
        )

        self.assertEqual([post["id"] for post in send_email.call_args.args[0]], ["1"])
        self.assertTrue(
            any(
                "@user2" in w and "not moved forward" in w
                for w in send_email.call_args.kwargs["warnings"]
            )
        )
        # Seen IDs are persisted, while run_metadata stays at the previous window_end.
        self.assertEqual(store.saved["seen_post_ids"], ["1"])
        self.assertEqual(
            store.saved["run_metadata"]["window_end"], "2026-09-20T06:00:00+00:00"
        )

    def test_input_file_replay_skips_api_and_does_not_advance_window(self):
        with tempfile.TemporaryDirectory() as directory:
            raw_path = Path(directory) / "raw.json"
            raw_path.write_text(
                json.dumps([{"id": "42", "author": {"username": "user1"}, "text": "Saved post"}]),
                encoding="utf-8",
            )
            store = FakeStateStore(
                {"seen_post_ids": [], "run_metadata": {"window_end": "2026-09-20T06:00:00+00:00"}}
            )
            env = {"GMAIL_USER": "u", "GMAIL_APP_PASS": "p", "RECIPIENT_EMAIL": "r"}
            send_email = mock.Mock(return_value=True)
            fetch_mock = mock.Mock()
            with mock.patch.dict(os.environ, env, clear=True), \
                    mock.patch.object(sys, "argv", ["digest.py", "--input-file", str(raw_path)]), \
                    mock.patch.multiple(
                        digest,
                        TWITTERAPIS_KEY=None,
                        create_state_store=mock.Mock(return_value=store),
                        load_handles=mock.Mock(return_value=(["user1"], {})),
                        fetch_twitterapis_posts=fetch_mock,
                        send_email=send_email,
                    ):
                digest.main()

        fetch_mock.assert_not_called()
        self.assertEqual([p["id"] for p in send_email.call_args.args[0]], ["42"])
        self.assertEqual(store.saved["seen_post_ids"], ["42"])
        self.assertEqual(
            store.saved["run_metadata"]["window_end"], "2026-09-20T06:00:00+00:00"
        )

    def test_state_store_read_failure_sends_error_email_before_scraping(self):
        class BrokenLoadStore:
            def load(self):
                raise digest.StateStoreError("GitHub 500")

        env = {
            "TWITTERAPIS_KEY": "k",
            "GMAIL_USER": "u",
            "GMAIL_APP_PASS": "p",
            "RECIPIENT_EMAIL": "r",
        }
        send_email = mock.Mock(return_value=True)
        fetch_mock = mock.Mock()
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(sys, "argv", ["digest.py"]), \
                mock.patch.multiple(
                    digest,
                    create_state_store=mock.Mock(return_value=BrokenLoadStore()),
                    fetch_twitterapis_posts=fetch_mock,
                    fetch_twitterapis_usage=mock.Mock(return_value=(None, [])),
                    send_email=send_email,
                ):
            with self.assertRaises(SystemExit) as ctx:
                digest.main()

        self.assertEqual(ctx.exception.code, 1)
        fetch_mock.assert_not_called()
        self.assertIn("State store unavailable", send_email.call_args.kwargs["scrape_error"])

    def test_state_save_failure_after_send_exits_nonzero(self):
        class BrokenSaveStore:
            def load(self):
                return {"seen_post_ids": [], "run_metadata": {"window_end": "2026-09-20T06:00:00+00:00"}}

            def save(self, _state):
                raise digest.StateStoreError("disk full")

        env = {
            "TWITTERAPIS_KEY": "k",
            "GMAIL_USER": "u",
            "GMAIL_APP_PASS": "p",
            "RECIPIENT_EMAIL": "r",
        }
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(sys, "argv", ["digest.py"]), \
                mock.patch.multiple(
                    digest,
                    create_state_store=mock.Mock(return_value=BrokenSaveStore()),
                    load_handles=mock.Mock(return_value=(["user1"], {})),
                    fetch_twitterapis_posts=mock.Mock(return_value=([{"id": "1"}], [], None)),
                    fetch_twitterapis_usage=mock.Mock(return_value=(None, [])),
                    send_email=mock.Mock(return_value=True),
                ):
            with self.assertRaises(SystemExit) as ctx:
                digest.main()

        self.assertEqual(ctx.exception.code, 1)

    def test_keyword_hidden_count_shows_in_scan_window_line(self):
        item = {"id": "1", "author": {"userName": "user1"}, "text": "Church today"}
        handles = (["user1"], {"user1": re.compile("church", re.IGNORECASE)})
        send_email, _ = self._run_sliding_main([item], [], handles=handles)

        self.assertTrue(
            send_email.call_args.kwargs["window_str"].endswith(
                ", 1 hidden by keyword rules"
            )
        )

    def test_parser_keeps_quoted_post_and_flags_short_quotes(self):
        quoted = {"author": {"username": "other"}, "text": "Thatâ€™s “it” &amp; 🔥"}
        items = [
            {
                "id": "short", "author": {"username": "user1"}, "text": "So true https://t.co/a",
                "isQuoteStatus": True, "quoted_tweet": quoted, "likeCount": 5, "viewCount": 100,
            },
            {
                "id": "long", "author": {"username": "user1"}, "text": "word " * 40,
                "isQuoteStatus": True, "quoted_tweet": quoted, "likeCount": 1, "viewCount": 0,
            },
            {"id": "plain", "author": {"username": "user1"}, "text": "Hi"},
        ]

        posts, stats = digest.parse_post_items(items, set(), allowed_handles={"user1"})

        short, long_, plain = posts
        self.assertEqual(
            short["quoted"],
            {"author": "other", "text": "That’s “it” & 🔥", "snippet": "That’s “it” & 🔥"},
        )
        self.assertTrue(short["short_quote"])
        self.assertFalse(long_["short_quote"])
        self.assertFalse(plain["short_quote"])
        self.assertIsNone(plain["quoted"])
        self.assertEqual(short["like_rate"], 0.05)
        self.assertEqual(long_["like_rate"], 0.0)
        self.assertEqual(stats["no_view_count"], 1)
        self.assertEqual(len(long_["snippet"]), digest.SNIPPET_CHARS)
        self.assertTrue(long_["snippet"].endswith("…"))

    def _post(self, pid, author="user1", **extra):
        return {
            "id": pid, "author": author, "text": f"text {pid}", "url": f"https://x.com/{author}/status/{pid}",
            "links": [], "created_at": None, "time_str": "", "quoted": None,
            "short_quote": False, "like_rate": 0.0, "snippet": f"text {pid}", **extra,
        }

    def test_pick_top_posts_caps_each_author_by_like_rate(self):
        posts = [self._post(str(i), like_rate=i / 100) for i in range(5)]
        posts.append(self._post("quote", like_rate=1.0, short_quote=True))
        posts.append(self._post("solo", author="user2"))

        top, rest = digest.pick_top_posts(posts)

        self.assertEqual([p["id"] for p in top], ["2", "3", "4", "solo"])
        self.assertEqual([p["id"] for p in rest], ["0", "1", "quote"])

    def test_pick_top_posts_falls_back_to_likes_when_views_missing(self):
        posts = [
            self._post("a", has_views=False, likes=10, like_rate=0.0),
            self._post("b", has_views=False, likes=90, like_rate=0.0),
            self._post("c", has_views=False, likes=50, like_rate=0.0),
            self._post("d", has_views=False, likes=70, like_rate=0.0),
        ]

        top, rest = digest.pick_top_posts(posts)

        self.assertEqual({p["id"] for p in top}, {"b", "c", "d"})
        self.assertEqual([p["id"] for p in rest], ["a"])

    def test_pick_top_posts_ranks_by_relevance_first(self):
        posts = [
            self._post("viral-offtopic", like_rate=0.9, relevance=1),
            self._post("on-topic", like_rate=0.01, relevance=5),
            self._post("unscored", like_rate=0.5),
            self._post("loose", like_rate=0.2, relevance=3),
            self._post("loose-low", like_rate=0.1, relevance=3),
        ]

        top, rest = digest.pick_top_posts(posts)

        self.assertEqual({p["id"] for p in top}, {"on-topic", "unscored", "loose"})
        self.assertEqual({p["id"] for p in rest}, {"viral-offtopic", "loose-low"})

    def test_email_bodies_show_quotes_and_more_posts(self):
        quoted = {"author": "other", "text": "That’s “it” 🔥", "snippet": "That’s “it” 🔥"}
        posts = [self._post(str(i), like_rate=i / 100, quoted=quoted) for i in range(4)]

        top, rest = digest.pick_top_posts(posts)
        groups = digest.group_posts_by_author(top)
        html = digest.render_html_template(posts, "2026-09-20", groups, more_posts=rest)
        plain = digest.build_plain_digest(posts, "2026-09-20", groups, more_posts=rest)

        self.assertIn("That’s “it” 🔥", html)
        self.assertIn("More posts (1)", html)
        self.assertIn("https://x.com/user1/status/0", html)
        self.assertIn("  > @other: That’s “it” 🔥", plain)
        self.assertIn("-- More posts (1) --", plain)
        self.assertIn("  @user1: text 0 (quoting @other: That’s “it” 🔥)", plain)
        self.assertIn("(quoting @other: That’s “it” 🔥)</span>", html)
        self.assertEqual(
            digest.subject_line(posts, None, "w"), "X Digest - 4 New Posts (w)"
        )

    def _gemini_reply(self, scores):
        text = json.dumps([{"index": i, "score": s} for i, s in scores.items()])
        body = {"candidates": [{"content": {"parts": [{"text": text}]}}]}
        return io.BytesIO(json.dumps(body).encode("utf-8"))

    def _score(self, posts, urlopen, interests="# comment\nAI models\n"):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory, "interests.txt")
            path.write_text(interests, encoding="utf-8")
            with mock.patch.multiple(digest, GEMINI_API_KEY="key", INTERESTS_FILE=str(path)), \
                    mock.patch("urllib.request.urlopen", urlopen):
                return digest.score_posts(posts)

    def test_score_posts_batches_and_retries_missed_posts(self):
        posts = [self._post(str(i)) for i in range(12)]
        replies = [
            self._gemini_reply({i: 4 for i in range(10) if i != 3}),  # misses index 3
            self._gemini_reply({0: 2}),  # 1-item retry for post 3
            self._gemini_reply({0: 5, 1: 9}),  # 9 is out of range
            self._gemini_reply({0: 1}),  # 1-item retry for post 11
        ]
        urlopen = mock.Mock(side_effect=replies)

        warning = self._score(posts, urlopen)

        self.assertIsNone(warning)
        self.assertEqual(urlopen.call_count, 4)
        self.assertEqual([p["relevance"] for p in posts[:4]], [4, 4, 4, 2])
        self.assertEqual([p["relevance"] for p in posts[10:]], [5, 1])
        request = urlopen.call_args_list[0].args[0]
        self.assertEqual(request.get_header("X-goog-api-key"), "key")
        self.assertNotIn("key", request.full_url)
        prompt = json.loads(request.data)["contents"][0]["parts"][0]["text"]
        self.assertIn("AI models", prompt)
        self.assertNotIn("# comment", prompt)

    def test_score_posts_failure_warns_and_keeps_every_post(self):
        posts = [self._post(str(i)) for i in range(3)]
        urlopen = mock.Mock(side_effect=urllib.error.URLError("down"))

        warning = self._score(posts, urlopen)

        self.assertIn("missing for 3 of 3 posts", warning)
        self.assertIn("URLError", warning)
        self.assertEqual(urlopen.call_count, 1)
        self.assertFalse(any("relevance" in p for p in posts))
        top, rest = digest.pick_top_posts(posts)
        self.assertEqual(len(top) + len(rest), 3)

    def test_score_posts_is_off_without_key_and_warns_without_interests(self):
        urlopen = mock.Mock()
        with mock.patch.object(digest, "GEMINI_API_KEY", None), \
                mock.patch("urllib.request.urlopen", urlopen):
            self.assertIsNone(digest.score_posts([self._post("1")]))
        urlopen.assert_not_called()

        warning = self._score([self._post("1")], urlopen, interests="# only a comment\n")
        self.assertIn("no interests", warning)
        # Short quotes never make top picks, so they are not worth a request.
        self.assertIsNone(self._score([self._post("q", short_quote=True)], urlopen))
        urlopen.assert_not_called()


if __name__ == "__main__":
    unittest.main()
