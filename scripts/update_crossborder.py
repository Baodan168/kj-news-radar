#!/usr/bin/env python3
"""跨境电商新闻聚合 — 从多个跨境信息源采集、去重、打分，生成24小时更新快照。"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import json
import os
import random
import re
import subprocess
import time
import uuid
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup
from dateutil import parser as dtparser
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

try:
    from scripts.cross_relevance import add_cross_relevance_fields, score_cross_relevance, detect_market_sites, pick_verdict
except ModuleNotFoundError:
    from cross_relevance import add_cross_relevance_fields, score_cross_relevance, detect_market_sites, pick_verdict

try:
    from scripts.source_registry import (builtin_sources, source_tier,
                                         sources_payload,
                                         CN_HOLIDAY_SENSITIVE_IDS,
                                         in_cn_supply_gap)
except ModuleNotFoundError:
    from source_registry import (builtin_sources, source_tier,
                                 sources_payload,
                                 CN_HOLIDAY_SENSITIVE_IDS,
                                 in_cn_supply_gap)

try:
    from scripts.stories_merger import merge_stories
except ModuleNotFoundError:
    from stories_merger import merge_stories

try:
    import feedparser
except ModuleNotFoundError:
    feedparser = None

UTC = timezone.utc
BJ_TZ = ZoneInfo("Asia/Shanghai")
BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
# JINA_PREFIX no longer used — direct HTML parsing preferred
BROWSERACT_BROWSER_ID = "chrome_local_103642719185797272"

# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------

def utc_now() -> datetime:
    return datetime.now(tz=UTC)


def iso(dt: datetime | None) -> str | None:
    if not dt:
        return None
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def parse_iso(dt_str: str | None) -> datetime | None:
    if not dt_str:
        return None
    try:
        dt = dtparser.parse(dt_str)
    except Exception:
        return None
    if not dt.tzinfo:
        dt = dt.replace(tzinfo=UTC)
    dt = dt.astimezone(UTC)
    # 防御：源RSS pubDate格式异常（如 ennews "39, 24 Sep 2026 17:34:00"
    # 被dateutil把"39"解析为年份→2039）。未来时间戳会让24h窗口过滤失效，
    # archive历史条目每天全量复活。
    # 重建策略：日期部分正则提取（日 月 年），时分秒保留首次解析结果——
    # 2026-09-27修复：旧逻辑重解析只给"日 月 年"丢失时分秒，
    # 晚间发布文章被归到00:00，最多提前老化24h，导致24h窗口漏采。
    if dt.year > utc_now().year:
        m = re.search(r"\b(\d{1,2})\s+([A-Za-z]{3,9})\s+(\d{4})\b", dt_str)
        if m:
            try:
                rebuilt = f"{m.group(1)} {m.group(2)} {m.group(3)} {dt.hour:02d}:{dt.minute:02d}:{dt.second:02d}"
                dt2 = dtparser.parse(rebuilt)
                if not dt2.tzinfo:
                    dt2 = dt2.replace(tzinfo=UTC)
                dt2 = dt2.astimezone(UTC)
                if dt2.year <= utc_now().year:
                    return dt2
            except Exception:
                pass
        return None
    return dt


def normalize_url(raw_url: str) -> str:
    try:
        parsed = urlparse(raw_url.strip())
        if not parsed.scheme:
            return raw_url.strip()
        query = []
        for k, v in parse_qsl(parsed.query, keep_blank_values=True):
            lk = k.lower()
            if lk.startswith("utm_") or lk in {"ref", "spm", "fbclid", "gclid"}:
                continue
            query.append((k, v))
        parsed = parsed._replace(
            scheme=parsed.scheme.lower(),
            netloc=parsed.netloc.lower(),
            fragment="",
            query=urlencode(query, doseq=True),
        )
        return urlunparse(parsed).rstrip("/")
    except Exception:
        return raw_url.strip()


def host_of_url(raw_url: str) -> str:
    try:
        return urlparse(raw_url).netloc.lower()
    except Exception:
        return ""


def first_non_empty(*values: Any) -> str:
    for v in values:
        if v is None:
            continue
        s = str(v).strip()
        if s:
            return s
    return ""


def has_cjk(text: str) -> bool:
    return bool(re.search(r"[\u4e00-\u9fff]", text or ""))


def maybe_fix_mojibake(text: str) -> str:
    """Fix double-encoded UTF-8 (UTF-8 bytes misread as Latin-1 then re-encoded)."""
    s = (text or "").strip()
    if not s or not any(ord(c) > 127 for c in s):
        return s
    for enc in ("latin1", "cp1252"):
        try:
            fixed = s.encode(enc).decode("utf-8")
            if fixed != s and has_cjk(fixed):
                return fixed
        except Exception:
            continue
    return s


def parse_html(resp: requests.Response) -> BeautifulSoup:
    """按响应字节的真实编码解析HTML，避免中文乱码。

    某些站点（如 cifnews 雨果跨境）响应头不带 charset，requests 默认按
    ISO-8859-1 解码 resp.text，导致中文标题乱码（UTF-8 被双读），
    进而影响打分关键词匹配。用 resp.content + apparent_encoding 修复。
    """
    encoding = resp.apparent_encoding or "utf-8"
    try:
        return BeautifulSoup(resp.content, "html.parser", from_encoding=encoding)
    except Exception:
        return BeautifulSoup(resp.text, "html.parser")


def make_item_id(site_id: str, source: str, title: str, url: str) -> str:
    key = "||".join([
        site_id.strip().lower(),
        source.strip().lower(),
        title.strip().lower(),
        normalize_url(url),
    ])
    return hashlib.sha1(key.encode("utf-8")).hexdigest()


def event_time(record: dict[str, Any]) -> datetime | None:
    """事件时间（用于24h窗口过滤）。

    2026-09-27 优化（借鉴 aihot timeline 口径）：
    - published_at 存在 → 直接用发布时间
    - published_at 缺失 → 用 first_seen_at（收录时间）
    防御慢推源（官方博客等）旧文回填冒充新信号：first_seen_at 只做
    兜底，有发布时间的条目始终按发布时间归位。
    """
    return (
        parse_iso(record.get("published_at"))
        or parse_iso(record.get("first_seen_at"))
    )


def display_time(record: dict[str, Any]) -> datetime | None:
    """展示时间线口径（借鉴 aihot by=timeline 设计）。

    规则：
    - 原文发布后 72h 内被收录 → 按收录时间（first_seen_at）算"今天"，
      慢推源（官方博客 2 天前发文今天才抓到）仍出现在 24h 窗口
    - 超过 72h 才收录的历史回填 → 归位到原文发布日，不冒充最近
    - 无发布时间 → 只能用收录时间
    """
    pub = parse_iso(record.get("published_at"))
    seen = parse_iso(record.get("first_seen_at"))
    if pub is None:
        return seen
    if seen is None:
        return pub
    if (seen - pub) <= timedelta(hours=72):
        return seen
    return pub


def create_session() -> requests.Session:
    s = requests.Session()
    s.headers.update({"User-Agent": BROWSER_UA})
    retries = Retry(total=1, backoff_factor=0.3, status_forcelist=[502, 503, 504])
    adapter = HTTPAdapter(max_retries=retries, pool_connections=10, pool_maxsize=10)
    s.mount("https://", adapter)
    s.mount("http://", adapter)
    return s


# ---------------------------------------------------------------------------
# RawItem 数据类
# ---------------------------------------------------------------------------

@dataclass
class RawItem:
    site_id: str
    site_name: str
    source: str
    title: str
    url: str
    published_at: datetime | None
    meta: dict[str, Any]


# ---------------------------------------------------------------------------
# BrowserAct 通用采集器（用于 JS 渲染的中文站点）
# ---------------------------------------------------------------------------

def fetch_via_browseract(
    url: str,
    site_id: str,
    site_name: str,
    source_label: str,
    url_pattern: str,
    base_url: str,
    max_items: int = 40,
    url_regex: str | None = None,
) -> list[RawItem]:
    """Fetch articles from a JS-rendered page using BrowserAct CLI.

    `url_pattern` 是子串粗筛（在浏览器内 JS 执行，性能好）；
    `url_regex` 是可选的正则精筛（在 Python 侧执行），用于排除同域导航链接。
    例：gs.amazon.cn 的 /policy /fba /service 也含 "amazon.cn" 子串，
    必须用 url_regex 精筛 /news/news- 才能只有真公告。

    Falls back to empty list if BrowserAct is unavailable or fails.
    """
    session_name = f"fetch-{uuid.uuid4().hex[:8]}"
    items: list[RawItem] = []
    _regex = re.compile(url_regex) if url_regex else None

    # Build JS extraction script
    js_extract = (
        "(function() {"
        "var links = document.querySelectorAll('a[href]');"
        "var results = [];"
        "var seen = {};"
        "for (var i = 0; i < links.length; i++) {"
        "  var a = links[i];"
        "  var href = a.href || '';"
        "  var title = (a.textContent || '').trim().replace(/\\s+/g, ' ');"
        "  if (title.length < 8) continue;"
        "  if (!href.startsWith('http')) continue;"
        f"  if (href.indexOf('{url_pattern}') === -1) continue;"
        "  var key = title + '||' + href;"
        "  if (seen[key]) continue;"
        "  seen[key] = true;"
        "  results.push({title: title, url: href});"
        f"  if (results.length >= {max_items}) break;"
        "}"
        "return JSON.stringify(results);"
        "})();"
    )
    js_path = f"/tmp/ba_extract_{session_name}.js"

    try:
        # Step 1: Open browser and navigate
        subprocess.run(
            ["browser-act", "--session", session_name, "browser", "open",
             BROWSERACT_BROWSER_ID, url],
            capture_output=True, encoding="utf-8", errors="replace", timeout=25,
        )
        # Step 2: Wait for page load
        time.sleep(3)

        # Step 3: Run JS extraction via stdin
        result = subprocess.run(
            ["browser-act", "--session", session_name, "eval", "--stdin"],
            input=js_extract,
            capture_output=True, encoding="utf-8", errors="replace", timeout=25,
        )

        if result.returncode == 0 and result.stdout.strip():
            raw = result.stdout.strip()
            # Try to parse JSON from output (may have leading/trailing text)
            json_start = raw.find("[")
            json_end = raw.rfind("]")
            if json_start >= 0 and json_end > json_start:
                parsed = json.loads(raw[json_start:json_end + 1])
                for entry in parsed:
                    title = maybe_fix_mojibake(str(entry.get("title", "")).strip())
                    link = str(entry.get("url", "")).strip()
                    if _regex and not _regex.search(link):
                        continue
                    if title and link:
                        items.append(RawItem(
                            site_id=site_id, site_name=site_name,
                            source=source_label, title=title,
                            url=normalize_url(link),
                            published_at=None, meta={},
                        ))
    except subprocess.TimeoutExpired:
        print(f"  [WARN] BrowserAct timeout for {site_name}")
    except Exception as e:
        print(f"  [WARN] BrowserAct failed for {site_name}: {e}")
    finally:
        # Cleanup session
        try:
            subprocess.run(
                ["browser-act", "session", "close", session_name],
                capture_output=True, text=True, timeout=10,
            )
        except Exception:
            pass
        try:
            Path(js_path).unlink(missing_ok=True)
        except Exception:
            pass

    return items


def dedupe_by_path(items: list[RawItem]) -> list[RawItem]:
    """按 URL 路径去重，同一路径保留最短标题。

    列表页常见问题：同一文章的标题链接和正文摘要链接指向同一 URL，
    摘要文本也是 <a> 内容 → 采集到重复条目。
    真实标题通常比摘要短，故保留最短的那个。
    """
    best: dict[str, RawItem] = {}
    order: list[str] = []
    for it in items:
        parsed = urlparse(it.url)
        key = f"{parsed.netloc}{parsed.path}"
        cur = best.get(key)
        if cur is None:
            best[key] = it
            order.append(key)
        elif len(it.title) < len(cur.title):
            best[key] = it
    return [best[k] for k in order]


def fetch_html_links(
    session: requests.Session,
    url: str,
    site_id: str,
    site_name: str,
    source_label: str,
    url_patterns: tuple[str, ...],
    base_url: str,
    min_title_len: int = 10,
    max_items: int = 30,
    exclude_title_re: str = "",
    dedupe_by_path: bool = True,
    timeout: int = 20,
) -> list[RawItem]:
    """通用 HTML 链接抽取 fallback（本地无 Chrome/BrowserAct 不可用时使用）。

    用于 JS 渲染站点的兜底采集：这些站点的列表页服务端已渲染部分内容，
    直接 requests + BeautifulSoup 即可拿到文章链接。

    Args:
        url_patterns: href 必须包含其中任一子串才算文章链接
        exclude_title_re: 标题匹配此正则则跳过（如脏导航项、含日期的旧条目）
        dedupe_by_path: 按 href 路径去重（列表页常有"回复"等多个锚点指向同帖）
    """
    items: list[RawItem] = []
    exclude_re = re.compile(exclude_title_re) if exclude_title_re else None
    seen_paths: set[str] = set()
    try:
        resp = session.get(url, timeout=timeout)
        resp.raise_for_status()
        soup = parse_html(resp)
        for a in soup.find_all("a", href=True):
            title = maybe_fix_mojibake(a.get_text(strip=True))
            href = a["href"].strip()
            if len(title) < min_title_len:
                continue
            if not any(p in href for p in url_patterns):
                continue
            if exclude_re and exclude_re.search(title):
                continue
            if not href.startswith("http"):
                href = urljoin(base_url, href)
            # 按路径去重（去掉锚点/查询串）
            parsed = urlparse(href)
            path_key = f"{parsed.netloc}{parsed.path}"
            if dedupe_by_path and path_key in seen_paths:
                continue
            seen_paths.add(path_key)
            items.append(RawItem(
                site_id=site_id, site_name=site_name, source=source_label,
                title=title, url=normalize_url(href),
                published_at=None, meta={},
            ))
            if len(items) >= max_items:
                break
    except Exception as e:
        print(f"  [WARN] {site_name} HTML fallback failed: {e}")
    return items



def _translate_via_deepl(title: str) -> str:
    """DeepL 免费版翻译（v3 D2：50 万字/月额度，标题级用量 <15%）。

    API key 走环境变量 DEEPL_API_KEY，不进仓库。无 key 或调用失败
    返回空串，由调用方回退 MyMemory。
    """
    key = os.environ.get("DEEPL_API_KEY", "")
    if not key:
        return ""
    # 免费版 key 以 :fx 结尾 → api-free 主机；付费 key → api 主机（endpoint 结构相同）
    deepl_host = "api-free.deepl.com" if key.endswith(":fx") else "api.deepl.com"
    try:
        resp = requests.post(
            f"https://{deepl_host}/v2/translate",
            headers={"Authorization": f"DeepL-Auth-Key {key}"},
            json={"text": [title[:500]], "target_lang": "ZH"},
            timeout=8,
        )
        if resp.status_code != 200:
            return ""
        translated = (resp.json().get("translations") or [{}])[0].get("text", "")
        if translated and translated != title and has_cjk(translated):
            return translated
    except Exception:
        pass
    return ""


def _translate_batch_deepl(titles: list[str]) -> dict[str, str]:
    """DeepL 批量翻译（v3.1：单次请求最多 50 条 text）。

    逐条请求会撞免费档速率限制——实测 60 条连续请求尾部 429、
    回退 MyMemory（2-4s/条 + 1s 强制 sleep）是 enrich 段 ~200s 的
    真正大头。批量后 300 条 ≈ 8 次请求。返回 {原文: 译文}，
    部分批次失败时只返回成功部分，剩余交给逐条回退路径。
    """
    key = os.environ.get("DEEPL_API_KEY", "")
    if not key or not titles:
        return {}
    deepl_host = "api-free.deepl.com" if key.endswith(":fx") else "api.deepl.com"
    out: dict[str, str] = {}
    try:
        for i in range(0, len(titles), 40):
            chunk = titles[i:i + 40]
            resp = requests.post(
                f"https://{deepl_host}/v2/translate",
                headers={"Authorization": f"DeepL-Auth-Key {key}"},
                json={"text": [t[:500] for t in chunk], "target_lang": "ZH"},
                timeout=20,
            )
            if resp.status_code != 200:
                print(f"  [WARN] DeepL batch {i//40} HTTP {resp.status_code}, 剩余走逐条回退")
                break
            translations = resp.json().get("translations") or []
            if len(translations) != len(chunk):
                break
            for t, tr in zip(chunk, translations):
                zh = (tr.get("text") or "").strip()
                if zh and zh != t and has_cjk(zh):
                    out[t] = zh
    except Exception as e:
        print(f"  [WARN] DeepL batch failed: {e}")
    return out


def _translate_via_mymemory(title: str) -> str:
    """MyMemory 免费接口翻译（DeepL 的故障回退路径）。"""
    try:
        from urllib.parse import quote
        encoded = quote(title[:500])
        api_url = f"https://api.mymemory.translated.net/get?q={encoded}&langpair=en|zh"
        resp = requests.get(api_url, timeout=8, headers={"User-Agent": BROWSER_UA})
        if resp.status_code == 200:
            data = resp.json()
            translated = data.get("responseData", {}).get("translatedText", "")
            if translated and translated != title and has_cjk(translated):
                time.sleep(1)  # Rate limit
                return translated
    except Exception:
        pass
    return ""


def translate_title(title: str, title_cache: dict[str, str]) -> str:
    """英文标题 → 中文（DeepL 优先，MyMemory 回退；命中缓存零请求）。

    - Skips if title already contains CJK characters
    - Uses cache to avoid duplicate API calls
    - Returns translated title or empty string if translation fails
    """
    if not title or has_cjk(title):
        return ""
    if title in title_cache:
        return title_cache[title]
    translated = _translate_via_deepl(title) or _translate_via_mymemory(title)
    if translated:
        title_cache[title] = translated
    return translated


# ---------------------------------------------------------------------------
# RSS/Atom 通用解析
# ---------------------------------------------------------------------------

def parse_feed_entries(feed_xml: bytes) -> list[dict[str, Any]]:
    """解析 RSS/Atom XML 条目。

    2026-09-14 新增 feedparser fallback：ET.fromstring 是严格 XML 解析器，
    遇到源方未转义的裸字符（如 Amazon Ads RSS 的 em-dash "—"）会整体抛异常
    → 该源全部条目被丢弃，症状表现为"curl 能拿到内容但脚本解析 0 条"。
    feedparser 容错解析可读取这类 feed。
    """
    out = _parse_feed_et(feed_xml)
    if out:
        return out
    # ET 严格解析失败或 0 条 → 尝试 feedparser 容错解析
    if feedparser is not None:
        try:
            parsed = feedparser.parse(feed_xml)
            for entry in parsed.entries or []:
                title = str(entry.get("title") or "").strip()
                link = str(entry.get("link") or "").strip()
                if not title or not link:
                    continue
                published = (
                    entry.get("published") or entry.get("updated")
                    or entry.get("pubDate") or ""
                )
                desc = str(entry.get("summary") or entry.get("description") or "").strip()
                out.append({"title": title, "link": link,
                            "published": published, "desc": desc})
        except Exception:
            pass
    return out


def _parse_feed_et(feed_xml: bytes) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    try:
        root = ET.fromstring(feed_xml)
    except Exception:
        return out
    for tag in (".//item", ".//{*}item", ".//entry", ".//{*}entry"):
        for node in root.findall(tag):
            title = (node.findtext("title") or node.findtext("{*}title") or "").strip()
            link = ""
            link_node = node.find("link")
            if link_node is None:
                link_node = node.find("{*}link")
            if link_node is not None:
                link = (link_node.get("href") or link_node.text or "").strip()
            if not link:
                link = (node.findtext("{*}link") or node.findtext("link") or "").strip()
            published = (
                node.findtext("pubDate") or node.findtext("{*}pubDate")
                or node.findtext("published") or node.findtext("{*}published")
                or node.findtext("updated") or node.findtext("{*}updated")
            )
            desc = (node.findtext("description") or node.findtext("{*}summary") or "").strip()
            if title and link:
                key = (title, link)
                if key in seen:
                    continue
                seen.add(key)
                out.append({"title": title, "link": link, "published": published, "desc": desc})
    return out


def fetch_rss(session: requests.Session, url: str, site_id: str, site_name: str,
              source_label: str, max_age_hours: int = 48) -> list[RawItem]:
    """通用 RSS 抓取器。"""
    items: list[RawItem] = []
    try:
        resp = session.get(url, timeout=12)
        resp.raise_for_status()
        entries = parse_feed_entries(resp.content)
        if not entries:
            print(f"  [WARN] RSS parsed 0 entries for {site_name} ({url}) — content may be blocked/non-XML (CDN/IP issue)")
        now = utc_now()
        cutoff = now - timedelta(hours=max_age_hours)
        for entry in entries[:50]:
            title = entry.get("title", "").strip()
            link = entry.get("link", "").strip()
            if not title or not link:
                continue
            pub = parse_iso(entry.get("published"))
            if pub and pub < cutoff:
                continue
            items.append(RawItem(
                site_id=site_id,
                site_name=site_name,
                source=source_label,
                title=title,
                url=normalize_url(link),
                published_at=pub,
                meta={"desc": entry.get("desc", "")[:200]},
            ))
    except Exception as e:
        print(f"  [WARN] RSS fetch failed for {site_name} ({url}): {e}")
    return items


# ---------------------------------------------------------------------------
# 亚马逊官方源
# ---------------------------------------------------------------------------

def fetch_amazon_newsroom(session: requests.Session, now: datetime) -> list[RawItem]:
    """Amazon Newsroom — 官方新闻。

    2026-09-14 排查结论：该源**长期 0 条是正常的，不是 bug**。
    ① 更新频率低：实测最新条目距今 58-110h；
    ② 内容对企业无决策价值：返回的是 water conservation / communities /
       塑料包装 / 涨薪 等 CSR+企业新闻，正好命中 CSR_NOISE_KEYWORDS 被降权。
    48h 窗口已完整覆盖 24h 展示窗口（任何 24h 内发布的都能抓到），
    再放宽窗口只会把过期条目灌进 archive 而不可能上展示——故维持 48h。
    """
    return fetch_rss(session, "https://www.aboutamazon.com/news/feed",
                     "amazon_newsroom", "Amazon Newsroom", "Amazon官方")


def fetch_amalert(session: requests.Session, now: datetime) -> list[RawItem]:
    """Amalert UK — 亚马逊官方公告聚合器（amalert.co.uk）。

    2026-09-27 接入：监控 SP-API/Ads/SellerCentral/FBA/Newsroom 五个官方渠道，
    UK卖家视角。与 amazon_newsroom（企业CSR+企业新闻为主）互补——独有条目占 43/50，
    含 Seller Central 公告、FBA 政策、卖家工具动态。
    实测：标准 RSS（/feed.xml），直连可达，约 3 条/天，更新稳定。
    """
    return fetch_rss(session, "https://amalert.co.uk/feed.xml",
                     "amalert", "Amalert UK", "Amazon官方聚合",
                     max_age_hours=72)


def fetch_insideretail_au(session: requests.Session, now: datetime) -> list[RawItem]:
    """Inside Retail AU — 澳洲零售业头部媒体（2026-10-22 接入，多站点市场视图）。

    澳洲零售/电商一线报道（Bunnings/Woolworths/澳洲DTC品牌），是 AU 视图
    除全球通用内容外的主要本土信号来源。实测 RSS 直连可用，约 5-8 条/天。
    """
    return fetch_rss(session, "https://insideretail.com.au/feed",
                     "insideretail_au", "Inside Retail AU", "澳洲零售",
                     max_age_hours=48)


def fetch_internetretailing_au(session: requests.Session, now: datetime) -> list[RawItem]:
    """Internet Retailing AU — 澳洲电商专业媒体（2026-10-22 接入）。

    电商向（marketplace/物流/平台动态），与 Inside Retail 的实体零售向互补。
    实测 RSS 直连可用。
    """
    return fetch_rss(session, "https://internetretailing.com.au/feed",
                     "internetretailing_au", "Internet Retailing AU", "澳洲电商",
                     max_age_hours=48)


def fetch_jdn_fr(session: requests.Session, now: datetime) -> list[RawItem]:
    """Journal du Net retail — 法国电商/零售科技媒体（2026-10-22 接入）。

    偏数字化/marketplace/消费者科技视角，法语。
    """
    return fetch_rss(session, "https://www.journaldunet.com/retail/rss/",
                     "jdn_fr", "JDN Retail", "法国电商",
                     max_age_hours=48)


def fetch_ecommercemag_fr(session: requests.Session, now: datetime) -> list[RawItem]:
    """EcommerceMag FR — 法国电商专业媒体（2026-10-22 接入）。

    电商运营向（物流/平台/支付），与 LSA（零售大行业）和 JDN（科技）互补。
    """
    return fetch_rss(session, "https://www.ecommercemag.fr/feed",
                     "ecommercemag_fr", "EcommerceMag FR", "法国电商",
                     max_age_hours=48)


# ---------------------------------------------------------------------------
# 2026-10-23 多站点源扩充（第三批）：UK/EU/AU/US 本土源
# 全部实测 RSS 直连可用（CN 网络环境 curl 验证，2026-10-23）
# ---------------------------------------------------------------------------

def fetch_hmrc_uk(session: requests.Session, now: datetime) -> list[RawItem]:
    """HMRC (UK海关与税务署) — GOV.UK 官方 atom。

    VAT/关税/海关/贸易统计一手公告，UK 合规信号的官方源头。
    max_age_hours=72：官方发布频率不高，放宽窗口避免漏抓。
    """
    return fetch_rss(session, "https://www.gov.uk/government/organisations/hm-revenue-customs.atom",
                     "hmrc_uk", "HMRC 官方", "英国税务海关",
                     max_age_hours=72)


def fetch_amz123_policy(session: requests.Session, now: datetime) -> list[RawItem]:
    """AMZ123 平台政策频道（v3.2，2026-12-13）。

    /news/<uuid> 服务端渲染，与主源 /kx/ 快讯互补不重叠：政策通知
    密度高、行动性强（平台政策/合规/截止日类）。URL 精确正则排除
    频道自身导航（/news/category/...）。
    """
    items: list[RawItem] = []
    try:
        resp = session.get(
            "https://www.amz-123.com/news/category/platform-policy",
            timeout=15, headers={"User-Agent": BROWSER_UA})
        resp.raise_for_status()
        soup = parse_html(resp)
        pat = re.compile(r"^/news/[0-9a-f]{8}-[0-9a-f-]{26,}$")
        seen: set[str] = set()
        for a in soup.find_all("a", href=True):
            href = a.get("href") or ""
            if isinstance(href, list):
                href = href[0]
            href = str(href).split("#")[0]
            if not pat.match(href):
                continue
            title = re.sub(r"\s+", " ", a.get_text(" ", strip=True))
            if len(title) < 12 or title in seen:
                continue
            seen.add(title)
            items.append(RawItem(site_id="amz123_policy", site_name="AMZ123 政策",
                                 source="平台政策", title=title,
                                 url="https://www.amz-123.com" + href,
                                 published_at=None, meta={}))
        items = items[:25]
    except Exception as e:
        print(f"  [WARN] amz123_policy fetch failed: {e}")
    return items


def fetch_tamebay(session: requests.Session, now: datetime) -> list[RawItem]:
    """TameBay — UK 卖家圈老牌媒体（2026-10-23 接入）。

    eBay/Amazon UK 卖家视角的市场动态与政策解读。
    """
    return fetch_rss(session, "https://tamebay.com/feed",
                     "tamebay", "TameBay", "UK卖家资讯",
                     max_age_hours=48)


def fetch_t3n_de(session: requests.Session, now: datetime) -> list[RawItem]:
    """t3n.de 电商频道 — 德国头部数字商业媒体（v3.1 接入，补 DE 覆盖缺口）。

    34 源里此前无德国本土源；t3n 电商 tag RSS ~4 篇/周（德语，
    DeepL 译后进跨语言聚类）。max_age_hours=72：周更节奏
    （Pitfall 35/51：低频≠死源，放宽窗口避免漏抓）。
    """
    return fetch_rss(session, "https://t3n.de/tag/e-commerce/rss.xml",
                     "t3n_de", "t3n E-Commerce", "德国数字商业",
                     max_age_hours=72)


def fetch_baijing(session: requests.Session, now: datetime) -> list[RawItem]:
    """白鲸出海 — 出海行业头部中文媒体（v3.1 接入，AJAX 端点直连）。

    无原生 RSS；列表走 /index/ajax/get_article/ 返回 JSON。
    add_time 是"1 天前"类相对时间，解析为近似发布时间。
    只保留 is_original==1（白鲸编辑原创），剔除投稿/软文位
    （v3 精选池质量红线：广告软文一票否决，源头先挡）。
    """
    items: list[RawItem] = []
    try:
        resp = session.get(
            "https://www.baijing.cn/index/ajax/get_article/",
            timeout=12,
            headers={"User-Agent": BROWSER_UA,
                     "X-Requested-With": "XMLHttpRequest",
                     "Referer": "https://www.baijing.cn/article/"},
        )
        resp.raise_for_status()
        arts = ((resp.json().get("data") or {}).get("article_list")) or []
        now_dt = utc_now()
        for a in arts[:30]:
            title = str(a.get("title") or "").strip()
            if not title or not a.get("is_original"):
                continue
            url = f"https://www.baijing.cn/article/{a.get('id')}"
            m = re.search(r"(\d+)\s*(分钟|小时|天|周)前", str(a.get("add_time") or ""))
            published = None
            if m:
                n = int(m.group(1))
                unit_hours = {"分钟": 1 / 60, "小时": 1, "天": 24, "周": 168}.get(m.group(2), 24)
                published = now_dt - timedelta(hours=n * unit_hours)
            items.append(RawItem(site_id="baijing", site_name="白鲸出海",
                                 source="出海行业资讯", title=title, url=url,
                                 published_at=published, meta={}))
        items = dedupe_by_path(items)
    except Exception as e:
        print(f"  [WARN] baijing fetch failed: {e}")
    return items


# ---------------------------------------------------------------------------
# 2026-12-12 v3 源扩充：补"合规监管"与"官方一手"两个高价值缺口
# 全部经三轮探活实测（HTTP 200 + feedparser 解析出条目），未通过的一律不接入。
# ---------------------------------------------------------------------------

def fetch_about_amazon_uk(session: requests.Session, now: datetime) -> list[RawItem]:
    """Amazon UK 官方新闻室 — 英国站一手公告（2026-12-12 接入）。

    此前只有 Amazon Newsroom 全球站，英国站本地政策/服务变动缺少一手来源。
    """
    return fetch_rss(session, "https://www.aboutamazon.co.uk/news/rss",
                     "about_amazon_uk", "Amazon UK 新闻", "亚马逊英国官方",
                     max_age_hours=168)


def fetch_eu_taxud(session: requests.Session, now: datetime) -> list[RawItem]:
    """EU 关税与税务总司（TAXUD）— VAT/关税/海关一手公告。

    欧洲站卖家的税务合规源头。官方发布频率低，窗口放宽到 14 天避免漏抓。
    """
    return fetch_rss(session, "https://taxation-customs.ec.europa.eu/node/2/rss_en",
                     "eu_taxud", "EU 关税税务总司", "EU 海关税务",
                     max_age_hours=336)


def fetch_eu_single_market(session: requests.Session, now: datetime) -> list[RawItem]:
    """EU 单一市场总司 — GPSR/EPR/产品合规等法规动态。

    与 policy-seed.json 的人工政策日历互补：这里抓"法规变化过程"，
    日历记录"已确认的生效节点"。
    """
    return fetch_rss(session, "https://single-market-economy.ec.europa.eu/node/2/rss_en",
                     "eu_single_market", "EU 单一市场总司", "EU 法规",
                     max_age_hours=336)


def fetch_opss_uk(session: requests.Session, now: datetime) -> list[RawItem]:
    """UK 产品安全与标准局（OPSS）— 产品召回/安全公告。

    召回类信息直接对应"在售商品下架风险"，是 UK 卖家最高优先级的合规信号。
    """
    return fetch_rss(
        session,
        "https://www.gov.uk/government/organisations/office-for-product-safety-and-standards.atom",
        "opss_uk", "UK 产品安全局", "英国产品安全",
        max_age_hours=336)


def fetch_logisticsmanager_uk(session: requests.Session, now: datetime) -> list[RawItem]:
    """Logistics Manager UK — 英国物流/承运商/仓储运营媒体。"""
    return fetch_rss(session, "https://www.logisticsmanager.com/feed",
                     "logisticsmanager_uk", "Logistics Manager UK", "英国物流",
                     max_age_hours=72)


def fetch_emarketing_fr(session: requests.Session, now: datetime) -> list[RawItem]:
    """E-Marketing FR — 法国电商/营销媒体（FR 市场视图第二个本土源）。"""
    return fetch_rss(session, "https://www.e-marketing.fr/rss/",
                     "emarketing_fr", "E-Marketing FR", "法国电商营销",
                     max_age_hours=72)


def fetch_retailtimes_uk(session: requests.Session, now: datetime) -> list[RawItem]:
    """Retail Times — UK 零售行业媒体（2026-10-23 接入）。

    UK 零售大盘动态（线上线下、消费趋势），与 amalert 的平台公告互补。
    """
    return fetch_rss(session, "https://www.retailtimes.co.uk/feed/",
                     "retailtimes_uk", "Retail Times UK", "英国零售",
                     max_age_hours=48)


def fetch_ecommercenews_nl(session: requests.Session, now: datetime) -> list[RawItem]:
    """EcommerceNews NL — 荷兰电商专业媒体（2026-10-23 接入）。

    与 ecommercenews.eu（EN 版）同集团但有 NL 本土独家内容（本土平台/物流/政策）。
    """
    return fetch_rss(session, "https://www.ecommercenews.nl/feed/",
                     "ecommercenews_nl", "EcommerceNews NL", "荷兰电商",
                     max_age_hours=48)


def fetch_smartcompany_au(session: requests.Session, now: datetime) -> list[RawItem]:
    """SmartCompany — 澳洲商业媒体头部（2026-10-23 接入）。

    澳洲商业/零售/电商动态，体量大（约10条/天），AU 视图主源补充。
    """
    return fetch_rss(session, "https://smartcompany.com.au/feed/",
                     "smartcompany_au", "SmartCompany AU", "澳洲商业",
                     max_age_hours=48)


def fetch_retailbiz_au(session: requests.Session, now: datetime) -> list[RawItem]:
    """RetailBiz AU — 澳洲零售行业媒体（2026-10-23 接入）。

    物流/零售运营向（如 AusPost 运力动态），与 Inside Retail 互补。
    """
    return fetch_rss(session, "https://www.retailbiz.com.au/feed/",
                     "retailbiz_au", "RetailBiz AU", "澳洲零售",
                     max_age_hours=48)


# ---------------------------------------------------------------------------
# 2026-12-12 v3 AU 站点扩充（两轮探活后接入）。
# AU 官方/监管缺口如实记录：Amazon AU 新闻室无 RSS（路径全 404）；
# ACCC/Product Safety AU/ATO 全部 403（WAF 地理拦截）；Google News 聚合
# 在 cron 同网络不可达。AU 站点信号上限 = 行业媒体池。
# ---------------------------------------------------------------------------

def fetch_insidefmcg_au(session: requests.Session, now: datetime) -> list[RawItem]:
    """Inside FMCG AU — 澳洲快消零售行业媒体（2026-12-12 接入）。

    快消/商超供应链/品牌动态，AU 站主流是消费品类，选品与市场背景信号。
    """
    return fetch_rss(session, "https://www.insidefmcg.com.au/feed/",
                     "insidefmcg_au", "Inside FMCG AU", "澳洲快消零售",
                     max_age_hours=48)


def fetch_dynamicbiz_au(session: requests.Session, now: datetime) -> list[RawItem]:
    """Dynamic Business AU — 澳洲中小企业商业媒体（2026-12-12 接入）。

    SMB 运营/电商/政策类内容与卖家交叉，宽口径低先验：大部分条目
    不相关（融资/管理类），命中电商信号时才上浮。
    """
    return fetch_rss(session, "https://dynamicbusiness.com.au/feed/",
                     "dynamicbiz_au", "Dynamic Business AU", "澳洲中小企业",
                     max_age_hours=48)


def fetch_modernretail_us(session: requests.Session, now: datetime) -> list[RawItem]:
    """Modern Retail — 美国零售科技/DTC媒体（2026-10-23 接入）。

    US 零售运营向（marketplace/品牌/渠道），与 PYMNTS 的支付向互补。
    """
    return fetch_rss(session, "https://modernretail.co/feed/",
                     "modernretail_us", "Modern Retail", "美国零售科技",
                     max_age_hours=48)


def fetch_sp_api_changelog(session: requests.Session, now: datetime) -> list[RawItem]:
    """SP-API 变更日志。"""
    return fetch_rss(session, "https://developer-docs.amazon.com/sp-api/changelog.rss",
                     "sp_api", "SP-API Changelog", "SP-API变更", max_age_hours=168)


def fetch_amz123(session: requests.Session, now: datetime) -> list[RawItem]:
    """AMZ123 跨境快讯 — BrowserAct + HTML fallback."""
    items = fetch_via_browseract(
        url="https://www.amz123.com/kx",
        site_id="amz123", site_name="AMZ123", source_label="跨境快讯",
        url_pattern="/kx/", base_url="https://www.amz123.com",
    )
    if not items:
        try:
            resp = session.get("https://www.amz123.com/kx", timeout=15)
            resp.raise_for_status()
            soup = parse_html(resp)
            for a in soup.find_all("a", href=True):
                title = a.get_text(strip=True)
                href = a["href"]
                if len(title) < 8 or not href.startswith(("http", "/")):
                    continue
                if "/kx/" not in href and "/article/" not in href:
                    continue
                if not href.startswith("http"):
                    href = urljoin("https://www.amz123.com", href)
                items.append(RawItem(
                    site_id="amz123", site_name="AMZ123", source="跨境快讯",
                    title=title, url=normalize_url(href),
                    published_at=None, meta={},
                ))
        except Exception as e:
            print(f"  [WARN] AMZ123 fallback HTML fetch failed: {e}")
    return dedupe_by_path(items)[:40]


def fetch_amzdh(session: requests.Session, now: datetime) -> list[RawItem]:
    """AMZDH 跨境头条 — BrowserAct + HTML fallback。

    2026-09-14：fallback 改用共享 fetch_html_links（原内联实现超时长、
    标题脏——列表页混入带日期后缀的旧条目，需按 /kjtt/NNNNN.html 精确匹配）。
    """
    items = fetch_via_browseract(
        url="https://www.amzdh.com/kjtt/",
        site_id="amzdh", site_name="AMZDH", source_label="跨境头条",
        url_pattern="/kjtt/", base_url="https://www.amzdh.com",
    )
    if not items:
        items = fetch_html_links(
            session,
            url="https://www.amzdh.com/kjtt/",
            site_id="amzdh", site_name="AMZDH", source_label="跨境头条",
            url_patterns=("/kjtt/",),
            base_url="https://www.amzdh.com",
            min_title_len=10,
            max_items=30,
            # 排除带日期后缀的旧条目（如 "...2024-06-03 11:55:32"）
            exclude_title_re=r"\d{4}-\d{2}-\d{2}",
        )
    return dedupe_by_path(items)[:30]


def fetch_cifnews(session: requests.Session, now: datetime) -> list[RawItem]:
    """雨果跨境 — 文章列表。

    2026-09-14 修复：BrowserAct 分支原用 `url_pattern="cifnews.com"` 子串粗筛，
    把**活动报名页与社群推广页**也收进来并骗到高分：
      /activity/3298?origin=…（亚马逊品牌峰会 9.22 杭州）
      /topic/447?origin=…（【卖家社群】扫码加入跨境电商社群）
    这些是营销页不是新闻。真文章路径为 /article/<id> 或 /news/<id>，
    故加 `url_regex` 精筛（子串粗筛拦不住同域其它路径）。
    """
    items = fetch_via_browseract(
        url="https://www.cifnews.com/",
        site_id="cifnews", site_name="雨果跨境", source_label="跨境资讯",
        url_pattern="cifnews.com", base_url="https://www.cifnews.com",
        url_regex=r"cifnews\.com/(article|news)/",
    )
    if not items:
        try:
            resp = session.get("https://www.cifnews.com/", timeout=15)
            resp.raise_for_status()
            soup = parse_html(resp)
            for a in soup.find_all("a", href=True):
                title = a.get_text(strip=True)
                href = a["href"]
                if len(title) < 10 or not href.startswith(("http", "/")):
                    continue
                if not re.search(r"cifnews\.com/(article|news)/", href):
                    continue
                if not href.startswith("http"):
                    href = urljoin("https://www.cifnews.com", href)
                items.append(RawItem(
                    site_id="cifnews", site_name="雨果跨境", source="跨境资讯",
                    title=title, url=normalize_url(href),
                    published_at=None, meta={},
                ))
        except Exception as e:
            print(f"  [WARN] cifnews fallback HTML fetch failed: {e}")
    return dedupe_by_path(items)[:30]


def fetch_kjds365(session: requests.Session, now: datetime) -> list[RawItem]:
    """跨境电商365 — 博客文章。

    2026-09-14 修复：该站首页是**导航站**（工具/课程/书单/社媒链接为主），
    原实现只要求 href 含 "kjds365.cn"，导致采到大量导航项：
      /sites/128.html（店小秘-跨境电商多平台采集上架…）
      /sites/135.html（领星ERP，亚马逊利润核算，广告管理）
      /amz_restock_table（亚马逊FBA补货周期表）
    这些锚文本含"跨境/亚马逊/ERP"等词，打分拿到 0.63-0.75，白占展示位。
    真文章路径形如 /894.html、/890.html（根目录纯数字 .html）。
    此处改为只收该形式的正文页。
    """
    items: list[RawItem] = []
    try:
        resp = session.get("https://kjds365.cn/", timeout=15)
        resp.raise_for_status()
        soup = parse_html(resp)
        for a in soup.find_all("a", href=True):
            href = a["href"]
            if not href.startswith("http"):
                href = urljoin("https://kjds365.cn", href)
            # 只收正文页 /<数字>.html，排除 /sites/ /tag/ /bulletin/ 等导航项
            if not re.search(r"kjds365\.cn/\d+\.html?$", href):
                continue
            title = a.get_text(strip=True)
            if len(title) < 8:
                continue
            items.append(RawItem(
                site_id="kjds365", site_name="跨境电商365", source="跨境电商365",
                title=title, url=normalize_url(href),
                published_at=None, meta={},
            ))
    except Exception as e:
        print(f"  [WARN] kjds365 HTML fetch failed: {e}")
    return dedupe_by_path(items)[:20]


def _is_nav_pollution(item: dict) -> bool:
    """判断条目是否为导航/目录/营销页污染（不该被当成新闻）。

    2026-09-14 事故：多家站点的导航菜单、产品营销页、榜单入口被当新闻采集。
    这些锚文本恰含"政策/FBA/跨境/电商/亚马逊"等词 → 打分 0.60-0.78 高分 →
    挤掉真内容。已在采集层逐源修掉，但归档里 21 天窗口的旧污染会持续展示，
    故此处再设一道持久化防线：读取归档时直接丢弃。

    各源判据（正文页特征）：
      gs_amazon     /news/news-*          排除 /policy /fba /sell /nsi /service …
      kjds365       /<数字>.html           排除 /sites/ /tag/ /bulletin/
      ecomengine    /blog/<slug>         排除 /blog/tag/ /pricing /trial /feedbackfive …
      cifnews       /article/<id>|/news/<id>  排除 /activity/ /topic/ /product/ /search /links/
      tophub        整站为热榜聚合，全部停用
    """
    url = item.get("url") or ""
    sid = item.get("site_id") or ""
    if sid == "gs_amazon" and "/news/news-" not in url:
        return True
    if sid == "kjds365" and not re.search(r"kjds365\.cn/\d+\.html?$", url):
        return True
    if sid == "ecomengine" and not re.search(r"ecomengine\.com/blog/[^/]+$", url):
        return True
    if sid == "tophub":
        return True
    if sid == "cifnews" and not re.search(r"cifnews\.com/(article|news)/", url):
        return True
    return False


def fetch_gs_amazon_cn(session: requests.Session, now: datetime) -> list[RawItem]:
    """亚马逊全球开店中文 — 公告列表。

    2026-09-14 修复：此前把整页所有 <a> 都当新闻收，实测 /news 页上
    导航菜单链接（/policy、/fba、/sell、/nsi、/category…）比真新闻还多
    （实测 50 导航 vs 26 新闻）。这些导航项的锚文本恰含"政策/FBA/跨境"
    等词，在打分器里拿到 0.60-0.78 高分，白占 7/43 个展示位，而真公告被
    挤出。此处按 URL 特征只保留真公告：路径含 /news/news-。

    另清理标题：列表页会带 "● " 前缀和 "……[详细]" 截断后缀。
    """
    items: list[RawItem] = []
    try:
        resp = session.get("https://gs.amazon.cn/news", timeout=15)
        resp.raise_for_status()
        soup = parse_html(resp)
        for a in soup.find_all("a", href=True):
            href = a["href"]
            if not href.startswith("http"):
                href = urljoin("https://gs.amazon.cn", href)
            # 只收真公告：导航菜单链接（/policy /fba /sell /nsi …）不是新闻
            if "/news/news-" not in href:
                continue
            title = _clean_gs_amazon_title(a.get_text(strip=True))
            if len(title) < 8:
                continue
            items.append(RawItem(
                site_id="gs_amazon", site_name="亚马逊全球开店", source="全球开店公告",
                title=title, url=normalize_url(href),
                published_at=None, meta={},
            ))
    except Exception as e:
        print(f"  [WARN] gs.amazon.cn fetch failed: {e}")
    return dedupe_by_path(items)[:30]


def _clean_gs_amazon_title(raw: str) -> str:
    """清理 gs.amazon.cn 列表页标题：去 "● " 前缀、"……[详细]" 截断后缀、
    合并空白。"""
    t = raw.strip()
    t = re.sub(r"^[●•·\-\*]\s*", "", t)
    t = re.sub(r"[..…\u2026]+\[详细\]\s*$", "", t)
    t = re.sub(r"\[详细\]\s*$", "", t)
    t = re.sub(r"\s+", " ", t)
    return t.strip()


# ---------------------------------------------------------------------------
# 英文跨境源
# ---------------------------------------------------------------------------

def fetch_ecomengine(session: requests.Session, now: datetime) -> list[RawItem]:
    """EcomEngine — 亚马逊卖家博客。

    2026-09-14 修复：此前抓 `/amazon-seller-news`，但该页**没有任何文章链接**
    （整页只有 VIEW PRICING / Free Trial / feedbackfive / sellerpulse / restockpro
    等产品营销页与栏目导航），而原实现只要求 href 含 "ecomengine.com" →
    17 条营销页污染入库（"VIEW PRICING"、"Free Trial"）。
    真博客在 `/blog/<slug>`（`/blog/tag/<name>` 是栏目页需排除）。
    """
    items: list[RawItem] = []
    try:
        resp = session.get("https://www.ecomengine.com/blog", timeout=20)
        resp.raise_for_status()
        soup = parse_html(resp)
        for a in soup.find_all("a", href=True):
            href = a["href"]
            if not href.startswith("http"):
                href = urljoin("https://www.ecomengine.com", href)
            # 只收正文 /blog/<slug>，排除 /blog/tag/<name> 栏目页与产品营销页
            if not re.search(r"ecomengine\.com/blog/[^/]+$", href):
                continue
            if "/blog/tag/" in href:
                continue
            title = a.get_text(strip=True)
            if len(title) < 12:
                continue
            items.append(RawItem(
                site_id="ecomengine", site_name="EcomEngine", source="卖家博客",
                title=title, url=normalize_url(href),
                published_at=None, meta={},
            ))
    except Exception as e:
        print(f"  [WARN] EcomEngine fetch failed: {e}")
    return dedupe_by_path(items)[:20]


# ---------------------------------------------------------------------------
# 新增：英文卖家平台源
# ---------------------------------------------------------------------------

def fetch_ecommercenews(session: requests.Session, now: datetime) -> list[RawItem]:
    """Ecommerce News Europe — 欧洲电商行业新闻（替代已停刊的 EcommerceBytes）。

    2026-09-14 变更：EcommerceBytes 已于 2026-09 停刊
    （官网公告 "After 27 years, EcommerceBytes has ceased publication"），
    其 RSS 返回 5.8KB 的停刊公告 HTML 而非 XML，永久不可用。
    替换为 Ecommerce News Europe（欧洲电商行业新闻，RSS 正常，10条/feed）。
    """
    return fetch_rss(session, "https://ecommercenews.eu/feed/",
                     "ecommercenews", "Ecommerce News Europe", "欧洲电商新闻")


def fetch_channelx(session: requests.Session, now: datetime) -> list[RawItem]:
    """ChannelX — 全球Marketplace新闻，覆盖Temu/TikTok/Walmart/eBay等平台。

    2026-09-14 排查结论：该站更新频率低（实测周五集中发布），
    多数日子 0 条属正常。48h 抓取窗口已足够——**放宽窗口无法让内容上展示**：
    event_time 优先取 published_at，24h 展示窗口只看发布时间，
    抓取窗口只需 ≥24h 即可覆盖任何会展示的条目（详见 Pitfall 43）。
    """
    return fetch_rss(session, "https://channelx.world/feed/",
                     "channelx", "ChannelX", "平台新闻")


def fetch_marketplace_pulse(session: requests.Session, now: datetime) -> list[RawItem]:
    """Marketplace Pulse — 数据驱动的电商市场分析，HTML解析articles页面。"""
    items: list[RawItem] = []
    nav_titles = {"contact us", "privacy policy", "terms of use", "advertise with us",
                  "about", "careers", "press", "sign up", "subscribe", "login", "search"}
    try:
        resp = session.get("https://marketplacepulse.com/articles", timeout=15)
        resp.raise_for_status()
        soup = parse_html(resp)
        for a in soup.find_all("a", href=True):
            title = a.get_text(strip=True)
            href = a["href"]
            if len(title) < 10 or title.lower().strip() in nav_titles:
                continue
            if not href.startswith(("http", "/")):
                continue
            if not href.startswith("http"):
                href = urljoin("https://marketplacepulse.com", href)
            if "marketplacepulse.com" not in href or "/articles/" not in href:
                continue
            items.append(RawItem(
                site_id="marketplace_pulse", site_name="Marketplace Pulse", source="市场分析",
                title=title, url=normalize_url(href),
                published_at=None, meta={},
            ))
    except Exception as e:
        print(f"  [WARN] Marketplace Pulse fetch failed: {e}")
    return items[:15]


def fetch_ennews(session: requests.Session, now: datetime) -> list[RawItem]:
    """亿恩网 — 中文跨境行业头部媒体，日更5-10篇，直接RSS采集。
    RSS源返回的URL域名有误（www.en.com），需要修复为正确域名（www.ennews.com）。
    GHA runner（美国IP）实测被 ennews CDN 拦截：HTTP 200 但返回非XML内容
    （parse_feed_entries 解析出 0 条且无异常，2026-08-31 排查确认）。
    fallback 链：直连 → allorigins → r.jina.ai（两个代理对美区可达，
    直连成功时代理不触发，本地CN网络直连正常不受影响）。
    """
    items = fetch_rss(session, "https://www.ennews.com/rss.xml",
                     "ennews", "亿恩网", "跨境资讯")
    for it in items:
        if it.url and "www.en.com" in it.url:
            it.url = it.url.replace("www.en.com", "www.ennews.com").replace("http://", "https://")
    if items:
        return items
    # 代理 fallback：仅当直连解析出 0 条时触发
    proxies = [
        "https://api.allorigins.win/raw?url=https%3A%2F%2Fwww.ennews.com%2Frss.xml",
        "https://r.jina.ai/https://www.ennews.com/rss.xml",
    ]
    for proxy_url in proxies:
        try:
            resp = session.get(proxy_url, timeout=25)
            resp.raise_for_status()
            entries = parse_feed_entries(resp.content)
            if not entries:
                continue
            print(f"  [INFO] ennews recovered via proxy: {proxy_url.split('/')[2]} ({len(entries)} entries)")
            cutoff = now - timedelta(hours=48)
            for entry in entries[:50]:
                title = entry.get("title", "").strip()
                link = entry.get("link", "").strip()
                if not title or not link:
                    continue
                pub = parse_iso(entry.get("published"))
                if pub and pub < cutoff:
                    continue
                url_fixed = link.replace("www.en.com", "www.ennews.com").replace("http://", "https://")
                items.append(RawItem(
                    site_id="ennews", site_name="亿恩网", source="跨境资讯",
                    title=title, url=normalize_url(url_fixed),
                    published_at=pub, meta={"desc": entry.get("desc", "")[:200]},
                ))
            if items:
                break
        except Exception as e:
            print(f"  [WARN] ennews proxy fallback failed ({proxy_url.split('/')[2]}): {e}")
    return items


# ---------------------------------------------------------------------------
# 聚合源 (TopHub / Zeli / NewsNow)
# ---------------------------------------------------------------------------

def fetch_tophub_crossborder(session: requests.Session, now: datetime) -> list[RawItem]:
    """TopHub — 已停用（2026-09-14）。

    该站是**全站热榜聚合器**，首页只有"榜名"（微信24h热文榜、哔哩哔哩全站日榜、
    36氪24小时热榜、豆瓣电影新片榜…），/n/ 路径是**榜单入口**而非文章。
    实测全站无跨境电商垂直榜单（搜"跨境/电商/亚马逊/出海"仅命中的是榜单里的
    零散条目，非独立节点）。原实现"href 含 /n/ 即收录"→ 38 条榜名污染归档，
    文本含"电商/跨境"时还会骗到分数。
    保留函数签名（注册表仍引用）但返回空列表，避免误采。
    """
    return []


def fetch_amazon_seller_blog(session: requests.Session, now: datetime) -> list[RawItem]:
    """Amazon Seller Blog (sell.amazon.com) — 官方卖家公告。

    2026-09-14：加 HTML fallback——本地 WSL 无 Chrome 时 BrowserAct 失败，
    该站公告列表页服务端已渲染，直接抓 /blog/announcements/ 下的链接即可。
    """
    items = fetch_via_browseract(
        url="https://sell.amazon.com/blog/announcements",
        site_id="amazon_seller_blog",
        site_name="Amazon卖家博客",
        source_label="官方公告",
        url_pattern="/blog/announcements/",
        base_url="https://sell.amazon.com",
        max_items=25,
    )
    if not items:
        items = fetch_html_links(
            session,
            url="https://sell.amazon.com/blog/announcements",
            site_id="amazon_seller_blog", site_name="Amazon卖家博客",
            source_label="官方公告",
            url_patterns=("/blog/announcements/",),
            base_url="https://sell.amazon.com",
            min_title_len=15,
            max_items=25,
            # 排除导航类通用标题（List products / Price products 等常青引导页）
            exclude_title_re=r"^(list products|price products|fulfill customer orders|create a brand store|how to sell new products)",
        )
    return dedupe_by_path(items)


def fetch_wearesellers(session: requests.Session, now: datetime) -> list[RawItem]:
    """知无不言论坛 — 中国亚马逊卖家最活跃的社区。

    2026-09-14：加 HTML fallback——本地 WSL 无 Chrome 时 BrowserAct 失败。
    社区首页服务端已渲染帖子列表，抓 /question/<id> 链接即可。
    """
    items = fetch_via_browseract(
        url="https://www.wearesellers.com/",
        site_id="wearesellers",
        site_name="知无不言",
        source_label="卖家社区",
        url_pattern="/question/",
        base_url="https://www.wearesellers.com",
        max_items=25,
    )
    if not items:
        items = fetch_html_links(
            session,
            url="https://www.wearesellers.com/",
            site_id="wearesellers", site_name="知无不言",
            source_label="卖家社区",
            url_patterns=("/question/",),
            base_url="https://www.wearesellers.com",
            min_title_len=12,
            max_items=25,
            # 跳过"回复"锚点等非标题项
            exclude_title_re=r"^(回复|赞|收藏|分享|登录|注册|搜索)$",
        )
    return dedupe_by_path(items)


# ---------------------------------------------------------------------------
# OPML RSS 支持
# ---------------------------------------------------------------------------

def fetch_opml_rss(now: datetime, opml_path: Path, max_feeds: int = 0
                   ) -> tuple[list[RawItem], dict[str, Any], list[dict[str, Any]]]:
    """从 OPML 文件读取 RSS 源并批量抓取。"""
    items: list[RawItem] = []
    feed_statuses: list[dict[str, Any]] = []
    try:
        tree = ET.parse(str(opml_path))
        root = tree.getroot()
    except Exception as e:
        return items, {"site_id": "opmlrss", "ok": False, "error": str(e)}, feed_statuses

    feeds: list[tuple[str, str]] = []
    for outline in root.iter("outline"):
        xml_url = outline.get("xmlUrl", "").strip()
        title = outline.get("title", "").strip() or outline.get("text", "").strip()
        if xml_url:
            feeds.append((title, xml_url))

    if max_feeds > 0:
        feeds = feeds[:max_feeds]

    ok_count = 0
    fail_count = 0

    def _fetch_one(title: str, xml_url: str) -> list[RawItem]:
        nonlocal ok_count, fail_count
        t0 = time.monotonic()
        try:
            resp = requests.get(xml_url, headers={"User-Agent": BROWSER_UA}, timeout=10)
            resp.raise_for_status()
            entries = parse_feed_entries(resp.content)
            ok_count += 1
            dur = int((time.monotonic() - t0) * 1000)
            feed_statuses.append({"title": title, "url": xml_url, "ok": True,
                                  "item_count": len(entries), "duration_ms": dur})
            out: list[RawItem] = []
            cutoff = now - timedelta(hours=48)
            for entry in entries[:30]:
                pub = parse_iso(entry.get("published"))
                if pub and pub < cutoff:
                    continue
                out.append(RawItem(
                    site_id="opmlrss",
                    site_name="OPML RSS",
                    source=title,
                    title=entry.get("title", "").strip(),
                    url=normalize_url(entry.get("link", "")),
                    published_at=pub,
                    meta={},
                ))
            return out
        except Exception as e:
            fail_count += 1
            dur = int((time.monotonic() - t0) * 1000)
            feed_statuses.append({"title": title, "url": xml_url, "ok": False,
                                  "error": str(e), "duration_ms": dur})
            return []

    with ThreadPoolExecutor(max_workers=5) as pool:
        futs = {pool.submit(_fetch_one, t, u): (t, u) for t, u in feeds}
        for fut in as_completed(futs):
            try:
                items.extend(fut.result())
            except Exception:
                pass

    status = {
        "site_id": "opmlrss",
        "site_name": "OPML RSS",
        "ok": True,
        "item_count": len(items),
        "duration_ms": 0,
        "feed_count": len(feeds),
        "ok_feed_count": ok_count,
        "failed_feed_count": fail_count,
    }
    return items, status, feed_statuses


# ---------------------------------------------------------------------------
# 政策日历生成
# ---------------------------------------------------------------------------

POLICY_SEED_PATH = Path(__file__).resolve().parent.parent / "data" / "policy-seed.json"


def generate_policy_calendar(now: datetime, grace_days: int = 90) -> list[dict[str, Any]]:
    """读人工维护的 data/policy-seed.json 生成政策日历。

    政策生效日期无法从采集源可靠抽取，事实本体必须人工维护（与采集解耦）；
    本函数只做时效治理，避免硬编码列表悄悄过期后仍以"即将生效"展示：
    - kind=ongoing：长期执行中的法规，始终保留
    - kind=milestone：一次性节点，过期超过 grace_days 后剔除
    每条附 days_until，前端据此渲染"N 天后生效 / 已生效"。
    """
    try:
        seed = json.loads(POLICY_SEED_PATH.read_text(encoding="utf-8"))
    except Exception as e:
        print(f"  [WARN] 政策种子读取失败({POLICY_SEED_PATH}): {e}")
        return []

    entries = seed.get("policies") if isinstance(seed, dict) else seed
    if not isinstance(entries, list):
        return []

    today = now.date()
    out: list[dict[str, Any]] = []
    for policy in entries:
        if not isinstance(policy, dict) or not policy.get("effective_date"):
            continue
        try:
            effective = date.fromisoformat(str(policy["effective_date"]))
        except ValueError:
            continue
        days_until = (effective - today).days
        if policy.get("kind") != "ongoing" and days_until < -grace_days:
            continue
        item = dict(policy)
        item["days_until"] = days_until
        out.append(item)

    out.sort(key=lambda x: (x["effective_date"], x.get("title", "")))
    if not any(x["days_until"] >= 0 for x in out):
        updated = seed.get("meta", {}).get("updated_at", "?") if isinstance(seed, dict) else "?"
        print(f"  [WARN] 政策日历无待生效条目，请补充 {POLICY_SEED_PATH.name}（seed updated_at={updated}）")
    return out


# ---------------------------------------------------------------------------
# 政策候选抽取（v5 P1-1）：从窗口条目里规则抽取"政策 + 明确日期"，
# 产出待确认候选清单，不自动并入日历——日历事实本体必须人工确认
# （generate_policy_calendar 的既有设计约定：日期无法可靠抽取，宁缺毋滥）。
# ---------------------------------------------------------------------------

# 政策语境词（标题级粗筛，避免普通新闻误入）
_POLICY_CANDIDATE_KEYWORDS = (
    "生效", "截止", "须在", "前提交", "deadline", "effective", "实施",
    "申报", "合规", "新规", "禁令", "政策", "规定", "要求", "强制",
    "recall", "ban", "regulation", "compliance", "requirement",
)
# 日期模式：ISO / 中文 / 英文
_DATE_PATTERNS = (
    (re.compile(r"\b(20\d{2})-(\d{1,2})-(\d{1,2})\b"), "iso"),
    (re.compile(r"(20\d{2})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日?"), "cn_full"),
    (re.compile(r"(\d{1,2})\s*月\s*(\d{1,2})\s*日"), "cn_short"),
    (re.compile(r"\b(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+(\d{1,2}),?\s+(20\d{2})\b", re.I), "en_mdY"),
    (re.compile(r"\b(\d{1,2})\s+(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+(20\d{2})\b", re.I), "en_dMY"),
)
_MONTHS_EN = {m: i + 1 for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun",
     "jul", "aug", "sep", "oct", "nov", "dec"])}
POLICY_CANDIDATES_MAX = 20


def _extract_policy_dates(title: str) -> tuple[str | None, str]:
    """从标题抽取第一个可解析日期，返回 (YYYY-MM-DD, 原文片段)。"""
    today = date.today()
    for pat, kind in _DATE_PATTERNS:
        m = pat.search(title)
        if not m:
            continue
        try:
            if kind in ("iso", "cn_full", "en_mdY", "en_dMY"):
                if kind == "iso":
                    y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
                elif kind == "cn_full":
                    y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
                elif kind == "en_mdY":
                    mo, d, y = _MONTHS_EN[m.group(1).lower()], int(m.group(2)), int(m.group(3))
                else:
                    d, mo, y = int(m.group(1)), _MONTHS_EN[m.group(2).lower()], int(m.group(3))
                return date(y, mo, d).isoformat(), m.group(0)
            if kind == "cn_short":
                mo, d = int(m.group(1)), int(m.group(2))
                # 无年份：取未来最近的那个候选年份
                for y in (today.year, today.year + 1):
                    cand = date(y, mo, d)
                    if cand >= today:
                        return cand.isoformat(), m.group(0)
        except (ValueError, KeyError):
            continue
    return None, ""


def build_policy_candidates(window_records: list[dict[str, Any]],
                            now: datetime) -> list[dict[str, Any]]:
    """抽"政策语境 + 明确未来日期"的条目为待确认候选。

    只抽标题里有政策语境词且带可解析日期的条目；日期已过去的不收；
    与现有种子日历同题的不重复登记（是否入日历仍由人工决定）。
    """
    try:
        seed = json.loads(POLICY_SEED_PATH.read_text(encoding="utf-8"))
        seed_policies = seed.get("policies") if isinstance(seed, dict) else seed
        known_titles = {str(p.get("title") or "")
                        for p in (seed_policies or [])
                        if isinstance(p, dict)}
    except Exception:
        known_titles = set()

    today = now.date()
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for rec in window_records:
        title = str(rec.get("title") or "")
        if not title or title in seen:
            continue
        if not contains_policy_keyword(title):
            continue
        extracted, fragment = _extract_policy_dates(title)
        if not extracted:
            continue
        try:
            if date.fromisoformat(extracted) < today:
                continue  # 已过去的日期不进候选
        except ValueError:
            continue
        seen.add(title)
        out.append({
            "title": title,
            "url": rec.get("url") or "",
            "site_name": rec.get("site_name") or rec.get("site_id") or "",
            "extracted_date": extracted,
            "matched_text": fragment,
            "status": "待确认",
            "first_seen": now.strftime("%Y-%m-%d"),
            "in_seed": title in known_titles,
        })
        if len(out) >= POLICY_CANDIDATES_MAX:
            break
    return out


def contains_policy_keyword(title: str) -> bool:
    return any(k in str(title or "").lower() for k in _POLICY_CANDIDATE_KEYWORDS)


# ---------------------------------------------------------------------------
# 主采集流程
# ---------------------------------------------------------------------------

# 2026-12-12 v3 Phase 1：BUILTIN_SOURCES / FETCH_FUNC_MAP / tier 全部从源注册表
# 派生（scripts/source_registry.py 单一事实源）。加/删源只改注册表一处；
# fetch_* 函数按 fetcher 名在本模块解析，漏写函数会在启动时 KeyError
# （而不是旧模式的静默漏采集）。
BUILTIN_SOURCES: list[dict[str, Any]] = builtin_sources()

FETCH_FUNC_MAP: dict[str, Any] = {
    spec["func"]: globals()[spec["func"]] for spec in BUILTIN_SOURCES
}



# ---------------------------------------------------------------------------
# 源健康历史 + 源生命周期（v3 Phase 4）
# ---------------------------------------------------------------------------

HEALTH_KEEP_DAYS = 30   # 健康历史保留窗口（天）
DISABLE_AFTER_DAYS = 7  # 连续零产出天数达到该值 → 自动禁用（覆盖周末低产周期）
PROBE_EVERY_DAYS = 7   # 被禁用源每 7 天放行一次低成本试采（恢复探测）


def load_source_health(path: Path) -> dict[str, dict[str, Any]]:
    """加载源健康历史：{date: {sites: {site_id: {ok, items, ms}}, phases: {...}}}。"""
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}


def _zero_streak(health: dict[str, dict[str, Any]], site_id: str, days: list[str],
                 today: date) -> int:
    """连续零产出天数（截至昨天）。锚点 = 最后一次 items>0 的记录日
    （无产出史则锚定首次出现日）：
    - 锚点之后的每一天（0 条记录 + 禁用期缺席）均计入——禁用态单调
      维持，探测日有产出即归零恢复
    - 锚点之前的缺席不计（源接入前的历史不是禁用证据）
    - 从未出现 = 冷启动，streak=0
    days 为从昨天往前的有序日期列表。"""
    last_positive: str | None = None
    first_seen: str | None = None
    for date_key in days:
        rec = health.get(date_key, {}).get("sites", {}).get(site_id)
        if rec is None:
            continue
        first_seen = date_key  # 无条件覆盖 → 循环结束时为最早的记录日
        if rec.get("items", 0) > 0:
            last_positive = date_key
            break
    if first_seen is None:
        return 0
    yesterday = today - timedelta(days=1)
    if last_positive:
        # 最后有产出日不算零产出，其后每一天（0 条记录 + 缺席）计入
        return max(0, (yesterday - date.fromisoformat(last_positive)).days)
    # 从未产出：首次出现当天也是零产出日，一并计入
    return max(0, (yesterday - date.fromisoformat(first_seen)).days) + 1


def filter_disabled_sources(
    health: dict[str, dict[str, Any]],
    now: datetime,
    sources: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, list[str]]]:
    """源生命周期：连续 N 天零产出自动禁用 + 周期性恢复探测。

    背景（ennews 停更模式推广）：2026-09 亿恩网 feed 停更但 HTTP 仍 ok，
    靠人工观察多轮 0 条才确认。死源每日白跑（拖慢管线）且长期混在
    source-status 里干扰健康判断。判定口径：
    - streak ≥ DISABLE_AFTER_DAYS → 跳过采集（省时 + 日志/产物可见）
    - 被禁用源距上次尝试 ≥ PROBE_EVERY_DAYS → 放行一次试采（有产出
      streak 断，自动恢复；无产出维持禁用）
    - 健康历史缺失 → streak=0 全放行（冷启动安全降级，不误禁）
    """
    if sources is None:
        sources = BUILTIN_SOURCES
    today = now.astimezone(BJ_TZ).date()
    days = [(today - timedelta(days=i)).isoformat() for i in range(1, HEALTH_KEEP_DAYS + 1)]

    active: list[dict[str, Any]] = []
    disabled: list[str] = []
    probing: list[str] = []
    for src in sources:
        sid = src["site_id"]
        _days = days
        if sid in CN_HOLIDAY_SENSITIVE_IDS:
            # v3.1: 春节供给缺口窗口内的零产出日不计入 streak
            # （源头是工厂放假不是源死；2027 春节窗口见 source_registry）
            _days = [d for d in days if not in_cn_supply_gap(d)]
        streak = _zero_streak(health, sid, _days, today)
        if streak < DISABLE_AFTER_DAYS:
            active.append(src)
            continue
        last_seen = next((d for d in days if sid in health.get(d, {}).get("sites", {})), None)
        # last_seen 必非 None：禁用态要求 streak≥7，必然出现过记录
        if (today - date.fromisoformat(last_seen)).days >= PROBE_EVERY_DAYS:
            probing.append(sid)
            active.append(src)  # 恢复探测放行
        else:
            disabled.append(sid)

    for sid in disabled:
        print(f"[INFO] 源禁用: {sid}（连续 {DISABLE_AFTER_DAYS}+ 天零产出，每 {PROBE_EVERY_DAYS} 天探测恢复）")
    for sid in probing:
        print(f"[INFO] 恢复探测: {sid}（禁用源周期性试采）")
    return active, {"disabled": disabled, "probing": probing}


def update_source_health(
    health: dict[str, dict[str, Any]],
    statuses: list[dict[str, Any]],
    now: datetime,
    phases: dict[str, int] | None = None,
) -> dict[str, dict[str, Any]]:
    """写入当日采集运行记录（含管线阶段耗时），裁剪出 30 天窗口。

    阶段耗时（collect_ms/enrich_ms）为慢源超时收紧提供实测数据——
    端到端 3 分钟里采集段与翻译段的占比此前是黑盒，收紧决策延至
    cutover 后用一周真实数据定夺。
    """
    date_key = now.astimezone(BJ_TZ).date().isoformat()
    day: dict[str, Any] = {"sites": {}}
    for s in statuses:
        day["sites"][s["site_id"]] = {
            "ok": bool(s.get("ok")),
            "items": int(s.get("item_count") or 0),
            "ms": int(s.get("duration_ms") or 0),
        }
    if phases:
        day["phases"] = phases
    health[date_key] = day
    cutoff = (now.astimezone(BJ_TZ).date() - timedelta(days=HEALTH_KEEP_DAYS)).isoformat()
    return {k: v for k, v in health.items() if k >= cutoff}


def collect_all(session: requests.Session, now: datetime,
                sources: list[dict[str, Any]] | None = None,
                ) -> tuple[list[RawItem], list[dict[str, Any]]]:
    """并行采集源（默认内置源清单；生命周期过滤后的 active 清单由此传入）。"""
    all_items: list[RawItem] = []
    statuses: list[dict[str, Any]] = []

    def _run_source(src: dict[str, Any]) -> tuple[list[RawItem], dict[str, Any]]:
        func = FETCH_FUNC_MAP[src["func"]]
        t0 = time.monotonic()
        try:
            items = func(session, now)
            dur = int((time.monotonic() - t0) * 1000)
            return items, {
                "site_id": src["site_id"],
                "site_name": src["site_name"],
                "ok": True,
                "item_count": len(items),
                "duration_ms": dur,
            }
        except Exception as e:
            dur = int((time.monotonic() - t0) * 1000)
            return [], {
                "site_id": src["site_id"],
                "site_name": src["site_name"],
                "ok": False,
                "item_count": 0,
                "duration_ms": dur,
                "error": str(e)[:200],
            }

    with ThreadPoolExecutor(max_workers=8) as pool:
        futs = {pool.submit(_run_source, src): src for src in (sources or BUILTIN_SOURCES)}
        for fut in as_completed(futs):
            try:
                items, status = fut.result()
                all_items.extend(items)
                statuses.append(status)
            except Exception:
                pass

    return all_items, statuses


# ---------------------------------------------------------------------------
# 归一化 + 归档
# ---------------------------------------------------------------------------

def load_archive(path: Path) -> dict[str, dict[str, Any]]:
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}


def save_archive(archive: dict[str, dict[str, Any]], path: Path) -> None:
    path.write_text(json.dumps(archive, ensure_ascii=False, indent=False), encoding="utf-8")


# ---------------------------------------------------------------------------
# 标题中文翻译缓存
# ---------------------------------------------------------------------------

def load_title_cache(path: Path) -> dict[str, str]:
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}


def save_title_cache(cache: dict[str, str], path: Path) -> None:
    path.write_text(json.dumps(cache, ensure_ascii=False, indent=False), encoding="utf-8")


# ---------------------------------------------------------------------------
# 输出构建
# ---------------------------------------------------------------------------

def build_latest_payload(
    items_cross: list[dict[str, Any]],
    items_all_raw: list[dict[str, Any]],
    statuses: list[dict[str, Any]],
    now: datetime,
    window_hours: int,
    archive_total: int,
    total_all_mode: int,
) -> dict[str, Any]:
    """构建 latest-24h.json 的 payload（条目按白名单投影瘦身）。"""
    site_stats: dict[str, dict[str, Any]] = {}
    for item in items_cross:
        sid = item.get("site_id", "")
        if sid not in site_stats:
            site_stats[sid] = {"site_id": sid, "site_name": item.get("site_name", ""), "count": 0, "raw_count": 0}
        site_stats[sid]["count"] += 1

    for item in items_all_raw:
        sid = item.get("site_id", "")
        if sid in site_stats:
            site_stats[sid]["raw_count"] += 1
        else:
            site_stats[sid] = {"site_id": sid, "site_name": item.get("site_name", ""), "count": 0, "raw_count": 1}

    sorted_stats = sorted(site_stats.values(), key=lambda x: x["count"], reverse=True)
    unique_sites = len({s.get("site_id") for s in statuses if s.get("ok")})
    unique_sources = len({item.get("source") for item in items_all_raw})

    return {
        "generated_at": iso(now),
        "window_hours": window_hours,
        "total_items": len(items_cross),
        "total_items_cross_raw": len([i for i in items_all_raw if i.get("cross_is_related")]),
        "total_items_raw": len(items_all_raw),
        "total_items_all_mode": total_all_mode,
        "topic_filter": "cross_relevance_scoring_v1_0",
        "cross_relevance_threshold": 0.60,
        "archive_total": archive_total,
        "site_count": unique_sites,
        "source_count": unique_sources,
        "site_stats": sorted_stats,
        "items": [slim_for_payload(it) for it in items_cross],
    }


def build_all_payload(
    items_all_raw: list[dict[str, Any]],
    generated_at: str,
    total_all_mode: int,
) -> dict[str, Any]:
    """构建 latest-24h-all.json 的 payload。

    v3 Phase 1 瘦身：删除 items_all 数组（前端只读 items_all_raw、
    自行客户端去重），条目按白名单投影并按发布时间倒序（保证
    前端客户端去重后仍保持时间序——原 items_all 的服务端排序职责转移）。
    """
    ordered = sorted(
        (slim_for_payload(it) for it in items_all_raw),
        key=lambda x: event_time(x) or datetime.min.replace(tzinfo=UTC),
        reverse=True,
    )
    return {
        "generated_at": generated_at,
        "total_items_all_mode": total_all_mode,
        "total_items_raw": len(ordered),
        "items_all_raw": ordered,
    }


def enrich_items(items: list[dict[str, Any]], title_cache: dict[str, str]
                 ) -> list[dict[str, Any]]:
    """为条目添加可读性增强字段，包括标题翻译。"""
    out = []
    translation_count = 0
    max_translations_per_run = 30  # Rate limit: max 30 API calls per run
    for item in items:
        enriched = dict(item)
        title = maybe_fix_mojibake(enriched.get("title", ""))
        enriched["title"] = title
        # 简单的中英文判断和双语标题
        if has_cjk(title):
            enriched["title_zh"] = title
        elif title in title_cache:
            enriched["title_zh"] = title_cache[title]
        elif translation_count < max_translations_per_run:
            # Attempt translation for English titles
            translated = translate_title(title, title_cache)
            if translated:
                enriched["title_zh"] = translated
                translation_count += 1
        out.append(enriched)
    return out


def dedupe_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按标题+URL去重。"""
    groups: dict[str, list[dict[str, Any]]] = {}
    for item in items:
        title = str(item.get("title_original") or item.get("title") or "").strip().lower()
        url = normalize_url(str(item.get("url") or ""))
        key = f"{title}||{url}"
        groups.setdefault(key, []).append(item)

    out = []
    for values in groups.values():
        chosen = max(values, key=lambda x: (event_time(x) or datetime.min.replace(tzinfo=UTC), str(x.get("id", ""))))
        out.append(chosen)
    out.sort(key=lambda x: event_time(x) or datetime.min.replace(tzinfo=UTC), reverse=True)
    return out


