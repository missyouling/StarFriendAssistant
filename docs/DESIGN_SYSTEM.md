# 仓库 Web 设计系统标准（Apple Design Language · Gate 14F 固化）

> 适用范围：`sfa_web/` 下所有 Web 页面、模板、静态脚本与登录/注册/管理员认证页。
> 权威实现：`sfa_web/static/theme.css`（Token）+ `sfa_web/static/app.css`（组件层）+ `sfa_web/static/auth.css`（认证门面）。
> **强制约定：后续所有 Web 端新增或改造页面，必须复用既有 Token 与组件类；禁止硬编码旧灰蓝/Tailwind 色值，禁止另造一套按钮 / 输入框 / 卡片。**

---

## 1. 设计立场

对齐 `apple.com` / `apple.com.cn` 的高对比纯净视觉语言：

1. **零灰蓝偏色**：画布与表面只用中性灰阶（浅色 `#F5F5F7` / `#FFFFFF` / `#FAFAFC`，深色 `#0B0B0D` / `#1D1D1F` / `#2C2C2E`）。
2. **高对比墨色正文**：浅色正文 `#1D1D1F`（16.8:1，AAA 级），绝不用灰蓝替代正文；次级 `#424245`；辅助 `#6E6E73`（5.0:1，AA 级）。
3. **唯一品牌蓝**：主按钮 `#0071E3`；链接与描边按钮浅色 `#0066CC`、深色 `#2997FF`（Apple Night Link）。
4. **胶囊组件体系**：按钮 `border-radius: 980px`，无渐变、无重阴影；输入框 `10px` 圆角。
5. **纯白浮于浅灰**：卡片纯白 + 极轻描边 + 弥散轻阴影，去掉磨砂灰蒙感。

主题键沿用历史命名：`daylight` = 浅色、`orbital` = 深色（`theme.css` 同时兼容 `data-theme="light"` / `data-theme="dark"` 别名）；主题偏好三态 `daylight / orbital / auto` 由 `theme-boot.js` 在首屏防闪烁注入。

---

## 2. 权威 Token（`sfa_web/static/theme.css`）

### 2.1 浅色（`[data-theme="daylight"]` / `[data-theme="light"]`）

