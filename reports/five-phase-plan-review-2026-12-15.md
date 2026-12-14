# 五阶段改造计划 · 测试与发布评审意见

评审人：测试发布（测试与发布门禁）
日期：2026-12-15
范围：只评审计划与验收标准本身，不改代码、不评当前手头任务。
评审依据：对当前 `main`（c967a80）做了一次本地实测，基线为 **587 用例 / 44 个测试文件**。

---

## 0. 结论

**有条件通过。**

计划的方向正确：先止血、再安全、再门禁、再不可变、最后收录，顺序大体合理；阶段三把"依赖可安装、回滚覆盖、冒烟真验签、语法全覆盖"写进验收，也是对的。

但按现在的写法，**阶段一、二、三各有一条验收在当前仓库状态下是红的或不可观测的**，阶段四有一条验收按现有数据模型**结构性不可能通过**，阶段五有三条验收**不可自动化、也不可控**。这些必须在开工前改写，否则到日期只会得到"看起来做完了"。

放行前置条件（6 条）：

1. `requirements.lock` 先修好并加"可安装"断言，作为阶段零，今天做。
2. 阶段一先冻结 `/v/{id}` 的 URL 合同（含版本参数），再写四处验签文档。
3. 阶段二"密钥缺失即启动失败"必须先给出预启动校验与恢复路径，且排在阶段三的回滚覆盖 units 之后才允许真正开启。
4. 阶段三的回滚范围要写成"文件集合清单"，并去掉失败路径上的 `|| true`；回滚本身失败必须显式非零。
5. 阶段四验收改为"追加写 + rev 路由 + 固定夹具验签"，并先定义保留策略。
6. 阶段五把"被索引 ≥1,000""外部引用 ≥3"降为观察项，门禁只保留可控的领先指标。

---

## 1. 实测基线（本次评审的事实基础）

| 检查 | 结果 |
|---|---|
| 干净环境（无 `cryptography`）跑全量单测 | `Ran 587 tests`，**1 FAIL + 6 ERROR**（`test_key_rotation` 5 条、`test_backup_restore` 1 条、`test_readers` 1 条） |
| 装上 `cryptography==49.0.0` + `maxminddb==3.1.1` 后重跑 | `Ran 587 tests in 9.3s`，**OK** |
| `pip install -r requirements.lock` | **失败**：`cffi==2.1.1`、`cryptography==50.0.2`、`maxminddb==3.3.0`、`pycparser==3.11` 四个 pin 在当前索引里都不存在（实际上限分别为 2.0.0 / 49.0.0 / 3.1.1 / 3.0） |
| 页脚版本一致性 | 9 处硬编码 `v1.2.2`（`index.html:61`、`verify.html:63`、`api.html:31`、`visits.html:79`、`startups.html:41`、`cards.html:80`、`sitegen.py:353`、`diary.py:1259`、`verification.py:877`），`agent-card.json` 是 `1.5.1` |
| 对外数字 | `README.md` 写 5,926 张 / 48.4%（第 38、40、132、134 行），实际 7,938 / 38.9%；`cards.html` 静态回退值仍是 `1,632` / `597` |
| CI | `.github/workflows/ci.yml` 第一步就是 `pip install -r requirements.lock`，**该步骤现在必红**；语法检查只覆盖 5 个脚本 |
| `/v/{id}` 数据模型 | `record_id = "v_" + sha256(url)[:16]`，`upsert` 用 `INSERT OR REPLACE` 按 id 覆盖 → 同一 URL 重新探测会**覆盖旧记录**，旧签名与旧证据不落库 |
| 回滚覆盖范围 | `app-code.tar.gz` 只含顶层 `*.py` 与少量文档；**不含** systemd units、**不含** `deploy/` 运行时脚本（`alert.sh`、`worker-loop`、`selfcheck_page.html`、`browser_smoke.js`）；Caddyfile 只在 `caddy validate` 失败时恢复，**smoke 失败路径不恢复 Caddyfile** |

