import contextlib
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "shared"))
sys.path.insert(0, str(REPO_ROOT / "ai-daily-news-bot"))
sys.path.insert(0, str(REPO_ROOT / "ai-builder-bot"))


import bot_utils as bu
import daily_report as dr
import builder_report as br


class TestBotUtilsCoreUpgrades(unittest.TestCase):
    def test_failed_atomic_replace_keeps_previous_json_and_cleans_temp(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            bu.atomic_json_write(path, {"value": 1})
            with patch.object(os, "replace", side_effect=OSError("write failed")):
                with self.assertRaises(OSError):
                    bu.atomic_json_write(path, {"value": 2})
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {"value": 1})
            self.assertEqual(list(path.parent.iterdir()), [path])

    def test_ledger_republishing_replaces_one_bots_links_only(self):
        today = bu.bot_today()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ledger.json"
            for bot, url in [("news", "https://example.org/old"), ("builder", "https://example.org/keep"),
                             ("news", "https://twitter.com/Test/status/123?tracking=1")]:
                bu.record_daily_ledger(bot, "", [url], date_str=today, ledger_path=path)
            day = bu.load_daily_ledger(date_str=today, ledger_path=path)
            self.assertEqual(day["urls"], {"https://example.org/keep", "https://x.com/test/status/123"})
            self.assertEqual(day["x_status_ids"], {"123"})
            self.assertEqual({entry["bot"] for entry in day["entries"]}, {"news", "builder"})

    def test_redact_secrets_masks_feishu_webhook_token(self):
        raw = "ConnectionError: Max retries exceeded with url: /open-apis/bot/v2/hook/00000000-fake-test-token-1234 (Caused by...)"
        redacted = bu.redact_secrets(raw)
        self.assertIn("/open-apis/bot/v2/hook/***", redacted)
        self.assertNotIn("fake-test-token", redacted)

    def test_url_key_normalization_across_x_hn_reddit_http(self):
        self.assertEqual(
            bu.url_key("https://twitter.com/RealAstropulse/status/2126119408997466389?s=20"),
            bu.url_key("http://www.x.com/realastropulse/status/2126119408997466389/"),
        )
        self.assertEqual(
            bu.url_key("https://news.ycombinator.com/item?id=50663089&p=2"),
            "https://news.ycombinator.com/item?id=50663089",
        )
        self.assertNotEqual(
            bu.url_key("https://news.ycombinator.com/item?id=111"),
            bu.url_key("https://news.ycombinator.com/item?id=222"),
        )
        self.assertEqual(
            bu.url_key("https://old.reddit.com/r/LocalLLaMA/comments/abc123/long_slug/?rdt=1"),
            bu.url_key("https://www.reddit.com/r/localllama/comments/abc123/"),
        )
        self.assertEqual(
            bu.url_key("http://huggingface.co/llamaindex/OCRia-1/"),
            bu.url_key("https://huggingface.co/llamaindex/OCRia-1?utm_source=x"),
        )

    def test_decode_http_bytes_prevents_utf8_mojibake(self):
        utf8_html = "<p>There’s a 《声生不息》 UTF-8 test.</p>".encode("utf-8")
        decoded = bu._decode_http_bytes(utf8_html, content_type="text/html", resp_encoding="ISO-8859-1")
        self.assertIn("There’s", decoded)
        self.assertIn("《声生不息》", decoded)

    def test_html_to_lark_md_preserves_bold_on_unnumbered_link_and_sections(self):
        lines = bu.html_to_lark_md(
            '<b><a href="https://example.com">Headline</a></b>\n\n<b>🗣️ Reddit 实测与吐槽</b>\n内容'
        )
        self.assertEqual(lines[0], "**[Headline](https://example.com)**")
        self.assertIn("**🗣️ Reddit 实测与吐槽**", lines)

    def test_extract_report_headlines_keeps_long_titles_and_numbered(self):
        long_title = "OpenAI 披露内部 Astra 代理越权访问研究基础设施，已移除共享软件库 Artifactory 并改用离线快照评测机制（超长标题测试）"
        draft = (
            "<b>📋 AI 产业日报 · 2026-11-28</b>\n\n"
            f'<a href="https://openai.com/x"><b>{long_title}</b></a>\n\n'
            "<b>1. 16 台 GB10 跑满血 Kimi-K3.1-Pro 实测</b>\n"
        )
        heads = bu.extract_report_headlines(draft)
        self.assertTrue(any("Astra" in h for h in heads))
        self.assertTrue(any("Kimi-K3.1-Pro" in h for h in heads))

    def test_validate_draft_freshness_rejects_stale_draft_and_wrong_title(self):
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            draft = tdir / "report_draft.txt"
            meta = tdir / "fetch_meta.json"
            today = bu.bot_today()
            draft.write_text(f'<b>📋 AI 产业日报 · {today}</b>\n<a href="https://a.com">x</a>', encoding="utf-8")
            meta.write_text(json.dumps({"fetch_date": today}), encoding="utf-8")
            # Make draft older than fetch_meta by 10 seconds
            old_t = time.time() - 20
            new_t = time.time()
            os.utime(draft, (old_t, old_t))
            os.utime(meta, (new_t, new_t))
            with patch.dict(os.environ, {"FORCE_RUN": ""}):
                ok, reason = bu.validate_draft_freshness_and_identity(
                    draft, draft.read_text(encoding="utf-8"),
                    fetch_meta_path=meta, webhook="https://open.feishu.cn/open-apis/bot/v2/hook/test",
                    expected_title_markers=("AI 产业日报",),
                )
                self.assertFalse(ok)
                self.assertIn("旧稿", reason)

                # Touch draft newer than meta, but wrong title
                os.utime(draft, (new_t + 5, new_t + 5))
                ok2, reason2 = bu.validate_draft_freshness_and_identity(
                    draft, f'<b>🛠 AI Builder · {today}</b>\n<a href="https://a.com">x</a>',
                    fetch_meta_path=meta, webhook="https://open.feishu.cn/open-apis/bot/v2/hook/test",
                    expected_title_markers=("AI 产业日报",),
                )
                self.assertFalse(ok2)
                self.assertIn("身份标识", reason2)

    def test_recent_self_headlines_and_atomic_ledger(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger_p = Path(tmp) / "ledger.json"
            now_bot = bu.bot_now()
            yest = (now_bot - timedelta(days=1)).strftime("%Y-%m-%d")
            today = now_bot.strftime("%Y-%m-%d")
            bu.record_daily_ledger(
                "🤖 AI 产业日报",
                f'<b>📋 AI 产业日报 · {yest}</b>\n<a href="https://a.com"><b>SpaceX 获批百万卫星</b></a>',
                date_str=yest,
                ledger_path=ledger_p,
            )
            bu.record_daily_ledger(
                "🐙 GitHub & HN",
                f'<b>🐙 GitHub · {today}</b>\n<b>1.</b> <a href="https://github.com/a/b"><b>a/b</b></a>',
                date_str=today,
                ledger_path=ledger_p,
            )
            recent = bu.format_recent_self_headlines("🤖 AI 产业日报", days=3, date_str=today, ledger_path=ledger_p)
            self.assertIn("SpaceX 获批百万卫星", recent)
            # exclude_bots prevents GitHub & HN from polluting Builder
            led = bu.load_daily_ledger(date_str=today, exclude_bots=("🛠️ AI Builder", "🐙 GitHub & HN"), ledger_path=ledger_p)
            self.assertEqual(led["entries"], [])

    def test_ledger_functions_honor_patched_daily_ledger_file_and_historical_date_cutoff(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_ledger = Path(tmp) / "patched_ledger.json"
            with patch.object(bu, "DAILY_LEDGER_FILE", tmp_ledger):
                bu.record_daily_ledger(
                    "🤖 AI 产业日报",
                    '<b>📋 AI 产业日报 · 2025-05-01</b>\n<a href="https://example.com/p1"><b>历史隔离测试标题</b></a>',
                    date_str="2025-05-01",
                )
                self.assertTrue(tmp_ledger.exists())
                saved = json.loads(tmp_ledger.read_text(encoding="utf-8"))
                self.assertIn("2025-05-01", saved)

                recent = bu.load_recent_bot_headlines("🤖 AI 产业日报", days=3, date_str="2025-05-03")
                self.assertEqual([d for d, _ in recent], ["2025-05-01"])
                self.assertTrue(any("历史隔离测试标题" in h for h in recent[0][1]))

                ctx = bu.format_recent_self_headlines("🤖 AI 产业日报", days=3, date_str="2025-05-03")
                self.assertIn("历史隔离测试标题", ctx)
                self.assertIn("禁用「后续：」前缀", ctx)
                self.assertNotIn("则以「后续：」切入", ctx)

    def test_emit_fetch_output_prints_markers_only_when_saved_and_keeps_full_on_disk(self):
        big_body = "BODY_PAYLOAD_MARKER_" + ("X" * 60000)
        lines = [
            "=== FETCH_OK ===",
            "今天日期：2026-12-02",
            "=== SOURCE_ALERT ===",
            "example.com 已连续 3 天零产",
            "=== SOURCE_ALERT_END ===",
            "=== CONTEXT_BEGIN ===",
            big_body,
            "=== CONTEXT_END ===",
        ]
        with tempfile.TemporaryDirectory() as tmp:
            save_path = Path(tmp) / "last_context.txt"
            buf = io.StringIO()
            with patch.dict(os.environ, {"BOT_PRINT_FULL_CONTEXT": ""}), contextlib.redirect_stdout(buf):
                ret = bu.emit_fetch_output(lines, save_to=save_path)
            stdout_text = buf.getvalue()
            self.assertIn("=== FETCH_OK ===", stdout_text)
            self.assertIn("=== SOURCE_ALERT ===", stdout_text)
            self.assertIn("example.com 已连续 3 天零产", stdout_text)
            self.assertIn(f"=== CONTEXT_SAVED === {save_path}", stdout_text)
            self.assertNotIn("BODY_PAYLOAD_MARKER_", stdout_text)
            self.assertNotIn("=== CONTEXT_BEGIN ===", stdout_text)
            self.assertIn("BODY_PAYLOAD_MARKER_", ret)
            disk_text = save_path.read_text(encoding="utf-8")
            self.assertIn(big_body, disk_text)

            # Post-CONTEXT_END SOURCE_ALERT should also be preserved in summary stdout
            trailing_alert_lines = [
                "=== FETCH_OK ===",
                "=== CONTEXT_BEGIN ===",
                big_body,
                "=== CONTEXT_END ===",
                "=== SOURCE_ALERT ===",
                "trailing-source.com 连续 3 天零产",
                "=== SOURCE_ALERT_END ===",
            ]
            buf_trail = io.StringIO()
            with patch.dict(os.environ, {"BOT_PRINT_FULL_CONTEXT": ""}), contextlib.redirect_stdout(buf_trail):
                bu.emit_fetch_output(trailing_alert_lines, save_to=save_path)
            self.assertIn("trailing-source.com 连续 3 天零产", buf_trail.getvalue())
            self.assertNotIn("BODY_PAYLOAD_MARKER_", buf_trail.getvalue())

            # BOT_PRINT_FULL_CONTEXT=1 prints full body
            buf_full = io.StringIO()
            with patch.dict(os.environ, {"BOT_PRINT_FULL_CONTEXT": "1"}), contextlib.redirect_stdout(buf_full):
                bu.emit_fetch_output(lines, save_to=save_path)
            self.assertIn(big_body, buf_full.getvalue())

            # Marker-only lines print verbatim
            buf_skip = io.StringIO()
            with patch.dict(os.environ, {"BOT_PRINT_FULL_CONTEXT": ""}), contextlib.redirect_stdout(buf_skip):
                bu.emit_fetch_output(["=== SKIP_ALREADY_RAN ==="], save_to=save_path)
            self.assertEqual(buf_skip.getvalue().strip(), "=== SKIP_ALREADY_RAN ===")


class TestAIDailyAndCrossPlatformUpgrades(unittest.TestCase):
    def test_strip_tldr_read_time_and_clean_link(self):
        self.assertEqual(
            dr._strip_tldr_read_time("Using peers' work to gain access (13 minute read)"),
            "Using peers' work to gain access",
        )
        self.assertEqual(
            dr._strip_tldr_read_time("Matrix mult exponent (6 hour read)"),
            "Matrix mult exponent",
        )
        self.assertEqual(
            dr._clean_tldr_link("https://news.ycombinator.com/item?id=12345&amp;utm_source=tldr"),
            "https://news.ycombinator.com/item?id=12345",
        )

    def test_feishu_secret_hmac_signing_attached_when_configured(self):
        p_unsigned = bu._card_payload("hello")
        self.assertNotIn("sign", p_unsigned)
        p_signed = bu._card_payload("hello", secret="my-secret", timestamp="1700000000")
        self.assertEqual(p_signed["timestamp"], "1700000000")
        self.assertTrue(len(p_signed["sign"]) > 20)
        # Verify send_feishu forwards FEISHU_SECRET from env
        captured = []
        with patch.object(bu, "_feishu_send_card", lambda hook, md, secret="": captured.append((hook, secret))), \
             patch.dict(os.environ, {"FEISHU_SECRET": "env-secret-123"}):
            n = bu.send_feishu("<b>测试</b>", webhook="https://open.feishu.cn/open-apis/bot/v2/hook/test")
        self.assertEqual(n, 1)
        self.assertEqual(captured[0][1], "env-secret-123")

    def test_atomic_json_update_works_without_fcntl_windows_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "state.json"
            with patch.object(bu, "fcntl", None):
                out = bu.atomic_json_update(target, lambda d: {**d, "ok": True}, indent=2)
            self.assertEqual(out, {"ok": True})
            self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"ok": True})

    def test_load_daily_ledger_multiday_catches_recent_cross_bot_urls(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger_p = Path(tmp) / "ledger.json"
            bu.record_daily_ledger(
                "🤖 AI 产业日报",
                '<b>📋 AI 产业日报 · 2026-11-25</b>\n<a href="https://research.google/blog/dca/"><b>Google DCA</b></a>',
                date_str="2026-11-25",
                ledger_path=ledger_p,
            )
            # Single-day lookup on 11-28 misses 11-25
            one_day = bu.load_daily_ledger(date_str="2026-11-28", days=1, exclude_bot="🐙 GitHub & HN", ledger_path=ledger_p)
            self.assertEqual(one_day["urls"], set())
            # 4-day lookup catches 11-25 URL cleanly!
            four_day = bu.load_daily_ledger(date_str="2026-11-28", days=4, exclude_bot="🐙 GitHub & HN", ledger_path=ledger_p)
            self.assertIn("https://research.google/blog/dca", four_day["urls"])


class TestAIBuilderHNStyleUpgrades(unittest.TestCase):
    def test_discussion_heat_prioritizes_high_like_high_reply_and_penalizes_icymi(self):
        rauchg = {"likes": 3509, "replies": 186, "retweets": 258, "quotes": 40, "has_article": False, "is_repeat_ext": False, "is_icymi": False}
        icymi_cold = {"likes": 119, "replies": 4, "retweets": 12, "quotes": 1, "has_article": False, "is_repeat_ext": True, "is_icymi": True}
        active_debate = {"likes": 300, "replies": 80, "retweets": 20, "quotes": 15, "has_article": False, "is_repeat_ext": False, "is_icymi": False}
        self.assertGreater(br._calc_discussion_heat(rauchg), br._calc_discussion_heat(active_debate))
        self.assertGreater(br._calc_discussion_heat(active_debate), br._calc_discussion_heat(icymi_cold) * 10)

    def test_fetch_tweet_top_replies_filters_root_ads_and_caps_author_self_replies(self):
        fake_payload = {
            "tweets": [
                {"id": "100", "isReply": False, "conversationId": "100", "author": {"userName": "trq212", "name": "Thariq"}, "text": "root tweet", "likeCount": 5000, "replyCount": 270},
                {"id": "999", "isReply": False, "conversationId": "999", "author": {"userName": "Supermicro", "name": "Supermicro"}, "text": "Introducing Supermicro's promoted ad with 11k likes!", "likeCount": 11071, "replyCount": 908},
                {"id": "101", "isReply": True, "conversationId": "100", "inReplyToId": "100", "author": {"userName": "spam", "name": "Spam"}, "text": "@trq212 wow!", "likeCount": 500, "replyCount": 0},
                {"id": "102", "isReply": True, "conversationId": "100", "inReplyToId": "100", "author": {"userName": "trq212", "name": "Thariq"}, "text": "Author self reply #1 comparing Claude vs Codex on creativity and alignment.", "likeCount": 512, "replyCount": 63},
                {"id": "103", "isReply": True, "conversationId": "100", "inReplyToId": "100", "author": {"userName": "trq212", "name": "Thariq"}, "text": "Author self reply #2 this is also a call for better multidimensional evals.", "likeCount": 273, "replyCount": 17},
                {"id": "104", "isReply": True, "conversationId": "100", "inReplyToId": "100", "author": {"userName": "trq212", "name": "Thariq"}, "text": "Author self reply #3 pokemon joke garchomp plus tyranitar abuser.", "likeCount": 35, "replyCount": 3},
                {"id": "105", "isReply": True, "conversationId": "100", "inReplyToId": "100", "author": {"userName": "ext_builder1", "name": "Builder One"}, "text": "@trq212 Real external critique on RPG stat sheets needing task-calibrated weights.", "likeCount": 20, "replyCount": 2},
                {"id": "106", "isReply": True, "conversationId": "100", "inReplyToId": "100", "author": {"userName": "ext_builder2", "name": "Builder Two"}, "text": "@trq212 Another external perspective about latency vs accuracy tradeoffs in agents.", "likeCount": 15, "replyCount": 1},
            ]
        }
        mock_resp = MagicMock(status_code=200)
        mock_resp.json.return_value = fake_payload
        with patch.object(br, "_twitterapi_get", return_value=mock_resp):
            reps = br._fetch_tweet_top_replies("100", "trq212", "fake-key", max_replies=3)
        self.assertEqual(len(reps), 3)
        self.assertEqual(sum(1 for r in reps if r["is_author"]), 1)
        self.assertEqual(sum(1 for r in reps if not r["is_author"]), 2)
        self.assertFalse(any(r["handle"] == "Supermicro" for r in reps))

    def test_notion_preserves_all_hn_style_builder_linked_headings(self):
        import notion_archive as na
        draft = (
            "<b>🔥 X 热点 & AI Builder · 2026-11-28</b>\n\n"
            "这批讨论来自 2026-11-27 12:42 ~ 11-28 07:41 UTC（北京时间 11月27日 20:42），聚焦沙盒与蒸馏。\n\n"
            '<b>1.</b> <a href="https://x.com/ClementDelangue/status/2126322165364719677"><b>Hugging Face CEO 力挺蒸馏：防能力与权力极端集中</b></a>\n'
            "👤 Clem（@ClementDelangue）｜🔥 5775 赞 · 💬 228 评\n"
            "· <b>这帖在聊啥</b>：内容一。\n\n"
            '<b>2.</b> <a href="https://x.com/OfficialLoganK/status/2126434025292144821"><b>不用装新 App：短信交互把 Agent 上手压到分钟级</b></a>\n'
            "👤 Logan（@OfficialLoganK）｜🔥 2122 赞 · 💬 236 评\n"
            "· <b>这帖在聊啥</b>：内容二。\n\n"
            "<b>⚡ 短讯雷达</b>\n"
            '- <a href="https://x.com/swyx/status/2126352854394790172"><b>@swyx</b></a>：短讯。\n'
        )
        blocks = na.convert_to_blocks(draft, source="🔥 X 热点 & AI Builder")
        h2s = ["".join(rt["text"]["content"] for rt in b["heading_2"]["rich_text"]) for b in blocks if b["type"] == "heading_2"]
        self.assertEqual(len(h2s), 3)
        self.assertTrue(h2s[0].startswith("1. Hugging Face"))
        self.assertTrue(h2s[1].startswith("2. 不用装新 App"))
        self.assertEqual(h2s[2], "⚡ 短讯雷达")
        self.assertEqual(na.build_clean_title("🔥 X 热点 & AI Builder", "2026-11-28"), "2026-11-28 X 热点 & AI Builder")
        summary = na.extract_summary(draft, source="🔥 X 热点 & AI Builder")
        self.assertNotIn("2026-11-27 12:42", summary)
        self.assertNotIn("聚焦沙盒与蒸馏", summary)
        self.assertNotIn("本期焦点：", summary)
        summary_lines = summary.splitlines()
        self.assertEqual(len(summary_lines), 2)
        self.assertTrue(summary_lines[0].startswith("① Hugging Face"))
        self.assertTrue(summary_lines[1].startswith("② 不用装新 App"))

    def test_format_context_caps_tweets_and_excerpts(self):
        rows = []
        for idx in range(45):
            rows.append({
                "id": str(1000 + idx),
                "handle": f"builder{idx}",
                "name": f"Builder {idx}",
                "bio": "AI engineer",
                "url": f"https://x.com/builder{idx}/status/{1000 + idx}",
                "text": f"Tweet body {idx}",
                "createdAt": "2026-12-02T01:00:00+00:00",
                "likes": 100 - idx,
                "replies": 10,
                "retweets": 5,
                "quotes": 1,
                "heat_score": 200 - idx,
                "isQuote": False,
                "has_article": idx in (0, 2),
                "article_title": "Full Long Art" if idx == 0 else ("Huge Art" if idx == 2 else ""),
                "article_full_text": ("A" * 12000) if idx == 0 else (("C" * 55000) if idx == 2 else ""),
                "ext_excerpts": [("https://example.com/blog", "B" * 7500)] if idx == 1 else [],
                "thread_parts": [{"id": "9001", "text": "Part 2 of the builder thread", "url": "https://x.com/builder0/status/9001"}] if idx == 0 else [],
                "top_replies": [],
                "is_repeat_ext": False,
                "is_icymi": False,
            })
        stats = {
            "backend": "twitterapi.io",
            "list_id": 123,
            "builders": 45,
            "scanned": 60,
            "dropped_rt": 5,
            "dropped_reply": 5,
            "dropped_old": 5,
            "dropped_dup": 0,
            "dropped_low_signal": 0,
            "dropped_cluster": 0,
            "dropped_cap": 0,
            "enriched_replies": 0,
            "enriched_articles": 2,
            "enriched_blogs": 1,
            "enriched_threads": 1,
            "fetched_at": datetime(2026, 12, 2, 1, 0, tzinfo=timezone.utc),
        }
        ctx = br._format_context(rows, stats)
        self.assertIn("--- 40. @builder39", ctx)
        self.assertNotIn("--- 41. @builder40", ctx)
        self.assertIn("其余 5 条低热度推文已省略", ctx)
        # 12k X Article is preserved completely without old 3500-char cutoff
        self.assertIn("A" * 12000, ctx)
        # Oversized 55k X Article caps at 50000 and emits an explicit warning instead of silent truncation
        self.assertIn("C" * 50000, ctx)
        self.assertNotIn("C" * 50001, ctx)
        self.assertIn("原文共 55000 字符，已按 BUILDER_ARTICLE_MAX_CHARS=50000 截断", ctx)
        # External blog excerpt cap raised to 6000
        self.assertIn("B" * 6000, ctx)
        self.assertNotIn("B" * 6001, ctx)
        # Stitched author self-thread renders cleanly
        self.assertIn("[作者长线程续篇（共 1 条，已按时间拼接）]:", ctx)
        self.assertIn("(2) Part 2 of the builder thread", ctx)
        # Setting BUILDER_ARTICLE_MAX_CHARS=0 disables truncation completely
        with patch.object(br, "_ARTICLE_EXCERPT_CHARS", 0):
            ctx_unbounded = br._format_context(rows[:3], stats)
        self.assertIn("C" * 55000, ctx_unbounded)
        self.assertNotIn("已按 BUILDER_ARTICLE_MAX_CHARS", ctx_unbounded)

    def test_long_x_article_partial_inline_fetches_full_body_and_supports_body_blocks(self):
        import twitterapi_content as tc

        # Structured `body` list + sections parsing
        art_title, art_text = tc._extract_article_text_twitterapi({
            "title": "Harness Architecture",
            "body": [
                {"heading": "Part 1", "text": "First deep paragraph."},
                {"paragraphs": ["Second deep paragraph.", "Third deep paragraph."]},
            ],
        })
        self.assertEqual(art_title, "Harness Architecture")
        self.assertIn("Part 1", art_text)
        self.assertIn("Third deep paragraph.", art_text)

        # Short inline teaser (<800 chars) MUST still trigger /twitter/article to avoid 2-paragraph truncation
        now_utc = datetime.now(timezone.utc)
        fresh_iso = (now_utc - timedelta(hours=1)).isoformat()
        full_body = "Long technical section. " * 400  # ~9600 chars (> old 3500 limit)
        list_resp = MagicMock(status_code=200)
        list_resp.json.return_value = {
            "tweets": [
                {
                    "id": "2001",
                    "createdAt": fresh_iso,
                    "text": "Published my deep dive on agent harnesses",
                    "likeCount": 500,
                    "replyCount": 2,
                    "retweetCount": 40,
                    "quoteCount": 5,
                    "author": {"userName": "writer", "name": "Writer"},
                    "article": {
                        "title": "Agent Harnesses",
                        "contents": [{"text": "Only teaser paragraph one."}, {"text": "Only teaser paragraph two."}],
                    },
                    "entities": {"urls": []},
                }
            ],
            "has_next_page": False,
        }
        with patch.object(br, "_twitterapi_get", return_value=list_resp), \
             patch.object(br, "_fetch_twitterapi_article", return_value=("Agent Harnesses", full_body)) as mock_art:
            rows, stats = br._fetch_x_list_twitterapi(123, set(), api_key="fake-key", enrich_details=True)

        mock_art.assert_called_once_with("2001", "fake-key")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["article_full_text"], full_body.strip())
        self.assertEqual(rows[0]["article_total_chars"], len(full_body.strip()))
        self.assertFalse(rows[0]["article_truncated"])
        self.assertEqual(stats["enriched_articles"], 1)

    def test_note_tweet_hydration_and_self_thread_stitching_keep_community_replies_clean(self):
        now_utc = datetime.now(timezone.utc)
        t1_iso = (now_utc - timedelta(hours=2)).isoformat()
        t2_iso = (now_utc - timedelta(hours=1, minutes=58)).isoformat()
        t3_iso = (now_utc - timedelta(hours=1, minutes=56)).isoformat()

        truncated_prefix = ("Deep architecture notes on inference scheduling and KV cache partitioning " * 4)[:265] + "…"
        full_note_text = (
            "Deep architecture notes on inference scheduling and KV cache partitioning across multi-node GPU clusters. "
            "When prefill and decode pools share memory pressure, head-of-line blocking spikes tail latency by 3.4x under bursty agent loops. "
            "By isolating KV prefix routing per tenant and prefetching paged attention blocks asynchronously, we cut p99 tail latency breakdowns by 61%. "
            "Full benchmark details and ablation study are published at https://t.co/kv1 with reproducible scripts."
        )

        list_resp = MagicMock(status_code=200)
        list_resp.json.return_value = {
            "tweets": [
                # Truncated Note Tweet in list timeline
                {
                    "id": "3001",
                    "conversationId": "3001",
                    "createdAt": t1_iso,
                    "text": truncated_prefix,
                    "isNoteTweet": True,
                    "likeCount": 420,
                    "replyCount": 2,
                    "retweetCount": 30,
                    "quoteCount": 4,
                    "author": {"userName": "alice", "name": "Alice"},
                    "entities": {"urls": []},
                },
                # Multi-tweet author self-thread: root + 2 self-replies in list stream
                {
                    "id": "4001",
                    "conversationId": "4001",
                    "createdAt": t1_iso,
                    "text": "1/4 We rebuilt our agent evaluation harness from scratch. Thread 👇",
                    "likeCount": 600,
                    "replyCount": 25,
                    "retweetCount": 50,
                    "quoteCount": 10,
                    "author": {"userName": "bob", "name": "Bob"},
                    "entities": {"urls": []},
                },
                {
                    "id": "4002",
                    "conversationId": "4001",
                    "createdAt": t2_iso,
                    "isReply": True,
                    "inReplyToId": "4001",
                    "inReplyToUsername": "bob",
                    "text": "2/4 First lesson: deterministic sandboxes cut flaky eval variance by 70%.",
                    "likeCount": 180,
                    "replyCount": 3,
                    "retweetCount": 12,
                    "quoteCount": 1,
                    "author": {"userName": "bob", "name": "Bob"},
                    "entities": {"urls": []},
                },
                {
                    "id": "4003",
                    "conversationId": "4001",
                    "createdAt": t3_iso,
                    "isReply": True,
                    "inReplyToId": "4002",
                    "inReplyToUsername": "bob",
                    "text": "3/4 Second lesson: score intermediate tool invariants instead of final string match.",
                    "likeCount": 160,
                    "replyCount": 2,
                    "retweetCount": 10,
                    "quoteCount": 0,
                    "author": {"userName": "bob", "name": "Bob"},
                    "entities": {"urls": []},
                },
            ],
            "has_next_page": False,
        }

        hydrated_payload = {
            "3001": {
                "id": "3001",
                "note_tweet": {
                    "note_tweet_results": {
                        "result": {"text": full_note_text}
                    }
                },
                "entities": {
                    "urls": [{"url": "https://t.co/kv1", "expanded_url": "https://alice.dev/kv-cache-deep-dive"}]
                },
            }
        }
        thread_extra = [
            {
                "id": "4004",
                "text": "4/4 Code and benchmark traces are open-sourced for anyone to verify.",
                "url": "https://x.com/bob/status/4004",
                "createdAt": (now_utc - timedelta(hours=1, minutes=54)).isoformat(),
                "ext_urls": [],
            }
        ]
        raw_top_replies = [
            {
                "id": "4002",
                "handle": "bob",
                "name": "Bob",
                "likes": 180,
                "replies": 3,
                "is_author": True,
                "text": "2/4 First lesson: deterministic sandboxes cut flaky eval variance by 70%.",
                "url": "https://x.com/bob/status/4002",
            },
            {
                "id": "4099",
                "handle": "critic",
                "name": "Critic",
                "likes": 95,
                "replies": 8,
                "is_author": False,
                "text": "How do you prevent reward hacking on tool invariants when prompts drift?",
                "url": "https://x.com/critic/status/4099",
            },
        ]

        with patch.object(br, "_twitterapi_get", return_value=list_resp), \
             patch.object(br, "_fetch_tweets_by_ids", return_value=hydrated_payload) as mock_hydrate, \
             patch.object(br, "_fetch_author_self_thread", return_value=thread_extra) as mock_thread, \
             patch.object(br, "_fetch_tweet_top_replies", return_value=raw_top_replies), \
             patch.object(br, "fetch_article_text", return_value="KV cache ablation writeup " * 10):
            rows, stats = br._fetch_x_list_twitterapi(123, set(), api_key="fake-key", enrich_details=True)

        mock_hydrate.assert_called_once()
        mock_thread.assert_called_once()
        # Self-replies 4002 & 4003 were stitched onto 4001 instead of competing as separate posts
        by_id = {str(r["id"]): r for r in rows}
        self.assertEqual(set(by_id.keys()), {"3001", "4001"})
        self.assertIn("p99 tail latency breakdowns", by_id["3001"]["text"])
        self.assertEqual(stats["hydrated_long_tweets"], 1)
        self.assertEqual([p["id"] for p in by_id["4001"]["thread_parts"]], ["4002", "4003", "4004"])
        self.assertEqual(stats["enriched_threads"], 1)
        # Thread tweet 4002 was deduplicated out of top_replies, leaving clean community critique 4099
        self.assertEqual([r["handle"] for r in by_id["4001"]["top_replies"]], ["critic"])

    def test_quality_funnel_filters_low_signal_and_exempts_links_articles_cjk(self):
        raw = [
            {
                "id": "1", "handle": "alice", "url": "https://x.com/alice/status/1",
                "text": "Agree\n[引用 @bob (https://x.com/bob/status/9)]: Original insight",
                "isQuote": True, "has_article": False, "ext_urls": [], "likes": 19, "replies": 2, "heat_score": 43,
            },
            {
                "id": "2", "handle": "bob", "url": "https://x.com/bob/status/2",
                "text": "this is incredible\n[引用 @carol (https://x.com/carol/status/8)]: Something",
                "isQuote": True, "has_article": False, "ext_urls": [], "likes": 0, "replies": 0, "heat_score": 0,
            },
            {
                "id": "3", "handle": "carol", "url": "https://x.com/carol/status/3",
                "text": "Great Bay Area sunset!",
                "isQuote": False, "has_article": False, "ext_urls": [], "likes": 18, "replies": 1, "heat_score": 36,
            },
            {
                "id": "4", "handle": "dave", "url": "https://x.com/dave/status/4",
                "text": "Read https://dave.dev/notes/agent-harness",
                "isQuote": False, "has_article": False, "ext_urls": ["https://dave.dev/notes/agent-harness"], "likes": 5, "replies": 1, "heat_score": 17,
            },
            {
                "id": "5", "handle": "eve", "url": "https://x.com/eve/status/5",
                "text": "Article",
                "isQuote": False, "has_article": True, "ext_urls": [], "likes": 8, "replies": 0, "heat_score": 188,
            },
            {
                "id": "6", "handle": "frank", "url": "https://x.com/frank/status/6",
                "text": "Agents are shipping!",
                "isQuote": False, "has_article": False, "ext_urls": [], "likes": 2000, "replies": 120, "heat_score": 3440,
            },
            {
                "id": "7", "handle": "grace", "url": "https://x.com/grace/status/7",
                "text": "实测新版推理缓存命中率提升明显但并发长尾延迟仍然偏高",
                "isQuote": False, "has_article": False, "ext_urls": [], "likes": 45, "replies": 6, "heat_score": 117,
            },
        ]
        kept, drops = br._apply_quality_funnel(raw, per_builder_cap=2)
        kept_ids = {r["id"] for r in kept}
        self.assertEqual(kept_ids, {"4", "5", "6", "7"})
        self.assertEqual(drops, {"dropped_low_signal": 3, "dropped_cluster": 0, "dropped_cap": 0})

    def test_quality_funnel_collapses_same_author_self_quotes_and_cross_author_spam(self):
        raw = [
            # a16z episode 1 main + 2 promo tweets with same specific ext_url -> collapse to highest heat
            {
                "id": "10", "handle": "podhost", "url": "https://x.com/podhost/status/10",
                "text": "Full podcast episode with founder discussing reasoning scaling laws",
                "isQuote": False, "has_article": False, "ext_urls": ["https://example.com/podcasts/ep42"],
                "qt_url": "", "likes": 500, "replies": 40, "heat_score": 980,
            },
            {
                "id": "11", "handle": "podhost", "url": "https://x.com/podhost/status/11",
                "text": "Clip 1 quoting our main announcement thread with timestamps\n[引用 @podhost (https://x.com/podhost/status/10)]: ...",
                "isQuote": True, "has_article": False, "ext_urls": ["https://example.com/podcasts/ep42"],
                "qt_url": "https://x.com/podhost/status/10", "likes": 200, "replies": 20, "heat_score": 440,
            },
            {
                "id": "12", "handle": "podhost", "url": "https://x.com/podhost/status/12",
                "text": "Clip 2 another snippet from the same episode talking about chips",
                "isQuote": False, "has_article": False, "ext_urls": ["https://example.com/podcasts/ep42"],
                "qt_url": "", "likes": 120, "replies": 10, "heat_score": 240,
            },
            # Exempt X Article even if referencing an earlier URL
            {
                "id": "13", "handle": "podhost", "url": "https://x.com/podhost/status/13",
                "text": "Deep written companion essay for the episode",
                "isQuote": False, "has_article": True, "ext_urls": ["https://example.com/podcasts/ep42"],
                "qt_url": "", "likes": 100, "replies": 8, "heat_score": 376,
            },
            # Third independent post from podhost -> dropped by per_builder_cap=2
            {
                "id": "14", "handle": "podhost", "url": "https://x.com/podhost/status/14",
                "text": "Separate benchmark breakdown on open weights latency and cost curves",
                "isQuote": False, "has_article": False, "ext_urls": ["https://example.com/notes/open-weights"],
                "qt_url": "", "likes": 80, "replies": 5, "heat_score": 140,
            },
            # Bare homepage links must NOT falsely collapse
            {
                "id": "20", "handle": "shipper", "url": "https://x.com/shipper/status/20",
                "text": "Released edge caching upgrade today on the main platform homepage",
                "isQuote": False, "has_article": False, "ext_urls": ["https://vercel.com"],
                "qt_url": "", "likes": 400, "replies": 20, "heat_score": 640,
            },
            {
                "id": "21", "handle": "shipper", "url": "https://x.com/shipper/status/21",
                "text": "Launching runtime sandbox verifier with 20k integration tests",
                "isQuote": False, "has_article": False, "ext_urls": ["https://vercel.com/"],
                "qt_url": "", "likes": 300, "replies": 15, "heat_score": 480,
            },
            # 3 distinct authors quoting the exact same qt_url -> cross_author_target_cap=2 drops lowest heat
            {
                "id": "30", "handle": "builderA", "url": "https://x.com/builderA/status/30",
                "text": "Detailed architecture breakdown of the new kernel release\n[引用 @target (https://x.com/target/status/999)]: ...",
                "isQuote": True, "has_article": False, "ext_urls": [], "qt_url": "https://x.com/target/status/999",
                "likes": 600, "replies": 30, "heat_score": 960,
            },
            {
                "id": "31", "handle": "builderB", "url": "https://x.com/builderB/status/31",
                "text": "Measured actual throughput gains on our internal training cluster\n[引用 @target (https://x.com/target/status/999)]: ...",
                "isQuote": True, "has_article": False, "ext_urls": [], "qt_url": "https://x.com/target/status/999",
                "likes": 450, "replies": 25, "heat_score": 750,
            },
            {
                "id": "32", "handle": "builderC", "url": "https://x.com/builderC/status/32",
                "text": "Sharing additional benchmarks on memory usage for this release\n[引用 @target (https://x.com/target/status/999)]: ...",
                "isQuote": True, "has_article": False, "ext_urls": [], "qt_url": "https://x.com/target/status/999",
                "likes": 150, "replies": 10, "heat_score": 270,
            },
        ]
        kept, drops = br._apply_quality_funnel(raw, per_builder_cap=2, cross_author_target_cap=2)
        kept_ids = {r["id"] for r in kept}
        self.assertEqual(kept_ids, {"10", "13", "20", "21", "30", "31"})
        self.assertEqual(drops, {"dropped_low_signal": 0, "dropped_cluster": 3, "dropped_cap": 1})

    def test_select_diverse_context_rows_guarantees_one_per_builder_before_second_slot(self):
        rows = [
            {"id": "a1", "handle": "alice", "heat_score": 5000, "likes": 3000, "is_icymi": False, "is_repeat_ext": False},
            {"id": "a2", "handle": "alice", "heat_score": 4000, "likes": 2500, "is_icymi": False, "is_repeat_ext": False},
            {"id": "b1", "handle": "bob", "heat_score": 3000, "likes": 1500, "is_icymi": False, "is_repeat_ext": False},
            {"id": "b2", "handle": "bob", "heat_score": 2500, "likes": 1200, "is_icymi": False, "is_repeat_ext": False},
            {"id": "c_icymi", "handle": "carol", "heat_score": 2000, "likes": 900, "is_icymi": True, "is_repeat_ext": False},
            {"id": "c_fresh", "handle": "carol", "heat_score": 600, "likes": 200, "is_icymi": False, "is_repeat_ext": False},
        ]
        picked = br._select_diverse_context_rows(rows, limit=3)
        self.assertEqual([r["id"] for r in picked], ["a1", "b1", "c_fresh"])
        self.assertGreaterEqual(picked[0]["heat_score"], picked[1]["heat_score"])
        self.assertGreaterEqual(picked[1]["heat_score"], picked[2]["heat_score"])

    def test_pick_diverse_reply_candidates_prefers_distinct_authors_before_second_slot(self):
        rows = [
            {"id": "a1", "handle": "alice", "replies": 90, "is_icymi": False, "is_repeat_ext": False},
            {"id": "a2", "handle": "alice", "replies": 80, "is_icymi": False, "is_repeat_ext": False},
            {"id": "b1", "handle": "bob", "replies": 40, "is_icymi": False, "is_repeat_ext": False},
            {"id": "c_low", "handle": "carol", "replies": 2, "is_icymi": False, "is_repeat_ext": False},
            {"id": "d1", "handle": "dave", "replies": 20, "is_icymi": False, "is_repeat_ext": False},
        ]
        picked_3 = br._pick_diverse_reply_candidates(rows, limit=3, min_replies=5)
        self.assertEqual([r["id"] for r in picked_3], ["a1", "b1", "d1"])
        picked_4 = br._pick_diverse_reply_candidates(rows, limit=4, min_replies=5)
        self.assertEqual([r["id"] for r in picked_4], ["a1", "b1", "d1", "a2"])

    def test_ai_builder_central_feed_reuses_fresh_snapshot_with_local_ledger_dedup(self):
        now_utc = datetime.now(timezone.utc)
        gen_iso = (now_utc - timedelta(minutes=30)).isoformat()
        created_iso = (now_utc - timedelta(hours=2)).isoformat()
        feed_url = "https://raw.githubusercontent.com/example/awesome-builder-brief/feeds/feed-x.json"
        feed_doc = {
            "list_id": "123456",
            "generated_at": gen_iso,
            "items": [
                {
                    "id": "5001",
                    "url": "https://x.com/alice/status/5001",
                    "author_handle": "alice",
                    "author_name": "Alice",
                    "created_at": created_iso,
                    "created_ts": int((now_utc - timedelta(hours=2)).timestamp()),
                    "text": "Deep dive on eval sandboxes with full X Article",
                    "heat_score": 999,
                    "has_article": True,
                    "article_title": "Eval Sandboxes 101",
                    "article_text": "Complete article body paragraph. " * 40,
                    "article_total_chars": 1320,
                    "article_truncated": False,
                    "thread_parts": [
                        {
                            "id": "5002",
                            "author_handle": "alice",
                            "url": "https://x.com/alice/status/5002",
                            "created_at": created_iso,
                            "text": "Part 2: isolate container networking and filesystem state.",
                            "ext_urls": [],
                        }
                    ],
                    "quoted_tweet": {
                        "url": "https://x.com/quoted/status/9001",
                        "author_handle": "quoted",
                        "text": "Original benchmark claim",
                    },
                    "top_replies": [
                        {
                            "id": "5099",
                            "author_handle": "bob",
                            "likes": 42,
                            "replies": 5,
                            "text": "Deterministic replay cuts flaky CI debugging drastically.",
                            "is_author": False,
                        }
                    ],
                    "ext_urls": ["https://alice.dev/eval-sandboxes"],
                    "ext_articles": [
                        {
                            "url": "https://alice.dev/eval-sandboxes",
                            "text": "Full external engineering blog excerpt on reproducible sandboxes.",
                        }
                    ],
                    "likes": 400,
                    "replies": 30,
                    "retweets": 25,
                    "quotes": 8,
                    "is_icymi": False,
                    "is_repeat_ext": False,
                },
                {
                    "id": "5010",
                    "url": "https://x.com/carol/status/5010",
                    "author_handle": "carol",
                    "author_name": "Carol",
                    "created_at": created_iso,
                    "created_ts": int((now_utc - timedelta(hours=2)).timestamp()),
                    "text": "Already covered in Stage-1 daily ledger",
                    "heat_score": 500,
                    "has_article": False,
                    "article_title": "",
                    "article_text": "",
                    "article_total_chars": 0,
                    "article_truncated": False,
                    "thread_parts": [],
                    "quoted_tweet": None,
                    "top_replies": [],
                    "ext_urls": [],
                    "ext_articles": [],
                    "likes": 300,
                    "replies": 10,
                    "retweets": 10,
                    "quotes": 2,
                    "is_icymi": False,
                    "is_repeat_ext": False,
                },
                {
                    "id": "5020",
                    "url": "https://x.com/dave/status/5020",
                    "author_handle": "dave",
                    "author_name": "Dave",
                    "created_at": created_iso,
                    "created_ts": int((now_utc - timedelta(hours=2)).timestamp()),
                    "text": "Already sent in local sent_urls",
                    "heat_score": 450,
                    "has_article": False,
                    "article_title": "",
                    "article_text": "",
                    "article_total_chars": 0,
                    "article_truncated": False,
                    "thread_parts": [],
                    "quoted_tweet": None,
                    "top_replies": [],
                    "ext_urls": [],
                    "ext_articles": [],
                    "likes": 250,
                    "replies": 8,
                    "retweets": 5,
                    "quotes": 1,
                    "is_icymi": False,
                    "is_repeat_ext": False,
                },
            ],
        }
        mock_resp = MagicMock(status_code=200)
        mock_resp.json.return_value = feed_doc
        mock_sess = MagicMock()
        mock_sess.get.return_value = mock_resp

        with tempfile.TemporaryDirectory() as tmp:
            sent_path = Path(tmp) / "sent_urls.json"
            bu.record_sent_urls(sent_path, ["https://x.com/dave/status/5020"])
            with patch.dict(
                os.environ,
                {
                    "BUILDER_CENTRAL_FEED_URL": feed_url,
                    "BUILDER_CENTRAL_FEED_MAX_AGE_H": "12",
                    "X_LIST_ID": "123456",
                    "SOCIALDATA_API_KEY": "",
                    "X_BEARER_TOKEN": "",
                    "TWITTERAPI_IO_KEY": "",
                },
                clear=False,
            ), patch.object(br, "SENT_URLS", sent_path), \
                 patch.object(br, "get_thread_session", return_value=mock_sess), \
                 patch.object(
                     br,
                     "load_daily_ledger",
                     return_value={"urls": set(), "x_status_ids": {"5010"}, "entries": []},
                 ), \
                 patch.object(br, "format_ledger_context", return_value=""), \
                 patch.object(br, "format_recent_self_headlines", return_value=""), \
                 patch.object(br, "_fetch_x_list_twitterapi") as mock_tw, \
                 patch.object(br, "_fetch_x_list_socialdata") as mock_sd, \
                 patch.object(br, "_fetch_x_list_x_api_v2") as mock_v2:
                context, metrics = br.gather()

        mock_tw.assert_not_called()
        mock_sd.assert_not_called()
        mock_v2.assert_not_called()
        self.assertEqual(metrics["source_mode"], "central_feed")
        self.assertLessEqual(metrics["feed_lag_h"], 1.0)
        self.assertEqual(metrics["tweets"], 1)
        self.assertEqual(metrics["dropped_dup"], 2)
        self.assertIn("中央 Feed 复用", context)
        self.assertIn("Complete article body paragraph.", context)
        self.assertIn("Deterministic replay cuts flaky CI debugging drastically.", context)
        self.assertIn("Full external engineering blog excerpt on reproducible sandboxes.", context)
        self.assertIn("isolate container networking and filesystem state.", context)
        self.assertNotIn("Already covered in Stage-1 daily ledger", context)
        self.assertNotIn("Already sent in local sent_urls", context)

    def test_ai_builder_central_feed_falls_back_when_stale_or_mismatched(self):
        now_utc = datetime.now(timezone.utc)
        feed_url = "https://raw.githubusercontent.com/example/awesome-builder-brief/feeds/feed-x.json"
        stale_doc = {
            "list_id": "123456",
            "generated_at": (now_utc - timedelta(hours=15)).isoformat(),
            "items": [{"id": "1", "url": "https://x.com/a/status/1", "author_handle": "a", "text": "stale"}],
        }
        mismatch_doc = {
            "list_id": "999999",
            "generated_at": (now_utc - timedelta(minutes=20)).isoformat(),
            "items": [{"id": "2", "url": "https://x.com/b/status/2", "author_handle": "b", "text": "wrong list"}],
        }
        fallback_rows = [{"id": 77, "handle": "fallback", "url": "https://x.com/fallback/status/77"}]
        fallback_stats = {"backend": "socialdata", "list_id": 123456, "fetched_at": now_utc}

        for bad_doc in (stale_doc, mismatch_doc):
            mock_resp = MagicMock(status_code=200)
            mock_resp.json.return_value = bad_doc
            mock_sess = MagicMock()
            mock_sess.get.return_value = mock_resp
            err_buf = io.StringIO()
            with patch.dict(
                os.environ,
                {
                    "BUILDER_CENTRAL_FEED_URL": feed_url,
                    "BUILDER_CENTRAL_FEED_MAX_AGE_H": "12",
                    "SOCIALDATA_API_KEY": "sd-test-key",
                    "X_API_PROVIDER": "auto",
                },
                clear=False,
            ), patch.object(br, "get_thread_session", return_value=mock_sess), \
                 patch.object(br, "_fetch_x_list_socialdata", return_value=(fallback_rows, fallback_stats)) as mock_sd, \
                 contextlib.redirect_stderr(err_buf):
                rows, stats = br._fetch_x_list(123456, set())
            mock_sd.assert_called_once()
            self.assertEqual(rows, fallback_rows)
            self.assertEqual(stats["backend"], "socialdata")
            self.assertIn("Central feed unavailable", err_buf.getvalue())

    def test_ai_builder_direct_fetch_supports_socialdata_and_x_api_v2(self):
        now_utc = datetime.now(timezone.utc)
        fresh_iso = (now_utc - timedelta(hours=1)).isoformat()

        # 1. SocialData: list tweets + v2 article markdown + comments
        sd_list_resp = MagicMock(status_code=200)
        sd_list_resp.json.return_value = {
            "tweets": [
                {
                    "id_str": "6001",
                    "conversation_id_str": "6001",
                    "tweet_created_at": fresh_iso,
                    "full_text": "Published my SocialData X Article deep dive",
                    "favorite_count": 320,
                    "reply_count": 12,
                    "retweet_count": 20,
                    "quote_count": 4,
                    "user": {"screen_name": "sdauthor", "name": "SD Author", "description": "ML systems"},
                    "entities": {"urls": [{"url": "https://t.co/art1", "expanded_url": "https://x.com/i/article/6001"}]},
                }
            ],
            "next_cursor": "",
        }
        sd_art_resp = MagicMock(status_code=200)
        sd_art_resp.json.return_value = {
            "markdown_source": "blocks",
            "markdown": "# Kernel Fusion\n\nDetailed SocialData article markdown body.",
            "article": {"title": "Kernel Fusion"},
        }
        sd_comments_500 = MagicMock(status_code=500)
        sd_comments_500.json.return_value = {"status": "error", "message": "temporary upstream failure"}
        sd_search_resp = MagicMock(status_code=200)
        sd_search_resp.json.return_value = {
            "tweets": [
                {
                    "id_str": "6099",
                    "conversation_id_str": "6001",
                    "in_reply_to_status_id_str": "6001",
                    "tweet_created_at": fresh_iso,
                    "full_text": "@sdauthor Great fusion benchmarks—how does SRAM spill behave on H100?",
                    "favorite_count": 35,
                    "reply_count": 3,
                    "user": {"screen_name": "sdcommenter", "name": "SD Commenter"},
                    "entities": {"urls": []},
                }
            ]
        }
        sd_call_order = []

        def fake_sd_get(path, *, params=None, api_key="", **kwargs):
            if path == "/twitter/list/12345/tweets":
                return sd_list_resp
            if path == "/v2/twitter/article/6001":
                sd_call_order.append("article")
                return sd_art_resp
            if path == "/twitter/tweets/6001/comments":
                sd_call_order.append("comments")
                return sd_comments_500
            if path == "/twitter/search":
                sd_call_order.append("search")
                self.assertEqual((params or {}).get("query"), "conversation_id:6001")
                return sd_search_resp
            raise AssertionError(f"Unexpected SocialData path: {path}")

        with patch.object(br, "_socialdata_get", side_effect=fake_sd_get), \
             patch.object(br.time, "sleep", return_value=None), \
             patch.dict(os.environ, {"BUILDER_CENTRAL_FEED_URL": "", "SOCIALDATA_API_KEY": "sd-key", "X_API_PROVIDER": "auto"}, clear=False):
            sd_rows, sd_stats = br._fetch_x_list(12345, set(), enrich_details=True)

        sd_ctx = br._format_context(sd_rows, sd_stats)
        self.assertEqual(sd_stats["backend"], "socialdata")
        self.assertEqual(len(sd_rows), 1)
        self.assertIn("Detailed SocialData article markdown body.", sd_ctx)
        self.assertIn("Great fusion benchmarks—how does SRAM spill behave on H100?", sd_ctx)
        self.assertLess(sd_call_order.index("article"), sd_call_order.index("comments"))
        self.assertIn("search", sd_call_order)

        # Verify central feed does not duplicate [Quoted ...] blocks into a second [引用 ...] block
        feed_doc = {
            "generated_at": fresh_iso,
            "list_id": "12345",
            "items": [
                {
                    "id": "8888",
                    "author_handle": "alice",
                    "author_name": "Alice",
                    "url": "https://x.com/alice/status/8888",
                    "created_at": fresh_iso,
                    "text": "Strong reaction\n[Quoted @bob (https://x.com/bob/status/8887)]: Detailed quoted announcement.",
                    "quoted_tweet": {
                        "author_handle": "bob",
                        "url": "https://x.com/bob/status/8887",
                        "text": "Detailed quoted announcement.",
                    },
                    "likes": 200,
                    "replies": 20,
                    "retweets": 10,
                    "quotes": 3,
                }
            ],
        }
        mock_cf_resp = MagicMock(status_code=200)
        mock_cf_resp.json.return_value = feed_doc
        mock_cf_sess = MagicMock()
        mock_cf_sess.get.return_value = mock_cf_resp
        with patch.object(br, "get_thread_session", return_value=mock_cf_sess):
            cf_rows, _ = br._fetch_x_list_central_feed("https://example.com/feed-x.json", 12345, set())
        self.assertEqual(cf_rows[0]["text"].count("Detailed quoted announcement."), 1)
        self.assertNotIn("[引用 @bob", cf_rows[0]["text"])

        # 2. Official X API v2: /lists/{id}/tweets with note_tweet + article.plain_text
        v2_resp = MagicMock(status_code=200)
        v2_resp.json.return_value = {
            "data": [
                {
                    "id": "7001",
                    "conversation_id": "7001",
                    "author_id": "u1",
                    "created_at": fresh_iso,
                    "text": "Short preview...",
                    "note_tweet": {"text": "Full official X API v2 Note Tweet discussing distributed checkpointing reliability."},
                    "article": {
                        "title": "Distributed Checkpointing",
                        "plain_text": "Official X API v2 article plain_text body. " * 30,
                    },
                    "public_metrics": {
                        "like_count": 410,
                        "reply_count": 19,
                        "retweet_count": 28,
                        "quote_count": 6,
                    },
                    "entities": {"urls": []},
                }
            ],
            "includes": {
                "users": [{"id": "u1", "username": "v2author", "name": "V2 Author", "description": "Distributed AI"}],
                "tweets": [],
            },
            "meta": {},
        }
        with patch.object(br, "_x_api_v2_get", return_value=v2_resp), \
             patch.dict(os.environ, {"BUILDER_CENTRAL_FEED_URL": "", "SOCIALDATA_API_KEY": "", "X_BEARER_TOKEN": "x-v2-tok", "X_API_PROVIDER": "auto"}, clear=False):
            v2_rows, v2_stats = br._fetch_x_list(12345, set(), enrich_details=True)

        v2_ctx = br._format_context(v2_rows, v2_stats)
        self.assertEqual(v2_stats["backend"], "x_api_v2")
        self.assertEqual(len(v2_rows), 1)
        self.assertIn("Full official X API v2 Note Tweet discussing distributed checkpointing reliability.", v2_ctx)
        self.assertIn("Official X API v2 article plain_text body.", v2_ctx)