| Token | 值 | 用途 |
|---|---|---|
| `--canvas` | `#F5F5F7` | 画布底色（零蓝偏色中性浅灰） |
| `--canvas-glow` | `#F5F5F7` | 画布叠层（与画布同色 = 纯平） |
| `--surface` / `--surface-solid` / `--surface-card` | `#FFFFFF` | 卡片、面板、侧栏、抽屉 |
| `--surface-raised` | `#FFFFFF` | 悬浮态表面 |
| `--surface-sunken` / `--surface-nested` | `#FAFAFC` | 表头微灰、嵌套面板、日志底 |
| `--field-bg` | `#FFFFFF` | 输入框 / 下拉 / 文本域底 |
| `--ctrl-bg` / `--ctrl-bg-hover` | `#F5F5F7` / `#E8E8ED` | Neutral / Ghost 按钮底与 Hover |
| `--hairline` | `rgba(0,0,0,0.06)` | 卡片轻边 |
| `--hairline-strong` | `rgba(0,0,0,0.12)` | 较强分隔 |
| `--divider` | `#E8E8ED` | 行分割线 / 表格行线 |
| `--line-strong` | `#D2D2D7` | 输入框 / 极细分割线 |
| `--label` | `#1D1D1F` | 主文字墨色（AAA） |
| `--label-secondary` | `#424245` | 说明、副标题、表头、次要数据 |
| `--label-tertiary` | `#6E6E73` | 时间戳、脚注、辅助提示（AA） |
| `--placeholder` | `#86868B` | 输入占位符 |
| `--accent` | `#0066CC` | 链接、描边按钮文字、选中态强调 |
| `--accent-fill` | `#0071E3` | Primary 主按钮 / 己方聊天气泡 / 选中描边 |
| `--accent-fill-hover` | `#0077ED` | Primary Hover |
| `--accent-fill-active` | `#0066CC` | Primary Active |
| `--accent-soft` | `rgba(0,113,227,0.10)` | 柔和选中底色 |
| `--focus-ring` | `#0071E3` | 统一焦点环 |
| `--ok` / `--ok-soft` | `#248A3D` / `#EAF7EE` | 在线 / 成功徽章 |
| `--gold` / `--gold-soft` | `#B25000` / `#FFF4E5` | 告警 / 维护横幅 / 异常徽章 |
| `--danger` / `--danger-soft` | `#D70015` / `#FFF0F0` | 封禁 / 危险徽章 |
| `--ok-fill` / `--danger-fill` | `#248A3D` / `#D70015` | 实心语义按钮（开始种植 / Danger Hover） |
| `--nav-bg` / `--nav-divider` | `#FFFFFF` / `#E5E5EA` | 左侧导航纯白侧栏与极细分割线 |
| `--seg-track` / `--seg-thumb` | `#E8E8ED` / `#FFFFFF` | Apple 分段控件轨道与滑块 |
| `--chat-bg` / `--bubble-peer-bg` | `#F5F5F7` / `#FFFFFF` | 聊天消息流底 / 对方气泡 |
| `--chart-grid` / `--chart-axis` | `#E5E5EA` / `#6E6E73` | Canvas 图表网格与坐标轴文字 |
| `--chart-tip-bg` / `--chart-tip-bd` | `#FFFFFF` / `#D2D2D7` | 图表悬停浮层底与边 |
| `--card-shadow` | `0 2px 12px rgba(0,0,0,0.04)` | 卡片弥散轻阴影 |
| `--shadow` | `0 12px 32px rgba(0,0,0,0.10)` | 浮层 / 弹窗阴影 |

### 2.2 深色（`:root` / `[data-theme="orbital"]` / `[data-theme="dark"]`）

| Token | 值 | 用途 |
|---|---|---|
| `--canvas` / `--canvas-glow` | `#0B0B0D` | 纯黑沉稳基底 |
| `--surface` / `--surface-solid` / `--surface-card` | `#1D1D1F` | 卡片 / 面板 / 侧栏 |
| `--surface-raised` / `--surface-sunken` / `--surface-nested` / `--field-bg` / `--ctrl-bg` | `#2C2C2E` | 嵌套面板、输入框、Neutral 按钮底 |
| `--ctrl-bg-hover` | `#3A3A3C` | Neutral Hover / 分段滑块 |
| `--hairline` | `rgba(255,255,255,0.10)` | 卡片轻边 |
| `--hairline-strong` | `rgba(255,255,255,0.18)` | 较强分隔 |
| `--divider` | `rgba(255,255,255,0.10)` | 行分割线 |
| `--line-strong` | `#38383A` | 输入框细边 |
| `--label` / `--label-secondary` / `--label-tertiary` | `#F5F5F7` / `#D2D2D7` / `#98989D` | 文字三级 |
| `--placeholder` | `#86868B` | 输入占位符 |
| `--accent` | `#2997FF` | Night Link（链接 / 次级强调） |
| `--accent-fill` / `--accent-fill-hover` / `--accent-fill-active` | `#0071E3` / `#0077ED` / `#0066CC` | Primary 主按钮 |
| `--accent-soft` | `rgba(41,151,255,0.16)` | 选中底色 |
| `--ok` / `--gold` / `--danger` | `#30D158` / `#FF9F0A` / `#FF453A` | 深色语义色（各配半透明深色胶囊底） |
| `--nav-bg` / `--nav-divider` | `#1D1D1F` / `#38383A` | 侧栏与分割线 |
| `--seg-track` / `--seg-thumb` | `#2C2C2E` / `#3A3A3C` | 分段控件 |
| `--chat-bg` / `--bubble-peer-bg` | `#141416` / `#2C2C2E` | 聊天底 / 对方气泡 |
| `--chart-grid` / `--chart-axis` | `rgba(255,255,255,0.10)` / `#98989D` | 图表网格 / 轴标 |
| `--chart-tip-bg` / `--chart-tip-bd` | `#1D1D1F` / `#38383A` | 图表浮层 |
| `--card-shadow` | `0 2px 12px rgba(0,0,0,0.30)` | 卡片阴影 |
| `--shadow` | `0 16px 40px rgba(0,0,0,0.56)` | 浮层阴影 |

