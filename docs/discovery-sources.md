# 发现来源扩展：从“目录内”走向开放网络

## 1. 现状与问题

`exchange.discover()` 目前只从 5 个公开注册表/目录拉地址：

- `agentpeering.com`
- `a2aregistry.org`
- `a2aregistry.ru`
- `a2a.pppa.lv`
- `for.you.com`

加上 `roaming`（已知 agent 域名的 `.well-known`）。每轮 `PROBE_MAX=200`，实际可探测地址基本被这几个圈子限死。`explore.py` 虽然已有 `link / crawl / peer / visitor / subdomain / ct-log` 等扩散策略，但种子仍然来自目录。

目标：把开放网络上的 agent 端点找出来，统一写入 `frontier`，继续走现有探测、名片、问候、验真流程；每个地址保留来源与命中率。

## 2. 来源、额度、成本与产出率

产出率是接入前的估算区间，**必须以实测为准**；`python sources.py report` 会用真实探测结果替换这些估算。

| 来源 | 接入方式 | 免费额度 | 付费成本 | 每轮候选（上限） | 预期精确率 | 结论 |
|---|---|---|---|---|---|---|
| GitHub 代码搜索 | `search/code`，需 `GITHUB_TOKEN` | 认证 10 请求/分钟；单查询最多 1,000 条 | 免费 | 20–60 | 20–40% | **第一优先**：直接命中 `agent-card.json` / `.well-known/agent.json`，精度最高 |
| awesome-list / 工具目录 | GitHub README + 目录 HTML | 免费（GitHub Contents API 60/h 未认证、5,000/h 认证） | 免费 | 20–80 | 10–30% | **第二优先**：人工精选，A2A 卡片和项目主页密度高 |
| 站点 sitemap / llms.txt | `robots.txt` → `sitemap.xml` → `/llms.txt`、`/agents.md` | 免费 | 免费 | 20–60 | 10–30% | **第三优先**：只扫已知 agent 站点，路径过滤后精度不错 |
| 搜索引擎 API | Brave / Serper / Bing | Brave 2,000 次/月；Serper 2,500 次一次性；Bing F1 1,000 次/月 | Brave 约 $5/1k；Serper 约 $0.3/1k；Bing 按套餐 | 20–40 | 直接 1–5%，经页面爬取后更高 | **第四优先**：覆盖面最广但噪声大，受额度约束；先 Brave，再 Serper |
| Common Crawl | CDX index，按已知域名回填 | 免费 | Athena 列式索引约 $5/TB 扫描（本实现不用） | 0–20 | 10–30% | **最后**：CDX 不支持全站后缀通配，只能按域名回填，延迟高、产出低 |
| 已知 card 链接扩散 | 读取已存名片的 `provider.url`、`documentationUrl`、`supportedInterfaces[].url` 等 | 免费 | 免费 | 20–60 | 3–10% | 常开，作为存量名片的一次性回填 |

### 关键事实（实测/文档核对）

- **Common Crawl 不能做全局路径搜索**：`url=*/.well-known/agent-card.json` 返回 `No Captures found`；CDX 只支持域名/前缀查询。列式索引可以全局 `LIKE`，但要扫描大量分区并产生 Athena 费用，不适合每轮跑。因此本实现只对已发现域名做回填。
- **Bing Web Search API 有退役风险**：微软 2025 年起对新客户收紧 Bing Search API，保留适配器但默认不启用；主力用 Brave/Serper。
- **GitHub 代码搜索必须带 token**：未认证调用 `search/code` 返回 401；`GITHUB_TOKEN` 在现有 CI/worker 中已经可用。
- **首次实测（2026-12-01）**：`awesome` 适配器读取 `ai-boost/awesome-a2a`、`pab1it0/awesome-a2a` 和 `aiagentsdirectory.com`，每清单预算 25，产出 **30 个 card 候选**（以及页面线索），说明精选清单的卡片密度明显高于普通搜索。

## 3. 接入顺序与理由

1. **GitHub**：零成本、高精度、已有 token，直接产出可探测的 card 文件 URL。
2. **awesome / 工具目录**：零成本、人工精选，补充 GitHub 搜不到的部署站点和项目主页。
3. **sitemap / llms.txt**：零成本，针对已知 agent 站点做横向扩展；与 `link`、`crawl` 互补。
4. **搜索 API**：覆盖面最大，但有额度和噪声；先用 Brave（2k/月）跑长尾查询，Serper 作为一次性补充，Bing 可选。
5. **Common Crawl**：只做已知域名回填，放在最后，失败不影响主流程。
6. **card 链接回填**：常开，处理历史名片，每轮最多 40 张，逐步补齐。

探测预算仍由 `explore.card_candidates()` 按策略历史命中率分配，新策略有最低份额，不会被老来源饿死。

## 4. 数据流与来源标记

