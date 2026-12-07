# Deployment Files

This directory contains all files needed for production deployment of the btcedu application.

## Quick Start - Install Services on Server

**Run this on the server (lnodebtc.duckdns.org) as user pi:**

```bash
cd /home/pi/AI-Startup-Lab/bitcoin-education

# Option 1: Automated setup (recommended)
./deploy/setup-web.sh

# Option 2: Manual installation
sudo cp deploy/btcedu-web.service /etc/systemd/system/
sudo cp deploy/btcedu-detect.service deploy/btcedu-detect.timer /etc/systemd/system/
sudo cp deploy/btcedu-run.service deploy/btcedu-run.timer /etc/systemd/system/
sudo cp deploy/btcedu-node-heartbeat.service deploy/btcedu-node-heartbeat.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now btcedu-web.service
sudo systemctl enable --now btcedu-detect.timer
sudo systemctl enable --now btcedu-run.timer
sudo systemctl enable --now btcedu-node-heartbeat.timer

# Configure passwordless sudo for automated deployments
echo "pi ALL=(ALL) NOPASSWD: /bin/systemctl restart btcedu-web, /bin/systemctl status btcedu-web, /bin/systemctl stop btcedu-web, /bin/systemctl start btcedu-web, /bin/systemctl is-active btcedu-web, /bin/systemctl daemon-reload, /bin/systemctl restart btcedu-detect.timer, /bin/systemctl restart btcedu-run.timer" | sudo tee /etc/sudoers.d/pi-btcedu
sudo chmod 0440 /etc/sudoers.d/pi-btcedu

# Verify installation
sudo systemctl status btcedu-web.service
sudo systemctl list-timers btcedu-*
curl http://127.0.0.1:8091/api/health
```

For detailed instructions, see: [docs/SERVER_DEPLOYMENT_GUIDE.md](../docs/SERVER_DEPLOYMENT_GUIDE.md)

---

## Dashboard access (required since WP-8A)

`btcedu-web.service` **refuses to start** without a configured operator. Set
these before the first restart, otherwise the unit fails and the journal
explains which variable is missing:

```bash
# One-off, into .env:
python -c "import secrets; print(secrets.token_urlsafe(48))"   # WEB_SESSION_SECRET
btcedu generate-password-hash                                  # WEB_OPERATOR_PASSWORD_HASH
# plus WEB_OPERATOR_USERNAME and WEB_AUTH_ENABLED=true
sudo systemctl restart btcedu-web
```

The password is entered interactively and never appears in the shell history,
the process list or `.env`. Only the hash is stored.

`WEB_BIND_HOST` in the unit must match the `-b` flag: the process cannot
otherwise know what it is reachable on, and that is the value that decides
whether running unauthenticated is allowed at all. Keep gunicorn on
`127.0.0.1` and keep Caddy in front for TLS; `WEB_COOKIE_SECURE=true` means the
session cookie never travels over plain http.

The Caddy basicauth block in `Caddyfile.dashboard` may stay — it is now a second
door rather than the only one. Full description, including how to reset access
when nobody can log in: [docs/dashboard-auth.md](../docs/dashboard-auth.md).

---

## Files in This Directory

### Systemd Service Units

| File | Purpose |
|------|---------|
| `btcedu-web.service` | Web dashboard service (gunicorn on port 8091) |
| `btcedu-detect.service` + `.timer` | Periodic RSS feed detection (every 6 hours) |
| `btcedu-run.service` + `.timer` | Periodic episode processing (daily at 02:00) |
| `btcedu-node-heartbeat.service` + `.timer` | Per-node failover heartbeat to the external control plane |
| `btcedu-control-plane.service` | Optional external primary/secondary control plane |

### Configuration Files

| File | Purpose |
|------|---------|
| `Caddyfile.dashboard` | Caddy reverse proxy config snippet for HTTPS access |

### Setup Scripts

| File | Purpose |
|------|---------|
| `setup-web.sh` | Setup: installs all systemd services/timers, configures Caddy auth. Without a terminal (or `UNATTENDED=1`) it skips every prompt, uses `sudo -n` and non-interactive apt, and stops at once if sudo needs a password |

---

## Deployment Architecture

