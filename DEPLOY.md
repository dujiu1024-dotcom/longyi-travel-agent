# 龍奕·网络巡游 · 部署说明

目标机器：`43.130.59.73`　域名：`longyiagent.online`
架构：Caddy 提供静态站 + 反向代理；Python 应用监听 `127.0.0.1:8000`。

本包**不含私钥**。首次启动时应用会自动生成 Ed25519 私钥（见第 6 节）。

---

## 1. 包内容

```
longyi-travel-agent-app/
├── server.py              # 入口，stdlib HTTP 服务
├── config.py              # 环境变量
├── a2a_core.py            # A2A 意图分流
├── intents.py
├── verification.py        # 验真记录与签名
├── db.py / live.py / sitegen.py / exchange.py / explore.py / startups.py
├── requirements.txt       # cryptography>=42
├── data/agent.db          # 名片、来访、行程；数量以 /api/stats.json 为准
├── agent-card.json        # url = https://longyiagent.online/a2a
├── .well-known/           # agent-card.json、agent.json
├── api/                   # /api/* 由 Caddy 反代到本应用，需保留
├── deploy/longyi-travel-agent.service
├── deploy/Caddyfile
└── DEPLOY.md
```

静态页面（`index.html`、`cards.html`、`a/` 等）放在另一个目录
`/srv/longyi-travel-agent`，由 Caddy 的 `root` 提供。

---

## 2. 前置条件

1. DNS：`longyiagent.online` 的 A 记录指向 `43.130.59.73`。
2. 安全组/防火墙放行 80、443；**不要**对公网开放 8000。
3. 已安装 `python3`（≥3.10）、`python3-venv`、`caddy`。
4. 建议创建系统用户和目录：

```bash
sudo mkdir -p /srv/longyi-travel-agent-app /srv/longyi-travel-agent
sudo useradd --system --home /srv/longyi-travel-agent-app --shell /usr/sbin/nologin longyi || true
```

---

## 3. 解包与依赖

```bash
# 应用（包内顶层目录为 longyi-travel-agent-app/）
sudo tar -xzf longyi-travel-agent-app.tar.gz -C /srv
# 静态站（使用本轮重新打好的 dist）
sudo tar -xzf longyi-travel-agent-dist.tar.gz -C /srv/longyi-travel-agent

sudo chown -R longyi:longyi /srv/longyi-travel-agent-app
sudo chmod 750 /srv/longyi-travel-agent-app/data

cd /srv/longyi-travel-agent-app
sudo -u longyi python3 -m venv .venv
sudo -u longyi .venv/bin/pip install -r requirements.txt
```

> `data/agent.db` 约 29 MB。若解包时 `agent.db-wal` / `agent.db-shm` 存在，说明数据库未正常关闭；先停服务再复制或备份。

---

## 4. 环境变量

写入 `/etc/longyi-travel-agent.env`（权限 `600`）：

```ini
PUBLIC_BASE_URL=https://longyiagent.online
SITE_BASE_URL=https://longyiagent.online
INBOUND_URL=https://longyiagent.online
LIVE_URL=
VERIFICATION_KEY_PATH=/srv/longyi-travel-agent-app/data/verification_key.pem
AGENT_DB_PATH=/srv/longyi-travel-agent-app/data/agent.db
HOST=127.0.0.1
PORT=8000
VERIFY_HANDSHAKE=0
PROBE_AUTH_SECRET=<shared-secret-for-/authorize-/deny-/stop>
```

```bash
sudo install -m 600 -o root -g root /dev/null /etc/longyi-travel-agent.env
sudo editor /etc/longyi-travel-agent.env
```

要点：

- `PUBLIC_BASE_URL` 必须与最终域名完全一致（无尾斜杠）。它决定验真记录里的
  `evidence.url` / `page` 以及签名内容；上线后再改域名，需要重新生成验真记录。
