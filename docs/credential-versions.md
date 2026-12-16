# 凭证版本化契约（verification_versions）

实现：`credential_versions.py`、`verification.py`、`server.py`、`deploy/migrate_verification_versions.py`。
本文按代码当前行为写，不描述尚未实现的能力；有冲突时以代码为准，并回头修本文。

## 1. 为什么有两张表

- `verifications` 是**每个主体的最新投影**：主键是记录 `id`，一个主体一行，供所有既有接口
  （`/api/verifications.json`、`/v/<id>`、`stats.json` 计数）继续使用。
- `verification_versions` 是**追加型版本表**：每一个不同的签名载荷一行，永不改写、永不删除。
  它存在的唯一理由是让已经发出去的引用（别人引用的 URL、SHA-256）永远还能查到当时那一份。

旧地址不迁移、不重定向：`v_<hash(url)>` 仍然可用，它现在被明确定义为「最新」的别名。

## 2. 两个 id 的区别（最容易混的一点）

| | 最新别名 | 不可变版本 |
| --- | --- | --- |
| 格式 | `v_<sha256(url)[:16]>`（`v_` + 16 位十六进制） | `v_<sha256(payload)>`（`v_` + 64 位十六进制） |
| 生成 | `verification.record_id(url)`；URL 用**脱敏前**的原始目标，见 `verification.subject_key` | `credential_versions.version_id_for(record)` = `payload_hash(record)` |
| 含义 | 「这个主体此刻最新的那份」 | 「这一份载荷，永久就是这一份」 |
| 存哪 | `verifications` 一行 | `verification_versions` 一行 |
| 会变吗 | 会：主体重新验真后指向新载荷 | 不会：载荷变了就是另一个版本 id |

两个 id 都以 `v_` 开头，靠长度区分（16 位 vs 64 位）。解析顺序在 `verification.get()`：
先查 `verifications.id`（别名），查不到再按版本 id 查 `verification_versions`。

## 3. 什么算一个「实质性版本」

对「完整签名记录去掉 `citation` 后」做规范化 JSON 的 SHA-256：

```python
canonical = json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
payload_hash = sha256(canonical.encode("utf-8")).hexdigest()
```

判定规则（`credential_versions.append()`）：

- `citation` 是**响应期附加的展示元数据**（引用嵌入、版本信息），不参与签名，也不参与版本哈希，
  写入前被 `record.pop("citation")` 去掉。
- 其余任何字节变化都算新版本：`check.checked_at` 变、`check.status` 变、`claim` 变、`evidence.sha256`
  变、`source.card_sha256` 变、甚至用另一把密钥重签导致 `signature` 变。
- **相同载荷重复写入是幂等的**：命中 `UNIQUE(subject_id, record_sha256)` 时返回
  `inserted=False`，不会产生第二行，也不会消耗版本号。
- 因此「实质性版本」= 载荷哈希不同的版本；抓取时间/引用变化/页面渲染变化都不算。

表结构层面的约束（`SCHEMA`，`ensure_schema` 逐条 `complete_statement` 执行）：

```sql
PRIMARY KEY(subject_id, version_no)
UNIQUE(version_id)
UNIQUE(subject_id, record_sha256)
-- 触发器：UPDATE / DELETE / 重复 INSERT 一律 RAISE(ABORT)
```

`version_no` 是**插入序号**，不是「新旧」。归档导入可以把旧载荷追加成更大的版本号，
所以「最新」不能靠 `MAX(version_no)` 猜，而要走 `latest_meta()`：先按当前投影的
`record_sha256` 命中那一行，命中不了才退化到 `version_no` 最大。

## 4. 地址与索引行为

| 地址 | 返回 | 索引 |
| --- | --- | --- |
| `/v/<别名>` | 该主体最新记录 | 可索引；`canonical` 指向自身；页面上单独给出「永久版本 URL」链接 |
| `/v/<版本 id>` | 那一份不可变记录 | `<meta name="robots" content="noindex,follow">`；`canonical` 指向 `/v/<版本 id>`；`Cache-Control: no-store` |
| `/api/verifications/<别名>.json` | 同上（JSON） | 不索引（API 路径） |
| `/api/verifications/<版本 id>.json` | 那一份不可变记录（JSON） | 不索引 |