两个直接结论：

- "全量单测绿"不是一句口号，它依赖依赖装得上。当前 lock 装不上，所以阶段一/二的验收在干净环境里根本不成立。
- `api/stats.json` 与 `sitemap_index.xml` 是测试残留（1 张卡、`https://agent.test`）。任何"文档数字等于快照"的断言都会测到假数据，必须改为读线上接口或当场生成。

---

## 2. 问题一：哪些验收能写成自动化断言，哪些现在写不出来

### 阶段一 · 止血

能写：

- **页脚版本 == `agent-card.json` 版本**：纯文本断言，扫所有含 `foot` 的模板与静态页，禁止字面量 `vX.Y.Z`。当前就是红的，成本约 10 分钟。
- **层级不兜底成 L1**：构造缺字段/无证据卡片，断言分类结果不等于 `L1`。`status.classify_card` 已有测试基础，补一条反例即可。
- **四处验签说明一致**：断言 `/v` FAQ、`verify.html`、详情页 crednote、`for-ai.md` 引用的字段名、算法、key_id 来源完全一致（`test_docs_consistency` 已覆盖词表，扩展字段即可）。
- **验签片段可执行**：从文档中抽出代码块，在临时目录用固定测试密钥生成一条记录，执行片段，断言 `verify_record().ok is True`；再篡改 1 字节断言失败。这条能完全本地化、可重复。

写不出来（或只能部分写）：

- **"页面数字等于接口值"**：`cards.html` 的 `1,632` / `597` 是 JS 加载前的静态回退值，`curl` 拿到的是旧数字，只有浏览器执行 JS 后才被覆盖。所以：
  - 单测只能断言"模板里不得出现写死的目录数字"；
  - 真正的等值断言要放进 `deploy/browser_smoke.js`（它已有 `Runtime.evaluate` 通道）：在同一页面上下文里 fetch `/api/stats.json`，断言 `[data-cards]` 等 DOM 文本等于接口值；
  - 再加一条线上 smoke：`/api/stats.json` 的 `cards` 等于 `/healthz` 的 `cards`。
  - 注意这同时是阶段五的问题：AI 爬虫多数不执行 JS，看到的就是 `1,632`。数字必须服务端/构建时渲染，或彻底移除静态回退值。
- **"按文档步骤能验签通过"**：如果文档步骤依赖线上公钥与线上 `/v` 页面，就不能本地验。必须先把文档改写成离线可复现（一条记录 JSON + 公钥 JSON + 十行校验脚本）。
- **"全量单测绿"**：现在依赖未装时必红，见问题二。

### 阶段二 · 安全收口

能写：

- 密钥缺失 fail-closed：已有 `test_key_rotation.test_missing_encrypted_key_is_fatal`，装上依赖就能跑；需要补"空文件""权限 000""路径未设"三种边界。
- `/api/verify` 硬超时：注入慢握手桩，断言超时上限与返回码。
- `/api/encounters` 缓存键归一化：同一语义的不同参数顺序/大小写映射到同一键，纯函数级断言。
- 限速：注入假时钟，固定窗口内第 N+1 次返回 429。
- 锁表有界：并发 M 个不同键后，表长度不超过上限，直接断言内存结构。

写不出来：

- **"高并发探测下 `/healthz` 仍 200"**：本地可以写进程级测试（起 `ThreadingHTTPServer` 于临时端口 + 临时 DB，50 线程混合打 `/api/verify` 与 `/api/encounters`，断言 `/healthz` p99 与零非 200），但它证明的是这台机器的调度，不是线上；且 `/api/verify` 会出网，不注入离线桩就必然抖动。**这条只能作为线上/预发压测项**，且必须把并发数、时长、阈值写死在脚本里，否则不可重复。
- **"授权密钥 fail-closed"**：边界未定义（空串、纯空白、过短、文件在但不可读），期望返回码也未定（401 还是 503）。不定义就无法穷举测试。

