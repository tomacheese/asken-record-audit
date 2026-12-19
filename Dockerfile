FROM python:3.15-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    DATA_DIR=/data \
    INTERVAL_SECONDS=86400 \
    LOGIN_RETRY_SECONDS=900 \
    VERIFICATION_POLL_SECONDS=60 \
    VERIFICATION_WAIT_SECONDS=10800 \
    ASKEN_TRACK_DAYS=3 \
    AZURE_OPENAI_DEPLOYMENT=gpt-6-luna \
    AZURE_OPENAI_VERIFY_DEPLOYMENT=gpt-6.1-terra \
    VERIFY_THRESHOLD_KCAL=150 \
    CHROMIUM_PATH=/usr/bin/chromium

# hadolint ignore=DL3008
RUN apt-get update \
    && apt-get install -y --no-install-recommends chromium \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY src/ ./src/
COPY entrypoint.sh .
RUN chmod +x entrypoint.sh

# uid 1000 は一般的なシングルユーザーのホストの既定値に合わせている。これにより
# --user を指定しなくても、バインドマウントした data ディレクトリに書き込める。
RUN useradd --create-home --uid 1000 app \
    && mkdir -p /data \
    && chown -R app:app /data
USER 1000

ENTRYPOINT ["./entrypoint.sh"]