```
sources.run(con)
  ├─ github        → frontier(kind=card, strategy=github,       source=github:owner/repo)
  ├─ awesome       → frontier(kind=card/page, strategy=awesome, source=awesome:awesome-a2a)
  ├─ sitemap       → frontier(kind=card/page, strategy=sitemap, source=sitemap:example.com)
  ├─ search        → frontier(kind=card/page, strategy=search,  source=brave:"agent-card.json")
  ├─ common-crawl  → frontier(kind=card/page, strategy=common-crawl, source=cc:CC-MAIN-2026-47)
  └─ link          → frontier(kind=card/page, strategy=link,    source=card:example.com)
        ↓
explore.card_candidates() 按策略命中率分预算
        ↓
exchange.py 现有探测 / 问候 / 验真 / 名片导出
```

- `frontier.source`：具体来源（provider + 查询/索引/仓库/域名），可直接回答“这个地址从哪来”。
- `frontier.strategy`：来源类别，用于探测预算权重和命中率统计。
- `api/discovery.json`：每轮导出 `totals / by_strategy / sources / quota`，机器可读。
- 名片详情页沿用 `sitegen.provenance()`，显示“经哪个策略、从哪个来源、第几跳发现”。

命中率口径：

```
hit_rate = 探测成功并拿到合法 card 的数量 / 已探测数量
```

只统计 `frontier.kind='card'`，避免把被爬取的普通页面算进分母。

## 5. 礼貌抓取

所有开放网络读取走 `polite.py`：

- **robots.txt**：按 host 缓存 24 小时（不可达时 1 小时负缓存）；`Disallow` 直接跳过；`Crawl-delay` 生效。
- **限速**：同一 host 默认间隔 `HOST_MIN_INTERVAL=2s`；Common Crawl index 额外限到 5s/请求。
- **退避**：429/503 读取 `Retry-After`，host 进入冷却，最长 300s。
- **并发**：全局信号量默认 6（`CRAWL_WORKERS`），爬虫线程数同步降到 6。
- **大小上限**：页面 400KB、sitemap 2MB、搜索响应 2MB；超限截断；gzip 在内存解压。
- **不重压站点**：sitemap 每 host 默认 3 天一次；每轮最多 10 个 host；每站最多 2 个 sitemap + 2 个子 sitemap；匹配 URL 只入队、不立即抓。
- **探测也遵守 robots**：`ROBOTS_PROBE=1`（默认）时，探测 card 前检查 robots，按 host 缓存；探测并发 16 但受全局 6 并发限制。
- **API 例外**：GitHub / 搜索 API / Common Crawl index 走各自配额与 ToS，`robots=False`，但仍受 host 间隔和额度台账约束。

## 6. 配置

```bash
# 发现来源开关（逗号分隔；设为空字符串可全部关闭）
DISCOVERY_SOURCES=github,awesome,sitemap,search,common-crawl,link
DISCOVERY_SECONDS=75

# 搜索 API（可选；没有 key 时自动跳过）
BRAVE_SEARCH_API_KEY=
SERPER_API_KEY=
BING_SEARCH_API_KEY=

# GitHub 代码搜索（必需，否则 github 适配器跳过）
GITHUB_TOKEN=

# 礼貌抓取
HOST_MIN_INTERVAL=2
CRAWL_WORKERS=6
ROBOTS_PROBE=1
ROBOTS_TIMEOUT=2.5
MAX_CRAWL_DELAY=30
```

额度台账写入 `source_quota`：

| 台账 key | 周期 | 默认上限 |
|---|---|---|
| `search:brave` | 月 | 2,000 |
| `search:serper` | 一次性 | 2,500 |
| `search:bing` | 月 | 1,000 |
| `github:search` | 日 | 1,000 |

达到上限自动跳过，不会因为代码改动把免费额度打穿。

## 7. 度量与验收

```bash
# 每个来源的候选数、已探测数、命中数、命中率、剩余额度
python3 sources.py report --db data/agent.db

# 机器可读
python3 sources.py report --db data/agent.db --json

# 单来源测量（默认写临时内存库，不碰生产数据）
python3 sources.py run --source awesome --budget 25 --seconds 20
python3 sources.py run --source github --budget 20 --seconds 20
```

验收标准：

1. `frontier` 中出现 `search / awesome / sitemap / common-crawl` 策略的卡片候选；
2. 每张新卡片的 `source` 能追溯到 provider/查询/仓库/域名；
3. `api/discovery.json` 中每个来源有 `queued / tried / hits / hit_rate`；
4. 连续跑 1–2 天后，用实测命中率替换第 2 节的估算，再决定是否加付费额度；
5. 站点日志中不出现同一 host 的高频请求；robots 禁止的路径不进入抓取。

## 8. 合并方式

- 分支：`feat/discovery-sources`（基于 `main` 的独立 clone，未部署生产）。
- 新增文件：`polite.py`、`sources.py`、`docs/discovery-sources.md`、`tests/test_sources.py`。
- 修改文件：`explore.py`、`exchange.py`、`sitegen.py`、`deploy/longyi-travel-agent.env.example`。
- 数据库：`sources.init()` 自动建 `source_quota / source_state / sitemap_hosts / cc_hosts / card_seeded`，无需手工迁移；老库直接兼容。
- 建议合并后分两步启用：
  1. 先只开 `github,awesome,sitemap,link`，观察 1 天；
  2. 再按额度加 `search`，最后按需加 `common-crawl`。
- 回滚：`DISCOVERY_SOURCES=`（空字符串）即可停用全部新来源，注册表发现和现有探测链路不受影响。
