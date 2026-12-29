# roblox-pinger

Pings you on Discord when Roblox ships a new version — Windows Player,
Studio, and Mac Player. Checks Roblox's official version endpoints
(`clientsettingscdn.roblox.com/v2/client-version/...`, compared on
`clientVersionUpload`) every minute (or every 5 minutes on GitHub Actions).

Two modes, same brain:

| Mode | File | Needs | Best for |
|---|---|---|---|
| Real Discord bot | `roblox_pinger_bot.py` | Bot token | Slash commands (`/version`, `/forcecheck`, `/pingtest`, `/setchannel`), lives in your server |
| Webhook poller | `roblox_pinger.py` | Webhook URL only | No bot needed, runs anywhere a cron/scheduler runs |

First run in either mode only records the current versions — no ping.
After that, you only get pinged on an actual change.

One-time Discord setup (both modes): turn on **Settings → Advanced →
Developer Mode**, then right-click your name → **Copy User ID** for
`PING_USER_ID`. Leave it blank to ping `@here` instead.

---

## Option A — GitHub Actions (recommended, truly free, no server)

No always-on server, nothing to keep awake. GitHub runs the webhook
poller every 5 minutes for free.

1. Create a (private is fine) GitHub repo. Put at the repo root:
   `roblox_pinger.py`, `requirements.txt`, and
   `.github/workflows/roblox-version-check.yml` (from this folder).
   Add this folder's `.gitignore` contents so `.env`/`state.json` never
   get committed.
2. Repo **Settings → Secrets and variables → Actions** → add:
   - `DISCORD_WEBHOOK_URL` — channel → Edit Channel → Integrations →
     Webhooks → New Webhook → Copy URL
   - `PING_USER_ID` — your user ID (above)
3. **Actions** tab → `roblox-version-check` → **Run workflow** once.
   First run records the baseline silently. From then on, every run
   checks and pings on change. State is carried between runs via Actions
   cache, so don't edit `state.json` by hand.

Caveats: GitHub cron can lag by a few minutes under load, and private
repos get 2,000 free Actions minutes/month — this job uses a few
hundred, fine.

Test it any time: `python roblox_pinger.py --test-ping`

## Option B — Real bot on Render free + keep-alive

1. Create the bot token: [Discord Developer Portal](https://discord.com/developers/applications)
   → New Application → **Bot** → Reset Token → copy it.
   (Slash commands are used, so you do **not** need the Message Content
   privileged intent.)
2. Invite it to your server — replace `YOUR_CLIENT_ID`:
   `https://discord.com/oauth2/authorize?client_id=YOUR_CLIENT_ID&permissions=84992&scope=bot%20applications.commands`
   (permissions = View Channel + Send Messages + Embed Links + Read Message History)
3. Deploy on [Render](https://render.com): New → Web Service →
   connect this repo. Render reads `render.yaml` (Docker, free plan).
   Set `DISCORD_TOKEN`, `ALERT_CHANNEL_ID` (channel ID: Developer Mode →
   right-click channel → Copy Channel ID), and `PING_USER_ID` in the
   dashboard. Or skip `ALERT_CHANNEL_ID` and run `/setchannel` in the
   channel after it joins.
4. **Keep it awake:** Render free web services spin down after ~15 min
   idle. The bot serves `GET /` on `$PORT` for exactly this — create a
   free [UptimeRobot](https://uptimerobot.com) HTTP(s) monitor on
   `https://<your-service>.onrender.com/` every 5 minutes. Without it the
   bot sleeps and a wake-up takes ~1 minute.

Commands once it's in your server: `/version`, `/forcecheck`,
`/pingtest`, `/setchannel` (admin).

### Ping yourself + staff individually

Every alert pings each listed user individually (real notifications, not
just `@here`). Two ways to build the list — they're merged and deduped,
so nobody gets pinged twice:

1. **In Discord (quick):** an admin runs `/addping` once per staff member,
   then `/pingtest` to verify everyone gets pinged. `/removeping` undoes
   it, `/pinglist` shows the current list. `/addpingrole` also pings a
   whole staff role (role must be *mentionable*, or give the bot the
   **Mention Everyone** permission in the alert channel).
2. **Env var (permanent):** set `PING_USER_IDS=id1,id2,id3` on the host
   (Render dashboard → Environment). Get IDs via Developer Mode →
   right-click person → Copy User ID.

Saved `/addping` entries live in `state.json`, which Render wipes on
redeploy — so for a list that survives forever, also put the same IDs in
`PING_USER_IDS`. Legacy `PING_USER_ID` still works and is merged in.
Optional `PING_ROLE_ID` pings one role too.

## Option C — Oracle Cloud Always Free VM (truly 24/7, no tricks)

An Always Free ARM VM never sleeps and costs $0, no keep-alive hacks.
Provision one, open SSH, then:

```bash
git clone <your-repo-url> roblox-pinger && cd roblox-pinger
cp .env.example .env   # fill in token/webhook + your user ID, chmod 600 .env
python3 -m venv venv && venv/bin/pip install -r requirements.txt
sudo cp roblox-pinger.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now roblox-pinger
journalctl -u roblox-pinger -f   # watch it work
```

(Edit `User=`/`WorkingDirectory=` in the unit first if your user differs.)
Docker works too if you prefer it:

```bash
docker build -t roblox-pinger .
docker run -d --restart always --env-file .env roblox-pinger
```

---

## Run it locally (testing)

```bash
cp .env.example .env    # fill in the values for the mode you want
pip install -r requirements.txt
python roblox_pinger.py --test-ping     # webhook mode test
python roblox_pinger.py                 # webhook loop, polls every 60s
python roblox_pinger_bot.py             # bot mode (needs DISCORD_TOKEN)
```

Env vars: `DISCORD_TOKEN`, `DISCORD_WEBHOOK_URL`, `ALERT_CHANNEL_ID`,
`PING_USER_IDS` (comma-separated, plus legacy `PING_USER_ID`),
`PING_ROLE_ID` (optional), `POLL_SECONDS` (default 60), `PORT` (health
server, Render only).

## Notes

- State lives in `state.json` next to the scripts. Delete it to
  re-baseline silently on the next run.
- A failed Roblox fetch keeps the last-known version and retries next
  poll — a network blip never triggers a false ping.
- Roblox occasionally hotfixes within the same version number; that's
  why changes are detected on `clientVersionUpload`, not just the version string.
