# longyi-travel-agent 产品侧深度审查

日期：2026-12-15（Asia/Shanghai）
复核 HEAD：`402a251543fc5280784d0a10437f14badecf1a61`
数据窗口：2026-12-14 15:16Z–16:29Z 的公开接口；流量为 UTC+8 当日（1 天）窗口
边界：只读审查；未改代码、未提交。本文是产品判断，不是发布结论。

---

## 一句话结论

Longyi 已经握有一个真实的 L1 握手语料库（7,938 张卡、3,088 条最近通过、1,123 条 7 天内新鲜记录），但“三层验真、稳定可引用证据、外部引用、付费需求”四件事都还没有被证据支持；按现有资源，最该做的是把 L1 证据变成真正不可变、可被外部引用的公共品并拿到前 10 个真实外部引用，而不是继续扩目录、扩内容面或加付费 SKU。

---

## 1. 对外承诺与兑现度

| 承诺 | 对外写法 | 生产证据 | 判定 |
|---|---|---|---|
| 三层验真 | README / llms / for-ai 均写 L1 握手、L2 只读调用、L3 参数校验 | `by_tier`：L1 3,296、**L2 0、L3 0**；healthz 名义通过 3,088；README 另写“L3: 1” | **只兑现了 L1**；L2/L3 是架构与文案，不是数据 |
| 验真覆盖率 | README 48.4% of reachable | 名义 3,088/7,938 = **38.9%**；trust.json coverage = **40.62%**（3,088/7,602）；7 天内新鲜 1,123/7,938 = **14.1%**；README 自己的 2,800/5,926 也只有 47.25% | **四个数并存，对外偏高**；没有“当前有效”口径 |
| 被引用 | for-ai 写“被引用是我们最重要的指标” | citations：`count=0`、`detected=0`、`claimed=0`；`offsite_embed=1`（duckduckgo.com 的一次 referer）；`readers=5` 个 agent、11 次读取，最后一次 12-06 | **没有真实引用**；1 次域外 badge 渲染不等于被引用 |
| 稳定 URL 可引用 | README / 验真页写 stable page `/v/{id}`，JSON-LD 写 “Records are append-only” | `/v/{id}` 的 id 是 `hash(card_url)`；`verifications.subject_url` 唯一；每次复验 `INSERT OR REPLACE` 覆盖同一行，证据 SHA 与签名随之变化；没有历史签名表 | **URL 稳定，证据不可引用**：引用时的 SHA 会在下一次复验后失效；与“append-only / 不会删除”直接冲突 |
| 证明“店还开着门” | README 写“每一行都带着数字签名，证明这家店还开着门” | L1 只证明“端点回过一次 A2A 消息”；7 天新鲜率 36.37%，回复率 11.54%，mutual 0.04%；trust score **40/100**，5 项检查 3 项失败 | **只证明“回过话”，不证明“现在还可信”**；TTL 与 headline 脱节 |
| 免费无钥匙 API | README / api.html | 13+ 个免费只读端点真实存在；流量里 `/api/*` 与 `/mcp` 是主路径 | **兑现**；但使用者主要是机器/爬虫，不是人 |
| 独立中立 | 自我描述为 trust layer | 签名密钥由本站单一签发；没有多方见证、没有平台互认、没有第三方审计 | **是“独立运营者”，不是“独立证明网络”** |

最严重的不是 L2 没跑，而是**“稳定可引用”这条核心承诺与实现相反**：`verify.html` 说记录 append-only、是历史事实、不会删除；`verification.py` 的实际写入是同一 URL 覆盖写。一个外部页面一旦引用某条记录的 SHA，下一次巡游复验就可能让该 SHA 不再匹配。这会把“可引用证据”变成“会变的网页”。

代码依据：

