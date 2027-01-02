"""
Songyan Pinyin Hotwords Multi-Source Fetcher (GPL-3.0-only).

Clean-room concurrent collector gathering fresh Chinese entities and title streams
from ~45 public, login-free endpoints:
  - Structured high-purity entity boards:
      Baidu phrase/movie/teleplay/novel/car (+ movie/TV cast names),
      Douban 12 movie/tv/variety/anime/doc tags (50/tag),
      Apple CN official Top Free/Paid Apps & Mobile Games, Podcasts, Music (+ artists),
      Steam CN featured, topsellers, popularwishlist, popularnew (CJK extraction),
      WeRead rising/newbook/all, Chinese Wikipedia 10-day top views (tw2sp).
  - Realtime title streams (for LLM term extraction):
      Baidu realtime/finance/livelihood, Weibo, Douyin, Toutiao, Tieba,
      Bilibili hot + popular + rankings, ThePaper hot, Zhihu, QQ News, Hupu,
      GitHub Trending + recent stars, Hacker News (front page + Show HN),
      HuggingFace (Daily Papers + Trending Models + Trending Spaces), crates.io,
      and Chinese/global tech, AI, engineering, and gaming RSS feeds.

Never reads or imports third-party Rime dictionaries or commercial IME wordlists.
"""
from __future__ import annotations

import concurrent.futures
import datetime as dt
import html
import json
import re
import shutil
import subprocess
import sys
import threading
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import Any, Callable

BOT_UA = "SongyanPinyinHotwordsBot/1.0 (+https://github.com/Suzukaa-a/songyan-pinyin)"
BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
DEFAULT_TIMEOUT = 10
DEFAULT_PER_HOST_CONCURRENCY = 4

_HOST_SEMAPHORES_LOCK = threading.Lock()
_HOST_SEMAPHORES: dict[tuple[str, int], threading.BoundedSemaphore] = {}

_PURE_CJK_RE = re.compile(r"^[\u4e00-\u9fff]{2,8}$")
_CJK_SPAN_RE = re.compile(r"[\u4e00-\u9fff]{2,8}")

_WIKI_SKIP_PREFIXES = (
    "Special:",
    "Wikipedia:",
    "Wiki:",
    "Portal:",
    "Help:",
    "File:",
    "Category:",
    "Template:",
    "Module:",
    "MediaWiki:",
    "Talk:",
    "User:",
    "Draft:",
    "首页",
    "首頁",
    "Main_Page",
    "维基百科:",
    "維基百科:",
)
_DATE_OR_LIST_RE = re.compile(
    r"(?:^\d+年|^\d+月|\d+日$|^公元|列表$|一览$|一覽$|年表$|索引$|消歧义$|消歧義$|历史$|歷史$|目录$|目錄$)"
)
_BRACKET_DISAMBIG_RE = re.compile(r"[\(（][^)）]*[\)）]")
_BOOK_QUOTE_RE = re.compile(r"[《》〈〉「」『』【】\[\]！!？?]")
_SEASON_SUFFIX_RE = re.compile(r"\s*第[一二三四五六七八九十百\d]+[季部期辑卷篇]$")

# Deterministic pre-filter for obvious crime/violence/sentence noise
_NOISE_SUBSTRINGS = (
    "碎尸",
    "谋杀案",
    "挟持事件",
    "自杀研究",
    "炸弹客",
    "衣架流产",
    "坠亡",
    "身亡",
    "遇难",
    "被查",
    "立案调查",
    "限时秒杀",
    "点击领取",
    "全场五折",
    "首单立减",
    "扫码领红包",
    "免费领取",
    "免费领课",
    "立即下载",
    "马上领取",
)
_EDITION_SUFFIX_RE = re.compile(
    r"(?:极速版|领先版|专业版|至尊版|精简版|高清版|国际版|青春版|豪华版|典藏版|增强版|"
    r"免费版|破解版|完整版|官方版|客户端|尊享版|旗舰版|火山版|概念版|畅享版|纯净版|"
    r"体验版|测试版|公测版|内测版)$"
)
_SENTENCE_TAIL_RE = re.compile(r"[吗呢吧啊呀哦啦嘛]$")
_DOUBLE_DE_RE = re.compile(r"的.+的")

RSS_FEEDS: list[tuple[str, str]] = [
    ("rss_ithome", "https://www.ithome.com/rss/"),
    ("rss_geekpark", "https://www.geekpark.net/rss"),
    ("rss_qbitai", "https://www.qbitai.com/feed"),
    ("rss_ifanr", "https://www.ifanr.com/feed"),
    ("rss_sspai", "https://sspai.com/feed"),
    ("rss_gcores", "https://www.gcores.com/rss"),
    ("rss_yystv", "https://www.yystv.cn/rss/feed"),
    ("rss_solidot", "https://www.solidot.org/index.rss"),
    ("rss_cnbeta", "https://www.cnbeta.com.tw/backend.php"),
    ("rss_v2ex", "https://www.v2ex.com/index.xml"),
    ("rss_36kr", "https://36kr.com/feed"),
    ("rss_oschina", "https://www.oschina.net/news/rss"),
    ("rss_tmtpost", "https://www.tmtpost.com/rss.xml"),
    ("rss_dgtle", "https://www.dgtle.com/rss/dgtle.xml"),
    ("rss_chuapp", "https://www.chuapp.com/feed"),
    # Global English/Japanese tech, AI, science, and gaming feeds
    ("rss_verge", "https://www.theverge.com/rss/index.xml"),
    ("rss_techcrunch", "https://techcrunch.com/feed/"),
    ("rss_arstechnica", "https://feeds.arstechnica.com/arstechnica/index"),
    ("rss_ign", "https://feeds.feedburner.com/ign/all"),
    ("rss_lobsters", "https://lobste.rs/rss"),
    ("rss_openai_blog", "https://openai.com/news/rss.xml"),
    ("rss_deepmind", "https://deepmind.google/blog/rss.xml"),
    ("rss_hf_blog", "https://huggingface.co/blog/feed.xml"),
    ("rss_cloudflare_blog", "https://blog.cloudflare.com/rss/"),
    ("rss_github_blog", "https://github.blog/feed/"),
    ("rss_rust_blog", "https://blog.rust-lang.org/feed.xml"),
    ("rss_kotlin_blog", "https://blog.jetbrains.com/kotlin/feed/"),
    ("rss_android_dev", "https://android-developers.googleblog.com/feeds/posts/default?alt=rss"),
    ("rss_simonwillison", "https://simonwillison.net/atom/everything/"),
    ("rss_4gamer", "https://www.4gamer.net/rss/index.xml"),
]

# Only CURRENT Mainland hot/new boards (never all-time classics like 豆瓣高分/欧美/日剧/纪录片).
DOUBAN_TAGS: list[tuple[str, str, str, str]] = [
    ("douban_movie", "movie", "热门", "recommend"),
    ("douban_movie_new", "movie", "最新", "time"),
    ("douban_tv", "tv", "热门", "recommend"),
    ("douban_tv_cn", "tv", "国产剧", "recommend"),
    ("douban_variety", "tv", "综艺", "recommend"),
]

BILIBILI_RANKINGS: list[tuple[str, int]] = [
    ("bilibili_rank_all", 0),
    ("bilibili_rank_game", 4),
    ("bilibili_rank_tech", 188),
    ("bilibili_rank_car", 223),
    ("bilibili_rank_anime", 1),
    ("bilibili_rank_knowledge", 36),
    ("bilibili_rank_guochuang", 168),
    ("bilibili_rank_ent", 5),
]