### 2.3 字体 / 圆角 / 间距

```css
--font-sans: "SF Pro SC", "SF Pro Text", "PingFang SC", "Segoe UI",
             "Microsoft YaHei UI", "Microsoft YaHei", -apple-system,
             BlinkMacSystemFont, "Helvetica Neue", Arial, sans-serif;
--font-mono: "SF Mono", ui-monospace, Menlo, Consolas, "Cascadia Mono", monospace;

--r-card: 18px;
--r-field: 10px;
--r-pill: 980px;

--s1: 4px; --s2: 8px; --s3: 12px; --s4: 16px; --s6: 24px; --s8: 32px; --s12: 48px;
--topbar-h: 44px;
```

> 旧 Web 端灰蓝 / Tailwind 硬编码值（`#F2F5FA`、`#0F172A`、`#4A5670`、`#7A8699`、`#070B18`、`#101828`、`#9AA8C2`、`#63708C`、`#2563EB`、`#5B8DEF`、`#E9EEF7`、`#0B1226`、`#64748b`、`#94a3b8`、`#cbd5e1`、`#f1f5f9`）已全站清零，**禁止再出现**。

---

## 3. 字体清晰度与 Windows 渲染红线

1. **双端统一无衬线栈**：`body`、按钮、表单、表格、聊天、弹窗全部使用 `var(--font-sans)`。
2. **等宽仅限代码 / 日志 / TOML / UDID**：`code, kbd, pre, .mono` 使用 `var(--font-mono)`；**用户邮箱、用户表、邀请码列表正文保持无衬线**。
3. **禁止用 `opacity: 0.6 / 0.7` 制造灰字**：辅助文字一律使用实色 Token（`--label-secondary` / `--label-tertiary`）。
4. **浅色模式不全局强制 `-webkit-font-smoothing: antialiased`**：保留 Windows ClearType 原生子像素锐利渲染；仅深色主题（`[data-theme="orbital"] body`）与深蓝实心按钮白字启用抗锯齿；浅色显式 `-webkit-font-smoothing: auto`。
5. **字号尺度**：正文基准 `14px`（`line-height: 1.5`）；表格与辅助信息下限 `12px`；大标题 `font-weight: 600` + `letter-spacing: -0.02em`。
6. **数字统一等宽对齐**：`body` 与所有 KPI / 在线时长 / 流量 / 延迟 / 表格数字使用 `font-variant-numeric: tabular-nums`。

---

## 4. 胶囊按钮体系（`app.css` Gate 14F 段）

所有按钮 `border-radius: var(--r-pill)`（980px），`font-weight: 500`，无渐变、无重阴影。

