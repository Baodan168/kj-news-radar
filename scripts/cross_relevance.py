#!/usr/bin/env python3
"""Cross-border e-commerce relevance scoring for news records."""

from __future__ import annotations

import re
from datetime import date, datetime, timezone
from typing import Any

try:
    from scripts.source_registry import market_source_priors, official_site_ids, source_priors, source_site_hints
except ModuleNotFoundError:
    from source_registry import market_source_priors, official_site_ids, source_priors, source_site_hints

# ──────────────────────────────────────────────────────────────
# Core cross-border e-commerce keywords (strong signals)
# ──────────────────────────────────────────────────────────────
CROSS_KEYWORDS = [
    # English terms
    "cross-border",
    "cross border",
    "跨境电商",
    "跨境",
    "海外仓",
    "保税仓",
    "保税区",
    "出口电商",
    "进口电商",
    "跨境支付",
    "跨境物流",
    "国际贸易",
    "外贸",
    "进出口",
    "海关",
    "关税",
    "清关",
    "报关",
    "国际物流",
    "海外直邮",
    "全球购",
    "代购",
    "速卖通",
    "aliexpress",
    "shopee",
    "lazada",
    "wish",
    "temu",
    "shein",
    "tiktok shop",
    "tiktok电商",
    "亚马逊",
    "amazon",
    "ebay",
    "etsy",
    "独立站",
    "shopify",
    "全球开店",
    "fba",
    "海外营销",
    "google shopping",
    "paypal",
    "stripe",
    "pingpong",
    "连连支付",
    "万里汇",
    "worldfirst",
    "airwallex",
    "xtransfer",
    # Missing e-commerce platform keywords
    "walmart",
    "沃尔玛",
    "美客多",
    "mercadolibre",
    "ozon",
    "wildberries",
    # E-commerce ecosystem
    "marketplace",
    "卖家",
    "seller",
    # FBA logistics
    "fbm",
    "mcf",
    "epr",
    "gpsr",
    "vat",
    "deleg",
    "ppwr",
]

# ──────────────────────────────────────────────────────────────
# E-commerce platform keywords (moderate signals)
# ──────────────────────────────────────────────────────────────
ECOMMERCE_KEYWORDS = [
    # 2026-12-12 v3.1: 德语词（t3n_de 接入，德语标题此前命中不了任何词表）
    "onlineshop", "onlinehandel", "händler", "verkäufer", "einzelhandel",
    "电商平台",
    "电商",
    "e-commerce",
    "ecommerce",
    "卖家",
    "买家",
    "店铺",
    "listing",
    "sku",
    "asin",
    "选品",
    "铺货",
    "一件代发",
    "dropshipping",
    "直播带货",
    "短视频带货",
    "kOL",
    "koc",
    "达人",
    "网红",
    "affiliate",
    "联盟营销",
    "广告投放",
    "roas",
    "acos",
    "转化率",
    "流量",
    "爆款",
    "测评",
    "review",
    "feedback",
    "退货",
    "退款",
    "售后",
    "客服",
    "供应链",
    "采购",
    "批发",
    "库存",
    # 2026-10-23 补英文电商词（本土英文源：NL/DE/TameBay 等标题命中）
    "marketplace", "marketplaces", "online shop", "webshop", "retailer",
    "online retail",
]

# ──────────────────────────────────────────────────────────────
# Policy & logistics keywords (relevant context)
# ──────────────────────────────────────────────────────────────
POLICY_KEYWORDS = [
    # 2026-12-12 v3.1: 德语词（t3n_de 接入）
    "zoll", "mehrwertsteuer", "umsatzsteuer", "mwst", "verordnung",
    "gesetz", "verpackung", "produktsicherheit",
    "政策",
    "法规",
    "合规",
    "监管",
    "税费",
    "增值税",
    "消费税",
    "关税",
    "贸易摩擦",
    "贸易战",
    "制裁",
    "rcep",
    "自贸协定",
    "fta",
    "海关总署",
    "商务部",
    "税务总局",
    "外汇",
    "汇率",
    # 2026-10-23 补英文政策词（UK/EU/AU/US 本土英文源，中文词命中不了）
    "tax", "hmrc", "regulation", "new rules", "cma", "ofcom", "accc",
    # 2026-12-12 v3 AU 站点扩充：GST 澳洲商品服务税（卖家成本直接相关）
    "gst",
    # 2026-12-12 v3 补召回/产品安全词：接入 OPSS/EU 安全门后，召回公告
    # 因"不含政策词"只拿到 0.54 被阈值挡掉，而这正是 UK/EU 卖家最高优先级风险
    "recall", "recalled", "recall notice", "product safety", "safety alert",
    "safety gate", "withdrawn from the market", "risk of serious",
    "safety standard", "unsafe product", "召回", "产品安全", "安全警示",
]

LOGISTICS_KEYWORDS = [
    # 2026-12-12 v3.1: 德语词（t3n_de 接入）
    "versand", "liefer", "zustellung", "logistik", "lager", "spedition", "fracht",
    "物流",
    "仓储",
    "清关",
    "报关",
    "货运",
    "快递",
    "邮政",
    "ems",
    "dhl",
    "fedex",
    "ups",
    "tnt",
    "菜鸟",
    "极兔",
    "百世",
    "云途",
    "燕文",
    "包裹",
    "tracking",
    "追踪",
    # 2026-10-23 补英文物流词（本土英文源：AusPost运力/皇家邮政/USPS等）
    "auspost", "australia post", "royal mail", "usps", "canada post",
    "parcels surge", "postage", "haulage", "carrier", "evri", "dpd",
]

# 运营卖家词：宏观新闻豁免/行动类加分的判断基准
# （"关税/政策"这类词不算——特朗普关税诉讼不是运营内容）
OPERATIONAL_SELLER_WORDS = [
    "卖家", "seller", "listing", "asin", "fba", "fbm", "mcf",
    "prime", "review", "feedback", "退货", "退款", "广告", "ppc",
    "acos", "sponsored", "库存", "inventory", "补货", "发货",
    "封号", "冻结", "受限", "suspension", "appeal", "申诉",
    "选品", "上架", "品牌", "brand", "备案", "跟卖",
    "配送费", "仓储费", "物流费", "佣金",
]

# Platform names that can appear in general corporate news
PLATFORM_KEYWORDS = [
    "amazon", "亚马逊", "fba", "fbm", "prime",
    "temu", "tiktok shop", "tiktok电商",
    "shein", "shopee", "lazada", "速卖通", "aliexpress",
    "ebay", "etsy", "walmart", "shopify", "独立站",
    "ozon", "wildberries", "jumia", "mercadolibre",
    "美客多", "乐天", "rakuten",
    # 2026-12 v3：非目标平台此前不在词表里 → 检不出"非亚马逊"，0.60 阈值拦不住。
    # 补入后这些平台的条目走 0.75 准入线（产品边界是 Amazon 卖家雷达）。
    "emag", "拼多多", "coupang", "allegro", "kaufland",
    "fnac", "bol.com", "cdiscount", "alibaba", "1688",
]

