#!/usr/bin/env bash
# Chrono (formerly Talio Time Interface) - Linux installer (systemd).
# Run from the program folder:  sudo bash install/linux/install.sh
set -euo pipefail
APP="$(cd "$(dirname "$0")/../.." && pwd)"
RUN_USER="${SUDO_USER:-$(id -un)}"
cd "$APP"

command -v python3 >/dev/null || { echo "Install Python 3.10+ first (e.g. sudo apt install python3 python3-venv)"; exit 1; }
python3 -m venv .venv
.venv/bin/pip install --upgrade pip >/dev/null
.venv/bin/pip install -r requirements.txt
if [ ! -f config.yaml ]; then
  cp config.example.yaml config.yaml
  echo "Created config.yaml - edit it: Talio secret key and your scanners."
fi
chown "$RUN_USER" config.yaml && chmod 600 config.yaml
chown -R "$RUN_USER" "$APP/.venv"

cat > /etc/systemd/system/talio-interface.service <<EOF
[Unit]
Description=Chrono (scanner <-> Talio cloud sync)
After=network-online.target
Wants=network-online.target

[Service]
User=$RUN_USER
WorkingDirectory=$APP
ExecStart=$APP/.venv/bin/python -m talio_interface -c $APP/config.yaml run
Restart=always
RestartSec=30
NoNewPrivileges=true

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable --now talio-interface
echo "Installed. Console: http://127.0.0.1:8765   Logs: journalctl -u talio-interface -f"