class TestSecurityDeliveryAndProxyHardening(unittest.TestCase):
    def test_feishu_secret_isolation_and_explicit_secret(self):
        captured = []

        def fake_send_card(webhook, md_content, secret="", timeout=15):
            captured.append((webhook, secret))

        with patch.dict(
            os.environ,
            {
                "FEISHU_WEBHOOK": "https://open.feishu.cn/open-apis/bot/v2/hook/group-a",
                "FEISHU_SECRET": "secret-group-a",
            },
            clear=False,
        ), patch.object(bu, "_feishu_send_card", side_effect=fake_send_card):
            # Default webhook inherits FEISHU_SECRET
            bu.send_feishu("<b>hello</b>")
            # Different webhook (e.g. A-share Group B) must NOT inherit Group A's FEISHU_SECRET
            bu.send_feishu("<b>hello</b>", webhook="https://open.feishu.cn/open-apis/bot/v2/hook/group-b")
            # Explicit secret is honored for custom webhook
            bu.send_feishu(
                "<b>hello</b>",
                webhook="https://open.feishu.cn/open-apis/bot/v2/hook/group-b",
                secret="secret-group-b",
            )

        self.assertEqual(
            captured,
            [
                ("https://open.feishu.cn/open-apis/bot/v2/hook/group-a", "secret-group-a"),
                ("https://open.feishu.cn/open-apis/bot/v2/hook/group-b", ""),
                ("https://open.feishu.cn/open-apis/bot/v2/hook/group-b", "secret-group-b"),
            ],
        )

    def test_feishu_rate_limit_code_raises_retryable_exception(self):
        resp_429 = MagicMock(ok=True, status_code=200, text='{"code": 11232}')
        resp_429.json.return_value = {"code": 11232, "msg": "frequency limited"}

        resp_ok = MagicMock(ok=True, status_code=200, text='{"code": 0}')
        resp_ok.json.return_value = {"code": 0, "msg": "ok"}

        with patch.object(bu._FEISHU_SESSION, "post", side_effect=[resp_429, resp_ok]) as mock_post, patch.object(
            bu.time, "sleep"
        ):
            bu._feishu_send_card("https://open.feishu.cn/open-apis/bot/v2/hook/test", "hi")
        self.assertEqual(mock_post.call_count, 2)

        resp_bad = MagicMock(ok=True, status_code=200, text='{"code": 19021}')
        resp_bad.json.return_value = {"code": 19021, "msg": "sign match fail"}
        with patch.object(bu._FEISHU_SESSION, "post", return_value=resp_bad):
            with self.assertRaises(ValueError):
                bu._feishu_send_card("https://open.feishu.cn/open-apis/bot/v2/hook/test", "hi")

    def test_html_to_lark_md_escapes_urls_and_preserves_nested_bold_links(self):
        md_wiki = "\n".join(bu.html_to_lark_md('<a href="https://en.wikipedia.org/wiki/Foo_(bar)"><b>Foo [v2]</b></a>'))
        self.assertIn("https://en.wikipedia.org/wiki/Foo_%28bar%29", md_wiki)
        self.assertIn(r"[Foo \[v2\]]", md_wiki)

        md_nested = "\n".join(bu.html_to_lark_md('<b>1. <a href="https://github.com/a/b">a/b</a> — fast tool</b>'))
        self.assertEqual(md_nested.strip(), "**1.** **[a/b](https://github.com/a/b)** **— fast tool**")

    def test_paginate_feishu_accounts_for_hmac_secret_overhead(self):
        base = bu._payload_bytes("hello", secret="")
        signed = bu._payload_bytes("hello", secret="my-secret")
        self.assertGreater(signed, base + 50)
        lines = ["A" * 400 for _ in range(3)]
        pages_unsigned = bu.paginate_feishu(lines, max_bytes=base + 1100, secret="")
        pages_signed = bu.paginate_feishu(lines, max_bytes=base + 1100, secret="my-secret")
        self.assertGreaterEqual(len(pages_signed), len(pages_unsigned))

    def test_resolve_proxy_prefers_configured_port_first_and_validates_status(self):
        probed = []

        def fake_probe(url, timeout=4):
            probed.append(url)
            return url == "http://127.0.0.1:9999"

        with patch.object(bu, "_probe", side_effect=fake_probe):
            res, switched = bu.resolve_proxy("http://127.0.0.1:9999")
        self.assertEqual((res, switched), ("http://127.0.0.1:9999", False))
        self.assertEqual(probed, ["http://127.0.0.1:9999"])

        # Remote corporate proxy should NOT trigger localhost port scanning (only itself + direct fallback)
        probed.clear()
        with patch.object(bu, "_probe", side_effect=lambda u, t=4: (probed.append(u), False)[1]):
            res_remote, switched_remote = bu.resolve_proxy("http://corp-proxy.internal:8080")
        self.assertEqual((res_remote, switched_remote), (None, False))
        self.assertEqual(probed, ["http://corp-proxy.internal:8080", None])

        # _probe rejects HTTP 407 proxy auth errors
        mock_sess = MagicMock()
        mock_sess.__enter__.return_value.get.return_value = MagicMock(status_code=407)
        with patch.object(bu.requests, "Session", return_value=mock_sess):
            self.assertFalse(bu._probe("http://127.0.0.1:1082"))

    def test_proxy_preserves_credentials_and_ipv6_and_probes_default_port(self):
        configured = "http://user:p%40ss@[::1]"
        expected = configured + ":12450"
        with patch.object(bu, "_probe", side_effect=lambda url, timeout: url == expected) as probe, contextlib.redirect_stderr(io.StringIO()) as output:
            self.assertEqual(bu.resolve_proxy(configured, candidates=("12450",)), (expected, True))
            self.assertEqual([c.args[0] for c in probe.call_args_list], [configured, expected])
            self.assertNotIn("p%40ss", output.getvalue())
        with patch.object(bu, "_probe", return_value=True) as probe:
            self.assertEqual(bu.resolve_proxy("https://corp.example"), ("https://corp.example", False))
            probe.assert_called_once_with("https://corp.example", 5)

    def test_get_thread_session_is_isolated_per_thread_and_reused_within_thread(self):
        from concurrent.futures import ThreadPoolExecutor

        s1 = bu.get_thread_session()
        s2 = bu.get_thread_session()
        self.assertIs(s1, s2)

        with ThreadPoolExecutor(max_workers=1) as pool:
            worker_sess = pool.submit(bu.get_thread_session).result(timeout=5)
        self.assertIsNot(s1, worker_sess)

        s_direct = bu.get_thread_session(direct=True)
        self.assertIsNot(s1, s_direct)
        self.assertFalse(s_direct.trust_env)
        self.assertEqual(s_direct.proxies, {})

    def test_resolve_proxy_cached_avoids_repeat_probes(self):
        bu.clear_proxy_cache()
        probed = []

        def fake_probe(url, timeout=4):
            probed.append(url)
            return url == "http://127.0.0.1:7890"

        try:
            with patch.object(bu, "_probe", side_effect=fake_probe):
                r1 = bu.resolve_proxy_cached("http://127.0.0.1:7890")
                r2 = bu.resolve_proxy_cached("http://127.0.0.1:7890")
            self.assertEqual(r1, ("http://127.0.0.1:7890", False))
            self.assertEqual(r2, r1)
            self.assertEqual(probed, ["http://127.0.0.1:7890"])
        finally:
            bu.clear_proxy_cache()

    def test_proxy_ok_syncs_lowercase_proxy_env_vars(self):
        with patch.dict(os.environ, {}, clear=False), \
             patch.object(bu, "resolve_proxy", return_value=("http://127.0.0.1:1082", True)):
            ok, eff = bu.proxy_ok("http://127.0.0.1:7890")
            self.assertTrue(ok)
            self.assertEqual(eff, "http://127.0.0.1:1082")
            self.assertEqual(os.environ.get("HTTPS_PROXY"), "http://127.0.0.1:1082")
            self.assertEqual(os.environ.get("https_proxy"), "http://127.0.0.1:1082")
            self.assertEqual(os.environ.get("HTTP_PROXY"), "http://127.0.0.1:1082")
            self.assertEqual(os.environ.get("http_proxy"), "http://127.0.0.1:1082")

    def test_dashboards_have_zero_innerhtml_sinks(self):
        import re
        docs_dir = REPO_ROOT / "docs"
        sink_re = re.compile(r"\.(?:innerHTML|outerHTML)\b|\bdocument\.write\s*\(")
        for fname in ("dashboard-core.js", "tv-dashboard.html", "cn-dashboard.html"):
            content = (docs_dir / fname).read_text(encoding="utf-8")
            self.assertIsNone(sink_re.search(content), f"Unsafe DOM sink found in docs/{fname}")

    def test_redact_secrets_masks_proxy_bearer_and_query_keys(self):
        raw = (
            "proxy=http://alice:supersecret@127.0.0.1:1082 "
            "Authorization: Bearer tok_123.abc-XYZ== "
            "url=https://api.exa.ai/search?exaApiKey=exa-secret-999&q=llm "
            "next=https://x.test/cb?token=tok999"
        )
        redacted = bu.redact_secrets(raw)
        self.assertNotIn("alice", redacted)
        self.assertNotIn("supersecret", redacted)
        self.assertIn("http://***:***@127.0.0.1:1082", redacted)
        self.assertNotIn("tok_123.abc-XYZ==", redacted)
        self.assertIn("Authorization: Bearer ***", redacted)
        self.assertNotIn("exa-secret-999", redacted)
        self.assertIn("exaApiKey=***", redacted)
        self.assertNotIn("tok999", redacted)
        self.assertIn("token=***", redacted)

    def test_sanitize_html_strips_nul_bytes_without_index_error(self):
        out = bu.sanitize_html("\x000\x00<b>ok</b>")
        self.assertEqual(out, "0<b>ok</b>")

    def test_ai_builder_run_fetch_returns_1_and_logs_redacted_fail_on_gather_error(self):
        logged = []

        def fake_log(status, msg, metrics=None):
            logged.append((status, msg, metrics))

        with patch.object(br, "already_ran_today", return_value=False), \
             patch.object(br, "_proxy_ok", return_value=True), \
             patch.object(br, "gather", side_effect=RuntimeError("Bearer secret_tok_abc failed at https://u:p@proxy:8080")), \
             patch.object(br, "write_log", side_effect=fake_log):
            rc = br.run_fetch()
        self.assertEqual(rc, 1)
        self.assertEqual(len(logged), 1)
        self.assertEqual(logged[0][0], "FAIL")
        self.assertNotIn("secret_tok_abc", logged[0][1])
        self.assertNotIn("u:p", logged[0][1])
        self.assertIn("Bearer ***", logged[0][1])
        self.assertIn("https://***:***@proxy:8080", logged[0][1])


