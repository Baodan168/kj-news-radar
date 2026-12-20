#!/usr/bin/env python3
"""事件聚类 / 故事合并 — 把多源重复报道的同一事件聚合成"故事线"。

解决的问题: 管道此前只做 URL 去重, 同一事件被多个源各报一次, 用户在
时间线上看到 N 条重复信号。本模块把「标题相似 + 时间窗口内」的条目
合并为一条故事 (story)。

合并规则:
- 相似度: 标题分词后的 Jaccard 系数 >= similarity_threshold (默认 0.35)
  * 中文按 2 字符 bigram 分词 (CJK 连续段内滑窗)
  * 英文/数字按词分词 (等价于按空格分词后剥离标点)
  * 中英混排标题: CJK 段各自 bigram + 其余部分按词切分, 不跨段组词
- 时间窗口: 两条目的 event_time (published_at, 缺失回退 first_seen_at)
  间隔 <= window_hours (默认 24h) 才可能连边
- 链式合并: A~B 且 B~C (各边同时满足相似+窗口) => A/B/C 同一故事
  (union-find 单连通关聚类)
- 兜底不变量: 合并完成后若某故事的时间跨度 > window_hours, 按时间顺序
  贪心切分, 保证最终每个故事内条目跨度 <= window_hours

输出故事按 max_score 降序。纯标准库实现, 供 update_crossborder.py
等管道脚本直接 import:

    from stories_merger import merge_stories
    stories = merge_stories(items)          # items: list[dict]
"""
from __future__ import annotations

import hashlib
import re
from datetime import datetime, timedelta, timezone
from typing import Any

__all__ = ["merge_stories", "title_similarity", "classify_stories",
           "is_roundup_title", "compute_heat"]

# CJK 统一表意文字(含扩展A) + 假名 + 谚文, 覆盖中日韩标题
_CJK_RUN_RE = re.compile(r"[㐀-䶿一-鿿぀-ヿ가-힯]+")
_ASCII_WORD_RE = re.compile(r"[a-z0-9]+")

# 汇总稿信号（借鉴 AIHOT ROUNDUP 概念）：标题本身就是"多事件打包"的条目，
# 不单独成事件，只挂到它提到的具体事件下。
_ROUNDUP_RE = re.compile(
    r"(跨境|亚马逊)?(早报|晚报|日报|周报|月报|旬报)|"
    r"汇总|盘点|合集|一览|榜单|速览|快讯汇总|回顾|"
    r"roundup|digest|weekly digest|recap|top \d+|best of"
)

# 汇总稿挂事件时用的宽松阈值：它标题长、事件词密度低，
# 用主阈值 0.35 几乎永远挂不上，放宽到 0.18 后靠实体重合/同段词命中。
ROUNDUP_ATTACH_THRESHOLD = 0.18

# 排序哨兵: 无时间戳的条目排在最后
_TIME_MAX = datetime.max.replace(tzinfo=timezone.utc)


def _parse_time(value: Any) -> datetime | None:
    """解析 ISO 时间字符串 (容忍 Z 后缀/naive时间/常见变体), 统一转 UTC。"""
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        s = str(value).strip()
        if not s:
            return None
        dt = None
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            for fmt in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S",
                        "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
                try:
                    dt = datetime.strptime(s, fmt)
                    break
                except ValueError:
                    continue
        if dt is None:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _event_time(item: dict[str, Any]) -> datetime | None:
    """条目事件时间: published_at 优先, 缺失回退 first_seen_at。"""
    return _parse_time(item.get("published_at")) or _parse_time(item.get("first_seen_at"))


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _tokenize(title: str) -> frozenset[str]:
    """标题分词: CJK 连续段内 2 字符 bigram; 其余部分按 [a-z0-9]+ 切词。"""
    if not title:
        return frozenset()
    text = str(title).lower()
    tokens: set[str] = set()
    parts: list[str] = []
    pos = 0
    for m in _CJK_RUN_RE.finditer(text):
        parts.append(text[pos:m.start()])
        run = m.group()
        if len(run) == 1:
            tokens.add(run)
        else:
            tokens.update(run[i:i + 2] for i in range(len(run) - 1))
        pos = m.end()
    parts.append(text[pos:])
    for part in parts:
        tokens.update(_ASCII_WORD_RE.findall(part))
    return frozenset(tokens)


