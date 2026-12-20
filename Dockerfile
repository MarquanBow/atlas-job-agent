# Playwright image ships Python 3.12 + Chromium/Firefox/WebKit and their OS deps.
# The `playwright` pin in requirements.txt must match this tag.
FROM mcr.microsoft.com/playwright/python:v1.49.0-noble

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_BREAK_SYSTEM_PACKAGES=1

WORKDIR /app

COPY requirements.txt .
RUN pip install -r requirements.txt

COPY . .
RUN mkdir -p data/screenshots data/resumes && chown -R pwuser:pwuser /app

USER pwuser

# Default service = daily scan, triggered by Railway cron "0 16,17 * * *" (UTC);
# --scheduled runs only the trigger that is DAILY_RUN_HOUR (noon) in TIMEZONE.
# The always-on Discord bot service overrides this with:
#   python -m src.notifier.discord_bot
CMD ["python", "-m", "src.main_cron", "--scheduled"]