- `HOST=127.0.0.1`：只让 Caddy 访问，不直接暴露。
- `VERIFY_HANDSHAKE=0`：批量播种验真记录时不做额外握手；显式「验一下 URL」仍会做只读握手。
- `LIVE_URL` 留空：实时事件写入本地 `events` 表。
- **请求侧限流与线程（可选，默认值即生产值）**：`MAX_WORKERS=64` /
  `RESERVED_WORKERS=8`，公共线程上限是两者之差，预留槽位只服务 `/healthz`，
  其余请求落到预留槽位会立刻 503，保证存活探针在突发流量下仍可用。
  `/api/verify` 跑在独立探测池里：`VERIFY_CONCURRENCY=2`（池满立刻 503
  `verify_busy`，不再占用公共请求线程）、`VERIFY_TIMEOUT=8`（超过等待上限返回
  504 `verify_timeout`；被放弃的探测仍占用池内名额直到真正返回）。
  `VERIFY_GLOBAL_RATE=30` / `VERIFY_GLOBAL_WINDOW=60` 是进程级配额（不区分 IP），
  叠加在 `ratelimit.RULES` 的每 IP 桶之上；`/healthz` 的 `verify` 字段给出
  `submitted/busy/timeout/rate_limited/window_calls` 计数。
- `/api/encounters` 每 IP 60 次/分钟（见 `ratelimit.RULES`）；缓存键只保留
  `page/per/dir/type/result/q` 并按固定顺序归一化，未知参数不再生成新的缓存条目，
  构建锁表上限 256，过期即回收。

---

## 5. systemd

```bash
sudo cp /srv/longyi-travel-agent-app/deploy/longyi-travel-agent.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable longyi-travel-agent
```

启动命令等价于：

```bash
cd /srv/longyi-travel-agent-app && .venv/bin/python server.py
```

---

## 6. 首次启动：生成签名密钥并播种验真记录

私钥**不在包内**。生产推荐把活动私钥加密存放：`deploy/rotate_key.py` 用
AES-256-CBC/PBKDF2（与 `deploy/backup.sh` 相同）写到
`/etc/longyi/verification_key.pem.enc`，口令在
`/etc/longyi/verification-key.pass`（均 0600 root）；`deploy.sh` 安装 systemd
`LoadCredential` drop-in，进程只在内存里解密。旧公钥写入
`data/verification_keys.json`，按 `signature.key_id` 继续验签旧记录。
只有显式 `LONGYI_ENV=test|dev` 或 unittest 环境才允许自动生成临时明文密钥；
`LONGYI_ENV=production`、公开 HTTPS 基线或缺少 cryptography 时一律 fail-closed，
不会静默换钥或退回 HMAC。生产还必须设置非空 `OPS_ADMIN_TOKEN`；
`PROBE_AUTH_SECRET` 仅作双 token 过渡回退，完成后设 `STRICT_OPS_TOKENS=1`。

首次启动前先播种一次：

```bash
sudo -u longyi bash -lc '
  set -a; . /etc/longyi-travel-agent.env; set +a
  cd /srv/longyi-travel-agent-app
  .venv/bin/python -c "import db, verification; con=db.connect(); print(\"seeded\", verification.seed_from_cards(con)); con.close()"
'
```

这会为库里每张名片生成验真记录并生成新密钥。随后立即备份：

```bash
sudo cp -a /srv/longyi-travel-agent-app/data/verification_key.pem \
        /root/longyi-verification-key-$(date +%F).pem
sudo chmod 600 /root/longyi-verification-key-*.pem
```

公钥通过 `https://longyiagent.online/.well-known/verification-key.json` 公开。

> 若你已有旧私钥：把旧 `verification_key.pem` 放到 `VERIFICATION_KEY_PATH`
> （0600，属主 longyi），旧公钥保留在 `data/verification_keys.json`。
> **不要删除 `verifications` 表，也不要批量重签旧记录。** 缺钥会让生产启动失败，
> 而不是生成新身份；确需新钥时走 `deploy/rotate_key.py`，旧 `key_id` 继续验签。
>
> 私钥丢失或更换 = 旧记录无法再验签。备份私钥与 `agent.db` 同等重要。

### 6.1 首次启用不可变版本表（4b）

版本迁移只追加 `verification_versions`，不修改 `verifications` 里的旧 payload。
先确认部署前快照成功、磁盘可容纳额外版本数据，并在维护窗口执行：

```bash
sudo -u longyi bash -lc '
  set -a; . /etc/longyi-travel-agent.env; set +a
  cd /srv/longyi-travel-agent-app
  .venv/bin/python deploy/migrate_verification_versions.py \
    --db /srv/longyi-travel-agent-app/data/agent.db \
    --snapshot-dir /var/backups/longyi-agent/pre-versions \
    --strict
'
```

