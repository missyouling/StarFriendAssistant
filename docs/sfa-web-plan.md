# SFA-Web 改造方案（分支 `sfa-web`，v2）

> 状态：M1 + M2 已交付，M3 待开工。
> 基线：**纯 `main@60c2caf`**。`feat/web` 仅作为「frp 反向隧道连接思路」的参考，其代码、页面、表结构、逻辑一律不复用。
> 标注约定：**事实**条目可在仓库内对应文件核验；**判断**条目是技术主张，可被推翻；**待实测**条目未经真机/真服务验证，不得对外承诺。

---

## 1. 架构基线纠偏

v1 曾把 `feat/web` 的 `webapp/` 整体引入作为骨架，此路线已废弃。原因有三条：

1. `feat/web` 与 `main` 已经分叉，引入它的 `app.py` / `farm.py` 会挡住后续 `git merge main`。
2. 它的账号体系绑死 Casdoor、连接体系绑死 Tailscale/WireGuard，剥离成本高于重写。
3. 它的数据表围绕鸿蒙 hdc + WireGuard 设计，与「安卓 frpc 客户端」的目标形态不匹配。

**现行基线定义**

| 项 | 决定 |
| --- | --- |
| 业务代码 | 只读复用 `main` 的纯算法模块：`crops` `page_positions` `farm` `garden_orders` `garden_capture` `harvest_reminder` `garden_alerts` |
| 绝不加载 | `app.py`、`desktop_*.py`（依赖 PySide6 与桌面窗口句柄，容器里跑不了） |
| Web 层 | 全新建在 `sfa_web/`，与上游零耦合 |
| 上游同步 | 本分支不修改任何上游文件，`git merge main` 只可能带来新增文件，不产生冲突 |

`3e285c4` 引入的 `webapp/` 37 个文件已在本轮移除（见提交记录）。

---

## 2. 零侵入的目录结构

```
StarFriendAssistant/
├── app.py  farm.py  page_positions.py  …      ← main 原有文件，一字未改
├── docs/
│   └── sfa-web-plan.md                        ← 本方案（新增）
└── sfa_web/                                   ← 全部新代码，新增目录
    ├── app.py          FastAPI 装配（配置、建表、挂路由、安全响应头）
    ├── config.py       环境变量 → Settings，唯一写入口
    ├── db.py           建表 / 迁移 / q·q1·ex·tx / 审计
    ├── security.py     令牌摘要、签名会话、限流、同源校验
    ├── codes.py        邮箱验证码签发与核销
    ├── mailer.py       SMTP 与 console 两种投递模式
    ├── tunnel.py       端口池、票据、设备凭据、在线探测、frps 判定
    ├── features.py     应用功能配置白名单（含桌面端能力黑名单）
    ├── qr.py           服务端出 SVG 二维码
    ├── ui.py           模板渲染入口
    ├── admin.py        邀请码 / 用户 / 票据 管理命令
    ├── run.py          启动入口
    ├── routes/         auth · console · v1 · plugin_frps · links
    ├── adapter/        core.py · device.py · runner.py（唯一接触上游的地方）
    ├── templates/      base · login · register · disclaimer · connect · config · download
    ├── static/         app.css · auth.js · connect.js · console.js
    ├── deploy/         Caddyfile · frps 片段（要拷贝到宿主机的配置）
    ├── Dockerfile · docker-compose.yml · .env.example · pyproject.toml
    ├── scripts/        acceptance.sh（15 项端到端验收）
    └── tests/          51 个用例
```

### 与上游的接触面（唯一）

`sfa_web/adapter/core.py` 只做三件事：把仓库根目录加入 `sys.path`、懒加载模块、把失败原因翻译成可读信息。它不写、不 patch、不 monkey-patch 上游任何东西。

`/healthz?deep=1` 的实测输出证明这条通路成立：7 个模块全部加载成功，`app` 不在加载清单里。

### 改动点清单

