# 💎 Taza Khabari — *Sach. Sabse pehle.*

**Taza Khabari** is a ₹0/month, self-hosted, 24/7 verified news and bullion alert system built for a single owner in India (`Asia/Kolkata` IST).

> **Honest Speed Note:** Polling feeds and price APIs every 1–3 minutes gives roughly **1 to 3 minutes of delay** after publication. Every alert shows source name, clickable original link, published time (IST), fetched time (IST), verification tier, and importance score. No numbers are ever invented.

---

## 1. Quick Start (Test Locally in 3 Minutes)

1. Install Python 3.12+ and open a terminal in this folder.
2. Create a virtual environment and install dependencies:
   ```bash
   python -m venv .venv
   # Windows PowerShell:
   .\.venv\Scripts\Activate.ps1
   # Linux / macOS:
   source .venv/bin/activate

   pip install -e ".[dev]"
   ```
3. Copy `.env.example` to `.env` and edit `APP_SECRET` and `ADMIN_PASSWORD`.
4. Start the server:
   ```bash
   taza-khabari serve
   ```
5. Open your browser:
   - **Public Dashboard:** `http://localhost:8000/`
   - **Control Center (Admin):** `http://localhost:8000/admin`

---

## 2. Step-by-Step: Create Your Telegram Bot (Free)

1. Open Telegram and search for **`@BotFather`** (verified blue tick).
2. Send `/newbot` and follow the prompts:
   - Choose a display name (example: `Taza Khabari Alerts`).
   - Choose a username ending in `bot` (example: `my_taza_khabari_bot`).
3. Copy the **HTTP API token** BotFather gives you (looks like `123456789:AAH...`).
4. Find your personal **Chat ID**:
   - Message **`@userinfobot`** on Telegram (or send `/start` to your new bot and open `https://api.telegram.org/bot<YOUR_TOKEN>/getUpdates` in a browser and read `"chat": {"id": ...}`).
5. In Taza Khabari **Control Center → Settings → Channel Credentials**:
   - Check **Enable Telegram**
   - Paste your **Bot Token** and **Chat ID**
   - Click **Save Encrypted Credentials**, then click **Test Telegram**.

---

## 3. Step-by-Step: Set Up WhatsApp (Official Meta Cloud API Only)

> **Important:** Taza Khabari ONLY uses the official Meta WhatsApp Cloud API (`v27.0`). Never use unofficial WhatsApp libraries — they risk permanent number bans.

