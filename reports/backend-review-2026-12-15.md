# longyi-travel-agent 后端只读深度审查

审查时间：2026-12-15 · 范围：`server.py` / `exchange.py` / `verification.py` / `status.py` / `db.py` / `netguard.py` / `polite.py` / `probe_matrix.py` / `capability.py` / `payments.py` / `settlement.py` / `deals.py` / `rejudge.py` + `deploy/`（unit、Caddyfile、worker-loop）
只读：未改代码、未提交、未发布、未接触生产。所有结论来自仓库代码与仓库内 `cards.json` 快照（2026-12-01，1,643 张）。

## 一句话结论

代码的「防外泄」做得很扎实（netguard 逐跳校验 + DNS pin + robots + 逐卡片 HostGate），真正的系统性风险集中在**对外无鉴权入口对 64 个请求线程和整库扫描的放大**、**轮次节拍在结构上不可能达到 15 分钟**、以及**验真能力只落地到 L1（L2 代码存在但线上没有任何调度）**——这三件事互相叠加，正好解释了"通过率下滑 + 断档 9.5 小时 + 14.5 万待探测"。

## 审查方法与一处环境说明

- 全库单测：`clean_tests.py` 在临时副本中跑完 **587 个用例**，结果 **580 通过 / 1 失败 / 6 错误**，7 个全部是同一原因：本审查沙箱未安装 `cryptography`（`requirements.lock` 里是 `cryptography==50.0.2`）。这不是代码缺陷，但其中 `test_missing_encrypted_key_is_fatal` 的失败暴露了一个真实问题（见 R-8：没有 `cryptography` 时"缺密钥必须致命"的保证根本走不到）。
- `db.connect()` 与锁行为做了实测（空库 ≥1.9 ms/次；WAL 模式下持写锁的读连接不阻塞 schema 读），因此下面**没有**把"每次请求 PRAGMA + DDL"写成锁风险，只按性能项处理。

## 严重

### R-1 `/api/encounters` 是可用性放大器：查询串当缓存键 + 锁表永不淘汰 + 整库 json_extract

