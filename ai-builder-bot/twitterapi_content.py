"""Normalize X post, Note Tweet, quote, and X Article payloads across X backends (SocialData, X API v2, legacy twitterapi.io)."""

from __future__ import annotations

import html
import re
from urllib.parse import urlsplit

from bot_utils import url_key


_TCO_RE = re.compile(r"https?://t\.co/[A-Za-z0-9]+")


_X_ARTICLE_URL_RE = re.compile(r"https?://(?:www\.)?(?:x|twitter)\.com/i/article/\d+\S*", re.IGNORECASE)


_SKIP_EXT_HOSTS = (
    "x.com", "twitter.com", "t.co", "twimg.com",
    "youtube.com", "youtu.be", "instagram.com", "tiktok.com",
)


_SKIP_EXT_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".mp4", ".mov", ".pdf", ".zip")


_THREAD_CUE_RE = re.compile(
    r"(?:(?:^|[\s(])1/\d*\b|🧵|\ba\s+thread\b|\bthread\s*[:👇↓]|[👇↓]\s*$|"
    r"\b(?:here\s+goes(?:\.|!|:|\b)|(?:thread|breakdown|some\s+thoughts)\s+below\b))",
    re.IGNORECASE,
)


def _twitterapi_url_pairs(tweet_obj: dict) -> list[tuple[str, str]]:
    """提取 twitterapi.io 推文 entities.urls（含 note_tweet / extended_tweet）中的 (tco_url, expanded_url) 对。"""
    entity_containers: list[dict] = []
    for key in ("entities", "extendedEntities", "extended_entities"):
        ent = tweet_obj.get(key)
        if isinstance(ent, dict):
            entity_containers.append(ent)
    for note_key in ("note_tweet", "noteTweet"):
        note = tweet_obj.get(note_key)
        if isinstance(note, dict):
            res = note.get("note_tweet_results") or note.get("noteTweetResults")
            if isinstance(res, dict) and isinstance(res.get("result"), dict):
                note = res["result"]
            for ek in ("entity_set", "entitySet", "entities"):
                ent = note.get(ek)
                if isinstance(ent, dict):
                    entity_containers.append(ent)
    for ext_key in ("extended_tweet", "extendedTweet"):
        ext = tweet_obj.get(ext_key)
        if isinstance(ext, dict) and isinstance(ext.get("entities"), dict):
            entity_containers.append(ext["entities"])

    pairs: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for ent in entity_containers:
        urls = ent.get("urls") or []
        if not isinstance(urls, list):
            continue
        for u in urls:
            if not isinstance(u, dict):
                continue
            tco = (u.get("url") or "").strip()
            dest = (u.get("expanded_url") or u.get("expandedUrl") or "").strip()
            if (tco or dest) and (tco, dest) not in seen:
                seen.add((tco, dest))
                pairs.append((tco, dest))
    return pairs


def _extract_note_tweet_text(tweet_obj: dict) -> str:
    """提取 note_tweet / extended_tweet 中的完整长帖文本（若存在）。"""
    candidates: list[str] = []
    for note_key in ("note_tweet", "noteTweet"):
        note = tweet_obj.get(note_key)
        if isinstance(note, str) and note.strip():
            candidates.append(note.strip())
        elif isinstance(note, dict):
            res = note.get("note_tweet_results") or note.get("noteTweetResults")
            if isinstance(res, dict) and isinstance(res.get("result"), dict):
                res_txt = res["result"].get("text")
                if isinstance(res_txt, str) and res_txt.strip():
                    candidates.append(res_txt.strip())
            for fk in ("text", "fullText", "full_text"):
                val = note.get(fk)
                if isinstance(val, str) and val.strip():
                    candidates.append(val.strip())
    for ext_key in ("extended_tweet", "extendedTweet"):
        ext = tweet_obj.get(ext_key)
        if isinstance(ext, dict):
            for fk in ("full_text", "fullText", "text"):
                val = ext.get(fk)
                if isinstance(val, str) and val.strip():
                    candidates.append(val.strip())
    return max(candidates, key=len) if candidates else ""