| 类型 | 类名 | 浅色 | 深色 |
|---|---|---|---|
| Primary | `.btn.primary` / `.btn.primary-solid` / `button.primary` | 实心 `#0071E3` + `#FFFFFF` 字；Hover `#0077ED`；Active `#0066CC` | 同浅色 |
| Secondary | `.btn.secondary` / `.btn.outline` | 透明底 + `1px solid #0066CC` + `#0066CC` 字；Hover 翻实心 `#0071E3` + 白字 | 描边 `#2997FF` |
| Neutral / Ghost | `.btn` / `.btn.ghost` / `.drawer-toggle` | `#F5F5F7` 底 + `#1D1D1F` 字；Hover `#E8E8ED`；无边框 | `#2C2C2E` 底 + `#F5F5F7`；Hover `#3A3A3C` |
| Danger | `.btn.danger` | `#FFF0F0` 底 + `rgba(215,0,21,.22)` 边 + `#D70015` 字；Hover 实心 `#D70015` + 白字 | 半透明红底 + `#FF453A` |
| 开始种植 CTA（Gate 21J） | `.btn.primary` | 实心 Apple 蓝 `#0071E3` + 白字（运行中才切换 `.btn.danger` 红底「停止种植」） | 同浅色 |
| 紧凑尺寸 | `.btn.sm` | `padding: 6px 14px; font-size: 13px` | — |

- **统一焦点环**：`:focus-visible { outline: 2px solid var(--focus-ring); outline-offset: 2px; }` 仅用于**非输入类交互控件**（按钮 / 链接 / 分段项 / Tab / 开关 / 头像按钮）；**文本类输入控件一律走下方 4.1.1 的单线细框线规则，严禁叠加 outline 双线框**。
- 常规尺寸 `padding: 9px 20px`；图标按钮 `.icon-btn` 为圆形 32px；`.user-more-btn` 圆形 30px。
- 禁用的通栏推送按钮（`.release-btn.is-muted / :disabled`）必须保持中性底，不得被主按钮蓝覆盖。

### 4.1 输入框 / 下拉 / 开关

- 输入框、`select`、`textarea`：`background-color: var(--field-bg)`（纯白 / `#2C2C2E`）+ `1px solid var(--line-strong)` + `border-radius: 10px`；文字 `var(--label)`。
- 聚焦态（Gate 17C 起强制）：**单线 1px 细框线** —— `border-color: var(--accent)` + `outline: none` + `box-shadow: none`（详见 4.1.1）。
- 开关：轨道 `--seg-track`，选中 `#0071E3`，圆钮纯白带 1px 轻影。
- `select` 需用 `background-color` 而非 `background` 简写，避免抹掉原生下拉箭头。

### 4.1.1 输入控件焦点硬性规则（Gate 17C 永久固化）

> **所有文本类输入控件（`input`、`textarea`、`select` 及自定义组合框输入）获得焦点（`:focus` / `:focus-visible`）时，必须使用单线细框线（`border: 1px solid var(--accent)`，同时设置 `outline: none; box-shadow: none`），严禁叠加 `outline-offset` 或多层 `box-shadow` 形成双线框 / 粗光晕；非输入类交互控件（按钮、链接、Tab、开关）仍保留可访问的 `:focus-visible` 焦点指示。**

- 落地位置：`static/app.css` 末尾「Gate 17C」段统一收口 `input:not([type="checkbox"]):not([type="radio"]):focus`、`select:focus`、`textarea:focus` 与对应 `:focus-visible`；聊天输入框、`.input`、Combobox（`.combo-input`）等局部规则同步对齐。
- 认证门面 `static/auth.css`：`.auth-input:focus` / `.auth-input:focus-visible` 同样为单线 1px 细框线，不再叠加 `outline` 或 `0 0 0 3px` 光晕。
- 允许保留的例外：颜色/背景按钮/卡片等**非文本控件**的 `:focus-visible` 外框；复选框图标自身的 `:focus-visible` 轨道指示。
- 新增组件自检：任何新的输入控件必须复用上述规则，不得再写 `outline: 2px solid` + `outline-offset` 的输入框焦点样式。

### 4.2 Apple 分段控件

`.settings-tabs` / `.cf-range-pills`：`--seg-track` 胶囊轨道 + 选中项 `--seg-thumb` 滑块 + 轻阴影 + `var(--label)` 清晰选中字（深色轨道 `#2C2C2E` / 滑块 `#3A3A3C`）。

### 4.3 导航栏（`base.html` / `.rail`）

