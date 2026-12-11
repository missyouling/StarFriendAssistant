# Casdoor 登录接入

SFA Web 的登录和注册都在站内完成，账号统一存放在 `auth.mozuiapp.com`（Casdoor）。浏览器不跳转 Casdoor 页面。

## 入口

| 路径 | 作用 |
| --- | --- |
| `GET /login` | 站内登录表单 |
| `POST /login` | 服务端调用 Casdoor `/api/login` 校验，成功写 SFA session；老账号可用原 SFA 密码兜底 |
| `GET /register` | 站内注册表单 |
| `POST /api/register/code` | 发送邮箱验证码，60 秒节流，10 分钟有效 |
| `POST /register` | 校验验证码后，用 Casdoor 管理 API 在 `sfa` 组织建号，再写本地账号并自动登录 |

## 环境变量

写在 `/home/ubuntu/.config/sfa/secrets.env`，由 `sfa-web.service` 的 `EnvironmentFile` 加载：

```ini
SFA_CASDOOR_ISSUER=https://auth.mozuiapp.com
SFA_CASDOOR_CLIENT_ID=<app-sfa 的 client_id>
SFA_CASDOOR_CLIENT_SECRET=<app-sfa 的 client_secret>
SFA_CASDOOR_API_BASE=http://127.0.0.1:8000
SFA_CASDOOR_APP=app-sfa
SFA_CASDOOR_ORG=sfa
SFA_CASDOOR_ADMIN_USER=admin
SFA_CASDOOR_ADMIN_PASSWORD=<Casdoor 超级管理员密码>
```

`SFA_CASDOOR_ADMIN_PASSWORD` 只用于注册时建号；不配置时登录仍可用，注册会提示管理凭据未配置。

## Casdoor 侧配置

- 组织：`sfa`。内置组织 `built-in` 不允许自助注册。
- 应用：`app-sfa`，归属 `sfa`，`enableSignUp=true`。
- 注册项：邮箱必填；手机号隐藏。Casdoor 自身的邮件验证关闭，由 SFA 发验证码并在建号前校验。

## 账号规则

- 登录以 Casdoor 为准；Casdoor 用户按 `id`（写入 `users.casdoor_sub`）或邮箱映射到 SFA 本地账号。
- 首次登录的 Casdoor 用户会自动开通 SFA 账号，并写入默认邮件通知渠道。
- 迁移前的老账号在 Casdoor 校验失败后，仍可用原 SFA 本地密码登录。
- 注册要求邮箱验证码；同一邮箱在 SFA 本地或 Casdoor `sfa` 组织已存在时不允许重复注册。

## 管理员

- Casdoor 超级管理员：`admin`，密码见 `SFA_CASDOOR_ADMIN_PASSWORD`。
- SFA 管理员：`sfa/koujiang`（86756610@qq.com），已映射到 SFA `users.id=8`。
- 忘记 Casdoor 密码时，用管理员 API 重置；不要直接改 SQLite（容器运行时是只读的）。