def _extract_tweet_raw_text_twitterapi(tweet_obj: dict) -> str:
    """选取推文对象中最完整的正文（优先 note_tweet / extended_tweet / fullText）。"""
    if not isinstance(tweet_obj, dict):
        return ""
    candidates: list[str] = []
    note_txt = _extract_note_tweet_text(tweet_obj)
    if note_txt:
        candidates.append(note_txt)
    for fk in ("fullText", "full_text", "text"):
        val = tweet_obj.get(fk)
        if isinstance(val, str) and val.strip():
            candidates.append(val.strip())
    return max(candidates, key=len) if candidates else ""


def _looks_truncated_tweet_twitterapi(tweet_obj: dict) -> bool:
    """判断列表流返回的推文是否疑似为被 280 字截断的 Note Tweet / 长帖，需要二次回查全文。"""
    if not isinstance(tweet_obj, dict) or _has_x_article_twitterapi(tweet_obj):
        return False
    note_txt = _extract_note_tweet_text(tweet_obj)
    if len(note_txt) > 300:
        return False
    raw = _extract_tweet_raw_text_twitterapi(tweet_obj)
    cleaned = _TCO_RE.sub("", raw).strip()
    if not cleaned:
        return False
    explicit_note = bool(
        tweet_obj.get("isNoteTweet")
        or tweet_obj.get("is_note_tweet")
        or tweet_obj.get("truncated")
    )
    if explicit_note and len(cleaned) <= 320:
        return True
    if (cleaned.endswith("…") or cleaned.endswith("...")) and 200 <= len(cleaned) <= 310:
        return True
    return False


def _looks_like_thread_start(text: str) -> bool:
    """识别带有明显长线程信号（1/、🧵、thread:、👇 等）的首帖。"""
    return bool(_THREAD_CUE_RE.search(text or ""))


def _expand_text_twitterapi(raw_text: str, url_pairs: list[tuple[str, str]], *, strip_x_article: bool = False) -> str:
    text = (raw_text or "").strip()
    for tco, dest in url_pairs:
        if tco and dest and tco in text:
            text = text.replace(tco, dest)
    text = html.unescape(text)
    text = _TCO_RE.sub("", text)
    if strip_x_article:
        text = _X_ARTICLE_URL_RE.sub("", text)
    text = re.sub(r"[ \t]{2,}", " ", text)
    return "\n".join(ln.rstrip() for ln in text.splitlines()).strip()


def _extract_ext_urls_twitterapi(tweet_obj: dict) -> list[str]:
    sources = [tweet_obj]
    qt = tweet_obj.get("quoted_tweet") or tweet_obj.get("quotedTweet")
    if isinstance(qt, dict):
        sources.append(qt)

    seen: set[str] = set()
    out: list[str] = []
    for obj in sources:
        for _, dest in _twitterapi_url_pairs(obj):
            if not dest.startswith(("http://", "https://")):
                continue
            try:
                sp = urlsplit(dest)
                host = (sp.hostname or "").lower()
                path_low = (sp.path or "").lower()
            except Exception:
                continue
            if not host or any(host == h or host.endswith("." + h) for h in _SKIP_EXT_HOSTS):
                continue
            if path_low.endswith(_SKIP_EXT_SUFFIXES):
                continue
            uk = url_key(dest)
            if uk and uk not in seen:
                seen.add(uk)
                out.append(dest)
    return out


def _has_x_article_twitterapi(tweet_obj: dict) -> bool:
    if isinstance(tweet_obj.get("article"), dict) and tweet_obj["article"]:
        return True
    for _, dest in _twitterapi_url_pairs(tweet_obj):
        if _X_ARTICLE_URL_RE.search(dest):
            return True
    return False


def _collect_article_blocks(items: object) -> list[str]:
    """从 contents / blocks / body / sections / paragraphs 等块列表中提取段落文本。"""
    if not isinstance(items, list):
        return []
    paras: list[str] = []
    for blk in items:
        if isinstance(blk, str):
            t = blk.strip()
            if t:
                paras.append(t)
        elif isinstance(blk, dict):
            heading = (blk.get("heading") or blk.get("title") or "").strip()
            if heading:
                paras.append(heading)
            for fk in ("text", "content", "markdown", "value"):
                val = blk.get(fk)
                if isinstance(val, str) and val.strip():
                    paras.append(val.strip())
                    break
            for nested_key in ("blocks", "contents", "paragraphs", "children"):
                nested = blk.get(nested_key)
                if isinstance(nested, list):
                    paras.extend(_collect_article_blocks(nested))
            body_val = blk.get("body")
            if isinstance(body_val, str) and body_val.strip():
                paras.append(body_val.strip())
            elif isinstance(body_val, list):
                paras.extend(_collect_article_blocks(body_val))
    return paras


