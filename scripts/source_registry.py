#!/usr/bin/env python3
"""源注册表 — kj-news-radar 信息源的唯一事实源（single source of truth）。

历史问题：一个源的元数据散落 6 处——update_crossborder.py 的
BUILTIN_SOURCES / FETCH_FUNC_MAP / TIER_MAP，cross_relevance.py 的
SOURCE_PRIORS / SOURCE_SITE_HINTS / MARKET_SOURCE_PRIORS，前端 app.js 的
SOURCE_KINDS。加/删/调一个源要同步改 3 个文件，漏改任何一处就静默漂移
（2026-10-23 批 8 个源的前端 tone 与 tier 就全部漏配过）。

现在：源的一切属性在这里定义一次，各消费方从注册表派生：
- update_crossborder.py：BUILTIN_SOURCES / FETCH_FUNC_MAP / tier / kind 集合
- cross_relevance.py：SOURCE_PRIORS / SOURCE_SITE_HINTS / MARKET_SOURCE_PRIORS
- 前端 app.js：消费管线 emit 的 data/sources.json（动态渲染）

字段：
- site_id / site_name / kind / fetcher：采集身份与展示名
- prior：全局打分先验（cross_relevance.SOURCE_PRIORS 口径，0=无先验，
  历史上 sp_api/gs_amazon/amazon_seller_blog/amzdh 四源从未设置先验，
  保持现状显式置 0，调权留给 Phase 2 打分引擎）
- markets：市场硬关联（detect_market_sites 的 SOURCE_SITE_HINTS 口径，
  本土媒体内容天然面向该市场）
- market_priors：市场视角先验（MARKET_SOURCE_PRIORS 口径，只写非零项）
- label：前端来源筛选器展示名（省略时用 site_name）

tier 不设独立字段：tier = {official: 1, community: 3}.get(kind, 2)。
原 TIER_MAP 与该映射全量核对 100% 一致，派生消除"官方源忘配 tier"漂移。
"""

from __future__ import annotations

from typing import Any

TIER_BY_KIND: dict[str, int] = {"official": 1, "community": 3}

# ── 中国法定假期供给缺口窗口（源生命周期豁免用，2026-12-13 v3.1）──────
# 中文源在春节前后集体停更 3-6 周（Pitfall 63），连续 7 天零产出禁用逻辑
# 会把整批健康源误禁、节后还要等 7 天一轮的探测恢复。窗口 = 经验证的
# 供应链断供期（不是法定假期本身）：2027 春节正初一 2027-02-06（国务院
# 官方假 2/5-2/13），工厂实际 1 月中旬起减产停产、2/20-3/6 复工爬坡
# （Seko/Loadstar/ESG 多源一致）。只登记已核实窗口；国庆/五一单段 ≤8 天
# 构不成 7 天 streak，无需豁免。
CN_SUPPLY_GAP_WINDOWS: list[tuple[str, str]] = [
    ("2027-01-15", "2027-03-08"),
]
# 受影响源：内容生产在中国大陆的中文源（工厂放假 → 内容停更）
CN_HOLIDAY_SENSITIVE_IDS: frozenset[str] = frozenset({
    "amz123", "amzdh", "cifnews", "ennews", "kjds365", "wearesellers",
    "gs_amazon", "baijing",
})


def in_cn_supply_gap(day: str) -> bool:
    """日期(YYYY-MM-DD)是否落在已登记的中国供给缺口窗口内。"""
    return any(start <= day <= end for start, end in CN_SUPPLY_GAP_WINDOWS)


