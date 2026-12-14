# 五阶段改造计划 · 后端评审意见

评审日期：2026-12-15　评审范围：计划本身（只读，未改代码）　评审视角：后端 / 数据与写入路径

## 结论

**总体：有条件通过。**

- 阶段一（止血）、阶段二（安全收口）、阶段三（发布门禁）方向正确，可以在补齐条件后按 12-16 / 12-17 放行。
- **阶段四按当前文字方案与 12-19 日期，反对直接执行**：不是方向错，而是「追加写入 + `verifications` 继续表示最新一条 + `/v/{id}` 区分版本」三者之间缺少一个明确的身份规则，且工作量被低估。拆分并补条件后可转为通过。
- 阶段五依赖阶段四的 URL/版本口径，12-22 的验收日期不现实，应顺延。

---

## 一、阶段一与阶段四的数据源、写入路径与后端工作量

### 1.1 真实数据源与写入路径

当前系统只有一个真相源：`data/agent.db`。其中与这两个阶段相关的是两张表：

- `cards.doc`：名片当前状态（`exchange`、`verify_tier`、`skill_checked`、`probe` 等），由巡游 worker 写入。
- `verifications`：一条名片一条签名记录，`subject_url` 有 UNIQUE 约束（`db.py:57-61`），记录体是 `record` JSON，`id` 由 URL 确定性生成（`verification.py:44-45`）。

写入路径是单点的，这是阶段四最大的有利条件：

```
exchange 每轮 / api/verify / rejudge / selfcheck / capability
        └─ verification.build_record()      # 组装、哈希、Ed25519 签名
             └─ verification.upsert()        # 唯一的表写入点
```

读路径则分散：

- 阶段一相关：`exchange.build_static()` 每轮生成 `api/stats.json`、`api/home.json`、`api/grid.json`、`api/encounters.json`、`cards.md`、`sitemap*.xml` 与 `a/<slug>.html`（`exchange.py:884-959`），再由 Caddy / 应用静态提供；`/api/verifications*`、`/v/*`、`/api/verify` 是 server 实时查库（`server.py:2255-2278`、`2515-2526`）。
- 阶段四相关：约 20 个模块直接读 `verifications` 或调用 `verification.get(record_id(url))`，包括 `trust.py`、`milestones.py`、`diary.py`、`intel.py`、`atlas.py`、`reciprocal.py`、`citation_track.py`、`selfcheck.py`、`mcp_tools.py`、`rejudge.py`、`capability.py`、`deploy/backup_restore.py`、`deploy/key_sample.py` 等。

### 1.2 阶段一：后端要背多少

阶段一表面是站点前端，但**数字与层级的数据契约在后端生成的产物里**，后端不能只做旁观者。后端工作量约 **1～1.5 人日**：

1. **统一数字口径（约 0.5 人日）**
   - `api/stats.json` 由 worker 每轮生成，`cards` 来自名片数、`verify_sum` 是名片侧 `by_verify` 求和（`exchange.py:913-929`）；而 `/healthz`、`/api/verifications.json` 数的是 `verifications` 表行数（`server.py:2245-2246`、`2273`）。两者天然可能差几十条（当前计划口径是 7,938 张名片 / 7,970 条验真）。
   - 阶段一验收要求「页面数字等于接口值」，必须先定义**唯一口径**：页面上的「验真条数」到底等于 `verifications` 行数，还是等于名片侧统计。建议在 `stats.json` 增加 `version`、`verification_records`、`verified_records`、`pass_rate`、`generated_at`，并明确 `/api/stats.json` 是快照、`/api/verifications.json` 是实时值，页面不得把两者混用。
2. **版本单一来源（约 0.3 人日）**
   - 目前至少五个版本号：`agent-card.json` 1.5.1、`.well-known/agent-card.json` 1.5.1、`server.json` 1.1.0、`mcp_tools.py:29` 1.0.0、页面页脚 v1.2.2（`index.html:61`、`verify.html:63`、`cards.html:80`）。
   - 阶段一要求「页脚版本等于 agent-card 版本」，后端需要把 agent-card 版本暴露进 stats（或提供一个只读 `/api/version.json`），并加一致性测试。**MCP server 版本与 agent-card 协议版本不是一回事**，不能强行统一成一个数字，文档必须写清。
