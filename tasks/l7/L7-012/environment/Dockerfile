FROM golang:1.22-bookworm

RUN apt-get update \
    && apt-get install -y --no-install-recommends python3 git gcc libc6-dev \
    && rm -rf /var/lib/apt/lists/*

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    GOTOOLCHAIN=local

WORKDIR /workspace

COPY workspace/ /workspace/ledgerloop/

WORKDIR /workspace/ledgerloop

RUN git init -q \
    && git config user.email "bench@example.invalid" \
    && git config user.name "intelligence-bench" \
    && git add -A \
    && git commit -q -m "baseline" \
    && git tag baseline
