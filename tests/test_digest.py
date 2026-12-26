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


class FakeKeyValueStore:
    def __init__(self, value=None):
        self.value = value
        self.saved = None

    def get_record(self, _key):
        return {"value": self.value} if self.value is not None else None

    def set_record(self, _key, value):
        self.saved = value


class DigestTests(unittest.TestCase):
    def test_previous_utc_day_uses_calendar_boundaries(self):
        now = datetime(2026, 9, 20, 14, 16, tzinfo=timezone.utc)

        start, end = digest.previous_utc_day(now)

        self.assertEqual(start, datetime(2026, 9, 19, tzinfo=timezone.utc))
        self.assertEqual(end, datetime(2026, 9, 20, tzinfo=timezone.utc))

    def test_search_terms_use_second_precision_epochs(self):
        start = datetime(2026, 9, 20, 6, 0, 12, tzinfo=timezone.utc)
        end = datetime(2026, 9, 20, 12, 0, 4, tzinfo=timezone.utc)

        terms = digest.build_search_terms(
            [f"user{i}" for i in range(9)], start, end
        )

        self.assertEqual(len(terms), 2)
        since = int(start.timestamp())
        until = int(end.timestamp())
        self.assertTrue(all(f"since_time:{since}" in term for term in terms))
        self.assertTrue(all(f"until_time:{until}" in term for term in terms))
        self.assertIn("from:user8", terms[1])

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
            {"emoji_only": 3, "unmonitored": 2, "bad_timestamp": 1, "outside_window": 4}
        )

        self.assertEqual(len(warnings), 2)
        self.assertIn("2 scraped item(s)", warnings[0])
        self.assertIn("1 scraped item(s)", warnings[1])
        self.assertEqual(digest.drift_warnings({"emoji_only": 5, "outside_window": 2}), [])

    def test_max_items_budget_is_a_hard_90(self):
        # Hard total per run, whatever the handle count or window length: the
        # free Apify plan allows 100 results per run, so 90 leaves a margin.
        self.assertEqual(digest.MAX_ITEMS_PER_RUN, 90)
        self.assertEqual(digest.max_items_budget(), 90)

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

    def test_run_metadata_round_trip(self):
        store = FakeKeyValueStore()
        window_start = datetime(2026, 9, 20, 6, tzinfo=timezone.utc)
        window_end = datetime(2026, 9, 20, 12, tzinfo=timezone.utc)

        digest.save_run_metadata(store, window_start, window_end, window_end, window_end)
        store.value = store.saved

        metadata = digest.load_run_metadata(store)
        self.assertEqual(metadata["window_end"], window_end)

    def test_run_metadata_missing_or_malformed_is_first_run(self):
        self.assertIsNone(digest.load_run_metadata(FakeKeyValueStore()))
        self.assertIsNone(digest.load_run_metadata(FakeKeyValueStore(value=["not", "a", "dict"])))
        self.assertIsNone(digest.load_run_metadata(FakeKeyValueStore(value={"window_end": "garbage"})))

    def test_run_metadata_api_failure_raises(self):
        class BrokenStore:
            def get_record(self, _key):
                raise ConnectionError("boom")

        with self.assertRaises(digest.StateStoreError):
            digest.load_run_metadata(BrokenStore())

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

    def test_state_store_api_failure_raises_instead_of_wiping_state(self):
        class BrokenStore:
            def get_record(self, _key):
                raise ConnectionError("boom")

        with self.assertRaises(digest.StateStoreError):
            digest.load_seen_ids(BrokenStore())

    def test_seen_ids_keep_order_and_prune_oldest(self):
        store = FakeKeyValueStore(["2", "1", "2"])
        self.assertEqual(digest.load_seen_ids(store), ["2", "1"])

        digest.save_seen_ids(store, (str(index) for index in range(1002)))

        self.assertEqual(len(store.saved), 1000)
        self.assertEqual(store.saved[0], "2")
        self.assertEqual(store.saved[-1], "1001")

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

    def test_scrape_uses_actor_default_build(self):
        # The actor's own defaults pick its build and memory; retweets stay out.
        # apisamurai takes a top-level excludeRetweets boolean (xquik used
        # tweetTypes), sorts Top so the cap keeps the most-engaged posts, and
        # caps maxItems per search term, not per run.
        calls = []

        class FakeActor:
            def call(self, run_input=None, run_timeout=None, wait_duration=None, **kwargs):
                calls.append({"run_input": run_input, **kwargs})
                return {"defaultDatasetId": "ds1"}

        class FakeClient:
            def __init__(self):
                self.actor_name = None

            def actor(self, name):
                self.actor_name = name
                return FakeActor()

        start = datetime(2026, 9, 20, 6, tzinfo=timezone.utc)
        end = datetime(2026, 9, 20, 12, tzinfo=timezone.utc)
        client = FakeClient()

        dataset_id, unread = digest.trigger_apify_scrape(
            client, ["user1"], start, end, 30
        )

        self.assertEqual(dataset_id, "ds1")
        self.assertIsNone(unread)
        self.assertEqual(client.actor_name, "apisamurai/x-twitter-scraper")
        self.assertNotIn("build", calls[0])
        self.assertNotIn("memory_mbytes", calls[0])
        self.assertEqual(
            calls[0]["run_input"],
            {
                "searchTerms": [
                    "(from:user1) -filter:replies "
                    f"since_time:{int(start.timestamp())} until_time:{int(end.timestamp())}"
                ],
                "maxItems": 30,
                "sort": "Top",
                "excludeRetweets": True,
            },
        )
        self.assertNotIn("tweetTypes", calls[0]["run_input"])

    def test_scrape_splits_run_cap_across_search_terms(self):
        # maxItems is per search term on apisamurai: 90 total over 2 terms is
        # 45 per term, so the run total stays under the free-plan 100 cap.
        calls = []

        class FakeActor:
            def call(self, run_input=None, run_timeout=None, wait_duration=None, **kwargs):
                calls.append(run_input)
                return {"defaultDatasetId": "ds1"}

        class FakeClient:
            def actor(self, _name):
                return FakeActor()

        start = datetime(2026, 9, 20, 6, tzinfo=timezone.utc)
        end = datetime(2026, 9, 20, 12, tzinfo=timezone.utc)

        digest.trigger_apify_scrape(
            FakeClient(), [f"user{i}" for i in range(9)], start, end, 90
        )

        self.assertEqual(len(calls[0]["searchTerms"]), 2)
        self.assertEqual(calls[0]["maxItems"], 45)

    def test_partial_actor_run_reports_unread_accounts(self):
        # Shapes from real xquik runs: busy targets give "partial"; a protected
        # account alone still gives "complete". Apisamurai writes a SUMMARY
        # record instead: "provider error" / "spending limit" / "free plan
        # limit" mean posts are missing, while "limit reached" is the result
        # cap doing its job and is not a partial run.
        reports = {
            "busy": {"outcome": "partial"},
            "ok": {"outcome": "complete"},
            "summary-bad": {"inputs": [{"stopped": "provider error"}]},
            "summary-free": {"inputs": [{"stopped": "free plan limit"}]},
            "summary-limit": {"inputs": [{"stopped": "limit reached"}]},
        }

        class FakeClient:
            def key_value_store(self, store_id):
                return FakeKeyValueStore(reports.get(store_id))

        busy_run = mock.Mock(
            default_key_value_store_id="busy",
            status_message="Xquik was busy, so 1 target failed.",
        )  # apify-client 3.x model
        ok_run = {"defaultKeyValueStoreId": "ok", "statusMessage": "Finished."}
        old_build_run = {"defaultKeyValueStoreId": "none", "statusMessage": "Finished."}
        summary_bad_run = mock.Mock(
            default_key_value_store_id="summary-bad",
            status_message="Some inputs failed.",
        )
        summary_free_run = {"defaultKeyValueStoreId": "summary-free", "statusMessage": ""}
        summary_limit_run = {"defaultKeyValueStoreId": "summary-limit", "statusMessage": "Finished."}

        self.assertEqual(
            digest.unread_accounts_message(FakeClient(), busy_run),
            "Xquik was busy, so 1 target failed.",
        )
        self.assertIsNone(digest.unread_accounts_message(FakeClient(), ok_run))
        self.assertIsNone(digest.unread_accounts_message(FakeClient(), old_build_run))
        self.assertEqual(
            digest.unread_accounts_message(FakeClient(), summary_bad_run),
            "Some inputs failed.",
        )
        self.assertEqual(
            digest.unread_accounts_message(FakeClient(), summary_free_run),
            "Run stopped early (see the actor run's SUMMARY record).",
        )
        self.assertIsNone(digest.unread_accounts_message(FakeClient(), summary_limit_run))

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
        self, raw_items, seen_ids, handles=(["user1"], {}), scrape=("ds1", None)
    ):
        last_end = datetime(2026, 9, 20, 6, tzinfo=timezone.utc)
        env = {
            "APIFY_TOKEN": "t",
            "GMAIL_USER": "u",
            "GMAIL_APP_PASS": "p",
            "RECIPIENT_EMAIL": "r",
        }
        send_email = mock.Mock(return_value=True)
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(sys, "argv", ["digest.py"]), \
                mock.patch.multiple(
                    digest,
                    ApifyClient=mock.DEFAULT,
                    get_state_store_client=mock.DEFAULT,
                    load_seen_ids=mock.Mock(return_value=seen_ids),
                    load_run_metadata=mock.Mock(return_value={"window_end": last_end}),
                    load_handles=mock.Mock(return_value=handles),
                    trigger_apify_scrape=mock.Mock(return_value=scrape),
                    fetch_dataset_items=mock.Mock(return_value=raw_items),
                    fetch_apify_usage=mock.Mock(return_value=(None, None)),
                    send_email=send_email,
                    save_seen_ids=mock.DEFAULT,
                    save_run_metadata=mock.DEFAULT,
                ) as mocks:
            digest.main()
        return send_email, mocks["save_run_metadata"]

    def test_empty_scrape_is_flagged_and_does_not_advance_window(self):
        send_email, save_run_metadata = self._run_sliding_main([], [])

        kwargs = send_email.call_args.kwargs
        self.assertTrue(kwargs["scrape_empty"])
        self.assertTrue(any("returned no items" in w for w in kwargs["warnings"]))
        save_run_metadata.assert_not_called()

    def test_quiet_scrape_with_items_still_advances_window(self):
        # Items came back but were all seen before: zero new posts, healthy actor.
        send_email, save_run_metadata = self._run_sliding_main([{"id": "1"}], ["1"])

        self.assertFalse(send_email.call_args.kwargs["scrape_empty"])
        save_run_metadata.assert_called_once()

    def test_cap_hit_run_warns_but_still_advances_window(self):
        # A full 90-item cap means posts may be missing, but the run itself
        # was healthy: the window advances instead of rescanning the interval
        # forever. (An empty or partial run holds the window; see the tests
        # either side of this one.)
        items = [
            {
                "id": str(i),
                "author": {"userName": "user1"},
                "text": f"post {i}",
                "createdAt": "2026-09-20T08:00:00Z",
            }
            for i in range(90)
        ]
        send_email, save_run_metadata = self._run_sliding_main(items, [])

        self.assertTrue(
            any("full result cap of 90 items" in w for w in send_email.call_args.kwargs["warnings"])
        )
        save_run_metadata.assert_called_once()

    def test_partial_scrape_sends_posts_but_does_not_advance_window(self):
        # Dec 18 2026: 1 post came back while most accounts got HTTP 503; the
        # advanced window then skipped 16 hours of posts.
        item = {
            "id": "1",
            "author": {"userName": "user1"},
            "text": "Hello",
            "createdAt": "2026-09-20T12:00:00Z",
        }
        send_email, save_run_metadata = self._run_sliding_main(
            [item], [], scrape=("ds1", "Xquik was busy, so 1 target failed.")
        )

        self.assertEqual([post["id"] for post in send_email.call_args.args[0]], ["1"])
        self.assertTrue(
            any(
                "Xquik was busy" in w and "not moved forward" in w
                for w in send_email.call_args.kwargs["warnings"]
            )
        )
        save_run_metadata.assert_not_called()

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

    def test_email_bodies_show_quotes_and_top_picks_only(self):
        # No "More posts" list: the rest are marked seen at parse time but
        # never rendered.
        quoted = {"author": "other", "text": "That’s “it” 🔥", "snippet": "That’s “it” 🔥"}
        posts = [self._post(str(i), like_rate=i / 100, quoted=quoted) for i in range(4)]

        top, rest = digest.pick_top_posts(posts)
        self.assertEqual(len(rest), 1)
        groups = digest.group_posts_by_author(top)
        html = digest.render_html_template(posts, "2026-09-20", groups)
        plain = digest.build_plain_digest(posts, "2026-09-20", groups)

        self.assertIn("That’s “it” 🔥", html)
        self.assertNotIn("More posts", html)
        self.assertNotIn("More posts", plain)
        self.assertIn("https://x.com/user1/status/2", html)
        self.assertNotIn("https://x.com/user1/status/0", html)
        self.assertNotIn("https://x.com/user1/status/0", plain)
        self.assertIn("  > @other: That’s “it” 🔥", plain)
        self.assertEqual(
            digest.subject_line(posts, None, "w"), "X Digest - 4 New Posts (w)"
        )

    def test_parser_accepts_apisamurai_like_and_view_fields(self):
        items = [
            {
                "id": "a",
                "author": {"userName": "sama"},
                "text": "Apisamurai row",
                "likes": 50,
                "views": 1000,
            },
            {
                "id": "b",
                "author": {"userName": "sama"},
                "text": "No views",
                "likes": 5,
            },
        ]

        posts, stats = digest.parse_post_items(items, set(), allowed_handles={"sama"})

        self.assertEqual(posts[0]["like_rate"], 0.05)
        self.assertEqual(posts[1]["like_rate"], 0.0)
        self.assertEqual(stats["no_view_count"], 1)

    def test_large_run_marks_every_post_seen_but_renders_only_top_picks(self):
        # 120 parsed posts (4 authors x 30): all 120 IDs are remembered, only
        # 3 per author render, and there is no More section.
        items = []
        for author in ("user1", "user2", "user3", "user4"):
            for i in range(30):
                items.append({
                    "id": f"{author}-{i}",
                    "author": {"userName": author},
                    "text": f"post {author}-{i}",
                    "likeCount": i,
                    "viewCount": 100,
                })
        seen_ids = set()

        posts, _ = digest.parse_post_items(items, seen_ids, allowed_handles={"user1", "user2", "user3", "user4"})

        self.assertEqual(len(posts), 120)
        self.assertEqual(len(seen_ids), 120)
        top, rest = digest.pick_top_posts(posts)
        self.assertEqual(len(top), 12)
        self.assertEqual(len(rest), 108)
        groups = digest.group_posts_by_author(top)
        html = digest.render_html_template(posts, "2026-09-20", groups)
        plain = digest.build_plain_digest(posts, "2026-09-20", groups)
        self.assertNotIn("More posts", html)
        self.assertNotIn("More posts", plain)
        self.assertIn("https://x.com/user1/status/user1-29", html)
        self.assertNotIn("https://x.com/user1/status/user1-0", html)
        self.assertNotIn("https://x.com/user1/status/user1-0", plain)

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