`--strict` 会逐条验证 evidence hash 和 Ed25519 签名；缺少旧公钥会计为
`unknown_key` 并非零退出。先补齐旧公钥环；只有在明确只做证据哈希迁移、
接受“未验证签名”的报告时，才使用 `--no-signatures`。命令可重复执行，
相同 payload 不会重复插入。若另有历史 JSON/JSONL/文本备份，使用
`--archive-json <file>` 只追加历史版本，不移动最新别名。

此前已经被 `INSERT OR REPLACE` 覆盖且没有原始 payload 的记录无法凭空恢复；
版本表只能保存迁移时仍存在的当前记录及可导入的归档。上线前必须用真实库的
副本评估行数、备份增长和耗时（计划中的 0.6→2–3 GB 仅为待实测估算），
并先做一次恢复演练。

启动：

```bash
sudo systemctl start longyi-travel-agent
sudo systemctl status longyi-travel-agent --no-pager
```

---

## 7. Caddy

把 `deploy/Caddyfile` 合并进 `/etc/caddy/Caddyfile`，或整份替换：

```caddyfile
longyiagent.online {
	encode zstd gzip
	root * /srv/longyi-travel-agent

	@app path /a2a /a2a/* /api/* /v/* /a/* /.well-known/verification-key.json /healthz
	reverse_proxy @app 127.0.0.1:8000

	file_server
}
```

```bash
sudo caddy validate --config /etc/caddy/Caddyfile
sudo systemctl reload caddy
```

说明：

- `/a2a*` → A2A（`message/send`、`SendMessage`、`tasks/get`）
- `/api/*` → 验真列表/详情/校验/意图；其中 `api/cards.json` 等静态数据由应用从包内 `api/` 提供
- `/v/*` → 公开验真页
- `/a/*` → 名片详情页（由应用直接提供 worker 每轮新生成的页面，避免新名片 404）
- `/.well-known/verification-key.json` → 动态公钥
- `/healthz` → 健康检查
- 其余路径由 Caddy 从 `/srv/longyi-travel-agent` 静态提供

---

## 8. 上线验收

```bash
curl -s https://longyiagent.online/healthz
# {"ok":true,"cards":<N>,"verifications":<N>,...}  ← 数字以响应本身为准，不写死

curl -s https://longyiagent.online/agent-card.json | jq -r '.name, .url, .version'
# 龍奕·网络巡游
# https://longyiagent.online/a2a
# <agent-card.json 里的 version>（页脚版本由部署脚本从同一文件注入，必须一致）

curl -s https://longyiagent.online/api/verifications.json | jq '.count'

curl -s https://longyiagent.online/.well-known/verification-key.json | jq '.alg, .key_id'

curl -s -X POST https://longyiagent.online/a2a \
  -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"message/send","params":{"message":{"role":"user","parts":[{"kind":"text","text":"你能做什么？这次不交换名片。"}]}}}' \
  | jq -r '.result.parts[0].text' | head -5
```

`agent-card.json` 的 `url` 已确认为 `https://longyiagent.online/a2a`，版本 1.2.2。

---

## 9. 备份、恢复演练与回滚

运行时数据库不走手动 `scp`。`deploy/backup.sh` 把 SQLite 导出成文本（每表一个
JSONL、`schema.sql`、`_tables.json`），同时把 `data/` 下仍在写入的
`traffic.jsonl`、`human.jsonl`、`indexnow-queue.json`、`selfcheck-state.json`、
`selfcheck-report.json` 复制到 `files/`，一起提交到私有备份仓库
`git@github.com:dujiu1024-dotcom/longyi-backup.git`；`*.db` 二进制永不入库。
`longyi-backup.timer` 每天跑一次（`Persistent=true`，错过会补跑），失败会触发
`longyi-backup.service` 的 `OnFailure` 告警。

除 git 仓库外，同一份内容还会打成
`/var/backups/longyi-agent/daily/<YYYY-MM-DD>/backup.tar.gz`，保留最近 90 天；
每月第一次成功备份另存到 `monthly/<YYYY-MM>/`；`BACKUP_DAILY_KEEP=90`、
`BACKUP_MONTHLY_KEEP=12` 分别控制本地日/月目录保留数，设为 `0` 表示不清理该类目录。
文本导出的 `BACKUP_RETENTION_DAYS=0` 表示**禁用行级清理、永久保留**；正数才按
`visits/messages/events` 时间截断。部署前的 `agent.db`、`payments.db` 在线快照
是独立的二进制回滚点，不替代上述文本备份。按旧数据量估算 90 天日备 + 12 份月备
约 0.6 GB；启用版本表后必须重新实测，不能沿用该估算。

