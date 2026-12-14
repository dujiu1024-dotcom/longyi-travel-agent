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
├── data/agent.db          # 1,632 张名片、25 条来访、101 圈行程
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
只在本地开发时才回退到自动生成明文 `VERIFICATION_KEY_PATH`。

首次启动前先播种一次：

```bash
sudo -u longyi bash -lc '
  set -a; . /etc/longyi-travel-agent.env; set +a
  cd /srv/longyi-travel-agent-app
  .venv/bin/python -c "import db, verification; con=db.connect(); print(\"seeded\", verification.seed_from_cards(con)); con.close()"
'
```

这会为 1,632 张名片生成验真记录并生成新密钥。随后立即备份：

```bash
sudo cp -a /srv/longyi-travel-agent-app/data/verification_key.pem \
        /root/longyi-verification-key-$(date +%F).pem
sudo chmod 600 /root/longyi-verification-key-*.pem
```

公钥通过 `https://longyiagent.online/.well-known/verification-key.json` 公开。

> 若你已有旧私钥并希望延续旧签名：把旧 `verification_key.pem` 放到
> `VERIFICATION_KEY_PATH`（0600，属主 longyi），并确保 `data/agent.db` 中
> 的 `verifications` 记录是同一把钥匙签的；否则删除 `verifications` 表记录后重新播种。
>
> 私钥丢失或更换 = 旧记录无法再验签。备份私钥与 `agent.db` 同等重要。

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
# {"ok":true,"cards":1632,"verifications":1632,...}

curl -s https://longyiagent.online/agent-card.json | jq -r '.name, .url, .version'
# 龍奕·网络巡游
# https://longyiagent.online/a2a
# 1.2.2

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
每月第一次成功备份另存到 `monthly/<YYYY-MM>/`，保留最近 12 个月。按当前
数据量，90 天日备 + 12 份月备约 0.6 GB。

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

回滚：

1. `sudo systemctl stop longyi-travel-agent`
2. 恢复上一版应用目录与 `data/agent.db`、`verification_key.pem`
3. `sudo systemctl start longyi-travel-agent`
4. 需要时把 Caddy `root` 指回上一版静态目录，`systemctl reload caddy`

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
4. 备份静态站、应用代码和 Caddyfile。
5. 同步页面/字体、`*.py`，安装全部 systemd units（含告警与探活），安装并校验
   Caddyfile（失败自动回滚），依赖变化时 `pip install`，再做语法检查。
6. **按应用代码 hash 决定是否重启**：hash 覆盖顶层 `*.py` 与 `requirements.txt`。
   - 变化：`restart` Web、`try-restart` worker（worker 未运行则保持不启动），
     并把重启写入 `/var/lib/longyi-deploy/restarts.log`；
   - 不变：纯静态或 Caddy 部署，不重启 Web/worker，只 `reload caddy`。
7. **冒烟测试**：`deploy/smoke.sh` 断言 `/healthz`、`/api/verifications.json`、
   `/api/trust.json`、`/api/intel.json`、`/.well-known/verification-key.json`、
   `agent-card.json`、`/a2a`、一个 `/a/` 详情页、atlas 的
   `/BingSiteAuth.xml`、atlas 可达、www 永久跳转。任一失败非零退出；失败时
   新 hash 不落盘，下次部署会重试重启。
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
- 私有备份仓库 **已推送** 的最新提交超过 60 小时告警（只比 `origin/<branch>`，
  本地有提交没推上去也会告警；checkout 不存在则跳过）
- 仅在本机：Web、worker、backup timer 是否 active（unit 内 `PROBE_LOCAL_SERVICES=1`）
- 仅在本机：Web、worker 的 cgroup `MemoryCurrent` 占 `MemoryMax` 超过 96% 告警
  （`PROBE_MEM_MAX_PCT`，自检里 90% 只是 warn）
- 仅在本机：journal 最近 24 小时内 `database is locked` 超过 10 次告警
- 每次运行打印一行 `trust ...`：hello 回应率、`needs_skill` 占比、验真覆盖率，
  取自 `/api/trust.json`（见 13.4）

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

### 13.4 阶段零新增指标：从哪读、阈值、边界