```
GitHub Actions Workflow (deploy.yml)
    | (push to main)
SSH to lnodebtc.duckdns.org
    |
run.sh deployment script
    |- git pull origin main
    |- pip install dependencies
    |- btcedu migrate (database)
    |- sudo systemctl daemon-reload
    |- sudo systemctl restart btcedu-web
    |- sudo systemctl restart btcedu-detect.timer
    +- sudo systemctl restart btcedu-run.timer
           |
    btcedu-web.service (systemd)
        +- gunicorn -> Flask app (port 8091)
    btcedu-detect.timer (every 6h)
        +- btcedu detect
    btcedu-run.timer (every 10 min)
        +- btcedu run-latest
    btcedu-node-heartbeat.timer (every 60s)
        +- btcedu failover-heartbeat
    ard-recorder.service (OnSuccess=)
        +- btcedu-run.service   <- fires as soon as a recording is finished
```

---

## Service Details

### btcedu-web.service

- Runs the web dashboard continuously in the background
- Listens on `127.0.0.1:8091` (localhost only, not exposed to internet)
- Automatically restarts on failure (5s delay)
- Starts on server boot
- Logs to journalctl

**Configuration:** User `pi`, 1 gunicorn worker, 4 threads, environment from `.env`.

### btcedu-detect.timer

- Runs `btcedu detect` every 6 hours (with up to 5 min random delay)
- Scans RSS feed for new podcast episodes
- Persistent: catches up on missed runs after reboot

### btcedu-run.timer

- Runs `btcedu run-latest --profile tagesschau_tr --all-channels` every 10
  minutes (`OnCalendar=*:0/10`, up to 30 s random delay)
- Processes the newest pending episode through the v2 pipeline
- Timeout: 2 hours (`TimeoutStartSec=7200`), capped at 3 of 4 cores
  (`CPUQuota=300%`) so a local render cannot starve PID 1 and trip the
  hardware watchdog
- Overlapping runs are impossible: systemd skips a trigger while the unit is
  still active, and `pipeline_lock` guards the process as well

### btcedu-node-heartbeat.timer

- Runs `btcedu failover-heartbeat` every minute
- Keeps the external control plane's node view fresh
- Safe to enable even while `FAILOVER_ENABLED=false` (the command no-ops)
- Remote nodes must use the control plane's public HTTPS URL (for this setup:
  `https://sahimi.app/failover`), never raw cross-host `http://...:8092`

### HeyGen credit check (user crontab)

- `30 12 * * * cd /home/pi/AI-Startup-Lab/bitcoin-education && .venv/bin/btcedu heygen-web-check >> data/logs/heygen-credits.log 2>&1`
- Reads the HeyGen web plan's credits through the signed-in browser profile and
  stores them for the dashboard's credit view (`btcedu credits` shows them too)
- Below 150 credits it sends one WhatsApp alert per day
- Midday, outside the broadcast window; the browser profile lock keeps it from
  colliding with a clip order
- A user crontab entry rather than a timer, so it needs no root to install

### Event trigger from the recorder

`deploy/ard-recorder-btcedu-trigger.conf` is a drop-in for the neighbouring
`ard-recorder.service`. It starts `btcedu-run.service` the moment a recording
finishes, so the pipeline no longer waits up to ten minutes for the next tick:

```bash
sudo mkdir -p /etc/systemd/system/ard-recorder.service.d/
sudo cp deploy/ard-recorder-btcedu-trigger.conf \
  /etc/systemd/system/ard-recorder.service.d/10-btcedu-trigger.conf
sudo systemctl daemon-reload
systemctl show ard-recorder.service -p OnSuccess   # OnSuccess=btcedu-run.service
```

It hooks the *service*, not the `.DONE` marker: the marker is written before
the recording is remuxed into its final `.mp4`, and the ingest rejects a
recording whose final file is not there yet. `OnSuccess=` only fires on a
clean exit, so the ten-minute timer stays in place as the safety net for a
failed recorder run and for the YouTube fallback path.

**View logs:**
```bash
sudo journalctl -u btcedu-web -f
sudo journalctl -u btcedu-detect -n 20
sudo journalctl -u btcedu-run -n 20
sudo journalctl -u btcedu-node-heartbeat -n 20
sudo systemctl list-timers btcedu-*
```

---

## Automated Deployment Flow

Once services are installed, deployments work automatically:

1. **Developer pushes to main branch**
2. **GitHub Actions triggers** (`.github/workflows/deploy.yml`)
3. **GitHub Actions connects via SSH** (uses `DEPLOY_SSH_KEY` secret)
4. **Runs `run.sh`**, which:
   - Pulls latest code from git
   - Installs/updates Python dependencies (`.[web]` + `.[youtube]` if configured)
   - Runs database migrations
   - Reloads systemd daemon (picks up unit file changes)
   - Restarts web service + pipeline timers