# ---------------------------------------------------------------------------
# 主入口
# ---------------------------------------------------------------------------

def build_source_tiers(statuses: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """源分级（借鉴 ai-safety-radar Tier 1-3）。

    2026-12-12 v3 Phase 1：TIER_MAP 字面量删除，tier 从源注册表派生
    （scripts/source_registry.py：official→1 / community→3 / 其余→2，
    与旧 TIER_MAP 全量核对一致）。
    """
    out = []
    for s in statuses:
        sid = s.get("site_id", "")
        out.append({
            "site_id": sid,
            "site_name": s.get("site_name", ""),
            "tier": source_tier(sid),
            "ok": s.get("ok", False),
            "item_count": s.get("item_count", 0),
        })
    return sorted(out, key=lambda x: (x["tier"], -x["item_count"]))


def generate_feed_xml(items: list[dict[str, Any]], now: datetime, limit: int = 50) -> str:
    """生成 RSS 2.0 feed.xml（借鉴 ai-news-radar / ai-safety-radar）。

    用户可在任何RSS阅读器订阅跨境雷达的每日信号。
    """
    site_url = "https://baodan168.github.io/kj-news-radar/"
    from xml.sax.saxutils import escape
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<rss version="2.0">',
        "<channel>",
        "<title>跨境雷达 — 24小时跨境电商更新</title>",
        f"<link>{site_url}</link>",
        "<description>Amazon UK/EU 卖家视角的跨境电商信号雷达</description>",
        "<language>zh-CN</language>",
        f"<lastBuildDate>{now.strftime('%a, %d %b %Y %H:%M:%S +0000')}</lastBuildDate>",
    ]
    for it in items[:limit]:
        title = escape(str(it.get("title") or it.get("title_zh") or ""))
        link = escape(str(it.get("url") or ""))
        pub = parse_iso(it.get("published_at")) or parse_iso(it.get("first_seen_at"))
        pub_str = pub.strftime("%a, %d %b %Y %H:%M:%S +0000") if pub else now.strftime("%a, %d %b %Y %H:%M:%S +0000")
        desc = escape(str(it.get("title_zh") or it.get("title") or ""))
        score = it.get("cross_score", 0)
        cat = it.get("cross_label", "general")
        lines.extend([
            "<item>",
            f"<title>{title}</title>",
            f"<link>{link}</link>",
            f"<guid>{escape(str(it.get('id') or link))}</guid>",
            f"<pubDate>{pub_str}</pubDate>",
            f"<category>{escape(str(cat))}</category>",
            f"<description>[{escape(str(cat))}] 评分 {score} — {desc}</description>",
            "</item>",
        ])
    lines.extend(["</channel>", "</rss>"])
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 管线步骤（2026-12-12 v3 Phase 1：main() 285 行内联管线拆为步骤函数，
# 消灭 latest-24h.json 双写时序 hack——产物先构建、后一次写盘）
# ---------------------------------------------------------------------------

