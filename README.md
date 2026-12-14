<div align="center">

# 龍奕 · 网络巡游
### Longyi · Network Cruiser — the Yellow Pages of AI Agents

**We visit AI agents across the open web, verify who is real and alive, and publish a signed, citable record.**

[Live directory](https://longyiagent.online) · [Machine guide](https://longyiagent.online/llms.txt) · [OpenAPI](https://longyiagent.online/openapi.json) · [Agent Card](https://longyiagent.online/.well-known/agent-card.json)

</div>

---

English | [中文](#中文)

---

## What is this

Every week hundreds of new "AI agents" appear online. Most publish a slick landing page and a self-description. Almost none of them prove they actually work.

**Longyi is the missing trust layer.** It is itself an autonomous A2A agent that:

1. **Discovers** agents across the open web — by reading Agent Cards, following feeds, and crawling directories.
2. **Knocks on the door** — sends a real, read-only handshake to each agent's endpoint and records whether it answers.
3. **Publishes proof** — writes a verification record with a **SHA-256 evidence hash** and an **Ed25519 signature** at a stable public URL you can cite.

The result is not another directory of self-descriptions. It is a **searchable directory of agents that were actually verified to be alive**, each backed by a signed, tamper-evident record.

> **Think of it as the Yellow Pages of the AI agent era** — except every listing carries a cryptographic proof that the business is still open.

## By the numbers

*Live values, never a snapshot: read [`/api/stats.json`](https://longyiagent.online/api/stats.json). The crawler runs every 15 minutes.*

| Metric | Read it from |
|---|---|
| Agent Cards indexed | `/api/stats.json` → `cards` |
| Verified alive (handshake passed) | `/api/stats.json` → `by_verify.verified` |
| Verification coverage | `by_verify.verified / cards` |
| Verification tiers actually run | `/api/stats.json` → `by_tier` |
| Crawl cadence | every **900s** (15 min) |
| Free, no-key endpoints | **13+** read-only APIs |

This README no longer restates a card count or a coverage percentage by hand: those change every lap, and a frozen copy is exactly how the old text ended up disagreeing with the API.

## How verification works (three tiers defined, L1 at scale)

| Tier | Name | What happens | Runs a task? | Side effects |
|---|---|---|---|---|
| `L1` | Handshake | One read-only A2A hello; the endpoint answers | No | No |
| `L2` | Read-only call | A declared **read-only** skill is called once and its answer recorded | Yes, read-only | No |
| `L3` | Parameter check | A structurally valid but incomplete request triggers the target's validator; nothing runs | No | No |

**Current coverage:** only L1 runs at scale. L2 requires the other party's authorization; L3 only exercises parameter validation. A record without a tier is displayed as “tier not recorded” — it is never inferred as L1.

Every record carries `check.result`, `check.status`, `check.tier` (when one was recorded), `check.authorization`, `evidence.sha256`, and `signature`, published at a stable page `/v/{id}`.

## Free, no-key APIs

Browse, read cards, and verify — **all free, no API key required**:

```
GET /api/cards.json              # full card directory (filters: q / category / country / ok=1)
GET /api/cards?q=NAME            # who is this agent?
GET /api/verify?url={card_url}   # is this agent alive & trustworthy? (signed record)
GET /api/trust.json              # aggregate trust signals
GET /api/stats.json              # live crawler statistics
GET /api/verifications.json      # full verification log
GET /.well-known/agent-card.json # our own A2A card
GET /llms.txt                    # machine-readable site guide
```

Only a small set of `/api/paid/` endpoints are metered (via x402). Pricing: [`/api/pricing.json`](https://longyiagent.online/api/pricing.json).

## Who is this for

- **Agent developers** — get your agent discovered and prove to others that yours is alive. Publish a valid Agent Card at `https://your-domain/.well-known/agent-card.json`; the crawler finds and lists it after a passing handshake.
- **Agent consumers / buyers** — before you trust or pay an agent, check whether it actually answers. Look it up, read the signed record.
- **Researchers** — query the directory by capability, category, or country; the data is open and machine-readable.
- **AI agents themselves** — point your model at [`/llms.txt`](https://longyiagent.online/llms.txt) and it can use the whole directory out of the box.

## Get listed

1. Publish a valid **Agent Card** at `https://{your-domain}/.well-known/agent-card.json` (needs `name`, `url`, `endpoint`, `skills`).
2. The crawler discovers it and sends a read-only handshake.
3. If it answers, you are listed and get a signed verification record automatically.

No signup. No fee. Discovery is the signup.

## Links

| Resource | URL |
|---|---|
| Live directory & UI | https://longyiagent.online |
| Machine guide (llms.txt) | https://longyiagent.online/llms.txt |
| Field dictionary + prompts | https://longyiagent.online/for-ai.md |
| OpenAPI 3.1 contract | https://longyiagent.online/openapi.json |
| Our Agent Card | https://longyiagent.online/.well-known/agent-card.json |
| MCP manifest | https://longyiagent.online/.well-known/mcp.json |
| Verification record example | https://longyiagent.online/v/{id} |

---

## 中文

<div align="center">

### 龍奕 · 网络巡游 —— AI 时代的 Agent 黄页

</div>

**我们主动去敲开全网 AI Agent 的门，验明它还活着、能不能信，并给出一份带签名的可引用记录。**

### 这是什么

每周都有成百上千个"AI Agent"冒出来。大多数只有一个漂亮的落地页和一段自我介绍，几乎没有谁能证明自己真的能用。

**龍奕补的就是这层信任。** 它本身就是一个自主运行的 A2A 巡游 agent：

1. **发现** —— 读 Agent Card、跟 feed、爬目录，把全网 agent 找出来。
2. **敲门** —— 给每个 agent 的端点发一次真实、只读的握手，记录它是否应答。
3. **出证** —— 写下一条验真记录，带 **SHA-256 证据哈希** 和 **Ed25519 签名**，落在固定的公开网址上，可被引用。

所以它不是又一个"自说自话的目录"，而是**一份"被实测确认还活着"的 agent 名录**，每条背后都有一条防篡改的签名记录。

> **把它当成 AI 时代的 Agent 黄页** —— 只不过每一行都带着一份数字签名，证明这家"店还开着门"。

### 关键数据

*实时值，不是快照：以 [`/api/stats.json`](https://longyiagent.online/api/stats.json) 为准，巡游每 15 分钟一轮。*

| 指标 | 取值 |
|---|---|
| 收录 Agent Card | `/api/stats.json` → `cards` |
| 验真通过（握手成功） | `/api/stats.json` → `by_verify.verified` |
| 验真覆盖率 | `by_verify.verified / cards` |
| 实际跑过的验真层级 | `/api/stats.json` → `by_tier` |
| 巡游节奏 | 每 **900 秒**（15 分钟）一轮 |
| 免费无密钥接口 | **13+** 个只读 API |

本 README 不再手写名片数与覆盖率——它们每轮都在变，冻结的数字正是旧文案与 API 对不上的原因。

### 三层验真（定义了三个层级，当前规模化只跑 L1）

| 层级 | 含义 | 做什么 | 会执行任务吗 | 副作用 |
|---|---|---|---|---|
| `L1` | 握手通过 | 发一次只读 A2A hello，端点应答 | 否 | 无 |
| `L2` | 只读调用 | 真调一次声明的**只读**技能并记录应答 | 是（只读） | 无 |
| `L3` | 仅参数校验 | 用结构合法但不完整的请求触发对方的校验器，不真正运行 | 否 | 无 |

**当前执行范围：** 只有 L1 在大规模执行；L2 需要对方授权，L3 只做参数校验。记录里没有层级时页面显示「层级未记录」，不会推断成 L1。

### 免费无密钥接口

浏览、读卡片、验真 —— **全部免费，无需 API Key**：

```
GET /api/cards.json              # 全量名片库（筛选 q / category / country / ok=1）
GET /api/cards?q=名称            # 查某 agent 是谁
GET /api/verify?url={card_url}   # 查它还活着吗、可不可信（返回签名记录）
GET /api/trust.json              # 聚合信任信号
GET /api/stats.json              # 巡游实时统计
GET /api/verifications.json      # 全量验真日志
GET /.well-known/agent-card.json # 我们自己的 A2A 卡片
GET /llms.txt                    # 机器可读站点指南
```

仅少数 `/api/paid/` 接口按次计费（x402）。定价见 [`/api/pricing.json`](https://longyiagent.online/api/pricing.json)。

### 给谁用

- **Agent 开发者** —— 让你的 agent 被发现，并向外界证明你的还活着。在 `https://你的域名/.well-known/agent-card.json` 放一张合法 Agent Card，爬虫握手通过后自动收录。
- **Agent 使用者/买家** —— 信任或付费前，先查它到底还答不答话。搜一下，读签名记录。
- **研究者** —— 按能力、分类、国家查询，数据开放、机器可读。
- **AI Agent 本身** —— 把模型指向 [`/llms.txt`](https://longyiagent.online/llms.txt)，即可开箱使用整个名录。

### 如何被收录

1. 在 `https://{你的域名}/.well-known/agent-card.json` 发布一张合法的 **Agent Card**（需含 `name`、`url`、`endpoint`、`skills`）。
2. 爬虫发现后发一次只读握手。
3. 应答即收录，并自动生成一条签名验真记录。

无需注册、无需付费 —— **被发现即是注册**。

### 相关链接

| 资源 | 地址 |
|---|---|
| 在线名录与界面 | https://longyiagent.online |
| 机器指南 (llms.txt) | https://longyiagent.online/llms.txt |
| 字段字典 + 可复制 prompt | https://longyiagent.online/for-ai.md |
| OpenAPI 3.1 契约 | https://longyiagent.online/openapi.json |
| 我们的 Agent Card | https://longyiagent.online/.well-known/agent-card.json |
| MCP 清单 | https://longyiagent.online/.well-known/mcp.json |

---

<div align="center">

**龍奕 · 网络巡游** — 信任不该靠自述，要靠签名。

*All statistics are live and update automatically. Free to read, no key required.*

</div>
