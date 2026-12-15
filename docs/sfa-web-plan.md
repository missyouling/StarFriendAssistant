# SFA-Web 改造方案（分支 `sfa-web`）

> 状态：方案定稿 v1，待开工。
> 基线：`main@60c2caf`（业务代码）+ `feat/web@f0025cb` 的 `webapp/` 骨架。
> 本文所有「事实」条目均可在仓库内对应文件核验；「判断」条目是我的技术主张，可被推翻。

---

## 1. 范围与明确不做的事

本方案把 StarFriendAssistant 从「Windows 桌面控制台 + 鸿蒙 hdc 驱动」改造为「Docker 部署的 Web 服务 + 安卓魔改 frpc 客户端」的双端产品。

**做：**

- Web 端：邮箱 + 验证码 + 邀请码注册，登录，免责声明，专属隧道配置二维码，应用功能配置，安卓 App 与配置文件下载二维码。
- 服务端：凭据签发、端口池、在线态探测、任务编排、日志外送。
- 安卓端：连接 / 配置 / 启动 / 日志四个模块，不承载任何业务脚本。

**不做（首版）：**

- 不做 adb 全量迁移。`farm.py`、`page_positions.py`、OCRd 页面识别继续面向鸿蒙元服务，业务仍在云端算、手机执行。
- 不做 Casdoor、WireGuard、Tailscale、WOL 悬浮窗。这四条在 `feat/web` 中已是废弃路径（`webapp/app/main.py` 里 `wg_qr`、`harmotail_qr`、`bind-wg` 均为跳转桩）。
- 不做多租户计费、不做横向扩容。单机单实例是首版明确边界。

---

## 2. 现状事实（可核验）

| 事实 | 证据 |
| --- | --- |
| main 是 Windows 桌面端，PySide6-Essentials 6.9.1 + Pillow/numpy/opencv-python-headless | `requirements.txt` |
| 设备驱动是 `Device` 类，走 hdc：截图、`input` 注入、`aa dump -l` 取窗口、`aa force-stop` 停元服务 | `app.py` 第 223 行起 |
| 目标应用为鸿蒙元服务 `com.atomicservice.6917586830203553346` | `farm.py` / `worker/device.py` 的 `STAR_BUNDLE` |
| `feat/web` 已有 FastAPI 0.115.6 + Jinja2 SSR + SQLite(WAL) + argon2 + 签名 Cookie 会话 | `webapp/requirements.txt`、`webapp/app/db.py`、`webapp/app/main.py` 第 48 行 |
| frp 现状：全局共享 `auth.token`，每用户从 10002–10050 分配 remote_port，配置文本直接拼进二维码 | `webapp/app/frp.py` 第 21–93 行 |
| 每用户独立 hdc server（端口 20000+user_id）以保证命令隔离 | `webapp/worker/limits.py`、`hdcpool.py` |
| 连接路线已否决 VPN，选定反向 TCP 隧道 | `webapp/docs/connector-app-plan.md` 第 24 行 |
| 现有注册表单含用户名/昵称/密码，且写入 Casdoor | `webapp/app/templates/register.html`、`main.py` 第 230–266 行 |

---

## 3. 目标架构

```
                 ┌──────────────────────────── 宿主机 / VPS ────────────────────────────┐
   浏览器 ──TLS──▶│ 反向代理(Caddy) ──▶ sfa-web 容器 (network_mode: host, 127.0.0.1:8100) │
                 │                        ├─ Web 层：注册/登录/配置页/二维码             │
                 │                        ├─ API 层：/api/v1/* (App 用 Bearer)             │
                 │                        ├─ 编排层：任务线程、日志流、在线探测             │
                 │                        └─ 存储：SQLite WAL + /data 卷                  │
                 │   frps (宿主机进程)  ◀── httpPlugins 回调 sfa-web 鉴权 ──┘              │
                 └──────────────────────────────────┬─────────────────────────────────────┘
                                                    │ bindPort 7000
                                     ┌──────────────▼──────────────┐
                                     │ 安卓 App（魔改 frpc + 遥控器）│
                                     │ 连接/配置/启动/日志           │
                                     └──────────────┬──────────────┘
                                                    │ 映射本机 hdc 端口
                                     ┌──────────────▼──────────────┐
                                     │ 手机侧 hdc 服务 → 元服务执行 │
                                     └─────────────────────────────┘
```

