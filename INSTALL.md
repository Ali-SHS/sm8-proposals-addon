# Install guide

This walks you through a complete install. There are two hosting options — pick one:

- **Option A — a small Linux VPS** (what the original was built on). Cheapest, always
  on, reachable from anywhere. Recommended unless you specifically want to self-host.
- **Option B — a Mac mini / mini-PC at your office.** No monthly server bill, but you
  have to expose it to the internet safely (a tunnel) and keep the machine on.

Both options run the **same app**. The only differences are where it runs, how it
starts on boot, and how the internet reaches it.

> **Doing this with Claude?** Paste `docs/BUILD_WITH_CLAUDE.md` into Claude Code and it
> will do all of this with you, one step at a time, and pause before anything risky.

---

## 0. Before you start — collect these

You'll fill these into your `.env` file as you go. Keep them somewhere private.

| Value | Where it comes from |
|---|---|
| `SERVICEM8_API_KEY` | ServiceM8 -> Settings -> Developer/API -> create a **private API key** (`smk-...`) |
| Your domain | A subdomain you control, e.g. `proposals.yourcompany.co.uk` |
| A Postgres password | You'll make one up in step 2 |
| Company details | Name, address, phone, VAT/company number — shown on quotes |
| (Later) ServiceM8 **App Id / App Secret** | When you register the add-on (step 6) |
| (Later) ServiceM8 **Messaging** OAuth app | Only if you want the app to send emails (step 7) |
| (Optional) Stripe keys | Only if you want online deposits (step 8) |

---

## Option A — Linux VPS (Ubuntu/Debian)

### 1. Get a host and a domain

- Spin up the smallest Ubuntu LTS VPS your provider offers (1 vCPU / 1 GB RAM is
  plenty). Providers: Hetzner, DigitalOcean, Linode, Vultr, Hostinger, etc.
- Point an **A record** for `proposals.yourcompany.co.uk` at the VPS's IP address.

SSH in and install the basics:

```bash
sudo apt update
sudo apt install -y python3-venv python3-pip postgresql nginx git \
    libpango-1.0-0 libpangocairo-1.0-0 libgdk-pixbuf-2.0-0 libffi-dev libcairo2
# (the lib* packages are what WeasyPrint needs to render PDFs)
```

### 2. Create the database

```bash
sudo -u postgres psql <<'SQL'
CREATE USER proposals WITH PASSWORD 'CHANGE-ME-strong-password';
CREATE DATABASE proposals OWNER proposals;
SQL
```

> Use a long random password and update `.env` to match.

### 3. Get the code and configure it

```bash
sudo mkdir -p /opt/proposals && sudo chown $USER /opt/proposals
git clone https://github.com/<your-fork>/sm8-proposals-addon.git /opt/proposals
cd /opt/proposals
python3 -m venv venv
. venv/bin/activate
pip install -r requirements.txt
```

Create your environment file (this holds your secrets — **never commit it**):

```bash
cp .env.example /etc/proposals.env
sudo chmod 600 /etc/proposals.env
sudo nano /etc/proposals.env       # fill in every value
```

At minimum set: `PGPASSWORD`, `PROPOSALS_BASE_URL` (your `https://proposals...` URL),
`SERVICEM8_API_KEY`, and your `PROPOSALS_COMPANY_*` details. Leave Stripe and add-on
secrets blank for now.

Load it and create the tables:

```bash
set -a; . /etc/proposals.env; set +a
python manage.py init-db          # creates tables + seeds default payment schedules
```

### 4. Run it as a service (starts on boot)

Create `/etc/systemd/system/proposals.service`:

```ini
[Unit]
Description=ServiceM8 Proposals add-on
After=network.target postgresql.service
Wants=postgresql.service

[Service]
Type=simple
WorkingDirectory=/opt/proposals
EnvironmentFile=/etc/proposals.env
ExecStart=/opt/proposals/venv/bin/gunicorn -w 2 -b 127.0.0.1:8081 --timeout 180 app:app
Restart=always
RestartSec=5
NoNewPrivileges=yes

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now proposals
sudo systemctl status proposals      # should be "active (running)"
curl -s localhost:8081/healthz       # -> ok
```

It binds to **127.0.0.1** (localhost) only. That is deliberate — the app must **not**
be exposed to the internet directly. The reverse proxy in the next step is the only
thing the public can reach, and it adds HTTPS.

### 5. Put it behind HTTPS (nginx + free certificate)

```bash
sudo apt install -y certbot python3-certbot-nginx
```

Create `/etc/nginx/sites-available/proposals`:

```nginx
server {
    server_name proposals.yourcompany.co.uk;
    client_max_body_size 30M;          # allow proposal photo/file uploads
    location / {
        proxy_pass http://127.0.0.1:8081;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Host $host;       # the app trusts this
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
```

```bash
sudo ln -s /etc/nginx/sites-available/proposals /etc/nginx/sites-enabled/
sudo nginx -t && sudo systemctl reload nginx
sudo certbot --nginx -d proposals.yourcompany.co.uk    # gets + installs the cert
```

Visit `https://proposals.yourcompany.co.uk/healthz` -> you should see `ok` over HTTPS.

-> **Now skip to "Step 6 — register the ServiceM8 add-on".**

---

## Option B — Mac mini / mini-PC at your office

The app itself is identical. The two things you solve differently are **(a) reaching
it from the internet** (your office likely has no fixed public IP / open ports) and
**(b) starting it on boot**.

### 1. Install prerequisites (macOS)

```bash
# Install Homebrew first if you don't have it: https://brew.sh
brew install python@3.12 postgresql@16 pango libffi cairo gdk-pixbuf git
brew services start postgresql@16
```