| 上游文件 | 是否修改 | 说明 |
| --- | --- | --- |
| `app.py` / `farm.py` / `page_positions.py` / 其余业务模块 | 否 | 只 import |
| `requirements.txt` | 否 | Web 依赖单独放 `sfa_web/requirements.txt` |
| `.gitignore` | 否 | 运行数据用 `sfa_web/.gitignore` 局部忽略 |
| `README.md` / `AGENTS.md` | 否 | Web 说明写在 `sfa_web/README.md` |
| `docs/` | 仅新增一份 | 本文件 |
| `.dockerignore` | 新增 | 仓库根新增，仅约束构建上下文，不改任何既有文件 |
| `.github/workflows/sfa-web-ci.yml` | 新增 | 与上游 `sync-supporters-to-gitee.yml` 并存，只监听 `sfa-web` 分支 |

结论：**当前零改动，只有三处新增文件落在 `sfa_web/` 之外**（`docs/` 一份文档、`.dockerignore`、CI 工作流），且都不参与上游代码路径。

---

## 3. 技术选型

| 决策点 | 结论 | 理由 | 代价 |
| --- | --- | --- | --- |
| Web 框架 | FastAPI 0.115.6 + Jinja2 SSR | 6 个页面、交互轻；无 Node 构建链；镜像小 | 复杂交互要手写原生 JS（三个脚本约 150 行） |
| 数据库 | SQLite WAL | 单机写少读多；事务用 `BEGIN IMMEDIATE`；`PRAGMA user_version` 做迁移 | 多实例需换库，故数据访问只暴露 `q/q1/ex/tx` |
| 会话 | itsdangerous 签名 Cookie | 无状态、重启不掉线；`HttpOnly + SameSite=Lax + Secure` | 撤销靠 `users.session_ver` 自增 |
| 账号模型 | **无密码**，邮箱验证码登录 | 与「仅邮箱 + 验证码 + 邀请码」一致，少一处可被撞库的口令 | 邮箱失守即账号失守；用冷却、次数上限、IP 限流补偿 |
| App 鉴权 | 独立 Bearer（`device_token`） | 可单设备吊销，权限面小于用户会话 | 客户端必须安全存储，不落明文 |
| 令牌存储 | SHA-256 摘要 + 常量时间比较 | 库被读走无法复用 | 无法「找回」，只能轮换 |
| 二维码内容 | 一次性票据 `sfa://bind/<t>` | 300 秒、单次有效；拍走即刻失效 | 刷新即换票，用户需重扫 |
| frps 鉴权 | httpPlugins（Login + NewProxy） | 每设备独立密钥 + 端口归属校验 | 依赖 frps 版本能力（见第 11 节） |
| 容器网络 | `network_mode: host` | 必须探测宿主机 frps 开的 `127.0.0.1:<port>` | 与宿主机端口空间共享，需约定只监听 loopback |

---

## 4. 数据模型（已落地）

```sql
users(id, email UNIQUE, role, status, session_ver, disclaimer_version, disclaimer_at,
      created_at, last_login_at)
invites(id, code UNIQUE, max_uses DEFAULT 1, used_count DEFAULT 0, expires_at,
        created_by, note, revoked_at, created_at)
invite_uses(id, invite_id, user_id, created_at, UNIQUE(invite_id, user_id))
verify_codes(email, purpose, code_hash, expires_at, tries, created_at, PK(email,purpose))
tickets(id, ticket_hash UNIQUE, user_id, purpose, expires_at, used_at, created_at)
devices(id, user_id, name, platform, token_hash UNIQUE, secret_hash, frp_user UNIQUE,
        remote_port UNIQUE, local_ip DEFAULT '127.0.0.1', hdc_port NULL,
        last_seen_at, revoked_at, created_at)
audit_log(id, actor_type, actor_id, action, target, ip, detail, created_at)
app_settings(key PRIMARY KEY, value)
```

三条约束值得单独说明：

- `CREATE UNIQUE INDEX devices_one_active_per_user ON devices(user_id) WHERE revoked_at = 0`：一用户一活动设备；历史设备保留行但让出唯一性。
- `remote_port` 加 `UNIQUE`，配合 `BEGIN IMMEDIATE` 事务内「取空闲端口 → 插入」，并发注册不撞号。
- `local_ip` 与 `hdc_port` 按你的要求预留：前者默认 `127.0.0.1`，后者可空，等真机联调后再填。

