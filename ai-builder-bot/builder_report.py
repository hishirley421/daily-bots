#!/usr/bin/python3
"""
AI Builder 日报

每天把自建 X List 中一线 AI builder（研究员 / 创始人 / 产品 / 工程）本人发的推文整理成一份
播报，**每条话题都带原推直链**，由 AI 定时任务写稿后推送到飞书并归档至 Notion。本脚本只负责取材与推送，
不含写稿用的第三方大模型 API。

五种运行模式（--mode）：
- fetch       ：优先零成本复用中央 Feed（BUILDER_CENTRAL_FEED_URL），不可用时自动回退直连 X API（SocialData / X API v2 / legacy twitterapi.io）→ 落盘 logs/last_context.txt
- raw-fetch   ：仅拉取 X List 原始推文与正文并原子落盘 logs/raw_cache.json（供并行预抓取）
- render      ：基于 logs/raw_cache.json 与实时共享账本本地过滤组装 logs/last_context.txt（过期则回退 fetch）
- send        ：读取写好的稿子文件 → 清洗 HTML → 推送飞书 + 同步 Notion + 写日志
- archive-only：读取写好的稿子文件 → 清洗 HTML → 仅归档本地与 Notion + 写日志（不推飞书）
- test-list   ：只读测试 X List 与数据源连通性，不写 run.log 或 last_context.txt

写稿规范在同目录 prompt.md，由 AI Agent 定时任务或 run.py draft/auto 读取。
"""

from __future__ import annotations

import argparse
import json
import os
import random
import re
import sys
import threading
import time
import traceback
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "shared"))
from twitterapi_content import (
    _twitterapi_url_pairs,
    _expand_text_twitterapi,
    _extract_ext_urls_twitterapi,
    _extract_tweet_raw_text_twitterapi,
    _looks_truncated_tweet_twitterapi,
    _looks_like_thread_start,
    _has_x_article_twitterapi,
    _has_complete_article_body_twitterapi,
    _extract_article_text_twitterapi,
    _format_tweet_text_twitterapi,
)
from bot_utils import (already_ran_today, load_sent_urls, url_key,
                       make_logger, make_pending_saver, proxy_ok,
                       emit_fetch_output, send_x_linked_report,
                       get_thread_session, atomic_json_write, validate_raw_cache,
                       sanitize_html, extract_hrefs, X_POST_RE,
                       extract_report_date, archive_and_sync_notion,
                       record_sent_urls, fetch_article_text,
                       load_daily_ledger, record_daily_ledger,
                       format_ledger_context,
                       format_recent_self_headlines,
                       parallel_map,
                       bot_now, bot_today,
                       redact_secrets)
from env_loader import build_bot_env

BASE = Path(__file__).parent
LOG_FILE = BASE / "logs" / "run.log"
JSONL_FILE = BASE / "logs" / "run.jsonl"
LOG_FILE.parent.mkdir(exist_ok=True)
CACHE_FILE = BASE / "pending_messages.json"
DRAFT_FILE = BASE / "logs" / "report_draft.txt"
FETCH_META = BASE / "logs" / "fetch_meta.json"
RAW_CACHE = BASE / "logs" / "raw_cache.json"
LAST_CONTEXT = BASE / "logs" / "last_context.txt"
SENT_URLS = BASE / "logs" / "sent_urls.json"


# 每位 builder 最多进多少条，避免高频账号刷屏挤掉其他人
PER_BUILDER_CAP = int(os.getenv("BUILDER_PER_ACCOUNT_CAP", "2"))
WINDOW_H = int(os.getenv("BUILDER_WINDOW_H", "24"))
LIST_SCAN_LIMIT = int(os.getenv("BUILDER_LIST_SCAN_LIMIT", "500"))
INCLUDE_REPLIES = os.getenv("BUILDER_INCLUDE_REPLIES", "0") == "1"
MAX_CONTEXT_TWEETS = int(os.getenv("BUILDER_MAX_CONTEXT_TWEETS", "40"))
# X Article 默认保留完整全文（50000 字符上限，设为 0 表示不截断；超限时显式标注）
_ARTICLE_EXCERPT_CHARS = int(os.getenv("BUILDER_ARTICLE_MAX_CHARS", "50000"))
_ARTICLE_FETCH_LIMIT = int(os.getenv("BUILDER_ARTICLE_FETCH_LIMIT", "12"))
_EXT_BLOG_EXCERPT_CHARS = int(os.getenv("BUILDER_EXT_BLOG_MAX_CHARS", "6000"))
_EXT_BLOG_FETCH_LIMIT = int(os.getenv("BUILDER_EXT_BLOG_FETCH_LIMIT", "10"))
_SELF_THREAD_MAX_TWEETS = int(os.getenv("BUILDER_SELF_THREAD_MAX_TWEETS", "15"))
_THREAD_FETCH_LIMIT = int(os.getenv("BUILDER_THREAD_FETCH_LIMIT", "12"))
BUILDER_CENTRAL_FEED_URL = os.getenv("BUILDER_CENTRAL_FEED_URL", "").strip()
BUILDER_CENTRAL_FEED_MAX_AGE_H = float(os.getenv("BUILDER_CENTRAL_FEED_MAX_AGE_H", "12") or "12")

FEISHU_WEBHOOK = os.getenv("FEISHU_WEBHOOK", "")

write_log = make_logger(LOG_FILE, JSONL_FILE)
save_pending = make_pending_saver(CACHE_FILE)
_PROXY = os.getenv("HTTPS_PROXY") or os.getenv("HTTP_PROXY")


def _proxy_ok() -> bool:
    """代理预检 + 端口/TUN 自愈，实现见 shared/bot_utils.proxy_ok。"""
    global _PROXY
    ok, _PROXY = proxy_ok(_PROXY, None)
    if ok and _PROXY:
        os.environ["HTTP_PROXY"] = _PROXY
        os.environ["HTTPS_PROXY"] = _PROXY
    return ok


def _load_plist_env_if_needed() -> None:
    """直接运行 test-list / archive-only 时补全环境变量，优先级与 env_loader 严格一致：
    shell env > bot/.env > plist > shared/.env > repo/.env。"""
    global _PROXY, FEISHU_WEBHOOK, PER_BUILDER_CAP, WINDOW_H, LIST_SCAN_LIMIT, INCLUDE_REPLIES, MAX_CONTEXT_TWEETS
    global _TOP_REPLY_FETCH_LIMIT, _TOP_REPLY_MIN_REPLIES
    global _ARTICLE_EXCERPT_CHARS, _ARTICLE_FETCH_LIMIT, _EXT_BLOG_EXCERPT_CHARS, _EXT_BLOG_FETCH_LIMIT
    global _SELF_THREAD_MAX_TWEETS, _THREAD_FETCH_LIMIT
    global BUILDER_CENTRAL_FEED_URL, BUILDER_CENTRAL_FEED_MAX_AGE_H
    merged = build_bot_env(BASE, "ai-builder-bot", repo_root=BASE.parent)
    for k, v in merged.items():
        if k not in os.environ:
            os.environ[k] = v
    _PROXY = os.getenv("HTTPS_PROXY") or os.getenv("HTTP_PROXY") or _PROXY
    FEISHU_WEBHOOK = os.getenv("FEISHU_WEBHOOK", FEISHU_WEBHOOK)
    PER_BUILDER_CAP = int(os.getenv("BUILDER_PER_ACCOUNT_CAP", str(PER_BUILDER_CAP)))
    WINDOW_H = int(os.getenv("BUILDER_WINDOW_H", str(WINDOW_H)))
    LIST_SCAN_LIMIT = int(os.getenv("BUILDER_LIST_SCAN_LIMIT", str(LIST_SCAN_LIMIT)))
    INCLUDE_REPLIES = os.getenv("BUILDER_INCLUDE_REPLIES", "0") == "1"
    MAX_CONTEXT_TWEETS = int(os.getenv("BUILDER_MAX_CONTEXT_TWEETS", str(MAX_CONTEXT_TWEETS)))
    _TOP_REPLY_FETCH_LIMIT = int(os.getenv("BUILDER_REPLY_THREADS", str(_TOP_REPLY_FETCH_LIMIT)))
    _TOP_REPLY_MIN_REPLIES = int(os.getenv("BUILDER_MIN_REPLIES_FOR_COMMENTS", str(_TOP_REPLY_MIN_REPLIES)))
    _ARTICLE_EXCERPT_CHARS = int(os.getenv("BUILDER_ARTICLE_MAX_CHARS", str(_ARTICLE_EXCERPT_CHARS)))
    _ARTICLE_FETCH_LIMIT = int(os.getenv("BUILDER_ARTICLE_FETCH_LIMIT", str(_ARTICLE_FETCH_LIMIT)))
    _EXT_BLOG_EXCERPT_CHARS = int(os.getenv("BUILDER_EXT_BLOG_MAX_CHARS", str(_EXT_BLOG_EXCERPT_CHARS)))
    _EXT_BLOG_FETCH_LIMIT = int(os.getenv("BUILDER_EXT_BLOG_FETCH_LIMIT", str(_EXT_BLOG_FETCH_LIMIT)))
    _SELF_THREAD_MAX_TWEETS = int(os.getenv("BUILDER_SELF_THREAD_MAX_TWEETS", str(_SELF_THREAD_MAX_TWEETS)))
    _THREAD_FETCH_LIMIT = int(os.getenv("BUILDER_THREAD_FETCH_LIMIT", str(_THREAD_FETCH_LIMIT)))
    BUILDER_CENTRAL_FEED_URL = os.getenv("BUILDER_CENTRAL_FEED_URL", "").strip()
    BUILDER_CENTRAL_FEED_MAX_AGE_H = _central_feed_max_age_h()


def _iso(s: str):
    """ISO8601 或 Twitter RFC2822 时间字符串转 aware datetime；解析失败返回 None。"""
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        pass
    try:
        dt = parsedate_to_datetime(s)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


TWITTERAPI_IO_BASE = "https://api.twitterapi.io"
SOCIALDATA_BASE = "https://api.socialdata.tools"
X_API_V2_BASE = "https://api.x.com/2"


def _central_feed_url() -> str:
    return (os.getenv("BUILDER_CENTRAL_FEED_URL") or "").strip()


def _central_feed_max_age_h() -> float:
    raw = (os.getenv("BUILDER_CENTRAL_FEED_MAX_AGE_H") or "12").strip()
    try:
        val = float(raw)
        return val if val > 0 else 12.0
    except ValueError:
        return 12.0


def _parse_list_id(raw: str) -> int | None:
    """支持纯数字 List ID 或完整 URL（https://x.com/i/lists/<id>）。"""
    val = (raw or "").strip()
    if not val:
        return None
    if val.isdigit():
        return int(val)
    m = re.search(r"/lists/(\d+)", val)
    return int(m.group(1)) if m else None


def _twitterapi_proxies() -> dict[str, str] | None:
    if not _PROXY:
        return None
    return {"http": _PROXY, "https": _PROXY}


_TWITTERAPI_RETRY_STATUSES = {429, 500, 502, 503, 504}


def _compute_retry_delay(attempt: int, retry_after: str | None = None) -> float:
    """计算带随机抖动的指数退避等待时长，优先尊重上游 Retry-After 响应头。"""
    if retry_after:
        try:
            ra = float(str(retry_after).strip())
            if ra > 0:
                return min(ra, 15.0)
        except (TypeError, ValueError):
            pass
    base = float(min(2 * (2 ** (attempt - 1)), 12))
    return round(base * (0.75 + random.uniform(0.0, 0.5)), 2)


def _http_get_with_retry(
    url: str,
    *,
    params: dict | None = None,
    headers: dict[str, str] | None = None,
    provider_name: str = "X API",
    timeout: int = 25,
    max_attempts: int = 4,
) -> requests.Response:
    """带抖动指数退避重试的只读 GET 请求，应对上游瞬时 5xx/429。"""
    proxies = _twitterapi_proxies()
    last_exc: Exception | None = None
    for attempt in range(1, max_attempts + 1):
        try:
            resp = get_thread_session().get(
                url,
                params=params,
                headers=headers,
                proxies=proxies,
                timeout=timeout,
            )
            if resp.status_code in _TWITTERAPI_RETRY_STATUSES and attempt < max_attempts:
                ra_hdr = resp.headers.get("Retry-After") if hasattr(resp, "headers") and hasattr(resp.headers, "get") else None
                delay = _compute_retry_delay(attempt, ra_hdr)
                print(
                    f"  [WARN] {provider_name} HTTP {resp.status_code}（第 {attempt}/{max_attempts} 次），{delay:.2f}s 后重试...",
                    file=sys.stderr,
                )
                time.sleep(delay)
                continue
            return resp
        except requests.RequestException as exc:
            last_exc = exc
            if attempt < max_attempts:
                delay = _compute_retry_delay(attempt)
                print(
                    f"  [WARN] {provider_name} 网络异常（第 {attempt}/{max_attempts} 次）：{redact_secrets(str(exc))}，{delay:.2f}s 后重试...",
                    file=sys.stderr,
                )
                time.sleep(delay)
                continue
            raise
    if last_exc:
        raise last_exc
    raise RuntimeError(f"{provider_name} 请求失败")


def _twitterapi_get(
    path: str,
    *,
    params: dict,
    api_key: str,
    timeout: int = 25,
    max_attempts: int = 4,
) -> requests.Response:
    """带短暂重试的 twitterapi.io GET 请求（legacy 兼容）。"""
    return _http_get_with_retry(
        f"{TWITTERAPI_IO_BASE}{path}",
        params=params,
        headers={"X-API-Key": api_key},
        provider_name="twitterapi.io",
        timeout=timeout,
        max_attempts=max_attempts,
    )