- 位置：[server.py#L1814-L1816](file:///workspace/longyi-travel-agent-4zhas4dt/server.py#L1814-L1816)、[server.py#L35-L65](file:///workspace/longyi-travel-agent-4zhas4dt/server.py#L35-L65)、`_ENC_SQL` [server.py#L1230-L1288](file:///workspace/longyi-travel-agent-4zhas4dt/server.py#L1230-L1288)
- 判断依据：缓存键是 `("encounters", parsed.query)`，即**原始查询串**，`?x=1..N` 每个都是新键；`_TTL_CACHE` 有 256 上限，但 `_TTL_BUILD_LOCKS` 没有任何淘汰（第 55 行只增不删）。每次未命中都执行 `_ENC_SQL`：cards 全表 `json_extract(doc,...)` + 每行一个 `EXISTS (SELECT ... FROM visits ...)` 相关子查询 + 两条 UNION，并且**同一次请求里这条 CTE 要重复执行 6 次**（第 1352-1369 行 6 条语句各自带 `_ENC_SQL`）。该路由无 `_limited`，`ratelimit.RULES` 里也没有任何 GET 规则。
- 影响：单个客户端就能同时做到（a）把 web 进程内存推到 `MemoryMax=1G` 的锁对象堆积、（b）用随机查询串让便宜的缓存完全失效、每次打满 CPU（`CPUQuota=150%`）。属于可远端触发、无需鉴权的 DoS。

### R-2 公开的 `/api/verify` 在最贵的线程上做最多 ~60 s 外网探测，限速只有 12 次/分钟/IP

- 位置：[server.py#L1609-L1614](file:///workspace/longyi-travel-agent-4zhas4dt/server.py#L1609-L1614)、[server.py#L1869-L1873](file:///workspace/longyi-travel-agent-4zhas4dt/server.py#L1869-L1873)、[server.py#L1492](file:///workspace/longyi-travel-agent-4zhas4dt/server.py#L1492)（`MAX_WORKERS=64`）、[verification.py#L711-L741](file:///workspace/longyi-travel-agent-4zhas4dt/verification.py#L711-L741)（card 30 s 预算 + handshake 30 s 预算）、[ratelimit.py#L12](file:///workspace/longyi-travel-agent-4zhas4dt/ratelimit.py#L12)
- 判断依据：`verify_card(do_handshake=True)` 的串行最坏耗时约 60 s（`CARD_DEADLINE=30` + `_run_handshake(..., time.time()+30)`），整个流程占一个 `BoundedThreadingHTTPServer` 槽位并持有一个 `db.connect()`。64 槽 / 60 s ≈ **1.07 req/s 的全站处理上限**，而 12/min/IP × 6 个 IP ≈ 1.2 req/s 就能打满。爆池后 `process_request` 对所有路由（含 `/healthz`）直接回 503，watchdog 会同时判定"站点挂了"并告警，形成自放大。
- 叠加因素：[deploy/Caddyfile](file:///workspace/longyi-travel-agent-4zhas4dt/deploy/Caddyfile) 没有 `timeouts` 块、没有边缘限速；`Handler.timeout=15`（[server.py#L1539](file:///workspace/longyi-travel-agent-4zhas4dt/server.py#L1539)）是**每次 recv** 的上限，逐字节慢速发包（slowloris）可长期占槽。

### R-3 授权 token 的 HMAC 密钥在未配置时会退化成字面量 `"local-dev-only"`，且没有启动校验

- 位置：[authorization.py#L60-L71](file:///workspace/longyi-travel-agent-4zhas4dt/authorization.py#L60-L71)
- 判断依据：`_secret()` 依次取 `PROBE_AUTH_SECRET` / `AUTHORIZATION_SECRET`，否则读 `config.SIGNING_KEY_PATH`（**明文** PEM 路径；生产用的是 `LoadCredential` 注入的加密钥 `SIGNING_KEY_ENC_PATH`，明文路径通常不存在），再否则 `VERIFICATION_HMAC_KEY`，最后 `"local-dev-only"`。整条链路上没有任何 `SystemExit`/告警，`deploy/longyi-travel-agent.env.example` 也只列了 `OPS_ADMIN_TOKEN=`。
- 影响：只要生产漏配其中一个变量，任何读过本仓库的人都能离线伪造 `/authorize` `/deny` `/stop` token → 可让任意域名"停止验真"，也可把已被拒绝的域名重新打开探测。这正是授权功能要守的那条线（对方明确说过不欢迎探测）。
- 需要的动作很小：启动时若 `_secret()` 落到默认值就拒绝启动（和 `netguard.assert_production_safe()` 同一位置）。

## 重要

### R-4 L2 验真在线上没有任何调度入口

- 位置：[capability.py#L609-L630](file:///workspace/longyi-travel-agent-4zhas4dt/capability.py#L609-L630)（只有 `argparse` CLI，且写库要显式 `--apply`）；`deploy/` 下无任何 unit/timer 调用它，`exchange.py` 也不 import `capability`（已核对全仓 import 关系）。
- 判断依据：全仓只有 `capability.apply_capability` 会写 `verify_tier` / `skill_checked` / `skill_executed`（[capability.py#L504-L513](file:///workspace/longyi-travel-agent-4zhas4dt/capability.py#L504-L513)）；`reciprocal.py`（唯一另一处真调只读技能）默认 `RECIPROCAL_PER_ROUND=0`。仓库内 `cards.json` 快照 1,643 张卡里 `verify_tier` 为 0 条、`skill_executed` 为 0 条。
- 影响：线上 3,087 条"通过"全部只到 L1（A2A 回话），`/v/{id}` 的 L2 文案分支永远不会触发。这不是虚假声明（文案有 guard），但团队主责 #1 实际处于"代码写完、没接线"的状态。

### R-5 15 分钟节拍在结构上不可能：整轮跑完再睡 900 s，且 hello 是串行的

- 位置：[deploy/worker-loop#L41](file:///workspace/longyi-travel-agent-4zhas4dt/deploy/worker-loop#L41)（`sleep "${LAP_INTERVAL:-900}"` 在**整轮结束之后**）、[deploy/longyi-travel-agent-worker.service#L16-L24](file:///workspace/longyi-travel-agent-4zhas4dt/deploy/longyi-travel-agent-worker.service#L16-L24)（`LAP_INTERVAL=900`、`CPUQuota=50%`、`Nice=10`）、[exchange.py#L34-L39](file:///workspace/longyi-travel-agent-4zhas4dt/exchange.py#L34-L39)、[exchange.py#L1347-L1446](file:///workspace/longyi-travel-agent-4zhas4dt/exchange.py#L1347-L1446)、[exchange.py#L1351](file:///workspace/longyi-travel-agent-4zhas4dt/exchange.py#L1351)
- 判断依据：周期 = 轮耗时 + 900 s，而不是"每 15 分钟触发一次"，所以只要轮耗时 > 0 节拍就必然 > 15 min（观测 26 min ⇒ 轮耗时 ≈ 11 min）。而轮内 hello 是**完全串行**的 for 循环：每张卡先 `get_card(timeout=8)` 再 `hello()`（内部最多 6 种调用形状、单卡 45 s 硬顶），代码自己的注释就写着 "≈30 hellos at ~10s each"——即 `MAX_HELLO=144` 永远达不到，`HELLO_WINDOW=360` 才是真实上限，两个参数互相矛盾。再叠加 `CPUQuota=50%`（单核一半）与 `Nice=10`，纯 CPU 段（`save_cards` 全表重写 + `build_static` + 翻译）也被压。
- 影响：`每轮探测数` 这个预算口径在串行 + 半核算力下没有意义；轮次一慢，`MAX_NEW/PROBE_MAX/MAX_HELLO` 三个动作额度全部落空。

### R-6 web 进程每 20 秒跑一次 `seed_from_cards()`，既违反"服务端只读"约束又是持续写锁竞争者

- 位置：[server.py#L1116-L1120](file:///workspace/longyi-travel-agent-4zhas4dt/server.py#L1116-L1120)（`("verifications:list", 30, _verification_summaries, 20)`）、[server.py#L94-L100](file:///workspace/longyi-travel-agent-4zhas4dt/server.py#L94-L100)、[verification.py#L516-L544](file:///workspace/longyi-travel-agent-4zhas4dt/verification.py#L516-L544)
- 判断依据：`list_records()` 无条件先调 `seed_from_cards()`：全表读 7,938 张卡、逐卡 `SELECT 1 FROM verifications WHERE subject_url=?`（N+1）、对任何缺记录的卡**当场 Ed25519 签名并 `upsert` 写库**；随后再把全部 ~7,970 条 `record` JSON 反序列化 + `summary()`。这条链每 20 s 在 web 进程里跑一遍，而且它写的就是 worker 也在写的表。
- 影响：（a）与团队声明的"服务端只读、无副作用"直接冲突，签名动作出现在两个进程里；（b）稳态 CPU / 内存抖动（每次约 16 MB JSON 反复解析）；（c）和 R-7 的长写事务抢同一把写锁。

### R-7 每轮末尾对 cards 全表重写，是最长的写锁持有者

- 位置：[exchange.py#L1514](file:///workspace/longyi-travel-agent-4zhas4dt/exchange.py#L1514)、[db.py#L501-L550](file:///workspace/longyi-travel-agent-4zhas4dt/db.py#L501-L550)
- 判断依据：`save_cards(con, have, identity)` 遍历全部 7,938 张卡，每张一次 `SELECT doc` + 一次 `INSERT OR REPLACE` + 每个 alias 一次写入，最后才 `commit()`（同一事务）。单轮约 1.6 万条语句、几十 MB WAL 写入。web 侧的 `readers.observe` / `verification.upsert` 在 `busy_timeout=20000` 后面排队。
- 佐证：`verification.upsert` 里已经写好了针对 "locked" 的 4 次重试 + 1.5 s 退避（[verification.py#L499-L507](file:///workspace/longyi-travel-agent-4zhas4dt/verification.py#L499-L507)）——说明 `database is locked` 在生产上已经出现过，只是被局部兜住了（兜不住的那次会让 `/api/verify` 直接 500，因为 `upsert` 在第 4 次仍抛）。
- 建议方向：只写本轮真正变化的卡（`have` 与 DB 的差集），或按 `exchanged_at` 做增量 upsert + 分批 commit。

### R-8 签名链路 fail-open：没有 `cryptography` 时静默降级为 HMAC，smoke 还接受它

- 位置：[verification.py#L131-L150](file:///workspace/longyi-travel-agent-4zhas4dt/verification.py#L131-L150)、[deploy/smoke.sh#L142](file:///workspace/longyi-travel-agent-4zhas4dt/deploy/smoke.sh#L142)
- 判断依据：`_load_key()` 用 `try: import ... except: 走 HMAC fallback`，密钥是 `VERIFICATION_HMAC_KEY` 或字面量 `"local-dev-only"`；这条分支在 `_load_private_key()` 之前返回，所以 `SIGNING_KEY_ENCRYPTED=True` 的"缺密钥必须致命"根本走不到（本沙箱里 `test_missing_encrypted_key_is_fatal` 正是这样失败的）。部署门禁 `smoke.sh` 断言是 `alg in ("Ed25519","HMAC-SHA256")`，即降级也能过。
- 影响：venv 里丢一个包 / 换机器漏装依赖，站点会继续对外出版面写着 `ED25519`、实际用公开默认密钥做 HMAC 的"签名凭证"，而且所有历史记录仍能"自验通过"。这是本项目最核心的产品承诺，应该 fail-closed。

### R-9 结算把 60–90 s 的阻塞放在请求线程里，和 R-2 共用 64 槽

- 位置：[server.py#L2760-L2815](file:///workspace/longyi-travel-agent-4zhas4dt/server.py#L2760-L2815)、[settlement.py#L157-L181](file:///workspace/longyi-travel-agent-4zhas4dt/settlement.py#L157-L181)、[config.py#L86](file:///workspace/longyi-travel-agent-4zhas4dt/config.py#L86)（`X402_RECEIPT_TIMEOUT=60`）
- 判断依据：`settle()` + `wait_receipt()` 在请求线程内轮询（每次 `_rpc` 15 s 超时，`deadline` 只在循环顶部判断，单次迭代最坏 ~30 s），最坏可达 60 s+；期间持有 `payments.db` 连接与一个线程槽。`ratelimit.RULES` 没有 `"paid"` 键，落到默认 30/60（[ratelimit.py#L12](file:///workspace/longyi-travel-agent-4zhas4dt/ratelimit.py#L12)）。
- 影响：付费路径一旦放量或 facilitator 变慢，会把站点公共线程池吃干；而 facilitator 变慢恰恰是最容易发生的故障。
- 附：`_paid` 的重试/幂等设计本身是这份代码里质量最高的部分（reserve→查数据→settle→finalize，非幂等边界清楚）；问题只在"阻塞位置"。

### R-10 状态词表没有真正收口：`denied` 不在词表里、`mcp_endpoint` 漏在两处映射

- 位置：[status.py#L30-L126](file:///workspace/longyi-travel-agent-4zhas4dt/status.py#L30-L126)（18 个键）、[status.py#L178-L183](file:///workspace/longyi-travel-agent-4zhas4dt/status.py#L178-L183)（`key()` 未知值一律落 `self_described`）、[verification.py#L694-L695](file:///workspace/longyi-travel-agent-4zhas4dt/verification.py#L694-L695)、[db.py#L539-L543](file:///workspace/longyi-travel-agent-4zhas4dt/db.py#L539-L543)、[authorization.py#L35-L47](file:///workspace/longyi-travel-agent-4zhas4dt/authorization.py#L35-L47)、[machine_schema.py#L123](file:///workspace/longyi-travel-agent-4zhas4dt/machine_schema.py#L123)、[sitegen.py#L191](file:///workspace/longyi-travel-agent-4zhas4dt/sitegen.py#L191)
- 判断依据（实测）：
  - `status.STATUS` 18 键，而 `verification.STATUS_RESULT` 与 `rejudge.EXCHANGE_FOR_STATUS` 各 17 键，**两边都缺 `mcp_endpoint`**。`build_record` 对缺项回落到 `_result_of(card["exchange"])`（[verification.py#L371-L373](file:///workspace/longyi-travel-agent-4zhas4dt/verification.py#L371-L373)），于是同一张卡：`status=mcp_endpoint`（页面显示"MCP 服务（有效）"）但签名记录 `result` 可能是 `verified`（若 `exchange=="sent"`）或 `not_a2a`，`/healthz` 的 `verified` 计数取自 `verifications.result`，口径会被污染。`rejudge` 侧则把 `mcp_endpoint` 回落成 `exchange="transient"`（[rejudge.py#L95](file:///workspace/longyi-travel-agent-4zhas4dt/rejudge.py#L95)）。
  - `denied` 被 `db.save_cards` / `verify_card` 写进 `status` 字段，却不在 `status.STATUS`，`key("denied")→self_described`：**一张对方明确拒绝探测的名片，对外显示"仅自述"**，claim 文案是"只有名片自述，尚无通话证据"。同时 `denied` 的标签在 `authorization.py` / `machine_schema.py` / `sitegen.py` 各写了一份。
- 影响：这正是"状态口径"当前最实质的漏洞——不是缺文档，而是**同一个事实在四处各有一套词，且其中一个事实被映射成了错误的说法**。建议：`denied` / `mcp_endpoint` 进 `status.py`，再补一条"每个 STATUS 键在所有映射表都存在"的断言测试（现在没有这样的测试）。

### R-11 公开 `/api/verify` 会写签名库，且 `verifications` 没有配额与清理

- 位置：[server.py#L2528-L2538](file:///workspace/longyi-travel-agent-4zhas4dt/server.py#L2528-L2538)、[verification.py#L683-L784](file:///workspace/longyi-travel-agent-4zhas4dt/verification.py#L683-L784)、`explore.prune` 不涉及 `verifications`（[explore.py#L623-L661](file:///workspace/longyi-travel-agent-4zhas4dt/explore.py#L623-L661)）
- 判断依据：任何人可对任意公网 URL 触发一次"真实请求 + 建/改签名记录"（`subject_url` 唯一，重复探测会覆盖）。无全局配额，无 per-subject 频控，`verifications` 无 TTL。
- 影响：（a）以本服务身份反复打第三方端点，是对外关系风险；（b）表与 `/api/verifications.json`、`_verification_summaries` 的 warmer 都随行数线性变差（与 R-6 叠加）；（c）第三方可以借我们的签名库给自己"刷"记录。

### R-12 可观测性只到"活不活"，看不到"快不快"

- 位置：[monitor.py#L14](file:///workspace/longyi-travel-agent-4zhas4dt/monitor.py#L14)（`WORKER_STALE_SECONDS=10800`）、[exchange.py#L1505-L1508](file:///workspace/longyi-travel-agent-4zhas4dt/exchange.py#L1505-L1508)（lap 记录只有动作数）、[monitor.py#L20-L33](file:///workspace/longyi-travel-agent-4zhas4dt/monitor.py#L20-L33)
- 判断依据：lap 文档里没有任何阶段耗时（discovery / hello / recheck / enrich / diary / static 各自花了多久），也没有"距上一轮开始"的节拍指标；stale 阈值 3 h 对 15 min 设计是 12 倍容忍。
- 影响：53.9 轮/天 这种退化只能靠人肉算出来；要按"每轮净增通过数"做预算，先得有阶段耗时与通过数的时间序列。

## 一般

| # | 位置 | 判断依据 |
|---|------|----------|
| G-1 | [deals.py#L162-L178](file:///workspace/longyi-travel-agent-4zhas4dt/deals.py#L162-L178) | 去重靠 `meta LIKE '%"deal_fp": "fp"%'`，且 `fp` 里的 `%`/`_` 未转义 → 含 `%` 的访客文本可能误判为"已记录"，真商机被静默丢弃；同时是无索引全表 LIKE。 |
| G-2 | [rejudge.py#L118-L132](file:///workspace/longyi-travel-agent-4zhas4dt/rejudge.py#L118-L132) | `changed.append` 无条件执行，`--apply` 会对全部 7.9k 行发 UPDATE（有 `AND doc=?` 保护，但仍是全表写放大）；`rejudge` 的 status→exchange 往返依赖 `_from_evidence` 再判一次，注释声称的"幂等"对 `protocol_mismatch→method` 这类映射并不显然。 |
| G-3 | [db.py#L112-L184](file:///workspace/longyi-travel-agent-4zhas4dt/db.py#L112-L184) | 每次 `connect()` 都跑 `journal_mode=WAL` + ~15 条 `CREATE TABLE IF NOT EXISTS` / `PRAGMA table_info` / 条件 `ALTER`。空库实测 1.9 ms/次；每个 HTTP 请求至少 1 次、`/api/verify` 与 `readers.observe` 可达 2–3 次。观察：WAL 已就位且表已存在时不阻塞，所以是纯开销，不是锁风险。 |
| G-4 | [server.py#L351-L363](file:///workspace/longyi-travel-agent-4zhas4dt/server.py#L351-L363)、[#L827](file:///workspace/longyi-travel-agent-4zhas4dt/server.py#L827)、[#L860](file:///workspace/longyi-travel-agent-4zhas4dt/server.py#L860)、[#L770](file:///workspace/longyi-travel-agent-4zhas4dt/server.py#L770) | 反向 DNS 在请求线程里同步执行，`socket.gethostbyaddr` 没有超时参数；预算 `_rdns_left` 无锁读写，且只在 `_traffic_doc()` 里被重置——语义上"每次重建的预算"，实现上是全进程共享的可变整数。 |
| G-5 | [server.py#L412](file:///workspace/longyi-travel-agent-4zhas4dt/server.py#L412)、[#L492](file:///workspace/longyi-travel-agent-4zhas4dt/server.py#L492)、[readers.py#L281](file:///workspace/longyi-travel-agent-4zhas4dt/readers.py#L281) 对比 [#L539-L560](file:///workspace/longyi-travel-agent-4zhas4dt/server.py#L539-L560) | 存在两套 IP 指纹：公开统计用未加盐 `sha256(ip)[:12]`（IPv4 可穷举反查），beacon 路径用加盐 `_ip_fingerprint`。同一份数据两种隐私口径。 |
| G-6 | [server.py#L518-L526](file:///workspace/longyi-travel-agent-4zhas4dt/server.py#L518-L526) | 每个请求同步 append `traffic.jsonl` + `geoip.locate` + `getsize`，8 MB 轮转用 `os.replace`，与其它线程的 append 之间无锁；`_record_hit` 在路由分发之前执行，异常一律 `pass`（写入失败静默丢统计）。 |
| G-7 | [polite.py#L393-L396](file:///workspace/longyi-travel-agent-4zhas4dt/polite.py#L393-L396) | gzip **先全量解压再截断**（`gzip.decompress(raw)[:max_bytes]`）：一张 400 KB 的 gzip 炸弹就能把 worker 推到 `MemoryMax=512M` 被 OOM kill（RSS 上限在 unit 里）。应按块解压并在超限时中止。 |
| G-8 | [deploy/longyi-travel-agent-worker.service#L27](file:///workspace/longyi-travel-agent-4zhas4dt/deploy/longyi-travel-agent-worker.service#L27) vs [deploy/longyi-travel-agent.service#L35](file:///workspace/longyi-travel-agent-4zhas4dt/deploy/longyi-travel-agent.service#L35) | 两个 unit 共享 `data/agent.db`，但 `UMask` 是 `0002` vs `0027`：若 web 进程在 checkpoint 后重建 `-wal`/`-shm`，产物会是 `640`，worker（属组不同用户）可能写不进去。unit 注释里已经为"WAL sidecar 属组"打过补丁，说明这块历史上踩过。 |
| G-9 | [server.py#L1724-L1732](file:///workspace/longyi-travel-agent-4zhas4dt/server.py#L1724-L1732) | `.well-known/ai-catalog.json` 的同一段 `if` 连写三遍（死代码），改一处漏两处的经典陷阱。 |
| G-10 | [exchange.py#L1230-L1235](file:///workspace/longyi-travel-agent-4zhas4dt/exchange.py#L1230-L1235)、[explore.py#L424-L479](file:///workspace/longyi-travel-agent-4zhas4dt/explore.py#L424-L479) | frontier 的 card 行**永不淘汰**（`prune` 只删 `kind='page'`），选源只有 `strategy` 的 tried/hits 权重、排序是 `depth, added_at DESC`；14.5 万待探测只会涨，"来源命中率优先级 + 过期淘汰"实际只落了一半。 |
| G-11 | [ratelimit.py#L9-L24](file:///workspace/longyi-travel-agent-4zhas4dt/ratelimit.py#L9-L24) | 限速全在进程内、重启清零、`RULES` 覆盖 7 条 POST 路由，没有任何 GET 规则（`/api/cards`、`/api/encounters`、`/api/traffic` 无限制）；`paid` 路由靠默认 30/60 兜底而非显式规则。 |
| G-12 | [monitor.py#L20-L33](file:///workspace/longyi-travel-agent-4zhas4dt/monitor.py#L20-L33) | `/healthz` 每次全表解析 `laps`（一行一轮，长期 2 万行量级）取最大时间戳；用 `WHERE rowid` 或单独 heartbeat 行即可。 |

## 值得肯定的部分（避免只列问题）

- **SSRF 防线是完整且正确的**：`netguard` 校验字面 host + **所有**解析地址 + 端口白名单 + 拒绝 userinfo，`pin_address` 把校验结果钉到实际 socket（关掉 DNS rebinding 窗口），redirect 全部手动逐跳复检（`polite.py`、`probe_matrix.py`、`x402_check.py` 三处都接上了，`db._is_private_endpoint` 作为第二道）。
- **x402 幂等模型**：`reserve_payment` 先占 nonce 再转发、`request_hash` 绑定请求体、`settled/pending/settling/unknown` 状态机、失败不计费的顺序（先查数据后结算）都是对的。
- **polite 层**：robots（自实现 longest-match）、Crawl-delay、429 冷却、`HostGate` 逐 host 串行 + 2 s 间隔、全局并发 6、响应大小上限。
- **`_ttl` 的 single-flight + stale-while-rebuild**：这是把 1.2 s 重建从请求路径挪走的正确做法，问题只在键空间（R-1）。

## 最该做的三件事

1. **先把"能被远端一键放倒"的入口收口，并让密钥/签名配置 fail-closed。**
   - `/api/encounters`：缓存键归一化（只取白名单参数）+ `_TTL_BUILD_LOCKS` 有界（或直接并进 `_TTL_CACHE` 同生命周期）+ 加一条 GET 限速规则。
   - `/api/verify`：给一个独立的小线程池或硬上限（如 20 s），并加全局并发预算；否则 12/min/IP 挡不住 R-2。
   - 结算：把 `settle+wait_receipt` 移出请求线程（先回 202 + 后台确认，路径里已经有 `payment_reconcile` 可复用）。
   - 启动自检：`PUBLIC_BASE_URL` 是公网 https 时，签名 alg 必须是 Ed25519、`authorization._secret()` 不得为默认值，否则拒绝启动；`smoke.sh:142` 同步收紧。
   - 预期收益：可用性风险从"低成本可触发"变成"需要资源"；同时堵掉伪造 `/stop` 这条路。

2. **把节拍和预算口径改成可验收的。**
   - `worker-loop` 改成"睡到下一个 15 分钟边界"（`sleep = interval - 轮耗时`，别在轮末固定睡 900 s），并给 worker 提速（`CPUQuota` 50% → 至少 100%，或把 hello 改成 4–8 并发 + 每 host 一把 `HostGate` 锁，现有 `probe_matrix._PROBE_GATE` 已经支持）。
   - 预算指标从"每轮探测数"换成"**每轮净增通过数**"：lap 记录里必须落 `+new_verified`、各阶段耗时（discovery/hello/recheck/enrich/diary/static）和"距上轮开始"。
   - frontier 补两件事：按来源命中率的优先级（现在只有 strategy 权重，没有 per-URL 过期）与 card 行 TTL 淘汰。
   - 预期收益：直接把 26 min → 15 min 变成算术问题而不是玄学；预算调参有了唯一口径。

3. **把 L2 接上，并把状态词表真正收成一套。**
   - `capability` 接入 worker（每轮按比例、有明确预算与超时，只对 `status=verified` 且已授权的卡跑，结果落 `verify_tier/skill_executed/skill_summary`）。
   - `status.py` 补 `denied`（"已拒绝探测"，终态），把 `mcp_endpoint` 补进 `verification.STATUS_RESULT` 与 `rejudge.EXCHANGE_FOR_STATUS`，删掉 `authorization`/`sitegen`/`machine_schema` 各自的那份标签，并加一条"STATUS 全覆盖"断言测试。
   - 给 `deals.py`、`rejudge.py` 补用例（当前 587 个用例里 **0 个** 引用这两个模块，`grep -rln "deals\|rejudge" tests/` 为空）。
   - 预期收益：`/v/{id}` 的证据层级与"通过"计数第一次和团队主责对齐，且不会再把"对方拒绝"写成"仅自述"。
