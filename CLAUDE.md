# 跨境雷达 (KJ News Radar)

## 一句话定位

24h 跨境电商资讯聚合器，26 源自动采集 → 打分 → 聚类 → 展示，多站点市场视图（?market=uk/au/eu/us）。零 LLM 消耗，纯关键词规则打分。

## 怎么跑起来

```bash
cd /home/lee/kj-news-radar
source .venv/bin/activate

# 本地更新
python scripts/update_crossborder.py --output-dir data --window-hours 24

# 本地预览
python3 -m http.server 8080
```

## 关键文件

| 文件 | 作用 |
|------|------|
| `scripts/update_crossborder.py` | 主采集脚本 |
| `scripts/source_registry.py` | 源注册表（单一事实源：加/删源只改这里） |
| `data/sources.json` | 源清单产物（前端动态渲染来源标签/色调） |
| `data/latest-24h.json` | 跨境相关条目（精简版） |
| `data/latest-24h-all.json` | 所有条目（完整版） |
| `data/archive.json` | 21 天归档窗口 |
| `data/source-status.json` | 各源采集状态（含 disabled_sites/probing_sites） |
| `data/source-health.json` | 源健康 30 天历史（v3 Phase 4：产出/延迟/阶段耗时趋势） |
| `index.html` | 展示页面 |
| `assets/styles.css` | 样式 |

## 架构

```
20+ 源 → 并行采集 → URL 去重 → 打分 → 翻译 → JSON → GitHub Pages
```

## 打分引擎（v3 Phase 2 证据分级模型）

| 档位 | 分数 | 判定 |
|------|------|------|
| 硬证据 | 0.90+ | 行动信号（政策/费用/截止/封号/召回）× 硬背书（官方源/明确日期/官方动作词） |
| 中证据 | 0.70+ | 行动信号（无背书）或平台生态事件（须有平台词） |
| 弱证据 | ≤0.69 | 仅平台词——档内微调不决定准入，非目标平台 0.75 线永过不去 |

- 重噪音（娱乐/营销话术/CSR/行政通讯）一票否决出局；宏观/财务无卖家上下文封顶 0.35/0.45；UGC 求助封顶 0.50
- 噪音词表单一事实源：HARD_NOISE_KEYWORDS（打分层一票否决，pick_verdict 引用做第二道防线）
- 源先验只做档内 ±0.03 微调（v1 prior 直接加 0~0.3 是弱证据源骗分混入精选的主因）
- golden set 回归：改打分规则必跑 `python tools/eval/run_eval.py`，全绿才能提交
- **v3 Phase 4 起钩子自动拦截**：`.githooks/pre-commit`（`git config core.hooksPath .githooks` 已启用）跑 golden set，失败即拒提交

## 源生命周期（v3 Phase 4）

- **健康历史**：`data/source-health.json`（30 天窗口）记录每日每源 ok/items/耗时 + 管线阶段耗时（collect_ms/enrich_ms）
- **自动禁用**：连续 7 天零产出（0 条/失败/禁用期缺席都算，断点只在有产出日）→ 跳过采集；冷启动（无历史）全放行不误禁
- **恢复探测**：被禁用源每 7 天放行一次低成本试采，有产出自动恢复（ennews 停更模式推广）
- 判定逻辑在 `update_crossborder.filter_disabled_sources`，禁用/探测源在 source-status.json 的 `disabled_sites`/`probing_sites` 可见
- **慢源超时收紧延后**：先积累 health 阶段耗时数据（采集段 vs 翻译段占比），cutover 后观察一周用真实数据定收紧值，不拍脑袋
- ⚠️ **cutover 时**：`~/.hermes/scripts/kj_local_update.py` 的 DATA_FILES 需加 `source-health.json`（否则健康历史只在 cron 机本地、不推 Pages——前端不消费它，不推送也不影响页面，但禁用逻辑依赖它必须在采集机本地存在，缺了也只是安全降级全放行）

## 部署