@dataclass
class RawEntity:
    """A structured entity candidate (already a clean term, no title extraction needed)."""

    term: str
    source: str
    category: str
    score: float = 1.0
    days_seen: int = 1
    mainland: bool = True


@dataclass
class RawTitle:
    """A news/hotlist title from which terms will be extracted."""

    title: str
    source: str
    rank: int = 0


@dataclass
class SourceReport:
    source: str
    ok: bool
    count: int = 0
    error: str = ""


@dataclass
class FetchBundle:
    fetched_at: str
    entities: list[RawEntity] = field(default_factory=list)
    titles: list[RawTitle] = field(default_factory=list)
    reports: list[SourceReport] = field(default_factory=list)


def _http_get(
    url: str,
    timeout: int = DEFAULT_TIMEOUT,
    headers: dict[str, str] | None = None,
    browser_ua: bool = True,
    retries: int = 2,
) -> bytes:
    hdrs = {
        "User-Agent": BROWSER_UA if browser_ua else BOT_UA,
        "Accept": "application/json, application/xml, text/xml, */*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9",
    }
    if headers:
        hdrs.update(headers)
    last_exc: Exception | None = None
    for attempt in range(max(1, retries)):
        try:
            req = urllib.request.Request(url, headers=hdrs)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except Exception as exc:
            last_exc = exc
            if attempt + 1 >= retries:
                raise
    raise last_exc or RuntimeError("http_get failed")


def _http_get_json(
    url: str,
    timeout: int = DEFAULT_TIMEOUT,
    headers: dict[str, str] | None = None,
    browser_ua: bool = True,
) -> Any:
    raw = _http_get(url, timeout=timeout, headers=headers, browser_ua=browser_ua)
    return json.loads(raw.decode("utf-8", errors="replace"))


def _get_host_semaphore(host: str, limit: int) -> threading.BoundedSemaphore:
    key = (host.lower(), max(1, limit))
    with _HOST_SEMAPHORES_LOCK:
        sem = _HOST_SEMAPHORES.get(key)
        if sem is None:
            sem = threading.BoundedSemaphore(key[1])
            _HOST_SEMAPHORES[key] = sem
        return sem


def _fetch_json_parallel(
    urls: list[str],
    *,
    timeout: int = DEFAULT_TIMEOUT,
    headers: dict[str, str] | None = None,
    browser_ua: bool = True,
    per_host_limit: int | None = None,
) -> list[tuple[Any, Exception | None]]:
    """Fetch multiple JSON endpoints concurrently with per-host concurrency caps.

    Results are returned in the exact input URL order as ``(payload, None)`` or
    ``(None, exc)``. Every request routes through ``_http_get_json`` so retry
    behavior, User-Agent selection, and existing unit-test mocks stay intact.
    """
    if not urls:
        return []
    limit = max(1, DEFAULT_PER_HOST_CONCURRENCY if per_host_limit is None else per_host_limit)

    def _fetch_one(url: str) -> tuple[Any, Exception | None]:
        host = (urllib.parse.urlsplit(url).hostname or "").lower()
        sem = _get_host_semaphore(host, limit)
        kwargs: dict[str, Any] = {"timeout": timeout, "browser_ua": browser_ua}
        if headers is not None:
            kwargs["headers"] = headers
        with sem:
            try:
                return _http_get_json(url, **kwargs), None
            except Exception as exc:
                return None, exc

    if len(urls) == 1:
        return [_fetch_one(urls[0])]

    max_workers = min(len(urls), limit)
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = [pool.submit(_fetch_one, url) for url in urls]
        return [fut.result() for fut in futures]


def opencc_to_mainland_batch(texts: list[str], prefer_tw2sp: bool = True) -> list[str]:
    """Convert Traditional Chinese strings to Mainland Simplified Chinese via opencc CLI."""
    if not texts:
        return []
    opencc_bin = shutil.which("opencc")
    if not opencc_bin:
        return texts
    cleaned = [t.replace("\r", " ").replace("\n", " ") for t in texts]
    payload = "\n".join(cleaned)
    configs = ("tw2sp.json", "t2s.json") if prefer_tw2sp else ("t2s.json", "tw2sp.json")
    for cfg in configs:
        try:
            res = subprocess.run(
                [opencc_bin, "-c", cfg],
                input=payload,
                text=True,
                capture_output=True,
                timeout=30,
                check=True,
            )
            out = res.stdout.split("\n")
            if len(out) == len(cleaned):
                return out
        except Exception:
            continue
    return texts


def is_deterministic_noise(term: str) -> bool:
    """Fast deterministic rejection for obvious safety/crime/edition-suffix/sentence noise."""
    if not _PURE_CJK_RE.fullmatch(term):
        return True
    if any(bad in term for bad in _NOISE_SUBSTRINGS):
        return True
    if _EDITION_SUFFIX_RE.search(term):
        return True
    if len(term) >= 5 and _SENTENCE_TAIL_RE.search(term):
        return True
    if _DOUBLE_DE_RE.search(term):
        return True
    return False


def clean_entity_term(raw: str, extract_mixed_cjk: bool = False) -> str | None:
    """Normalize a structured entity title into a clean 2..8 CJK term, or None if noisy."""
    s = html.unescape(raw).strip()
    s = s.replace("_", " ")
    prev = None
    while prev != s:
        prev = s
        s = _BRACKET_DISAMBIG_RE.sub("", s).strip()
    s = _BOOK_QUOTE_RE.sub("", s).strip()
    s = _SEASON_SUFFIX_RE.sub("", s).strip()
    if not s or _DATE_OR_LIST_RE.search(s):
        return None
    if "，" in s or "," in s:
        return None
    # Never strip middle dot ('·'/'・') from Western transliterated names into 5..8 char dotless blobs
    # (nobody types '伊万麦克格雷格' or '罗伯特帕丁森' as a single dotless pinyin word).
    if "·" in s or "・" in s:
        return None

    candidate: str | None = None
    if "：" in s or ":" in s:
        compact = re.sub(r"[\s:：\-—–]+", "", s)
        if _PURE_CJK_RE.fullmatch(compact):
            candidate = compact
        else:
            head = re.split(r"[:：]", s, maxsplit=1)[0].strip()
            head_compact = re.sub(r"\s+", "", head)
            if _PURE_CJK_RE.fullmatch(head_compact):
                candidate = head_compact
    else:
        compact = re.sub(r"\s+", "", s)
        if _PURE_CJK_RE.fullmatch(compact):
            candidate = compact

    # Optional extraction for bilingual game/app names like "Light No Fire 无火之光"
    if candidate is None and extract_mixed_cjk:
        spans = _CJK_SPAN_RE.findall(s)
        if len(spans) == 1 and len(spans[0]) >= 3:
            candidate = spans[0]
        elif len(spans) >= 2:
            joined = "".join(spans)
            if _PURE_CJK_RE.fullmatch(joined) and len(joined) >= 3:
                candidate = joined

    if candidate is None or is_deterministic_noise(candidate):
        return None
    return candidate


def _extract_baidu_items(data: dict) -> list[dict]:
    cards = (data.get("data") or {}).get("cards") or []
    if not cards:
        return []
    items = cards[0].get("content") or []
    if items and isinstance(items[0], dict) and "content" in items[0]:
        flat: list[dict] = []
        for block in items:
            flat.extend(block.get("content") or [])
        items = flat
    return items