**一次完整链路的时序：**

1. 用户注册成功 → 服务端建 device 记录、分配 remote_port、生成 5 分钟一次性票据。
2. Web 显示 `sfa://bind/<ticket>` 二维码（**不含 token、不含端口**）。
3. App 扫码 → `POST /api/v1/bind/claim` 带 ticket → 换回 `{device_id, device_token, tunnel:{...}}`，服务端只存 token 的 hash。
4. App 用返回的隧道参数启动内置 frpc，并从内存态注入 token，**不落盘明文**。
5. frpc 连上 frps → frps 调 `Login` 插件校验（`user`/`metadatas` 与端口归属）→ sfa-web 探测 `127.0.0.1:<remote_port>` 通即为在线。
6. Web 与 App 各自通过 API 读写同一份配置、启动任务、拉日志。

---

## 4. 技术选型

| 决策点 | 选项 | 结论 | 理由 / 代价 |
| --- | --- | --- | --- |
| Web 框架 | FastAPI SSR（Jinja2） / FastAPI + Vue3 SPA | **FastAPI + Jinja2 SSR** | 页面仅 6 个、交互轻；无 Node 构建链，镜像小、断网可维护。代价：`console.html` 现有 1270 行必须拆成 6 个片段模板 + 每页一个独立 JS。 |
| 数据库 | SQLite WAL / Postgres | **SQLite WAL** | 单机、读多写少（写=验证码/票据/设备心跳）；`db.py` 已 80 行可用。端口分配用 `BEGIN IMMEDIATE` 事务 + `UNIQUE(remote_port)` 兜底。代价：多实例部署需换库，故 db 层只暴露 `q/q1/ex` 三个函数，便于替换。 |
| 会话 | 服务端会话表 / 签名 Cookie | **签名 Cookie（itsdangerous）** | 已在 `main.py` 第 48 行使用；无状态、重启不掉线。Cookie 强制 `HttpOnly; Secure; SameSite=Lax`。 |
| App 鉴权 | 复用会话 Cookie / 独立 Bearer | **独立 Bearer（device_token）** | App 无 Cookie 语义；令牌与设备绑定，可单独吊销，权限面小于用户会话。 |
| 令牌存储 | 明文 / hash | **SHA-256 hash + 前缀索引** | 库被读走也不能直接复用令牌；对比时不区分大小写地比较固定长度 hex。 |
| 密码散列 | bcrypt / argon2id | **argon2id** | `argon2-cffi` 已在依赖，`PasswordHasher()` 默认参数即 argon2id。 |
| 二维码内容 | 明文 TOML / 一次性票据 | **一次性票据** | 明码即凭据，任何扫码器一拍即走；票据 5 分钟单次有效，泄露窗口极小。 |
| frps 鉴权 | 全局 token / httpPlugins | **httpPlugins（Login + NewProxy）** | 才能做到「按用户独立凭据 + 端口归属校验」。前提是 frps 版本支持该算子（见第 12 节 P0-2）。 |
| 二维码渲染 | 服务端 SVG / 前端库 | **服务端 SVG**（`qrcode[svg]`） | 已在用 `SvgPathImage`；无额外 JS，`Cache-Control: no-store`。 |
| 容器网络 | bridge / host | **host** | sfa-web 必须探测 `127.0.0.1:<remote_port>`，这个端口是 frps 在宿主机上开的；bridge 下 loopback 不通。 |

---

## 5. 模块划分