---

## 5. Web 前端设计

### 5.1 页面清单

| 路由 | 页面 | 关键元素 | 状态 |
| --- | --- | --- | --- |
| `/` | 登录 | 邮箱、验证码、获取验证码（60s 冷却）、注册入口 | 已实现 |
| `/register` | 注册 | 邮箱、验证码、邀请码、免责声明勾选 | 已实现 |
| `/disclaimer` | 免责声明 | 八节条文、版本号、确认按钮 | 已实现 |
| `/app/connect` | 连接 | 服务端渲染二维码、300s 倒计时、状态徽标、最近心跳、重生成 | 已实现 |
| `/app/config` | 应用功能配置 | 运行参数、通知开关（仅邮件） | M2 |
| `/app/download` | 下载 | 安卓 App 二维码、配置文件二维码 | M2 |

### 5.2 交互要点

1. **注册 → 连接**：注册成功 303 跳 `/app/connect`，页面当场签发新票据并渲染二维码；倒计时归零自动刷新（`connect.js`）。
2. **状态轮询**：`connect.js` 每 3 秒打 `/app/status`，徽标在「等待手机上线 / 在线」之间切换，不整页刷新。
3. **二维码不含秘密**：页面 HTML 里既没有 `sfa://` 原文，也没有端口与 token —— 票据只存在于 SVG 像素中。验收脚本第 5 步对此有断言。
4. **错误呈现**：表单失败时错误横幅置顶，邮箱与邀请码回填。
5. **无前端框架**：`app.css` 约 200 行 + 三个独立脚本；CSP 为 `script-src 'self'`，因此不存在任何内联脚本。

---

## 6. 安全与权限

### 6.1 已实施的约束

| 威胁 | 对策 | 代码位置 |
| --- | --- | --- |
| 二维码被拍 | 票据 300 秒 + 单次核销；签发时作废该用户未用的旧票据 | `tunnel.issue_ticket` / `tunnel.claim` |
| 令牌在库内泄露 | 只存 SHA-256；比较用 `hmac.compare_digest` | `security.digest` / `matches` |
| 暴力注册 | 验证码 60 秒冷却、每小时 5 次；注册接口 IP 20 次/小时 | `codes.issue` / `routes/auth.py` |
| 验证码爆破 | 6 位数字、10 分钟有效、错 5 次作废、成功即删 | `codes.verify` |
| 邀请码爆破 | 12 位 base32（去 I/O/0/1），一码一用，可吊销 | `admin.new_invite` |
| 端口冒用 | `NewProxy` 回调校验 `remote_port` 是否属于该 `frp_user` | `tunnel.plugin_new_proxy` |
| 越权访问他人设备 | 用户身份只从会话令牌解析，SQL 强制带 `user_id` | `routes/deps.py` |
| 跨站提交 | 写操作校验 `Origin`，只放行 `SFA_PUBLIC_URL` 与本站 | `security.origin_ok` |
| 会话固定 | 退出登录时 `session_ver + 1`，旧 Cookie 立即失效 | `routes/auth.py` |
| 明文传输 | 容器只监听 `127.0.0.1`，TLS 由反代终止，HSTS 一年 | `deploy/Caddyfile` |
| 页面被嵌 | `X-Frame-Options: DENY` + `frame-ancestors 'none'` | `app.py` |
| 缓存泄露 | `/app/*`、`/api/*` 强制 `no-store` | `app.py` 中间件 |

### 6.2 权限矩阵

| 能力 | 未登录 | 普通用户 | 管理员 |
| --- | --- | --- | --- |
| 注册 / 登录 / 读免责声明 | 是 | 是 | 是 |
| 生成自己的二维码、重绑设备 | 否 | 是 | 是 |
| 读写自己的配置、启停任务、读日志 | 否 | 是 | 是 |
| 生成 / 吊销邀请码、用户列表 | 否 | 否 | 是 |
| 改 SMTP、改并发上限 | 否 | 否 | 是 |