1. Go to **[developers.facebook.com](https://developers.facebook.com/)** and sign in.
2. Click **My Apps → Create App → Other → Business** and link a Meta Business Portfolio.
3. Add the **WhatsApp** product to your app.
4. Under **WhatsApp → API Setup**, copy your **Phone Number ID** and **WhatsApp Business Account ID**. (You can use Meta's free test number first, or add your own dedicated number.)
5. **Create a Permanent System User Token:**
   - Open **Meta Business Settings → Users → System Users → Add**.
   - Give it **Admin** role, click **Generate New Token**, select your app, and check `whatsapp_business_messaging` and `whatsapp_business_management`. Save the token safely.
6. Copy your **App Secret** from **App Settings → Basic**.
7. **Set up Webhook** (once your DuckDNS HTTPS domain is running):
   - In **WhatsApp → Configuration → Webhook → Edit**:
     - Callback URL: `https://<your-domain>.duckdns.org/webhooks/whatsapp`
     - Verify token: same value as `WHATSAPP_VERIFY_TOKEN` in `.env` / Control Center
   - Subscribe to the **`messages`** webhook field.
8. **Create & Approve the Cost-Saving Utility Template:**
   - In **WhatsApp Manager → Message Templates → Create Template**:
     - Category: **Utility**
     - Name: **`taza_khabari_alert_prompt`**
     - Language: **English (`en`)**
     - Body text (copy exact):
       ```text
       You have {{1}} new verified Taza Khabari alerts waiting. Reply OK to open your 24-hour window and receive them.
       ```
     - Sample value for `{{1}}`: `3`
   - Submit for Meta approval (usually approved in minutes).
9. **How Taza Khabari Keeps Costs Near ₹0:**
   - Meta grants **1,000 free service messages/month** in India inside an open **24-hour customer service window** (whenever you message the bot, 24h opens for free-form replies).
   - Outside the 24h window, Taza Khabari **queues** alerts, sends **at most ONE** utility template prompt (`~₹0.12` in India if outside free tier), and flushes all queued alerts once you reply `OK`.
   - Monthly counter warns you automatically at **800 / 1,000** messages.

---

## 4. Best Permanent 24/7 Free Server (No Sleep, No Render, Always On)

### Why Not Cloudflare Workers Alone?
Cloudflare Workers Free Tier has a **10 ms CPU limit per request**, **128 MB RAM**, and **no persistent local SQLite or 24/7 Telegram long-polling loop**.  
The **best, fastest, permanent ₹0 setup** combines:
- **Permanent Always-Free Cloud Server:** **Oracle Cloud Always Free** (up to 4 ARM cores, 24 GB RAM, 200 GB disk, ₹0 forever) **OR** **Google Cloud Always Free `e2-micro`** (`us-central1` / `us-east1` / `us-west1`, 1 GB RAM + 1 GB swap, never reclaimed for low CPU, ₹0 forever within 1 GB/month North America egress).
- **Cloudflare Tunnel (`cloudflared`)** *(best if you have a domain on Cloudflare — zero open firewall ports, instant Cloudflare HTTPS & DDoS protection)* **OR** **DuckDNS + Caddy** *(100% ₹0 domain, no card needed for DuckDNS)*.

### 1-Command Install on Ubuntu (Oracle OR Google Cloud `e2-micro`)
1. SSH into your Ubuntu server, clone your repo, and run:
   ```bash
   git clone https://github.com/ramchandaninikhil17-web/taza-khabari.git
   cd taza-khabari
   bash scripts/install_server.sh
   ```
   The script automatically adds 1 GB swap on low-RAM VMs, installs Docker, generates strong random secrets, asks only for your Admin Password + Telegram Token/Chat ID + Cloudflare Tunnel (or DuckDNS), and launches everything 24/7!

### Manual Oracle Cloud Always Free Steps (if preferred)
1. Sign up at **[cloud.oracle.com](https://www.oracle.com/cloud/free/)** (home region: Mumbai or Hyderabad).
2. **Prevent Idle VM Reclamation (Important!):**
   - Oracle's official policy allows reclaiming Always Free compute VMs if 95th-percentile CPU, network, and memory stay below **20% for 7 consecutive days**.
   - **Recommended fix:** Upgrade your Oracle account to **Pay-As-You-Go (PAYG)** inside Billing & Cost Management. Staying strictly inside Always Free limits (**up to 4 Ampere A1 OCPUs, 24 GB RAM, 200 GB block storage total**) still costs **₹0/month**, and PAYG accounts are **exempt from idle VM reclamation**. Set a ₹100 budget alert in Oracle Billing for peace of mind.
3. **Create Your VM:**
   - **Compute → Instances → Create Instance**:
     - Image: **Ubuntu 24.04 Minimal (aarch64)**
     - Shape: **VM.Standard.A1.Flex (Ampere ARM)** — 1 or 2 OCPUs, 6–12 GB RAM (well inside Always Free).
     - Download your SSH private key.
4. **Open Ports 80 & 443:**
   - In Oracle Console: **Networking → Virtual Cloud Networks → your VCN → Security Lists → Default Security List → Add Ingress Rules**:
     - Source CIDR `0.0.0.0/0`, TCP Destination Port `80`
     - Source CIDR `0.0.0.0/0`, TCP Destination Port `443`
   - Inside Ubuntu SSH, also allow Ubuntu firewall:
     ```bash
     sudo iptables -I INPUT 6 -m state --state NEW -p tcp --dport 80 -j ACCEPT
     sudo iptables -I INPUT 6 -m state --state NEW -p tcp --dport 443 -j ACCEPT
     sudo netfilter-persistent save
     ```
5. **Create Free DuckDNS Subdomain:**
   - Go to **[duckdns.org](https://www.duckdns.org/)**, sign in, claim a subdomain (e.g. `my-taza-khabari`), set its IP to your Oracle VM public IP, and copy your **DuckDNS Token**.
6. **Deploy with Docker Compose:**
   ```bash
   sudo apt update && sudo apt install -y git docker.io docker-compose-v2
   sudo usermod -aG docker $USER
   # Log out and back in, then:
   git clone <your-repo-url> taza-khabari && cd taza-khabari
   cp .env.example .env
   nano .env   # Fill APP_SECRET, ADMIN_PASSWORD, DOMAIN, DUCKDNS_TOKEN, ACME_EMAIL
   docker compose up -d --build
   ```
   Caddy automatically fetches a trusted HTTPS certificate using DuckDNS DNS-01!

### Everyday Operations
- **View logs:** `docker compose logs -f app`
- **Update code:** `git pull && docker compose up -d --build`
- **Manual encrypted backup:** `docker compose exec app taza-khabari backup`
- **One-command restore (<30 min rebuild):**
  ```bash
  python scripts/restore.py backups/taza_khabari_YYYYMMDD_HHMMSS.db.gz.enc
  docker compose restart app
  ```
- **External Uptime Check:** Add `https://<your-domain>.duckdns.org/health` to **[UptimeRobot](https://uptimerobot.com/)** or **[cron-job.org](https://cron-job.org/)** (free, every 5 min).

---

## 5. Free 24/7 Cloud Hosting With NO Credit Card & NO PC Running (Render + Private GitHub Gist + Cron-Job.org)

If you want a **free 24/7 website** without keeping your PC turned on and **without needing a credit card** or Linux VM setup, use this 3-part ₹0 setup:

1. **GitHub (Free):** Push this folder to a **private GitHub repository**.
2. **Private GitHub Gist (Saves your custom topics & rules safely across Render restarts):**
   - Go to **[gist.github.com](https://gist.github.com/)**, create a **Secret Gist** named `taza_khabari_state.enc` with content `{}` and copy its **Gist ID** (the long ID at the end of the URL).
   - Go to **GitHub → Settings → Developer settings → Personal access tokens → Fine-grained tokens (or Classic `gist` scope)** and create a token with **Gist read/write permission**.
3. **Render Free Web Service (No Credit Card, 750 free hours/month):**
   - Sign in at **[render.com](https://render.com/)** with GitHub.
   - Click **New → Blueprint** (uses `render.yaml` automatically) and select your GitHub repo.
   - Enter the 5 prompted secrets:
     - `ADMIN_PASSWORD`: your admin login password
     - `TELEGRAM_BOT_TOKEN`: from `@BotFather`
     - `TELEGRAM_CHAT_ID`: from `@userinfobot`
     - `GITHUB_SYNC_TOKEN`: your GitHub Gist token
     - `GITHUB_SYNC_GIST_ID`: your Secret Gist ID
   - Click **Apply**. Render builds and gives you a live HTTPS website like `https://taza-khabari.onrender.com`.
4. **Keep It Awake 24/7 (Free 5-minute Pinger):**
   - Render's free tier sleeps after 15 minutes with no web requests (and gives **750 free hours/month**, while a full 31-day month is **744 hours** — so **1** free web service stays awake 24/7 inside the free limit!).
   - Sign up free at **[cron-job.org](https://cron-job.org/)** (or **[uptimerobot.com](https://uptimerobot.com/)**) and create a job pinging `https://<your-render-url>.onrender.com/health` every **5 minutes**.
5. **Customize Anything Live From Your Phone or Browser:**
   - Open `https://<your-render-url>.onrender.com/customize` (or `/admin/customize`), pick your topics, pick **Simple** bot message style, or type in plain English — Taza Khabari saves everything encrypted to your private Gist automatically every 10 minutes and on shutdown!

---

## 6. Top 10 Most Likely Failures & How to Fix Them

1. **HTTPS certificate didn't issue (`Caddy` error):** Check `DUCKDNS_TOKEN` and `DOMAIN` in `.env`, verify DuckDNS points to your VM's IP, then run `docker compose restart caddy`.
2. **Cannot open site on port 80/443:** Check BOTH Oracle VCN Security List ingress rules AND `sudo iptables -L INPUT` inside Ubuntu.
3. **Telegram bot ignores messages:** Confirm `TELEGRAM_ENABLED=true`, token has no extra spaces, and `TELEGRAM_CHAT_ID` matches your numeric chat ID. Click **Test Telegram** in Control Center.
4. **Telegram shows "Conflict: terminated by other getUpdates":** Two instances are polling the same bot token. Stop local copy when server copy is running.
5. **WhatsApp webhook verification fails:** Ensure `WHATSAPP_VERIFY_TOKEN` in Control Center matches Meta Dashboard exactly and site has valid HTTPS.
6. **WhatsApp returns 401 on POST:** Ensure `WHATSAPP_APP_SECRET` is Meta's **App Secret** (App Settings → Basic), not the Access Token.
7. **WhatsApp alerts stay in `wa_queued`:** You are outside the 24-hour window. Reply `OK` on WhatsApp to open the window and flush queued alerts immediately.
8. **Admin login says "Too many login attempts":** 5 wrong passwords lock that IP for 15 minutes. Wait 15 minutes or reset via CLI: `taza-khabari set-admin-password NewStrongPass`.
9. **A news source shows "Auto-disabled":** The upstream site had 10 consecutive HTTP/parse errors. Open **Control Center → Sources**, click **Test Now**, or switch to suggested alternatives.
10. **Price alert didn't fire even though market moved:** Check **Home / Watchers** — if two independent price providers disagreed by >0.3% (or only 1 provider answered), Taza Khabari marks it `Unverified` and refuses to fire false price alerts.