| 指标 | 读哪里 | 阈值（默认，可用环境变量改） | 本机才可读 |
| --- | --- | --- | --- |
| `database is locked` 次数 | worker：`data/worker-errors.log`（及 `.1`），selfcheck 检查 `db_locked`；web+worker：`journalctl -u longyi-travel-agent -u longyi-travel-agent-worker \| grep -c 'database \(table \)\?is locked'`，probe 每 5 分钟一次 | `DB_LOCKED_MAX_24H=10` 次 / 24h；probe 用 `PROBE_LOCK_MAX=10`、`PROBE_LOCK_WINDOW_H=24` | 是 |
| web / worker 内存 | `systemctl show -p MemoryCurrent,MemoryMax,MemoryHigh,MainPID <unit>`（selfcheck `memory` 检查，另读 `/proc/<MainPID>/status` 的 VmRSS）；probe 只读 `MemoryCurrent/MemoryMax` | `MEM_WARN_PCT=90`、`MEM_FAIL_PCT=96`（占 `MemoryMax`）：web 1G 即约 922M warn / 983M fail，worker 512M 即 461M / 492M；probe 只在 ≥96% 时告警（`PROBE_MEM_MAX_PCT=96`）。web 稳态约 850MiB（≈87%），warn 不要低于 90；worker 在 `MemoryHigh=384M` 就被节流，要更早发现爬升需单独调阈值。无 `MemoryMax` 时用 `MEM_RSS_WARN_MB=900` | 是 |
| 备份成功推送时间 | `git -C /srv/longyi-backup log -1 --format=%ct origin/main`，并用 `git rev-list --count origin/main..HEAD` 判断是否领先；selfcheck `backup_push`、probe 第 6 段 | `BACKUP_MAX_AGE_HOURS=48`（selfcheck）/ `PROBE_BACKUP_MAX_AGE_HOURS=60`（probe）；`ahead>0` 一律算失败 | 需 checkout |
| hello 回应率 / `needs_skill` 占比 | `GET /api/trust.json`：`hello.reply_rate`（`hello.ok / hello.sent`，7 天窗口）、`hello.sent`、`hello.ok`、`needs_skill.ratio`（`needs_skill.count / needs_skill.attempts`）、`coverage.ratio`、`coverage.recorded_ratio`、`updated`。probe 每次把数字写进 journal；也可直接 `curl -s …/api/trust.json \| jq '.hello, .needs_skill, .coverage'` | 目标值见 `trust.py` 的 `TARGETS`：reply ≥ 0.50、needs_skill ≤ 0.10、coverage ≥ 0.40；probe 默认只报数不告警，需要门禁时设 `PROBE_TRUST_MIN_REPLY=0.5` | 否（HTTP） |
| 发布预检：密钥是否配置 | `sudo bash deploy/probe.sh --preflight`：先读 `/etc/longyi-travel-agent.env`（systemd 交给应用的同一份），读不到再看进程环境；selfcheck 检查 `secrets` 读自身环境 | `PROBE_AUTH_SECRET` 必须 SET（否则 `/authorize`、`/deny`、`/stop` 会退化为签名派生密钥）；`OPS_ADMIN_TOKEN` 未设时 `/api/actions` 回退用 `PROBE_AUTH_SECRET`。只输出 SET/UNSET，不打印值、长度或前缀 | 是（读 0600 env 文件） |

四个新检查已并入 `selfcheck.py` 的 `CHECK_ORDER`，会出现在
`data/selfcheck-report.json`、`/api/selfcheck.html` 和告警文本里。
`db_locked` / `memory` / `backup_push` 为 high，`secrets` 为 medium；
`secrets` 只在 `PROBE_AUTH_SECRET` 未配置时判失败（此时 alert.sh 按 6 小时
冷却提醒一次，`OPS_ADMIN_TOKEN` 未设只写进摘要，因为 `/api/actions` 仍会回退）：

```bash
sudo systemctl start longyi-selfcheck.service
sudo journalctl -u longyi-selfcheck -n 40 --no-pager
# 只跑新增的四项
sudo -u longyi-roamer /srv/longyi-travel-agent-app/.venv/bin/python \
  /srv/longyi-travel-agent-app/selfcheck.py --check db_locked --check memory \
  --check backup_push --check secrets --no-browser
```

查看最近 24 小时的原始数字（不依赖 selfcheck 页面）：

```bash
# 推送时间与本地领先量
sudo git -C /srv/longyi-backup log -1 --format='pushed %ci' origin/main
sudo git -C /srv/longyi-backup rev-list --count origin/main..HEAD

# 内存（字节）
systemctl show -p MemoryCurrent,MemoryMax,MemoryHigh longyi-travel-agent longyi-travel-agent-worker

# 锁冲突（两个 unit）
sudo journalctl -u longyi-travel-agent -u longyi-travel-agent-worker \
  --since -24h --no-pager -o cat | grep -ic 'database \(table \)\?is locked'
```

边界（这些数字不是全量，读的时候要带上口径）：

- `database is locked`：`db.connect()` 设了 `busy_timeout=20000`，SQLite 在 C 层
  重试，20 秒内的等待不会抛错，也就不会进日志。现在统计到的是「超过 20 秒
  才失败」的那部分，是下限。要统计无声重试次数，需要在 `db.py` 的
  `connect()` 挂一个计数（该文件归后端 owner）。
- web 进程不写 `data/worker-errors.log`，所以 selfcheck 的 `db_locked` 只覆盖
  worker；web 侧由 probe 的 journal 扫描覆盖，两者相加才是全部可见事件。
- 内存读的是 cgroup v2；cgroup v1 或容器里探测不到时 probe 打印 `skip`，
  selfcheck 标为「跳过」，不当作故障。
- 备份推送用本地已知的 `origin/<branch>` 引用比较：`backup.sh` 成功 push 时
  会更新它，因此 push 失败必然体现为 `ahead>0`；但它不会自己联网 fetch，
  远端被外部改动不会在这里暴露（恢复演练会单独核对内容）。
- hello 回应率来自 `/api/trust.json` 的 7 天窗口，`needs_skill` 比例的分母是
  真正尝试过的名片数（`attempts`），不是全部名片，读数和页面口径要一致。