def _baidu_score(item: dict, idx: int) -> float:
    hs = item.get("hotScore")
    if isinstance(hs, dict):
        val = hs.get("value")
        try:
            return float(val)
        except (TypeError, ValueError):
            pass
    elif hs is not None:
        try:
            return float(hs)
        except (TypeError, ValueError):
            pass
    return float(max(100 - idx, 10))


def fetch_zhwiki_top(days: int = 10, min_views: int = 8000) -> tuple[list[RawEntity], list[RawTitle], list[SourceReport]]:
    today = dt.datetime.now(dt.timezone.utc).date()
    agg_views: dict[str, int] = {}
    agg_days: dict[str, int] = {}
    fetched_days = 0
    last_err = ""

    def _day_url(offset: int) -> str:
        day = today - dt.timedelta(days=offset)
        return (
            "https://wikimedia.org/api/rest_v1/metrics/pageviews/top/"
            f"zh.wikipedia/all-access/{day.year:04d}/{day.month:02d}/{day.day:02d}"
        )

    def _consume(payload: Any, exc: Exception | None) -> None:
        nonlocal fetched_days, last_err
        if exc is not None:
            last_err = str(exc)
            return
        try:
            items = payload.get("items", [{}])[0].get("articles", [])
            fetched_days += 1
            for item in items:
                article = str(item.get("article", ""))
                views = int(item.get("views", 0))
                if not article or any(article.startswith(p) for p in _WIKI_SKIP_PREFIXES):
                    continue
                if ":" in article or "/" in article:
                    continue
                agg_views[article] = agg_views.get(article, 0) + views
                agg_days[article] = agg_days.get(article, 0) + 1
        except Exception as parse_exc:
            last_err = str(parse_exc)

    if days > 0:
        primary_urls = [_day_url(offset) for offset in range(1, days + 1)]
        for payload, exc in _fetch_json_parallel(primary_urls, timeout=12, browser_ua=False):
            _consume(payload, exc)
        if fetched_days < days:
            fallback_payload, fallback_exc = _fetch_json_parallel(
                [_day_url(days + 1)],
                timeout=12,
                browser_ua=False,
            )[0]
            _consume(fallback_payload, fallback_exc)

    if fetched_days == 0:
        return [], [], [SourceReport("zhwiki_top", False, 0, last_err or "no days fetched")]

    raw_titles = list(agg_views.keys())
    simplified = opencc_to_mainland_batch(raw_titles, prefer_tw2sp=True)
    merged: dict[str, tuple[int, int]] = {}
    for orig, simp in zip(raw_titles, simplified):
        term = clean_entity_term(simp)
        if not term:
            continue
        v = agg_views[orig]
        d = agg_days[orig]
        prev_v, prev_d = merged.get(term, (0, 0))
        merged[term] = (prev_v + v, max(prev_d, d))

    entities: list[RawEntity] = []
    for term, (views, dseen) in sorted(merged.items(), key=lambda kv: -kv[1][0]):
        if views < min_views:
            continue
        entities.append(
            RawEntity(
                term=term,
                source="zhwiki_top",
                category="wiki",
                score=float(views),
                days_seen=dseen,
                mainland=False,
            )
        )
    return entities, [], [SourceReport("zhwiki_top", True, len(entities))]


def fetch_zhwiki_monthly(months: int = 6, min_views: int = 45000) -> tuple[list[RawEntity], list[RawTitle], list[SourceReport]]:
    """Fetch Chinese Wikipedia monthly Top-1000 across the past N months for high-signal rolling richness."""
    today = dt.datetime.now(dt.timezone.utc).date()
    agg_views: dict[str, int] = {}
    agg_months: dict[str, int] = {}
    fetched = 0
    last_err = ""

    y, m = today.year, today.month
    urls: list[str] = []
    for offset in range(1, months + 1):
        mm = m - offset
        yy = y
        while mm <= 0:
            mm += 12
            yy -= 1
        urls.append(
            "https://wikimedia.org/api/rest_v1/metrics/pageviews/top/"
            f"zh.wikipedia/all-access/{yy:04d}/{mm:02d}/all-days"
        )

    for data, exc in _fetch_json_parallel(urls, timeout=14, browser_ua=False):
        if exc is not None:
            last_err = str(exc)
            continue
        try:
            items = data.get("items", [{}])[0].get("articles", [])
            fetched += 1
            for item in items:
                article = str(item.get("article", ""))
                views = int(item.get("views", 0))
                if not article or any(article.startswith(p) for p in _WIKI_SKIP_PREFIXES):
                    continue
                if ":" in article or "/" in article:
                    continue
                agg_views[article] = agg_views.get(article, 0) + views
                agg_months[article] = agg_months.get(article, 0) + 1
        except Exception as parse_exc:
            last_err = str(parse_exc)

    if fetched == 0:
        return [], [], [SourceReport("zhwiki_monthly", False, 0, last_err or "no months fetched")]

    raw_titles = list(agg_views.keys())
    simplified = opencc_to_mainland_batch(raw_titles, prefer_tw2sp=True)
    merged: dict[str, tuple[int, int]] = {}
    for orig, simp in zip(raw_titles, simplified):
        term = clean_entity_term(simp)
        if not term:
            continue
        v = agg_views[orig]
        d = agg_months[orig]
        prev_v, prev_d = merged.get(term, (0, 0))
        merged[term] = (prev_v + v, max(prev_d, d))

    entities: list[RawEntity] = []
    for term, (views, mseen) in sorted(merged.items(), key=lambda kv: -kv[1][0]):
        if views < min_views:
            continue
        entities.append(
            RawEntity(
                term=term,
                source="zhwiki_monthly",
                category="wiki",
                score=float(views),
                days_seen=mseen * 10,
                mainland=False,
            )
        )
    return entities, [], [SourceReport("zhwiki_monthly", True, len(entities))]


def fetch_steam_cn() -> tuple[list[RawEntity], list[RawTitle], list[SourceReport]]:
    endpoints = [
        ("featured", "https://store.steampowered.com/api/featuredcategories?cc=cn&l=schinese"),
        ("topsellers", "https://store.steampowered.com/search/results/?query=&start=0&count=100&filter=topsellers&cc=cn&l=schinese&json=1"),
        ("topsellers2", "https://store.steampowered.com/search/results/?query=&start=100&count=100&filter=topsellers&cc=cn&l=schinese&json=1"),
        ("wishlist", "https://store.steampowered.com/search/results/?query=&start=0&count=100&filter=popularwishlist&cc=cn&l=schinese&json=1"),
        ("popularnew", "https://store.steampowered.com/search/results/?query=&start=0&count=100&filter=popularnew&cc=cn&l=schinese&json=1"),
    ]
    raw_names: list[str] = []
    ok_any = False
    last_err = ""

    results = _fetch_json_parallel([url for _, url in endpoints], timeout=10)
    for (tag, _url), (data, exc) in zip(endpoints, results):
        if exc is not None:
            last_err = str(exc)
            continue
        try:
            ok_any = True
            if tag == "featured":
                for bucket in ("top_sellers", "new_releases", "coming_soon", "specials"):
                    for item in (data.get(bucket) or {}).get("items") or []:
                        name = str(item.get("name", "")).strip()
                        if name:
                            raw_names.append(name)
            else:
                for item in data.get("items") or []:
                    name = str(item.get("name", "")).strip()
                    if name:
                        raw_names.append(name)
        except Exception as parse_exc:
            last_err = str(parse_exc)

    if not ok_any:
        return [], [], [SourceReport("steam_cn", False, 0, last_err)]

    simp_names = opencc_to_mainland_batch(raw_names, prefer_tw2sp=True)
    entities: list[RawEntity] = []
    seen: set[str] = set()
    for idx, name in enumerate(simp_names):
        term = clean_entity_term(name, extract_mixed_cjk=True)
        if not term or term in seen:
            continue
        seen.add(term)
        entities.append(
            RawEntity(term=term, source="steam_cn", category="game", score=float(max(150 - idx, 15)))
        )
    return entities, [], [SourceReport("steam_cn", True, len(entities))]