class TestParallelFetchHardening(unittest.TestCase):
    def test_parallel_map_enforces_total_timeout_without_blocking_on_hung_worker(self):
        unblock = threading.Event()
        errors = []

        def worker(item):
            if item == "slow":
                unblock.wait(3.0)
                return "late"
            return f"ok-{item}"

        t0 = time.monotonic()
        try:
            res = bu.parallel_map(
                worker,
                ["slow", "fast"],
                max_workers=2,
                total_timeout=0.15,
                default="TIMED_OUT",
                on_error=lambda item, exc: errors.append((item, type(exc).__name__)),
            )
            elapsed = time.monotonic() - t0
        finally:
            unblock.set()

        self.assertLess(elapsed, 0.6)
        self.assertEqual(res, ["TIMED_OUT", "ok-fast"])
        self.assertEqual(errors, [("slow", "TimeoutError")])

    def test_parallel_map_isolates_per_item_exceptions(self):
        errors = []

        def worker(x):
            if x == 2:
                raise ValueError("boom")
            return x * 10

        res = bu.parallel_map(
            worker,
            [1, 2, 3],
            max_workers=3,
            total_timeout=2.0,
            default=-1,
            on_error=lambda item, exc: errors.append((item, type(exc).__name__, str(exc))),
        )
        self.assertEqual(res, [10, -1, 30])
        self.assertEqual(errors, [(2, "ValueError", "boom")])

    def test_fetch_article_text_respects_wall_clock_deadline(self):
        clock = [1000.0]

        class _FakeTime:
            def __getattr__(self, name):
                return getattr(time, name)

            def monotonic(self):
                return clock[0]

        chunks_pulled = [0]
        first_para = b"<html><body><p>" + (b"alpha beta gamma " * 25) + b"</p>"

        def _trickle_chunks(chunk_size=65536):
            chunks_pulled[0] += 1
            clock[0] += 1.0
            yield first_para
            chunks_pulled[0] += 1
            clock[0] += 15.0  # sleeps past 10s deadline before yielding chunk 2
            yield b"<p>should not be appended after deadline</p>"
            chunks_pulled[0] += 1
            yield b"<p>must never be pulled</p>"

        mock_resp = MagicMock(
            status_code=200,
            headers={"Content-Type": "text/html; charset=utf-8"},
            encoding="utf-8",
        )
        mock_resp.is_redirect = False
        mock_resp.iter_content.side_effect = _trickle_chunks
        mock_cm = MagicMock()
        mock_cm.__enter__.return_value = mock_resp
        mock_cm.__exit__.return_value = False
        with patch.object(bu, "time", _FakeTime()), \
             patch("_bot_core.network._open_article", return_value=mock_cm):
            txt = bu.fetch_article_text("https://example.com/slow-stream", timeout=10, min_chars=50)

        self.assertEqual(chunks_pulled[0], 2)
        self.assertIn("alpha beta gamma", txt)
        self.assertNotIn("should not be appended", txt)

        # Also verify if chunk 1 itself arrives after deadline, reading aborts immediately
        clock[0] = 2000.0
        stalled_pulled = [0]

        def _stalled_first_chunk(chunk_size=65536):
            stalled_pulled[0] += 1
            clock[0] += 15.0
            yield first_para
            stalled_pulled[0] += 1
            yield b"<p>never reached</p>"

        mock_resp.iter_content.side_effect = _stalled_first_chunk
        with patch.object(bu, "time", _FakeTime()), \
             patch("_bot_core.network._open_article", return_value=mock_cm):
            txt2 = bu.fetch_article_text("https://example.com/stalled", timeout=10, min_chars=50)

        self.assertEqual(stalled_pulled[0], 1)
        self.assertEqual(txt2, "")