```
webapp/
├── app/
│   ├── main.py              # 路由装配，只做 include_router，不写业务
│   ├── config.py            # env + secrets.env 双源，去掉 casdoor/wg/tailscale
│   ├── db.py                # 连接、SCHEMA、迁移；新增 invites/tickets/devices/audit_log
│   ├── security.py          # 新增：argon2、令牌签发校验、限流、CSRF
│   ├── mailer.py            # 验证码与通知（沿用）
│   ├── tunnel.py            # 由 frp.py 演进：端口池、凭据、票据、在线探测、frps 插件回调
│   ├── routes/
│   │   ├── auth.py          # /register /login /logout /disclaimer
│   │   ├── console.py       # /app /app/connect /app/download
│   │   ├── v1.py            # /api/v1/*（App 与 Web 共用）
│   │   └── plugin.py        # /plugin/frps（frps 回调，HMAC 校验）
│   └── templates/           # base + 6 页 + 4 个片段
├── worker/
│   ├── runner.py            # 任务线程与日志环形缓冲（沿用 feat/web）
│   ├── device.py            # hdc 封装（沿用，去掉 PySide 相关）
│   └── hdcpool.py           # 每用户独立 hdc server（沿用）
├── deploy/
│   ├── Dockerfile
│   ├── docker-compose.yml
│   ├── frps.toml.fragment
│   └── Caddyfile
└── tests/                   # pytest：注册、票据、端口池、越权
```

**边界规则：** `routes/` 只做参数校验与响应组装；业务规则进 `tunnel.py` / `security.py`；`worker/` 不 import 任何 `routes/` 模块。

---

## 6. Web 前端设计

### 6.1 页面清单

| 路由 | 页面 | 关键元素 | 说明 |
| --- | --- | --- | --- |
| `/` | 登录 | 邮箱、密码、邀请码注册入口、免责声明链接 | 未登录唯一入口 |
| `/register` | 注册 | 邮箱、验证码（60s 冷却）、邀请码、密码×2、免责声明勾选 | 无用户名、无昵称 |
| `/disclaimer` | 免责声明 | 分节条文、版本号、返回 | 独立可访问，注册页内联摘要 |
| `/app` | 应用功能配置 | 分组卡片：作物与节奏 / 自动化开关 / 屏幕策略 / 通知 | 保存即生效，提示「下一轮自动生效」 |
| `/app/connect` | 连接 | 二维码（5 分钟倒计时）、刷新、状态徽标、吊销重绑 | 注册成功后自动跳此页 |
| `/app/download` | 下载 | 安卓 App 二维码、配置文件二维码、安装三步说明 | 两个二维码均为短链跳转，便于换包不改码 |

### 6.2 视觉与实现约束

- 移动优先单列布局，最大宽度 560px；深色底（沿用 `base.html` 的 `#05070f`），主色单色点缀。
- 不用前端框架、不用 CSS 框架：一个 `app.css`（约 300 行）+ 每页一个 `<script>`，总 JS 控制在 400 行内。
- 所有状态变更走 `fetch` + JSON，返回 `{ok, msg}`；页面不做乐观更新，避免与云端任务状态不一致。
- 二维码容器固定宽高比，加载失败显示「点击刷新」，不显示空白占位。

### 6.3 关键交互

**注册 → 连接（主链路）**

1. 输入邮箱 → 点「获取验证码」→ 按钮进入 60 秒倒计时（前端计时，后端仍校验）。
2. 填验证码、邀请码、密码 → 提交。失败时错误横幅置顶，**表单值不清空**（除密码）。
3. 成功 → 303 跳 `/app/connect`，二维码立即生成并开始 300 秒倒计时。
4. 页面每 3 秒轮询 `/api/v1/link/status`，状态机四态：`票据待扫 → 已绑定待上线 → 隧道在线 → 设备就绪`。前三态显示不同文案与图示，第四态显示绿色徽标。
5. 倒计时归零自动刷新票据；用户手动「重新生成」时旧票据立即失效。

**配置页**

- 每个开关立即 `PATCH /api/v1/config`，成功后底部浮出「已保存 · 下一轮生效」，2 秒内自动消失。
- 任务运行中修改配置不禁用控件，只提示生效时机（现有 `main.py` 的 `apply` 字段已实现该语义）。

**下载页**

- App 二维码指向短链 `/d/app`，配置文件二维码指向 `/d/conf`；两者都是 302，目标地址在 `app_settings` 可改，换包不必重印。
- 配置文件二维码内容为「票据式」而非明文 TOML，理由同上：拍走即失效。

---

## 7. 安卓端四模块