def _jaccard(a: frozenset[str], b: frozenset[str]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    if inter == 0:
        return 0.0
    return inter / (len(a) + len(b) - inter)


# ─────────────────────────────────────────────────────────────
# 实体重合度（v3 Phase 2 聚类 v2 第二信号，2026-12-12）
#
# 标题 Jaccard 对跨语言同事件报道失效："GPSR新规12月13日生效" 与
# "EU GPSR rules take effect on 13 December" token 零重合，纯 Jaccard
# 永远合并不了。实体集合把平台/政策/市场词与日期归一到 canonical key
# （"12月13日" 与 "13 December" → 同一 date:12-13），双信号互补。
# ─────────────────────────────────────────────────────────────

# 平台/政策/市场实体别名 → canonical key（中英写法归一）
_ENTITY_ALIASES: dict[str, str] = {
    "amazon": "plat:amazon", "亚马逊": "plat:amazon",
    "temu": "plat:temu", "shein": "plat:shein", "希音": "plat:shein",
    "tiktok": "plat:tiktok", "shopee": "plat:shopee", "虾皮": "plat:shopee",
    "lazada": "plat:lazada", "aliexpress": "plat:aliexpress", "速卖通": "plat:aliexpress",
    "ebay": "plat:ebay", "walmart": "plat:walmart", "沃尔玛": "plat:walmart",
    "ozon": "plat:ozon", "emag": "plat:emag", "拼多多": "plat:pdd",
    "etsy": "plat:etsy", "jumia": "plat:jumia",
    "mercadolibre": "plat:mlib", "美客多": "plat:mlib",
    "coupang": "plat:coupang", "allegro": "plat:allegro",
    "kaufland": "plat:kaufland", "fnac": "plat:fnac",
    # 政策/合规实体
    "gpsr": "pol:gpsr", "epr": "pol:epr", "vat": "pol:vat", "gst": "pol:gst",
    "ppwr": "pol:ppwr", "ukca": "pol:ukca", "deleg": "pol:deleg",
    "关税": "pol:tariff", "tariff": "pol:tariff", "合规": "pol:compliance",
    "compliance": "pol:compliance", "召回": "pol:recall", "recall": "pol:recall",
    "封号": "pol:suspension", "suspension": "pol:suspension", "下架": "pol:delist",
    "黑五": "evt:bf", "black friday": "evt:bf",
    "prime day": "evt:pd", "网一": "evt:cm", "cyber monday": "evt:cm",
    # 市场实体
    "英国站": "mkt:uk", "英区": "mkt:uk", "英国": "mkt:uk",
    "欧洲站": "mkt:eu", "欧区": "mkt:eu", "欧盟": "mkt:eu", "欧洲": "mkt:eu",
    "美国站": "mkt:us", "美区": "mkt:us", "美国": "mkt:us",
    "澳洲站": "mkt:au", "澳区": "mkt:au", "澳洲": "mkt:au", "澳大利亚": "mkt:au",
    "日本站": "mkt:jp", "日本": "mkt:jp", "德国站": "mkt:de", "德国": "mkt:de",
    "法国站": "mkt:fr", "法国": "mkt:fr",
}

# 日期实体：中文"12月22日"/"2026年11月" 与英文"December 22"/"22 December"
# 归一到同一 date 键，实现跨语言对齐
_DATE_CN_RE = re.compile(r"(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]")
_DATE_YM_CN_RE = re.compile(r"(\d{4})\s*年\s*(\d{1,2})\s*月")
_MONTH_EN = (r"jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|"
             r"jul(?:y)?|aug(?:ust)?|sep(?:t)?(?:ember)?|oct(?:ober)?|"
             r"nov(?:ember)?|dec(?:ember)?")
_DATE_EN1_RE = re.compile(rf"({_MONTH_EN})\s+(\d{{1,2}})", re.IGNORECASE)
_DATE_EN2_RE = re.compile(rf"(\d{{1,2}})\s+({_MONTH_EN})", re.IGNORECASE)
_MONTH_NUM = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}


def _month_num(month_name: str) -> int:
    return _MONTH_NUM.get(month_name.lower()[:3], 0)


def _entity_set(title: str) -> frozenset[str]:
    """标题实体集合：别名归一 + 日期跨语言归一。"""
    t = str(title or "").lower()
    if not t:
        return frozenset()
    ents: set[str] = set()
    for alias, canon in _ENTITY_ALIASES.items():
        if alias in t:
            ents.add(canon)
    for m in _DATE_CN_RE.finditer(t):
        ents.add(f"date:{int(m.group(1))}-{int(m.group(2))}")
    for m in _DATE_YM_CN_RE.finditer(t):
        ents.add(f"date:{m.group(1)}-{int(m.group(2))}")
    for m in _DATE_EN1_RE.finditer(t):
        ents.add(f"date:{_month_num(m.group(1))}-{int(m.group(2))}")
    for m in _DATE_EN2_RE.finditer(t):
        ents.add(f"date:{_month_num(m.group(2))}-{int(m.group(1))}")
    return frozenset(ents)


def _similar_enough(tokens_a: frozenset[str], tokens_b: frozenset[str],
                    ents_a: frozenset[str], ents_b: frozenset[str],
                    threshold: float) -> bool:
    """双信号连边判定：标题 Jaccard 主通道 + 实体重合辅通道。

    辅通道门槛：实体 Jaccard >= 0.5、token Jaccard >= 0.10、双边实体各 >=2，
    且必须共享至少一个 date: 实体。

    共享日期是辅通道的核心约束（追根因而非调参）：实测「同主题不同事件」
    与「跨语言同事件」的 j/ej 两个标量信号几乎相同（0.125/0.500 vs
    0.105/0.500），任何静态阈值都无法区分——唯一语义区分特征是
    「是否共享具体日期」。辅通道因此定位为专门修复「跨语言同日期
    事件对齐」缺口（中文"12月13日执行" vs 英文"13 December"），
    无日期的泛主题对齐仍交给主通道。
    """
    j = _jaccard(tokens_a, tokens_b)
    if j >= threshold:
        return True
    if len(ents_a) >= 2 and len(ents_b) >= 2:
        if not any(e.startswith("date:") for e in ents_a & ents_b):
            return False
        if _jaccard(ents_a, ents_b) >= 0.5 and j >= 0.10:
            return True
    return False


