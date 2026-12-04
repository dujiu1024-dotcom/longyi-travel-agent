# 名片夹性能优化记录 / Cards-page performance changes

生成时间：2026-12-04 · 范围：cards.html 及其筛选路径 · 三次改动均已部署到生产并验证

用户反馈名片夹（`cards.html`）加载和筛选很慢。排查后定位到三个独立的性能反模式：**把大体积数据内联进初始 HTML**、**在浏览器里做本该服务端算的分组**、**为几个计数拉取全量数据**。三次修复都已上线，每条路径都从"秒级甚至分钟级"降到"亚秒到 3 秒"。

## 总览

| # | 问题 | 根因 | commit |
|---|------|------|--------|
| 1 | 页面本身加载慢 | 4236 条详情页链接全部内联进初始 HTML | `e6c6054` |
| 2 | 点档位筛选极慢 | 为在浏览器里算档位，拉取全量 `grid.json` | `1a09456` |
| 3 | 初始加载未分类计数慢 | 为 4 个计数串行拉 4 页 `other` 数据 | `182e6d3` |

## 1. 静态索引懒加载（`e6c6054`）

**根因**：`cards.html` 是部署时生成的静态页，`deploy/build_cards_index.py` 把全部 4236 条详情页链接内联进一个折叠的 `<details>` 块（约 344KB），整页 gzip 后 107KB。这些链接是给爬虫和无 JS 读者的 SEO 兜底，但**每个访客无论是否展开都要全量下载**。

**改法**：部署时只内联前 300 条（`CARDS_STATIC_INLINE` 可配），其余由已加载的 `api/grid.json` 按需渲染（`expandStatic()`），零额外请求。爬虫和无 JS 读者保留前 300 条 + `api/cards.json`。

| 指标 | 改前 | 改后（生产实测） | 变化 |
|---|---|---|---|
| 整页 gzip 体积 | 107,405 B | 19,035 B | **-82%** |
| 首屏内联链接 | 4,236 条（全量） | 300 条 | 仅 7% |
| 静态索引块 | ~344 KB | ~22 KB | **-94%** |
| 页面加载 | 卡 12s+ | ~1.1s | — |

## 2. 档位筛选走分页 API（`1a09456`）

**根因**：档位（验真通过 / 已观测 / 未确认）是客户端 `trustTier()` 从原始 `verify` 状态**派生**的分组，服务端不认识。于是前端 `loadTier()` 只能把整个 `api/grid.json`（原始 5.4MB / gzip 1.2MB）拉到浏览器再过滤——线上实测一次 **total=104s**（TTFB 仅 0.9s）。

**改法**：
- `server.py` 新增 `_tier_of()`，服务端派生三档（verified / `unreachable`+`invalid_endpoint`→unconfirmed / 其余→observed），与客户端口径逐条一致
- `api/cards` 支持 `?tier=` 筛选，并返回 `facets.by_tier`
- `loadTier()` 改用分页 API，删掉全量 grid 依赖和已无用的 `keepLocal()`

| 指标 | 改前 | 改后（生产实测） | 变化 |
|---|---|---|---|
| 点档位按钮 | 拉 1.2MB grid，**~104s** | 1 个分页请求 ~16KB | **~1–3s** |
| 档位计数来源 | 客户端派生 | 服务端 `by_tier` | verified / observed / unconfirmed 三档加总 = 全量（部署时 4248，随爬虫增长） |

## 3. 未分类计数单次接口（`182e6d3`）

**根因**：每次进 `cards.html`，`loadOtherCounts()` 为填 4 个计数（未分类总数 / 无描述 / 技能名无匹配 / 领域无关键词），把整个 `other` 分类的数据分 4 页全部拉回来（每页 TTFB 3–5s，共 ~108KB）。

**改法**：
- `server.py` 新增 `_has_desc()` + `_other_split()`，一次遍历算好拆分；`/api/other-counts` 端点返回
- `loadOtherCounts()` 改为单次请求该端点

| 指标 | 改前 | 改后（生产实测） | 变化 |
|---|---|---|---|
| 初始加载未分类计数 | 串行 4 页，~108KB | 1 次 `other-counts` | **111 B** |
| 计数正确性 | 客户端算 | 服务端算 | total 与 `api/cards?category=other` 一致 ✓ |

## 验证

- 三次改动各配了针对性单测（档位派生 13 个、未分类拆分 10 个、静态索引懒加载 4 个），部署机单测门禁全过
- 每次都在生产页用真实浏览器做端到端点击验证：确认实际网络请求数、渲染条数、计数正确
- 首次部署 `1a09456` 被 post-deploy smoke 拦下并自动回滚，是 en/a 静态页在部署窗口的瞬时抖动（该页由 Caddy 直出，不经改动的路由，5 次复现全过），与改动无关；重跑部署即成功

## 顺手修的既有缺口

`openapi.json` 的 Card schema 一直缺 `provider_site` 字段（`exchange.py` 早已输出，但未文档化）。这导致任何测试重新生成 `api/cards.json` 快照后全量套件就会失败——会卡住部署门禁。已补登记。

## 剩余事项

剩余的大 JSON（`cards.json` 299KB、`grid.json`、`verifications.json`）传输慢，根因是**跨境带宽**（同站静态 `site.css` 也仅 6.7KB/s），不是服务端问题。已确认没有页面初始加载会拉它们（`stats.html` 走 `stats.json` 里的预计算 `cardstats`，实测 `cards.json` 请求为 0），普通用户无感知，当前优先级低。
