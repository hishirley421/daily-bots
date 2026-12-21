# 🔥 X 热点 & AI Builder Bot

> [← Back to Daily Bots Root README](../README.md)

**Stage 2 of 3 in the daily `09:00 CST` AI intelligence pipeline (`🔥 X 热点 & AI Builder`).** Monitors a curated public X List of frontier lab leaders, researchers, and frontline builders via **`twitterapi.io`** (zero browser automation, zero account-ban risk) using **Hacker News–style high-like & high-reply discussion scoring**, concurrently fetches ad-filtered Relevance top replies (`/twitter/tweet/replies/v2`, capping author self-replies at 1), expands X Articles and external engineering blogs, suppresses `ICYMI`/`Resurfacing`/repeat-URL reposts, and publishes unified X hotspot + builder discussion briefings.

---

## Workflow Architecture

```mermaid
flowchart LR
    A["09:00 CST Daily<br/>Stage 2/3 · ai-builder fetch"] --> B["Load Dedup Pools<br/>Stage 1 ledger + 7d URLs<br/>+ 5d self headlines"]
    B --> C["X List 24h Funnel<br/>twitterapi.io · 4 stages<br/>CAP=2 · Top-40 Pool"]
    C --> D["Enrich Threads<br/>Ad-filtered replies v2<br/>+ X Articles &amp; blogs"]
    D -- "0 kept" --> Y["NO_TWEETS"]
    D -- "&gt; 0" --> E["last_context.txt<br/>=== FETCH_OK ===<br/>-&gt; prompt.md (5-7)"]
    E --> F["ai-builder send<br/>x.com gate + Feishu + Notion<br/>+ ledger &amp; sent_urls"]
```

---

## Data Pipeline & Enrichment

- **Primary Source (Zero-Cost Central Feed Reuse)**: Optionally set `BUILDER_CENTRAL_FEED_URL` (e.g. a published `feed-x.json` snapshot) and `BUILDER_CENTRAL_FEED_MAX_AGE_H` (default `12`h). When fresh and matching `X_LIST_ID` (if configured), `ai-builder-bot` reuses the central feed directly with **zero paid X API calls** while still running private local dedup (`daily_topic_ledger.json`, `logs/sent_urls.json`) and re-scoring.
- **Automatic Direct Fallback**: If `BUILDER_CENTRAL_FEED_URL` is unset, stale, mismatched, or unreachable, it falls back seamlessly in order: explicit `X_API_PROVIDER` (`auto` | `socialdata` | `x_api_v2` | `twitterapi_io`) → `SOCIALDATA_API_KEY` (`api.socialdata.tools`, incl. `/v2/twitter/article/{id}` Markdown and `/twitter/tweets/{id}/comments`) → `X_BEARER_TOKEN` (official `GET /2/lists/{id}/tweets` with `note_tweet` + `article.plain_text`) → legacy `TWITTERAPI_IO_KEY` (no X cookies or headless browsers).
- **4-Stage Low-Noise Diversity Funnel & Scoring**:
  - Ranks posts by `likes + replies×12 + retweets×3 + quotes×8` (+180 for X Articles; 0.25x penalty on `ICYMI`/reposted external URLs).
  - Applies a 4-stage funnel before context formatting: (1) drops empty quote-tweets/short cheerleading chatter while exempting links, X Articles, and dense CJK posts; (2) collapses same-author self-quotes / duplicate episode links and caps cross-author quotes of the same target URL at 2; (3) caps each builder at `BUILDER_PER_ACCOUNT_CAP=2` tweets per run; (4) selects up to `BUILDER_MAX_CONTEXT_TWEETS=40` context entries and 12 reply-fetch candidates breadth-first (guaranteeing 1 non-stale post per active builder before allocating 2nd slots), deduplicated against `daily_topic_ledger.json` + 7-day `logs/sent_urls.json`.
  - Concurrently fetches ad-filtered Relevance top replies via `/twitter/tweet/replies/v2` (requires `isReply` & matching `conversationId`, caps author self-replies at 1 so external community voices always surface).
