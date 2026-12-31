"""SQLite 数据层：连接、建表、幂等迁移、三个查询入口。

约定
----
- 每个函数自开连接，不做跨调用连接复用；SQLite WAL 下这足够快，也避免线程共享问题。
- 需要「读-改-写」原子性的地方（分配端口、核销邀请码与票据）一律走 `tx()`，内部 `BEGIN IMMEDIATE`。
- 迁移失败必须抛错让进程起不来，不允许静默跳过 —— 静默跳过会在生产上留下半张表。
"""
from __future__ import annotations

import sqlite3
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from . import config

SCHEMA_VERSION = 33

DEVICES_COLUMNS = (
    "id", "user_id", "name", "platform", "token_hash", "secret_hash", "frp_user",
    "remote_port", "local_ip", "hdc_port", "last_seen_at", "total_online_seconds",
    "total_down_bytes", "app_version_code", "app_version_name", "tunnel_token_hash",
    "tunnel_token_plain", "revoked_reason", "rebind_count", "rebind_window_at",
    "revoked_at", "created_at",
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    email              TEXT    NOT NULL UNIQUE,
    role               TEXT    NOT NULL DEFAULT 'user',
    -- Gate 16C：初始管理员标记（唯一保护：不可被降级 / 封禁 / 删除，仅其可撤销授权管理员）
    is_initial_admin   INTEGER NOT NULL DEFAULT 0,
    status             TEXT    NOT NULL DEFAULT 'active',
    session_ver        INTEGER NOT NULL DEFAULT 1,
    disclaimer_version TEXT    NOT NULL DEFAULT '',
    disclaimer_at      INTEGER NOT NULL DEFAULT 0,
    -- Gate 10C v9：注册强同意落库时间（与 disclaimer_at 同步写入）
    disclaimer_accepted_at INTEGER NOT NULL DEFAULT 0,
    -- Gate 10C v9：当前生效接入通道（app / frp / ''），双通道严格互斥
    active_channel     TEXT    NOT NULL DEFAULT '',
    -- Gate 13B v10：账号允许使用的通道（app / frp / any，历史存量默认 any，管理员固定 any）
    allowed_channel    TEXT    NOT NULL DEFAULT 'any',
    -- Gate 13B v10：管理员密码哈希（PBKDF2-SHA256；普通用户为空）
    password_hash      TEXT    NOT NULL DEFAULT '',
    -- Gate 14A v11：离线古诗文匿名昵称（用户管理 / 后续聊天共用）
    nickname           TEXT    NOT NULL DEFAULT '',
    -- Gate 14A v11：封禁状态（0=未封禁；-1=永久封禁；>0=到期时间戳）
    banned_until       INTEGER NOT NULL DEFAULT 0,
    ban_reason         TEXT    NOT NULL DEFAULT '',
    banned_at          INTEGER NOT NULL DEFAULT 0,
    banned_by          INTEGER NOT NULL DEFAULT 0,
    -- Gate 14I v15：聊天禁言（0=未禁言；-1=永久禁言；>0=解禁时间戳）与原因
    muted_until        INTEGER NOT NULL DEFAULT 0,
    mute_reason        TEXT    NOT NULL DEFAULT '',
    muted_at           INTEGER NOT NULL DEFAULT 0,
    muted_by           INTEGER NOT NULL DEFAULT 0,
    -- Gate 14A v11：AI 异常诊断缓存（JSON：tags / advice / model / at）
    ai_tags_json       TEXT    NOT NULL DEFAULT '',
    created_at         INTEGER NOT NULL,
    last_login_at      INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS invites (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    code        TEXT    NOT NULL UNIQUE,
    max_uses    INTEGER NOT NULL DEFAULT 1,
    used_count  INTEGER NOT NULL DEFAULT 0,
    expires_at  INTEGER NOT NULL,
    created_by  INTEGER,
    note        TEXT    NOT NULL DEFAULT '',
    revoked_at  INTEGER NOT NULL DEFAULT 0,
    created_at  INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS invite_uses (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    invite_id  INTEGER NOT NULL,
    user_id    INTEGER NOT NULL,
    created_at INTEGER NOT NULL,
    UNIQUE(invite_id, user_id)
);

CREATE TABLE IF NOT EXISTS verify_codes (
    email      TEXT    NOT NULL,
    purpose    TEXT    NOT NULL,
    code_hash  TEXT    NOT NULL,
    expires_at INTEGER NOT NULL,
    tries      INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL,
    PRIMARY KEY (email, purpose)
);

CREATE TABLE IF NOT EXISTS tickets (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_hash TEXT    NOT NULL UNIQUE,
    user_id     INTEGER NOT NULL,
    purpose     TEXT    NOT NULL DEFAULT 'bind',
    expires_at  INTEGER NOT NULL,
    used_at     INTEGER NOT NULL DEFAULT 0,
    created_at  INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS devices (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id      INTEGER NOT NULL,
    name         TEXT    NOT NULL DEFAULT '我的手机',
    platform     TEXT    NOT NULL DEFAULT 'android',
    token_hash   TEXT    NOT NULL UNIQUE,
    secret_hash  TEXT    NOT NULL,
    frp_user     TEXT    NOT NULL,
    remote_port  INTEGER NOT NULL,
    local_ip     TEXT    NOT NULL DEFAULT '127.0.0.1',
    hdc_port     INTEGER,
    last_seen_at INTEGER NOT NULL DEFAULT 0,
    total_online_seconds INTEGER NOT NULL DEFAULT 0,
    total_down_bytes     INTEGER NOT NULL DEFAULT 0,
    app_version_code     INTEGER NOT NULL DEFAULT 0,
    app_version_name     TEXT    NOT NULL DEFAULT '',
    tunnel_token_hash    TEXT    NOT NULL DEFAULT '',
    tunnel_token_plain   TEXT    NOT NULL DEFAULT '',
    revoked_reason       TEXT    NOT NULL DEFAULT '',
    rebind_count         INTEGER NOT NULL DEFAULT 0,
    rebind_window_at     INTEGER NOT NULL DEFAULT 0,
    revoked_at   INTEGER NOT NULL DEFAULT 0,
    created_at   INTEGER NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS devices_one_active_per_user
    ON devices(user_id) WHERE revoked_at = 0;
-- v6：frp_user / remote_port 只需在活动设备间唯一，已吊销行允许释放给新设备复用。
CREATE UNIQUE INDEX IF NOT EXISTS devices_active_frp_user
    ON devices(frp_user) WHERE revoked_at = 0;
CREATE UNIQUE INDEX IF NOT EXISTS devices_active_remote_port
    ON devices(remote_port) WHERE revoked_at = 0;

CREATE TABLE IF NOT EXISTS audit_log (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    actor_type TEXT    NOT NULL DEFAULT 'system',
    actor_id   INTEGER NOT NULL DEFAULT 0,
    action     TEXT    NOT NULL,
    target     TEXT    NOT NULL DEFAULT '',
    ip         TEXT    NOT NULL DEFAULT '',
    detail     TEXT    NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS audit_log_created ON audit_log(created_at);

CREATE TABLE IF NOT EXISTS app_settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL DEFAULT ''
);

-- 唯一配置中心：每设备 × 每模块一份配置。
-- revision 做乐观锁：写入必须带 expected_revision，不匹配即 409，
-- 避免 Web 与 App 同时改同一模块时静默覆盖。
CREATE TABLE IF NOT EXISTS device_config (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    device_id   INTEGER NOT NULL,
    module      TEXT    NOT NULL,
    value_json  TEXT    NOT NULL DEFAULT '{}',
    revision    INTEGER NOT NULL DEFAULT 1,
    updated_by  TEXT    NOT NULL DEFAULT 'system',
    updated_at  INTEGER NOT NULL,
    UNIQUE(device_id, module)
);

CREATE INDEX IF NOT EXISTS device_config_lookup
    ON device_config(device_id, module);

-- 配置变更流水：SSE 断线重连后按 id 补齐，也用于审计。
CREATE TABLE IF NOT EXISTS config_events (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    device_id        INTEGER NOT NULL,
    module           TEXT    NOT NULL,
    revision         INTEGER NOT NULL,
    value_json       TEXT    NOT NULL DEFAULT '{}',
    source           TEXT    NOT NULL DEFAULT '',
    origin_client_id TEXT    NOT NULL DEFAULT '',
    created_at       INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS config_events_lookup
    ON config_events(device_id, id);

CREATE TABLE IF NOT EXISTS kicked_tokens (
    token_hash TEXT PRIMARY KEY,
    reason     TEXT    NOT NULL DEFAULT 'KICKED_OUT',
    created_at INTEGER NOT NULL
);

-- 心跳延迟采样（Gate 7C）：每次 /link/ping 记一条，每设备只保留最近 40 条，
-- 供连接页绘制 Uptime Kuma 风格延迟竖条与在线率。
CREATE TABLE IF NOT EXISTS heartbeats (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    device_id  INTEGER NOT NULL,
    ok         INTEGER NOT NULL DEFAULT 1,
    rtt_ms     INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS heartbeats_device ON heartbeats(device_id, id);

-- 新手向导 UDID 登记与 AGC 自动签发请求（Gate 7C）：udid 唯一，重复提交幂等。
CREATE TABLE IF NOT EXISTS sign_requests (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER NOT NULL,
    device_id  INTEGER NOT NULL DEFAULT 0,
    udid       TEXT    NOT NULL UNIQUE,
    status     TEXT    NOT NULL DEFAULT 'queued',
    message    TEXT    NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS sign_requests_user ON sign_requests(user_id, id);

-- Gate 9A v7：用户设置（与 App 设置页字段对齐，Web/App 双向同步）
CREATE TABLE IF NOT EXISTS user_settings (
    user_id    INTEGER PRIMARY KEY,
    value_json TEXT    NOT NULL DEFAULT '{}',
    revision   INTEGER NOT NULL DEFAULT 1,
    updated_by TEXT    NOT NULL DEFAULT 'system',
    updated_at INTEGER NOT NULL DEFAULT 0
);

-- Gate 9A v7：系统设置（管理员：云端视觉 API / SMTP / 注册策略）
CREATE TABLE IF NOT EXISTS system_settings (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL DEFAULT '',
    updated_by TEXT NOT NULL DEFAULT '',
    updated_at INTEGER NOT NULL DEFAULT 0
);

-- Gate 9A v7：邀请码管理（新管理端；旧 invites 表数据在迁移时复制过来）
-- expires_at = 0 表示永久有效。
CREATE TABLE IF NOT EXISTS invite_codes (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    code       TEXT    NOT NULL UNIQUE,
    max_uses   INTEGER NOT NULL DEFAULT 1,
    used_count INTEGER NOT NULL DEFAULT 0,
    expires_at INTEGER NOT NULL DEFAULT 0,
    note       TEXT    NOT NULL DEFAULT '',
    created_by INTEGER NOT NULL DEFAULT 0,
    revoked_at INTEGER NOT NULL DEFAULT 0,
    -- Gate 10C v9：每人 1 枚一次性专属邀请码 + 裂变追踪
    owner_user_id   INTEGER NOT NULL DEFAULT 0,
    used_by_user_id INTEGER NOT NULL DEFAULT 0,
    used_at         INTEGER NOT NULL DEFAULT 0,
    source          TEXT    NOT NULL DEFAULT 'admin',
    -- Gate 13B v10：邀请码指定通道（app / frp / any）
    allowed_channel TEXT    NOT NULL DEFAULT 'any',
    created_at INTEGER NOT NULL
);

-- Gate 10B v8：种植任务期望状态（服务端重启/升级/隧道离线绝不改写，仅用户手动停止/解绑/致命配置缺失才置 0）
CREATE TABLE IF NOT EXISTS farm_desired_state (
    user_id        INTEGER PRIMARY KEY,
    desired_running INTEGER NOT NULL DEFAULT 0,
    config_json    TEXT    NOT NULL DEFAULT '{}',
    updated_at     INTEGER NOT NULL DEFAULT 0
);

-- Gate 13A：任务在线时长唯一真相源（每用户一行；容器重启后累计不丢失）
CREATE TABLE IF NOT EXISTS task_duration (
    user_id            INTEGER PRIMARY KEY,
    session_started_at INTEGER NOT NULL DEFAULT 0,
    last_settle_at     INTEGER NOT NULL DEFAULT 0,
    total_seconds      INTEGER NOT NULL DEFAULT 0,
    updated_at         INTEGER NOT NULL DEFAULT 0
);

-- Gate 13A：邮件通知汇总队列（每小时 / 每日汇总模式下暂存触发事件）
CREATE TABLE IF NOT EXISTS notify_queue (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id      INTEGER NOT NULL,
    kind         TEXT    NOT NULL,
    payload_json TEXT    NOT NULL DEFAULT '{}',
    created_at   INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS notify_queue_user ON notify_queue(user_id, id);

-- Gate 14A v11：封禁 / 启封审计记录（历史追溯）
CREATE TABLE IF NOT EXISTS ban_logs (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id      INTEGER NOT NULL,
    action       TEXT    NOT NULL DEFAULT 'ban',
    reason       TEXT    NOT NULL DEFAULT '',
    days         INTEGER NOT NULL DEFAULT 0,
    banned_until INTEGER NOT NULL DEFAULT 0,
    actor_id     INTEGER NOT NULL DEFAULT 0,
    created_at   INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS ban_logs_user ON ban_logs(user_id, id);

-- Gate 14B v12：聊天交流（微信风实时聊天）
-- Gate 14E v13：引用回复 reply_to_msg_id + @群成员 mentions_json（被 @ 的 user_id 数组 JSON）
CREATE TABLE IF NOT EXISTS chat_messages (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    room_key        TEXT    NOT NULL,
    sender_id       INTEGER NOT NULL,
    msg_type        TEXT    NOT NULL DEFAULT 'text',
    content         TEXT    NOT NULL DEFAULT '',
    media_key       TEXT    NOT NULL DEFAULT '',
    media_storage   TEXT    NOT NULL DEFAULT 'local',
    media_mime      TEXT    NOT NULL DEFAULT '',
    deleted         INTEGER NOT NULL DEFAULT 0,
    reply_to_msg_id INTEGER NOT NULL DEFAULT 0,
    mentions_json   TEXT    NOT NULL DEFAULT '[]',
    created_at      INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS chat_messages_room ON chat_messages(room_key, id);
CREATE INDEX IF NOT EXISTS chat_messages_created ON chat_messages(created_at);

-- Gate 14G v14：管理员删除一级规则异常标签后的忽略记录（当前触发窗口内不再重复出现）
CREATE TABLE IF NOT EXISTS tag_dismissals (
    user_id      INTEGER NOT NULL,
    tag_key      TEXT    NOT NULL,
    dismissed_at INTEGER NOT NULL,
    expires_at   INTEGER NOT NULL,
    PRIMARY KEY (user_id, tag_key)
);

CREATE TABLE IF NOT EXISTS chat_read_state (
    user_id          INTEGER NOT NULL,
    room_key         TEXT    NOT NULL,
    last_read_msg_id INTEGER NOT NULL DEFAULT 0,
    updated_at       INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (user_id, room_key)
);

CREATE TABLE IF NOT EXISTS sample_assets (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    category           TEXT    NOT NULL,
    name               TEXT    NOT NULL,
    scope              TEXT    NOT NULL DEFAULT 'user',
    owner_user_id      INTEGER,
    status             TEXT    NOT NULL DEFAULT 'active',
    source             TEXT    NOT NULL DEFAULT 'manual',
    file_path          TEXT    NOT NULL,
    thumb_path         TEXT    NOT NULL DEFAULT '',
    width              INTEGER NOT NULL DEFAULT 0,
    height             INTEGER NOT NULL DEFAULT 0,
    ref_width          INTEGER NOT NULL DEFAULT 0,
    ref_height         INTEGER NOT NULL DEFAULT 0,
    roi_json           TEXT    NOT NULL DEFAULT '[]',
    threshold          REAL,
    params_json        TEXT    NOT NULL DEFAULT '{}',
    device_fingerprint TEXT    NOT NULL DEFAULT '',
    screen_size        TEXT    NOT NULL DEFAULT '',
    hit_count          INTEGER NOT NULL DEFAULT 0,
    miss_count         INTEGER NOT NULL DEFAULT 0,
    last_hit_at        INTEGER NOT NULL DEFAULT 0,
    last_miss_at       INTEGER NOT NULL DEFAULT 0,
    promoted_from      INTEGER NOT NULL DEFAULT 0,
    note               TEXT    NOT NULL DEFAULT '',
    created_by         INTEGER NOT NULL DEFAULT 0,
    created_at         INTEGER NOT NULL,
    updated_at         INTEGER NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_sample_assets_identity ON sample_assets(
    category, name, scope, COALESCE(owner_user_id, 0),
    device_fingerprint, screen_size, status
);
CREATE INDEX IF NOT EXISTS ix_sample_assets_category ON sample_assets(category, scope, status);
CREATE INDEX IF NOT EXISTS ix_sample_assets_status ON sample_assets(status);

-- Gate 18D：10 分钟一次性接入码（无 Cookie 侧载闭环）。
-- 只存 SHA256（token_hash），不落明文；request_id 绑定本次签发，允许轮询与下载整个闭环。
CREATE TABLE IF NOT EXISTS install_helper_tokens (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    token_hash   TEXT    NOT NULL UNIQUE,
    user_id      INTEGER NOT NULL,
    request_id   INTEGER NOT NULL DEFAULT 0,
    created_at   INTEGER NOT NULL,
    expires_at   INTEGER NOT NULL,
    consumed_at  INTEGER NOT NULL DEFAULT 0,
    last_used_at INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_install_helper_tokens_user ON install_helper_tokens(user_id, id);

-- Gate 21A v20：标准作物档案（15 种花 + 可扩展 C16+）
CREATE TABLE IF NOT EXISTS crop_catalog (
    crop_code         TEXT    PRIMARY KEY,
    name              TEXT    NOT NULL UNIQUE,
    grow_minutes      INTEGER NOT NULL,
    planet            TEXT    NOT NULL DEFAULT '',
    unlock_method     TEXT    NOT NULL DEFAULT '',
    is_unlocked       INTEGER NOT NULL DEFAULT 1,
    current_tier      INTEGER NOT NULL DEFAULT 1,
    harvested_qty     INTEGER NOT NULL DEFAULT 0,
    stage_tiers_json  TEXT    NOT NULL DEFAULT '[]',
    stage_ratios_json TEXT    NOT NULL DEFAULT '{"seedling":[0.0,0.35],"bud":[0.35,0.95],"mature":[0.95,1.0]}',
    icon_path         TEXT    NOT NULL DEFAULT '',
    seed_sample_key   TEXT    NOT NULL DEFAULT '',
    sort_order        INTEGER NOT NULL DEFAULT 0,
    updated_at        INTEGER NOT NULL,
    stock_qty         INTEGER NOT NULL DEFAULT 0,
    reserve_min_qty   INTEGER NOT NULL DEFAULT 0,
    -- Gate 21H v24：低库存保底动作（auto 探测好友采集失败回落 plant / plant 直接补种 / friend_harvest 仅入好友采集队列）
    reserve_action    TEXT    NOT NULL DEFAULT 'auto'
);

-- Gate 21A v20：1~24 号地块数字孪生台账（每用户 24 行，1 号最上方右侧顶点 → 24 号左下角最底格）
CREATE TABLE IF NOT EXISTS plot_twin_state (
    user_id          INTEGER NOT NULL,
    plot_no          INTEGER NOT NULL,
    row_idx          INTEGER NOT NULL,
    col_idx          INTEGER NOT NULL,
    is_unlocked      INTEGER NOT NULL DEFAULT 1,
    state            TEXT    NOT NULL DEFAULT 'unknown',
    crop_code        TEXT    NOT NULL DEFAULT '',
    planted_at       INTEGER,
    mature_at        INTEGER,
    data_source      TEXT    NOT NULL DEFAULT 'unknown',
    last_verified_at INTEGER,
    updated_at       INTEGER NOT NULL,
    -- Gate 21N v29：用户手动「同步地块」标记，下轮进园全盘逐格对账后清除
    needs_sync       INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (user_id, plot_no)
);
CREATE INDEX IF NOT EXISTS ix_plot_twin_state_user ON plot_twin_state(user_id, plot_no);

-- Gate 21A v20：花园订单多槽位数字孪生（为 Gate 21B 预建底座，支持 1~8 槽动态扩展）
CREATE TABLE IF NOT EXISTS order_slot_twin (
    user_id        INTEGER NOT NULL,
    slot_no        INTEGER NOT NULL,
    status         TEXT    NOT NULL DEFAULT 'unknown',
    ready_at       INTEGER,
    slot_box_json  TEXT    NOT NULL DEFAULT '',
    last_synced_at INTEGER,
    updated_at     INTEGER NOT NULL,
    PRIMARY KEY (user_id, slot_no)
);
CREATE INDEX IF NOT EXISTS ix_order_slot_twin_user ON order_slot_twin(user_id, slot_no);

-- Gate 21A v20：多主题全局 UI 样本元数据（绿草 / 雪景 × 8 控件）
CREATE TABLE IF NOT EXISTS ui_theme_assets (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    theme_id        TEXT    NOT NULL,
    control_key     TEXT    NOT NULL,
    asset_path      TEXT    NOT NULL DEFAULT '',
    core_inset      INTEGER NOT NULL DEFAULT 0,
    match_threshold REAL    NOT NULL DEFAULT 0.84,
    enabled         INTEGER NOT NULL DEFAULT 1,
    updated_at      INTEGER NOT NULL,
    UNIQUE(theme_id, control_key)
);
-- Gate 21E v21：用户智能种植策略（默认 single_crop 100% 兼容单一作物循环）
CREATE TABLE IF NOT EXISTS user_planting_policy (
    user_id            INTEGER PRIMARY KEY,
    mode               TEXT    NOT NULL DEFAULT 'single_crop',
    day_start          TEXT    NOT NULL DEFAULT '08:30',
    day_end            TEXT    NOT NULL DEFAULT '22:00',
    day_min_minutes    INTEGER NOT NULL DEFAULT 120,
    custom_plan_json   TEXT    NOT NULL DEFAULT '{}',
    updated_at         INTEGER NOT NULL,
    low_stock_action   TEXT    NOT NULL DEFAULT 'plant_first',
    -- Gate 21H v24：不同批次作物进度对齐（默认关闭；Gate 21L 起固定按 15 分钟执行）
    batch_align_enabled      INTEGER NOT NULL DEFAULT 0,
    batch_align_max_wait_min INTEGER NOT NULL DEFAULT 15,
    -- Gate 21L v25：低库存保底临时接管快照（JSON，不覆盖用户主策略）
    reserve_override_json    TEXT    NOT NULL DEFAULT '{}'
);
-- Gate 21F v22：游戏个人资料每日首次采集（按 user_id 严格隔离；collected_day 为东八区日期）
CREATE TABLE IF NOT EXISTS user_game_profile (
    user_id         INTEGER PRIMARY KEY,
    game_nickname   TEXT    NOT NULL DEFAULT '',
    star_id         TEXT    NOT NULL DEFAULT '',
    explored_days   INTEGER,
    points          INTEGER,
    planets_count   INTEGER,
    total_flowers   INTEGER,
    badges_count    INTEGER,
    total_energy    INTEGER,
    active_badge    TEXT    NOT NULL DEFAULT '',
    collected_day   TEXT    NOT NULL DEFAULT '',
    updated_at      INTEGER NOT NULL,
    -- Gate 21H v24：同步到好友广场（Gate 21I 勾选框 / Gate 22B 好友广场使用）
    share_to_plaza  INTEGER NOT NULL DEFAULT 0,
    -- Gate 21L v25：背包实时库存每日 1 次采集标记（东八区 YYYY-MM-DD）
    backpack_synced_date TEXT NOT NULL DEFAULT '',
    -- Gate 21M v27：库存待校准脏标记（人为介入/识别置信不足置位，真值校准清零）
    stock_dirty          INTEGER NOT NULL DEFAULT 0,
    stock_dirty_reason   TEXT    NOT NULL DEFAULT '',
    -- Gate 21M v27：最近一次个人资料同步成功时间 / 背包库存校准成功时间与尝试节流时间
    profile_synced_at    INTEGER NOT NULL DEFAULT 0,
    backpack_synced_at   INTEGER NOT NULL DEFAULT 0,
    backpack_attempt_at  INTEGER NOT NULL DEFAULT 0
);
-- Gate 21L v25：花式种植自定义预置方案（按用户隔离，命名保存当前 6×4 画板）
CREATE TABLE IF NOT EXISTS user_fancy_presets (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL,
    name        TEXT    NOT NULL,
    plan_json   TEXT    NOT NULL DEFAULT '{}',
    created_at  INTEGER NOT NULL,
    updated_at  INTEGER NOT NULL,
    UNIQUE(user_id, name)
);
CREATE INDEX IF NOT EXISTS ix_user_fancy_presets_user ON user_fancy_presets(user_id, id);
-- Gate 22A v26：好友采集配置 / 每日 200 朵配额台账 / 单次拜访流水
CREATE TABLE IF NOT EXISTS friend_collect_config (
    user_id              INTEGER PRIMARY KEY,
    enabled              INTEGER NOT NULL DEFAULT 1,
    daily_cap            INTEGER NOT NULL DEFAULT 200,
    allow_waiting_window INTEGER NOT NULL DEFAULT 1,
    priority_mode        TEXT    NOT NULL DEFAULT 'balanced',
    max_visits_per_run   INTEGER NOT NULL DEFAULT 15,
    scroll_speed         INTEGER NOT NULL DEFAULT 600,
    click_interval_ms    INTEGER NOT NULL DEFAULT 250,
    updated_at           TEXT    NOT NULL DEFAULT '',
    -- Gate 22A-v2 v28：手动/自动互斥模式、自动策略单选、手动目标清单、好友资料采集与广场分享
    mode_type              TEXT    NOT NULL DEFAULT 'auto',
    auto_strategy          TEXT    NOT NULL DEFAULT 'high_star',
    manual_targets_json    TEXT    NOT NULL DEFAULT '[]',
    record_friend_profile  INTEGER NOT NULL DEFAULT 0,
    share_friend_to_plaza  INTEGER NOT NULL DEFAULT 0,
    -- Gate 22A-fix4 v30：纯种与易识别主题优先、混合园策略、建库节奏、单好友上限、底条翻页、好友总数
    prefer_pure_easy_theme  INTEGER NOT NULL DEFAULT 1,
    mixed_garden_strategy   TEXT    NOT NULL DEFAULT 'pct80',
    profile_refresh_days    INTEGER NOT NULL DEFAULT 7,
    profile_build_limit     INTEGER NOT NULL DEFAULT 20,
    max_harvest_per_friend  INTEGER NOT NULL DEFAULT 0,
    bottom_bar_max_pages    INTEGER NOT NULL DEFAULT 8,
    total_friends_observed  INTEGER NOT NULL DEFAULT 0,
    -- Gate 22A-v3 v31：执行时段（深夜时段/全天等待窗/仅手动）与起止时间
    schedule_mode           TEXT    NOT NULL DEFAULT 'night_window',
    window_start            TEXT    NOT NULL DEFAULT '00:30',
    window_end              TEXT    NOT NULL DEFAULT '06:00'
);
-- Gate 22A-v2 v28：个人好友库（按 user_id + star_id 唯一，7 天节流刷新资料）
CREATE TABLE IF NOT EXISTS user_friend_roster (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id          INTEGER NOT NULL,
    star_id          TEXT    NOT NULL,
    nickname         TEXT    NOT NULL DEFAULT '',
    star_level       INTEGER,
    planet_count     INTEGER,
    flower_count     INTEGER,
    energy_count     INTEGER,
    badge_count      INTEGER,
    last_profiled_at INTEGER NOT NULL DEFAULT 0,
    last_visited_at  INTEGER NOT NULL DEFAULT 0,
    visit_count      INTEGER NOT NULL DEFAULT 0,
    total_harvested  INTEGER NOT NULL DEFAULT 0,
    shared_to_plaza  INTEGER NOT NULL DEFAULT 0,
    updated_at       INTEGER NOT NULL DEFAULT 0,
    -- Gate 22A-fix4 v30：地块主题难度与纯种画像
    garden_theme       TEXT    NOT NULL DEFAULT '',
    crop_variety_count INTEGER NOT NULL DEFAULT 0,
    is_pure_garden     INTEGER NOT NULL DEFAULT 0,
    recent_crop_code   TEXT    NOT NULL DEFAULT '',
    -- Gate 22A-v3 v31：好友列表极速建库（📍星域 + 是否有剪刀，无需进园）
    star_domain        TEXT    NOT NULL DEFAULT '',
    has_scissors       INTEGER NOT NULL DEFAULT 0,
    UNIQUE(user_id, star_id)
);
CREATE INDEX IF NOT EXISTS ix_user_friend_roster_user
    ON user_friend_roster(user_id, star_level DESC);
-- Gate 22A-v2 v28：好友广场公开池（仅游戏内公开展示字段，供 Gate 22B 广场使用）
CREATE TABLE IF NOT EXISTS plaza_friends (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    star_id             TEXT    NOT NULL UNIQUE,
    nickname            TEXT    NOT NULL DEFAULT '',
    star_level          INTEGER,
    planet_count        INTEGER,
    flower_count        INTEGER,
    energy_count        INTEGER,
    badge_count         INTEGER,
    source              TEXT    NOT NULL DEFAULT 'friend_collect',
    contributor_user_id INTEGER NOT NULL DEFAULT 0,
    updated_at          INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS friend_collect_daily (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id         INTEGER NOT NULL,
    biz_date        TEXT    NOT NULL,
    harvested_count INTEGER NOT NULL DEFAULT 0,
    visits_count    INTEGER NOT NULL DEFAULT 0,
    last_run_at     TEXT,
    status          TEXT    NOT NULL DEFAULT 'idle',
    -- Gate 23C v32：真机游戏内「修剪次数：X/200」配额校准快照（按日持久化）
    game_quota_used INTEGER,
    game_quota_cap  INTEGER,
    game_quota_raw  INTEGER,
    game_quota_mode TEXT    NOT NULL DEFAULT '',
    game_quota_at   TEXT    NOT NULL DEFAULT '',
    UNIQUE(user_id, biz_date)
);
CREATE INDEX IF NOT EXISTS ix_friend_collect_daily_user_date
    ON friend_collect_daily(user_id, biz_date);
CREATE TABLE IF NOT EXISTS friend_collect_logs (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id         INTEGER NOT NULL,
    biz_date        TEXT    NOT NULL,
    friend_name     TEXT    NOT NULL DEFAULT '',
    friend_star     INTEGER,
    harvested_count INTEGER NOT NULL DEFAULT 0,
    crops_json      TEXT    NOT NULL DEFAULT '[]',
    duration_sec    REAL    NOT NULL DEFAULT 0,
    status          TEXT    NOT NULL DEFAULT 'ok',
    note            TEXT    NOT NULL DEFAULT '',
    created_at      TEXT    NOT NULL DEFAULT '',
    -- Gate 23E v33：流水关联个人资料真实昵称与完整字段（历史行按昵称 JOIN 补全）
    star_id              TEXT    NOT NULL DEFAULT '',
    nickname             TEXT    NOT NULL DEFAULT '',
    planets              INTEGER,
    total_flowers        INTEGER,
    energy               INTEGER,
    harvested_crop_name  TEXT    NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS ix_friend_collect_logs_user_date
    ON friend_collect_logs(user_id, biz_date, id);
"""


def now() -> int:
    return int(time.time())


def _connect() -> sqlite3.Connection:
    path = Path(config.get().db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


@contextmanager
def tx() -> Iterator[sqlite3.Connection]:
    conn = _connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def q(sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
    conn = _connect()
    try:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


def q1(sql: str, params: Sequence[Any] = ()) -> dict[str, Any] | None:
    rows = q(sql, params)
    return rows[0] if rows else None


def ex(sql: str, params: Sequence[Any] = ()) -> int:
    conn = _connect()
    try:
        return conn.execute(sql, params).lastrowid
    finally:
        conn.close()


def init() -> None:
    """建表 + 迁移。幂等；版本不匹配又没有迁移路径时直接抛错。"""
    conn = _connect()
    try:
        current = conn.execute("PRAGMA user_version").fetchone()[0]
        if current > SCHEMA_VERSION:
            raise RuntimeError(
                f"数据库版本 {current} 高于代码版本 {SCHEMA_VERSION}，请升级服务端而不是降级数据库。"
            )
        conn.executescript(SCHEMA)
        _migrate(conn)
        if current < SCHEMA_VERSION:
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    finally:
        conn.close()


def _has_global_unique(conn: sqlite3.Connection, table: str, columns: tuple[str, ...]) -> bool:
    """判断表上是否存在针对 columns 的全表 UNIQUE 约束（排除部分唯一索引）。"""
    for index in conn.execute(f"PRAGMA index_list({table})").fetchall():
        if not int(index[2]):
            continue
        # PRAGMA index_list 第 5 列为 partial：迁移后的活动行部分唯一索引不算全表约束
        if len(index) > 4 and int(index[4] or 0):
            continue
        name = str(index[1])
        info = conn.execute(f"PRAGMA index_info('{name}')").fetchall()
        if tuple(str(row[2]) for row in info) == columns:
            return True
    return False


def _rebuild_devices_active_uniques(conn: sqlite3.Connection) -> None:
    """v6 迁移：原子重建 devices，去掉 frp_user / remote_port 的全表 UNIQUE。

    已吊销设备行继续保留用于审计与顶号追踪，但不再永久占用 frp_user 与端口；
    活动设备之间仍由部分唯一索引保证各自唯一且每用户最多一条活动设备。
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("ALTER TABLE devices RENAME TO devices_v5_old")
        conn.execute(
            """
            CREATE TABLE devices (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id      INTEGER NOT NULL,
                name         TEXT    NOT NULL DEFAULT '我的手机',
                platform     TEXT    NOT NULL DEFAULT 'android',
                token_hash   TEXT    NOT NULL UNIQUE,
                secret_hash  TEXT    NOT NULL,
                frp_user     TEXT    NOT NULL,
                remote_port  INTEGER NOT NULL,
                local_ip     TEXT    NOT NULL DEFAULT '127.0.0.1',
                hdc_port     INTEGER,
                last_seen_at INTEGER NOT NULL DEFAULT 0,
                total_online_seconds INTEGER NOT NULL DEFAULT 0,
                total_down_bytes     INTEGER NOT NULL DEFAULT 0,
                app_version_code     INTEGER NOT NULL DEFAULT 0,
                app_version_name     TEXT    NOT NULL DEFAULT '',
                tunnel_token_hash    TEXT    NOT NULL DEFAULT '',
                tunnel_token_plain   TEXT    NOT NULL DEFAULT '',
                revoked_reason       TEXT    NOT NULL DEFAULT '',
                rebind_count         INTEGER NOT NULL DEFAULT 0,
                rebind_window_at     INTEGER NOT NULL DEFAULT 0,
                revoked_at   INTEGER NOT NULL DEFAULT 0,
                created_at   INTEGER NOT NULL
            )
            """
        )
        cols = ", ".join(DEVICES_COLUMNS)
        conn.execute(f"INSERT INTO devices({cols}) SELECT {cols} FROM devices_v5_old")
        conn.execute("DROP TABLE devices_v5_old")
        conn.execute(
            "CREATE UNIQUE INDEX devices_one_active_per_user "
            "ON devices(user_id) WHERE revoked_at = 0"
        )
        conn.execute(
            "CREATE UNIQUE INDEX devices_active_frp_user "
            "ON devices(frp_user) WHERE revoked_at = 0"
        )
        conn.execute(
            "CREATE UNIQUE INDEX devices_active_remote_port "
            "ON devices(remote_port) WHERE revoked_at = 0"
        )
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def _migrate(conn: sqlite3.Connection) -> None:
    """幂等列迁移：累计在线/下行（v2）、客户端版本（v3）、隧道令牌与顶号追踪（v4）。"""
    cols = {row[1] for row in conn.execute("PRAGMA table_info(devices)").fetchall()}
    if "total_online_seconds" not in cols:
        conn.execute(
            "ALTER TABLE devices ADD COLUMN total_online_seconds INTEGER NOT NULL DEFAULT 0"
        )
    if "total_down_bytes" not in cols:
        conn.execute(
            "ALTER TABLE devices ADD COLUMN total_down_bytes INTEGER NOT NULL DEFAULT 0"
        )
    if "app_version_code" not in cols:
        conn.execute(
            "ALTER TABLE devices ADD COLUMN app_version_code INTEGER NOT NULL DEFAULT 0"
        )
    if "app_version_name" not in cols:
        conn.execute(
            "ALTER TABLE devices ADD COLUMN app_version_name TEXT NOT NULL DEFAULT ''"
        )
    if "tunnel_token_hash" not in cols:
        conn.execute(
            "ALTER TABLE devices ADD COLUMN tunnel_token_hash TEXT NOT NULL DEFAULT ''"
        )
    if "revoked_reason" not in cols:
        conn.execute(
            "ALTER TABLE devices ADD COLUMN revoked_reason TEXT NOT NULL DEFAULT ''"
        )
    if "rebind_count" not in cols:
        conn.execute(
            "ALTER TABLE devices ADD COLUMN rebind_count INTEGER NOT NULL DEFAULT 0"
        )
    if "rebind_window_at" not in cols:
        conn.execute(
            "ALTER TABLE devices ADD COLUMN rebind_window_at INTEGER NOT NULL DEFAULT 0"
        )
    # v5：frp-toml 需要能重新给出当前 tunnel_token 明文（旧列只存哈希）。
    # 只存本机生成的高熵随机值，不落任何全局主密码；重置时立即轮换。
    if "tunnel_token_plain" not in cols:
        conn.execute(
            "ALTER TABLE devices ADD COLUMN tunnel_token_plain TEXT NOT NULL DEFAULT ''"
        )
    # Gate 16C：历史鸿蒙 App 设备 platform 一律误标为 android（建表默认值），
    # 按「有心跳 / 有版本 / 有隧道令牌」安全修复为 HarmonyOS（占位空设备保持原样）。
    conn.execute(
        "UPDATE devices SET platform = 'HarmonyOS' WHERE platform = 'android'"
        " AND (app_version_code > 0 OR tunnel_token_hash != '' OR last_seen_at > 0)"
    )
    # v6：旧表把 frp_user / remote_port 定义为全表 UNIQUE，导致吊销后的行永久占住
    # 账号的 frp_user 与端口：/app/status 重新分配、/app/reconnect 重置都会 500。
    # SQLite 无法直接删除内联 UNIQUE，这里原子重建 devices 表并改为活动行部分唯一索引。
    if _has_global_unique(conn, "devices", ("frp_user",)) or _has_global_unique(
        conn, "devices", ("remote_port",)
    ):
        _rebuild_devices_active_uniques(conn)
    ev_cols = {row[1] for row in conn.execute("PRAGMA table_info(config_events)").fetchall()}
    if "origin_client_id" not in ev_cols:
        conn.execute(
            "ALTER TABLE config_events ADD COLUMN origin_client_id TEXT NOT NULL DEFAULT ''"
        )
    # v9：users.active_channel 与 invite_codes 裂变字段
    user_cols = {row[1] for row in conn.execute("PRAGMA table_info(users)").fetchall()}
    if "active_channel" not in user_cols:
        conn.execute("ALTER TABLE users ADD COLUMN active_channel TEXT NOT NULL DEFAULT ''")
    if "disclaimer_accepted_at" not in user_cols:
        conn.execute(
            "ALTER TABLE users ADD COLUMN disclaimer_accepted_at INTEGER NOT NULL DEFAULT 0"
        )
    invite_cols = {row[1] for row in conn.execute("PRAGMA table_info(invite_codes)").fetchall()}
    for column, ddl in (
        ("owner_user_id", "INTEGER NOT NULL DEFAULT 0"),
        ("used_by_user_id", "INTEGER NOT NULL DEFAULT 0"),
        ("used_at", "INTEGER NOT NULL DEFAULT 0"),
        ("source", "TEXT NOT NULL DEFAULT 'admin'"),
        # Gate 13B v10：邀请码指定通道
        ("allowed_channel", "TEXT NOT NULL DEFAULT 'any'"),
    ):
        if column not in invite_cols:
            conn.execute(f"ALTER TABLE invite_codes ADD COLUMN {column} {ddl}")
    # Gate 13B v10：users.allowed_channel / password_hash（历史存量默认 any / 空密码）
    if "allowed_channel" not in user_cols:
        conn.execute("ALTER TABLE users ADD COLUMN allowed_channel TEXT NOT NULL DEFAULT 'any'")
    if "password_hash" not in user_cols:
        conn.execute("ALTER TABLE users ADD COLUMN password_hash TEXT NOT NULL DEFAULT ''")
    # Gate 14A v11：古诗昵称 / 封禁字段 / AI 异常诊断缓存（向后兼容存量数据）
    for column, ddl in (
        ("nickname", "TEXT NOT NULL DEFAULT ''"),
        ("banned_until", "INTEGER NOT NULL DEFAULT 0"),
        ("ban_reason", "TEXT NOT NULL DEFAULT ''"),
        ("banned_at", "INTEGER NOT NULL DEFAULT 0"),
        ("banned_by", "INTEGER NOT NULL DEFAULT 0"),
        ("ai_tags_json", "TEXT NOT NULL DEFAULT ''"),
        # Gate 14I v15：聊天禁言字段（向后兼容存量用户默认未禁言）
        ("muted_until", "INTEGER NOT NULL DEFAULT 0"),
        ("mute_reason", "TEXT NOT NULL DEFAULT ''"),
        ("muted_at", "INTEGER NOT NULL DEFAULT 0"),
        ("muted_by", "INTEGER NOT NULL DEFAULT 0"),
        # Gate 16C：初始管理员标记（存量管理员 id=1 自动置 1）
        ("is_initial_admin", "INTEGER NOT NULL DEFAULT 0"),
    ):
        if column not in user_cols:
            conn.execute(f"ALTER TABLE users ADD COLUMN {column} {ddl}")
    # Gate 16C：初始管理员迁移（幂等）—— 优先 id=1 的管理员，其次最早的管理员
    has_initial = conn.execute(
        "SELECT 1 FROM users WHERE role = 'admin' AND is_initial_admin = 1 LIMIT 1"
    ).fetchone()
    if not has_initial:
        conn.execute(
            "UPDATE users SET is_initial_admin = 1 WHERE id = 1 AND role = 'admin'"
        )
        has_initial = conn.execute(
            "SELECT 1 FROM users WHERE role = 'admin' AND is_initial_admin = 1 LIMIT 1"
        ).fetchone()
        if not has_initial:
            first_admin = conn.execute(
                "SELECT id FROM users WHERE role = 'admin' ORDER BY id ASC LIMIT 1"
            ).fetchone()
            if first_admin:
                conn.execute(
                    "UPDATE users SET is_initial_admin = 1 WHERE id = ?",
                    (int(first_admin["id"]),),
                )
    # Gate 17A：清理历史孤立残留键（不在 system_settings.DEFAULTS 白名单、代码零引用）
    conn.execute("DELETE FROM system_settings WHERE key = 'vision_models_json'")
    _backfill_nicknames(conn)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS invite_codes_owner ON invite_codes(owner_user_id)"
    )
    # Gate 14E v13：聊天消息引用回复与 @群成员（向后兼容存量消息默认 0 / '[]'）
    chat_cols = {row[1] for row in conn.execute("PRAGMA table_info(chat_messages)").fetchall()}
    if "reply_to_msg_id" not in chat_cols:
        conn.execute(
            "ALTER TABLE chat_messages ADD COLUMN reply_to_msg_id INTEGER NOT NULL DEFAULT 0"
        )
    if "mentions_json" not in chat_cols:
        conn.execute(
            "ALTER TABLE chat_messages ADD COLUMN mentions_json TEXT NOT NULL DEFAULT '[]'"
        )
    # v7：旧 invites 表数据无损迁入 invite_codes（含已用次数/吊销/过期），
    # 之后 Web 管理端、注册核销统一走 invite_codes；重复执行由 UNIQUE(code) + INSERT OR IGNORE 保证幂等。
    try:
        legacy_invites = conn.execute(
            "SELECT id, code, max_uses, used_count, expires_at, note, created_by,"
            " revoked_at, created_at FROM invites"
        ).fetchall()
    except sqlite3.OperationalError:
        legacy_invites = []
    for row in legacy_invites:
        conn.execute(
            "INSERT OR IGNORE INTO invite_codes"
            " (id, code, max_uses, used_count, expires_at, note, created_by, revoked_at, created_at)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (row[0], row[1], row[2], row[3], row[4], row[5] or "", row[6] or 0,
             row[7] or 0, row[8]),
        )
    # Gate 21A v20：数据驱动数字孪生底座（15 种作物档案 + 1~24 号地块台账 + 多主题 UI 样本，
    # 全部 INSERT OR IGNORE 幂等播种，不动管理员后续自定义修改）
    # Gate 21G v23：实时库存 / 保底数量 / 低库存处理方式（幂等 ALTER，存量数据默认 0 / plant_first）
    crop_cols = {row[1] for row in conn.execute("PRAGMA table_info(crop_catalog)").fetchall()}
    for column, ddl in (("stock_qty", "INTEGER NOT NULL DEFAULT 0"),
                        ("reserve_min_qty", "INTEGER NOT NULL DEFAULT 0")):
        if column not in crop_cols:
            conn.execute(f"ALTER TABLE crop_catalog ADD COLUMN {column} {ddl}")
    policy_cols = {row[1] for row in conn.execute("PRAGMA table_info(user_planting_policy)").fetchall()}
    if "low_stock_action" not in policy_cols:
        conn.execute(
            "ALTER TABLE user_planting_policy ADD COLUMN low_stock_action"
            " TEXT NOT NULL DEFAULT 'plant_first'"
        )
    # Gate 21H v24：每作物保底动作 / 个人资料广场开关 / 批次对齐开关（幂等 ALTER，兼容既有 low_stock_action）
    crop_cols = {row[1] for row in conn.execute("PRAGMA table_info(crop_catalog)").fetchall()}
    if "reserve_action" not in crop_cols:
        conn.execute(
            "ALTER TABLE crop_catalog ADD COLUMN reserve_action TEXT NOT NULL DEFAULT 'auto'"
        )
    profile_cols = {
        row[1] for row in conn.execute("PRAGMA table_info(user_game_profile)").fetchall()
    }
    if "share_to_plaza" not in profile_cols:
        conn.execute(
            "ALTER TABLE user_game_profile ADD COLUMN share_to_plaza INTEGER NOT NULL DEFAULT 0"
        )
    policy_cols = {row[1] for row in conn.execute("PRAGMA table_info(user_planting_policy)").fetchall()}
    if "batch_align_enabled" not in policy_cols:
        conn.execute(
            "ALTER TABLE user_planting_policy ADD COLUMN batch_align_enabled"
            " INTEGER NOT NULL DEFAULT 0"
        )
    if "batch_align_max_wait_min" not in policy_cols:
        conn.execute(
            "ALTER TABLE user_planting_policy ADD COLUMN batch_align_max_wait_min"
            " INTEGER NOT NULL DEFAULT 15"
        )
    # Gate 21L v25：背包每日同步标记 / 低库存保底临时接管快照 / 花式种植自定义预置
    if "reserve_override_json" not in policy_cols:
        conn.execute(
            "ALTER TABLE user_planting_policy ADD COLUMN reserve_override_json"
            " TEXT NOT NULL DEFAULT '{}'"
        )
    if "backpack_synced_date" not in profile_cols:
        conn.execute(
            "ALTER TABLE user_game_profile ADD COLUMN backpack_synced_date"
            " TEXT NOT NULL DEFAULT ''"
        )
    # Gate 21M v27：库存脏标记 / 个人资料与背包 4 小时顺路同步时间戳 / 背包尝试节流
    for column, ddl in (
        ("stock_dirty", "INTEGER NOT NULL DEFAULT 0"),
        ("stock_dirty_reason", "TEXT NOT NULL DEFAULT ''"),
        ("profile_synced_at", "INTEGER NOT NULL DEFAULT 0"),
        ("backpack_synced_at", "INTEGER NOT NULL DEFAULT 0"),
        ("backpack_attempt_at", "INTEGER NOT NULL DEFAULT 0"),
    ):
        if column not in profile_cols:
            conn.execute(f"ALTER TABLE user_game_profile ADD COLUMN {column} {ddl}")
            profile_cols.add(column)
    # Gate 22A-v2 v28：好友采集配置扩展（手动/自动模式、自动策略、手动目标清单、好友资料采集与广场分享）
    fc_cols = {
        row[1] for row in conn.execute("PRAGMA table_info(friend_collect_config)").fetchall()
    }
    for column, ddl in (
        ("mode_type", "TEXT NOT NULL DEFAULT 'auto'"),
        ("auto_strategy", "TEXT NOT NULL DEFAULT 'high_star'"),
        ("manual_targets_json", "TEXT NOT NULL DEFAULT '[]'"),
        ("record_friend_profile", "INTEGER NOT NULL DEFAULT 0"),
        ("share_friend_to_plaza", "INTEGER NOT NULL DEFAULT 0"),
    ):
        if column not in fc_cols:
            conn.execute(f"ALTER TABLE friend_collect_config ADD COLUMN {column} {ddl}")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS ix_user_friend_roster_user"
        " ON user_friend_roster(user_id, star_level DESC)"
    )
    # Gate 21N v29：地块台账新增手动同步标记（幂等 ALTER，存量默认 0）
    plot_cols = {row[1] for row in conn.execute("PRAGMA table_info(plot_twin_state)").fetchall()}
    if "needs_sync" not in plot_cols:
        conn.execute(
            "ALTER TABLE plot_twin_state ADD COLUMN needs_sync INTEGER NOT NULL DEFAULT 0"
        )
    # Gate 22A-fix4 v30：好友采集新增配置项（纯种/主题优先、混合园策略、建库节奏、单好友上限、底条翻页、好友总数）
    fc_cols = {
        row[1] for row in conn.execute("PRAGMA table_info(friend_collect_config)").fetchall()
    }
    for column, ddl in (
        ("prefer_pure_easy_theme", "INTEGER NOT NULL DEFAULT 1"),
        ("mixed_garden_strategy", "TEXT NOT NULL DEFAULT 'pct80'"),
        ("profile_refresh_days", "INTEGER NOT NULL DEFAULT 7"),
        ("profile_build_limit", "INTEGER NOT NULL DEFAULT 20"),
        ("max_harvest_per_friend", "INTEGER NOT NULL DEFAULT 0"),
        ("bottom_bar_max_pages", "INTEGER NOT NULL DEFAULT 8"),
        ("total_friends_observed", "INTEGER NOT NULL DEFAULT 0"),
        # Gate 22A-v3 v31：执行时段配置（幂等 ALTER）
        ("schedule_mode", "TEXT NOT NULL DEFAULT 'night_window'"),
        ("window_start", "TEXT NOT NULL DEFAULT '00:30'"),
        ("window_end", "TEXT NOT NULL DEFAULT '06:00'"),
    ):
        if column not in fc_cols:
            conn.execute(f"ALTER TABLE friend_collect_config ADD COLUMN {column} {ddl}")
    # Gate 22A-fix4 v30：好友库新增地块主题与纯种画像字段（幂等 ALTER）
    fr_cols = {
        row[1] for row in conn.execute("PRAGMA table_info(user_friend_roster)").fetchall()
    }
    for column, ddl in (
        ("garden_theme", "TEXT NOT NULL DEFAULT ''"),
        ("crop_variety_count", "INTEGER NOT NULL DEFAULT 0"),
        ("is_pure_garden", "INTEGER NOT NULL DEFAULT 0"),
        ("recent_crop_code", "TEXT NOT NULL DEFAULT ''"),
        # Gate 22A-v3 v31：列表极速建库字段（📍星域、列表是否有剪刀）
        ("star_domain", "TEXT NOT NULL DEFAULT ''"),
        ("has_scissors", "INTEGER NOT NULL DEFAULT 0"),
    ):
        if column not in fr_cols:
            conn.execute(f"ALTER TABLE user_friend_roster ADD COLUMN {column} {ddl}")
    # Gate 23C v32：每日好友配额增加游戏内「修剪次数」校准快照（幂等 ALTER）
    fcd_cols = {
        row[1] for row in conn.execute("PRAGMA table_info(friend_collect_daily)").fetchall()
    }
    for column, ddl in (
        ("game_quota_used", "INTEGER"),
        ("game_quota_cap", "INTEGER"),
        ("game_quota_raw", "INTEGER"),
        ("game_quota_mode", "TEXT NOT NULL DEFAULT ''"),
        ("game_quota_at", "TEXT NOT NULL DEFAULT ''"),
    ):
        if column not in fcd_cols:
            conn.execute(f"ALTER TABLE friend_collect_daily ADD COLUMN {column} {ddl}")
    # Gate 23E v33：流水关联个人资料真实昵称与完整字段（幂等 ALTER，历史行按昵称 JOIN 补全）
    fcl_cols = {
        row[1] for row in conn.execute("PRAGMA table_info(friend_collect_logs)").fetchall()
    }
    for column, ddl in (
        ("star_id", "TEXT NOT NULL DEFAULT ''"),
        ("nickname", "TEXT NOT NULL DEFAULT ''"),
        ("planets", "INTEGER"),
        ("total_flowers", "INTEGER"),
        ("energy", "INTEGER"),
        ("harvested_crop_name", "TEXT NOT NULL DEFAULT ''"),
    ):
        if column not in fcl_cols:
            conn.execute(f"ALTER TABLE friend_collect_logs ADD COLUMN {column} {ddl}")
    from .services import digital_twin as _digital_twin

    _digital_twin.seed_defaults(conn)


def _backfill_nicknames(conn: sqlite3.Connection) -> None:
    """Gate 14A v11：为存量用户补齐唯一古诗文昵称（管理员默认「星空管理员」）。"""
    from . import nicknames

    rows = conn.execute("SELECT id, email, role, nickname FROM users ORDER BY id").fetchall()
    used = {str(row["nickname"]) for row in rows if str(row["nickname"] or "").strip()}
    for row in rows:
        if str(row["nickname"] or "").strip():
            continue
        uid = int(row["id"])
        if str(row["role"] or "") == "admin":
            name = nicknames.ADMIN_NICKNAME
        else:
            name = nicknames.pick_nickname(f"u{uid}:{row['email'] or ''}", used)
        used.add(name)
        conn.execute("UPDATE users SET nickname = ? WHERE id = ?", (name, uid))


def setting(key: str, default: str = "") -> str:
    row = q1("SELECT value FROM app_settings WHERE key = ?", (key,))
    return row["value"] if row else default


def set_setting(key: str, value: str) -> None:
    ex(
        "INSERT INTO app_settings(key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )


def audit(action: str, *, actor_type: str = "system", actor_id: int = 0,
          target: str = "", ip: str = "", detail: str = "") -> None:
    ex(
        "INSERT INTO audit_log(actor_type, actor_id, action, target, ip, detail, created_at) "
        "VALUES (?,?,?,?,?,?,?)",
        (actor_type, actor_id, action, target, ip, detail[:2000], now()),
    )