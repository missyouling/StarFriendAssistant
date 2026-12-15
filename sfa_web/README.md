# sfa_web · StarFriendAssistant 的 Web 服务端

独立目录、零侵入。本目录之外**没有任何文件被修改**，`git merge main` 不会产生冲突。

## 1. 隔离契约

| 规则 | 落地方式 |
| --- | --- |
| 不改 `main` 的核心文件 | `app.py`、`farm.py`、`page_positions.py` 等一律只读；本分支的 diff 全部落在 `sfa_web/` 与 `docs/` |
| 桥接靠适配层 | `sfa_web/adapter/core.py` 懒加载 7 个纯业务模块，`app.py` / `desktop_*.py` 永不加载（它们要 PySide6） |
| 后端、前端、数据库、frp 鉴权、Docker 全在此目录 | `routes/`、`templates/`、`static/`、`db.py`、`tunnel.py`、`deploy/` |
| 桌面端专有功能不迁移 | WOL 提醒、Push Kit、悬浮窗、屏幕常亮在 `features.py` 里被显式列入 `LEGACY_DISABLED`，命中即拒绝 |

## 2. 本地跑起来

```bash
python -m venv .venv && . .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r sfa_web/requirements-dev.txt

export SFA_MAIL_MODE=console                       # 验证码写 sfa_web/var/mail.log
export SFA_COOKIE_SECURE=0 SFA_SECRET_KEY=dev-only
export SFA_FRP_SERVER=frp.example.com
export SFA_FRP_PORT_START=10200 SFA_FRP_PORT_END=10210
export SFA_BIND_PORT=8100

python -m sfa_web.run
```

打开 <http://127.0.0.1:8100>。没有邀请码时先签发一张：

```bash
python -m sfa_web.admin invite --count 1 --days 7
```

## 3. 端到端验收

服务跑起来后，一条命令跑完 15 项检查（注册、二维码、票据兑换、frps 回调、越权拒绝）：

```bash
BASE=http://127.0.0.1:8100 PY=python bash sfa_web/scripts/acceptance.sh
```

脚本最后输出「通过 N 项，失败 0 项」即验收通过。脚本里每一条都是可单独复制的 curl。

## 4. 管理命令

```bash
python -m sfa_web.admin invite --count 5 --days 7   # 生成邀请码（默认一人一码）
python -m sfa_web.admin invites                     # 查看使用状态
python -m sfa_web.admin revoke ABCD-EFGH-IJKL       # 吊销
python -m sfa_web.admin users                       # 用户列表
python -m sfa_web.admin grant-admin a@example.com   # 设管理员
python -m sfa_web.admin ticket --email a@example.com # 签发票据（联调用）
```

## 5. Docker 部署

```bash
cp sfa_web/.env.example sfa_web/.env               # 改密钥、域名、SMTP
docker compose -f sfa_web/docker-compose.yml up -d --build
curl -s localhost:8100/healthz
```

镜像基于 `python:3.11-slim`，两阶段构建，非 root（uid 10001）运行，内置 `/healthz` 健康检查。
CI 见 `.github/workflows/sfa-web-ci.yml`：`sfa-web` 分支每次 push 先跑 `ruff` + `pytest`，
通过后用 Buildx + GHA 缓存构建并推送到 `ghcr.io/missyouling/starfriendassistant-web`
（`sfa-web` 与 `sha-<short>` 两个标签）。

frps 需要叠加的配置见 `deploy/frps.toml.fragment`，反代见 `deploy/Caddyfile`。
容器使用 `network_mode: host`，原因是探测 `127.0.0.1:<remote_port>` 必须与宿主机 frps 共享网络命名空间。

## 6. 关键接口

| 方法 | 路径 | 鉴权 | 用途 |
| --- | --- | --- | --- |
| POST | `/api/v1/email-code` | 无（限流） | 发送注册/登录验证码 |
| POST | `/register` `/login` | 无（限流） | 表单注册与登录 |
| GET | `/app/connect` | Cookie | 专属配置二维码页 |
| GET | `/app/config` | Cookie | 应用功能配置 + 任务启停 + 日志面板 |
| GET | `/app/download` | Cookie | App 下载码 + 一次性配对码 |
| GET | `/d/app` | 无 | 下载短链，换包只改数据库 |
| POST | `/api/v1/bind/claim` | 一次性票据 | 扫码后换取设备令牌与隧道参数 |
| GET | `/api/v1/link/status` | Cookie 或 Bearer | 隧道在线状态 |
| POST | `/api/v1/link/ping` | Bearer | 设备心跳 |
| GET/PATCH | `/api/v1/config` | Cookie 或 Bearer | 读配置与白名单 schema / 局部更新 |
| GET/POST | `/api/v1/task` `/task/start` `/task/stop` | Cookie 或 Bearer | 任务状态与启停 |
| GET | `/api/v1/logs` `/logs/stream` | Cookie 或 Bearer | 增量日志 / SSE 日志流 |
| POST | `/plugin/frps/auth` | 共享令牌 | frps 的 Login / NewProxy 回调 |
| GET | `/healthz` | 无 | 存活探针；`?deep=1` 额外探测业务核心 |

## 7. 已交付范围

- **M1**：目录骨架、数据库与迁移、邮箱验证码 + 邀请码注册、登录、免责声明、绑定票据与设备凭据、frps 回调、连接页二维码、Docker 编排、CI。
- **M2**：`adapter/device.py`（hdc 驱动，接口对齐上游 `app.Device`）、`adapter/runner.py`（每用户线程 + 独立 hdc server + 可回收子进程）、`/app/config`（配置 + 任务启停 + 日志面板）、`/app/download`（App 下载码 + 一次性配对码）、`/api/v1/{config,task,logs}`（Cookie 与 Bearer 双通）。

未交付：安卓客户端本体（M3）。`adapter/device.py` 的真机联调依赖真实 hdc 与鸿蒙设备，容器内只做了接口级验证。

## 8. 已知待实测

1. ~~`frps` 是否支持 `httpPlugins`~~：已在 frp v0.72.1 实测通过（正向放行、错误密钥拒绝、越权端口拒绝），配置见 `deploy/frps.toml.fragment`。注意 0.72 的 `[[httpPlugins]]` 不支持自定义请求头，`SFA_FRP_PLUGIN_TOKEN` 只能靠「只监听 127.0.0.1」替代。
2. 魔改 frpc 运行环境能否访问手机侧 hdc 端口（`devices.local_ip` 与 `devices.hdc_port` 已预留）。
3. 无 root 情况下能否自动发现 hdc 随机端口（不可行则由客户端配置页手填）。
4. `hdc` 不在镜像内：宿主机准备后只读挂载到 `/usr/local/bin/hdc`（`docker-compose.yml` 里有一行注释掉的挂载），或用 `--build-arg HDC_URL=` 构建期注入。`/healthz?deep=1` 的 `ready_for_task` 会明确反映 hdc 是否就位。