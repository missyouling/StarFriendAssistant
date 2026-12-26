# 网络加速方案（东京中转 + 大阪源站）

> 状态：已上线。FRP 隧道与 Web 控制台两条链路均经阿里云东京 CDT（`8.211.128.11`）中转至 Oracle 大阪（`129.225.138.42`）。
> 本文不含任何密钥；涉及 token / 密文的位置仅说明文件名与获取方式。

## 1. 总体架构与流量拓扑

- **手机端**：鸿蒙星空 App 内嵌 `frpc`，按控制台下发的 `SFA_FRP_SERVER:SFA_FRP_SERVER_PORT` 建立隧道。
- **浏览器**：访问 `https://sky.mozuiapp.com`，DNS A 记录（Cloudflare 灰云，仅解析）指向 `8.211.128.11`。
- **东京中转**（阿里云 CDT 东京）：`realm v2.9.6` 做纯 L4 TCP 透明转发，只看四层、不解 TLS、不缓冲。
- **大阪源站**（Oracle 大阪）：`frps:10001` 承接隧道；`Caddy:80/443` 终结 HTTPS 并反代到 `127.0.0.1:8100`（`sfa-web`）。
- **热备**：大阪现有 `cloudflared` 隧道（`origin http://localhost:8100`）保持运行，作为零停机回退路径。

```mermaid
flowchart LR
    subgraph Client["客户端"]
        PHONE["鸿蒙 App · frpc"]
        BROWSER["浏览器"]
    end

    subgraph Tokyo["阿里云东京 CDT · 8.211.128.11"]
        R10001["realm :10001"]
        R80["realm :80"]
        R443["realm :443"]
    end

    subgraph Osaka["Oracle 大阪 · 129.225.138.42"]
        FRPS["frps :10001<br/>端口池 10002-10501"]
        CADDY["Caddy :80 / :443<br/>Let's Encrypt 自动证书"]
        WEB["sfa-web 127.0.0.1:8100"]
        CFD["cloudflared<br/>（热备隧道）"]
    end

    CF["Cloudflare 边缘<br/>sky.mozuiapp.com"]

    PHONE -- "FRP 控制/数据 TLS" --> R10001 --> FRPS
    BROWSER -- "HTTPS" --> R443 -- "L4 透传 TLS" --> CADDY --> WEB
    BROWSER -. "HTTP 跳转" .-> R80 --> CADDY
    CADDY -- "HTTP->HTTPS 308 / ACME HTTP-01" --> CADDY
    CFD -. "热备回源 localhost:8100" .-> WEB
    CF -. "DNS 切回后兜底" .-> CFD
```

---

## 2. FRP 隧道加速方案

### 2.1 原理解析

- **问题**：大陆移动/三网晚高峰直连大阪波动大、丢包高，导致 `frpc` ↔ `frps` 的隧道抖动，表现为设备截图回传慢、任务断连。
- **中转思路**：手机先连离大陆更近、回程质量更稳的阿里云东京 BGP 节点（东京 CDT），再由东京机内网级质量直连大阪。
  - 东京 → 大阪实测：`ping -c 5 129.225.138.42` → **0% 丢包，rtt min/avg/max = 10.883 / 10.920 / 10.981 ms**。
- **realm 选型**：单二进制、无状态、`zero_copy=true`（零拷贝转发）、`tcp_timeout=300`，整机新增占用约 **6.7 MB**，远小于 15 MB 预算，不引入 GOST / 面板类重组件。
- **拥塞控制**：东京与大阪两端均为 `net.ipv4.tcp_congestion_control=bbr`、`net.core.default_qdisc=fq`，保证长肥管道下的吞吐与低排队时延。

### 2.2 部署配置

**东京机 `/etc/realm/config.toml`**（三段转发，`10001` 为 FRP 主通道）：

```toml
[log]
level = "warn"
output = "stdout"

[network]
no_tcp = false
use_udp = false
zero_copy = true
tcp_timeout = 300
send_mptcp = false

[[endpoints]]
listen = "0.0.0.0:10001"
remote = "129.225.138.42:10001"

[[endpoints]]
listen = "0.0.0.0:80"
remote = "129.225.138.42:80"

[[endpoints]]
listen = "0.0.0.0:443"
remote = "129.225.138.42:443"
```