### 阶段三 · 发布门禁

能写（本地）：

- 依赖可安装（见问题二）。
- 全部 shell 语法：遍历 `deploy/*.sh` 与 `deploy/worker-loop`。现在是 8 个 `.sh` + 1 个 `worker-loop`，CI 只查 5 个，漏 `alert.sh`、`inspect.sh`、`monitor.sh`、`probe.sh`。
- 脚本级静态断言：备份集合必须包含 units、Caddyfile、`deploy/` 运行时脚本；失败路径不得出现 `|| true` 吞掉回滚错误。
- 回滚演练（需先抽取）：见问题二。
- "已知边界"清单化：把 `DEPLOY.md` 第 10 节三条各映射成一个测试 ID 或一个巡检项 ID，缺一个就红。

写不出来：

- 真实 Caddy 校验、真实 systemd 生效、真实权限属主、TLS/DNS/www/atlas、真实 3.10 venv 安装、WAL 下的 DB 快照完整性——这些只能在服务器上验。
- "42 条 smoke 断言"不是可观测数字：`smoke.sh` 只在失败时打印条数，成功时只打一句 `all checks passed`。应改成始终输出 `smoke: N checks passed`，让"断言数不减少"成为可断言的回归条件。

### 阶段四 · 凭证不可变 + 引用计数

能写：存储层与路由层的全部（见问题三）。

写不出来：

- "别人贴出去的旧引用在外部仍可解析"——只有线上真实数据能证明。
- 迁移后 7,938 条历史记录是否都带得动：本机 `data/` 为空，需要一份脱敏样例或线上备份回放。
- 保留策略未定义前，"不可变"与"DB 体积"直接冲突，测试无法断言（每个 id 留几版？是否合并？合并后旧 rev 算不算仍可验签？）。

### 阶段五 · AI 收录

能写：

- sitemap 分片只收新鲜凭证：给定生成函数与固定夹具，断言只含窗口内且签名可验的记录，URL 数等于计数。
- robots：解析文件 + 对列出的 UA 实发请求，断言 `Allow: /`、对大 JSON 返回 `Disallow`。
- `/v` 页结构化数据与 OG：解析 HTML，断言字段齐全且与记录一致。
- `llms.txt` / `for-ai.md` 与 `/v` 的字段一致性（扩展现有测试）。
- UA 周报：用固定 access log 夹具断言分类计数。

写不出来：

- "被索引 ≥1,000""外部引用 ≥3""AI 爬虫请求按 UA 进周报"（后半句的"进周报"可验，但"有多少量"不可控）。前两条是第三方观测结果，不可控、不可重复、不能作为关闭条件。

---

## 3. 问题二：阶段三的本地能做到什么程度，什么必须上服务器

### 本地能做到

1. **依赖可安装性（现在就能做，且现在就是红的）**
   - `python -m venv /tmp/v && /tmp/v/bin/pip install -r requirements.lock && pip check`；
   - 目标平台校验：`pip download --python-version 3.10 --platform manylinux2014_x86_64 --only-binary=:all: -r requirements.lock`（VPS 是 3.10，本机 3.13 的 wheel 不能互相证明）；
   - 装完必须真跑一遍 `unittest discover`——"装得上"不等于"跑得绿"。
   - 现状：四个 pin 里三个版本号不存在，`pip` 直接解析失败。改成可用版本后，本机 587 用例 9.3 秒全绿，说明修 lock 是纯收益、零风险的阶段零动作。
2. **回滚逻辑演练（需小幅改造，不改生产行为）**
   - 把 `deploy.sh` 的回滚段抽成 `deploy/rollback.sh <backup-dir>`，入参为备份目录与目标目录；
   - 测试里用临时 `STATIC_DIR` / `APP_DIR`，在 `PATH` 前置假的 `systemctl`、`caddy`、`flock` 桩；
   - 构造"新代码已安装、smoke 失败"的状态，断言：静态树、`*.py`、units、Caddyfile、`deploy/` 脚本全部回到旧版；任一恢复失败时脚本非零退出并列出未恢复项。
   - 这一步能验"文件集合是否完整""失败是否显式"，**验不到**真实重启是否成功。
