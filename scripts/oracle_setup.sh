#!/usr/bin/env bash
# Taza Khabari - One-Command Setup Script for Oracle Cloud Always Free (Ubuntu 24.04 ARM/x64)
set -euo pipefail

echo "=================================================="
echo "  💎 Taza Khabari — Oracle Always Free Setup"
echo "=================================================="
echo ""

if [ ! -f "docker-compose.yml" ]; then
  echo "Please run this script from inside the taza-khabari repository folder."
  exit 1
fi

echo "[1/5] Installing Docker, Docker Compose, and firewall tools..."
sudo apt-get update -y
sudo apt-get install -y docker.io docker-compose-v2 git curl iptables-persistent

sudo systemctl enable --now docker
sudo usermod -aG docker "$USER" || true

echo ""
echo "[2/5] Opening ports 80 and 443 in Ubuntu firewall..."
sudo iptables -C INPUT -m state --state NEW -p tcp --dport 80 -j ACCEPT 2>/dev/null || \
  sudo iptables -I INPUT 6 -m state --state NEW -p tcp --dport 80 -j ACCEPT
sudo iptables -C INPUT -m state --state NEW -p tcp --dport 443 -j ACCEPT 2>/dev/null || \
  sudo iptables -I INPUT 6 -m state --state NEW -p tcp --dport 443 -j ACCEPT
sudo netfilter-persistent save || true

echo ""
echo "[3/5] Let's configure your personal details (plain English, 4 quick questions):"
read -r -p "1. Your DuckDNS subdomain (e.g. my-taza-khabari.duckdns.org): " DOMAIN_IN
read -r -p "2. Your DuckDNS Token: " DUCK_TOKEN_IN
read -r -p "3. Your Email (for free Let's Encrypt HTTPS alerts): " EMAIL_IN
read -r -s -p "4. Pick an Admin Password (min 8 chars, hidden while typing): " ADMIN_PW_IN
echo ""
read -r -p "5. Telegram Bot Token (from @BotFather): " TG_TOKEN_IN
read -r -p "6. Telegram Chat ID (from @userinfobot): " TG_CHAT_IN

APP_SECRET_GEN=$(python3 -c "import secrets; print(secrets.token_urlsafe(48))")
BACKUP_PASS_GEN=$(python3 -c "import secrets; print(secrets.token_urlsafe(24))")

echo ""
echo "[4/5] Writing secure .env configuration..."
cat > .env <<EOF
APP_ENV=production
APP_HOST=0.0.0.0
APP_PORT=8000
APP_BASE_URL=https://${DOMAIN_IN}
APP_TIMEZONE=Asia/Kolkata
DB_PATH=/app/data/taza_khabari.db
BACKUP_DIR=/app/backups
USER_AGENT=TazaKhabariBot/1.0 (+https://github.com/taza-khabari; news-monitor)

APP_SECRET=${APP_SECRET_GEN}
ADMIN_USERNAME=admin
ADMIN_PASSWORD=${ADMIN_PW_IN}
ADMIN_PASSWORD_HASH=

TELEGRAM_ENABLED=true
TELEGRAM_BOT_TOKEN=${TG_TOKEN_IN}
TELEGRAM_CHAT_ID=${TG_CHAT_IN}

WHATSAPP_ENABLED=false
WHATSAPP_API_VERSION=v27.0
AI_ENABLED=false
EMAIL_ENABLED=false

BACKUP_PASSPHRASE=${BACKUP_PASS_GEN}
BACKUP_RETENTION_DAYS=14

DOMAIN=${DOMAIN_IN}
DUCKDNS_TOKEN=${DUCK_TOKEN_IN}
ACME_EMAIL=${EMAIL_IN}
EOF
chmod 600 .env

# Also update DuckDNS IP automatically right now
PUBLIC_IP=$(curl -s https://api.ipify.org || true)
if [ -n "${PUBLIC_IP}" ] && [ -n "${DUCK_TOKEN_IN}" ]; then
  SUB_ONLY="${DOMAIN_IN%%.duckdns.org}"
  curl -s "https://www.duckdns.org/update?domains=${SUB_ONLY}&token=${DUCK_TOKEN_IN}&ip=${PUBLIC_IP}" || true
  echo ""
  echo "Updated DuckDNS (${DOMAIN_IN}) -> ${PUBLIC_IP}"
fi

echo ""
echo "[5/5] Building and starting 24/7 containers (App + Auto-HTTPS Caddy)..."
mkdir -p data backups
sudo docker compose up -d --build

echo ""
echo "=================================================="
echo "  ✅ DONE! Taza Khabari is running 24/7!"
echo "=================================================="
echo "  Public Dashboard:  https://${DOMAIN_IN}/"
echo "  Quick Customize:   https://${DOMAIN_IN}/customize"
echo "  Admin Login:       username = admin"
echo "  Telegram Bot:      Open your bot and send /start"
echo ""
echo "  Next: Add https://${DOMAIN_IN}/health to uptimerobot.com"
echo "=================================================="