### 2–3. Database, code, config

Same as Option A steps 2 and 3, but keep things in your home folder, e.g.
`~/proposals`, and put the env file at `~/proposals/.env` (chmod 600). Create the DB
with `createdb proposals` and a user as above. Set `PROPOSALS_ENV_FILE=~/proposals/.env`
so the app finds it.

### 4. Reach it from the internet — use a tunnel (no port-forwarding)

Do **not** open ports on your office router. Use a tunnel that gives you a stable
HTTPS hostname and handles the certificate for you. Good options:

- **Cloudflare Tunnel** (free, recommended): `brew install cloudflared`, then follow
  Cloudflare's "Tunnel" setup to map `proposals.yourcompany.co.uk` ->
  `http://127.0.0.1:8081`. Cloudflare terminates HTTPS and forwards the
  `X-Forwarded-Host`/`-Proto` headers the app expects.
- **Tailscale Funnel** or **ngrok** (paid for a fixed domain) also work.

The app still binds to `127.0.0.1:8081`; only the tunnel reaches it.

### 5. Start on boot (launchd)

Create `~/Library/LaunchAgents/com.proposals.app.plist` that runs a small wrapper
script which loads your env and execs gunicorn, e.g. the script does:
`set -a; . ./.env; set +a; exec venv/bin/gunicorn -w 2 -b 127.0.0.1:8081 app:app`
with the working directory set to your app folder. `launchctl load` it. Do the same
for `cloudflared`.

> Keep the machine plugged in, set it to never sleep (System Settings -> Energy ->
> "Prevent automatic sleeping"), and enable automatic login or it won't restart
> unattended after a power cut.

-> **Continue to Step 6.**

---

## Step 6 — register the ServiceM8 add-on (both options)

This is what puts the **button on your job cards**. Until you do this, you can still
test the app directly in a browser, but staff can't launch it from ServiceM8.

1. In ServiceM8: **Settings -> Add-ons -> Developer / "Build an Add-on"** (you need a
   ServiceM8 plan that allows custom add-ons).
2. Create a **self-hosted ("Web Service")** add-on. ServiceM8 gives you an **App Id**
   and **App Secret** — put these in your env file as `PROPOSALS_SM8_APP_ID` and
   `PROPOSALS_SM8_APP_SECRET`, and set `PROPOSALS_ADDON_SECRET` to the **signing
   secret** ServiceM8 issues for verifying add-on requests.
3. Set the add-on's **Callback URL** to `https://proposals.yourcompany.co.uk/sm8/addon`
   and its **Activation URL** to `https://proposals.yourcompany.co.uk/sm8/activate`.
   (ServiceM8 requires an activation/OAuth URL even though data uses your API key —
   the app handles the handshake.) Your manifest is served at `/sm8/manifest.json`.
4. Restart the app (`sudo systemctl restart proposals`) so it reads the new secrets.
5. Activate the add-on on your account, open any job, and click the new button.

> **Testing before go-live:** set `PROPOSALS_ADDON_DEV=1` in your env to use a local
> test mode that accepts `?job=<number>` in the URL so you can exercise the builder
> before the ServiceM8 button is wired up. **Turn it off (remove the variable) before
> production** — it bypasses the signed-request check.

## Step 7 — sending emails (optional but recommended)

Sending the quote/receipt emails uses ServiceM8's **Messaging API**, which ServiceM8
requires to go through its own OAuth app (separate from your private API key). Create a
Messaging-enabled OAuth (Public) app in ServiceM8, then set `SERVICEM8_OAUTH_APP_ID`,
`SERVICEM8_OAUTH_APP_SECRET`, and complete the one-time token grant so the OAuth token
file is written. See the comments at the top of the Messaging section in `sm8_api.py`.
Until this is configured, the app works but won't send email — you can still copy the
customer link manually.

## Step 8 — online deposits with Stripe (optional)

Deposits are **completely inert until you set Stripe keys** — no pay button shows, and
nothing about your existing quotes changes. When you're ready:

1. Set `PROPOSALS_STRIPE_SECRET_KEY`. Start with a **test** key (`sk_test_...`) and run
   a test card end-to-end.
2. Add a Stripe **webhook** pointing at `https://proposals.yourcompany.co.uk/stripe/webhook`
   for the `checkout.session.completed` event, and put its signing secret in
   `PROPOSALS_STRIPE_WEBHOOK_SECRET`.
3. Verify a test deposit records correctly on the ServiceM8 job, then switch to your
   **live** key (`sk_live_...`). Use the same Stripe account as ServiceM8 Pay so funds
   land in one payout stream.

## Step 9 — back up (do not skip)

**Accepted proposals are signed contracts.** Back up the database and the accepted
PDFs off the server, daily. A simple cron/launchd job:

```bash
pg_dump "$PGDATABASE" | gzip > backup-$(date +%F).sql.gz
tar czf pdfs-$(date +%F).tar.gz /var/lib/proposals/pdf   # or your PDF_DIR
# then copy both off-box (rclone to cloud storage, etc.) and prune old ones
```

## Verify your install

- `https://.../healthz` returns `ok` over HTTPS.
- `python manage.py init-db` ran without error and tables exist (`\dt` in psql).
- The ServiceM8 button opens the builder on a real job.
- A test proposal's customer link (`/p/<token>`) loads, and "Accept" writes billing
  lines + a PDF + a note back onto the job.
- If using Stripe test mode: a test-card deposit records a payment on the job.

If anything is off, check `sudo journalctl -u proposals -n 100` (VPS) or the gunicorn
log (Mac), and re-read `SECURITY.md`.