3. **语法检查全覆盖**：本地就能做，且应进 CI，不要只放在 `deploy.sh` 里（部署时才发现语法错已经太晚）。
4. **静态断言**：备份清单、`|| true` 黑名单、`caddy validate` 与 smoke 两条失败路径是否都恢复 Caddyfile。

### 必须上服务器

- `caddy validate` 对**合并后的** `/etc/caddy/Caddyfile`（本机校验的是仓库里的单文件，不是线上合并件）。
- systemd 单元真实生效：`MemoryMax` / `CPUQuota` / `UMask` / `LoadCredential` drop-in / `OnFailure`。
- `put()` 的原子替换依赖的 root 属主与目录权限，以及 `longyi` 与 `longyi-roamer` 双用户写权限。
- 真实 smoke：TLS、`www` 永久跳转、atlas 主机、证书天数。
- 真实 3.10 venv 的 `pip install` 结果（本机装的不是同一个 ABI）。
- WAL + worker 并发写入下的 DB 快照完整性（`sqlite3` backup API 或 `VACUUM INTO`）。
- "回滚之后站点仍可服务"的最终证据——本机假 systemctl 只能证明脚本调了 `restart`。

---

## 4. 问题三：阶段四"旧引用 SHA 复验后仍可验签"如何变成可重复门禁

先指出现状：`record_id` 由 URL 哈希决定，`upsert` 按 id 覆盖，所以同一 URL 重新探测会丢掉旧记录。**这条验收在不改数据模型的前提下不可能通过**，不是测试问题，是设计问题。

### 4.1 先定合同（建议并入阶段一的冻结项）

- 引用标识用二元组 `(id, rev)`，`rev = evidence.sha256`（或 canonical JSON 的 sha256）。
- URL 形态二选一，阶段一就定死，阶段四不再改：
  - `/v/{id}?rev=<sha>` 与 `/api/verifications/{id}.json?rev=<sha>`；`/v/{id}` 保持"最新"；
  - 或 `/v/{id}/{sha}`。
- 明确语义：`/v/{id}` 永远最新；带 rev 的永远指那一版，且**不得回退到最新**（未知 rev 必须 404）。

### 4.2 存储

- 新表 `verification_revisions(id, rev, checked_at, record_json, signature, signature_alg, key_id, created_at, PRIMARY KEY(id, rev))`，只追加；
- `verifications` 表改为"当前指针"（`latest_rev`）或视图；
- 写入路径：同一事务内"先 append revision，再更新指针"；禁止对 `record_json` 做 UPDATE；
- 迁移：现有 7,938 条各回填为第一条 rev，`latest_rev` 指向它。

### 4.3 门禁用例（全本地、确定性、可重复）

固定夹具：临时 DB + 测试专用 Ed25519 PEM（放 `tests/fixtures/`，注明非生产）+ 固定 `PUBLIC_BASE_URL` + 固定 `checked_at` + 关闭握手。

| 用例 | 断言 |
|---|---|
| t1 同 URL 二次探测 | 生成 A（T1）→ 生成 A'（T2，force）→ upsert；`A` 的 rev 仍在表内，其 `record_json` **逐字节**等于入库快照（不是重新生成） |
| t2 版本路由 | `/v/{id}` 渲染 A'，`/v/{id}?rev=A.rev` 渲染 A；返回 HTML 中的签名、sha 与 A 一致 |
| t3 自洽验签 | `verify_record(A).ok is True`，且重算 `evidence.sha256` 等于库内值 |
| t4 篡改必失败 | 改动 A 的 `check.status`、`evidence.excerpt`、`subject.name` 各一次，`verify_record` 必须失败，且库内 A 不被覆盖 |
| t5 未知 rev | 不存在的 rev 返回 404，**不回退到最新**（防止旧引用被静默改指） |
| t6 只追加 | 同一 id 连续 upsert 20 次，revisions 行数 = 20，指针 = 最后一次 |
| t7 密钥轮换 | A 用 key1 签，轮换到 key2 后 A' 用 key2 签；A 仍能按 `signature.key_id` 用 keyring 验过（复用现有 `test_key_rotation`） |

