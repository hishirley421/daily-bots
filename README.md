# Daily Bots — Automated AI & Market Daily Briefings

[![CI](https://github.com/hishirley421/daily-bots/actions/workflows/ci.yml/badge.svg)](https://github.com/hishirley421/daily-bots/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](./LICENSE)
[![Python 3.9+](https://img.shields.io/badge/Python-3.9%2B-3776AB.svg)](https://www.python.org/)

🌐 **English** | [简体中文](./README.zh-CN.md)

`daily-bots` is a modular **Chinese-language AI & cross-market daily briefing engine** (with English engineering docs) combining **5 independent bots** into **3 chronological daily pipelines**.

- **Zero LLM vendor lock-in**: Deterministic Python (`*_report.py`) owns fetching, quant indicators, cross-bot dedup, and delivery gates; editorial rules live purely in Markdown (`prompt*.md`).
- **Low cost by default**: 4 of 5 bots use 100% free public sources; on-demand and headless drafting reuse your local CLI subscription (`BOT_AGENT_CMD`) or direct REST (`BOT_LLM_API_KEY`).
- **Dual surfaces, Chinese output**: Read instantly in your terminal via `dbot`, or auto-deliver to **Feishu Card 2.0 + Notion** (all generated briefings, CLI diagnostics, and Notion properties are in Chinese).

> **Jump to**: [Architecture](#system-architecture) · [Pipelines](#pipelines) · [Quickstart & Showcase](#quickstart) · [Docs](#docs--references)

---

## System Architecture

Pipelines run sequentially in **`BOT_TZ`** (default **`Asia/Shanghai` / `UTC+8`**, safe on UTC Linux servers) with atomic cross-bot deduplication:

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="./docs/assets/architecture-en-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="./docs/assets/architecture-en-light.svg">
  <img alt="Daily Bots Horizontal System Architecture" src="./docs/assets/architecture-en-light.svg" width="100%">
</picture>

- **Single-bot (`fetch → draft → send`)**: Pull primary sources into `logs/last_context.txt`, draft from `prompt*.md` (via Agent or `run.py <bot> draft`), then validate and deliver.
- **Chained (`prefetch → render`)**: `run.py prefetch <chain>` overlaps downstream scraping with Stage 1 drafting; downstream bots assemble ledger-deduped context locally in `<50ms` and offload Notion via `--async-notion`.
- **Headless (`run.py auto`)**: End-to-end single-bot or chain execution for standard `crontab` on VPS / NAS, preserving holiday skips, premarket cutoffs, and delivery recovery guards.

---

## Pipelines

| Schedule (`UTC+8`) | Channel | CLI | Focus | Directory |
| :--- | :--- | :--- | :--- | :--- |
| **`09:00` Stage 1** | [🤖 **AI Industry News**](./ai-daily-news-bot/README.md) | `dbot ai` | Global foundation models, compute, funding, policy & robotics (TLDR + 6 RSS) | [`ai-daily-news-bot/`](./ai-daily-news-bot/) |
| **`09:00` Stage 2** | [🔥 **X Hotspots & AI Builder**](./ai-builder-bot/README.md) | `dbot x` | Curated public X List debates, top replies & long-form posts (central `feed-x.json` reuse / SocialData / X API v2) | [`ai-builder-bot/`](./ai-builder-bot/) |
| **`09:00` Stage 3** | [🐙 **GitHub & HN**](./github-hn-bot/README.md) | `dbot gh-hn` | GitHub Daily/Weekly new trending repos & Hacker News Top 8 discussions | [`github-hn-bot/`](./github-hn-bot/) |
| **`09:05` Stage 1** *(Tue–Sat)* | [🗽 **US Stock & Crypto Close**](./us%20stock%20bot/README.md) | `dbot us` / `us-news` | Quant US market dashboard, 24h crypto, optional AI watchlist & 4–5★ headlines | [`us stock bot/`](./us%20stock%20bot/) |
| **`09:05` Stage 2** *(Mon–Fri)* | [🇨🇳 **China A-Share Premarket**](./a-share-bot/README.md) | `dbot cn -pre` | Pre-09:30 synthesis of prior A-share close, policy telegraphs & overnight US/A50 | [`a-share-bot/`](./a-share-bot/) |
| **`16:15` Standalone** *(Mon–Fri)* | [🇨🇳 **China A-Share Close**](./a-share-bot/README.md) | `dbot cn -close` | 10 indices, 255d quant, exchange breadth, 16 institutional themes & 5-day memory | [`a-share-bot/`](./a-share-bot/) |

---

## Quickstart

### Option 1 — Terminal CLI (`dbot`, ~30s · No Feishu / Notion Required)

```bash
git clone https://github.com/hishirley421/daily-bots.git
cd daily-bots
python3 -m pip install -e .
dbot demo          # Zero-config preview of ANSI + OSC 8 Chinese briefings
dbot doctor        # Check Python, BOT_TZ, holiday coverage & tiered config
```

> Editable `-e` source-tree install only (uninstall with `python3 -m pip uninstall -y daily-bots`; or run `python3 run.py <cmd>` directly without installing). Multi-Python, PEP 668, and permanent shell aliases: [`docs/SETUP.md#terminal-cli-setup`](./docs/SETUP.md#terminal-cli-setup).

```bash
dbot demo us --full          # Preview any built-in sample offline (ai / x / gh-hn / us / cn-close / today)
dbot us                      # Instant local read (0 network, 0 LLM; picks newest local draft or archive)
dbot ai --fresh              # Live fetch + Chinese draft in terminal (skips market holidays automatically)
dbot cn -close --full        # Expand status ruler & details (--plain, --json, --date YYYY-MM-DD, gh --all)
dbot ai-daily                # AI 3-in-1 (ai + x + gh-hn); also `dbot market` (us + us-news + cn) & `dbot today` (all 5 bots)
dbot status                  # Today's run & archive table across all 5 bots (`dbot --help` for full list)
```

- **Drafting backend for `--fresh`** (configure either in `.env`): set `BOT_AGENT_CMD` to reuse a local CLI subscription (`claude -p --output-format json`, `codex exec`, `gemini -p ...`, or `agy ... -p {prompt}`), or set `BOT_LLM_API_KEY` for direct OpenAI-compatible / Gemini REST. Optional `BOT_AGENT_CMD_COMPOSITE` / `BOT_LLM_MODEL_COMPOSITE` routes composite views to a stronger model ([details](./docs/SETUP.md#terminal-cli-setup)).

<details>
<summary><strong>📸 Terminal CLI Showcase (click to expand)</strong></summary>

Click any preview to open the full-resolution capture. All cyan titles and inline links emit standard OSC 8 clickable hyperlinks (`⌘+Click` / `Ctrl+Click`; pass `--plain` for visible plain URLs).

<table>
<tr>
  <td align="center" width="25%" valign="top">
    <a href="./docs/assets/screenshots/terminal-doctor-full.webp"><img src="./docs/assets/screenshots/terminal-doctor-preview.webp" alt="Terminal CLI dbot doctor" height="150"></a>
    <br><b>Environment Check</b> · <code>dbot doctor</code>
    <br><sub>Config diagnostics &amp; cheat sheet</sub>
  </td>
  <td align="center" width="25%" valign="top">
    <a href="./docs/assets/screenshots/terminal-ai-news-full.webp"><img src="./docs/assets/screenshots/terminal-ai-news-preview.webp" alt="Terminal CLI dbot ai" height="150"></a>
    <br><b>AI Industry News</b> · <code>dbot ai</code>
    <br><sub>09:00 · TLDR + 6 AI RSS</sub>
  </td>
  <td align="center" width="25%" valign="top">
    <a href="./docs/assets/screenshots/terminal-ai-builder-full.webp"><img src="./docs/assets/screenshots/terminal-ai-builder-preview.webp" alt="Terminal CLI dbot x" height="150"></a>
    <br><b>X Hotspots &amp; Builder</b> · <code>dbot x</code>
    <br><sub>09:00 · Curated X List debates</sub>
  </td>
  <td align="center" width="25%" valign="top">
    <a href="./docs/assets/screenshots/terminal-github-hn-full.webp"><img src="./docs/assets/screenshots/terminal-github-hn-preview.webp" alt="Terminal CLI dbot gh-hn" height="150"></a>
    <br><b>GitHub &amp; HN</b> · <code>dbot gh-hn</code>
    <br><sub>09:00 · New repos + HN Top 8</sub>
  </td>
</tr>
<tr>
  <td align="center" width="25%" valign="top">
    <a href="./docs/assets/screenshots/terminal-us-stock-full.webp"><img src="./docs/assets/screenshots/terminal-us-stock-preview.webp" alt="Terminal CLI dbot us --full" height="150"></a>
    <br><b>US Stock &amp; Crypto</b> · <code>dbot us</code>
    <br><sub>09:05 · 220d quant &amp; watchlist</sub>
  </td>
  <td align="center" width="25%" valign="top">
    <a href="./docs/assets/screenshots/terminal-us-news-full.webp"><img src="./docs/assets/screenshots/terminal-us-news-preview.webp" alt="Terminal CLI dbot us-news" height="150"></a>
    <br><b>US Headlines</b> · <code>dbot us-news</code>
    <br><sub>09:05 · 4–5★ market catalysts</sub>
  </td>
  <td align="center" width="25%" valign="top">
    <a href="./docs/assets/screenshots/terminal-a-share-premarket-full.webp"><img src="./docs/assets/screenshots/terminal-a-share-premarket-preview.webp" alt="Terminal CLI dbot cn -pre --full" height="150"></a>
    <br><b>A-Share Premarket</b> · <code>dbot cn -pre</code>
    <br><sub>09:05 · Overnight US/A50 chain</sub>
  </td>
  <td align="center" width="25%" valign="top">
    <a href="./docs/assets/screenshots/terminal-a-share-close-full.webp"><img src="./docs/assets/screenshots/terminal-a-share-close-preview.webp" alt="Terminal CLI dbot cn -close --full" height="150"></a>
    <br><b>A-Share Close</b> · <code>dbot cn -close</code>
    <br><sub>16:15 · 255d quant &amp; 16 themes</sub>
  </td>
</tr>
</table>

</details>

### Option 2 — Scheduled Automation (Feishu Card 2.0 + Notion · Agent or Cron)

1. Prepare at least one Feishu webhook (`FEISHU_WEBHOOK` and/or `FEISHU_WEBHOOK_CN` for A-shares), plus optional Notion 6-property DB and `BUILDER_CENTRAL_FEED_URL` (zero-cost reuse) or `SOCIALDATA_API_KEY` / `X_BEARER_TOKEN`.
2. Paste this onboarding prompt into **Antigravity, Claude Code, Codex, Cursor, or Gemini CLI**:
   ```text
   Clone https://github.com/hishirley421/daily-bots.git, read AGENTS.md, .env.example, and docs/SETUP.md, install requirements, run `python3 run.py doctor`, guide me through filling Feishu webhooks (plus optional Notion 6-property DB / central feed or SocialData X List / proxy), verify with `python3 run.py doctor --online`, and wire the scheduled tasks in shared/scheduled-tasks/.
   ```
3. Activate the `SKILL.md` schedules in [`shared/scheduled-tasks/`](./shared/scheduled-tasks/README.md) — or deploy headlessly via standard `crontab` using `python3 run.py auto <ai-daily|morning-catchup|a-share close>` ([cron template](./docs/SETUP.md#headless-cron-deployment)).

<details>
<summary><strong>📸 Feishu &amp; Notion Showcase (click to expand)</strong></summary>

Click any cover to open the full-length capture. Top row: Notion archive · Bottom row: Feishu Card 2.0 delivery.

#### 1. Morning AI Daily 3-in-1 (`09:00`)

<table>
<tr>
  <td align="center" width="33%" valign="top">
    <a href="./docs/assets/screenshots/ai-news-notion-full.webp"><img src="./docs/assets/screenshots/ai-news-notion-preview.webp" alt="AI Industry News Notion Archive" height="300"></a>
    <br><b>AI Industry News</b> · Notion
    <br><sub>Daily archive page</sub>
  </td>
  <td align="center" width="33%" valign="top">
    <a href="./docs/assets/screenshots/ai-builder-notion-full.webp"><img src="./docs/assets/screenshots/ai-builder-notion-preview.webp" alt="X Hotspots & AI Builder Notion Archive" height="300"></a>
    <br><b>X Hotspots &amp; Builder</b> · Notion
    <br><sub>Daily archive page</sub>
  </td>
  <td align="center" width="33%" valign="top">
    <a href="./docs/assets/screenshots/github-hn-notion-full.webp"><img src="./docs/assets/screenshots/github-hn-notion-preview.webp" alt="GitHub & HN Notion Archive" height="300"></a>
    <br><b>GitHub &amp; HN</b> · Notion
    <br><sub>Daily archive page</sub>
  </td>
</tr>
<tr>
  <td align="center" width="33%" valign="top">
    <a href="./docs/assets/screenshots/ai-news-feishu-full.webp"><img src="./docs/assets/screenshots/ai-news-feishu-preview.webp" alt="AI Industry News Feishu Card 2.0" height="300"></a>
    <br><b>AI Industry News</b> · Feishu
    <br><sub>Feishu Card 2.0 push</sub>
  </td>
  <td align="center" width="33%" valign="top">
    <a href="./docs/assets/screenshots/ai-builder-feishu-full.webp"><img src="./docs/assets/screenshots/ai-builder-feishu-preview.webp" alt="X Hotspots & AI Builder Feishu Card 2.0" height="300"></a>
    <br><b>X Hotspots &amp; Builder</b> · Feishu
    <br><sub>Feishu Card 2.0 push</sub>
  </td>
  <td align="center" width="33%" valign="top">
    <a href="./docs/assets/screenshots/github-hn-feishu-full.webp"><img src="./docs/assets/screenshots/github-hn-feishu-preview.webp" alt="GitHub & HN Feishu Card 2.0" height="300"></a>
    <br><b>GitHub &amp; HN</b> · Feishu
    <br><sub>Feishu Card 2.0 push</sub>
  </td>
</tr>
</table>

#### 2. Financial Market Pipelines (`09:05` &amp; `16:15`)

<table>
<tr>
  <td align="center" width="25%" valign="top">
    <a href="./docs/assets/screenshots/us-stock-notion-full.webp"><img src="./docs/assets/screenshots/us-stock-notion-preview.webp" alt="US Stock & Crypto Close Notion Archive" height="250"></a>
    <br><b>US Stock &amp; Crypto</b> · Notion
    <br><sub>Interactive chart &amp; watchlist</sub>
  </td>
  <td align="center" width="25%" valign="top">
    <a href="./docs/assets/screenshots/us-news-notion-full.webp"><img src="./docs/assets/screenshots/us-news-notion-preview.webp" alt="US Market Headlines Notion Archive" height="250"></a>
    <br><b>US Headlines</b> · Notion
    <br><sub>4–5★ market catalysts</sub>
  </td>
  <td align="center" width="25%" valign="top">
    <a href="./docs/assets/screenshots/a-share-premarket-notion-full.webp"><img src="./docs/assets/screenshots/a-share-premarket-notion-preview.webp" alt="China A-Share Premarket Notion Archive" height="250"></a>
    <br><b>A-Share Premarket</b> · Notion
    <br><sub>09:05 daily archive</sub>
  </td>
  <td align="center" width="25%" valign="top">
    <a href="./docs/assets/screenshots/a-share-close-notion-full.webp"><img src="./docs/assets/screenshots/a-share-close-notion-preview.webp" alt="China A-Share Close Notion Archive" height="250"></a>
    <br><b>A-Share Close</b> · Notion
    <br><sub>16:15 daily archive</sub>
  </td>
</tr>
<tr>
  <td align="center" width="25%" valign="top">
    <a href="./docs/assets/screenshots/us-stock-feishu-full.webp"><img src="./docs/assets/screenshots/us-stock-feishu-preview.webp" alt="US Stock & Crypto Close Feishu Card 2.0" height="250"></a>
    <br><b>US Stock &amp; Crypto</b> · Feishu
    <br><sub>Feishu Card 2.0 push</sub>
  </td>
  <td align="center" width="25%" valign="top">
    <a href="./docs/assets/screenshots/us-news-feishu-full.webp"><img src="./docs/assets/screenshots/us-news-feishu-preview.webp" alt="US Market Headlines Feishu Card 2.0" height="250"></a>
    <br><b>US Headlines</b> · Feishu
    <br><sub>Feishu Card 2.0 push</sub>
  </td>
  <td align="center" width="25%" valign="top">
    <a href="./docs/assets/screenshots/a-share-premarket-feishu-full.webp"><img src="./docs/assets/screenshots/a-share-premarket-feishu-preview.webp" alt="China A-Share Premarket Feishu Card 2.0" height="250"></a>
    <br><b>A-Share Premarket</b> · Feishu
    <br><sub>Feishu Card 2.0 push</sub>
  </td>
  <td align="center" width="25%" valign="top">
    <a href="./docs/assets/screenshots/a-share-close-feishu-full.webp"><img src="./docs/assets/screenshots/a-share-close-feishu-preview.webp" alt="China A-Share Close Feishu Card 2.0" height="250"></a>
    <br><b>A-Share Close</b> · Feishu
    <br><sub>Feishu Card 2.0 push</sub>
  </td>
</tr>
</table>

</details>

### Tiered API Requirements

| Layer | Zero-Key / Free Path | Optional Keys & Paid Sources |
| :--- | :--- | :--- |
| **Fetch** | 4/5 bots (`ai-news`, `gh-hn`, `us-stock`, `a-share`) use 100% free public feeds; `ai-builder` supports zero-cost `BUILDER_CENTRAL_FEED_URL` reuse | `SOCIALDATA_API_KEY` or `X_BEARER_TOKEN` + `X_LIST_ID` (for direct `ai-builder` fallback); optional `EXA_API_KEY` + `ENABLE_EXA_ENRICH=1` |
| **Drafting** | `dbot demo` & local archives need `0` keys; `BOT_AGENT_CMD` reuses local CLI subscriptions | `BOT_LLM_API_KEY` (+ optional `BOT_LLM_MODEL` / `BOT_LLM_BASE_URL` / `BOT_LLM_PROVIDER`) via pure `requests` |
| **Delivery** | `run.py <bot> send --local-only` archives locally without Feishu or Notion | `FEISHU_WEBHOOK` / `FEISHU_WEBHOOK_CN` (+ optional HMAC secrets), `NOTION_ARCHIVE_API_KEY` + `NOTION_ARCHIVE_DATABASE_ID` |

---

## Docs & References

| Document | What's Inside |
| :--- | :--- |
| [`docs/SETUP.md`](./docs/SETUP.md) · [`.env.example`](./.env.example) | Full env reference, Notion 6-property schema, headless `crontab` guide, custom LLM adapter & ops commands |
| [`shared/README.md`](./shared/README.md) | Shared runtime (`_bot_core`, `_notion`, `quant_utils`, `samples`), engineering highlights & 287 Python + 5 JS offline tests |
| [`shared/scheduled-tasks/README.md`](./shared/scheduled-tasks/README.md) | `SKILL.md` agent scheduling specs for all 3 pipelines + biweekly Reviewer audit |
| [`AGENTS.md`](./AGENTS.md) | Cross-agent architecture invariants, rendering contract & pre-push verification gate |
| [`docs/tv-dashboard.html`](./docs/tv-dashboard.html) · [`docs/cn-dashboard.html`](./docs/cn-dashboard.html) | Interactive US & China market chart embeds for Notion pages |

---

Released under the [MIT License](./LICENSE) · [Contributing Guide](./CONTRIBUTING.md) · [Security Policy](./SECURITY.md)