# Site/region detection（2026-10-22 扩充：AU/FR 词太薄导致澳洲/法国信号识别不出）
# 注意：text 已 lower()，关键词须小写；用子串匹配，禁加短词（如裸 us/au）防误命中
SITE_KEYWORDS = {
    # 2026-10-23 补 "uk" 裸词（TameBay 等英文源标题常写 "UK marketplaces"，词边界由 _keyword_pattern 保证）
    "uk": ["英国站", "amazon.co.uk", "uk站", "英区", "英国", "英代", "united kingdom", "uk retail", "uk market"],
    "eu": ["欧洲站", "amazon.de", "amazon.fr", "amazon.it", "amazon.es", "eu站", "欧区", "欧洲", "德国站", "法国站", "意大利站", "西班牙站", "欧代", "france", "french", "allemagne", "italie", "espagne", "allemand", "欧盟", "ppwr", "epr", "gdpr", "数字服务法"],
    "jp": ["日本站", "amazon.co.jp", "jp站", "日区", "日本"],
    "au": ["澳洲站", "amazon.com.au", "au站", "澳大利亚", "澳洲", "澳区", "australia", "australian", "aussie"],
    "ca": ["加拿大站", "amazon.ca", "ca站", "加拿大"],
    "us": ["美国站", "amazon.com", "us站", "美区", "美国", "united states", "fda", "cpsc", "ftc", "美国海关"],
}

# 目标市场（Lee 业务边界 UK/EU/AU；美国保留为全球政策源头——海关费/进口商
# 新规影响采购与物流成本，不放行会误杀核心行动信号）
TARGET_MARKET_KEYS = {"uk", "eu", "au", "us"}
_TARGET_MARKET_KEYWORDS = (
    SITE_KEYWORDS["uk"] + SITE_KEYWORDS["eu"] + SITE_KEYWORDS["au"] + SITE_KEYWORDS["us"]
)

# 非目标市场否决词（2026-12-14，业务边界收紧）：标题显式指向 Lee 无运营的
# 市场且无任何目标市场词 → 不占精选版面（保留全量线）。覆盖东南亚/日韩/南亚/
# 南美/加/土等纯区域市场内容（实测：泰国佣金费率 0.93、加拿大 TikTok 0.85、
# 葡萄牙站点开通 0.79 混入精选，与 UK/EU/AU 无运营关联）。
NON_TARGET_MARKET_KEYWORDS = [
    # 东南亚
    "泰国", "越南", "马来西亚", "印尼", "印度尼西亚", "菲律宾", "新加坡", "东南亚",
    "thailand", "vietnam", "malaysia", "indonesia", "philippines", "singapore",
    # 东亚
    "日本站", "日本", "日区", "amazon.co.jp", "韩国", "韩区",
    "japan", "japanese", "korea", "korean",
    # 南亚/南美/中东/非洲
    "印度", "加拿大", "巴西", "墨西哥", "土耳其", "以色列", "南非", "葡萄牙",
    "india", "canada", "canadian", "brazil", "mexico", "mexican", "turkey", "turkish",
    "israel", "israeli", "south africa", "portugal", "portuguese",
]

# 行政公文/表单模板话术（2026-12-14 实测混入）：英国 HMRC 等官方源每日大量
# 发布行政指引/表单模板（Tell HMRC about…/Claim tax relief/Opting to tax…），
# 官方源+政策词骗得硬证据 1.00 分挤占精选版面，但对跨境卖家无操作价值——
# 与重噪音同一性质，精选层一票否决（保留全量线）。
ADMIN_BOILERPLATE_KEYWORDS = [
    "tell hmrc", "claim tax relief", "opting to tax", "option to tax",
    "opt to tax", "vat notice", "policy paper", "tertiary legislation",
    "data element", "disapply", "trusts and estates", "newsletter",
    "guidance:", "how to claim", "report this", "check you can", "guidance note",
]

# 来源站点 → 市场硬关联（本土媒体的内容天然面向该市场，不依赖标题关键词命中）
# 2026-12-12 v3 Phase 1：从源注册表派生（scripts/source_registry.py 单一事实源），
# 加/删源的 markets 在注册表改，此处零改动
SOURCE_SITE_HINTS = source_site_hints()


def detect_market_sites(text: str, site_id: str = "") -> list[str]:
    """市场标签统一检测入口：关键词命中 + 来源站点硬关联。

    update_crossborder.py 的归档回填与 add_cross_relevance_fields 的打分
    都走这里，保证口径一致。
    """
    t = (text or "").lower()
    sites = [key for key, kws in SITE_KEYWORDS.items() if any(kw in t for kw in kws)]
    for hint in SOURCE_SITE_HINTS.get(site_id, []):
        if hint not in sites:
            sites.append(hint)
    return sites

# ──────────────────────────────────────────────────────────────
# Noise keywords (reduce relevance)
# ─────────────────────────────────────────────────────────────
# 噪音与证据词表（v3 Phase 2 证据分级 · 2026-12-12）
#
# 语义分两层：重噪音=一票否决直接出局；条件噪音=无卖家上下文时封顶降档。
# 原 NOISE_KEYWORDS(娱乐段)/CSR_NOISE_KEYWORDS/PROMOTION_NOISE/PICK_BLOCK_KEYWORDS
# 四处重叠词表收敛为 HARD_NOISE_KEYWORDS 单一事实源。
# ──────────────────────────────────────────────────────────────

# 重噪音（一票否决，无上下文豁免）：娱乐影视 / 营销活动话术 / 企业CSR / 行政通讯。
# 这些内容对卖家永远无决策价值——关键词再密也只是骗分（实测：VAT 礼包软文 0.68、
# Prime Video 新剧 0.66、确认出席大会 0.69 混入精选）。打分层一票否决，
# pick_verdict 引用同一词表做第二道防线。
HARD_NOISE_KEYWORDS = [
    # 娱乐/影视（官方源也发影视内容，靠词表而非源等级拦截）
    "明星", "八卦", "娱乐", "综艺", "电视剧", "电影", "音乐",
    "prime video", "mgm studios", "emmy", "艾美奖", "预告片", "trailer",
    "teaser trailer", "streaming", "tv series", "好莱坞", "特辑",
    "new romance", "debut", "premiere", "romantic drama",
    "star in", "stars in", "soap opera", "sitcom", "reality show",
    "game show", "tv drama", "new drama", "advert", "christmas advert",
    # 营销/活动话术（不出现在事实性新闻里）
    "免费领取", "招商会", "招商峰会", "招商经理", "报名", "门票",
    "限时优惠", "折扣码", "优惠券", "团购", "知识星球", "课程", "培训",
    "陪跑", "社群", "私域", "找物流", "找海外仓", "找服务", "找活动",
    "查测评", "工具箱", "插件", "免费试用", "注册链接", "邀请码",
    "affiliate", "西柚找词", "sif", "卖家精灵", "keepa", "helium10",
    "jungle scout", "pacvue", "sellics", "perpetua", "aini",
    "tool4seller", "uaalim", "brand analytics",
    "礼包", "立减", "钜惠", "满减", "双十一", "双十二",
    "年终盛典", "年终大促", "确认出席", "出席大会", "峰会", "巡展",
    "对接会", "颁奖", "评选", "扫码", "添加客服", "咨询顾问",
    "训练营", "直播报名", "品牌出海服务", "代运营", "参会", "奖项",
    # 企业CSR（对卖家无操作价值，中英全量）
    "节水", "补水", "水资源", "碳中和", "碳排放", "可持续发展",
    "公益", "慈善", "员工福利", "企业文化", "环保奖", "绿色环保",
    "esg", "净零", "零碳", "生物多样", "社区服务",
    "water conservation", "replenishment", "sustainability",
    "carbon neutral", "net zero", "wildfire", "communities",
    "charitable", "philanthropy", "donation", "volunteer",
    "climate", "environmental", "renewable energy",
    # 行政公报/通讯（官方源的非政策产出，卖家无操作价值）
    "official statistics", "email updates", "videos and webinars",
]

