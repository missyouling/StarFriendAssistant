"""一次性迁移：把 DB 里的视觉模型密钥、SMTP 授权码搬进服务端环境变量文件。

只打印键名，不打印任何密钥内容。
"""
import os
import pathlib
import sqlite3

SECRETS = pathlib.Path.home() / ".config/sfa/secrets.env"
DB = os.environ.get("SFA_DB") or str(pathlib.Path.home() / ".local/share/sfa/sfa.db")
MAPPING = {"vision_api_key": "SFA_VISION_API_KEY", "smtp_pass": "SFA_SMTP_PASS"}


def quote(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def main() -> None:
    con = sqlite3.connect(DB)
    rows = dict(con.execute(
        "SELECT key, value FROM app_settings WHERE key IN ('vision_api_key','smtp_pass')"))
    text = SECRETS.read_text(encoding="utf-8") if SECRETS.exists() else ""
    lines = text.splitlines()
    moved = []
    for key, env in MAPPING.items():
        value = (rows.get(key) or "").strip()
        if not value or value in ("••••••", "******"):
            continue
        entry = f"{env}={quote(value)}"
        for index, line in enumerate(lines):
            if line.split("=", 1)[0].strip() == env:
                lines[index] = entry
                break
        else:
            lines.append(entry)
        moved.append(key)
    SECRETS.parent.mkdir(parents=True, exist_ok=True)
    SECRETS.write_text("\n".join(lines).strip() + "\n", encoding="utf-8")
    os.chmod(SECRETS, 0o600)
    con.execute("DELETE FROM app_settings WHERE key IN ('vision_api_key','smtp_pass')")
    con.commit()
    names = [line.split("=", 1)[0] for line in lines if line and not line.startswith("#")]
    print("moved:", moved)
    print("env keys:", names)
    print("secrets mode:", oct(SECRETS.stat().st_mode & 0o777))


if __name__ == "__main__":
    main()