管理员身份落在 `users.role`，不再使用环境变量邮箱白名单——白名单会随部署漂移，迁移时最容易出错。

---

## 7. 业务功能裁剪：仅保留邮件通知

`main` 的 WOL 手机提醒、Push Kit 备用推送、悬浮窗、屏幕常亮，在 Web 版**全部停用**，实现方式是「显式黑名单 + 白名单过滤」，而不是靠前端不显示：

- `features.LEGACY_DISABLED` 列出 `wol_`、`push_kit`、`harmony_push`、`overlay`、`screen_awake`、`tailscale`、`wireguard` 前缀；
- `features.sanitize()` 命中前缀直接抛错，未知键被丢弃，越界整型被夹到区间；
- `GET /api/v1/meta` 只返回 `notify_channels: ["email"]`，安卓端据此渲染，不会出现已停用的渠道；
- 测试 `test_legacy_desktop_features_rejected` 与 `test_meta_reports_email_only_notifications` 锁住这两条。

配置白名单的 12 个键，每一个都在 `features.RUN_ITEMS` 的 `source` 字段标注了它在 `main` 里的消费位置（`FarmRunner.__init__` 或 `live_setting('...')`），避免凭空造参数。

---

## 8. Docker 部署设计

### 8.1 镜像

- 两阶段构建：`builder` 编 wheel，运行镜像不带编译器。
- 运行期依赖：`tesseract-ocr` + `chi-sim` + `eng` 语言包（`main` 的 OCR 链路刚需）、`tini`。
- 非 root（uid 10001）、`read_only: true`、`no-new-privileges`、`PYTHONDONTWRITEBYTECODE=1`。
- 健康检查打 `/healthz`；`?deep=1` 才会加载业务核心（约 1 秒，不进探针）。
- **hdc 不进镜像**（实测镜像内无 `hdc`，`tesseract` 在 `/usr/bin/tesseract`）。集成方式二选一：
  1. 推荐：宿主机准备 `/opt/sfa/bin/hdc`，compose 只读挂载到 `/usr/local/bin/hdc`，`SFA_HDC=/usr/local/bin/hdc`。
  2. 可选：`docker build --build-arg HDC_URL=<内网地址>/hdc` 构建期注入（Dockerfile 已支持）。
- `libusb-1.0-0` 已加入镜像：hdc 即使只用 TCP，加载阶段也会解析 libusb 符号。
- Linux 版 hdc 的来源（事实依据：上游 `feat/web` 的 `install_hdc_arm.sh`）：华为官方 SDK 包
  `https://repo.huaweicloud.com/harmonyos/os/5.0.1-Release/ohos-sdk-windows_linux-public.tar.gz`
  内的 `linux/toolchains-linux-x64-5.0.1.111-Release.zip` → `toolchains/hdc`。
  该包约 2.5 GB，且 hdc 是 **x86_64** 二进制；在 ARM 主机上上游用 `qemu-user-static` 转译运行。

### 8.2 编排

`deploy/docker-compose.yml`：`network_mode: host`、`env_file: .env`、`/srv/sfa/data:/data`、`restart: unless-stopped`、日志轮转 3×10MB。

### 8.3 frps 需同步的片段

`deploy/frps.toml.fragment` 给出三件事：`allowPorts` 收窄到与端口池一致、`[[httpPlugins]]` 指向 `http://127.0.0.1:8100/plugin/frps`（`ops = ["Login","NewProxy"]`）、可选自定义头与 `SFA_FRP_PLUGIN_TOKEN` 对齐。

### 8.4 备份与升级

- 每日 `sqlite3 /data/sfa.db ".backup /data/backup/<date>.db"`，保留 7 份，卷外再同步一份。
- 迁移在 `db.init()` 内幂等执行；`user_version` 高于代码版本时**拒绝启动**，避免降级踩坏数据。

---

## 9. M1 交付清单

