# 星空助手 · 云端 Web 控制台 + 鸿蒙原生 App（双通道）

> 基于上游开源项目 [StarFriendAssistant](https://github.com/weiv123/StarFriendAssistant) 二次开发。
> 本分支（`sfa-harmony`）把原本的 Windows 桌面版重构成 **云端 Web 控制台 + 鸿蒙原生 App / frp助手双通道**：
> 手机端只负责隧道与长时保活，服务端（Docker）集中完成截图识别、自动种植、订单清点、远程升级与多账号隔离。

---

## 核心特性

- **双通道接入**：通道 A 鸿蒙原生 App「星空助手」扫码绑定（UDID 专属签发，全局 100 名额）；通道 B 应用市场「frp助手」粘贴 TOML 接入（无需 UDID、不限名额）。两通道互斥，切换需二次确认并立即轮换 `tunnel_token` 吊销旧凭证。
- **期望状态自愈**：用户开启种植即持久化期望运行状态；服务端重启、升级或隧道短暂离线都不会改写期望状态，隧道恢复后自动续种；App 侧 `TunnelWatchdog` 按 35 秒阈值与 5→15→30→60 秒退避自动拉起隧道。
- **三色并发排队**：统一并发上限（默认 20，1~50 可调），状态页与 App 顶部实时显示 `active_tasks / max_parallel_tasks` 与排队预计延迟。
- **HDC 最小权限白名单**：所有 HDC 参数服务端强制校验，拒绝 `rm -rf`、重定向、管道、命令替换、`reboot` 等注入写法，违规写入安全审计日志。
- **双倒计时与免熄屏**：作物成熟倒计时与订单倒计时并行；等待期可勾选「等待时关闭星空」自动熄屏省电，或保持常亮等待（OLED 长时间常亮有烧屏风险）。
- **三态日夜主题**：鸿蒙晴昼 / 星穹温室 / 自动切换（06:00–18:59 浅色，19:00–05:59 深色），顶栏图标与设置页双向联动。
- **云端视觉模型辅助定位（可选）**：原生定位失败时按需调用云端视觉 API 补定位；未配置时自动种植页对应开关置灰不可选。
- **远程升级（通道 A）**：两段式异步安装（传包校验 → 手机后台安装重启 → 新版本心跳上报后自动重连）；通道 B 无需无线推送升级。
- **安全**：无密码邮箱验证码登录、邀请码强校验、免责声明强同意、敏感字段静态加密（`enc:v1:`）、严格 CSP（零内联脚本）。

---

## 快速上手（Docker Compose 一键部署）

仓库根目录的 `docker-compose.yml` 已把 **`sfa-web` + `frps`** 编排在一起，配套精简版 `deploy/frps.toml`（自动指向 `sfa-web` 内部鉴权插件）：

```bash
# 1. 准备配置
cp .env.example .env
# 编辑 .env：至少填写 SFA_SECRET_KEY / SFA_PUBLIC_URL / SMTP 发信参数

# 2. 一条命令拉起整套服务（首次会构建镜像）
docker compose up -d --build

# 3. 健康检查
curl -s http://127.0.0.1:8100/healthz
```

两个容器都使用 `host` 网络：`sfa-web` 需要探测 `127.0.0.1:<remote_port>` 判断隧道在线，`frps` 的 `httpPlugins` 鉴权插件回调 `http://127.0.0.1:8100/internal/frp-auth`，都要求回环可达。

### 必填环境变量速查

| 变量 | 必填 | 说明 |
| --- | --- | --- |
| `SFA_SECRET_KEY` | 是 | 会话签名密钥：`python -c "import secrets;print(secrets.token_urlsafe(48))"` |
| `SFA_PUBLIC_URL` | 是 | 对外访问地址（二维码与回跳基于它） |
| `SFA_MAIL_MODE` / `SFA_SMTP_HOST` / `SFA_SMTP_PORT` / `SFA_SMTP_TLS` / `SFA_SMTP_USER` / `SFA_SMTP_PASS` / `SFA_SMTP_FROM` | 是 | 邮件发信参数，否则无法收验证码注册 / 登录 |
| `SFA_FRP_SERVER` / `SFA_FRP_SERVER_PORT` | 是 | 手机可访问到的服务器地址与 frps 控制端口 |
| `SFA_FRP_PORT_START` / `SFA_FRP_PORT_END` | 是 | 端口池区间，必须与 `deploy/frps.toml` 的 `allowPorts` 一致 |
| `SFA_FRP_AUTH_MODE` | 建议 | `plugin`（每设备独立凭据，推荐） |
| `SFA_VLM_BASE_URL` / `SFA_VLM_API_KEY` / `SFA_VLM_MODEL` | 否 | 云端视觉模型 API；不填则自动种植页对应开关置灰 |
| `AGC_CLIENT_ID` / `AGC_CLIENT_SECRET` / `AGC_APP_ID` / `AGC_PROFILE_ID` / `AGC_RESIGN_CMD` | 否 | AGC 自动签发；不填则通道 A 不可用，默认引导通道 B（也可在「设置 → 系统设置」在线填写） |
| `SFA_ADMIN_EMAILS` | 建议 | 管理员邮箱（逗号分隔），可查看「系统设置 / 邀请码管理」 |

完整变量见 [`.env.example`](./.env.example)。

### 数据持久化与反向代理

- `./data:/data`：SQLite 数据库、日志、上传的安装包与按用户隔离的识别样本；`./data/hdc-home:/home/sfa`：hdc RSA 密钥（手机授权信任这把公钥，务必持久化）。
- `sfa-web` 仅监听 `127.0.0.1:8100`。公网入口推荐 **Cloudflare Tunnel** 或 Caddy / Nginx 反向代理到 `127.0.0.1:8100`。
- 防火墙只需放行 frps 控制端口（默认 7000）与端口池（默认 10002–10100）；`8100` 与 `7000` 建议只对本机或反代开放。

---

## 鸿蒙原生 App 构建

- 源码位于 `sfa_harmony/`，用 DevEco Studio 或 `hvigorw assembleHap --mode module -p product=default` 构建。
- 版本号在 `sfa_harmony/AppScope/app.json5` 维护。
- 通道 A 安装包按设备 UDID 专属签发（AGC 自动签发或管理员人工队列），未就绪时下载接口返回 409 与状态说明。

---

## 仓库结构

```
├─ sfa_web/          Web 控制台与后端（FastAPI + Jinja2 + 原生 JS）
│  ├─ routes/        auth / console / v1 / recognition / calibrate / settings / plugin_frps ...
│  ├─ farm_core/     从上游移植的种植 / 识别引擎
│  └─ assets/        内置识别模板与作物样本
├─ sfa_harmony/      鸿蒙原生 App（ArkTS + Go frpc 桥接）
├─ docker-compose.yml / .env.example / deploy/frps.toml
├─ docs/manual/      使用与排障手册
└─ tools/            无头浏览器核验等辅助脚本
```

---

## 致谢与免责声明

- 感谢上游开源项目 [weiv123/StarFriendAssistant](https://github.com/weiv123/StarFriendAssistant) 提供的桌面端实现与种植 / 识别算法。
- 本项目仅供个人学习与自用，**严禁**用于控制他人设备或任何违法用途；自动化操作可能违反第三方应用规则，后果由使用者自行承担。完整条款见站内「免责声明」。
