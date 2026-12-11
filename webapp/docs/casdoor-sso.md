# Casdoor 登录接入

SFA Web 的注册和登录都交给 `auth.mozuiapp.com`（Casdoor），本地只保留账号映射和旧密码兜底。

## 入口

| 路径 | 作用 |
| --- | --- |
| `GET /auth/casdoor/login` | 跳 Casdoor 登录，成功后回 `/console` |
| `GET /auth/casdoor/signup` | 跳 Casdoor 注册，成功后回 `/console?tab=guide` |
| `GET /auth/casdoor/callback` | 授权码回调：换 token、取 userinfo、按 `casdoor_sub`/邮箱找本地用户，没有就自动建号 |
| `GET /register` | 直接跳 Casdoor 注册 |
| `POST /login` | 只给迁移前的老账号用本地密码登录 |

## 环境变量

写在 `/home/ubuntu/.config/sfa/secrets.env`，由 `sfa-web.service` 的 `EnvironmentFile` 加载：

```ini
SFA_CASDOOR_ISSUER=https://auth.mozuiapp.com
SFA_CASDOOR_CLIENT_ID=<app-sfa 的 client_id>
SFA_CASDOOR_CLIENT_SECRET=<app-sfa 的 client_secret>
SFA_CASDOOR_REDIRECT_URI=http://129.225.138.42:8100/auth/casdoor/callback
# 可选：服务端换 token 走本机，绕开 Cloudflare 对脚本请求的拦截
SFA_CASDOOR_API_BASE=http://127.0.0.1:8000
```

## Casdoor 侧配置

- 组织：`sfa`（内置组织 `built-in` 不允许自助注册，必须单独建组织）。
- 应用：`app-sfa`，归属 `sfa`，`enableSignUp=true`。
- 回调地址：与 `SFA_CASDOOR_REDIRECT_URI` 完全一致。
- 注册项：邮箱必填、规则 `No verification`（Casdoor 不发验证码）；手机号隐藏；其余默认。

## 已知限制

- 回调目前是明文 HTTP（SFA 还没有独立域名和反代），授权码会经过公网明文传输。
- 旧账号仍可用本地密码登录；Casdoor 自动开通的新账号 `password_hash` 写 `!`，不能再走本地密码。
- Casdoor 组织 `sfa` 与 `built-in` 的账号不互通；`built-in` 的老账号（如管理员）暂时继续用本地密码。

## 管理员账号

- `built-in/koujiang`（86756610@qq.com）已克隆为 `sfa/koujiang`，密码哈希保持一致；SFA `users.id=8` 的 `casdoor_sub` 已指向克隆用户。
- 如果 Casdoor 密码遗失，用 SFA `/login` 页下方的本地密码入口；本地密码只对迁移前的老账号有效。