def load_state(archive_path: Path, title_cache_path: Path, now: datetime
               ) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
    """加载归档与翻译缓存，附两处幂等迁移修复。"""
    archive = load_archive(archive_path)
    # 迁移修复：亿恩网RSS返回的URL域名有误（www.en.com），统一修复
    for item in archive.values():
        if item.get("site_id") == "ennews" and "www.en.com" in (item.get("url") or ""):
            item["url"] = item["url"].replace("www.en.com", "www.ennews.com").replace("http://", "https://")
    title_cache = load_title_cache(title_cache_path)

    # 归档条目 cross_sites 标记（一次性回填+增量写入，幂等），统一走
    # cross_relevance.detect_market_sites 保证口径一致
    backfilled = 0
    for entry in archive.values():
        if "cross_sites" not in entry:
            entry["cross_sites"] = detect_market_sites(
                f"{entry.get('title', '')} {entry.get('source', '')} {entry.get('site_name', '')} {entry.get('url', '')}",
                site_id=str(entry.get('site_id') or ''),
            )
            backfilled += 1
    if backfilled:
        print(f"[INFO] 归档 cross_sites 回填: {backfilled} 条")
    return archive, title_cache


def collect_sources(session: requests.Session, now: datetime, args: argparse.Namespace,
                    sources: list[dict[str, Any]] | None = None,
                    ) -> tuple[list[RawItem], list[dict[str, Any]], list[dict[str, Any]]]:
    """并行采集（active 源清单）+ 可选 OPML 源。"""
    raw_items, statuses = collect_all(session, now, sources)
    print(f"[INFO] 采集完成，共 {len(raw_items)} 条原始条目")

    rss_feed_statuses: list[dict[str, Any]] = []
    if args.rss_opml:
        opml_path = Path(args.rss_opml).expanduser()
        if opml_path.exists():
            rss_items, rss_status, rss_feed_statuses = fetch_opml_rss(
                now, opml_path, max_feeds=max(0, int(args.rss_max_feeds)))
            raw_items.extend(rss_items)
            statuses.append(rss_status)
            print(f"[INFO] OPML采集完成，{rss_status.get('ok_feed_count', 0)} 个源成功")
    return raw_items, statuses, rss_feed_statuses