def title_similarity(title_a: str, title_b: str) -> float:
    """两个标题的 Jaccard 相似度 (公开辅助函数, 便于调用方调试阈值)。"""
    return _jaccard(_tokenize(title_a), _tokenize(title_b))


def _score(item: dict[str, Any]) -> float:
    try:
        return float(item.get("cross_score") or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _source_key(item: dict[str, Any]) -> str:
    return str(item.get("site_id") or item.get("site_name") or "unknown")


def is_roundup_title(title: str) -> bool:
    """标题是否为"多事件打包"的汇总稿（早报/周报/合集/roundup 类）。"""
    return bool(_ROUNDUP_RE.search(str(title or "")))


def merge_stories(
    items: list[dict[str, Any]],
    similarity_threshold: float = 0.35,
    window_hours: int = 24,
) -> list[dict[str, Any]]:
    """合并相似条目为故事线。返回按 max_score 降序的故事列表。"""
    if not items:
        return []

    n = len(items)
    # v3.1 跨语言聚类（修正版，双通道取并）：主通道保留原语言标题
    # （英文↔英文/中文↔中文不受翻译质量影响），新增译后中文标题为
    # 第二 Jaccard 通道——中英文源报道同一事件时任一通道过阈值即合并。
    # 首版只换成 title_zh 会丢英文主通道（实测 226→243 故事变多=合并退化）。
    # 实体辅通道保留原始标题：品牌/平台专名在原文里最稳定。
    tokens = [_tokenize(it.get("title") or "") for it in items]
    tokens_zh = [_tokenize(str(it.get("title_zh") or "")) for it in items]
    ents = [_entity_set(it.get("title") or "") for it in items]
    times = [_event_time(it) for it in items]
    is_roundup = [is_roundup_title(it.get("title") or "") for it in items]
    window = timedelta(hours=window_hours)

    # ---- union-find: 相似 且 在窗口内 => 连边; 链式传递 ----
    # 相似判定为双信号：标题 Jaccard 主通道 + 实体重合辅通道（v3 Phase 2）
    parent = list(range(n))

    def find(x: int) -> int:
        root = x
        while parent[root] != root:
            root = parent[root]
        while parent[x] != root:
            parent[x], x = root, parent[x]
        return root

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[max(ra, rb)] = min(ra, rb)

    for i in range(n):
        if not tokens[i]:
            continue
        for j in range(i + 1, n):
            if not tokens[j]:
                continue
            if times[i] and times[j] and abs(times[i] - times[j]) > window:
                continue
            # 汇总稿挂事件：一方是汇总稿一方是具体报道时放宽阈值，
            # 两边都是汇总稿维持主阈值（两个早报互相不该合并）
            thr = ROUNDUP_ATTACH_THRESHOLD if is_roundup[i] != is_roundup[j] \
                else similarity_threshold
            if _similar_enough(tokens[i], tokens[j], ents[i], ents[j], thr):
                union(i, j)
            elif (tokens_zh[i] and tokens_zh[j]
                  and _similar_enough(tokens_zh[i], tokens_zh[j], ents[i], ents[j],
                                      thr)):
                union(i, j)

    clusters: dict[int, list[int]] = {}
    for idx in range(n):
        clusters.setdefault(find(idx), []).append(idx)

    # ---- 兜底: 故事时间跨度 > window 时按时间贪心切分 ----
    # (链式合并可能让首尾条目间隔超过窗口; 无时间条目并入第一段)
    stories: list[dict[str, Any]] = []
    for members in clusters.values():
        timed = sorted((k for k in members if times[k] is not None),
                       key=lambda k: times[k])
        untimed = [k for k in members if times[k] is None]

        segments: list[list[int]] = []
        cur: list[int] = []
        cur_start: datetime | None = None
        for k in timed:
            t = times[k]
            if cur_start is None or (t - cur_start) <= window:
                cur.append(k)
                if cur_start is None:
                    cur_start = t
            else:
                segments.append(cur)
                cur, cur_start = [k], t
        segments.append(cur)
        segments[0].extend(untimed)

        for seg in segments:
            seg.sort(key=lambda k: (times[k] is None, times[k] or _TIME_MAX))
            seg_items = [items[k] for k in seg]

            # 主条目 = 最长标题(信息量最大); 同长取分高, 再取时间早
            primary = min(seg, key=lambda k: (
                -len(str(items[k].get("title") or "")),
                -_score(items[k]),
                times[k] or _TIME_MAX,
            ))
            primary_item = items[primary]
            primary_title = str(primary_item.get("title") or "")

            # 源去重按 site_id (缺失回退 site_name), 展示名用 site_name
            seen_sources: dict[str, str] = {}
            for k in seg:
                it = items[k]
                key = _source_key(it)
                if key not in seen_sources:
                    seen_sources[key] = str(it.get("site_name") or it.get("site_id") or key)

            seg_times = [times[k] for k in seg if times[k] is not None]
            # kind: roundup = 全部成员都是汇总稿（纯早报/合集不单独成事件，
            # 不进精选）；混有具体报道的事件归为 event
            all_roundup = all(is_roundup[k] for k in seg)
            stories.append({
                "story_id": hashlib.sha1(primary_title.encode("utf-8")).hexdigest()[:12],
                "primary_title": primary_title,
                "primary_url": primary_item.get("url"),
                "primary_site_id": primary_item.get("site_id"),
                # 主条目本体引用（v3 Phase 2：stories 产物需要 slim 后的主条目，
                # 避免消费方用 url 反查）
                "primary": primary_item,
                "item_count": len(seg),
                "source_count": len(seen_sources),
                "source_names": list(seen_sources.values()),
                "max_score": max(_score(it) for it in seg_items),
                "category": primary_item.get("cross_label"),
                "kind": "roundup" if all_roundup else "event",
                "items": seg_items,
                "earliest_time": _iso(min(seg_times)) if seg_times else None,
                "latest_time": _iso(max(seg_times)) if seg_times else None,
            })

    stories.sort(key=lambda s: (s["max_score"], s["source_count"], s["item_count"]),
                 reverse=True)
    return stories


# ---------------------------------------------------------------------------
# 事件热度（借鉴 AIHOT hot 算法 heat-v1：48h 窗口 / 24h 半衰期 / 独立来源计一次）
# ---------------------------------------------------------------------------

HEAT_WINDOW_HOURS = 48
HEAT_HALF_LIFE_HOURS = 24.0
HEAT_TREND_COMPARE_HOURS = 6.0


def _heat_contrib(age_hours: float) -> float:
    """半衰期衰减：每 24h 热度减半。"""
    return 2.0 ** (-age_hours / HEAT_HALF_LIFE_HOURS)


def compute_heat(stories: list[dict[str, Any]],
                 now: datetime | None = None) -> None:
    """就地给每个故事补充热度字段（热力学口径见模块顶部）。

    - heat: 48h 窗口内，每个独立来源只计一次，按该来源最新证据的距今时间
      做 24h 半衰期衰减后求和
    - participant_count: 48h 窗口内的独立来源数
    - heat_trend / heat_badges: 与 6 小时前的快照对比（对比窗口 54h：现在
      已掉出 48h 窗口但 6h 前还在的证据也计入快照），涨得快标 up/surge，
      6h 前有热度现在归零标 down，6h 内才出现的新证据标 new
    不改 stories 的排序（排序仍由 max_score 决定，热度是独立维度）。
    """
    now = now or datetime.now(timezone.utc)
    for st in stories:
        items = st.get("items", [])
        latest_by_source: dict[str, datetime] = {}
        prev_by_source: dict[str, datetime] = {}
        for it in items:
            t = _event_time(it)
            if t is None:
                continue
            age = (now - t).total_seconds() / 3600.0
            if age < 0:
                continue
            key = _source_key(it)
            if age <= HEAT_WINDOW_HOURS:
                if key not in latest_by_source or t > latest_by_source[key]:
                    latest_by_source[key] = t
            if HEAT_TREND_COMPARE_HOURS < age <= HEAT_WINDOW_HOURS + HEAT_TREND_COMPARE_HOURS:
                if key not in prev_by_source or t > prev_by_source[key]:
                    prev_by_source[key] = t

        heat = sum(_heat_contrib((now - t).total_seconds() / 3600.0)
                   for t in latest_by_source.values())
        heat_prev = sum(_heat_contrib(
            (now - t).total_seconds() / 3600.0 - HEAT_TREND_COMPARE_HOURS)
            for t in prev_by_source.values())

        participants = len(latest_by_source)
        if participants == 0 and heat_prev <= 0:
            st["heat"] = 0.0
            st["participant_count"] = 0
            st["heat_trend"] = "flat"
            st["heat_badges"] = []
            continue

        if heat <= 0:
            trend, badges = "down", []          # 6h 前有热度，现在掉出窗口
        elif heat_prev <= 0:
            trend, badges = "new", ["new"]      # 6h 内才出现的新证据
        else:
            ratio = heat / heat_prev
            if ratio >= 1.5:
                trend, badges = "up", ["surge", "rising"]
            elif ratio >= 1.2:
                trend, badges = "up", ["rising"]
            elif ratio <= 0.8:
                trend, badges = "down", []
            else:
                trend, badges = "flat", []

        st["heat"] = round(heat, 2)
        st["participant_count"] = participants
        st["heat_trend"] = trend
        st["heat_badges"] = badges


if __name__ == "__main__":
    now = datetime.now(timezone.utc)

    def ago(hours: float) -> str:
        return _iso(now - timedelta(hours=hours))

    def at_off(base_hours_ago: float, plus_hours: float) -> str:
        return _iso(now - timedelta(hours=base_hours_ago) + timedelta(hours=plus_hours))

    B = 8.0  # 基准: 8 小时前
    items: list[dict[str, Any]] = [
        # 故事A: 同一事件 3 源 + 1 条 published_at 缺失(回退 first_seen_at)
        {"title": "亚马逊宣布调整美国站FBA仓储费用标准", "site_id": "amz123",
         "site_name": "AMZ123", "url": "https://www.amz123.com/kx/a1",
         "published_at": ago(B), "first_seen_at": ago(B),
         "cross_score": 0.85, "cross_label": "policy_update"},
        {"title": "亚马逊宣布调整美国站FBA仓储费标准", "site_id": "cifnews",
         "site_name": "雨果跨境", "url": "https://www.cifnews.com/article/1001",
         "published_at": at_off(B, 1.0), "first_seen_at": at_off(B, 1.0),
         "cross_score": 0.72, "cross_label": "policy_update"},
        # 注: 不能放在恰好6.0h处 — 边界值会因测试执行耗时跨档, 必须放档位中间
        {"title": "美国站FBA仓储费用标准调整 亚马逊发布公告", "site_id": "amzdh",
         "site_name": "AMZDH", "url": "https://www.amzdh.com/kjtt/1001.html",
         "published_at": at_off(B, 2.5), "first_seen_at": at_off(B, 2.5),
         "cross_score": 0.66, "cross_label": "policy_update"},
        {"title": "亚马逊美国站FBA仓储费用新标准", "site_id": "wearesellers",
         "site_name": "知无不言", "url": "https://www.wearesellers.com/question/1001",
         "published_at": None, "first_seen_at": at_off(B, 1.0),
         "cross_score": 0.60, "cross_label": "policy_update"},
        # 故事B: 英文标题对 (英文按词分词)
        {"title": "Amazon raises FBA storage fees for US sellers", "site_id": "ecomengine",
         "site_name": "EcomEngine", "url": "https://www.ecomengine.com/blog/fba-fees",
         "published_at": at_off(B, 1.5), "first_seen_at": at_off(B, 1.5),
         "cross_score": 0.78, "cross_label": "platform_trend"},
        {"title": "Amazon announces FBA storage fee increase for US sellers",
         "site_id": "marketplace_pulse", "site_name": "Marketplace Pulse",
         "url": "https://www.marketplacepulse.com/articles/fba-fee-increase",
         "published_at": at_off(B, 2.5), "first_seen_at": at_off(B, 2.5),
         "cross_score": 0.70, "cross_label": "platform_trend"},
        # 故事C: 相似词头但不同事件 (日本站佣金 != 美国站仓储费), 应独立成故事。
        # 注意措辞避开共享骨架"宣布调整…站FBA…标准"——该骨架与条目2的Jaccard
        # 恰好=0.35会触发边界合并; 真实数据里这类"同框架不同市场"确实会被
        # ≥0.35规则合并, 属规格定义的行为。
        {"title": "亚马逊日本站FBA销售佣金费率上调", "site_id": "cifnews",
         "site_name": "雨果跨境", "url": "https://www.cifnews.com/article/1002",
         "published_at": at_off(B, 0.5), "first_seen_at": at_off(B, 0.5),
         "cross_score": 0.64, "cross_label": "policy_update"},
        # 故事D: 与条目1同标题但 50h 前 => 超出时间窗口, 不得并入故事A
        {"title": "亚马逊宣布调整美国站FBA仓储费用标准", "site_id": "amz123",
         "site_name": "AMZ123", "url": "https://www.amz123.com/kx/old",
         "published_at": ago(B + 50), "first_seen_at": ago(B + 50),
         "cross_score": 0.80, "cross_label": "policy_update"},
        # 故事E: 链式合并 — A~B(0.46), B~C(0.44), 但 A~C(0.26)<0.35, 仍应合成一个故事
        {"title": "欧盟GPSR新规12月1日正式生效", "site_id": "amz123",
         "site_name": "AMZ123", "url": "https://www.amz123.com/kx/g1",
         "published_at": at_off(B, 3.0), "first_seen_at": at_off(B, 3.0),
         "cross_score": 0.55, "cross_label": "compliance_deadline"},
        {"title": "GPSR新规12月1日生效卖家需自查", "site_id": "cifnews",
         "site_name": "雨果跨境", "url": "https://www.cifnews.com/article/1003",
         "published_at": at_off(B, 3.5), "first_seen_at": at_off(B, 3.5),
         "cross_score": 0.52, "cross_label": "compliance_deadline"},
        {"title": "卖家注意GPSR新规12月生效 需自查合规材料", "site_id": "ennews",
         "site_name": "亿恩网", "url": "https://www.ennews.com/article/1003",
         "published_at": at_off(B, 4.0), "first_seen_at": at_off(B, 4.0),
         "cross_score": 0.45, "cross_label": "compliance_deadline"},
        # 故事F: 跨语言同事件（中文 vs 英文 token 近零重合，靠实体重合辅通道合并）
        # 措辞避开故事E的共享骨架（新规/生效/自查），防止主通道 0.35 线误连
        {"title": "德国站GPSR合规检查定于12月13日执行", "site_id": "amz123",
         "site_name": "AMZ123", "url": "https://www.amz123.com/kx/g2",
         "published_at": at_off(B, 1.0), "first_seen_at": at_off(B, 1.0),
         "cross_score": 0.71, "cross_label": "compliance_deadline"},
        {"title": "EU GPSR rules take effect on 13 December", "site_id": "opss_uk",
         "site_name": "UK 产品安全局", "url": "https://x/g3",
         "published_at": at_off(B, 2.0), "first_seen_at": at_off(B, 2.0),
         "cross_score": 0.75, "cross_label": "compliance_deadline"},
    ]

    print("== 链式相似度验证 ==")
    s_12 = title_similarity(items[8]["title"], items[9]["title"])
    s_23 = title_similarity(items[9]["title"], items[10]["title"])
    s_13 = title_similarity(items[8]["title"], items[10]["title"])
    print(f"  t1~t2={s_12:.3f} (>=0.35)  t2~t3={s_23:.3f} (>=0.35)  t1~t3={s_13:.3f} (<0.35)")
    assert s_12 >= 0.35 and s_23 >= 0.35 and s_13 < 0.35, "链式测试数据前提不成立"

    print("== merge_stories ==")
    stories = merge_stories(items)
    print(f"  输入 {len(items)} 条 -> 合并为 {len(stories)} 个故事")
    for s in stories:
        print(f"  [{s['story_id']}] {s['item_count']}条/{s['source_count']}源 "
              f"score={s['max_score']:.2f} cat={s['category']} "
              f"src={s['source_names']} | {s['primary_title'][:32]}")

    assert len(stories) == 6, f"应为6个故事, 实得{len(stories)}"

    story_a = next(s for s in stories if s["item_count"] == 4)
    assert story_a["source_count"] == 4, story_a["source_count"]
    assert set(story_a["source_names"]) == {"AMZ123", "雨果跨境", "AMZDH", "知无不言"}
    assert story_a["max_score"] == 0.85
    assert story_a["category"] == "policy_update"
    assert story_a["primary_title"] == "美国站FBA仓储费用标准调整 亚马逊发布公告"  # 最长标题为主
    assert story_a["primary_site_id"] == "amzdh"
    assert story_a["story_id"] == hashlib.sha1(
        story_a["primary_title"].encode("utf-8")).hexdigest()[:12]
    assert story_a["earliest_time"] == ago(B)
    assert story_a["latest_time"] == at_off(B, 2.5)
    assert any(it.get("published_at") is None for it in story_a["items"]), \
        "published_at=None 的条目应经 first_seen_at 并入故事A"

    story_e = next(s for s in stories if s["item_count"] == 3
                   and all("GPSR" in it["title"] for it in s["items"]))
    assert story_e["primary_title"].startswith("卖家注意"), \
        f"主条目应取最长标题, 实得: {story_e['primary_title']}"
    assert story_e["item_count"] == 3 and story_e["source_count"] == 3, "链式合并失败"

    story_b = next(s for s in stories if s["primary_title"].startswith("Amazon"))
    assert story_b["item_count"] == 2, "英文标题对未合并"

    story_d = next(s for s in stories if s["item_count"] == 1
                   and s["primary_title"].startswith("亚马逊宣布调整美国站"))
    assert story_d["primary_url"].endswith("/old"), "超窗口旧条目不应并入故事A"

    story_c = next(s for s in stories if "日本站" in s["primary_title"])
    assert story_c["item_count"] == 1, "不同事件(日本站佣金)不应并入故事A"
    assert title_similarity(items[1]["title"], items[6]["title"]) < 0.35

    # 故事F: 跨语言对（实体重合辅通道合并；主标题最长者为英文条目）
    story_f = next(s for s in stories if "13 December" in s["primary_title"])
    assert story_f["item_count"] == 2, "跨语言同事件未通过实体通道合并"
    assert story_f["source_count"] == 2
    assert story_f["primary"]["title"].startswith("EU GPSR")
    assert story_f["primary"]["url"] == "https://x/g3"
    # 主通道不误并：日期不同(12-1 vs 12-13)的事件不得链式并入故事E
    story_e_f = [s for s in stories if "GPSR" in str(s["primary_title"])
                 or any("GPSR" in str(i["title"]) for i in s["items"])]
    assert sum(s["item_count"] for s in story_e_f) == 5, \
        f"GPSR 相关故事应共5条(E3+F2), 实得 {sum(s['item_count'] for s in story_e_f)}"

    assert [s["max_score"] for s in stories] == sorted(
        [s["max_score"] for s in stories], reverse=True), "故事未按 max_score 降序"

    # 空输入 / 单条边界
    assert merge_stories([]) == []
    single = merge_stories([{"title": "单独一条", "site_id": "amz123",
                             "url": "https://x/1", "published_at": ago(1.0),
                             "cross_score": 0.9, "cross_label": "general"}])
    assert len(single) == 1 and single[0]["item_count"] == 1

    # ---- ROUNDUP：汇总稿挂事件，不单独成事件 ----
    print("== roundup 检测 ==")
    ru_items = [
        # 汇总稿应挂到下面的具体事件故事里
        {"title": "跨境早报：亚马逊美国站FBA仓储费用调整与物流新规", "site_id": "amz123",
         "site_name": "AMZ123", "url": "https://x/ru1",
         "published_at": at_off(B, 1.0), "first_seen_at": at_off(B, 1.0),
         "cross_score": 0.62, "cross_label": "policy_update"},
        {"title": "亚马逊宣布调整美国站FBA仓储费用标准", "site_id": "amzdh",
         "site_name": "AMZDH", "url": "https://x/ru2",
         "published_at": at_off(B, 0.5), "first_seen_at": at_off(B, 0.5),
         "cross_score": 0.85, "cross_label": "policy_update"},
        # 纯汇总稿：无具体事件可挂，单独成故事但 kind=roundup
        {"title": "跨境日报：本周跨境要闻大盘点", "site_id": "cifnews",
         "site_name": "雨果跨境", "url": "https://x/ru3",
         "published_at": at_off(B, 2.0), "first_seen_at": at_off(B, 2.0),
         "cross_score": 0.55, "cross_label": "general"},
    ]
    assert is_roundup_title(ru_items[0]["title"]) and is_roundup_title(ru_items[2]["title"])
    assert not is_roundup_title(ru_items[1]["title"]), "具体报道不应被判为汇总稿"
    ru_stories = merge_stories(ru_items)
    assert len(ru_stories) == 2, f"早报应挂到事件故事, 应剩2个故事, 实得{len(ru_stories)}"
    ru_event = next(s for s in ru_stories if s["item_count"] == 2)
    assert not is_roundup_title(ru_event["primary_title"]) or \
        any(not is_roundup_title(it["title"]) for it in ru_event["items"])
    assert ru_event["kind"] == "event", "挂了具体报道的故事应为 event"
    ru_only = next(s for s in ru_stories if s["item_count"] == 1)
    assert ru_only["kind"] == "roundup", "纯汇总稿故事应标 roundup"
    # 两个互不相干的早报不得互相合并（同为 roundup 维持主阈值）
    two_ru = merge_stories([
        {"title": "跨境早报：亚马逊FBA费用调整", "site_id": "a", "url": "https://x/1",
         "published_at": at_off(B, 1.0), "first_seen_at": at_off(B, 1.0),
         "cross_score": 0.6, "cross_label": "general"},
        {"title": "跨境早报：欧盟GPSR合规新规盘点", "site_id": "b", "url": "https://x/2",
         "published_at": at_off(B, 1.5), "first_seen_at": at_off(B, 1.5),
         "cross_score": 0.6, "cross_label": "general"},
    ])
    assert len(two_ru) == 2, f"两个不相干早报不应合并, 实得{len(two_ru)}"
    assert all(s["kind"] == "roundup" for s in two_ru)

    # ---- 热度：48h 窗口 / 24h 半衰期 / 独立来源计一次 / 6h 趋势 ----
    print("== compute_heat ==")
    heat_items = [
        # 事件1：2 源，证据 4h 前 → heat=2×0.5^(4/24)≈1.78，6h 前无证据→new
        {"title": "亚马逊美国站FBA费用调整", "site_id": "amz123", "site_name": "AMZ123",
         "url": "https://x/h1", "published_at": ago(4), "first_seen_at": ago(4),
         "cross_score": 0.8, "cross_label": "policy_update"},
        {"title": "亚马逊美国站FBA费用调整", "site_id": "cifnews", "site_name": "雨果跨境",
         "url": "https://x/h2", "published_at": ago(4.5), "first_seen_at": ago(4.5),
         "cross_score": 0.7, "cross_label": "policy_update"},
        # 事件2：2 源，证据 20h 前 → 稳定衰减比值 2^(-6/24)≈0.84，未掉出窗口算 flat
        {"title": "欧盟GPSR合规新规生效", "site_id": "amzdh", "site_name": "AMZDH",
         "url": "https://x/h3", "published_at": ago(20), "first_seen_at": ago(20),
         "cross_score": 0.7, "cross_label": "compliance_deadline"},
        {"title": "欧盟GPSR合规新规生效", "site_id": "ennews", "site_name": "亿恩网",
         "url": "https://x/h4", "published_at": ago(20.5), "first_seen_at": ago(20.5),
         "cross_score": 0.6, "cross_label": "compliance_deadline"},
        # 事件4：证据 50h 前 → 现掉出 48h 窗口，6h 前快照还有热度 → down
        {"title": "亚马逊欧洲站VAT申报新规发布", "site_id": "t4", "site_name": "T4",
         "url": "https://x/h6", "published_at": ago(50), "first_seen_at": ago(50),
         "cross_score": 0.6, "cross_label": "policy_update"},
        # 事件3：55h 前的旧事 → 超出对比窗口，零热度
        {"title": "亚马逊日本站佣金费率上调", "site_id": "t3", "site_name": "T3",
         "url": "https://x/h5", "published_at": ago(55), "first_seen_at": ago(55),
         "cross_score": 0.6, "cross_label": "policy_update"},
    ]
    h_stories = merge_stories(heat_items)
    compute_heat(h_stories, now)
    for s in h_stories:
        print(f"  [{s['primary_title'][:20]}] heat={s['heat']} "
              f"participants={s['participant_count']} trend={s['heat_trend']}")
    st1 = next(s for s in h_stories if "FBA费用" in s["primary_title"])
    assert abs(st1["heat"] - 2 * 2 ** (-4.5 / 24)) < 0.2, f"事件1 热度算错: {st1['heat']}"
    assert st1["participant_count"] == 2
    assert st1["heat_trend"] == "new", f"6h 前无证据应为 new: {st1['heat_trend']}"
    st2 = next(s for s in h_stories if "GPSR" in s["primary_title"])
    assert st2["heat_trend"] == "flat", f"20h 稳定衰减应为 flat: {st2['heat_trend']}"
    assert st2["participant_count"] == 2
    st4 = next(s for s in h_stories if "VAT" in s["primary_title"])
    assert st4["heat_trend"] == "down", f"掉出 48h 窗口应为 down: {st4['heat_trend']}"
    assert st4["heat"] == 0.0 and st4["participant_count"] == 0
    st3 = next(s for s in h_stories if "日本站" in s["primary_title"])
    assert st3["heat"] == 0.0 and st3["participant_count"] == 0, "超 54h 对比窗口应零热度"

    print("ALL TESTS PASSED")

# ---------- 台账复现判定 (2026-12-04 全面升级) ----------
# 对照 2026 新闻雷达共识: "是否同一事件"是推理问题; 跨日重复报道用 30 天
# 台账识别 new/update/repeat, 老闻重炒(repeat)不再占据精选版面。
# 纯标准库; registry 持久化由调用方(update_crossborder.py)负责。

def classify_stories(
    stories: list[dict[str, Any]],
    registry: dict[str, Any],
    similarity_threshold: float = 0.35,
    evolve_threshold: float = 0.60,
    window_days: int = 30,
) -> list[dict[str, Any]]:
    """用 30 天台账给每个故事打 new/update/repeat 标签, 并回写台账。

    registry 结构: {key: {"titles": [...≤3条样本], "first": "YYYY-MM-DD",
                          "last": "YYYY-MM-DD", "count": n,
                          "seen": {"YYYY-MM-DD": "当日标题", ...≤10条, 逐日事件历史}}}
    判定: 与台账样本最大 Jaccard >= 0.35 视为同一事件;
          相似度 < 0.60 (标题明显演进) => update, 否则 repeat。
    返回 stories(原对象就地加 status/prev_count 字段)。"""
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    entries = list(registry.items())
    for st in stories:
        toks = _tokenize(st.get("primary_title") or "")
        best_key, best_sim = None, 0.0
        if toks:
            for key, ent in entries:
                # v3.1: 排除"今天首次入库"的条目——同日重跑时事件匹配今天的自己
                # = 伪 repeat（实测连跑 4 次 242 故事全变 repeat，前端精选被清空）。
                # 复发语义要求"前一天之前见过"，与 kj_registry_matches.py 预筛一致。
                if (ent.get("first") or today) >= today:
                    continue
                sim = max((title_similarity(st.get("primary_title") or "", t)
                           for t in ent.get("titles", [])), default=0.0)
                if sim > best_sim:
                    best_key, best_sim = key, sim
        if best_sim >= similarity_threshold and best_key:
            st["status"] = "update" if best_sim < evolve_threshold else "repeat"
            st["repeat_of"] = best_key
            ent = registry[best_key]
            st["prev_count"] = ent.get("count", 1)
            ent["count"] = ent.get("count", 1) + 1
            ent["last"] = today
            seen = ent.setdefault("seen", {})
            seen[today] = st.get("primary_title") or ""
            if len(seen) > 10:
                for _d in sorted(seen)[:-10]:
                    seen.pop(_d, None)
            titles = ent.setdefault("titles", [])
            if st.get("primary_title") and st["primary_title"] not in titles:
                titles.append(st["primary_title"])
                del titles[:-3]
        else:
            st["status"] = "new"
            key = hashlib.sha1((st.get("primary_title") or "").encode("utf-8")).hexdigest()[:12]
            registry[key] = {"titles": [st.get("primary_title") or ""],
                             "first": today, "last": today, "count": 1,
                             "seen": {today: st.get("primary_title") or ""}}
            st["repeat_of"] = key
    # 修剪: last 超过窗口的台账条目删除
    cutoff = (datetime.now(timezone.utc) - timedelta(days=window_days)).strftime("%Y-%m-%d")
    for key in [k for k, v in registry.items() if v.get("last", "") < cutoff]:
        del registry[key]
    return stories