3. **层级不再兜底成 L1（约 0.5 人日 + 测试）**
   - 兜底点不止一处：`sitegen.py:165`、`sitegen.py:327`、`verification.py:821`（JSON-LD）、`verification.py:892`（页面展示）、`exchange.py:908`（`by_tier` 统计）。去掉兜底后，`by_tier` 的 `L1` 求和不等于 `verified`，必须新增 `unknown` / `未分级` 桶；否则统计页会出现「通过 3,087，但三层相加不等于 3,087」。
   - 层级词表目前散在 `sitegen.TIER` 与 `verification` 文案里，按团队规则应统一进 `status.py`，否则阶段四再动版本展示时会二次返工。

**阶段一后端返工点**：`sitegen.py`（层级、详情页）、`verification.py`（JSON-LD、展示文案）、`exchange.py`（stats、by_tier）、`tests/test_cards_tier.py`、`tests/test_website.py`、`tests/test_docs_consistency.py`，以及 `for-ai.md` / `llms.txt` 中与数字、版本、层级相关的段落。

### 1.3 阶段四：后端要背多少

阶段四不是「加一张表」而是**改公开身份模型**。后端至少 **6～8 人日**，另加 1 人日迁移与备份演练缓冲：

| 工作块 | 内容 | 粗估 |
|---|---|---|
| 4a 设计与迁移 | 版本表、旧 id 冻结/别名、一次性迁移、回滚兼容 | 2～2.5 人日 |
| 4a 写入路径 | `build_record` / `upsert` 追加语义、去重、`force` 修复路径改造 | 2 人日 |
| 4b 读路径与公开 API | `get` / `/v` / `/api/verifications*` / badge 的版本与最新解析 | 1.5～2 人日 |
| 4b 计数与展示 | 引用 vs 验证分开计数、排除自引用、sitegen 链接与 sitemap | 1～1.5 人日 |
| 测试/备份/文档 | 587 用例回归、备份恢复演练、接口文档 | 1.5～2 人日 |

**阶段四会返工的位置**（按影响排序）：

1. `verification.py`：`record_id()`、`get()`、`upsert()`、`list_records()`、`seed_from_cards()`、`render_page()`、`verification_jsonld()`。
2. `server.py`：`_verification()`、`_verification_page()`、`_verifications()`、`_paid_verify()`（按 URL 取记录）、`_badge()`。
3. `sitegen.py`：`enrich_slim()` 的 `vid`（`:171`）与详情页 `/v/{vid}` 链接（`:384-395`）。
4. `citation_track.py`：`records_for_domain()` 全表扫描（`:320-340`）、`badge_request()` 的 `?id=` 解析（`:355-373`）。
5. 统计与派生模块：`trust.py:59`、`milestones.py:23-25`、`diary.py:191-208`、`intel.py:140`、`atlas.py:312`、`reciprocal.py:217`、`mcp_tools.py:210`。
6. 运维与备份：`deploy/backup_restore.py:148` 只校验 `verifications` 的 evidence hash；`deploy/key_sample.py:53`；`longyi-backup` 的逐表行数与 `schema.sql`。
7. 测试：`test_core.py:217-219` 明确断言 `record_id` 稳定，阶段四若改 id 生成规则必须保留该契约或显式改测试与文档。

---

## 二、阶段二三項安全改动：哪一项在现有部署流程下风险最高

**结论：授权密钥 fail-closed 风险最高，明显高于另外两项。**

| 改动 | 故障模式 | 爆炸半径 | 与现有部署流程的耦合 |
|---|---|---|---|
| 授权密钥 fail-closed | 启动失败或 ops 接口全 401，worker 授权写入失败 | 整个 Web 单元 / 部署门禁 | **高**：依赖环境变量与 smoke，部署先重启后冒烟 |
| `/api/verify` 独立小池 + 硬超时 | 外部验真 429/504，最坏仍拖住共享线程 | 单路由 / 外部调用方 | 中：若阶段三把真验签放进 smoke，会让冒烟不稳定 |
| `/api/encounters` 缓存键/锁表/限速 | 缓存未命中、过滤结果变化、429 | 单只读接口 | 低：不影响启动与 smoke |

### 2.1 为什么是授权密钥 fail-closed

风险不在代码复杂度，而在**它把一个环境配置前提变成了启动/鉴权前提**，而现有部署流程没有为这个前提做预检：