def fetch_baidu_entity_tab(tab: str) -> tuple[list[RawEntity], list[RawTitle], list[SourceReport]]:
    src = f"baidu_{tab}"
    url = f"https://top.baidu.com/api/board?platform=wise&tab={tab}"
    try:
        data = _http_get_json(url, timeout=10)
        items = _extract_baidu_items(data)
    except Exception as exc:
        return [], [], [SourceReport(src, False, 0, str(exc))]

    entities: list[RawEntity] = []
    seen: set[str] = set()
    for idx, item in enumerate(items):
        raw = str(item.get("title") or item.get("word") or item.get("query") or "").strip()
        term = clean_entity_term(raw)
        if term and term not in seen:
            seen.add(term)
            entities.append(RawEntity(term=term, source=src, category=tab, score=_baidu_score(item, idx)))
        # Also extract cast names from Baidu movie/teleplay descriptions ("演员：张小斐、迪丽热巴")
        if tab in ("movie", "teleplay"):
            for line in item.get("desc") or []:
                sline = str(line)
                if "演员：" in sline or "主演：" in sline:
                    cast_part = re.split(r"演员：|主演：", sline, maxsplit=1)[-1]
                    for actor in re.split(r"[、,，/]", cast_part):
                        aterm = clean_entity_term(actor)
                        if aterm and aterm not in seen:
                            seen.add(aterm)
                            entities.append(RawEntity(term=aterm, source=src, category="person", score=40.0))
    return entities, [], [SourceReport(src, True, len(entities))]


def fetch_baidu_title_tab(tab: str) -> tuple[list[RawEntity], list[RawTitle], list[SourceReport]]:
    src = f"baidu_{tab}"
    url = f"https://top.baidu.com/api/board?platform=wise&tab={tab}"
    try:
        data = _http_get_json(url, timeout=10)
        items = _extract_baidu_items(data)
    except Exception as exc:
        return [], [], [SourceReport(src, False, 0, str(exc))]

    titles: list[RawTitle] = []
    for idx, item in enumerate(items):
        raw = str(item.get("word") or item.get("title") or item.get("query") or "").strip()
        if raw:
            titles.append(RawTitle(title=raw, source=src, rank=idx + 1))
    return [], titles, [SourceReport(src, True, len(titles))]


def fetch_douban_tag(
    src: str, kind: str, tag: str, sort: str = "recommend"
) -> tuple[list[RawEntity], list[RawTitle], list[SourceReport]]:
    url = (
        f"https://movie.douban.com/j/search_subjects?type={kind}"
        f"&tag={urllib.parse.quote(tag)}&sort={sort}&page_limit=50&page_start=0"
    )
    try:
        data = _http_get_json(url, timeout=10, headers={"Referer": "https://movie.douban.com/"})
        subs = data.get("subjects") or []
    except Exception as exc:
        return [], [], [SourceReport(src, False, 0, str(exc))]

    entities: list[RawEntity] = []
    seen: set[str] = set()
    for idx, item in enumerate(subs):
        raw = str(item.get("title") or "").strip()
        term = clean_entity_term(raw)
        if not term or term in seen:
            continue
        seen.add(term)
        entities.append(RawEntity(term=term, source=src, category=kind, score=float(max(110 - idx, 20))))
    return entities, [], [SourceReport(src, True, len(entities))]


def fetch_bgm_calendar() -> tuple[list[RawEntity], list[RawTitle], list[SourceReport]]:
    """Fetch currently airing seasonal anime Chinese titles from Bangumi calendar (zero old classics)."""
    try:
        data = _http_get_json("https://api.bgm.tv/calendar", timeout=10, browser_ua=False)
    except Exception as exc:
        return [], [], [SourceReport("bgm_calendar", False, 0, str(exc))]

    raw_names: list[str] = []
    for day in data if isinstance(data, list) else []:
        for item in day.get("items") or []:
            cn = str(item.get("name_cn") or "").strip()
            if cn:
                raw_names.append(cn)
    simp_names = opencc_to_mainland_batch(raw_names, prefer_tw2sp=True)
    entities: list[RawEntity] = []
    seen: set[str] = set()
    for idx, simp in enumerate(simp_names):
        term = clean_entity_term(simp)
        if not term or term in seen:
            continue
        seen.add(term)
        entities.append(RawEntity(term=term, source="bgm_calendar", category="anime", score=float(max(90 - idx, 25))))
    return entities, [], [SourceReport("bgm_calendar", True, len(entities))]


def fetch_bilibili_ranking(src: str, rid: int) -> tuple[list[RawEntity], list[RawTitle], list[SourceReport]]:
    try:
        data = _http_get_json(
            f"https://api.bilibili.com/x/web-interface/ranking/v2?rid={rid}&type=all",
            timeout=10,
            headers={"Referer": "https://www.bilibili.com/"},
        )
        items = (data.get("data") or {}).get("list") or []
    except Exception as exc:
        return [], [], [SourceReport(src, False, 0, str(exc))]
    titles = [
        RawTitle(title=str(it.get("title") or "").strip(), source=src, rank=i + 1)
        for i, it in enumerate(items[:100])
        if str(it.get("title") or "").strip()
    ]
    return [], titles, [SourceReport(src, True, len(titles))]


def fetch_bilibili_weekly_list(limit: int = 4) -> tuple[list[RawEntity], list[RawTitle], list[SourceReport]]:
    try:
        data = _http_get_json(
            "https://api.bilibili.com/x/web-interface/popular/series/list",
            timeout=10,
            headers={"Referer": "https://www.bilibili.com/"},
        )
        items = (data.get("data") or {}).get("list") or []
    except Exception as exc:
        return [], [], [SourceReport("bilibili_weekly", False, 0, str(exc))]
    titles = [
        RawTitle(title=str(it.get("subject") or "").strip(), source="bilibili_weekly", rank=i + 1)
        for i, it in enumerate(items[: max(1, limit)])
        if str(it.get("subject") or "").strip()
    ]
    return [], titles, [SourceReport("bilibili_weekly", True, len(titles))]


def fetch_weread_category(cat: str) -> tuple[list[RawEntity], list[RawTitle], list[SourceReport]]:
    src = f"weread_{cat}"
    url = f"https://weread.qq.com/web/bookListInCategory/{cat}?rank=1"
    try:
        data = _http_get_json(url, timeout=10, headers={"Referer": "https://weread.qq.com/"})
        books = data.get("books") or []
    except Exception as exc:
        return [], [], [SourceReport(src, False, 0, str(exc))]

    entities: list[RawEntity] = []
    seen: set[str] = set()
    for idx, item in enumerate(books):
        info = item.get("bookInfo") or {}
        raw = str(info.get("title") or "").strip()
        term = clean_entity_term(raw)
        if not term or term in seen:
            continue
        seen.add(term)
        entities.append(
            RawEntity(term=term, source=src, category="book", score=float(max(80 - idx * 2, 15)))
        )
    return entities, [], [SourceReport(src, True, len(entities))]