| 模块 | 职责 | 关键实现 | 对应后端 |
| --- | --- | --- | --- |
| 连接 | 扫码绑定、启动/停止隧道、显示通道状态 | 解析 `sfa://bind/<ticket>` → claim → 参数注入 frpc（内存态）→ 前台服务 + 无声音频循环 + 引导加入电池白名单 → 断线指数退避（1s 起，30s 封顶） | `POST /api/v1/bind/claim`、`GET /api/v1/link/status` |
| 配置 | 业务选项读写 | 复用同一份 `farm_settings` 语义（作物、间隔、屏幕策略、通知事件），本地不留副本，只做缓存 | `GET/PATCH /api/v1/config` |
| 启动 | 云端任务启停 | 按钮态由服务端状态驱动（idle/starting/running/stopping/stopped），点击后轮询至终态 | `POST /api/v1/task/start`、`/stop`、`GET /api/v1/task` |
| 日志 | 增量拉取 | 游标 `?cursor=<seq>`，服务端返回新增行与 `next_cursor`；本地只保留最近 300 行 | `GET /api/v1/logs` |

**保活三件套（缺一不可）：**

1. 前台服务 + 常驻通知（`FOREGROUND_SERVICE` + `POST_NOTIFICATIONS`）。
2. 无声音频循环播放：把音量置 0 的静音轨循环送入 `AudioTrack`，让系统判定为活跃媒体会话。
3. 引导用户关闭电池优化（`REQUEST_IGNORE_BATTERY_OPTIMIZATIONS` 跳转，不强弹）。

**不做**：不在 App 内保存明文的 server 地址与 token；不内置任何业务自动化脚本；不在 App 内解析日志业务语义。

---

## 8. 数据模型

```sql
users(id, email UNIQUE, password_hash, role DEFAULT 'user', status DEFAULT 'active',
      disclaimer_version, disclaimer_at, created_at, last_login_at)
invites(id, code UNIQUE, max_uses DEFAULT 1, used_count DEFAULT 0, expires_at,
        created_by, note, revoked_at, created_at)
verify_codes(email, purpose, code_hash, expires_at, tries, created_at, PRIMARY KEY(email,purpose))
tickets(id, ticket_hash UNIQUE, user_id, purpose, expires_at, used_at, created_at)
devices(id, user_id, name, platform DEFAULT 'android', token_hash UNIQUE,
        remote_port UNIQUE, frp_user, last_seen_at, revoked_at, created_at)
audit_log(id, actor_type, actor_id, action, target, ip, detail, created_at)
app_settings(key PRIMARY KEY, value)
-- 沿用：notify_channels、email_codes 合并进 verify_codes
```

规则：

- `devices.remote_port` 加 `UNIQUE`，端口分配在 `BEGIN IMMEDIATE` 事务内完成，冲突即回滚重试。
- 一个用户默认一台设备，`UNIQUE(user_id)` 收紧到「一用户一活动设备」，`revoked_at` 不为空时不参与唯一性约束。
- `farm_settings` 从 JSON 文件迁到 `app_settings`（key=`farm:<user_id>`），避免容器卷里散落小文件。

---

## 9. 数据安全与权限约束

### 9.1 威胁与对策

| 威胁 | 对策 |
| --- | --- |
| 二维码被他人拍摄 | 票据 300 秒单次有效；绑定即失效；已绑定设备重扫只返回原设备，不签发新令牌 |
| 凭据在页面/日志泄露 | 令牌与 token 一律不渲染；日志输出前统一掩码；`/api/v1/*` 响应不含 `frp_user` 之外任何 secret |
| 用户越权访问他人设备 | 所有 handler 从令牌解出 `user_id`，SQL 强制带 `user_id = ?`；禁止信任请求体里的 user_id |
| frpc 冒用端口 | frps `NewProxy` 回调校验 `remotePort` 是否属于该 `frp_user`，不匹配拒绝 |
| 暴力注册与撞码 | 邮箱维度滑动窗口：验证码 60s/次、每小时 5 次；验证码错 5 次失效；注册接口 IP 维度 20 次/小时 |
| 邀请码爆破 | 邀请码 12 位 base32（60 bit），hash 存储，比较用常量时间函数 |
| 会话固定 / CSRF | 登录成功轮换会话密钥；所有 POST 校验 `Origin`，仅放行白名单域名 |
| 明文传输 | 强制 TLS 由反代终止，容器内只监听 127.0.0.1；`Strict-Transport-Security` 1 年 |