纯白侧栏浮于 `#F5F5F7` 画布（深色 `#1D1D1F`）；**未选中菜单项为 `#1D1D1F` 墨色**，Hover `#F5F5F7` 底；选中态 `rgba(0,113,227,.10)` 淡蓝底 + `#0071E3` 蓝字（`font-weight: 500`）；保留现有菜单顺序与 2 条 `#E5E5EA`（深色 `#38383A`）极细分割线。

### 4.4 列表与滚动条

- 用户管理列表（`.user-list-scroll`）、邀请码列表（`.invite-list-scroll`）、聊天会话（`.chat-rooms`）、消息流（`.chat-stream`）、成员栏（`.chat-members-list`）、设置抽屉滚动区、手册目录（`.manual-toc`）统一 `scrollbar-width: none` + `::-webkit-scrollbar { display: none }`，保留滚轮 / 触控平滑滚动。

### 4.5 卡片 / 表格 / KPI / 聊天

- 面板与卡片：`background: var(--surface-card)` + `1px solid var(--hairline)` + `box-shadow: var(--card-shadow)`，`backdrop-filter: none`。
- 表格：表头 `var(--label-secondary)` 600 字重 + 表头底 `var(--surface-solid)`；正文 `var(--label)`；行分割 `var(--divider)`；用户邮箱 `var(--label-tertiary)`。
- KPI 卡片（`.user-kpi`）：纯白 + 轻阴影 + 16px 圆角；选中 `border-color: var(--accent-fill)` + `0 0 0 3px color-mix(in srgb, var(--accent-fill) 14%, transparent)`；状态色变体 ok/gold/danger 同理。
- 聊天：己方气泡 `#0071E3` 纯白字；对方气泡 `var(--bubble-peer-bg)`（纯白 / `#2C2C2E`）+ 深墨 / 浅墨字；消息流底 `var(--chat-bg)`；引用块左侧 3px 主蓝条。
- 状态徽章（`.badge`）：`12px`；`.ok/.online` → `--ok/-soft`；`.gold/.waiting` → `--gold/-soft`；`.danger/.error` → `--danger/-soft`。

### 4.6 图表（`status` / CF 监控）

- Canvas 网格、坐标轴文字、悬停 Tooltip 一律读取 `--chart-grid` / `--chart-axis` / `--chart-tip-bg` / `--chart-tip-bd`，随浅深主题实时切换，禁止硬编码颜色。
- 状态页首屏只展示与最终图表等高的骨架屏（`#monitorSkeleton`，236px），所有图表容器初始 `hidden`；仅在接口明确返回未启用 / CF 不可用时才降级旧图，禁止旧图闪现与 CLS。

---

## 5. 认证门面（`static/auth.css`）

- 保持 2K 深空主视觉与毛玻璃卡的暗色氛围（`/login`、`/register`、`/admin`、`/banned`、`/maintenance`）。
- 字体栈与全站一致（`--cosmos-font` = Apple 无衬线栈）；主按钮 `.auth-submit` / `.auth-modal-agree` 为实心 `#0071E3` 胶囊（980px），无渐变；分段 Tab 选中态实心蓝 + 白字；次要文案对比度已提亮（`#C7D6EE` / `#9FB3D4`）。
- 仅当 `prefers-reduced-motion: reduce` 时关闭呼吸 / 视差动效。

---

## 6. 新页面自检清单

