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

私钥**不在包内**，由应用自动生成到 `VERIFICATION_KEY_PATH`（默认
`data/verification_key.pem`，权限 0600）。首次启动前先播种一次：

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

## 9. 备份与回滚

备份（建议每日）：

```bash
sudo systemctl stop longyi-travel-agent
sudo cp -a /srv/longyi-travel-agent-app/data/agent.db /root/backup/agent-$(date +%F).db
sudo cp -a /srv/longyi-travel-agent-app/data/verification_key.pem /root/backup/
sudo systemctl start longyi-travel-agent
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

发布：

```bash
sudo /srv/longyi-travel-agent-src/deploy/deploy.sh
```

脚本流程：`git fetch/reset` → 备份静态站、应用代码和 Caddyfile → 同步页面/字体 → 同步 `*.py` → 安装 Web 与 worker 两份 unit → 安装并校验 Caddyfile（失败自动回滚）→ 依赖变更时 `pip install` → 语法检查 → `restart` Web、`reload` Caddy、`try-restart` worker → `/healthz` 健康检查。

`/a/*`、`/sitemap.xml`、`/cards.md` 由应用直接提供，始终取 worker 最新生成结果，不再依赖静态副本。

运行时数据（`data/agent.db`、`api/*.json`、`cards.json`）不在仓库中，deploy.sh 不会覆盖。