### 9.2 权限矩阵

| 能力 | 未登录 | 普通用户 | 管理员 |
| --- | --- | --- | --- |
| 注册 / 登录 / 免责声明 | ✅ | ✅ | ✅ |
| 生成自己的连接二维码 | ❌ | ✅ | ✅ |
| 读写自己的配置、启停自己的任务、读自己的日志 | ❌ | ✅ | ✅ |
| 生成 / 吊销邀请码、查看用户列表 | ❌ | ❌ | ✅ |
| 修改 SMTP / 任务并发上限 | ❌ | ❌ | ✅ |

管理员身份是 `users.role`，不再是 `feat/web` 里 `SFA_ADMIN_EMAILS` 的邮箱白名单（邮箱白名单随环境变量漂移，迁移易出错）。

---

## 10. Docker 部署设计

### 10.1 镜像

- 基础：`debian:12-slim`。运行期依赖：`python3.12`、`tesseract-ocr`、`tesseract-ocr-chi-sim`、`tesseract-ocr-eng`、`ca-certificates`、`tini`。
- 非 root 运行：`useradd -u 10001 sfa`，`/data` 由卷挂载并 chown。
- 多阶段：`builder` 装 `build-essential` 编 wheel，`runtime` 只拷 `--no-cache-dir` 安装结果。目标体积 < 700 MB。
- `HEALTHCHECK` 打 `/healthz`；`ENTRYPOINT ["tini","--"]` 保证信号能传到 uvicorn。
- hdc 二进制通过构建参数注入（`ARG HDC_URL`），不入 git。

### 10.2 compose

```yaml
services:
  sfa-web:
    build: .
    network_mode: host          # 必须：要探 127.0.0.1:<remote_port>
    env_file: .env
    volumes:
      - /srv/sfa/data:/data
    restart: unless-stopped
    read_only: true
    tmpfs: ["/tmp"]
    security_opt: ["no-new-privileges:true"]
```

- 只监听 `127.0.0.1:8100`，对外由宿主机 Caddy/Nginx 反代并终止 TLS。
- 若坚持 bridge：必须把 `frps` 也放进同一 compose 网络并把探测地址改为服务名，代价是多一层跳转——不推荐。

### 10.3 frps 需同步调整的片段

```toml
bindPort = 7000

# 端口池收窄到业务区间，杜绝用户随便占用宿主机端口
allowPorts = [{ start = 10002, end = 10100 }]

# 每个用户独立的 frp_user，由 sfa-web 签发
[[httpPlugins]]
name = "sfa-auth"
addr = "http://127.0.0.1:8100/plugin/frps"
path = "/auth"
ops = ["Login", "NewProxy"]
```

配套：`/plugin/frps` 用共享 HMAC 秘钥校验请求来源；`Login` 返回该 `frp_user` 的允许端口，`NewProxy` 校验 `remotePort` 归属。

### 10.4 数据与备份

- 单卷 `/srv/sfa/data`：`sfa.db`、`users/<id>/`（任务日志、诊断图）、`assets/`。
- 每日 `sqlite3 .backup` 到 `/srv/sfa/data/backup/<date>.db`，保留 7 份；卷外再 rsync 一份。
- 升级流程：`docker compose build && docker compose up -d`；迁移在 `db.init()` 里幂等执行，失败即拒绝启动（不比 `feat/web` 的 `try/except pass`，那会掩盖迁移错误）。

---

## 11. 首批代码改造清单（P0）