def fetch_apple_cn_chart(
    src: str, url: str, category: str, split_dash: bool = False, include_artists: bool = False
) -> tuple[list[RawEntity], list[RawTitle], list[SourceReport]]:
    """Fetch official Apple Marketing Tools China chart (apps/games/podcasts/music + artists)."""
    try:
        data = _http_get_json(url, timeout=10, browser_ua=False)
        results = (data.get("feed") or {}).get("results") or []
    except Exception as exc:
        return [], [], [SourceReport(src, False, 0, str(exc))]

    raw_items: list[tuple[str, str]] = []
    for item in results:
        name = str(item.get("name") or "").strip()
        if name:
            if split_dash:
                name = re.split(r"\s*[-—–|｜:：]\s*", name, maxsplit=1)[0].strip()
            if name:
                raw_items.append((name, category))
        if include_artists:
            artist = str(item.get("artistName") or "").strip()
            if artist:
                for part in re.split(r"[&,，、/]", artist):
                    p = part.strip()
                    if p:
                        raw_items.append((p, "artist"))

    simp_names = opencc_to_mainland_batch([x[0] for x in raw_items], prefer_tw2sp=True)
    entities: list[RawEntity] = []
    seen: set[str] = set()
    for idx, (simp, (_, cat)) in enumerate(zip(simp_names, raw_items)):
        term = clean_entity_term(simp, extract_mixed_cjk=(category == "app"))
        if not term or term in seen:
            continue
        seen.add(term)
        entities.append(
            RawEntity(term=term, source=src, category=cat, score=float(max(120 - idx, 20)))
        )
    return entities, [], [SourceReport(src, True, len(entities))]


def fetch_itunes_cn_chart(
    src: str,
    url: str,
    category: str,
    limit: int = 30,
) -> tuple[list[RawEntity], list[RawTitle], list[SourceReport]]:
    """Fetch official Apple CN iTunes RSS charts (capped tightly to avoid ad-driven long-tail slop)."""
    try:
        data = _http_get_json(url, timeout=12)
        entries = ((data.get("feed") or {}).get("entry") or [])[: max(1, limit)]
    except Exception as exc:
        return [], [], [SourceReport(src, False, 0, str(exc))]

    raw_names: list[str] = []
    for item in entries:
        if not isinstance(item, dict):
            continue
        name = str((item.get("im:name") or {}).get("label") or "").strip()
        if not name:
            continue
        # Strip promotional app subtitle after dash/colon (e.g. "星布谷地 - 治愈生活模拟")
        name = re.split(r"\s*[-—–:|｜]\s*", name, maxsplit=1)[0].strip()
        if name:
            raw_names.append(name)

    simp_names = opencc_to_mainland_batch(raw_names, prefer_tw2sp=True)
    entities: list[RawEntity] = []
    seen: set[str] = set()
    for idx, simp in enumerate(simp_names):
        term = clean_entity_term(simp, extract_mixed_cjk=True)
        if not term or term in seen:
            continue
        seen.add(term)
        entities.append(
            RawEntity(term=term, source=src, category=category, score=float(max(130 - idx, 25)))
        )
    return entities, [], [SourceReport(src, True, len(entities))]


def fetch_zhihu_hot() -> tuple[list[RawEntity], list[RawTitle], list[SourceReport]]:
    """Fetch Zhihu public hot-list titles (rich in tech, AI, EV, society, and internet slang)."""
    try:
        data = _http_get_json("https://api.zhihu.com/topstory/hot-list?limit=50", timeout=10)
        items = data.get("data") or []
    except Exception as exc:
        return [], [], [SourceReport("zhihu_hot", False, 0, str(exc))]
    titles: list[RawTitle] = []
    for i, it in enumerate(items):
        if not isinstance(it, dict):
            continue
        t = str((it.get("target") or {}).get("title") or "").strip()
        if t:
            titles.append(RawTitle(title=t, source="zhihu_hot", rank=i + 1))
    return [], titles, [SourceReport("zhihu_hot", True, len(titles))]


def fetch_qq_news_hot() -> tuple[list[RawEntity], list[RawTitle], list[SourceReport]]:
    """Fetch Tencent News public hot ranking titles."""
    try:
        data = _http_get_json("https://r.inews.qq.com/gw/event/hot_ranking_list?page_size=50", timeout=10)
        idlist = data.get("idlist") or []
        newslist = (idlist[0].get("newslist") or []) if idlist and isinstance(idlist[0], dict) else []
    except Exception as exc:
        return [], [], [SourceReport("qq_news_hot", False, 0, str(exc))]
    titles: list[RawTitle] = []
    for i, it in enumerate(newslist):
        if not isinstance(it, dict):
            continue
        if str(it.get("articletype") or "") == "560":
            continue
        t = str(it.get("title") or "").strip()
        if t:
            titles.append(RawTitle(title=t, source="qq_news_hot", rank=i + 1))
    return [], titles, [SourceReport("qq_news_hot", True, len(titles))]


def fetch_github_trending(spoken_lang: str = "") -> tuple[list[RawEntity], list[RawTitle], list[SourceReport]]:
    """Fetch GitHub Weekly Trending repositories (repo name + description as title stream)."""
    src = f"github_trending_{spoken_lang or 'global'}"
    url = "https://github.com/trending?since=weekly"
    if spoken_lang:
        url += f"&spoken_language_code={spoken_lang}"
    try:
        raw = _http_get(url, timeout=12).decode("utf-8", errors="replace")
    except Exception as exc:
        return [], [], [SourceReport(src, False, 0, str(exc))]
    articles = re.findall(r"<article[^>]*class=\"[^\"]*Box-row[^\"]*\"[^>]*>(.*?)</article>", raw, re.S)
    titles: list[RawTitle] = []
    for i, art in enumerate(articles[:30]):
        m_repo = re.search(r"<h2[^>]*>.*?href=\"/([^\"]+)\"", art, re.S)
        if not m_repo:
            continue
        repo = m_repo.group(1).strip()
        m_desc = re.search(r"<p[^>]*class=\"[^\"]*col-9[^\"]*\"[^>]*>(.*?)</p>", art, re.S)
        desc = html.unescape(re.sub(r"<[^>]+>", " ", m_desc.group(1))).strip() if m_desc else ""
        desc = " ".join(desc.split())
        line = f"{repo}: {desc}" if desc else repo
        titles.append(RawTitle(title=line[:160], source=src, rank=i + 1))
    return [], titles, [SourceReport(src, True, len(titles))]


def fetch_github_recent_stars() -> tuple[list[RawEntity], list[RawTitle], list[SourceReport]]:
    """Fetch fast-rising open-source projects created in the past 45 days via public GitHub Search API."""
    since = (dt.datetime.now(dt.timezone.utc).date() - dt.timedelta(days=45)).isoformat()
    url = f"https://api.github.com/search/repositories?q=created:%3E{since}+stars:%3E500&sort=stars&order=desc&per_page=30"
    try:
        data = _http_get_json(url, timeout=12, headers={"Accept": "application/vnd.github+json"})
        items = data.get("items") or []
    except Exception as exc:
        return [], [], [SourceReport("github_recent_stars", False, 0, str(exc))]
    titles: list[RawTitle] = []
    for i, it in enumerate(items[:30]):
        if not isinstance(it, dict):
            continue
        name = str(it.get("full_name") or "").strip()
        desc = " ".join(str(it.get("description") or "").split())
        if name:
            titles.append(RawTitle(title=(f"{name}: {desc}" if desc else name)[:160], source="github_recent_stars", rank=i + 1))
    return [], titles, [SourceReport("github_recent_stars", True, len(titles))]


