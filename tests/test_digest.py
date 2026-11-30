import asyncio
import base64
import importlib
import io
import json
import os
import runpy
import sys
import unittest
from contextlib import chdir, redirect_stderr
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import dedup
import presets


ROOT = Path(__file__).resolve().parents[1]
ARTICLE = "https://example.invalid/croft-manor"
FIXTURE_ENV = {"RESEND_API_KEY": "fixture", "ANTHROPIC_API_KEY": "fixture"}


class HistoryTests(unittest.TestCase):
    def test_example_config_builds_a_profile_and_accepts_sender_override(self):
        with patch.dict(os.environ, {"FROM_EMAIL": "sender@example.invalid"}, clear=True):
            settings = runpy.run_path(str(ROOT / "config.example.py"))
        self.assertEqual(settings["FROM_EMAIL"], "sender@example.invalid")
        self.assertTrue(settings["SECTIONS"])
        self.assertTrue(settings["SEARCH_QUERIES"])
        self.assertTrue(settings["FEEDS"])
        self.assertGreaterEqual(settings["FEED_LOOKBACK_HOURS"], 24)

    def test_tracks_recent_urls_and_purges_expired_history(self):
        with TemporaryDirectory() as directory:
            with patch.object(dedup, "DB_PATH", str(Path(directory) / "history" / "test.db")):
                self.assertFalse(dedup.is_duplicate(""))
                self.assertEqual(dedup.is_duplicate_batch([""]), set())
                dedup.mark_sent([])
                self.assertFalse(dedup.is_duplicate(ARTICLE))
                dedup.mark_sent([ARTICLE, ""])
                self.assertTrue(dedup.is_duplicate(ARTICLE))
                self.assertEqual(dedup.is_duplicate_batch([ARTICLE, "other", ""]), {ARTICLE})
                connection = dedup._get_conn()
                try:
                    past = (datetime.now(UTC) - timedelta(days=31)).replace(tzinfo=None).isoformat()
                    connection.execute("UPDATE sent_items SET sent_at = ?", (past,))
                    connection.commit()
                    self.assertFalse(dedup.is_duplicate(ARTICLE))
                    dedup.purge_old()
                    self.assertEqual(connection.execute("SELECT count(*) FROM sent_items").fetchone(), (0,))
                finally:
                    connection.close()

    def test_profile_preserves_custom_topics_and_deduplicates_packs(self):
        context, sections, queries, feeds, fallbacks = presets.assemble({
            "who": "Croft Manor", "jurisdictions": ["uk", "UK", "XX"],
            "topics": ["AI in accounting practice", "Archive catalogues"],
            "watch_for": "New catalogue entries",
        })
        self.assertIn("Croft Manor", context)
        self.assertIn("Archive catalogues", sections)
        self.assertIn("Archive catalogues news for accountants", queries)
        self.assertEqual(queries[-1], "New catalogue entries")
        self.assertEqual(queries, list(dict.fromkeys(queries)))
        urls = [url for group in feeds.values() for url in group]
        self.assertEqual(len(urls), len(set(urls)))
        self.assertLessEqual(fallbacks.keys(), set(urls))
        self.assertIn("no specific jurisdiction", presets.assemble({})[0])


class DigestTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.config = ModuleType("config")
        vars(cls.config).update({
            "APP_NAME": "Fixture digest", "TIMEZONE": "UTC", "SCHEDULE_HOUR": 8, "SCHEDULE_MINUTE": 15,
            "FROM_EMAIL": "sender@example.invalid", "RECIPIENTS": ["daily@example.invalid"],
            "ALERT_RECIPIENTS": ["alerts@example.invalid"], "SECTIONS": ["Catalogue", "Other"],
            "FEEDS": {}, "SCORING_COOLDOWN_SECONDS": 0, "SEARCH_DELAY_SECONDS": 0,
            "SEARCH_QUERIES": ["catalogue", "library"], "SEARCH_MODEL": "fixture-model",
            "SCORING_MODEL": "fixture-model", "CONTEXT": "Private test fixture",
        })
        with (
            patch.dict(sys.modules, config=cls.config),
            TemporaryDirectory() as directory,
            chdir(directory),
            patch.dict(os.environ, DIGEST_CONFIG_B64=base64.b64encode(b"# Fixture config\n").decode()),
        ):
            cls.digest = importlib.import_module("main")
            cls.email = importlib.import_module("email_builder")
            cls.search = importlib.import_module("web_searcher")
            cls.scorer = importlib.import_module("scorer")
            cls.feeds = importlib.import_module("feed_fetcher")

    def test_missing_configuration_fails_before_importing_services(self):
        with (
            TemporaryDirectory() as directory,
            chdir(directory),
            patch.dict(os.environ, clear=True),
            redirect_stderr(io.StringIO()) as error,
            self.assertRaises(SystemExit) as exit_status,
        ):
            runpy.run_path(str(ROOT / "main.py"), run_name="__main__")
        self.assertEqual(exit_status.exception.code, 1)
        self.assertIn("No config.py found", error.getvalue())

    def test_script_entry_point_validates_keys(self):
        with (
            TemporaryDirectory() as directory,
            chdir(directory),
            patch.dict(sys.modules, config=self.config),
            patch.dict(os.environ, clear=True),
            self.assertRaises(SystemExit) as exit_status,
        ):
            Path("config.py").write_text("# Fixture configuration\n", encoding="utf-8")
            runpy.run_path(str(ROOT / "main.py"), run_name="__main__")
        self.assertEqual(exit_status.exception.code, 1)

    def test_feed_filters_missing_stale_and_invalid_entries(self):
        feed_url = "https://github.com/example/archive/releases.atom"
        entry = self.feeds.feedparser.FeedParserDict
        entries = [
            entry(title="Published", link=ARTICLE, published_parsed=(2026, 11, 30, 0, 0, 0)),
            entry(title="Updated", link=ARTICLE, updated_parsed=(2026, 11, 30, 0, 0, 0)),
            entry(title="Older", link=ARTICLE, published_parsed=(2020, 1, 1, 0, 0, 0)),
            entry(title="Invalid", link=ARTICLE, published_parsed=(2026, 13, 1, 0, 0, 0)),
            entry(title="Undated", link=ARTICLE),
            entry(title="No link"),
        ]

        session = MagicMock()
        response = session.get.return_value.__aenter__.return_value
        response.status = 200
        response.text.return_value = "<rss />"
        with (
            patch.object(self.feeds.feedparser, "parse", return_value=SimpleNamespace(entries=entries)),
            patch.object(self.feeds, "datetime", wraps=datetime) as dates,
        ):
            dates.utcnow.return_value = datetime(2026, 11, 30)
            items = asyncio.run(self.feeds._fetch_feed(session, feed_url, "Releases"))
        self.assertEqual([item.title for item in items], ["Published", "Updated"])
        self.assertEqual(items[0].source, "GitHub: example/archive")
        self.assertEqual(items[0].published, "2026-11-30")
        self.assertEqual(repr(items[0]), "FeedItem(Published)")
        self.assertEqual(self.feeds._source_name("https://hnrss.org/newest"), "Hacker News")
        self.assertEqual(self.feeds._source_name("https://www.reddit.com/r/catalogues/"), "r/catalogues")

    def test_failed_feeds_try_the_configured_html_fallback(self):
        rss = "https://example.invalid/rss"
        html_url = "https://example.invalid/catalogue"
        html = ('<h2>Without link</h2><h3><a href="">Empty link</a></h3>'
                '<h4><a href="/croft-manor">Croft Manor</a></h4>')
        with patch.object(self.feeds, "FALLBACK_PAGES", {rss: html_url}):
            for feed_result in (503, 200, OSError("feed offline")):
                with self.subTest(feed_result=feed_result):
                    session = MagicMock()
                    feed_context = MagicMock()
                    feed_response = feed_context.__aenter__.return_value
                    feed_response.status = feed_result
                    feed_response.text.return_value = "<rss />"
                    if isinstance(feed_result, Exception):
                        feed_context.__aenter__.side_effect = feed_result
                    fallback_context = MagicMock()
                    fallback_response = fallback_context.__aenter__.return_value
                    fallback_response.status = 200
                    fallback_response.text.return_value = html
                    session.get.side_effect = [feed_context, fallback_context]
                    items = asyncio.run(self.feeds._fetch_feed(session, rss, "Catalogue"))
                    self.assertEqual([(item.title, item.url, item.category) for item in items],
                                     [("Croft Manor", ARTICLE, "Catalogue")])

            session = MagicMock()
            session.get.return_value.__aenter__.return_value.status = 404
            self.assertEqual(asyncio.run(self.feeds._try_fallback(session, rss, "Catalogue")), [])
            session.get.side_effect = OSError("fallback offline")
            self.assertEqual(asyncio.run(self.feeds._try_fallback(session, rss, "Catalogue")), [])
            self.assertEqual(asyncio.run(self.feeds._try_fallback(session, ARTICLE, "Catalogue")), [])

    def test_concurrent_feed_failures_preserve_other_sources(self):
        item = self.feeds.FeedItem("Croft Manor", ARTICLE, "", "example.invalid", "Catalogue")
        with (
            patch.object(self.feeds.aiohttp, "ClientSession"),
            patch.object(self.feeds.aiohttp, "TCPConnector"),
            patch.object(self.feeds, "FEEDS", {"Catalogue": [ARTICLE]}),
            patch.object(self.feeds, "EXTRA_SCRAPE_URLS", [(ARTICLE, "Catalogue")]),
            patch.object(self.feeds, "_fetch_feed", AsyncMock(side_effect=OSError("feed offline"))),
            patch.object(self.feeds, "_try_fallback", AsyncMock(return_value=[item])),
        ):
            self.assertEqual(asyncio.run(self.feeds.fetch_all_feeds()), [item])

    def test_search_collects_results_and_handles_empty_and_failed_replies(self):
        response = SimpleNamespace(content=[
            SimpleNamespace(type="tool"), SimpleNamespace(text=(
                f"TITLE: Croft Manor\nURL: {ARTICLE}\nSUMMARY: Archive opened\n"
                "TITLE: Library\n---\nTITLE: Index\n"
            )),
        ])
        with (
            patch.dict(os.environ, FIXTURE_ENV, clear=True),
            patch.object(self.search.anthropic, "Anthropic") as connect,
            patch.object(self.config, "SEARCH_QUERIES", ["catalogue", "empty", "failed"]),
        ):
            messages = connect.return_value.messages.create
            messages.side_effect = [response, SimpleNamespace(content=[SimpleNamespace(text="NO_RESULTS")]),
                                    OSError("fixture API offline")]
            results = asyncio.run(self.search.run_web_searches())
        self.assertEqual([item["title"] for item in results], ["Croft Manor", "Library", "Index"])
        self.assertEqual(results[0], {"title": "Croft Manor", "url": ARTICLE,
                                      "summary": "Archive opened", "query": "catalogue"})
        self.assertIn('"catalogue"', messages.call_args_list[0].kwargs["messages"][0]["content"])

    def test_scoring_retries_filtering_with_a_rescue_pass(self):
        item = self.feeds.FeedItem("Croft Manor", ARTICLE, "Archive opened", "example.invalid", "Catalogue")
        scored = {"id": "feed_0", "section": "Unknown", "headline": "Archive opened", "url": ARTICLE}
        with (
            patch.dict(os.environ, FIXTURE_ENV, clear=True),
            patch.object(self.scorer.anthropic, "Anthropic") as connect,
            patch.object(self.scorer.time, "sleep") as pause,
            patch.object(self.config, "EXTRA_SCORING_RULES", "Check catalogue dates", create=True),
        ):
            messages = connect.return_value.messages.create
            messages.side_effect = [
                SimpleNamespace(content=[SimpleNamespace(text="No matches")]),
                SimpleNamespace(content=[SimpleNamespace(type="tool"),
                                         SimpleNamespace(text=f"Results: {json.dumps([scored])}")]),
            ]
            sections, stats = self.scorer.score_and_summarise([item], [{"title": "Library"}])
        self.assertEqual(sections, {"Catalogue": [], "Other": [scored]})
        self.assertEqual((stats["candidates"], stats["strict_batches_ok"], stats["rescue_batches_ok"]), (2, 1, 1))
        self.assertEqual(stats["items_scored"], 1)
        pause.assert_called_once_with(30)
        initial = messages.call_args_list[0].kwargs["messages"][0]["content"]
        self.assertIn("Check catalogue dates", initial)
        self.assertIn(f"URL: {ARTICLE}", initial)
        self.assertIn("Be GENEROUS", messages.call_args.kwargs["messages"][0]["content"])

    def test_scoring_reports_failed_batches_without_a_rescue_pass(self):
        with (
            patch.dict(os.environ, FIXTURE_ENV, clear=True),
            patch.object(self.scorer.anthropic, "Anthropic") as connect,
            patch.object(self.scorer.time, "sleep") as pause,
        ):
            sections, stats = self.scorer.score_and_summarise([], [])
            self.assertEqual(sections, {"Catalogue": [], "Other": []})
            self.assertEqual(stats["candidates"], 0)
            messages = connect.return_value.messages.create
            messages.side_effect = [OSError("credit balance is too low"),
                                    SimpleNamespace(content=[SimpleNamespace(text="[broken JSON]")])]
            sections, stats = self.scorer.score_and_summarise([], [{"title": "Library"}] * 41)
        self.assertEqual(sections, {"Catalogue": [], "Other": []})
        self.assertEqual(stats["strict_batches_failed"], 2)
        self.assertEqual(stats["rescue_batches_ok"], 0)
        self.assertIn("credit balance too low", stats["api_error"])
        pause.assert_called_once_with(60)
        self.assertIn("authentication failed", self.scorer._classify_api_error(OSError("invalid x-api-key")))
        response = MagicMock(status_code=403)
        error = self.scorer.anthropic.PermissionDeniedError(
            "access denied", response=response, body=None,
        )
        self.assertIn("permission denied", self.scorer._classify_api_error(error))
        self.assertIsNone(self.scorer._classify_api_error(OSError("fixture offline")))

    def test_cli_reports_missing_keys_and_supports_immediate_and_scheduled_runs(self):
        with patch.dict(os.environ, clear=True), self.assertRaises(SystemExit) as exit_status:
            self.digest.main()
        self.assertEqual(exit_status.exception.code, 1)
        with (
            patch.dict(os.environ, FIXTURE_ENV, clear=True),
            patch.object(sys, "argv", ["main.py", "--now"]),
            patch.object(self.digest, "run_digest_sync") as run,
        ):
            self.digest.main()
        run.assert_called_once_with()
        with (
            patch.dict(os.environ, FIXTURE_ENV, clear=True),
            patch.object(sys, "argv", ["main.py"]),
            patch.object(self.digest, "BlockingScheduler") as scheduler,
        ):
            scheduler.return_value.start.side_effect = KeyboardInterrupt
            self.digest.main()
        job = scheduler.return_value.add_job.call_args
        self.assertIs(job.args[0], self.digest.run_digest_sync)
        self.assertEqual(job.kwargs["id"], "daily_digest")

    def test_pipeline_deduplicates_before_scoring_and_records_only_delivered_urls(self):
        item = SimpleNamespace(url=ARTICLE)
        seen = SimpleNamespace(url="seen")
        result = {"Catalogue": [{"url": ARTICLE}, {"headline": "No URL"}]}
        stats = {"items_scored": 2, "strict_batches_ok": 1, "strict_batches_failed": 0,
                 "rescue_batches_ok": 0, "rescue_batches_failed": 0}
        with (
            patch.object(self.digest, "fetch_all_feeds", AsyncMock(return_value=[item, seen])),
            patch.object(self.digest, "run_web_searches", AsyncMock(return_value=[{"url": "seen"}, {}])),
            patch.object(self.digest, "is_duplicate_batch", return_value={"seen"}),
            patch.object(self.digest, "score_and_summarise", return_value=(result, stats)) as score,
            patch.object(self.digest, "send_digest") as send,
            patch.object(self.digest, "mark_sent") as mark,
            patch.object(self.digest, "purge_old") as purge,
        ):
            asyncio.run(self.digest.run_digest())
        score.assert_called_once_with([item], [])
        send.assert_called_once_with(result)
        mark.assert_called_once_with([ARTICLE])
        purge.assert_called_once_with()

    def test_empty_digest_alert_names_the_failure_category(self):
        cases = [("fixture failure", 0, "fixture failure"), (None, 0, "every scoring batch failed"),
                 (None, 1, "every candidate")]
        for api_error, ok, diagnostic in cases:
            stats = {"items_scored": 0, "strict_batches_ok": ok, "strict_batches_failed": 0,
                     "rescue_batches_ok": 0, "rescue_batches_failed": 0, "api_error": api_error}
            with (
                self.subTest(api_error=api_error, ok=ok),
                patch.object(self.digest, "fetch_all_feeds", AsyncMock(return_value=[])),
                patch.object(self.digest, "run_web_searches", AsyncMock(return_value=[])),
                patch.object(self.digest, "is_duplicate_batch", return_value=set()),
                patch.object(self.digest, "score_and_summarise", return_value=({}, stats)),
                patch.object(self.digest, "send_error_alert") as alert,
                patch.object(self.digest, "send_digest") as send,
            ):
                asyncio.run(self.digest.run_digest())
                self.assertIn(diagnostic, alert.call_args.args[0])
                send.assert_not_called()

    def test_scheduler_survives_digest_and_alert_failures(self):
        with (
            patch.object(self.digest, "run_digest", AsyncMock(side_effect=RuntimeError("fixture failed"))),
            patch.object(self.digest, "send_error_alert", side_effect=RuntimeError("alert failed")) as alert,
            self.assertLogs(self.digest.logger, level="ERROR") as logs,
        ):
            self.digest.run_digest_sync()
        self.assertIn("fixture failed", alert.call_args.args[0])
        self.assertTrue(any("alert failed" in line for line in logs.output))

    def test_email_escapes_input_and_keeps_failure_alerts_separate(self):
        items = [{"title": "Later", "score": 1}, {"headline": "High & <first>", "score": 2, "url": ARTICLE}]
        with (
            patch.dict(os.environ, FIXTURE_ENV, clear=True),
            patch.object(self.email.resend, "api_key", None),
            patch.object(self.email.resend.Emails, "send") as send,
        ):
            self.email.send_digest({"Catalogue": items})
            self.email.send_error_alert("fixture failure")
            digest, alert = (call.args[0] for call in send.call_args_list)
            self.assertEqual(digest["to"], ["daily@example.invalid"])
            self.assertEqual(alert["to"], ["alerts@example.invalid"])
            self.assertEqual(alert["text"], "fixture failure")
            self.assertIn("Nothing material today", digest["html"])
            self.assertLess(digest["html"].index("High &amp; &lt;first&gt;"), digest["html"].index("Later"))
            send.side_effect = RuntimeError("wire failed")
            with self.assertRaisesRegex(RuntimeError, "wire failed"):
                self.email.send_digest({})
            with self.assertLogs(self.email.logger, level="ERROR") as logs:
                self.email.send_error_alert("wire failed")
            self.assertIn("wire failed", logs.output[0])
