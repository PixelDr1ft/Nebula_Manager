#!/usr/bin/env bash
# QA-ONLY Oracle Cloud Always Free Ubuntu setup for Nebula Manager (qa branch).
# Never run against production data or copy production credentials.
set -euo pipefail

APP_DIR="/opt/nebula-qa"
REPO_URL="https://github.com/PixelDr1ft/Nebula_Manager.git"
BRANCH="qa"

sudo apt-get update -y
sudo apt-get install -y git python3 python3-venv python3-pip sqlite3 ufw

# Restricted firewall: SSH inbound only; outbound HTTPS (Discord + Gemini) allowed.
sudo ufw default deny incoming
sudo ufw default allow outgoing
sudo ufw allow OpenSSH
sudo ufw --force enable

sudo mkdir -p "$APP_DIR" "$APP_DIR/backups"
sudo chown -R "$USER:$USER" "$APP_DIR"

if [ ! -d "$APP_DIR/.git" ]; then
  git clone --branch "$BRANCH" --single-branch "$REPO_URL" "$APP_DIR"
else
  git -C "$APP_DIR" fetch origin "$BRANCH"
  git -C "$APP_DIR" checkout "$BRANCH"
  git -C "$APP_DIR" pull --ff-only origin "$BRANCH"
fi

python3 -m venv "$APP_DIR/.venv"
"$APP_DIR/.venv/bin/pip" install --upgrade pip
"$APP_DIR/.venv/bin/pip" install -r "$APP_DIR/requirements.txt"

if [ ! -f "$APP_DIR/.env" ]; then
  cat <<'EOF' > "$APP_DIR/.env"
DISCORD_TOKEN=REPLACE_WITH_QA_BOT_TOKEN
GEMINI_API_KEY=REPLACE_WITH_QA_GEMINI_KEY
BOT_DB_PATH=/opt/nebula-qa/qa_moderation.sqlite3
BOT_OWNER_ID=REPLACE_WITH_QA_OWNER_ID
EOF
  chmod 600 "$APP_DIR/.env"
  echo "Created $APP_DIR/.env — populate QA credentials before starting service."
fi

sudo cp "$APP_DIR/qa/nebula-qa.service" /etc/systemd/system/nebula-qa.service
sudo systemctl daemon-reload
sudo systemctl enable nebula-qa.service
echo "OCI QA setup complete. After filling $APP_DIR/.env, run: sudo systemctl start nebula-qa"