def _socialdata_get(
    path: str,
    *,
    params: dict | None = None,
    api_key: str,
    timeout: int = 25,
    max_attempts: int = 3,
) -> requests.Response:
    """带短暂重试的 SocialData API GET 请求。"""
    return _http_get_with_retry(
        f"{SOCIALDATA_BASE}{path}",
        params=params,
        headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"},
        provider_name="socialdata",
        timeout=timeout,
        max_attempts=max_attempts,
    )


def _x_api_v2_get(
    path: str,
    *,
    params: dict | None = None,
    bearer_token: str,
    timeout: int = 25,
    max_attempts: int = 3,
) -> requests.Response:
    """带短暂重试的官方 X API v2 GET 请求。"""
    return _http_get_with_retry(
        f"{X_API_V2_BASE}{path}",
        params=params,
        headers={"Authorization": f"Bearer {bearer_token}"},
        provider_name="x_api_v2",
        timeout=timeout,
        max_attempts=max_attempts,
    )


_ICYMI_RE = re.compile(
    r"\b(?:icymi|in case you missed it|resurfacing|reposting|bumping this)\b",
    re.IGNORECASE,
)
_TOP_REPLY_FETCH_LIMIT = int(os.getenv("BUILDER_REPLY_THREADS", "16"))
_TOP_REPLY_MIN_REPLIES = int(os.getenv("BUILDER_MIN_REPLIES_FOR_COMMENTS", "5"))
_MAX_REPLIES_PER_POST = 5
_REPLY_TEXT_MAX_CHARS = 800
_MAX_AUTHOR_SELF_REPLIES = 1  # 单帖作者自评最多占 1 席，强制把其余席位留给外部高赞社区回复


def _discussion_rank(row: dict) -> tuple[int, int]:
    return (-row["heat_score"], -int(row.get("likes") or 0))


def _calc_discussion_heat(row: dict) -> int:
    """参照 Hacker News 综合热度分，兼顾点赞量与评论区讨论激烈度。

    replies 权重 x12，quotes x8，retweets x3：让高赞高讨论的 builder 讨论帖自然浮到最前；
    同时对 ICYMI / 7 天内已播外链二次转发做 0.25 折降权，杜绝冷饭霸榜。"""
    likes = int(row.get("likes") or 0)
    replies = int(row.get("replies") or 0)
    retweets = int(row.get("retweets") or 0)
    quotes = int(row.get("quotes") or 0)
    score = likes + replies * 12 + retweets * 3 + quotes * 8
    if row.get("has_article"):
        score += 180
    if row.get("is_repeat_ext") or row.get("is_icymi"):
        score = int(score * 0.25)
    return score


_CROSS_AUTHOR_TARGET_CAP = 2
_QUOTE_BLOCK_SPLIT_RE = re.compile(r"\s*\[(?:引用|Quoted)\s+")
_URL_STRIP_RE = re.compile(r"https?://\S+")
_MENTION_STRIP_RE = re.compile(r"(?:^|\s)\.?@[A-Za-z0-9_]+")
_ALNUM_CJK_RE = re.compile(r"[A-Za-z0-9\u4e00-\u9fff]+")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_WORD_RE = re.compile(r"[A-Za-z0-9_]+")
_REACTION_QT_RE = re.compile(
    r"^(?:agree|agreed|this is (?:incredible|amazing|huge|wild|insane|great|awesome|cool|true|so good)|"
    r"cool|nice|wow|wild|huge|true|exactly|indeed|based|interesting|congrats|congratulations|"
    r"100%|same|yep|yes|lol|lmao|great thread|must read|worth reading|check this out|"
    r"very cool|love this|so true|big if true|spot on|well said)[!.,\s:)\U00010000-\U0010ffff]*$",
    re.IGNORECASE,
)


def _strip_own_tweet_text(text: str) -> str:
    """剥除末尾拼接的 `[引用 ...]`、URL 与 @mention，提取作者自身有效表达。"""
    own = _QUOTE_BLOCK_SPLIT_RE.split(text or "", maxsplit=1)[0]
    own = _URL_STRIP_RE.sub(" ", own)
    own = _MENTION_STRIP_RE.sub(" ", own)
    return re.sub(r"\s+", " ", own).strip()


def _is_low_signal_tweet(row: dict) -> bool:
    """第一道漏斗：识别并过滤低质/纯情绪水帖，为后续硬核一手帖腾出名额。"""
    if row.get("has_article") or row.get("ext_urls"):
        return False
    own = _strip_own_tweet_text(str(row.get("text") or ""))
    cjk_cnt = len(_CJK_RE.findall(own))
    alnum_cjk_len = sum(len(m) for m in _ALNUM_CJK_RE.findall(own))
    wc = cjk_cnt + len(_WORD_RE.findall(own))
    likes = int(row.get("likes") or 0)
    replies = int(row.get("replies") or 0)

    if row.get("isQuote"):
        if cjk_cnt < 6 and alnum_cjk_len < 12 and likes < 500 and replies < 40:
            return True
        if _REACTION_QT_RE.match(own) and likes < 300 and replies < 30:
            return True
        return False

    if cjk_cnt >= 12:
        return False
    return (alnum_cjk_len < 30 or wc < 6) and likes < 1500 and replies < 100


def _is_specific_ext_url(url: str) -> bool:
    """判断外链是否指向具体文章/播客单页，避免仅共享域名首页（如 https://vercel.com）误折叠。"""
    try:
        parts = urlsplit((url or "").strip())
    except Exception:
        return False
    return len((parts.path or "").strip("/")) >= 4 or bool(parts.query)


def _apply_quality_funnel(
    raw_rows: list[dict],
    *,
    per_builder_cap: int | None = None,
    cross_author_target_cap: int = _CROSS_AUTHOR_TARGET_CAP,
) -> tuple[list[dict], dict[str, int]]:
    """四阶段低噪与多样性漏斗：低质水帖过滤 → 同作者/跨作者同源刷屏折叠 → 单作者配额限制。"""
    cap = PER_BUILDER_CAP if per_builder_cap is None else max(1, int(per_builder_cap))

    stage1: list[dict] = []
    dropped_low_signal = 0
    for r in raw_rows:
        if _is_low_signal_tweet(r):
            dropped_low_signal += 1
        else:
            stage1.append(r)

    stage1.sort(key=_discussion_rank)

    author_seen: dict[str, set[str]] = {}
    global_target_authors: dict[str, set[str]] = {}
    stage2: list[dict] = []
    dropped_cluster = 0
    for r in stage1:
        handle_l = (r.get("handle") or "").strip().lower()
        my_uk = url_key(r.get("url") or "")
        qt_uk = url_key(r.get("qt_url") or "")
        a_keys: set[str] = set()
        shared_keys: set[str] = set()
        if my_uk:
            a_keys.add(f"self:{my_uk}")
        if qt_uk:
            a_keys.add(f"qt:{qt_uk}")
            shared_keys.add(f"qt:{qt_uk}")
            if handle_l and f"/{handle_l}/status/" in qt_uk.lower():
                a_keys.add(f"self:{qt_uk}")
        for eu in (r.get("ext_urls") or []):
            if _is_specific_ext_url(eu):
                e_uk = url_key(eu)
                if e_uk:
                    a_keys.add(f"ext:{e_uk}")
                    shared_keys.add(f"ext:{e_uk}")

        seen_a = author_seen.setdefault(handle_l, set())
        if not r.get("has_article"):
            if a_keys & seen_a:
                dropped_cluster += 1
                continue
            if cross_author_target_cap > 0 and any(
                len(global_target_authors.get(tk, set()) - {handle_l}) >= cross_author_target_cap
                for tk in shared_keys
            ):
                dropped_cluster += 1
                continue

        seen_a.update(a_keys)
        for tk in shared_keys:
            global_target_authors.setdefault(tk, set()).add(handle_l)
        stage2.append(r)

    by_author_cnt: dict[str, int] = {}
    kept: list[dict] = []
    dropped_cap = 0
    for r in stage2:
        handle_l = (r.get("handle") or "").strip().lower()
        cnt = by_author_cnt.get(handle_l, 0)
        if cnt >= cap:
            dropped_cap += 1
            continue
        by_author_cnt[handle_l] = cnt + 1
        kept.append(r)

    return kept, {
        "dropped_low_signal": dropped_low_signal,
        "dropped_cluster": dropped_cluster,
        "dropped_cap": dropped_cap,
    }


def _select_diverse_context_rows(rows: list[dict], *, limit: int | None = None) -> list[dict]:
    """二波次广度优先入围：先保障每位活跃 builder 至少 1 条非冷饭高热帖，再补第 2 条与冷饭帖。"""
    max_n = MAX_CONTEXT_TWEETS if limit is None else max(0, int(limit))
    if max_n <= 0:
        return []
    if len(rows) <= max_n:
        return list(rows)

    ranked = sorted(enumerate(rows), key=lambda pair: _discussion_rank(pair[1]))
    picked_indices: set[int] = set()
    picked: list[dict] = []
    seen_handles: set[str] = set()

    for idx, r in ranked:
        if r.get("is_repeat_ext") or r.get("is_icymi"):
            continue
        hl = (r.get("handle") or "").strip().lower()
        if hl and hl in seen_handles:
            continue
        if hl:
            seen_handles.add(hl)
        picked.append(r)
        picked_indices.add(idx)
        if len(picked) >= max_n:
            break

    if len(picked) < max_n:
        for idx, r in ranked:
            if idx in picked_indices or r.get("is_repeat_ext") or r.get("is_icymi"):
                continue
            picked.append(r)
            picked_indices.add(idx)
            if len(picked) >= max_n:
                break

    if len(picked) < max_n:
        for idx, r in ranked:
            if idx in picked_indices:
                continue
            picked.append(r)
            picked_indices.add(idx)
            if len(picked) >= max_n:
                break

    picked.sort(key=_discussion_rank)
    return picked


def _pick_diverse_reply_candidates(
    rows: list[dict],
    *,
    limit: int | None = None,
    min_replies: int | None = None,
) -> list[dict]:
    """广度优先挑选深抓评论区的高讨论帖：第 1 轮每人至多 1 槽，余量在第 2 轮补第 2 槽。"""
    eff_limit = _TOP_REPLY_FETCH_LIMIT if limit is None else int(limit)
    eff_min = _TOP_REPLY_MIN_REPLIES if min_replies is None else int(min_replies)
    eligible = [
        r for r in rows
        if r.get("replies", 0) >= eff_min and not r.get("is_repeat_ext") and not r.get("is_icymi")
    ]
    picked: list[dict] = []
    picked_ids: set[int] = set()
    author_cnt: dict[str, int] = {}

    for idx, r in enumerate(eligible):
        ah = (r.get("handle") or "").lower()
        if author_cnt.get(ah, 0) >= 1:
            continue
        author_cnt[ah] = 1
        picked.append(r)
        picked_ids.add(idx)
        if len(picked) >= eff_limit:
            return picked

    for idx, r in enumerate(eligible):
        if idx in picked_ids:
            continue
        ah = (r.get("handle") or "").lower()
        if author_cnt.get(ah, 0) >= 2:
            continue
        author_cnt[ah] = author_cnt.get(ah, 0) + 1
        picked.append(r)
        if len(picked) >= eff_limit:
            break

    return picked


def _clip_article_text(text: str, *, limit: int | None = None) -> tuple[str, int, bool]:
    """按上限裁剪 X Article 正文（limit <= 0 表示保留全文），返回 (文本, 原文总字符数, 是否截断)。"""
    raw = (text or "").strip()
    total = len(raw)
    eff_limit = _ARTICLE_EXCERPT_CHARS if limit is None else int(limit)
    if eff_limit > 0 and total > eff_limit:
        return raw[:eff_limit], total, True
    return raw, total, False


def _fetch_tweets_by_ids(tweet_ids: list[str], api_key: str) -> dict[str, dict]:
    """批量调用 /twitter/tweets 回查疑似被列表流截断的 Note Tweet / 长帖完整正文。"""
    clean_ids = [str(tid).strip() for tid in tweet_ids if str(tid).strip()]
    if not clean_ids:
        return {}
    out: dict[str, dict] = {}
    for start in range(0, len(clean_ids), 20):
        batch = clean_ids[start : start + 20]
        try:
            resp = _twitterapi_get(
                "/twitter/tweets",
                params={"tweet_ids": ",".join(batch)},
                api_key=api_key,
                timeout=20,
                max_attempts=2,
            )
            if resp.status_code >= 400:
                continue
            payload = resp.json()
        except Exception as exc:
            print(
                f"  [WARN] 批量补全长帖失败 ({len(batch)} 条): {redact_secrets(str(exc))}",
                file=sys.stderr,
            )
            continue
        tweets = (
            (payload.get("tweets") or payload.get("data") or [])
            if isinstance(payload, dict)
            else (payload if isinstance(payload, list) else [])
        )
        for item in tweets:
            if not isinstance(item, dict):
                continue
            tid = str(item.get("id") or "").strip()
            if tid:
                out[tid] = item
    return out


def _thread_part_sort_key(part: dict) -> tuple[str, int, str]:
    pid = str(part.get("id") or "")
    return (
        str(part.get("createdAt") or ""),
        int(pid) if pid.isdigit() else 0,
        pid,
    )


def _merge_thread_parts(
    existing: list[dict],
    incoming: list[dict],
    *,
    root_id: str,
    max_parts: int | None = None,
) -> list[dict]:
    """按时间顺序合并并去重作者自回复长线程续篇。"""
    cap = _SELF_THREAD_MAX_TWEETS if max_parts is None else max(0, int(max_parts))
    if cap <= 0:
        return []
    by_id: dict[str, dict] = {}
    for part in list(existing or []) + list(incoming or []):
        if not isinstance(part, dict):
            continue
        pid = str(part.get("id") or "").strip()
        txt = (part.get("text") or "").strip()
        if not pid or pid == str(root_id).strip() or not txt:
            continue
        prev = by_id.get(pid)
        if prev is None or len(txt) > len(str(prev.get("text") or "")):
            by_id[pid] = {
                "id": pid,
                "text": txt,
                "url": str(part.get("url") or "").strip(),
                "createdAt": str(part.get("createdAt") or "").strip(),
                "ext_urls": list(part.get("ext_urls") or []),
            }
    merged = sorted(by_id.values(), key=_thread_part_sort_key)
    return merged[:cap]


