#!/usr/bin/env bash
# Taza Khabari - One-Command Permanent 24/7 Ubuntu Server Installer
# Works on Oracle Cloud Always Free (ARM64) AND Google Cloud Always Free e2-micro (x86_64).
set -euo pipefail

echo "=== Taza Khabari Permanent 24/7 Server Setup ==="

# 1. Add 1GB swap if system RAM < 2GB (ideal for Google Cloud e2-micro 1GB RAM)
TOTAL_MEM_KB=$(awk '/MemTotal/ {print $2}' /proc/meminfo)
if [ "$TOTAL_MEM_KB" -lt 2000000 ] && [ ! -f /swapfile ]; then
  echo "Creating 1GB swap file for low-RAM stability..."
  sudo fallocate -l 1G /swapfile || sudo dd if=/dev/zero of=/swapfile bs=1M count=1024
  sudo chmod 600 /swapfile
  sudo mkswap /swapfile
  sudo swapon /swapfile
  echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab >/dev/null
fi

# 2. Install Docker + Compose plugin if missing
if ! command -v docker >/dev/null 2>&1; then
  echo "Installing Docker..."
  sudo apt-get update -y
  sudo apt-get install -y ca-certificates curl gnupg
  curl -fsSL https://get.docker.com | sudo sh
  sudo usermod -aG docker "$USER" || true
fi

# 3. Create .env interactively if not already configured
if [ ! -f .env ]; then
  cp .env.example .env
  APP_SEC=$(python3 -c "import secrets; print(secrets.token_urlsafe(48))")
  BKP_SEC=$(python3 -c "import secrets; print(secrets.token_urlsafe(24))")

  read -rp "Choose your website Admin Password (min 8 chars): " ADMIN_PW
  read -rp "Paste Telegram Bot Token (from @BotFather): " TG_TOKEN
  read -rp "Paste Telegram Chat ID (from @userinfobot): " TG_CHAT
  echo ""
  echo "Choose HTTPS mode:"
  echo "  1) Cloudflare Tunnel (recommended if you have a domain on Cloudflare - no ports needed)"
  echo "  2) DuckDNS + Caddy (100% free domain, requires ports 80 & 443 open)"
  read -rp "Enter 1 or 2: " MODE

  sed -i "s|change-me-to-a-long-random-secret-key|$APP_SEC|" .env
  sed -i "s|change-me-backup-passphrase|$BKP_SEC|" .env
  sed -i "s|change-me-strong-password|$ADMIN_PW|" .env
  sed -i "s|TELEGRAM_ENABLED=false|TELEGRAM_ENABLED=true|" .env
  sed -i "s|TELEGRAM_BOT_TOKEN=|TELEGRAM_BOT_TOKEN=$TG_TOKEN|" .env
  sed -i "s|TELEGRAM_CHAT_ID=|TELEGRAM_CHAT_ID=$TG_CHAT|" .env

  if [ "$MODE" = "1" ]; then
    read -rp "Paste your Cloudflare Tunnel Token: " CF_TOK
    read -rp "Your Cloudflare hostname (e.g. https://news.yourdomain.com): " CF_URL
    sed -i "s|https://your-subdomain.duckdns.org|$CF_URL|" .env
    echo "CLOUDFLARE_TUNNEL_TOKEN=$CF_TOK" >> .env
    COMPOSE_FILE="docker-compose.cloudflare.yml"
  else
    read -rp "Your DuckDNS full domain (e.g. my-taza.duckdns.org): " DD_DOM
    read -rp "Your DuckDNS Token: " DD_TOK
    read -rp "Your email for Let's Encrypt SSL: " ACME_EM
    sed -i "s|https://your-subdomain.duckdns.org|https://$DD_DOM|" .env
    sed -i "s|your-subdomain.duckdns.org|$DD_DOM|" .env
    sed -i "s|DUCKDNS_TOKEN=|DUCKDNS_TOKEN=$DD_TOK|" .env
    sed -i "s|you@example.com|$ACME_EM|" .env
    COMPOSE_FILE="docker-compose.yml"
  fi
else
  if grep -q "CLOUDFLARE_TUNNEL_TOKEN=" .env; then
    COMPOSE_FILE="docker-compose.cloudflare.yml"
  else
    COMPOSE_FILE="docker-compose.yml"
  fi
fi

echo "Starting Taza Khabari with $COMPOSE_FILE..."
sudo docker compose -f "$COMPOSE_FILE" up -d --build
echo "Done! Check status with: sudo docker compose -f $COMPOSE_FILE ps"