可重复性的关键：**不跨运行比较签名字节**（canonical 受字段与时间影响），只比较"库内记录 → 重算哈希 → 验签"的闭环；固定夹具 + 固定密钥保证跨机一致。

### 4.4 线上一步（并入 smoke）

仓库固定一份历史引用夹具 `{id, rev, key_id}`（来自已发布、无隐私的数据）。发布后 smoke 用应用 venv 里的 `cryptography`：

1. `GET /v/{id}?rev=…` 与 `/api/verifications/{id}.json?rev=…`；
2. 本地重算 canonical 与 `evidence.sha256`；
3. 用 `/.well-known/verification-key.json` 中该 `key_id` 验签。

任一不符即失败。这一步同时证明"旧引用可复验"和"公钥环包含退役 key"。

### 4.5 反例门禁

故意把 `evidence.sha256` 与 `signature` 对调、或截断签名 1 字节，门禁必须红。没有反例的门禁无法证明自己不是"永远绿"。

---

## 5. 问题四：顺序调整与工期

### 建议的顺序调整

1. **插入阶段零（12-15/12-16 上午）**：修 `requirements.lock` + 加"可安装"CI 步骤。理由：它现在是红的，且是阶段一/二"587 全绿"的前置。
2. **阶段一先定合同再写文档**：先冻结 `/v` 的 URL 形态（含 rev），再改四处验签说明。否则阶段四会推翻阶段一的文档，自己违反"文档一致性门禁"。
3. **阶段二不要抢在阶段三回滚覆盖之前上线 fail-closed**：现在 `deploy.sh` 在 `/etc/longyi` 两个文件缺失时会**删掉** signing-key drop-in 再重启（第 230–238 行），而 smoke 失败回滚**不恢复 units**。一旦"密钥缺失即启动失败"生效，缺少密钥的主机会在部署后崩溃循环，回滚也救不回来。必须：预启动校验 → 部署前拦截 → 回滚覆盖 units → 再开启。
4. **阶段三拆成 3a / 3b**：3a（12-17）只做 lock、语法全覆盖、冒烟真验签、REV 记录；3b（12-19）做回滚覆盖 units/Caddyfile/deploy 脚本、失败显式报错、演练脚本进 CI。
5. **阶段四的迁移依赖阶段三的 DB 快照先落地**：顺序本身对（12-17 → 12-19），但"DB 快照"必须是真做完，不是写进计划。
6. **阶段五的静态改动可提前并行**，但"被索引量/外部引用"改为观察项，否则永远关不掉。

### 我这条线的现实工期

| 阶段 | 内容 | 人日 |
|---|---|---|
| 零 | lock 修复、CI 恢复、安装性测试、目标平台轮子校验 | 0.5 |
| 一 | 页脚版本、模板数字、四处文档一致性、验签片段可执行、层级不兜底；数字等值放浏览器冒烟 | 1.5 |
| 二 | 缓存键/限速/锁表有界/超时的单测，密钥 fail-closed 四种边界，压测脚本 + 一次上机窗口 | 1.5 |
| 三 | 语法全覆盖、回滚抽取与演练、冒烟真验签、DB 快照与 REV、失败显式、反例 | 3–3.5 |
| 四 | 版本表 + 路由 + 迁移 + 不可变性门禁 + 线上夹具 | 2.5（迁移回放需一份脱敏数据样例） |
| 五 | sitemap/robots/JSON-LD/UA 周报解析 + 观察项看板 | 1.5 |
| 合计 | | **10.5–11.5 人日** |