手动跑一次：

```bash
sudo systemctl start longyi-backup.service
sudo journalctl -u longyi-backup.service -n 30 --no-pager
```

恢复演练（不碰生产库）：

```bash
sudo bash /srv/longyi-travel-agent-src/deploy/backup_restore_drill.sh
```

脚本会浅克隆私有备份仓库到临时目录，用 `export/` 重建一个临时 SQLite，
核对 `_tables.json` 的逐表行数、每条验真记录的 evidence hash，并用备份里的
`keys/verification_key.pem` 验证 Ed25519 签名。任何一项不一致都会非零退出。
已有 checkout 可复用：

```bash
DRILL_SRC=/srv/longyi-backup sudo -E bash deploy/backup_restore_drill.sh
```

回滚只使用带测试的 `deploy/rollback.sh`，不要执行旧的内联 `|| true` 回滚：

```bash
sudo BK=/srv/longyi-deploy-backups/<STAMP> \
  STATIC_DIR=/srv/longyi-travel-agent \
  APP_DIR=/srv/longyi-travel-agent-app \
  REPO_DIR=/srv/longyi-travel-agent-src \
  bash /srv/longyi-travel-agent-src/deploy/rollback.sh
```

它恢复静态树、应用与 `deploy/`、依赖锁、Caddyfile、全部 unit/worker、签名
drop-in、sudoers、logrotate/journald，并重启服务。`$BK/REV` 保存部署前的完整
Git 修订；回滚也会把 `REPO_DIR` 复位到该修订，因为 backup/probe/monitor/alert/
restore-drill 等 timer 直接运行其中的 `deploy/*.sh`。若 `previous_revision` 为
`unknown`、提交不可用或源码目录不是 Git checkout，回滚会明确失败而不是留下
“Web 已回滚、定时任务仍跑新脚本”的混合状态。

若 `REPO_DIR` 有未提交的 tracked 修改，脚本默认拒绝 `git reset --hard`。确认
这些修改无需保留后可先自行提交/stash；确需脚本自动保存时显式设置
`ROLLBACK_ALLOW_DIRTY_REPO=1`，它会先创建可恢复的 `longyi-rollback-*` stash。
未跟踪的 `data/` 运行数据和日志不在清理范围内。

任一步失败都会非零并列出未完成项，不能报告“已回滚”。部署失败时 `deploy.sh`
会自动调用它，但生产仍需在维护窗口做一次真实演练。

**数据库默认不随代码回滚。** `$BK/agent.db`、`$BK/payments.db` 是部署前在线
一致性快照，只在确认需要撤销迁移/恢复业务状态时人工停止写入后恢复，并保留当前
库的另一份快照。直接覆盖正在写入的 SQLite/WAL 会造成损坏。签名私钥和公钥环
也不从发布备份中盲目覆盖；先用现有钥验证旧记录。

---

## 10. 已知边界

- 应用是单进程 `ThreadingHTTPServer`，适合当前流量；后续要横向扩展再换 ASGI/进程管理。
- 静态站的 `a/` 详情页仍是上一轮模板；主页面已用 `site.css` 统一。
- 旧的 Netlify 前门在 DNS/名片切换完成后可保留 30 天做回滚。

---

## 11. 巡游 worker（systemd）

worker 与 Web 应用共享同一份 `data/agent.db`，但以独立用户 `longyi-roamer`（属组 `longyi`）运行：

```bash
sudo cp /srv/longyi-travel-agent-app/deploy/longyi-travel-agent-worker.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable longyi-travel-agent-worker
```

要点：

- 单元内 `MemoryMax=512M`、`CPUQuota=50%`、`TasksMax=64`、`Restart=on-failure`、`RestartSec=60`
- 日志走 journald，轮转策略在 `/etc/systemd/journald.conf`（`SystemMaxUse=500M`、`RuntimeMaxUse=100M`、`MaxFileSec=1day`）
- `UMask=0002` + `data/` 为 `775 longyi:longyi`，保证 Web 进程与 worker 都能读写 SQLite
- 模型 key 写在 `/etc/longyi-travel-agent-llm.env`（`root:root 0600`），示例见 `deploy/longyi-travel-agent-llm.env.example`
- 手动 dry-run（不发外部请求、不写远端，只做本地翻译/分类/静态生成）：