1. 现状 `_require_ops()` 是「有 secret 就比对，没有就 401」（`server.py:1685-1693`），并且接受 `OPS_ADMIN_TOKEN` **或** `PROBE_AUTH_SECRET`。`authorization.py:60-71` 还有一层兜底：两个环境变量都没有时，退到签名私钥派生，再退到 `local-dev-only`。
2. 生产文档只要求 `PROBE_AUTH_SECRET`（`DEPLOY.md:73-84`），`deploy/longyi-travel-agent.env.example:21` 的 `OPS_ADMIN_TOKEN` 是空值。也就是说：**当前生产很可能没有独立的 `OPS_ADMIN_TOKEN`**。
3. `deploy/smoke.sh:101-137` 要求 `/api/actions`、`/api/intel.json` 匿名 401、授权 200；它优先取 `OPS_ADMIN_TOKEN`，没有才回退 `PROBE_AUTH_SECRET`。如果 fail-closed 的含义是「只认 `OPS_ADMIN_TOKEN`」或「缺失即拒绝启动」，那么：
   - 服务启动失败 → `deploy.sh:315` 重启后 Web 直接不可用；
   - 或服务能起但 ops 接口 401 → smoke 在 `deploy.sh:329-331` 失败；
   - 两种情况都会走到 `deploy.sh:332-345` 的自动回滚，**但部署已经把 Web 和 worker 各重启了一次**，worker 还可能被 `try-restart` 打断当前一轮（历史上有 SIGTERM 后 120 秒被 SIGKILL 的问题）。每次重试部署都会重复一次。
4. 更隐蔽的是 worker：`authorization.py` 的 HMAC 密钥和 `/authorize`、`/deny`、`/stop` 共用 `PROBE_AUTH_SECRET`。如果 fail-closed 同时收紧这层，已签发且 24 小时有效的授权 token 会全部失效，worker 的授权写入也会失败，而当前没有双密钥过渡机制。
5. 阶段三的回滚只覆盖 Caddyfile、应用代码与静态站，**不覆盖 `/etc/longyi-travel-agent.env`**。如果问题出在环境变量，回滚代码并不能恢复。

**建议的安全落地方式**（不改变 fail-closed 目标，只改变节奏）：

- 先在运维侧把 `OPS_ADMIN_TOKEN` 写入生产 env 与 worker env，用只读探针确认 token 可用；这一步不进代码发布。
- 代码先支持**双 token 校验**（新 token 优先，旧 `PROBE_AUTH_SECRET` 保留一个发布周期），并打印一次弃用告警。
- 加 `OPS_AUTH_STRICT=1` 开关：默认 0，确认一个周期后再打开；缺失密钥时**启动失败只允许在 strict 模式发生**。
- `deploy.sh` 在重启前增加环境预检：`OPS_ADMIN_TOKEN` 非空、worker env 可读、smoke 使用的 token 与运行进程一致。没有预检就不应该让 fail-closed 代码上线。

### 2.2 另外两项的真实风险

- **`/api/encounters`：低风险，但当前问题比计划描述更具体。** 缓存键直接用原始 query（`server.py:1815`），每个不同参数组合都会新增一个 `_TTL_BUILD_LOCKS` 条目；`_TTL_CACHE` 有 256 上限，**锁表没有上限**（`server.py:34-55`）。同时 GET 路由没有 `_limited()`，可以无限制造变体。归一化键（排序、只保留有效字段、钳制 page/per）是对的；锁表也要随缓存一起淘汰。注意该路由会被 `_observe_read` 记为 `cards` 读取（`server.py:1925-1927`），限速后统计口径会变，周报要同步说明。
- **`/api/verify`：中风险，且「独立小池」在 ThreadingHTTPServer 里不等于真正隔离。** 当前验真在请求线程里同步做「名片发现 30 秒 + 握手 30 秒」（`verification.py:710-741`），共享全局 64 个线程槽（`server.py:1492`）；64 个慢验真就能让 `/healthz` 拿到 503。即使加一个独立信号量，处理线程仍然占着全局槽位等 future，**独立池只能限制并发数，不能把 `/healthz` 从全局池里救出来**。要真正隔离，需要在 accept 阶段按路径拒绝、独立端口/进程，或把总预算压到足够短。硬超时也有语义问题：Python 线程无法被安全取消，返回 504 后底层 `urllib` 线程仍会继续跑并可能回写数据库；必须把 deadline 传进 `probe_matrix` 的 socket 超时，而不是在 handler 层 `future.result(timeout=...)` 一走了之。

---

## 三、阶段四「新增版本表、`verifications` 继续表示最新一条」是否可行