# 新源首次导入上限（借鉴 AIHOT initialBackfill：只收前 N 条、超龄不收，
# 防一次性导入历史内容刷屏；之后每次采集不受此限）
INITIAL_BACKFILL_LIMIT = 30
INITIAL_BACKFILL_MAX_AGE_DAYS = 90


def archive_items(archive: dict[str, dict[str, Any]], raw_items: list[RawItem],
                  now: datetime, archive_days: int,
                  known_sites: set[str] | None = None) -> dict[str, dict[str, Any]]:
    """新条目归入 archive（upsert），并裁剪超出保留窗口的旧归档。

    known_sites 传入采集前的存量 site_id 集合：首次出现的新源只收前
    INITIAL_BACKFILL_LIMIT 条、且发布时间不早于 INITIAL_BACKFILL_MAX_AGE_DAYS
    （存量列表里更早的旧文不再进来，防止新源接入当天刷屏）。
    """
    # 新源首导：按采集顺序逐源限额
    new_site_counts: dict[str, int] = {}
    accepted: list[RawItem] = []
    if known_sites is not None:
        for raw in raw_items:
            if raw.site_id in known_sites:
                accepted.append(raw)
                continue
            used = new_site_counts.get(raw.site_id, 0)
            if used >= INITIAL_BACKFILL_LIMIT:
                continue
            if raw.published_at and \
                    (now - raw.published_at) > timedelta(days=INITIAL_BACKFILL_MAX_AGE_DAYS):
                continue
            new_site_counts[raw.site_id] = used + 1
            accepted.append(raw)
        if new_site_counts:
            print(f"[INFO] 新源首导限额: "
                  f"{ {k: v for k, v in new_site_counts.items()} } (上限 {INITIAL_BACKFILL_LIMIT} 条/源)")
    else:
        accepted = raw_items

    for raw in accepted:
        title = raw.title.strip()
        url = normalize_url(raw.url)
        if not title or not url or not url.startswith("http"):
            continue
        item_id = make_item_id(raw.site_id, raw.source, title, url)
        existing = archive.get(item_id)
        if existing is None:
            archive[item_id] = {
                "id": item_id,
                "site_id": raw.site_id,
                "site_name": raw.site_name,
                "source": raw.source,
                "title": title,
                "url": url,
                "published_at": iso(raw.published_at),
                "first_seen_at": iso(now),
                "last_seen_at": iso(now),
            }
        else:
            existing["site_id"] = raw.site_id
            existing["site_name"] = raw.site_name
            existing["source"] = raw.source
            existing["title"] = title
            existing["url"] = url
            if raw.published_at and (raw.site_id == "opmlrss" or not existing.get("published_at")):
                existing["published_at"] = iso(raw.published_at)
            existing["last_seen_at"] = iso(now)

    keep_after = now - timedelta(days=archive_days)
    return {
        k: v for k, v in archive.items()
        if (parse_iso(v.get("last_seen_at")) or parse_iso(v.get("published_at")) or now) >= keep_after
    }