def fetch_hackernews_top(limit: int = 30) -> tuple[list[RawEntity], list[RawTitle], list[SourceReport]]:
    """Fetch Hacker News front-page stories via Algolia HN API (with official Firebase API fallback)."""
    algolia_err = ""
    try:
        data = _http_get_json(
            f"https://hn.algolia.com/api/v1/search?tags=front_page&hitsPerPage={max(1, limit)}",
            timeout=10,
            browser_ua=False,
        )
        hits = data.get("hits") or []
        titles = [
            RawTitle(title=str(it.get("title") or "").strip(), source="hn_top", rank=i + 1)
            for i, it in enumerate(hits[:limit])
            if isinstance(it, dict) and str(it.get("title") or "").strip()
        ]
        if titles:
            return [], titles, [SourceReport("hn_top", True, len(titles))]
    except Exception as exc:
        algolia_err = str(exc)

    # Fallback to official zero-API-key HN Firebase API if Algolia is unavailable
    try:
        story_ids = _http_get_json(
            "https://hacker-news.firebaseio.com/v0/topstories.json",
            timeout=10,
            browser_ua=False,
        )
        if not isinstance(story_ids, list):
            raise ValueError("unexpected Firebase topstories payload")
        indexed_urls: list[tuple[int, str]] = []
        for idx, sid in enumerate(story_ids[: min(max(1, limit), 15)]):
            try:
                item_id = int(sid)
            except Exception:
                continue
            indexed_urls.append((idx, f"https://hacker-news.firebaseio.com/v0/item/{item_id}.json"))
        item_results = _fetch_json_parallel(
            [url for _, url in indexed_urls],
            timeout=6,
            browser_ua=False,
        )
        titles = []
        for (idx, _url), (item, exc) in zip(indexed_urls, item_results):
            if exc is not None:
                continue
            t = str((item or {}).get("title") or "").strip() if isinstance(item, dict) else ""
            if t:
                titles.append(RawTitle(title=t[:160], source="hn_top", rank=idx + 1))
        return [], titles, [SourceReport("hn_top", len(titles) > 0, len(titles), "" if titles else algolia_err)]
    except Exception as exc:
        return [], [], [SourceReport("hn_top", False, 0, algolia_err or str(exc))]


def fetch_hackernews_show(limit: int = 30) -> tuple[list[RawEntity], list[RawTitle], list[SourceReport]]:
    """Fetch recent high-signal Show HN developer/AI launches via official Algolia HN API."""
    try:
        data = _http_get_json(
            f"https://hn.algolia.com/api/v1/search_by_date?tags=show_hn&numericFilters=points>30&hitsPerPage={max(1, limit)}",
            timeout=10,
            browser_ua=False,
        )
        hits = data.get("hits") or []
    except Exception as exc:
        return [], [], [SourceReport("hn_show", False, 0, str(exc))]
    titles: list[RawTitle] = []
    for i, it in enumerate(hits[:limit]):
        if not isinstance(it, dict):
            continue
        raw_t = str(it.get("title") or "").strip()
        if not raw_t:
            continue
        cleaned = re.sub(r"^Show HN:\s*", "", raw_t, flags=re.IGNORECASE).strip()
        if cleaned:
            titles.append(RawTitle(title=" ".join(cleaned.split())[:160], source="hn_show", rank=i + 1))
    return [], titles, [SourceReport("hn_show", len(titles) > 0, len(titles))]


def fetch_hf_daily_papers(limit: int = 30) -> tuple[list[RawEntity], list[RawTitle], list[SourceReport]]:
    """Fetch HuggingFace Daily Papers titles (frontier AI & ML terminology)."""
    try:
        items = _http_get_json(f"https://huggingface.co/api/daily_papers?limit={limit}", timeout=12, browser_ua=False)
        if not isinstance(items, list):
            return [], [], [SourceReport("hf_daily_papers", False, 0, "unexpected payload")]
    except Exception as exc:
        return [], [], [SourceReport("hf_daily_papers", False, 0, str(exc))]
    titles: list[RawTitle] = []
    for i, it in enumerate(items[:limit]):
        if not isinstance(it, dict):
            continue
        paper = it.get("paper") or {}
        t = str((paper.get("title") if isinstance(paper, dict) else None) or it.get("title") or "").strip()
        if t:
            titles.append(RawTitle(title=" ".join(t.split())[:160], source="hf_daily_papers", rank=i + 1))
    return [], titles, [SourceReport("hf_daily_papers", True, len(titles))]


def fetch_hf_trending_models(limit: int = 30) -> tuple[list[RawEntity], list[RawTitle], list[SourceReport]]:
    """Fetch HuggingFace Trending Models (frontier open-weight model & org names)."""
    try:
        items = _http_get_json(
            f"https://huggingface.co/api/models?sort=trendingScore&direction=-1&limit={max(1, limit)}",
            timeout=12,
            browser_ua=False,
        )
        if not isinstance(items, list):
            return [], [], [SourceReport("hf_trending_models", False, 0, "unexpected payload")]
    except Exception as exc:
        return [], [], [SourceReport("hf_trending_models", False, 0, str(exc))]
    titles: list[RawTitle] = []
    for i, it in enumerate(items[:limit]):
        if not isinstance(it, dict):
            continue
        model_id = str(it.get("id") or it.get("modelId") or "").strip()
        if not model_id:
            continue
        pipeline_tag = str(it.get("pipeline_tag") or "").strip()
        line = f"{model_id} [{pipeline_tag}]" if pipeline_tag else model_id
        titles.append(RawTitle(title=" ".join(line.split())[:160], source="hf_trending_models", rank=i + 1))
    return [], titles, [SourceReport("hf_trending_models", len(titles) > 0, len(titles))]


def fetch_hf_trending_spaces(limit: int = 25) -> tuple[list[RawEntity], list[RawTitle], list[SourceReport]]:
    """Fetch HuggingFace Trending Spaces (popular interactive AI apps & developer demos)."""
    try:
        items = _http_get_json(
            f"https://huggingface.co/api/spaces?sort=trendingScore&direction=-1&limit={max(1, limit)}",
            timeout=12,
            browser_ua=False,
        )
        if not isinstance(items, list):
            return [], [], [SourceReport("hf_trending_spaces", False, 0, "unexpected payload")]
    except Exception as exc:
        return [], [], [SourceReport("hf_trending_spaces", False, 0, str(exc))]
    titles: list[RawTitle] = []
    for i, it in enumerate(items[:limit]):
        if not isinstance(it, dict):
            continue
        space_id = str(it.get("id") or "").strip()
        if not space_id:
            continue
        card = it.get("cardData") if isinstance(it.get("cardData"), dict) else {}
        space_title = str(card.get("title") or "").strip()
        line = f"{space_id}: {space_title}" if space_title and space_title.lower() not in space_id.lower() else space_id
        titles.append(RawTitle(title=" ".join(line.split())[:160], source="hf_trending_spaces", rank=i + 1))
    return [], titles, [SourceReport("hf_trending_spaces", len(titles) > 0, len(titles))]