**方向可行，但按字面组合不可行。** 「追加写入」和「`verifications` 表示最新」本身不矛盾；矛盾在于 **`/v/{id}` 的 `id` 目前是 URL 派生的，不携带版本**。只要后续检查继续追加，同一个 `/v/{id}` 就会指向不同内容，旧引用里的 `evidence.sha256` 必然对不上。这正是阶段四验收要解决的「旧引用 SHA 复验后仍可验签」，但当前方案没有给出旧 id 的归属规则。

### 3.1 必须先回答的身份问题

当前事实：

- `id = "v_" + sha256(url)[:16]`，`subject_url` UNIQUE（`verification.py:44-45`、`db.py:58`）。
- `upsert` 是 `INSERT OR REPLACE`，按 `checked_at` 防旧覆盖新（`verification.py:480-508`）。
- `/v/{id}`、`/api/verifications/{id}.json`、badge `?id=` 都按这个 id 取记录。

因此阶段四必须明确：

1. **旧 id 代表什么？** 建议冻结：迁移时把每条现有记录写成一个不可变版本，旧 `v_<urlhash>` 永久指向这个版本，`/v/{old}` 永远返回它。
2. **最新记录怎么访问？** 新增版本 id（如 `v_<urlhash>_<checked_at>_<hash8>`），`/v/{version_id}` 精确取版本；最新通过 `/v/{old}?latest=1` 或 `/api/verifications/{old}/latest.json` 访问。
3. **`verifications` 表继续表示最新** 是可行的，它保留 `subject_url UNIQUE` 与现有 20 个读模块的兼容性；版本表只服务公开引用与审计。
4. **`/api/verifications.json` 默认只返回最新**，否则条数会从 7,970 变成数十万，所有消费者和页面分页一起坏。

如果坚持「`/v/{id}` 永远返回最新」，那么阶段四的不可变目标只能放弃一半；这一点必须在计划里明说，不能留给实现阶段猜。

### 3.2 实现坑（按严重度）

1. **追加频率与存储放大。** `checked_at` 每次探测都会变，`evidence.sha256` 也会变，所以「每次检查都追加」等于每探一次多一条。按当前 7,938 张名片、53.9 轮/天估算，每轮 100 条就是约 5,400 条/天；若吞吐收紧到 96 轮 × 200 条，就是约 19,000 条/天。单条 `record` 还包含最多 20 KB 的 `evidence.raw`（`probe_matrix.py:267`），月增量会到 GB 级，直接拖慢 SQLite、`/api/verifications.json` 的 30 秒缓存重建和每日 JSONL 备份。
   **必须定义「实质性版本」**：只在 `result`、`level`、`tier`、`skill`、`protocol_actual`、`blocked_step` 变化，或 `reason in (rejudge, selfcheck, capability, verify)` 时追加；其余只更新最新行。再配一个保留策略（如每卡每天最多一条 + 所有状态跃迁），并对版本表的 `evidence.raw` 做截断。