**systemd 单元 `/etc/systemd/system/realm-sfa.service`**：

```ini
[Unit]
Description=Realm TCP relay for SFA (Tokyo -> Osaka frps 10001)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
ExecStart=/usr/local/bin/realm -c /etc/realm/config.toml
Restart=always
RestartSec=3
LimitNOFILE=65535

[Install]
WantedBy=multi-user.target
```

**大阪下发地址**：`/opt/sfa-web/sfa_web/.env`（compose 工作目录 `/opt/sfa-web/sfa_web`）

```dotenv
SFA_FRP_SERVER=8.211.128.11
SFA_FRP_SERVER_PORT=10001
```

> 该键是唯一地址来源（`config.py::frp_server` 为单地址字符串，不支持多节点列表）。修改后执行 `cd /opt/sfa-web/sfa_web && docker compose up -d sfa-web` 使容器环境变量生效；`frps` 容器/进程无需重启。`frps` 端口池与其余项（`SFA_FRP_PORT_START/END` 等）保持不变，敏感项不入文档。

### 2.3 实测收益

- 切到东京中转后，任务单张截图回传耗时稳定在 **0.8–1.0 s**（此前直连大阪晚高峰明显抖动）。
- 蓝图引擎单轮核心耗时降至约 **22–34 s**（20 格全熟一把连收 + 一把连播），全程 0 断连；单帧本地感知 ~19–21 ms。
- 东京 → 大阪转发链路验证：TCP 10.9 ms / 0 丢包，`10001` 与大阪 `frps` 长期保持连接。

---

## 3. Web 控制台加速方案

### 3.1 原理解析

- **为什么不再只用 Cloudflare Tunnel / 免费 CDN 绕路**：
  - 控制台大量依赖 SSE / 长轮询与分钟级日志、设备截图流；经 Cloudflare 边缘绕行 + 隧道回源多跳，国内访问节点波动、首包偏慢，且隧道链路受边缘调度影响。
  - 东京直连目标：大陆 → 阿里云东京 BGP（近）→ 大阪（10.9 ms，0 丢包），路径短且稳定。
- **为什么采用「东京 L4 透明转发 + 大阪 Caddy 端到端 TLS」而不是「东京明文反代 / 东京终止 TLS」**：
  - `realm` 是四层转发，不终止 TLS：浏览器与大阪 Caddy 端到端加密，东京机不接触明文 Cookies / token，也不需要在东京保存证书私钥。
  - 证书统一由大阪 Caddy 自动签发与续期，源站配置简单；`flush_interval -1` 关闭响应缓冲，SSE 与轮询接口不被缓冲延迟。
  - 复用同一台已部署的东京 `realm`，在 `10001` 之外新增 `80/443` 两条 endpoint，不引入第二套组件。
- **证书**：Let's Encrypt 由大阪 Caddy 通过 ACME HTTP-01 自动签发/续期（DNS 指向东京后 HTTP-01 经 东京:80 → 大阪 Caddy 完成校验）。

### 3.2 部署配置

**大阪 `/etc/caddy/Caddyfile`**（TLS 终止 + 反代到 sfa-web，透传 Host / 真实 IP / 协议）：

```caddyfile
sky.mozuiapp.com {
	reverse_proxy 127.0.0.1:8100 {
		header_up Host {host}
		header_up X-Real-IP {remote_host}
		header_up X-Forwarded-Proto {scheme}
		flush_interval -1
	}
}
```

Caddy 由系统包托管：`systemctl enable --now caddy`，监听 `*:80`、`*:443`，证书自动存放于 `/var/lib/caddy/.local/share/caddy/certificates/`。

**东京 `realm`**：见 2.2 的 `/etc/realm/config.toml` 中 `80` / `443` 两条 endpoint（`0.0.0.0:80 → 129.225.138.42:80`、`0.0.0.0:443 → 129.225.138.42:443`）。