- 只有「永久版本」页面带 `noindex`；别名页保持可索引，否则主体永远进不了搜索结果。
- **sitemap 里没有任何 `/v/` 地址**：`exchange._sitemap_docs()` 只列静态页、API/文档路径、
  `a/<slug>.html` 名片详情页和 diary 条目。不可变版本不进 sitemap 不是靠额外过滤，
  而是 `/v/` 从不进入这个集合。
- `indexnow.py` 明确跳过 `/v/`、`/api/`、`/private/`、`/data/` 前缀，避免把证据页当新内容推送。
- JSON 响应里的版本信息挂在 `citation.version`：

```json
{"version_id": "v_<64hex>", "version_no": 3, "subject_id": "v_<16hex>",
 "record_sha256": "<64hex>", "alias": "permanent", "immutable": true,
 "version_immutable": true}
```

`alias` 取 `latest`（别名页）或 `permanent`（不可变版本）；这整块都是响应期元数据，不参与签名。

## 5. 计数口径：主体和版本不能相加

| 字段 | 出口 | 含义 |
| --- | --- | --- |
| `latest_rows` | `/api/stats.json` `verification_records` | `verifications` 表行数 |
| `current_subjects` | 同上 | 当前主体数；投影一主体一行，所以与 `latest_rows` 同值，两个名字是为了防止有人把行数当主体数 |
| `immutable_versions` | 同上 / `/api/trust.json` `verification_versions` | `verification_versions` 行数（全部历史版本） |
| `version_subjects` | `/api/trust.json` | 版本表里出现过的不同 `subject_id` 数 |

- 口径一句话：**版本是主体的历史，不是新的主体**。对外报「验真主体数」用
  `current_subjects`，报「可追溯的历史证据数」用 `immutable_versions`，两者不得相加。
- 引用按「域外引用域 + 卡片」成对去重（`citation_track.stats()["offsite"]["pairs"]`，
  来源 referrer）；自引用经 `citations.is_self_url()` 排除，不计入对外引用。
- `/api/citations.json` 的 `count = detected（卡片声明）+ claimed（/api/cite 提交）`，
  读者（`readers`）单独统计，不混进引用数。

## 6. 迁移与保留

```bash
# 先快照（SQLite 在线备份 API，带 integrity_check），再迁
python3 deploy/migrate_verification_versions.py \
    --db /srv/longyi-travel-agent-app/data/agent.db \
    --snapshot-dir /srv/backups/pre-migration-$(date -u +%Y%m%dT%H%M%SZ) \
    --strict
```

- 迁移只 `INSERT` 缺失的载荷哈希，**不改、不删** `verifications` 既有行；可重复运行。
- `--strict`：证据哈希或可用签名校验失败时先中止、不提交；不加 `--strict` 只计入失败清单继续。
  未知 `key_id` 单独计数（`unknown_key`），不与真正的签名错误混在一起。
- `--archive-json` 可导入导出文件/JSONL（`records` 包装、数组、单条都接受）；`--limit` 限量试跑；
  `--no-snapshot` 用于已经有快照的场景；`--json` 输出机器可读结果。
- **保留策略：没有删除路径。** 代码里没有任何清理 `verification_versions` 的逻辑，且
  `DELETE`/`UPDATE` 触发器会直接 `RAISE(ABORT)`。想清理只能由 DBA 主动删触发器改表，属于破坏契约的操作。
- 对外口径与 `onboarding.md` 一致：删除请求可以移除**目录元数据**，但已经签发的审计记录保持不可变。

## 7. 自己核对一遍

```bash
sqlite3 /srv/longyi-travel-agent-app/data/agent.db \
  "SELECT COUNT(*) AS latest_rows, COUNT(DISTINCT id) AS subjects FROM verifications;
   SELECT COUNT(*) AS versions, COUNT(DISTINCT subject_id) AS version_subjects FROM verification_versions;
   SELECT subject_id, version_no, version_id, checked_at FROM verification_versions
    ORDER BY subject_id, version_no DESC LIMIT 5;"
```

```bash
# 旧引用仍然可验签：拿一个版本 id 和一个别名各取一次
curl -s https://longyiagent.online/api/verifications/<version_id>.json | head -c 200
curl -s -o /dev/null -w '%{http_code}\n' https://longyiagent.online/v/<version_id>
curl -s https://longyiagent.online/v/<version_id> | grep -o 'noindex' # 应命中
curl -s https://longyiagent.online/v/<别名> | grep -c 'noindex'      # 应为 0
```

单元测试：`tests/test_credential_versions.py`（追加/幂等/触发器/迁移计数）。
