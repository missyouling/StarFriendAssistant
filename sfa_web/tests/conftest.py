"""测试夹具：每个用例一套独立库、独立数据目录、独立限流器。"""
from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

CODE_RE = re.compile(r"\b(\d{6})\b")


@pytest.fixture(autouse=True)
def reset_gate_guards():
    """Gate 14I：每个用例前后重置聊天限频滑动窗口与设备调试租约，避免跨用例串扰。"""
    from sfa_web import chat, chat_guard, device_guard
    from sfa_web.services import chat_bot

    chat_guard.reset()
    device_guard.reset_leases()
    chat.reset_presence()
    chat_bot.reset_state()
    yield
    chat_guard.reset()
    device_guard.reset_leases()
    chat.reset_presence()
    chat_bot.reset_state()


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("SFA_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SFA_DB", str(tmp_path / "sfa.db"))
    monkeypatch.setenv("SFA_SECRET_KEY", "test-secret-key")
    monkeypatch.setenv("SFA_COOKIE_SECURE", "0")
    monkeypatch.setenv("SFA_ENFORCE_ORIGIN", "0")
    # TestClient 的来源地址不是回环，测试里放开插件来源校验
    monkeypatch.setenv("SFA_PLUGIN_ALLOW_ANY", "1")
    monkeypatch.setenv("SFA_MAIL_MODE", "console")
    monkeypatch.setenv("SFA_FRP_SERVER", "frp.example.test")
    monkeypatch.setenv("SFA_FRP_SERVER_PORT", "7000")
    monkeypatch.setenv("SFA_FRP_AUTH_MODE", "plugin")
    monkeypatch.setenv("SFA_FRP_PORT_START", "10150")
    monkeypatch.setenv("SFA_FRP_PORT_END", "10152")
    monkeypatch.setenv("SFA_TICKET_TTL", "300")
    monkeypatch.setenv("SFA_CODE_COOLDOWN", "0")
    monkeypatch.setenv("SFA_CODE_TTL", "600")

    from sfa_web import config, db, security

    config.configure()
    db.init()
    security.limiter.reset()
    return tmp_path


@pytest.fixture()
def client(env):
    from sfa_web.app import create_app

    app = create_app()
    with TestClient(app) as test_client:
        yield test_client


def read_code(env_path: Path) -> str:
    log = env_path / "mail.log"
    text = log.read_text(encoding="utf-8")
    matches = CODE_RE.findall(text)
    assert matches, "mail.log 中没有验证码"
    return matches[-1]


@pytest.fixture()
def helpers(env):
    from sfa_web import admin, db

    class Helpers:
        data_dir = env

        @staticmethod
        def invite(max_uses: int = 1, days: int = 7) -> str:
            return admin.new_invite(max_uses=max_uses, days=days)

        @staticmethod
        def code(client: TestClient, email: str, purpose: str = "register") -> str:
            response = client.post("/api/v1/email-code", json={"email": email, "purpose": purpose})
            assert response.status_code == 200, response.text
            return read_code(env)

        @classmethod
        def register(cls, client: TestClient, email: str, invite: str | None = None):
            invite_code = invite or cls.invite()
            code = cls.code(client, email, "register")
            response = client.post(
                "/register",
                data={"email": email, "code": code, "invite": invite_code, "agree": "on"},
                follow_redirects=False,
            )
            return response, invite_code

        @staticmethod
        def user_id(email: str) -> int:
            row = db.q1("SELECT id FROM users WHERE email = ?", (email,))
            assert row, f"用户 {email} 不存在"
            return int(row["id"])

        @classmethod
        def ticket(cls, email: str) -> str:
            """二维码图片里读不出票据，测试直接向服务要一张。"""
            from sfa_web import tunnel

            return tunnel.issue_ticket(cls.user_id(email))["ticket"]

        @classmethod
        def login_as(cls, client: TestClient, email: str) -> None:
            """Gate 14B：管理员账号已隔离普通 /login 渠道，测试直接签发登录会话 Cookie。"""
            from sfa_web import db, security
            from sfa_web.routes.deps import SESSION_COOKIE

            row = db.q1("SELECT id, session_ver FROM users WHERE email = ?", (email,))
            assert row, f"用户 {email} 不存在"
            client.cookies.set(SESSION_COOKIE, security.issue_session(int(row["id"]), int(row["session_ver"])))

    return Helpers()