**安全组 / DNS 最小权限**：

| 位置 | 规则 |
|---|---|
| Oracle 大阪安全列表 | 入方向仅放行 `8.211.128.11/32` 的 TCP `80`、`443`（只给东京中转机，不对全网开放） |
| 阿里云东京安全组 | 入方向放行 TCP `80`、`443`（Web 公开访问）；`10001` 按需对手机侧放行 |
| 大阪本机防火墙 | 无 ufw/firewalld；`iptables` 默认 `ACCEPT`，仅保留 Oracle 默认 SYN 限速与 Tailscale 规则，无 80/443 拦截 |
| Cloudflare DNS | `sky.mozuiapp.com` 的 A 记录改为 `8.211.128.11`，**灰云（DNS only）**，不经 Cloudflare 代理 |
| `cloudflared` | 保持运行作为热备，不参与当前线上流量；回退时只需改回 DNS |

---

## 4. 日常运维、验收命令与 1 分钟回滚手册

### 4.1 健康检查

```bash
# 公网直连（DNS 已指向东京）
dig +short sky.mozuiapp.com                        # 期望：8.211.128.11
curl -sS -w "\nhttp=%{http_code} ssl=%{ssl_verify_result} ttfb=%{time_starttransfer}s\n" \
  "https://sky.mozuiapp.com/healthz?deep=1"         # 期望：http=200 ssl=0，db_version=19，core.ok=true

# 东京中转
ssh -i <key> -p 55222 root@8.211.128.11 \
  "systemctl is-active realm-sfa; ss -tlnp | grep -E ':80 |:443 |:10001 '"
# 东京 -> 大阪 80/443/10001
ssh -i <key> -p 55222 root@8.211.128.11 \
  'for p in 80 443 10001; do timeout 3 bash -c "cat </dev/null >/dev/tcp/129.225.138.42/$p" && echo "$p OPEN"; done'

# 大阪源站
ssh -i <key> -p 5522 root@129.225.138.42 \
  "systemctl is-active caddy cloudflared frps 2>/dev/null; ss -tlnp | grep -E ':80 |:443 '"
curl -sS http://127.0.0.1:8100/healthz?deep=1        # 本机
```

### 4.2 证书查看 / 续期

```bash
# 当前对外证书（期望 issuer = Let's Encrypt 或 ZeroSSL，浏览器直接信任）
echo | openssl s_client -servername sky.mozuiapp.com -connect 8.211.128.11:443 2>/dev/null \
  | openssl x509 -noout -issuer -subject -dates

# 大阪本机证书与 Caddy 日志
ssh -i <key> -p 5522 root@129.225.138.42 \
  "ls -la /var/lib/caddy/.local/share/caddy/certificates/acme-v02.api.letsencrypt.org-directory/sky.mozuiapp.com/; \
   journalctl -u caddy -n 30 --no-pager | grep -iE 'certificate|challenge'"
```

续期由 Caddy 自动完成（到期前 30 天内自动续签），无需手工干预；证书剩余有效期 < 15 天时查看 Caddy 日志确认续期成功。

### 4.3 磁盘 / 流量监控

```bash
# 东京盘容（realm 单二进制 + 配置 + unit 约 6.7 MB）
ssh -i <key> -p 55222 root@8.211.128.11 "df -h /; ls -lh /usr/local/bin/realm"

# 大阪盘容与容器健康
ssh -i <key> -p 5522 root@129.225.138.42 "df -h /; docker ps --format '{{.Names}} {{.Status}}'"
```

- 阿里云 CDT 东京机有 **200 GB/月** 公网流量免费额度（超出按量计费）。控制台监控带宽/流量使用；`realm` 为纯 TCP 转发，不额外缓存或放大流量。
- 观察阈值建议：月流量 > 150 GB、或 CDN/中转首字节 `ttfb` 持续 > 2 s 时，检查是否为异常下载或隧道重连风暴。

### 4.4 1 分钟回滚手册

#### FRP 隧道回滚（改回大阪直连地址）