| # | 任务 | 落点 | 验收 |
| --- | --- | --- | --- |
| 1 | 删除 Casdoor / WireGuard / Tailscale 全部代码与路由桩 | `webapp/app/casdoor.py`、`wg.py`、`tailscale.py`、`main.py` | `grep -ri "casdoor\|wireguard\|tailscale"` 无命中；服务可启动 |
| 2 | `config.py` 重写：仅保留 DB、DATA、SMTP、FRP、反代域名、并发上限 | `webapp/app/config.py` | 所有配置项可被 `.env` 覆盖，无硬编码 IP |
| 3 | 数据库层加 invites/tickets/devices/audit_log，`db.init()` 改严格迁移 | `webapp/app/db.py` | 空库与旧库均能一次建成；迁移失败抛错 |
| 4 | `security.py`：argon2、令牌签发/校验（hash 存储）、限流、Origin 校验 | 新增 | 单测覆盖：错误令牌、过期、越权 user_id |
| 5 | `tunnel.py`：端口池事务分配、每用户 frp_user、票据签发与核销、在线探测 | 由 `frp.py` 演进 | 并发 20 线程申请端口不重复；票据二次核销失败 |
| 6 | `/plugin/frps` 回调：Login / NewProxy 两算子 + HMAC | 新增 `routes/plugin.py` | 用 curl 模拟 frps 请求，越权端口返回拒绝 |
| 7 | 注册/登录/免责声明三页 + 邀请码核销 | `routes/auth.py` + 3 个模板 | 全链路手工验收：邀请码一码一用、过期失效 |
| 8 | `/app` 配置页（拆 `console.html`） | `routes/console.py` + 4 个片段 | 移动端 375px 宽度无横向滚动 |
| 9 | `/app/connect` 二维码页 + 状态轮询 | 同上 | 票据过期自动刷新；绑定后状态四态正确流转 |
| 10 | `/app/download` 两枚二维码 + 短链跳转 | 同上 | 改 `app_settings` 后二维码不变、目标变 |
| 11 | `/api/v1/*` 六个端点（claim/status/config/task/logs/unbind） | `routes/v1.py` | `pytest` 覆盖鉴权与游标分页 |
| 12 | `Dockerfile` + `docker-compose.yml` + `Caddyfile` + `frps.toml.fragment` | `webapp/deploy/` | 干净机器 `docker compose up -d` 后 `/healthz` 通 |
| 13 | 任务编排对齐 main：引入 `garden_orders` / `friend_harvest` / `dex_rewards` 等新模块 | `webapp/worker/runner.py` | 起一次真实任务，日志无 ImportError |
| 14 | 日志脱敏中间件 + 审计写入 | `app/security.py` | 日志中出现 token 形态字符串即测试失败 |

---

## 12. P0 待实测项（未验证前不得对外承诺）

1. **frpc 客户端运行环境与端口可达性。** 魔改 frpc 若跑在鸿蒙的安卓兼容层里，其 `127.0.0.1` 与宿主 hdc 端口是否互通，未经实测不能假设。判据：App 内 `connect 127.0.0.1:<hdc端口>` 成功且云端 `hdc tconn 127.0.0.1:<remote_port>` 能 `shell echo` 通。若不互通，退路是在同局域网用手机自身 IP 作为 `localIP`。
2. **frps 版本对 `httpPlugins` 的支持。** `Login`/`NewProxy` 算子与 `allowPorts` 语法需按实际部署版本核对；不支持时降级为「全局 token + 端口段隔离」，安全性下降一档，需在文档里明确告知。
3. **hdc 无线调试随机端口的自动发现。** App 能否在无 root 前提下枚举本机端口并识别 hdc 握手，未经实测；不可行则配置页保留一个「调试端口」输入框（这是唯一允许用户手工填的数值，且不属于服务端密钥）。

---

## 13. 里程碑

| 阶段 | 内容 | 完成标志 |
| --- | --- | --- |
| M1 | 清单 1–6 | 服务端可注册、可签发票据、端口池与 frps 回调通过单测 |
| M2 | 清单 7–11 | 手机浏览器完成注册 → 扫码绑定 → 改配置 → 起任务全流程 |
| M3 | 清单 12–14 | 干净机器一键部署，业务模块与 main 行为一致 |
| M4 | 安卓 App 四模块联调 | 真机扫码可用，保活 8 小时不掉线 |

---

## 附录：参考资料

- StarFriendAssistant 仓库，`main@60c2caf` 与 `feat/web@f0025cb`，`https://github.com/missyouling/StarFriendAssistant`（本文所有代码事实均出自此两处）。
- 项目内既有设计文档《手机连接器 App 技术方案（B 线）》，`webapp/docs/connector-app-plan.md`（反向隧道路线与技术选型的原始依据）。