关键路径：阶段零 → 阶段二密钥行为 → 阶段三回滚 → 阶段四迁移。原计划把阶段二和阶段三都压在 12-17 一天，测试侧不可能同时交付；12-17 当天只能交付 3a。

---

## 6. 需要重写的验收标准

### 阶段一

| 原文 | 问题 | 改写为 |
|---|---|---|
| 按文档步骤能验签通过 | 若步骤依赖线上公钥与线上页面，则不可本地、不可重复 | 四处（`/v` FAQ、`verify.html`、详情页 crednote、`for-ai.md`）给出的验签片段，必须能在离线夹具（固定 PEM + 样例 JSON）上执行通过；测试从文档抽取片段并运行，任一处失败即红 |
| 页面数字等于接口值 | 静态回退值是写死的 `1,632` / `597`，`curl` 看到的是旧数字，只有 JS 执行后才对 | ① 模板不得写死目录/来访数字（回退值只允许占位符）；② 浏览器冒烟在 zh/en 下断言 DOM 计数 == 同页 fetch 的 `/api/stats.json`；③ 线上 smoke 断言 `/api/stats.json.cards == /healthz.cards` |
| 页脚版本等于 agent-card 版本 | 现在是 9 处 `v1.2.2` vs `1.5.1`，但没人断言 | 所有含页脚的模板与静态页必须从 `agent-card.json.version` 注入；测试断言无字面量版本号 |
| 层级不再兜底成 L1 | "不再"不可判定 | 构造缺字段/无证据卡片，断言分类结果 ≠ `L1`；并保留一条"有证据时为 L1"的正例，防止矫枉过正 |

### 阶段二

| 原文 | 问题 | 改写为 |
|---|---|---|
| 高并发探测下 `/healthz` 仍 200 | 本地不可代表线上，且 `/api/verify` 出网会抖 | 本地：固定 50 并发、30 秒、`/api/verify` 与 `/api/encounters` 混合、注入离线握手桩，断言 `/healthz` p99 < 1s 且零非 200；线上/预发：同一脚本跑一次并记录基线，阈值写死在脚本里 |
| 密钥缺失时启动失败并报错 | 边界未定义；且与 deploy 删除 drop-in 的行为冲突 | 四种缺失（路径未设/路径不存在/空文件/权限 000）下进程非零退出且 stderr 含明确原因；`deploy.sh` 在重启前做同一检查，失败则不重启并显式报错；附一次恢复演练步骤 |
| 授权密钥 fail-closed | 空串、纯空白、过短、不可读的期望行为未定义 | 明确每种情况的判定与返回码（401/503），并逐条写测试 |

### 阶段三

| 原文 | 问题 | 改写为 |
|---|---|---|
| `requirements.lock` 可安装 | 现在四个 pin 里三个版本不存在，CI 首步必红 | 干净 venv 中 `pip install -r requirements.lock` 成功、`pip check` 通过、587 用例全绿；并校验 py3.10/manylinux 轮子存在 |
| 回滚覆盖 Caddyfile/unit/脚本且失败显式报错 | 现在只回滚静态树 + 部分 `*.py`；units 与 `deploy/` 脚本不在备份里；smoke 失败路径不恢复 Caddyfile；`|| true` 吞错 | 备份集合 = 静态树 + 顶层 `*.py` + `requirements*` + `deploy/` 运行时脚本 + 相关 systemd units + `/etc/caddy/Caddyfile` + signing-key drop-in；按反向顺序恢复；任一步失败必须非零退出并列出未恢复项，禁止 `|| true`；演练脚本在假 `systemctl`/`caddy` 上跑通并进 CI |
| 发布前 DB 快照 + REV | 现在只备份静态与代码；`restarts.log` 只记重启，纯静态发布无 REV | 重启前用 `sqlite3` backup API 或 `VACUUM INTO` 生成 `data/agent.db` 快照（WAL 并发安全），写 `$BK/REV` 与 `.app-code.sha` 副本；任何发布都必须留 REV |
| 冒烟加真验签 | 现在没有任何签名校验 | smoke 取仓库固定的历史夹具 `{id, rev, key_id}`，本地重算 canonical 与 `evidence.sha256`，用 `/.well-known/verification-key.json` 中该 `key_id` 验签；另加"篡改 1 字节必红"的反例；成功时输出 `smoke: N checks passed` |
| `deploy/*.sh` 语法检查全覆盖 | 9 个脚本只查 5 个 | 遍历 `deploy/*.sh` 与 `deploy/worker-loop` 全部 `bash -n`；可加 shellcheck，但只阻断语法错误 |