```bash
ssh -p 5522 root@129.225.138.42
cd /opt/sfa-web/sfa_web
cp -p .env.bak-pre-tokyo-relay .env        # 恢复 SFA_FRP_SERVER=129.225.138.42
docker compose up -d sfa-web                # 仅在 sfa-web compose 目录重建，不动 frps
# 校验
docker exec sfa-web sh -c 'printenv SFA_FRP_SERVER'
curl -s -o /dev/null -w '%{http_code}\n' 'http://127.0.0.1:8100/healthz?deep=1'   # 期望 200
```

> 回滚后手机端重连即走直连大阪；`frps` 无需重启。

#### Web 控制台回滚（东京 + 大阪任选其一即可）

- **方式 A（推荐，最彻底：撤掉东京 Web 转发）**：

```bash
ssh -p 55222 root@8.211.128.11
cp -p /etc/realm/config.toml.bak-pre-web-relay /etc/realm/config.toml   # 只保留 10001
systemctl restart realm-sfa
ss -tlnp | grep -E ':80 |:443 |:10001 '                                   # 仅剩 10001
```

- **方式 B（DNS 切回原 AxisNow CNAME / Cloudflare 隧道）**：
  - 在 DNS 控制台把 `sky.mozuiapp.com` 从 A `8.211.128.11` 改回原 AxisNow 提供的 CNAME（原先为 `67edc7ad.d52523.alidns.io` 一类的加速 CNAME，按控制台记录恢复），或把 A 记录改回 Cloudflare 代理状态。
  - 大阪 `cloudflared` 一直运行，DNS 切回后自动承接流量，无需重启任何大阪服务。
- 大阪 Caddy 可保留（不影响云隧道路径），如需彻底释放 80/443：`systemctl disable --now caddy`（会同时停止是否可被东京转发，仅当东京 80/443 已撤掉时执行）。

#### 回滚验证清单

```bash
dig +short sky.mozuiapp.com
curl -sS -o /dev/null -w 'http=%{http_code} ssl=%{ssl_verify_result}\n' https://sky.mozuiapp.com/healthz?deep=1
ssh -p 5522 root@129.225.138.42 'ps -eo pid,cmd | grep -E "frps|cloudflared" | grep -v grep'
```

---

## 5. 上线验收记录（2026-12-26）

| 项 | 结果 |
|---|---|
| DNS `sky.mozuiapp.com` | `8.211.128.11` |
| 外网 HTTPS `/healthz?deep=1` | `http=200`、`ssl=0`、`ttfb≈0.46–0.53 s`、`db_version=19`、`core.ok=true` |
| 对外证书 | `Let's Encrypt YE1`，`CN=sky.mozuiapp.com`，有效期 `2026-12-26 → 2027-03-26` |
| 东京监听 | `0.0.0.0:80 / :443 / :10001`（realm，pid 402384） |
| 东京 → 大阪 | `80/443/10001` 全部 OPEN（延迟 ≈ 10.9 ms，0 丢包） |
| 大阪服务 | `caddy`、`cloudflared`（pid 22472）、`frps`（pid 1811362）、`sfa-web:8100` 均运行 |
| 数据完整性 | 5 条 `enc:v1:` 密文 5/5 未变、`farm_desired_state` 2 行摘要未变、`user_version=19` |

## 6. 已知限制与注意事项

- `realm` 只做四层转发，无法做七层限流/鉴权；Web 防护依赖大阪 Caddy/sfa-web 自身与云安全组。
- Cloudflare 灰云仅解析不代理：若需 Cloudflare WAF/CDN 能力，应改回橙云代理并使用源站证书，而不是直接把 DNS 指到东京。
- 东京机若更换公网 IP，需要同步更新：Cloudflare DNS A 记录、Oracle 大阪安全列表来源 IP、手机端下发地址（`SFA_FRP_SERVER`）。
- 大阪 Caddy 的 ACME 依赖 80 端口可达；若东京 `80` 被撤掉，需确保 Let's Encrypt HTTP-01 仍能经其他路径完成（否则证书续期会失败）。