def _extract_self_thread_parts(
    raw_tweets: list[dict],
    tweet_id: str,
    root_handle: str,
    *,
    conversation_id: str | None = None,
    max_parts: int | None = None,
) -> list[dict]:
    """从同会话推文列表中按回复链筛选并拼接作者连发长线程续篇。"""
    root_id_s = str(tweet_id).strip()
    expected_conv = str(conversation_id or tweet_id).strip()
    root_handle_l = (root_handle or "").strip().lower()
    if not root_handle_l:
        return []

    same_author_items: list[dict] = []
    for item in raw_tweets:
        if not isinstance(item, dict):
            continue
        rid = str(item.get("id") or "").strip()
        if not rid or rid == root_id_s:
            continue
        author = item.get("author") or {}
        handle = (author.get("userName") or author.get("username") or "").lstrip("@").strip()
        if handle.lower() != root_handle_l:
            continue
        conv_id = str(item.get("conversationId") or "").strip()
        if conv_id and conv_id not in (root_id_s, expected_conv):
            continue
        reply_to_user = (item.get("inReplyToUsername") or "").lstrip("@").strip().lower()
        if reply_to_user and reply_to_user != root_handle_l:
            continue
        same_author_items.append(item)

    same_author_items.sort(
        key=lambda t: (
            str(t.get("createdAt") or ""),
            int(str(t.get("id"))) if str(t.get("id") or "").isdigit() else 0,
        )
    )
    chain_ids: set[str] = {root_id_s}
    parts: list[dict] = []
    for item in same_author_items:
        rid = str(item.get("id") or "").strip()
        parent_id = str(item.get("inReplyToId") or "").strip()
        if parent_id and parent_id not in chain_ids:
            continue
        txt = _format_tweet_text_twitterapi(item).strip()
        if not txt:
            continue
        chain_ids.add(rid)
        author = item.get("author") or {}
        handle = (author.get("userName") or author.get("username") or root_handle).lstrip("@").strip()
        t_dt = _iso(str(item.get("createdAt") or ""))
        parts.append({
            "id": rid,
            "text": txt,
            "url": f"https://x.com/{handle}/status/{rid}",
            "createdAt": t_dt.astimezone(timezone.utc).isoformat() if t_dt else str(item.get("createdAt") or ""),
            "ext_urls": _extract_ext_urls_twitterapi(item),
        })
    return _merge_thread_parts([], parts, root_id=root_id_s, max_parts=max_parts)


def _fetch_author_self_thread(
    tweet_id: str,
    root_handle: str,
    api_key: str,
    *,
    conversation_id: str | None = None,
    max_parts: int | None = None,
) -> list[dict]:
    """调用 /twitter/tweet/thread_context 补全作者连发长线程（1/N → N/N）。"""
    resp = _twitterapi_get(
        "/twitter/tweet/thread_context",
        params={"tweetId": str(tweet_id)},
        api_key=api_key,
        timeout=18,
        max_attempts=2,
    )
    if resp.status_code >= 400:
        return []
    payload = resp.json()
    raw_tweets = (
        (payload.get("tweets") or payload.get("data") or [])
        if isinstance(payload, dict)
        else (payload if isinstance(payload, list) else [])
    )
    return _extract_self_thread_parts(
        raw_tweets,
        tweet_id,
        root_handle,
        conversation_id=conversation_id,
        max_parts=max_parts,
    )


def _rank_and_pick_top_replies(
    raw_replies: list[dict],
    tweet_id: str,
    root_handle: str,
    *,
    max_replies: int = _MAX_REPLIES_PER_POST,
    conversation_id: str | None = None,
    exclude_ids: set[str] | None = None,
) -> list[dict]:
    """过滤推广广告/无关回复，按热度精选高赞评论并限制单帖作者自评席位。"""
    cleaned: list[dict] = []
    seen_ids: set[str] = {str(tweet_id)} | {str(x).strip() for x in (exclude_ids or set()) if str(x).strip()}
    for item in raw_replies:
        if not isinstance(item, dict):
            continue
        rid = str(item.get("id") or "").strip()
        if not rid or rid in seen_ids:
            continue
        # 严格拦截混入的推广广告与“猜你喜欢”无关推文（它们 isReply=False 或 conversationId 不同）
        if not item.get("isReply") and not item.get("inReplyToId"):
            continue
        conv_id = str(item.get("conversationId") or "").strip()
        expected_conv = str(conversation_id or tweet_id).strip()
        if conv_id and conv_id not in (str(tweet_id), expected_conv):
            continue
        seen_ids.add(rid)
        author = item.get("author") or {}
        handle = (author.get("userName") or author.get("username") or "").lstrip("@").strip()
        if not handle:
            continue
        txt = _expand_text_twitterapi(
            _extract_tweet_raw_text_twitterapi(item),
            _twitterapi_url_pairs(item),
        )
        # 剥掉开头的连续 @mention，衡量真实评论信息量
        body_no_mentions = re.sub(r"^(?:@[A-Za-z0-9_]+\s+)+", "", txt).strip()
        if len(body_no_mentions) < 20:
            continue
        likes = int(item.get("likeCount") or item.get("favoriteCount") or 0)
        reps = int(item.get("replyCount") or 0)
        is_author_self = handle.lower() == (root_handle or "").lower()
        r_score = likes * 3 + reps * 5 + (60 if is_author_self else 0) + min(len(body_no_mentions), 160) // 4
        cleaned.append({
            "id": rid,
            "handle": handle,
            "name": (author.get("name") or handle).strip(),
            "likes": likes,
            "replies": reps,
            "is_author": is_author_self,
            "text": body_no_mentions.replace("\n", " ")[:_REPLY_TEXT_MAX_CHARS],
            "url": f"https://x.com/{handle}/status/{rid}",
            "_score": r_score,
        })
    cleaned.sort(key=lambda d: (-d["_score"], -d["likes"]))
    # 防止作者连续自评把席位全占满：作者追评最多保留 _MAX_AUTHOR_SELF_REPLIES 条
    author_reps = [d for d in cleaned if d["is_author"]][:_MAX_AUTHOR_SELF_REPLIES]
    other_reps = [d for d in cleaned if not d["is_author"]]
    picked = author_reps + other_reps[: max(0, max_replies - len(author_reps))]
    if len(picked) < max_replies:
        used_urls = {d["url"] for d in picked}
        for d in cleaned:
            if d["url"] not in used_urls:
                picked.append(d)
                used_urls.add(d["url"])
            if len(picked) >= max_replies:
                break
    picked.sort(key=lambda d: (-d["_score"], -d["likes"]))
    return [{k: v for k, v in d.items() if k != "_score"} for d in picked[:max_replies]]


def _fetch_tweet_top_replies(
    tweet_id: str,
    root_handle: str,
    api_key: str,
    *,
    max_replies: int = _MAX_REPLIES_PER_POST,
    conversation_id: str | None = None,
    exclude_ids: set[str] | None = None,
) -> list[dict]:
    """通过 twitterapi.io /twitter/tweet/replies/v2 (Relevance) 拉取高赞/高价值评论区交锋。"""
    resp = _twitterapi_get(
        "/twitter/tweet/replies/v2",
        params={"tweetId": str(tweet_id), "queryType": "Relevance"},
        api_key=api_key,
        timeout=18,
        max_attempts=2,
    )
    if resp.status_code >= 400:
        return []
    payload = resp.json()
    raw_replies = (payload.get("tweets") or payload.get("replies") or []) if isinstance(payload, dict) else []
    return _rank_and_pick_top_replies(
        raw_replies,
        tweet_id,
        root_handle,
        max_replies=max_replies,
        conversation_id=conversation_id,
        exclude_ids=exclude_ids,
    )


def _fetch_twitterapi_article(tweet_id: str, api_key: str) -> tuple[str, str]:
    resp = _twitterapi_get(
        "/twitter/article",
        params={"tweet_id": str(tweet_id)},
        api_key=api_key,
        timeout=25,
        max_attempts=3,
    )
    resp.raise_for_status()
    payload = resp.json()
    art = None
    if isinstance(payload, dict):
        for key in ("article", "data"):
            cand = payload.get(key)
            if isinstance(cand, dict) and cand:
                art = cand
                break
        if art is None and any(payload.get(k) for k in ("contents", "contentState", "content_state", "body", "blocks", "title")):
            art = payload
    return _extract_article_text_twitterapi(art)


def _normalize_socialdata_tweet(raw: dict) -> dict:
    """将 SocialData v1.1 风格推文 JSON 归一化为内部通用推文结构。"""
    user = raw.get("user") or raw.get("author") or {}
    handle = (user.get("screen_name") or user.get("userName") or user.get("username") or "").lstrip("@").strip()
    t_id = str(raw.get("id_str") or raw.get("id") or "").strip()
    in_reply_to_id = str(
        raw.get("in_reply_to_status_id_str") or raw.get("in_reply_to_status_id") or raw.get("inReplyToId") or ""
    ).strip()
    qt_raw = raw.get("quoted_status") or raw.get("quoted_tweet") or raw.get("quotedTweet")
    rt_raw = raw.get("retweeted_status") or raw.get("retweeted_tweet") or raw.get("retweetedTweet")
    art = raw.get("article")
    art_norm = dict(art) if isinstance(art, dict) else art
    if isinstance(art_norm, dict) and raw.get("markdown") and not art_norm.get("markdown"):
        art_norm["markdown"] = raw["markdown"]
    out: dict[str, Any] = {
        "id": t_id,
        "conversationId": str(raw.get("conversation_id_str") or raw.get("conversation_id") or raw.get("conversationId") or t_id).strip(),
        "createdAt": str(raw.get("tweet_created_at") or raw.get("created_at") or raw.get("createdAt") or "").strip(),
        "fullText": raw.get("full_text") or raw.get("fullText") or raw.get("text") or "",
        "text": raw.get("full_text") or raw.get("fullText") or raw.get("text") or "",
        "author": {
            "userName": handle,
            "name": (user.get("name") or handle).strip(),
            "description": user.get("description") or "",
        },
        "likeCount": int(raw.get("favorite_count") or raw.get("like_count") or raw.get("likeCount") or 0),
        "retweetCount": int(raw.get("retweet_count") or raw.get("retweetCount") or 0),
        "replyCount": int(raw.get("reply_count") or raw.get("replyCount") or 0),
        "quoteCount": int(raw.get("quote_count") or raw.get("quoteCount") or 0),
        "isReply": bool(raw.get("isReply") or in_reply_to_id),
        "inReplyToId": in_reply_to_id,
        "inReplyToUsername": (raw.get("in_reply_to_screen_name") or raw.get("inReplyToUsername") or "").lstrip("@").strip(),
        "quoted_tweet": _normalize_socialdata_tweet(qt_raw) if isinstance(qt_raw, dict) else None,
        "retweeted_tweet": rt_raw,
        "entities": raw.get("entities") or {},
        "extended_entities": raw.get("extended_entities") or raw.get("extendedEntities") or {},
        "truncated": bool(raw.get("truncated")),
    }
    if raw.get("note_tweet") is not None:
        out["note_tweet"] = raw["note_tweet"]
    if raw.get("extended_tweet") is not None:
        out["extended_tweet"] = raw["extended_tweet"]
    if isinstance(art_norm, dict) and art_norm:
        out["article"] = art_norm
    return out


def _fetch_socialdata_tweets_by_ids(tweet_ids: list[str], api_key: str) -> dict[str, dict]:
    """按单条 ID 补全 SocialData 疑似截断的长帖正文。"""
    out: dict[str, dict] = {}
    for raw_id in tweet_ids:
        tid = str(raw_id or "").strip()
        if not tid:
            continue
        try:
            resp = _socialdata_get(
                f"/twitter/tweets/{tid}",
                api_key=api_key,
                timeout=18,
                max_attempts=2,
            )
            if resp.status_code != 200:
                continue
            payload = resp.json()
            if isinstance(payload, dict):
                raw_obj = payload.get("tweet") or payload.get("data") or payload
                if isinstance(raw_obj, dict):
                    norm = _normalize_socialdata_tweet(raw_obj)
                    if norm.get("id"):
                        out[str(norm["id"])] = norm
        except Exception:
            continue
    return out


def _fetch_socialdata_article(tweet_id: str, api_key: str) -> tuple[str, str]:
    """调用 SocialData /v2/twitter/article/{id}（回退 v1）拉取 X Article 完整正文。"""
    for path in (f"/v2/twitter/article/{tweet_id}", f"/twitter/article/{tweet_id}"):
        resp = _socialdata_get(
            path,
            api_key=api_key,
            timeout=25,
            max_attempts=2,
        )
        if resp.status_code != 200:
            continue
        payload = resp.json()
        if not isinstance(payload, dict):
            continue
        inner = payload.get("article") if isinstance(payload.get("article"), dict) else payload.get("data")
        cand = dict(inner) if isinstance(inner, dict) else dict(payload)
        for top_key in ("title", "markdown", "plain_text", "plainText", "body"):
            if payload.get(top_key) and not cand.get(top_key):
                cand[top_key] = payload[top_key]
        title = str(cand.get("title") or "").strip()
        markdown = str(cand.get("markdown") or "").strip()
        if markdown:
            return title, markdown
        ext_title, ext_body = _extract_article_text_twitterapi(cand)
        if ext_body:
            return ext_title or title, ext_body
    return "", ""


