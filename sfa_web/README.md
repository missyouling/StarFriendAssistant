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
pip install -r sfa_web/requirements.txt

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
cp sfa_web/deploy/.env.example sfa_web/deploy/.env   # 改密钥、域名、SMTP
docker compose -f sfa_web/deploy/docker-compose.yml up -d --build
curl -s localhost:8100/healthz
```

frps 需要叠加的配置见 `deploy/frps.toml.fragment`，反代见 `deploy/Caddyfile`。
容器使用 `network_mode: host`，原因是探测 `127.0.0.1:<remote_port>` 必须与宿主机 frps 共享网络命名空间。

## 6. 关键接口

| 方法 | 路径 | 鉴权 | 用途 |
| --- | --- | --- | --- |
| POST | `/api/v1/email-code` | 无（限流） | 发送注册/登录验证码 |
| POST | `/register` `/login` | 无（限流） | 表单注册与登录 |
| GET | `/app/connect` | Cookie | 专属配置二维码页 |
| POST | `/api/v1/bind/claim` | 一次性票据 | 扫码后换取设备令牌与隧道参数 |
| GET | `/api/v1/link/status` | Cookie 或 Bearer | 隧道在线状态 |
| POST | `/api/v1/link/ping` | Bearer | 设备心跳 |
| POST | `/plugin/frps/auth` | 共享令牌 | frps 的 Login / NewProxy 回调 |
| GET | `/healthz` | 无 | 存活探针；`?deep=1` 额外探测业务核心 |

## 7. M1 范围与后续

已交付：目录骨架、数据库与迁移、邮箱验证码 + 邀请码注册、登录、免责声明、绑定票据与设备凭据、frps 回调、连接页二维码、Docker 编排。

未交付（M2 起）：`/app/config` 配置页、`/app/download` 下载页、任务启停与日志流、`adapter/device.py` 的 hdc 驱动实现与联调、安卓客户端。

## 8. 已知待实测

1. `frps` 版本是否支持 `httpPlugins` 的 `Login` / `NewProxy` 算子（不支持则切 `SFA_FRP_AUTH_MODE=legacy`）。
2. 魔改 frpc 运行环境能否访问手机侧 hdc 端口（`devices.local_ip` 与 `devices.hdc_port` 已预留）。
3. 无 root 情况下能否自动发现 hdc 随机端口（不可行则由客户端配置页手填）。