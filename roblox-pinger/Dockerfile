FROM python:3.12-slim

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY roblox_pinger_bot.py roblox_pinger.py ./

# Bot mode by default. Webhook-only deploys should override CMD, e.g.:
#   docker run -e DISCORD_WEBHOOK_URL=... -e PING_USER_ID=... roblox-pinger python roblox_pinger.py
CMD ["python", "roblox_pinger_bot.py"]