SOURCES: list[dict[str, Any]] = [
    # ── 官方一手（kind=official → Tier 1）────────────────────────
    dict(site_id="amazon_newsroom", site_name="Amazon Newsroom", kind="official",
         fetcher="fetch_amazon_newsroom", prior=0.20, markets=[],
         market_priors={"uk": 0.15, "eu": 0.10, "au": 0.10, "us": 0.18},
         label="亚马逊新闻"),
    dict(site_id="sp_api", site_name="SP-API Changelog", kind="official",
         fetcher="fetch_sp_api_changelog", prior=0.0, markets=[],
         market_priors={"uk": 0.15, "us": 0.15}, label="SP-API"),
    dict(site_id="gs_amazon", site_name="全球开店", kind="official",
         fetcher="fetch_gs_amazon_cn", prior=0.0, markets=[],
         market_priors={"uk": 0.10, "eu": 0.10}, label="全球开店"),
    dict(site_id="amazon_seller_blog", site_name="Amazon卖家博客", kind="official",
         fetcher="fetch_amazon_seller_blog", prior=0.0, markets=[],
         market_priors={"uk": 0.15, "us": 0.15}, label="Amazon博客"),
    dict(site_id="amalert", site_name="Amalert UK", kind="official",
         fetcher="fetch_amalert", prior=0.20, markets=["uk"],
         market_priors={"uk": 0.30}, label="Amalert UK"),
    dict(site_id="about_amazon_uk", site_name="Amazon UK 新闻", kind="official",
         fetcher="fetch_about_amazon_uk", prior=0.20, markets=["uk"],
         market_priors={"uk": 0.20}, label="Amazon UK官方"),
    dict(site_id="hmrc_uk", site_name="HMRC 官方", kind="official",
         fetcher="fetch_hmrc_uk", prior=0.20, markets=["uk"],
         market_priors={"uk": 0.35}, label="HMRC 官方"),
    dict(site_id="eu_taxud", site_name="EU 关税税务总司", kind="official",
         fetcher="fetch_eu_taxud", prior=0.20, markets=["eu"],
         market_priors={"eu": 0.30}, label="EU关税税务"),
    dict(site_id="eu_single_market", site_name="EU 单一市场总司", kind="official",
         fetcher="fetch_eu_single_market", prior=0.20, markets=["eu"],
         market_priors={"eu": 0.30}, label="EU单一市场"),
    dict(site_id="opss_uk", site_name="UK 产品安全局", kind="official",
         fetcher="fetch_opss_uk", prior=0.20, markets=["uk"],
         market_priors={"uk": 0.30}, label="英国产品安全"),
    # ── 行业媒体（kind=industry → Tier 2）────────────────────────
    dict(site_id="ecomengine", site_name="EcomEngine", kind="industry",
         fetcher="fetch_ecomengine", prior=0.10, markets=[],
         market_priors={"uk": 0.08}, label="EcomEngine"),
    dict(site_id="ecommercenews", site_name="Ecommerce News Europe", kind="industry",
         fetcher="fetch_ecommercenews", prior=0.20, markets=[],
         market_priors={"uk": 0.10, "eu": 0.20},
         label="Ecommerce News Europe"),
    dict(site_id="channelx", site_name="ChannelX", kind="industry",
         fetcher="fetch_channelx", prior=0.20, markets=[],
         market_priors={"uk": 0.10, "eu": 0.10, "au": 0.12, "us": 0.10},
         label="ChannelX"),
    dict(site_id="marketplace_pulse", site_name="Marketplace Pulse", kind="industry",
         fetcher="fetch_marketplace_pulse", prior=0.20, markets=[],
         market_priors={"uk": 0.12, "eu": 0.12, "au": 0.12, "us": 0.15},
         label="Marketplace Pulse"),
    dict(site_id="tamebay", site_name="TameBay", kind="industry",
         fetcher="fetch_tamebay", prior=0.15, markets=["uk"],
         market_priors={"uk": 0.25}, label="TameBay"),
    dict(site_id="retailtimes_uk", site_name="Retail Times UK", kind="industry",
         fetcher="fetch_retailtimes_uk", prior=0.10, markets=["uk"],
         market_priors={"uk": 0.20}, label="Retail Times UK"),
    dict(site_id="logisticsmanager_uk", site_name="Logistics Manager UK", kind="industry",
         fetcher="fetch_logisticsmanager_uk", prior=0.10, markets=["uk"],
         market_priors={"uk": 0.15}, label="英国物流"),
    dict(site_id="ecommercenews_nl", site_name="EcommerceNews NL", kind="industry",
         fetcher="fetch_ecommercenews_nl", prior=0.15, markets=["eu"],
         market_priors={"eu": 0.25}, label="EcommerceNews NL"),
    dict(site_id="jdn_fr", site_name="JDN Retail", kind="industry",
         fetcher="fetch_jdn_fr", prior=0.15, markets=["eu"],
         market_priors={"eu": 0.30}, label="法国电商"),
    dict(site_id="ecommercemag_fr", site_name="EcommerceMag FR", kind="industry",
         fetcher="fetch_ecommercemag_fr", prior=0.10, markets=["eu"],
         market_priors={"eu": 0.25}, label="法国电商"),
    dict(site_id="t3n_de", site_name="t3n E-Commerce", kind="industry",
         fetcher="fetch_t3n_de", prior=0.10, markets=["eu"],
         market_priors={"eu": 0.15}, label="t3n德国"),
    dict(site_id="emarketing_fr", site_name="E-Marketing FR", kind="industry",
         fetcher="fetch_emarketing_fr", prior=0.10, markets=["eu"],
         market_priors={"eu": 0.20}, label="法国电商营销"),
    dict(site_id="insideretail_au", site_name="Inside Retail AU", kind="industry",
         fetcher="fetch_insideretail_au", prior=0.15, markets=["au"],
         market_priors={"au": 0.30}, label="澳洲零售媒体"),
    dict(site_id="internetretailing_au", site_name="Internet Retailing AU", kind="industry",
         fetcher="fetch_internetretailing_au", prior=0.15, markets=["au"],
         market_priors={"au": 0.28}, label="澳洲电商"),
    dict(site_id="smartcompany_au", site_name="SmartCompany AU", kind="industry",
         fetcher="fetch_smartcompany_au", prior=0.05, markets=["au"],
         market_priors={"au": 0.25}, label="SmartCompany AU"),
    dict(site_id="retailbiz_au", site_name="RetailBiz AU", kind="industry",
         fetcher="fetch_retailbiz_au", prior=0.10, markets=["au"],
         market_priors={"au": 0.22}, label="RetailBiz AU"),
    dict(site_id="insidefmcg_au", site_name="Inside FMCG AU", kind="industry",
         fetcher="fetch_insidefmcg_au", prior=0.10, markets=["au"],
         market_priors={"au": 0.15}, label="澳洲快消零售"),
    dict(site_id="dynamicbiz_au", site_name="Dynamic Business AU", kind="industry",
         fetcher="fetch_dynamicbiz_au", prior=0.05, markets=["au"],
         market_priors={"au": 0.10}, label="澳洲中小企业"),
    dict(site_id="modernretail_us", site_name="Modern Retail", kind="industry",
         fetcher="fetch_modernretail_us", prior=0.10, markets=["us"],
         market_priors={"us": 0.45}, label="Modern Retail"),
    # ── 聚合站（kind=aggregate → Tier 2）──────────────────────────
    dict(site_id="amz123", site_name="AMZ123", kind="aggregate",
         fetcher="fetch_amz123", prior=0.15, markets=[],
         market_priors={"uk": 0.08, "eu": 0.08, "au": 0.10, "us": 0.08},
         label="AMZ123"),
    dict(site_id="amzdh", site_name="AMZDH", kind="aggregate",
         fetcher="fetch_amzdh", prior=0.0, markets=[],
         market_priors={"uk": 0.08, "eu": 0.08, "au": 0.10, "us": 0.08},
         label="AMZDH"),
    dict(site_id="cifnews", site_name="雨果跨境", kind="aggregate",
         fetcher="fetch_cifnews", prior=0.10, markets=[],
         market_priors={"uk": 0.08, "eu": 0.08, "au": 0.10, "us": 0.08},
         label="雨果跨境"),
    dict(site_id="ennews", site_name="亿恩网", kind="aggregate",
         fetcher="fetch_ennews", prior=0.10, markets=[],
         market_priors={"uk": 0.08, "eu": 0.08, "au": 0.10}, label="亿恩网"),
    dict(site_id="kjds365", site_name="跨境电商365", kind="aggregate",
         fetcher="fetch_kjds365", prior=0.05, markets=[],
         market_priors={"uk": 0.05}, label="跨境365"),
    dict(site_id="amz123_policy", site_name="AMZ123 政策", kind="aggregate",
         fetcher="fetch_amz123_policy", prior=0.15, markets=[],
         market_priors={"uk": 0.08, "eu": 0.08}, label="AMZ123政策"),
    dict(site_id="baijing", site_name="白鲸出海", kind="industry",
         fetcher="fetch_baijing", prior=0.10, markets=[],
         market_priors={"uk": 0.08, "eu": 0.08, "au": 0.08, "us": 0.08},
         label="白鲸出海"),
    # ── 社区 UGC（kind=community → Tier 3）───────────────────────
    dict(site_id="wearesellers", site_name="知无不言", kind="community",
         fetcher="fetch_wearesellers", prior=0.05, markets=[],
         market_priors={"uk": 0.05}, label="知无不言"),
]