class TestEnvLoaderAndAtomicWrite(unittest.TestCase):
    def test_parse_dotenv_and_notion_read_dotenv_value_strip_export_and_quotes(self):
        import env_loader
        import notion_archive as na

        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            tmp_shared = tmp_root / "shared"
            tmp_shared.mkdir()
            dotenv_file = tmp_shared / ".env"
            dotenv_file.write_bytes(
                b'# comment\r\nexport KEY_DOUBLE="val"\r\nexport KEY_SINGLE=\'single_val\'\r\nPLAIN=abc\r\n'
            )

            parsed = env_loader.parse_dotenv(dotenv_file)
            self.assertEqual(parsed["KEY_DOUBLE"], "val")
            self.assertEqual(parsed["KEY_SINGLE"], "single_val")
            self.assertEqual(parsed["PLAIN"], "abc")

            with patch.object(na, "__file__", str(tmp_shared / "notion_archive.py")), \
                 patch.dict(os.environ, {"KEY_DOUBLE": ""}, clear=False):
                self.assertEqual(na._read_dotenv_value("KEY_DOUBLE"), "val")
                self.assertEqual(na._read_dotenv_value("KEY_SINGLE"), "single_val")

    def test_atomic_json_write_writes_valid_json_and_leaves_no_tmp_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            target = tdir / "nested" / "state.json"
            payload = {"ts": "2026-12-02", "items": ["中文", 123]}
            bu.atomic_json_write(target, payload, indent=2)

            self.assertTrue(target.is_file())
            self.assertEqual(json.loads(target.read_text(encoding="utf-8")), payload)
            leftovers = [p.name for p in target.parent.iterdir() if p.name.endswith(".tmp")]
            self.assertEqual(leftovers, [])

            # Failure during os.replace must clean up any .tmp file and keep original intact
            with patch.object(bu.os, "replace", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    bu.atomic_json_write(target, {"broken": True}, indent=2)
            self.assertEqual(json.loads(target.read_text(encoding="utf-8")), payload)
            leftovers_after = [p.name for p in target.parent.iterdir() if p.name.endswith(".tmp")]
            self.assertEqual(leftovers_after, [])

    def test_ai_builder_socialdata_thread_fallback_silent_probe_and_reference_links(self):
        # 1. HTML entity unescaping and expanded thread opener cues
        expanded = br._expand_text_twitterapi(
            "Notes on R&amp;D &gt; hype https://t.co/doc1",
            [("https://t.co/doc1", "https://example.com/auto-mode")],
        )
        self.assertEqual(expanded, "Notes on R&D > hype https://example.com/auto-mode")
        self.assertTrue(br._looks_like_thread_start("Updated workflow. Here goes."))
        self.assertTrue(br._looks_like_thread_start("Full breakdown below"))

        # 2. SocialData thread 404 fallback + silent-start high-reply probe + Referenced Links summary
        now_utc = datetime.now(timezone.utc)
        t1 = (now_utc - timedelta(hours=1, minutes=10)).isoformat()
        t2 = (now_utc - timedelta(hours=1, minutes=5)).isoformat()
        sd_list_resp = MagicMock(status_code=200)
        sd_list_resp.json.return_value = {
            "tweets": [
                {
                    "id_str": "7001",
                    "conversation_id_str": "7001",
                    "tweet_created_at": t1,
                    "full_text": "Sharing 12 updated workflow notes without a numbering prefix.",
                    "favorite_count": 900,
                    "reply_count": 85,
                    "retweet_count": 120,
                    "quote_count": 30,
                    "user": {"screen_name": "bcherny", "name": "Boris", "description": "Claude Code"},
                    "entities": {"urls": []},
                }
            ],
            "next_cursor": "",
        }
        sd_thread_404 = MagicMock(status_code=404)
        sd_search_thread = MagicMock(status_code=200)
        sd_search_thread.json.return_value = {
            "tweets": [
                {
                    "id_str": "7002",
                    "conversation_id_str": "7001",
                    "in_reply_to_status_id_str": "7001",
                    "tweet_created_at": t2,
                    "full_text": "2) Auto Mode guide https://t.co/am1 &amp; review writeup https://t.co/cr1",
                    "favorite_count": 210,
                    "reply_count": 8,
                    "user": {"screen_name": "bcherny", "name": "Boris"},
                    "entities": {
                        "urls": [
                            {"url": "https://t.co/am1", "expanded_url": "https://claude.com/auto-mode"},
                            {"url": "https://t.co/cr1", "expanded_url": "https://claude.dev/blog/code-review"},
                        ]
                    },
                }
            ]
        }
        sd_comments_empty = MagicMock(status_code=200)
        sd_comments_empty.json.return_value = {"tweets": []}

        seen_search_queries: list[str] = []

        def fake_sd_get(path, *, params=None, api_key="", **kwargs):
            if path == "/twitter/list/12345/tweets":
                return sd_list_resp
            if path == "/twitter/thread/7001":
                return sd_thread_404
            if path == "/twitter/search":
                q = str((params or {}).get("query") or "")
                seen_search_queries.append(q)
                return sd_search_thread
            if path == "/twitter/tweets/7001/comments":
                return sd_comments_empty
            raise AssertionError(f"Unexpected SocialData path: {path}")

        with patch.object(br, "_socialdata_get", side_effect=fake_sd_get), \
             patch.object(br, "fetch_article_text", return_value=""), \
             patch.object(br.time, "sleep", return_value=None), \
             patch.dict(
                 os.environ,
                 {"BUILDER_CENTRAL_FEED_URL": "", "SOCIALDATA_API_KEY": "sd-key", "X_API_PROVIDER": "auto"},
                 clear=False,
             ):
            rows, stats = br._fetch_x_list(12345, set(), enrich_details=True)

        self.assertIn("conversation_id:7001 from:bcherny", seen_search_queries)
        self.assertEqual(len(rows), 1)
        self.assertEqual(len(rows[0]["thread_parts"]), 1)
        self.assertIn("& review writeup", rows[0]["thread_parts"][0]["text"])
        self.assertNotIn("&amp;", rows[0]["thread_parts"][0]["text"])

        ctx = br._format_context(rows, stats)
        self.assertIn("[作者引用的站内外链接", ctx)
        self.assertIn("https://claude.com/auto-mode", ctx)
        self.assertIn("https://claude.dev/blog/code-review", ctx)

        # Verify cap notice appears when thread_parts reaches _SELF_THREAD_MAX_TWEETS
        rows[0]["thread_parts"] = [
            {"id": str(8000 + idx), "text": f"part {idx}", "url": f"https://x.com/bcherny/status/{8000 + idx}"}
            for idx in range(br._SELF_THREAD_MAX_TWEETS)
        ]
        ctx_capped = br._format_context(rows, stats)
        self.assertIn("已达作者长线程单帖抓取上限", ctx_capped)


if __name__ == "__main__":
    unittest.main()