# 标题党/震惊体：不否决但压档——"重磅！亚马逊出新规"仍是好信号，
# "震惊！某平台高潜力赛道曝光"是弱信号标题党。命中 → 禁入 hard 档 + 档内扣分。
CLICKBAIT_NOISE = [
    "重磅", "炸了", "震惊", "慌了", "吓人", "恐怖",
    "突发！", "紧急！", "注意！", "警惕", "小心", "避坑",
    "卖家圈", "刷屏", "炸锅",
]

# 宏观贸易/产业新闻（条件噪音：有卖家上下文降档，无 → 封顶 0.35 出局）
MACRO_NOISE_KEYWORDS = [
    "贸易战", "关税战", "反倾销", "出口管制", "制裁",
    "中欧贸易", "中美贸易", "逆差", "顺差",
    "空客", "波音", "钢铁", "中钢协", "汽车产业", "工业产值",
    "GDP", "通胀", "央行", "利率", "汇率", "股市", "美股",
    "集装箱吞吐", "港口吞吐", "货运量", "贸易额",
    "去工业化", "产业危机", "工业危机", "经济衰退",
    "自动驾驶", "新能源车", "智能驾驶",
    # 海外政治/诉讼（对卖家无操作价值，如特朗普关税诉讼）
    "特朗普", "白宫", "国会", "大选", "联邦法院", "州政府",
    "诉讼", "起诉", "集体诉讼", "投诉至", "抗议", "罢工",
    ]

# 企业财务/资本新闻（条件噪音：无运营卖家词 → 封顶 0.45；
# "亚马逊市值破3万亿"即使含平台词也压不出决策价值，"财报显示卖家增长"例外降一档）
CORPORATE_FINANCE_NOISE = [
"市值", "财报", "营收", "利润", "股价", "估值",
"上市", "IPO", "港交所", "纳斯达克", "纽交所",
"融资", "并购", "收购", "募资", "融资额",
]

# Domestic e-commerce noise (not cross-border focused)
DOMESTIC_ECOMMERCE_NOISE = [
    "淘宝",
    "天猫",
    "京东",
    "拼多多",
    "抖音电商",
    "快手电商",
    "国内电商",
    "内贸",
    "新零售",
    "社区团购",
    "同城配送",
    "外卖",
]

# UGC 求助信号（v3 Phase 2：并入噪音维度统一维护）
# community 源已在 pick_verdict 整拦；这里是非 community 源转载求助帖的兜底。
# 命中 → 封顶 0.50（精选线 0.60 之下必拦），is_cross_related 保持 True 留全量视图。
UGC_HELP_SIGNALS = [
    "求助", "请问", "大神", "有没有人", "求分享", "求真实", "求经验",
    "求解答", "在线等", "急急急", "各位大佬", "大佬们", "求指导",
    "求救", "新手求教", "新人求教", "支支招",
]

# ─────────────────────────────────────────────────────────────
# v3 Phase 2 证据分级词表（核心机制）
# 档位：硬证据 0.90+ = 行动信号 × 硬背书（官方源/明确日期/官方动作词）
#       中证据 0.70+ = 行动信号（无背书）或平台生态事件（须有平台词）
#       弱证据 ≤0.69 = 仅平台词/泛电商词——档内微调不决定准入，
#                       非目标平台 0.75 准入线永远过不去
# ──────────────────────────────────────────────────────────────

# 行动信号：内容包含"卖家必须做出反应 / 直接改变运营成本或风险"的实质变动
EVIDENCE_ACTION_KEYWORDS = [
    # 政策/规则/合规变动
    "政策", "新规", "规则", "法规", "合规", "compliance", "regulation",
    "生效", "实施", "变更", "要求", "强制", "禁止", "禁售", "下架",
    "ban", "prohibit", "restrict", "require", "mandatory", "enforce",
    "obligation", "obligations",
    # 截止/时限
    "截止", "deadline", "限期", "最后期限", "倒计时", "窗口期",
    # 费用变动
    "费用", "费率", "涨价", "上调", "降价", "佣金", "配送费", "仓储费",
    "fee", "fees", "surcharge",
    # 税务
    "vat", "gst", "关税", "tariff", "税", "tax", "epr", "gpsr", "ppwr",
    "ukca", "deleg",
    # 账号安全/处罚
    "封号", "冻结", "受限", "移除", "召回", "recall", "suspension",
    "申诉", "appeal", "审核", "严查", "突查", "整治", "罚款", "警告",
    "suspend", "investigation",
    # 产品安全
    "产品安全", "product safety", "safety alert", "unsafe product",
    # 物流时效
    "物流", "时效", "运费", "清关", "customs",
    # 大促节点（卖家运营日历）
    "prime day", "黑五", "网一", "大促", "旺季",
]

# 平台生态事件：新站点/新功能/新工具/生态动作。须同时有平台词才构成中证据
# （防品牌新品发布——"Eureka Pet Co launches Holiday bundles"——蹭事件词进中档）
EVIDENCE_PLATFORM_EVENT_KEYWORDS = [
    "上线", "推出", "开站", "开通", "开放", "新站点", "新功能", "新工具",
    "收购", "合作", "试点", "招募", "入驻", "官宣",
    "launch", "launches", "launched", "launching",
    "introduce", "introduced", "rolls out", "roll out",
    "opens", "opened", "new marketplace", "new feature",
    "acquisition", "acquire", "partnership", "pilot", "beta",
    "expand", "expands", "shut down", "closes",
]

# 官方动作词（硬背书之一）：内容直接陈述官方主体的动作
EVIDENCE_OFFICIAL_ACTION_KEYWORDS = [
    "官宣", "官方宣布", "发布公告", "发布通知", "正式通知", "发送邮件",
    "seller central", "卖家中心", "后台通知",
    "announce", "announced", "announces", "officially", "confirmed",
    "issued", "published", "statement", "notice to sellers",
]

