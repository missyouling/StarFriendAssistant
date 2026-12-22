# 星空助手 · 云端 Web 控制台 + 鸿蒙原生 App（双通道）

> 基于上游开源项目 [StarFriendAssistant](https://github.com/weiv123/StarFriendAssistant) 二次开发。
> 本分支（`sfa-harmony`）把原本的 Windows 桌面版重构成 **云端 Web 控制台 + 鸿蒙原生 App / FRP 助手双通道**：
> 手机端只负责隧道与长时保活，服务端（FastAPI + SQLite）集中完成截图识别、自动种植、订单清点、内容审核、远程升级与多账号隔离。

---

## 一、项目定位与核心优势

- **彻底脱离电脑 · 云服务器免费托管**：无需 24 小时开机挂机，无需自备服务器或折腾本地环境；一次设置，云端持续托管，手机熄屏待机也能按时唤醒收获。
- **纯公益 · 免费服务**：不收费、无广告、无套路，只为鸿蒙星空花友提供省心稳定的托管与交流平台。
- **安全与隐私**：
  - 不索取任何华为账号 / 游戏账号密码，全程仅在手机已登录的「鸿蒙星空」界面内运行；
  - 用户调试隧道端口仅在服务器回环监听，公网不可直连；
  - 敏感配置静态加密（`enc:v1:`）；聊天图片自动剥离 EXIF 位置信息并 3 天自动清理；随机古诗匿名昵称保护真实身份；
  - 手机端随时关闭无线调试 / 控制台一键解绑即可毫秒级切断连接；
  - 严格 CSP（零内联脚本）、HDC 参数白名单、管理员密码仅存 PBKDF2-SHA256 哈希，不保存明文。
- **双主题 Apple 设计语言**：晴昼浅色 / 暗夜深色 / 自动日夜三态，Web 与 App 主题、通知偏好、外观开关双向同步（规范见 [`docs/DESIGN_SYSTEM.md`](docs/DESIGN_SYSTEM.md)）。
- **站内花友社区**：聊天交流支持总群、好友裂变小群、引用回复、`@成员`、图片与表情；具备禁言、防刷屏限频、敏感词过滤与图片内容审核。
- **双端协同**：Web 控制台（服务状态 / 自动种植 / 识别与定位 / 聊天 / 日志 / 设置 / 用户管理）与鸿蒙原生客户端（连接 / 种植 / 采集 / 日志 / 设置）共用同一套 `user_settings` 与任务状态。

---

## 二、技术原理

```
手机（鸿蒙 NEXT）
   ├─ 无线调试 hdc 端口（本机 127.0.0.1:42555，可自定义）
   ├─ frpc（通道 B：应用市场 frp 助手；通道 A：App 内置 Go frpc 桥接）
   │     └─ 长任务保活（音频 / 定位）+ TunnelWatchdog 35s 探测与退避重连
   ▼
云端服务器（Docker）
   ├─ frps（bindPort 10001，allowPorts 10002–10501，HTTP 插件鉴权回调 sfa-web）
   ├─ sfa-web（FastAPI + SQLite + WebSocket，监听 127.0.0.1:8100）
   │     ├─ hdc 客户端 → 通过 127.0.0.1:<remote_port> 远程控制手机
   │     ├─ OpenCV 模板 / 几何识别 + OCR（tesseract）→ 花园地块、作物栏、订单、倒计时
   │     ├─ 云端视觉模型（主模型 + 备用兜底）按需补定位与图片合规审核
   │     ├─ 调度器（并发 1–50）+ 对账器（期望状态自愈）+ 三层优先级避让
   │     └─ 通知（SMTP）+ S3/本地聊天媒体 + 远程升级包管理
   └─ 反代 / Cloudflare Tunnel（可选）→ 对外 HTTPS
```

1. **无线调试 + `frp` 内网穿透**：`frps` 入口 `bindPort = 10001`；每台设备分配 `10002–10501` 池内唯一 `remote_port`。手机端 `frpc` 把本机无线调试 `hdc` 端口映射到该端口；`frps` 的 `httpPlugins` 把 `Login` / `NewProxy` 回调 `sfa-web` 的 `/internal/frp-auth` 做逐设备凭据校验。
2. **`hdc` 远程控制**：服务端通过 `Device` 适配器执行截图、点击、滑动、上滑解锁、`aa start/force-stop`、熄屏/亮屏等；所有 `hdc` 参数走白名单校验，拒绝 `rm -rf`、重定向、管道、命令替换等注入写法。
3. **识别与自动种植**：OpenCV 完成地块网格 / 作物栏 / 订单 / 图标的模板与几何识别，OCR 读取倒计时；原生识别失败时按需调用**云端视觉模型**（兼容 OpenAI `/chat/completions`，支持主模型 + 备用模型自动兜底）。
4. **鸿蒙长任务保活**：App 侧用音频 / 定位长时任务与 `TunnelWatchdog` 保持隧道在线，35 秒阈值探测 + 5→15→30→60 秒退避重连；服务端保存「期望运行状态」（`farm_desired_state`），服务重启 / 隧道短断后自动续种。
5. **三层优先级调度（用户操作 > HDC 主动调试 > 自动任务）**：
   - 自动任务从等待期唤醒 / 接管手机前，先只读电源状态（`hidumper -s PowerManagerService -a -s`，仅 `AWAKE` 才算真实亮屏）再读 `dumpLayout` 前台做**双重判定**：仅当**屏幕真实点亮且前台是桌面（`com.ohos.sceneboard`）/ 系统 UI / 锁屏 / 星空助手 / 星空元服务之外的应用**时，才判定用户正在使用手机，写入日志并延后复查（默认 180 秒，可配置），**绝不强行拉起、点击或熄屏**，不计任务异常、不发告警邮件；熄屏 / 休眠（`INACTIVE` / `SLEEP` / `DOZE` / `AOD`）或探测失败均直接放行（fail-open），绝不把任务卡在避让里；
   - 管理员 / 用户触发设备体检、页面基准识别、手动标记四角、采集播种图标、模板读取等主动 HDC 操作时，声明设备级高优先级租约，自动任务检测到活跃租约自动等待，不与调试争抢同一条 `hdc` 连接。
6. **内容安全**：聊天按用户滑动窗口限频（文本 10 秒 5 条 / 每分钟 20 条、重复内容拦截、图片每分钟 5 张，管理员豁免）；图片上传流式限长 + 魔数 + Pillow 校验（仅 JPG/PNG/WEBP/GIF）；敏感词过滤；图片内容审核支持「复用视觉模型」与「外部 NSFW/审核 API」两种模式，违规图片不落盘、不上传 S3、不广播。

---

## 三、架构与模块清单

```
StarFriendAssistant/
├─ sfa_web/                     Web 控制台与后端（FastAPI + Jinja2 + 原生 JS）
│  ├─ app.py                    应用装配、安全响应头（CSP）、维护中间件、静态与路由挂载
│  ├─ routes/                   auth / console / v1 / recognition / calibrate / chat / settings
│  │                             / maintenance / onboarding / app_upgrade / plugin_frps / avatar / cf_monitor / links
│  ├─ adapter/                  设备适配层：device（hdc 命令/截图/布局）、power（亮熄屏/解锁）、
│  │                             runner（任务编排/等待唤醒）、core（动态加载 farm_core）
│  ├─ farm_core/                从上游移植的种植 / 识别引擎（OpenCV、OCR、几何校准、订单、视觉模型调用）
│  ├─ chat.py / chat_guard.py   聊天数据层（房间/消息/媒体）与防刷屏限频、敏感词、图片审核
│  ├─ device_guard.py           手机操作三层优先级：用户使用中探测 + HDC 调试租约 + 避让等待
│  ├─ cloud_vlm.py              云端视觉模型客户端（主模型 → 备用模型自动兜底）
│  ├─ system_settings.py        系统设置（VLM 主备 / 聊天安全 / 邮件 / 注册策略 / 维护 / 页脚等）
│  ├─ user_settings.py          用户设置（调试端口、保活、通知订阅、主题、侧边栏开关）
│  ├─ moderation.py             封禁 / 启封与聊天禁言（时长、永久、到期自动解禁）
│  ├─ footer_html.py            站点自定义页脚 HTML/CSS 安全清洗（剥离脚本与事件属性）
│  ├─ tunnel.py / reconciler.py 隧道状态、期望状态自愈、frps 插件鉴权
│  ├─ scheduler.py              并发排队调度（三色负载、唤醒错峰）
│  ├─ notifier.py / mailer.py   邮件通知（验证码、任务报告、维护通知等）
│  ├─ s3_storage.py / storage.py 聊天媒体与识别样本存储（S3 / 本地）
│  ├─ db.py                     SQLite 结构与幂等迁移（当前 Schema 版本 15）
│  ├─ templates/                Jinja2 页面（base / login / register / status / farm / chat / settings / about …）
│  ├─ static/                   theme.css（设计 Token）/ app.css / auth.css / about.css / *.js
│  ├─ assets/                   内置识别模板、作物样本、页面基准图
│  ├─ deploy/                   frps.toml.fragment / Caddyfile
│  └─ tests/                    pytest 用例（Gate 各轮验收覆盖）
├─ sfa_harmony/                 鸿蒙原生 App（ArkUI / ArkTS + Go frpc 桥接）
│  └─ entry/src/main/ets/       pages（Index）、view（ConnectTab / SettingsPage / LogsTab 等）、
│                               service（TunnelBridge / TunnelWatchdog / ApiClient / Credential …）、model
├─ sfa_android/                 Android 侧历史兼容工程（非主链路）
├─ deploy/                      deploy.sh（VPS 热部署）、frps.toml、frps.toml.example、resign_hap.sh
├─ docs/                        DESIGN_SYSTEM.md（Apple 设计规范）、manual/、sfa-web-plan.md
├─ tools/                       headless（无头验收脚本）、icon、phone
├─ docker-compose.yml           sfa-web + frps 同机编排（host 网络）
├─ .env.example                 环境变量样例（含全部必填 / 可选变量）
├─ scripts_deploy.sh            本地一键热部署脚本（git push → VPS 拉取 → 重启）
└─ README.md
```

### 核心数据流

- **请求 / 页面**：`routes/console.py` 渲染 Jinja2 模板；`ui.py` 统一注入站点名、主题、维护状态、页脚、侧边栏开关；所有页面静态资源带内容哈希防缓存。
- **任务**：`/api/v1/task/start` → `TaskManager.start` → 每用户独立线程 `adapter/runner.py` → 设备适配器 + `farm_core` 状态机 → 日志写入每用户 500 条环形缓冲（`log_ring.py`）→ Web / App 通过 `/api/v1/logs` 与 WebSocket 读取。
- **聊天**：`/api/v1/chat/*` + `/ws/chat`；消息落库 `chat_messages`，未读游标与红点走 WebSocket 推送；图片经 `save_upload` 校验 / 审核后写 S3 或本地 `/data/chat_media/`。
- **用户设置同步**：`PATCH /api/v1/settings/user` 字段级合并 + revision 自增，EventBus 广播 `user_settings_updated`，Web 主题 / 开关与 App 设置页实时联动。

---

## 四、完整部署指南

### 4.1 前置条件

- Linux 服务器（建议 2C4G 起），已安装 Docker 与 Docker Compose 插件；
- 一个可解析到服务器的域名（用于 HTTPS 与二维码 / 回跳）；
- 宿主机准备 Linux 版 `hdc`（不打包进镜像），只读挂载到容器 `/usr/local/bin/hdc`；
- 可选：Cloudflare 账号（Cloudflare Tunnel）或 Caddy / Nginx（反代 HTTPS）。

### 4.2 获取代码与配置

```bash
git clone -b sfa-harmony https://github.com/missyouling/StarFriendAssistant.git
cd StarFriendAssistant
cp .env.example .env
# 编辑 .env：至少填写 SFA_SECRET_KEY / SFA_PUBLIC_URL / SMTP 参数 / SFA_FRP_SERVER
python3 -c "import secrets;print(secrets.token_urlsafe(48))"   # 生成 SFA_SECRET_KEY
```

`deploy/frps.toml` 默认与 `.env.example` 对齐（入口 `bindPort = 10001`，端口池 `10002–10501` 共 500 个）：

```toml
bindPort = 10001
proxyBindAddr = "127.0.0.1"
allowPorts = [{ start = 10002, end = 10501 }]
log.to = "/var/log/frps.log"
transport.tls.force = true

[[httpPlugins]]
name = "sfa-auth"
addr = "http://127.0.0.1:8100"
path = "/internal/frp-auth"
ops = ["Login", "NewProxy"]
```

> 约束：`SFA_FRP_PORT_START` / `SFA_FRP_PORT_END` 必须与 `allowPorts` 完全一致；**`10001` 不要并入 `allowPorts`**，避免与控制入口冲突。

### 4.3 启动

```bash
docker compose up -d --build
curl -s http://127.0.0.1:8100/healthz     # {"ok":true,"db_version":15,...}
```

两个容器都使用 `host` 网络：`sfa-web` 需要探测 `127.0.0.1:<remote_port>` 判断隧道在线，`frps` 的 `httpPlugins` 鉴权插件回调 `http://127.0.0.1:8100/internal/frp-auth`，都要求回环可达。
**数据持久化**：`sfa-web` 容器以只读根文件系统运行，数据卷 `./data:/data`（SQLite、聊天媒体、识别样本、安装包与发布目录）、`./data/hdc-home:/home/sfa`（hdc RSA 密钥，务必持久化）。

### 4.4 反向代理 / Cloudflare Tunnel

`sfa-web` 仅监听 `127.0.0.1:8100`，公网入口二选一：

**方案 A：Cloudflare Tunnel（推荐，无需放行 80/443）**

```yaml
# /etc/cloudflared/config.yml
tunnel: <your-tunnel-id>
credentials-file: /root/.cloudflared/<your-tunnel-id>.json
ingress:
  - hostname: sfa.example.com
    service: http://127.0.0.1:8100
  - service: http_status:404
```

```bash
cloudflared tunnel run <your-tunnel-name>
```

**方案 B：Caddy / Nginx 反代到 `http://127.0.0.1:8100`**（转发 `Host`、`X-Forwarded-For` / `X-Real-IP`，并开启 WebSocket Upgrade）。

### 4.5 防火墙安全原则

| 端口 | 用途 | 公网是否放行 |
| --- | --- | --- |
| `10001/tcp` | frps 控制入口（`bindPort`） | **唯一必须放行** |
| `10002–10501/tcp` | 每设备内部代理端口池（`proxyBindAddr = 127.0.0.1`） | **否**（仅回环） |
| `8100/tcp` | sfa-web HTTP（仅 `127.0.0.1`） | **否** |
| `80/443/tcp` | 仅当你用 Caddy/Nginx 直接对外时 | 可选 |

> 公网安全基线：除 `10001/tcp` 外不开放任何 frp / Web 端口；端口池 `10002–10501` 与 `8100` 严禁对公网暴露。

---

## 五、`.env` 环境变量与核心配置

### 5.1 必填 / 常用变量（与 `.env.example` 对齐）

| 变量 | 默认 / 示例 | 说明 |
| --- | --- | --- |
| `SFA_SECRET_KEY` | 无（必填） | 会话签名密钥；`secrets.token_urlsafe(48)` 生成 |
| `SFA_PUBLIC_URL` | `https://sfa.example.com` | 对外访问地址（二维码、邮件回跳） |
| `SFA_MAIL_MODE` | `smtp` | `smtp` 生产 / `console` 本地验收（写 `/data/mail.log`） |
| `SFA_SMTP_HOST` / `SFA_SMTP_PORT` / `SFA_SMTP_TLS` | `smtp.example.com` / `465` / `ssl` | SMTP 主机、端口、加密方式（`ssl` / `starttls` / `none`） |
| `SFA_SMTP_USER` / `SFA_SMTP_PASS` / `SFA_SMTP_FROM` | — | SMTP 账号、授权码、发件地址 |
| `SFA_FRP_SERVER` / `SFA_FRP_SERVER_PORT` | `frp.example.com` / `10001` | 手机可访问的 frps 地址与控制端口（`bindPort`） |
| `SFA_FRP_PORT_START` / `SFA_FRP_PORT_END` | `10002` / `10501` | 内部端口池（500 个），必须与 `allowPorts` 一致 |
| `SFA_FRP_AUTH_MODE` | `plugin` | `plugin` 每设备独立凭据（推荐） / `legacy` 全局 token |
| `SFA_FRP_PLUGIN_TOKEN` | 空 | 纯 HTTP 插件鉴权保持空（与 frps 空 `auth.token` 一致） |
| `SFA_VLM_BASE_URL` / `SFA_VLM_API_KEY` / `SFA_VLM_MODEL` | 注释（可选） | 云端视觉模型兜底（.env 或后台在线配置） |
| `AGC_CLIENT_ID` / `AGC_CLIENT_SECRET` / `AGC_APP_ID` / `AGC_PROFILE_ID` / `AGC_RESIGN_CMD` / `AGC_API_BASE` / `AGC_TOKEN_URL` | 注释（可选） | 通道 A 自动重签（不填则通道 A 不可用，默认引导通道 B） |
| `SFA_APP_NAME` | `星空助手` | 站点名称 |
| `SFA_ADMIN_EMAILS` | `admin@example.com` | 管理员邮箱（逗号分隔） |
| `ADMIN_EMAIL` / `ADMIN_PASSWORD` | 注释（可选） | 默认管理员账号；DB 修改后 DB 优先，重启不覆盖 |
| `SFA_DISCLAIMER_VERSION` | `2026-12-15` | 免责声明版本（变更后强制重新同意） |
| `SFA_COOKIE_SECURE` / `SFA_ENFORCE_ORIGIN` | `1` / `1` | Cookie Secure / Origin 校验（生产保持开启） |
| `SFA_SESSION_MAX_AGE` | `604800` | 会话有效期（秒） |
| `SFA_TICKET_TTL` / `SFA_CODE_TTL` / `SFA_CODE_COOLDOWN` | `300` / `600` / `60` | 绑定票据、验证码有效期与发送冷却 |
| `SFA_MAX_TASKS` | `8` | 任务硬上限（0 = 自动） |
| `SFA_BIND_HOST` / `SFA_BIND_PORT` | `127.0.0.1` / `8100` | 监听地址（仅回环） |
| `SFA_HDC` | `/usr/local/bin/hdc` | 宿主机 hdc 路径（容器内只读挂载） |

### 5.2 进阶 / 运维变量

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `SFA_DATA_DIR` / `SFA_DB` | `sfa_web/var` / `<data>/sfa.db` | 数据目录与 SQLite 路径（容器内 `/data`） |
| `SFA_FRP_TOKEN` | 空 | 仅 `legacy` 模式使用的全局 token |
| `SFA_FRP_TLS_FORCE` | `0` | frpc 是否强制 TLS（与 frps `transport.tls.force` 配套） |
| `SFA_FRP_PROBE_TIMEOUT` | `1.0` | 隧道在线探测超时（秒） |
| `SFA_FRP_HELPER_URL` | 空 | 通道 B frp 助手应用市场下载地址（可选） |
| `SFA_OCR` | 镜像内置 tesseract | OCR 可执行文件路径 |
| `SFA_HDC_PORT_BASE` | `20000` | 每用户独立 hdc server 端口基数 |
| `SFA_MIN_PARALLEL` / `SFA_MAX_PARALLEL` | `4` / `0` | 并发下限 / 硬上限（0 = 后台设置，默认 20） |
| `SFA_WAKE_JITTER_SECONDS` | `45` | 唤醒随机错峰窗口（秒） |
| `SFA_ALLOWED_ORIGINS` | 空 | 额外允许的 Origin（逗号分隔） |
| `SFA_PLUGIN_ALLOW_ANY` | `0` | 仅测试用：放开 frps 插件来源校验 |
| `SFA_USER_BUSY_DEFER_SECONDS` | 取后台设置（默认 `180`） | 「用户使用中」避让复查间隔（30–1800 秒） |

### 5.3 后台「系统设置」动态配置（落库 `system_settings`，无需重启）

| 分组 | 关键项 |
| --- | --- |
| 视觉模型 API | `vlm_enabled / provider / base_url / model / api_key（加密）/ timeout`；备用模型 `vision_fallback_enabled / provider / base_url / model / api_key（加密）/ timeout`；支持主备独立连通性测试 |
| 聊天安全与内容审核 | `chat_rate_text_10s`（默认 5）、`chat_rate_text_min`（20）、`chat_rate_image_min`（5）、`chat_image_max_mb`（1–10，默认 5）、`chat_sensitive_enabled` + `chat_sensitive_words`、`chat_image_moderation_enabled / mode（vlm｜external）/ fail_policy（block｜allow）`、`chat_nsfw_base_url / api_key（加密）/ api_format（json｜multipart）/ threshold` |
| 站点页脚 | `custom_footer_text`：支持多行 HTML + CSS（保存与渲染双端清洗，允许 div/span/p/a/br/small/strong/em/svg/path/style 等，剥离 `<script>`、`<iframe>`、`javascript:`、`on*=` 与危险 CSS）；留空恢复默认页脚 |
| 注册与并发策略 | `registration_enabled`、`invite_required`、`max_parallel_tasks`（1–50）、`donate_qr_url`、`device_user_busy_defer_seconds`（30–1800） |
| 系统维护 | `maintenance_enabled / resume_at / message / exempt_admin_device`（维护期普通用户跳 `/maintenance`、API 503、聊天 WS 1013、隧道拒绝接入） |
| 其他 | SMTP、AGC、CF-Server-Monitor 监控、S3 对象存储与聊天清理周期 |

### 5.4 用户级设置（`user_settings`）

`adb_host / adb_port`、`keep_alive_audio / keep_alive_location / auto_reconnect`、`theme（orbital｜daylight｜auto）`、通知订阅 `notify_*`、`notify_frequency / notify_daily_time / notify_offline_seconds`、侧边栏开关 `show_onboarding_nav`、`show_manual_nav`（均默认 `true`）。

---

## 六、双通道接入对比

| 维度 | 通道 B · 应用市场 FRP 助手 | 通道 A · 鸿蒙星空助手专用客户端 |
| --- | --- | --- |
| 安装方式 | 应用市场直接安装 | 按设备 UDID 专属签发（AGC 自动重签 / 人工队列） |
| 名额 | **不限名额，零门槛** | 受限于华为调试设备年度 **100 台**名额（当前定向开放给「鸿蒙星空 · 碎晶山」玩家） |
| 接入步骤 | 服务端生成 TOML → 粘贴到 frp 助手 → 启动 | 扫码绑定（免手工配置） |
| 端口 / 凭证 | 账号唯一 `remote_port` + 设备凭据 | 同左，支持一键重置隧道凭证 |
| 保活能力 | 依赖 frp 助手进程 | 原生音频 / 定位双保活 + `TunnelWatchdog` 自动重连 |
| 设置与主题 | Web 端设置 | App 设置页与 Web 双向同步（发送仅提交自身字段，不覆盖 Web 偏好） |
| 升级 | 应用市场更新 | 无线推送升级（两段式异步安装） |
| 适用人群 | 所有鸿蒙用户快速体验 | 追求稳定的高频玩家 |

---

## 七、功能概览

- **自动种植与订单**：期望状态自愈、并发排队（默认上限 20，1–50 可调）、作物 / 订单双倒计时、等待期熄屏省电与到点唤醒、自定义作物与可视化识别定位、订单识别与自动提交。
- **服务状态**：在线时长 / 隧道流量 / CPU / 节点网络 / 系统负载 5 卡片，负载与四网测速 Canvas 图表（CF-Server-Monitor 可选，未配置自动回退本机采样）。
- **识别与定位管理**：11 项图标模板、新设备体检、页面基准识别、四角手动校准、作物栏图标采集、样本预览。
- **聊天交流**：总群 / 私聊 / 裂变群、未读红点、引用回复、`@成员`、图片与表情、管理员撤回；禁言（10 分钟 / 1 小时 / 1 天 / 7 天 / 永久，含原因与倒计时，仅管理员可操作且禁止禁言管理员）；防刷屏限频、敏感词过滤、图片内容审核与审计日志。
- **公开页面**：`/manual` 双栏图解手册、`/about` Apple 风项目介绍、`/maintenance` 维护页（登录 / 注册 / 页脚均可直达）。
- **通知**：注册 / 登录验证码、任务完成报告、隧道离线 / 恢复、任务异常告警、系统维护通知（分批异步发送、可退订）。
- **用户管理**：KPI、裂变树、用户详情、封禁 / 启封、禁言 / 解除禁言、AI 异常诊断、异常标签删除、邀请码管理与通道门控。
- **外观**：Apple 风格双主题（Token 见 [`docs/DESIGN_SYSTEM.md`](docs/DESIGN_SYSTEM.md)），全站统一头像（SHA-256 确定性扁平卡通 SVG）。

---

## 八、测试与本地验收

```bash
cd sfa_web
ruff check sfa_web                                  # 静态检查
python -m pytest sfa_web/tests -q                   # 全量用例（含 Gate 各轮验收）
```

- 测试使用独立临时数据目录与 SQLite（见 `sfa_web/tests/conftest.py`），不触碰生产库；
- 无头双主题验收脚本位于 `tools/headless/`（Chromium 双主题截图 + 控制台错误检查）。

---

## 九、仓库结构速查

- `sfa_web/`：后端与 Web 前端（入口 `sfa_web/run.py`，FastAPI 应用装配 `sfa_web/app.py`）
- `sfa_harmony/`：鸿蒙原生 App（ArkUI，版本号见 `sfa_harmony/AppScope/app.json5`）
- `deploy/`：VPS 热部署与 frps 模板；`scripts_deploy.sh`：本地一键推送并热部署
- `docs/DESIGN_SYSTEM.md`：Apple 设计语言规范（Token / 字体清晰度 / 980px 胶囊按钮）

---

## 十、致谢与免责声明

- **致敬原项目作者**：本项目基于上游开源项目 [StarFriendAssistant](https://github.com/weiv123/StarFriendAssistant)（作者 **weiv123**）二次开发。
  我们只是站在巨人的肩膀上，感谢原项目作者的开源奠基——其桌面端实现与种植 / 识别算法是今天这个鸿蒙云端双端方案的起点。
- 本项目为纯公益免费服务，不收费、无广告；请遵守游戏与设备厂商的用户协议，因自动化操作产生的风险由使用者自行承担。
- 严禁将本项目用于控制他人设备、绕过账号安全或任何违法用途；详见站点《免责声明》。