def _fetch_socialdata_self_thread(
    tweet_id: str,
    root_handle: str,
    api_key: str,
    *,
    conversation_id: str | None = None,
    max_parts: int | None = None,
) -> list[dict]:
    resp = _socialdata_get(
        f"/twitter/thread/{tweet_id}",
        api_key=api_key,
        timeout=18,
        max_attempts=3,
    )
    raw_tweets: list = []
    if resp.status_code == 200:
        payload = resp.json()
        raw_tweets = (
            (payload.get("tweets") or payload.get("data") or [])
            if isinstance(payload, dict)
            else (payload if isinstance(payload, list) else [])
        )
    elif resp.status_code >= 500 or resp.status_code == 404:
        conv_target = str(conversation_id or tweet_id).strip()
        clean_handle = str(root_handle or "").lstrip("@").strip()
        if conv_target:
            query = (
                f"conversation_id:{conv_target} from:{clean_handle}"
                if clean_handle
                else f"conversation_id:{conv_target}"
            )
            search_resp = _socialdata_get(
                "/twitter/search",
                params={"query": query, "type": "Latest"},
                api_key=api_key,
                timeout=18,
                max_attempts=2,
            )
            if search_resp.status_code == 200:
                payload = search_resp.json()
                raw_tweets = (
                    (payload.get("tweets") or payload.get("data") or [])
                    if isinstance(payload, dict)
                    else (payload if isinstance(payload, list) else [])
                )
    if not raw_tweets:
        return []
    norm_tweets = [_normalize_socialdata_tweet(t) for t in raw_tweets if isinstance(t, dict)]
    return _extract_self_thread_parts(
        norm_tweets,
        tweet_id,
        root_handle,
        conversation_id=conversation_id,
        max_parts=max_parts,
    )


def _fetch_socialdata_top_replies(
    tweet_id: str,
    root_handle: str,
    api_key: str,
    *,
    max_replies: int = _MAX_REPLIES_PER_POST,
    conversation_id: str | None = None,
    exclude_ids: set[str] | None = None,
) -> list[dict]:
    resp = _socialdata_get(
        f"/twitter/tweets/{tweet_id}/comments",
        api_key=api_key,
        timeout=18,
        max_attempts=3,
    )
    raw_replies: list[dict] = []
    if resp.status_code == 200:
        payload = resp.json()
        raw_replies = (
            (payload.get("tweets") or payload.get("comments") or payload.get("data") or [])
            if isinstance(payload, dict)
            else []
        )
    elif resp.status_code >= 500 or resp.status_code == 404:
        conv_target = str(conversation_id or tweet_id).strip()
        if conv_target:
            s_resp = _socialdata_get(
                "/twitter/search",
                params={"query": f"conversation_id:{conv_target}", "type": "Top"},
                api_key=api_key,
                timeout=18,
                max_attempts=2,
            )
            if s_resp.status_code == 200:
                s_payload = s_resp.json()
                raw_replies = (
                    (s_payload.get("tweets") or s_payload.get("data") or [])
                    if isinstance(s_payload, dict)
                    else []
                )
    if not raw_replies:
        return []
    norm_replies = [_normalize_socialdata_tweet(t) for t in raw_replies if isinstance(t, dict)]
    return _rank_and_pick_top_replies(
        norm_replies,
        tweet_id,
        root_handle,
        max_replies=max_replies,
        conversation_id=conversation_id,
        exclude_ids=exclude_ids,
    )


def _normalize_x_api_v2_tweet(
    raw: dict,
    *,
    users_by_id: dict[str, dict],
    tweets_by_id: dict[str, dict],
    _depth: int = 0,
) -> dict:
    """将官方 X API v2 推文 JSON（含 note_tweet、article.plain_text）归一化为内部通用结构。"""
    author_id = str(raw.get("author_id") or "").strip()
    user = users_by_id.get(author_id) or {}
    handle = (user.get("username") or user.get("userName") or "").lstrip("@").strip()
    t_id = str(raw.get("id") or "").strip()
    pm = raw.get("public_metrics") if isinstance(raw.get("public_metrics"), dict) else {}
    refs = raw.get("referenced_tweets") if isinstance(raw.get("referenced_tweets"), list) else []
    is_rt = False
    is_reply = bool(raw.get("in_reply_to_user_id"))
    in_reply_to_id = ""
    quoted_obj = None
    for ref in refs:
        if not isinstance(ref, dict):
            continue
        r_type = str(ref.get("type") or "")
        r_id = str(ref.get("id") or "").strip()
        if r_type == "retweeted":
            is_rt = True
        elif r_type == "replied_to":
            is_reply = True
            if r_id:
                in_reply_to_id = r_id
        elif r_type == "quoted" and r_id and _depth < 1:
            qt_raw = tweets_by_id.get(r_id)
            if isinstance(qt_raw, dict):
                quoted_obj = _normalize_x_api_v2_tweet(
                    qt_raw,
                    users_by_id=users_by_id,
                    tweets_by_id=tweets_by_id,
                    _depth=_depth + 1,
                )
    reply_user_obj = users_by_id.get(str(raw.get("in_reply_to_user_id") or "").strip()) or {}
    out: dict[str, Any] = {
        "id": t_id,
        "conversationId": str(raw.get("conversation_id") or t_id).strip(),
        "createdAt": str(raw.get("created_at") or "").strip(),
        "text": raw.get("text") or "",
        "author": {
            "userName": handle,
            "name": (user.get("name") or handle).strip(),
            "description": user.get("description") or "",
        },
        "likeCount": int(pm.get("like_count") or 0),
        "retweetCount": int(pm.get("retweet_count") or 0),
        "replyCount": int(pm.get("reply_count") or 0),
        "quoteCount": int(pm.get("quote_count") or 0),
        "isReply": is_reply,
        "inReplyToId": in_reply_to_id,
        "inReplyToUsername": (reply_user_obj.get("username") or "").lstrip("@").strip(),
        "quoted_tweet": quoted_obj,
        "retweeted_tweet": {"id": t_id} if is_rt else None,
        "entities": raw.get("entities") or {},
    }
    if isinstance(raw.get("note_tweet"), dict):
        out["note_tweet"] = raw["note_tweet"]
    if isinstance(raw.get("article"), dict) and raw["article"]:
        out["article"] = raw["article"]
    return out


