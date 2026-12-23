FROM node:20-bookworm-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    NODE_ENV=production

RUN apt-get update \
    && apt-get install -y --no-install-recommends python3 git \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /workspace/inkpress
COPY workspace/ /workspace/inkpress/

RUN chmod +x /workspace/inkpress/bin/inkpress.js \
    && git init -q \
    && git config user.email "bench@example.invalid" \
    && git config user.name "intelligence-bench" \
    && git add -A \
    && git commit -q -m "baseline" \
    && git tag baseline

WORKDIR /workspace/inkpress