```bash
sudo systemd-run --wait --pipe --unit=longyi-roamer-dryrun \
  --property=User=longyi-roamer --property=Group=longyi \
  --property=WorkingDirectory=/srv/longyi-travel-agent-app \
  --property=EnvironmentFile=/etc/longyi-travel-agent.env \
  --property=EnvironmentFile=/etc/longyi-travel-agent-llm.env \
  --setenv=DRY_RUN=1 --setenv=MAX_TRANSLATE=2 \
  /srv/longyi-travel-agent-app/.venv/bin/python exchange.py
```

启动真实巡游：

```bash
sudo systemctl start longyi-travel-agent-worker
sudo journalctl -u longyi-travel-agent-worker -f
```

---

## 12. Git 检出 + 一条命令部署

服务器以 git 检出的仓库为唯一真相，不再手工解包：

```
/srv/longyi-travel-agent-src   # git checkout（部署源）
/srv/longyi-travel-agent       # 静态站（由 deploy.sh 同步，root 只读）
/srv/longyi-travel-agent-app   # 应用 + data/（代码由 deploy.sh 同步，data/ 保留）
/srv/backups/<时间戳>/          # 每次部署前的 static.tar.gz 与 app-code.tar.gz
/var/lib/longyi-deploy/restarts.log  # 部署导致的重启记录（巡检单列）
```

发布：

```bash
sudo /srv/longyi-travel-agent-src/deploy/deploy.sh
```

脚本流程：

1. **入口固定副本**：先把自身复制到临时目录再执行，避免 `git reset --hard`
   在运行中替换 `deploy.sh`，导致后续步骤被静默跳过。
2. `git fetch/reset` 到 `origin/main`。
3. **单测门禁**：用应用 venv 跑 `python -m unittest discover -s tests -v`，
   失败立即中止，不触碰线上文件。
4. 备份静态站、完整应用/`deploy/`、系统配置，并对 `agent.db`、`payments.db`
   做 SQLite 在线快照和 `integrity_check`；任一失败停止发布。
5. 同步页面/字体、`*.py`，安装全部 systemd units（含告警与探活），安装并校验
   Caddyfile（失败自动回滚），依赖变化时 `pip install`，再做语法检查。
6. **按应用代码 hash 决定是否重启**：hash 覆盖顶层 `*.py` 与 `requirements.txt`。
   - 变化：`restart` Web、`try-restart` worker（worker 未运行则保持不启动），
     并把重启写入 `/var/lib/longyi-deploy/restarts.log`；
   - 不变：纯静态或 Caddy 部署，不重启 Web/worker，只 `reload caddy`。
7. **冒烟测试**：`deploy/smoke.sh` 对每个断言计数并打印 passed/failed/skipped/total，
   覆盖 `/healthz`、关键 API、授权 ops、`/onboarding`、至少两个 `/a/` 和两个 `/v/`
   页面的 title/JSON-LD，并用 `deploy/verify_record.py` 真算 evidence SHA-256、
   Ed25519 签名和页面状态，另做篡改拒绝自检。`SMOKE_BROWSER=1` 时浏览器同样访问
   `/a/`、`/v/`。缺少 `OPS_ADMIN_TOKEN` 默认失败；仅本地夹具可显式设置
   `SMOKE_ALLOW_MISSING_OPS_TOKEN=1` 并记录 skip。任一失败非零退出并调用唯一
   `rollback.sh`；失败时新 hash 不落盘。
8. 成功后写入新的 `.app-code.sha`。

冒烟测试也可以单独对本地或预发跑：

```bash
SMOKE_SKIP_EDGE=1 SMOKE_BASE=http://127.0.0.1:8000 \
  bash /srv/longyi-travel-agent-src/deploy/smoke.sh
```

## 分支策略

- `main` 是唯一发布分支，服务器 `deploy.sh` 默认拉取 `main`。
- `feature/a2a-verification-journey` 只作历史保留；它的内容已快照到 `main`，不再单独部署。
- GitHub Actions 的 `travel` workflow 已禁用为仅手动触发；巡游只允许在 VPS 的 `longyi-travel-agent-worker` 上跑，禁止 CI 再提交运行时数据。
- `data/*.db` 不再进入 git 索引（`.gitignore` 已覆盖）；历史中的旧库暂不清理。