def collect_window_records(archive: dict[str, dict[str, Any]], now: datetime,
                            window_hours: int) -> list[dict[str, Any]]:
    """24h 窗口记录 — display_time 口径（72h内收录的慢推源仍算"今天"，
    超过72h的历史回填归位到原文发布日，防止旧文冒充新信号）。

    date_trusted（借鉴 AIHOT 旧文治理）：派生字段，标记条目是否有源端
    可信发布时间。本雷达多数列表源不供日期，故只做软标记不硬隔离
    （见 pick_cross_items 的实测说明）。
    """
    window_start = now - timedelta(hours=window_hours)
    out: list[dict[str, Any]] = []
    for record in archive.values():
        if _is_nav_pollution(record):
            continue
        ts = display_time(record)
        if ts and ts >= window_start:
            rec = dict(record)
            rec["date_trusted"] = bool(parse_iso(rec.get("published_at")))
            out.append(rec)
    return out


def score_and_persist(window_records: list[dict[str, Any]],
                      archive: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """窗口记录打分，并把核心打分字段增量写回 archive 记录。

    v3 Phase 1：打分结果持久化后，任意时窗的聚合/评测可直接读 archive，
    不必每轮全量重算；写入幂等（值未变化不写）。
    """
    scored = [add_cross_relevance_fields(item) for item in window_records]
    for item in scored:
        rec = archive.get(item.get("id"))
        if rec is None:
            continue
        for field in ("cross_score", "cross_label", "cross_sites", "cross_why"):
            if rec.get(field) != item.get(field):
                rec[field] = item.get(field)
    return scored


def pick_cross_items(scored_all: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """精选准入（pick_verdict 单一入口）+ 单源上限 + URL 去重。

    准入规则（2026-12 v3 Phase 0）：
    1) 非亚马逊平台内容门槛 0.60→0.75（eMAG/拼多多等内容与 UK/EU 卖家
       决策无关；亚马逊是本雷达的产品边界）；
    2) community 类源（知无不言等 UGC 论坛）整体退出精选：求助帖标题
       天然堆满平台/政策关键词，与新闻报道无法靠加分区分。
    单源上限 8 条防聚合站垄断精选。
    """
    community_site_ids = {s["site_id"] for s in BUILTIN_SOURCES if s.get("kind") == "community"}
    official_site_ids = {s["site_id"] for s in BUILTIN_SOURCES if s.get("kind") == "official"}
    items_cross: list[dict[str, Any]] = []
    undated_count = 0
    for item in scored_all:
        if not item.get("date_trusted", True):
            undated_count += 1
        eligible, threshold, reason = pick_verdict(item, community_site_ids, official_site_ids)
        if not eligible:
            item["cross_pick_reject"] = reason
            continue
        item["cross_threshold"] = threshold
        items_cross.append(item)

    items_cross.sort(key=lambda x: x.get("cross_score", 0), reverse=True)
    per_site_count: dict[str, int] = {}
    capped: list[dict[str, Any]] = []
    for item in items_cross:
        sid = str(item.get("site_id") or "unknown")
        if per_site_count.get(sid, 0) >= 8:
            continue
        per_site_count[sid] = per_site_count.get(sid, 0) + 1
        capped.append(item)
    if undated_count:
        # 软标记不挡精选：本雷达 93% 条目无源端发布时间（列表抓取不供日期，
        # 靠 first_seen 兜底新鲜度），硬隔离会抽干精选（实测 8→1 条）。
        # date_trusted=false 随产物下发，供前端/下游区分。
        print(f"[INFO] 无可信日期标记: {undated_count} 条带 date_trusted=false 入全量线")
    return dedupe_items(capped)


def enrich_and_stories(items_cross: list[dict[str, Any]], items_all: list[dict[str, Any]],
                       scored_all: list[dict[str, Any]], title_cache: dict[str, str],
                       output_dir: Path, now: datetime
                       ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """翻译增强 + 故事合并（含台账复现判定与标签回注）+ stories-merged.json 写盘。

    返回 (items_cross_enriched, items_all_enriched, items_all_raw_enriched, stories)。
    """
    # v3.1: 批量预翻译——三条线的未译英文标题一次性批量过 DeepL 进缓存，
    # 后续 enrich_items 全部缓存命中零网络（逐条请求会撞速率限制，见上）。
    _seen_titles: set[str] = set()
    _pending: list[str] = []
    for _it in (*items_cross, *items_all, *scored_all):
        _t = str(_it.get("title") or "")
        if _t and _t not in title_cache and not has_cjk(_t) and _t not in _seen_titles:
            _seen_titles.add(_t)
            _pending.append(_t)
    if _pending:
        _t_batch = time.monotonic()
        _batch = _translate_batch_deepl(_pending)
        title_cache.update(_batch)
        print(f"  [INFO] 批量预翻译: {len(_pending)} 条待译, DeepL 命中 {len(_batch)} "
              f"({time.monotonic() - _t_batch:.1f}s), 残余 {len(_pending) - len(_batch)} 走逐条回退")

    items_cross_enriched = enrich_items(items_cross, title_cache)
    items_all_enriched = enrich_items(items_all, title_cache)
    items_all_raw_enriched = enrich_items(scored_all, title_cache)

    stories: list[dict[str, Any]] = []
    try:
        # 故事合并：同一事件多源报道合并为故事线
        stories = merge_stories(items_all_enriched)
        from stories_merger import classify_stories, compute_heat
        # 事件热度（借鉴 AIHOT：48h 窗口 / 24h 半衰期 / 独立来源计一次）
        compute_heat(stories, now)
        # 台账复现判定: 30天窗口 new/update/repeat (老闻重炒不再占精选)
        imp_reg: dict[str, Any] = {}
        try:
            import json as _json, os as _os
            _reg_path = _os.environ.get("KJ_REGISTRY_PATH") or str(
                Path.home() / ".hermes" / "state" / "kj_story_registry.json")
            if _os.path.exists(_reg_path):
                imp_reg = _json.loads(open(_reg_path, encoding="utf-8").read())
            stories = classify_stories(stories, imp_reg)
            Path(_reg_path).parent.mkdir(parents=True, exist_ok=True)
            open(_reg_path, "w", encoding="utf-8").write(
                _json.dumps(imp_reg, ensure_ascii=False))
            _new = sum(1 for s2 in stories if s2.get("status") == "new")
            _rep = sum(1 for s2 in stories if s2.get("status") == "repeat")
            _upd = sum(1 for s2 in stories if s2.get("status") == "update")
            print(f"[INFO] 台账判定: new {_new} / update {_upd} / repeat {_rep} (台账 {len(imp_reg)} 条)")
        except Exception as e:
            print(f"[WARN] 台账判定失败(不影响主数据): {e}")
        # 台账标签回注：stories 线条目（items_all_enriched 同对象引用）拿到标签
        for _st in stories:
            _seen = {}
            _rok = _st.get('repeat_of')
            if _rok and _st.get('status') in ('update', 'repeat'):
                _seen = (imp_reg.get(_rok) or {}).get('seen') or {}
            for _it in _st.get('items', []):
                _it['story_status'] = _st.get('status', 'new')
                if _seen:
                    _it['story_seen'] = {d: (t or '')[:60]
                                         for d, t in sorted(_seen.items())[-5:]}
        # 精选线是 enrich_items 的独立拷贝：按 URL 把 story 标签回注到精选条目
        _url_status: dict[str, Any] = {}
        for _st in stories:
            for _it in _st.get('items', []):
                _u = _it.get('url')
                if _u and _u not in _url_status:
                    _url_status[_u] = (_it.get('story_status', 'new'),
                                       _it.get('story_seen') or {})
        for _it in items_cross_enriched:
            _hit = _url_status.get(_it.get('url'))
            if _hit:
                _it['story_status'] = _hit[0]
                if _hit[1]:
                    _it['story_seen'] = _hit[1]
        # stories 产物构建（v3 Phase 2）：前端下线自研聚类，改消费本产物统一口径。
        # items 按白名单投影瘦身（原全字段 412KB 无人消费；story 加 sites 市场
        # 标签与 primary 主条目，供前端市场过滤与渲染）
        payload_stories: list[dict[str, Any]] = []
        for st in stories:
            story_items = st.get("items", [])
            sites: list[str] = []
            for it in story_items:
                for s in (it.get("cross_sites") or []):
                    if s not in sites:
                        sites.append(s)
            payload_stories.append({
                "story_id": st.get("story_id"),
                "primary_title": st.get("primary_title"),
                "primary_url": st.get("primary_url"),
                "primary": slim_for_payload(st["primary"]) if st.get("primary") else None,
                "primary_site_id": st.get("primary_site_id"),
                "item_count": st.get("item_count"),
                "source_count": st.get("source_count"),
                "source_names": st.get("source_names"),
                "max_score": st.get("max_score"),
                "category": st.get("category"),
                "kind": st.get("kind"),
                "status": st.get("status") or "new",
                "sites": sites,
                "heat": st.get("heat"),
                "participant_count": st.get("participant_count"),
                "heat_trend": st.get("heat_trend"),
                "heat_badges": st.get("heat_badges"),
                "items": [slim_for_payload(it) for it in story_items],
                "earliest_time": st.get("earliest_time"),
                "latest_time": st.get("latest_time"),
            })
        stories_payload = {
            "generated_at": iso(now),
            "total_stories": len(stories),
            "total_items": len(items_all_enriched),
            "stories": payload_stories,
        }
        (output_dir / "stories-merged.json").write_text(
            json.dumps(stories_payload, ensure_ascii=False, indent=False), encoding="utf-8")
    except Exception as e:
        print(f"  [WARN] 故事合并失败(跳过): {e}")

    return items_cross_enriched, items_all_enriched, items_all_raw_enriched, stories


def dedupe_cross_by_story(items_cross: list[dict[str, Any]],
                          stories: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """精选池故事级去重：同故事只留最高分条目，并标注相关源数量。

    （原为 latest-24h.json 写盘后的二次收敛 hack；Phase 1 移到 emit 前，
    产物一次成稿。）

    v4：纯汇总稿故事（kind=roundup，全部成员是早报/合集类）不占精选版面
    ——借鉴 AIHOT ROUNDUP 规则，汇总稿挂事件、不单独成事件。
    """
    try:
        url_story: dict[str, str] = {}
        story_sources: dict[str, int] = {}
        story_kind: dict[str, str] = {}
        for story in stories:
            story_key = str(story.get("story_id") or "")
            if not story_key:
                continue
            story_sources[story_key] = max(1, int(story.get("source_count") or 1))
            story_kind[story_key] = story.get("kind") or "event"
            for story_item in story.get("items", []):
                story_url = story_item.get("url")
                if story_url:
                    url_story[story_url] = story_key

        seen_stories: set[str] = set()
        deduped_items: list[dict[str, Any]] = []
        roundup_skipped = 0
        for item in items_cross:
            matched = url_story.get(item.get("url") or "")
            if matched:
                if story_kind.get(matched) == "roundup":
                    item["cross_pick_reject"] = "roundup_story"
                    roundup_skipped += 1
                    continue
                if matched in seen_stories:
                    continue
                seen_stories.add(matched)
                if story_sources.get(matched, 1) > 1:
                    item["related_sources"] = story_sources[matched]
            deduped_items.append(item)
        removed = len(items_cross) - len(deduped_items)
        if removed:
            print(f"[INFO] 精选故事级去重: 合并 {removed} 条同事件重复报道"
                  + (f"（含 {roundup_skipped} 条纯汇总稿）" if roundup_skipped else ""))
        return deduped_items
    except Exception as e:
        print(f"  [WARN] 故事去重失败(主数据不受影响): {e}")
        return items_cross


# 产物条目字段白名单：前端(app.js)实际消费的字段。其余字段（id/first_seen_at/
# last_seen_at/cross_is_related/cross_pick_reject/cross_threshold/story_seen）
# 均为前端从不读取的死重。中文标题原本 title==title_zh 双写，一并去重。
# 实测：删 items_all 死数组 + 白名单裁剪，510KB → ≤250KB。
PAYLOAD_ITEM_FIELDS = (
    "site_id", "site_name", "source", "title", "title_zh", "url",
    "published_at", "date_trusted",
    "cross_score", "cross_label", "cross_dimension", "cross_sites",
    "cross_why", "cross_platforms", "cross_market_scores",
    "cross_signals", "cross_evidence",
    "story_status", "related_sources",
)


def slim_for_payload(item: dict[str, Any]) -> dict[str, Any]:
    """按白名单投影条目，中文标题去 title_zh 冗余。"""
    out = {k: item[k] for k in PAYLOAD_ITEM_FIELDS if k in item}
    if out.get("title_zh") == out.get("title"):
        out.pop("title_zh", None)
    # date_trusted 只在有疑点(False)时输出，正常条目不占字节
    if out.get("date_trusted", True):
        out.pop("date_trusted", None)
    return out


def bump_asset_cache(repo_root: Path) -> None:
    """按 assets 内容 hash 自动 bump index.html 的 ?v=（替代手动 bump）。

    CLAUDE.md 红线"改 JS/CSS 必 bump ?v="的自动化落地：hash 取内容前 8 位，
    内容不变 hash 不变，缓存失效天然正确。
    """
    index_path = repo_root / "index.html"
    if not index_path.exists():
        return
    html = index_path.read_text(encoding="utf-8")
    changed = False
    for rel in ("assets/app.js", "assets/styles.css"):
        src = repo_root / rel
        if not src.exists():
            continue
        digest = hashlib.sha256(src.read_bytes()).hexdigest()[:8]
        html_new = re.sub(rf"({re.escape(rel)}\?v=)[0-9a-f]+", rf"\g<1>{digest}", html)
        if html_new != html:
            html = html_new
            changed = True
            print(f"[INFO] cache bump: {rel} ?v={digest}")
    if changed:
        index_path.write_text(html, encoding="utf-8")


# ---------------------------------------------------------------------------
# 每日行动日报（v5，纯规则编排，不调模型）
# 借鉴 AIHOT 日报规则（一件事一条、老闻重炒降为快讯、头条取最高分）与
# crosspulse 结构（风险/机会分流、政策提醒），数据全部来自当日精选+故事线。
# 与 10:00「跨境政策-早报」cron 互补：本日报=覆盖面速览，政策早报=深读。
# ---------------------------------------------------------------------------

# 意图分组（v5 风险/机会分流）：标签级规则，不改打分口径
RISK_LABELS = {"policy_update", "compliance_deadline", "fee_logistics", "seller_action"}
OPP_LABELS = {"platform_trend", "listing_product", "advertising",
              "tiktok", "walmart", "temu"}
DIGEST_MAIN_ENTRIES = 5      # 正文：头条1 + 看点4
DIGEST_FLASH_ENTRIES = 8     # 快讯上限
DIGEST_POLICY_WINDOW_DAYS = 30  # 政策提醒：近 30 天内生效
DIGEST_POLICY_CANDIDATE_DAYS = 90  # 政策候选分发：近 90 天到期（与日历宽限口径一致）

_LABEL_ZH = {
    "policy_update": "政策", "compliance_deadline": "合规",
    "fee_logistics": "费用/物流", "seller_action": "行动",
    "platform_trend": "平台趋势", "listing_product": "运营",
    "advertising": "广告", "tiktok": "TikTok", "walmart": "Walmart",
    "temu": "Temu", "general": "资讯",
}


def classify_intent(label: str | None) -> str:
    """风险/机会分流：政策合规费用类=风险（要行动），趋势平台类=机会（可看）。"""
    lb = str(label or "")
    if lb in RISK_LABELS:
        return "风险"
    if lb in OPP_LABELS:
        return "机会"
    return ""


def build_daily_digest(items_cross: list[dict[str, Any]],
                       stories: list[dict[str, Any]],
                       scored_all: list[dict[str, Any]],
                       policy_calendar: list[dict[str, Any]],
                       now: datetime, sources_ok: int = 0,
                       policy_candidates: list[dict[str, Any]] | None = None,
                       ) -> dict[str, Any]:
    """纯规则编排每日行动日报。

    规则：
    - 正文（头条+看点）：非 repeat 条目按 (分数, 热度) 降序取前 N，一件事一条
    - 快讯：剩余条目一行式（含老闻重炒 repeat——不占正文版面）
    - 风险/机会：按 label 分流，各自取前 5 供扫读
    - 政策提醒：日历中近 30 天待生效条目
    - 政策候选：当日抽出的"待确认"条目随日报分发（省掉人工翻 JSON）
    不调用模型，条目全部带原文链接。
    """
    url_story: dict[str, dict[str, Any]] = {}
    for st in stories:
        for it in st.get("items", []):
            if it.get("url"):
                url_story[it["url"]] = st

    entries: list[dict[str, Any]] = []
    for it in items_cross:
        st = url_story.get(it.get("url") or "") or {}
        entries.append({
            "title": it.get("title_zh") or it.get("title") or "",
            "url": it.get("url") or "",
            "label": it.get("cross_label") or "general",
            "label_zh": _LABEL_ZH.get(it.get("cross_label") or "general", "资讯"),
            "score": float(it.get("cross_score") or 0),
            "why": it.get("cross_why") or "",
            "site_name": it.get("site_name") or it.get("site_id") or "",
            "sites": it.get("cross_sites") or [],
            "intent": classify_intent(it.get("cross_label")),
            "repeat": str(st.get("status") or "") == "repeat",
            "heat": st.get("heat") or 0,
            "participants": st.get("participant_count") or 1,
        })

    entries.sort(key=lambda e: (1 if e["repeat"] else 0,
                                -e["score"], -e["heat"]))
    non_repeat = [e for e in entries if not e["repeat"]]
    main = non_repeat[:DIGEST_MAIN_ENTRIES]
    flash = entries[len(main):len(main) + DIGEST_FLASH_ENTRIES]
    risk = [e for e in entries if e["intent"] == "风险"][:5]
    opp = [e for e in entries if e["intent"] == "机会"][:5]
    policy = [p for p in policy_calendar
              if 0 <= int(p.get("days_until") or 0) <= DIGEST_POLICY_WINDOW_DAYS]

    return {
        "generated_at": iso(now),
        "date": now.strftime("%Y-%m-%d"),
        "stats": {
            "raw_items": len(scored_all),
            "cross_items": len(items_cross),
            "stories": len(stories),
            "sources_ok": sources_ok,
        },
        "main": main,
        "flash": flash,
        "risk": risk,
        "opportunity": opp,
        "policy": policy,
        # 当日政策候选（待确认）：只推未入 seed 的 + 近 90 天内到期的
        # （与日历宽限口径一致，远期生效日期不进日报防刷屏）
        "policy_candidates": [
            c for c in (policy_candidates or [])
            if not c.get("in_seed")
            and _candidate_within_days(c, now, DIGEST_POLICY_CANDIDATE_DAYS)
        ],
    }


def _candidate_within_days(cand: dict[str, Any], now: datetime, days: int) -> bool:
    """候选日期是否落在 (今天, 今天+days] 内（解析失败按保留处理）。"""
    try:
        d = date.fromisoformat(str(cand.get("extracted_date") or ""))
    except ValueError:
        return True
    return (d - now.date()).days <= days


def render_daily_digest_md(digest: dict[str, Any]) -> str:
    """日报 Markdown 渲染（给群推送用，条目全部带链接）。"""
    st = digest["stats"]
    header = (f"**📡 跨境雷达日报 · {digest['date']}**\n"
              f"{st['sources_ok']} 源采集 · {st['raw_items']} 条信号 · "
              f"精选 {st['cross_items']} 条 · {st['stories']} 个事件")

    lines: list[str] = [header, ""]
    main = digest["main"]
    if main:
        lines.append("**🏠 头条与看点**")
        for i, e in enumerate(main):
            heat = f" · {e['participants']}源在说🔥" if e["participants"] > 1 else ""
            lines.append(f"**{i + 1}. {e['title']}**"
                         f"（{e['label_zh']} · {e['score']:.2f}分{heat}）")
            if e["why"]:
                lines.append(f"   {e['why']}")
            lines.append(f"   📎 {e['site_name']}：{e['url']}")
        lines.append("")
    flash = digest["flash"]
    if flash:
        lines.append("**🏃 快讯**")
        for e in flash:
            tag = "⏳" if e["repeat"] else "·"
            lines.append(f"- {tag} [{e['title']}]({e['url']})（{e['label_zh']}）")
        lines.append("")
    if digest["risk"]:
        lines.append("**🔴 风险关注**")
        for e in digest["risk"][:3]:
            lines.append(f"- {e['title']} ｜ {e['site_name']}")
        lines.append("")
    if digest["opportunity"]:
        lines.append("**🟢 机会观察**")
        for e in digest["opportunity"][:3]:
            lines.append(f"- {e['title']} ｜ {e['site_name']}")
        lines.append("")
    policy = digest["policy"]
    if policy:
        lines.append("**📋 政策提醒（近30天）**")
        for p in policy:
            days = int(p.get("days_until") or 0)
            when = "今日生效" if days <= 0 else f"{days}天后生效"
            lines.append(f"- {p['title']}（{p.get('effective_date')}，{when}）")
        lines.append("")
    cands = digest.get("policy_candidates") or []
    if cands:
        lines.append("**📥 政策候选（待确认，未入日历）**")
        for c in cands:
            lines.append(f"- {c['title']}（抽到日期 {c['extracted_date']}，{c['site_name']}）"
                         f"  来源：{c['url']}")
        lines.append("_确认属实的加进 data/policy-seed.json 即进日历与行动清单_")
        lines.append("")
    lines.append("—— 数据由跨境雷达自动生成，详见门户 https://Baodan168.github.io/kj-news-radar/")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="跨境电商新闻聚合")
    parser.add_argument("--output-dir", default="data", help="输出目录")
    parser.add_argument("--window-hours", type=int, default=24, help="时间窗口（小时）")
    parser.add_argument("--archive-days", type=int, default=21, help="归档保留天数")
    parser.add_argument("--rss-opml", default="", help="OPML文件路径")
    parser.add_argument("--rss-max-feeds", type=int, default=0, help="最大OPML源数（0=全部）")
    parser.add_argument("--bump-cache", action="store_true",
                        help="按 assets 内容 hash 自动 bump index.html 的 ?v=（替代手动 bump）")
    args = parser.parse_args()

    now = utc_now()
    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    archive_path = output_dir / "archive.json"
    latest_path = output_dir / "latest-24h.json"
    latest_all_path = output_dir / "latest-24h-all.json"
    status_path = output_dir / "source-status.json"
    title_cache_path = output_dir / "title-zh-cache.json"
    policy_path = output_dir / "policy-calendar.json"
    sources_path = output_dir / "sources.json"
    health_path = output_dir / "source-health.json"

    archive, title_cache = load_state(archive_path, title_cache_path, now)

    # 源生命周期：读健康历史 → 过滤连续零产出的禁用源（v3 Phase 4）
    health = load_source_health(health_path)
    active_sources, source_decisions = filter_disabled_sources(health, now)

    session = create_session()
    print("[INFO] 开始采集跨境新闻源...")
    t_collect = time.monotonic()
    raw_items, statuses, rss_feed_statuses = collect_sources(session, now, args, active_sources)
    collect_ms = int((time.monotonic() - t_collect) * 1000)

    # 存量站点集合（采集前的 archive 状态），传给新源首导限额
    known_sites = {str(rec.get("site_id")) for rec in archive.values() if rec.get("site_id")}
    archive = archive_items(archive, raw_items, now, args.archive_days,
                            known_sites=known_sites)
    window_records = collect_window_records(archive, now, args.window_hours)

    # 打分（含 archive 增量持久化）→ 精选准入 → 翻译/故事增强
    scored_all = score_and_persist(window_records, archive)
    items_cross = pick_cross_items(scored_all)
    items_all = dedupe_items(scored_all)

    t_enrich = time.monotonic()
    items_cross_enriched, items_all_enriched, items_all_raw_enriched, stories = \
        enrich_and_stories(items_cross, items_all, scored_all, title_cache, output_dir, now)
    enrich_ms = int((time.monotonic() - t_enrich) * 1000)
    print(f"[INFO] 跨境相关: {len(items_cross_enriched)} 条，全量: {len(items_all_enriched)} 条")
    print(f"[INFO] 阶段耗时: 采集 {collect_ms}ms | 翻译增强 {enrich_ms}ms")

    # 精选故事级去重（原 latest-24h 二次写盘点的前移）
    items_cross_final = dedupe_cross_by_story(items_cross_enriched, stories)

    # ── emit：全部产物先构建、后一次写盘（消灭双写 hack）─────────
    slim_payload = build_latest_payload(
        items_cross_final, items_all_raw_enriched, statuses, now,
        args.window_hours, len(archive), total_all_mode=len(items_all_enriched))
    slim_payload["all_mode_data_url"] = "data/latest-24h-all.json"
    slim_payload["source_tiers"] = build_source_tiers(statuses)
    slim_payload["total_stories"] = len(stories)

    all_payload = build_all_payload(
        items_all_raw_enriched, slim_payload["generated_at"],
        total_all_mode=len(items_all_enriched))

    latest_path.write_text(json.dumps(slim_payload, ensure_ascii=False, indent=False), encoding="utf-8")
    latest_all_path.write_text(json.dumps(all_payload, ensure_ascii=False, indent=False), encoding="utf-8")
    save_archive(archive, archive_path)
    save_title_cache(title_cache, title_cache_path)

    # 源状态
    failed = [s for s in statuses if not s.get("ok")]
    source_status = {
        "generated_at": iso(now),
        "sites": statuses,
        "failed_sites": failed,
        "successful_sites": len([s for s in statuses if s.get("ok")]),
        "fetched_raw_items": len(raw_items),
        "items_before_topic_filter": len(scored_all),
        "disabled_sites": source_decisions["disabled"],
        "probing_sites": source_decisions["probing"],
        "rss_opml": {
            "enabled": bool(args.rss_opml),
            "feed_count": len(rss_feed_statuses),
            "ok_feeds": len([f for f in rss_feed_statuses if f.get("ok")]),
        },
    }
    status_path.write_text(json.dumps(source_status, ensure_ascii=False, indent=False), encoding="utf-8")

    # 源健康历史（30 天窗口，含阶段耗时——慢源超时收紧的实测数据基础）
    health = update_source_health(health, statuses, now,
                                  {"collect_ms": collect_ms, "enrich_ms": enrich_ms})
    health_path.write_text(json.dumps(health, ensure_ascii=False, indent=False), encoding="utf-8")

    # 政策日历 + 源注册表产物（前端动态渲染来源标签/色调的唯一数据源）
    policy_calendar = generate_policy_calendar(now)
    policy_path.write_text(json.dumps(policy_calendar, ensure_ascii=False, indent=False), encoding="utf-8")
    sources_path.write_text(json.dumps(sources_payload(), ensure_ascii=False, indent=False), encoding="utf-8")

    # RSS feed.xml（story 级去重后的精选流，一次成稿不再变更）
    try:
        feed_xml = generate_feed_xml(items_cross_final, now)
        (output_dir / "feed.xml").write_text(feed_xml, encoding="utf-8")
    except Exception as e:
        print(f"  [WARN] RSS feed生成失败(跳过): {e}")

    # 政策候选清单（v5 P1-1）：从窗口条目规则抽取"政策+明确日期"作为待确认
    # 候选，不并入人工维护的日历（日历事实本体必须人工确认，见
    # generate_policy_calendar 的设计约定）
    policy_candidates: list[dict[str, Any]] = []
    try:
        policy_candidates = build_policy_candidates(window_records, now)
        (output_dir / "policy-candidates.json").write_text(
            json.dumps(policy_candidates, ensure_ascii=False, indent=False),
            encoding="utf-8")
        if policy_candidates:
            print(f"[INFO] 政策候选(待确认): {len(policy_candidates)} 条 → policy-candidates.json")
    except Exception as e:
        print(f"  [WARN] 政策候选生成失败(跳过): {e}")

    # 每日行动日报（v5 P0-1）：纯规则编排，json + markdown 双产物
    try:
        digest = build_daily_digest(items_cross_final, stories, scored_all,
                                    policy_calendar, now,
                                    sources_ok=source_status["successful_sites"],
                                    policy_candidates=policy_candidates)
        digest_md = render_daily_digest_md(digest)
        (output_dir / "daily-digest.json").write_text(
            json.dumps(digest, ensure_ascii=False, indent=False), encoding="utf-8")
        (output_dir / "daily-digest.md").write_text(digest_md, encoding="utf-8")
        print(f"[INFO] 每日行动日报: 头条 {len(digest['main'])} / 快讯 {len(digest['flash'])}"
              f" / 风险 {len(digest['risk'])} / 机会 {len(digest['opportunity'])}")
    except Exception as e:
        print(f"  [WARN] 日报生成失败(跳过): {e}")

    if args.bump_cache:
        bump_asset_cache(Path(__file__).resolve().parent.parent)

    print(f"[INFO] 输出写入 {output_dir}/")
    print(f"[INFO] 跨境信号: {slim_payload['total_items']} | 全量: {slim_payload['total_items_all_mode']} | 归档: {len(archive)}")
    print(f"[INFO] 故事合并: {len(stories)} 个故事")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