def _extract_article_body_only_twitterapi(article_obj: dict | None) -> tuple[str, str]:
    """仅提取 X Article 的正式正文块/正文文本（不回退到 preview_text 导语）。"""
    if not isinstance(article_obj, dict):
        return "", ""
    title = (article_obj.get("title") or "").strip()
    paras: list[str] = []
    for list_key in ("contents", "blocks", "paragraphs", "sections"):
        paras = _collect_article_blocks(article_obj.get(list_key))
        if paras:
            break
    if not paras:
        cs = article_obj.get("contentState") or article_obj.get("content_state")
        if isinstance(cs, dict):
            paras = _collect_article_blocks(cs.get("blocks"))
    if not paras:
        body_val = article_obj.get("body")
        if isinstance(body_val, list):
            paras = _collect_article_blocks(body_val)
        elif isinstance(body_val, str) and body_val.strip():
            return title, body_val.strip()
    if paras:
        return title, "\n".join(paras)
    for fk in ("plain_text", "plainText", "fullText", "full_text", "text", "markdown"):
        val = article_obj.get(fk)
        if isinstance(val, str) and val.strip():
            return title, val.strip()
    return title, ""


def _has_complete_article_body_twitterapi(article_obj: dict | None, *, min_chars: int = 800) -> bool:
    """判断列表内嵌的 article 对象是否已含完整正文（而非短导语/前两段截断）。"""
    if not isinstance(article_obj, dict):
        return False
    _, body = _extract_article_body_only_twitterapi(article_obj)
    if not body:
        return False
    preview = (article_obj.get("preview_text") or article_obj.get("previewText") or "").strip()
    if preview and body.strip() == preview:
        return False
    return len(body) >= min_chars


def _extract_article_text_twitterapi(article_obj: dict | None) -> tuple[str, str]:
    """从 twitterapi.io 的 article 对象提取 (title, full_text)。"""
    if not isinstance(article_obj, dict):
        return "", ""
    title, body = _extract_article_body_only_twitterapi(article_obj)
    if body:
        return title, body
    fallback = (
        article_obj.get("preview_text")
        or article_obj.get("previewText")
        or ""
    )
    return title, str(fallback).strip()


def _format_tweet_text_twitterapi(tweet_obj: dict) -> str:
    has_art = _has_x_article_twitterapi(tweet_obj)
    art = tweet_obj.get("article") if isinstance(tweet_obj.get("article"), dict) else None
    text = _expand_text_twitterapi(
        _extract_tweet_raw_text_twitterapi(tweet_obj),
        _twitterapi_url_pairs(tweet_obj),
        strip_x_article=has_art,
    )
    if art:
        a_title = (art.get("title") or "").strip()
        a_preview = (art.get("preview_text") or art.get("previewText") or "").strip()
        header = f"[X Article: {a_title}]" if a_title else "[X Article]"
        if a_preview and a_preview not in text:
            preview_snip = a_preview.replace("\n", " ")[:240]
            if text:
                text = f"{header} {text} | 导语：{preview_snip}".strip()
            else:
                text = f"{header} 导语：{preview_snip}".strip()
        elif a_title:
            text = f"{header} {text}".strip()

    qt = tweet_obj.get("quoted_tweet") or tweet_obj.get("quotedTweet")
    if isinstance(qt, dict):
        q_author = qt.get("author") or {}
        q_user = (q_author.get("userName") or q_author.get("username") or "").lstrip("@") or "unknown"
        q_id = str(qt.get("id") or "").strip()
        q_url = (qt.get("url") or qt.get("twitterUrl") or "").strip()
        if not q_url and q_user != "unknown" and q_id:
            q_url = f"https://x.com/{q_user}/status/{q_id}"
        q_text = _expand_text_twitterapi(
            _extract_tweet_raw_text_twitterapi(qt),
            _twitterapi_url_pairs(qt),
            strip_x_article=_has_x_article_twitterapi(qt),
        ).replace("\n", " ").strip()[:1600]
        if q_text or q_url:
            text = f"{text}\n[引用 @{q_user} ({q_url})]: {q_text}".strip()
    return text