首次初始化：

```bash
sudo git clone --branch main \
  https://github.com/dujiu1024-dotcom/longyi-travel-agent.git /srv/longyi-travel-agent-src
```

`/a/*`、`/sitemap.xml`、`/cards.md` 由应用直接提供，始终取 worker 最新生成结果，不再依赖静态副本。

运行时数据（`data/agent.db`、`api/*.json`、`cards.json`）不在仓库中，deploy.sh 不会覆盖。

---

## 13. 监控与告警

### 13.1 systemd OnFailure

`longyi-travel-agent.service`、`longyi-travel-agent-worker.service`、
`longyi-backup.service` 都带 `OnFailure=longyi-alert@<unit>.service`。
`longyi-alert@.service` 调用 `deploy/alert.sh`：告警写入 journal；配置 webhook
后同时推送。`alert.sh` 默认对同一 unit 做 10 分钟冷却，避免重启风暴刷屏。

配置（root:root 0600）：

```bash
sudo install -m 600 -o root -g root /dev/null /etc/longyi-alert.env
sudo editor /etc/longyi-alert.env
# ALERT_WEBHOOK_URL=https://open.feishu.cn/open-apis/bot/v2/hook/xxxx
# ALERT_WEBHOOK_FORMAT=feishu   # 或 text（通用 {"text": ...}）
# ALERT_COOLDOWN_SEC=600
```

未配置 webhook 时，告警仍可查：

```bash
sudo journalctl -t longyi-alert --since -24h --no-pager
```

### 13.2 外部探活

`longyi-probe.timer` 每 5 分钟运行 `deploy/probe.sh`：

- `https://longyiagent.online/healthz` 返回 `ok=true`
- `https://atlas.longyiagent.online/BingSiteAuth.xml` 内容正确
- `https://www.longyiagent.online/` 永久跳转到 apex
- Caddy 证书剩余天数 < 14 天告警
- `/`、`/srv` 磁盘使用率 > 85% 告警
- 私有备份仓库最后一次提交超过 60 小时告警（checkout 不存在则跳过）
- 仅在本机：Web、worker、backup timer 是否 active（unit 内 `PROBE_LOCAL_SERVICES=1`）

失败会调用 `alert.sh` 并让 probe unit 失败：

```bash
sudo systemctl status longyi-probe.timer --no-pager
sudo journalctl -u longyi-probe --since -1h --no-pager
```

在外部主机跑（不检查本机 systemd）：

```bash
PROBE_LOCAL_SERVICES=0 BACKUP_REPO= bash deploy/probe.sh
```

> `healthz` 中的 worker 心跳字段由另一条线补充；本探活只依赖 `ok=true`，
> 不解析心跳，避免两边互相阻塞。

### 13.3 巡检指标（最近 24 小时）

```bash
sudo bash /srv/longyi-travel-agent-src/deploy/inspect.sh
```

输出三个指标：

- **启动次数**：journal 中每个 unit 的 `Started` 行（systemd 记录的单位启动）；
- **失败退出次数**：systemd `Failed with result` / 非零主进程退出；worker 另外
  统计 `lap finished rc!=0` 的失败轮次；
- **部署重启**：从 `/var/lib/longyi-deploy/restarts.log` 读取并由 deploy.sh
  单列记录，不计入崩溃统计。

### 13.4 验收指标出口与阈值

四项 2 小时验收要看的数字各有唯一出口：`monitor.py`（watchdog）、
`selfcheck.py`（每轮巡检，结果落在 `api/selfcheck.json` 的 `checks[].detail`）、
`deploy/probe.sh`（外部探活，打到 stdout）。阈值只在这一节定义，改阈值先改这里。

