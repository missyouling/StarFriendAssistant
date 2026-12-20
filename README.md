# 星空助手 · 云端 Web 控制台 + 鸿蒙原生 App（双通道）

> 基于上游开源项目 [StarFriendAssistant](https://github.com/weiv123/StarFriendAssistant) 二次开发。
> 本分支（`sfa-harmony`）把原本的 Windows 桌面版重构成 **云端 Web 控制台 + 鸿蒙原生 App / frp助手双通道**：
> 手机端只负责隧道与长时保活，服务端（Docker）集中完成截图识别、自动种植、订单清点、远程升级与多账号隔离。

---

## 目录

- [项目简介与核心特性](#项目简介与核心特性)
- [整体架构](#整体架构)
- [双通道接入](#双通道接入)
- [Docker / Docker Compose 部署指南](#docker--docker-compose-部署指南)
  - [1. 前置准备](#1-前置准备)
  - [2. 环境变量 `.env` 关键项](#2-环境变量-env-关键项)
  - [3. 构建与启动](#3-构建与启动)
  - [4. 数据卷与持久化](#4-数据卷与持久化)
  - [5. `/etc/frp/frps.toml` HTTP 插件配置](#5-etcfrfrpstoml-http-插件配置)
  - [6. Cloudflare Tunnel / 反向代理与防火墙](#6-cloudflare-tunnel--反向代理与防火墙)
  - [7. 升级与维护](#7-升级与维护)
- [鸿蒙原生 App 构建](#鸿蒙原生-app-构建)
- [仓库结构](#仓库结构)
- [致谢与免责声明](#致谢与免责声明)

---

## 项目简介与核心特性

「星空助手」通过 frp 反向隧道把手机端鸿蒙「星空」元服务（或 frp助手）暴露给云端服务端，由服务端下发 HDC 指令完成自动化操作，用户在浏览器里即可远程管理。

| 特性 | 说明 |
| --- | --- |
| **双通道接入** | 通道 A：鸿蒙原生 App「星空助手」扫码绑定（UDID 专属签发，全局 100 名额）；通道 B：应用市场「frp助手」粘贴 TOML 接入（无需 UDID、不限名额）。两通道互斥，切换时二次确认并立即轮换 `tunnel_token` 吊销旧凭证。 |
| **期望状态自愈** | 用户「开始种植」即持久化期望运行状态（`farm_desired_state`）。服务端重启、升级或隧道短暂离线都不会改写期望状态；隧道恢复后对账器自动续种，App 侧 `TunnelWatchdog` 按 35 秒阈值与 5→15→30→60 秒退避自动拉起隧道。 |
| **三色并发排队** | 系统设置统一并发上限（默认 20，1~50 可调）。负载分三色：顺畅（绿）/ 较繁忙（橙）/ 拥挤（红），并在状态页与 App 顶部展示 `active_tasks / max_parallel_tasks` 与排队预计延迟。 |
| **HDC 最小权限白名单** | 所有 HDC 参数在服务端强制校验，拒绝 `rm -rf`、重定向、管道、命令替换、`reboot` 等注入写法，违规写入安全审计日志 `[SECURITY] hdc.blocked`。 |
| **双倒计时与免熄屏** | 作物成熟倒计时与订单倒计时并行；等待期可勾选「等待时关闭星空」自动熄屏省电（需手机关闭锁屏密码才能自动唤醒），或保持常亮等待（OLED 长时间常亮有烧屏风险，提供防烧屏说明）。 |
| **自动日夜主题** | Web 支持三态主题：鸿蒙晴昼（太阳）/ 星穹温室（月亮）/ 自动切换（06:00–18:59 浅色、19:00–05:59 深色，定时检测自动切换），设置页与顶栏图标双向联动。 |
| **权威在线判定** | `tunnel.device_online()` 优先 TCP 探测，瞬断回退 45 秒设备心跳与 90 秒 frps 插件登录信号；Web 与 App 共用同一真相源，消除「App 在线、Web 离线」分叉。 |
| **云控安全** | 无密码邮箱验证码登录、邀请码强校验、免责声明强同意、静态加密敏感字段（`enc:v1:`）、安全响应头与严格 CSP（零内联脚本）。 |
| **远程升级** | 通道 A 支持「推送最新客户端到手机」：两段式异步安装，传包校验 → 手机后台安装重启 → 新版本心跳上报后自动重连并恢复期望任务。通道 B 无需无线推送升级。 |
| **种植参数与识别** | 13 种内置作物 + 自定义作物（先输入名称再采集播种图标）；11 项共享识别模板、四角手动校准、页面基准重识别、云端视觉模型辅助定位（可选）。 |

---

## 整体架构

```
┌────────────────────────── 浏览器（Web 控制台） ──────────────────────────┐
│  /login /register  ·  /app/onboarding  ·  /app/status  ·  /app/farm ... │
└───────────────────────────────┬──────────────────────────────────────────┘
                                │ HTTPS（Cloudflare Tunnel / Caddy / Nginx 反代）
┌───────────────────────────────▼──────────────────────────────────────────┐
│                    sfa-web 容器（FastAPI，仅监听 127.0.0.1:8100）          │
│  auth · tunnel · config_store · reconciler · scheduler · upgrade · v1 API │
└───────┬───────────────────────────────────┬──────────────────────────────┘
        │ HTTP 插件回调（本机回环）           │ HDC over TCP 127.0.0.1:<remote_port>
┌───────▼─────────────┐            ┌────────▼────────────────────────────────┐
│ frps（宿主机 systemd）│◀── frpc ───│ 鸿蒙手机：星空助手 App（通道 A）          │
│ /internal/frp-auth  │   隧道     │ 或 frp助手（通道 B，应用市场安装）         │
└─────────────────────┘            └─────────────────────────────────────────┘
```

- **frps 与 sfa-web 都在宿主机上**，`sfa-web` 使用 `network_mode: host`：它需要探测 `127.0.0.1:<remote_port>` 判断隧道是否在线，bridge 网络下回环不通。
- **鉴权全部在 sfa-web**：`frps.toml` 的 `[[httpPlugins]]` 把 Login / NewProxy 判定回调给 `http://127.0.0.1:8100/internal/frp-auth`，按设备 `tunnel_token` 校验并强制端口归属。

---

## 双通道接入

| | 通道 A · 星空助手 App | 通道 B · frp助手 |
| --- | --- | --- |
| 安装方式 | 扫码绑定，按 UDID 专属签发 `.hap` | 华为应用市场安装 |
| 名额 | 全局 100 个 UDID | 不限名额 |
| 接入 | 扫码即自动下发隧道参数 | 填写无线调试端口生成 TOML 粘贴进 App |
| 保活 | App 内音频 / 定位长任务保活（需在手机端开启） | 在手机端 frp助手内开启自带保活 |
| 远程升级 | 支持无线推送升级 | 不适用（frp助手无需无线推送升级） |
| 互斥 | 切换通道会二次确认并轮换 `tunnel_token` | 同左 |

---

## Docker / Docker Compose 部署指南

### 1. 前置准备

- Linux 宿主机（Debian 12 / Ubuntu 22.04+ 均可），已安装 **Docker** 与 **Docker Compose v2**。
- 一个域名并完成 HTTPS 接入（Cloudflare Tunnel 或反向代理，见第 6 节）。
- 安装 **frps**（frp v0.72 实测通过），配置 `/etc/frp/frps.toml`（见第 5 节）。
- 宿主机准备 Linux 版 **hdc**（不进镜像，推荐只读挂载到容器 `/usr/local/bin/hdc`）。
- 一个可发信的 **SMTP** 邮箱（验证码登录/注册用），或本地验收时用 `SFA_MAIL_MODE=console`。
- 若使用通道 A 自动签发，还需 AGC 凭证 5 项：`AGC_CLIENT_ID`、`AGC_CLIENT_SECRET`、`AGC_APP_ID`、`AGC_PROFILE_ID`、`AGC_RESIGN_CMD`（缺任一项会降级为管理员人工签发队列）。

### 2. 环境变量 `.env` 关键项

复制模板后按需修改：

```bash
cp sfa_web/.env.example sfa_web/.env
```

| 变量 | 必填 | 说明 |
| --- | --- | --- |
| `SFA_SECRET_KEY` | ✅ | 会话签名密钥。生成：`python3 -c "import secrets;print(secrets.token_urlsafe(48))"` |
| `SFA_PUBLIC_URL` | ✅ | 对外访问地址（二维码与回跳都基于它），如 `https://sky.example.com` |
| `SFA_FRP_SERVER` | ✅ | 手机端 frpc 连接的 frps 地址（公网域名或 IP） |
| `SFA_FRP_SERVER_PORT` | ✅ | frps 控制端口，默认 `7000` |
| `SFA_FRP_PORT_START` / `SFA_FRP_PORT_END` | ✅ | 隧道端口池区间，**必须与 frps 的 `allowPorts` 完全一致**（示例 10002~10100） |
| `SFA_FRP_AUTH_MODE` | ✅ | `plugin`（每设备独立 `tunnel_token`，推荐）/ `legacy`（旧全局 token 兼容） |
| `SFA_FRP_PLUGIN_TOKEN` | — | 纯插件模式下保持为空；frps 回调只来自本机回环 |
| `SFA_MAIL_MODE` | ✅ | `smtp` 生产 / `console` 本地验收（验证码写 `/data/mail.log`） |
| `SFA_SMTP_HOST` / `SFA_SMTP_PORT` / `SFA_SMTP_TLS` / `SFA_SMTP_USER` / `SFA_SMTP_PASS` / `SFA_SMTP_FROM` | ✅（smtp 模式） | 发信服务器；`SFA_SMTP_TLS` 支持 `ssl`（465）/ `starttls`（587）/ `none` |
| `SFA_ADMIN_EMAILS` | ✅ | 管理员邮箱（逗号分隔），登录时自动提升为 admin |
| `SFA_HDC` | — | 容器内 hdc 路径，默认 `/usr/local/bin/hdc` |
| `SFA_BIND_HOST` / `SFA_BIND_PORT` | — | 监听地址，默认 `127.0.0.1` / `8100`（只监听回环，由反代转发） |
| `SFA_COOKIE_SECURE` / `SFA_ENFORCE_ORIGIN` | — | 生产保持 `1`；本地调试可设 `0` |
| `SFA_DISCLAIMER_VERSION` | — | 免责声明版本号，更新后存量用户需重新确认 |
| `SFA_UDID_WHITELIST` | — | 通道 A 下载白名单（逗号分隔 UDID），命中即可下载 `.hap` |
| `AGC_CLIENT_ID` / `AGC_CLIENT_SECRET` / `AGC_APP_ID` / `AGC_PROFILE_ID` / `AGC_RESIGN_CMD` | — | AGC 全自动签发凭证（可选） |
| `SFA_FRP_HELPER_URL` | — | 通道 B「frp助手」下载页地址（可选，用于展示二维码/按钮） |

> 管理员系统设置（VLM / SMTP / 注册策略 / 并发上限 / 赞赏码）在页面「设置 → 系统设置」里保存到数据库，优先级高于 `.env` 中的同名项。

### 3. 构建与启动

在仓库根目录执行：

```bash
# 1) 准备配置
cp sfa_web/.env.example sfa_web/.env
# 编辑 sfa_web/.env，替换所有 CHANGE_ME 占位符

# 2) 构建并启动（首次约 3~6 分钟，两阶段构建，运行镜像不含编译工具链）
docker compose -f sfa_web/docker-compose.yml up -d --build

# 3) 查看状态与健康检查
docker compose -f sfa_web/docker-compose.yml ps
curl -s http://127.0.0.1:8100/healthz
```

`/healthz` 返回 `{"ok":true,"db_version":9,"tunnel_mode":"plugin","mail_mode":"smtp"}` 即就绪；加 `?deep=1` 可检查核心模块加载情况（`core.ok=true` 表示 `farm_core` 模块全部加载成功）。

如需在 arm64 主机上运行 x86_64 版 hdc（官方 SDK 只提供 x86_64 二进制），构建时加 `--build-arg ENABLE_AMD64_EMU=1`；本仓库 CI 已同时构建 `linux/amd64` 与 `linux/arm64` 双平台镜像并推送到 GHCR：

```bash
docker pull ghcr.io/<owner>/starfriendassistant-web:sfa-web
```

### 4. 数据卷与持久化

`docker-compose.yml` 已配置以下挂载（**请务必保留，否则重启会丢数据/丢手机授权**）：

| 宿主机路径 | 容器路径 | 用途 |
| --- | --- | --- |
| `/srv/sfa/data` | `/data` | SQLite 数据库 `sfa.db`、用户数据目录 `users/<id>/`（自定义作物模板、校准样本、待确认批次）、`releases/`（已签名 HAP） |
| `/srv/sfa/data/hdc-home` | `/home/sfa` | **hdc RSA 密钥**。手机授权是「信任这把公钥」，密钥丢失需在手机上重新点允许 |
| `/opt/sfa/bin/hdc`（建议） | `/usr/local/bin/hdc` | Linux 版 hdc 二进制（只读挂载） |
| `/dev/bus/usb` | `/dev/bus/usb` | hdc 启动时无条件 `libusb_init`，即使只用 TCP 也必须可见 |

初始化宿主机目录：

```bash
sudo mkdir -p /srv/sfa/data/hdc-home /opt/sfa/bin
sudo chown -R 10001:10001 /srv/sfa/data
# 把 Linux 版 hdc 放到 /opt/sfa/bin/hdc 并 chmod 0755，再取消 compose 中对应挂载行注释
```

备份数据库：

```bash
docker exec sfa-web python3 -c "import sqlite3;sqlite3.connect('/data/sfa.db').backup(sqlite3.connect('/data/backup.db'))"
cp /srv/sfa/data/backup.db /backup/sfa-$(date +%F).db
```

### 5. `/etc/frp/frps.toml` HTTP 插件配置

`deploy/frps.toml.example` 与 `sfa_web/deploy/frps.toml.fragment` 都提供完整模板。核心片段：

```toml
bindPort = 7000
proxyBindAddr = "127.0.0.1"

# 端口池必须与 SFA_FRP_PORT_START / SFA_FRP_PORT_END 一致
allowPorts = [
  { start = 10002, end = 10100 }
]

log.to = "/var/log/frps.log"
log.level = "info"
log.maxDays = 7

transport.tls.force = true

# HTTP 插件鉴权：Login 校验每设备 tunnel_token，NewProxy 强制 tcp + 端口归属
[[httpPlugins]]
name = "sfa-auth"
addr = "http://127.0.0.1:8100"
path = "/internal/frp-auth"
ops = ["Login", "NewProxy"]
```

关键注意（frp v0.72 实测踩坑）：

1. **frps 与 frpc 两端的 `auth.token` 必须同时为空**，不得残留 `auth.method` / `auth.token`，否则报 `token in login doesn't match token from configuration`。
2. `[[httpPlugins]]` 不支持自定义 `headers` 字段，写了会导致 frps 启动失败；插件鉴权靠「只监听 127.0.0.1」+ 应用层回环校验。
3. `log.*` 等顶级配置必须写在 `[[httpPlugins]]` 之前，写在之后会被 TOML 归进该表。
4. `transport.tls.force = true` 时，客户端（App / frp助手）必须开启 `transport.tls.enable = true`（生成的 TOML 已包含）。
5. 改完执行校验：`frps verify -c /etc/frp/frps.toml` → 输出 `syntax is ok` 才算对；然后 `systemctl restart frps`。

### 6. Cloudflare Tunnel / 反向代理与防火墙

**方案 A：Cloudflare Tunnel（推荐，无需开放公网端口）**

```bash
cloudflared tunnel login
cloudflared tunnel create sfa
cloudflared tunnel route dns sfa sky.example.com
cat > ~/.cloudflared/config.yml <<'EOF'
tunnel: sfa
credentials-file: /root/.cloudflared/<tunnel-id>.json
ingress:
  - hostname: sky.example.com
    service: http://127.0.0.1:8100
  - service: http_status:404
EOF
cloudflared tunnel run sfa
```

**方案 B：Caddy 反向代理**（模板见 `sfa_web/deploy/Caddyfile`）

```caddyfile
sky.example.com {
    encode zstd gzip
    header {
        Strict-Transport-Security "max-age=31536000; includeSubDomains"
        X-Content-Type-Options "nosniff"
        Referrer-Policy "no-referrer"
        -Server
    }
    reverse_proxy 127.0.0.1:8100 {
        header_up X-Forwarded-For {remote_host}
    }
}
```

**最小端口防火墙建议**（以 ufw 为例）：

| 端口 | 暴露范围 | 用途 |
| --- | --- | --- |
| 80 / 443 | 公网（如用 Cloudflare Tunnel 可不放行） | Web 入口（由反代或 Tunnel 终止 TLS） |
| 7000 | 公网（**仅 frps 控制面**，已开 TLS） | 手机端 frpc 建立隧道 |
| 10002~10100 | **仅本机回环** | 隧道业务端口池（frps 已绑定 127.0.0.1） |
| 8100 | 仅 `127.0.0.1` | sfa-web（绝不公网暴露） |
| 22 | 运维白名单 IP | 管理 |

```bash
sudo ufw default deny incoming
sudo ufw allow 22/tcp
sudo ufw allow 443/tcp
sudo ufw allow 7000/tcp
sudo ufw enable
```

> `SFA_FRP_SERVER` 若走 Cloudflare 代理需关闭该子域代理（橙云关），因为 frp 是自定义 TCP 协议，不能走 HTTP 代理。

### 7. 升级与维护

```bash
# 热升级（改代码/模板）：git pull + docker restart，约 5 秒
bash scripts_deploy.sh

# 改了 Dockerfile / requirements 时才需要重建
bash scripts_deploy.sh --rebuild

# 查看日志
docker logs -f --tail 200 sfa-web

# 清理旧镜像（避免磁盘被构建产物撑爆）
docker image prune -f --filter "until=72h"
```

发布鸿蒙客户端安装包：`deploy/pull_release.sh <https-hap-url> [sha256] [version_code] [version_name]`，或登录管理员后通过 `/api/v1/app/release/upload` 上传；随后在状态页「客户端版本与远程升级」推送到手机。

---

## 鸿蒙原生 App 构建

`sfa_harmony/` 为 DevEco Studio 工程（ArkTS + Go `frpcbridge`）：

```bash
cd sfa_harmony
# 编译 Go 侧 frpc 桥接（aarch64 c-archive）后由 hvigor 打包
hvigorw assembleHap --mode module -p product=default
```

- 通道 A 安装包需按设备 UDID 专属签发（AGC 自动签发或管理员人工队列），未就绪时下载接口返回 409 与状态说明。
- 版本号在 `sfa_harmony/AppScope/app.json5` 维护；当前基线 `0.2.14 / 1000015`。
- 客户端内置 `TunnelWatchdog`（期望在线看门狗）、`KeepAlive`（音频 / 定位长任务保活）、`NetworkWatcher`（网络切换防抖）。

---

## 仓库结构

```
├─ sfa_web/                 Web 控制台与后端（FastAPI + Jinja2 + 原生 JS）
│  ├─ routes/               auth / console / v1 / recognition / calibrate / settings / plugin_frps ...
│  ├─ farm_core/            从上游移植的真实种植/识别引擎（逐字节一致，只改 import）
│  ├─ assets/               识别模板与页面基准图（farm / orders / friend / page_redetect）
│  ├─ templates/            login / register / onboarding / status / farm / logs / settings ...
│  ├─ static/               app.css / theme.css / auth.css / 各页面脚本（零外部 CDN）
│  ├─ deploy/               Caddyfile / frps.toml.fragment
│  ├─ tests/                单元测试（pytest，含 Gate 分阶段回归）
│  ├─ Dockerfile            两阶段构建
│  └─ docker-compose.yml    host 网络 + 数据卷 + 只读根文件系统
├─ sfa_harmony/             鸿蒙原生 App 工程（ArkTS + Go frpcbridge）
├─ sfa_android/             已冻结的安卓客户端历史构建（CI 手动触发）
├─ tools/                   无头页面审计脚本 / 图标生成脚本 / 手机采集 HAP
├─ docs/manual/             用户手册 01~06 与 README
├─ deploy/                  deploy.sh / pull_release.sh / frps.toml.example
└─ scripts_deploy.sh        一键热部署脚本
```

---

## 致谢与免责声明

- **致谢上游**：本项目基于 [https://github.com/weiv123/StarFriendAssistant](https://github.com/weiv123/StarFriendAssistant) 二次开发，感谢原作者的开源贡献与持续维护。上游的种植识别、订单清点、作物模板等核心算法通过 `sfa_web/farm_core/` 原样移植并只读使用。
- **免责说明**：本服务涉及高权限远程控制，**仅限本人合法持有设备**使用，严禁用于控制他人设备；严禁在存放大额资金或敏感信息的主力机上运行。自动化操作可能违反第三方应用规则，后果由使用者自行承担。本服务为免费公益性质，随时可能中止；并发较高时存在排队延迟。完整条款见站内《免责声明》。
