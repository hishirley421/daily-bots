"""Regression fixtures shared by the Feishu and Notion renderers."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import bot_utils as bu
import notion_archive as na


class TestRenderingBoundaries(unittest.TestCase):
    def test_nested_headline_with_adjacent_bold_text(self):
        url = "https://example.org/post"
        line = f'<b>1. <a href="{url}"><b>标题</b></a>后记</b>。'
        content = bu.sanitize_html(line)
        self.assertEqual(bu.html_to_lark_md(content), [f"**1.** **[标题]({url})后记**。"])
        items = na.rich_text(content)
        self.assertEqual("".join(item["text"]["content"] for item in items), "1. 标题后记。")
        self.assertEqual([it["text"] for it in items if "link" in it["text"]],
                         [{"content": "标题", "link": {"url": url}}])
        self.assertEqual([bool(it.get("annotations", {}).get("bold")) for it in items],
                         [True, True, True, False])

    def test_quick_summary_stops_before_divider_and_bold_heading(self):
        for boundary in ("---\n**正文标题**", "**正文标题**"):
            with self.subTest(boundary=boundary):
                draft = f"导语\n<b>⚡ 30秒速览</b>\n- 要点一\n* 要点二\n\n{boundary}\n正文内容"
                blocks = na.convert_to_blocks(draft)
                self.assertEqual(any(b["type"] == "divider" for b in blocks), boundary.startswith("---"))
                body = "".join(it["text"]["content"] for block in blocks
                               for it in block[block["type"]].get("rich_text", []))
                self.assertIn("正文标题", body)
                self.assertNotIn("要点", body)
                self.assertEqual(na._extract_summary_bullets(draft), ["要点一", "要点二"])

    def test_event_dates_sort_across_new_year_and_ignore_non_dates(self):
        dated = ["12-31 盘前 甲", "12-31 盘后 乙", "01-02 丙"]
        undated = ["利率 4-5%", "报告 2026-12", "无效 02-31"]
        self.assertEqual(na._sort_dated_events(undated + dated[::-1])[:3], dated)
        for text in undated:
            self.assertEqual(na._earliest_mmdd(text), (99, 99))
        self.assertEqual(na._earliest_mmdd("01-02 丙 | 12-31 乙"), (12, 31))

    def test_event_categories_share_the_same_year_boundary(self):
        value = "宏观日程：01-02 制造业 | 财报预告：12-31 盘后 ★科技"
        for rendered in (na._format_us_metric_cell("Financial Events", value),
                         na._extract_us_market_brief("📅 Financial Events：" + value)):
            self.assertLess(rendered.index("12-31"), rendered.index("01-02"))

    def test_notion_metric_table_grouping_for_tips_move_jpy_and_cn_margin(self):
        us_val = (
            "标普 500 7,297 (-1.47%) | 10 年期美债 5.016% (-6.0bp) | "
            "10Y TIPS 2.907% (BEI 2.11%) | MOVE 90.43 (-2.48%) | "
            "美元/日元 160.70 (12-04 前收) | 伦敦金 3,790.05 (+1.57%)"
        )
        us_cell = na._format_us_metric_cell("核心指数", us_val)
        self.assertIn("② 利率与波动：", us_cell)
        self.assertIn("10Y TIPS 2.907%", us_cell)
        self.assertIn("MOVE 90.43", us_cell)
        self.assertIn("美元/日元 160.70", us_cell)
        self.assertNotIn("其他：", us_cell)

        cn_val = (
            "上证 3,619 (-1.24%) | 创业板 2,354 (-4.48%) | "
            "成交 20,233 亿 (+24.3%) | T-1 两融 22,230 亿 (-151 亿)"
        )
        cn_cell = na._format_a_share_metric_cell("前日 A 股收盘", cn_val)
        self.assertIn("① 指数：上证 3,619 (-1.24%) | 创业板 2,354 (-4.48%)", cn_cell)
        self.assertIn("② 量能与宽度：成交 20,233 亿 (+24.3%) | T-1 两融 22,230 亿 (-151 亿)", cn_cell)

    def test_ai_daily_feishu_spacing_and_notion_parity(self):
        draft = (
            "<b>📋 AI 产业日报 · 2026-12-16</b>\n\n"
            "<b>⚡ 30秒速览</b>\n\n"
            "- DeepSeek 开源 V4.1-Flash-1214。\n"
            "- Google 发布音乐模型 Lyria 4。\n\n"
            '<a href="https://example.org/ds"><b>DeepSeek 开源 V4.1-Flash-1214</b></a>\n\n'
            "⭐⭐⭐⭐ #AI模型\n\n"
            "DeepSeek 发布新版本。\n\n"
            '<a href="https://example.org/lyria"><b>Google 发布 Lyria 4</b></a>\n'
            "⭐⭐⭐⭐ #AI模型 #AI产品\n"
            "Google DeepMind 发布音乐模型。"
        )
        lines = bu.html_to_lark_md(bu.sanitize_html(draft))
        # (1a) Blank line between 30秒速览 heading and bullets
        self.assertEqual(lines[2:5], ["**⚡ 30秒速览**", "", "- DeepSeek 开源 V4.1-Flash-1214。"])
        # (1c) Blank line between last bullet and first headline
        idx_first = lines.index("**[DeepSeek 开源 V4.1-Flash-1214](https://example.org/ds)**")
        self.assertEqual(lines[idx_first - 1], "")
        # (1b) Headline, star/tag line, and body are tight with zero blank lines inside the item
        self.assertEqual(lines[idx_first + 1], "⭐⭐⭐⭐ #AI模型")
        self.assertEqual(lines[idx_first + 2], "DeepSeek 发布新版本。")
        self.assertEqual(lines[idx_first + 3], "")

        # Card 2.0 splits bullet list into its own markdown element with vertical_spacing
        payload = bu._card_payload("\n".join(lines))
        body = payload["card"]["body"]
        self.assertEqual(body["vertical_spacing"], bu._FEISHU_LIST_VERTICAL_SPACING)
        self.assertEqual(len(body["elements"]), 3)
        self.assertTrue(body["elements"][0]["content"].endswith("**⚡ 30秒速览**"))
        self.assertTrue(body["elements"][1]["content"].startswith("- DeepSeek"))
        self.assertTrue(body["elements"][2]["content"].startswith("**[DeepSeek 开源 V4.1-Flash-1214]"))

        # Notion parity: 30秒速览 stripped from body, H2 + gray star + body paragraph preserved
        blocks = na.convert_to_blocks(draft, source="🤖 AI 产业日报")
        self.assertEqual([b["type"] for b in blocks[:3]], ["heading_2", "paragraph", "paragraph"])
        self.assertEqual(blocks[1]["paragraph"]["rich_text"][0]["annotations"]["color"], "gray")

    def test_ai_builder_feishu_spacing_for_summary_and_radar(self):
        draft = (
            "<b>🔥 X 热点 &amp; AI Builder · 2026-12-16</b>\n\n"
            "<b>⚡ 30秒速览</b>\n"
            "- OpenAI 自研芯片首测。\n"
            "- Grok Bot 代码模式提速。\n\n"
            '<b>1.</b> <a href="https://x.com/a/status/1"><b>OpenAI 自研芯片首测</b></a>\n'
            "芯片正文。\n\n"
            "<b>⚡ 短讯雷达</b>\n"
            '- <a href="https://x.com/b/status/2"><b>@b</b></a>：短讯一。\n'
            '- <a href="https://x.com/c/status/3"><b>@c</b></a>：短讯二。\n\n'
            "<b>素材</b>：X List（10 位 · 20 条）"
        )
        lines = bu.html_to_lark_md(bu.sanitize_html(draft))
        # (2a) Blank line between 30秒速览 and bullets even when draft omitted it
        self.assertEqual(lines[2:5], ["**⚡ 30秒速览**", "", "- OpenAI 自研芯片首测。"])
        # (2b) Blank line between last summary bullet and item 1
        idx_item1 = lines.index("**1.** **[OpenAI 自研芯片首测](https://x.com/a/status/1)**")
        self.assertEqual(lines[idx_item1 - 1], "")
        # (2c) Blank line between 短讯雷达 and bullets
        idx_radar = lines.index("**⚡ 短讯雷达**")
        self.assertEqual(lines[idx_radar + 1], "")
        self.assertTrue(lines[idx_radar + 2].startswith("- **[@b]"))

        payload = bu._card_payload("\n".join(lines))
        body = payload["card"]["body"]
        self.assertEqual(body["vertical_spacing"], bu._FEISHU_LIST_VERTICAL_SPACING)
        # Header+30s | 30s bullets | Item 1 + Radar header | Radar bullets | 素材
        self.assertEqual(len(body["elements"]), 5)
        self.assertTrue(body["elements"][2]["content"].endswith("**⚡ 短讯雷达**"))
        self.assertTrue(body["elements"][3]["content"].startswith("- **[@b]"))
        self.assertTrue(body["elements"][4]["content"].startswith("**素材**"))

        # Notion parity
        blocks = na.convert_to_blocks(draft, source="🔥 X 热点 & AI Builder")
        self.assertEqual(blocks[0]["type"], "heading_2")
        self.assertTrue(any(b["type"] == "bulleted_list_item" for b in blocks))

    def test_github_hn_feishu_spacing_plain_seen_refs_and_notion_parity(self):
        draft = (
            "<b>🐙 GitHub Trending &amp; Hacker News 早报 · 2026-12-16</b>\n\n"
            "<b>⚡ 30秒速览</b>\n\n"
            "- 🛠️ <b>今日新轮子精选</b>：a/b。\n"
            "- 🔥 <b>HN 极客圈在吵啥</b>：零日漏洞。\n\n"
            "<b>🚀 GitHub 今日新星榜（Daily 新面孔）</b>\n\n"
            '<b>1.</b> <a href="https://github.com/a/b"><b>a/b</b></a>（工具 · Rust · ★ 1,000 · 今日 +50）\n'
            "项目正文。\n\n"
            "<b>🔁 持续霸榜熟面孔</b>\n"
            '· <a href="https://github.com/c/d"><b>c/d</b></a>（Python · 今日 +100）—— 自主代理<b>（见 12月13日 推送）</b>\n\n'
            "<b>📰 Hacker News 热榜 Top 8</b>\n\n"
            '<b>1.</b> <a href="https://example.org/hn1"><b>HN 标题一</b></a>\n'
            '简要回顾，详见 <a href="https://news.ycombinator.com/item?id=1">HN 讨论</a>。<b>（见 12月15日 推送）</b>'
        )
        lines = bu.html_to_lark_md(bu.sanitize_html(draft))
        # (3a) Blank line between 30秒速览 and bullets
        self.assertEqual(lines[2:5], ["**⚡ 30秒速览**", "", "- 🛠️ **今日新轮子精选**：a/b。"])
        # (3b) Blank line between last 30秒速览 bullet and GitHub section heading, and before item 1
        idx_gh = lines.index("**🚀 GitHub 今日新星榜（Daily 新面孔）**")
        self.assertEqual(lines[idx_gh - 1], "")
        self.assertEqual(lines[idx_gh + 1], "")
        self.assertTrue(lines[idx_gh + 2].startswith("**1.** **[a/b]"))
        # (3c) Blank line between 持续霸榜熟面孔 heading and its bullets
        idx_rec = lines.index("**🔁 持续霸榜熟面孔**")
        self.assertEqual(lines[idx_rec + 1], "")
        self.assertTrue(lines[idx_rec + 2].startswith("- **[c/d]"))
        # (3d) Trailing （见 MM月DD日 推送） never leaks raw **
        self.assertNotIn("**（见", "\n".join(lines))
        self.assertIn("自主代理（见 12月13日 推送）", lines[idx_rec + 2])
        # (3e) Blank line between last recurring bullet and HN section heading, and before item 1
        idx_hn = lines.index("**📰 Hacker News 热榜 Top 8**")
        self.assertEqual(lines[idx_hn - 1], "")
        self.assertEqual(lines[idx_hn + 1], "")
        self.assertTrue(lines[idx_hn + 2].startswith("**1.** **[HN 标题一]"))
        self.assertIn("（见 12月15日 推送）", lines[idx_hn + 3])
        self.assertNotIn("**（见 12月15日 推送）**", lines[idx_hn + 3])

        # Card 2.0 elements split around both bullet blocks (30秒速览 and 持续霸榜熟面孔)
        payload = bu._card_payload("\n".join(lines))
        body = payload["card"]["body"]
        self.assertEqual(body["vertical_spacing"], bu._FEISHU_LIST_VERTICAL_SPACING)
        self.assertEqual(len(body["elements"]), 5)
        self.assertTrue(body["elements"][2]["content"].startswith("**🚀 GitHub 今日新星榜"))
        self.assertTrue(body["elements"][2]["content"].endswith("**🔁 持续霸榜熟面孔**"))
        self.assertTrue(body["elements"][3]["content"].startswith("- **[c/d]"))
        self.assertTrue(body["elements"][4]["content"].startswith("**📰 Hacker News 热榜 Top 8**"))

        # Notion parity: recurring toggle still counts the plain （见 ... 推送） item cleanly and preserves H2 headings
        blocks = na.convert_to_blocks(draft, source="🐙 GitHub & HN")
        h2_texts = ["".join(rt["text"]["content"] for rt in b["heading_2"]["rich_text"]) for b in blocks if b["type"] == "heading_2"]
        self.assertEqual(h2_texts, ["🚀 GitHub 今日新星榜（Daily 新面孔）", "📰 Hacker News 热榜 Top 8"])
        toggles = [b for b in blocks if b["type"] == "heading_3" and b["heading_3"].get("is_toggleable")]
        self.assertEqual(len(toggles), 1)
        toggle_title = "".join(rt["text"]["content"] for rt in toggles[0]["heading_3"]["rich_text"])
        self.assertIn("共 1 项", toggle_title)

    def test_us_news_feishu_spacing_and_notion_parity(self):
        draft = (
            "<b>📋 美股要闻 · 2026-12-15</b>\n\n"
            "<b>⚡ 30秒速览</b>\n"
            "- 纽约联储主席 Williams 称仍需继续加息。\n"
            "- 美国 11 月核心 PPI 环比升 0.4%。\n\n"
            '<a href="https://example.org/fed"><b>纽约联储主席 Williams 称仍需继续加息并提及 AI 影响</b></a>\n'
            "⭐⭐⭐⭐⭐ #货币政策 #宏观\n"
            "纽约联储主席在 12 月 15 日表态称仍需加息。\n\n"
            '<a href="https://example.org/ppi"><b>美国 11 月 PPI 环比降 0.1%，核心 PPI 环比升 0.4%</b></a>\n'
            "⭐⭐⭐⭐⭐ #宏观\n"
            "美国 11 月整体批发价格指数环比下降 0.1%。"
        )
        lines = bu.html_to_lark_md(bu.sanitize_html(draft))
        self.assertEqual(lines[2:5], ["**⚡ 30秒速览**", "", "- 纽约联储主席 Williams 称仍需继续加息。"])
        idx_first = lines.index("**[纽约联储主席 Williams 称仍需继续加息并提及 AI 影响](https://example.org/fed)**")
        self.assertEqual(lines[idx_first - 1], "")
        self.assertEqual(lines[idx_first + 1], "⭐⭐⭐⭐⭐ #货币政策 #宏观")
        self.assertEqual(lines[idx_first + 2], "纽约联储主席在 12 月 15 日表态称仍需加息。")

        payload = bu._card_payload("\n".join(lines))
        body = payload["card"]["body"]
        self.assertEqual(body["vertical_spacing"], bu._FEISHU_LIST_VERTICAL_SPACING)
        self.assertEqual(len(body["elements"]), 3)
        self.assertTrue(body["elements"][0]["content"].endswith("**⚡ 30秒速览**"))
        self.assertTrue(body["elements"][1]["content"].startswith("- 纽约联储主席"))
        self.assertTrue(body["elements"][2]["content"].startswith("**[纽约联储主席"))

        # Spaced variant "⚡ 30 秒速览" is also handled defensively
        spaced_lines = bu.html_to_lark_md("<b>⚡ 30 秒速览</b>\n- 要点一\n<b>正文</b>")
        self.assertEqual(spaced_lines, ["**⚡ 30 秒速览**", "", "- 要点一", "", "**正文**"])

        # Notion parity
        blocks = na.convert_to_blocks(draft, source="🗽 美股与加密", us_embed_url="")
        h2_texts = ["".join(rt["text"]["content"] for rt in b["heading_2"]["rich_text"]) for b in blocks if b["type"] == "heading_2"]
        self.assertEqual(len(h2_texts), 2)
        self.assertIn("纽约联储主席", h2_texts[0])

    def test_us_market_feishu_spacing_dynamic_sector_heading_and_notion_parity(self):
        draft = (
            "<b>📊 美股收盘 &amp; 加密行情 · 2026-12-15</b>\n\n"
            "📈 <b>核心指数</b>：标普 500 6,893.46 (-1.30%)\n"
            "🧭 <b>宽度与信用</b>：11 大板块 0 涨 11 跌\n"
            "📐 <b>趋势与波动率</b>：标普 500 弱势震荡\n"
            "🪙 <b>加密货币</b>：恐贪指数 6 (Extreme Fear)\n"
            "📅 <b>Financial Events</b>：12 月 16 日票委讲话\n"
            "🍰 <b>AI 自选股</b>：29 只 17 涨 12 跌\n\n"
            "<b>🔭 盘面核心定性与主线</b>\n"
            "1. 美股全线收跌。\n\n"
            "2. 跨资产偏向防御。\n\n"
            "<b>🚦 状态定档与观察标尺</b>\n"
            "· <b>信号灯与 Regime</b>：🔴 防守观察 — 得分 -6。\n"
            "· <b>📏 客观价位标尺</b>：标普 现价 6,893.5 → 阻力 6,905.4\n"
            "· <b>👀 前日关注验证 &amp; 🚨 风险观察清单</b>：盯紧票委讲话。\n\n"
            "<b>🔥 抗跌 Top 3 板块 &amp; ❄️ 领跌 Top 3 板块</b>\n"
            "<b>1. 房地产 (XLRE) (-0.07%)</b>\n"
            "· <b>抗跌 Top 3</b>：Equinix (EQIX) (+4.27%)\n"
            "· <b>驱动催化</b>：巴克莱上调评级。\n"
            "<b>2. 公用事业 (XLU) (-0.62%)</b>\n"
            "· <b>抗跌 Top 3</b>：Constellation (CEG) (+2.79%)\n"
            "· <b>驱动催化</b>：大摩上调目标价。\n"
            "<b>4. 能源 (XLE) (-2.26%)</b>\n"
            "· <b>领跌 Top 3</b>：埃克森美孚 (XOM) (-3.04%)\n"
            "· <b>驱动催化</b>：油价回落拖累。\n\n"
            "<b>⚡ 焦点异动个股</b>\n"
            "· <b>ORCL (+9.86%)</b> — 财报催化延续。\n"
            "· <b>NVDA (-3.56%)</b> — 对华芯片出货受阻。\n\n"
            "<b>🍰 AI 自选股明细</b>\n"
            "⚡ <b>能源层（均值 +1.53%）</b>：<b>CEG</b> 242.28 (+2.79%)\n"
            "🔌 <b>芯片层（均值 -0.20%）</b>：<b>NVDA</b> 119.22 (-3.56%)"
        )
        lines = bu.html_to_lark_md(bu.sanitize_html(draft))
        # (1) Blank lines between all 6 top metric cards
        for metric in ("🧭 **宽度与信用**", "📐 **趋势与波动率**", "🪙 **加密货币**", "📅 **Financial Events**", "🍰 **AI 自选股**"):
            idx = next(i for i, ln in enumerate(lines) if ln.startswith(metric))
            self.assertEqual(lines[idx - 1], "", f"missing blank line before {metric}")
        # (2)-(6) Blank lines around all section headings and between sectors
        for sec, next_prefix in (
            ("**🔭 盘面核心定性与主线**", "**1.** 美股全线收跌。"),
            ("**🚦 状态定档与观察标尺**", "- **信号灯与 Regime**"),
            ("**🔥 抗跌 Top 3 板块 & ❄️ 领跌 Top 3 板块**", "**1. 房地产 (XLRE) (-0.07%)**"),
            ("**⚡ 焦点异动个股**", "- **ORCL (+9.86%)**"),
            ("**🍰 AI 自选股明细**", "⚡ **能源层"),
        ):
            idx = lines.index(sec)
            self.assertEqual(lines[idx - 1], "", f"missing blank line before {sec}")
            self.assertEqual(lines[idx + 1], "", f"missing blank line after {sec}")
            self.assertTrue(lines[idx + 2].startswith(next_prefix), f"unexpected line after {sec}: {lines[idx + 2]}")
        # Blank line between individual sectors
        for sec_item in ("**2. 公用事业 (XLU) (-0.62%)**", "**4. 能源 (XLE) (-2.26%)**"):
            idx = lines.index(sec_item)
            self.assertEqual(lines[idx - 1], "", f"missing blank line before {sec_item}")

        # Blank lines between each top-level bullet inside 🚦 状态定档与观察标尺
        for ruler_bullet in ("- **📏 客观价位标尺**", "- **👀 前日关注验证"):
            idx = next(i for i, ln in enumerate(lines) if ln.startswith(ruler_bullet))
            self.assertEqual(lines[idx - 1], "", f"missing blank line before {ruler_bullet}")

        # Blank lines between each top-level bullet inside ⚡ 焦点异动个股 and each layer inside 🍰 AI 自选股明细
        idx_nvda = next(i for i, ln in enumerate(lines) if ln.startswith("- **NVDA (-3.56%)**"))
        self.assertEqual(lines[idx_nvda - 1], "")
        idx_chip = next(i for i, ln in enumerate(lines) if ln.startswith("🔌 **芯片层"))
        self.assertEqual(lines[idx_chip - 1], "")

        # Card 2.0 splits every bullet boundary (3 spaced 🚦 bullets, each sector, 2 spaced ⚡ bullets)
        payload = bu._card_payload("\n".join(lines))
        body = payload["card"]["body"]
        self.assertEqual(body["vertical_spacing"], bu._FEISHU_LIST_VERTICAL_SPACING)
        # 0: metrics+🔭+🚦 | 1-3: 3 spaced 🚦 bullets | 4: 🔥+sec1 | 5: sec2 | 6: sec4 | 7: ⚡ | 8-9: 2 spaced ⚡ bullets | 10: 🍰+spaced layers
        self.assertEqual(len(body["elements"]), 11)
        self.assertTrue(body["elements"][1]["content"].startswith("- **信号灯与 Regime**"))
        self.assertTrue(body["elements"][2]["content"].startswith("- **📏 客观价位标尺**"))
        self.assertTrue(body["elements"][3]["content"].startswith("- **👀 前日关注验证"))
        self.assertTrue(body["elements"][4]["content"].startswith("**🔥 抗跌 Top 3 板块"))
        self.assertTrue(body["elements"][5]["content"].startswith("**2. 公用事业"))
        self.assertTrue(body["elements"][6]["content"].startswith("**4. 能源"))
        self.assertEqual(body["elements"][7]["content"], "**⚡ 焦点异动个股**")
        self.assertTrue(body["elements"][8]["content"].startswith("- **ORCL"))
        self.assertTrue(body["elements"][9]["content"].startswith("- **NVDA"))
        self.assertTrue(body["elements"][10]["content"].startswith("**🍰 AI 自选股明细**\n\n⚡ **能源层"))
        self.assertIn("\n\n🔌 **芯片层", body["elements"][10]["content"])

        # Notion parity: metric table & watchlist table still merge across blank lines, H2/H3 intact
        spaced_draft = "\n".join(
            ("\n" if i > 0 and ln.startswith(("🧭", "📐", "🪙", "📅", "🍰 <b>AI 自选股</b>：", "🔌")) else "") + ln
            for i, ln in enumerate(draft.splitlines())
        )
        blocks = na.convert_to_blocks(spaced_draft, source="🗽 美股与加密", us_embed_url="")
        tables = [b for b in blocks if b["type"] == "table"]
        self.assertEqual(len(tables), 2)
        self.assertEqual(len(tables[0]["table"]["children"]), 7)  # header + 6 metric cards
        self.assertEqual(len(tables[1]["table"]["children"]), 3)  # header + 2 watchlist layers
        h3_texts = ["".join(rt["text"]["content"] for rt in b["heading_3"]["rich_text"]) for b in blocks if b["type"] == "heading_3"]
        self.assertEqual(len(h3_texts), 3)

    def test_a_share_premarket_and_close_feishu_spacing_and_notion_parity(self):
        premarket = (
            "<b>🌅 🇨🇳 A股开盘前瞻 · 2026-12-16</b>\n\n"
            "🌍 <b>海外市场映射</b>：富时 A50 12,535.12 (-0.60%)\n"
            "📊 <b>前日 A 股收盘</b>：上证 3,627.56 (-0.14%)\n"
            "📐 <b>量化技术锚点</b>：上证 中期空头\n"
            "📅 <b>盘前宏观与事件</b>：12 月 20 日 LPR 报价。\n\n"
            "<b>🔭 盘前核心定性与早盘主线</b>\n"
            "1. 今日早盘承压低开概率偏高。\n\n"
            "2. 三大期指贴水同步走阔。\n\n"
            "<b>🚦 早盘状态定档与观察标尺</b>\n"
            "· <b>信号灯与 Regime</b>：🔴 防守观察 — 预计算得分 -3。\n"
            "· <b>📏 客观价位标尺</b>：上证 支撑 3,485.9 → 现价 3,627.6 → 阻力 3,657.2\n"
            "· <b>👀 早盘关注方向 &amp; 🚨 风险观察清单</b>：聚焦国产算力。\n\n"
            "<b>⚡ 开盘前瞻三大核心看点</b>\n"
            "<b>1. 盘后至盘前国内政策与产业催化（12 月 15 日 15:00 – 12 月 16 日 09:24）</b>\n"
            "· 官方稳市政策：深交所表态稳字当头。\n"
            "<b>2. 海外先导锚与产业链映射</b>\n"
            "· 算力分化：英伟达收跌 3.56%。\n"
            "<b>3. 前日主线延续性与筹码兑现对照</b>\n"
            "· 科创 50 领涨宽基。"
        )
        lines = bu.html_to_lark_md(bu.sanitize_html(premarket))
        for metric in ("📊 **前日 A 股收盘**", "📐 **量化技术锚点**", "📅 **盘前宏观与事件**"):
            idx = next(i for i, ln in enumerate(lines) if ln.startswith(metric))
            self.assertEqual(lines[idx - 1], "", f"missing blank line before {metric}")
        for sec, next_prefix in (
            ("**🔭 盘前核心定性与早盘主线**", "**1.** 今日早盘承压低开概率偏高。"),
            ("**🚦 早盘状态定档与观察标尺**", "- **信号灯与 Regime**"),
            ("**⚡ 开盘前瞻三大核心看点**", "**1. 盘后至盘前国内政策与产业催化"),
        ):
            idx = lines.index(sec)
            self.assertEqual(lines[idx - 1], "", f"missing blank line before {sec}")
            self.assertEqual(lines[idx + 1], "", f"missing blank line after {sec}")
            self.assertTrue(lines[idx + 2].startswith(next_prefix))
        for item in ("**2. 海外先导锚与产业链映射**", "**3. 前日主线延续性与筹码兑现对照**"):
            idx = lines.index(item)
            self.assertEqual(lines[idx - 1], "", f"missing blank line before {item}")

        # Blank lines between each top-level bullet inside 🚦 早盘状态定档与观察标尺
        for ruler_bullet in ("- **📏 客观价位标尺**", "- **👀 早盘关注方向"):
            idx = next(i for i, ln in enumerate(lines) if ln.startswith(ruler_bullet))
            self.assertEqual(lines[idx - 1], "", f"missing blank line before {ruler_bullet}")

        payload = bu._card_payload("\n".join(lines))
        body = payload["card"]["body"]
        self.assertEqual(body["vertical_spacing"], bu._FEISHU_LIST_VERTICAL_SPACING)
        # 0: metrics+🔭+🚦 | 1-3: 3 spaced 🚦 bullets | 4: ⚡+lookpoint1 | 5: lookpoint2 | 6: lookpoint3
        self.assertEqual(len(body["elements"]), 7)
        self.assertTrue(body["elements"][1]["content"].startswith("- **信号灯与 Regime**"))
        self.assertTrue(body["elements"][2]["content"].startswith("- **📏 客观价位标尺**"))
        self.assertTrue(body["elements"][3]["content"].startswith("- **👀 早盘关注方向"))
        self.assertTrue(body["elements"][4]["content"].startswith("**⚡ 开盘前瞻三大核心看点**\n\n**1. 盘后至盘前"))
        self.assertTrue(body["elements"][5]["content"].startswith("**2. 海外先导锚"))
        self.assertTrue(body["elements"][6]["content"].startswith("**3. 前日主线延续性"))

        # Indented sub-bullets in A-share close stay attached under 📏 while top-level 🚦 bullets split
        close_ruler = (
            "<b>🚦 状态定档与观察标尺 (2026-12-16 周三)</b>\n"
            "· <b>信号灯与 Regime</b>：🔴 防守观察\n"
            "· <b>📏 客观价位标尺</b>：\n"
            "  · 上证：3,485.9 → 3,627.6 → 3,657.2\n"
            "  · 创业板：2,147.0 → 2,329.2 → 2,337.9\n"
            "· <b>👀 前日验证 &amp; 🚨 风险清单</b>：盯紧量能。"
        )
        close_lines = bu.html_to_lark_md(bu.sanitize_html(close_ruler))
        self.assertEqual(close_lines[0:3], ["**🚦 状态定档与观察标尺 (2026-12-16 周三)**", "", "- **信号灯与 Regime**：🔴 防守观察"])
        self.assertIn("  - 上证：3,485.9 → 3,627.6 → 3,657.2", close_lines)
        close_elems = bu._card_payload("\n".join(close_lines))["card"]["body"]["elements"]
        self.assertEqual(len(close_elems), 4)
        self.assertTrue(close_elems[2]["content"].startswith("- **📏 客观价位标尺**：\n  - 上证"))
        self.assertTrue(close_elems[3]["content"].startswith("- **👀 前日验证"))

        # Notion parity on premarket with blank lines between metric cards
        spaced_pre = premarket.replace("\n📊", "\n\n📊").replace("\n📐", "\n\n📐").replace("\n📅", "\n\n📅")
        blocks = na.convert_to_blocks(spaced_pre, source="🇨🇳 A股", cn_embed_url="")
        tables = [b for b in blocks if b["type"] == "table"]
        self.assertEqual(len(tables), 1)
        self.assertEqual(len(tables[0]["table"]["children"]), 5)  # header + 4 metric cards
        h3_texts = ["".join(rt["text"]["content"] for rt in b["heading_3"]["rich_text"]) for b in blocks if b["type"] == "heading_3"]
        self.assertEqual(len(h3_texts), 3)