def fetch_crates_recent_popular(limit: int = 30) -> tuple[list[RawEntity], list[RawTitle], list[SourceReport]]:
    """Fetch popular Rust/systems crates from crates.io public API (uses BOT_UA per crawler policy)."""
    try:
        data = _http_get_json(
            f"https://crates.io/api/v1/crates?sort=recent-downloads&per_page={max(1, limit)}",
            timeout=12,
            browser_ua=False,
        )
        crates = data.get("crates") if isinstance(data, dict) else None
        if not isinstance(crates, list):
            return [], [], [SourceReport("crates_trending", False, 0, "unexpected payload")]
    except Exception as exc:
        return [], [], [SourceReport("crates_trending", False, 0, str(exc))]
    titles: list[RawTitle] = []
    for i, it in enumerate(crates[:limit]):
        if not isinstance(it, dict):
            continue
        name = str(it.get("name") or "").strip()
        if not name:
            continue
        desc = " ".join(str(it.get("description") or "").split())
        line = f"{name}: {desc}" if desc else name
        titles.append(RawTitle(title=line[:160], source="crates_trending", rank=i + 1))
    return [], titles, [SourceReport("crates_trending", len(titles) > 0, len(titles))]


def fetch_hupu_hot() -> tuple[list[RawEntity], list[RawTitle], list[SourceReport]]:
    """Fetch Hupu BxJ hot topic titles (sports, esports, gadgets, and mainland internet slang)."""
    try:
        raw = _http_get("https://bbs.hupu.com/all-gambia", timeout=10).decode("utf-8", errors="replace")
    except Exception as exc:
        return [], [], [SourceReport("hupu_hot", False, 0, str(exc))]
    raw_titles = re.findall(r'class="t-title"[^>]*>(.*?)<', raw)
    titles = [
        RawTitle(title=html.unescape(t).strip(), source="hupu_hot", rank=i + 1)
        for i, t in enumerate(raw_titles[:50])
        if html.unescape(t).strip()
    ]
    return [], titles, [SourceReport("hupu_hot", len(titles) > 0, len(titles))]


def fetch_wiki_top_titles(project: str, src: str, days: int = 2, min_views: int = 80000) -> tuple[list[RawEntity], list[RawTitle], list[SourceReport]]:
    """Fetch non-Chinese Wikipedia top-viewed topics so global/JP spikes feed established Chinese names."""
    today = dt.datetime.now(dt.timezone.utc).date()
    seen: set[str] = set()
    titles: list[RawTitle] = []
    ok_days = 0
    urls = [
        (
            "https://wikimedia.org/api/rest_v1/metrics/pageviews/top/"
            f"{project}/all-access/{d.year:04d}/{d.month:02d}/{d.day:02d}"
        )
        for offset in range(1, max(2, days + 1))
        for d in (today - dt.timedelta(days=offset),)
    ]
    for data, exc in _fetch_json_parallel(urls, timeout=10):
        if exc is not None:
            continue
        try:
            articles = (data.get("items") or [{}])[0].get("articles") or []
            ok_days += 1
        except Exception:
            continue
        for art in articles[:120]:
            name = str(art.get("article") or "").replace("_", " ").strip()
            if not name or ":" in name or name in ("Main Page", "Search", "メインページ") or name in seen:
                continue
            if int(art.get("views") or 0) < min_views:
                continue
            seen.add(name)
            titles.append(RawTitle(title=name, source=src, rank=len(titles) + 1))
            if len(titles) >= 80:
                break
        if len(titles) >= 80:
            break
    return [], titles, [SourceReport(src, ok_days > 0, len(titles))]


def fetch_enwiki_top(days: int = 2) -> tuple[list[RawEntity], list[RawTitle], list[SourceReport]]:
    return fetch_wiki_top_titles("en.wikipedia", "enwiki_top", days=days, min_views=80000)


def fetch_jawiki_top(days: int = 2) -> tuple[list[RawEntity], list[RawTitle], list[SourceReport]]:
    return fetch_wiki_top_titles("ja.wikipedia", "jawiki_top", days=days, min_views=20000)


def fetch_thepaper_hot() -> tuple[list[RawEntity], list[RawTitle], list[SourceReport]]:
    try:
        data = _http_get_json("https://cache.thepaper.cn/contentapi/wwwIndex/rightSidebar", timeout=10)
        items = (data.get("data") or {}).get("hotNews") or []
    except Exception as exc:
        return [], [], [SourceReport("thepaper_hot", False, 0, str(exc))]
    titles = [
        RawTitle(title=str(it.get("name") or "").strip(), source="thepaper_hot", rank=i + 1)
        for i, it in enumerate(items)
        if str(it.get("name") or "").strip()
    ]
    return [], titles, [SourceReport("thepaper_hot", True, len(titles))]


def fetch_bilibili_hot() -> tuple[list[RawEntity], list[RawTitle], list[SourceReport]]:
    try:
        data = _http_get_json(
            "https://s.search.bilibili.com/main/hotword",
            timeout=10,
            headers={"Referer": "https://www.bilibili.com/"},
        )
        items = data.get("list") or []
    except Exception as exc:
        return [], [], [SourceReport("bilibili_hot", False, 0, str(exc))]
    titles = [
        RawTitle(title=str(it.get("show_name") or it.get("keyword") or "").strip(), source="bilibili_hot", rank=i + 1)
        for i, it in enumerate(items)
        if str(it.get("show_name") or it.get("keyword") or "").strip()
    ]
    return [], titles, [SourceReport("bilibili_hot", True, len(titles))]


def fetch_bilibili_popular(page: int = 1) -> tuple[list[RawEntity], list[RawTitle], list[SourceReport]]:
    src = f"bilibili_pop_p{page}"
    try:
        data = _http_get_json(
            f"https://api.bilibili.com/x/web-interface/popular?ps=50&pn={page}",
            timeout=10,
            headers={"Referer": "https://www.bilibili.com/"},
        )
        items = (data.get("data") or {}).get("list") or []
    except Exception as exc:
        return [], [], [SourceReport(src, False, 0, str(exc))]
    titles = [
        RawTitle(title=str(it.get("title") or "").strip(), source=src, rank=(page - 1) * 50 + i + 1)
        for i, it in enumerate(items)
        if str(it.get("title") or "").strip()
    ]
    return [], titles, [SourceReport(src, True, len(titles))]


def fetch_toutiao_hot() -> tuple[list[RawEntity], list[RawTitle], list[SourceReport]]:
    try:
        data = _http_get_json("https://www.toutiao.com/hot-event/hot-board/?origin=toutiao_pc", timeout=10)
        items = data.get("data") or []
    except Exception as exc:
        return [], [], [SourceReport("toutiao_hot", False, 0, str(exc))]
    titles = [
        RawTitle(title=str(it.get("Title") or "").strip(), source="toutiao_hot", rank=i + 1)
        for i, it in enumerate(items)
        if str(it.get("Title") or "").strip()
    ]
    return [], titles, [SourceReport("toutiao_hot", True, len(titles))]


def fetch_weibo_hot() -> tuple[list[RawEntity], list[RawTitle], list[SourceReport]]:
    try:
        data = _http_get_json(
            "https://weibo.com/ajax/side/hotSearch",
            timeout=10,
            headers={"Referer": "https://weibo.com/"},
        )
        items = (data.get("data") or {}).get("realtime") or []
    except Exception as exc:
        return [], [], [SourceReport("weibo_hot", False, 0, str(exc))]
    titles: list[RawTitle] = []
    for i, it in enumerate(items):
        if it.get("is_ad"):
            continue
        t = str(it.get("word") or it.get("note") or "").strip()
        if t:
            titles.append(RawTitle(title=t, source="weibo_hot", rank=i + 1))
    return [], titles, [SourceReport("weibo_hot", True, len(titles))]


