#!/usr/bin/env bash
# Taza Khabari - One-Command Oracle Cloud Always Free (Ubuntu) Setup Script
set -euo pipefail

echo "=== Taza Khabari 24/7 Oracle Cloud Setup ==="

# 1. Install Docker & Compose plugin if missing
if ! command -v docker >/dev/null 2>&1; then
  echo "[1/4] Installing Docker..."
  sudo apt-get update -y
  sudo apt-get install -y docker.io docker-compose-v2 git
  sudo systemctl enable --now docker
  sudo usermod -aG docker "$USER" || true
else
  echo "[1/4] Docker already installed."
fi

# 2. Open Ubuntu firewall ports 80 & 443 (Oracle VCN Security List must also allow 80/443)
echo "[2/4] Opening ports 80 and 443 in Ubuntu firewall..."
sudo iptables -C INPUT -m state --state NEW -p tcp --dport 80 -j ACCEPT 2>/dev/null || \
  sudo iptables -I INPUT 6 -m state --state NEW -p tcp --dport 80 -j ACCEPT || true
sudo iptables -C INPUT -m state --state NEW -p tcp --dport 443 -j ACCEPT 2>/dev/null || \
  sudo iptables -I INPUT 6 -m state --state NEW -p tcp --dport 443 -j ACCEPT || true
if command -v netfilter-persistent >/dev/null 2>&1; then
  sudo netfilter-persistent save || true
fi

# 3. Create .env interactively if not already present
if [ ! -f .env ]; then
  echo "[3/4] Configuring .env..."
  read -r -p "Enter your DuckDNS domain (e.g. mytaza.duckdns.org): " TK_DOMAIN
  read -r -p "Enter your DuckDNS token: " TK_DUCK_TOKEN
  read -r -p "Enter your email (for free HTTPS SSL certificate): " TK_EMAIL
  read -r -p "Choose an Admin Web Password (min 8 chars): " TK_ADMIN_PW
  read -r -p "Enter your Telegram Bot Token (from @BotFather): " TK_TG_TOKEN
  read -r -p "Enter your Telegram Chat ID (from @userinfobot): " TK_TG_CHAT

  APP_SEC=$(python3 -c "import secrets; print(secrets.token_urlsafe(48))")
  BKP_SEC=$(python3 -c "import secrets; print(secrets.token_urlsafe(24))")

  cp .env.example .env
  python3 - <<PY
from pathlib import Path
txt = Path(".env").read_text()
replacements = {
    "APP_BASE_URL=https://your-subdomain.duckdns.org": f"APP_BASE_URL=https://${TK_DOMAIN}",
    "APP_SECRET=change-me-to-a-long-random-secret-key": f"APP_SECRET=${APP_SEC}",
    "ADMIN_PASSWORD=change-me-strong-password": f"ADMIN_PASSWORD=${TK_ADMIN_PW}",
    "BACKUP_PASSPHRASE=change-me-backup-passphrase": f"BACKUP_PASSPHRASE=${BKP_SEC}",
    "TELEGRAM_ENABLED=false": "TELEGRAM_ENABLED=true",
    "TELEGRAM_BOT_TOKEN=": f"TELEGRAM_BOT_TOKEN=${TK_TG_TOKEN}",
    "TELEGRAM_CHAT_ID=": f"TELEGRAM_CHAT_ID=${TK_TG_CHAT}",
    "DOMAIN=your-subdomain.duckdns.org": f"DOMAIN=${TK_DOMAIN}",
    "DUCKDNS_TOKEN=": f"DUCKDNS_TOKEN=${TK_DUCK_TOKEN}",
    "ACME_EMAIL=you@example.com": f"ACME_EMAIL=${TK_EMAIL}",
}
for k, v in replacements.items():
    txt = txt.replace(k, v)
Path(".env").write_text(txt)
PY
else
  echo "[3/4] Existing .env found, keeping it."
fi

# 4. Build and launch 24/7 stack
echo "[4/4] Starting Taza Khabari 24/7 with auto-HTTPS..."
sudo docker compose up -d --build
echo ""
echo "=== DONE! ==="
echo "Open https://$(grep '^DOMAIN=' .env | cut -d= -f2)/customize in your browser!"