- [ ] 是否只使用 `theme.css` 的语义 Token？有无新增硬编码色值（尤其旧灰蓝 / Tailwind 灰）？
- [ ] 按钮是否使用 `.btn` 体系（Primary / Secondary / Neutral / Danger）且为 980px 胶囊？
- [ ] 输入框是否纯白底 + `--line-strong` 细边 + 10px 圆角？
- [ ] 输入框获焦是否为**单线 1px 细框线**（`border-color: var(--accent)`，无 `outline` / 光晕叠加）？
- [ ] 文字是否全部实色墨色、无 `opacity` 造灰字？数字是否 `tabular-nums`？
- [ ] 是否通过 `maintenance` 守卫（普通用户在维护期被 303 到 `/maintenance`；管理员见顶部琥珀横幅）？
- [ ] 是否兼容双主题（浅 `daylight` / 深 `orbital`）与移动端断点、横向溢出为 0？
- [ ] 是否零内联脚本、零外部 CDN（严格 CSP）？
- [ ] `tests/test_gate14f.py` 的 Token / 按钮 / 字体回归测试是否仍然通过？


---

## 7. Apple Web UI 强制反模式规范（Gate 21J 永久固化）

> 以下 5 条为**硬性排版与美学禁令**，适用于 `sfa_web/` 下全部工作台式页面（尤其 `/app/farm` 与样本管理列表）。违反任一条视为未完成。

1. **禁止异高双列强制拉伸**：左右卡片高度差 > 80px 时，禁止用等高双列制造大面积空白；优先使用**全宽纵向节奏**（单列多段，最大内容宽 `1120px` 居中，卡片间距 `16px`），或将高度相近的紧凑条并排（如 4 项指标横向信息带）。不得再用 `align-items: stretch` 的 `two-col` 把矮卡片拉成黑洞。
2. **禁止边框汤（Border Soup）**：大卡片内部的子项（如 24 格地块、4 项资料指标、5 个订单槽位、策略方案卡）优先采用**无边框浅色填充（tonal surface，`--surface-subtle`）**或仅保留极细分割线（`--divider-subtle` = `rgba(255,255,255,0.06)` / `rgba(0,0,0,0.05)`）；**严禁** 20 个网格同时使用高饱和彩色全框描边。地块、订单槽、指标格一律 `border: 0` + 柔色底。
3. **语义色克制原则**：
   - `开始种植` / 主启动按钮：永远使用 Primary Blue（`--accent-fill` = `#0071E3`），**禁止**变红或变绿；
   - `停止种植` / 危险破坏操作：仅在任务真实运行中或确认删除时使用 Red（`--danger-fill` = `#D70015` / 深色 `#FF453A`）；
   - 状态强调（如 `可收获`、`等待恢复`）优先使用**小圆点 + 柔色文字 / 极淡底色**（`--plot-ready-bg`：暗色 `rgba(48,209,88,0.10)`、亮色 `rgba(36,138,61,0.08)`），禁止大面积荧光绿 / 荧光蓝轰炸或粗绿全边框。
4. **扁平层级（最多两层容器）**：页面底色（`--canvas`）→ 卡片（`--surface-card`）→ 轻量填充项（`--surface-subtle`）；禁止 3 层及以上套框描边，禁止“卡片里套带框小卡再套带框小格”。
5. **长列表必做分页或折叠**：单页卡片数超过 24 项时，必须提供紧凑分页（默认每页 24 项：上一页 / 页码 / 下一页，切换分类或筛选自动回到第 1 页）或按分组折叠，禁止一次性纵向堆叠 100+ 卡片。

### 7.1 自动种植页段落顺序（Gate 21J 固化）

1. 统一顶栏（`自动种植` + 状态徽标 + 右侧主操作胶囊按钮）；
2. 紧贴顶栏下方的极薄单行状态 / 异常 tint strip（`#live`，禁止在空白区悬空漂浮）；
3. 游戏个人资料（横向信息带：身份 + 4 项无边框指标 + 同步日期 / 同步广场 / 重采）；
4. 24 格花园数字孪生（全宽 6×4 冷静矩阵，移动端 4 列 / 3 列自适应）；
5. 花园订单（全宽 5 列横向紧凑带 + 底部 `+ 高级参数` 折叠行）；
6. 种植策略（4 段 Tab、行内保底、批次对齐、像素画模板与效果预览）；
7. 运行选项（Toggle 开关网格）。