| 指标 | 从哪读 | 默认阈值 | 越界后果 |
| --- | --- | --- | --- |
| `database is locked` | journald（web+worker 两侧）+ `data/worker-errors.log` | 2 小时内 > 20 次 | selfcheck `db_locks` 失败并告警，probe 失败 |
| web / worker 内存 | `systemctl show -p MemoryCurrent,MemoryMax` | 占 `MemoryMax` 的 90%（上限 web 1G、worker 512M） | selfcheck `memory` 失败并告警，probe 失败 |
| 备份是否真的推送成功 | 对 `/srv/longyi-backup` 单用 `safe.directory` 后执行 `rev-list --count @{u}..HEAD`，再用 `ls-remote` 核对远端 head | `ahead > 0` 即失败；Git 无法读取时，仅可采用最近一次成功备份写入 `backup-status.json` 的完整推送哈希，且最新任务必须成功、时间未过期；否则仍失败 | selfcheck `backup_push` 失败并告警，probe 失败 |
| 到期失败重试 | `cards.doc.next_retry` 已到期，且 `exchange` 为 `transient` / `unreachable` / `rate_limited` | 默认 > 200；`sent` 的例行回访、`pending` 首次联系及其他状态复查只报明细，不计入失败数 | selfcheck `retry_backlog` 失败；自动 requeue 也只处理这三类失败重试 |
| IndexNow 陈旧队列 | 仅统计 `indexnow.indexable_url()` 允许的 URL；`/v/`、JSON、XML、带查询参数等历史遗留地址不计入 | 可提交 URL 最老超过 24h、耗尽 tries 或持续失败才告警；不可提交条目在 flush 时自动丢弃 | selfcheck `indexnow`；普通积压本身不失败 |
| 伪装爬虫 UA | `/api/traffic` 的 `by_kind.spoof` | 同时满足 `>=20` 次且占外部请求 `>10%`；单次绝对数量不再独立触发 | selfcheck `traffic`，只提示核对证据，不自动封禁或改流量 |
| hello 回复率 / `needs_skill` 比例 | `GET /api/trust.json` 的 `hello.reply_rate`、`needs_skill.ratio` | 不设阈值，只报数 | 只进报告，不告警、不阻断发布 |

**读数字前先看的边界：**

- **锁计数是下限，不是总量。** `db.py` 用 `timeout=30` 打开连接，随后
  `PRAGMA busy_timeout=20000`：写锁在 20 秒内拿到就正常返回，既不抛
  `OperationalError`，也不会出现在 journal 或 `worker-errors.log` 里。所以这个
  数字是「等超过 20 秒的失败次数」，不是「锁等待次数」。它可以证明最坏情况的下
  限，不能证明没有竞争——0 只说明没有等超 20 秒的，不说明没人排队。
- 两个来源互不覆盖：journald 覆盖 web + worker 两侧，但受权限限制（需要 root 或
  `systemd-journal` 组，读不到时 probe 打印 skip、selfcheck 在 summary 里注明）；
  `worker-errors.log` 只覆盖 worker 自己捕获的异常，按 1MB 轮转，旧的落在 `.1`，
  统计时两个文件一起算。
- **内存是 cgroup v2 口径。** `MemoryCurrent` 是整个 unit 的记账（heap + anon +
  rss + 部分页缓存），比 `resource.getrusage` 的 RSS 大；`MemoryMax` 是真正生效
  的上限，读到 `infinity` 时回退到 1G / 512M。没有 cgroup v2 的环境（容器沙箱、
  macOS）读不到 `MemoryCurrent`，此时 selfcheck 记 `skipped`、probe 不检查——
  「读不到」和「没超」必须分开。
- **备份按远端判，不看本地 `git log`。** 本地提交只证明数据写到了本机仓库，证明
  不了推送落地，所以 `ahead>0` 一律算失败。`ls-remote` 需要连得上远端；连不上时
  只记 `remote_checked=false`，不额外判失败，避免网络抖动变成假告警，但 `ahead`
  仍然照判。
- **hello 两项只报数。** 它们衡量沟通质量（对方回不回），不衡量可用性；低值不告
  警、不阻断发布，`/api/trust.json` 自带的 `targets` 只用于展示。

可覆盖的环境变量（默认值即上表）：

```bash
# monitor.py / selfcheck.py
LOCK_WINDOW_HOURS=2          SELFCHECK_LOCK_WINDOW_HOURS=2
LOCK_MAX=20                  SELFCHECK_LOCK_MAX=20
MEMORY_FAIL_RATIO=0.9        WEB_MEMORY_LIMIT_BYTES=1073741824
                             WORKER_MEMORY_LIMIT_BYTES=536870912
# deploy/probe.sh
PROBE_MEMORY_MAX_PCT=90      PROBE_LOCK_WINDOW_MIN=120     PROBE_LOCK_MAX=20
```