# ---------------------------------------------------------------------------
# 派生视图（消费方 import 这些，不 import SOURCES 本体）
# ---------------------------------------------------------------------------

_SOURCES_BY_ID: dict[str, dict[str, Any]] = {s["site_id"]: s for s in SOURCES}


def source_tier(site_id: str) -> int:
    """源分级：官方=1，社区=3，行业/聚合=2。"""
    spec = _SOURCES_BY_ID.get(site_id)
    if spec is None:
        return 2
    return TIER_BY_KIND.get(spec["kind"], 2)


def builtin_sources() -> list[dict[str, Any]]:
    """采集源清单（update_crossborder.collect_all 的输入格式）。"""
    return [
        {
            "func": s["fetcher"],
            "site_id": s["site_id"],
            "site_name": s["site_name"],
            "kind": s["kind"],
        }
        for s in SOURCES
    ]


def source_priors() -> dict[str, float]:
    """全局打分先验（cross_relevance.SOURCE_PRIORS 口径）。"""
    return {s["site_id"]: float(s["prior"]) for s in SOURCES}


def source_site_hints() -> dict[str, list[str]]:
    """来源站点 → 市场硬关联（cross_relevance.SOURCE_SITE_HINTS 口径）。"""
    return {s["site_id"]: list(s["markets"]) for s in SOURCES if s["markets"]}


def official_site_ids() -> set[str]:
    """官方源集合（cross_relevance 证据分级：官方源=硬背书之一）。"""
    return {s["site_id"] for s in SOURCES if s["kind"] == "official"}


def market_source_priors() -> dict[str, dict[str, float]]:
    """市场视角先验（cross_relevance.MARKET_SOURCE_PRIORS 口径）。"""
    out: dict[str, dict[str, float]] = {}
    for s in SOURCES:
        for market, prior in (s.get("market_priors") or {}).items():
            out.setdefault(market, {})[s["site_id"]] = float(prior)
    return out


def sources_payload() -> list[dict[str, Any]]:
    """data/sources.json 产物：前端动态渲染来源标签/色调/分级所需的全量静态源信息。"""
    return [
        {
            "site_id": s["site_id"],
            "site_name": s["site_name"],
            "label": s.get("label") or s["site_name"],
            "kind": s["kind"],
            "tier": TIER_BY_KIND.get(s["kind"], 2),
            "markets": list(s["markets"]),
        }
        for s in SOURCES
    ]