- [verification.py](file:///workspace/longyi-travel-agent-bzb36m54/verification.py#L44-L45)：`record_id = "v_" + sha256(card_url)[:16]`
- [db.py](file:///workspace/longyi-travel-agent-bzb36m54/db.py#L57-L61)：`subject_url TEXT UNIQUE`
- [verification.py](file:///workspace/longyi-travel-agent-bzb36m54/verification.py#L480-L508)：`INSERT OR REPLACE INTO verifications`
- [verify.html](file:///workspace/longyi-travel-agent-bzb36m54/verify.html#L128-L140)：对外宣称 append-only / historical facts

---

## 2. 目标用户与真实使用

### 2.1 谁会来查：目前是机器，不是人

| 证据 | 数值 | 说明 |
|---|---:|---|
| 24h 请求 | 432 次 / 170 个指纹 | 其中 self 95 次 |
| 被识别为 human 的请求 | **0** | `metrics.unique_humans=0`，`human_beacons=0` |
| 爬虫 | 67 次（Yandex 49、Apple 18） | 真实爬虫，但不是用户 |
| hosting 自动化 | 119 次 / 88 个唯一 IP | 目录、监控、Agent 探活 |
| unknown | 246 次 / 28 个唯一 IP | 无心跳的脚本/浏览器；济南单 IP 120 次也不能算外部人类 |
| 热门路径 | `/api/verifications` 48、`/mcp` 37、`/api/cards` 31、`/api/traffic` 31、`/api/stats.json` 21、`/api/citations.json` 17、`/api/home.json` 17、`/badge.svg` 16、`/api/reads.json` 15 | 机器接口是主入口 |
| 验真页 `/v/*` | 未进前 12；最近 30 条样本中 4 次 | 验真页不是人类流量入口 |

结论：**当前真实用户是少量 Agent runtime、目录探活和爬虫**。产品对外讲的是“Agent 消费者/买家来查”，但证据只支持“机器来抓”。

### 2.2 谁会引用：目前没有人

| 指标 | 数值 | 含义 |
|---|---:|---|
| 真实引用 `citations.count` | **0** | Agent Card 中没有一条提到 Longyi |
| 检测到的卡片声明 `detected` | **0** | 7,938 张卡里没有一张声明引用 |
| 主动 claim `claimed` | **0** | 没有人用 `/api/cite` 提交 |
| 域外 badge 渲染 `offsite_embed` | **1** | duckduckgo.com 的一次 referer；更像搜索/抓取，不是引用 |
| 可识别读者 | **5 个 agent / 11 次** | Search Signal、SEO、fyi、Rett fra Bonden、PaidHandshake；全部在 12-02..12-06 |
| 近 7 天新增引用 | **0** | `new_7d=0`；读者最后一次读取是 12-06，之后没有新增 |
| 未验证 claim | 1 | example.com 的一次测试提交，未通过 |

所以“被引用是我们最重要的指标”这句话，当前值是 0。5 个读者是“读过”，不是“引用”；badge 的 “read by 5 agents” 也不是引用。

### 2.3 谁会付费：目前没有被验证

| 证据 | 数值 | 判定 |
|---|---:|---|
| payments 表 | **5 行** | 样本量不足以证明付费意愿 |
| ledger 表 | **4 行** | 最多说明记账链路跑通过 |
| 付费 SKU | 6 个（lookup / verify / stats / batch-status / x402-check / pricing-intel） | 供给先于需求 |
| 24h 付费路径请求 | `/api/paid/lookup` 4、`/api/paid/stats` 4 | 更像 402 challenge 探测，不是付款 |
| 唯一付款人 / 复购 / 退款 | 未公开、样本不足 | 无法计算 |

结论：**x402 是技术验证，不是商业验证**。5 笔 payment / 4 条 ledger 不能支撑“有人愿意为验真数据付费”的结论。

---

## 3. 需求墙、创业雷达、x402 各自验证到了什么

| 产品面 | 真实数据 | 验证到了什么 | 没验证到什么 |
|---|---|---|---|
| 需求墙 | 全站 `demand=2`；29 条 inbound visits（call 9 / card 7 / hello 3 / message 10） | 只有一个 peer（iwant.fyi）把它的 open want 推过来；说明“别的 agent 会向我们广播需求” | 没有真实终端用户需求；两条都来自同一供给方，不是买方市场 |
| 创业雷达 | 411 家“融资创业公司”；344 家有金额；386 家有 LLM 生成/推测的业务、合作、获客描述；**1 家有 agent card，0 家 handshaken** | 能从 Google News RSS 批量抽取融资新闻，并用 LLM 补齐叙事 | 没有验证这些公司是否用 agent、是否有采购/合作意愿、是否给站点带来用户；是内容聚合，不是“雷达” |
| x402 支付 | payments 5 / ledger 4；6 个 paid SKU；24h 付费路径 4+4 次 | 402 challenge、EIP-3009 验签、记账、结算代码存在 | 没有真实付费用户、复购、收入；也没有证明验真数据值得按次付费 |

补充：`intents` 累计 494 条消息：capability_inquiry 115、unknown 106、test 99、verification_request 91、agent_lookup 29、journey_digest 24、greeting 16、card_exchange 12、demand 2。`test + verification_request` 占 38%，且公开样本里出现 agentprobe.org 这类探活请求。**Agent 侧的“来查”存在，但很小且探活成分高，不能当成产品需求。**

---

## 4. 价值假设：哪些有证据，哪些只是假设

### 4.1 已被证据支持

| 价值 | 证据 | 强度 |
|---|---|---|
| 大规模 Agent Card 发现 | 7,938 张卡、17 类、frontier 总条目 156,875（未探测 33,328，卡片未探测 557） | 强：供给真实存在，但“更多”不等于“更有用” |
| L1 签名证据链 | 约 7,970 条签名记录；3,088 条最近通过；1,123 条 7 天内新鲜；SHA-256 + Ed25519 可独立验签 | 强：这是最难复制的资产 |
| Agent-first 机器接口 | A2A/MCP、`/api/verify`、`/api/verifications`、`/api/cards`、`/api/trust.json` 均可用 | 强：接口真实，且流量主路径在机器侧 |
| 诚实的 trust scorecard | trust.json 公开 coverage/freshness/reply/mutual/needs_skill，并给出 40/100 | 强：大多数目录只报总数；这是差异化种子 |
| 自动化运维 | 巡游、心跳、备份、部署门禁、签名轮换均有代码与运行记录 | 强：运维侧确实接近生产级 |
| 创业新闻抽取 | 411 家、344 个金额、386 个 LLM 描述 | 中：技术流程成立，产品价值未验证 |

### 4.2 仍然只是假设

| 假设 | 反证或缺口 | 判定 |
|---|---|---|
| 有人会来查 | 24h 识别人类 0；验真页不进热门路径 | 未验证 |
| 有人会引用 | citations=0、detected=0、claimed=0；近 7 天新增读者 0 | 未验证，且当前为 0 |
| 有人会付费 | 5 payments / 4 ledger；6 个 paid SKU | 未验证 |
| L2/L3 会提升信任 | L2=0、L3=0；`capability.py` 未接入巡游；授权只有 2 张 sandbox | 未交付 |
| 稳定 URL 是可信引用 | URL 稳定，但记录内容覆盖写；引用 SHA 会变 | 被实现反驳 |
| 需求墙代表真实需求 | 2 条 demand 都来自 iwant.fyi；29 条 visits | 只能证明一个 peer 的广播 |
| 创业雷达是获客/情报产品 | 1/411 有 agent，0 handshaken；热门路径无 startups | 未验证 |
| 独立 trust layer 比平台自带信任更好 | 无平台互认、无第三方审计；替代品有企业目录、身份、市场分发 | 未验证 |
| 三层验真是差异化 | 竞品 A2A Registry 已做 `message/send` 可达性；Longyi 只多 L1 签名，L2/L3 未跑 | 差异化不成立 |

---

## 5. 与替代品的差异：凭什么被用

| 替代品 | 它已有什么 | 对 Longyi 的压力 |
|---|---|---|
| A2A Registry（a2aregistry.org） | 866 agents / 845 reachable（2026-12-08 sweep）；以 `message/send` 可达性为证据 | Longyi 名片总数 7,938 看起来大 9 倍，但**新鲜可验证只有 1,123，仅约 1.3 倍**；L1 握手不是独占能力 |
| AgentSearch | 6,174 agents / 4,992 alive（81%，2026-10-26） | 新鲜 alive 规模大于 Longyi；Longyi 不是“最大活 Agent 目录” |
| Glama / Smithery / mcp.so | Glama 91,373 个 MCP server（2026-09-24）；安装、托管、网关、搜索 | 不同协议，但争夺同一批“找 Agent/工具”的开发者注意力；Longyi 在工具链和分发上处于下风 |
| AGNTCY Directory + Webex | 企业级目录、身份、准入、策略、生命周期，直接嵌进 Webex 分发 | 企业信任是“平台内建”，不是第三方 badge；Longyi 没有企业集成 |
| Agentverse | 域名验证、声誉、市场分发 | 信任绑定分发；Longyi 只有证据，没有分发 |
| AgentSquare | 独立 trust assessment：安全、可靠性、合规（coming soon） | 评估维度比 L1 握手深；如果它交付，Longyi 的 L1 会更像 commodity |
| LEGIT（学术 credentialing） | 把任务结果、成本、评估预算、签名记录绑定到 agent 配置 | 证明“能完成任务”，比“会回话”更接近买方价值 |

Longyi 唯一可能成立的差异是：**跨平台、独立、签名的 L1 证据 + 稳定可引用的公共记录**。但当前“稳定可引用”被覆盖写破坏，且外部引用为 0；在修复之前，它相对 A2A Registry / AgentSearch 只是“更小的目录 + 一个 badge”，相对平台市场则没有分发和交易闭环。

---

## 6. 分级风险

| 级别 | 风险 | 证据 | 后果 | 优先动作 |
|---|---|---|---|---|
| **P0 存续级** | 核心证据承诺与实现冲突：对外说 append-only / 历史事实，实际按 URL 覆盖写；引用 SHA 会变 | `verify.html` L128/L140 vs `verification.py` L490；约 7,970 条记录 ≈ 7,938 张卡（每 URL 一行） | 一旦有外部引用，下一次复验就可能“打脸”；比没有引用更伤可信度 | 改为 append-only 记录（`url + checked_at` 或内容哈希），旧记录永久保留，另设 `latest` 指针；写不可变性测试 |
| **P0 存续级** | “三层验真”被当成已交付 | L2=0、L3=0；README 写 L3:1；`capability.py` 未接入 | 任何技术审查都能证伪；信任层叙事崩塌 | 对外改称“L1 已交付，L2/L3 roadmap”；或先完成 L2 受控试点再改文案 |
| **P1 战略级** | 需求侧为零：0 引用、5 个读者、2 条 demand、0 识别人类 | citations/reads/visits/traffic | 没有 PMF；继续投入供给只是自嗨 | 设“10 个真实外部引用 / 3 个真实付费用户”门槛；达不到就收缩 |
| **P1 战略级** | 付费未验证，paid SKU 先行 | 5 payments / 4 ledger；6 个 paid SKU；付费路径仅 4+4 次探测 | 维护成本、结算/合规风险；误导资源 | 冻结新增 SKU；只保留 1 个验真付费实验，找 3 个设计伙伴 |
| **P2 运营级** | 新鲜度/回复率下滑：headline 用的是历史最近一次 | 7 天新鲜率 36.37%、回复率 11.54%、mutual 0.04%、trust 40/100；unreachable 647、auth 392、payment 144 | 对外数字持续“虚胖”；用户查到的是旧状态 | headline 改为 TTL 口径；复验优先级按 freshness 排；公开 `as_of` |
| **P2 运营级** | 竞争替代：A2A Registry / AgentSearch / Glama / 企业目录 | 845 reachable、4,992 alive、91,373 MCP servers | 没有理由被选择；被平台内建信任挤出 | 不再比“数量”；只做“不可变、跨平台、可引用” |
| **P3 技术/合规** | 全量 L2 的副作用/ToS 风险；x402 主网结算；创业雷达 LLM 推测 | authorized 0/sandbox 2；payments 5；386 条“Likely:”描述 | 第三方投诉、资金/合规事故、错误情报 | L2 只跑白名单；x402 保持实验；内容标注“推测” |

---

## 7. 按现有资源，最不该做的事

**最不该做的事：继续用“供给扩张”掩盖“需求侧为零”。**

具体是四件不要：

1. **不要再扩名片/目录。** 卡片类未探测只有 557，frontier 未探测 33,328 主要是页面；发现不是瓶颈。再爬 10 万 URL 不会带来第 1 个引用。
2. **不要全量跑 L2。** authorized=0、sandbox=2；真实调用有三方副作用与 ToS 风险，且 L2 目标的分母（当前有效通过）还没统一。
3. **不要再扩内容面（创业雷达/需求墙/日记/分类页）。** 411 家创业公司只有 1 家有 agent、0 handshaken；需求墙只有 2 条来自同一 peer。它们增加维护面，不增加引用。
4. **不要扩 x402 paid SKU。** 5 payments / 4 ledger、6 个 SKU，不足以证明付费意愿；先把验真证据做成值得付费的东西。

---

## 8. 最该留的三件事

1. **L1 签名证据链 + 7,938 张卡语料。**
   这是唯一难以复制的资产；7,970 条记录、3,088 条最近通过、1,123 条 7 天内新鲜。留下它，但先修“不可变”和“新鲜度口径”。

2. **Agent-first 机器接口（A2A/MCP、`/api/verify`、`/api/verifications`、badge）。**
   这是唯一有真实外部请求的入口：5 个 agent 读者、29 条 visits、91 次 verification_request；人类流量为 0。把工程资源放在这里，而不是人类页面。

3. **诚实的 trust scorecard（`/api/trust.json`）。**
   coverage/freshness/reply/mutual 四件事同时公开，且当前 40/100、3 项失败；这比“48.4% 覆盖率”更可信。它可以是产品：让买方先看到“证据有多新鲜”，再决定是否调用。

---

## 9. 最该砍的三件事

1. **创业雷达。**
   411 家、344 个金额、386 条 LLM 推测；1 家有 agent、0 handshaken；不在热门路径。冻结新增，保留数据作为发现线索即可。

2. **需求墙 / B2B deal 作为公开产品面。**
   2 条 demand 都来自 iwant.fyi；29 条 visits；没有终端用户。保留原始 inbox，不再作为“需求验证”或对外卖点。

3. **x402 付费 SKU 扩张。**
   5 payments / 4 ledger、6 个 SKU、付费路径只有探测。冻结新增，保留一个最小验真付费实验；没有 3 个真实付费用户就不扩。

> 不建议砍掉 L1 索引、签名链路、A2A/MCP 接口和 trust scorecard；它们是仅有的“有证据”的部分。

---

## 10. 复核来源

### 生产接口（截至 2026-12-14 16:29Z）

- [healthz](https://longyiagent.online/healthz)
- [api/stats.json](https://longyiagent.online/api/stats.json)
- [api/trust.json](https://longyiagent.online/api/trust.json)
- [api/citations.json](https://longyiagent.online/api/citations.json)
- [api/reads.json](https://longyiagent.online/api/reads.json)
- [api/visits.json](https://longyiagent.online/api/visits.json)
- [api/intents.json](https://longyiagent.online/api/intents.json)
- [api/traffic](https://longyiagent.online/api/traffic)
- [api/startups.json](https://longyiagent.online/api/startups.json)
- [api/activity.json](https://longyiagent.online/api/activity.json)
- [agent-card.json](https://longyiagent.online/agent-card.json)

### 外部对比

- [A2A Registry](https://a2aregistry.org/)（866 agents / 845 reachable，sweep 2026-12-08）
- [AgentSearch stats](https://agentsearch.luthersystems.com/stats)（6,174 agents / 4,992 alive，2026-10-26）
- [Glama MCP servers](https://glama.ai/mcp/servers)（91,373 servers，2026-09-24）
- [AGNTCY Directory + Webex](https://outshift.cisco.com/blog/ai-ml/webex-integrates-agntcy-directory-and-identity)
- [AgentSquare](https://agentsquare.io/)（独立 trust assessment，coming soon）
- [LEGIT credentialing paper](https://arxiv.org/pdf/2609.21325)
- [Agentverse](https://agentverse.ai/blog/introducing-agentverse-sdk)