def fetch_douyin_hot() -> tuple[list[RawEntity], list[RawTitle], list[SourceReport]]:
    try:
        data = _http_get_json("https://www.iesdouyin.com/web/api/v2/hotsearch/billboard/word/", timeout=10)
        items = data.get("word_list") or []
    except Exception as exc:
        return [], [], [SourceReport("douyin_hot", False, 0, str(exc))]
    titles = [
        RawTitle(title=str(it.get("word") or "").strip(), source="douyin_hot", rank=i + 1)
        for i, it in enumerate(items)
        if str(it.get("word") or "").strip()
    ]
    return [], titles, [SourceReport("douyin_hot", True, len(titles))]


def fetch_tieba_hot() -> tuple[list[RawEntity], list[RawTitle], list[SourceReport]]:
    try:
        data = _http_get_json("https://tieba.baidu.com/hottopic/browse/topicList", timeout=10)
        items = ((data.get("data") or {}).get("bang_topic") or {}).get("topic_list") or []
    except Exception as exc:
        return [], [], [SourceReport("tieba_hot", False, 0, str(exc))]
    titles = [
        RawTitle(title=str(it.get("topic_name") or "").strip(), source="tieba_hot", rank=i + 1)
        for i, it in enumerate(items)
        if str(it.get("topic_name") or "").strip()
    ]
    return [], titles, [SourceReport("tieba_hot", True, len(titles))]


def fetch_single_rss(src: str, url: str) -> tuple[list[RawEntity], list[RawTitle], list[SourceReport]]:
    try:
        raw = _http_get(url, timeout=14)
        cleaned = re.sub(rb"[\x00-\x08\x0b\x0c\x0e-\x1f]", b"", raw)
        cleaned = re.sub(rb"&(?!(?:amp|lt|gt|quot|apos|#\d+|#x[0-9a-fA-F]+);)", b"&amp;", cleaned)
        found: list[str] = []
        try:
            root = ET.fromstring(cleaned)
            for item in root.findall(".//item"):
                t_el = item.find("title")
                if t_el is not None and t_el.text:
                    found.append(html.unescape(t_el.text).strip())
            if not found:
                for entry in root.findall(".//{http://www.w3.org/2005/Atom}entry"):
                    t_el = entry.find("{http://www.w3.org/2005/Atom}title")
                    if t_el is not None and t_el.text:
                        found.append(html.unescape(t_el.text).strip())
            if not found:
                for item in root.findall(".//{http://purl.org/rss/1.0/}item"):
                    t_el = item.find("{http://purl.org/rss/1.0/}title")
                    if t_el is not None and t_el.text:
                        found.append(html.unescape(t_el.text).strip())
        except ET.ParseError:
            # Fallback for non-strict XML feeds (e.g. 36Kr / DeepMind with unescaped HTML inside description)
            text = cleaned.decode("utf-8", errors="replace")
            for m in re.finditer(r"<item\b[^>]*>.*?<title[^>]*>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</title>", text, re.S):
                t = html.unescape(m.group(1)).strip()
                if t:
                    found.append(t)
        titles = [RawTitle(title=t, source=src, rank=i + 1) for i, t in enumerate(found[:50]) if t]
        return [], titles, [SourceReport(src, True, len(titles))]
    except Exception as exc:
        return [], [], [SourceReport(src, False, 0, str(exc))]


def fetch_all_sources(
    wiki_days: int = 5,
    max_workers: int = 16,
    wiki_months: int = 1,
    bilibili_weekly_limit: int = 4,
) -> FetchBundle:
    """Concurrently run all high-signal clean-room fetchers and return a unified FetchBundle."""
    bundle = FetchBundle(fetched_at=dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))

    jobs: list[Callable[[], tuple[list[RawEntity], list[RawTitle], list[SourceReport]]]] = [
        lambda: fetch_zhwiki_top(days=wiki_days, min_views=15000),
        fetch_steam_cn,
        fetch_bgm_calendar,
        lambda: fetch_apple_cn_chart(
            "apple_cn_apps",
            "https://rss.applemarketingtools.com/api/v2/cn/apps/top-free/50/apps.json",
            "app",
            split_dash=True,
        ),
        lambda: fetch_itunes_cn_chart(
            "itunes_cn_free_games",
            "https://itunes.apple.com/cn/rss/topfreeapplications/limit=50/genre=6014/json",
            "game",
            limit=30,
        ),
        lambda: fetch_apple_cn_chart(
            "apple_cn_music",
            "https://rss.applemarketingtools.com/api/v2/cn/music/most-played/100/songs.json",
            "music",
            split_dash=False,
            include_artists=True,
        ),
        lambda: fetch_baidu_entity_tab("phrase"),
        lambda: fetch_baidu_entity_tab("movie"),
        lambda: fetch_baidu_entity_tab("teleplay"),
        lambda: fetch_baidu_entity_tab("car"),
        lambda: fetch_baidu_title_tab("realtime"),
        lambda: fetch_baidu_title_tab("finance"),
        lambda: fetch_baidu_title_tab("livelihood"),
        fetch_bilibili_hot,
        lambda: fetch_bilibili_weekly_list(limit=bilibili_weekly_limit),
        lambda: fetch_bilibili_popular(1),
        lambda: fetch_bilibili_popular(2),
        fetch_toutiao_hot,
        fetch_weibo_hot,
        fetch_douyin_hot,
        fetch_tieba_hot,
        fetch_thepaper_hot,
        fetch_zhihu_hot,
        fetch_qq_news_hot,
        fetch_hupu_hot,
        lambda: fetch_github_trending(""),
        lambda: fetch_github_trending("zh"),
        fetch_github_recent_stars,
        lambda: fetch_hackernews_top(30),
        lambda: fetch_hackernews_show(30),
        lambda: fetch_hf_daily_papers(30),
        lambda: fetch_hf_trending_models(30),
        lambda: fetch_hf_trending_spaces(25),
        lambda: fetch_crates_recent_popular(30),
        lambda: fetch_enwiki_top(days=min(wiki_days, 2)),
        lambda: fetch_jawiki_top(days=min(wiki_days, 2)),
    ]
    if wiki_months > 0:
        jobs.append(lambda: fetch_zhwiki_monthly(months=wiki_months, min_views=80000))
    for src_name, rid in BILIBILI_RANKINGS:
        jobs.append(lambda s=src_name, r=rid: fetch_bilibili_ranking(s, r))
    for src_name, kind, tag, sort in DOUBAN_TAGS:
        jobs.append(lambda s=src_name, k=kind, t=tag, so=sort: fetch_douban_tag(s, k, t, so))
    for src_name, url in RSS_FEEDS:
        jobs.append(lambda s=src_name, u=url: fetch_single_rss(s, u))

    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = [pool.submit(fn) for fn in jobs]
        for fut in futures:
            e, t, rs = fut.result()
            bundle.entities.extend(e)
            bundle.titles.extend(t)
            bundle.reports.extend(rs)

    return bundle


if __name__ == "__main__":
    import time

    t0 = time.time()
    b = fetch_all_sources(wiki_days=10)
    print(f"Fetched in {time.time() - t0:.1f}s")
    for rep in b.reports:
        status = "OK  " if rep.ok else "FAIL"
        extra = f" ({rep.error[:70]})" if rep.error else ""
        print(f"[{status}] {rep.source:18s} count={rep.count:4d}{extra}")
    print(f"\nTotal structured entities: {len(b.entities)}, total titles: {len(b.titles)}")
    sys.exit(0)