- **Full-Text Enrichment**:
  - Automatically detects X Articles (including teaser/short-inline stubs) and fetches complete article bodies via `/twitter/article` (default `BUILDER_ARTICLE_MAX_CHARS=30000`, `0` = unlimited, explicit truncation warning if ever exceeded).
  - Batch-hydrates truncated X Premium Note Tweets via `/twitter/tweets` and stitches multi-tweet author self-threads (1/N → N/N) from the list stream + `/twitter/tweet/thread_context` without counting continuations against per-builder quotas.
  - Concurrently fetches external engineering blog posts / docs referenced in tweets via `shared/bot_utils.fetch_article_text` (`BUILDER_EXT_BLOG_MAX_CHARS=4000`).

---

## Output Showcase

| Notion Archive (First-Screen Preview) | Feishu Card 2.0 (First-Screen Preview) |
| :---: | :---: |
| <img src="../docs/assets/screenshots/ai-builder-notion-preview.webp" alt="X Hotspots & AI Builder Notion Archive Preview" width="100%"> | <img src="../docs/assets/screenshots/ai-builder-feishu-preview.webp" alt="X Hotspots & AI Builder Feishu Card Preview" width="100%"> |

<details>
<summary>View full-length captures (Notion &amp; Feishu)</summary>

| Notion Full Capture | Feishu Full Capture |
| :---: | :---: |
| <img src="../docs/assets/screenshots/ai-builder-notion-full.webp" alt="X Hotspots & AI Builder Notion Full Capture" width="100%"> | <img src="../docs/assets/screenshots/ai-builder-feishu-full.webp" alt="X Hotspots & AI Builder Feishu Full Capture" width="100%"> |

</details>

---

## CLI Usage

```bash
# Read-only connectivity test (verifies TWITTERAPI_IO_KEY & X_LIST_ID without touching logs)
python3 run.py ai-builder test-list

# 1. Fetch past 24h tweets + top replies + X Articles + external blog excerpts
python3 run.py ai-builder fetch

# 2. (AI Agent drafts logs/report_draft.txt following prompt.md)

# 3. Push to Feishu, archive to Notion, record dedup ledger
python3 run.py ai-builder send

# Archive an existing draft to Notion & update dedup without re-sending Feishu
python3 run.py ai-builder archive-only

# Health check (runs at 10:00 via python3 run.py chain-health)
python3 run.py health ai-builder

# Terminal shortcut (reads latest archive/draft; add --fresh to re-draft live)
dbot x
```

---

## Key Files & Environment Variables

- `builder_report.py` — Central `feed-x.json` reuse, multi-backend X List client (`socialdata` / `x_api_v2` / legacy `twitterapi.io`), HN-style heat ranking, 4-stage diversity funnel, ad-filtered replies, CLI (`fetch` / `send` / `test-list` / `archive-only`)
- `twitterapi_content.py` — X Article (`plain_text` / `markdown` / blocks), tweet detail, and external blog body extraction helpers
- `prompt.md` — Editorial spec (HN-style high-like/high-reply threads, title links directly to primary tweet, comment debates + optional `⚡ 短讯雷达`)
- **Required Env Vars**: At least one of `BUILDER_CENTRAL_FEED_URL` (zero-cost reuse), `SOCIALDATA_API_KEY`, `X_BEARER_TOKEN`, or legacy `TWITTERAPI_IO_KEY`; plus `X_LIST_ID` for direct fallback (`FEISHU_WEBHOOK` required for Feishu delivery; optional under `dbot` / `--local-only`)
- **Optional Env Vars**: `BUILDER_CENTRAL_FEED_MAX_AGE_H` (`12`), `X_API_PROVIDER` (`auto`), `BUILDER_WINDOW_H` (`24`), `BUILDER_PER_ACCOUNT_CAP` (`2`), `BUILDER_MAX_CONTEXT_TWEETS` (`40`), `BUILDER_LIST_SCAN_LIMIT` (`300`), `BUILDER_INCLUDE_REPLIES` (`0`), `BUILDER_ARTICLE_MAX_CHARS` (`30000`, `0`=unlimited), `BUILDER_ARTICLE_FETCH_LIMIT` (`12`), `BUILDER_EXT_BLOG_MAX_CHARS` (`4000`), `BUILDER_SELF_THREAD_MAX_TWEETS` (`10`), `BUILDER_THREAD_FETCH_LIMIT` (`6`), `FEISHU_SECRET`, `NOTION_ARCHIVE_API_KEY`, `NOTION_ARCHIVE_DATABASE_ID`, `HTTPS_PROXY`.
