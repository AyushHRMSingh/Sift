<div align="center">

<img src="jobfinder/web/logo.svg" width="110" alt="Sift logo">

# Sift

**Your job hunt, filtered down to what actually fits.**

A self-hosted job finder that scans job boards on a schedule, ranks the freshest postings by how well they match *you*, and lets you swipe through them.<br>
No accounts. No cloud. No LLMs.

<br>

![Python](https://img.shields.io/badge/python-3.12-1a1917?style=flat-square&logo=python&logoColor=ecebe6)
![FastAPI](https://img.shields.io/badge/FastAPI-1a1917?style=flat-square&logo=fastapi&logoColor=ecebe6)
![SQLite](https://img.shields.io/badge/SQLite-1a1917?style=flat-square&logo=sqlite&logoColor=ecebe6)
[![License: AGPL-3.0](https://img.shields.io/badge/license-AGPL--3.0-c8452c?style=flat-square)](LICENSE)
![Self-hosted](https://img.shields.io/badge/self--hosted-yes-c8452c?style=flat-square)

[Quick start](#-quick-start) · [Features](#-features) · [Deploy](#-run-on-a-server) · [Configure](#%EF%B8%8F-configuration) · [Security](#-security)

</div>

<br>

## ✨ Features

| | |
|---|---|
| 👆 **Swipe** | Go through new postings freshest first, best match first within a day. Save, pass, or save for research. Arrow keys on desktop, swipe on mobile. |
| 🎯 **Match** | Every posting is scored against your resume: skills (a skill in the title counts double, a nice-to-have one half), how close its text is to your resume, how well the title fits your searches, and what your own saves and passes taught it. Pay below what you earn now ranks lower. Roles that ask for far more experience than you have are hidden, and so are companies and title words you block (say `.NET` or `Java`). |
| 📄 **Resume check** | Reads your PDF the way a basic applicant tracking system does, shows what it extracted, flags likely problems, and compares your skills with what postings ask for. |
| 📊 **Analysis** | Demand by skill, what is rising, pay ranges, and which skill to learn next, from the postings you have collected. |
| ⏱️ **Scheduled scans** | Hourly scans of the cities, search terms and sites you choose. Searches a board refused are retried after a wait, and a running scan (or its wait) can be stopped. |
| 🔔 **Discord digest** | Twice a day: jobs waiting to apply and jobs left in your swipe queue. Nothing per job, no spam. Plus one alert when a board quietly stops returning jobs (or its jobs all fail the filter), and one when it recovers. |

<br>

## 🚀 Quick start

```bash
git clone https://github.com/AyushHRMSingh/Sift.git && cd Sift
python3 -m venv .venv && .venv/bin/pip install -r requirements.lock
cp .env.example .env
SECURE_COOKIES=0 .venv/bin/python -m jobfinder
```

Then open **<http://localhost:48213>**.

1. Sign in as `admin`. If `APP_PASSWORD` isn't set in `.env`, a password is generated and printed once on first start.
2. Upload your resume under **Resume** or **Profile**.
3. Run a scan from **Scan**, then start swiping.

<br>

## 🖥️ Run on a server

Tested on Ubuntu 24.04, no Docker needed.

```bash
sudo apt install -y python3-venv
python3 -m venv .venv && .venv/bin/pip install -r requirements.lock
cp .env.example .env && $EDITOR .env          # set APP_PASSWORD and PUBLIC_URL
sed -e "s|__USER__|$USER|g" -e "s|__DIR__|$PWD|g" deploy/jobfinder.service | sudo tee /etc/systemd/system/jobfinder.service
sudo systemctl daemon-reload && sudo systemctl enable --now jobfinder
```

Sift listens on `127.0.0.1:48213` only. Put Nginx or a Cloudflare Tunnel in front of it and serve it over HTTPS (the session cookie is `Secure`).

**Nginx** (set `PUBLIC_URL=https://sift.example.com` in `.env`). The config has two blocks: one for nginx behind a Cloudflare Tunnel, one for nginx facing the internet. Keep the one that fits:

```bash
sed "s|__DOMAIN__|sift.example.com|g" deploy/nginx.conf | sudo tee /etc/nginx/sites-available/sift
sudo ln -s /etc/nginx/sites-available/sift /etc/nginx/sites-enabled/sift
sudo nginx -t && sudo systemctl reload nginx
# Facing the internet only: sudo certbot --nginx -d sift.example.com
```

**Cloudflare Tunnel**:

```bash
cloudflared tunnel --url http://localhost:48213
```

### Extra scraping IPs (optional)

LinkedIn rate-limits per IP. Other machines you control can lend Sift their IP, even with no static IP and no open ports: each keeps a connection open to a small hub ([chisel](https://github.com/jpillora/chisel)) on the Sift server, and that opens one local port per machine. Sift only ever talks to `127.0.0.1:<port>` and skips machines that are offline.

```
proxy machine: tinyproxy :8888 <- chisel client ==WebSocket==> proxy.example.com -> nginx -> chisel server
                                                                Sift server: 127.0.0.1:8881 <- Sift
```

Files are in [`deploy/chisel/`](deploy/chisel). Each proxy machine gets its own name, password and port (`work` = 8881, the next 8882, …). Below, replace `proxy.example.com` with your hub hostname.

**Both machines: install chisel** (use `arm64` instead of `amd64` if `uname -m` says `aarch64`):

```bash
cd /tmp && V=1.12.0 && curl -fLO https://github.com/jpillora/chisel/releases/download/v$V/chisel_${V}_linux_amd64.gz \
  && curl -fLO https://github.com/jpillora/chisel/releases/download/v$V/chisel_${V}_checksums.txt \
  && grep linux_amd64.gz chisel_${V}_checksums.txt | sha256sum -c \
  && gunzip -f chisel_${V}_linux_amd64.gz && sudo install -m 755 chisel_${V}_linux_amd64 /usr/local/bin/chisel
```

**Sift server: the hub.** Make a password for the machine (copy it, the proxy machine needs it), then start the hub and its nginx site:

```bash
PW=$(openssl rand -hex 24) && echo "work password: $PW"
sudo mkdir -p /etc/chisel && printf '{\n  "work:%s": ["^R:127\\\\.0\\\\.0\\\\.1:8881$"]\n}\n' "$PW" | sudo tee /etc/chisel/users.json >/dev/null && sudo chmod 600 /etc/chisel/users.json
sudo cp deploy/chisel/chisel-server.service /etc/systemd/system/ && sudo systemctl daemon-reload && sudo systemctl enable --now chisel-server
sed "s/__DOMAIN__/proxy.example.com/g" deploy/chisel/nginx-proxy.conf | sudo tee /etc/nginx/sites-available/sift-proxy
sudo ln -s /etc/nginx/sites-available/sift-proxy /etc/nginx/sites-enabled/sift-proxy && sudo nginx -t && sudo systemctl reload nginx
```

Then add `proxy.example.com` → `http://localhost:80` to your Cloudflare tunnel. Each user in `users.json` can only open its own port; to add a machine, add a line (`"name:password": ["^R:127\\.0\\.0\\.1:8882$"]`) and `sudo systemctl restart chisel-server`.

**Proxy machine** (nothing to clone: it fetches the two files it needs from GitHub. Paste the password from above in place of `PASTE-PASSWORD`):

```bash
R=https://raw.githubusercontent.com/AyushHRMSingh/Sift/main/deploy/chisel
sudo apt install -y tinyproxy && curl -fsSL $R/tinyproxy.conf | sudo tee /etc/tinyproxy/tinyproxy.conf >/dev/null && sudo systemctl restart tinyproxy
sudo mkdir -p /etc/chisel && printf 'AUTH=work:%s\nHUB=https://proxy.example.com\nPORT=8881\n' 'PASTE-PASSWORD' | sudo tee /etc/chisel/client.env >/dev/null && sudo chmod 600 /etc/chisel/client.env
curl -fsSL $R/chisel-client.service | sudo tee /etc/systemd/system/chisel-client.service >/dev/null && sudo systemctl daemon-reload && sudo systemctl enable --now chisel-client
```

**Check from the Sift server**, which should print the proxy machine's public IP, then add it to `.env` and restart:

```bash
curl -x http://127.0.0.1:8881 https://ifconfig.me
```

```
SCRAPE_PROXIES=localhost,127.0.0.1:8881
```

`localhost` keeps the Sift server's own IP in the rotation. Logs: `journalctl -u chisel-server -f` on the hub, `journalctl -u chisel-client -f` on a proxy machine.

### Laptop worker (optional)

A laptop can do the scraping with its own IP and upload what it finds. Sift stays the place you swipe, and its Scan page still decides what to scan and when; the laptop only does the work, faster than the server (its own pace settings), and fills in LinkedIn descriptions between scans. It talks to Sift over its normal HTTPS address, so it works from any network.

**Sift server:** make a token, add it to `.env`, restart:

```bash
echo "WORKER_TOKEN=$(openssl rand -hex 32)" | tee -a .env && sudo systemctl restart jobfinder
```

Then on the Scan page set **Scans run on** to **the laptop worker** and save. The server stops scanning by itself.

**Laptop (macOS)**, in a clone of this repo with its `.venv` set up (see Quick start). Paste the token in place of `PASTE-TOKEN`:

```bash
mkdir -p ~/.config/sift && printf 'SIFT_URL=https://sift.example.com\nSIFT_TOKEN=%s\n' 'PASTE-TOKEN' > ~/.config/sift/worker.env && chmod 600 ~/.config/sift/worker.env
.venv/bin/python -m jobfinder.worker   # try it in the foreground first; Ctrl+C to stop
sed -e "s|__DIR__|$PWD|g" -e "s|__HOME__|$HOME|g" deploy/worker/sift-worker.plist > ~/Library/LaunchAgents/in.sift.worker.plist && launchctl load ~/Library/LaunchAgents/in.sift.worker.plist
```

It then runs whenever you're logged in. Logs: `tail -f ~/Library/Logs/sift-worker.log`. Stop it: `launchctl unload ~/Library/LaunchAgents/in.sift.worker.plist`. While the laptop sleeps nothing is scanned; a scan time missed by more than 30 minutes is skipped, and **Scan now** queues a scan for when it next checks in (every minute).

<br>

## ⚙️ Configuration

Everything lives in `.env` (see [`.env.example`](.env.example)). All variables are optional.

| Variable | Default | Purpose |
|---|---|---|
| `APP_USER`, `APP_PASSWORD` | `admin`, generated | Login. `APP_PASSWORD_HASH` is supported (`.venv/bin/python -m jobfinder hash-password`). |
| `PORT`, `HOST` | `48213`, `127.0.0.1` | Where it listens. |
| `PUBLIC_URL` | unset | Your real address. Enables the forged-Host check and links in Discord messages. |
| `DATA_DIR` | `./data` | SQLite database and secrets. Back up by copying the folder. |
| `DISCORD_WEBHOOK_URL` | unset | Server Settings → Integrations → Webhooks. |
| `REMINDER_TIMES`, `REMINDER_TZ` | `18:30,20:30`, region's timezone | When the Discord digest goes out. |
| `FIELDS` | `software` | Career field packs, comma separated. See [Packs](#-packs). |
| `REGION` | `india` | Country pack. See [Packs](#-packs). |
| `STALE_DAYS` | `30` | Hide jobs posted longer ago from the swipe queue. |
| `SCRAPE_PROXIES` | unset | Comma-separated proxies; helps when LinkedIn rate-limits your IP. |
| `SECURE_COOKIES` | `1` | Set `0` only for plain-http local testing. |
| `SINKS` | unset | Export plugins, for example `jsonl`. |

### 🧩 Packs

Everything specific to a career field or a country lives in TOML files, not code:

- **Field packs** (`jobfinder/packs/fields/`): skills to look for, which job titles to keep, resume link checks, default searches.
- **Region packs** (`jobfinder/packs/regions/`): cities, job boards, currency and salary rules, timezone.

To add your own, copy `software.toml` or `india.toml` into `data/packs/fields/` or `data/packs/regions/`, edit it, and set `FIELDS` / `REGION`. Several fields can be combined: `FIELDS=software,data`.

<details>
<summary><b>🧹 Resetting your data</b></summary>

<br>

Stop the service, then run `.venv/bin/python -m jobfinder reset` and type `wipe` to confirm. It deletes jobs, scans and your profile, keeps the login, and leaves a copy in `data/backups/`. Add `--purge` to delete the backups too.

</details>

<br>

## 🔒 Security

Built for a single user on a public URL.

<details>
<summary><b>What's protected</b></summary>

<br>

- **Login:** scrypt-hashed passwords supported. Five failed attempts per client per 10 minutes locks that client out, so a bot cannot lock you out.
- **Bots and scrapers:** everything except `/login`, `/healthz` and `/robots.txt` needs a session. Anonymous clients are rate limited, `robots.txt` disallows all, and responses carry `noindex`.
- **Requests:** bodies are capped by bytes received (chunked uploads included), and with `PUBLIC_URL` set, requests with a forged `Host` header are refused.
- **Browser protections:** strict CSP with per-request nonces, cross-site POSTs refused, `SameSite=Lax`, `HttpOnly` and `Secure` cookie, HSTS, `no-store`, no framing.
- **Input:** all SQL is parameterized, scraped text is escaped and links are scheme-checked, uploads are capped (5MB, 25 pages) and must start with `%PDF`, webhook URLs must be real Discord hosts, and the app never fetches user-supplied URLs.
- **Process:** runs as an unprivileged user in a systemd sandbox that can only write `data/`, bound to loopback.
- **Dependencies:** `requirements.lock` pins exact versions.

</details>

> [!TIP]
> Put **Cloudflare Access** (free) in front so strangers never reach the login page. With Nginx, set `proxy_set_header Host $host;` and `PUBLIC_URL`. Keep the OS patched (`unattended-upgrades`).

<br>

## 🛠️ Development

```bash
.venv/bin/pip install -r requirements-dev.txt && .venv/bin/python -m pytest -q
```

```
jobfinder/
├── web/          routes, templates, auth, scheduler
├── packs/        field and region packs (TOML)
├── scan.py       scraping via JobSpy
├── store.py      SQLite storage
├── skills.py  experience.py  matching.py  resume_check.py   analysis
└── sinks/        export plugins (jsonl, sheets, discord)
```

<br>

## 🙏 Built with

| Project | License | Used for |
|---|---|---|
| [JobSpy](https://github.com/speedyapply/JobSpy) (`python-jobspy`) | MIT | scraping job boards |
| [FastAPI](https://github.com/fastapi/fastapi), [Starlette](https://github.com/encode/starlette), [Uvicorn](https://github.com/encode/uvicorn) | MIT / BSD-3 | web app and server |
| [Jinja2](https://github.com/pallets/jinja), [itsdangerous](https://github.com/pallets/itsdangerous) | BSD-3 | templates, signed session cookie |
| [python-multipart](https://github.com/Kludex/python-multipart) | Apache-2.0 | form and file uploads |
| [pypdf](https://github.com/py-pdf/pypdf) | BSD-3 | resume parsing |
| [pdfminer.six](https://github.com/pdfminer/pdfminer.six) | MIT | reading resume text with fonts and positions |
| [OpenResume](https://github.com/xitanggg/open-resume) | AGPL-3.0 | resume parser, ported to Python in `jobfinder/openresume.py` |
| [pandas](https://github.com/pandas-dev/pandas) | BSD-3 | data handling |
| [Lucide](https://lucide.dev) | ISC | UI icons (inlined SVG) |

<br>

## ⚖️ License & disclaimer

Copyright (c) 2026 Ayush Singh. Licensed under the GNU Affero General Public License v3.0, see [LICENSE](LICENSE). Versions released before this change remain available under MIT.

`jobfinder/openresume.py` is a port of [OpenResume](https://github.com/xitanggg/open-resume)'s resume parser, which is AGPL-3.0; that is why Sift is AGPL. If you run a modified Sift as a service for other people, the license asks you to offer them its source.

Sift scrapes public job listings through JobSpy. Scraping may violate the terms of service of the sites involved (LinkedIn and Indeed in particular). It is meant for personal use at low volume; you are responsible for how you use it. Not affiliated with any job board.

<div align="center">
<br>
<sub>Vibecoded with disdain</sub>
</div>