| # | 交付物 | 验收方式 |
| --- | --- | --- |
| 1 | `sfa_web/` 独立骨架（11 个模块 + 4 个路由包） | `python -m sfa_web.run` 起得来 |
| 2 | 数据库 8 张表 + 幂等迁移 | `user_version=1`；空库一次建成 |
| 3 | 邮箱验证码（冷却、次数、作废） | 单测 + 验收脚本第 3 步 |
| 4 | 邀请码注册（一人一码、可吊销、可批量） | `test_invite_is_single_use` |
| 5 | 登录 / 退出 / 免责声明确认 | `test_login_with_code_after_logout` |
| 6 | 绑定票据签发与兑换（单次、轮换令牌） | 验收脚本第 7、8 步 |
| 7 | 端口池（区间可配、事务分配、UNIQUE 兜底） | `test_port_pool_exhaustion_blocks_registration` |
| 8 | frps 回调 Login / NewProxy（含共享令牌） | 验收脚本第 9、10 步 + 6 个单测 |
| 9 | 连接页（服务端 QR、倒计时、状态轮询） | 浏览器实测 + `test_console_page_hides_secret_material` |
| 10 | Docker 编排 + frps 片段 + Caddyfile | `docker compose config` 校验；真机构建待你侧执行 |
| 11 | 37 个 pytest 用例 | `pytest sfa_web/tests` 全绿 |
| 12 | 15 项端到端验收脚本 | `bash sfa_web/scripts/acceptance.sh` |

---

### 8.5 持续集成

`.github/workflows/sfa-web-ci.yml` 只在 `sfa-web` 分支上触发：

1. `test` 任务：Python 3.11 + `requirements-dev.txt`，先 `ruff check sfa_web`，再 `pytest sfa_web/tests -q`。
2. `docker` 任务（依赖 test 通过）：Buildx 构建，GHA 缓存，推送 `ghcr.io/missyouling/starfriendassistant-web`，标签 `sfa-web` 与 `sha-<7位>`。

镜像实测体积 941 MB（python:3.11-slim + tesseract 中英文包 + opencv-headless + 仓库素材），后续若需瘦身，优先拆出素材体积而不是裁依赖。

---

## 10. M2 交付清单

| # | 交付物 | 验收方式 |
| --- | --- | --- |
| 1 | `adapter/device.py`：hdc 驱动，接口对齐上游 `app.Device` | 51 个用例中的任务编排用例；真机联调属 M3 |
| 2 | 每用户独立 hdc server（`OHOS_HDC_SERVER_PORT` = 基数 + user_id） | `adapter/runner.py:TaskManager.start` |
| 3 | 任务启停与子进程回收（stop → close → join） | `test_manager_runs_and_stops` 断言 `closed is True` |
| 4 | 并发上限与重复启动语义 | `test_manager_rejects_duplicate_start` |
| 5 | 增量日志与 SSE 日志流 | `/api/v1/logs`、`/api/v1/logs/stream` |
| 6 | `/app/config`：白名单渲染 + 保存 + 任务面板 | `test_config_page_hides_wol_and_push` |
| 7 | `/app/download`：下载码 + 一次性配对码 | `test_download_page_exposes_no_secrets`（断言两个 SVG 且无 `frp`/`remote_port`） |
| 8 | `/d/app` 短链 | `test_download_short_link` |
| 9 | 双端鉴权统一（Cookie 与 Bearer 同一份数据） | `test_device_bearer_can_read_config` |
| 10 | 会话 14 天、验证码每日上限 | `config.py` / `codes.py`，见第 6 节 |
| 11 | CI 与容器构建在远程 VM 实跑 | VM 上 `ruff` 全绿、`pytest` 51 passed、`docker build` 成功、容器 `/healthz` 通 |

---

## 11. 后续（M3 / M4）

| 阶段 | 内容 |
| --- | --- |
| M3 | 安卓客户端四模块联调（连接 / 配置 / 启动 / 日志）、虚拟音频保活、真机 8 小时不掉线；`adapter/device.py` 与真实 hdc 的首次联调 |
| M4 | 多实例化（SQLite → Postgres、限流 → Redis）、告警与巡检 |

---

## 12. 门禁实测结论（2026-12-15，VM 实测）