# 明确日期（硬背书之一）：中文"12月22日/2026年11月"或英文"December 13"
EVIDENCE_DATE_RE = re.compile(
    r"(?:\d{1,2}\s*月\s*\d{1,2}\s*[日号]"
    r"|\d{4}\s*年\s*\d{1,2}\s*月"
    r"|(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|"
    r"jul(?:y)?|aug(?:ust)?|sep(?:t)?(?:ember)?|oct(?:ober)?|nov(?:ember)?|"
    r"dec(?:ember)?)\s+\d{1,2}"
    r"|\d{1,2}\s+(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|"
    r"jul(?:y)?|aug(?:ust)?|sep(?:t)?(?:ember)?|oct(?:ober)?|nov(?:ember)?|"
    r"dec(?:ember)?))",
    re.IGNORECASE,
)

# ──────────────────────────────────────────────────────────────
EN_SIGNAL_RE = re.compile(
    r"(?i)(?<![a-z0-9])("
    r"cross.?border|"
    r"aliexpress|shopee|lazada|temu|shein|wish|"
    r"amazon|ebay|etsy|shopify|"
    r"tiktok.?shop|"
    r"fba|fbm|"
    r"dropship(?:ping)?|"
    r"paypal|stripe|pingpong|airwallex|worldfirst|"
    r"e-?commerce|"
    r"international.?trade|"
    r"logistics|warehouse|customs|tariff|"
    r"export|import"
    r")(?![a-z0-9])"
)

MEANINGFUL_EN_SIGNAL_RE = re.compile(
    r"(?i)(?<![a-z0-9])("
    r"cross.?border|"
    r"aliexpress|shopee|lazada|temu|shein|"
    r"amazon.?seller|amazon.?fba|"
    r"shopify|"
    r"tiktok.?shop|"
    r"dropship(?:ping)?"
    r")(?![a-z0-9])"
)

# ──────────────────────────────────────────────────────────────
# Past-year detection: penalty for titles referencing previous years
# ──────────────────────────────────────────────────────────────
from datetime import date
_PAST_YEAR_STALE_RE = re.compile(r"(?<!\d)(20[2-9]\d)(?:\s*年|(?![-\d]))")
_CURRENT_YEAR = date.today().year

# ──────────────────────────────────────────────────────────────
# Source priors: base scores for trusted sources
# 2026-12-12 v3 Phase 1：从源注册表派生（scripts/source_registry.py 单一事实源），
# prior 分层注释见注册表；死源条目（amazon_news/shopee_news/tophub/payoneer 等
# 14 个已无任何归档记录的 id）随注册表收敛一并清除
# ──────────────────────────────────────────────────────────────
SOURCE_PRIORS = source_priors()

# 官方源集合（证据分级：官方源=硬背书之一，2026-12-12 v3 Phase 2 从注册表派生）
OFFICIAL_SITE_IDS = official_site_ids()

# Sources that are always cross-border relevant by default
# NOTE: Removed — all sources now go through unified keyword scoring.

# ──────────────────────────────────────────────────────────────
# Labels
# ──────────────────────────────────────────────────────────────
LABEL_KEYWORDS = [
    ("policy_update", ["政策", "policy", "规则", "法规", "合规", "compliance", "新规", "变更", "截止", "deadline", "欧盟", "eu", "gpsr", "epr", "ppwr", "deleg", "vat", "关税"]),
    ("fee_logistics", ["费用", "fee", "物流", "logistics", "配送", "仓储", "海外仓", "fba费", "fba fee", "配送费", "仓储费", "物流费"]),
    ("advertising", ["广告", "ppc", "acos", "sponsored", "cpc", "bid", "投放", "prime day", "黑五", "网一", "大促", "促销"]),
    ("listing_product", ["listing", "asin", "选品", "上架", "产品", "品牌", "review", "rating", "退货", "退款"]),
    ("platform_trend", ["趋势", "增长", "市场", "份额", "prime day", "旺季", "黑五", "季度", "财报", "报告"]),
    ("seller_action", ["封号", "冻结", "受限", "紧急", "截止", "倒计时", "注意", "警告", "suspension", "appeal"]),
    ("compliance_deadline", ["注册", "备案", "申报", "截止日期", "deadline", "最后", "限期", "合规截止"]),
    ("temu", ["temu", "拼多多跨境"]),
    ("tiktok", ["tiktok shop", "tiktok电商", "tiktok"]),
    ("walmart", ["walmart", "沃尔玛"]),
]

CROSS_RELEVANCE_THRESHOLD = 0.60  # 2026-07-10 从0.65降至0.60以扩大入选范围

# ──────────────────────────────────────────────────────────────
# Helper functions
# ──────────────────────────────────────────────────────────────


# ──────────────────────────────────────────────────────────────
# 关键词匹配：ASCII 关键词统一走词边界正则
# ──────────────────────────────────────────────────────────────
_KW_RE_CACHE: dict[str, re.Pattern] = {}

# 关键词负面上下文：某些短词单独出现会误命中无关内容
#   "prime" 会命中 "prime minister"（政治新闻）、"Prime Video"（娱乐内容），
#   但 "Prime Day" / "Prime Big Deal Days" 是要保留的卖家信号 —— 只排除前两者。
_KW_NEGATIVE_CONTEXT: dict[str, str] = {
    "prime": r"(?!\s+(?:minister|video))",
}


def _keyword_pattern(kl: str) -> re.Pattern | None:
    """把 ASCII 关键词编译成带词边界的正则（带缓存）。

    2026-09-14 修复三个匹配缺陷：
      1. 连字符关键词（cross-border / e-commerce）原先走子串匹配，
         "cross-borderish"、"e-commercex" 会被误判命中 → 现在也加外侧词边界。
      2. 含空格短语（tiktok shop / prime day）原先用 `re.escape` 生成字面空格，
         遇到双空格或不换行空格（\\xa0，中文站点常见）就漏匹配 → 现在空格折叠为 \\s+。
      3. ASCII 关键词中的 `-` 等符号不再破坏边界判断（边界只看 [a-z0-9]）。
      4. 短词误命中：见 _KW_NEGATIVE_CONTEXT（"prime" ≠ "prime minister"）。

    非 ASCII（中文）关键词返回 None，调用方继续用子串匹配。
    """
    if not kl or not kl.isascii():
        return None
    cached = _KW_RE_CACHE.get(kl)
    if cached is not None:
        return cached
    tokens = [t for t in re.split(r"\s+", kl) if t]
    if not tokens:
        return None
    body = r"\s+".join(re.escape(t) for t in tokens)
    negative = _KW_NEGATIVE_CONTEXT.get(kl, "")
    # 外侧词边界：英文/数字才算"词内"，连字符、空格、中文都视为边界
    pattern = re.compile(rf"(?<![a-z0-9]){body}{negative}(?![a-z0-9])")
    _KW_RE_CACHE[kl] = pattern
    return pattern


