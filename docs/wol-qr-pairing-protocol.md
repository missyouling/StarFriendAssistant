# WOL Push Kit 扫码配对协议

这是 Windows 星友助手与手机 WOL 的接口约定。复用现有 HDC 回环转发和 TCP 协议 2。每个 TCP 连接发送一条 ASCII JSON 加 LF，手机返回一条 UTF-8 JSON 加 LF。请求限制 1024 字节。扫码配对不使用悬浮窗的 `prepare` 或 lease。

## 能力和入口

手机端完成整个流程后，在 `ping.capabilities` 中加入 `push-pairing-qr-v1`。Windows 也会确认 `system-notification-v1` 和 `push-fallback-v1`。手机处于前台、通知权限及所需渠道已打开、华为备用推送已启用时才能完成配对。旧手机版仍可手动显示并输入当前的 32 位配对密钥。

WOL 在「工具 → 通知设置」的华为备用推送区域加入「扫码绑定电脑」。复用现有 Scan Kit，只接受本协议的二维码。扫码匹配成功后，显示 HDC 申请中提供的电脑名称和会话末尾 6 位，明确让用户确认或拒绝。扫码本身只定位申请，不能替代确认。

## 1. Windows 发起申请

Windows 确认 HDC 目标手机后生成三段互相独立的随机值。

| 字段 | 格式 | 用途 |
| --- | --- | --- |
| `sessionId` | 32 位小写十六进制 | 会话标识 |
| `scanCode` | 32 位小写十六进制 | 手机扫码后匹配待确认申请 |
| `claimSecret` | 64 位小写十六进制 | 由发起配对的 Windows 持有，用于领取、确认保存和取消 |

Windows 通过 HDC 发送 `pushPairingBegin`。两个哈希字段都是对相应**十六进制字符串的 ASCII 字节**进行 SHA-256，输出 64 位小写十六进制。不要把字符串先按十六进制解码。下面的字段值为格式说明。

```json
{"op":"pushPairingBegin","sessionId":"<sessionId>","scanHash":"<sha256(scanCode)>","claimHash":"<sha256(claimSecret)>","computerName":"MY-PC","ttlSeconds":120}
{"op":"pushPairingBegin","ok":true,"sessionId":"<sessionId>"}
```

`computerName` 为 1–32 个 ASCII 字母、数字、点、下划线或连字符，仅供展示。手机最多保留一个未终止的扫码申请，以自己的单调时间限制 120 秒有效期。同一会话和字段的重复申请可返回同一回执，不延长有效期。另一个未完成的会话返回 `PAIRING_BUSY`。

Windows 收到申请回执后才显示二维码，内容为纯文本：

```text
wol-push-pair:v1:<sessionId>:<scanCode>
```

二维码不包含地址、长期配对密钥、Push Token 或 `claimSecret`。手机严格校验版本及字段长度，取已存在的会话，匹配 `sessionId` 和 `scanHash`，并核对是否已过期。如果扫码内容属于另一部手机或旧会话，请提示重新从 Windows 开始。只对匹配的申请显示确认界面，拒绝后返回对应的终止状态。

## 2. 用户确认后，Windows 领取凭据

Windows 大约每秒发出一次领取请求。手机校验 `sessionId`、`claimSecret` 的哈希、有效期和用户确认结果。用户尚未确认或已确认但 Token 仍在获取时返回 `pending`，其中不带凭据。只有确认且登记有效时，才返回 `approved`。

```json
{"op":"pushPairingClaim","sessionId":"<sessionId>","claimSecret":"<claimSecret>"}
{"op":"pushPairingClaim","ok":true,"sessionId":"<sessionId>","state":"pending"}
{"op":"pushPairingClaim","ok":true,"sessionId":"<sessionId>","state":"approved","pairingKey":"<32位小写十六进制>","pushToken":"<opaque-token>"}
```

复用现有推送登记中的 `pairingKey` 和 Push Token，可先按现有逻辑验证通知权限及有效登记。扫码流程不轮换已有手动配对密钥。Windows 收到回执后按现有方法用 DPAPI 保存到当前 HDC 目标。为支持 HDC 回执丢失，手机在收到保存确认前，可以对相同会话、相同领取凭据返回相同批准结果。每次领取都要重新确认会话和通知授权仍有效。重连期间 Windows 保留原来的 HDC 目标。

## 3. 保存确认、取消和失败

```json
{"op":"pushPairingAck","sessionId":"<sessionId>","claimSecret":"<claimSecret>"}
{"op":"pushPairingAck","ok":true,"sessionId":"<sessionId>"}
{"op":"pushPairingCancel","sessionId":"<sessionId>","claimSecret":"<claimSecret>"}
{"op":"pushPairingCancel","ok":true,"sessionId":"<sessionId>"}
{"op":"pushPairingClaim","ok":false,"sessionId":"<sessionId>","errorCode":"PAIRING_DENIED"}
```

`Ack` 仅在 Windows 成功保存之后发送，手机收到后使扫码申请失效。关闭或切换配对方式时，Windows 尽力发出 `Cancel`；连接暂时不可用时由手机按原时限失效。两者都要验证领取凭据，重复请求只返回幂等结果或终止状态。忽略凭据错误的取消请求，避免关闭别人发起的配对。取消、拒绝、过期和网络失败只清理扫码会话，保留原有登记。

所有回应（包括拒绝）都应回显原操作名和 `sessionId`。约定错误码：

- `PAIRING_BUSY`、`PAIRING_EXPIRED`、`PAIRING_DENIED`、`PAIRING_NOT_FOUND`、`PAIRING_INVALID_PROOF`。
- 复用 `NOTIFICATION_DISABLED`、`NOTIFICATION_CHANNEL_DISABLED`、`PUSH_NOT_PAIRED`、`PUSH_NOT_PROVISIONED`。连接提前关闭可用原协议的 `REQUEST_CLOSED`。

不要记录二维码原文、`scanCode`、`claimSecret`、长期配对密钥、Push Token 或任何发送凭据。试用版在配对完成后使用运营签发的一次性授权码独立调用云端登记，为手机写入收获订阅连接。手机界面继续负责订阅确认与取消。

## 手机端验收

- 旧版手动配对、已有登记及悬浮窗控制正常。
- 扫码前、扫码未确认、错误手机、旧二维码和错误领取凭据均不能取得密钥。
- 正常配对后 Windows 显示成功，手机端关闭待处理会话；手机拒绝、Windows 取消或超时均不影响已有配对。
- 模拟领取回执丢失，确认 Windows 可以重新领取并保存；收到 `Ack` 后继续请求不再返回凭据。
