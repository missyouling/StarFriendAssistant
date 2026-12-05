#!/usr/bin/env bash
set -euo pipefail
umask 077

if [[ $# -ne 2 || $EUID -ne 0 ]]; then
    echo 'Usage: sudo bash deploy.sh <server-ipv4> <huawei-service-account.json>' >&2
    exit 2
fi

server_ip=$1
source_key=$2
source_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
app_dir=/opt/wol-push
config_dir=/etc/wol-push
port=9443
if [[ -v WOL_PUSH_PUBLIC_DAILY_LIMIT && ! "$WOL_PUSH_PUBLIC_DAILY_LIMIT" =~ ^(0|[1-9][0-9]{0,8})$ ]]; then
    echo 'WOL_PUSH_PUBLIC_DAILY_LIMIT must be a non-negative integer (up to 9 digits).' >&2
    exit 2
fi

if [[ ! -f "$source_key" || ! -r "$source_key" ]]; then
    echo 'Huawei service account JSON is missing or cannot be read from the supplied path.' >&2
    exit 2
fi
if ! command -v systemctl >/dev/null; then
    echo 'This deployment requires systemd.' >&2
    exit 2
fi
if command -v apt-get >/dev/null; then
    apt-get update
    apt-get install -y python3 python3-venv openssl ca-certificates curl
elif command -v dnf >/dev/null; then
    dnf install -y openssl ca-certificates curl
elif command -v yum >/dev/null; then
    yum install -y openssl ca-certificates curl
fi

select_python() {
    local candidate
    for candidate in "$@"; do
        if command -v "$candidate" >/dev/null 2>&1 &&
            "$candidate" -c 'import sys; sys.exit(sys.version_info < (3, 10))' 2>/dev/null; then
            command -v "$candidate"
            return
        fi
    done
    return 1
}

if [[ -n "${WOL_PUSH_PYTHON:-}" ]]; then
    python_bin=$(select_python "$WOL_PUSH_PYTHON") || {
        echo 'WOL_PUSH_PYTHON must point to an installed Python 3.10 or newer.' >&2
        exit 2
    }
else
    if ! python_bin=$(select_python python3 python3.12 python3.11 python3.10); then
        if command -v dnf >/dev/null; then
            dnf install -y python3.11 python3.11-pip || true
        elif command -v apt-get >/dev/null; then
            apt-get install -y python3.11 python3.11-venv || true
        elif command -v yum >/dev/null; then
            yum install -y python3.11 python3.11-pip || true
        fi
        python_bin=$(select_python python3.11 python3.12 python3.10 python3) || {
            echo 'Install Python 3.11 from the OS/Baota packages, then rerun with WOL_PUSH_PYTHON=/path/to/python3.11.' >&2
            exit 2
        }
    fi
fi

runtime_version=$("$python_bin" -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')
venv_dir="$app_dir/venv-$runtime_version"
echo "Using Python $runtime_version ($python_bin)"

project=$("$python_bin" - "$server_ip" "$source_key" <<'PY'
import ipaddress
import json
import re
import sys
from pathlib import Path

try:
    address = ipaddress.IPv4Address(sys.argv[1])
except ipaddress.AddressValueError:
    sys.exit('Invalid server IPv4: enter only the four-number address, without https:// or a port.')
if address == ipaddress.IPv4Address('203.0.113.10'):
    sys.exit('The address is still the documentation example. Use the IPv4 address reachable from Windows.')

try:
    credentials = json.loads(Path(sys.argv[2]).read_text(encoding='utf-8-sig'))
except OSError:
    sys.exit('Cannot read the supplied Huawei service account file.')
except UnicodeError:
    sys.exit('The supplied Huawei service account file is not UTF-8.')
except json.JSONDecodeError as exc:
    sys.exit(f'Huawei service account file is not valid JSON (line {exc.lineno}, column {exc.colno}).')
if not isinstance(credentials, dict):
    sys.exit('Huawei service account file must contain a JSON object.')
project = str(credentials.get('project_id', credentials.get('projectId', '')))
if not re.fullmatch(r'[0-9]{1,32}', project):
    sys.exit('Huawei service account JSON is missing a valid project_id.')
for field in ('key_id', 'sub_account', 'private_key'):
    value = credentials.get(field)
    if not isinstance(value, str) or not value.strip():
        sys.exit(f'Huawei service account JSON is missing {field}.')
if 'PRIVATE KEY-----' not in credentials['private_key']:
    sys.exit('Huawei service account JSON does not contain a PEM private key.')
print(project)
PY
)

if ! id wol-push >/dev/null 2>&1; then
    useradd --system --user-group --no-create-home --shell /usr/sbin/nologin wol-push
fi
install -d -m 0755 "$app_dir"
install -d -m 0750 -o root -g wol-push "$config_dir"
install -d -m 0700 -o wol-push -g wol-push /var/lib/wol-push
if [[ -f "$config_dir/sender.env" ]] &&
    ! grep -Fxq "WOL_PUSH_PROJECT=$project" "$config_dir/sender.env"; then
    echo 'Existing deployment belongs to a different Huawei project.' >&2
    exit 2
fi

index_args=()
if [[ -n "${WOL_PUSH_PIP_INDEX_URL:-}" ]]; then
    index_args=(--index-url "$WOL_PUSH_PIP_INDEX_URL")
fi
(
    umask 022
    "$python_bin" -m venv "$venv_dir"
    "$venv_dir/bin/python" -m pip install --disable-pip-version-check --upgrade --only-binary=:all: "${index_args[@]}" pip
    if ! "$venv_dir/bin/python" -m pip install --disable-pip-version-check --only-binary=:all: "${index_args[@]}" 'cryptography>=42' gunicorn; then
        echo 'No usable dependency wheel was installed. Check the pip index and CPU architecture.' >&2
        exit 2
    fi
)
# Repair environments created by earlier installers with a private umask.
chmod -R a+rX -- "$venv_dir"
if command -v runuser >/dev/null; then
    runuser -u wol-push -- "$venv_dir/bin/python" -c 'import cryptography, gunicorn'
fi
install -m 0644 "$source_dir/sender.py" "$app_dir/sender.py"
if [[ "$(realpath -- "$source_key")" != "$config_dir/huawei.json" ]]; then
    install -m 0640 -o root -g wol-push "$source_key" "$config_dir/huawei.json"
fi
if [[ ! -s "$config_dir/bearer" ]]; then
    openssl rand -hex 32 > "$config_dir/bearer"
fi
chown root:wol-push "$config_dir/bearer"
chmod 0640 "$config_dir/bearer"

tls_args=()
if [[ "${WOL_PUSH_ROTATE_CA:-0}" == 1 ]]; then
    tls_args=(--rotate-ca)
fi
"$venv_dir/bin/python" "$source_dir/tls.py" "$config_dir" "$server_ip" "${tls_args[@]}"
chown root:wol-push "$config_dir/server.key"
chmod 0640 "$config_dir/server.key"

if [[ ! -e "$config_dir/sender.env" ]]; then
    cat > "$config_dir/sender.env" <<EOF
WOL_PUSH_PROJECT=$project
WOL_PUSH_KEY_FILE=$config_dir/huawei.json
WOL_PUSH_BEARER_FILE=$config_dir/bearer
WOL_PUSH_DATABASE=/var/lib/wol-push/delivery.sqlite3
WOL_PUSH_KINDS=hdc_disconnected,harvest_reminder
WOL_PUSH_CATEGORIES=hdc_disconnected:DEVICE_REMINDER,harvest_reminder:MARKETING
WOL_PUSH_TEST_MESSAGE=1
EOF
fi
if [[ -v WOL_PUSH_PUBLIC_DAILY_LIMIT ]]; then
    sed -i '/^WOL_PUSH_PUBLIC_DAILY_LIMIT=/d' "$config_dir/sender.env"
    printf 'WOL_PUSH_PUBLIC_DAILY_LIMIT=%s\n' "$WOL_PUSH_PUBLIC_DAILY_LIMIT" >> "$config_dir/sender.env"
fi

cat > /etc/systemd/system/wol-push.service <<EOF
[Unit]
Description=WOL Push Kit sender
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=wol-push
Group=wol-push
WorkingDirectory=$app_dir
EnvironmentFile=$config_dir/sender.env
StateDirectory=wol-push
StateDirectoryMode=0700
UMask=0077
Environment=PYTHONDONTWRITEBYTECODE=1
Environment=HOME=/var/lib/wol-push
ExecStart=$venv_dir/bin/gunicorn --bind 0.0.0.0:$port --workers 1 --threads 4 --timeout 12 --preload --certfile $config_dir/server.crt --keyfile $config_dir/server.key "sender:create_app()"
Restart=on-failure
RestartSec=3
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ReadWriteDirectories=/var/lib/wol-push
ProtectHome=true

[Install]
WantedBy=multi-user.target
EOF
chmod 0644 /etc/systemd/system/wol-push.service
systemctl daemon-reload
systemctl enable wol-push.service
if ! systemctl restart wol-push.service ||
    ! "$python_bin" - "$server_ip" "$port" "$config_dir/ca.crt" <<'PY'
import http.client
import json
import socket
import ssl
import sys
import time

server, port_text, ca_file = sys.argv[1:]
port = int(port_text)
context = ssl.create_default_context(cafile=ca_file)
for attempt in range(4):
    try:
        with socket.create_connection(('127.0.0.1', port), timeout=3) as raw:
            with context.wrap_socket(raw, server_hostname=server) as secured:
                conn = http.client.HTTPConnection(server, port, timeout=3)
                conn.sock = secured
                conn.request('GET', '/healthz', headers={'Connection': 'close'})
                with conn.getresponse() as reply:
                    if reply.status != 200 or json.loads(reply.read(4096)) != {'status': 'ok'}:
                        sys.exit('Unexpected health-check response.')
        print('{"status":"ok"}')
        break
    except ssl.SSLCertVerificationError as exc:
        sys.exit(f'TLS certificate verification failed: {exc.verify_message}')
    except (OSError, http.client.HTTPException, ValueError) as exc:
        if attempt == 3:
            sys.exit(f'Health check could not reach the service: {exc}')
        time.sleep(1)
PY
then
    systemctl status wol-push.service --no-pager -l || true
    journalctl -u wol-push.service -n 40 --no-pager || true
    exit 1
fi
printf '\nWindows endpoint: https://%s:%s/wol/notify\nPublic CA: %s/ca.crt\n' "$server_ip" "$port" "$config_dir"