def contains_any_keyword(haystack: str, keywords: list[str]) -> bool:
    """Check if any keyword appears in the haystack (case-insensitive).

    ASCII 关键词用词边界匹配（避免 vat 误匹配 conservation、cross-border
    误匹配 cross-borderish）；中文关键词用子串匹配。
    """
    h = haystack.lower()
    for k in keywords:
        kl = k.lower()
        if not kl:
            continue
        pat = _keyword_pattern(kl)
        if pat is not None:
            if pat.search(h):
                return True
        elif kl in h:
            return True
    return False


def matched_keywords(haystack: str, keywords: list[str]) -> list[str]:
    """Return sorted list of unique keywords found in haystack.

    ASCII 关键词用词边界匹配；中文关键词用子串匹配。
    """
    h = haystack.lower()
    found = set()
    for k in keywords:
        kl = k.lower()
        if not kl:
            continue
        pat = _keyword_pattern(kl)
        if pat is not None:
            if pat.search(h):
                found.add(k)
        elif kl in h:
            found.add(k)
    return sorted(found)


def contains_meaningful_cross_signal(haystack: str) -> bool:
    """Check for strong cross-border e-commerce signals.

    2026-09-14 修复：原先对 strong_signals 做裸子串匹配，
    导致 "water conservation" 命中 "vat"、"prime minister" 命中 "prime"、
    "delegates" 命中 "deleg"（Pitfall 27 同类问题在 has_cross 路径上未修）。
    改为复用 _keyword_pattern：ASCII 词走词边界，中文走子串。
    """
    h = haystack.lower()
    if MEANINGFUL_EN_SIGNAL_RE.search(h):
        return True
    # Strong Chinese signals (ASCII entries get word-boundary matching below)
    strong_signals = [
        "跨境电商", "跨境", "海外仓", "保税仓", "出口电商",
        "进口电商", "速卖通", "独立站", "全球开店",
        "亚马逊", "amazon", "fba", "fbm", "prime",
        "卖家", "seller",
        "walmart", "沃尔玛", "美客多", "mercadolibre", "ozon", "wildberries",
        "temu", "shein", "tiktok shop", "tiktok电商",
        "epr", "gpsr", "vat", "deleg", "ppwr",
    ]
    return contains_any_keyword(h, strong_signals)


def _label_for_text(text: str, has_ecommerce: bool) -> str:
    """Determine the most specific label for the text."""
    for label, keywords in LABEL_KEYWORDS:
        if contains_any_keyword(text, keywords):
            return label
    if has_ecommerce:
        return "seller_action"
    return "general"


# ──────────────────────────────────────────────────────────────
# 用户可读理由生成（借鉴 aihot 的 reason 字段，零 LLM，纯规则）
# 2026-09-27 新增：给每条信号一句话"为什么值得关注"
# ──────────────────────────────────────────────────────────────
REASON_RULES: list[tuple[str, list[str], str]] = [
    # (优先级名, 关键词, 理由模板) — 按顺序匹配，先命中先生效
    ("compliance_deadline", ["截止", "deadline", "最后期限", "限期", "倒计时"],
     "合规截止临近，需立即确认是否受影响"),
    ("seller_action", ["封号", "冻结", "受限", "suspension", "appeal", "申诉"],
     "账号安全类信号，涉及封号/申诉风险"),
    ("fee", ["费用", "fee", "涨价", "上调", "佣金", "费率", "配送费", "仓储费"],
     "费用调整，直接影响利润率"),
    ("compliance", ["gpsr", "epr", "ppwr", "ukca", "英代", "欧代", "ce marking"],
     "EU/UK 合规要求，影响 UK/EU 站在售产品"),
    ("vat_tax", ["vat", "关税", "tariff", "税"],
     "税务/关税变动，影响成本核算"),
    ("policy", ["政策", "policy", "新规", "法规", "合规", "compliance"],
     "平台或监管政策变动，需评估运营影响"),
    ("uk_market", ["英国站", "uk站", "amazon.co.uk", "英区", "英国", "amazon uk", "uk marketplace", "amazon's uk"],
     "UK 市场动态，与英国站业务直接相关"),
    ("eu_market", ["欧洲站", "欧盟", "欧区", "德国站", "法国站"],
     "EU 市场动态，欧洲站卖家关注"),
    ("amazon_official", ["seller central", "卖家中心", "后台"],
     "亚马逊官方后台更新，留意后台通知"),
    ("fba_logistics", ["fba", "物流", "仓储", "海外仓", "配送", "发货"],
     "FBA/物流动态，影响补货和时效"),
    ("advertising", ["广告", "ppc", "acos", "cpc", "sponsored", "投放"],
     "广告政策/工具变化，影响投放策略"),
    ("product_listing", ["listing", "选品", "上架", "产品", "review", "退货"],
     "产品/listing 相关变化，关注运营调整"),
    ("trend", ["趋势", "增长", "市场", "份额", "旺季", "黑五", "prime day", "大促"],
     "行业趋势/大促节点，提前布局参考"),
]


_WHY_LABEL = {
    "seller_action": "卖家操作事项",
    "policy_update": "政策变动",
    "fee_logistics": "费用物流变动",
    "advertising": "广告投放变化",
    "listing_product": "选品上架变化",
    "platform_trend": "平台趋势",
    "compliance_deadline": "合规截止节点",
    "general": "行业动态",
}


def _why_for_text(text: str, label: str,
                  signals: list[str] | None = None,
                  sites: list[str] | None = None) -> str:
    """按关键词规则生成一句话"为什么值得关注"。

    命中多条时取第一个（规则按决策价值排序：合规截止 > 封号 > 费用 > …）。
    未命中任何规则时不返回空泛套话，而是拼出可核查的证据
    （维度 + 命中的信号词 + 市场），让用户能自判是否相关。
    """
    for _, kws, reason in REASON_RULES:
        if contains_any_keyword(text, kws):
            return reason
    label_cn = _WHY_LABEL.get(label, "行业动态")
    evidence = "/".join((signals or [])[:3])
    market = "+".join(s.upper() for s in (sites or []) if s in ("uk", "eu", "au", "us"))
    if evidence or market:
        return f"{label_cn}｜命中 {evidence or '—'}" + (f"｜{market}" if market else "")
    return f"{label_cn}｜未命中具体规则，需结合原文判断"