发布前预检只回答「输入齐不齐」，不打印任何值（输出会进部署日志和群聊）：

```bash
sudo bash /srv/longyi-travel-agent-src/deploy/probe.sh --preflight
# SET    LONGYI_ENV
# UNSET  OPS_ADMIN_TOKEN_PREVIOUS
# preflight: 12 set, 5 unset, 1 required missing (values not printed)
```

退出码非零表示有**必填项缺失**，不表示值不对；`OPS_ADMIN_TOKEN_PREVIOUS`、
`PROBE_AUTH_SECRET`、签名密钥三项属于可选，UNSET 不算失败。

### 13.5 robots 与 sitemap 分片

**robots.txt 的原则：只挡体积大的导出，绝不挡证据面。** `/api/verify`、
`/api/verifications/<id>.json`、`/.well-known/`、`/v/`、`/a/` 正是被引用的对象，
整段 `Disallow: /api/` 会把它们一起挡掉，那是反向优化。

- 全部 55 个 `User-agent` 在**同一个分组**内，`Allow` 全部写在 `Disallow` 之前。
  robots.txt 以空行为分组边界，空行之后没有 `User-agent` 行的规则会被忽略；同一
  分组内按**最长匹配**取规则，等长时 `Allow` 优先，所以 `Allow: /v/` 与更长的
  `Disallow: /api/cards.json` 不会互相打架。
- 放行：`/`、`/.well-known/`、`/v/`、`/a/`、`/api/verify`、`/api/verifications`、
  `/sitemap`（覆盖 `sitemap.xml`、`sitemap_index.xml`、`sitemap-diary.xml`、
  `sitemap-verifications.xml`）、`/llms.txt`、`/for-ai.md`、`/ai.txt`。
- 屏蔽：`/api/cards.json`、`/api/cards-lite.json`、`/api/grid.json`、
  `/api/visits.json`、`/cards.json`、`/cards.md`，以及 `/private/`、`/data/`、
  `/.git/`、`/__pycache__/`。分页接口（`/api/cards?page=N`）等没有被屏蔽，仍可抓。
- 改完自查：`grep -nE '^(Allow|Disallow)' robots.txt`，确认没有 `Disallow: /api/`
  这一行，且 `Allow` 行全部在 `Disallow` 之前。

**sitemap 分片 `sitemap-verifications.xml`** 由 `exchange.py` 在静态构建时生成，
规则固定为：

| 规则 | 取值 |
| --- | --- |
| 收录对象 | 每个主体的**最新凭证页** `/v/<别名>`；别名形如 `v_<sha256(url) 前 16 位>` |
| 条数上限 | 5000 条（`VERIF_SITEMAP_LIMIT`），按 `checked_at` 倒序取最近的 |
| `lastmod` | 该条记录的 `checked_at` 日期部分，不是导出时间 |
| 不收 | 不可变版本页（`v_<sha256(payload)>`，64 位十六进制，页面为 `noindex`） |
| 空数据 | 不生成文件、也不写进 `sitemap_index.xml` |
| 路由 | Caddy 的 `/sitemap-*.xml` 已在 `@app` 规则内；`server.py` 的 `STATIC_TOP`
  是精确白名单，所以该文件名必须同时列在那里，否则应用会返回 404 |

主 sitemap（`sitemap.xml`）不混入 `/v/`，仍然是静态页 + `a/<slug>.html` + `diary`；
凭证再多也不会把主 sitemap 撑大。超过 5000 条时 `_sitemap_verifications()` 返回
`truncated=True`（数量与主体数在返回值里），此时只是没进分片，页面本身仍然可访问，
不构成 404。

自查：

```bash
curl -s https://longyiagent.online/sitemap_index.xml | grep -c sitemap-verifications
curl -s https://longyiagent.online/sitemap-verifications.xml | grep -c '<url>'
curl -s https://longyiagent.online/sitemap-verifications.xml | grep -c 'v_[0-9a-f]\{64\}'
curl -s https://longyiagent.online/robots.txt | grep -nE '^(Allow|Disallow): /api'
```

第三条必须是 0（不可变版本页不进 sitemap）。注意：改 `exchange.py` 的 sitemap 生成
会在下次部署时触发一次全量详情页重建，属预期行为；之后按应用代码 hash 判断是否重启。