def _ingest_and_enrich_tweets(
    raw_tweets_iter,
    *,
    backend: str,
    list_id: int,
    sent_before: set,
    ledger_x_ids: set | None = None,
    enrich_details: bool = True,
    per_builder_cap: int | None = None,
    hydrate_fn=None,
    article_fn=None,
    thread_fn=None,
    replies_fn=None,
) -> tuple[list, dict]:
    """统一执行时间窗过滤、本地去重、自回复线程合并、四阶段漏斗与并发深抓。"""
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=WINDOW_H)

    by_author: dict[str, list[dict]] = {}
    self_replies_by_conv: dict[str, list[dict]] = {}
    seen_in_run: set[str] = set()
    dropped_rt = dropped_reply = dropped_old = dropped_dup = 0
    old_streak = 0
    scanned = 0

    for t in raw_tweets_iter:
        if not isinstance(t, dict):
            continue
        scanned += 1
        if scanned > LIST_SCAN_LIMIT:
            break

        t_date = _iso(str(t.get("createdAt") or ""))
        if t_date is not None and t_date < cutoff:
            dropped_old += 1
            old_streak += 1
            if old_streak >= 8:
                break
            continue
        old_streak = 0

        raw_text = _extract_tweet_raw_text_twitterapi(t)
        if t.get("retweeted_tweet") or t.get("retweetedTweet") or raw_text.startswith("RT @"):
            dropped_rt += 1
            continue

        author = t.get("author") or {}
        handle = (author.get("userName") or author.get("username") or "").lstrip("@").strip()
        if not handle:
            continue

        is_reply = bool(t.get("isReply") or t.get("inReplyToId"))
        reply_user = (t.get("inReplyToUsername") or "").lstrip("@").strip()
        is_self_reply = is_reply and bool(reply_user) and reply_user.lower() == handle.lower()
        if not INCLUDE_REPLIES and is_reply and not is_self_reply:
            dropped_reply += 1
            continue

        t_id = str(t.get("id") or "").strip()
        if not t_id:
            continue
        url = f"https://x.com/{handle}/status/{t_id}"
        uk = url_key(url)
        if (
            uk in sent_before
            or uk in seen_in_run
            or (ledger_x_ids and t_id in ledger_x_ids)
        ):
            dropped_dup += 1
            continue
        seen_in_run.add(uk)

        has_art = _has_x_article_twitterapi(t)
        art_obj = t.get("article") if isinstance(t.get("article"), dict) else None
        art_title = (art_obj.get("title") or "").strip() if art_obj else ""
        art_complete = _has_complete_article_body_twitterapi(art_obj)
        _, initial_raw = _extract_article_text_twitterapi(art_obj) if art_obj else ("", "")
        initial_full, initial_total, initial_trunc = (
            _clip_article_text(initial_raw) if art_complete else ("", 0, False)
        )

        formatted_text = _format_tweet_text_twitterapi(t)
        ext_urls = _extract_ext_urls_twitterapi(t)
        qt_obj = t.get("quoted_tweet") or t.get("quotedTweet")
        qt_url = ""
        if isinstance(qt_obj, dict):
            q_au = qt_obj.get("author") or {}
            q_u = (q_au.get("userName") or q_au.get("username") or "").lstrip("@").strip()
            q_id = str(qt_obj.get("id") or "").strip()
            qt_url = (qt_obj.get("url") or qt_obj.get("twitterUrl") or "").strip()
            if not qt_url and q_u and q_id:
                qt_url = f"https://x.com/{q_u}/status/{q_id}"
        is_repeat_ext = any(url_key(u) in sent_before for u in ext_urls) or bool(
            qt_url and url_key(qt_url) in sent_before
        )
        is_icymi = bool(_ICYMI_RE.search(formatted_text))
        conv_id = str(t.get("conversationId") or t_id).strip()

        row_obj = {
            "id": int(t_id) if t_id.isdigit() else t_id,
            "conversation_id": conv_id,
            "handle": handle,
            "name": (author.get("name") or handle).strip(),
            "bio": (author.get("description") or "").replace("\n", " ").strip()[:80],
            "url": url,
            "text": formatted_text,
            "createdAt": (t_date or now).astimezone(timezone.utc).isoformat(),
            "likes": int(t.get("likeCount") or t.get("favoriteCount") or 0),
            "retweets": int(t.get("retweetCount") or 0),
            "replies": int(t.get("replyCount") or 0),
            "quotes": int(t.get("quoteCount") or 0),
            "isQuote": bool(t.get("quoted_tweet") or t.get("quotedTweet")),
            "has_article": has_art,
            "article_title": art_title,
            "article_full_text": initial_full,
            "article_total_chars": initial_total,
            "article_truncated": initial_trunc,
            "ext_urls": ext_urls,
            "qt_url": qt_url,
            "ext_excerpts": [],
            "thread_parts": [],
            "top_replies": [],
            "is_repeat_ext": is_repeat_ext,
            "is_icymi": is_icymi,
            "_needs_hydrate": _looks_truncated_tweet_twitterapi(t),
            "_article_complete": art_complete,
        }
        row_obj["heat_score"] = _calc_discussion_heat(row_obj)
        if is_self_reply and conv_id and conv_id != t_id:
            self_replies_by_conv.setdefault(conv_id, []).append(row_obj)
        else:
            by_author.setdefault(handle, []).append(row_obj)

    root_by_conv: dict[str, dict] = {}
    for handle_rows in by_author.values():
        for r in handle_rows:
            cid = str(r.get("conversation_id") or r.get("id") or "").strip()
            if cid and cid not in root_by_conv:
                root_by_conv[cid] = r

    for conv_id, self_rows in self_replies_by_conv.items():
        root = root_by_conv.get(conv_id)
        if root is not None:
            root_hl = str(root.get("handle") or "").strip().lower()
            matching = [sr for sr in self_rows if str(sr.get("handle") or "").strip().lower() == root_hl]
            orphans = [sr for sr in self_rows if str(sr.get("handle") or "").strip().lower() != root_hl]
            if matching:
                root["thread_parts"] = _merge_thread_parts(
                    root.get("thread_parts") or [],
                    [
                        {
                            "id": str(sr["id"]),
                            "text": sr["text"],
                            "url": sr["url"],
                            "createdAt": sr["createdAt"],
                            "ext_urls": sr.get("ext_urls") or [],
                        }
                        for sr in matching
                    ],
                    root_id=str(root["id"]),
                )
                seen_ext_root = {url_key(u) for u in (root.get("ext_urls") or []) if url_key(u)}
                for sr in matching:
                    for eu in sr.get("ext_urls") or []:
                        uk = url_key(eu)
                        if uk and uk not in seen_ext_root:
                            seen_ext_root.add(uk)
                            root["ext_urls"].append(eu)
                    if sr.get("has_article") and not root.get("has_article"):
                        root["has_article"] = True
                        root["article_title"] = sr.get("article_title") or root.get("article_title", "")
                        if sr.get("article_full_text"):
                            root["article_full_text"] = sr["article_full_text"]
                            root["article_total_chars"] = sr.get("article_total_chars", len(sr["article_full_text"]))
                            root["article_truncated"] = bool(sr.get("article_truncated"))
                            root["_article_complete"] = bool(sr.get("_article_complete"))
            for sr in orphans:
                by_author.setdefault(sr["handle"], []).append(sr)
        else:
            for sr in self_rows:
                by_author.setdefault(sr["handle"], []).append(sr)

    candidates: list[dict] = []
    for handle_rows in by_author.values():
        candidates.extend(handle_rows)
    rows, funnel_drops = _apply_quality_funnel(
        candidates,
        per_builder_cap=(PER_BUILDER_CAP if per_builder_cap is None else per_builder_cap),
    )

    enriched_blogs = 0
    enriched_replies = 0
    hydrated_long_tweets = 0
    if enrich_details and rows:
        hydrate_rows = [r for r in rows if r.get("_needs_hydrate")][:30] if hydrate_fn else []
        if hydrate_rows and hydrate_fn is not None:
            hydrated_map = hydrate_fn([str(r["id"]) for r in hydrate_rows])
            for r in hydrate_rows:
                full_obj = hydrated_map.get(str(r["id"]))
                if not full_obj:
                    continue
                old_text = str(r.get("text") or "")
                new_text = _format_tweet_text_twitterapi(full_obj)
                if new_text and (
                    len(new_text) > len(old_text)
                    or (old_text.rstrip().endswith(("…", "...")) and not new_text.rstrip().endswith(("…", "...")))
                ):
                    r["text"] = new_text
                    hydrated_long_tweets += 1
                seen_eu = {url_key(u) for u in (r.get("ext_urls") or []) if url_key(u)}
                for eu in _extract_ext_urls_twitterapi(full_obj):
                    uk = url_key(eu)
                    if uk and uk not in seen_eu:
                        seen_eu.add(uk)
                        r["ext_urls"].append(eu)
                if _has_x_article_twitterapi(full_obj) and not r.get("has_article"):
                    r["has_article"] = True
                    art_o = full_obj.get("article") if isinstance(full_obj.get("article"), dict) else None
                    if art_o:
                        r["article_title"] = (art_o.get("title") or "").strip() or r.get("article_title", "")
                        if _has_complete_article_body_twitterapi(art_o):
                            _, body_raw = _extract_article_text_twitterapi(art_o)
                            clipped, total_c, is_trunc = _clip_article_text(body_raw)
                            r["article_full_text"] = clipped
                            r["article_total_chars"] = total_c
                            r["article_truncated"] = is_trunc
                            r["_article_complete"] = True

        article_rows = (
            [r for r in rows if r.get("has_article") and not r.get("_article_complete")][:_ARTICLE_FETCH_LIMIT]
            if article_fn
            else []
        )
        thread_candidates = (
            [
                r for r in rows
                if not r.get("is_repeat_ext")
                and not r.get("is_icymi")
                and (
                    _looks_like_thread_start(str(r.get("text") or ""))
                    or bool(r.get("thread_parts"))
                    or (int(r.get("replies") or 0) >= 50 and not r.get("has_article"))
                )
                and (int(r.get("replies") or 0) >= 1 or bool(r.get("thread_parts")))
            ][:_THREAD_FETCH_LIMIT]
            if thread_fn
            else []
        )
        reply_candidates = (
            _pick_diverse_reply_candidates(rows, limit=_TOP_REPLY_FETCH_LIMIT, min_replies=_TOP_REPLY_MIN_REPLIES)
            if replies_fn
            else []
        )

        ext_tasks: list[tuple[dict, str]] = []
        seen_ext: set[str] = set()
        for r in rows:
            if r.get("is_repeat_ext"):
                continue
            for u in r.get("ext_urls") or []:
                uk = url_key(u)
                if uk and uk not in seen_ext:
                    seen_ext.add(uk)
                    ext_tasks.append((r, u))
                if len(ext_tasks) >= _EXT_BLOG_FETCH_LIMIT:
                    break
            if len(ext_tasks) >= _EXT_BLOG_FETCH_LIMIT:
                break

        if article_rows or thread_candidates or reply_candidates or ext_tasks:
            api_sem = threading.Semaphore(4 if backend == "socialdata" else 5)
            reply_pace_lock = threading.Lock()
            reply_last_ts = [0.0]

            core_tasks: list[tuple[str, dict, str]] = (
                [("article", r, "") for r in article_rows]
                + [("thread", r, "") for r in thread_candidates]
                + [("ext", r, u) for r, u in ext_tasks]
            )
            reply_tasks: list[tuple[str, dict, str]] = [
                ("replies", r, "") for r in reply_candidates
            ]

            def _run_enrich_task(task: tuple[str, dict, str]):
                kind, row_obj, ext_u = task
                if kind == "article":
                    with api_sem:
                        return article_fn(str(row_obj["id"]))
                if kind == "thread":
                    with api_sem:
                        return thread_fn(
                            str(row_obj["id"]),
                            row_obj["handle"],
                            str(row_obj.get("conversation_id") or row_obj["id"]),
                        )
                if kind == "replies":
                    if backend == "socialdata":
                        with reply_pace_lock:
                            now_m = time.monotonic()
                            wait_s = 0.35 - (now_m - reply_last_ts[0])
                            if wait_s > 0:
                                time.sleep(wait_s)
                            reply_last_ts[0] = time.monotonic()
                    with api_sem:
                        return replies_fn(
                            str(row_obj["id"]),
                            row_obj["handle"],
                            str(row_obj.get("conversation_id") or row_obj["id"]),
                        )
                return fetch_article_text(ext_u, 10, _EXT_BLOG_EXCERPT_CHARS, 180)

            def _on_enrich_err(task: tuple[str, dict, str], exc: Exception) -> None:
                kind, row_obj, _ = task
                if kind == "article":
                    print(f"  [WARN] 拉取 X Article 详情失败 ({row_obj['url']}): {redact_secrets(str(exc))}", file=sys.stderr)
                elif kind == "thread":
                    print(f"  [WARN] 拉取作者长线程失败 ({row_obj['url']}): {redact_secrets(str(exc))}", file=sys.stderr)
                elif kind == "replies":
                    print(f"  [WARN] 拉取高赞评论失败 ({row_obj['url']}): {redact_secrets(str(exc))}", file=sys.stderr)

            # Stage 1：优先完成 X Article、作者长线程与外链博客，避免上游评论接口波动拖慢核心正文
            if core_tasks:
                core_results = parallel_map(
                    _run_enrich_task,
                    core_tasks,
                    max_workers=8,
                    total_timeout=45,
                    default=None,
                    on_error=_on_enrich_err,
                )
                for (kind, row_obj, ext_u), res in zip(core_tasks, core_results):
                    if not res:
                        continue
                    if kind == "article":
                        a_title, full_art = res
                        if full_art:
                            best_art = full_art if len(full_art) >= len(str(row_obj.get("article_full_text") or "")) else str(row_obj["article_full_text"])
                            clipped, total_c, is_trunc = _clip_article_text(best_art)
                            row_obj["article_full_text"] = clipped
                            row_obj["article_total_chars"] = total_c
                            row_obj["article_truncated"] = is_trunc
                            if a_title and not row_obj.get("article_title"):
                                row_obj["article_title"] = a_title
                    elif kind == "thread":
                        row_obj["thread_parts"] = _merge_thread_parts(
                            row_obj.get("thread_parts") or [],
                            res,
                            root_id=str(row_obj["id"]),
                        )
                    else:
                        txt = str(res).strip()
                        if txt:
                            row_obj["ext_excerpts"].append((ext_u, txt))
                            enriched_blogs += 1

            # Stage 2：尽力抓取高赞评论区（SocialData 下放缓并发并支持 conversation_id 搜索回退）
            if reply_tasks:
                reply_results = parallel_map(
                    _run_enrich_task,
                    reply_tasks,
                    max_workers=2 if backend == "socialdata" else 4,
                    total_timeout=75,
                    default=None,
                    on_error=_on_enrich_err,
                )
                for (_kind, row_obj, _ext_u), reps in zip(reply_tasks, reply_results):
                    if not reps:
                        continue
                    thread_ids = {str(p.get("id") or "") for p in (row_obj.get("thread_parts") or []) if p.get("id")}
                    thread_urls = {url_key(str(p.get("url") or "")) for p in (row_obj.get("thread_parts") or []) if p.get("url")}
                    filtered_reps = [
                        rep for rep in reps
                        if str(rep.get("id") or "") not in thread_ids
                        and url_key(str(rep.get("url") or "")) not in thread_urls
                    ]
                    if filtered_reps:
                        row_obj["top_replies"] = filtered_reps
                        enriched_replies += 1

    enriched_articles = sum(1 for r in rows if r.get("has_article") and r.get("article_full_text"))
    enriched_threads = sum(1 for r in rows if r.get("thread_parts"))
    for r in rows:
        r.pop("_needs_hydrate", None)
        r.pop("_article_complete", None)

    stats = {
        "backend": backend,
        "list_id": list_id,
        "scanned": scanned,
        "builders": len({(r.get("handle") or "").lower() for r in rows if r.get("handle")}),
        "dropped_rt": dropped_rt,
        "dropped_reply": dropped_reply,
        "dropped_old": dropped_old,
        "dropped_dup": dropped_dup,
        "dropped_low_signal": funnel_drops["dropped_low_signal"],
        "dropped_cluster": funnel_drops["dropped_cluster"],
        "dropped_cap": funnel_drops["dropped_cap"],
        "enriched_articles": enriched_articles,
        "enriched_blogs": enriched_blogs,
        "enriched_replies": enriched_replies,
        "enriched_threads": enriched_threads,
        "hydrated_long_tweets": hydrated_long_tweets,
        "fetched_at": now,
    }
    return rows, stats