### 12.1 frps 的 httpPlugins：**支持，可用为主方案**

在 VM 上用官方 `frp v0.72.1` 起临时 frps + frpc，指向容器内的 sfa-web，三项用例全部符合预期：

| 用例 | 结果 | 证据 |
| --- | --- | --- |
| 正确设备凭据 + 自己的端口 | 通过 | frpc `login to server success` / `start proxy success`；经 `127.0.0.1:10500` 取到 sfa-web 的 `/healthz` JSON |
| 错误设备密钥 | 拒绝 | frpc 报 `login to the server failed: 凭据无效`（服务端 reject_reason 原样透传） |
| 越权占用他人端口（10507） | 拒绝 | frpc 报 `start error: 端口不属于该账号`，且该端口未监听 |

实测暴露的两个协议细节（已修）：

1. `NewProxy` 的 `content.user` 是**对象**（`{user, metas, run_id}`），不是字符串；直接 `str()` 会把密钥写进审计。已改为只取用户名字段。
2. `[[httpPlugins]]` **不支持自定义请求头**（`headers`/`header`/`httpHeaders` 均报 unknown field），因此 `SFA_FRP_PLUGIN_TOKEN` 在 frps 0.72 上无法启用；插件鉴权改为「只监听 127.0.0.1 + 反代 404 `/plugin/*`」。若 frps 与 sfa-web 跨机部署，必须让插件端口不对外。

另：`log.*` / `auth.*` 这类顶级键必须写在 `[[httpPlugins]]` **之前**。写在数组表之后会被 TOML 归入该表，frps 报 `unknown field "log"`——这是我第一次实测时的误判，现已纠正（frps 本身支持 log 配置）。

**第二条实测补充（部署前发现）**：`auth.token` 与 `httpPlugins` 是**叠加**而非替代。frps 只要保留 `auth.token`，客户端就必须同时带全局 token，否则报 `token in login doesn't match token from configuration`；两样都带则正常上线。因此 `claim` 响应同时下发 `token`（来自 `SFA_FRP_TOKEN`）与设备密钥，另有 `tls` 字段对应 frps 的 `transport.tls.force`。

配置片段见 `sfa_web/deploy/frps.toml.fragment`（可直接 `frps verify -c` 校验）。

### 12.2 Linux 版 hdc：**镜像内没有，按挂载方案集成**

实测 `docker run --rm sfa-web:m2 which hdc` → 无；`tesseract` 已在 `/usr/bin/tesseract`。
Dockerfile 已加 `libusb-1.0-0`、`curl`、可选的 `HDC_URL` 构建参数与 `SFA_HDC` 默认值；
compose 里保留一行注释掉的只读挂载。`/healthz?deep=1` 现在会返回 `tools.hdc`、`tools.tesseract` 与 `ready_for_task`，缺 hdc 时不会让整体探针失败，只把 `ready_for_task` 置 false。

---

## 13. 待实测项（优先于对外承诺）

1. ~~**frps 的 `httpPlugins` 支持度**~~：已在 frp 0.72.1 实测通过，见 12.1；现网若是更老版本（<0.52 无 TOML 插件配置）才需要切 `SFA_FRP_AUTH_MODE=legacy`，切换前请先 `frps verify` 确认语法。
2. **魔改 frpc 的 loopback 可达性**：若客户端跑在鸿蒙的安卓兼容层里，`127.0.0.1` 未必能到宿主 hdc 端口。`devices.local_ip` 已预留，可改成手机自身 IP 兜底。
3. **hdc 随机端口自动发现**：无 root 前提下能否枚举并识别 hdc 握手尚未验证；不可行则由客户端配置页手填，写入 `devices.hdc_port`。

---

## 参考资料

- StarFriendAssistant 仓库，`main@60c2caf`，`https://github.com/missyouling/StarFriendAssistant`（本文事实性描述均出自该提交）。
- 本仓库既有设计文档《手机连接器 App 技术方案（B 线）》，`webapp/docs/connector-app-plan.md`（位于 `feat/web` 分支，反向隧道优于 VPN 的原始论证）。