def _result(
    *,
    is_cross_related: bool,
    score: float,
    label: str,
    reason: str,
    signals: list[str] | None = None,
    noise: list[str] | None = None,
    evidence: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a standardized result dict."""
    out = {
        "is_cross_related": bool(is_cross_related),
        "score": round(max(0.0, min(1.0, score)), 2),
        "label": label,
        "reason": reason,
        "signals": signals or [],
        "noise": noise or [],
    }
    if evidence is not None:
        out["evidence"] = evidence
    return out


# ──────────────────────────────────────────────────────────────
# Main scoring function
# ──────────────────────────────────────────────────────────────


def score_cross_relevance(record: dict[str, Any]) -> dict[str, Any]:
    """证据分级打分 v2（v3 Phase 2，2026-12-12）。

    score 语义从"关键词密度分"升级为"证据强度分"，三档：
      hard   0.90+  行动信号 × 硬背书（官方源 / 明确日期 / 官方动作词）
      medium 0.70+  行动信号（无背书）或平台生态事件（须有平台词）
      weak   ≤0.69  仅平台词/泛电商词——档内微调不决定准入，
                     非目标平台 0.75 准入线永远过不去
    重噪音（娱乐影视/营销话术/CSR/行政通讯）一票否决直接出局；
    宏观/财务（无卖家上下文）封顶 0.35/0.45，UGC 求助信号封顶 0.50。

    接口与返回结构兼容 v1，新增 evidence 字段（档位+依据词）供
    产物与 golden set 评测消费。
    """
    site_id = str(record.get("site_id") or "")
    title = str(record.get("title") or "")
    # 打分只基于标题！source/site_name 是来源元数据（如"跨境资讯"/"亿恩网"），
    # 混入会导致所有条目自带"跨境"强信号（2026-08-04 修复的边界保持不变）
    text = title.lower()

    # ── 信号收集（正向词表沿用 v1 体系）─────────────
    cross_signals = matched_keywords(text, CROSS_KEYWORDS)
    ecommerce_signals = matched_keywords(text, ECOMMERCE_KEYWORDS)
    policy_signals = matched_keywords(text, POLICY_KEYWORDS)
    logistics_signals = matched_keywords(text, LOGISTICS_KEYWORDS)
    all_good_signals = cross_signals + ecommerce_signals + policy_signals + logistics_signals

    has_cross = contains_meaningful_cross_signal(text)
    has_ecommerce = contains_any_keyword(text, ECOMMERCE_KEYWORDS)
    has_en_signal = EN_SIGNAL_RE.search(text) is not None
    has_policy_logistics = bool(policy_signals or logistics_signals)
    has_platform = contains_any_keyword(text, PLATFORM_KEYWORDS)

    source_prior = SOURCE_PRIORS.get(site_id, 0.0)
    is_official_source = site_id in OFFICIAL_SITE_IDS

    # ── 无任何跨境/电商信号 → 早退（口径沿用）────────
    if not (has_cross or has_ecommerce or has_en_signal or has_policy_logistics):
        return _result(is_cross_related=False, score=source_prior, label="not_cross",
                       reason="missing_cross_border_signal", signals=all_good_signals)

    # ── 国内电商噪音早退（口径沿用）─────────────────
    if matched_keywords(text, DOMESTIC_ECOMMERCE_NOISE) and not has_cross and not has_en_signal:
        return _result(is_cross_related=False, score=0.20 + source_prior,
                       label="domestic_ecommerce_noise",
                       reason="domestic_ecommerce_without_cross_border_signal",
                       signals=all_good_signals)

    # ── 一票否决：重噪音（娱乐/营销话术/CSR/行政通讯）──
    # 绝对出局无豁免——这些内容对卖家永远无决策价值，关键词再密也只是骗分
    hard_noise = matched_keywords(text, HARD_NOISE_KEYWORDS)
    if hard_noise:
        return _result(is_cross_related=False, score=min(0.25, source_prior),
                       label="noise", reason="hard_noise_veto",
                       signals=all_good_signals, noise=hard_noise)

    # ── 证据档位判定 ─────────────────────────────────
    action_hits = matched_keywords(text, EVIDENCE_ACTION_KEYWORDS)
    event_hits = matched_keywords(text, EVIDENCE_PLATFORM_EVENT_KEYWORDS)
    official_action_hits = matched_keywords(text, EVIDENCE_OFFICIAL_ACTION_KEYWORDS)

    has_action = bool(action_hits)
    # 事件通道要求平台词：防品牌新品发布蹭事件词进中档
    has_event = bool(event_hits) and has_platform

    backing = None
    if is_official_source:
        backing = "official_source"
    elif EVIDENCE_DATE_RE.search(title):
        backing = "explicit_date"
    elif official_action_hits:
        backing = "official_action"

    # 标题党压档：命中 CLICKBAIT 不信任为硬证据（降为 medium + 档内扣分）
    has_clickbait = contains_any_keyword(text, CLICKBAIT_NOISE)

    tier = "weak"
    if has_action or has_event:
        tier = "medium" if (backing is None or has_clickbait) else "hard"

    score = {"hard": 0.92, "medium": 0.72, "weak": 0.52}[tier]

    # ── 档内微调（档位才是准入主信号，微调只做排序细分）──
    # 源先验只做档内微调：v1 的 prior 直接加 0~0.3 是弱证据源骗分混入精选的主因
    score += 0.03 if is_official_source else (0.01 if source_prior > 0 else 0.0)

    # 市场关联（运营市场 uk/eu/au 取最高一档；口径与 cross_sites 一致）
    sites = detect_market_sites(text, site_id=site_id)
    if "uk" in sites:
        score += 0.06
    elif any(m in sites for m in ("eu", "au")):
        score += 0.04

    # Amazon 平台（核心平台）
    amazon_keywords = ["亚马逊", "amazon", "fba", "fbm", "prime", "seller central"]
    has_amazon = contains_any_keyword(text, amazon_keywords)
    if has_amazon:
        score += 0.06
        if "uk" in sites:
            score += 0.03

    # 多信号密度（同档内的排序细分）
    if len(set(all_good_signals)) >= 6:
        score += 0.02
    if has_clickbait:
        score -= 0.05

    # 竞品平台（无 Amazon 上下文）
    competitor_platforms = ["temu", "拼多多跨境", "shopee", "虾皮", "shein", "希音",
                            "tiktok shop", "tiktok电商", "lazada", "速卖通",
                            "aliexpress", "ebay", "walmart", "沃尔玛", "emag",
                            "coupang", "allegro", "kaufland", "fnac", "bol.com"]
    has_competitor = contains_any_keyword(text, competitor_platforms) and not has_amazon
    if has_competitor:
        score -= 0.08

    # 非目标市场且无 uk/eu/au 关联
    non_target_market_keywords = ["印度", "india", "俄罗斯", "ozon", "wildberries",
                                  "中东", "noon", "迪拜", "沙特", "阿联酋",
                                  "日本站", "加拿大站"]
    if contains_any_keyword(text, non_target_market_keywords) and not any(
            m in sites for m in ("uk", "eu", "au")):
        score -= 0.08

    # 时效微调：新闻雷达价值在"新"
    pub_dt = None
    pub = record.get("published_at")
    if isinstance(pub, datetime):
        pub_dt = pub
    elif isinstance(pub, str) and pub:
        for fmt in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%d %H:%M:%S%z",
                    "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S"):
            try:
                pub_dt = datetime.strptime(pub, fmt)
                break
            except ValueError:
                continue
    if pub_dt is not None:
        if pub_dt.tzinfo is None:
            pub_dt = pub_dt.replace(tzinfo=timezone.utc)
        age_hours = (datetime.now(timezone.utc) - pub_dt).total_seconds() / 3600
        if 0 <= age_hours < 6:
            score += 0.02
        elif age_hours >= 24:
            score -= 0.03

    # 过去年份旧文降权（防常青内容冒充新信号）
    for ym in _PAST_YEAR_STALE_RE.findall(title):
        try:
            y = int(ym)
            if y < _CURRENT_YEAR - 1:
                score -= 0.20
            elif y < _CURRENT_YEAR:
                score -= 0.10
        except ValueError:
            pass

    # ── 条件噪音封顶（有卖家上下文则降权而非出局）────
    noise: list[str] = list(hard_noise)
    has_seller_ctx = (contains_any_keyword(text, OPERATIONAL_SELLER_WORDS)
                      or has_platform or has_amazon)
    macro_noise = matched_keywords(text, MACRO_NOISE_KEYWORDS)
    if macro_noise and not has_seller_ctx:
        score = min(score, 0.35)
        noise += macro_noise
    corp_noise = matched_keywords(text, CORPORATE_FINANCE_NOISE)
    if corp_noise:
        noise += corp_noise
        if contains_any_keyword(text, OPERATIONAL_SELLER_WORDS):
            score -= 0.05
        else:
            score = min(score, 0.45)
    ugc_noise = matched_keywords(text, UGC_HELP_SIGNALS)
    if ugc_noise:
        noise += ugc_noise
        score = min(score, 0.50)

    evidence = {
        "tier": tier,
        "action": (action_hits or event_hits)[:6],
        "backing": backing,
    }

    return _result(
        is_cross_related=True,
        score=score,
        label=_label_for_text(text, has_ecommerce),
        reason=f"{tier}_evidence",
        signals=all_good_signals,
        noise=noise,
        evidence=evidence,
    )


# ──────────────────────────────────────────────────────────────
# Convenience functions
# ──────────────────────────────────────────────────────────────


# ──────────────────────────────────────────────────────────────
# 市场分层打分（2026-10-23 新增）
# cross_score 是 UK 导向的全局分（历史兼容，前端全量流继续用）；
# cross_market_scores 给每个运营市场（uk/eu/au/us）各自的"该市场视角
# 相关性分"，供前端市场视图（?market=uk/au/...）按对应市场排序。
# 口径：市场本土源 prior + 基础关联 + 行动类/高价值 label 加成，
# 零 LLM。与市场无关联（无站点硬关联且无市场词命中）的市场不出现。
# ──────────────────────────────────────────────────────────────

# 各市场视角下的来源站点先验分（本土源最高，官方源次之，聚合源最低）
# 2026-12-12 v3 Phase 1：从源注册表派生（scripts/source_registry.py 单一事实源）
MARKET_SOURCE_PRIORS: dict[str, dict[str, float]] = market_source_priors()

# 任何市场视角下都算"有决策价值"的行动类关键词（合规/费用/账号/物流/广告/大促）
MARKET_ACTION_KEYWORDS = [
    "政策", "合规", "compliance", "新规", "法规", "生效", "截止", "deadline",
    "费用", "fee", "涨价", "上调", "佣金", "费率", "仓储费", "配送费",
    "封号", "冻结", "受限", "suspension", "appeal", "申诉",
    "vat", "关税", "tariff", "tax", "gst", "epr", "gpsr", "ppwr", "ukca",
    "ce marking", "英代", "欧代", "fda", "cpsc", "ftc",
    "fba", "物流", "配送", "仓储", "海外仓", "发货", "补货", "inventory",
    "广告", "ppc", "acos", "cpc", "sponsored",
    "listing", "review", "退货", "退款", "refund",
    "seller central", "卖家中心", "后台",
    "黑五", "black friday", "cyber monday", "prime day", "大促", "旺季",
    # 2026-10-23 补英文物流/供应链词（AU/US 本土源为英文标题，无中文词命中）
    "shipping", "parcel", "parcels", "freight", "supply chain", "customs",
    "postcode", "delivery", "warehouse",
]


def compute_market_scores(record: dict[str, Any], relevance: dict[str, Any]) -> dict[str, float]:
    """按市场视角计算分层分，返回 {"uk": 0.45, "au": 0.62} 形式。

    市场关联判定复用 detect_market_sites（站点硬关联 + 关键词命中），
    与 cross_sites 字段口径一致：出现在 cross_sites 里的运营市场
    （uk/eu/au/us）才会有分。
    """
    site_id = str(record.get("site_id") or "")
    text = (f"{record.get('title') or ''} {record.get('source') or ''} "
            f"{record.get('site_name') or ''}").lower()
    label = str(relevance.get("label") or "general")

    scores: dict[str, float] = {}
    for market in detect_market_sites(text, site_id=site_id):
        priors = MARKET_SOURCE_PRIORS.get(market)
        if priors is None:
            continue  # jp/ca 暂无运营站点，不产出市场分
        score = priors.get(site_id, 0.0) + 0.10  # 基础关联分
        if contains_any_keyword(text, MARKET_ACTION_KEYWORDS):
            score += 0.15  # 行动类内容：任何市场都加权
        if label in ("compliance_deadline", "seller_action", "policy_update", "fee_logistics"):
            score += 0.05  # 高决策价值 label 微加成
        elif label in ("advertising", "listing_product"):
            score += 0.03
        scores[market] = round(min(1.0, max(0.0, score)), 2)
    return scores


def is_cross_related_record(record: dict[str, Any]) -> bool:
    """Return True if the record is cross-border e-commerce related."""
    return bool(score_cross_relevance(record)["is_cross_related"])


# ──────────────────────────────────────────────────────────────
# 精选准入判定（2026-12 v3 Phase 0）
# 纯函数：管道与 golden set 评测共用同一口径，避免两处规则漂移。
# ──────────────────────────────────────────────────────────────
PICK_THRESHOLD_AMAZON = 0.60   # 亚马逊生态内容
PICK_THRESHOLD_OTHER = 0.75    # 非目标平台内容（eMAG/拼多多等），需更强证据
PICK_THRESHOLD_UGC = 2.0       # community 源整体出精选（仅留全量视图）

# 决策维度（v5 P1-2，借鉴 ecom-market-pulse 六维度）。纯规则标注，不参与
# 打分与准入，只服务下游"为什么值得关注"的结构化展示。
# 命中顺序即优先级：费用/物流类优先判"钱/货"，合规类判"号"，以此类推。
DIMENSION_RULES: list[tuple[str, tuple[str, ...]]] = [
    ("money", ("费用", "成本", "关税", "vat", "gst", "利润", "价格", "佣金",
               "tax", "price", "fee", "margin", "清关", "汇率")),
    ("goods", ("fba", "物流", "仓储", "库存", "补货", "货代", "运输",
               "shipping", "logistics", "delivery", "fulfillment", "入仓")),
    ("account", ("封号", "账号", "合规", "审核", "验证", "资质", "禁售",
                 "下架", "违规", "政策", "policy", "compliance", "新规", "规定")),
    ("traffic", ("广告", "ppc", "流量", "关键词", "搜索", "acos", "曝光",
                 "转化", "ads", "advertising", "keyword", "listing")),
    ("competition", ("temu", "tiktok", "walmart", "shein", "竞争", "竞品",
                     "市场份额", "marketplace")),
    ("efficiency", ("工具", "自动化", "运营", "erp", "软件", "工作流",
                    "效率", "ai ")),
]
DIMENSION_ZH = {"money": "钱", "goods": "货", "account": "号",
                "traffic": "流量", "efficiency": "效率", "competition": "竞争"}


def compute_dimension(title: str, label: str | None) -> str:
    """按标题关键词判决策维度，返回中文（钱/货/号/流量/效率/竞争）或空串。"""
    text = str(title or "").lower()
    for dim, words in DIMENSION_RULES:
        if any(w in text for w in words):
            return DIMENSION_ZH[dim]
    # 标题判不出时用标签兜底：政策/合规→号，费用→钱，广告→流量
    fallback = {"policy_update": "号", "compliance_deadline": "号",
                "fee_logistics": "钱", "advertising": "流量",
                "listing_product": "效率", "platform_trend": "竞争",
                "seller_action": "效率"}
    return fallback.get(str(label or ""), "")

# 亚马逊生态平台键（含中文写法）：命中任一即按亚马逊线 0.60 准入。
# 若只认英文 "amazon"，中文标题会全部被判成"非目标平台"而误杀（实测）。
AMAZON_PLATFORM_KEYS = {"amazon", "亚马逊", "fba", "fbm", "prime"}

# 精选硬否决词（Phase 0）：打分层 HARD_NOISE_KEYWORDS 已一票否决出局，
# 这里引用同一词表做第二道防线（纯函数独立可测、词表单一事实源不漂移）。
PICK_BLOCK_KEYWORDS = HARD_NOISE_KEYWORDS


def pick_verdict(item: dict[str, Any],
                 community_site_ids: set[str] | None = None,
                 official_site_ids: set[str] | None = None) -> tuple[bool, float, str]:
    """判断一条已打分的条目能否进入"跨境精选"。

    返回 (是否准入, 适用阈值, 原因)。原因用于 golden set 评测报告。
    判定链：社区源否决 → 相关性 → 硬否决词 → 平台阈值 → 具体性门槛。
    """
    sid = str(item.get("site_id") or "")
    if community_site_ids and sid in community_site_ids:
        return False, PICK_THRESHOLD_UGC, "community_source"
    if not item.get("cross_is_related"):
        return False, PICK_THRESHOLD_AMAZON, "not_related"

    title_l = str(item.get("title") or "").lower()
    if contains_any_keyword(title_l, PICK_BLOCK_KEYWORDS):
        return False, PICK_THRESHOLD_AMAZON, "blocked_noise"

    # 非目标市场否决门（2026-12-14）：标题显式指向无运营市场且无目标市场词
    # → 不进精选，保留全量线。标题是具体信号、源硬关联（markets）是泛化信号，
    # 标题地理赢——ecommercenews 的泛化 eu 关联不能让标题明确写 Portugal 的
    # 条目免于否决（实测漏网）。双向条件防误杀："奥地利…德国站"含目标词保留。
    if (contains_any_keyword(title_l, NON_TARGET_MARKET_KEYWORDS)
            and not contains_any_keyword(title_l, _TARGET_MARKET_KEYWORDS)):
        return False, PICK_THRESHOLD_AMAZON, "non_target_market"

    # 行政公文否决门（2026-12-14）：官方源的表单/指引模板话术（HMRC 等
    # 每日批量发布）骗得硬证据分但无卖家操作价值 → 不进精选，保留全量线。
    if contains_any_keyword(title_l, ADMIN_BOILERPLATE_KEYWORDS):
        return False, PICK_THRESHOLD_AMAZON, "admin_boilerplate"

    platforms = item.get("cross_platforms") or []
    is_amazon = any(p in AMAZON_PLATFORM_KEYS for p in platforms)
    threshold = PICK_THRESHOLD_AMAZON if (is_amazon or not platforms) else PICK_THRESHOLD_OTHER
    score = float(item.get("cross_score") or 0)
    if score < threshold:
        return False, threshold, "below_threshold"

    # 具体性门槛：既没有平台指向、也不是官方源、标题里也没有硬行动信号
    # （政策/费用/合规/物流）→ 属于泛资讯或标题党，不占精选版面。
    if not platforms and not (official_site_ids and sid in official_site_ids):
        if not contains_any_keyword(title_l, MARKET_ACTION_KEYWORDS):
            return False, threshold, "not_specific"
    return True, threshold, "ok"


def add_cross_relevance_fields(record: dict[str, Any]) -> dict[str, Any]:
    """Return a new dict with cross-border relevance fields added.

    Added fields:
        - cross_is_related: bool
        - cross_score: float
        - cross_label: str
        - cross_relevance_reason: str
        - cross_signals: list[str]
        - cross_platforms: list[str]
        - cross_sites: list[str]
    """
    relevance = score_cross_relevance(record)
    out = dict(record)
    out["cross_is_related"] = relevance["is_cross_related"]
    out["cross_score"] = relevance["score"]
    out["cross_label"] = relevance["label"]
    out["cross_relevance_reason"] = relevance["reason"]
    out["cross_signals"] = relevance["signals"]
    out["cross_evidence"] = relevance.get("evidence") or {
        "tier": "none", "action": [], "backing": None}

    # 市场分层分（2026-10-23 新增）：{"uk": 0.45, "au": 0.62}，
    # 前端市场视图按对应市场分排序
    out["cross_market_scores"] = compute_market_scores(record, relevance)

    # 决策维度（v5 P1-2）：钱/货/号/流量/效率/竞争，纯规则标注
    out["cross_dimension"] = compute_dimension(
        str(record.get("title") or ""), relevance.get("label"))

    # Platform detection
    text = f"{out.get('title','')} {out.get('source','')} {out.get('site_name','')}".lower()
    platforms = []
    for pk in PLATFORM_KEYWORDS:
        if pk in text:
            platforms.append(pk)
    out["cross_platforms"] = list(set(platforms))

    # Site/region detection（统一走 detect_market_sites：关键词 + 来源站点硬关联）
    out["cross_sites"] = detect_market_sites(
        f"{out.get('title','')} {out.get('source','')} {out.get('site_name','')}",
        site_id=str(out.get('site_id') or ''),
    )

    # 用户可读理由（借鉴 aihot reason 字段，2026-09-27 新增）
    # 放在 cross_sites 之后：兜底文案要用命中信号与市场做证据，不再输出空泛套话
    out["cross_why"] = _why_for_text(
        str(record.get("title") or "").lower(),
        relevance["label"],
        signals=relevance["signals"],
        sites=out["cross_sites"],
    )

    return out