def _fetch_x_list_twitterapi(
    list_id: int,
    sent_before: set,
    *,
    api_key: str,
    ledger_x_ids: set | None = None,
    enrich_details: bool = True,
    per_builder_cap: int | None = None,
) -> tuple[list, dict]:
    """通过 twitterapi.io /twitter/list/tweets 抓取公开 X List 过去 WINDOW_H 小时推文（legacy 兼容）。"""
    since_ts = int((datetime.now(timezone.utc) - timedelta(hours=WINDOW_H)).timestamp())
    max_pages = max(1, (LIST_SCAN_LIMIT + 19) // 20)

    def _iter_pages():
        cursor = ""
        seen_cursors: set[str] = set()
        for _ in range(max_pages):
            params: dict[str, str | int] = {
                "listId": str(list_id),
                "sinceTime": since_ts,
                "includeReplies": "true" if INCLUDE_REPLIES else "false",
            }
            if cursor:
                params["cursor"] = cursor
            resp = _twitterapi_get(
                "/twitter/list/tweets",
                params=params,
                api_key=api_key,
                timeout=25,
                max_attempts=4,
            )
            if resp.status_code == 410 or "service_discontinued" in (resp.text or ""):
                raise RuntimeError(
                    "twitterapi.io 已停服 (HTTP 410 service_discontinued)：请配置 "
                    "BUILDER_CENTRAL_FEED_URL（零成本复用中央 Feed）、SOCIALDATA_API_KEY 或 X_BEARER_TOKEN"
                )
            if resp.status_code >= 400:
                raise RuntimeError(f"twitterapi.io HTTP {resp.status_code}: {resp.text[:240]}")
            data = resp.json()
            if not isinstance(data, dict):
                raise RuntimeError(f"twitterapi.io 返回非 JSON 对象: {str(data)[:200]}")
            if str(data.get("status", "")).lower() == "error":
                raise RuntimeError(f"twitterapi.io 错误: {data.get('msg') or data.get('message') or data}")
            tweets = data.get("tweets") or []
            if not tweets:
                break
            for item in tweets:
                yield item
            next_cursor = (data.get("next_cursor") or data.get("nextCursor") or "").strip()
            has_next = bool(data.get("has_next_page", data.get("hasNextPage", bool(next_cursor))))
            if not has_next or not next_cursor or next_cursor in seen_cursors:
                break
            seen_cursors.add(next_cursor)
            cursor = next_cursor

    return _ingest_and_enrich_tweets(
        _iter_pages(),
        backend="twitterapi.io",
        list_id=list_id,
        sent_before=sent_before,
        ledger_x_ids=ledger_x_ids,
        enrich_details=enrich_details,
        per_builder_cap=per_builder_cap,
        hydrate_fn=lambda ids: _fetch_tweets_by_ids(ids, api_key),
        article_fn=lambda tid: _fetch_twitterapi_article(tid, api_key),
        thread_fn=lambda tid, handle, conv_id: _fetch_author_self_thread(
            tid, handle, api_key, conversation_id=conv_id
        ),
        replies_fn=lambda tid, handle, conv_id: _fetch_tweet_top_replies(
            tid, handle, api_key, conversation_id=conv_id
        ),
    )


def _fetch_x_list_socialdata(
    list_id: int,
    sent_before: set,
    *,
    api_key: str,
    ledger_x_ids: set | None = None,
    enrich_details: bool = True,
    per_builder_cap: int | None = None,
) -> tuple[list, dict]:
    """通过 SocialData API /twitter/list/{id}/tweets 直连抓取公开 X List。"""
    max_pages = max(1, (LIST_SCAN_LIMIT + 19) // 20)

    def _iter_pages():
        cursor = ""
        seen_cursors: set[str] = set()
        for _ in range(max_pages):
            params: dict[str, str] = {"cursor": cursor} if cursor else {}
            resp = _socialdata_get(
                f"/twitter/list/{list_id}/tweets",
                params=params,
                api_key=api_key,
                timeout=25,
                max_attempts=3,
            )
            if resp.status_code >= 400:
                raise RuntimeError(f"socialdata HTTP {resp.status_code}: {resp.text[:240]}")
            data = resp.json()
            if not isinstance(data, dict):
                raise RuntimeError(f"socialdata 返回非 JSON 对象: {str(data)[:200]}")
            tweets = data.get("tweets") or []
            if not tweets:
                break
            for item in tweets:
                if isinstance(item, dict):
                    yield _normalize_socialdata_tweet(item)
            next_cursor = str(data.get("next_cursor") or "").strip()
            if not next_cursor or next_cursor in seen_cursors:
                break
            seen_cursors.add(next_cursor)
            cursor = next_cursor

    return _ingest_and_enrich_tweets(
        _iter_pages(),
        backend="socialdata",
        list_id=list_id,
        sent_before=sent_before,
        ledger_x_ids=ledger_x_ids,
        enrich_details=enrich_details,
        per_builder_cap=per_builder_cap,
        hydrate_fn=lambda ids: _fetch_socialdata_tweets_by_ids(ids, api_key),
        article_fn=lambda tid: _fetch_socialdata_article(tid, api_key),
        thread_fn=lambda tid, handle, conv_id: _fetch_socialdata_self_thread(
            tid, handle, api_key, conversation_id=conv_id
        ),
        replies_fn=lambda tid, handle, conv_id: _fetch_socialdata_top_replies(
            tid, handle, api_key, conversation_id=conv_id
        ),
    )


def _fetch_x_list_x_api_v2(
    list_id: int,
    sent_before: set,
    *,
    bearer_token: str,
    ledger_x_ids: set | None = None,
    enrich_details: bool = True,
    per_builder_cap: int | None = None,
) -> tuple[list, dict]:
    """通过官方 X API v2 GET /2/lists/{id}/tweets 直连抓取公开 X List。"""
    max_pages = max(1, (LIST_SCAN_LIMIT + 99) // 100)

    def _iter_pages():
        pagination_token = ""
        seen_tokens: set[str] = set()
        for _ in range(max_pages):
            params: dict[str, str | int] = {
                "max_results": min(100, max(5, LIST_SCAN_LIMIT)),
                "expansions": "author_id,referenced_tweets.id,referenced_tweets.id.author_id",
                "tweet.fields": (
                    "created_at,text,note_tweet,article,public_metrics,"
                    "entities,conversation_id,in_reply_to_user_id,referenced_tweets"
                ),
                "user.fields": "name,username,description",
            }
            if pagination_token:
                params["pagination_token"] = pagination_token
            resp = _x_api_v2_get(
                f"/lists/{list_id}/tweets",
                params=params,
                bearer_token=bearer_token,
                timeout=25,
                max_attempts=3,
            )
            if resp.status_code >= 400:
                raise RuntimeError(f"x_api_v2 HTTP {resp.status_code}: {resp.text[:240]}")
            payload = resp.json()
            if not isinstance(payload, dict):
                raise RuntimeError(f"x_api_v2 返回非 JSON 对象: {str(payload)[:200]}")
            items = payload.get("data") or []
            if not items:
                break
            includes = payload.get("includes") if isinstance(payload.get("includes"), dict) else {}
            users_by_id = {
                str(u["id"]): u
                for u in (includes.get("users") or [])
                if isinstance(u, dict) and u.get("id")
            }
            tweets_by_id = {
                str(t["id"]): t
                for t in (includes.get("tweets") or [])
                if isinstance(t, dict) and t.get("id")
            }
            for item in items:
                if isinstance(item, dict):
                    yield _normalize_x_api_v2_tweet(
                        item,
                        users_by_id=users_by_id,
                        tweets_by_id=tweets_by_id,
                    )
            meta = payload.get("meta") if isinstance(payload.get("meta"), dict) else {}
            next_tok = str(meta.get("next_token") or "").strip()
            if not next_tok or next_tok in seen_tokens:
                break
            seen_tokens.add(next_tok)
            pagination_token = next_tok

    return _ingest_and_enrich_tweets(
        _iter_pages(),
        backend="x_api_v2",
        list_id=list_id,
        sent_before=sent_before,
        ledger_x_ids=ledger_x_ids,
        enrich_details=enrich_details,
        per_builder_cap=per_builder_cap,
    )


def _fetch_x_list_central_feed(
    feed_url: str,
    expected_list_id: int | str | None,
    sent_before: set,
    *,
    ledger_x_ids: set | None = None,
    per_builder_cap: int | None = None,
    max_age_h: float = 12.0,
    now: datetime | None = None,
) -> tuple[list[dict], dict]:
    """零成本复用云端中央 feed-x.json，并在本地执行私域去重与热度排序。"""
    clean_url = (feed_url or "").strip()
    if not clean_url.startswith(("http://", "https://")):
        raise RuntimeError(f"central feed URL 无效: {clean_url!r}")

    req_kwargs: dict[str, Any] = {"timeout": 20}
    proxies = _twitterapi_proxies()
    if proxies:
        req_kwargs["proxies"] = proxies
    resp = get_thread_session().get(clean_url, **req_kwargs)
    if resp.status_code != 200:
        raise RuntimeError(f"central feed HTTP {resp.status_code}")

    doc = resp.json()
    if not isinstance(doc, dict):
        raise RuntimeError("central feed 返回非 JSON 对象")

    gen_dt = _iso(str(doc.get("generated_at") or "").strip())
    if gen_dt is None:
        raise RuntimeError("central feed 缺少有效的 generated_at 时间戳")
    gen_utc = gen_dt.astimezone(timezone.utc)
    ref_now = now if isinstance(now, datetime) else datetime.now(timezone.utc)
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=timezone.utc)
    age_h = (ref_now.astimezone(timezone.utc) - gen_utc).total_seconds() / 3600.0
    if age_h < -2.0:
        raise RuntimeError(f"central feed generated_at 超前当前时间 {abs(age_h):.1f}h")
    if age_h > float(max_age_h):
        raise RuntimeError(f"central feed 已过期 ({age_h:.1f}h > {float(max_age_h):.1f}h)")

    raw_doc_lid = doc.get("list_id")
    doc_lid_str = str(raw_doc_lid).strip() if raw_doc_lid is not None else ""
    doc_lid = _parse_list_id(doc_lid_str) if doc_lid_str else None
    exp_lid_str = str(expected_list_id).strip() if expected_list_id is not None else ""
    exp_lid = _parse_list_id(exp_lid_str) if exp_lid_str else None
    if exp_lid_str and doc_lid_str:
        norm_exp = str(exp_lid) if exp_lid is not None else exp_lid_str
        norm_doc = str(doc_lid) if doc_lid is not None else doc_lid_str
        if norm_exp != norm_doc:
            raise RuntimeError(f"central feed list_id 不匹配 (期望 {norm_exp}，实际 {norm_doc})")
    resolved_list_id: Any = exp_lid if exp_lid is not None else (doc_lid if doc_lid is not None else (doc_lid_str or exp_lid_str))

    items = doc.get("items")
    if not isinstance(items, list) or not items or not all(isinstance(x, dict) for x in items):
        raise RuntimeError("central feed items 为空或格式无效")

    seen_in_run: set[str] = set()
    dropped_dup = 0
    converted: list[dict] = []
    for item in items:
        t_id_str = str(item.get("id") or "").strip()
        handle = str(item.get("author_handle") or "").lstrip("@").strip()
        url = str(item.get("url") or "").strip()
        if not url and handle and t_id_str:
            url = f"https://x.com/{handle}/status/{t_id_str}"
        if not url or not handle:
            continue
        uk = url_key(url)
        if (
            (uk and uk in sent_before)
            or (uk and uk in seen_in_run)
            or (ledger_x_ids and t_id_str and t_id_str in ledger_x_ids)
        ):
            dropped_dup += 1
            continue
        if uk:
            seen_in_run.add(uk)

        qt = item.get("quoted_tweet")
        qt_url = str(qt.get("url") or "").strip() if isinstance(qt, dict) else ""
        text = str(item.get("text") or "").strip()
        if isinstance(qt, dict) and "[引用 " not in text and "[Quoted " not in text:
            q_handle = str(qt.get("author_handle") or qt.get("handle") or "unknown").lstrip("@").strip()
            q_text = str(qt.get("text") or "").replace("\n", " ").strip()[:1600]
            if q_text or qt_url:
                text = f"{text}\n[引用 @{q_handle} ({qt_url})]: {q_text}".strip()

        ext_urls = [str(u).strip() for u in (item.get("ext_urls") or []) if isinstance(u, str) and u.strip()]
        ext_excerpts = [
            (str(e["url"]).strip(), str(e["text"]).strip())
            for e in (item.get("ext_articles") or [])
            if isinstance(e, dict) and e.get("url") and e.get("text")
        ]
        thread_parts: list[dict] = []
        for p in (item.get("thread_parts") or []):
            if not isinstance(p, dict):
                continue
            p_id = str(p.get("id") or "").strip()
            p_handle = str(p.get("author_handle") or p.get("handle") or handle).lstrip("@").strip()
            p_url = str(p.get("url") or "").strip() or (f"https://x.com/{p_handle}/status/{p_id}" if p_handle and p_id else "")
            p_txt = str(p.get("text") or "").strip()
            if not p_txt:
                continue
            thread_parts.append({
                "id": p_id,
                "text": p_txt,
                "url": p_url,
                "createdAt": str(p.get("created_at") or p.get("createdAt") or "").strip(),
                "ext_urls": [str(u).strip() for u in (p.get("ext_urls") or []) if isinstance(u, str) and u.strip()],
            })
        top_replies: list[dict] = []
        for rep in (item.get("top_replies") or []):
            if not isinstance(rep, dict):
                continue
            r_handle = str(rep.get("author_handle") or rep.get("handle") or "").lstrip("@").strip()
            r_txt = str(rep.get("text") or "").strip()
            if not r_handle or not r_txt:
                continue
            r_id = str(rep.get("id") or "").strip()
            r_url = str(rep.get("url") or "").strip() or (f"https://x.com/{r_handle}/status/{r_id}" if r_id else "")
            top_replies.append({
                "id": r_id,
                "handle": r_handle,
                "name": str(rep.get("author_name") or rep.get("name") or r_handle).strip(),
                "likes": int(rep.get("likes") or 0),
                "replies": int(rep.get("replies") or 0),
                "text": r_txt,
                "is_author": bool(rep.get("is_author")) if "is_author" in rep else (r_handle.lower() == handle.lower()),
                "url": r_url,
            })

        art_text = str(item.get("article_text") or "").strip()
        created_dt = _iso(str(item.get("created_at") or "").strip())
        if created_dt is None and item.get("created_ts"):
            try:
                created_dt = datetime.fromtimestamp(float(item["created_ts"]), tz=timezone.utc)
            except Exception:
                created_dt = None
        is_repeat_ext = any(url_key(u) in sent_before for u in ext_urls) or bool(
            qt_url and url_key(qt_url) in sent_before
        )
        is_icymi = bool(item.get("is_icymi")) or bool(_ICYMI_RE.search(text))
        row_obj = {
            "id": int(t_id_str) if t_id_str.isdigit() else t_id_str,
            "handle": handle,
            "name": str(item.get("author_name") or handle).strip(),
            "bio": str(item.get("author_bio") or "").replace("\n", " ").strip()[:80],
            "url": url,
            "text": text,
            "createdAt": (created_dt or gen_utc).astimezone(timezone.utc).isoformat(),
            "likes": int(item.get("likes") or 0),
            "retweets": int(item.get("retweets") or 0),
            "replies": int(item.get("replies") or 0),
            "quotes": int(item.get("quotes") or 0),
            "isQuote": bool(qt),
            "qt_url": qt_url,
            "has_article": bool(item.get("has_article") or art_text),
            "article_title": str(item.get("article_title") or "").strip(),
            "article_full_text": art_text,
            "article_total_chars": int(item.get("article_total_chars") or len(art_text)),
            "article_truncated": bool(item.get("article_truncated")),
            "ext_urls": ext_urls,
            "ext_excerpts": ext_excerpts,
            "thread_parts": thread_parts,
            "top_replies": top_replies,
            "is_repeat_ext": is_repeat_ext,
            "is_icymi": is_icymi,
        }
        row_obj["heat_score"] = _calc_discussion_heat(row_obj)
        converted.append(row_obj)

    converted.sort(key=_discussion_rank)
    cap = PER_BUILDER_CAP if per_builder_cap is None else max(1, int(per_builder_cap))
    rows: list[dict] = []
    by_author_cnt: dict[str, int] = {}
    dropped_cap = 0
    for r in converted:
        hl = str(r.get("handle") or "").strip().lower()
        cnt = by_author_cnt.get(hl, 0)
        if cnt >= cap:
            dropped_cap += 1
            continue
        by_author_cnt[hl] = cnt + 1
        rows.append(r)

    feed_stats = doc.get("stats") if isinstance(doc.get("stats"), dict) else {}
    stats = {
        "backend": "central_feed",
        "list_id": resolved_list_id,
        "scanned": int(feed_stats.get("scanned") or len(items)),
        "builders": len({(r.get("handle") or "").lower() for r in rows if r.get("handle")}),
        "dropped_rt": int(feed_stats.get("dropped_rt") or 0),
        "dropped_reply": int(feed_stats.get("dropped_reply") or 0),
        "dropped_old": int(feed_stats.get("dropped_old") or 0),
        "dropped_dup": int(feed_stats.get("dropped_dup") or 0) + dropped_dup,
        "dropped_low_signal": int(feed_stats.get("dropped_low_signal") or 0),
        "dropped_cluster": int(feed_stats.get("dropped_cluster") or 0),
        "dropped_cap": int(feed_stats.get("dropped_cap") or 0) + dropped_cap,
        "enriched_articles": sum(1 for r in rows if r.get("has_article") and r.get("article_full_text")),
        "enriched_blogs": sum(len(r.get("ext_excerpts") or []) for r in rows),
        "enriched_replies": sum(1 for r in rows if r.get("top_replies")),
        "enriched_threads": sum(1 for r in rows if r.get("thread_parts")),
        "hydrated_long_tweets": int(feed_stats.get("hydrated_long_tweets") or 0),
        "fetched_at": gen_utc,
        "feed_lag_h": max(0.0, round(age_h, 2)),
    }
    return rows, stats


def _resolve_direct_provider() -> tuple[str, str]:
    """按显式 X_API_PROVIDER 或可用凭据自动选择直连后端（SocialData → X API v2 → legacy twitterapi.io）。"""
    explicit = (os.getenv("X_API_PROVIDER") or "auto").strip().lower()
    if explicit == "twitterapi.io":
        explicit = "twitterapi_io"
    sd_key = (os.getenv("SOCIALDATA_API_KEY") or "").strip()
    x_bearer = (os.getenv("X_BEARER_TOKEN") or "").strip()
    tw_key = (os.getenv("TWITTERAPI_IO_KEY") or "").strip()

    if explicit == "socialdata":
        if not sd_key:
            raise RuntimeError("X_API_PROVIDER=socialdata 但未配置 SOCIALDATA_API_KEY")
        return "socialdata", sd_key
    if explicit == "x_api_v2":
        if not x_bearer:
            raise RuntimeError("X_API_PROVIDER=x_api_v2 但未配置 X_BEARER_TOKEN")
        return "x_api_v2", x_bearer
    if explicit == "twitterapi_io":
        if not tw_key:
            raise RuntimeError("X_API_PROVIDER=twitterapi_io 但未配置 TWITTERAPI_IO_KEY")
        return "twitterapi_io", tw_key
    if explicit and explicit != "auto":
        raise RuntimeError(
            f"不支持的 X_API_PROVIDER={explicit!r}（可选: auto | socialdata | x_api_v2 | twitterapi_io）"
        )
    if sd_key:
        return "socialdata", sd_key
    if x_bearer:
        return "x_api_v2", x_bearer
    if tw_key:
        return "twitterapi_io", tw_key
    raise RuntimeError(
        "未配置可用 X 数据源：请配置 BUILDER_CENTRAL_FEED_URL（推荐零成本复用）、"
        "SOCIALDATA_API_KEY、X_BEARER_TOKEN 或 legacy TWITTERAPI_IO_KEY"
    )


def _fetch_x_list(
    list_id: int | None,
    sent_before: set,
    *,
    ledger_x_ids: set | None = None,
    enrich_details: bool = True,
    per_builder_cap: int | None = None,
    skip_central_feed: bool = False,
) -> tuple[list, dict]:
    """优先复用中央 feed-x.json；不可用时自动回退至 SocialData / X API v2 / legacy twitterapi.io。"""
    central_url = _central_feed_url()
    if central_url and not skip_central_feed:
        try:
            return _fetch_x_list_central_feed(
                central_url,
                list_id,
                sent_before,
                ledger_x_ids=ledger_x_ids,
                per_builder_cap=per_builder_cap,
                max_age_h=_central_feed_max_age_h(),
            )
        except Exception as exc:
            print(
                f"  [WARN] Central feed unavailable ({redact_secrets(str(exc))}), falling back to direct X API",
                file=sys.stderr,
            )

    if list_id is None:
        raise RuntimeError("未配置 X_LIST_ID：无法直连 X API（中央 Feed 不可用或未配置）")

    provider, token = _resolve_direct_provider()
    kwargs: dict[str, Any] = {
        "ledger_x_ids": ledger_x_ids,
        "enrich_details": enrich_details,
    }
    if per_builder_cap is not None:
        kwargs["per_builder_cap"] = per_builder_cap
    if provider == "socialdata":
        return _fetch_x_list_socialdata(list_id, sent_before, api_key=token, **kwargs)
    if provider == "x_api_v2":
        return _fetch_x_list_x_api_v2(list_id, sent_before, bearer_token=token, **kwargs)
    return _fetch_x_list_twitterapi(list_id, sent_before, api_key=token, **kwargs)


_BARE_URL_RE = re.compile(r"https?://[^\s<>()\[\]\"']+")
_X_ARTICLE_LINK_RE = re.compile(r"https?://(?:www\.)?(?:x|twitter)\.com/i/article/\d+", re.IGNORECASE)


def _clean_extracted_url(url: str) -> str:
    return (url or "").strip().rstrip(".,;:!?)】）」》\"'")


def _collect_row_reference_urls(row: dict) -> list[str]:
    """Collect deduplicated non-primary URLs cited across main post, quoted tweet, and self-thread."""
    primary_uk = url_key(str(row.get("url") or ""))
    candidates: list[str] = []
    if row.get("qt_url"):
        candidates.append(str(row["qt_url"]).strip())
    qt = row.get("quoted_tweet")
    if isinstance(qt, dict) and qt.get("url"):
        candidates.append(str(qt["url"]).strip())
    for u in row.get("ext_urls") or []:
        if u:
            candidates.append(str(u).strip())
    for u in _BARE_URL_RE.findall(str(row.get("text") or "")):
        candidates.append(_clean_extracted_url(u))
    for part in row.get("thread_parts") or []:
        if not isinstance(part, dict):
            continue
        for u in part.get("ext_urls") or []:
            if u:
                candidates.append(str(u).strip())
        for u in _BARE_URL_RE.findall(str(part.get("text") or "")):
            candidates.append(_clean_extracted_url(u))

    seen: set[str] = set()
    if primary_uk:
        seen.add(primary_uk)
    out: list[str] = []
    for raw_u in candidates:
        clean_u = _clean_extracted_url(raw_u)
        if not clean_u.lower().startswith(("http://", "https://")):
            continue
        if _X_ARTICLE_LINK_RE.search(clean_u):
            continue
        uk = url_key(clean_u)
        if not uk or uk in seen:
            continue
        seen.add(uk)
        out.append(clean_u)
        if len(out) >= 12:
            break
    return out


def _format_context(rows: list[dict], stats: dict) -> str:
    """格式化输出给写稿模型的 X List 素材上下文。"""
    times = [_iso(x["createdAt"]) for x in rows]
    times = [t for t in times if t]
    span = (
        f"{min(times).strftime('%Y-%m-%d %H:%M')} ~ "
        f"{max(times).strftime('%Y-%m-%d %H:%M')} UTC"
    ) if times else "无"

    fetched_at = stats["fetched_at"]
    backend_label = stats.get("backend") or "x_list"
    shown_rows = _select_diverse_context_rows(rows, limit=MAX_CONTEXT_TWEETS)
    omitted = len(rows) - len(shown_rows)
    extra_enrich_parts = []
    if stats.get("enriched_threads", 0):
        extra_enrich_parts.append(f"长线程 {stats['enriched_threads']} 帖")
    if stats.get("hydrated_long_tweets", 0):
        extra_enrich_parts.append(f"补全长帖 {stats['hydrated_long_tweets']} 条")
    extra_enrich_str = ("、" + "、".join(extra_enrich_parts)) if extra_enrich_parts else ""
    mode_label = "中央 Feed 复用" if backend_label == "central_feed" else "X List 直连"
    lag_part = f"，lag {stats.get('feed_lag_h', 0.0)}h" if backend_label == "central_feed" else ""
    lines = [
        f"【抓取模式】{mode_label} / {backend_label}（List ID: {stats['list_id']}，回看窗口 {WINDOW_H}h{lag_part}，抓取时间 {fetched_at.strftime('%Y-%m-%d %H:%M')} UTC）",
        f"【推文实际时间区间】{span}",
        f"【本次可用推文】{len(rows)} 条（活跃 {stats['builders']} 位 builder｜"
        f"共扫描 {stats['scanned']} 条，过滤转推 {stats['dropped_rt']}、回复 {stats['dropped_reply']}、"
        f"超窗 {stats['dropped_old']}、已播/前序去重 {stats['dropped_dup']}、"
        f"低质水帖 {stats.get('dropped_low_signal', 0)}、同源刷屏 {stats.get('dropped_cluster', 0)}、单人上限 {stats.get('dropped_cap', 0)}｜"
        f"深抓评论区 {stats.get('enriched_replies', 0)} 帖、X 长文 {stats.get('enriched_articles', 0)} 篇、外链正文 {stats.get('enriched_blogs', 0)} 篇{extra_enrich_str}）",
        "",
        "排序规则：按综合讨论热度分（赞 + 评×12 + 转×3 + 引×8，参照 HN 高赞高讨论逻辑）由高到低排列（超额时优先保障每位活跃 builder 至少 1 条非冷饭帖入围）；互动量仅用于选题与排序，正文按写稿规范默认省略赞、评、转、引数字。",
    ]
    if omitted > 0:
        lines.append(f"（已按热度分截取前 {len(shown_rows)} 条输出，其余 {omitted} 条低热度推文已省略）")
    lines.append("")

    for i, x in enumerate(shown_rows, 1):
        when = _iso(x["createdAt"])
        when_s = when.strftime("%m-%d %H:%M UTC") if when else x["createdAt"]
        flags = []
        if x["isQuote"]:
            flags.append("[引用推]")
        if x.get("has_article"):
            flags.append("[X长文]")
        if x.get("thread_parts"):
            flags.append(f"[长线程+{len(x['thread_parts'])}条]")
        if x.get("is_repeat_ext") or x.get("is_icymi"):
            flags.append("[⚠️ 疑似 ICYMI 二次转发/外链7天内已播，无新版本或新指标请跳过]")
        flag_str = ("　" + "　".join(flags)) if flags else ""
        lines.append(f"--- {i}. @{x['handle']}（{x['name']}｜{x['bio']}）")
        lines.append(
            f"[时间] {when_s}"
            f"　[热度分] {x.get('heat_score', x['likes'])}"
            f"　[赞] {x['likes']}　[评] {x['replies']}　[转] {x['retweets']}　[引] {x.get('quotes', 0)}"
            + flag_str
        )
        lines.append(f"[原推] {x['url']}")
        lines.append(f"[正文] {x['text']}")
        if x.get("thread_parts"):
            lines.append(f"[作者长线程续篇（共 {len(x['thread_parts'])} 条，已按时间拼接）]:")
            for idx_p, part in enumerate(x["thread_parts"], 2):
                lines.append(f"  ({idx_p}) {part['text']}")
            if len(x["thread_parts"]) >= _SELF_THREAD_MAX_TWEETS:
                lines.append(
                    f"  [注：已达作者长线程单帖抓取上限（{_SELF_THREAD_MAX_TWEETS} 条续篇），"
                    "后续补充请以 [原推] 链接为准]"
                )
        ref_urls = _collect_row_reference_urls(x)
        if ref_urls:
            lines.append('[作者引用的站内外链接（正文提及对应资源/帖文时请用 <a href="URL">锚文本</a> 内联挂载）]:')
            for ru in ref_urls:
                lines.append(f"  - {ru}")
        if x.get("top_replies"):
            lines.append("[评论区高赞回复与交锋（按 Relevance 精选）]:")
            for rep in x["top_replies"]:
                role_tag = " [作者追评]" if rep.get("is_author") else ""
                lines.append(
                    f"  * @{rep['handle']}{role_tag}（{rep['likes']} 赞 · {rep['replies']} 评）：{rep['text']}"
                )
        if x.get("article_full_text"):
            a_title = x.get("article_title") or "X Article"
            art_body, art_total, art_trunc = _clip_article_text(str(x["article_full_text"]))
            recorded_total = int(x.get("article_total_chars") or art_total)
            was_trunc = bool(x.get("article_truncated")) or art_trunc
            lines.append(f"[X Article 全文（《{a_title}》，{recorded_total} 字符，直接归属上面的 [原推] 链接，正文勿另挂 x.com/i/article 链接）]:")
            lines.append(art_body)
            if was_trunc:
                lines.append(f"[⚠️ 原文共 {recorded_total} 字符，已按 BUILDER_ARTICLE_MAX_CHARS={_ARTICLE_EXCERPT_CHARS} 截断]")
        for ext_u, ext_txt in x.get("ext_excerpts") or []:
            lines.append(f"[外链技术博客/文档链接] {ext_u}")
            ext_out = str(ext_txt)[:_EXT_BLOG_EXCERPT_CHARS] if _EXT_BLOG_EXCERPT_CHARS > 0 else str(ext_txt)
            lines.append(f"[外链正文摘录]:\n{ext_out}")
        lines.append("")

    return "\n".join(lines)


_BUILDER_LEDGER_EXCLUDE = ("🔥 X 热点 & AI Builder", "🛠️ AI Builder", "🐙 GitHub & HN")


def _assemble_context_and_metrics(rows: list[dict], stats: dict) -> tuple[str, dict]:
    """将已抓取的推文列表与统计信息组装为上下文文本及 metrics 字典。"""
    stats_norm = dict(stats)
    fetched_at = stats_norm.get("fetched_at")
    if isinstance(fetched_at, str):
        fetched_at = _iso(fetched_at)
    if not isinstance(fetched_at, datetime):
        fetched_at = datetime.now(timezone.utc)
    stats_norm["fetched_at"] = fetched_at

    context = _format_context(rows, stats_norm)
    prefix_blocks = []
    ledger_block = format_ledger_context(exclude_bots=_BUILDER_LEDGER_EXCLUDE)
    if ledger_block:
        prefix_blocks.append(ledger_block)
    recent_self = format_recent_self_headlines("🔥 X 热点 & AI Builder", days=5)
    if recent_self:
        prefix_blocks.append(recent_self)
    if prefix_blocks:
        context = "\n\n".join(prefix_blocks) + "\n\n" + context
    is_central = stats_norm.get("backend") == "central_feed"
    metrics = {
        "source_mode": "central_feed" if is_central else "x_list",
        "list_id": stats_norm["list_id"],
        "tweets": len(rows),
        "builders": stats_norm["builders"],
        "dropped_rt": stats_norm["dropped_rt"],
        "dropped_reply": stats_norm["dropped_reply"],
        "dropped_old": stats_norm["dropped_old"],
        "dropped_dup": stats_norm["dropped_dup"],
        "dropped_low_signal": stats_norm.get("dropped_low_signal", 0),
        "dropped_cluster": stats_norm.get("dropped_cluster", 0),
        "dropped_cap": stats_norm["dropped_cap"],
        "enriched_articles": stats_norm.get("enriched_articles", 0),
        "enriched_blogs": stats_norm.get("enriched_blogs", 0),
        "enriched_replies": stats_norm.get("enriched_replies", 0),
        "enriched_threads": stats_norm.get("enriched_threads", 0),
        "hydrated_long_tweets": stats_norm.get("hydrated_long_tweets", 0),
        "feed_lag_h": float(stats_norm.get("feed_lag_h") or 0.0),
        "feed_generated_at": fetched_at.isoformat(),
    }
    return context, metrics


def _emit_fetch_success(context: str, metrics: dict) -> int:
    if metrics["tweets"] == 0:
        print("=== NO_TWEETS ===")
        write_log("WARN", "X List 窗口内没有可用的新推文，未发送")
        return 0

    today_str = bot_today(dt_cls=datetime)
    mode_label = "中央 Feed 复用" if metrics.get("source_mode") == "central_feed" else "X List 直连"
    atomic_json_write(
        FETCH_META,
        {"log_summary": f"builder {metrics['builders']} 位 / 推文 {metrics['tweets']} 条（{mode_label}）",
         "fetch_date": today_str,
         "metrics": metrics},
        indent=None,
    )

    out = [
        "=== FETCH_OK ===",
        f"今天日期：{today_str}",
        "=== CONTEXT_BEGIN ===",
        context,
        "=== CONTEXT_END ===",
    ]
    emit_fetch_output(out, LAST_CONTEXT)
    return 0


def _is_raw_cache_valid(cache_data: object, today_str: str) -> tuple[bool, str]:
    return validate_raw_cache(
        cache_data, today_str, {"rows": list, "stats": dict}, legacy_builder_date=_iso,
    )


def gather() -> tuple[str, dict]:
    """优先复用中央 Feed，否则直连抓取自建 X List 过去 WINDOW_H 小时推文，返回 (context, metrics)。"""
    list_id = _parse_list_id(os.getenv("X_LIST_ID", ""))
    if list_id is None and not _central_feed_url():
        raise RuntimeError(
            "未配置 X_LIST_ID：请在环境变量、.env 或 LaunchAgent plist 中填入 X_LIST_ID 或 BUILDER_CENTRAL_FEED_URL"
        )

    # 显式排除本栏目与 GitHub & HN（防止手动乱序跑时反向污染第 3 棒）
    ledger = load_daily_ledger(exclude_bots=_BUILDER_LEDGER_EXCLUDE)
    sent_before = load_sent_urls(SENT_URLS) | ledger["urls"]
    rows, stats = _fetch_x_list(
        list_id,
        sent_before,
        ledger_x_ids=ledger["x_status_ids"],
        enrich_details=True,
    )
    return _assemble_context_and_metrics(rows, stats)


# ===== 模式 1：fetch / raw-fetch / render =====

def run_fetch() -> int:
    if already_ran_today(LOG_FILE):
        print("=== SKIP_ALREADY_RAN ===")
        return 0

    if not _proxy_ok():
        print(f"=== SKIP_PROXY === {redact_secrets(_PROXY)}")
        return 0

    try:
        context, metrics = gather()
    except Exception as e:
        safe_err = redact_secrets(str(e))
        print("=== FEED_ERROR ===")
        print(f"拉取 X List 失败：{safe_err}")
        write_log("FAIL", f"X List 拉取失败，未发送：{safe_err}")
        return 1

    return _emit_fetch_success(context, metrics)


def run_raw_fetch() -> int:
    """仅执行网络抓取并原子落盘 raw_cache.json（不读当日跨 Bot 账本）。"""
    if already_ran_today(LOG_FILE):
        print("=== SKIP_ALREADY_RAN ===")
        return 0

    if not _proxy_ok():
        print(f"=== SKIP_PROXY === {redact_secrets(_PROXY)}")
        return 0

    try:
        list_id = _parse_list_id(os.getenv("X_LIST_ID", ""))
        if list_id is None and not _central_feed_url():
            raise RuntimeError(
                "未配置 X_LIST_ID：请在环境变量、.env 或 LaunchAgent plist 中填入 X_LIST_ID 或 BUILDER_CENTRAL_FEED_URL"
            )
        sent_before = load_sent_urls(SENT_URLS)
        rows, stats = _fetch_x_list(
            list_id,
            sent_before,
            ledger_x_ids=None,
            enrich_details=True,
            per_builder_cap=PER_BUILDER_CAP + 2,
        )
    except Exception as e:
        safe_err = redact_secrets(str(e))
        print("=== FEED_ERROR ===")
        print(f"拉取 X List 失败：{safe_err}")
        write_log("FAIL", f"X List 拉取失败，未发送：{safe_err}")
        return 1

    if len(rows) == 0:
        RAW_CACHE.unlink(missing_ok=True)
        print("=== NO_TWEETS ===")
        write_log("WARN", "X List 窗口内没有可用的新推文，未发送")
        return 0

    now_local = bot_now(dt_cls=datetime)
    stats_serial = dict(stats)
    if isinstance(stats_serial.get("fetched_at"), datetime):
        stats_serial["fetched_at"] = stats_serial["fetched_at"].isoformat()

    atomic_json_write(
        RAW_CACHE,
        {
            "date_str": now_local.strftime("%Y-%m-%d"),
            "fetched_at": now_local.isoformat(),
            "fetched_at_ts": time.time(),
            "rows": rows,
            "stats": stats_serial,
        },
        indent=2,
    )

    mode_label = "中央 Feed 复用" if stats.get("backend") == "central_feed" else "X List 直连"
    print(f"=== RAW_FETCH_OK === builder {stats['builders']} 位 / 推文 {len(rows)} 条（{mode_label}）")
    return 0


def run_render() -> int:
    """读取 logs/raw_cache.json 与实时共享账本，在本地组装 last_context.txt 与 fetch_meta.json。"""
    if already_ran_today(LOG_FILE):
        print("=== SKIP_ALREADY_RAN ===")
        return 0

    today_str = bot_today(dt_cls=datetime)
    cache_data = None
    reason = "缓存文件不存在"
    if RAW_CACHE.is_file():
        try:
            cache_data = json.loads(RAW_CACHE.read_text(encoding="utf-8"))
            ok, reason = _is_raw_cache_valid(cache_data, today_str)
        except Exception as exc:
            ok, reason = False, f"缓存解析失败: {exc}"
    else:
        ok = False

    if not ok or cache_data is None:
        print(f"[render] raw_cache 不可用 ({reason})，回退至完整 fetch...", file=sys.stderr)
        return run_fetch()

    ledger = load_daily_ledger(exclude_bots=_BUILDER_LEDGER_EXCLUDE)
    sent_before = load_sent_urls(SENT_URLS) | ledger["urls"]
    ledger_x_ids = ledger["x_status_ids"]

    raw_rows = cache_data["rows"]
    filtered_rows: list[dict] = []
    dropped_extra = 0
    for row in raw_rows:
        if not isinstance(row, dict):
            continue
        r = dict(row)
        r_id = str(r.get("id") or "")
        uk = url_key(r.get("url") or "")
        if (uk and uk in sent_before) or (r_id and r_id in ledger_x_ids):
            dropped_extra += 1
            continue
        qt_u = r.get("qt_url") or ""
        r["is_repeat_ext"] = (
            bool(r.get("is_repeat_ext"))
            or any(url_key(u) in sent_before for u in (r.get("ext_urls") or []))
            or bool(qt_u and url_key(qt_u) in sent_before)
        )
        r["heat_score"] = _calc_discussion_heat(r)
        filtered_rows.append(r)
    filtered_rows.sort(key=_discussion_rank)

    capped_rows: list[dict] = []
    author_cnt: dict[str, int] = {}
    dropped_cap_extra = 0
    for r in filtered_rows:
        hl = str(r.get("handle") or "").strip().lower()
        if author_cnt.get(hl, 0) >= PER_BUILDER_CAP:
            dropped_cap_extra += 1
            continue
        author_cnt[hl] = author_cnt.get(hl, 0) + 1
        capped_rows.append(r)

    stats = dict(cache_data["stats"])
    stats["dropped_dup"] = int(stats.get("dropped_dup", 0)) + dropped_extra
    stats["dropped_cap"] = int(stats.get("dropped_cap", 0)) + dropped_cap_extra
    stats["builders"] = len({str(r.get("handle") or "").lower() for r in capped_rows if r.get("handle")})
    stats["enriched_articles"] = sum(1 for r in capped_rows if r.get("has_article") and r.get("article_full_text"))
    stats["enriched_blogs"] = sum(len(r.get("ext_excerpts") or []) for r in capped_rows)
    stats["enriched_replies"] = sum(1 for r in capped_rows if r.get("top_replies"))
    stats["enriched_threads"] = sum(1 for r in capped_rows if r.get("thread_parts"))

    context, metrics = _assemble_context_and_metrics(capped_rows, stats)
    return _emit_fetch_success(context, metrics)


# ===== 模式 2：test-list =====

def run_test_list() -> int:
    """只读测试中央 Feed 或直连 X API 连通性，不写日志也不改去重记录。"""
    _load_plist_env_if_needed()
    list_id = _parse_list_id(os.getenv("X_LIST_ID", ""))
    if list_id is None and not _central_feed_url():
        print("ERROR: 未检测到有效的 X_LIST_ID 或 BUILDER_CENTRAL_FEED_URL（请在环境变量或 .env 中设置）", file=sys.stderr)
        return 2
    if not _proxy_ok():
        print(f"ERROR: 代理不可用：{redact_secrets(_PROXY)}", file=sys.stderr)
        return 2

    rows, stats = _fetch_x_list(list_id, set(), enrich_details=False)
    print(
        f"✓ X List {stats.get('list_id', list_id)} 测试成功（{stats.get('backend', 'x_list')}）：扫描 {stats['scanned']} 条，"
        f"近 {WINDOW_H}h 命中 {stats['builders']} 位 builder 共 {len(rows)} 条可用推文"
        f"（过滤转推 {stats['dropped_rt']}、回复 {stats['dropped_reply']}、超窗 {stats['dropped_old']}）"
    )
    for idx, r in enumerate(rows[:5], 1):
        snippet = r["text"].replace("\n", " ")[:110]
        print(f"  {idx}. @{r['handle']} ({r['likes']}赞) {r['url']} -> {snippet}")
    return 0


# ===== 模式 3：send =====

def run_send(draft_path: Path) -> int:
    return send_x_linked_report(
        draft_path,
        log_file=LOG_FILE, cache_file=CACHE_FILE, fetch_meta=FETCH_META,
        sent_urls=SENT_URLS, webhook=FEISHU_WEBHOOK,
        write_log=write_log, save_pending=save_pending,
        link_label="原推",
        source_name="🔥 X 热点 & AI Builder",
        expected_title_markers=("X 热点 & AI Builder", "AI Builder"),
        record_all_hrefs=True)


# ===== 模式 4：archive-only =====

def run_archive_only(draft_path: Path) -> int:
    """只读取并清洗草稿，写入本地归档 + 同步 Notion + 记录去重，不推送飞书。"""
    if not draft_path.exists():
        print(f"ERROR: 找不到草稿文件：{draft_path}", file=sys.stderr)
        return 1
    raw = draft_path.read_text(encoding="utf-8")
    report = sanitize_html(raw).strip()
    if not report:
        print("ERROR: 草稿内容为空", file=sys.stderr)
        return 1

    hrefs = extract_hrefs(report)
    x_links = [u for u in hrefs if X_POST_RE.search(u)]
    if not x_links:
        msg = "稿件里没有任何 x.com 原帖链接（格式须为 x.com/<user>/status/<id>），拒绝归档"
        print(f"=== ARCHIVE_FAIL === {msg}", file=sys.stderr)
        write_log("FAIL", msg)
        return 1

    doc_date = extract_report_date(report) or bot_today(dt_cls=datetime)
    meta_summary = ""
    if FETCH_META.exists():
        try:
            meta = json.loads(FETCH_META.read_text(encoding="utf-8"))
            if meta.get("fetch_date") == doc_date:
                meta_summary = (meta.get("log_summary") or "").strip()
        except Exception:
            pass

    _proxy_ok()
    arch = archive_and_sync_notion(
        report,
        "🔥 X 热点 & AI Builder",
        date_str=doc_date,
        archive_dir=LOG_FILE.parent / "archive",
        archive_filename=f"{doc_date}.txt",
        async_notion=False,
    )
    arch_json = json.dumps(arch, ensure_ascii=False, default=str) if isinstance(arch, dict) else str(arch)
    print(f"ARCHIVE_RESULT: {arch_json}")

    notion_ok = bool(arch.get("notion_ok")) if isinstance(arch, dict) else False
    notion_detail = (
        str(arch.get("notion_url") or arch.get("notion_err") or "")
        if isinstance(arch, dict)
        else ""
    )

    if not notion_ok:
        prefix = f"{meta_summary} | " if meta_summary else ""
        err_msg = f"{prefix}Notion 单独归档失败 | Notion ✗ ({notion_detail or arch_json})"
        write_log("WARN", err_msg)
        print(f"=== ARCHIVE_FAIL === {err_msg}", file=sys.stderr)
        return 1

    record_sent_urls(SENT_URLS, hrefs)
    record_daily_ledger("🔥 X 热点 & AI Builder", report, hrefs, date_str=doc_date)
    prefix = f"{meta_summary} | " if meta_summary else ""
    status_line = f"{prefix}Notion 单独归档成功 | Notion ✓ {notion_detail}".strip()
    # 使用 [ARCHIVE] 而非 [OK]，防止凌晨手动补归档误锁次日 09:00 正常 fetch 的 already_ran_today 判定
    write_log("ARCHIVE", status_line)
    print(f"=== ARCHIVE_OK === {status_line}")
    return 0


if __name__ == "__main__":
    _load_plist_env_if_needed()
    parser = argparse.ArgumentParser(description="AI Builder 日报")
    parser.add_argument("--mode", choices=["fetch", "raw-fetch", "render", "send", "test-list", "archive-only"], required=True)
    parser.add_argument("--draft", default=str(DRAFT_FILE))
    args = parser.parse_args()
    try:
        if args.mode == "fetch":
            sys.exit(run_fetch())
        if args.mode == "raw-fetch":
            sys.exit(run_raw_fetch())
        if args.mode == "render":
            sys.exit(run_render())
        if args.mode == "test-list":
            sys.exit(run_test_list())
        if args.mode == "archive-only":
            sys.exit(run_archive_only(Path(args.draft)))
        sys.exit(run_send(Path(args.draft)))
    except Exception:
        err = redact_secrets(traceback.format_exc().strip().splitlines()[-1])
        write_log("FAIL", err)
        raise