---

## Prerequisites

Before running `setup-web.sh` or manual installation, ensure:

1. Virtual environment exists: `.venv/` (create with `python -m venv .venv`)
2. Application is installed: `.venv/bin/pip install -e ".[web]"` (includes gunicorn)
3. Environment file exists: `.env` (systemd units load it via `EnvironmentFile`)
4. Database is initialized: `.venv/bin/btcedu init-db && .venv/bin/btcedu migrate`
5. (Optional) YouTube credentials: `pip install -e ".[youtube]"` + `data/client_secret.json`
6. (Optional failover) The control plane stays bound to `127.0.0.1:8092` and
   must be exposed to other nodes through an HTTPS reverse proxy (see
   `docs/runbooks/failover-control-plane.md` for the `sahimi.app` Caddy
   example and node URL configuration)

Before upgrading an existing installation, back up `data/btcedu.db` and
`data/outputs/`. The deployed profile selects transcript analysis,
verification, QA, provider routing, and retry limits. `tagesschau_tr` keeps
`auto_publish: false`; a timer run may render a video but cannot upload it
without final manual approval.

---

## Verification Checklist

After installing services, verify everything works:

```bash
# 1. Web service is running
sudo systemctl status btcedu-web.service | grep "active (running)"

# 2. All services enabled (start on boot)
sudo systemctl is-enabled btcedu-web.service
sudo systemctl is-enabled btcedu-detect.timer
sudo systemctl is-enabled btcedu-run.timer

# 3. Port is listening
sudo ss -tlnp | grep 8091 | grep gunicorn

# 4. Health check passes
curl -f http://127.0.0.1:8091/api/health

# 5. Timers are active
sudo systemctl list-timers btcedu-*

# 6. Sudo restart works without password
sudo -n systemctl restart btcedu-web.service

# 7. Test automated deployment
# Go to: https://github.com/demirelh/bitcoin-education/actions/workflows/deploy.yml
# Click "Run workflow" and verify it completes successfully

# 8. Verify migrations and QA commands
.venv/bin/btcedu migrate-status
.venv/bin/btcedu transcript-qa --help
.venv/bin/btcedu translation-qa --help
```

---

## Public Access via Caddy

To access the dashboard from the internet:

1. **Run `setup-web.sh`** — it generates a password hash for basic auth
2. **Edit `/etc/caddy/Caddyfile`** — add the reverse proxy configuration (see [Caddyfile.dashboard](Caddyfile.dashboard))
3. **Reload Caddy**: `sudo systemctl reload caddy`
4. **Access dashboard at**: https://lnodebtc.duckdns.org/dashboard/

---

## Troubleshooting

### Service fails to start

```bash
# Check logs for errors
sudo journalctl -u btcedu-web.service -n 50

# Common issues:
# - Virtual environment missing -> python -m venv .venv
# - Dependencies not installed -> pip install -e ".[web]"
# - .env file missing -> create from template
# - Database not initialized -> btcedu init-db && btcedu migrate
```

### Service starts but crashes

```bash
# Watch logs in real-time
sudo journalctl -u btcedu-web.service -f

# Check application logs
tail -f /home/pi/AI-Startup-Lab/bitcoin-education/data/logs/web_errors.log
```

### run.sh cannot restart service

```bash
# Test sudo configuration
sudo -n systemctl restart btcedu-web.service

# If it asks for password, configure sudo:
echo "pi ALL=(ALL) NOPASSWD: /bin/systemctl restart btcedu-web, /bin/systemctl status btcedu-web, /bin/systemctl stop btcedu-web, /bin/systemctl start btcedu-web, /bin/systemctl is-active btcedu-web, /bin/systemctl daemon-reload, /bin/systemctl restart btcedu-detect.timer, /bin/systemctl restart btcedu-run.timer" | sudo tee /etc/sudoers.d/pi-btcedu
sudo chmod 0440 /etc/sudoers.d/pi-btcedu
```

### Timers not firing

```bash
# Check timer status and next trigger time
sudo systemctl list-timers btcedu-*

# Manually trigger a timer's service
sudo systemctl start btcedu-detect.service
sudo systemctl start btcedu-run.service
```

---

## Support

For detailed deployment instructions and architecture details:

[docs/SERVER_DEPLOYMENT_GUIDE.md](../docs/SERVER_DEPLOYMENT_GUIDE.md)