2. **`force=True` 修复路径与不可变直接冲突。** `rejudge.py:133-152`、`selfcheck.py:735-738`、`capability.py:537/579` 都是「用同一 `checked_at` 重签并覆盖」。阶段四后它们必须改成追加一条带 `reason`、`supersedes` 的新版本，旧版本原样保留；否则不可变只是表面文章，而且旧引用会在一次 rejudge 后失效。
3. **id 在签名体内。** `build_record` 先把 `id` 放进待签对象，再算 `evidence.sha256`、再签名（`verification.py:392-454`）。如果版本 id 由内容哈希生成，会出现「id 依赖哈希、哈希依赖 id」的循环；需要两段式：先算不含 id 的 payload 哈希生成 id，再写入 id、算 evidence 哈希、签名。必须保证旧记录的 `evidence.sha256` 语义不变，否则验签文档和 smoke 一起返工。
4. **同秒并发与去重。** `upsert` 的排序守卫只比较 `checked_at` 字符串，同秒时依赖 `force` 区分（`verification.py:484-489`）。版本表应使用内容哈希或 `(subject_url, checked_at, signature)` 唯一键 + `INSERT OR IGNORE`，并把「最新」更新放在同一事务里；否则 web、worker、rejudge 三方并发会写出重复版本或让最新指针倒退。
5. **写放大与锁竞争。** `upsert` 目前每条记录单独 `commit()`（`verification.py:501-503`）。追加表后每次探测写两处，再叠加吞吐目标，SQLite 的写锁竞争会明显上升。阶段四应顺手把每轮/每批写入包进一个事务，但这会和吞吐改造共用同一段代码，必须串行排期，不能两边同时改。
6. **读模块语义分叉。** `verifications` 保持最新时，`trust`、`milestones`、`diary`、`intel`、`atlas` 大多不用改；但 `citation_track.records_for_domain()` 是全表扫描（`:320-340`），如果扫到版本表会重复计数；`sitegen` 的 `vid` 和 badge `?id=` 必须能同时解析旧 id 与版本 id；`selfcheck` 现在逐条验签（`:163`），版本表会让它从 8 千条变成几十万条，需要改为「最新全量 + 版本抽样」。
7. **备份与回滚。** `deploy/backup_export.py` 会动态导出所有表，新表会自动进 JSONL；但 `deploy/backup_restore.py:148` 只对 `verifications` 做 evidence hash 校验，版本表需要同样的校验与逐表行数，`longyi-backup` 的 `_tables.json`/`schema.sql` 也要重新生成。迁移必须**只增表、不改 `verifications` 结构**，这样阶段三回滚到旧代码时旧代码能忽略新表；否则代码回滚后数据库回不去。
8. **公开页与 SEO。** `/v` 页面现在把 JSON-LD、canonical、`evidence.page` 都指向同一个稳定 URL。版本页如果全部可索引，阶段五的 sitemap 会瞬间多出几万到几十万 URL；版本页应 `noindex` 或 canonical 到主体页，sitemap 只收主体页/新鲜凭证页。
9. **L2 证据字段。** 阶段四的版本内容会包含 `check.tier`、`check.skill`、`skill_summary`、`skill_executed`（`verification.py:439-445`）。这些字段变化必须触发新版本，不能回写旧版本；同时旧版本没有这些字段仍然要能验签，展示层不能兜底成 L1。

### 3.3 建议的落地形态

- `verifications`：保持现状，作为「最新一条」的物化视图，读模块基本不动。
- `verification_versions`：追加写，主键 `version_id`，带 `subject_url`、`checked_at`、`record`、`signature`、`key_id`、`reason`、`supersedes`、`material`。
- `verification_aliases`（或版本表内 `alias_id`）：把旧 `v_<urlhash>` 固定映射到迁移时的版本。
- 公开语义：`/v/{old}` = 冻结版本；`/v/{version_id}` = 精确版本；`/v/{old}?latest=1` = 最新；`/api/verifications.json` = 每主体最新一条，附 `version_id`。
- 迁移：一次性、`BEGIN IMMEDIATE`、先备份、可重入、只增表；迁移脚本和阶段三的 DB 快照一起演练。

---

## 四、串并行顺序与后端现实工期

### 4.1 依赖关系

```
阶段一数据契约（版本/数字/层级）
   ├─ 前端页面（12-16）
   └─ 阶段四的展示口径（tier 空值、canonical URL）

阶段二（安全收口）
   └─ 阶段四（同一批文件 server.py / verification.py；且需要稳定吞吐做迁移演练）

阶段三（发布门禁）
   └─ 阶段四的硬前提：发布前 DB 快照 + 可回滚演练
        （当前 deploy.sh 只备份 static/app-code，不备份 data/agent.db）

阶段四 4a（表/写入/冻结旧 id）
   └─ 4b（公开解析/ badge / 计数 / sitegen）
        └─ 阶段五（sitemap / robots / 结构化数据 / IndexNow）
```

关键点：

- **阶段三的「发布前 DB 快照」必须早于阶段四**，这是硬门禁。没有数据库快照和恢复演练，不能做身份模型迁移。
- 阶段二和阶段四都改 `server.py`、`verification.py`，单人后端不要并行开工，否则合并冲突和回归定位成本会吃掉收益。
- 阶段五的 sitemap 分片依赖阶段四「哪个 URL 是主体页」的决定；4a 完成即可开始，但验收必须在 4b 之后。

### 4.2 按你给的日期判断

| 阶段 | 目标 | 判断 |
|---|---|---|
| 一 止血 | 12-16 | 可行。后端需在 12-15 先交数据契约（stats 字段、version 来源、tier 空值规则），前端 12-16 才能收口 |
| 二 安全收口 | 12-17 | 有条件可行。encounters 与 verify 能做完；auth fail-closed 必须分两步（先加 token/预检，再 strict），否则会把部署门禁打穿 |
| 三 发布门禁 | 12-17 | 可行，但必须包含 DB 快照和恢复演练，否则阶段四无法开工 |
| 四 凭证不可变 | 12-19 | **不可行**。6～8 人日的后端工作，且要等阶段二/三的关键前置；12-19 最多能交 4a 的表与迁移骨架，不能交公开语义与计数验收 |
| 五 AI 收录 | 12-22 | **不可行**。依赖阶段四的 canonical URL 与 sitemap 口径，最早 12-25 之后 |

