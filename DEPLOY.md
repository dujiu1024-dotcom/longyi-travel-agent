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

	@app path /a2a /a2a/* /api/* /v/* /.well-known/verification-key.json /healthz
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