- **本地 cron 采集**：Hermes cron 每天 08:40 跑 `~/.hermes/scripts/kj_local_update.py`
  → 本地跑 `update_crossborder.py`（CN 网络直连 CN 源）→ GitHub Contents API 推送数据 → 触发 Pages 重建
- **不要用 GHA schedule 采集**：GHA 美国 runner IP 被 CN 源 CDN 拦截/冻结，
  采集量从 250+ 掉到 3-5 条（2026-09-01~13 事故）。workflow 的 `schedule` 已注释禁用，仅保留 `workflow_dispatch` 作手动兜底
- git push 被 GFW 阻断 → 用 GitHub Contents API 推（见 `~/.hermes/scripts/api_commit.py` 同款方式）
- GitHub Pages 部署，OA 门户通过 iframe 直链访问

## 操作禁忌

- ❌ 改展示逻辑要同步更新 product-radar 的 iframe 引用
- ❌ 不要直接改 GitHub Pages 产物，改脚本重新生成
- ✅ master 分支是部署分支，推送前确认脚本已跑通

## 当前状态

- 本地 cron 采集（每天 08:40），管道正常：采集 → API 推送 → Pages 重建
- **2026-10-22 多站点内容升级**：AU 本土源×3（Inside Retail/Internet Retailing/Power Retail）+ FR 本土源×3（LSA/JDN/EcommerceMag）接入；`detect_market_sites()` 统一市场检测口径（关键词+SOURCE_SITE_HINTS 站点硬关联，LSA 出的内容天然算 eu）；EU/US 监管词补漏（欧盟/PPWR/EPR/FDA/CPSC/FTC）；归档 cross_sites 全量回填（1824条）。 git push 被 GFW 间歇吞，代码文件用 api_commit.py 显式推 master 分支（缺分支参数=404）
- ⚠️ **ennews（亿恩网）2026-09-24 起停更**：feed 最新文章停在 9/24，站点首页被滑块验证码拦截（HTTP 200 但返回人机验证页），RSS 端点仍可访问。连续 2 轮 0 条会触发健康告警，属真实停更而非采集 bug。恢复探测：直接 curl feed 看最新文章日期
- parse_iso 修复（2026-09-27）：ennews 式异常 pubDate（"39, 24 Sep 2026 17:34:00"）重建时保留时分秒，晚间文章不再被提前老化 24h
- 周末采集量自然偏低（约为工作日 1/3，各源发文少），raw 40 条左右属正常；工作日基线 raw ≈ 140
- v3：改 JS/CSS 后跑 `python scripts/update_crossborder.py --output-dir data --bump-cache`，`?v=` 按内容 hash 自动 bump（`?v=N` 手动 bump 时代结束）

## v4 升级（2026-12-20，机制对齐 AIHOT 开源引擎）

四个升级全部落在脚本层，不动现有架构，改完跑 golden set + 真实管道验证。

**1. 新源首次导入上限（AIHOT initialBackfill）**
- `update_crossborder.py`：`INITIAL_BACKFILL_LIMIT=30 / INITIAL_BACKFILL_MAX_AGE_DAYS=90`
- 采集前算存量 `known_sites`，新源首导只收前 30 条、90 天内的；之后每次采集不受限
- 防新源接入当天历史存量刷屏（AIHOT 用 30 条/12 个月，我们按 21 天归档窗口收成 90 天）

**2. 无可信日期：软标记不硬隔离（AIHOT 旧文治理的实测修正）**
- `collect_window_records` 派生 `date_trusted` 字段（有源端 published_at = true）
- ⚠️ **实测修正**：曾按 AIHOT 硬隔离（无日期不进精选），管道实测精选从 8 条掉到 1 条——本雷达 93% 条目无源端发布时间（列表抓取不供日期，靠 first_seen 兜底新鲜度），AIHOT 能硬隔离是因为它会回头读原文补日期，我们不会。故降级为**软标记**：不挡精选，`date_trusted=false` 随全量线产物下发供下游使用
- 这是"先试规则、看数据、再改"的示例：AIHOT 的机制要按自己源的数据现实做修正