### 4.3 我负责部分的现实工期（单人、无并行救火）

- 12-15：阶段一后端契约（stats/version/tier）+ 阶段二 encounters 缓存键/锁表/限速，约 1 人日。
- 12-16：阶段二 `/api/verify` 独立预算与超时；auth fail-closed 的双 token 与 strict 开关，约 1 人日。
- 12-17：阶段二回归测试；配合测试发布做 DB 快照/回滚演练，约 1 人日。
- 12-18～12-19：阶段四设计与迁移脚本、4a 追加写入与旧 id 冻结，约 2 人日（这两天只能完成 4a 的主体，不含公开 API）。
- 12-20～12-22：4a 测试、备份恢复演练、并发与去重，约 2 人日。
- 12-23～12-24：4b `/v` 版本解析、badge、引用与验证分开计数、sitegen 链接，约 2 人日。
- 12-25 起：阶段五 sitemap 分片、robots、结构化数据、IndexNow，约 2～3 人日。

结论：**阶段四的验收最早 12-24/12-25，阶段五最早 12-28 前后**；如果阶段二 auth 需要两次发布，或阶段三的 DB 快照未就绪，整体再顺延。

---

## 条件清单

以下条件满足则阶段一/二/三可通过，阶段四可转为通过；不满足则阶段四应维持反对。

1. **阶段四拆分**：4a（表 + 追加写入 + 旧 id 冻结 + 迁移）与 4b（`/v` 版本解析 + badge + 引用/验证分计 + sitegen）分开验收，12-19 只承诺 4a。
2. **先定身份规则再写代码**：明确旧 `v_<urlhash>` 冻结到迁移时版本；`/v/{version_id}` 精确取版本；`?latest=1` 取最新；`/api/verifications.json` 默认只返回每主体最新一条。该规则要写进接口文档和 `for-ai.md`。
3. **定义「实质性版本」与保留策略**：不能每次探测都追加；给出每卡每天上限、状态跃迁必留、`evidence.raw` 截断规则，并估算行数与 GB 增量。
4. **所有修复路径改为追加**：`rejudge`、`selfcheck`、`capability` 的 `force=True` 覆盖改为带 `reason`/`supersedes` 的新版本；旧版本永不重签、永不删除。
5. **迁移只增不改 + DB 快照门禁**：阶段三必须在阶段四前提供 `data/agent.db` 发布前快照、恢复演练与代码回滚；迁移可重入，回滚到旧代码后旧代码可忽略新表。
6. **auth fail-closed 分两步**：先写 `OPS_ADMIN_TOKEN` 并做部署前环境预检，再上双 token 兼容，最后用 `OPS_AUTH_STRICT=1` 打开 strict；不允许第一次发布就缺失即启动失败。
7. **`/api/verify` 隔离要有真实语义**：独立小池不能只是信号量；要么在 accept 阶段按路径拒绝，要么把总预算压到全局池可承受的范围；deadline 必须传进 `probe_matrix` 的 socket 超时，并定义 429/503/504 的对外契约。
8. **阶段一单一数字与单一版本来源**：`stats.json` 增加 version、验真行数、通过数、通过率；页面数字只取一个口径；tier 空值进入 `status.py` 词表并新增 `unknown` 桶。
9. **阶段三冒烟真验签使用冻结凭证**：阶段四之后 smoke 不能取「列表第一条最新记录」验签，应取一个已知冻结的 `version_id`，否则每次 rejudge 都可能让冒烟抖动。
10. **阶段五只收主体凭证页**：sitemap 只纳入主体页/新鲜凭证页，版本页 `noindex` 或 canonical 到主体页；IndexNow 只推主体页变更，避免版本风暴。
11. **测试基线在应用 venv 内跑**：本机裸 Python 缺 `cryptography` 时会出现 1 failure + 6 errors（`test_key_rotation`、`test_readers`、`test_backup_restore`），这不是仓库回归；门禁必须用带 `requirements.lock` 的 venv，且 587 用例全绿才发布。
12. **文档同步**：`DEPLOY.md`、`for-ai.md`、`verify.html` FAQ、`llms.txt` 与接口版本语义同步更新；新增状态/层级一律先进 `status.py`。