### 阶段四

| 原文 | 问题 | 改写为 |
|---|---|---|
| 旧引用 SHA 复验后仍可验签 | 现有 `INSERT OR REPLACE` 按 URL 哈希覆盖，旧记录必丢；不定义 rev 路由就无法验 | 追加写 `verification_revisions` + `latest_rev` 指针；单测覆盖 t1–t7（逐字节可取、路由分流、自洽验签、篡改必失败、未知 rev 404 不回退、只追加、密钥轮换）；线上 smoke 用固定历史夹具验签通过；先定义保留策略（每 id 保留几版、能否合并、合并后旧 rev 是否仍算可验） |
| `/api/citations.json` 可按来源分类且自引用为 0 | "自引用为 0"在测试夹具上恒真，不构成证据 | 夹具覆盖自引用 host、apex、子域、旧 Netlify 前门、外部 host 五类，断言分类与计数；线上断言 `count == detected + claimed` 且 `is_self_url` 条目为 0；badge 的 `referrerpolicy` 与 `alt` 按结果生成，解析 HTML 断言 |

### 阶段五

| 原文 | 问题 | 改写为 |
|---|---|---|
| `/v` 页被索引 ≥1,000 | 第三方观测，不可控、不可重复 | 降为观察项（周报）。门禁改为：sitemap 分片仅含窗口内且可验签的凭证、URL 数 == 计数；robots 对列出的 UA 返回 Allow、对大 JSON 返回 Disallow；`/v` 页 JSON-LD/OG 字段齐全且与记录一致 |
| AI 爬虫请求按 UA 进周报 | 只有"解析器"可自动化 | 固定 access log 夹具 → 断言按 UA 分类计数；线上只断言日志出现 ≥1 个 AI UA 且周报文件生成 |
| 外部引用 ≥3 | 不可控 | 降为观察项；门禁保留"自引用排除"与"来源分类"的夹具断言 |

---

## 7. 跨角色请求

- 后端：提供 `(id, rev)` 合同与保留策略；迁移前给一份脱敏数据样例，否则阶段四的回放无法本地化。
- 站点：确认 `/v` 模板与数字注入点（服务端渲染 vs JS 填充），这直接决定阶段一第 2 条与阶段五能否成立。
- 运维：给一次上机窗口做压测基线与回滚演练，两件事都必须真跑，不接受"脚本已写"。
- 团队助理：阶段五的"被索引量/外部引用"改为观察项后，请同步调整验收口径，避免周会按不可控指标追责。

---

## 8. 附：本次实测命令

```bash
# 基线（无依赖）
PYTHONDONTWRITEBYTECODE=1 VERIFICATION_KEY_PATH=/tmp/k.pem PUBLIC_BASE_URL=https://agent.test \
  python3 -m unittest discover -s tests     # Ran 587 tests, 1 FAIL + 6 ERROR

# 依赖可安装性
python3 -m venv /tmp/ryvenv
/tmp/ryvenv/bin/pip install -r requirements.lock          # 失败：cffi==2.1.1 不存在
/tmp/ryvenv/bin/pip install cryptography==49.0.0 maxminddb==3.1.1
PYTHONDONTWRITEBYTECODE=1 ... /tmp/ryvenv/bin/python -m unittest discover -s tests  # Ran 587 tests, OK
```