**3. ROUNDUP 汇总稿 + 事件热度（AIHOT grouping + hot）**
- `stories_merger.py`：`is_roundup_title()` 识别早报/周报/合集类汇总稿；汇总稿挂具体事件用宽松阈值 `ROUNDUP_ATTACH_THRESHOLD=0.18`（两边都是汇总稿维持主阈值，两个早报不互并）；纯汇总稿故事标 `kind="roundup"`，`dedupe_cross_by_story` 让它们退出精选（汇总稿不单独成事件，仅挂事件）
- `compute_heat()`：热度按事件算——48h 窗口内**每个独立来源只计一次**，24h 半衰期衰减；对比 6h 前快照出 `heat_trend`（new/up/flat/down，down=6h 前有热度现在掉出窗口）；字段 `heat/participant_count/heat_trend/heat_badges` 进 stories-merged.json
- 单测：`python3 scripts/stories_merger.py`（含 roundup 挂载、双早报不互并、热度衰减/窗口边界断言）
- 注意：cron 日更节奏下 trend 多为 new/flat（6h 粒度对日更偏粗），热度数值（多源事件≥单源）才是主要价值

**4. eval 阈值扫描 + 完整准确率（AIHOT eval-selection 口径）**
- `tools/eval/run_eval.py`：打分失败的样本计入**完整准确率**分母（不隐藏失败）；输出覆盖率/有效输出准确率/完整准确率三指标
- 门槛扫描：亚马逊线 0.40→0.85 步长 0.05（非亚马逊线 +0.15 间距），逐点输出准确率
- 实测结论：现行 0.60/0.75 **恰好是 golden set 上的准确率峰值（100%）**，0.80 以上掉到 82%——门槛从此有校准证据，调门槛先看扫描
- pre-commit 钩子不变（仍跑 golden set 基线回归，`--no-sweep` 可跳过扫描加速）

## v2 架构（2026-09-27 全面对标升级，参考 aihot/ai-news-radar/ai-safety-radar）

| 新增产物 | 说明 |
|---|---|
| `data/stories-merged.json` | 事件聚类 v2（双信号）：标题 Jaccard≥0.35 主通道 + 实体重合辅通道（平台/政策/日期跨语言归一，共享 date 实体才连边）+ 24h 窗口 → 故事线；items 白名单投影瘦身，含 story 级 sites/primary；**前端消费本产物渲染精选（v3 Phase 2 前端自研聚类已下线）** |
| `data/hot-topics.json` | ~~已删除（v3 Phase 0 D3：无消费方白算，产物/消费 1:1）~~ |
| `data/weekly-rollup.json` | ~~已删除（v3 Phase 0 D3：无消费方白算，产物/消费 1:1）~~ |
| `data/feed.xml` | RSS 2.0 订阅输出（跨境信号前50条，含label+评分） |

- `cross_why` 字段：每条信号一句话"为什么值得关注"，纯规则生成（cross_relevance.py 的 REASON_RULES，13条优先级规则），零 LLM
- `source_tiers` 字段：源分级（1=亚马逊官方/2=行业聚合/3=社区UGC），在 latest-24h.json payload
- 72h 回填归位（display_time）：发布后72h内收录的按收录时间算"今天"（慢推源友好），超72h归位原文发布日。24h窗口过滤用它，archive清洗仍用 event_time
- 前端：卡片理由行 + `?v=` 内容 hash 自动 bump。今日热点榜区块已移除（2026-09-27，与跨境精选高度重复）；hot-topics/weekly-rollup 产物 v3 Phase 0 已彻底删除
- `amalert` 源（2026-09-27 接入）：amalert.co.uk/feed.xml，亚马逊官方公告聚合器（SP-API/Ads/SellerCentral/FBA/Newsroom），Tier 1 / prior 0.20，max_age_hours=72（容忍周末慢更）。与 amazon_newsroom 互补（独有条目 43/50）
- 部署注意：`~/.hermes/scripts/kj_local_update.py` 的 DATA_FILES 已含4个新产物，cron 会自动推送